"""Tests for zero-dependency HTTP API runners, CLI API key injection, session GC, and runner registry."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
import urllib.error
from dataclasses import replace
from email.message import Message
from pathlib import Path
from unittest import mock

from coding_bot.config import AgentConfig
from coding_bot.gc import LifecycleCleaner
from coding_bot.git_ops import GitWorkspaceManager
from coding_bot.runners import create_runner, register_runner_type
from coding_bot.runners.api import AnthropicAPIRunner, OpenAIAPIRunner
from coding_bot.runners.base import AgentRunner
from coding_bot.runners.claude import ClaudeRunner
from coding_bot.runners.codex import CodexRunner
from coding_bot.store import StateStore
from tests.helpers import make_test_config


class _FakeHTTPResp:
    def __init__(self, data: dict) -> None:
        self._raw = json.dumps(data).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


class ApiRunnerTests(unittest.TestCase):
    def test_openai_api_runner_tool_loop_write_edit_cmd_and_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            (wt / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
            work_root = tmp_path / "work"

            cfg = AgentConfig(
                name="custom_oai",
                type="openai_api",
                base_url="https://llm.example.com/v1",
                api_key_env="TEST_OAI_KEY",
                default_model="demo-model",
                extra_headers={"X-Tenant": "team-a"},
            )

            requests_seen: list[tuple[str, dict, dict]] = []
            responses = [
                # Turn 1: list_dir + read_file
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc1",
                                        "type": "function",
                                        "function": {"name": "list_dir", "arguments": "{}"},
                                    },
                                    {
                                        "id": "tc2",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": "app.py"}),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125},
                },
                # Turn 2: edit_file + run_command
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "tc3",
                                        "type": "function",
                                        "function": {
                                            "name": "edit_file",
                                            "arguments": json.dumps(
                                                {
                                                    "path": "app.py",
                                                    "old_text": "VALUE = 1",
                                                    "new_text": "VALUE = 2",
                                                }
                                            ),
                                        },
                                    },
                                    {
                                        "id": "tc4",
                                        "type": "function",
                                        "function": {
                                            "name": "run_command",
                                            "arguments": json.dumps({"command": "python3 -c 'import app; print(app.VALUE)'"}),
                                        },
                                    },
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 180, "completion_tokens": 40, "total_tokens": 220},
                },
                # Turn 3: final answer
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Updated VALUE to 2 and verified.",
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 210, "completion_tokens": 15, "total_tokens": 225},
                },
                # Turn 4 (resume call): final answer referencing prior history
                {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "Resumed session confirmed.",
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 250, "completion_tokens": 10, "total_tokens": 260},
                },
            ]

            def fake_urlopen(req, timeout=30):
                headers = {k.lower(): v for k, v in req.header_items()}
                body = json.loads(req.data.decode("utf-8"))
                requests_seen.append((req.full_url, headers, body))
                return _FakeHTTPResp(responses.pop(0))

            progress_events: list[dict] = []
            runner = OpenAIAPIRunner(cfg, work_root, urlopen=fake_urlopen)
            with mock.patch.dict(os.environ, {"TEST_OAI_KEY": "sk-oai-secret"}):
                self.assertEqual(runner.check_available(), "openai_api@https://llm.example.com/v1")
                res = runner.execute(
                    job_id="job-oai-1",
                    worktree_path=wt,
                    prompt="Change VALUE to 2",
                    mode="fix",
                    model_id="demo-model",
                    effort="high",
                    timeout_sec=60,
                    on_progress=progress_events.append,
                )
                self.assertTrue(res.success)
                self.assertEqual(res.text, "Updated VALUE to 2 and verified.")
                self.assertEqual(res.total_tokens, 570)
                self.assertTrue(res.session_id.startswith("api-"))
                self.assertEqual((wt / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
                self.assertEqual(len(progress_events), 3)

                # Verify URL, Bearer auth, and custom extra_headers
                self.assertEqual(requests_seen[0][0], "https://llm.example.com/v1/chat/completions")
                self.assertEqual(requests_seen[0][1].get("authorization"), "Bearer sk-oai-secret")
                self.assertEqual(requests_seen[0][1].get("x-tenant"), "team-a")

                # Verify API key is never leaked in log file
                log_text = Path(res.raw_log_path).read_text(encoding="utf-8")
                self.assertNotIn("sk-oai-secret", log_text)

                # Resume session
                res2 = runner.execute(
                    job_id="job-oai-2",
                    worktree_path=wt,
                    prompt="Summarize what we changed",
                    mode="ask",
                    model_id="demo-model",
                    effort="medium",
                    timeout_sec=60,
                    resume_session_id=res.session_id,
                )
                self.assertTrue(res2.success)
                self.assertEqual(res2.text, "Resumed session confirmed.")
                # Resumed request must include previous conversation messages
                resumed_msgs = requests_seen[-1][2]["messages"]
                self.assertGreater(len(resumed_msgs), 3)

                # Verify LifecycleCleaner removes local api-sessions/<session_id>.json
                app_cfg = replace(
                    make_test_config(work_root),
                    agents={**make_test_config(work_root).agents, "custom_oai": cfg},
                )
                store = StateStore(work_root / "state.db")
                try:
                    cleaner = LifecycleCleaner(
                        config=app_cfg,
                        store=store,
                        git_mgr=GitWorkspaceManager(work_root),
                        providers={},
                    )
                    self.assertTrue((work_root / "api-sessions" / f"{res.session_id}.json").is_file())
                    self.assertTrue(cleaner._cleanup_cli_session("custom_oai", res.session_id))
                    self.assertFalse((work_root / "api-sessions" / f"{res.session_id}.json").is_file())
                finally:
                    store.close()

    def test_anthropic_api_runner_tool_use_and_readonly_sandbox_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            (wt / "hello.txt").write_text("hello world\n", encoding="utf-8")
            outside = tmp_path / "secret.txt"
            outside.write_text("TOP_SECRET\n", encoding="utf-8")
            work_root = tmp_path / "work"

            cfg = AgentConfig(
                name="anthropic",
                type="anthropic_api",
                base_url="https://api.anthropic.com",
                api_key_env="TEST_ANT_KEY",
                default_model="claude-sonnet-4-20250514",
            )

            seen_payloads: list[tuple[str, dict, dict]] = []
            responses = [
                # Turn 1: model tries path traversal outside worktree AND grep_search
                {
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "tu_1",
                            "name": "read_file",
                            "input": {"path": str(outside)},
                        },
                        {
                            "type": "tool_use",
                            "id": "tu_2",
                            "name": "grep_search",
                            "input": {"pattern": "hello"},
                        },
                    ],
                    "usage": {"input_tokens": 50, "output_tokens": 30},
                },
                # Turn 2: final answer
                {
                    "content": [{"type": "text", "text": "Found hello in hello.txt."}],
                    "usage": {"input_tokens": 90, "output_tokens": 12},
                },
            ]

            def fake_urlopen(req, timeout=30):
                headers = {k.lower(): v for k, v in req.header_items()}
                body = json.loads(req.data.decode("utf-8"))
                seen_payloads.append((req.full_url, headers, body))
                return _FakeHTTPResp(responses.pop(0))

            runner = AnthropicAPIRunner(cfg, work_root, urlopen=fake_urlopen)
            with mock.patch.dict(os.environ, {"TEST_ANT_KEY": "ant-secret-key"}):
                res = runner.execute(
                    job_id="job-ant-1",
                    worktree_path=wt,
                    prompt="Inspect hello",
                    mode="ask",
                    model_id="claude-sonnet-4-20250514",
                    effort="medium",
                    timeout_sec=60,
                )

            self.assertTrue(res.success)
            self.assertEqual(res.text, "Found hello in hello.txt.")
            self.assertEqual(res.input_tokens, 140)
            self.assertEqual(res.output_tokens, 42)
            self.assertEqual(res.total_tokens, 182)

            # Endpoint, x-api-key header, and read-only mode (no write_file/edit_file/run_command)
            url, headers, payload1 = seen_payloads[0]
            self.assertEqual(url, "https://api.anthropic.com/v1/messages")
            self.assertEqual(headers.get("x-api-key"), "ant-secret-key")
            tool_names = {t["name"] for t in payload1["tools"]}
            self.assertEqual(tool_names, {"read_file", "list_dir", "grep_search"})

            # Path traversal was blocked and TOP_SECRET never leaked into turn-2 messages
            turn2_blocks = seen_payloads[1][2]["messages"][-1]["content"]
            self.assertIn("Access denied", turn2_blocks[0]["content"])
            self.assertNotIn("TOP_SECRET", json.dumps(turn2_blocks))
            self.assertIn("hello.txt", turn2_blocks[1]["content"])

    def test_api_runner_classifies_429_retry_after_and_401(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt = tmp_path / "wt"
            wt.mkdir()
            cfg = AgentConfig(
                name="openai",
                type="openai_api",
                base_url="https://api.openai.com/v1",
                api_key_env="TEST_OAI_KEY",
                default_model="gpt-4.1",
            )

            def raise_429(req, timeout=30):
                hdrs = Message()
                hdrs["Retry-After"] = "25"
                raise urllib.error.HTTPError(
                    req.full_url, 429, "Too Many Requests", hdrs, io.BytesIO(b'{"error":"rate_limit"}')
                )

            runner = OpenAIAPIRunner(cfg, tmp_path / "work", urlopen=raise_429)
            with mock.patch.dict(os.environ, {"TEST_OAI_KEY": "sk-1"}):
                res = runner.execute(
                    job_id="job-429",
                    worktree_path=wt,
                    prompt="hi",
                    mode="ask",
                    model_id="gpt-4.1",
                    effort="low",
                    timeout_sec=30,
                )
            self.assertFalse(res.success)
            self.assertEqual(res.error_category, "rate_limit")
            self.assertEqual(res.retry_after_sec, 25.0)

            # Missing key -> auth error without network call
            with mock.patch.dict(os.environ, {}, clear=True):
                res_auth = runner.execute(
                    job_id="job-auth",
                    worktree_path=wt,
                    prompt="hi",
                    mode="ask",
                    model_id="gpt-4.1",
                    effort="low",
                    timeout_sec=30,
                )
            self.assertFalse(res_auth.success)
            self.assertEqual(res_auth.error_category, "auth")

    def test_cli_runner_api_key_and_base_url_env_injection_and_registry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp)
            claude_cfg = AgentConfig(
                name="claude_api",
                type="claude",
                bin="claude",
                default_model="sonnet",
                api_key_env="TEST_CLAUDE_KEY",
                base_url="https://proxy.example.com/anthropic",
                env={"CUSTOM_FLAG": "1"},
            )
            codex_cfg = AgentConfig(
                name="codex_api",
                type="codex",
                bin="codex",
                default_model="gpt5",
                api_key_env="TEST_CODEX_KEY",
                base_url="https://proxy.example.com/v1",
            )
            with mock.patch.dict(
                os.environ,
                {"TEST_CLAUDE_KEY": "ant-cli-key", "TEST_CODEX_KEY": "oai-cli-key"},
            ):
                cr = create_runner("claude_api", claude_cfg, work_root)
                xr = create_runner("codex_api", codex_cfg, work_root)
                self.assertIsInstance(cr, ClaudeRunner)
                self.assertIsInstance(xr, CodexRunner)
                c_env = cr.build_env()
                x_env = xr.build_env()
                assert c_env is not None and x_env is not None
                self.assertEqual(c_env["ANTHROPIC_API_KEY"], "ant-cli-key")
                self.assertEqual(c_env["ANTHROPIC_BASE_URL"], "https://proxy.example.com/anthropic")
                self.assertEqual(c_env["CUSTOM_FLAG"], "1")
                self.assertEqual(x_env["OPENAI_API_KEY"], "oai-cli-key")
                self.assertEqual(x_env["OPENAI_BASE_URL"], "https://proxy.example.com/v1")

            # Extensible runner registry for downstream custom harnesses
            class _CustomHarness(AgentRunner):
                def build_command(self, **kwargs):
                    return ["custom-bin"], None

                def parse_output(self, stdout, stderr, output_file):
                    return stdout

            register_runner_type("custom_harness_test", _CustomHarness, is_api=False)
            custom_cfg = AgentConfig(
                name="my_harness", type="custom_harness_test", bin="custom-bin", default_model="v1"
            )
            inst = create_runner("my_harness", custom_cfg, work_root)
            self.assertIsInstance(inst, _CustomHarness)


if __name__ == "__main__":
    unittest.main()
