"""Check built distributions without importing emend from the checkout."""

import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import zipfile

LANGUAGES = {"css", "datalog", "html", "jinja2", "lean", "python", "rust", "sql", "typescript"}
LANGUAGE_RESOURCES = {f"emend/languages/{lang}/config.toml" for lang in LANGUAGES} | {
    "emend/languages/lean/Verify.lean",
    "emend/languages/lean/Premises.lean",
    "emend/languages/lean/premises.py",
    "emend/languages/lean/plugin.py",
    "emend/languages/lean/verification.py",
}

SMOKE = '''
from pathlib import Path
import sys
import emend
from emend.pi import main as run_pi
from emend.language_registry import load_config
from emend.duplicate import query_duplicates

assert Path(emend.__file__).resolve().parent == Path(sys.argv[1]) / "emend"
assert callable(run_pi)
for language in sys.argv[2:]:
    assert load_config(language)["language"]["name"] == language
from emend.language_plugins import load_plugin
from emend.transform import find_pattern
assert load_plugin("lean").compiler_references is not None
assert load_plugin("lean").edit_verifier is not None
assert (Path(emend.__file__).parent / "languages/lean/Verify.lean").is_file()
Path("Demo.lean").write_text("theorem t : True := by trivial")
assert find_pattern("theorem $N : $T := $P", "Demo.lean")[0].captures["N"] == "t"
source = "def compute(value):\\n    a = value + 17\\n    b = a * 23\\n    c = b - 41\\n    d = c / 7\\n    return d\\n"
for name in ("one.py", "two.py"):
    Path(name).write_text(source)
for mode in ("exact", "sequence"):
    assert query_duplicates(".", mode=mode)
'''


def _check_wheel(wheel_path, extract_dir):
    with zipfile.ZipFile(wheel_path) as archive:
        missing = LANGUAGE_RESOURCES - set(archive.namelist())
        assert not missing, f"wheel missing language resources: {missing}"
        archive.extractall(extract_dir)
    project_dir = extract_dir / "project"
    project_dir.mkdir()
    subprocess.run(
        [sys.executable, "-c", SMOKE, str(extract_dir), *sorted(LANGUAGES)],
        cwd=project_dir, env={**os.environ, "PYTHONPATH": str(extract_dir)}, check=True,
    )


def main(wheel, sdist):
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        _check_wheel(wheel, root / "wheel")
        with tarfile.open(sdist) as archive:
            names = archive.getnames()
            prefix = names[0].split("/")[0]
            missing = {f"{prefix}/src/{resource}" for resource in LANGUAGE_RESOURCES} - set(names)
            assert not missing, f"sdist missing language resources: {missing}"
            archive.extractall(root / "sdist", filter="data")
        source = root / "sdist" / prefix
        # Reused Cargo targets can hide missing include_str! inputs when tarball
        # timestamps are older than existing build artifacts.
        (source / "rust/src/scope.rs").touch()
        rebuilt_dir = root / "rebuilt"
        subprocess.run(
            [sys.executable, "-m", "maturin", "build", "--interpreter", sys.executable,
             "--out", str(rebuilt_dir)], cwd=source, check=True,
        )
        rebuilt_wheels = list(rebuilt_dir.glob("*.whl"))
        assert len(rebuilt_wheels) == 1, f"expected one rebuilt wheel, found {rebuilt_wheels}"
        _check_wheel(rebuilt_wheels[0], root / "rebuilt-wheel")


if __name__ == "__main__":
    main(*sys.argv[1:])
