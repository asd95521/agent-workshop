"""Unit tests for agent_workshop.core.secret_guard."""

from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_workshop.core import secret_guard
from agent_workshop.core.secret_guard import (
    check_blocked_filename,
    redact_text,
    scan_file,
    scan_path,
    scan_text,
)


def _fake_github_token() -> str:
    return "ghp_" + ("A1b2C3d4E5" * 3)


def _fake_aws_key() -> str:
    return "AKIA" + "0123456789ABCDEF"


def _fake_pem_header() -> str:
    return "-----BEGIN " + "PRIVATE KEY-----"


def _fake_credential_url() -> str:
    return "https://alice:" + "SuperSecret99" + "@example.invalid/repo"


class SecretGuardTests(unittest.TestCase):
    def test_stream_matches_python_line_boundaries_at_every_cut(self) -> None:
        text = "\n\r\nfirst\r\r\n\vword\f\x1c\x1d\x1e中\x85\u2028\u2029end\r"
        for i in range(len(text) + 1):
            with self.subTest(cut=i):
                chunks = (text[:i], "", text[i:])
                self.assertEqual(list(secret_guard._file_lines(chunks)), text.splitlines())
        self.assertEqual(list(secret_guard._file_lines(iter(text))), text.splitlines())
        self.assertEqual(list(secret_guard._file_lines([])), [])
        for sample in ("", "\n", text, text + "tail", text * 2000 + "\r\nend"):
            self.assertEqual(list(secret_guard._text_lines(sample)), sample.splitlines())

    def test_large_strings_and_file_inputs_yield_before_consuming_the_rest(self) -> None:
        def chunks():
            yield "first\nsecond\n"
            raise AssertionError("Input was consumed eagerly")

        self.assertEqual(next(secret_guard._file_lines(chunks())), "first")
        text = "a " * 100000
        self.assertEqual(next(secret_guard._text_lines(text)), text)

    def test_chunked_file_keeps_utf8_errors_line_numbers_and_whole_patterns(self) -> None:
        marker = _fake_github_token()
        text = (" " * 8191 + "汉\r\n\rnext\x85" + marker + "\u2028" +
                "a " * 50000 + "end\u2029" + marker + " " + marker)
        data = text.encode() + b"\r\nbad\xe2\x82"
        rules = (r"^next$", r"^a .*end$", r"^bad\ufffd$", r"^$", "[")
        expected = scan_text(data.decode("utf-8", "replace"), source_name="demo.txt",
                             extra_patterns=rules)
        self.assertEqual([f.line for f in expected.findings], [2, 3, 4, 5, 6, 7])
        self.assertEqual(len(expected.errors), 1)
        for size in (7, 127, 65536):
            with self.subTest(size=size), patch.object(secret_guard, "_CHUNK_SIZE", size), \
                    patch.object(Path, "open", return_value=io.BytesIO(data)):
                got = scan_file(Path("demo.txt"), extra_patterns=rules)
                self.assertEqual(got, expected)
                self.assertNotIn(marker, str(got.to_dict()))

    def test_file_uses_bounded_reads_and_handles_split_crlf(self) -> None:
        reads = []

        class CheckedReader(io.BytesIO):
            def read(self, size=-1):
                if not 0 < size <= 65536:
                    raise AssertionError("File scan must use bounded reads")
                reads.append(size)
                return super().read(size)

        data = b" " * 8191 + b"\r\n" + b" " * (3 * 65536) + b"\ncheck\n"
        with patch.object(Path, "open", return_value=CheckedReader(data)):
            report = scan_file(Path("log.txt"), extra_patterns=[r"^check$"])
        self.assertEqual(reads[0], 8192)
        self.assertGreater(len(reads), 3)
        self.assertEqual([f.line for f in report.findings], [3])

    def test_binary_sample_still_ends_at_8192_bytes(self) -> None:
        for pos in (8191, 8192):
            with self.subTest(pos=pos), patch.object(
                Path, "open", return_value=io.BytesIO(b" " * pos + b"\0\nnotice"),
            ):
                result = scan_file(Path(".env"), extra_patterns=[r"^notice$"])
            rules = [f.rule for f in result.findings]
            self.assertEqual(rules, ["blocked_env_file"] + (["custom_pattern_0"] if pos == 8192 else []))

    def test_failed_read_discards_partial_text_but_preserves_filename_error(self) -> None:
        class FailingReader(io.BytesIO):
            def read(self, size=-1):
                if self.tell():
                    raise OSError("read interrupted")
                return super().read(size)

        with patch.object(Path, "open", return_value=FailingReader(b"notice\n" * 1500)):
            report = scan_file(Path(".env"), extra_patterns=[r"^notice$"])
        self.assertFalse(report.clean)
        self.assertEqual([f.rule for f in report.findings], ["blocked_env_file"])
        self.assertEqual(report.errors, ("Failed to read .env: read interrupted",))

    def test_placeholder_before_real_finding_on_the_same_line(self) -> None:
        text = "password='changeme' password=" + repr("a" * 12) + " " + _fake_credential_url()
        report = scan_text(text)
        self.assertEqual([f.rule for f in report.findings],
                         ["credential_url", "generic_secret_assignment"])

    def test_filename_blocklist_and_safe_examples(self) -> None:
        self.assertIsNotNone(check_blocked_filename(".env"))
        self.assertIsNotNone(check_blocked_filename(".env.production"))
        self.assertIsNotNone(check_blocked_filename("certs/server.pem"))
        self.assertIsNotNone(check_blocked_filename("id_rsa"))
        self.assertIsNotNone(check_blocked_filename("state/cookies.sqlite"))
        self.assertIsNone(check_blocked_filename(".env.example"))
        self.assertIsNone(check_blocked_filename("id_rsa.pub"))
        self.assertIsNotNone(
            check_blocked_filename("corp.secret", extra_blocked_filenames=["*.secret"])
        )

    def test_scan_text_detects_tokens_without_echoing_plaintext(self) -> None:
        gh = _fake_github_token()
        aws = _fake_aws_key()
        pem = _fake_pem_header()
        url = _fake_credential_url()
        payload = "\n".join(
            [
                f"token = '{gh}'",
                f"aws = '{aws}'",
                pem,
                f"db = {url}",
                "password = 'changeme_placeholder'",
            ]
        )
        report = scan_text(payload, source_name="sample.py")
        self.assertFalse(report.clean)
        rules = {f.rule for f in report.findings}
        self.assertIn("github_token", rules)
        self.assertIn("aws_access_key", rules)
        self.assertIn("private_key_block", rules)
        self.assertIn("credential_url", rules)
        self.assertNotIn("generic_secret_assignment", rules)

        serialized = str(report.to_dict())
        self.assertNotIn(gh, serialized)
        self.assertNotIn(aws, serialized)
        self.assertNotIn("SuperSecret99", serialized)

    def test_fail_closed_on_invalid_custom_regex(self) -> None:
        report = scan_text("hello world", extra_patterns=["[unclosed"])
        self.assertFalse(report.clean)
        self.assertEqual(len(report.errors), 1)

    def test_redact_text(self) -> None:
        gh = _fake_github_token()
        url = _fake_credential_url()
        text = f"GH={gh}\nURL={url}\n"
        redacted = redact_text(text)
        self.assertNotIn(gh, redacted)
        self.assertNotIn("SuperSecret99", redacted)
        self.assertIn("[REDACTED:github_token]", redacted)
        self.assertIn("[REDACTED:credential_url]", redacted)

    def test_scan_path_skips_git_and_handles_binary_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".git").mkdir()
            (root / ".git" / "config").write_text(_fake_github_token(), encoding="utf-8")
            (root / "ok.txt").write_text("clean content\n", encoding="utf-8")
            (root / "blob.bin").write_bytes(b"\x00\x01\x02binary")

            clean_report = scan_path(root)
            self.assertTrue(clean_report.clean)
            self.assertEqual(clean_report.scanned_files, 2)

            (root / ".env").write_text("PORT=8080\n", encoding="utf-8")
            dirty_report = scan_path(root)
            self.assertFalse(dirty_report.clean)
            self.assertEqual(dirty_report.findings[0].path, ".env")


if __name__ == "__main__":
    unittest.main()
