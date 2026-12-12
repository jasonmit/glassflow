# Glassflow

Use an LG webOS TV running [Glasshouse](https://github.com/rorygallagher2024/glasshouse) like a second screen for your mouse and keyboard.

Glassflow adds the TV to your [Deskflow](https://github.com/deskflow/deskflow) layout, so you can move your cursor off the edge of your desktop to control webOS, then move back to return. The TV keeps showing its own apps and menus.

It forwards pointer movement, clicks, scrolling, navigation keys, and text where the TV app accepts it. The TV screen drops out of Deskflow when the TV goes into standby or becomes unreachable, and returns automatically when the TV is ready.

Backspace deletes one character in the focused text field, where the TV app accepts text input. Shift+Backspace and Escape send the TV's Back command.

Keyboard Volume Up and Volume Down keys adjust the TV volume while the cursor is on the TV.

**Status:** Experimental, but stable in local use with Deskflow 1.26 on Linux and an LG OLED48B4PUA. The cursor may switch screens slightly before or after the visible edge - feel free to fork and customize for your TV settings.

## Setup

Using a coding agent? Open this checkout in your agent and paste:

> Set up Glassflow on this computer. Follow [`AGENTS.md`](AGENTS.md) and verify the TV connects.

For manual setup:

1. Make sure the Glasshouse browser remote can control the TV.
2. Add a screen named `TV` next to your desktop in Deskflow’s server layout. Keep TLS enabled and copy the server certificate’s SHA-256 fingerprint.
3. From this checkout, install and run the bridge on the Deskflow server computer:

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install .
   .venv/bin/deskflow-glasshouse \
     --glasshouse http://TV_IP:8080 \
     --server-fingerprint YOUR_DESKFLOW_SHA256_FINGERPRINT \
     --align-entry
   ```

If Glasshouse requires a token, set `GLASSHOUSE_TOKEN` in the environment. If Deskflow requires trusted clients, pass a trusted client certificate and key in a single PEM with `--client-certificate`. Run `deskflow-glasshouse --help` for screen size and connection options.
