# buildfleet-server

Declarative NixOS configuration for the BuildFleet home server. The repository
root is the live flake: `/etc/nixos#buildfleet-server`.

The host login is `amahi` (UID 1000), with home `/home/amahi` and the original
groups and credentials. Use `/home/amahi` for saved project and chat paths. See [ACCOUNT_RENAME.md](ACCOUNT_RENAME.md) for the
controlled cutover, verification, and rollback procedure.

## Services

| Service | Purpose | Exposure |
| --- | --- | --- |
| Hermes Agent | Telegram/CLI automation and media workflow | Outbound only |
| Hermes Dashboard | Hermes Desktop web/TUI endpoint | Tailscale `:9119` |
| Hermes WebUI | Hermex login and chat | Tailscale HTTPS at `hermes.amahi.dev` |
| 9Router | OpenAI-compatible gateway for Claude Mem and other clients | Public HTTPS at `https://router.amahi.dev/v1` with a 9Router bearer key |
| Claude Mem | Persistent memory for Amahi's host Claude Code and Codex sessions | Token-authenticated worker on `127.0.0.1:37777` |
| Umami | Portfolio analytics on PostgreSQL | Tracker and event collection on `amahi.dev`, dashboard on Tailscale HTTPS port 9445 |
| Cockpit | Server administration | Tailscale `:9090` |
| Nextcloud | File storage, sync, sharing, and WebDAV | Public HTTPS `cloud.amahi.dev` |
| Vaultwarden | Password manager | Public HTTPS `vault.amahi.dev` |
| Jellyfin | Movies and TV playback | Public HTTPS `jellyfin.amahi.dev`; LAN and Tailscale `:8096` |
| AdGuard Home | Network DNS filtering and admin UI | DNS `:53`, LAN UI `:8080` |
| Gluetun + Transmission | VPN-isolated downloads with a fail-closed network namespace | RPC on server loopback `:9091` |
| YouTube Queue | Telegram video search, confirmed playlists, and Jellyfin publishing | Direct internet egress; no inbound port |
| Prowlarr | Search/indexer aggregation for Hermes | Tailscale `:9696` |
| Sonarr / Radarr | On-demand TV/movie organization | Tailscale `:8989` / `:7878` while running |
| Samba + WSD | Read-only media and writable inbox shares | Home Wi-Fi and Tailscale `:445` |
| Tailscale | Remote administration and exit-node routing | Tailnet |
| XFCE + Bluetooth | Local recovery console | Starts only when requested |

### Umami

On `amahi.dev`, nginx serves the tracker, recorder and the live site's public
recorder settings under `/stats/`. Only `/stats/api/send` and `/stats/api/record`
accept uploads. Replay playback and management stay private.

The hourly `umami-replay-retention.timer` expires live and demo replay chunks
and their saved flags after 30 days. It leaves ordinary analytics intact.
Check the two replay tables when upgrading Umami.

