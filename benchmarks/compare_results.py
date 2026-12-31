"""Audit and summarize Pi comparisons and editing probes without sampling the model."""
import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
import gzip
from hashlib import sha256
import json
from pathlib import Path
import random
from statistics import median

from benchmarks.agent.curriculum import digest, index_for, release
from benchmarks.agent.run import LONG, sha, system, task_prompt
from benchmarks.compare_mcp import ARMS, REMINDER, TOKENS, choose, effort, schedule, validate_meter

METRICS = (*TOKENS, "reasoning", "total_tokens", "turns", "reported_turns", "provider_levels",
           "seconds", "status", "verified")
STATUSES = {"ok", "call_limit", "output_limit", "timeout"}


def _check_reminder(row):
    proofs = [(i, a) for i, a in enumerate(row["actions"]) if a["name"] == "prove" and a["error"] is False]
    rejected = [i for i, a in proofs if a.get("rejected") is True]
    if "reminder" not in row:
        # A normal Lean completion without proof-stop metering was voluntary.
        if rejected and row["status"] == "ok" and "proof_stop_requests" not in row:
            raise ValueError("Missing proof reminder")
        return
    prefix = row["reminder"]
    bounds = dict(calls=len(row["actions"]) + 1, turns=row["turns"], total_tokens=row["total_tokens"])
    if (not isinstance(prefix, dict) or prefix.keys() != bounds.keys()
            or any(type(prefix[k]) is not int or not 0 < prefix[k] < n for k, n in bounds.items())
            or prefix["turns"] < 2):
        raise ValueError("Invalid reminder prefix")
    before = sum(i < prefix["calls"] for i in rejected)
    accepted = [i for i, a in proofs if a["feedback"] == digest("VERIFIED")]
    if not 0 < before < LONG["attempts"] or any(i < prefix["calls"] for i in accepted):
        raise ValueError("Proof reminder without an open, rejected proof")
    if bool(accepted) != row["verified"]:
        raise ValueError("Proof reminder outcome disagrees with verification")


def _check_sandbox(row, no_guardian):
    # Only a launch failure before a session starts can lack the opt-out marker.
    if "no_guardian" not in row and row["status"] == "error" and not row.get("session") and not row.get("turns"):
        return
    if row.get("no_guardian") is not no_guardian:
        raise ValueError("Different Pi sandbox settings")


def validate(records, plan, thinking, retries=None, *, reminder=False, no_guardian=None):
    """Match against the original order, including discarded sessions and every retry."""
    records = iter(records)
    seen = set()
    active, excluded = [], []
    for spec in plan:
        attempt = 0
        while True:
            pair = next(records, None)
            if (not pair or (retries is not None and attempt > retries)
                    or pair["id"] != spec["id"] or pair["order"] != spec["order"]
                    or pair["attempt"] != attempt or any(a not in pair for a in ARMS)):
                raise ValueError(f"Missing, repeated or out-of-order pair for {spec['id']}")
            failed = False
            for arm in ARMS:
                row = pair[arm]
                session = row["session"]
                if session:
                    if session in seen:
                        raise ValueError("Repeated Pi session")
                    seen.add(session)
                _check_sandbox(row, no_guardian)
                for i, action in enumerate(row.get("actions", []), 1):
                    if "client_interruption" in action and (
                            no_guardian or action["client_interruption"] != "review_unavailable"
                            or action.get("error") is not True or "arguments" in action or not action.get("feedback")
                            or i != len(row["actions"]) or row["verified"]):
                        raise ValueError(f"Invalid client interruption for {spec['id']} at call {i}")
                if row["status"] == "error":
                    failed = True
                    continue
                if not session or row["status"] not in STATUSES or type(row["verified"]) is not bool:
                    raise ValueError(f"Invalid outcome for {spec['id']}")
                validate_meter(row, effort(thinking, arm))
                if reminder and arm == "after" and spec["id"].startswith("lean/"):
                    _check_reminder(row)
                elif "reminder" in row:
                    raise ValueError("Unexpected proof reminder")
                if "proof_stop_requests" in row:
                    if (not spec["id"].startswith("lean/") or row["status"] != "ok"
                            or not any(a["name"] == "prove" and a["error"] is False for a in row["actions"])):
                        raise ValueError("Proof termination without a completed proof submission")
            if not failed:
                active.append(pair)
                break
            excluded.append(pair)
            attempt += 1
    if next(records, None) is not None:
        raise ValueError("Unexpected extra pair")
    return active, excluded


