import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import ssl
import tempfile
from pathlib import Path

from .input import MAX_SCREEN_SIZE
from .ssh import CommandError, SSHSession

OPEN_ATTEMPTS = 3
OPEN_RETRY_DELAY = 0.5


def _reject_password():
    raise ValueError("the client private key must be unencrypted")


def _local_pin(root):
    for name in ("Deskflow", "deskflow"):
        path = root / name / "tls/deskflow.pem"
        try:
            cert = re.search(
                r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", path.read_text(), re.S
            )
            if cert:
                der = ssl.PEM_cert_to_DER_cert(cert.group())
                print(f"Deskflow certificate: {path}")
                return hashlib.sha256(der).digest().hex(":")
        except (OSError, ValueError):
            continue
    return ""


async def _check(host):
    session = SSHSession(host)
    try:
        try:
            await session.start()
        except OSError as exc:
            raise OSError(
                f"SSH helper failed ({exc}). Run 'ssh {shlex.quote(host)}' and "
                "verify the host key, key-based login and Node availability."
            ) from exc
        if await session.request("ready") is not True:
            raise OSError("Cannot confirm TV readiness. Turn the screen on and retry.")
        for attempt in range(1, OPEN_ATTEMPTS + 1):
            try:
                await session.request("open")
                return
            except CommandError as error:
                if error.outcome != "skipped" or attempt == OPEN_ATTEMPTS:
                    raise
                await asyncio.sleep(OPEN_RETRY_DELAY)
    finally:
        await session.close()


def _save(config, settings):
    config.parent.mkdir(parents=True, exist_ok=True)
    file = tempfile.NamedTemporaryFile(mode="w", dir=config.parent, delete=False)
    try:
        with file:
            json.dump(settings, file, indent=2)
            file.write("\n")
        os.replace(file.name, config)
    finally:
        Path(file.name).unlink(missing_ok=True)


def parse_args(argv=None):
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    config = root / "glassflow/config.json"
    parser = argparse.ArgumentParser(
        prog="glassflow", description="Use a webOS TV as a Deskflow screen"
    )
    parser.add_argument(
        "command", nargs="?", choices=["setup"], help="Check TV access and save settings"
    )
    parser.add_argument("--ssh", help="OpenSSH alias or user@host")
    parser.add_argument("--deskflow-host")
    parser.add_argument("--deskflow-port", type=int)
    parser.add_argument("--screen")
    parser.add_argument(
        "--width", type=int, help="Override detected webOS width (also set --height)"
    )
    parser.add_argument(
        "--height", type=int, help="Override detected webOS height (also set --width)"
    )
    parser.add_argument("--auto-size", action="store_true", help="Clear the screen size override")
    parser.add_argument(
        "--align-entry",
        action=argparse.BooleanOptionalAction,
        help="Align the TV pointer to the edge used to enter",
    )
    parser.add_argument(
        "--compensate-motion",
        action=argparse.BooleanOptionalAction,
        help="Compensate for webOS pointer acceleration (default: enabled)",
    )
    parser.add_argument(
        "--server-fingerprint", help="Deskflow SHA-256 pin (required when changing host or port)"
    )
    client = parser.add_mutually_exclusive_group()
    client.add_argument(
        "--client-certificate", help="Path to client certificate and private key PEM"
    )
    client.add_argument(
        "--no-client-certificate", action="store_true", help="Clear the client PEM path"
    )
    args = parser.parse_args(argv)
    setup = vars(args).pop("command") == "setup"
    auto_size = vars(args).pop("auto_size")
    clear_client = vars(args).pop("no_client_certificate")
    if auto_size and (args.width is not None or args.height is not None):
        parser.error("--auto-size conflicts with --width and --height")
    defaults = {
        "deskflow_host": "127.0.0.1",
        "deskflow_port": 24800,
        "screen": "TV",
        "compensate_motion": True,
    }
    try:
        if config.exists():
            saved = json.loads(config.read_text())
            if not isinstance(saved, dict):
                raise ValueError("Expected a settings object")
            for key, value in saved.items():
                expected = {
                    "width": int,
                    "height": int,
                    "deskflow_port": int,
                    "align_entry": bool,
                    "compensate_motion": bool,
                }.get(key, str)
                if key not in vars(args) or type(value) is not expected:
                    raise ValueError(f"Invalid setting: {key}")
            defaults.update(saved)
            if args.server_fingerprint is None and "server_fingerprint" in saved:
                if args.deskflow_host not in (
                    None,
                    defaults["deskflow_host"],
                ) or args.deskflow_port not in (None, defaults["deskflow_port"]):
                    parser.error("Changing Deskflow host or port requires --server-fingerprint")
        for key, value in defaults.items():
            if getattr(args, key) is None:
                setattr(args, key, value)
        if not args.deskflow_host or any(c.isspace() for c in args.deskflow_host):
            parser.error("--deskflow-host must be nonempty and contain no whitespace")
        if auto_size:
            args.width = args.height = None
        if clear_client:
            args.client_certificate = None
        if setup:
            if args.ssh is None:
                args.ssh = input("TV SSH alias or user@host: ").strip()
            if args.server_fingerprint is None:
                pin = (
                    _local_pin(root)
                    if args.deskflow_host in ("localhost", "127.0.0.1", "::1")
                    else ""
                )
                default = f" [{pin}]" if pin else ""
                args.server_fingerprint = (
                    input(f"Deskflow SHA-256 fingerprint{default}: ").strip() or pin
                )
    except (OSError, ValueError, EOFError) as exc:
        parser.error(f"Cannot read settings from {config}: {exc}")

    if not args.ssh or args.ssh.startswith("-") or not args.ssh.isprintable() or " " in args.ssh:
        parser.error("Provide --ssh with an SSH alias or user@host, or run glassflow setup")
    try:
        fingerprint = bytes.fromhex((args.server_fingerprint or "").replace(":", ""))
        if len(fingerprint) != 32:
            raise ValueError
    except ValueError:
        parser.error("--server-fingerprint must contain 32 hexadecimal bytes")
    if not 1 <= args.deskflow_port <= 65535:
        parser.error("--deskflow-port must be between 1 and 65535")
    if (args.width is None) != (args.height is None):
        parser.error("Specify --width and --height together")
    if args.width is not None and not all(
        2 <= size <= MAX_SCREEN_SIZE for size in (args.width, args.height)
    ):
        parser.error(f"Screen dimensions must be between 2 and {MAX_SCREEN_SIZE}")
    if not args.screen or len(args.screen.encode()) > 128 or any(c.isspace() for c in args.screen):
        parser.error("--screen must contain 1 to 128 bytes without whitespace")
    if args.client_certificate is not None:
        try:
            args.client_certificate = str(Path(args.client_certificate).expanduser().absolute())
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_cert_chain(args.client_certificate, password=_reject_password)
        except (OSError, ValueError, RuntimeError) as exc:
            parser.error(f"Invalid --client-certificate: {exc}")
    if args.align_entry is None:
        args.align_entry = setup
    if not setup:
        args.server_fingerprint = fingerprint
        return args

    try:
        asyncio.run(_check(args.ssh))
    except OSError as exc:
        parser.error(str(exc))
    try:
        settings = {k: v for k, v in vars(args).items() if v is not None}
        _save(config, settings)
    except OSError as exc:
        parser.error(f"Cannot save {config}: {exc}")
    print(f"TV ready. Saved {config}. Add {args.screen} to Deskflow, then run glassflow.")
