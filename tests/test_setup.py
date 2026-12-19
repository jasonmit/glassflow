import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import AsyncMock, patch

from bridge.setup import parse_args
from bridge.ssh import CommandError

PIN = ":".join(["ab"] * 32)


def make_client_pem(path, encrypted=False):
    options = ["-passout", "pass:test"] if encrypted else ["-nodes"]
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "ec",
            "-pkeyopt",
            "ec_paramgen_curve:P-256",
            "-subj",
            "/CN=glassflow-test",
            "-keyout",
            path,
            "-out",
            path,
            *options,
        ],
        check=True,
        capture_output=True,
    )


class SetupTests(unittest.TestCase):
    def test_delayed_keyboard_retries_on_same_session(self):
        self.session.request.side_effect = [
            True,
            CommandError("Keyboard unavailable", "skipped"),
            [1920, 1080],
        ]
        with patch("asyncio.sleep", new_callable=AsyncMock):
            parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        self.session.start.assert_awaited_once()
        self.assertEqual(parse_args([]).ssh, "lounge")

    def test_setup_stops_retrying_and_reports_keyboard_error(self):
        for outcome, attempts in [("refused", 1), ("skipped", 3)]:
            self.session.request.side_effect = [True] + [
                CommandError("keyboard error", outcome)
            ] * 5
            self.session.request.reset_mock()
            with patch("asyncio.sleep", new_callable=AsyncMock), self.assertRaises(SystemExit):
                parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
            self.assertEqual(self.session.request.await_count, attempts + 1)
            self.assertIn("keyboard error", self.errors.getvalue())
            self.assertFalse((self.root / "glassflow/config.json").exists())

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, XDG_CONFIG_HOME=str(self.root)))
        self.errors = self.enterContext(redirect_stderr(io.StringIO()))
        self.enterContext(redirect_stdout(io.StringIO()))
        self.session = AsyncMock()
        self.enterContext(patch("bridge.setup.SSHSession", return_value=self.session))

    def test_reject_option_as_destination(self):
        with self.assertRaises(SystemExit):
            parse_args(["--ssh=-Fother", "--server-fingerprint", PIN])
        self.assertIn("--ssh", self.errors.getvalue().split("error:")[-1])

    def test_automatic_screen_size_and_explicit_override(self):
        self.session.request.return_value = True
        setup = ["setup", "--ssh", "lounge", "--server-fingerprint", PIN]
        parse_args(setup)
        args = parse_args([])
        self.assertEqual((args.width, args.height), (None, None))
        with self.assertRaises(SystemExit):
            parse_args(["--width", "3840"])
        parse_args(setup + ["--width", "3840", "--height", "2160"])
        args = parse_args([])
        self.assertEqual((args.width, args.height), (3840, 2160))
        with self.assertRaises(SystemExit):
            parse_args(["--auto-size", "--width", "800", "--height", "600"])
        parse_args(["setup", "--auto-size"])
        args = parse_args([])
        self.assertEqual((args.width, args.height), (None, None))

    def test_rerun_changes_only_explicit_settings_without_prompting(self):
        client = self.root / "client.pem"
        make_client_pem(client)
        self.session.request.return_value = True
        parse_args(
            [
                "setup",
                "--ssh",
                "lounge",
                "--server-fingerprint",
                PIN,
                "--deskflow-host",
                "desk",
                "--deskflow-port",
                "24801",
                "--client-certificate",
                str(client),
                "--screen",
                "Den",
                "--width",
                "1280",
                "--height",
                "720",
            ]
        )
        with patch("builtins.input", side_effect=AssertionError("unexpected prompt")):
            parse_args(["setup", "--no-align-entry", "--no-compensate-motion"])
        args = parse_args([])
        self.assertFalse(args.align_entry)
        self.assertFalse(args.compensate_motion)
        self.assertTrue(parse_args(["--compensate-motion"]).compensate_motion)
        self.assertEqual(args.ssh, "lounge")
        self.assertEqual((args.deskflow_host, args.deskflow_port), ("desk", 24801))
        self.assertEqual(args.server_fingerprint, b"\xab" * 32)
        self.assertEqual(args.client_certificate, str(client))
        self.assertEqual(args.screen, "Den")
        self.assertEqual((args.width, args.height), (1280, 720))
        client.unlink()
        parse_args(["setup", "--no-client-certificate"])
        self.assertIsNone(parse_args([]).client_certificate)

    def test_changed_server_requires_explicit_pin(self):
        self.session.request.return_value = True
        parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        for change in (["--deskflow-host", "desk"], ["--deskflow-port", "24801"]):
            for command in ([], ["setup"]):
                with (
                    self.subTest(change=change, command=command),
                    patch("builtins.input", return_value=PIN),
                ):
                    with self.assertRaises(SystemExit):
                        parse_args(command + change)
                    self.assertIn(
                        "--server-fingerprint", self.errors.getvalue().split("error:")[-1]
                    )
        parse_args(["setup", "--deskflow-host", "desk", "--server-fingerprint", "cd" * 32])
        args = parse_args([])
        self.assertEqual(args.deskflow_host, "desk")
        self.assertEqual(args.server_fingerprint, b"\xcd" * 32)

    def test_invalid_deskflow_host_is_rejected_without_replacing_settings(self):
        self.session.request.return_value = True
        parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        config = self.root / "glassflow/config.json"
        original = config.read_bytes()
        for host in ("", " \t", "desk flow"):
            for command in ([], ["setup"]):
                with self.subTest(host=host, command=command):
                    with self.assertRaises(SystemExit):
                        parse_args(command + ["--deskflow-host", host, "--server-fingerprint", PIN])
                    self.assertIn("--deskflow-host", self.errors.getvalue().split("error:")[-1])
                    self.assertEqual(config.read_bytes(), original)

    def test_atomic_save_leaves_previous_file_intact_for_open_readers(self):
        self.session.request.return_value = True
        setup = ["setup", "--ssh", "lounge", "--server-fingerprint", PIN]
        parse_args(setup)
        config = self.root / "glassflow/config.json"
        original = config.read_bytes()
        with config.open("rb") as reader:
            parse_args(setup + ["--screen", "Den"])
            self.assertEqual(reader.read(), original)
        self.assertEqual(parse_args([]).screen, "Den")

    def test_unknown_host_key_stops_setup_with_verification_instructions(self):
        self.session.start.side_effect = OSError("Host key verification failed")
        with self.assertRaises(SystemExit):
            parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        self.assertIn("ssh lounge", self.errors.getvalue())
        self.assertFalse((self.root / "glassflow/config.json").exists())

    def test_unknown_readiness_is_not_success(self):
        self.session.request.side_effect = [None, True]
        with self.assertRaises(SystemExit):
            parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        self.assertIn("screen", self.errors.getvalue().split("error:")[-1])
        self.assertNotIn("host key", self.errors.getvalue())

    def test_unavailable_pointer_preserves_previous_setup(self):
        self.session.request.side_effect = [True, "pointer", True, OSError("no pointer")]
        parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        with self.assertRaises(SystemExit):
            parse_args(["setup", "--ssh", "other", "--server-fingerprint", PIN])
        self.assertEqual(parse_args([]).ssh, "lounge")

    def test_bad_client_pem_preserves_previous_setup(self):
        self.session.request.return_value = True
        parse_args(["setup", "--ssh", "lounge", "--server-fingerprint", PIN])
        config = self.root / "glassflow/config.json"
        original = config.read_bytes()
        (self.root / "invalid.pem").write_text("not a PEM")
        make_client_pem(self.root / "encrypted.pem", encrypted=True)
        for name in ("missing.pem", "invalid.pem", "encrypted.pem"):
            with self.subTest(name=name):
                with self.assertRaises(SystemExit):
                    parse_args(
                        [
                            "setup",
                            "--ssh",
                            "other",
                            "--server-fingerprint",
                            PIN,
                            "--client-certificate",
                            str(self.root / name),
                        ]
                    )
                self.assertIn("--client-certificate", self.errors.getvalue().split("error:")[-1])
                self.assertEqual(config.read_bytes(), original)

    def test_guided_setup_saves_tls_paths_and_allows_one_run_overrides(self):
        client = self.root / "client.pem"
        make_client_pem(client)
        self.session.request.side_effect = [True, "pointer"]
        with patch("builtins.input", side_effect=["lounge", PIN]):
            self.assertIsNone(parse_args(["setup", "--client-certificate", str(client)]))
        self.assertNotIn("PRIVATE KEY", (self.root / "glassflow/config.json").read_text())
        self.assertEqual(parse_args(["--ssh", "root@tv"]).ssh, "root@tv")
        args = parse_args([])
        self.assertEqual(args.ssh, "lounge")
        self.assertEqual(args.client_certificate, str(client))
        self.assertEqual(args.server_fingerprint, b"\xab" * 32)

    def test_discover_local_certificate(self):
        pem = self.root / "Deskflow/tls/deskflow.pem"
        pem.parent.mkdir(parents=True)
        pem.write_text("-----BEGIN CERTIFICATE-----\nYWJj\n-----END CERTIFICATE-----\n")
        self.session.request.side_effect = [True, "pointer"]
        with patch("builtins.input", return_value=""):
            parse_args(["setup", "--ssh", "lounge"])
        self.assertEqual(
            parse_args([]).server_fingerprint.hex(),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )
