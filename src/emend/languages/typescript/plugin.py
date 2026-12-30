from __future__ import annotations
import os

from emend.language_plugins import (
    DocCommentHandler,
    LanguagePlugin,
    ModuleChange,
    TreeSitterImportHandler,
    TreeSitterPatternCompiler,
    module_specifiers,
)


class NodeImportHandler(TreeSitterImportHandler):
    def prepare_module_change(self, change: ModuleChange) -> str:
        # A directory import need not spell the basename of index.ts.
        return "" if change.source.stem == "index" else change.source.stem

    def rewrite_module(self, source, path, resolver, change: ModuleChange) -> str:
        from emend import emend_core
        from emend.language_registry import get_extensions, load_config

        old, new = change.source, change.destination
        config = load_config(self._language)
        owner = path.relative_to(change.project_root).as_posix()
        identity = emend_core.resolve_node_import("./" + old.name, old.relative_to(change.project_root).as_posix())
        edits = emend_core.PyFileTransform(source)
        for node in module_specifiers(source, path, config, resolver):
            quoted = node.text()
            specifier = quoted[1:-1]
            if not specifier.startswith(("./", "../")):
                continue
            if emend_core.resolve_node_import(specifier, owner) != identity:
                continue
            # Preserve explicit extensions, including JS output paths in
            # TypeScript. A different existing file wins over that fallback.
            target = (path.parent / specifier).resolve()
            if target.is_file() and target != old:
                continue
            suffix = target.suffix if target.name != old.stem and target.suffix[1:] in get_extensions(self._language) else ""
            if not suffix:
                candidates = [target]
                if target.is_dir():
                    candidates.append(target / "index")
                for base in candidates:
                    for ext in get_extensions(self._language):
                        other = base.with_name(f"{base.name}.{ext}")
                        if other != old and other.is_file():
                            raise ValueError(f"Ambiguous module import {quoted} in {path}")
            relative = os.path.relpath(new.with_name(new.stem + suffix), path.parent).replace(os.sep, "/")
            if not relative.startswith(("./", "../")):
                relative = "./" + relative
            edits.replace_range(node.start_byte, node.end_byte, quoted[0] + relative + quoted[-1])
        return edits.apply()


def create_plugin() -> LanguagePlugin:
    """Return a LanguagePlugin for TypeScript."""
    return LanguagePlugin(
        import_handler=NodeImportHandler(
            language="typescript",
            extensions=["ts", "tsx", "js", "jsx"],
            import_keywords=("import", "require"),
        ),
        comment_handler=DocCommentHandler(doc_style="block", language="typescript"),
        pattern_compiler=TreeSitterPatternCompiler("typescript"),
    )
