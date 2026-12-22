"""Offline behavior checks for optional, standalone integrations."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).absolute().parents[1]
HOOKS = ROOT / "hooks"
NTFY = HOOKS / "post_run/ntfy.py"
SPEC = importlib.util.spec_from_file_location("ntfy_example", NTFY)
ntfy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ntfy)

TOPICS = {"alice": "alice-media", "bob": "bob-media"}


def row(path, outcome, **extra):
    return {"path": path, "outcome": outcome, **extra}


def report(*rows, command="run"):
    return {"command": command, "files": list(rows)}


class NotificationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.auth = self.root / "ntfy.auth"
        self.auth.write_text("Authorization: Bearer tk_TESTONLY\n")
        self.config = self.root / "config.toml"
        example = (HOOKS / "post_run/ntfy.example.toml").read_text()
        self.config.write_text(example.replace("/etc/re-collect/ntfy.auth", str(self.auth)))

    def test_config(self):
        self.assertEqual(ntfy.load_config(self.config), ("https://ntfy.example.org", self.auth, TOPICS))
        original = self.config.read_text()
        for old, new in (("https://ntfy.example.org", "http://ntfy.example.org"),
                         ("https://ntfy.example.org", "https://user:pass@ntfy.example.org"),
                         ("https://ntfy.example.org", "https://ntfy.example.org?"),
                         ("bob-media", "alice-media"),
                         ("bob-media", "../wrong"),
                         (str(self.auth), "relative")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                self.config.write_text(original.replace(old, new))
                ntfy.load_config(self.config)

    def test_uploader_isolation_and_recovery(self):
        content = report(row("alice/photos/a.jpg", "imported", recovered=True),
                         row("alice/photos/b.jpg", "duplicate"),
                         row("bob/private/a.jpg", "error", reason="private information"),
                         row("bob/private/b.jpg", "rejected"),
                         row("alice/photos/c.jpg", "undated"))
        content["counts"] = {"imported": 1, "recovered": 1}
        self.assertEqual(ntfy.messages(content, TOPICS), [
            ("alice-media", "Imported: 1\nImported without date: 1\nDuplicates: 1"),
            ("bob-media", "Rejected: 1\nErrors: 1"),
        ])

    def test_silent_irrelevant_reports(self):
        for content in (
            report(), report(command="hooks retry"),
            report(row("alice/photos/a.jpg", "deferred"), row("bob/photos/b.jpg", "ignored")),
            report(row(".", "error"), row("alice", "error"), row("bob/photos", "error"),
                   row("unknown/photos/a.jpg", "imported"), row("/alice/photos/a.jpg", "imported"),
                   row("alice/../bob/photos/a.jpg", "imported")),
        ):
            with self.subTest(content=content):
                self.assertEqual(ntfy.messages(content, TOPICS), [])

    def test_duplicate_only(self):
        self.assertEqual(ntfy.messages(report(row("bob/photos/b.jpg", "duplicate")), TOPICS),
                         [("bob-media", "Duplicates: 1")])

    def test_invalid_report(self):
        for content in ([], {}, {"command": "run"}, report("bad row"),
                        report({"path": "alice/photos/x", "outcome": []})):
            with self.subTest(content=content), self.assertRaises(ValueError):
                ntfy.messages(content, TOPICS)

    def test_curl_request_and_error_codes(self):
        with patch.object(ntfy.subprocess, "run") as call:
            call.return_value = subprocess.CompletedProcess([], 0, stdout=b"200")
            self.assertTrue(ntfy.publish("https://ntfy.example.org", self.auth, "alice-media", "Imported: 1"))
            args = call.call_args.args[0]
            self.assertEqual(args[-1], "https://ntfy.example.org/alice-media")
            self.assertEqual(args[1], "--disable")
            self.assertIn(f"@{self.auth}", args)
            self.assertNotIn("--location", args)
            self.assertNotIn("tk_TESTONLY", str(args))
            self.assertEqual(call.call_args.kwargs["input"], b"Imported: 1")
            for status, code in ((0, b"302"), (22, b"403"), (28, b"000")):
                call.return_value = subprocess.CompletedProcess([], status, stdout=code)
                self.assertFalse(ntfy.publish("https://ntfy.example.org", self.auth, "alice-media", "Test"))
            call.side_effect = subprocess.TimeoutExpired("curl", 12)
            self.assertFalse(ntfy.publish("https://ntfy.example.org", self.auth, "alice-media", "Test"))

    def test_invalid_header_prevents_delivery(self):
        with patch.object(ntfy.subprocess, "run") as call:
            for content in ("", "Authorization: Bearer tk_TESTONLY\nX-Header: value\n", "invalid"):
                self.auth.write_text(content)
                self.assertFalse(ntfy.publish("https://ntfy.example.org", self.auth, "alice-media", "Test"))
            self.auth.unlink()
            self.assertFalse(ntfy.publish("https://ntfy.example.org", self.auth, "alice-media", "Test"))
            call.assert_not_called()

    def test_entry_point_preview_and_no_credentials(self):
        self.auth.unlink()
        result = subprocess.run(
            [sys.executable, NTFY, "--config", self.config, "--dry-run"],
            input=json.dumps(report(row("alice/photos/a.jpg", "imported"),
                                    row("bob/private/b.jpg", "error"))),
            capture_output=True, text=True, check=True,
        )
        self.assertIn("[alice-media]\nImported: 1", result.stdout)
        self.assertIn("[bob-media]\nErrors: 1", result.stdout)
        self.assertNotIn("a.jpg", result.stdout)
        self.assertNotIn("b.jpg", result.stdout)

    def test_entry_point_curl_failure_isolated(self):
        # Exercise the actual CLI against a fake executable, never the network.
        curl = self.root / "curl"
        curl.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
with Path({str(self.root / "requests")!r}).open("a") as stream:
    stream.write(json.dumps([sys.argv[1:], sys.stdin.read()]) + "\\n")
print("403" if sys.argv[-1].endswith("alice-media") else "200", end="")
raise SystemExit(22 if sys.argv[-1].endswith("alice-media") else 0)
""")
        curl.chmod(0o755)
        result = subprocess.run(
            [sys.executable, NTFY, "--config", self.config],
            input=json.dumps(report(row("alice/photos/a.jpg", "imported"),
                                    row("bob/photos/b.jpg", "duplicate"))),
            text=True, capture_output=True, check=False,
            env=dict(os.environ, PATH=str(self.root)),
        )
        self.assertEqual(result.returncode, 1)
        requests = [json.loads(line) for line in (self.root / "requests").read_text().splitlines()]
        self.assertEqual([(args[-1], body) for args, body in requests], [
            ("https://ntfy.example.org/alice-media", "Imported: 1"),
            ("https://ntfy.example.org/bob-media", "Duplicates: 1"),
        ])
        self.assertNotIn("tk_TESTONLY", str(requests))


