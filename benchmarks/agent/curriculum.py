"""The versioned curriculum. Selection is explicit and independent of RNG state."""
from collections import Counter
from dataclasses import asdict, replace
from functools import lru_cache
from hashlib import sha256
import json
from pathlib import Path

from .programs import programs, SUFFIX
from .public_data import DATA, canonical, read_rows
from .tasks import TASKS, public_lean, workbook
from .training import code_training

VERSION = 1
LOCK = DATA / "curriculum.lock.json"
BASE_SPLITS = ("train", "dev", "test")
SPLITS = (*BASE_SPLITS, "challenge")


def digest(obj):
    return sha256(canonical(obj).encode()).hexdigest()


def index_for(task):
    if task.language == "lean":
        suite = "checkpoints" if task.suite in {"practice", "standalone"} else task.suite
        return DATA / "signatures" / (suite + ".jsonl")
    return None


def _base():
    records = [*TASKS, *workbook("Routes"), *workbook("Transfers"), *workbook("Bridges")]
    for dataset in ("tbe", "workbook", "practice", "standalone"):
        suite = "checkpoints" if dataset == "tbe" else dataset
        records.extend(public_lean(row, suite) for row in read_rows(dataset))
    for language in SUFFIX:
        records.extend(programs(language))
        records.extend(code_training(language))
    return tuple(records)


@lru_cache(maxsize=2)
def _all(challenge):
    if challenge:
        from .challenge import tasks
        records = tuple(tasks())
    else:
        records = _base()
    if len({t.id for t in records}) != len(records):
        raise ValueError("Duplicate task id")
    return records


def select(*, split="train", language=None, suite=None, level=None):
    """Controller objects include private tests. Hand only observations to a policy."""
    matches = [replace(t, files=t.files.copy()) for t in _all(split == "challenge") if t.split == split
               and (language is None or t.language == language)
               and (suite is None or t.suite == suite)
               and (level is None or t.level == level)]
    if not matches:
        raise ValueError("No matching curriculum tasks for this split and filters")
    return matches


def schedule(tasks, seed, epoch=0):
    """Stable difficulty stages, seeded permutation within each stage."""
    if type(seed) is not int or type(epoch) is not int or epoch < 0:
        raise ValueError("Expected integer seed and nonnegative epoch")
    return sorted(tasks, key=lambda t: (t.level, digest([VERSION, seed, epoch, t.id]), t.id))


def manifest(*, challenge=False):
    """Lock the actual starter, prompt, graders and examples, including held-out rows."""
    rows = sorted(_all(challenge), key=lambda t: t.id)
    counts = Counter("/".join((t.split, t.language, t.suite)) for t in rows)
    if challenge:
        from .challenge import THEOREMS
        files = [THEOREMS, DATA / "signatures/checkpoints.jsonl"]
        root = DATA.parent
    else:
        files = [p for p in sorted(DATA.rglob("*")) if p.suffix in {".jsonl", ".ids", ".yaml"}]
        root = DATA
    return {
        "version": VERSION,
        "counts": dict(sorted(counts.items())),
        "tasks_sha256": digest([asdict(t) for t in rows]),
        "data": {str(p.relative_to(root)): sha256(p.read_bytes()).hexdigest() for p in files},
    }


def release(*splits):
    """The original train, dev and test splits share one immutable release."""
    if set(splits).difference(SPLITS):
        raise ValueError("Unknown curriculum split")
    if "challenge" in splits and len(splits) != 1:
        raise ValueError("Run the challenge as a separate comparison")
    return _release("challenge" in splits)


def _lock(challenge):
    if challenge:
        from .challenge import LOCK as challenge_lock
        return challenge_lock
    return LOCK


@lru_cache(maxsize=2)
def _release(challenge):
    actual = manifest(challenge=challenge)
    if actual != json.loads(_lock(challenge).read_bytes()):
        raise ValueError("Curriculum changed. Restore the release or rebuild and review the lock.")
    return digest(actual)


def write_lock(path: Path | None = None, *, challenge=False):
    path = path or _lock(challenge)
    path.write_text(json.dumps(manifest(challenge=challenge), indent=2, sort_keys=True) + "\n")