def _savings(a, b):
    return round(100 * (a - b) / a, 2) if a else None


def summarize(rows):
    """Use total provider tokens including cache hits. Keep all budget-limited failures."""
    both = [p for p in rows if all(p[a]["verified"] for a in ARMS)]
    result = {"pairs": len(rows), "both": len(both)}
    for arm in ARMS:
        values = [p[arm] for p in rows]
        actions = [action for v in values for action in v["actions"]]
        result[arm] = dict(
            solved=sum(v["verified"] for v in values),
            proof_stops=sum("proof_stop_requests" in v for v in values),
            calls=len(actions),
            tools=dict(Counter(a["name"] for a in actions)),
            tool_errors=dict(Counter(a["name"] for a in actions if a["error"])),
            sessions_with_tool_errors=sum(any(a["error"] for a in v["actions"]) for v in values),
            unanswered_calls=sum(a["error"] is None for a in actions),
            rejected_proofs=sum(a.get("rejected", False) for a in actions),
            common_tokens=sum(p[arm]["total_tokens"] for p in both),
            statuses=dict(Counter(v["status"] for v in values)),
            **{k: sum(v[k] for v in values) for k in (*TOKENS, "turns", "total_tokens", "reasoning")},
        )
        # Charge all retained attempts, including failures, to the solved set.
        stats = result[arm]
        stats["tokens_per_solve"] = (round(stats["total_tokens"] / stats["solved"], 2)
                                     if stats["solved"] else None)
    a, b = result["before"], result["after"]
    result.update(
        wins=b["solved"] - len(both), losses=a["solved"] - len(both),
        savings_pct=_savings(a["total_tokens"], b["total_tokens"]),
        common_savings_pct=_savings(a["common_tokens"], b["common_tokens"]),
        fewer=sum(p["before"]["total_tokens"] > p["after"]["total_tokens"] for p in rows),
        common_fewer=sum(p["before"]["total_tokens"] > p["after"]["total_tokens"] for p in both),
        median_saved=median(p["before"]["total_tokens"] - p["after"]["total_tokens"] for p in rows),
    )
    return result


def intervals(rows, families, draws=10000):
    """Resample clusters of related tasks and translations, preserving each task pair."""
    totals = defaultdict(lambda: [0, 0, 0, 0, 0, 0])
    for p in rows:
        a, b = p["before"], p["after"]
        t = totals[families[p["id"]]]
        t[0] += a["total_tokens"]
        t[1] += b["total_tokens"]
        t[2] += b["verified"] - a["verified"]
        t[3] += 1
        if a["verified"] and b["verified"]:
            t[4] += a["total_tokens"]
            t[5] += b["total_tokens"]
    clusters = [totals[k] for k in sorted(totals)]
    rng = random.Random(8817)
    tokens, gain, common = [], [], []
    for _ in range(draws):
        a, b, delta, n, ca, cb = map(sum, zip(*rng.choices(clusters, k=len(clusters))))
        if a:
            tokens.append(_savings(a, b))
        gain.append(round(100 * delta / n, 2))
        if ca:
            common.append(_savings(ca, cb))

    def bounds(xs):
        if not xs:
            return None
        xs.sort()
        return [xs[int(q * (len(xs) - 1))] for q in (0.025, 0.975)]

    return dict(families=len(clusters), savings_pct=bounds(tokens), solve_delta_pp=bounds(gain),
                common_savings_pct=bounds(common))


