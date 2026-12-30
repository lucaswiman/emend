"""Model-independent, synchronous RL environment over the real emend MCP tools."""
from contextlib import contextmanager, ExitStack
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace

from .curriculum import SPLITS, digest, index_for, release, schedule, select
from .isolate import read_sources, runtime, write_sources
from .public_data import canonical
from .run import grade, LONG, sha, system, task_prompt, worker

FORMAT = "emend-rl-v1"
FINISH = {"name": "finish", "description": "End the episode and grade the current submission.",
          "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}}


@contextmanager
def session(path, task, arm, index, budget):
    """Keep one MCP client and its isolated stdio server alive until reset or termination."""
    from anyio.from_thread import start_blocking_portal
    from jsonschema.validators import validator_for
    from mcp import Client, StdioServerParameters

    command = worker(path, task, arm, "serve", index, budget)
    parameters = StdioServerParameters(command=command[0], args=command[1:])
    with ExitStack() as stack:
        portal = stack.enter_context(start_blocking_portal())
        client = Client(parameters, read_timeout_seconds=90)
        stack.enter_context(portal.wrap_async_context_manager(client))
        specs = portal.call(client.list_tools).tools
        tools = [{"name": t.name, "description": t.description, "inputSchema": t.input_schema}
                 for t in sorted(specs, key=lambda t: t.name)]
        validators = {t.name: validator_for(t.input_schema)(t.input_schema) for t in specs}

        def call(name, arguments):
            if not validators[name].is_valid(arguments):
                return "Arguments do not match the tool schema.", True
            result = portal.call(client.call_tool, name, arguments)
            text = "\n".join(part.text for part in result.content if part.type == "text")
            if result.is_error and name in {"goals", "prove"}:
                raise RuntimeError(f"Lean worker failed during {name}: {text[:400]}")
            return text, result.is_error

        yield SimpleNamespace(tools=tools, call=call)


class EmendEnv:
    """One environment per rollout worker. Only observations belong in policy context.

    reset(seed=..., options={"id": ...} or {"episode": ...}) returns (observation, info).
    step({"name": ..., "arguments": {...}}) returns the Gymnasium five-tuple.
    Tool calls are the only steps. Model token and wall-clock budgets belong to the policy.
    """

    def __init__(self, *, split="train", language=None, suite=None, level=None, arm="emend",
                 seed=0, max_calls=LONG["max_calls"], attempts=LONG["attempts"]):
        if arm not in ("raw", "emend"):
            raise ValueError("Unknown arm")
        if type(seed) is not int or any(type(n) is not int or n < 1 for n in (max_calls, attempts)):
            raise ValueError("Expected integer seed and positive integer budgets")
        filters = dict(split=split, language=language, suite=suite, level=level)
        self._tasks = select(**filters)
        self._config = dict(filters, arm=arm, max_calls=max_calls, attempts=attempts)
        self._seed = seed
        self._next = 0
        self._epoch = None
        self._stack = None
        self._record: dict = {}
        self._arm = arm
        self._budget = dict(max_calls=max_calls, attempts=attempts)
        self._release = release(split)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def close(self):
        if self._stack is not None:
            stack, self._stack = self._stack, None
            stack.close()

    def _pick(self, options):
        if not isinstance(options, dict) or set(options) - {"id", "episode"} or len(options) > 1:
            raise ValueError("Reset with one of id or episode")
        if "id" in options:
            for task in self._tasks:
                if task.id == options["id"]:
                    return task, None
            raise ValueError("Unknown id for this split and filters")
        position = options.get("episode", self._next)
        if type(position) is not int or position < 0:
            raise ValueError("Episode must be a nonnegative integer")
        epoch, offset = divmod(position, len(self._tasks))
        if self._epoch != (self._seed, epoch):
            self._order = schedule(self._tasks, self._seed, epoch)
            self._epoch = (self._seed, epoch)
        self._next = position + 1
        return self._order[offset], position

    def _remaining(self):
        limits = {"calls": self._calls}
        if self._task.language == "lean":
            limits["proofs"] = self._attempts
        return limits

    def reset(self, *, seed=None, options=None):
        self.close()
        self._record = {}
        if seed is not None:
            if type(seed) is not int:
                raise ValueError("Seed must be an integer")
            self._seed, self._next = seed, 0
        task, episode = self._pick({} if options is None else options)
        self._task = task
        self._index = index_for(task)
        self._calls = self._budget["max_calls"]
        self._attempts = self._budget["attempts"]
        self._info = {"id": task.id, "episode": episode, "level": task.level, "split": task.split}
        with ExitStack() as stack:
            folder = stack.enter_context(tempfile.TemporaryDirectory(prefix="emend-rl-"))
            self._path = Path(folder) / "trial"
            write_sources(self._path, task.files)
            self._process = stack.enter_context(ExitStack())
            self._server = self._process.enter_context(
                session(self._path, task, self._arm, self._index, self._budget))
            self._names = {spec["name"] for spec in self._server.tools}
            prompt = system(task, self._budget, gym=True)
            obs = {"system": prompt, "prompt": task_prompt(task, self._arm), "tools": [*self._server.tools, FINISH],
                   "remaining": self._remaining()}
            self._record = {"format": FORMAT, "release": self._release, "runtime": runtime(task),
                            "config": dict(self._config, seed=self._seed), "initial": obs,
                            "info": self._info, "steps": []}
            # Close the MCP process before opening the separate grader.
            self._stack = stack.pop_all()
        return deepcopy(obs), dict(self._info)

    def step(self, action):
        if self._stack is None:
            raise RuntimeError("Call reset before stepping a new episode")
        try:
            return self._step(action)
        except BaseException:
            self.close()
            raise

    def _step(self, action):
        self._calls -= 1
        name, args = "", {}
        if isinstance(action, dict) and not set(action) - {"name", "arguments"}:
            if isinstance(action.get("name"), str):
                name = action["name"].removeprefix("mcp__emend__")
                args = action.get("arguments", {})
        result, error = "Invalid action. Choose a tool and supply an arguments object.", True
        proof = None
        finish = name == "finish" and args == {}
        if finish:
            result, error = "Submitted.", False
        elif name in self._names and isinstance(args, dict):
            if len(canonical(args).encode()) > 65536:
                result = "Tool arguments exceed 65536 bytes."
            elif name == "prove" and not (isinstance(args.get("proof"), str) and args["proof"].strip()):
                result = "Provide a nonempty proof string."
            else:
                result, error = self._server.call(name, args)
                if name == "prove" and not error:
                    self._attempts -= 1
                    if result == "VERIFIED":
                        proof = args["proof"]
        terminated = finish or proof is not None
        truncated = not terminated and (self._calls == 0 or self._attempts == 0)
        reward = 0.0
        obs = {"name": name, "result": result, "error": error, "remaining": self._remaining()}
        info = dict(self._info)
        if terminated or truncated:
            task = self._task
            self._process.close()
            files = read_sources(self._path, task.files)
            self.close()
            if task.language == "lean" and files != task.files:
                raise ValueError("Proof fixture changed")
            audit = grade(task, self._arm, files, proof, self._index, self._budget)
            reward = float(audit["verified"])
            self._record["submission"] = digest([files, proof])
        transition = dict(action=action, observation=obs, reward=reward, terminated=terminated,
                          truncated=truncated, info=info)
        self._record["steps"].append(deepcopy(transition))
        return obs, reward, terminated, truncated, info

    def trace(self):
        if "submission" not in self._record:
            raise RuntimeError("Only completed episodes can be replayed")
        return deepcopy(self._record)


def replay(record):
    """Re-execute recorded actions without sampling a model. Fail on the first divergence."""
    if record["format"] != FORMAT or record["release"] != release(record["config"]["split"]):
        raise ValueError("Trace format or curriculum mismatch")
    with EmendEnv(**record["config"]) as env:
        start = record["info"]
        options = {"id": start["id"]} if start["episode"] is None else {"episode": start["episode"]}
        env.reset(options=options)
        for key in ("runtime", "info", "initial", "config"):
            if canonical(record[key]) != canonical(env._record[key]):
                raise ValueError(f"Replay mismatch at {key}")
        for i, step in enumerate(record["steps"], 1):
            if "submission" in env._record:
                raise ValueError(f"Unexpected step {i} after termination")
            env.step(step["action"])
            if canonical(step) != canonical(env._record["steps"][-1]):
                raise ValueError(f"Replay mismatch at step {i}")
        if "submission" not in env._record or canonical(env._record) != canonical(record):
            raise ValueError("Replay did not match final submission or termination")
        return env.trace()


def capture(path):
    """Transcribe a completed paired-runner session by rerunning its calls in a fresh environment."""
    row = json.loads(path.read_bytes())
    manifest = json.loads((path.parent.parent / "manifest.json").read_bytes())
    if (row["status"] != "ok" or [row["task"], row["arm"]] not in manifest["schedule"]
            or manifest.get("release") != release(row["split"]) or manifest["budget"] != row["budget"]):
        raise ValueError("Expected a completed run from this curriculum with matching budgets")
    # Pi can finish normally after rejecting a call before MCP dispatch.
    # A strict trace must never send that action for the first time.
    for i, call in enumerate(row["calls"], 1):
        if call.get("error") and call.get("result", "").startswith(("Guardian ", "Validation failed for tool ")):
            raise ValueError(f"Pi did not dispatch call {i}. Cannot capture this session.")
    budget = row["budget"]
    with EmendEnv(split=row["split"], language=row["language"], suite=manifest["suite"],
                  seed=manifest["seed"], arm=row["arm"], max_calls=budget["max_calls"],
                  attempts=budget["attempts"]) as env:
        env.reset(options={"id": "/".join((row["language"], manifest["suite"], row["task"]))})
        task = env._task
        index_hash = sha256(env._index.read_bytes()).hexdigest() if env._index else None
        if manifest["runtime"] != env._record["runtime"] or manifest["index_sha256"] != index_hash:
            raise ValueError("Pi runtime or catalog changed")
        if (row["start"] != sha(task.files) or row["task_hash"] != sha([task.prompt, task.tests])
                or row["system"] != system(task, budget)
                or row.get("prompt_hash") != sha(task_prompt(task, row["arm"]))):
            raise ValueError("Pi task or prompt changed")
        done = cut = False
        for i, call in enumerate(row["calls"], 1):
            if done or cut or not call["tool"].startswith("mcp__emend__"):
                raise ValueError(f"Unexpected Pi call {i}")
            action = {"name": call["tool"].removeprefix("mcp__emend__"), "arguments": call["args"]}
            obs, reward, done, cut, _ = env.step(action)
            if obs["result"] != call["result"] or obs["error"] != call["error"]:
                raise ValueError(f"Pi feedback changed at call {i}")
        if not (done or cut):
            # Pi ends with a text message. An RL agent submits explicitly.
            _, reward, *_ = env.step({"name": "finish"})
        trace = env.trace()
        final = task.files if task.language == "lean" else row["files"]
        if (row["end"] != sha(final) or trace["submission"] != digest([final, row.get("proof")])
                or reward != float(row["verified"])):
            raise ValueError("Pi submission or grade changed")
        return trace


def interact(env, requests, replies):
    """One JSON object per line. EOF closes the worker. Abort on infrastructure errors."""
    for line in requests:
        item = json.loads(line)
        if item["op"] == "reset":
            obs, info = env.reset(seed=item.get("seed"), options=item.get("options"))
            result = dict(observation=obs, info=info)
        elif item["op"] == "step":
            obs, reward, terminated, truncated, info = env.step(item.get("action"))
            result = dict(observation=obs, reward=reward, terminated=terminated,
                          truncated=truncated, info=info)
        elif item["op"] == "trace":
            result = env.trace()
        else:
            raise ValueError("Expected reset, step or trace")
        print(canonical(result), file=replies, flush=True)


def main():
    import argparse
    import sys
    from .curriculum import manifest

    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    verify = commands.add_parser("manifest", help="Verify the release lock and print counts and hashes")
    verify.add_argument("--split", choices=SPLITS, default="train")
    playback = commands.add_parser("replay", help="Check all recorded transitions in fresh workers")
    playback.add_argument("files", nargs="+", type=Path)
    convert = commands.add_parser("capture", help="Check a completed paired Pi result and save its RL trace")
    convert.add_argument("result", type=Path)
    convert.add_argument("--out", required=True, type=Path)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--seed", type=int, default=0)
    common.add_argument("--split", choices=SPLITS, default="train")
    common.add_argument("--language", choices=("lean", "python", "rust", "typescript"))
    common.add_argument("--suite")
    common.add_argument("--level", type=int)
    listing = commands.add_parser("list", parents=[common], help="Print one epoch in curriculum order")
    listing.add_argument("--epoch", type=int, default=0)
    server = commands.add_parser("serve", parents=[common], help="JSON lines on stdin and stdout")
    server.add_argument("--arm", choices=("raw", "emend"), default="emend")
    server.add_argument("--max-calls", type=int, default=LONG["max_calls"])
    server.add_argument("--attempts", type=int, default=LONG["attempts"])
    args = parser.parse_args()
    if args.command == "manifest":
        data = manifest(challenge=args.split == "challenge")
        print(json.dumps(dict(data, release=release(args.split)), indent=2))
    elif args.command == "list":
        release(args.split)
        tasks = select(split=args.split, language=args.language, suite=args.suite, level=args.level)
        for i, task in enumerate(schedule(tasks, args.seed, args.epoch), args.epoch * len(tasks)):
            print(canonical(dict(episode=i, id=task.id, level=task.level, family=task.family)))
    elif args.command == "serve":
        config = vars(args).copy()
        del config["command"]
        with EmendEnv(**config) as env:
            interact(env, sys.stdin, sys.stdout)
    elif args.command == "capture":
        record = capture(args.result)
        with args.out.open("x") as dest:
            print(canonical(record), file=dest)
        print(digest(record))
    elif args.command == "replay":
        for path in args.files:
            record = replay(json.loads(path.read_bytes()))
            print(canonical(dict(id=record["info"]["id"], digest=digest(record),
                                 reward=record["steps"][-1]["reward"], steps=len(record["steps"]))))


if __name__ == "__main__":
    main()
