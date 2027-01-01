"""Tests for the batch refactoring command."""

import json
import pytest
import yaml
from pathlib import Path
from typer.testing import CliRunner

from emend.cli import app

runner = CliRunner()


@pytest.mark.parametrize("fail", [False, True])
def test_batch_composes_snapshot_before_publication(tmp_path, fail):
    source, consumer = tmp_path / "api.py", tmp_path / "consumer.py"
    originals = {source: "def old():\n    def unused():\n        return 0\n    return 1\n",
                 consumer: "from api import old\nvalue = old()\n"}
    for path, content in originals.items():
        path.write_text(content)
    operations = [
        {"rename": {"selector": f"{source}::old", "to": "middle"}},
        {"edit": {"selector": f"{source}::middle[returns]", "value": "int"}},
        {"rename": {"selector": f"{source}::middle.unused", "to": "discard"}},
        {"remove": {"selector": f"{source}::middle.discard"}},
        {"add": {"selector": f"{source}::middle[params]", "value": "temporary: int"}},
        {"remove": {"selector": f"{source}::middle[params][temporary]"}},
        {"replace": {"path": str(source), "pattern": "return 1", "replacement": "return 2"}},
        {"rename": {"selector": f"{source}::middle", "to": "final"}},
    ]
    if fail:
        operations.append({"edit": {"selector": f"{source}::missing[returns]", "value": "str"}})
    ops_file = tmp_path / "ops.json"
    ops_file.write_text(json.dumps({"operations": operations}))
    preview = runner.invoke(app, ["batch", str(ops_file)])
    assert (preview.exit_code != 0) == fail, preview.output
    assert {path: path.read_text() for path in originals} == originals
    applied = runner.invoke(app, ["batch", str(ops_file), "--apply"])
    assert (applied.exit_code != 0) == fail, applied.output
    if fail:
        assert {path: path.read_text() for path in originals} == originals
    else:
        assert source.read_text() == "def final() -> int:\n    return 2\n"
        assert consumer.read_text() == "from api import final\nvalue = final()\n"
        assert preview.output.split("\n\nRun with")[0].rstrip() == applied.output.rstrip()


def test_batch_rejects_invalid_edit_in_already_broken_file(tmp_path):
    path = tmp_path / "bad.py"
    source = "def f() -> int:\n    return 1\n\nincomplete =\n"
    path.write_text(source)
    ops = tmp_path / "ops.json"
    ops.write_text(json.dumps({"operations": [
        {"edit": {"selector": f"{path}::f[returns]", "value": ")"}},
    ]}))
    result = runner.invoke(app, ["edit", "batch", str(ops), "--apply"])
    assert result.exit_code == 2, result.output
    assert path.read_text() == source


@pytest.mark.parametrize("replacement", [b"x = 3\n", b"x = 1\r\n"])
def test_edit_session_rejects_changed_snapshot(tmp_path, replacement):
    from emend.edit_session import EditSession, read_source, write_source

    source = tmp_path / "source.py"
    source.write_text("x = 1\n")
    with EditSession() as session:
        assert read_source(source) == "x = 1\n"
        write_source(source, "x = 2\n")
        assert source.read_text() == "x = 1\n"
        assert read_source(source) == "x = 2\n"
        with pytest.raises(ValueError, match="Source changed"):
            write_source(source, "x = 4\n", original="x = 1\n")
        assert read_source(source) == "x = 2\n"
        source.write_bytes(replacement)  # Another writer, outside the session.
        with pytest.raises(ValueError, match="Source changed"):
            session.publish(True)
    assert source.read_bytes() == replacement


def test_failed_save_never_rolls_back_over_an_intervening_edit(tmp_path, monkeypatch):
    from emend import edit_session

    first, second = tmp_path / "first.py", tmp_path / "second.py"
    for path in (first, second):
        path.write_bytes(b"x = 1")
    publish = edit_session.publish_verified_source

    def concurrent_edit(path, before, after):
        if path == second:
            first.write_bytes(b"x = 3")
            raise OSError("disk full")
        publish(path, before, after)

    monkeypatch.setattr(edit_session, "publish_verified_source", concurrent_edit)
    with pytest.raises(ValueError, match="disk full.*Could not restore.*first.py"):
        edit_session.publish_changes({p: (b"x = 1", b"x = 2") for p in (first, second)})
    assert first.read_bytes() == b"x = 3"
    assert second.read_bytes() == b"x = 1"


