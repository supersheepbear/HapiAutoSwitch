# HapiAutoSwitch

Automated multi-account quota failover, crash/reboot self-healing, session title/`agent-name` synchronization, and orphan duplicate child cleanup for [HAPI](https://github.com/tiann/hapi) + Claude Code on Linux (`systemd --user` + Zellij).

## What's Included

- **`scripts/hapi-auto-switch`**: Polls local HAPI quota buckets & session JSONL logs every 20s (zero extra API requests), detects 5h/7d exhaustion, defers busy synchronous tool turns, selects the next healthy account deterministically, and batch-switches affected sessions via `hapi-swap`. Also supports flight/unattended keepalive revival (`~/.hapi/flight-keepalive.json`) and logs automatic cleanup of leaked duplicate `claude` child processes.
- **`scripts/hapi-swap`**: One-command account switcher & Zellij resumer (`--mode remote` by default, `--mode local` optional). Uses `ops.lock`, archives/cleans old Hub entries, targets explicit Zellij pane IDs (`new-tab --no-focus`, `-p <pane_id>`), waits for Hub/RemoteMode readiness across the batch, and delivers the continuation prompt with receipt verification.
- **`scripts/hapi-ensure-settings`**:
  - Keeps `~/.claude/settings.json` configured for cross-session messaging (`crossSessionInbound: "accept"`, `bypassPermissions`).
  - Syncs canonical session titles into `<sid>.jsonl` (`custom-title` + `agent-name`) and `custom-title.json` so `ListAgents` never falls back to derived `<repo>-<2hex>` placeholders.
  - Reaps detached older duplicate `claude` child processes under the same `hapi` parent (guarding against HAPI remote-mode restarts leaving an orphan twin alive) and prunes dead `cc-socks` / session files.
- **`scripts/hapi-boot-resume`**: Restores previously running HAPI Claude sessions into Zellij after reboot once DNS and HAPI Hub `/api/sessions` are ready.
- **`scripts/hapi-claude` & `scripts/hapi-token-runner`**: Launch HAPI Claude or per-account HAPI runners using long-lived OAuth tokens stored in `~/.config/claude-tokens/<account>.token` (never committed), clearing stale `runner.state.json.lock` files after power loss.
- **`scripts/hapi-sync-titles` & `scripts/hapi-autoupdate`**: Sync Claude `/rename` titles into HAPI Hub and safely update `@twsxtd/hapi` when idle.
- **`scripts/hapi_*`**: Short wrapper commands (`hapi_auto_on`, `hapi_auto_off`, `hapi_auto_status`, `hapi_start`, `hapi_resume`, `hapi_switch`, `hapi_next`, `hapi_status`, `hapi_web`, `hapi_token`).
- **`systemd/`**: Parameterized `systemd --user` unit templates (including `hapi-runner@.service`).
- **`tests/test_hapi_titles.py`**: Unit tests covering title/agent-name syncing, WAL DB reads, remote-mode launch/readiness, and duplicate orphan cleanup.

## Quick Setup

1. Store your long-lived Claude OAuth tokens (mode `0600`) in:
   ```bash
   mkdir -p ~/.config/claude-tokens && chmod 700 ~/.config/claude-tokens
   # Create one file per account, e.g.:
   # ~/.config/claude-tokens/account1.token
   # ~/.config/claude-tokens/account2.token
   ```
2. Copy `env.example` to `~/.config/hapi-autoswitch.env` and set `HAPI_LISTEN_HOST` / `HAPI_API_URL` (e.g., your Tailscale IP) and account names.
3. Put `scripts/` on your `PATH` (or symlink into `~/.local/bin/`), copy `systemd/*` to `~/.config/systemd/user/`, and enable:
   ```bash
   systemctl --user daemon-reload
   systemctl --user enable --now hapi-hub.service hapi-runner@account1.service hapi-runner@account2.service
   systemctl --user enable --now hapi-auto-switch.timer hapi-boot-resume.service hapi-sync-titles.timer hapi-autoupdate.timer
   ```

## Tests

```bash
python3 -m unittest tests/test_hapi_titles.py -v
```
