"""Unit tests for parrotdrop; none of these touch the Wi-Fi radio."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("parrotdrop", ROOT / "parrotdrop.py")
assert SPEC is not None and SPEC.loader is not None
parrotdrop = importlib.util.module_from_spec(SPEC)
sys.modules["parrotdrop"] = parrotdrop
SPEC.loader.exec_module(parrotdrop)


class ParsePeerTests(unittest.TestCase):
    def test_plain_name(self) -> None:
        line = (
            "a1b2c3d4e5f6   \"Jane's iPhone\" "
            "([fe80::1234:5678:9abc:def0%awdl0]:8770)"
        )
        peer = parrotdrop.parse_peer(line)
        self.assertIsNotNone(peer)
        assert peer is not None
        self.assertEqual(peer.instance, "a1b2c3d4e5f6")
        self.assertEqual(peer.name, "Jane's iPhone")
        self.assertEqual(peer.addr, "[fe80::1234:5678:9abc:def0%awdl0]:8770")

    def test_rust_debug_escapes(self) -> None:
        line = (
            'aa:bb:cc:dd:ee:ff "Mac \\"Mini\\" \\u{1F600}" '
            "([fe80::1%2]:8770)"
        )
        peer = parrotdrop.parse_peer(line)
        self.assertIsNotNone(peer)
        assert peer is not None
        self.assertEqual(peer.name, 'Mac "Mini" 😀')
        self.assertEqual(peer.instance, "aa:bb:cc:dd:ee:ff")

    def test_not_a_peer(self) -> None:
        self.assertIsNone(parrotdrop.parse_peer("not advertising over Bluetooth"))
        self.assertIsNone(parrotdrop.parse_peer(""))

    def test_unescape_unknown_escape_is_preserved(self) -> None:
        self.assertEqual(parrotdrop.rust_unescape(r"a\qb"), r"a\qb")


class TargetTests(unittest.TestCase):
    def test_unique_name_uses_to(self) -> None:
        peer = parrotdrop.Peer("abc123", "Phone", "[fe80::1%2]:8770")
        target = parrotdrop.target_for(peer, [peer])
        self.assertEqual(target.args, ["--to=Phone"])

    def test_duplicate_awdl_name_uses_mac(self) -> None:
        one = parrotdrop.Peer("aa:bb:cc:dd:ee:01", "Phone", "[fe80::1%2]:8770")
        two = parrotdrop.Peer("aa:bb:cc:dd:ee:02", "Phone", "[fe80::2%2]:8770")
        target = parrotdrop.target_for(one, [one, two])
        self.assertEqual(target.args, ["--mac=aa:bb:cc:dd:ee:01"])

    def test_duplicate_mdns_name_falls_back_to_to(self) -> None:
        one = parrotdrop.Peer("abc123", "Phone", "[fe80::1%2]:8770")
        two = parrotdrop.Peer("def456", "Phone", "[fe80::2%2]:8770")
        target = parrotdrop.target_for(one, [one, two])
        self.assertEqual(target.args, ["--to=Phone"])


class UrlTests(unittest.TestCase):
    def test_http_and_https_are_accepted(self) -> None:
        urls = ["https://example.com/a?b=1", "http://example.test/page"]
        self.assertEqual(parrotdrop.validate_urls(urls), urls)

    def test_other_schemes_are_refused(self) -> None:
        for bad in ("ftp://example.com/file", "file:///etc/passwd", "example.com"):
            with self.assertRaises(parrotdrop.ParrotError):
                parrotdrop.validate_urls([bad])


class FileTests(unittest.TestCase):
    def test_file_is_resolved(self) -> None:
        with tempfile.NamedTemporaryFile() as handle:
            files = parrotdrop.validate_files([handle.name])
            self.assertEqual(files, [Path(os.path.abspath(handle.name))])

    def test_directory_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(parrotdrop.ParrotError):
                parrotdrop.validate_files([directory])

    def test_missing_file_is_refused(self) -> None:
        with self.assertRaises(parrotdrop.ParrotError):
            parrotdrop.validate_files(["/definitely/not/here"])


class HumanSizeTests(unittest.TestCase):
    def test_sizes(self) -> None:
        self.assertEqual(parrotdrop.human_size(0), "0 B")
        self.assertEqual(parrotdrop.human_size(2400000), "2.3 MiB")


class DryRunTests(unittest.TestCase):
    def _fake_owly(self, directory: Path) -> Path:
        report = {
            "hardware": True,
            "mode": "exclusive",
            "status": "tested",
            "device": "8086:51f1",
            "station": "wlp0s20f3",
            "issues": [],
            "missing": [],
        }
        path = directory / "owly"
        path.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = "doctor" ]; then\n'
            f"  echo '{json.dumps(report)}'\n"
            "  exit 0\n"
            "fi\n"
            'if [ "$1" = "--version" ]; then echo "owly 0.4.3"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
        return path

    def test_dry_run_prints_plan_without_radio(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            fake = self._fake_owly(directory)
            payload = directory / "photo.jpg"
            payload.write_bytes(b"x" * 2048)

            old = os.environ.get(parrotdrop.OWLY_ENV)
            os.environ[parrotdrop.OWLY_ENV] = str(fake)
            stdout = io.StringIO()
            try:
                with contextlib.redirect_stdout(stdout):
                    code = parrotdrop.main(
                        ["send", "--dry-run", "--to", "Phone", str(payload)]
                    )
            finally:
                if old is None:
                    os.environ.pop(parrotdrop.OWLY_ENV, None)
                else:
                    os.environ[parrotdrop.OWLY_ENV] = old

            self.assertEqual(code, 0)
            output = stdout.getvalue()
            self.assertIn("Would run:", output)
            self.assertIn("radio up", output)
            self.assertIn("--to=Phone", output)
            self.assertIn(str(payload), output)
            self.assertIn("stays online", output)

    def test_dry_run_prints_url_payload(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            fake = self._fake_owly(directory)

            old = os.environ.get(parrotdrop.OWLY_ENV)
            os.environ[parrotdrop.OWLY_ENV] = str(fake)
            stdout = io.StringIO()
            try:
                with contextlib.redirect_stdout(stdout):
                    code = parrotdrop.main(
                        [
                            "send",
                            "--dry-run",
                            "--to",
                            "Phone",
                            "--url",
                            "https://example.com/page",
                        ]
                    )
            finally:
                if old is None:
                    os.environ.pop(parrotdrop.OWLY_ENV, None)
                else:
                    os.environ[parrotdrop.OWLY_ENV] = old

            self.assertEqual(code, 0)
            output = stdout.getvalue()
            self.assertIn("--url=https://example.com/page", output)
            self.assertIn("--to=Phone", output)

    def test_no_payload_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            directory = Path(raw)
            fake = self._fake_owly(directory)

            old = os.environ.get(parrotdrop.OWLY_ENV)
            os.environ[parrotdrop.OWLY_ENV] = str(fake)
            stderr = io.StringIO()
            try:
                with contextlib.redirect_stderr(stderr):
                    code = parrotdrop.main(["send"])
            finally:
                if old is None:
                    os.environ.pop(parrotdrop.OWLY_ENV, None)
                else:
                    os.environ[parrotdrop.OWLY_ENV] = old

            self.assertEqual(code, 4)
            self.assertIn("nothing to send", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
