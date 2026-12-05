"""Google Antigravity CLI (`agy --print=... --output-format stream-json`) headless runner."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from coding_bot.runners.base import AgentRunner

_EFFORT_SUFFIX_RE = re.compile(r"-(?:low|medium|high|xhigh|max)$", re.IGNORECASE)


def _iter_json_objects(raw: str) -> list[dict[str, Any]]:
    """Parse either a single JSON object or NDJSON stream-json lines."""
    stripped = raw.strip()
    if not stripped:
        return []
    if "\n" not in stripped:
        try:
            obj = json.loads(stripped)
            return [obj] if isinstance(obj, dict) else []
        except json.JSONDecodeError:
            return []

    objs: list[dict[str, Any]] = []
    for line in stripped.splitlines():
        ln = line.strip()
        if not ln or not ln.startswith("{"):
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                objs.append(obj)
        except json.JSONDecodeError:
            continue
    if objs:
        return objs
    try:
        obj = json.loads(stripped)
        return [obj] if isinstance(obj, dict) else []
    except json.JSONDecodeError:
        return []


class AgyRunner(AgentRunner):
    """Drives `agy --print=<prompt>` with stream-json progress, sandbox/yolo, and --resume."""

    supports_resume: bool = True

    def build_command(
        self,
        *,
        worktree_path: Path,
        prompt: str,
        mode: str,
        model_id: str,
        effort: str,
        output_file: Path,
        extra_dirs: tuple[Path, ...] = (),
        skip_permissions: bool = False,
        resume_session_id: str = "",
    ) -> tuple[list[str], str | None]:
        cmd = [
            self.cfg.bin,
            "--model",
            model_id,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
        ]
        if effort and not _EFFORT_SUFFIX_RE.search(model_id):
            cmd.extend(["--effort", effort])

        if resume_session_id:
            cmd.extend(["--resume", resume_session_id])

        if skip_permissions:
            cmd.append("--dangerously-skip-permissions")
            if mode in ("fix", "dev"):
                cmd.extend(["--mode", "auto"])
        elif mode in ("fix", "dev"):
            cmd.extend(["--mode", "auto"])
        else:
            cmd.append("--sandbox")

        seen_dirs: set[str] = set()
        for d in extra_dirs:
            ds = str(Path(d).expanduser())
            if ds not in seen_dirs:
                seen_dirs.add(ds)
                cmd.extend(["--add-dir", ds])

        if self.cfg.extra_args:
            cmd.extend(self.cfg.extra_args)

        if len(prompt.encode("utf-8")) > 180_000:
            prompt_file = output_file.with_suffix(".prompt.md")
            prompt_file.write_text(prompt, encoding="utf-8")
            pdir = str(prompt_file.parent)
            if pdir not in seen_dirs:
                seen_dirs.add(pdir)
                cmd.extend(["--add-dir", pdir])
            cmd.append(
                f"--print=Read and follow the complete instructions in {prompt_file}."
            )
        else:
            cmd.append(f"--print={prompt}")

        return cmd, None

    def parse_stream_event(self, line: str) -> dict[str, Any] | None:
        ln = line.strip()
        if not ln.startswith("{"):
            return None
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            return None
        if not isinstance(obj, dict):
            return None

        ev_type = str(obj.get("event") or "")
        info: dict[str, Any] = {}

        if ev_type == "init":
            if obj.get("conversation_id"):
                info["session_id"] = str(obj["conversation_id"]).strip()
            info["summary"] = "session initialized"
            return info

        if ev_type == "step_update":
            su = obj.get("step_update") or {}
            if not isinstance(su, dict):
                return None
            if su.get("conversation_id"):
                info["session_id"] = str(su["conversation_id"]).strip()
            step_type = str(su.get("step_type") or "step")
            state = str(su.get("state") or "")
            tool_name = str(su.get("tool_name") or su.get("name") or "")
            if state == "DONE":
                info["step_inc"] = True
            label = f"{step_type} ({tool_name})" if tool_name else step_type
            info["summary"] = f"{label} [{state}]" if state else label
            usage = su.get("usage")
            if isinstance(usage, dict) and usage.get("total_tokens"):
                info["total_tokens"] = int(usage["total_tokens"])
            return info

        if ev_type == "result":
            res = obj.get("result") or {}
            if isinstance(res, dict):
                if res.get("conversation_id"):
                    info["session_id"] = str(res["conversation_id"]).strip()
                usage = res.get("usage")
                if isinstance(usage, dict) and usage.get("total_tokens"):
                    info["total_tokens"] = int(usage["total_tokens"])
                info["summary"] = f"completed ({res.get('status', 'DONE')})"
            return info

        return None

    def extract_session_id(
        self,
        stdout: str,
        stderr: str,
        argv: list[str] | None = None,
    ) -> str:
        for obj in _iter_json_objects(stdout):
            if obj.get("conversation_id"):
                return str(obj["conversation_id"]).strip()
            for nested_key in ("result", "step_update"):
                nested = obj.get(nested_key)
                if isinstance(nested, dict) and nested.get("conversation_id"):
                    return str(nested["conversation_id"]).strip()
        return ""

    def extract_usage(self, stdout: str, stderr: str) -> tuple[int, int, int]:
        best_in = 0
        best_out = 0
        best_tot = 0
        for obj in _iter_json_objects(stdout):
            candidates = [obj.get("usage")]
            for nested_key in ("result", "step_update"):
                nested = obj.get(nested_key)
                if isinstance(nested, dict):
                    candidates.append(nested.get("usage"))
            for u in candidates:
                if not isinstance(u, dict):
                    continue
                in_t = int(u.get("input_tokens") or 0)
                out_t = int(u.get("output_tokens") or 0)
                tot_t = int(u.get("total_tokens") or (in_t + out_t))
                if tot_t >= best_tot:
                    best_in, best_out, best_tot = in_t, out_t, tot_t
        return (best_in, best_out, best_tot)

    def parse_output(self, stdout: str, stderr: str, output_file: Path) -> str:
        raw = stdout.strip()
        if not raw:
            return stderr.strip()

        objs = _iter_json_objects(raw)
        if not objs:
            return raw

        # Prefer final stream-json `result` event or single-JSON response.
        for obj in reversed(objs):
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                res = obj["result"]
                for key in ("response", "result", "text", "output"):
                    if key in res and res[key] is not None:
                        return str(res[key]).strip()
            for key in ("result", "response", "text", "output"):
                if key in obj and obj[key] is not None and not isinstance(obj[key], dict):
                    return str(obj[key]).strip()

        # Fallback: assemble streamed text_delta chunks if result event was truncated.
        deltas: list[str] = []
        for obj in objs:
            su = obj.get("step_update")
            if isinstance(su, dict) and su.get("text_delta"):
                deltas.append(str(su["text_delta"]))
        if deltas:
            return "".join(deltas).strip()
        return raw

    def check_result_error(self, stdout: str, stderr: str) -> str:
        objs = _iter_json_objects(stdout)
        for obj in reversed(objs):
            if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                res = obj["result"]
                status = str(res.get("status") or "").strip()
                err = str(res.get("error") or res.get("error_message") or "").strip()
                if status and status.upper() not in ("SUCCESS", "OK", "DONE", "COMPLETED"):
                    detail = err or str(res.get("response") or "")[:400]
                    return f"agy result status={status}: {detail}".strip(": ")
                if err:
                    return f"agy result error: {err}"
                return ""
            if obj.get("event") == "error":
                err = str(obj.get("error") or obj.get("message") or obj)
                return f"agy stream error: {err[:400]}"
        return ""
