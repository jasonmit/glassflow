import io
import json
import os
import shlex
import subprocess
import sys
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
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.config = self.root / "glassflow/config.json"
        self.session = AsyncMock()
        self.enterContext(patch("bridge.setup.SSHSession", return_value=self.session))

    def save_settings(self, **extra):
        self.config.parent.mkdir(mode=0o700, exist_ok=True)
        self.config.write_text(
            json.dumps({"ssh": "private-tv", "server_fingerprint": PIN, **extra})
        )

    def test_bindings_before_setup_show_defaults_without_creating_files(self):
        self.assertIsNone(parse_args(["bindings"]))
        output = self.output.getvalue()
        for section in ("Mouse", "Navigation", "Text editing", "Remote", "Media"):
            self.assertIn(section, output.splitlines())
        self.assertRegex(output, r"F5\s+\|\s+Input selector")
        self.assertRegex(output, r"Arrow keys\s+\|\s+Navigate")
        self.assertRegex(output, r"Shift\+Tab\s+\|\s+Previous focus")
        for hidden in ("Right click", "F6", "Default", "Actions:", "\x1b"):
            self.assertNotIn(hidden, output)
        self.assertFalse(self.config.exists())
        self.session.start.assert_not_awaited()

    def test_bindings_show_overrides_and_expand_remapped_arrows(self):
        self.save_settings(bindings={"left": "back", "f1": "none", "f6": "playpause"})
        parse_args(["bindings"])
        output = self.output.getvalue()
        self.assertRegex(output, r"Left\s+\|\s+Back\s+\|\s+Default: Left")
        self.assertRegex(output, r"Right\s+\|\s+Right")
        self.assertRegex(output, r"F6\s+\|\s+Play/Pause\s+\|\s+Custom")
        self.assertNotIn("Arrow keys", output)
        self.assertNotIn("F1 ", output)

    def test_bindings_all_includes_disabled_and_unassigned_inputs(self):
        self.save_settings(bindings={"f1": "none"})
        parse_args(["bindings", "--all"])
        output = self.output.getvalue()
        self.assertIn('"f1": "none"', output)
        self.assertIn('"mouse3": "none"', output)
        self.assertIn('"shift+tab": "shifttab"', output)
        self.assertIn('"left": "left"', output)

    def test_actions_available_even_with_bad_binding(self):
        self.save_settings(bindings={"f1": "invalid"})
        parse_args(["bindings", "--actions"])
        self.assertRegex(self.output.getvalue(), r"input\s+\|\s+Input selector")
        self.assertRegex(self.output.getvalue(), r"none\s+\|\s+Unassigned")
        self.session.start.assert_not_awaited()

    def test_offline_inspection_hides_connection_and_does_not_rewrite(self):
        self.save_settings(bindings={"mouse3": "back"}, screen="private-screen")
        before = self.config.read_bytes()
        self.assertIsNone(parse_args(["config", "show"]))
        settings = json.loads(self.output.getvalue())
        self.assertEqual(settings["bindings"], {"mouse3": "back"})
        self.assertTrue(settings["compensate_motion"])
        for command in (["config", "validate"], ["config", "path"], ["bindings"]):
            self.assertIsNone(parse_args(command))
        output = self.output.getvalue()
        self.assertIn(str(self.config), output)
        self.assertRegex(output, r"Right click\s+\|\s+Back")
        for private in ("private-tv", PIN, "private-screen"):
            self.assertNotIn(private, output)
        self.session.start.assert_not_awaited()
        self.assertEqual(self.config.read_bytes(), before)

    def test_setup_preserves_overrides_and_scroll_settings(self):
        self.save_settings(bindings={"f1": "none"}, scroll_speed=0.5, invert_scroll=True)
        self.session.request.return_value = True
        parse_args(["setup", "--screen", "Den"])
        args = parse_args([])
        self.assertEqual(args.bindings, {"f1": "none"})
        self.assertEqual(args.scroll_speed, 0.5)
        self.assertTrue(args.invert_scroll)
        self.assertEqual(args.screen, "Den")

    def test_invalid_settings_fail_closed_for_run_and_validate(self):
        for extra in (
            {"bindings": {"mouse3": "reset"}},
            {"bindings": {"f5": "exec echo bad"}},
            {"bindings": {"f2": 42}},
            {"bindings": {"a": "back"}},
            {"bindings": {"f7": []}},
            {"bindings": []},
            {"scroll_speed": True},
            {"scroll_speed": 0},
            {"scroll_speed": 5},
            {"scroll_speed": float("nan")},
            {"invert_scroll": 1},
            {"command": "setup"},
        ):
            self.save_settings(**extra)
            for command in ([], ["config", "validate"]):
                with self.subTest(extra=extra, command=command), self.assertRaises(SystemExit):
                    parse_args(command)
        self.session.start.assert_not_awaited()

    def test_duplicate_fields_are_not_silently_overridden(self):
        self.save_settings()
        self.config.write_text(
            self.config.read_text()[:-1] + ', "bindings":{"f1":"red","f1":"none"}}'
        )
        with self.assertRaises(SystemExit):
            parse_args([])
        self.assertIn("Duplicate", self.errors.getvalue())

    def edit(self, script):
        editor = self.root / "editor stub.py"
        editor.write_text(
            "import json, sys, pathlib\n"
            "path = pathlib.Path(sys.argv[-1])\n"
            "data = json.loads(path.read_text())\n" + script
        )
        command = shlex.join([sys.executable, "-I", str(editor)])
        with patch.dict(os.environ, VISUAL=command, EDITOR="unused"):
            return parse_args(["config", "edit"])

    def test_editor_only_sees_preferences_and_saves_privately(self):
        client = self.root / "private.pem"
        make_client_pem(client)
        self.save_settings(screen="Den", client_certificate=str(client), width=800, height=600)
        before = json.loads(self.config.read_text())
        self.edit(
            "assert set(data) == {'width','height','bindings','align_entry','compensate_motion','scroll_speed','invert_scroll'}\n"
            "assert path.stat().st_mode & 0o077 == 0\n"
            "assert path.parent.stat().st_mode & 0o077 == 0\n"
            "del data['width'], data['height']\n"
            "data['bindings']['mouse3'] = 'back'\n"
            "path.write_text(json.dumps(data))\n"
        )
        after = json.loads(self.config.read_text())
        for name in ("screen", "ssh", "server_fingerprint", "client_certificate"):
            self.assertEqual(after[name], before[name])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        args = parse_args([])
        self.assertEqual(args.bindings, {"mouse3": "back"})
        self.assertIsNone(args.width)
        self.session.start.assert_not_awaited()

    def test_editor_cannot_change_connection_or_publish_invalid_settings(self):
        self.save_settings()
        before = self.config.read_bytes()
        for changes in (
            {"screen": "other"},
            {"ssh": "other"},
            {"deskflow_host": "other"},
            {"deskflow_port": 1234},
            {"server_fingerprint": "ab" * 32},
            {"client_certificate": "/tmp/key"},
            {"width": 1920},
            {"bindings": {"f1": "retire"}},
        ):
            with self.subTest(changes=changes), self.assertRaises(SystemExit):
                self.edit(f"path.write_text({json.dumps(changes)!r})")
            self.assertEqual(self.config.read_bytes(), before)

    def test_failed_editor_preserves_original_bytes(self):
        self.save_settings()
        before = self.config.read_bytes()
        for script in (
            "path.write_text('{')",
            "path.write_text('{}'); sys.exit(1)",
            "path.unlink(); path.symlink_to('/dev/null')",
        ):
            with self.subTest(script=script), self.assertRaises(SystemExit):
                self.edit(script)
            self.assertEqual(self.config.read_bytes(), before)

    def test_editor_does_not_clobber_concurrent_save(self):
        self.save_settings()
        with self.assertRaises(SystemExit):
            self.edit(
                f"pathlib.Path({str(self.config)!r}).write_text('newer contents')\n"
                "path.write_text(json.dumps({'bindings':{'f1':'none'}}))"
            )
        self.assertIn("changed", self.errors.getvalue())
        self.assertEqual(self.config.read_text(), "newer contents")

    def test_editor_can_repair_invalid_controls(self):
        for invalid in ({"bindings": {"f1": "bad"}}, {"scroll_speed": 0}, {"scroll_speed": "fast"}):
            with self.subTest(invalid=invalid):
                self.save_settings(**invalid)
                self.edit("path.write_text(json.dumps({'bindings': {'f1': 'none'}}))")
                args = parse_args([])
                self.assertEqual(args.bindings, {"f1": "none"})
                self.assertEqual(args.scroll_speed, 1)
                self.assertEqual(args.ssh, "private-tv")
                self.assertEqual(args.server_fingerprint, b"\xab" * 32)
        self.session.start.assert_not_awaited()

    def test_editor_can_replace_numeric_flag_with_boolean(self):
        self.save_settings(invert_scroll=1)
        self.edit("data['invert_scroll'] = True\npath.write_text(json.dumps(data))")
        self.assertIs(parse_args([]).invert_scroll, True)

    def test_editor_rejects_invalid_connection_before_launch(self):
        self.save_settings(server_fingerprint="invalid")
        with patch("subprocess.run") as launch, self.assertRaises(SystemExit):
            self.edit("pass")
        launch.assert_not_called()

    def test_editor_without_changes_preserves_original_bytes(self):
        self.save_settings()
        before = self.config.read_bytes()
        self.edit("pass")
        self.assertEqual(self.config.read_bytes(), before)

    def test_untrusted_settings_cannot_redirect_ssh(self):
        self.save_settings()
        self.config.chmod(0o664)
        self.assertEqual(parse_args([]).ssh, "private-tv")
        self.config.parent.chmod(0o755)
        self.config.chmod(0o600)
        for path in (self.config, self.config.parent):
            mode = path.stat().st_mode
            path.chmod(mode | 0o022)
            try:
                with self.subTest(path=path), self.assertRaises(SystemExit):
                    parse_args([])
            finally:
                path.chmod(mode)
        self.assertIn(f"chmod 700 {shlex.quote(str(self.config.parent))}", self.errors.getvalue())
        self.session.start.assert_not_awaited()

    def test_setup_does_not_replace_a_config_symlink(self):
        self.save_settings()
        other = self.config.rename(self.root / "other.json")
        self.config.symlink_to(other)
        with self.assertRaises(SystemExit):
            parse_args(["setup", "--screen", "Office"])
        self.assertTrue(self.config.is_symlink())
        self.session.start.assert_not_awaited()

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

    def test_conflicting_certificate_flags_across_setup_are_rejected(self):
        self.save_settings()
        client = self.root / "client.pem"
        make_client_pem(client)
        self.session.request.return_value = True
        enable = ["--client-certificate", str(client)]
        disable = ["--no-client-certificate"]
        for first, last in ((enable, disable), (disable, enable)):
            with self.subTest(first=first), self.assertRaises(SystemExit):
                parse_args([*first, "setup", *last])
        self.session.start.assert_not_awaited()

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