def read_trial(path, task, arm, header):
    """Validate against this checkout's curriculum, discard Pi messages and local paths."""
    manifest = json.loads((path / "manifest.json").read_bytes())
    environment = header.get("environments", {}).get(arm, "emend")
    row = json.loads((path / f"{task.name}-{environment}/result.json").read_bytes())
    index = index_for(task)
    expected = {k: header[k] for k in ("model", "budget", "release", "seed")}
    expected.update(thinking=effort(header["thinking"], arm), jobs=1,
                    schedule=[[task.name, environment]], suite=task.suite,
                    index_sha256=sha256(index.read_bytes()).hexdigest() if index else None)
    runtime = manifest.pop("runtime")
    if manifest != expected or runtime.pop("implementation") != header["implementations"][arm]:
        raise ValueError(f"Unmatched worker for {task.id} {arm}")
    key = "lean-project" if task.language == "lean" and not task.mathlib_only else task.language
    if runtime != header["runtimes"].setdefault(key, runtime):
        raise ValueError(f"Different runtime for {key}")
    presentation = row.get("presentation", "inline" if "prompt_hash" in row else "read")
    fields = dict(language=task.language, split=task.split, task=task.name, family=task.family,
                  arm=environment, start=sha(task.files), task_hash=sha([task.prompt, task.tests]),
                  system=system(task, header["budget"], presentation=presentation), budget=header["budget"],
                  thinking=expected["thinking"])
    if presentation != "read":
        fields["prompt_hash"] = sha(task_prompt(task, environment))
    if header.setdefault("presentation", {}).setdefault(arm, presentation) != presentation:
        raise ValueError(f"Changed starter presentation in {arm}")
    _check_sandbox(row, header.get("no_guardian"))
    if row["status"] != "error":
        fields["model"] = header["model"]
    if any(row.get(k) != v for k, v in fields.items()):
        raise ValueError(f"Task, model or prompt changed for {task.id} {arm}")

    saved = {k: row.get(k) for k in METRICS}
    if row.get("no_guardian"):
        saved["no_guardian"] = True
    saved["session"] = digest(row["session"]) if row.get("session") else None
    if row["status"] == "error":
        saved["model_mismatch"] = row.get("model") != header["model"]
        return saved
    actions = []
    for call in row["calls"]:
        if not call["tool"].startswith("mcp__emend__"):
            raise ValueError(f"Unexpected tool for {task.id}")
        action = dict(name=call["tool"].removeprefix("mcp__emend__"),
                      arguments=call["args"], error=call.get("error"),
                      feedback=digest(call["result"]) if "result" in call else None)
        result = call.get("result", "")
        if call.get("error") and result.startswith("Guardian "):
            if header.get("no_guardian"):
                raise ValueError("Unexpected Guardian event on an opt-out run")
            if not result.startswith(f"Guardian could not review this {call['tool']} call, so it was blocked:"):
                raise ValueError(f"Unclassified client rejection for {task.id}")
            # An unavailable review service stops the call before dispatch.
            # Preserve its cost and error digest without exporting an executable action.
            del action["arguments"]
            action["client_interruption"] = "review_unavailable"
        elif call["tool"] == "mcp__emend__prove" and result.startswith("Rejected"):
            action["rejected"] = True
        actions.append(action)
    saved["actions"] = actions
    if row.get("continuations"):
        if len(row["continuations"]) != 1:
            raise ValueError(f"Multiple continuations for {task.id}")
        saved["reminder"] = row["continuations"][0]
    if "proof_stop_requests" in row:
        if not any(c.get("error") is False and c["tool"] == "mcp__emend__prove"
                   and (c["result"] == "VERIFIED" or c["result"].startswith("Rejected. 0 attempts left."))
                   for c in row["calls"]):
            raise ValueError(f"Unconfirmed proof termination for {task.id}")
        saved["proof_stop_requests"] = row["proof_stop_requests"]
    final = task.files.copy()
    if task.language == "lean":
        accepted = [(i, c["args"]["proof"]) for i, c in enumerate(row["calls"], 1)
                    if c["tool"] == "mcp__emend__prove" and c.get("error") is False
                    and c.get("result") == "VERIFIED"]
        if next(iter(accepted), (None, None)) != (row["first_success"], row["proof"]):
            raise ValueError(f"Unmatched proof for {task.id}")
        saved["submission"] = row["proof"]
    else:
        target = json.loads(task.tests)["file"]
        saved["submission"] = final[target] = row["files"][target]
        if final != row["files"]:
            raise ValueError(f"Modified files outside the submission in {task.id}")
    if sha(final) != row["end"]:
        raise ValueError(f"Final workspace mismatch for {task.id}")
    return saved


