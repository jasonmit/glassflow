"""Local settings shared by setup, the bridge and offline configuration commands."""

import fcntl
import json
import os
import shlex
import ssl
import stat
import subprocess
import tempfile
from pathlib import Path

from .bindings import resolve_bindings
from .input import MAX_SCREEN_SIZE

DEFAULTS = {
    "deskflow_host": "127.0.0.1",
    "deskflow_port": 24800,
    "screen": "TV",
    "align_entry": False,
    "compensate_motion": True,
    "scroll_speed": 1,
    "invert_scroll": False,
    "bindings": {},
}
EDITABLE = {
    "align_entry": (bool,),
    "compensate_motion": (bool,),
    "width": (int,),
    "height": (int,),
    "scroll_speed": (int, float),
    "invert_scroll": (bool,),
    "bindings": (dict,),
}
FIELDS = {
    **EDITABLE,
    "ssh": (str,),
    "deskflow_host": (str,),
    "deskflow_port": (int,),
    "screen": (str,),
    "server_fingerprint": (str,),
    "client_certificate": (str,),
}
MAX_BYTES = 65536


def path():
    root = Path(os.getenv("XDG_CONFIG_HOME") or Path.home() / ".config")
    return root / "glassflow/config.json"


def _check_directory(path, directory):
    if directory.st_uid != os.getuid():
        raise ValueError(f"Glassflow directory must be owned by your user: {path}")
    if directory.st_mode & 0o022:
        raise ValueError(
            f"Glassflow directory is writable by others. Run: chmod 700 {shlex.quote(str(path.absolute()))}"
        )


def _read_file(path):
    # Never follow an editor-created symlink or block on a FIFO.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Expected a user-owned regular file without links")
        directory = path.parent.stat()
        _check_directory(path.parent, directory)
        if directory.st_mode & 0o011 and info.st_mode & 0o022:
            raise ValueError("Settings are writable by others; set file permissions to 600")
        data = file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("Settings exceed 64 KiB")
    return data


def _snapshot(path):
    try:
        return _read_file(path)
    except FileNotFoundError:
        return None


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate setting: {key!a}")
        result[key] = value
    return result


def _decode(data, fields, *, editing=False):
    try:
        settings = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_object)
    except RecursionError as exc:
        raise ValueError("Settings nested too deeply") from exc
    if not isinstance(settings, dict):
        raise ValueError("Expected a settings object")
    for key, value in settings.items():
        if editing and key in EDITABLE:
            continue  # Allow repairs. The editor output must pass strict validation.
        if type(value) not in fields.get(key, ()):
            raise ValueError(f"Invalid setting: {key!a}")
    return settings


def load(path, *, editing=False):
    """Return saved settings and the exact bytes needed to detect conflicting saves."""
    original = _snapshot(path)
    saved = {} if original is None else _decode(original, FIELDS, editing=editing)
    return saved, original


def _reject_password():
    raise ValueError("the client private key must be unencrypted")


def _client_certificate(filename):
    try:
        path = Path(filename).expanduser().absolute()
        if not path.is_file():
            raise ValueError("expected a PEM file")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.load_cert_chain(path, password=_reject_password)
        return str(path)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(f"Invalid --client-certificate: {exc}") from exc


def _validate_preferences(settings):
    resolve_bindings(settings["bindings"])
    if not 0.25 <= settings["scroll_speed"] <= 4:
        raise ValueError("scroll_speed must be between 0.25 and 4")
    if ("width" in settings) != ("height" in settings):
        raise ValueError("Specify --width and --height together")
    if "width" in settings and not all(
        2 <= settings[key] <= MAX_SCREEN_SIZE for key in ("width", "height")
    ):
        raise ValueError(f"Screen dimensions must be between 2 and {MAX_SCREEN_SIZE}")


def _valid_name(value):
    return bool(value) and value.isprintable() and not any(c.isspace() for c in value)


def validate(settings, *, editing=False):
    """Check settings offline and return them with an absolute client certificate path."""
    if not editing:
        _validate_preferences(settings)
    if not _valid_name(settings["deskflow_host"]):
        raise ValueError("--deskflow-host must be nonempty and contain no whitespace")
    if not 1 <= settings["deskflow_port"] <= 65535:
        raise ValueError("--deskflow-port must be between 1 and 65535")
    ssh = settings.get("ssh")
    if not _valid_name(ssh) or ssh.startswith("-"):
        raise ValueError("Provide --ssh with an SSH alias or user@host, or run glassflow setup")
    pin = settings.get("server_fingerprint", "").replace(":", "")
    if len(pin) != 64 or any(c not in "0123456789abcdefABCDEF" for c in pin):
        raise ValueError("--server-fingerprint must contain 32 hexadecimal bytes")
    screen = settings["screen"]
    if not _valid_name(screen) or len(screen.encode()) > 128:
        raise ValueError("--screen must contain 1 to 128 bytes without whitespace")
    if "client_certificate" in settings:
        return settings | {
            "client_certificate": _client_certificate(settings["client_certificate"])
        }
    return settings


def save(path, settings, original):
    data = (json.dumps(settings, indent=2, allow_nan=False) + "\n").encode()
    if len(data) > MAX_BYTES:
        raise ValueError("Settings exceed 64 KiB")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Serialize Glassflow writers only during publication, never while editing.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _check_directory(path.parent, os.fstat(directory))
        fcntl.flock(directory, fcntl.LOCK_EX)
        file = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
        try:
            with file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            if _snapshot(path) != original:
                raise ValueError("Settings changed during this operation; try again")
            os.replace(file.name, path)
        finally:
            Path(file.name).unlink(missing_ok=True)
    finally:
        os.close(directory)


def preferences(settings):
    return {key: settings[key] for key in EDITABLE if key in settings}


def edit_preferences(current):
    editor = shlex.split(os.getenv("VISUAL") or os.getenv("EDITOR") or "vi")
    if not editor or not editor[0]:
        raise ValueError("Set VISUAL or EDITOR to a trusted editor")
    with tempfile.TemporaryDirectory(prefix="glassflow-") as directory:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=directory, suffix=".json", delete=False
        ) as file:
            json.dump(current, file, indent=2)
            file.write("\n")
        result = subprocess.run([*editor, file.name], cwd=directory)
        if result.returncode:
            raise ValueError("Editor failed; settings were not saved")
        edited = _decode(_read_file(Path(file.name)), EDITABLE)
        _validate_preferences(DEFAULTS | edited)
        return edited


def save_preferences(path, saved, original, edited):
    protected = {k: v for k, v in saved.items() if k not in EDITABLE}
    updated = protected | preferences(DEFAULTS | edited)
    validate(DEFAULTS | updated)
    save(path, updated, original)
