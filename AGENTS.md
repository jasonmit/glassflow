# Agent-assisted setup

Run the bridge on the computer that hosts the Deskflow server. Use the install commands in [README.md](README.md).

1. Find the Glasshouse dashboard URL and check that it responds. Ask if you can’t identify it. If Glasshouse requires a token, have the user set `GLASSHOUSE_TOKEN` locally.
2. Inspect the active Deskflow layout. Ask which free edge the user wants, then add a screen named `TV` there. Keep the existing screens and links. Prefer Deskflow’s layout editor for GUI-managed setups so the change survives a restart.
3. Keep TLS enabled. Read the SHA-256 fingerprint from the server’s configured certificate. If the server requires trusted clients, use a separate bridge certificate and add its fingerprint to the trust list without replacing existing entries.
4. Start the bridge with `--align-entry` and verify that Deskflow lists `TV` as connected while the television is on. Ask the user to try crossing both ways and check the pointer and scroll wheel on the TV. Set up automatic startup if requested.
