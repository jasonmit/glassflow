# Glassflow

Glassflow adds an LG webOS TV running [Glasshouse](https://github.com/rorygallagher2024/glasshouse) to your [Deskflow](https://github.com/deskflow/deskflow) layout. Move your cursor off the desktop edge to control the TV’s own apps and menus.

Use your mouse, scroll wheel, navigation keys, and volume keys on the TV. In supported text fields, type and delete with Backspace. Shift+Backspace and Escape send TV Back. The TV disconnects in standby or when unreachable and reconnects automatically.

**Status:** Experimental; stable in local testing with Deskflow 1.26 on Linux and an LG OLED48B4PUA. Cursor handoff may occur slightly before or after the visible edge.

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
