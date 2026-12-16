# Task Contract & Rework Templates

Use these templates when dispatching initial tasks (`collab start`) or returning review findings (`collab resume`). Keep contracts concise, specific, and verifiable.

---

## 1. Initial Task Brief (`collab start`)

```markdown
## Goal
- Describe the requested behavior or fix in 1–3 concrete sentences.

## Allowed Scope (`--allow-path`)
(Must match the `--allow-path` flags passed to `agent-workshop collab start`, repo-relative POSIX paths)
- `src/package/target.py`
- `tests/test_target.py`

## Design & Interface Contract
- Key data structures, function/class signatures, inputs/outputs, and edge cases:
  - Example: `parse_item(raw: str) -> Item` raises `ValueError` on empty input.
- Existing helpers to reuse:
  - Example: reuse `normalize_rel_path` in `src/package/paths.py`.

## Prohibitions
- Do NOT run `git commit`, `git push`, `git reset --hard`, or alter Git history.
- Do NOT add or upgrade external dependencies.
- Do NOT modify files outside the allowed scope or touch read-only archives.

## Verification & Reporting
- Run these verification commands before finishing:
  - `<command, e.g. pytest tests/test_target.py -v>`
- Summarize only: modified/created files, exact commands run with observed output, and any remaining caveats.
```

---

## 2. Rework Feedback (`collab resume`)

```markdown
## Blocking Review Findings
(List exact file:line locations, root causes, and expected fixes)
1. `<file>:<line>` — <issue description>; change to <expected fix>.
2. `<file>:<line>` — <issue description>; change to <expected fix>.

## Scope & Hygiene Reminder
- Keep all edits within the original `--allow-path` allowlist, avoid unrelated refactors, and do NOT run `git commit`.

## Regression Verification
- Re-run after fixing and report observed output:
  - `<verification command>`
```
