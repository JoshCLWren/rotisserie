use crate::text::{Text, is_space, issue_int};
use pyo3::prelude::*;
use pyo3::types::PySet;

patterns! {
    INLINE = r"(?im)^[ \t]*(?:[-*][ \t]+)?(?:depends?\s+on|blocked\s+by|after|requires|waits?\s+(?:on|for))(?:[ \t]*:[ \t]*|[ \t]+)([^\n]+)";
    HEADING = r"(?i)^(?:#{1,6}\s*)?(?:dependenc[iİı]es|depends?\s+on|blocked\s+by|prerequ[iİı]s[iİı]tes?)\s*:?\s*$";
    NUMBERED = r"^[ \t]*\d+[.)][ \t]+";
    ISSUE_LINK = r"(?i)\[#[0-9]+\]\((https://github\.com/[a-z0-9-]+/[a-z0-9_.-]+/issues/[0-9]+)(?:[?#][^\s)]*)?\)";
    LINK = r"\[#(\d+)\]\(([^)]*)\)";
    REF = r"(?i)^(?:https://github\.com/([a-z0-9-]+/[a-z0-9_.-]+)/issues/|(?:([a-z0-9-]+/[a-z0-9_.-]+))?#)(\d+)";
    SEPARATOR = r"(?i)^[ \t]*(?:,[ \t]*(?:and[ \t]+)?|&[ \t]*|\+[ \t]*|and[ \t]+|[ \t]+)";
    FENCED = r"(?ms)^[ \t]*```[^\n]*\n.*?^[ \t]*```[ \t]*$";
}

fn normalize(text: &str) -> String {
    let qualified = ISSUE_LINK.replace_all(text, "${1}");
    LINK.replace_all(&qualified, |capture: &regex::Captures<'_>| {
        if capture[2]
            .to_ascii_lowercase()
            .starts_with("https://github.com/")
            && capture[2].to_ascii_lowercase().contains("/issues/")
        {
            // Never replace an unrecognized qualified GitHub URL with a local issue ID.
            capture[2].to_owned()
        } else {
            format!("#{}", &capture[1])
        }
    })
    .replace('`', "")
    .replace("**", "")
    .replace("__", "")
}

fn list(
    text: &str,
    output: &Bound<'_, PySet>,
    scoped: bool,
    repository: Option<&str>,
) -> PyResult<()> {
    let normalized = normalize(text);
    let mut rest = normalized.trim_start_matches(is_space);
    while let Some(found) = REF.captures(rest) {
        let mut after = &rest[found[0].len()..];
        // URL queries/fragments are part of this reference, not another issue
        // or the end of a dependency list. Preserve its repository.
        if found.get(1).is_some() && after.starts_with(['?', '#']) {
            let end = after
                .find(|c: char| is_space(c) || c == ')')
                .unwrap_or(after.len());
            after = &after[end..];
        }
        if after.starts_with(|c: char| !(is_space(c) || ",;&+.!?)".contains(c))) {
            break;
        }
        let repo = found
            .get(1)
            .or_else(|| found.get(2))
            .map(|m| m.as_str().to_ascii_lowercase());
        let id = issue_int(output.py(), &found[3])?;
        if scoped {
            output.add((repo, id))?;
        } else if repo.is_none() || repo.as_deref() == repository {
            // These callers have only repository-local integer keys.
            output.add(id)?;
        }
        let Some(sep) = SEPARATOR.find(after) else {
            break;
        };
        rest = &after[sep.end()..];
    }
    Ok(())
}

fn parse<'py>(
    body: &Bound<'py, PyAny>,
    read_inline: bool,
    read_headings: bool,
    scoped: bool,
    repository: Option<&str>,
) -> PyResult<Bound<'py, PySet>> {
    let output = PySet::empty(body.py())?;
    let repository = repository.map(str::to_ascii_lowercase);
    let repository = repository.as_deref();
    if !body.is_truthy()? {
        return Ok(output);
    }
    let body = Text::new(body)?;
    let prose = body.erase(&FENCED);
    if read_inline {
        for matched in INLINE.captures_iter(&prose.utf8) {
            list(&matched[1], &output, scoped, repository)?;
        }
    }
    if read_headings {
        let mut heading = false;
        for line in prose.utf8.split([
            '\n', '\r', '\x0b', '\x0c', '\x1c', '\x1d', '\x1e', '\u{85}', '\u{2028}', '\u{2029}',
        ]) {
            let trimmed = line.trim_matches(is_space);
            if heading {
                if trimmed.is_empty() {
                    continue;
                }
                let item = match trimmed.as_bytes() {
                    [b'-' | b'*' | b'+', b' ' | b'\t', ..] => Some(&trimmed[1..]),
                    _ => NUMBERED.find(line).map(|m| &line[m.end()..]),
                };
                if let Some(item) = item {
                    list(
                        item.trim_start()
                            .trim_start_matches("[ ]")
                            .trim_start_matches("[x]"),
                        &output,
                        scoped,
                        repository,
                    )?;
                    continue;
                }
                if REF.is_match(trimmed) {
                    list(trimmed, &output, scoped, repository)?;
                    continue;
                }
            }
            heading = HEADING.is_match(trimmed);
        }
    }
    Ok(output)
}

#[pyfunction]
pub fn declared_issue_refs<'py>(body: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PySet>> {
    parse(body, true, true, true, None)
}

#[pyfunction(signature = (body, repository=None))]
pub fn parse_declared_dependencies<'py>(
    body: &Bound<'py, PyAny>,
    repository: Option<&str>,
) -> PyResult<Bound<'py, PySet>> {
    parse(body, true, true, false, repository)
}

#[pyfunction]
pub fn parse_inline_depends_on_numbers<'py>(
    body: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PySet>> {
    parse(body, true, false, false, None)
}

#[pyfunction]
pub fn parse_heading_dependency_numbers<'py>(
    body: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PySet>> {
    parse(body, false, true, false, None)
}
