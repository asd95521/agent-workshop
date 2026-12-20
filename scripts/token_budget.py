"""Measure synthetic MCP text replies offline. Nothing is added to production traffic."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.mcp_server.server import AgentWorkshopMCPServer, _tool_result  # noqa: E402
from agent_workshop.roles import create_role, create_team, update_role  # noqa: E402


def token_counter():
    """Optional local tokenizer. Refuse a network fetch even if the cache is empty."""
    try:
        import tiktoken
        import tiktoken.load

        if tiktoken.__version__ != "0.12.0":
            raise ValueError("expected tiktoken 0.12.0")
        with patch.object(tiktoken.load, "read_file", side_effect=OSError("no cached vocabulary")):
            encoding = tiktoken.get_encoding("o200k_base")
    except (ImportError, AttributeError, OSError, ValueError) as exc:
        raise SystemExit("Use tiktoken 0.12.0 and a local o200k_base cache or omit --tokens.") from exc
    return lambda text: len(encoding.encode_ordinary(text))


def normalize(value):
    """Replace only environment-specific metadata, retaining all role and lesson text."""
    if isinstance(value, list):
        return [normalize(v) for v in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in ("activated_at", "updated_at"):
            item = "2026-01-01T00:00:00+00:00"
        elif key == "session_key":
            item = "abcdef0123456789abcdef01"
        elif key == "project_root":
            item = "/fixture/project"
        elif key in ("path", "candidates_dir") and isinstance(item, str) and Path(item).is_absolute():
            item = "/fixture/" + "/".join(Path(item).parts[-2:])
        result[key] = normalize(item)
    return result


def lesson(identifier, tier, tags, rule):
    return (
        f"<!-- agent-workshop:lessons:v1:start id={identifier} tier={tier} status=active "
        f"scope=general created=2026-01-01T00:00:00Z tags={tags} -->\n"
        f"### {identifier}\n- **Trigger**: Check input\n- **Rule**: {rule}\n"
        "- **Reason**: Consistency\n<!-- agent-workshop:lessons:v1:end -->\n"
    )


def fixtures(project: Path, user: Path):
    roots = {"project_root": project, "user_root": user}
    refs = []
    for i in range(5):
        folder = project / "reference" / str(i)
        folder.mkdir(parents=True)
        (folder / "index.md").write_text("unread-index-body", encoding="utf-8")
        refs.append({"name": f"参考资料 {i}", "path": f"reference/{i}", "index_file": "index.md",
                     "summary": "检查适用版本、单位和边界条件。"})
    names = ["mesh", "units", "review", "english"] + [f"reader-{i}" for i in range(12)]
    for i, name in enumerate(names):
        en = name == "english"
        line = "Check source and version." if en else "复核版本、单位和来源。证据不足时写明适用限制。"
        instructions = "\n".join(f"{n}. {line}" for n in range(1, 21))
        create_role(
            name, scope="user", description=line, role_md=f"# {name}\n{instructions}",
            playbook_md=f"## Checklist\n{instructions}", skills=["inspect"],
            lessons_md=lesson("L001", "core", "", "Check scope" if en else "先核对范围") +
                       lesson("L002", "topic", "draft", "Check units" if en else "标明单位"),
            knowledge=refs if i < 3 else [],
            activation={"mode": "suggest", "keywords": [name]}, **roots,
        )
    for i, name in enumerate(("panel", "board", "group")):
        create_team(name, scope="user", members=names[i*3:i*3+3],
                    team_md="独立检查，保留不同意见。", **roots)


def measure(root: Path, counter=None):
    project, user, state = root / "project", root / "user", root / "state"
    config = root / "fixture.toml"
    config.write_text("[modules]\nroles=true\n", encoding="utf-8")
    fixtures(project, user)
    service = AgentWorkshopMCPServer(config_path=config, state_dir=state)
    roots = {"project_root": str(project), "user_root": str(user)}
    costs, signatures = {}, {}

    def call(label, tool, **fields):
        params = {"name": tool, "arguments": {**roots, **fields}}
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
        response = service.handle_message(message)
        result = response["result"]
        value = result["structuredContent"]
        if result["isError"] or json.loads(result["content"][0]["text"]) != value:
            raise ValueError(f"{label}: failed call or content mismatch")
        stable = normalize(value)
        text = _tool_result(stable, False)["content"][0]["text"]
        if json.loads(text) != stable or "unread-index-body" in text:
            raise ValueError(f"{label}: altered or unexpected content")
        canonical = json.dumps(stable, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        signatures[label] = hashlib.sha256(canonical.encode()).hexdigest()
        raw = text.encode("utf-8")
        costs[label] = {"bytes": len(raw), "text_sha256": hashlib.sha256(raw).hexdigest()}
        if counter:
            costs[label]["tokens"] = counter(text)
        return value

    def session(label, action, **fields):
        return call(label, "role_session", client_id="codex", session_handle="sample",
                    action=action, **fields)

    listing = call("list", "role_list")
    if (len(listing["roles"]), len(listing["teams"])) != (16, 3):
        raise ValueError("incomplete catalog")
    call("load_zh", "role_load", name="mesh")
    call("load_en", "role_load", name="english")
    cases = (("mention", "route:mention", "mention"), ("hit", "route:role:mesh", "recommend"))
    for key, tag, want in cases:
        route = session(key, "route", query="检查 mesh 输入", tags=[tag],
                        auto_activate=False, include_context=False)
        if route["activated"] or route["decision"] != want:
            raise ValueError("unexpected routing decision")
    session("role", "activate", name="mesh", target_type="role", tags=["draft"])
    team = session("team", "activate", name="panel", target_type="team", tags=["draft"])
    ref = session("reference", "status", include_context=False)
    full = session("full", "status", tags=["draft"])
    if ("members_context" in ref or "team_md" in ref or ref["members"] != full["members"]
            or not team.get("context_deferred") or "members_context" in team or "team_md" in team
            or team["members"] != full["members"] or team["session_key"] != full["session_key"]
            or full["team_md"] != "独立检查，保留不同意见。"):
        raise ValueError("inconsistent session context")
    if full["members"] != ["mesh", "units", "review"] or len(full["members_context"]) != 3:
        raise ValueError("missing team member")
    for member in full["members_context"]:
        if (member["lesson_ids"] != ["L001", "L002"] or len(member["knowledge_sources"]) != 5
                or member["skills"] != ["inspect"] or "标明单位" not in member["prompt"]):
            raise ValueError("missing instructions, skills, knowledge or lessons")
    update_role("mesh", scope="user", role_md="修订后的职责", project_root=project, user_root=user)
    refreshed = session("refresh", "status", include_context=True)
    member = refreshed["members_context"][0]
    if member["lesson_ids"] != ["L001"] or "修订后的职责" not in member["prompt"]:
        raise ValueError("stale context after a change")
    session("exit", "deactivate")
    if session("inactive", "status", include_context=False) != {"active": False}:
        raise ValueError("stale session after exit")
    return {"measurements": costs, "content_sha256": signatures}


BASELINE = ROOT / "scripts" / "token_budget.json"


def evaluate(measured, limits):
    """Treat content changes and growth as independent reasons to review the change."""
    rows = measured["measurements"]
    problems = []
    if set(rows) != set(limits) or set(rows) != set(measured["content_sha256"]):
        problems.append("scenario set changed")
    for key in sorted(set(rows) & set(limits)):
        if measured["content_sha256"].get(key) != limits[key]["content_sha256"]:
            problems.append(f"{key}: content changed")
        if rows[key].get("text_sha256") != limits[key].get("text_sha256"):
            problems.append(f"{key}: serialized text changed")
        for unit in ("bytes", "tokens"):
            if unit in rows[key] and rows[key][unit] > limits[key][unit]:
                problems.append(f"{key}: {unit} budget exceeded")
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tokens", action="store_true", help="use a local o200k_base tokenizer")
    parser.add_argument("--check", action="store_true", help="fail if content changes or a budget grows")
    parser.add_argument("--json", action="store_true", help="print counts and fingerprints as JSON")
    args = parser.parse_args()
    counter = token_counter() if args.tokens else None
    with tempfile.TemporaryDirectory(prefix="workshop-budget-") as temp:
        root = Path(temp).resolve()
        env = {k: v for k, v in os.environ.items() if not k.upper().startswith("AGENT_WORKSHOP_")}
        env.update(HOME=temp, USERPROFILE=temp, CODEX_HOME=temp,
                   AGENT_WORKSHOP_USER_AGENTS_DIR=str(root / "user"))
        with patch.dict(os.environ, env, clear=True):
            report = measure(root, counter)
    limits = json.loads(BASELINE.read_text(encoding="utf-8"))
    report["encoding"] = "o200k_base"
    if not counter:
        # An exact match permits displaying the recorded count without approximating
        # tokens from bytes. Changed text needs a fresh local measurement.
        for key, row in report["measurements"].items():
            if row["text_sha256"] == limits.get(key, {}).get("text_sha256"):
                row["reference_tokens"] = limits[key]["tokens"]
    report["violations"] = evaluate(report, limits)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("Scenario        UTF-8 bytes   o200k_base " + ("(measured)" if counter else "(reference)"))
        for key, row in report["measurements"].items():
            count = row.get("tokens" if counter else "reference_tokens", "unverified")
            print(f"{key:14s} {row['bytes']:12d} {count:>12}")
        for issue in report["violations"]:
            print(issue, file=sys.stderr)
    return int(args.check and bool(report["violations"]))


if __name__ == "__main__":
    sys.exit(main())
