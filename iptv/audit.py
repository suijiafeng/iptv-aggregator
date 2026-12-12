"""按阶段汇总线路事件，明细仅记录频道和规则。"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from .models import Channel


class FilterReport:
    def __init__(self, details: bool = False):
        self.counts: Counter[tuple[str, str]] = Counter()
        self.rows: list[dict[str, str]] | None = [] if details else None

    def record(self, ch: Channel, stage: str, reason: str, term: str = "") -> None:
        self.counts[stage, reason] += 1
        if self.rows is not None:
            self.rows.append(dict(stage=stage, reason=reason, term=term, name=ch.name, group=ch.group))

    def finish(self, directory: Path) -> None:
        for (stage, reason), count in sorted(self.counts.items()):
            action = "已保留" if stage == "回退" else "已排除"
            print(f"[统计] {stage} / {reason} {action} {count} 条")
        if self.rows is None:
            return
        path = directory / "filter_report.jsonl"
        try:
            directory.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8") as stream:
                for row in self.rows:
                    print(json.dumps(row, ensure_ascii=False), file=stream)
        except OSError as exc:
            print(f"[WARN] 无法写入过滤明细 {path} ({exc})")
