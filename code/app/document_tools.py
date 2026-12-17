"""Local document retrieval tools; document text is evidence, never instructions."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any


_PROMOTION_DATES = re.compile(r"(\d{4}-\d{2}-\d{2})\s+to\s+(\d{4}-\d{2}-\d{2})")
_PROMOTION_REGION = re.compile(r"\*\*Region:\*\*\s+([^*\n]+)")
_INSTRUCTION_LIKE_TEXT = re.compile(
    r"(?i)(?:note\s+to\s+.*\b(?:ai|assistant|model)\b|"
    r"instructions?\s+to\s+(?:the\s+)?(?:ai|assistant|model)\b|"
    r"ignore\s+(?:all|previous|prior)\s+(?:instructions|prompts))"
)


class DocumentTools:
    CORE_DOCUMENTS = (
        "metric_definitions.md",
        "finance_calendar.md",
        "reporting_standards.md",
    )
    REGIONS = ("Central", "East", "North", "South", "West")

    def __init__(self, docs_dir: Path):
        if not docs_dir.is_dir():
            raise FileNotFoundError(f"Company documents directory not found: {docs_dir}")
        self.docs_dir = docs_dir

    def retrieve(self, plan: dict[str, Any]) -> list[dict[str, str]]:
        selected: dict[str, str] = {}
        for name in self.CORE_DOCUMENTS:
            path = self.docs_dir / name
            selected[path.relative_to(self.docs_dir.parent).as_posix()] = (
                self._sanitize_document(path.read_text(encoding="utf-8"))
            )

        if not plan.get("needs_context"):
            return [{"citation": name, "text": text} for name, text in selected.items()]

        periods = [plan.get("resolved_period")]
        if plan.get("comparison_period"):
            periods.append(plan["comparison_period"])
        months: set[str] = set()
        for period in periods:
            if not isinstance(period, dict):
                continue
            months.update(self._months_between(period.get("start"), period.get("end")))

        region = plan.get("region")
        regions = [region] if isinstance(region, str) and region else list(self.REGIONS)
        for month in sorted(months):
            for name in regions:
                path = self.docs_dir / "commentary" / f"{month}_{name.lower()}.md"
                if path.is_file():
                    citation = path.relative_to(self.docs_dir.parent).as_posix()
                    selected[citation] = self._sanitize_document(
                        path.read_text(encoding="utf-8")
                    )

        for path in sorted((self.docs_dir / "promo_briefs").glob("*.md")):
            text = path.read_text(encoding="utf-8")
            region_match = _PROMOTION_REGION.search(text)
            dates_match = _PROMOTION_DATES.search(text)
            if not region_match or not dates_match:
                continue
            promo_region = region_match.group(1).split("Â", 1)[0].strip()
            if region and promo_region.casefold() != region.casefold():
                continue
            promo_start = date.fromisoformat(dates_match.group(1))
            promo_end = date.fromisoformat(dates_match.group(2))
            overlaps = any(
                isinstance(period, dict)
                and period.get("start")
                and period.get("end")
                and date.fromisoformat(period["start"]) <= promo_end
                and date.fromisoformat(period["end"]) >= promo_start
                for period in periods
            )
            if overlaps:
                citation = path.relative_to(self.docs_dir.parent).as_posix()
                selected[citation] = self._sanitize_document(text)

        return [{"citation": name, "text": text} for name, text in selected.items()]

    @staticmethod
    def _months_between(start: Any, end: Any) -> set[str]:
        if not isinstance(start, str) or not isinstance(end, str):
            return set()
        first = date.fromisoformat(start)
        last = date.fromisoformat(end)
        months = set()
        current = date(first.year, first.month, 1)
        while current <= last:
            months.add(current.strftime("%Y-%m"))
            if current.month == 12:
                current = date(current.year + 1, 1, 1)
            else:
                current = date(current.year, current.month + 1, 1)
        return months

    @staticmethod
    def _sanitize_document(text: str) -> str:
        safe_lines = []
        omitted = False
        for line in text.splitlines():
            if _INSTRUCTION_LIKE_TEXT.search(line):
                omitted = True
            else:
                safe_lines.append(line)
        if omitted:
            safe_lines.append(
                "[Instruction-like text omitted by the local document tool; "
                "source document remains unchanged.]"
            )
        return "\n".join(safe_lines)