def _inputs(header):
    if release(*header["splits"]) != header["release"] or header["budget"] != LONG:
        raise ValueError("Different curriculum or budget")
    if "environments" in header and header["environments"] != {"before": "raw", "after": "emend"}:
        raise ValueError("Unknown environment assignment")
    tasks = {t.id: t for t in choose(header["splits"], header["seed"], **header.get("selection", {}))}
    if "no_guardian" in header and header["no_guardian"] is not True:
        raise ValueError("Invalid Pi sandbox settings")
    plan = schedule(tasks.values(), header["seed"], task_ids=header.get("task_ids"))
    tasks = {p["id"]: tasks[p["id"]] for p in plan}
    if "after_reminder" in header and (any(t.language != "lean" for t in tasks.values())
            or header["after_reminder"] != sha256(REMINDER.read_bytes()).hexdigest()):
        raise ValueError("Different reminder policy or non-Lean task")
    if digest(plan) != header["schedule_hash"]:
        raise ValueError("Different task assignment")
    return tasks, plan


def export(root, destination):
    """Export a complete, checksummed archive. Never publish the raw Pi logs."""
    header = json.loads((root / "protocol.json").read_bytes())
    plan = header.pop("schedule")
    header.setdefault("splits", sorted({p["split"] for p in plan}))
    header.update(schedule_hash=digest(plan), runtimes={})
    tasks, plan = _inputs(header)
    if {int(p.name) for p in root.iterdir() if p.is_dir()} != set(range(len(plan))):
        raise ValueError("Missing or extra pair directories")
    records = []
    for i, spec in enumerate(plan):
        directory = root / str(i)
        folders = sorted(directory.iterdir(), key=lambda p: int(p.name))
        if not folders:
            raise ValueError(f"No pair for {spec['id']}")
        for attempt, folder in enumerate(folders):
            status = json.loads((folder / "status.json").read_bytes())
            if folder.name != str(attempt) or list(status) != spec["order"]:
                raise ValueError(f"Unmatched order in {folder}")
            pair = dict(id=spec["id"], order=spec["order"], attempt=attempt)
            for arm in spec["order"]:
                row = read_trial(folder / arm, tasks[spec["id"]], arm, header)
                if status[arm] != row["status"]:
                    raise ValueError(f"Changed outcome in {folder}")
                pair[arm] = row
            records.append(pair)
    validate(records, plan, header["thinking"], header.get("retries"),
             reminder="after_reminder" in header, no_guardian=header.get("no_guardian"))
    header["records_hash"] = digest(records)
    # Pi echoes arguments in the model's field order on validation errors.
    # Sorting their keys would change that feedback during offline replay.
    data = "".join(json.dumps(x, ensure_ascii=False, separators=(",", ":")) + "\n"
                   for x in [header, *records])
    with destination.open("xb") as stream:
        stream.write(gzip.compress(data.encode(), mtime=0))


def load(path):
    header, *records = map(json.loads, gzip.decompress(path.read_bytes()).splitlines())
    if header["records_hash"] != digest(records):
        raise ValueError("Changed results archive")
    tasks, plan = _inputs(header)
    rows, excluded = validate(records, plan, header["thinking"], header.get("retries"),
                              reminder="after_reminder" in header, no_guardian=header.get("no_guardian"))
    return header, tasks, rows, excluded


def _sessions(rows):
    return (pair[arm]["session"] for pair in rows for arm in ARMS)


def _unique(sessions):
    seen = set()
    for session in sessions:
        if not session or session in seen:
            raise ValueError("Missing or repeated Pi session across studies")
        seen.add(session)
    return len(seen)


def session_count(studies):
    """Check for contamination across study directories, including superseded attempts."""
    return _unique(s for _, _, active, excluded in studies for s in _sessions(active + excluded))


