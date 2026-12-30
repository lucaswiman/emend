"""A separate challenge release. No change to the original gym or its assignments."""
from dataclasses import replace
import json
from pathlib import Path

from ..programs import SUFFIX
from ..tasks import public_lean
from .clients import clients

THEOREMS = Path(__file__).with_name("theorems.jsonl")
LOCK = Path(__file__).with_name("curriculum.lock.json")


def theorem_rows():
    return [json.loads(line) for line in THEOREMS.read_bytes().splitlines()]


def tasks():
    for row in theorem_rows():
        yield replace(public_lean(row, "standalone"), split="challenge")
    for lang in SUFFIX:
        yield from clients(lang)
