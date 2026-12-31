"""Compare a local llama-server policy with no tools, basic tools and the focused emend MCP."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import time

from benchmarks.agent.curriculum import SPLITS, digest, release, select
from benchmarks.agent.isolate import _implementation
from benchmarks.agent.public_data import canonical
from benchmarks.agent.rl import EmendEnv, FORMAT, replay
from benchmarks.agent.run import LONG
from benchmarks.compare_mcp import choose
from benchmarks.compare_results import intervals

ARMS = ("direct", "raw", "emend")
SAMPLING = {
    "greedy": dict(temperature=0),
    "qwen": dict(temperature=0.7, top_p=0.8, top_k=20, min_p=0.0, presence_penalty=1.5),
}


def subset(header):
    """Rebuild the task list before ordering the arms, including on offline checks."""
    task, per_suite = header.get("task"), header.get("per_suite")
    if per_suite is not None:
        if type(per_suite) is not int or per_suite < 1 or task is not None:
            raise ValueError("Select a single task or a positive sample size per suite")
        return choose([header["split"]], header["seed"], per_suite=per_suite)
    tasks = select(split=header["split"])
    if task is not None:
        tasks = [t for t in tasks if t.id == task]
        if len(tasks) != 1:
            raise ValueError("Expected one full task ID from the selected split")
    return tasks


def schedule(tasks, seed):
    """Rotate the three independent runs within each language and suite."""
    groups = defaultdict(list)
    for task in tasks:
        groups[task.split, task.language, task.suite].append(task.id)
    rows = []
    for group, ids in groups.items():
        arms = sorted(ARMS, key=lambda a: digest([seed, group, a]))
        for i, name in enumerate(sorted(ids, key=lambda n: digest([seed, "slot", n]))):
            offset = i % len(arms)
            rows.append(dict(id=name, order=arms[offset:] + arms[:offset]))
    return sorted(rows, key=lambda r: digest([seed, "order", r["id"]]))


def _tool(spec):
    """Build a JSON alternative from the listed MCP schema. Put required arguments first."""
    params = dict(spec["inputSchema"])
    names = params.get("required", []) + sorted(set(params["properties"]) - set(params.get("required", [])))
    params["properties"] = {k: params["properties"][k] for k in names}
    name = spec["name"]
    args = ", ".join(k if k in params.get("required", ()) else k + "?" for k in names)
    signature = f"{name}({args})  {spec['description']}"
    schema = dict(type="object", properties={"name": {"const": name}, "arguments": params},
                  required=["name", "arguments"], additionalProperties=False)
    return signature, schema


class Guide:
    """Optional action mask computed from public tool names and responses, never grader state."""

    def __init__(self, observation):
        self.tools = {tool["name"] for tool in observation["tools"]}
        self.repeated = "\n--- End of source ---\nRepeated calls for rewrite(" in observation["prompt"]
        self.last = None
        self.more = False
        self.history = 0
        self.failures = 0
        self.passed = False

    def choices(self):
        if "prove" in self.tools:
            if self.last is None:
                return {"goals"} if "goals" in self.tools else self.tools - {"finish"}
            if self.last in {"goals", "lookup", "signatures"}:
                return {"prove"}
            return self.tools
        if self.last is None and self.repeated and "rewrite" in self.tools:
            return {"rewrite"}
        if self.passed:
            return {"finish"}
        if self.failures >= 2:
            return {"write"}
        allowed = set(self.tools)
        if not self.history:
            allowed -= {"undo", "finish", "read"}
        if self.last in {"edit", "rewrite"} and self.failures:
            allowed.discard(self.last)
        if self.last == "read" and not self.more:
            allowed.discard("read")
        return allowed

    def observe(self, action, obs):
        self.last = action.get("name")
        if "prove" in self.tools:
            return
        result = obs["result"]
        self.more = self.last == "read" and "\n… more source, call read with offset=" in result
        if self.last == "undo":
            if result == "Reverted the last change.":
                self.history = max(0, self.history - 1)
            elif result == "No matching edit to undo.":
                self.history = 0
            self.failures = 0
        elif self.last in {"edit", "rewrite", "write"}:
            if not obs["error"] and result.startswith(("Edited ", "Rewrote ", "File updated.\n")):
                self.history += 1
                self.failures = 0
                self.passed = result.endswith("\nPublic checks passed.")
            else:
                self.failures += 1


class Policy:
    """Use only public observations. Never pass a task id, private test, trace or reward to the model."""

    def __init__(self, observation, arm, model, seed, *, sampling="greedy", guided=False):
        self.model, self.seed = model, seed
        self.sampling = sampling
        self.guide = Guide(observation) if guided and arm != "direct" else None
        self.remaining = LONG["max_output"]
        self.field = None
        if arm == "direct":
            if "proofs" in observation["remaining"]:
                self.field = "proof"
                system = ("Return a JSON object with just proof, the complete Lean proof term starting with by. "
                          "No sorry, admit, native_decide, commands, extra declarations, IO or extra axioms.")
            else:
                self.field = "source"
                system = ("Return a JSON object with just source, the complete updated file as a string. "
                          "Preserve signatures and check boundary cases. No Markdown fences.")
            self.schema = dict(type="object", properties={self.field: {"type": "string"}},
                               required=[self.field], additionalProperties=False)
        else:
            lines, options = zip(*map(_tool, observation["tools"]))
            self.schema = {"oneOf": list(options)}
            system = (observation["system"] + "\nReturn one JSON action per turn. Use name for the tool "
                      "and arguments for an object of its named arguments. Use {} for no arguments. "
                      "A question mark marks an optional argument.\n" + "\n".join(lines))
            if self.guide:
                if "prove" in self.guide.tools:
                    system += ("\nUse exact lemma names from the results. For a chain of class implications "
                               "in order, use one local instance per step, e.g. "
                               "`by\n  have : B X := A.toB\n  exact B.toC`. Replace the example names. "
                               "Use ⟨left, right⟩ for a conjunction. Submit just the proof term.")
                elif "edit" in self.guide.tools:
                    system += ("\nFor repeated calls use rewrite if offered. The pattern needs the old name "
                               "and a different $VARIABLE for each argument. The replacement uses the same "
                               "variables in the new order. For multiline literal changes use write with "
                               "the complete file. Keep all functions.")
        self.messages = [dict(role="system", content=system), self._observation(observation["prompt"])]

    def _observation(self, text):
        if self.guide:
            text = "Choose one of " + ", ".join(sorted(self.guide.choices())) + " for this turn.\n" + text
        return dict(role="user", content=text)

    def request(self):
        seed = self.seed
        if self.sampling != "greedy":
            seed = int(digest([seed, len(self.messages) // 2])[:8], 16) % (2**31)
        messages = list(self.messages)
        schema = self.schema
        if self.guide:
            allowed = self.guide.choices()
            schema = {"oneOf": [s for s in schema["oneOf"] if s["properties"]["name"]["const"] in allowed]}
        return dict(model=self.model, messages=messages, seed=seed, **SAMPLING[self.sampling],
                    cache_prompt=False, max_tokens=self.remaining, stream=False,
                    response_format={"type": "json_object", "schema": schema})

    def action(self, reply):
        if self.field:
            return dict(name="prove" if self.field == "proof" else "write", arguments=reply)
        return reply

    def advance(self, action, observation, tokens):
        if self.guide:
            self.guide.observe(action, observation)
        self.remaining -= tokens
        text = canonical(action)
        if self.sampling != "greedy" and isinstance(action, dict) and set(action) == {"name", "arguments"}:
            # Echo the name first, as in the response grammar, even when an
            # archived trace has alphabetically sorted object keys.
            text = '{"name":' + canonical(action["name"]) + ',"arguments":' + canonical(action["arguments"]) + '}'
        self.messages.extend([dict(role="assistant", content=text), self._observation(canonical(observation))])


def api(path, route, request=None):
    """Private Unix socket, optionally forwarded over SSH. No API keys, proxy or client state."""
    # Requests from different environments queue behind a single GPU slot.
    connection = HTTPConnection("localhost", timeout=LONG["timeout"])
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(LONG["timeout"])
        sock.connect(str(path))
        connection.sock = sock
        body = json.dumps(request, ensure_ascii=False).encode() if request is not None else None
        connection.request("POST" if body else "GET", route, body, {"Content-Type": "application/json"})
        with connection.getresponse() as response:
            data = json.load(response)
            if response.status != 200:
                error = data.get("error", {})
                if response.status == 400 and error.get("type") == "exceed_context_size_error":
                    return None
                raise RuntimeError(f"llama-server returned {response.status}: {str(error)[:300]}")
            return data


def decode(data, model):
    """Count all prompt and generated tokens, rejecting shared cache state and model switches."""
    usage = data["usage"]
    prompt, generated = usage["prompt_tokens"], usage["completion_tokens"]
    if (data["model"] != model or data.get("timings", {}).get("cache_n") != 0
            or usage.get("prompt_tokens_details", {}).get("cached_tokens", 0) != 0
            or type(prompt) is not int or type(generated) is not int or min(prompt, generated) < 1
            or usage["total_tokens"] != prompt + generated):
        raise ValueError("Unconfirmed local model, token count or empty cache")
    choice, = data["choices"]
    if choice["finish_reason"] == "length":
        return None, prompt, generated
    if choice["finish_reason"] != "stop":
        raise ValueError("Unexpected server stop")
    try:
        content = choice["message"]["content"]
        reply = json.loads(content) if isinstance(content, str) else None
        canonical(reply).encode("utf-8")
    except (ValueError, RecursionError):
        # JSON decoding also rejects oversized integers and nested containers.
        reply = None
    return reply, prompt, generated


def _config(header, arm, name):
    language, suite, _ = name.split("/")
    return dict(split=header["split"], language=language, suite=suite, level=None,
                seed=header["seed"], arm="raw" if arm == "direct" else arm,
                attempts=LONG["attempts"], max_calls=LONG["max_calls"])


def _policy(header, initial, arm, name):
    sampling = header.get("sampling", "greedy")
    seed = header["seed"]
    if sampling != "greedy":
        # Use paired randomness. The same turn of each arm receives the
        # same opaque seed, even when the observations differ.
        seed = digest([seed, name])
    return Policy(initial, arm, header["model"], seed, sampling=sampling, guided=header.get("guided", False))


def valid_reply(request, reply):
    from jsonschema.validators import validator_for

    schema = request["response_format"]["schema"]
    return validator_for(schema)(schema).is_valid(reply)


def repeats(actions):
    """The last three blocks have identical names and arguments, including their order."""
    return any(actions[-3 * k:-k] == actions[-2 * k:] for k in range(1, len(actions) // 3 + 1))


def repeat_limit(steps):
    actions = []
    for step in steps:
        if step["terminated"] or step["truncated"]:
            break
        actions.append(canonical(step["action"]))
        if repeats(actions):
            return len(actions)
    return None


def episode(header, arm, name, path):
    """Use the same sandbox and independent grader even for the model with no tools."""
    deadline = time.monotonic() + LONG["timeout"]
    turns = []
    actions = []
    status = "ok"
    with EmendEnv(**_config(header, arm, name)) as env:
        initial, _ = env.reset(options={"id": name})
        policy = _policy(header, initial, arm, name)
        while True:
            if not policy.remaining or time.monotonic() >= deadline:
                status = "budget"
                break
            request = policy.request()
            data = api(path, "/v1/chat/completions", request)
            if data is None:
                status = "context"
                break
            reply, prompt, generated = decode(data, policy.model)
            turns.append(dict(request=digest(request), prompt=prompt, generated=generated))
            # Wait for the server's usage, but never submit a late response.
            if time.monotonic() >= deadline:
                status = "late"
                break
            if not valid_reply(request, reply):
                status = "incomplete"
                break
            action = policy.action(reply)
            observation, _, terminated, truncated, _ = env.step(action)
            if terminated or truncated:
                status = "truncated" if truncated else "ok"
                return dict(status=status, turns=turns, trace=env.trace())
            # Never send feedback to the direct model. Its one response has
            # already been sampled before the grading adapter submits it.
            if arm == "direct":
                break
            if header.get("stop_repeats"):
                actions.append(canonical(action))
                if repeats(actions):
                    status = "repeat"
                    break
            policy.advance(action, observation, generated)
        env.step({"name": "finish"})
        return dict(status=status, turns=turns, trace=env.trace())


def checked_reward(steps, *, lean):
    """A verified proof ends the episode immediately, even for one-answer policies."""
    if (not steps or steps[-1]["reward"] not in (0, 1)
            or any(s["terminated"] or s["truncated"] or s["reward"] for s in steps[:-1])):
        raise ValueError("Missing grade or action after termination")
    for step in steps:
        name = step["action"]["name"]
        verified = (lean and name == "prove" and step["observation"]["error"] is False
                    and step["observation"]["result"] == "VERIFIED")
        if (step["terminated"] != (verified or name == "finish")
                or lean and bool(step["reward"]) != verified):
            raise ValueError("Inconsistent termination or proof verdict")
    return bool(steps[-1]["reward"])


def check(header, arm, name, trial):
    """Reconstruct every model input and account for any controller-issued finish."""
    trace, turns = trial["trace"], trial["turns"]
    if "implementation" in header and trace["runtime"]["implementation"] != header["implementation"]:
        raise ValueError("Unexpected gym implementation")
    steps = trace["steps"]
    if (trace["format"] != FORMAT or trace["release"] != header["release"]
            or trace["info"]["id"] != name or trace["config"] != _config(header, arm, name)
            or len(steps) > LONG["max_calls"]
            or arm == "direct" and len(turns) > 1):
        raise ValueError("Unexpected task, settings or incomplete rollout")
    lean = trace["config"]["language"] == "lean"
    reward = checked_reward(steps, lean=lean)
    status = trial["status"]
    stopped = status in ("budget", "context", "incomplete", "late", "repeat")
    if not stopped and status not in ("ok", "truncated"):
        raise ValueError("Unknown rollout status")
    submitted = len(turns) - int(status in ("incomplete", "late"))
    limit = repeat_limit(steps) if header.get("stop_repeats") else None
    if limit != (submitted if status == "repeat" else None):
        raise ValueError("Inconsistent repeat stop")
    if submitted < 0 or not turns and status not in ("context", "budget"):
        raise ValueError("Missing model response")
    final = steps[-1]
    finish = stopped or (arm == "direct" and status == "ok" and len(steps) > submitted)
    if len(steps) != submitted + int(finish) or finish and final["action"] != {"name": "finish"}:
        raise ValueError("Unexpected controller action")
    end = (status != "truncated", status == "truncated")
    if (final["terminated"], final["truncated"]) != end:
        raise ValueError("Unexpected rollout termination")
    if final["truncated"] and len(steps) != LONG["max_calls"]:
        proofs = sum(s["action"]["name"] == "prove" and not s["observation"]["error"] for s in steps)
        if not lean or proofs != LONG["attempts"]:
            raise ValueError("Truncated before either gym limit")
    policy = _policy(header, trace["initial"], arm, name)
    total = 0
    for i, turn in enumerate(turns):
        prompt, generated = turn["prompt"], turn["generated"]
        request = policy.request()
        if (turn["request"] != digest(request) or type(prompt) is not int or prompt < 1
                or type(generated) is not int or not 1 <= generated <= policy.remaining):
            raise ValueError("Changed request or invalid usage")
        total += prompt + generated
        if i < submitted:
            step = steps[i]
            action = step["action"]
            reply = action.get("arguments") if arm == "direct" else action
            if not valid_reply(request, reply) or action != policy.action(reply):
                raise ValueError("Action outside the offered response schema")
            policy.advance(action, step["observation"], generated)
    return dict(verified=reward, total_tokens=total)


def grade_prefix(trace, length):
    """Reproduce the file at the cutoff, then submit it to the independent grader."""
    with EmendEnv(**trace["config"]) as env:
        env.reset(options={"id": trace["info"]["id"]})
        steps = trace["steps"][:length]
        for step in steps:
            env.step(step["action"])
        env.step({"name": "finish"})
        actual = env.trace()
    for key in ("runtime", "initial", "info", "config"):
        if canonical(actual[key]) != canonical(trace[key]):
            raise ValueError(f"Prefix mismatch at {key}")
    if canonical(actual["steps"][:-1]) != canonical(steps):
        raise ValueError("Prefix actions or feedback changed")
    return bool(actual["steps"][-1]["reward"])


def _limits(trial):
    trace, turns = trial["trace"], trial["turns"]
    steps = trace["steps"]
    original = bool(steps[-1]["reward"])
    grades = {len(turns): original}
    result = {}
    for key, cap in (("four", 4), ("stop_repeats", repeat_limit(steps))):
        n = min(cap or len(turns), len(turns))
        if n not in grades:
            # A verified proof immediately ends an episode. No shorter
            # prefix of a replayed Lean session can already contain one.
            grades[n] = trace["config"]["language"] != "lean" and grade_prefix(trace, n)
        result[key] = dict(shortened=int(n < len(turns)), gained=int(grades[n] and not original),
                           lost=int(original and not grades[n]), solved=int(grades[n]),
                           tokens=sum(t["prompt"] + t["generated"] for t in turns[:n]))
    return result


def limit_report(records, jobs):
    """Apply silent stops to the original turns. Never sample a new answer."""
    totals = defaultdict(lambda: defaultdict(Counter))
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        for arm in ("raw", "emend"):
            for trial in pool.map(_limits, (r[arm] for r in records)):
                for key, counts in trial.items():
                    totals[key][arm].update(counts)
    return totals


def completed(folder):
    result = folder / "complete.json"
    if not result.is_file():
        raise ValueError(f"Inspect incomplete local task at {folder}")
    return json.loads(result.read_bytes())


def run_task(folder, header, item, path, play=episode):
    """A task is resumable only between complete triples. No automatic retries."""
    if folder.exists():
        return completed(folder)
    folder.mkdir(mode=0o700)
    record = dict(item)
    for arm in item["order"]:
        trial = play(header, arm, item["id"], path)
        record[arm] = trial
        print(item["id"], arm, trial["status"], trial["trace"]["steps"][-1]["reward"],
              len(trial["turns"]), flush=True)
        (folder / "progress.json").write_text(canonical(record))
    (folder / "progress.json").rename(folder / "complete.json")
    return record


def summary(rows, families):
    result = dict(tasks=len(rows), solved={}, tokens={})
    for arm in ARMS:
        result["solved"][arm] = sum(r[arm]["verified"] for r in rows)
        result["tokens"][arm] = sum(r[arm]["total_tokens"] for r in rows)
    for arm in ("direct", "raw"):
        pairs = [dict(id=r["id"], before=r[arm], after=r["emend"]) for r in rows]
        both = sum(p["before"]["verified"] and p["after"]["verified"] for p in pairs)
        result["vs_" + arm] = dict(wins=result["solved"]["emend"] - both,
                                    losses=result["solved"][arm] - both,
                                    ci95=intervals(pairs, families))
    return result


def check_record(header, item, record):
    if record.keys() != item.keys() | set(ARMS) or any(record[k] != v for k, v in item.items()):
        raise ValueError("Incomplete or out-of-order local comparison")
    return {arm: check(header, arm, item["id"], record[arm]) for arm in ARMS}


def audit(header, records, jobs=0):
    split = header["split"]
    tasks = {t.id: t for t in subset(header)}
    if header["release"] != release(split) or header["budget"] != LONG:
        raise ValueError("Different release or budget")
    families = {t.id: (t.suite, t.family) for t in tasks.values()}
    groups = defaultdict(list)
    statuses = {a: Counter() for a in ARMS}
    identities = {}
    for item, record in zip(schedule(tasks.values(), header["seed"]), records, strict=True):
        task = tasks[item["id"]]
        row = {"id": task.id, **check_record(header, item, record)}
        for arm in ARMS:
            trial = record[arm]
            statuses[arm][trial["status"]] += 1
            runtime = trial["trace"]["runtime"]
            if runtime != identities.setdefault((task.language, task.mathlib_only), runtime):
                raise ValueError("Mixed runtimes")
        for key in ("all", task.language, task.suite):
            groups[key].append(row)
        if task.language == "lean":
            groups["mathlib" if task.mathlib_only else "lean-project"].append(row)
        else:
            groups["programs"].append(row)
            is_stdio = json.loads(task.files["public.json"]).get("kind") == "stdio"
            groups["stdio" if is_stdio else "file"].append(row)
    if len({r["implementation"] for r in identities.values()}) > 1:
        raise ValueError("Mixed gym implementations")
    if jobs:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            traces = (r[a]["trace"] for r in records for a in ARMS)
            for i, _ in enumerate(pool.map(replay, traces), 1):
                if i % 50 == 0:
                    print(f"Replayed {i} rollouts", file=sys.stderr, flush=True)
    return dict(statuses=statuses, groups={k: summary(v, families) for k, v in groups.items()})


def publish(destination, data):
    """Expose only complete bytes, with exclusive creation even on concurrent publication."""
    with tempfile.NamedTemporaryFile(dir=destination.parent) as stream:
        stream.write(data)
        stream.flush()
        os.link(stream.name, destination)


def run(args):
    server = api(args.socket, "/props")
    models = api(args.socket, "/v1/models")["data"]
    if len(models) != 1 or server["total_slots"] != 1:
        raise ValueError("Use a single local model with --parallel 1")
    header = dict(model=models[0]["id"], template=digest(server["chat_template"]),
                  sampling=args.sampling, guided=args.guided, implementation=_implementation(),
                  context=server["default_generation_settings"]["n_ctx"],
                  adapter=sha256(Path(__file__).read_bytes()).hexdigest(),
                  split=args.split, seed=args.seed, jobs=args.jobs, budget=LONG, release=release(args.split))
    if args.task is not None or args.per_suite is not None:
        header.update(task=args.task, per_suite=args.per_suite)
    if args.stop_repeats:
        header["stop_repeats"] = True
    plan = schedule(subset(header), args.seed)
    manifest = args.out / "protocol.json"
    archive = args.out / "episodes.jsonl.gz"
    if args.resume:
        if json.loads(manifest.read_bytes()) != header:
            raise ValueError("Cannot resume with a changed protocol")
        if archive.exists():
            raise FileExistsError(archive)
        # A later incomplete task must prevent sampling even the first missing one.
        for i, item in enumerate(plan):
            folder = args.out / str(i)
            if folder.exists():
                check_record(header, item, completed(folder))
    else:
        args.out.mkdir(mode=0o700, parents=True)
        manifest.write_text(canonical(header))
    stop = threading.Event()

    def sample(indexed):
        if stop.is_set():
            return
        i, item = indexed
        try:
            return run_task(args.out / str(i), header, item, args.socket)
        except Exception:
            stop.set()
            raise

    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        records = list(pool.map(sample, enumerate(plan)))
    result = audit(header, records)
    header["records_hash"] = digest(records)
    data = "\n".join(map(canonical, [header, *records])) + "\n"
    publish(archive, gzip.compress(data.encode(), mtime=0))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="op", required=True)
    sample = commands.add_parser("run")
    sample.add_argument("--socket", type=Path, required=True)
    sample.add_argument("--out", type=Path, required=True)
    sample.add_argument("--split", choices=SPLITS, default="dev")
    group = sample.add_mutually_exclusive_group()
    group.add_argument("--task", help="One full task ID, e.g. python/migration/load_8 on the training split")
    group.add_argument("--per-suite", type=int, help="Fixed sample per language and suite, before pairing")
    sample.add_argument("--seed", type=int, required=True)
    sample.add_argument("--sampling", choices=SAMPLING, default="greedy")
    sample.add_argument("--guided", action="store_true", help="Narrow each turn to actions suited to the public state")
    sample.add_argument("--stop-repeats", action="store_true", help="Submit after three identical action cycles")
    sample.add_argument("--resume", action="store_true")
    sample.add_argument("--jobs", type=int, default=2)
    verify = commands.add_parser("check")
    verify.add_argument("archive", type=Path)
    verify.add_argument("--replay", action="store_true")
    verify.add_argument("--limits", action="store_true",
                        help="Replay and regrade with a four-turn cutoff and a repeat stop")
    verify.add_argument("--jobs", type=int, default=2)
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("jobs must be positive")
    if args.op == "run":
        result = run(args)
    else:
        header, *records = map(json.loads, gzip.decompress(args.archive.read_bytes()).splitlines())
        if digest(records) != header["records_hash"]:
            raise ValueError("Changed archive")
        result = audit(header, records, args.jobs if args.replay or args.limits else 0)
        if args.limits:
            result["limits"] = limit_report(records, args.jobs)
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
