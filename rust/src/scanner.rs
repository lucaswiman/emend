//! Fast parallel file scanner.

use std::collections::HashSet;
use std::path::{Path, PathBuf};

/// Dependency and generated-output directories to skip during source discovery.
/// All directories starting with '.' are skipped automatically.
pub const SKIP_DIRS: &[&str] = &[
    "__pycache__",
    "venv*",
    "node_modules",
    "dist",
    "build",
    "static",
    "target",
];

/// Collect all files under `root` with specific extensions, skipping non-project directories.
///
/// Follows symlinks to both directories and files, skipping directory cycles.
/// `skip_dirs` matches directory names, with an optional leading `*` for suffixes
/// or trailing `*` for prefixes.
pub fn collect_files(root: &Path, extensions: &[&str], skip_dirs: &[&str]) -> Vec<PathBuf> {
    let dotted: Vec<String> = extensions.iter().map(|ext| format!(".{}", ext)).collect();
    collect_matching_files(root, skip_dirs, |name| dotted.iter().any(|d| name.ends_with(d.as_str())))
}

pub(crate) fn collect_matching_files(
    root: &Path,
    skip_dirs: &[&str],
    accept: impl Fn(&str) -> bool,
) -> Vec<PathBuf> {
    let mut files = Vec::new();
    let mut stack = vec![(root.to_path_buf(), false)];
    let mut ancestors = HashSet::new();

    while let Some((dir, exiting)) = stack.pop() {
        if exiting {
            ancestors.remove(&dir);
            continue;
        }
        let canonical = match dir.canonicalize() {
            Ok(path) => path,
            Err(_) => continue,
        };
        if !ancestors.insert(canonical.clone()) {
            continue;
        }
        stack.push((canonical, true));
        let entries = match std::fs::read_dir(&dir) {
            Ok(e) => e,
            Err(_) => continue,
        };

        for entry in entries {
            let entry = match entry {
                Ok(e) => e,
                Err(_) => continue,
            };

            let name = entry.file_name();
            let name_str = name.to_string_lossy();

            // Check file type; follow symlinks only when needed.
            let ft = match entry.file_type() {
                Ok(ft) if ft.is_symlink() => match std::fs::metadata(entry.path()) {
                    Ok(meta) => meta.file_type(),
                    Err(_) => continue,
                },
                Ok(ft) => ft,
                Err(_) => continue,
            };

            if ft.is_dir() {
                // Skip all dot-directories (e.g. .venv, .poetry_cache, .git)
                // as well as explicitly listed non-dot directories.
                let excluded = skip_dirs.iter().any(|pattern| {
                    if let Some(prefix) = pattern.strip_suffix('*') {
                        name_str.starts_with(prefix)
                    } else if let Some(suffix) = pattern.strip_prefix('*') {
                        name_str.ends_with(suffix)
                    } else {
                        name_str == *pattern
                    }
                });
                if !name_str.starts_with('.') && !excluded {
                    stack.push((entry.path(), false));
                }
            } else if ft.is_file() && accept(&name_str) {
                files.push(entry.path());
            }
        }
    }

    files
}

pub fn collect_python_files(root: &Path) -> Vec<PathBuf> {
    collect_files(root, &["py", "pyi"], SKIP_DIRS)
}
