"""Subscription quota inspection (`agy usage --json`) and daily budget formatting."""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class QuotaBucket:
    """One quota window returned by `agy usage --json`."""

    group: str
    bucket_id: str
    name: str
    window: str
    remaining_fraction: float
    reset_time: str = ""

    @property
    def remaining_pct(self) -> float:
        return round(max(0.0, min(1.0, self.remaining_fraction)) * 100.0, 1)


@dataclass(frozen=True)
class QuotaReport:
    """Normalized subscription quota snapshot."""

    buckets: tuple[QuotaBucket, ...] = ()
    raw_text: str = ""
    error: str = ""


def fetch_agy_usage(
    agy_bin: str = "agy",
    *,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
    timeout_sec: int = 30,
) -> QuotaReport:
    """Invoke `agy usage --json` and parse group/bucket remaining fractions."""
    try:
        proc = run_cmd(
            [agy_bin, "usage", "--json"],
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except FileNotFoundError:
        return QuotaReport(error=f"CLI binary '{agy_bin}' not found in PATH")
    except subprocess.SubprocessError as exc:
        return QuotaReport(error=f"Failed to query {agy_bin} usage: {exc}")

    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()[:300]
        return QuotaReport(error=f"{agy_bin} usage failed (exit {proc.returncode}): {err}")

    raw = (proc.stdout or "").strip()
    if not raw:
        return QuotaReport(error=f"{agy_bin} usage returned empty output")

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return QuotaReport(raw_text=raw)

    raw_text = str(data.get("response") or "").strip()
    groups = ((data.get("command") or {}).get("data") or {}).get("groups") or []
    buckets: list[QuotaBucket] = []
    for grp in groups:
        if not isinstance(grp, dict):
            continue
        grp_name = str(grp.get("name") or "Unknown")
        for b in grp.get("buckets") or []:
            if not isinstance(b, dict):
                continue
            try:
                frac = float(b.get("remaining_fraction", 1.0))
            except (TypeError, ValueError):
                frac = 1.0
            buckets.append(
                QuotaBucket(
                    group=grp_name,
                    bucket_id=str(b.get("id") or ""),
                    name=str(b.get("name") or ""),
                    window=str(b.get("window") or ""),
                    remaining_fraction=frac,
                    reset_time=str(b.get("reset_time") or ""),
                )
            )
    return QuotaReport(buckets=tuple(buckets), raw_text=raw_text)


def find_low_quota_buckets(report: QuotaReport, threshold_pct: int) -> list[QuotaBucket]:
    """Return quota buckets whose remaining percentage is at or below `threshold_pct`."""
    if threshold_pct <= 0 or not report.buckets:
        return []
    return [b for b in report.buckets if b.remaining_pct <= float(threshold_pct)]


def format_quota_markdown(
    report: QuotaReport,
    daily_usage: dict[str, int],
    *,
    max_daily_jobs: int = 0,
    max_daily_tokens: int = 0,
    warn_threshold_pct: int = 15,
) -> str:
    """Format daily local usage + live `agy usage` buckets into Markdown."""
    jobs_limit = f" / `{max_daily_jobs}`" if max_daily_jobs > 0 else "（无上限）"
    tok_limit = f" / `{max_daily_tokens:,}`" if max_daily_tokens > 0 else "（无上限）"
    lines = [
        "### 今日本地统计（UTC）",
        f"- **任务数**：`{daily_usage.get('jobs', 0)}`{jobs_limit}",
        f"- **Token 消耗**：总计 `{daily_usage.get('total_tokens', 0):,}`"
        f"（输入 `{daily_usage.get('input_tokens', 0):,}` / 输出 `{daily_usage.get('output_tokens', 0):,}`）{tok_limit}",
    ]

    if report.error:
        lines.extend(["", "### 订阅配额（`agy usage`）", f"- ⚠️ 查询失败：`{report.error}`"])
        return "\n".join(lines)

    if report.buckets:
        lines.extend(
            [
                "",
                "### 订阅配额（`agy usage`）",
                "| 模型分组 | 窗口 | 剩余额度 | 重置时间 (UTC) |",
                "| --- | --- | --- | --- |",
            ]
        )
        for b in report.buckets:
            flag = " ⚠️" if b.remaining_pct <= float(warn_threshold_pct) else ""
            reset = b.reset_time if b.reset_time and not b.reset_time.startswith("1970-") else "-"
            lines.append(f"| {b.group} | `{b.window}` | **{b.remaining_pct:.1f}%**{flag} | `{reset}` |")
    elif report.raw_text:
        lines.extend(["", "### 订阅配额（`agy usage`）", f"```text\n{report.raw_text}\n```"])

    return "\n".join(lines)
