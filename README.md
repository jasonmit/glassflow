<div align="center">
  <h1><img src="assets/glassflow-mark.svg" alt="" width="128" /><br />Glassflow</h1>

  <p>
    <a href="#what-you-need"><img src="https://img.shields.io/badge/Linux-FCC624?logo=linux&amp;logoColor=black" alt="Linux" /></a>
    <a href="#what-you-need"><img src="https://img.shields.io/badge/macOS-000000?logo=apple&amp;logoColor=white" alt="macOS" /></a>
    <a href="https://webostv.developer.lge.com/"><img src="https://img.shields.io/badge/webOS-6366F1" alt="webOS" /></a>
  </p>

  <p>Control your LG webOS TV with the keyboard and mouse you already use.</p>

  <a href="#quick-start">Quick start</a> · <a href="#controls">Controls</a> · <a href="#configuration">Configuration</a> · <a href="#troubleshooting">Troubleshooting</a>
</div>

---

Move your pointer across the edge of your [Deskflow](https://github.com/deskflow/deskflow) desktop to control your LG webOS TV. Navigate apps, type, scroll and control volume and playback using your keyboard and mouse.

Glassflow connects over SSH, detects your TV’s interface resolution and reconnects automatically after standby. No TV app or extra hardware required.

## Quick start

### What you need

- A rooted LG webOS TV with SSH enabled. Check your model and firmware at [Can I Root My TV?](https://cani.rootmy.tv/).
- A Linux or macOS computer running the [Deskflow](https://github.com/deskflow/deskflow) server, with [uv](https://docs.astral.sh/uv/getting-started/installation/) and OpenSSH installed. Glassflow uses Python 3.11 or newer.

### 1. Connect to your TV

Turn on the TV.  From your computer, connect using the TV's IP address or your SSH alias:

```sh
ssh root@TV_IP
```

Verify the TV's SSH host key and confirm you can sign in with an SSH key.  Type `exit` to disconnect.

### 2. Configure Deskflow

In Deskflow's server layout, add a screen named **TV** on the edge you want to cross.

### 3. Install and run Glassflow

On the same computer, run:

```sh
uv tool install git+https://github.com/jasonmit/glassflow.git
glassflow setup
glassflow
```

When prompted, enter `root@TV_IP` or your SSH alias.  Verify the SHA-256 fingerprint against Deskflow's server certificate.  Setup checks TV access and saves your settings.

Move your pointer across the edge you chose.  Press `Ctrl+C` to stop Glassflow.  Next time, just run `glassflow`.

## Controls

| Input | TV behavior |
| --- | --- |
| Mouse | Move, click and scroll |
| Arrow keys | Navigate |
| Tab / Shift+Tab | Change focus |
| Escape / Shift+Backspace | Back |
| Volume / mute | Control TV audio |
| Typing / Backspace | App-dependent text entry |
| Play/Pause | App-dependent playback control |

Native key fallback supports lowercase English letters, digits, spaces and unshifted punctuation.

## Configuration

Settings are saved to `~/.config/glassflow/config.json` (or under `$XDG_CONFIG_HOME` when set).

Pass flags to `glassflow setup` to save changes or to `glassflow` for one run.  See `glassflow --help` for all options.

| Option | Description |
| --- | --- |
| `--ssh ALIAS` | TV's OpenSSH alias or `user@host` |
| `--screen NAME` | Deskflow screen name (default: `TV`) |
| `--deskflow-host HOST` | Deskflow server (default: `127.0.0.1`) |
| `--deskflow-port PORT` | Deskflow server port (default: `24800`) |
| `--server-fingerprint SHA256` | Deskflow server certificate fingerprint |
| `--client-certificate PATH` | Client certificate and private key PEM |

When changing the Deskflow host or port, include `--server-fingerprint SHA256`.

### Screen size and pointer behavior

Glassflow detects 720p or 1080p and defaults to 1080p if unsure.  Even a 4K TV may use a 1080p interface.

To set the size manually:

```sh
glassflow setup --width 1920 --height 1080
```

Run `glassflow setup --auto-size` to restore automatic detection.

If the pointer travels the wrong distance, try `glassflow --no-compensate-motion`.  Use `--no-align-entry` for relative movement without edge alignment or position recovery after keypresses.

### Trusted Deskflow clients

If Deskflow requires trusted clients, use a PEM containing the trusted client certificate and its unencrypted private key:

```sh
glassflow setup --client-certificate /path/to/client.pem
```

Use `glassflow setup --no-client-certificate` to clear the saved path.  Keep the private key on your computer.

## How it works

```mermaid
flowchart TB
    subgraph PC["Computer"]
        Deskflow["Deskflow server"] -->|"Keyboard and mouse events over TLS"| Bridge["Glassflow"]
    end
    subgraph TV["LG webOS TV"]
        Helper["Node.js helper"] -->|"Unix socket or WebSocket"| Pointer["Move, click and scroll"]
        Helper -->|"Linux evdev"| Keyboard["Keyboard navigation"]
        Helper -->|"Luna IPC"| Controls["Audio, playback and text entry"]
    end
    Bridge <-->|"JSON over SSH"| Helper
```

Glassflow connects to the local Deskflow server as a client and registers the TV as a screen.

Glassflow sends a helper over SSH. The TV runs it in memory using its built-in Node.js runtime. Glassflow and the helper exchange JSON messages over the same SSH connection.

The pointer socket stays local to the TV. No TV app or extra listening port is required.

## Troubleshooting

- **Setup can't reach the TV:** Turn on the TV and [check SSH access](#1-connect-to-your-tv).  Confirm `node --version` works on the TV.
- **Keyboard unavailable:** Retry after the TV finishes starting. For `EACCES`, check the SSH account’s device permissions.
- **Can't cross onto the TV:** Check that Glassflow is running and Deskflow shows **TV** as connected.  If you changed `--screen`, use that name in Deskflow.
- **TLS connection fails:** Check that Deskflow's default TLS setting is enabled and verify the server fingerprint.  If Deskflow requires [trusted clients](#trusted-deskflow-clients), make sure it trusts your client certificate.
- **Pointer feels inaccurate:** Check the [screen size and pointer settings](#screen-size-and-pointer-behavior).

## Development

From a checkout, install with `uv tool install .`.  Run the tests with Python 3.11+, Node.js 22 and OpenSSL.  No TV is needed.

```sh
python3 -m unittest discover -s tests
node --test tests/*.js
```

Lint and format code before submitting changes:

```sh
uvx ruff@0.17.8 check --fix bridge tests
uvx ruff@0.17.8 format bridge tests
npx --yes eslint@10.17.0 --fix "bridge/**/*.js" "tests/**/*.js"
npx --yes prettier@3.10.3 --write "bridge/tv/*.js" "tests/*.js"
```

[Agent-assisted setup](AGENTS.md) · [MIT license](LICENSE)
