//! Normalize Python literals on both sides of a structural match. Tree-sitter
//! provides the literal, content and escape spans. No host interpreter is needed.
use crate::scope::PatternMatchingSection;
use std::borrow::Cow;
use tree_sitter::Node;

pub fn number<'a>(text: &'a str, kind: &str, pm: &PatternMatchingSection) -> Cow<'a, str> {
    if pm.python_literals {
        if kind == pm.integer {
            return integer(text);
        }
        if kind == pm.float {
            return float(text);
        }
    }
    Cow::Borrowed(text)
}

fn digits(text: &str) -> Cow<'_, str> {
    if text.contains('_') {
        Cow::Owned(text.replace('_', ""))
    } else {
        Cow::Borrowed(text)
    }
}

fn integer(text: &str) -> Cow<'_, str> {
    let text = digits(text);
    let radix = match text.as_bytes() {
        [b'0', b'x' | b'X', ..] => 16,
        [b'0', b'o' | b'O', ..] => 8,
        [b'0', b'b' | b'B', ..] => 2,
        _ => return text,
    };
    // Preserve the digits on overflow. Never equate two failed conversions.
    match u128::from_str_radix(&text[2..], radix) {
        Ok(value) => Cow::Owned(value.to_string()),
        Err(_) => text,
    }
}

fn float(text: &str) -> Cow<'_, str> {
    let text = digits(text);
    match text.parse::<f64>() {
        Ok(value) => Cow::Owned(format!("{value:?}")),
        Err(_) => text,
    }
}

/// A content node's children only cover escapes. Keep all intervening text.
pub fn atomic(node: Node, pm: &PatternMatchingSection) -> bool {
    node.child_count() == 0
        || pm.python_literals && matches!(node.kind(), "string_content" | "format_specifier")
}

pub fn token_matches(
    kind: &str,
    actual: &str,
    expected: &str,
    pm: &PatternMatchingSection,
) -> bool {
    if actual == expected {
        return true;
    }
    if pm.python_literals && matches!(kind, "string_start" | "string_end") {
        let quotes = ['\'', '"'];
        return actual
            .trim_end_matches(quotes)
            .eq_ignore_ascii_case(expected.trim_end_matches(quotes));
    }
    false
}

// Called only on individual escape_sequence tokens. For unsupported escapes
// (e.g. a named Unicode character), keep exact source matching for the literal.
fn append_escape(out: &mut String, escape: &str) -> Option<()> {
    let value = escape.strip_prefix('\\')?;
    out.push(match value {
        "\n" | "\r\n" => return Some(()),
        "a" => '\x07',
        "b" => '\x08',
        "f" => '\x0c',
        "n" => '\n',
        "r" => '\r',
        "t" => '\t',
        "v" => '\x0b',
        "'" | "\"" | "\\" => value.chars().next()?,
        _ if value.starts_with(['x', 'u', 'U']) => {
            char::from_u32(u32::from_str_radix(&value[1..], 16).ok()?)?
        }
        _ => char::from_u32(u32::from_str_radix(value, 8).ok()?)?,
    });
    Some(())
}

pub fn string<'a>(node: Node, source: &'a [u8]) -> Option<Cow<'a, str>> {
    if node.kind() == "concatenated_string" {
        let mut result = String::new();
        for child in node
            .named_children(&mut node.walk())
            .filter(|n| !n.is_extra())
        {
            result.push_str(&string(child, source)?);
        }
        return Some(Cow::Owned(result));
    }
    let start = node.named_child(0)?;
    if start.kind() != "string_start" || node.has_error() {
        return None;
    }
    let prefix = start.utf8_text(source).ok()?;
    // Bytes and interpolated strings are distinct from plain text.
    if prefix.contains(['b', 'B', 'f', 'F', 't', 'T']) {
        return None;
    }
    let content = node.named_child(1)?;
    if content.kind() == "string_end" {
        return Some(Cow::Borrowed(""));
    }
    if content.kind() != "string_content" || node.named_child(2)?.kind() != "string_end" {
        return None;
    }
    if content.named_child_count() == 0 || prefix.contains(['r', 'R']) {
        return Some(Cow::Borrowed(content.utf8_text(source).ok()?));
    }
    let mut result = String::new();
    let mut offset = content.start_byte();
    for escape in content.named_children(&mut content.walk()) {
        if escape.kind() != "escape_sequence" {
            return None;
        }
        result.push_str(std::str::from_utf8(&source[offset..escape.start_byte()]).ok()?);
        append_escape(&mut result, escape.utf8_text(source).ok()?)?;
        offset = escape.end_byte();
    }
    result.push_str(std::str::from_utf8(&source[offset..content.end_byte()]).ok()?);
    Some(Cow::Owned(result))
}
