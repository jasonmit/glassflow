# Agent-assisted setup

Run Glassflow on the Deskflow server computer. Follow [README.md](README.md) for prerequisites and installation.

1. Ask for the TV’s OpenSSH alias or `user@host`. Have the user verify the host key and configure key-based access locally. Never bypass host-key checking or request private key contents.
2. Inspect the active Deskflow layout. Ask which free edge to use, then add `TV` there. Preserve existing screens and links. Prefer Deskflow’s layout editor for GUI-managed setups so the change survives a restart.
3. Keep TLS enabled. Read the SHA-256 fingerprint from the server’s configured certificate. If Deskflow requires trusted clients, use a separate bridge certificate and add its fingerprint without replacing existing trust entries.
4. With the TV on, run `glassflow setup --ssh ALIAS --server-fingerprint SHA256`, adding `--client-certificate PATH` if required. Resolve failed checks before continuing.
5. Run `glassflow` and verify that Deskflow lists `TV` as connected. Ask the user to cross both ways and test pointer movement, clicks, scrolling, Tab and Shift+Tab, typing, volume and playback in a supported app. Configure automatic startup only if requested.

## Development

- Follow the [development instructions](README.md#development) for linting and formatting. Run both test suites before committing.
- Use braces for JavaScript conditionals and loops. Put each `return` on its own line so it can take a breakpoint.
- Support Python 3.11+ on the desktop and Node.js 16.20.2 on the TV. Keep runtime dependencies limited to built-in modules and system utilities.
- Keep Deskflow TLS pinning and client authentication intact. Use SSH as the only transport to the TV. Keep the helper temporary and avoid additional listening ports.
- Get permission before sending input to a live TV or modifying an installed service.
