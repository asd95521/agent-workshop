"""Derive coverage from the original pair rows, including incomplete historical reports."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class PairCoverage:
    planned: int | None
    checked: int
    clean: int
    conflict: int
    skipped_base_conflict: int
    skipped_budget: int
    unknown: int | None
    invalid_rows: int

    def uncertainties(self) -> list[str]:
        notes = []
        if self.planned is None:
            notes.append("分支范围不完整，配对检查覆盖未知。")
        if self.skipped_base_conflict:
            notes.append(f"{self.skipped_base_conflict} 组因基线问题跳过。")
        if self.skipped_budget:
            notes.append(f"{self.skipped_budget} 组因检查次数限制跳过。")
        if self.unknown:
            notes.append(f"{self.unknown} 组配对结果未知，请核对原始明细。")
        if self.invalid_rows:
            notes.append(f"{self.invalid_rows} 条无效配对记录未计入统计。")
        return notes

    def summary(self) -> str:
        if self.planned is None:
            return self.uncertainties()[0]
        if self.planned == 0:
            result = "无需配对。"
        else:
            qualifier = "可核实 " if self.unknown else ""
            result = f"配对检查 {qualifier}{self.checked}/{self.planned}，"
            if not self.checked:
                result += "分支间是否冲突尚未判定。"
            elif self.conflict:
                result += f"已查中 {self.conflict}/{self.checked} 组冲突。"
            elif self.checked < self.planned or self.invalid_rows:
                result += f"已查 {self.checked} 组无冲突。"
            else:
                result += "未发现配对冲突。"
        return result + "".join(self.uncertainties())


def analyze_pairs(report: dict[str, Any]) -> tuple[PairCoverage, dict[str, list[str]]]:
    """Count each unordered pair once without enumerating a missing pair matrix."""
    branches = report.get("branches")
    if not isinstance(branches, list) or any(
        not isinstance(b, dict) or not isinstance(b.get("branch"), str) or not b["branch"]
        for b in branches
    ):
        return PairCoverage(
            planned=None, checked=0, clean=0, conflict=0, skipped_base_conflict=0,
            skipped_budget=0, unknown=None, invalid_rows=0,
        ), {}

    names = {b["branch"] for b in branches}
    planned = len(names) * (len(names) - 1) // 2
    rows = report.get("pair_conflicts", [])
    invalid = 0
    if not isinstance(rows, list):
        rows, invalid = [], 1
    statuses: dict[tuple[str, str], str] = {}
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        left, right = row.get("left"), row.get("right")
        if (not isinstance(left, str) or not isinstance(right, str)
                or left == right or left not in names or right not in names):
            invalid += 1
            continue
        key = (left, right) if left < right else (right, left)
        status = row.get("status")
        if status not in ("clean", "conflict", "skipped_base_conflict", "skipped_budget"):
            status = "unknown"
        # Once contradictory, a further duplicate cannot turn the pair back into a pass.
        statuses[key] = status if statuses.get(key, status) == status else "unknown"

    partners: dict[str, list[str]] = {}
    for (left, right), status in statuses.items():
        if status == "conflict":
            partners.setdefault(left, []).append(right)
            partners.setdefault(right, []).append(left)
    counts = Counter(statuses.values())
    coverage = PairCoverage(
        planned=planned, checked=counts["clean"] + counts["conflict"],
        clean=counts["clean"], conflict=counts["conflict"],
        skipped_base_conflict=counts["skipped_base_conflict"],
        skipped_budget=counts["skipped_budget"],
        unknown=planned - len(statuses) + counts["unknown"], invalid_rows=invalid,
    )
    return coverage, partners


def report_view(item: dict[str, Any]) -> dict[str, Any]:
    """Correct a legacy inspection at read time. Never persist this derived view."""
    report = item["report"]
    branches = report.get("branches")
    if not ({"base_branch", "base_oid", "pair_conflicts", "pair_coverage"} & report.keys()
            or "组配对冲突" in item["summary"]
            or isinstance(branches, list) and any(
                isinstance(row, dict) and "merge_status" in row for row in branches
            )):
        return item  # A generic inbox entry has no Git inspection contract.
    coverage, _ = analyze_pairs(report)
    counts = asdict(coverage)
    if report.get("pair_coverage") == counts:
        return item
    notes = report.get("uncertainties")
    notes = list(notes) if isinstance(notes, list) else []
    for note in coverage.uncertainties():
        old_budget = f"受检查次数限制，跳过了 {coverage.skipped_budget} 组分支。"
        if "检查次数限制" in note and old_budget in notes:
            continue
        if note not in notes:
            notes.append(note)
    summary = coverage.summary()
    return {
        **item, "original_summary": item["summary"],
        "summary": f"按历史明细复核。{summary}",
        "conversation_prompt": f"{summary}{item['conversation_prompt']}",
        "report": {**report, "pair_coverage": counts, "uncertainties": notes},
    }