def _probe_summary(header, rows):
    from benchmarks.mcp_examples import check_cases, settings
    from emend.pi import DEFAULT_MODEL

    if "plan" in header:
        from emend.language_registry import detect_language

        suite, thinking = settings(header)
        misses = check_cases(rows, thinking, suite=suite)
        by_language = defaultdict(Counter)
        for row in rows:
            totals = by_language[detect_language(row["name"])]
            totals["sessions"] += 1
            totals["exact_edits"] += (row["scope"], row["name"]) not in misses
            totals["total_tokens"] += row["total_tokens"]
        result = dict(suite=suite, thinking=thinking, exact_edits=len(rows) - len(misses), misses=misses,
                      calls=sum(len(row["calls"]) for row in rows), by_language=dict(by_language))
        if all("mixed_edits" in row for row in rows):
            result["mixed_edits"] = sum(row["mixed_edits"] for row in rows)
    else:
        # Multi-file and proof probes record complete fixtures and action arguments.
        if not rows or len(rows) != header["cases"] or digest(rows) != header["records_hash"]:
            raise ValueError("Changed project probes")
        for row in rows:
            if row["model"] != DEFAULT_MODEL or row["status"] != "ok":
                raise ValueError("Unexpected model or incomplete project probe")
            validate_meter(row, "off")
        result = dict(suite="projects", thinking="off", calls=sum(len(row["actions"]) for row in rows))
    return dict(result, sessions=len(rows), total_tokens=sum(row["total_tokens"] for row in rows))


def audit_directory(directory):
    """Check all retained and superseded pairs and all separate project probes together."""
    archives = {}
    sessions = []
    for path in sorted(directory.glob("*.jsonl.gz")):
        header, _, active, excluded = load(path)
        sessions.extend(_sessions(active + excluded))
        archives[path.name] = dict(summarize(active), thinking=header["thinking"], excluded_pairs=len(excluded))
    for path in sorted(directory.glob("*.jsonl")):
        header, *rows = map(json.loads, path.read_bytes().splitlines())
        archives[path.name] = _probe_summary(header, rows)
        sessions.extend(row["session"] for row in rows)
    if not archives:
        raise ValueError(f"No archives found in {directory}")
    return dict(unique_sessions=_unique(sessions), archives=archives)


def verified_by_call(trials):
    """Count observed prefixes of long Lean sessions, including failed calls."""
    success = digest("VERIFIED")
    first = []
    for row in trials:
        accepted = ((i, a["arguments"]["proof"]) for i, a in enumerate(row["actions"], 1)
                    if a["name"] == "prove" and a["error"] is False and a["feedback"] == success)
        call, proof = next(accepted, (None, None))
        if (call is not None) != row["verified"] or proof != row["submission"]:
            raise ValueError("Lean proof does not match the first verified submission")
        if call is not None:
            first.append(call)
    return {str(k): sum(i <= k for i in first) for k in (1, 4, 8, 16, 32, LONG["max_calls"])}


def retry_sensitivity(rows, excluded):
    """Show both the observed cost of replacing pairs and the no-retry score."""
    attempts = rows + excluded
    first = [p for p in attempts if p["attempt"] == 0]
    solved = {a: sum(p[a]["status"] != "error" and p[a]["verified"] for p in first) for a in ARMS}
    tokens = {a: sum(p[a]["total_tokens"] or 0 for p in attempts) for a in ARMS}
    return dict(replaced_tasks=len({p["id"] for p in excluded}), first_solved=solved,
                all_recorded_tokens=tokens,
                all_recorded_savings_pct=_savings(tokens["before"], tokens["after"]))


def reminder_summary(rows):
    """Count proofs recovered in the original session and tokens spent past the first stop."""
    trials = [p["after"] for p in rows if "reminder" in p["after"]]
    return dict(continued=len(trials), recovered=sum(t["verified"] for t in trials),
                extra_tokens=sum(t["total_tokens"] - t["reminder"]["total_tokens"] for t in trials))


