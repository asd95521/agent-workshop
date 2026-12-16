"""Local pre-commit secret guard check for agent-workshop."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from agent_workshop.core.secret_guard import scan_path  # noqa: E402


def main() -> int:
    report = scan_path(ROOT)
    if report.clean:
        print(f"[pre-commit-guard] OK: scanned {report.scanned_files} file(s).")
        return 0

    for finding in report.findings:
        loc = f"{finding.path}:{finding.line}" if finding.line else finding.path
        print(
            f"[pre-commit-guard] [{finding.severity.upper()}] {loc} ({finding.rule}): {finding.message}",
            file=sys.stderr,
        )
    for err in report.errors:
        print(f"[pre-commit-guard] [ERROR] {err}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
