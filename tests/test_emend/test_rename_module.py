"""Tests for rename command (module mode)."""
import pytest

from emend.transform.rename_move import move_module, rename_module


@pytest.mark.parametrize("extension", ["css", "dl", "html", "j2", "sql"])
def test_unsupported_module_relocation_is_independent_of_source_text(tmp_path, extension):
    # No candidate contains the old file stem, so validation must precede the scan.
    module = tmp_path / f"theme.{extension}"
    module.touch()
    for operation in (rename_module, move_module):
        for apply in (False, True):
            with pytest.raises(ValueError, match="Module relocation is unsupported"):
                operation(str(module), "other", str(tmp_path), apply=apply)
    assert list(tmp_path.iterdir()) == [module]


def test_rename_updates_module_bindings_without_rewriting_unrelated_strings(tmp_path):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    module = pkg / "models.py"
    module.write_text("VALUE = 1\n")
    consumer = pkg / "consumer.py"
    before = (
        '# café\r\nfrom pkg import models\rfrom . import models as m\n'
        'from importlib import import_module as load\n'
        'result = models.VALUE + m.VALUE + load("pkg.models").VALUE\n'
        '__all__ = ["models", "m"]\nTABLE = "models"\n'
    )
    after = before.replace("models", "entities").replace('TABLE = "entities"', 'TABLE = "models"')
    consumer.write_bytes(before.encode())
    other = pkg / "other.py"
    unrelated = 'from another import models\n__all__ = ["models"]\nTABLE = "models"\n'
    other.write_text(unrelated)

    preview = rename_module(str(module), "entities", str(tmp_path))
    assert str(other) not in preview and str(consumer) in preview
    assert module.exists() and consumer.read_bytes() == before.encode()
    rename_module(str(module), "entities", str(tmp_path), apply=True)
    assert other.read_text() == unrelated
    assert consumer.read_bytes() == after.encode()


def test_top_level_module_rename_only_changes_resolved_bindings_and_loads(tmp_path):
    module = tmp_path / "models.py"
    module.write_text("VALUE = 1\n")
    caller = tmp_path / "app.py"
    caller.write_text(
        'import models as m\nfrom models import VALUE\n'
        'name = "models"\nlabel = "our models"\n'
        'result = __import__("models").VALUE + m.VALUE + VALUE\n'
    )
    rename_module(str(module), "data", str(tmp_path), apply=True)
    assert caller.read_text() == (
        'import data as m\nfrom data import VALUE\n'
        'name = "models"\nlabel = "our models"\n'
        'result = __import__("data").VALUE + m.VALUE + VALUE\n'
    )


@pytest.mark.parametrize("ext", ["js", "ts", "tsx", "jsx", "mjs", "cjs"])
def test_rename_node_module_tracks_relative_specifiers_only(tmp_path, ext):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    module = pkg / f"models.{ext}"
    module.write_text("export const value = 1;\n")
    client = pkg / "client.ts"
    consumer = tmp_path / "consumer.js"
    before = (
        "// café\r\nimport {value} from './models';\r"
        f"export {{value as v}} from './models.{ext}';\n"
        "const extra = require('./models');\nexport const lazy = import('./models');\n"
        "const note = './models';\nimport remote from 'models';\n"
    )
    client.write_bytes(before.encode())
    consumer.write_text("import './pkg/models';\nconst label = 'pkg/models';\n")
    rename_module(str(module), "new-models", str(tmp_path), apply=True)
    assert client.read_bytes() == before.replace("./models", "./new-models", 4).encode()
    assert consumer.read_text() == "import './pkg/new-models';\nconst label = 'pkg/models';\n"


@pytest.mark.parametrize("ext,name", [
    ("py", "bad-name"), ("py", "class"), ("rs", "self"), ("rs", "mod"),
    ("py", "__init__"), ("ts", "other/folder"),
])
def test_module_destination_must_be_valid_even_without_consumers(tmp_path, ext, name):
    module = tmp_path / f"models.{ext}"
    module.touch()
    for apply in (False, True):
        with pytest.raises(ValueError):
            rename_module(str(module), name, str(tmp_path), apply=apply)
    assert list(tmp_path.iterdir()) == [module]


def test_rename_node_directory_entry_respects_local_loaders_and_external_names(tmp_path):
    pkg = tmp_path / "models"
    pkg.mkdir()
    module = pkg / "index.ts"
    module.write_text("export const value = 1;\n")
    consumer = tmp_path / "consumer.ts"
    untouched = (
        "import external from 'models';\n"
        "function local(require: any) { return require('./models'); }\n"
    )
    consumer.write_text(untouched + "import {value} from './models';\nconst m = import('./models/index.js');\n")
    rename_module(str(module), "data", str(tmp_path), apply=True)
    assert consumer.read_text() == (
        untouched + "import {value} from './models/data';\nconst m = import('./models/data.js');\n"
    )