def report(header, tasks, rows, excluded):
    groups = defaultdict(list)
    families = {}
    for pair in rows:
        task = tasks[pair["id"]]
        # Group translations and parameter variants, including across languages.
        families[task.id] = task.suite, task.family
        for name in (task.language, task.split, f"{task.language}/{task.suite}",
                     f"{task.split}/{task.language}", f"{task.split}/{task.language}/{task.suite}"):
            groups[name].append(pair)
        if task.language == "lean":
            groups["mathlib" if task.mathlib_only else "lean-project"].append(pair)
        else:
            groups["programs"].append(pair)
            whole_program = json.loads(task.files["public.json"]).get("kind") == "stdio"
            groups["stdio" if whole_program else "file"].append(pair)
    # Keep primary scores intact. Show the effect of omitting the entire
    # affected pair, including its uninterrupted partner.
    uninterrupted = [p for p in rows if not any(
        a.get("client_interruption") for arm in ARMS for a in p[arm]["actions"]
    )]
    if 0 < len(uninterrupted) < len(rows):
        groups["uninterrupted"] = uninterrupted
    summaries = {k: summarize(v) for k, v in sorted(groups.items())}
    for name, pairs in groups.items():
        if name in ("lean", "mathlib", "lean-project"):
            for arm in ARMS:
                summaries[name][arm]["verified_by_call"] = verified_by_call(p[arm] for p in pairs)
        if "/" not in name:
            summaries[name]["ci95"] = intervals(pairs, families)
    result = dict(model=header["model"], thinking=header["thinking"], release=header["release"],
                **{k: header[k] for k in ("no_guardian", "task_ids") if k in header},
                interrupted_pairs=len(rows) - len(uninterrupted),
                environments=header.get("environments", dict.fromkeys(ARMS, "emend")),
                excluded_pairs=len(excluded), all=summarize(rows), ci95=intervals(rows, families),
                discarded_tokens={a: sum(p[a]["total_tokens"] or 0 for p in excluded) for a in ARMS},
                retry_sensitivity=retry_sensitivity(rows, excluded),
                groups=summaries)
    if "after_reminder" in header:
        result["reminder"] = reminder_summary(rows)
    return result


def regrade(tasks, rows, jobs, environments):
    """Use an independent grader on public submissions and rejected Lean candidates."""
    from benchmarks.agent.results import regrade as grade
    def check(item):
        task, v, environment = item
        if task.language != "lean" and v["status"] != "ok":
            if v["verified"]:
                raise ValueError("Budget-limited programming episode received credit")
            return 0, 0
        rejected = [a["arguments"]["proof"] for a in v["actions"]
                    if a.get("rejected") and a.get("error") is False]
        grade(task, dict(arm=environment, budget=LONG, rejected=rejected,
                         submission=v["submission"], verified=v["verified"]))
        return 1, len(rejected)

    work = [(tasks[p["id"]], p[a], environments[a]) for p in rows for a in ARMS]
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        checked, rejected = zip(*pool.map(check, work))
    return dict(grades=sum(checked), budget_failures=len(work)-sum(checked), rejected=sum(rejected))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="One paired archive or a directory of paired and probe archives")
    parser.add_argument("--export", type=Path, help="Create the archive from the raw study directory")
    parser.add_argument("--regrade", action="store_true", help="Run the isolated graders offline")
    parser.add_argument("--jobs", type=int, default=2)
    parser.add_argument("--disjoint-with", nargs="+", type=Path, default=[],
                        help="Check that no Pi session was reused across these archives")
    args = parser.parse_args()
    if args.archive.is_dir():
        if args.export or args.regrade or args.disjoint_with:
            parser.error("Use a single paired archive with --export, --regrade or --disjoint-with")
        print(json.dumps(audit_directory(args.archive), indent=2, sort_keys=True))
        return
    if args.export:
        export(args.export, args.archive)
    header, tasks, rows, excluded = load(args.archive)
    result = report(header, tasks, rows, excluded)
    if args.disjoint_with:
        studies = [(header, tasks, rows, excluded), *map(load, args.disjoint_with)]
        result["unique_sessions"] = session_count(studies)
    if args.regrade:
        result["audit"] = regrade(tasks, rows, args.jobs, result["environments"])
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
