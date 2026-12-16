# tempo-local

MCP companion for [Tempo Agent](../README.md). Runs on your own computer and
exposes a minimal set of tools (shell, file ops, notifications) to the Tempo
instance running in the cloud — so agents can touch your local machine without
you having to open an inbound port.

## Install

```bash
cd tempo-local/
pip install -e .
```

This gives you the `tempo-local` CLI.

## Pair with Tempo

1. In the Tempo web UI → **Máy của tôi** → **Ghép máy mới**. Copy the 6-char code.
2. On this machine:

   ```bash
   tempo-local pair --server https://<your-tempo-host> --code ABC123
   ```

   This writes a long-lived token to `~/.config/tempo-local/config.yaml`.

3. Start the daemon:

   ```bash
   tempo-local run
   ```

   The machine turns **Online** in Tempo. The daemon reconnects automatically if
   the WebSocket drops.

## What tools are exposed

- `shell_run(command, cwd)` — whitelisted prefix only
- `read_file(path, max_bytes)` — only inside `allow.read_paths`
- `write_file(path, content, overwrite)` — only inside `allow.write_paths`
- `list_dir(path, pattern)`
- `desktop_notify(title, body)` — toast on this machine

## Security model

Everything is scoped by `~/.config/tempo-local/config.yaml`:

```yaml
server: "wss://..."
token:  "..."
allow:
  read_paths:
    - "~/Documents"
    - "~/Downloads"
  write_paths:
    - "~/Downloads/tempo-out"
  shell_allow:
    - "git "
    - "ls "
    - "cat "
    - "python3 "
  shell_timeout: 60
  notify: true
```

Edits take effect on the next tool call — no restart needed.

To revoke, delete the machine in Tempo UI or `rm ~/.config/tempo-local/config.yaml`.

## Troubleshooting

- **Pair fails**: double-check the server URL (should match the Tempo ngrok URL)
  and that the code hasn't expired (15 min TTL).
- **Reconnects in a loop**: run `tempo-local run -v` for debug logs. Usually a
  firewall or an old token (delete + re-pair).
- **"Command bị chặn"**: the command's prefix isn't in `allow.shell_allow`.
  Add it and re-send — no restart needed.
