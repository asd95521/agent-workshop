from __future__ import annotations

import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core.config import tomllib
from agent_workshop.jobs import (
    AssigneeSpec,
    JobSpec,
    JobsError,
    NotifySpec,
    PolicySpec,
    ScheduleSpec,
    SourceSpec,
    create_job,
    delete_job,
    job_to_dict,
    list_jobs,
    load_job,
    parse_cron_expression,
    require_clean_job_text,
    update_job,
    validate_iana_timezone,
)


class JobsRegistryTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "project"
        self.user = Path(tmp.name).resolve() / "user"
        self.project.mkdir()
        self.user.mkdir()
        self.roots = {"project_root": self.project, "user_root": self.user}
        self.directory = self.project / ".agent-workshop" / "jobs"
        self.path = self.directory / "daily.toml"

    def create(self, **changes):
        settings = {"schedule": {"cron": "0 9 * * 1-5"}, "assignee": {"name": "reviewer"}}
        return create_job("daily", **self.roots, **(settings | changes))

    def test_job_spec_positional_order_and_omitted_metadata(self) -> None:
        schedule = ScheduleSpec("* * * * *")
        assignee = AssigneeSpec(name="reviewer")
        job = JobSpec(
            job_id="daily", scope="project", path=self.path, schedule=schedule,
            source=SourceSpec(), assignee=assignee,
        )
        expected = JobSpec("daily", "daily", "", "project", self.path, schedule,
                           SourceSpec(), assignee)
        self.assertEqual(job, expected)
        with self.assertRaises(FrozenInstanceError):
            job.name = "changed"
        with self.assertRaises(JobsError):
            JobSpec(job_id="daily")

    def test_round_trip_scope_precedence_and_defaults(self) -> None:
        created = self.create(scope="user")
        user_job = load_job("daily", **self.roots)
        self.assertEqual(created, job_to_dict(user_job))
        self.assertEqual(user_job.path, self.user / "jobs" / "daily.toml")
        self.assertEqual((user_job.name, user_job.description), ("daily", ""))
        self.assertEqual(user_job.schedule, ScheduleSpec("0 9 * * 1-5"))
        self.assertEqual(user_job.source, SourceSpec())
        self.assertEqual(user_job.policy, PolicySpec())
        self.assertEqual(user_job.notify, NotifySpec())

        project = self.create(scope="project", name="", description="项目巡检")
        self.assertEqual(project["name"], "daily")
        self.assertEqual(project["path"], str(self.path))
        self.assertEqual(job_to_dict(load_job("daily", **self.roots)), project)
        self.assertEqual(load_job("daily", scope="user", **self.roots), user_job)
        listing = list_jobs(**self.roots)
        self.assertEqual(listing["definition_errors"], [])
        self.assertEqual(
            [(item["scope"], item["shadowed"]) for item in listing["jobs"]],
            [("project", False), ("user", True)],
        )
        self.assertEqual(len(list_jobs(**self.roots, scope="user")["jobs"]), 1)
        with self.assertRaises(JobsError):
            self.create()
        self.assertTrue(delete_job("daily", scope="project", **self.roots)["deleted"])
        self.assertFalse(self.path.exists())
        self.assertEqual(load_job("daily", **self.roots), user_job)
        delete_job("daily", scope="user", **self.roots)
        self.assertEqual(list_jobs(**self.roots)["jobs"], [])
        with self.assertRaises(JobsError):
            load_job("daily", **self.roots)
        with self.assertRaises(JobsError):
            update_job("daily", description="missing", **self.roots)

    def test_invalid_scope_and_mismatched_manifest_id(self) -> None:
        with self.assertRaises(JobsError):
            list_jobs(scope="global", **self.roots)
        with self.assertRaises(JobsError):
            load_job("daily", scope="project", user_root=self.user)
        self.create()
        self.path.with_name("other.toml").write_bytes(self.path.read_bytes())
        with self.assertRaisesRegex(JobsError, "job_id"):
            load_job("other", **self.roots)
        listing = list_jobs(**self.roots)
        self.assertEqual([item["job_id"] for item in listing["jobs"]], ["daily"])
        self.assertEqual([item["job_id"] for item in listing["definition_errors"]], ["other"])

    def test_partial_updates_preserve_fields_and_toml_escapes(self) -> None:
        created = self.create(
            name='Daily "巡检"',
            schedule={"cron": "*/5 15 * * *", "timezone": "Etc/UTC", "model": "test-model"},
            source={
                "repo": r"C:\team repo\src", "base_branch": "release/v2",
                "watch_branches": ["feat/*", "fix/*"], "authors": ['A "B"', "李"],
                "match_mode": "or", "fetch": False, "max_branches": 100,
            },
            assignee={"target_type": "team", "scope": "user", "name": "review-panel"},
            notify={"inbox": False},
        )
        description = '一行\n"二行"\t\\\x7f'
        updated = update_job("daily", description=description, **self.roots)
        self.assertEqual(updated, created | {"description": description})
        self.assertEqual(tomllib.loads(self.path.read_text("utf-8"))["description"], description)

        result = update_job(
            "daily", **self.roots, schedule={"enabled": False, "model": None},
            source={"max_branches": 1}, assignee={"scope": None}, notify={"desktop_alert": True},
        )
        job = load_job("daily", **self.roots)
        self.assertEqual(job_to_dict(job), result)
        self.assertEqual(
            result["schedule"], created["schedule"] | {"enabled": False, "model": None}
        )
        self.assertEqual(result["source"], created["source"] | {"max_branches": 1})
        self.assertEqual(job.source.watch_branches, ("feat/*", "fix/*"))
        self.assertEqual(job.source.authors, ('A "B"', "李"))
        self.assertEqual(result["assignee"], created["assignee"] | {"scope": None})
        self.assertEqual(result["notify"], created["notify"] | {"desktop_alert": True})

    def test_iana_timezone_with_and_without_zone_database(self) -> None:
        with patch("agent_workshop.jobs.registry.available_timezones") as available:
            for zone in ("UTC", "Etc/UTC"):
                self.assertEqual(validate_iana_timezone(zone), zone)
            available.assert_not_called()
            available.return_value = set()
            self.create(schedule={"cron": "30 15 * * 1-5", "timezone": "Asia/Shanghai"})
            self.assertEqual(load_job("daily", **self.roots).schedule.timezone, "Asia/Shanghai")
            for zone in ("America/Argentina/Buenos_Aires", "Etc/GMT+8"):
                self.assertEqual(validate_iana_timezone(zone), zone)
            for zone in (
                None, "", "PST", "+08:00", "Asia", "Wrong/City", "/Asia/City", "Asia/",
                "Asia//City", "Asia/../City", "Asia/A.B", "Asia/A B", "Asia/City\n", "Asia/\x00",
            ):
                with self.subTest(zone=zone), self.assertRaises(JobsError):
                    validate_iana_timezone(zone)
            available.return_value = {"Asia/Shanghai"}
            self.assertEqual(validate_iana_timezone("Asia/Shanghai"), "Asia/Shanghai")
            with self.assertRaises(JobsError):
                update_job("daily", schedule={"timezone": "Asia/Unknown"}, **self.roots)

    def test_cron_lists_ranges_steps_and_rejections(self) -> None:
        for expr in ("* * * * *", "0,15,30-59/5 0-23 1,31 1-12/2 0-7", "*/10 23 * 12 7"):
            self.assertEqual(parse_cron_expression(expr), tuple(expr.split()))
        for expr in (
            None, "", "0 9 * *", "0 9 * * * 1", "60 9 * * *", "0 24 * * *", "0 9 0 * *",
            "0 9 32 * *", "0 9 * 0 *", "0 9 * 13 *", "0 9 * * 8", "0 9 * * 5-1",
            "0,1-60 9 * * *", "*/0 9 * * *", "0 0-9/0 * * *", "*/-1 9 * * *", "1/2 9 * * *",
            "0,,1 9 * * *", "0 9 * * MON", "0 9 * * *\n", "0\n9 * * *", "TZ=UTC 9 * * *",
        ):
            with self.subTest(expr=expr), self.assertRaises(JobsError):
                parse_cron_expression(expr)

    def test_invalid_inputs_and_unknown_keys_never_replace_manifest(self) -> None:
        self.create()
        original = self.path.read_bytes()
        for job_id in ("", "-abc", "Bad", "a" * 65, "../daily", None):
            with self.subTest(job_id=job_id), self.assertRaises(JobsError):
                load_job(job_id, **self.roots)
        for changes in (
            {"unknown": True}, {"name": False}, {"description": 2}, {"source": []},
            {"schedule": {"enabled": 1}}, {"schedule": {"reuse_conversation": "true"}},
            {"schedule": {"cron": "*/0 * * * *"}}, {"schedule": {"model": False}},
            {"source": {"kind": "other"}}, {"source": {"match_mode": "all"}},
            {"source": {"fetch": "false"}}, {"source": {"watch_branches": "main"}},
            {"source": {"watch_branches": [" "]}}, {"source": {"authors": [1]}},
            {"assignee": {"name": "Bad"}}, {"assignee": {"target_type": "user"}},
            {"assignee": {"scope": "global"}}, {"policy": {"merge_mode": "auto-merge"}},
            {"policy": {"require_clean_base": False}}, {"policy": {"require_clean_base": 1}},
            {"notify": {"inbox": 1}}, {"notify": {"desktop_alert": "yes"}},
            {"notify": {"antigravity_conversation": None}},
        ):
            with self.subTest(changes=changes), self.assertRaises(JobsError):
                update_job("daily", **self.roots, **changes)
        for section in ("schedule", "source", "assignee", "policy", "notify"):
            with self.subTest(section=section), self.assertRaises(JobsError):
                update_job("daily", **self.roots, **{section: {"unknown": True}})
        self.assertEqual(self.path.read_bytes(), original)

    def test_repository_refs_and_limits(self) -> None:
        for repo in ("", " ", "-danger", "bad\x00path", 1):
            with self.subTest(repo=repo), self.assertRaises(JobsError):
                self.create(source={"repo": repo})
        for key in ("base_branch", "remote"):
            for value in ("", "-a", "a..b", "a b", "a\x7fb", *("a" + c for c in "~^:?*[\\")):
                with self.subTest(key=key, value=value), self.assertRaises(JobsError):
                    self.create(source={key: value})
        for limit in (0, 101, True, 2.5, "25"):
            with self.subTest(limit=limit), self.assertRaises(JobsError):
                self.create(source={"max_branches": limit})
        self.assertFalse(self.path.exists())

    def test_list_collects_corrupt_manifests_without_shadowing_valid_jobs(self) -> None:
        self.create(scope="user")
        self.create()
        self.path.write_text("[invalid", encoding="utf-8")
        (self.directory / "broken.toml").write_bytes(b"\xff")
        (self.directory / "unknown.toml").write_text(
            'extra = 1\n[schedule]\ncron = "* * * * *"\n[assignee]\nname = "reviewer"\n',
            encoding="utf-8",
        )
        listing = list_jobs(**self.roots)
        self.assertEqual(len(listing["jobs"]), 1)
        self.assertFalse(listing["jobs"][0]["shadowed"])
        self.assertEqual(
            {item["job_id"] for item in listing["definition_errors"]},
            {"daily", "broken", "unknown"},
        )
        with self.assertRaisesRegex(JobsError, "Invalid TOML"):
            load_job("daily", **self.roots)

    def test_secret_guard_scans_raw_fields_rendered_toml_and_custom_patterns(self) -> None:
        secret = "ghp_" + "x" * 36
        with self.assertRaisesRegex(JobsError, "Secret guard"):
            create_job(secret, **self.roots, schedule={"cron": "* * * * *"},
                       assignee={"name": "reviewer"})
        self.assertFalse(self.directory.exists())
        with self.assertRaisesRegex(JobsError, "Secret guard"):
            self.create(source={"authors": [secret]})
        self.assertFalse(self.path.exists())
        self.create()
        original = self.path.read_bytes()
        with self.assertRaisesRegex(JobsError, "Secret guard") as error:
            update_job("daily", description="token=" + secret, **self.roots)
        self.assertNotIn(secret, str(error.exception))
        with self.assertRaisesRegex(JobsError, "Secret guard"):
            update_job("daily", description='password="' + "a1b2c3d4" + '"', **self.roots)
        for pattern in (r"^internal$", r"^\[schedule\]$", "["):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(JobsError, "Secret guard"):
                update_job("daily", description="internal", extra_patterns=(pattern,), **self.roots)
        self.assertEqual(self.path.read_bytes(), original)
        require_clean_job_text("ordinary text", "test")

    def test_invalid_rendering_is_rejected_before_write(self) -> None:
        self.create()
        original = self.path.read_bytes()
        with patch("agent_workshop.jobs.registry._toml_text", return_value="[invalid"):
            with self.assertRaisesRegex(JobsError, "Invalid TOML"):
                update_job("daily", description="edit", **self.roots)
            with self.assertRaisesRegex(JobsError, "Invalid TOML"):
                self.create(scope="user")
        self.assertFalse((self.user / "jobs" / "daily.toml").exists())
        tampered = original.decode().replace("require_clean_base = true", "require_clean_base = 1")
        with patch("agent_workshop.jobs.registry._toml_text", return_value=tampered):
            with self.assertRaisesRegex(JobsError, "require_clean_base"):
                update_job("daily", **self.roots)
        self.assertEqual(self.path.read_bytes(), original)

    def test_recheck_links_after_lock_acquisition(self) -> None:
        self.create()
        original = self.path.read_bytes()
        for link in (self.directory, self.path):
            with self.subTest(link=link), patch("agent_workshop.jobs.registry.FileLock") as lock:
                def linked_while_waiting(path: Path) -> bool:
                    return path == link and lock.return_value.__enter__.called

                with patch.object(Path, "is_symlink", linked_while_waiting):
                    with self.assertRaisesRegex(JobsError, "Linked managed path"):
                        update_job("daily", description="edit", **self.roots)
                lock.return_value.__exit__.assert_called_once()
                self.assertEqual(self.path.read_bytes(), original)

    def _symlink(self, link: Path, target: Path) -> None:
        link.parent.mkdir(parents=True, exist_ok=True)
        try:
            link.symlink_to(target, target_is_directory=target.is_dir())
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                self.skipTest("Windows symlink privilege unavailable (WinError 1314)")
            raise

    def _check_link_rejected(self) -> None:
        with self.assertRaises(JobsError):
            self.create()
        with self.assertRaises(JobsError):
            load_job("daily", **self.roots)
        with self.assertRaises(JobsError):
            update_job("daily", description="edit", **self.roots)
        with self.assertRaises(JobsError):
            delete_job("daily", scope="project", **self.roots)
        listing = list_jobs(scope="project", **self.roots)
        self.assertFalse(listing["jobs"])
        self.assertTrue(listing["definition_errors"])

    def test_reject_symlinked_jobs_directory(self) -> None:
        target = Path(self.create(scope="user")["path"])
        original = target.read_bytes()
        self._symlink(self.directory, target.parent)
        self._check_link_rejected()
        self.assertEqual(target.read_bytes(), original)

    def test_reject_symlinked_manifest(self) -> None:
        target = Path(self.create(scope="user")["path"])
        original = target.read_bytes()
        self._symlink(self.path, target)
        self._check_link_rejected()
        self.assertEqual(target.read_bytes(), original)
