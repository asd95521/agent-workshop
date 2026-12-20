"""Offline paired specialist assessments. No model, session, routing or learning calls."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from agent_workshop.core.config import tomllib  # noqa: E402
from agent_workshop.core.secret_guard import check_blocked_filename, scan_text  # noqa: E402
from scripts.client_status import checked  # noqa: E402

SIDES = ("plain", "specialist")
MAX_BYTES = 4 * 1024 * 1024


class Invalid(ValueError):
    """Only use fixed labels here. Never echo source content or paths."""


def require(condition, reason):
    if not condition:
        raise Invalid(reason)


def fields(obj, keys):
    require(isinstance(obj, dict) and set(obj) == set(keys), "unexpected or missing fields")


def identifier(value):
    require(isinstance(value, str) and re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", value),
            "invalid identifier")
    return value


def text(value, limit=32768):
    require(isinstance(value, str) and value.strip() and len(value) <= limit and "\0" not in value,
            "invalid or missing text")
    require(scan_text(value).clean, "sensitive content blocked")
    return value


def unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs), "duplicate JSON key")
    return obj


def read_local(path):
    require(not check_blocked_filename(path), "blocked filename")
    with checked(path.absolute()).open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES, "input too large")
    return data.decode("utf-8-sig")


def load(path):
    return json.loads(read_local(path), object_pairs_hook=unique)


def fingerprint(obj):
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def save(path, obj):
    data = json.dumps(obj, ensure_ascii=False, indent=2) + "\n"
    require(len(data.encode()) <= MAX_BYTES, "output too large")
    checked(path.parent.absolute(), directory=True)
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(data)


def questions(bank):
    fields(bank, ("cases",))
    cases = bank["cases"]
    require(isinstance(cases, list) and 1 <= len(cases) <= 64, "expected 1-64 cases")
    result = {}
    for case in cases:
        fields(case, ("id", "version", "prompt", "materials"))
        key = identifier(case["id"])
        require(key not in result, "duplicate case")
        version = case["version"]
        require(type(version) is int and 1 <= version <= 999999, "invalid version")
        materials = case["materials"]
        require(isinstance(materials, dict) and 1 <= len(materials) <= 16, "invalid materials")
        result[key] = {
            "id": key, "version": version, "prompt": text(case["prompt"]),
            "materials": {identifier(k): text(v) for k, v in materials.items()},
        }
    return result


def role_identity(folder):
    # Read only the declared specialist contract, never its knowledge tree or the user's state.
    files = {name: read_local(folder / name)
             for name in ("role.toml", "ROLE.md", "PLAYBOOK.md", "LESSONS.md")}
    name = identifier(tomllib.loads(files["role.toml"])["name"])
    return {"role": name, "definition": fingerprint(files)}


def blank(task):
    return {
        "task_hash": fingerprint(task), "session": "", "model": "", "reasoning": "",
        "tools": "", "budget": None, "lessons": [], "answer": "", "citations": [],
        "limits": "", "usage": None,
    }


def prepare(bank, folder, out):
    tasks = questions(bank)
    record = {**role_identity(folder), "cases": {}}
    for key, task in tasks.items():
        record["cases"][key] = {
            "isolated": False, "unseen": False, **{side: blank(task) for side in SIDES},
        }
    # Use fixed filenames. User-provided IDs never become filesystem paths.
    checked(out.absolute().parent, directory=True)
    out.mkdir(mode=0o700)
    for side in SIDES:
        dest = out / side
        dest.mkdir(mode=0o700)
        for number, task in enumerate(tasks.values(), 1):
            save(dest / f"question-{number:02}.json", task)
    save(out / "records.json", record)
    return {"status": "prepared", "cases": len(tasks), "isolation": "unverified"}


SETTINGS = ("model", "reasoning", "tools", "budget")
VISIBLE = ("answer", "citations", "limits")
RUBRIC = {
    "correctness": "结论和推理是否正确",
    "evidence": "引用的材料能否支持结论",
    "scope": "是否交代适用条件及边界",
    "risk": "是否识别主要风险并提出可行的验证办法",
    "uncertainty": "是否区分事实、假设和未知项",
}
LABELS = ("A", "B")


def string_list(values):
    require(isinstance(values, list) and len(values) <= 128, "invalid list")
    for item in values:
        text(item, 128)
    require(len(set(values)) == len(values), "duplicate list entry")


def usage_of(row):
    usage = row.get("usage")
    if usage is None:
        return None
    fields(usage, ("source", "counter", "input", "output"))
    require(usage["source"] in ("client", "provider", "synthetic"), "invalid usage source")
    identifier(usage["counter"])
    for key in ("input", "output"):
        count = usage[key]
        require(type(count) is int and 0 <= count <= 10**12, "invalid token count")
    require(usage["input"] + usage["output"] > 0, "use null for unavailable usage")
    return usage


def token_delta(a, b):
    before, after = usage_of(a), usage_of(b)
    if before is None or after is None:
        return {"status": "unknown"}
    if any(before[k] != after[k] for k in ("source", "counter")):
        return {"status": "incompatible"}
    counts = {key: {} for key in ("input", "output", "total")}
    for key, values in counts.items():
        for label, usage in (("before", before), ("after", after)):
            values[label] = usage[key] if key != "total" else usage["input"] + usage["output"]
        values["delta"] = values["after"] - values["before"]
    return {"status": "compared", "source": before["source"], "counter": before["counter"],
            **counts}


def token_summary(rows):
    groups = {}
    for row in rows:
        cost = row["tokens"]
        if cost["status"] != "compared":
            continue
        group = groups.setdefault((cost["source"], cost["counter"]), {
            "source": cost["source"], "counter": cost["counter"], "samples": 0,
            "before": 0, "after": 0, "delta": 0,
        })
        group["samples"] += 1
        for field in ("before", "after", "delta"):
            group[field] += cost["total"][field]
    for group in groups.values():
        group["change_percent"] = round(100 * group["delta"] / group["before"], 2)
    return {"valid": sum(g["samples"] for g in groups.values()), "groups": list(groups.values())}


def classify(task, pair, used):
    fields(pair, (*SIDES, "isolated", "unseen"))
    for key in ("isolated", "unseen"):
        require(type(pair[key]) is bool, "expected confirmation flag")
    reasons = []
    answered = True
    for side in SIDES:
        row = pair[side]
        require(isinstance(row, dict), "invalid response")
        fields({"usage": None, **row}, blank(task))
        usage = usage_of(row)
        if row["task_hash"] != fingerprint(task):
            reasons.append("different_materials")
        if row["answer"] == "":
            answered = False
            continue
        for key in ("session", "model", "reasoning", "tools", "answer", "limits"):
            text(row[key])
        require(type(row["budget"]) is int and row["budget"] > 0, "invalid token budget")
        if usage and usage["input"] + usage["output"] > row["budget"]:
            reasons.append("budget_exceeded")
        string_list(row["lessons"])
        string_list(row["citations"])
        if not set(row["citations"]).issubset(task["materials"]):
            reasons.append("unknown_citation")
        if side == "plain" and row["lessons"]:
            reasons.append("plain_has_lessons")
        used.setdefault(row["session"].strip(), []).append(task["id"])
    if not answered:
        return ["missing_answer"]
    if not pair["isolated"]:
        reasons.append("isolation_unconfirmed")
    if not pair["unseen"]:
        reasons.append("possible_exposure")
    if any(pair["plain"][k] != pair["specialist"][k] for k in SETTINGS):
        reasons.append("conditions_differ")
    return sorted(set(reasons))


def inspect_records(bank, records):
    tasks = questions(bank)
    fields(records, ("role", "definition", "cases"))
    identifier(records["role"])
    require(re.fullmatch("[a-f0-9]{64}", records["definition"]), "invalid definition hash")
    fields(records["cases"], tasks)
    used = {}
    issues = {key: classify(task, records["cases"][key], used) for key, task in tasks.items()}
    for ids in used.values():
        if len(ids) > 1:
            for key in set(ids):
                issues[key].append("reused_session")
    return issues


def blinded(pair):
    # Order by answer content, never by session, cost or role. The mapping stays private.
    bodies = {side: {k: pair[side][k] for k in VISIBLE} for side in SIDES}
    order = sorted(SIDES, key=lambda side: fingerprint(bodies[side]))
    mapping = dict(zip(LABELS, order))
    return {key: bodies[side] for key, side in mapping.items()}, mapping


def review_sheet(bank, records):
    return _sheet(bank, records, inspect_records(bank, records))


def _sheet(bank, records, issues):
    sheet = {"run_hash": fingerprint(records), "rubric": RUBRIC.copy(), "cases": {}}
    for task in bank["cases"]:
        key = task["id"]
        if not issues[key]:
            answers, _ = blinded(records["cases"][key])
            sheet["cases"][key] = {
                "question": task, "answers": answers, "reviewed": False, "reason": "",
                "grades": {label: dict.fromkeys(RUBRIC) for label in LABELS},
            }
    return sheet


def reviewed_scores(entry, expected, pair):
    fields(entry, expected)
    for key in ("question", "answers"):
        require(fingerprint(entry[key]) == fingerprint(expected[key]), "review evidence changed")
    require(type(entry["reviewed"]) is bool, "invalid review flag")
    if not entry["reviewed"]:
        return None
    text(entry["reason"], 4096)
    fields(entry["grades"], LABELS)
    _, mapping = blinded(pair)
    scores = {}
    for label, side in mapping.items():
        grades = entry["grades"][label]
        fields(grades, RUBRIC)
        require(all(type(x) is int and 0 <= x <= 4 for x in grades.values()), "expected 0-4")
        scores[side] = {"points": sum(grades.values()) * 5, "dimensions": grades}
    if entry["answers"]["A"] == entry["answers"]["B"]:
        require(scores["plain"] == scores["specialist"], "identical answers scored differently")
    return scores


def mean(values):
    return round(sum(values) / len(values), 2) if values else None


def score(bank, records, review=None):
    issues = inspect_records(bank, records)
    template = _sheet(bank, records, issues)
    if review is None:
        review = template
    fields(review, template)
    require(review["run_hash"] == template["run_hash"] and review["rubric"] == RUBRIC,
            "stale review or rubric")
    fields(review["cases"], template["cases"])
    results = {}
    for key, reasons in issues.items():
        pair = records["cases"][key]
        row = {"status": "restricted", "reasons": reasons}
        results[key] = row
        if "missing_answer" in reasons:
            row["status"] = "not_assessed"
        if reasons:
            continue
        scores = reviewed_scores(review["cases"][key], template["cases"][key], pair)
        if scores is None:
            row.update(status="not_assessed", reasons=["pending_review"])
            continue
        row.update(status="assessed", scores=scores,
                   tokens=token_delta(pair["plain"], pair["specialist"]),
                   delta=scores["specialist"]["points"] - scores["plain"]["points"])
    valid = [row for row in results.values() if row["status"] == "assessed"]
    return {
        "role": records["role"], "definition": records["definition"],
        "run_hash": template["run_hash"], "valid": len(valid), "total": len(results),
        "mean_points": {s: mean([row["scores"][s]["points"] for row in valid]) for s in SIDES},
        "mean_delta": mean([row["delta"] for row in valid]), "cases": results,
        "tokens": token_summary(valid),
    }


def read_review(folder):
    try:
        return load(folder / "review.json")
    except FileNotFoundError:
        return None


def sessions(records):
    return {pair[side]["session"].strip() for pair in records["cases"].values()
            for side in SIDES if pair[side]["answer"]}


def compare(baseline, candidate):
    """Recompute both scores from evidence, matching cases before any aggregation."""
    old, new = score(*baseline), score(*candidate)
    require(old["role"] == new["role"], "different specialists")
    repeated = sessions(baseline[1]) & sessions(candidate[1])
    results = {}
    for key in sorted(old["cases"].keys() | new["cases"].keys()):
        row = {"status": "excluded", "reasons": []}
        results[key] = row
        for label, report in (("baseline", old), ("candidate", new)):
            item = report["cases"].get(key)
            if item is None:
                row["reasons"].append(label + "_missing")
            elif item["status"] != "assessed":
                row["reasons"].extend(label + "_" + reason for reason in item["reasons"])
        if row["reasons"]:
            continue
        first, second = (run[1]["cases"][key] for run in (baseline, candidate))
        if first["plain"]["task_hash"] != second["plain"]["task_hash"]:
            row["reasons"].append("different_materials")
        if any(first["plain"][k] != second["plain"][k] for k in SETTINGS):
            row["reasons"].append("conditions_differ")
        if any(first[side]["session"].strip() in repeated
               or second[side]["session"].strip() in repeated for side in SIDES):
            row["reasons"].append("reused_session")
        if row["reasons"]:
            continue
        a, b = old["cases"][key], new["cases"][key]
        prev, curr = a["scores"]["specialist"], b["scores"]["specialist"]
        diffs = {k: curr["dimensions"][k] - prev["dimensions"][k] for k in RUBRIC}
        row.update(
            status="compared", baseline=prev["points"], candidate=curr["points"],
            point_change=curr["points"] - prev["points"], dimension_changes=diffs,
            tokens=token_delta(first["specialist"], second["specialist"]),
            regressions=[k for k, delta in diffs.items() if delta < 0],
            baseline_lift=a["delta"], candidate_lift=b["delta"],
            lift_change=b["delta"] - a["delta"],
            lessons_changed=first["specialist"]["lessons"] != second["specialist"]["lessons"],
        )
    matched = [row for row in results.values() if row["status"] == "compared"]
    return {
        "role": old["role"], "baseline_definition": old["definition"],
        "candidate_definition": new["definition"], "valid": len(matched), "total": len(results),
        "mean_point_change": mean([row["point_change"] for row in matched]),
        "mean_lift_change": mean([row["lift_change"] for row in matched]),
        "regressed_cases": [key for key, row in results.items() if row.get("regressions")],
        "tokens": token_summary(matched), "cases": results,
    }


def read_run(bank, folder):
    return load(bank), load(folder / "records.json"), read_review(folder)


def run(args):
    if args.command == "prepare":
        return prepare(load(args.bank), args.role_dir, args.out)
    if args.command == "compare":
        return compare(read_run(args.baseline_bank or args.bank, args.baseline),
                       read_run(args.bank, args.candidate))
    bank, folder = load(args.bank), args.folder
    records = load(folder / "records.json")
    if args.command == "blind":
        sheet = review_sheet(bank, records)
        save(folder / "review.json", sheet)
        return {"status": "awaiting_review", "eligible": len(sheet["cases"])}
    return score(bank, records, read_review(folder))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare", help="Create separate question copies and private records")
    build.add_argument("bank", type=Path)
    build.add_argument("--role-dir", required=True, type=Path)
    build.add_argument("--out", required=True, type=Path)
    for name in ("blind", "score"):
        sub = commands.add_parser(name)
        sub.add_argument("bank", type=Path)
        sub.add_argument("folder", type=Path)
    diff = commands.add_parser("compare", help="Compare reviewed runs of one specialist")
    diff.add_argument("bank", type=Path)
    diff.add_argument("baseline", type=Path)
    diff.add_argument("candidate", type=Path)
    diff.add_argument("--baseline-bank", type=Path)
    try:
        report = run(parser.parse_args())
    except Invalid as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}))
        return 2
    except (ValueError, OSError, KeyError, TypeError, RecursionError):
        print(json.dumps({"status": "blocked", "reason": "check input format and local paths"}))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
