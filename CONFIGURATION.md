# Configure Glassflow

Run [setup](README.md#quick-start) once. Glassflow saves settings in `~/.config/glassflow/config.json` (under `$XDG_CONFIG_HOME` if set).

These commands work offline:

```sh
glassflow bindings           # Active controls, grouped by category
glassflow bindings --all     # All inputs and their JSON mappings
glassflow bindings --actions # Available actions and their identifiers
glassflow config show        # Current controls and display settings
glassflow config edit        # Edit those settings
glassflow config validate    # Check the saved configuration
glassflow config path        # Locate the file
```

`config edit` opens a private copy in `$VISUAL`, `$EDITOR` or `vi`, in that order. Use a trusted editor that waits until you close the file. For VS Code:

```sh
VISUAL="code --wait" glassflow config edit
```

Glassflow saves only valid edits and checks for conflicting changes before replacing the file. Restart Glassflow to apply changes.

Use `config edit` to repair invalid controls or display settings. If the JSON itself is malformed, locate the file with `glassflow config path` and correct the syntax first.

## Keyboard and mouse bindings

Use the input names from `glassflow bindings --all` and action names from `glassflow bindings --actions` to override the [default controls](README.md#controls).

This example maps right-click to Back, disables F1 and assigns Play/Pause to F6:

```json
{
  "bindings": {
    "mouse3": "back",
    "f1": "none",
    "f6": "playpause"
  }
}
```

Remove an entry to restore its default. Set `"bindings": {}` to reset all bindings.

Printable keys stay available for typing. Glassflow ignores keyboard shortcuts with Ctrl, Alt, Meta or Super.

## Screen size and pointer behavior

| Setting | Effect |
| --- | --- |
| `scroll_speed` | Scale both wheel axes from `0.25` to `4` (default `1`). |
| `invert_scroll` | Set to `true` to reverse both wheel axes. |
| `compensate_motion` | Set to `false` if the pointer travels the wrong distance. |
| `align_entry` | Set to `false` for relative movement without edge alignment or position recovery after keypresses. |

To try a pointer change for one run, use `glassflow --no-compensate-motion` or `glassflow --no-align-entry`.

Glassflow detects 720p or 1080p and defaults to 1080p if unsure. Even a 4K TV may use a 1080p interface. To set the size manually, specify both `width` and `height` in the editor or run:

```sh
glassflow setup --width 1920 --height 1080
```

Remove both dimensions or run `glassflow setup --auto-size` to restore automatic detection.

## Connection settings

Use `glassflow setup` to save connection and TLS settings. Pass the same flags to `glassflow` for one run. See `glassflow --help` for all options.

| Option | Description |
| --- | --- |
| `--ssh ALIAS` | TV's OpenSSH alias or `user@host` |
| `--screen NAME` | Deskflow screen name (default: `TV`) |
| `--deskflow-host HOST` | Deskflow server (default: `127.0.0.1`) |
| `--deskflow-port PORT` | Deskflow server port (default: `24800`) |
| `--server-fingerprint SHA256` | Deskflow server certificate fingerprint |
| `--client-certificate PATH` | Client certificate and private key PEM |

When changing the Deskflow host or port, verify the fingerprint against the server certificate and include `--server-fingerprint SHA256`.

### Trusted Deskflow clients

If Deskflow requires trusted clients, use a PEM containing the trusted client certificate and its unencrypted private key:

```sh
glassflow setup --client-certificate /path/to/client.pem
```

Use `glassflow setup --no-client-certificate` to clear the saved path. Keep the private key on your computer.
