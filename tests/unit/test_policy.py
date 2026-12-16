"""Unit tests for agent_workshop.collab.policy."""

from __future__ import annotations

import unittest

from agent_workshop.collab.policy import (
    PolicyError,
    build_worker_env,
    evaluate_review_policy,
    format_guarded_prompt,
    generate_task_id,
    validate_extra_args,
    validate_sandbox,
    validate_task_id,
)


class PolicyTests(unittest.TestCase):
    def test_task_id_validation_and_generation(self) -> None:
        self.assertEqual(validate_task_id("feat-1_ok.v2"), "feat-1_ok.v2")
        generated = generate_task_id("My Feature / Test")
        self.assertTrue(generated.startswith("my-feature-test-"))
        for bad in ("", "../escape", "bad..id", "branch.lock", "/abs", "a/b"):
            with self.subTest(bad=bad):
                with self.assertRaises(PolicyError):
                    validate_task_id(bad)

    def test_sandbox_and_forbidden_extra_args(self) -> None:
        self.assertEqual(validate_sandbox("workspace-write"), "workspace-write")
        self.assertEqual(validate_sandbox("read-only"), "read-only")
        with self.assertRaises(PolicyError):
            validate_sandbox("danger-full-access")

        allowed = ("--verbose", "--max-turns", "3", "--sandbox-name", "example")
        self.assertEqual(validate_extra_args(allowed), allowed)

        forbidden_cases = [
            ["--dangerously-bypass-approvals-and-sandbox"],
            ["--dangerously-skip-permissions"],
            ["--yolo"],
            ["-y"],
            ["--approval-mode=yolo"],
            ["--approval-mode", "yolo"],
            ["--approval-mode"],
            ["--approval-mode=auto_edit"],
            ["--approval-mode", "plan"],
            ["--approval-mode plan"],
            ["-s"],
            ["-s=read-only"],
            ["-sdanger-full-access"],
            ["-sworkspace-write"],
            ["-s", "danger-full-access"],
            ["--sandbox"],
            ["--sandbox", "read-only"],
            ["--sandbox read-only"],
            ["--sandbox=workspace-write"],
            ["--sandbox=danger-full-access"],
        ]
        for args in forbidden_cases:
            with self.subTest(args=args):
                with self.assertRaises(PolicyError):
                    validate_extra_args(args)

    def test_extra_args_reject_managed_config_keys_in_all_forms(self) -> None:
        for expr in (
            'sandbox_mode="read-only"', "approval_policy=never", "sandbox_mode", "approval_policy",
            ' profiles.dev."SANDBOX_MODE" = "workspace-write"', " 'foo.Approval_Policy' = 'ask'",
        ):
            for args in (
                (expr,), ("-c", expr), ("--config", expr), (f"-c={expr}",),
                (f"--config={expr}",), (f"--config {expr}",), (f"-c{expr}",),
            ):
                with self.subTest(args=args), self.assertRaises(PolicyError):
                    validate_extra_args(args)

        allowed = (
            "-c", 'model_reasoning_effort="high"', "--config=dev.sandbox_mode_hint=true",
            "-cname=approval_policy", "-c=other_sandbox_mode=1",
        )
        self.assertEqual(validate_extra_args(allowed), allowed)

    def test_worker_env_unsets_all_casings_before_applying_overrides(self) -> None:
        inherited = {
            "Dsh_Model": "old", "DSH_MODEL": "also old", "dsh_effort": "old", "KEEP": "yes",
        }
        env = build_worker_env(
            base_env=inherited,
            unset_env=(" dsh_MODEL ", "DSH_EFFORT"),
            extra_env={"DSH_MODEL": "current"},
        )
        self.assertEqual(
            env, {"KEEP": "yes", "DSH_MODEL": "current", "PYTHONDONTWRITEBYTECODE": "1"}
        )
        self.assertEqual(inherited["DSH_MODEL"], "also old")

    def test_build_worker_env_strips_socks_when_https_proxy_present(self) -> None:
        env = build_worker_env(
            base_env={
                "https_proxy": "http://127.0.0.1:7890",
                "all_proxy": "socks5h://127.0.0.1:7891",
                "ALL_PROXY": "socks5://127.0.0.1:7891",
            },
            strip_socks_proxy=True,
            extra_env={"DSH_SANDBOX_MODE": "workspace-write"},
        )
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(env["DSH_SANDBOX_MODE"], "workspace-write")
        self.assertNotIn("all_proxy", env)
        self.assertNotIn("ALL_PROXY", env)

        kept = build_worker_env(
            base_env={
                "https_proxy": "http://127.0.0.1:7890",
                "all_proxy": "socks5h://127.0.0.1:7891",
            },
            strip_socks_proxy=False,
        )
        self.assertIn("all_proxy", kept)

    def test_format_guarded_prompt_and_evaluate_policy(self) -> None:
        prompt = format_guarded_prompt("Implement feature", ["src/a.py"], "read-only")
        self.assertIn("read-only", prompt)
        self.assertIn("src/a.py", prompt)
        self.assertIn("Do NOT run `git commit`", prompt)

        res_ok = evaluate_review_policy(["src/a.py"], ["src/a.py"], [])
        self.assertTrue(res_ok.passed)

        res_fail = evaluate_review_policy(
            ["src/a.py", "README.md"],
            ["src/a.py"],
            ["abc1234 unauthorized commit"],
        )
        self.assertFalse(res_fail.passed)
        self.assertEqual(res_fail.scope_violations, ("README.md",))
        self.assertEqual(len(res_fail.policy_violations), 1)


if __name__ == "__main__":
    unittest.main()
