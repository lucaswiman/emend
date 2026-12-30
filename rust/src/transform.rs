/// A single edit operation.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Edit {
    pub start: usize,
    pub end: usize,
    pub replacement: String,
}

/// A collection of edits for a single file.
pub struct FileTransform {
    pub source: String,
    pub edits: Vec<Edit>,
    syntax: Option<tree_sitter::Tree>,
}

impl FileTransform {
    pub fn new(source: String) -> Self {
        Self {
            source,
            edits: Vec::new(),
            syntax: None,
        }
    }

    /// Replace a range of bytes with new text.
    pub fn replace_range(&mut self, start: usize, end: usize, replacement: String) {
        self.edits.push(Edit {
            start,
            end,
            replacement,
        });
    }

    /// Retain an existing statement delimiter when it lies outside the
    /// matched node. In particular a complete SQL replacement may include
    /// its own semicolon even though the matched statement excludes it.
    pub fn replace_match(&mut self, start: usize, end: usize, mut replacement: String, ext: &str) {
        let delimiter = &crate::scope::config_for_ext(ext).pattern_matching.external_terminator;
        if !delimiter.is_empty() {
            if let Some(body) = replacement.trim_end().strip_suffix(delimiter) {
                if self.has_terminator(end, ext, delimiter) {
                    replacement.truncate(body.len());
                }
            }
        }
        self.replace_range(start, end, replacement);
    }

    fn has_terminator(&mut self, end: usize, ext: &str, delimiter: &str) -> bool {
        let Some(rest) = self.source.get(end..) else { return false };
        let rest = rest.trim_start();
        if rest.is_empty() || rest.starts_with(delimiter) {
            return !rest.is_empty();
        }
        // A comment can separate the statement from its terminator. Only
        // this case needs a tree, shared by every edit in the file.
        if self.syntax.is_none() {
            self.syntax = crate::pattern::parse_by_extension(&self.source, ext);
        }
        let Some(mut node) = self.syntax.as_ref().and_then(|t| {
            t.root_node().descendant_for_byte_range(end.saturating_sub(1), end)
        }) else { return false };
        loop {
            if let Some(next) = node.next_sibling() {
                if !next.is_extra() {
                    return next.kind() == delimiter;
                }
                node = next;
            } else if let Some(parent) = node.parent() {
                node = parent;
            } else {
                return false;
            }
        }
    }

    /// Insert text before a position.
    pub fn insert_before(&mut self, pos: usize, text: String) {
        self.replace_range(pos, pos, text);
    }

    /// Insert text after a position.
    pub fn insert_after(&mut self, pos: usize, text: String) {
        self.replace_range(pos, pos, text);
    }

    /// Remove a range of bytes.
    pub fn remove_range(&mut self, start: usize, end: usize) {
        self.replace_range(start, end, String::new());
    }

    /// Apply all edits to the source and return the result.
    /// Returns None if edits overlap.
    pub fn apply(&self) -> Option<String> {
        if self.edits.is_empty() {
            return Some(self.source.clone());
        }

        // Stable sorting retains the call order of insertions at one position.
        // Put insertions before a replacement with the same start so the
        // insertion is applied at the replacement's left boundary.
        let mut sorted_edits: Vec<_> = self.edits.iter().collect();
        sorted_edits.sort_by_key(|edit| (edit.start, edit.start != edit.end));

        if sorted_edits.iter().any(|edit| {
            edit.start > edit.end
                || edit.end > self.source.len()
                || !self.source.is_char_boundary(edit.start)
                || !self.source.is_char_boundary(edit.end)
        }) {
            return None;
        }

        let mut result = String::with_capacity(self.source.len());
        let mut last_pos = 0;

        for edit in sorted_edits {
            if edit.start < last_pos {
                // Overlapping edits
                return None;
            }
            result.push_str(&self.source[last_pos..edit.start]);
            result.push_str(&edit.replacement);
            last_pos = edit.end;
        }

        result.push_str(&self.source[last_pos..]);
        Some(result)
    }
}

#[cfg(test)]
mod tests {
    use super::FileTransform;

    #[test]
    fn retains_same_position_insertions_in_call_order() {
        let mut transform = FileTransform::new("x".into());
        transform.insert_before(0, "A".into());
        transform.insert_before(0, "B".into());
        assert_eq!(transform.apply(), Some("ABx".into()));
    }

    #[test]
    fn permits_insertions_at_replacement_boundaries() {
        let mut transform = FileTransform::new("abcd".into());
        transform.replace_range(1, 3, "X".into());
        transform.insert_before(1, "L".into());
        transform.insert_after(3, "R".into());
        assert_eq!(transform.apply(), Some("aLXRd".into()));
    }

    #[test]
    fn rejects_overlapping_and_invalid_ranges() {
        for edits in [vec![(1, 3), (2, 4)], vec![(3, 2)], vec![(0, 5)]] {
            let mut transform = FileTransform::new("abcd".into());
            for (start, end) in edits {
                transform.replace_range(start, end, "X".into());
            }
            assert_eq!(transform.apply(), None);
        }

        let mut transform = FileTransform::new("é".into());
        transform.replace_range(1, 2, "X".into());
        assert_eq!(transform.apply(), None);
    }
}