class GalleryExampleTests(unittest.TestCase):
    def test_shell_wrappers_forward_args_and_exit_status(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = root / "site config"
            config.touch()
            for name in ("thumbsup", "ssh"):
                executable = root / name
                executable.write_text(f"#!{sys.executable}\nimport json,sys\n"
                                      "print(json.dumps(sys.argv[1:]))\nraise SystemExit(7)\n")
                executable.chmod(0o755)
            for name, args, expected in (
                ("thumbsup", [str(config)], ["--config", str(config)]),
                ("piwigo", [str(config), "gallery"], [
                    "-F", str(config), "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                    "-o", "ClearAllForwardings=yes", "--", "gallery", "piwigo-sync",
                ]),
            ):
                with self.subTest(name=name):
                    result = subprocess.run([HOOKS / f"post_import/{name}.sh", *args],
                                            capture_output=True, text=True,
                                            env=dict(os.environ, PATH=temp), check=False)
                    self.assertEqual(result.returncode, 7)
                    self.assertEqual(json.loads(result.stdout), expected)

    def test_shell_wrappers_reject_missing_config(self):
        for name in ("thumbsup", "piwigo"):
            script = HOOKS / f"post_import/{name}.sh"
            result = subprocess.run([script], capture_output=True, check=False)
            self.assertEqual(result.returncode, 2)

    def test_preview_remains_offline(self):
        payload = {"command": "run", "exit_code": 0, "counts": {"imported": 2}, "hooks": []}
        result = subprocess.run([sys.executable, HOOKS / "post_run/preview.py"],
                                input=json.dumps(payload), capture_output=True, text=True, check=True)
        self.assertIn("imported = 2", result.stdout)


if __name__ == "__main__":
    unittest.main()
