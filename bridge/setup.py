import argparse
import asyncio
import hashlib
import json
import os
import re
import shlex
import ssl
import sys
from itertools import zip_longest

from . import config
from .bindings import ACTIONS, DEFAULT_BINDINGS, MEDIA, MOUSE, VOLUME_STEPS, resolve_bindings
from .ssh import CommandError, SSHSession

OPEN_ATTEMPTS = 3
OPEN_RETRY_DELAY = 0.5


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


def _options():
    parser = argparse.ArgumentParser(add_help=False, argument_default=argparse.SUPPRESS)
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
    return parser


def _settings(saved, options, setup, root):
    settings = config.DEFAULTS | {"align_entry": setup} | saved
    endpoint_changed = any(
        key in options and options[key] != settings[key]
        for key in ("deskflow_host", "deskflow_port")
    )
    if endpoint_changed and "server_fingerprint" in saved and "server_fingerprint" not in options:
        raise ValueError("Changing Deskflow host or port requires --server-fingerprint")
    if options.pop("auto_size", False):
        if "width" in options or "height" in options:
            raise ValueError("--auto-size conflicts with --width and --height")
        settings.pop("width", None)
        settings.pop("height", None)
    if options.pop("no_client_certificate", False):
        if "client_certificate" in options:
            raise ValueError("--no-client-certificate conflicts with --client-certificate")
        settings.pop("client_certificate", None)
    settings.update(options)
    if setup:
        if "ssh" not in settings:
            settings["ssh"] = input("TV SSH alias or user@host: ").strip()
        if "server_fingerprint" not in settings:
            local = settings["deskflow_host"] in ("localhost", "127.0.0.1", "::1")
            pin = _local_pin(root) if local else ""
            default = f" [{pin}]" if pin else ""
            settings["server_fingerprint"] = (
                input(f"Deskflow SHA-256 fingerprint{default}: ").strip() or pin
            )
    return config.validate(settings)


_LABELS = {
    "mouse1": "Left click",
    "mouse2": "Middle click",
    "mouse3": "Right click",
    "mouse4": "Mouse 4",
    "mouse5": "Mouse 5",
    "browserback": "Browser Back",
    "shift+tab": "Shift+Tab",
    "pageup": "Page Up",
    "pagedown": "Page Down",
    "volumeup": "Volume Up",
    "volumedown": "Volume Down",
    "playpause": "Play/Pause",
    "ok": "OK",
    "shifttab": "Previous focus",
    "input": "Input selector",
    "none": "Unassigned",
}
_ARROWS = ("left", "right", "up", "down")


def _action_label(name):
    return "Next focus" if name == "tab" else _LABELS.get(name, name.capitalize())


def _binding_group(name):
    if name in MOUSE:
        return "Mouse"
    if name in MEDIA or name in VOLUME_STEPS:
        return "Media"
    if name in ("backspace", "delete"):
        return "Text editing"
    if name.startswith("f"):
        return "Remote"
    return "Navigation"


def _print_table(headers, groups):
    bold = sys.stdout.isatty() and "NO_COLOR" not in os.environ and os.getenv("TERM") != "dumb"
    rows = [headers, *(row for group in groups.values() for row in group)]
    widths = [max(map(len, column)) for column in zip_longest(*rows, fillvalue="")]

    def line(row):
        return " | ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()

    print(line(headers))
    print("-+-".join("-" * width for width in widths))
    for title, entries in groups.items():
        if title:
            print(f"\n\033[1m{title}\033[0m" if bold else f"\n{title}")
        for row in entries:
            print(line(row))


def _print_bindings(effective, show_all):
    groups = {}
    collapse = not show_all and all(effective[key] == key for key in _ARROWS)
    for name, action in effective.items():
        if not show_all and action == "none":
            continue
        group = groups.setdefault(_binding_group(name), [])
        if collapse and name in _ARROWS:
            if name == _ARROWS[0]:
                group.append(("Arrow keys", "Navigate"))
            continue
        row = (_LABELS.get(name, name.capitalize()), _action_label(action))
        default = DEFAULT_BINDINGS[name]
        if show_all:
            row += (f'"{name}": "{action}"',)
        elif action != default:
            row += ("Custom" if default == "none" else f"Default: {_action_label(default)}",)
        group.append(row)
    if not groups:
        print("No active bindings. Run 'glassflow bindings --all' to see all inputs.")
        return
    headers = ("Input", "Action")
    if show_all or any(len(row) == 3 for group in groups.values() for row in group):
        headers += ("Configuration" if show_all else "Change",)
    _print_table(headers, groups)


def _config_command(path, command):
    if command == "actions":
        rows = [(name, _action_label(name)) for name in sorted(ACTIONS)]
        _print_table(("Identifier", "Action"), {"": rows})
        return
    if command == "path":
        print(path)
        return
    editing = command == "edit"
    saved, original = config.load(path, editing=editing)
    settings = config.DEFAULTS | saved
    if command in ("bindings", "all"):
        _print_bindings(resolve_bindings(settings["bindings"]), command == "all")
        return
    config.validate(settings, editing=editing)
    if command == "show":
        print(json.dumps(config.preferences(settings), indent=2))
    elif command == "validate":
        print("Configuration valid.")
    elif command == "edit":
        current = config.preferences(settings)
        edited = config.edit_preferences(current)
        # JSON distinguishes booleans from numbers even though True == 1 in Python.
        if json.dumps(edited, sort_keys=True) == json.dumps(current, sort_keys=True):
            print("No changes.")
            return
        config.save_preferences(path, saved, original, edited)
        print("Saved. Restart Glassflow to apply changes.")


def parse_args(argv=None):
    flags = _options()
    parser = argparse.ArgumentParser(
        prog="glassflow", description="Use a webOS TV as a Deskflow screen", parents=[flags]
    )
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("setup", parents=[flags], help="Check TV access and save settings")
    bindings = commands.add_parser("bindings", help="List active controls by category")
    views = bindings.add_mutually_exclusive_group()
    views.add_argument(
        "--all",
        dest="action",
        action="store_const",
        const="all",
        help="Include unassigned inputs and JSON mappings",
    )
    views.add_argument(
        "--actions",
        dest="action",
        action="store_const",
        const="actions",
        help="List available action identifiers",
    )
    offline = commands.add_parser("config", help="Manage local settings offline")
    offline.add_argument("action", choices=["show", "path", "validate", "edit"])
    options = vars(parser.parse_args(argv))
    command = options.pop("command")
    path = config.path()
    try:
        if command in ("config", "bindings"):
            action = options.pop("action", None) or command
            if options:
                parser.error("Connection and display flags are for setup or running Glassflow")
            _config_command(path, action)
            return None
        saved, original = config.load(path)
        settings = _settings(saved, options, command == "setup", path.parent.parent)
        if command == "setup":
            asyncio.run(_check(settings["ssh"]))
            config.save(path, settings, original)
            print(
                f"TV ready. Saved {path}. Add {settings['screen']} to Deskflow, then run glassflow."
            )
            return None
        settings["server_fingerprint"] = bytes.fromhex(
            settings["server_fingerprint"].replace(":", "")
        )
        for key in ("width", "height", "client_certificate"):
            settings.setdefault(key, None)
        return argparse.Namespace(**settings)
    except (OSError, ValueError, EOFError) as exc:
        parser.error(str(exc))
