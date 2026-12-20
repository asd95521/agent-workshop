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
        "limits": "",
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


def run(args):
    if args.command == "prepare":
        return prepare(load(args.bank), args.role_dir, args.out)
    raise Invalid("unknown command")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    build = commands.add_parser("prepare", help="Create separate question copies and private records")
    build.add_argument("bank", type=Path)
    build.add_argument("--role-dir", required=True, type=Path)
    build.add_argument("--out", required=True, type=Path)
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
