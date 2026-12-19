"""Offline zero-model detector for repeated low-risk task actions in SQLite."""

from __future__ import annotations

import re
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any

MIN_REPEAT_COUNT = 3
PROMPT_TEMPLATE = "你最近做了 {count} 次类似操作，以后常用吗？"
OPTIONS = ("以后常用", "这次就算了")

_DANGEROUS_RE = re.compile(
    r"(?i)\b(?:"
    r"rm|rmdir|unlink|del|delete|erase|remove-item|"
    r"overwrite|truncate|format|reset\s+--hard|git\s+clean|"
    r"chmod|chown|icacls|set-acl|"
    r"curl|wget|invoke-webrequest|invoke-restmethod|git\s+push"
    r")\b"
    r"|https?://|删除|覆盖原文件|改权限|外部网络"
)

_ACTION_PATTERNS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    ("format_check", "本地格式核查", re.compile(r"(?i)\b(?:lint|diff\s+--check|format\s+check|validate\s+json|check\s+format)\b|格式核查|格式检查")),
    ("unit_test_run", "运行本地单元测试", re.compile(r"(?i)\b(?:pytest|unittest|vitest|npm\s+test)\b|单元测试|跑测试")),
    ("search_list", "列表搜索筛选", re.compile(r"(?i)\b(?:search_files|filter\s+list)\b|搜索|筛选")),
    ("summary_report", "生成汇总报告", re.compile(r"(?i)\b(?:summarize|summary\s+report)\b|汇总报告|简短报告")),
)


def is_dangerous_action(text: str) -> bool:
    """True for delete, overwrite, permission change or external network actions."""
    return bool(_DANGEROUS_RE.search(text or ""))


def _classify_low_risk(text: str) -> tuple[str, str] | None:
    if not text or is_dangerous_action(text):
        return None
    for key, label, pattern in _ACTION_PATTERNS:
        if pattern.search(text):
            return key, label
    return None


def discover_repeated_actions(
    db_path: str | Path,
    *,
    min_count: int = MIN_REPEAT_COUNT,
) -> list[dict[str, Any]]:
    """Scan local SQLite ``tasks`` read-only and surface repeated low-risk actions.

    Zero model calls. Never modifies the database. Dangerous actions (delete,
    overwrite, permission changes, external network) are always skipped.
    """
    path = Path(db_path)
    if not path.is_file():
        return []
    uri = f"file:{path.resolve().as_posix()}?mode=ro"
    counts: Counter[tuple[str, str]] = Counter()
    con = sqlite3.connect(uri, uri=True)
    try:
        rows = con.execute("SELECT title FROM tasks").fetchall()
    except sqlite3.Error:
        return []
    finally:
        con.close()

    for (title,) in rows:
        bucket = _classify_low_risk(str(title or ""))
        if bucket is not None:
            counts[bucket] += 1

    suggestions: list[dict[str, Any]] = []
    for (key, label), count in counts.most_common():
        if count >= min_count:
            suggestions.append({
                "action_key": key,
                "label": label,
                "count": count,
                "prompt": PROMPT_TEMPLATE.format(count=count),
                "options": list(OPTIONS),
            })
    return suggestions
