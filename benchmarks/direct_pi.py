"""A single no-tools Pi reply on the same problems as the local-policy comparison."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
from hashlib import sha256
import json
from pathlib import Path

from emend.pi import DEFAULT_MODEL, agent_args, run_agent
from benchmarks.agent.curriculum import digest, release
from benchmarks.agent.isolate import _implementation
from benchmarks.agent.public_data import canonical
from benchmarks.agent.rl import EmendEnv, FORMAT, replay
from benchmarks.agent.run import LONG, task_prompt
from benchmarks.compare_mcp import launcher, validate_meter
from benchmarks.compare_results import METRICS, intervals, load
from benchmarks.local_mcp import Policy, checked_reward, publish, schedule, subset, valid_reply

SEEDS = dict(dev=413321, test=437197, challenge=437453, train=420283)


def tasks(split):
    seed = SEEDS[split]
    by_id = {t.id: t for t in subset(dict(split=split, seed=seed, per_suite=4 if split == "train" else None))}
    return [by_id[r["id"]] for r in schedule(by_id.values(), seed)]


def selected_tasks(split, task_ids=None):
    ordered = tasks(split)
    if task_ids is None:
        return ordered
    if not isinstance(task_ids, list) or not task_ids or not all(isinstance(k, str) for k in task_ids):
        raise ValueError("Expected a nonempty list of task IDs")
    wanted = set(task_ids)
    selected = [task for task in ordered if task.id in wanted]
    if len(selected) != len(task_ids):
        raise ValueError("Expected distinct task IDs from the selected schedule")
    return selected


def request(task, model=DEFAULT_MODEL, *, no_guardian=False):
    # Use the exact direct-answer messages. Pi has no server-side JSON grammar.
    initial = dict(prompt=task_prompt(task, "raw"), remaining={"proofs": 1} if task.language == "lean" else {})
    policy = Policy(initial, "direct", model, SEEDS[task.split])
    flags = agent_args(model, "low", *(m["content"] for m in policy.messages))
    i = flags.index("--tools")
    flags[i:i + 2] = ["--no-tools"]
    sandbox = ["pi-sandbox"]
    if no_guardian:
        sandbox.append("--no-guardian")
    return policy, [*sandbox, "--", *flags]


def ask(task, model=DEFAULT_MODEL, *, no_guardian=False):
    policy, cmd = request(task, model, no_guardian=no_guardian)
    result = run_agent(cmd, timeout=LONG["timeout"], max_output=LONG["max_output"])
    if result["calls"]:
        raise ValueError("Unexpected tool call")
    # A transport failure can end the session before any provider response.
    if ("model" in result or result["turns"]) and result.get("model") != model:
        raise ValueError("Unexpected or missing provider model")
    answer = None
    if result["status"] == "ok":
        try:
            data = json.loads(result["text"])
            if valid_reply(policy.request(), data):
                canonical(data).encode()
                answer = data
        except (ValueError, RecursionError):
            pass
    usage = {k: result[k] for k in METRICS if k != "verified"}
    return dict(id=task.id, request=digest(cmd), answer=answer,
                session=digest(result["session"]) if result["session"] else None, **usage)


def validate(task, row, model=DEFAULT_MODEL, *, no_guardian=False):
    policy, cmd = request(task, model, no_guardian=no_guardian)
    if row["id"] != task.id or row["request"] != digest(cmd):
        raise ValueError("Wrong task or request")
    status = row["status"]
    turns = row["turns"]
    if status not in ("ok", "error", "output_limit", "timeout") or type(turns) is not int or turns < 0:
        raise ValueError("Invalid Pi status or turn count")
    if status == "ok" and (not turns or not row["session"] or row["output"] > LONG["max_output"]):
        raise ValueError("Missing session, missing reply or output over budget")
    if turns:
        validate_meter(row, "low")
    elif row["total_tokens"]:
        raise ValueError("Usage without a turn")
    answer = row["answer"]
    if answer is not None:
        if status != "ok" or not valid_reply(policy.request(), answer):
            raise ValueError("Unexpected answer")
        # Pi sometimes emits multiple assistant messages for one invocation.
        # Its final text cannot establish what the first response contained.
        # Keep the full usage and grade an empty submission in that case.
        if turns == 1:
            return policy.action(answer)
    return None


def config(task):
    return dict(split=task.split, language=task.language, suite=task.suite, arm="raw", seed=SEEDS[task.split],
                level=None, max_calls=LONG["max_calls"], attempts=LONG["attempts"])


def grade(task, action):
    # The model process has already exited. No feedback can reach it.
    with EmendEnv(**config(task)) as env:
        env.reset(options={"id": task.id})
        if action is None or not env.step(action)[2]:
            env.step({"name": "finish"})
        return env.trace()


def trial(folder, index, task, model=DEFAULT_MODEL, *, no_guardian=False):
    path = folder / str(index)
    answer = path / "answer.json"
    if not answer.exists():
        path.mkdir()  # An interrupted request with no saved answer cannot be silently repeated.
        publish(answer, canonical(ask(task, model, no_guardian=no_guardian)).encode())
    row = json.loads(answer.read_bytes())
    action = validate(task, row, model, no_guardian=no_guardian)
    trace = path / "trace.json"
    if not trace.exists():
        publish(trace, canonical(grade(task, action)).encode())
    row["trace"] = json.loads(trace.read_bytes())
    return row


def program_first(observation, direct, tools):
    """Use an independently recorded tools session only if the public check failed."""
    passed = (observation["name"] == "write" and not observation["error"]
              and observation["result"] == "File updated.\nPublic checks passed.")
    chosen = direct if passed else tools
    return dict(verified=chosen["verified"], fallback=not passed,
                total_tokens=direct["total_tokens"] + (0 if passed else tools["total_tokens"]))


def audit(header, rows, *, jobs=0, against=None, arm="after"):
    split = header["split"]
    if header["release"] != release(split) or header["budget"] != LONG or header["seed"] != SEEDS[split]:
        raise ValueError("Wrong release, budget or seed")
    model = header["model"]
    if (not isinstance(model, str) or not model.strip() or header["thinking"] != "low"
            or header["records_hash"] != digest(rows)):
        raise ValueError("Changed archive or model")
    if "no_guardian" in header and header["no_guardian"] is not True:
        raise ValueError("Invalid sandbox setting")
    no_guardian = header.get("no_guardian", False)
    schedule = selected_tasks(split, header.get("task_ids"))
    sessions, partners, runtimes = set(), {}, {}
    if against:
        other, _, pairs, excluded = load(against)
        if (split not in other["splits"] or other.get("no_guardian", False) is not no_guardian or
                any(other[k] != header[k] for k in ("model", "thinking", "budget", "launcher"))):
            raise ValueError("Incompatible comparison")
        partners = {p["id"]: p[arm] for p in pairs}
        if any(t.id not in partners for t in schedule):
            raise ValueError("Missing partner in paired archive")
        sessions.update(p[a]["session"] for p in pairs + excluded for a in ("before", "after"))
    groups = defaultdict(list)
    families = {}
    for task, row in zip(schedule, rows, strict=True):
        action = validate(task, row, model, no_guardian=no_guardian)
        if row["session"]:
            if row["session"] in sessions:
                raise ValueError("Repeated Pi session")
            sessions.add(row["session"])
        trace = row["trace"]
        steps = trace["steps"]
        key = task.language, task.mathlib_only
        if (trace["format"] != FORMAT or trace["info"]["id"] != task.id or trace["config"] != config(task)
                or trace["release"] != header["release"]
                or trace["runtime"]["implementation"] != header["implementation"]
                or trace["runtime"] != runtimes.setdefault(key, trace["runtime"])):
            raise ValueError("Different task or grading environment")
        actions = [action] if action else []
        reward = checked_reward(steps, lean=task.language == "lean")
        if task.language != "lean" or not reward:
            actions.append({"name": "finish"})
        if ([s["action"] for s in steps] != actions or not steps[-1]["terminated"] or steps[-1]["truncated"]
                or (not action and reward)):
            raise ValueError("Unexpected submission or grade")
        pair = dict(id=task.id, before=dict(verified=reward, total_tokens=row["total_tokens"]))
        if against:
            pair["after"] = partners[task.id]
            if task.language != "lean":
                pair["first"] = program_first(steps[0]["observation"], pair["before"], pair["after"])
        families[task.id] = (task.suite, task.family)
        group = "programs"
        if task.language == "lean":
            group = "mathlib" if task.mathlib_only else "lean-project"
        for key in ("all", task.language, task.suite, group):
            groups[key].append(pair)
    if jobs:
        with ThreadPoolExecutor(jobs) as pool:
            for _ in pool.map(replay, (r["trace"] for r in rows)):
                pass
    result = dict(statuses=Counter(r["status"] for r in rows),
                  multiple_replies=sum(r["turns"] > 1 for r in rows),
                  invalid=sum(r["status"] == "ok" and r["turns"] == 1 and r["answer"] is None for r in rows),
                  groups={})
    for key, pairs in groups.items():
        stats = dict(tasks=len(pairs), solved=sum(p["before"]["verified"] for p in pairs),
                     tokens=sum(p["before"]["total_tokens"] for p in pairs))
        if against:
            common = sum(p["before"]["verified"] and p["after"]["verified"] for p in pairs)
            solved = sum(p["after"]["verified"] for p in pairs)
            stats.update(partner=solved, partner_tokens=sum(p["after"]["total_tokens"] for p in pairs),
                         wins=solved - common, losses=stats["solved"] - common, ci95=intervals(pairs, families))
            if all("first" in p for p in pairs):
                staged = [dict(id=p["id"], before=p["after"], after=p["first"]) for p in pairs]
                stats["program_first"] = dict(
                    solved=sum(p["first"]["verified"] for p in pairs),
                    fallback=sum(p["first"]["fallback"] for p in pairs),
                    tokens=sum(p["first"]["total_tokens"] for p in pairs),
                    public_only=sum(not p["first"]["fallback"] and not p["first"]["verified"] for p in pairs),
                    vs_partner=intervals(staged, families))
        result["groups"][key] = stats
    return result


def run(args):
    folder, split = args.out, args.split
    schedule = selected_tasks(split, args.task_id)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    plan = folder / "protocol.json"
    path = folder / "episodes.jsonl.gz"
    header = dict(split=split, seed=SEEDS[split], release=release(split), budget=LONG, model=args.model,
                  thinking="low", implementation=_implementation(), launcher=launcher(),
                  adapter=sha256(Path(__file__).read_bytes()).hexdigest())
    if args.task_id:
        header["task_ids"] = sorted(args.task_id)
    if args.no_guardian:
        header["no_guardian"] = True
    if not plan.exists() and not any(folder.iterdir()):
        publish(plan, canonical(header).encode())
    if path.exists() or json.loads(plan.read_bytes()) != header:
        raise ValueError("Complete or different study")

    def one(pair):
        i, task = pair
        row = trial(folder, i, task, args.model, no_guardian=args.no_guardian)
        print(i, task.id, row["status"], row["trace"]["steps"][-1]["reward"], flush=True)
        return row

    with ThreadPoolExecutor(args.jobs) as pool:
        rows = list(pool.map(one, enumerate(schedule)))
    header["records_hash"] = digest(rows)
    result = audit(header, rows)
    publish(path, gzip.compress("".join(canonical(r) + "\n" for r in [header, *rows]).encode(), mtime=0))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, dest="command")
    sample = commands.add_parser("run")
    sample.add_argument("--out", type=Path, required=True)
    sample.add_argument("--split", choices=SEEDS, required=True)
    sample.add_argument("--model", default=DEFAULT_MODEL, help="Exact Pi model ID, also checked during replay")
    sample.add_argument("--task-id", action="append", help="Repeat an exact task in a new directory (repeatable)")
    sample.add_argument("--no-guardian", action="store_true",
                        help="Use pi-sandbox's per-run --no-guardian option for this isolated client")
    sample.add_argument("--jobs", type=int, default=3)
    check = commands.add_parser("check")
    check.add_argument("archive", type=Path)
    check.add_argument("--replay", action="store_true")
    check.add_argument("--jobs", type=int, default=3)
    check.add_argument("--against", type=Path)
    check.add_argument("--arm", choices=("before", "after"), default="after")
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("Expected positive jobs")
    if args.command == "run":
        report = run(args)
    else:
        header, *rows = map(json.loads, gzip.decompress(args.archive.read_bytes()).splitlines())
        report = audit(header, rows, jobs=args.jobs if args.replay else 0, against=args.against, arm=args.arm)
    print(json.dumps(report, sort_keys=True, indent=2))


if __name__ == "__main__":
    main()