[Open Umami](https://nix-server.tailcb7cdb.ts.net:9445/) over Tailscale to see
the `amahi.dev` overview for the last 30 days with the full reports sidebar.
If you recreate the website, update `umamiWebsite` in `web.nix`.
For SSH access, run `ssh -N -L 3010:127.0.0.1:3010 amahi@ssh.amahi.dev`
and open `http://127.0.0.1:3010`.

For a fresh install, create `/var/lib/umami` (root, 0755) and store a random
32-byte hex secret in `app-secret` there (root, 0600) before rebuilding.
Use the SSH tunnel to change the default admin password and register `amahi.dev`.
Match the website ID in the portfolio's `Head.astro`. Create an empty root-owned
`/var/lib/umami/ready` only after verifying the new login. Remove it before
resetting the database. Preserve the secret and the `umami` PostgreSQL database
when migrating.

### 9Router

The boot service is `docker-9router.service`. Clients use
`https://router.amahi.dev/v1` with `Authorization: Bearer <9router-key>`.
The public hostname is a DNS-only CNAME to the dynamically updated
`ssh.amahi.dev`. The existing tailnet API is also available at
`https://nix-server.tailcb7cdb.ts.net/9router/v1`. On the server the base URL is
`http://127.0.0.1:20128/v1`. For dashboard access from another machine, run
`ssh -N -L 20128:127.0.0.1:20128 amahi@nix-server.tailcb7cdb.ts.net`, then
open `http://127.0.0.1:20128/dashboard`. The initial dashboard password is
the `INITIAL_PASSWORD` entry in the root-only `/var/lib/secrets/9router.env`.
That file also holds the generated JWT and API key secrets and machine ID salt.
Restore it together with `/var/lib/9router` when moving the service.

Remote Claude Mem clients use `CLAUDE_MEM_PROVIDER=openai-compatible`,
`CLAUDE_MEM_OPENAI_COMPAT_BASE_URL=https://router.amahi.dev/v1`, and
`CLAUDE_MEM_OPENAI_COMPAT_MODEL=claude-mem`. Store its gateway key as
`OPENAI_COMPAT_API_KEY` in the client's private `~/.claude-mem/.env`.

The `claude-mem` fallback combo tries `luna/gpt-6-luna`, then
`openrouter/openrouter/free`, then `kgw/kilo-auto/free`. Restrict client
keys to the combo in Endpoint. Rotate upstream keys under Providers. The
OpenAI Luna chat connection uses prefix `luna` and base URL
`http://127.0.0.1:20130/v1` inside the gateway container. Its loopback
adapter translates Claude Mem's token limit and omits sampling fields
that Luna rejects. 9Router handles provider failures and quota responses.

To upgrade, pull the desired official `ghcr.io/decolua/9router` release,
update the image digest and version comment in `containers.nix`, and rebuild.
To uninstall, remove both containers and their unit dependencies, the gateway's tmpfiles rule, both Nginx routes, the
router certificate configuration, and its DNS record. Then rebuild. The host
data and secrets survive removal.

### Claude Mem on this host

`claude-mem.service` starts at boot as `amahi`. Its first start uses the
upstream installer through Bun to register Claude Code's marketplace plugin, the
Codex plugin, and the Codex user hooks. The observer calls the host's
9Router endpoint at `http://127.0.0.1:20128/v1` with model `claude-mem`.
9Router owns provider fallback. The worker loads the gateway credential
from `/var/lib/secrets/9router-claude-mem.key` into private user settings.
Back up `~/.claude-mem` for memory, settings, and the local API token.
Review and trust the Claude Mem entries in Codex's `/hooks` after a fresh
install or a hook definition change. Then start new client sessions.

`claude-mem-update.timer` checks the upstream promoted release daily.
The systemd job checks npm publication metadata and runs the versioned upstream
installer with explicit Codex registration. During restart it saves the stopped
worker's database to `~/.claude-mem/nixos-pre-upgrade.db` before the new worker
opens it. An authenticated readiness check confirms the running version.
Inspect it with `systemctl list-timers claude-mem-update.timer`
and `journalctl -u claude-mem-update`. The installed version is in
`~/.claude-mem/nixos-version`. Run
`bun ~/.claude/plugins/marketplaces/thedotmack/dist/npx-cli/index.js doctor` as Amahi for
runtime diagnostics. To uninstall, remove the Nix module import and rebuild,
then run `bunx claude-mem@latest uninstall` as Amahi after backing up the data.

Cloudflare DNS-only CNAMEs for `vault.amahi.dev`, `cloud.amahi.dev`, and
`jellyfin.amahi.dev` point to `buildfleet.duckdns.org`. DuckDNS continues updating
the home IP. Old Nextcloud and Vaultwarden browser links redirect to their new
domains. Update Nextcloud and password-manager clients to use the new HTTPS
URLs directly. The old Jellyfin hostname remains a compatibility alias; new
clients should use `https://jellyfin.amahi.dev`.

SSH uses `ssh amahi@ssh.amahi.dev` as the primary address. Its Cloudflare
DNS-only A record is updated independently by `services.ddclient` every five
minutes using public IPv4 discovery through ipify. The API token lives outside
Git and the Nix store at `/var/lib/secrets/cloudflare-ddns-token` (root-owned,
mode `0600`), with **Zone:DNS:Edit** and **Zone:Zone:Read** scoped to `amahi.dev`.
The NixOS module inserts it into a private runtime configuration. Keep the record
DNS-only: the standard Cloudflare proxy does not forward SSH.

If Cloudflare DNS is unavailable, manually connect with
`ssh amahi@buildfleet.duckdns.org`. The existing DuckDNS updater continues
running independently every five minutes. Both addresses use the router's TCP
22 forwarding to `192.168.1.89`; neither can bypass a home internet or server
outage. Tailscale also provides `ssh amahi@100.91.234.17` from a tailnet
client. Check updater health with `systemctl status ddclient.timer duckdns.timer`
and `journalctl -u ddclient -u duckdns`. To revert the Cloudflare migration, change
`ssh.amahi.dev` back to a DNS-only CNAME to `buildfleet.duckdns.org` and disable
`services.ddclient`; keep DuckDNS enabled.

Jellyfin's runtime network settings in `/var/lib/jellyfin/config/network.xml`
trust `127.0.0.1` as the Nginx proxy and publish the server URL from each
request. This lets remote clients receive the public HTTPS URL while LAN and
Tailscale clients continue using their existing addresses. Port 8096 remains
restricted to the home Wi-Fi and Tailscale interfaces.

Transmission shares Gluetun's network namespace and cannot reach the network
without Gluetun's VPN firewall. Its UI is intentionally loopback-only; access
it remotely with an SSH tunnel. Completed manual downloads land under
`/srv/data/media/library/manual` and are exposed by the authenticated
`Media` Samba share.

Sonarr and Radarr are stopped while idle. Hermes starts them only for explicit
library-management work, imports with verified hard links so Transmission can
continue seeding, and stops them afterward.

Send YouTube links to the existing Hermes Telegram chat to queue them directly,
or describe a video and select a numbered search result. Playlists require a
preview and confirmation. Downloads default to 1080p and appear in Jellyfin's
**YouTube** library after indexing, with local titles, descriptions and artwork.
`sudo youtube-queue status` shows progress; `health` verifies yt-dlp and Jellyfin
access. A five-minute Hermes no-agent watcher reports changed outcomes.
Queue state lives in `/var/lib/youtube-queue`; the root-only Jellyfin API key is
`/var/lib/secrets/youtube-jellyfin-api-key`. Completed videos live under
`/srv/data/media/library/youtube`, with partial files outside the published tree.

## Agent development environments

Use `dev start <project>` to launch Codex inside a persistent Linux container,
or add `--agent claude`. New unassigned projects receive private GitHub repos;
agents work and push on task branches. See [development/README.md](development/README.md)
for login, previews, customization, and verification. Personal skills, hooks, and
portable Codex/Claude settings are synced from the separate private
`amahi2001/agent-config` repository; its local snapshot is applied on container startup.

## Repository layout

```text
.
├── flake.nix / flake.lock       # Inputs, formatter, and system build check
├── configuration.nix            # Host, users, packages, SSH, firewall
├── hardware-configuration.nix   # Machine hardware and filesystems
├── desktop.nix                  # Headless default, XFCE, NVIDIA, Bluetooth
├── containers.nix               # Docker and guarded AdGuard updates
├── files.nix                    # Nextcloud, Samba, Gluetun, Transmission
├── youtube.nix                  # Direct YouTube queue and background worker
├── servarr.nix                  # Prowlarr, FlareSolverr, Sonarr, Radarr
├── hermes.nix                   # Hermes agent, dashboard, tools, and skills
├── tailscale.nix                # Tailnet and exit-node configuration
├── update.nix                   # Guarded flake updates, upgrade, GC
├── web.nix                      # DuckDNS, ACME, Nginx, Vaultwarden
├── skills/media-queue/          # Hermes media search/queue/library workflow
├── skills/youtube-queue/        # YouTube CLI, Hermes skill, and regression tests
├── scripts/                     # Operational helpers
└── secrets/example/             # Safe templates only
```

Runtime state and credentials do not belong in Git. They live under
`/var/lib`, principally:

- `/var/lib/secrets/` for VPN, Nextcloud, DuckDNS, and sync credentials
- `/var/lib/hermes/env` for Hermes provider and messaging credentials
- `/var/lib/gluetun/` and `/var/lib/transmission-vpn/` for download services
- `/srv/data/` for files and media

## JavaScript runtime

Bun 1.4.5 and the fixed Node release lines are minimum security versions in
`configuration.nix` and `runtime-security.nix`. Newer nixpkgs packages take precedence. Development-image
Node and Bun pins advance through the guarded system updater.

Use `bun run script.ts` for local scripts and `bunx --bun <npm-package>` for
package executables. The `--bun` flag makes Node shebangs use Bun. Deno and
the `dx` wrapper are removed; Deno-specific URLs, JSR imports, and runtime
APIs must be ported before running them with Bun.

The daily vault sync runs an immutable Nix-store copy of
`scripts/bitwarden-sync.ts` using Bun. Its existing direction is
**Vaultwarden to Bitwarden**, including deletion of tracked Bitwarden items
that were removed from Vaultwarden. The timer and credentials are unchanged.
Profile state defaults to `/var/lib/bitwarden-sync`; the
`BITWARDEN_SYNC_STATE_DIR` override supports isolated testing.

The timer verifies the configured accounts and plans all cloud writes first. A read-only preview (`bun scripts/bitwarden-sync.ts --preview` in the service credential environment) uses private temporary CLI profiles and prints counts. For email accounts requiring new-device verification, configure source API credentials for this unattended login. It cross-checks personal item IDs using the account-encrypted CLI export in memory and holds the run if a personal item cannot be accounted for. Personal export must be enabled for both accounts. The sync holds the whole run on ambiguous adoption or duplicate tracking IDs. It also holds an empty personal inventory with pending deletions, or a deletion batch above 5% of eligible tracked personal items (at least one and at most ten allowed). Check the source account and reconcile intentional larger deletions in Bitwarden. Archived items and items with passkeys, SSH keys, attachments or organization ownership are excluded from automated edits. Keep an encrypted destination export for recovery before changing sync policy.

`bun test scripts/bitwarden-sync.test.ts` exercises the sync with a fake `bw`
and synthetic credentials; it never connects to either vault. These tests
also run in the Nix build sandbox as part of `nix flake check`. Existing Node
dependencies such as the packaged Bitwarden CLI and Warden MCP remain on
their declared runtimes.

## Deploy and validate

```bash
cd /etc/nixos

# Format, evaluate/build the flake check, then deploy.
nix fmt
nix flake check
sudo nixos-rebuild switch --flake /etc/nixos#buildfleet-server
```

The host `/` and `/run` are writable. Hermes gateway commands see a separate
read-only systemd sandbox (`ProtectSystem=strict`), with explicit writable media
paths for subtitle sidecars. Never remount `/` or `/run` to bypass it. From a
gateway session, run activation through the host system manager:

```bash
sudo systemd-run --wait --pipe --collect \
  /run/current-system/sw/bin/nixos-rebuild switch --flake /etc/nixos#buildfleet-server
```

`hermes.nix` owns the media allowlist and exposes Jellyfin's existing `ffprobe`
on the gateway PATH. The repository owns `skills/media-subtitles`; its runtime
skill is a symlink. See `AGENTS.md` for namespace checks and restart guidance.

For a non-deploying system validation:

```bash
sudo nixos-rebuild dry-build --flake /etc/nixos#buildfleet-server
```

## Change tracking

Make administrator changes on a short-lived branch and review them in a pull
request. Before pushing:

```bash
git diff --check
nix flake check
nix run nixpkgs#gitleaks -- dir --redact --no-banner .
```

Automatic updates build and test an isolated copy of the last deployed flake.
Uncommitted administrator changes remain separate. NixOS and its kernel update daily at 01:05–01:20 Eastern. Other system inputs deploy weekly;
Codex deploys daily at 04:30–04:45 Eastern. Stateful application changes receive
quiesced backups, service health checks, and recovery on failure. Docker upgrades
also protect active CI and dev work. See [automatic maintenance and recovery](UPDATES.md)
for schedules, coverage, retained state, and external update limits.

`codex-app-server-refresh` checks the remote app server every five minutes.
An outdated server is retired only after checking that its chats are idle and
no background terminals are running. The app reconnects through SSH using the
installed CLI. Busy servers stay running and are checked again on the next
timer; this also catches CLI upgrades applied manually or by the weekly job.
Failures are visible in `journalctl -u codex-cli-update -u codex-app-server-refresh`.

`codex-remote-control` checks Remote Control 30 seconds after boot and every
30 seconds afterward. It uses the existing private app-server socket, preserves
connected servers, and enables Remote Control through the native protocol when
disabled or errored. Only an absent server uses `codex remote-control start`.
This avoids the managed-daemon ownership error for desktop/SSH-owned servers
without restarting chats or creating a competing server. Successful runs verify
the native connection reaches `connected`; failures remain visible in the
service journal. Logs contain fixed outcomes, never pairing codes or account/
device identifiers. The timer and helper are declared in `update.nix`.

```bash
systemctl status codex-remote-control.service codex-remote-control.timer
journalctl -u codex-remote-control.service -n 20
```

The repository is public. Never place real credentials in examples, commits,
issues, or pull-request text. The ignore rules are a safety net, not a substitute
for the secret scan.

## Recovery

- Start the local GUI: `sudo systemctl isolate graphical.target`
- Return to headless mode: `sudo systemctl isolate multi-user.target`
- Roll back a deployment: select an older generation in GRUB or run
  `sudo nixos-rebuild switch --rollback`
- Inspect services: `systemctl status hermes-agent docker-gluetun docker-transmission-vpn prowlarr`
- Inspect timers: `systemctl list-timers --all`

## License

This configuration is provided as-is for reference. Adapt it to your own
hardware, network, accounts, and threat model.