def test_ambiguous_node_import_rejects_the_whole_rename(tmp_path):
    module = tmp_path / "models.ts"
    module.touch()
    (tmp_path / "models.js").touch()
    caller = tmp_path / "app.ts"
    caller.write_text("import './models';\n")
    explicit = tmp_path / "client.ts"
    explicit.write_text("import './models.ts';\n")
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    with pytest.raises(ValueError, match="Ambiguous"):
        rename_module(str(module), "data", str(tmp_path), apply=True)
    assert before == {p: p.read_bytes() for p in tmp_path.iterdir()}


def test_rename_rust_module_follows_declaration_and_qualified_paths(tmp_path):
    module = tmp_path / "models.rs"
    module.write_text("pub fn value() -> i32 { 1 }\n")
    caller = tmp_path / "main.rs"
    caller.write_text(
        'mod models;\nuse crate::models::value;\n'
        'fn main() { assert_eq!(value(), models::value()); println!("models"); }\n'
    )
    rename_module(str(module), "data", str(tmp_path), apply=True)
    assert caller.read_text() == (
        'mod data;\nuse crate::data::value;\n'
        'fn main() { assert_eq!(value(), data::value()); println!("models"); }\n'
    )


def test_rename_module_renames_file(tmp_path, run_emend_cmd):
    """Test that rename-module renames the file."""
    old_file = tmp_path / "old_name.py"
    old_file.write_text("""\
def helper():
    return 42
""")

    # Apply rename
    result = run_emend_cmd([
        "rename", str(old_file), "--to", "new_name",
        "--project", str(tmp_path), "--apply"
    ])
    assert result.returncode == 0

    # Old file should be gone
    assert not old_file.exists()

    # New file should exist
    new_file = tmp_path / "new_name.py"
    assert new_file.exists()
    assert "def helper():" in new_file.read_text()


def test_rename_module_updates_imports(tmp_path, run_emend_cmd):
    """Test that rename-module updates import statements."""
    module = tmp_path / "old_module.py"
    module.write_text("""\
def func():
    pass
""")

    user = tmp_path / "user.py"
    user.write_text("""\
from old_module import func

func()
""")

    preview = run_emend_cmd([
        "rename", str(module), "--to", "new_module", "--project", str(tmp_path),
    ])
    assert "CHANGES PREVIEW" in preview.stdout and "+from new_module import func" in preview.stdout
    assert module.exists() and "new_module" not in user.read_text()

    # Apply rename
    result = run_emend_cmd([
        "rename", str(module), "--to", "new_module",
        "--project", str(tmp_path), "--apply"
    ])
    assert result.returncode == 0

    # Check new module exists
    new_module = tmp_path / "new_module.py"
    assert new_module.exists()
    assert not module.exists()

    # Check user file import was updated
    user_content = user.read_text()
    assert "from new_module import func" in user_content
    assert "old_module" not in user_content


def test_rename_module_preserves_relative_import_alias(tmp_path, run_emend_cmd):
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    module = pkg / "models.py"
    module.write_text("VALUE = 42\n")
    (pkg / "other.py").write_text("thing = object()\n")
    consumer = pkg / "consumer.py"
    consumer.write_text(
        "from .other import thing as models\n"
        "from . import models as m, other as models\n"
        "result = m.VALUE\n"
    )

    result = run_emend_cmd([
        "rename", str(module), "--to", "data",
        "--project", str(tmp_path), "--apply",
    ])

    assert result.returncode == 0
    assert consumer.read_text() == (
        "from .other import thing as models\n"
        "from . import data as m, other as models\n"
        "result = m.VALUE\n"
    )


def test_rename_module_dry_run(tmp_path, run_emend_cmd):
    """Test that dry-run doesn't modify files."""
    test_file = tmp_path / "old.py"
    test_file.write_text("""\
def test():
    pass
""")

    # Dry-run (no --apply)
    result = run_emend_cmd([
        "rename", str(test_file), "--to", "new",
        "--project", str(tmp_path)
    ])
    assert result.returncode == 0
    assert "CHANGES PREVIEW" in result.stdout

    # Old file should still exist
    assert test_file.exists()

    # New file should not exist
    new_file = tmp_path / "new.py"
    assert not new_file.exists()


class TestReplaceModuleInStrings:
    """``_replace_module_in_strings`` rewrites module references inside string
    literals.  Its offset math must be byte-based: when a line contains
    multi-byte UTF-8 characters before the target literal, char-vs-byte offset
    confusion previously left the original string intact and spliced the
    replacement in at the wrong location.
    """

    def test_multibyte_before_target_literal(self):
        from emend.transform.rename_move import _replace_module_in_strings

        content = 'x = "\U0001F389\U0001F389\U0001F389"; y = "models"\n'
        out = _replace_module_in_strings(content, "models", "schemas")
        assert out == 'x = "\U0001F389\U0001F389\U0001F389"; y = "schemas"\n'

    def test_ascii_only_unchanged_behaviour(self):
        from emend.transform.rename_move import _replace_module_in_strings

        content = 'y = "models"\n'
        out = _replace_module_in_strings(content, "models", "schemas")
        assert out == 'y = "schemas"\n'
