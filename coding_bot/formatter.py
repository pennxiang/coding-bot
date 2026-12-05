"""Comment formatting, JSON extraction, metadata injection, and PR template validation."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from typing import Any

from coding_bot.models import ParsedCommand

_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.DOTALL)
_HEADING_RE = re.compile(r"^(#{2,3})\s+(.+?)\s*$", re.MULTILINE)
_VERDICT_LABELS = {
    "approve": "Approve ✅",
    "request_changes": "Request Changes 🛠️",
    "comment": "Comment 💬",
}


def extract_json_block(text: str) -> dict[str, Any] | None:
    """Extract the last valid JSON object from raw text or fenced ```json blocks."""
    stripped = text.strip()
    if not stripped:
        return None

    # 1. Try direct parse if whole response is JSON.
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            obj = json.loads(stripped)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

    # 2. Try fenced ```json ... ``` blocks (prefer the last valid one).
    matches = _FENCED_JSON_RE.findall(stripped)
    for block in reversed(matches):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 3. Fallback: scan from last '{' to matching '}' via raw_decode.
    decoder = json.JSONDecoder()
    for idx in range(len(stripped) - 1, -1, -1):
        if stripped[idx] != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(stripped[idx:])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    return None


def render_placeholder(
    marker: str,
    cmd: ParsedCommand,
    status_text: str,
    *,
    bot_name: str = "Coding Bot",
) -> str:
    """Render immediate placeholder comment echoing parsed command parameters."""
    mode_label = f"{cmd.mode} (deep)" if cmd.mode == "review" and cmd.deep else cmd.mode
    return (
        f"{marker}\n"
        f"🧪 **{bot_name}已接单** | 引擎：`{cmd.backend}` | 模型：`{cmd.model_id}` | "
        f"推理：`{cmd.effort}` | 模式：`{mode_label}`\n\n"
        f"> 状态：{status_text}"
    )


def _format_meta_line(meta: dict[str, Any]) -> str:
    backend = meta.get("backend", "unknown")
    model_id = meta.get("model_id", "unknown")
    effort = meta.get("effort", "unknown")
    mode = meta.get("mode", "unknown")
    elapsed = meta.get("elapsed_sec")
    elapsed_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "-"
    parts = [
        f"**Tool**: `{backend}` (`{model_id}`, effort: `{effort}`)",
        f"**Mode**: `{mode}`",
    ]
    range_str = meta.get("range")
    if range_str:
        parts.append(f"**Range**: `{range_str}`")
    parts.append(f"**Elapsed**: `{elapsed_str}`")
    return "> " + " · ".join(parts)


def render_review_comment(
    *,
    marker: str,
    review_data: dict[str, Any] | None,
    raw_text: str,
    meta: dict[str, Any],
    confidence_threshold: int = 80,
    custom_formatter_cmd: str = "",
) -> str:
    """Render structured review findings into Markdown (or delegate to custom formatter)."""
    if custom_formatter_cmd:
        payload = {
            "marker": marker,
            "meta": meta,
            "confidence_threshold": confidence_threshold,
            "review": review_data,
            "raw_text": raw_text,
        }
        proc = subprocess.run(
            shlex.split(custom_formatter_cmd),
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            rendered = proc.stdout.strip()
            if marker not in rendered:
                rendered = f"{marker}\n{rendered}"
            return rendered

    if not review_data:
        return render_standard_comment(
            marker=marker,
            title="🧪 PR Review",
            body=raw_text.strip() or "(Empty model response)",
            meta=meta,
        )

    raw_findings = review_data.get("findings") or []
    kept: list[dict[str, Any]] = []
    filtered_count = 0
    for f in raw_findings:
        if not isinstance(f, dict):
            continue
        conf = f.get("confidence", 0)
        try:
            conf_int = int(conf)
        except (TypeError, ValueError):
            conf_int = 0
        if conf_int >= confidence_threshold:
            kept.append(f)
        else:
            filtered_count += 1

    buckets: dict[str, list[dict[str, Any]]] = {
        "critical": [],
        "required": [],
        "optional": [],
    }
    for f in kept:
        sev = str(f.get("severity") or "optional").lower()
        if sev not in buckets:
            sev = "optional"
        buckets[sev].append(f)

    verdict_key = str(review_data.get("verdict") or "comment").lower()
    if buckets["critical"] or buckets["required"]:
        if verdict_key == "approve":
            verdict_key = "request_changes"
    verdict_label = _VERDICT_LABELS.get(verdict_key, verdict_key)

    counts_str = (
        f"🔴 {len(buckets['critical'])} Critical · "
        f"🟡 {len(buckets['required'])} Required · "
        f"🔵 {len(buckets['optional'])} Optional"
    )
    if filtered_count:
        counts_str += f" *(filtered {filtered_count} low-confidence <{confidence_threshold})*"

    lines: list[str] = [
        marker,
        f"## 🧪 PR Review — {verdict_label}",
        "",
        _format_meta_line(meta),
        f"> **Findings**: {counts_str}",
        "",
        "### 摘要",
        str(review_data.get("summary") or "未提供摘要。").strip(),
    ]

    def _render_finding_list(header: str, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        lines.extend(["", header])
        for idx, item in enumerate(items, 1):
            cat = item.get("category") or "general"
            fpath = item.get("file") or "<unknown>"
            flines = item.get("lines") or "?"
            conf = item.get("confidence", "?")
            title = item.get("title") or "Finding"
            sec_badge = " 🔒" if item.get("security") else ""
            lines.append(
                f"{idx}. **[{cat}]{sec_badge} {title}** (`{fpath}:{flines}`, confidence: {conf})"
            )
            if item.get("problem"):
                lines.append(f"   - **问题**：{item['problem']}")
            if item.get("impact"):
                lines.append(f"   - **影响**：{item['impact']}")
            if item.get("suggestion"):
                lines.append(f"   - **建议**：{item['suggestion']}")

    _render_finding_list("### 🔴 Critical（阻断合入）", buckets["critical"])
    _render_finding_list("### 🟡 Required（建议合入前修复）", buckets["required"])

    test_gaps = [str(x) for x in (review_data.get("test_gaps") or []) if str(x).strip()]
    if test_gaps:
        lines.extend(["", "### 🧪 测试与验证缺口"])
        for gap in test_gaps:
            lines.append(f"- {gap}")

    unchecked = [str(x) for x in (review_data.get("unchecked_scope") or []) if str(x).strip()]
    lenses_used = meta.get("lenses") or []
    if buckets["optional"] or lenses_used or unchecked:
        lines.extend(
            [
                "",
                "<details>",
                f"<summary>🔵 Optional（{len(buckets['optional'])} 条）与审查明细</summary>",
                "",
            ]
        )
        for item in buckets["optional"]:
            fpath = item.get("file") or "<unknown>"
            flines = item.get("lines") or "?"
            title = item.get("title") or item.get("problem") or "Optional improvement"
            lines.append(f"- `{fpath}:{flines}`: {title} — {item.get('suggestion', '')}")
        if lenses_used:
            lines.append(f"- **Lenses**: `{', '.join(lenses_used)}`")
        if unchecked:
            lines.append("- **Unchecked scope**: " + "; ".join(unchecked))
        lines.extend(["", "</details>"])

    return "\n".join(lines).strip()


def render_standard_comment(
    *,
    marker: str,
    title: str,
    body: str,
    meta: dict[str, Any] | None = None,
) -> str:
    """Render non-review replies (ask/debug/plan/fix/dev/control/error)."""
    lines = [marker, f"## {title}"]
    if meta:
        lines.extend(["", _format_meta_line(meta)])
    lines.extend(["", body.strip()])
    return "\n".join(lines).strip()


def validate_pr_body_against_template(pr_body: str, template_text: str) -> list[str]:
    """Return warning messages if required template headings are missing or TBD left untouched."""
    warnings: list[str] = []
    if not template_text.strip():
        return warnings

    expected_headings = [m.group(2).strip() for m in _HEADING_RE.finditer(template_text)]
    body_headings = {m.group(2).strip().lower() for m in _HEADING_RE.finditer(pr_body)}
    for heading in expected_headings:
        if heading.lower() not in body_headings:
            warnings.append(f"Missing PR template section `## {heading}`")

    if re.search(r"^\s*-\s*TBD\s*$", pr_body, re.MULTILINE | re.IGNORECASE):
        warnings.append("PR body still contains untouched `- TBD` placeholder")

    return warnings
