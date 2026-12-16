"""Unit tests for agent_workshop.collab.adapters."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from agent_workshop.collab import engine
from agent_workshop.collab.adapters import AdapterError, get_adapter, list_adapters
from agent_workshop.collab.policy import PolicyError
from agent_workshop.core.config import AppConfig, ConfigError, load_config
from agent_workshop.core.git_ops import GitContext


def _command(name: str, *, resume: bool = False, **overrides):
    adapter = get_adapter(name)
    options = dict(
        cwd=Path("."), prompt="inspect", sandbox="workspace-write", model=None, effort=None,
        extra_args=(), is_git_repo=True, last_message_path=Path("last_message.md"),
    )
    options.update(overrides)
    if resume:
        return adapter.build_resume_cmd(session_id="session-1", **options)
    return adapter.build_start_cmd(**options)


class AdaptersTests(unittest.TestCase):
    def test_config_rejects_backend_keys_that_collide_after_normalization(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config.toml"
            config.write_text('[collab.backends.dsh]\n[collab.backends." dsh "]\n', encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "Duplicate backend name"):
                load_config(config_path=config, env={})

    def test_registry_contains_builtin_adapters(self) -> None:
        self.assertEqual(
            list_adapters(), ("antigravity", "codex", "dsh", "gemini", "generic")
        )
        with self.assertRaises(AdapterError):
            get_adapter("unknown-backend")

    def test_codex_adapter_start_resume_and_parse(self) -> None:
        adapter = get_adapter("codex")
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            last_msg = cwd / "last_message.md"
            start_cmd = adapter.build_start_cmd(
                cwd=cwd,
                prompt="hello",
                sandbox="workspace-write",
                model="test-model",
                effort="high",
                extra_args=[],
                is_git_repo=False,
                last_message_path=last_msg,
            )
            self.assertEqual(start_cmd.argv[0], "codex")
            self.assertIn("exec", start_cmd.argv)
            self.assertIn("--skip-git-repo-check", start_cmd.argv)
            self.assertIn("-m", start_cmd.argv)
            self.assertEqual(start_cmd.stdin_text, "hello")

            resume_cmd = adapter.build_resume_cmd(
                cwd=cwd,
                session_id="thread-123",
                prompt="fix it",
                sandbox="workspace-write",
                model="test-model",
                effort="medium",
                extra_args=[],
                is_git_repo=True,
                last_message_path=last_msg,
            )
            self.assertIn("resume", resume_cmd.argv)
            self.assertIn('sandbox_mode="workspace-write"', resume_cmd.argv)
            self.assertIn("thread-123", resume_cmd.argv)

            events_file = cwd / "events.jsonl"
            events_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "thread.started", "thread_id": "thr_abc"}),
                        json.dumps(
                            {
                                "type": "item.completed",
                                "item": {"type": "agent_message", "text": "Done cleanly"},
                            }
                        ),
                        json.dumps({"type": "turn.completed", "usage": {"output_tokens": 42}}),
                    ]
                ),
                encoding="utf-8",
            )
            parsed = adapter.parse_events(events_file, last_msg)
            self.assertEqual(parsed.session_id, "thr_abc")
            self.assertEqual(parsed.usage, {"output_tokens": 42})
            self.assertEqual(parsed.last_message, "Done cleanly")

    def test_stream_json_adapters_require_boolean_container_setting(self) -> None:
        for name in ("gemini", "antigravity"):
            for resume, sandbox in ((False, "read-only"), (True, "workspace-write")):
                for value in ("false", "true", 0, 1, None):
                    with self.subTest(name=name, resume=resume, value=value):
                        with self.assertRaisesRegex(AdapterError, "use_container_sandbox.*boolean"):
                            _command(
                                name, resume=resume, sandbox=sandbox,
                                backend_config={"use_container_sandbox": value},
                            )

    def test_gemini_preserves_flag_order_and_plain_text_behavior(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            events = Path(tmp) / "events.jsonl"
            events.write_text("Plain output\n", encoding="utf-8")
            cmd = _command("gemini", resume=True, model="pro", effort="high",
                           extra_args=["--verbose"], backend_config={
                               "executable": ["wrapper", "gemini"], "use_container_sandbox": False,
                           })
            self.assertEqual(cmd.argv, (
                "wrapper", "gemini", "--resume", "session-1", "-p", "inspect",
                "--output-format", "stream-json", "--approval-mode", "auto_edit",
                "--model", "pro", "--verbose",
            ))
            self.assertIsNone(cmd.stdin_text)
            self.assertIsNone(get_adapter("gemini").parse_events(events).last_message)

    def test_gemini_adapter_sandbox_mapping_and_parse(self) -> None:
        adapter = get_adapter("gemini")
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            last_msg = cwd / "last_message.md"

            ro_cmd = adapter.build_start_cmd(
                cwd=cwd,
                prompt="inspect",
                sandbox="read-only",
                model="pro",
                effort=None,
                extra_args=[],
                is_git_repo=True,
                last_message_path=last_msg,
            )
            self.assertEqual(ro_cmd.argv[0], "gemini")
            self.assertEqual(ro_cmd.env_unset, ())
            self.assertIn("--approval-mode", ro_cmd.argv)
            self.assertIn("plan", ro_cmd.argv)
            self.assertNotIn("--yolo", ro_cmd.argv)
            self.assertNotIn("-y", ro_cmd.argv)

            ww_cmd = adapter.build_resume_cmd(
                cwd=cwd,
                session_id="gem-99",
                prompt="continue",
                sandbox="workspace-write",
                model="flash",
                effort=None,
                extra_args=[],
                is_git_repo=True,
                last_message_path=last_msg,
            )
            self.assertIn("--resume", ww_cmd.argv)
            self.assertIn("gem-99", ww_cmd.argv)
            self.assertEqual(ww_cmd.env_unset, ())
            self.assertIn("--sandbox", ww_cmd.argv)
            self.assertIn("auto_edit", ww_cmd.argv)

            events_file = cwd / "events.jsonl"
            events_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "init", "session_id": "gem-init-1"}),
                        json.dumps({"type": "message", "role": "assistant", "content": "Part 1 "}),
                        json.dumps({"type": "message", "role": "assistant", "content": "Part 2"}),
                        json.dumps({"type": "result", "stats": {"total_tokens": 100}}),
                    ]
                ),
                encoding="utf-8",
            )
            parsed = adapter.parse_events(events_file)
            self.assertEqual(parsed.session_id, "gem-init-1")
            self.assertEqual(parsed.usage, {"total_tokens": 100})
            self.assertEqual(parsed.last_message, "Part 1 Part 2")

    def test_antigravity_adapter_start_resume_and_parse(self) -> None:
        adapter = get_adapter("antigravity")
        ro_cmd = _command("antigravity", sandbox="read-only", model="pro", effort="high")
        self.assertEqual(ro_cmd.argv, (
            "agy", "--input-format", "text", "--output-format", "stream-json",
            "--mode", "plan", "--model", "pro", "--effort", "high",
        ))
        self.assertNotIn("-p", ro_cmd.argv)
        self.assertEqual(ro_cmd.stdin_text, "inspect")
        self.assertEqual(ro_cmd.env_overrides, {"AGY_EFFORT": "high"})

        ww_cmd = _command("antigravity", resume=True, prompt="continue", model="flash")
        self.assertEqual(ww_cmd.argv, (
            "agy", "--resume", "session-1", "--input-format", "text",
            "--output-format", "stream-json", "--sandbox", "--mode", "accept-edits",
            "--model", "flash",
        ))
        self.assertNotIn("-p", ww_cmd.argv)
        self.assertEqual(ww_cmd.stdin_text, "continue")
        self.assertEqual(ww_cmd.env_overrides, {})

        no_container = _command(
            "antigravity", extra_args=["--verbose"],
            backend_config={"executable": ["wrapper", "agy"], "use_container_sandbox": False},
        )
        self.assertEqual(no_container.argv, (
            "wrapper", "agy", "--input-format", "text", "--output-format", "stream-json",
            "--mode", "accept-edits", "--verbose",
        ))

        with tempfile.TemporaryDirectory() as tmp:
            events_file = Path(tmp) / "events.jsonl"
            events = [
                {"event": "init", "conversation_id": "agy-99"},
                {"event": "step_update", "step_update": {
                    "step_type": "agent_response", "text_delta": "Partial",
                }},
                {"event": "result", "result": {
                    "conversation_id": "other", "response": "Final answer",
                    "usage": {"total_tokens": 42},
                }},
            ]
            events_file.write_text(
                "\n".join(map(json.dumps, events)), encoding="utf-8",
            )
            parsed = adapter.parse_events(events_file)
            self.assertEqual(parsed.session_id, "agy-99")
            self.assertEqual(parsed.usage, {"total_tokens": 42})
            self.assertEqual(parsed.last_message, "Final answer")

            events_file.write_text(
                "\n".join(
                    [
                        json.dumps({"type": "init", "session_id": "agy-init-1"}),
                        json.dumps({"type": "message", "role": "assistant", "content": "Part A "}),
                        json.dumps({"type": "message", "role": "assistant", "content": "Part B"}),
                        json.dumps({"type": "result", "stats": {"total_tokens": 88}}),
                    ]
                ),
                encoding="utf-8",
            )
            parsed = adapter.parse_events(events_file)
            self.assertEqual(parsed.session_id, "agy-init-1")
            self.assertEqual(parsed.usage, {"total_tokens": 88})
            self.assertEqual(parsed.last_message, "Part A Part B")
            events_file.write_text("Plain output\n", encoding="utf-8")
            self.assertEqual(adapter.parse_events(events_file).last_message, "Plain output")

    def test_antigravity_empty_json_events_are_never_plain_answers(self) -> None:
        adapter = get_adapter("antigravity")
        with tempfile.TemporaryDirectory() as tmp:
            events = Path(tmp) / "events.jsonl"
            message = Path(tmp) / "last_message.md"
            events.write_text(
                '{"event":"init","conversation_id":"denied"}\n'
                '{"event":"result","result":{"response":"","usage":{"total_tokens":7}}}\n',
                encoding="utf-8",
            )
            parsed = adapter.parse_events(events, message)
            self.assertIsNone(parsed.last_message)
            self.assertEqual(parsed.session_id, "denied")
            self.assertEqual(parsed.usage, {"total_tokens": 7})
            message.write_text("File answer", encoding="utf-8")
            self.assertEqual(adapter.parse_events(events, message).last_message, "File answer")

            for stream in ('warning\n{}\n', '{"type":"message","content":"  "}\n'):
                events.write_text(stream, encoding="utf-8")
                self.assertIsNone(adapter.parse_events(events).last_message)
            events.write_text("Plain reply\n", encoding="utf-8")
            self.assertEqual(adapter.parse_events(events).last_message, "Plain reply")

    def test_antigravity_uses_response_deltas_and_result_session_fallback(self) -> None:
        events = [
            {"event": "init", "conversation_id": 123},
            {"event": "step_update", "step_update": None},
            {"event": "step_update", "step_update": {
                "step_type": "agent_response", "text_delta": "Part A ",
            }},
            {"event": "step_update", "step_update": {
                "step_type": "tool_call", "text_delta": "ignored",
            }},
            {"event": "step_update", "step_update": {
                "step_type": "agent_response", "text_delta": "Part B",
            }},
            {"event": "result", "result": {
                "conversation_id": "agy-fallback", "response": " ", "usage": "invalid",
            }},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events.jsonl"
            path.write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
            parsed = get_adapter("antigravity").parse_events(path)
            self.assertEqual(parsed.session_id, "agy-fallback")
            self.assertIsNone(parsed.usage)
            self.assertEqual(parsed.last_message, "Part A Part B")

    def test_antigravity_long_prompt_only_goes_to_stdin(self) -> None:
        prompt = "x" * (128 * 1024) + "\n完整提示词\n"
        for resume in (False, True):
            with self.subTest(resume=resume):
                cmd = _command("antigravity", resume=resume, prompt=prompt)
                self.assertEqual(cmd.stdin_text, prompt)
                self.assertEqual(cmd.argv, _command("antigravity", resume=resume).argv)
                self.assertLess(len(" ".join(cmd.argv)), 256)

    def test_antigravity_extra_args_cannot_override_mode_or_prompt(self) -> None:
        for args in (
            ("--mode", "accept-edits"), ("--mode=accept-edits",), ("--sandbox",),
            ("-p", "override"), ("-p=",), ("--prompt=override",),
        ):
            with self.subTest(args=args), self.assertRaises(PolicyError):
                _command("antigravity", sandbox="read-only", extra_args=args)

    def test_worker_distinguishes_winerror_206_from_missing_executable(self) -> None:
        too_long = "Command line for backend 'agy' exceeded the Windows 32 KB limit (WinError 206)"
        missing = "Backend executable 'agy' was not found on PATH"
        for exc, winerror, expected in (
            (FileNotFoundError("too long"), 206, too_long),
            (OSError("too long"), 206, too_long),
            (FileNotFoundError("missing"), 2, missing),
            (OSError("denied"), 5, "Failed to execute backend 'agy'"),
        ):
            exc.winerror = winerror
            with (
                self.subTest(error=type(exc).__name__, winerror=winerror),
                tempfile.TemporaryDirectory() as tmp,
                patch.object(engine.subprocess, "Popen", side_effect=exc),
            ):
                with self.assertRaises(engine.CollabError) as raised:
                    engine._execute_worker(
                        adapter_name="antigravity", cmd=_command("antigravity"), cwd=Path(tmp),
                        prompt_text="inspect", run_dir=Path(tmp) / "run", timeout_sec=5,
                        strip_proxy_env=False,
                    )
                self.assertEqual(str(raised.exception), f"{expected}: {exc}")
                self.assertIs(raised.exception.__cause__, exc)

    def test_windows_timeout_stops_tree_before_reaping_and_draining_worker(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(engine, "os", SimpleNamespace(name="nt")),
            patch.object(subprocess, "Popen") as popen,
            patch.object(subprocess, "run") as taskkill,
        ):
            proc = popen.return_value
            proc.pid = 1234
            proc.stdin.closed = False
            proc.communicate.side_effect = [subprocess.TimeoutExpired("agy", 5), (None, None)]
            calls = Mock()
            calls.attach_mock(taskkill, "taskkill")
            calls.attach_mock(proc, "worker")
            result = engine._execute_worker(
                adapter_name="antigravity", cmd=_command("antigravity"), cwd=Path(tmp),
                prompt_text="inspect", run_dir=Path(tmp) / "run", timeout_sec=5,
                strip_proxy_env=False,
            )
            self.assertEqual(calls.mock_calls, [
                call.worker.communicate(input="inspect", timeout=5),
                call.taskkill(["taskkill", "/PID", "1234", "/T", "/F"],
                              capture_output=True, check=False, timeout=15),
                call.worker.kill(),
                call.worker.wait(timeout=10),
                call.worker.communicate(timeout=1),
            ])
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["exit_code"], 124)
            message = "[agent-workshop] Timed out after 5s"
            self.assertIn(message + "\n", Path(result["stderr_path"]).read_text(encoding="utf-8"))
            self.assertEqual(
                json.loads(Path(result["events_path"]).read_text(encoding="utf-8"))["detail"],
                message,
            )
            self.assertFalse(Path(result["last_message_path"]).exists())

    def test_tree_cleanup_falls_back_to_kill_and_wait(self) -> None:
        for platform in ("nt", "posix"):
            with (
                self.subTest(platform=platform),
                patch.object(engine, "os", SimpleNamespace(name=platform)),
                patch.object(subprocess, "run", side_effect=OSError("missing")) as taskkill,
            ):
                proc = Mock(pid=1234, stdin=None)
                proc.kill.side_effect = OSError("already exited")
                proc.wait.side_effect = subprocess.TimeoutExpired("worker", 10)
                engine._terminate_process_tree(proc)
                self.assertEqual(taskkill.called, platform == "nt")
                proc.kill.assert_called_once_with()
                proc.wait.assert_called_once_with(timeout=10)

    def test_timeout_keeps_session_and_metadata_when_last_message_is_locked(self) -> None:
        denied = PermissionError("last message locked")
        denied.winerror = 5
        replace = os.replace
        read_text = Path.read_text

        def replace_unless_locked(source, target):
            if target.name == "last_message.md":
                raise denied
            replace(source, target)

        def read_unless_locked(path, *args, **kwargs):
            if path.name == "last_message.md":
                raise denied
            return read_text(path, *args, **kwargs)

        def timeout(*, input, timeout):
            output = popen.call_args.kwargs["stdout"]
            output.write('{"type":"thread.started","thread_id":"session-123"}\n')
            output.write('{"type":"item.completed","item":{"type":"agent_message","text":"Hi"}}')
            if "resume" in popen.call_args.args[0]:
                Path(output.name).with_name("last_message.md").write_text("Hi", encoding="utf-8")
            raise subprocess.TimeoutExpired("codex", timeout)

        git_ctx = GitContext(False, False, None, None)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(engine, "detect_git_context", return_value=git_ctx),
            patch.object(subprocess, "Popen") as popen,
            patch.object(subprocess, "run"),
            patch.object(engine.time, "sleep"),
        ):
            config = AppConfig(Path(tmp) / "state")
            popen.return_value.communicate.side_effect = timeout
            popen.return_value.stdin.closed = True
            with patch.object(os, "replace", side_effect=replace_unless_locked):
                start = engine.start_task(
                    config=config, repo=Path(tmp), task_id="locked", backend="codex",
                    sandbox="read-only", prompt="inspect", timeout_sec=5,
                )
            meta_path = config.state_dir / "tasks" / "locked" / "meta.json"
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(start["status"], "timed_out")
            self.assertEqual(start["session_id"], "session-123")
            self.assertEqual(start["run"]["last_message_warning"], str(denied))
            self.assertEqual(meta["session_id"], "session-123")
            self.assertEqual(meta["runs"], [start["run"]])

            with patch.object(Path, "read_text", read_unless_locked):
                resumed = engine.resume_task(config=config, task_id="locked", prompt="continue")
            self.assertIn("session-123", popen.call_args.args[0])
            self.assertEqual(resumed["run"]["last_message_warning"], str(denied))
            self.assertEqual(resumed["run"]["session_id"], "session-123")
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            self.assertEqual(meta["status"], "timed_out")
            self.assertEqual(meta["runs"], [start["run"], resumed["run"]])

    def test_dsh_rejects_invalid_config_including_falsy_values(self) -> None:
        invalid_lists = ("", "flag", 0, 1, False, {}, None, [123], [""], ("ok", "  "))
        for field, values in (
            ("profile", (1, True, None, [], "", "  ")),
            ("patches", invalid_lists),
            ("resume_args", invalid_lists),
        ):
            for value in values:
                for resume in (False, True):
                    with self.subTest(field=field, value=value, resume=resume):
                        with self.assertRaisesRegex(AdapterError, field):
                            _command("dsh", resume=resume, backend_config={field: value})

    def test_dsh_validates_resume_args_and_only_emits_them_on_resume(self) -> None:
        cfg = {
            "profile": " headless ", "patches": (" patch.yml ",),
            "resume_args": ["--max-turns", "3"],
        }
        prefix = ("dsh", "--profile", "headless", "--patch", "patch.yml")
        self.assertEqual(_command("dsh", backend_config=cfg).argv, (*prefix, "-"))
        resume = _command("dsh", resume=True, backend_config=cfg, extra_args=["--verbose"])
        self.assertEqual(resume.argv, (*prefix, "--max-turns", "3", "--verbose", "-"))
        for args in (("--sandbox", "read-only"), ("-c", "foo.approval_policy=never")):
            for resume in (False, True):
                with self.subTest(args=args, resume=resume), self.assertRaises(PolicyError):
                    _command("dsh", resume=resume, backend_config={"resume_args": args})

    def test_worker_clears_inherited_session_settings_before_applying_overrides(self) -> None:
        keys = {"DSH_RUN_RESUME", "DSH_RUN_SESSION_ID", "DSH_MODEL", "DSH_EFFORT", "AGY_EFFORT"}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(os.environ, dict.fromkeys(keys, "stale")),
            patch.object(engine.subprocess, "Popen") as popen,
        ):
            popen.return_value.returncode = 0
            for name in ("dsh", "antigravity"):
                for resume in (False, True):
                    with self.subTest(name=name, resume=resume):
                        cmd = _command(name, resume=resume, effort="high" if resume else None)
                        engine._execute_worker(
                            adapter_name=name, cmd=cmd, cwd=Path(tmp), prompt_text="inspect",
                            run_dir=Path(tmp) / "run", timeout_sec=5, strip_proxy_env=False,
                        )
                        popen.return_value.communicate.assert_called_with(
                            input="inspect", timeout=5
                        )
                        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.PIPE)
                        env = popen.call_args.kwargs["env"]
                        expected = {}
                        if resume and name == "dsh":
                            expected = {"DSH_RUN_RESUME": "1", "DSH_RUN_SESSION_ID": "session-1",
                                        "DSH_EFFORT": "high"}
                        elif resume:
                            expected = {"AGY_EFFORT": "high"}
                        self.assertEqual({key: env[key] for key in keys if key in env}, expected)
                        self.assertTrue(all(os.environ[key] == "stale" for key in keys))

    def test_dsh_adapter_start_resume_and_parse(self) -> None:
        adapter = get_adapter("dsh")
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            last_msg = cwd / "last_message.md"
            cfg = {"executable": ["npx", "@deepseek-ai/dsh"], "profile": "headless", "patches": ["p1.yml"]}

            start_cmd = adapter.build_start_cmd(
                cwd=cwd,
                prompt="run check",
                sandbox="workspace-write",
                model="deepseek-chat",
                effort="high",
                extra_args=[],
                is_git_repo=True,
                last_message_path=last_msg,
                backend_config=cfg,
            )
            self.assertEqual(start_cmd.argv[:5], ("npx", "@deepseek-ai/dsh", "--profile", "headless", "--patch"))
            self.assertEqual(start_cmd.env_overrides["DSH_SANDBOX_MODE"], "workspace-write")
            self.assertEqual(start_cmd.env_overrides["DSH_MODEL"], "deepseek-chat")
            self.assertEqual(start_cmd.stdin_text, "run check")

            resume_cmd = adapter.build_resume_cmd(
                cwd=cwd,
                session_id="dsh-sess-7",
                prompt="follow up",
                sandbox="read-only",
                model=None,
                effort=None,
                extra_args=[],
                is_git_repo=True,
                last_message_path=last_msg,
                backend_config=cfg,
            )
            self.assertEqual(resume_cmd.env_overrides["DSH_RUN_RESUME"], "1")
            self.assertEqual(resume_cmd.env_overrides["DSH_RUN_SESSION_ID"], "dsh-sess-7")
            self.assertEqual(resume_cmd.env_overrides["DSH_SANDBOX_MODE"], "read-only")

            events_file = cwd / "events.jsonl"
            events_file.write_text("Plain headless output\n", encoding="utf-8")
            parsed = adapter.parse_events(events_file)
            self.assertEqual(parsed.last_message, "Plain headless output")

    def test_generic_adapter_templates_and_guardrails(self) -> None:
        adapter = get_adapter("generic")
        with tempfile.TemporaryDirectory() as tmp:
            cwd = Path(tmp)
            last_msg = cwd / "last_message.md"
            with self.assertRaises(AdapterError):
                adapter.build_start_cmd(
                    cwd=cwd,
                    prompt="hi",
                    sandbox="workspace-write",
                    model=None,
                    effort=None,
                    extra_args=[],
                    is_git_repo=True,
                    last_message_path=last_msg,
                )

            with self.assertRaises(PolicyError):
                adapter.build_start_cmd(
                    cwd=cwd,
                    prompt="hi",
                    sandbox="workspace-write",
                    model=None,
                    effort=None,
                    extra_args=["--yolo"],
                    is_git_repo=True,
                    last_message_path=last_msg,
                    backend_config={"command": ["python", "w.py"]},
                )


if __name__ == "__main__":
    unittest.main()
