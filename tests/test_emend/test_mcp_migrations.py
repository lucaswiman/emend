"""End-to-end stdio MCP module rename tests across Python, TypeScript, and Rust."""
import asyncio
import shutil
import subprocess
import sys

import pytest

pytest.importorskip("mcp")
from mcp import Client, StdioServerParameters


@pytest.mark.parametrize("module,files,commands", [
    ("pkg/models.py", {
        "pkg/__init__.py": 'from . import models\n__all__ = ["models"]\n',
        "pkg/models.py": "VALUE = 42\n",
        "app.py": (
            'from pkg import models\nfrom importlib import import_module\n'
            'assert import_module("pkg.models").VALUE == models.VALUE == 42\n'
            'print("models")\n'
        ),
    }, [[sys.executable, "-B", "app.py"]]),
    ("pkg/models.ts", {
        "pkg/models.ts": "export const value = 42;\n",
        "pkg/export.ts": "export { value } from './models';\n",
        "app.ts": (
            "import { value } from './pkg/export';\n"
            "import { value as v } from './pkg/models.js';\n"
            'if (value !== 42 || value !== v) throw Error();\nconsole.log("models");\n'
        ),
    }, [["tsc", "--strict", "--target", "es2022", "--module", "commonjs", "--outDir", "out", "app.ts"],
        ["node", "out/app.js"]]),
    ("models.rs", {
        "models.rs": "pub fn value() -> i32 { 42 }\n",
        "client.rs": "use crate::models as m;\npub fn load() -> i32 { m::value() }\n",
        "main.rs": (
            "mod models;\nmod client;\nuse crate::models::{value, value as v};\n"
            'fn main() { assert_eq!(models::value() + value() + v() + client::load(), 168); println!("models"); }\n'
        ),
    }, [["rustc", "--edition=2021", "main.rs", "-o", "app"], ["./app"]]),
])
def test_renamed_modules_execute_over_stdio(tmp_path, module, files, commands):
    for command in commands:
        if command[0] != "./app" and not shutil.which(command[0]):
            pytest.skip(f"Missing compiler or runtime: {command[0]}")
    root = tmp_path / "project"
    for path, source in files.items():
        file = root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(source.encode())

    def current():
        return {str(p.relative_to(root)): p.read_bytes().decode() for p in root.rglob("*") if p.is_file()}

    async def exercise():
        params = StdioServerParameters(
            command=sys.executable, cwd=str(root),
            args=["-m", "emend.cli", "tool", "mcp", "--profile", "core"],
            env={"EMEND_ANALYSIS_CACHE_DIR": str(tmp_path / "cache")},
        )
        async with Client(params, read_timeout_seconds=60) as client:
            args = dict(operation="rename", selector=module, to="entities")
            preview = await client.call_tool("transform", args)
            assert not preview.is_error and current() == files
            text = "\n".join(c.text for c in preview.content if c.type == "text")
            assert all(path in text for path in files)
            result = await client.call_tool("transform", dict(args, apply=True))
            assert not result.is_error, result.content

    asyncio.run(exercise())
    assert current() == {
        path.replace("models", "entities"): text.replace("models", "entities")
        .replace('print("entities")', 'print("models")')
        .replace('console.log("entities")', 'console.log("models")')
        .replace('println!("entities")', 'println!("models")')
        for path, text in files.items()
    }
    for command in commands:
        completed = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=90)
        assert completed.returncode == 0, completed.stdout + completed.stderr
    assert completed.stdout.strip() == "models"
