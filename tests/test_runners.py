"""Tests for agy, claude, and codex headless CLI runners."""

from __future__ import annotations

import sys
import tempfile
import threading
import unittest
from pathlib import Path

from coding_bot.config import AgentConfig
from coding_bot.runners.agy import AgyRunner
from coding_bot.runners.claude import ClaudeRunner
from coding_bot.runners.codex import CodexRunner


class RunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work_root = Path(self._tmp.name)
        self.wt = self.work_root / "wt"
        self.wt.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_claude_argv_and_readonly_vs_write(self) -> None:
        runner = ClaudeRunner(
            AgentConfig(name="claude", bin="claude", default_model="sonnet", max_budget_usd=3.5),
            self.work_root,
        )
        ro_cmd, ro_in = runner.build_command(
            worktree_path=self.wt,
            prompt="review this",
            mode="review",
            model_id="opus",
            effort="high",
            output_file=self.work_root / "out.txt",
        )
        self.assertEqual(ro_in, "review this")
        self.assertIn("--restricted", ro_cmd)
        self.assertIn("--strict-mcp-config", ro_cmd)
        self.assertIn("--effort", ro_cmd)
        self.assertIn("high", ro_cmd)

        wr_cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="fix bug",
            mode="fix",
            model_id="sonnet",
            effort="medium",
            output_file=self.work_root / "out.txt",
        )
        self.assertIn("--permission-mode", wr_cmd)
        self.assertIn("acceptEdits", wr_cmd)
        self.assertIn("--max-budget-usd", wr_cmd)
        self.assertEqual(runner.parse_output('{"result": "ok"}', "", self.work_root / "out.txt"), "ok")

    def test_codex_argv_and_output_file_parsing(self) -> None:
        runner = CodexRunner(
            AgentConfig(name="codex", bin="codex", default_model="gpt-5"),
            self.work_root,
        )
        out_file = self.work_root / "last.txt"
        ro_cmd, ro_in = runner.build_command(
            worktree_path=self.wt,
            prompt="debug it",
            mode="debug",
            model_id="gpt-5",
            effort="xhigh",
            output_file=out_file,
        )
        self.assertEqual(ro_in, "debug it")
        self.assertEqual(ro_cmd[:2], ["codex", "exec"])
        self.assertIn('model_reasoning_effort="xhigh"', ro_cmd)
        self.assertIn("read-only", ro_cmd)
        self.assertEqual(ro_cmd[-1], "-")

        wr_cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="implement",
            mode="dev",
            model_id="gpt-5",
            effort="high",
            output_file=out_file,
        )
        self.assertIn("workspace-write", wr_cmd)
        self.assertIn("--approve-for-me", wr_cmd)

        out_file.write_text("Final answer from codex", encoding="utf-8")
        self.assertEqual(runner.parse_output("", "", out_file), "Final answer from codex")

    def test_agy_argv_and_real_subprocess_timeout_and_cancel(self) -> None:
        runner = AgyRunner(
            AgentConfig(name="agy", bin="agy", default_model="gemini-4-neon"),
            self.work_root,
        )
        ro_cmd, ro_in = runner.build_command(
            worktree_path=self.wt,
            prompt="big prompt",
            mode="review",
            model_id="gemini-4-neon",
            effort="high",
            output_file=self.work_root / "o.txt",
        )
        self.assertIsNone(ro_in)
        self.assertNotIn("--mode", ro_cmd)
        self.assertIn("--model", ro_cmd)
        self.assertIn("gemini-4-neon", ro_cmd)
        self.assertIn("--effort", ro_cmd)
        self.assertIn("--disable-slash-commands", ro_cmd)
        self.assertIn("--print=big prompt", ro_cmd)

        wr_cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="fix",
            mode="fix",
            model_id="gemini-4-neon",
            effort="high",
            output_file=self.work_root / "o.txt",
        )
        self.assertIn("--mode", wr_cmd)

        # Read-only agy uses --sandbox; write/skip_permissions uses --dangerously-skip-permissions + --add-dir
        self.assertIn("--sandbox", ro_cmd)
        self.assertNotIn("--dangerously-skip-permissions", ro_cmd)

        yolo_cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="fix",
            mode="fix",
            model_id="gemini-4-neon-high",
            effort="high",
            output_file=self.work_root / "o.txt",
            extra_dirs=(self.work_root,),
            skip_permissions=True,
        )
        self.assertIn("--dangerously-skip-permissions", yolo_cmd)
        self.assertIn("--add-dir", yolo_cmd)
        self.assertIn(str(self.work_root), yolo_cmd)
        self.assertNotIn("--sandbox", yolo_cmd)
        self.assertEqual(
            runner.extract_session_id('{"conversation_id": "conv-abc-123", "response": "ok"}', ""),
            "conv-abc-123",
        )

        # Claude skip_permissions + --session-id + --add-dir
        claude = ClaudeRunner(
            AgentConfig(name="claude", bin="claude", default_model="sonnet", max_budget_usd=3.5),
            self.work_root,
        )
        cl_yolo, _ = claude.build_command(
            worktree_path=self.wt,
            prompt="dev",
            mode="dev",
            model_id="opus",
            effort="high",
            output_file=self.work_root / "c.txt",
            extra_dirs=(self.work_root,),
            skip_permissions=True,
        )
        self.assertIn("--dangerously-skip-permissions", cl_yolo)
        self.assertIn("--session-id", cl_yolo)
        self.assertIn("--add-dir", cl_yolo)
        self.assertTrue(len(claude.extract_session_id("", "", argv=cl_yolo)) > 10)

        # Codex skip_permissions + --add-dir
        codex = CodexRunner(
            AgentConfig(name="codex", bin="codex", default_model="gpt-5"),
            self.work_root,
        )
        cx_yolo, _ = codex.build_command(
            worktree_path=self.wt,
            prompt="dev",
            mode="dev",
            model_id="gpt-5",
            effort="high",
            output_file=self.work_root / "x.txt",
            extra_dirs=(self.work_root,),
            skip_permissions=True,
        )
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", cx_yolo)
        self.assertIn("--add-dir", cx_yolo)

        suffixed_cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="ask",
            mode="ask",
            model_id="gemini-4-neon-high",
            effort="medium",
            output_file=self.work_root / "o.txt",
        )
        self.assertIn("gemini-4-neon-high", suffixed_cmd)
        self.assertNotIn("--effort", suffixed_cmd)
        self.assertIn("auto", wr_cmd)

        # Exercise real subprocess timeout/cancellation in base.execute()
        class SleepRunner(AgyRunner):
            def build_command(self, **kwargs):
                return [sys.executable, "-c", "import time; time.sleep(10)"], None

        sleep_runner = SleepRunner(
            AgentConfig(name="agy", bin=sys.executable, default_model="m"),
            self.work_root,
        )
        ev = threading.Event()
        threading.Timer(0.2, ev.set).start()
        res = sleep_runner.execute(
            job_id="cancel-test",
            worktree_path=self.wt,
            prompt="p",
            mode="ask",
            model_id="m",
            effort="low",
            timeout_sec=10,
            cancel_event=ev,
        )
        self.assertFalse(res.success)
        self.assertIn("cancelled", res.error_message.lower())

    def test_agy_stream_json_usage_resume_and_idle_stall(self) -> None:
        runner = AgyRunner(
            AgentConfig(name="agy", bin="agy", default_model="gemini-4-neon-high"),
            self.work_root,
        )
        cmd, _ = runner.build_command(
            worktree_path=self.wt,
            prompt="continue",
            mode="dev",
            model_id="gemini-4-neon-high",
            effort="high",
            output_file=self.work_root / "o.txt",
            skip_permissions=True,
            resume_session_id="conv-prev-99",
        )
        self.assertIn("stream-json", cmd)
        self.assertIn("--resume", cmd)
        self.assertIn("conv-prev-99", cmd)

        ndjson = (
            '{"event":"init","conversation_id":"conv-live-1","init":{"model":"gemini-4-neon-high"}}\n'
            '{"event":"step_update","step_update":{"conversation_id":"conv-live-1","step_index":1,"state":"DONE","step_type":"agent_response","usage":{"input_tokens":500,"output_tokens":50,"total_tokens":550}}}\n'
            '{"event":"result","result":{"conversation_id":"conv-live-1","status":"SUCCESS","response":"Final PONG","usage":{"input_tokens":500,"output_tokens":50,"total_tokens":550}}}\n'
        )
        self.assertEqual(runner.extract_session_id(ndjson, ""), "conv-live-1")
        self.assertEqual(runner.extract_usage(ndjson, ""), (500, 50, 550))
        self.assertEqual(runner.parse_output(ndjson, "", self.work_root / "o.txt"), "Final PONG")

        # Real subprocess idle-stall timeout triggers before wall-clock timeout
        class StallRunner(AgyRunner):
            def build_command(self, **kwargs):
                script = (
                    'import sys, time; '
                    'print(\'{"event":"init","conversation_id":"conv-stall-1"}\', flush=True); '
                    'time.sleep(10)'
                )
                return [sys.executable, "-c", script], None

        stall_runner = StallRunner(
            AgentConfig(name="agy", bin=sys.executable, default_model="m"),
            self.work_root,
        )
        progress_events: list[dict] = []
        res = stall_runner.execute(
            job_id="stall-test",
            worktree_path=self.wt,
            prompt="p",
            mode="ask",
            model_id="m",
            effort="low",
            timeout_sec=30,
            idle_timeout_sec=1,
            on_progress=progress_events.append,
        )
        self.assertFalse(res.success)
        self.assertTrue(res.stalled)
        self.assertEqual(res.session_id, "conv-stall-1")
        self.assertTrue(len(progress_events) >= 1)

    def test_error_classification_and_zero_exit_result_status_failure(self) -> None:
        from coding_bot.runners.base import classify_cli_error

        self.assertEqual(classify_cli_error("HTTP 429 RESOURCE_EXHAUSTED Retry-After: 45"), ("rate_limit", 45.0))
        self.assertEqual(classify_cli_error("429 too many requests, try again in 4 hours"), ("quota", 14400.0))
        self.assertEqual(classify_cli_error("insufficient_quota: billing limit"), ("quota", None))
        self.assertEqual(classify_cli_error("401 Unauthorized: not logged in"), ("auth", None))
        self.assertEqual(classify_cli_error("503 Service Unavailable (UNEXPECTED_EOF)"), ("transient", None))
        self.assertEqual(classify_cli_error("Invalid model: foo-bar"), ("invalid_request", None))

        # AgyRunner catches exit_code == 0 when result.status != SUCCESS
        class ErrorStatusAgy(AgyRunner):
            def build_command(self, **kwargs):
                payload = (
                    '{"event":"init","conversation_id":"conv-rl-1"}\n'
                    '{"event":"result","result":{"conversation_id":"conv-rl-1","status":"RATE_LIMITED","error":"429 RESOURCE_EXHAUSTED retry-after: 25"}}'
                )
                return [sys.executable, "-c", f"print({payload!r})"], None

        err_runner = ErrorStatusAgy(
            AgentConfig(name="agy", bin=sys.executable, default_model="m"),
            self.work_root,
        )
        res = err_runner.execute(
            job_id="rl-zero-exit",
            worktree_path=self.wt,
            prompt="p",
            mode="ask",
            model_id="m",
            effort="low",
            timeout_sec=10,
        )
        self.assertFalse(res.success)
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.error_category, "rate_limit")
        self.assertEqual(res.retry_after_sec, 25.0)
        self.assertEqual(res.session_id, "conv-rl-1")

        # ClaudeRunner catches exit_code == 0 when is_error == True
        c_runner = ClaudeRunner(
            AgentConfig(name="claude", bin="claude", default_model="sonnet"),
            self.work_root,
        )
        self.assertIn("is_error=true", c_runner.check_result_error('{"is_error": true, "result": "401 unauthorized"}', ""))
        self.assertEqual(c_runner.check_result_error('{"is_error": false, "result": "ok"}', ""), "")


if __name__ == "__main__":
    unittest.main()
