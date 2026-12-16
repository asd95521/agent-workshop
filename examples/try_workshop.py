"""Try a review workflow in a scratch project using only the local checkout."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

EXAMPLES = Path(__file__).resolve().parent
sys.path.insert(0, str(EXAMPLES.parent / "src"))

from agent_workshop.jobs import load_job  # noqa: E402
from agent_workshop.roles import (  # noqa: E402
    get_active_session,
    load_team,
    recall_lessons,
    record_lesson,
    undo_lesson,
)
from agent_workshop.roles.route_history import read_history, route_interaction  # noqa: E402


def walkthrough(directory: Path) -> None:
    project = directory / "sample-project"
    for group in ("roles", "teams", "jobs"):
        shutil.copytree(EXAMPLES / group, project / ".agent-workshop" / group)
    roots = {"project_root": project, "user_root": directory / "empty-user"}
    local = {**roots, "state_dir": directory / "state"}
    turn = {**local, "client_id": "demo", "session_handle": "release"}
    panel = load_team("release-panel", **roots)
    job = load_job("release-watch", **roots)
    if job.schedule.enabled or job.source.fetch or job.assignee.name != panel.name:
        raise RuntimeError("Expected a disabled, offline example job.")
    print(f"Reviewers: {', '.join(panel.members)} | Schedule: disabled")

    # In a live conversation the current assistant supplies the intent tag.
    # The examples below provide fixed tags so the demo needs no model.
    cases = (
        ("Move the words 'release notes' to the footer.", "route:mention", None),
        ("Review the release notes for missing dates.", "route:role:release-editor", "release-editor"),
        ("Check release readiness.", "route:team:release-panel", "release-panel"),
    )
    for question, intent, expected in cases:
        result = route_interaction(
            **turn, query=question, tags=[intent], auto_activate=False, include_context=False,
        )
        name = (result["recommended"] or {}).get("name")
        if name != expected or result["active"] or result["activated"]:
            raise RuntimeError("Unexpected routing decision.")
        print(f"{question} -> {name or 'no recommendation'}")

    history = read_history(**local)["entries"]
    if len(history) != len(cases) or get_active_session(**turn) is not None:
        raise RuntimeError("The preview should record three decisions and leave no active role.")
    print(f"Routing history: {len(history)} entries | Active roles: 0")

    editor = "release-editor"
    rule = "Cite the published migration deadline or flag the missing date."
    receipt = record_lesson(
        editor, **local, trigger="A release note announces a removal.",
        rule=rule, reason="Readers need to know how long they have to migrate.",
    )
    lesson_id = receipt["lesson_id"]
    recalled = recall_lessons(editor, **local)["entries"]
    if [item["rule"] for item in recalled] != [rule]:
        raise RuntimeError("Could not recover the correction.")
    print(f"Recalled {lesson_id}: {rule}")
    undo_lesson(editor, lesson_id, **local)
    if recall_lessons(editor, **local)["entries"]:
        raise RuntimeError("Undo left an unexpected correction.")
    print(f"Undid {lesson_id} | Remaining lessons: 0")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="workshop-") as tmp:
        walkthrough(Path(tmp).resolve())