class TestBatchJSON:
    """Tests for batch command with JSON input."""

    def test_batch_rename_dry_run(self, tmp_path):
        """Batch rename in dry-run mode shows diff without modifying."""
        test_file = tmp_path / "api.py"
        original = "def get_user():\n    return 'alice'\n"
        test_file.write_text(original)

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "edit": {
                        "selector": f"{test_file}::get_user[returns]",
                        "value": "str"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code == 0
        # Dry-run: file not modified
        assert test_file.read_text() == original
        # Should show diff
        assert "-> str" in result.stdout or "str" in result.stdout

    @pytest.mark.parametrize("suffix", ["py", "rs"])
    def test_batch_edit_apply(self, tmp_path, suffix):
        """Batch edit with --apply modifies file."""
        test_file = tmp_path / f"api.{suffix}"
        test_file.write_text("def get_user() -> int:\n    return 1\n")

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "edit": {
                        "selector": f"{test_file}::get_user[returns]",
                        "value": "str"
                    }
                }
            ]
        }))

        args = ["batch", str(ops_file), "--apply"]
        if suffix != "py":
            args = ["-L", "python", *args]
        result = runner.invoke(app, args)

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "-> str:" in content

    def test_batch_add_operation(self, tmp_path):
        """Batch add a parameter."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def get_user(user_id: int):\n    pass\n")

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "add": {
                        "selector": f"{test_file}::get_user[params]",
                        "value": "timeout: float = 30.0"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "timeout: float = 30.0" in content
        assert "user_id: int" in content

    def test_batch_remove_operation(self, tmp_path):
        """Batch remove a parameter."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def get_user(user_id: int, debug: bool = False):\n    pass\n")

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "remove": {
                        "selector": f"{test_file}::get_user[params][debug]"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "debug" not in content
        assert "user_id: int" in content

    @pytest.mark.parametrize("replacement", ["logger.info($X)", ""])
    @pytest.mark.parametrize("suffix", [".json", ".yaml", ".yml", ""])
    def test_batch_replace_operation(self, tmp_path, replacement, suffix):
        """Batch replacement supports deletion and each input format."""
        test_file = tmp_path / "api.py"
        test_file.write_text("print('hello')\nprint('world')\n")

        ops_file = tmp_path / f"ops{suffix}"
        serialize = json.dumps if suffix == ".json" else yaml.safe_dump
        ops_file.write_text(serialize({
            "operations": [
                {
                    "replace": {
                        "pattern": "print($X)",
                        "replacement": replacement,
                        "path": str(test_file)
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        assert test_file.read_text().strip() == (
            "logger.info('hello')\nlogger.info('world')" if replacement else ""
        )

    def test_batch_multiple_operations(self, tmp_path):
        """Batch applies multiple operations in order."""
        test_file = tmp_path / "api.py"
        test_file.write_text(
            "def get_user() -> int:\n"
            "    return 1\n"
        )

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "edit": {
                        "selector": f"{test_file}::get_user[returns]",
                        "value": "str"
                    }
                },
                {
                    "add": {
                        "selector": f"{test_file}::get_user[params]",
                        "value": "user_id: int"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "-> str:" in content
        assert "user_id: int" in content

    def test_batch_nonexistent_ops_file(self, tmp_path):
        """Error when operations file doesn't exist."""
        result = runner.invoke(app, ["batch", str(tmp_path / "nonexistent.json")])

        assert result.exit_code != 0

    def test_batch_invalid_json(self, tmp_path):
        """Error for invalid JSON."""
        ops_file = tmp_path / "ops.json"
        ops_file.write_text("not valid json{}")

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code != 0

    def test_batch_missing_operations_key(self, tmp_path):
        """Error when 'operations' key is missing."""
        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({"wrong_key": []}))

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code != 0

    def test_batch_unknown_operation_type(self, tmp_path):
        """Error for unknown operation type."""
        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {"unknown_op": {"selector": "foo.py::bar"}}
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code != 0

    def test_batch_null_operation_value(self, tmp_path):
        """A null operation value produces a clear error, not a raw AttributeError.

        Regression: ``{"edit": None}`` used to crash with
        ``AttributeError: 'NoneType' object has no attribute 'get'`` surfaced
        as an ugly generic ``Error: AttributeError(...)`` (exit 1).
        """
        ops_file = tmp_path / "ops.yaml"
        ops_file.write_text(
            "operations:\n"
            "  - edit:\n"
        )

        result = runner.invoke(app, ["batch", str(ops_file)])

        # ValueError -> exit 2 (clean validation error), not exit 1 (AttributeError).
        assert result.exit_code == 2
        assert "AttributeError" not in result.output
        assert "Operation #1" in result.output
        assert "edit" in result.output


class TestBatchYAML:
    """Tests for batch command with YAML input."""

    def test_batch_yaml_edit(self, tmp_path):
        """Batch with YAML file."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def get_user() -> int:\n    return 1\n")

        ops_file = tmp_path / "ops.yaml"
        ops_file.write_text(
            "operations:\n"
            "  - edit:\n"
            f"      selector: \"{test_file}::get_user[returns]\"\n"
            "      value: \"str\"\n"
        )

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "-> str:" in content

    def test_batch_yaml_multiple_ops(self, tmp_path):
        """Batch YAML with multiple operations in sequence."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def func(x: int):\n    pass\n")

        ops_file = tmp_path / "ops.yaml"
        ops_file.write_text(
            "operations:\n"
            "  - add:\n"
            f"      selector: \"{test_file}::func[params]\"\n"
            "      value: \"y: str\"\n"
            "  - edit:\n"
            f"      selector: \"{test_file}::func[params][x]\"\n"
            "      value: \"x: float\"\n"
        )

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "x: float" in content
        assert "y: str" in content


class TestBatchDryRun:
    """Tests for batch dry-run behavior."""

    def test_batch_dry_run_shows_diffs(self, tmp_path):
        """Dry-run shows diffs for each operation."""
        test_file = tmp_path / "api.py"
        original = "def func() -> int:\n    pass\n"
        test_file.write_text(original)

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "edit": {
                        "selector": f"{test_file}::func[returns]",
                        "value": "str"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code == 0
        # File should not be modified
        assert test_file.read_text() == original
        # Should show some diff output
        assert result.stdout.strip() != ""

    def test_batch_dry_run_no_changes(self, tmp_path):
        """Dry-run with empty operations list."""
        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({"operations": []}))

        result = runner.invoke(app, ["batch", str(ops_file)])

        assert result.exit_code == 0


class TestBatchAddWithOptions:
    """Tests for batch add with positioning options."""

    def test_batch_add_with_pseudo_class(self, tmp_path):
        """Batch add with pseudo-class selector for keyword-only param."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def func(x: int, *, y: str):\n    pass\n")

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "add": {
                        "selector": f"{test_file}::func[params]:KEYWORD_ONLY",
                        "value": "force: bool = False"
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "force: bool = False" in content

    def test_batch_add_at_position(self, tmp_path):
        """Batch add at specific position."""
        test_file = tmp_path / "api.py"
        test_file.write_text("def func(x: int, z: str):\n    pass\n")

        ops_file = tmp_path / "ops.json"
        ops_file.write_text(json.dumps({
            "operations": [
                {
                    "add": {
                        "selector": f"{test_file}::func[params]",
                        "value": "y: float",
                        "at": 1
                    }
                }
            ]
        }))

        result = runner.invoke(app, ["batch", str(ops_file), "--apply"])

        assert result.exit_code == 0
        content = test_file.read_text()
        assert "y: float" in content
