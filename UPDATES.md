# Automatic maintenance

Native services follow the supported NixOS stable branch: nginx, Vaultwarden,
Nextcloud/PHP/Redis/PostgreSQL, Jellyfin, Servarr, Samba, SSH, Tailscale, Docker,
desktop services, and their dependencies. Security overrides are minimum versions;
newer nixpkgs packages take precedence. NixOS release-branch upgrades, Nextcloud,
and database major-version migrations remain deliberate administrative operations.

The stable private Hermes URL is `https://hermes.amahi.dev`, served by Nginx
over Tailscale and proxied to the existing Hermes WebUI on `127.0.0.1:8787`.
This is the `nesquena/hermes-webui` backend expected by Hermex, separate from
the built-in dashboard on port 9119. The existing checkout, `.env`, password,
and WebUI state are preserved. Its DNS-only `A` record points to
`100.91.234.17`. ACME DNS validation delegates
`_acme-challenge.hermes.amahi.dev` through a `CNAME` to
`_acme-challenge.buildfleet.duckdns.org`, using the existing DuckDNS credential.
The tracked host setting in `tailnet-legacy-host.nix` enrolls the current server in the transition. Set it to `null` on a fresh installation or after the last client migrates and rebuild. For new enrollment, set the Tailscale node name to `nix-server` and verify that `tailscale status --json | python3 -c 'import json,sys; print(json.load(sys.stdin)["Self"]["DNSName"])' ` returns `nix-server.tailcb7cdb.ts.net.`. Issuance checks that name before publishing. Before activating the migration, verify the built system contains `etc/buildfleet/transmission-legacy-host` and the previous certificate is still present and valid.

The previous Transmission name, `buildfleet-server.tailcb7cdb.ts.net`, only works for clients with an existing DNS mapping. Tailscale can no longer issue a certificate for that name. Migrate those clients within seven days of cutover and remove the compatibility route after checking them. The old certificate expires on January 20, 2027.

Nginx also preserves Transmission at `https://nix-server.tailcb7cdb.ts.net`;
its certificate is issued and renewed with `tailscale cert`. Renewal runs
independently of nginx startup and keeps the published certificate while
Tailscale is signed out. After reauthorization, verify the canonical name and
addresses and run `sudo systemctl start tailscale-nginx-cert.service`.

These endpoints are Nix-managed contracts: maintenance must preserve their URLs
when replacing backends, and must not retire them because no client is connected.
Deployment health gates must check the stable HTTPS endpoints and Hermes
authentication. The built-in dashboard remains separately available at
`http://nix-server.tailcb7cdb.ts.net:9119`. `hermes-webui.service` supervises
the existing WebUI at boot, using the current Hermes runtime and existing
WebUI credentials and state. `hermes-webui-start` starts that service.
Systemd supervises the process while it loads. The updater allows up to five
minutes for cold startup followed by seven healthy samples over 30 seconds.
This keeps a slow WebUI import from aborting the entire system switch.
Host-local HTTPS checks use the same vhost, certificate and authentication
through nginx's loopback listener on port `9443`. Verify WebUI login,
authenticated session access, and SSE streaming after endpoint changes.

Temporary Nix runtime replacements supply patched Node.js, Brotli, c-ares,
OpenSSL, and SQLite where stable nixpkgs is behind. Library replacements check exported
symbols, SONAME compatibility, and actual APIs before deployment. They retire
automatically when nixpkgs reaches the minimum versions.
The current floors are Node.js 22.23.4, 24.22.1 and 26.12.1 from the
[October security release](https://nodejs.org/en/blog/vulnerability/october-2026-security-releases),
and [Bun 1.4.5](https://github.com/oven-sh/bun/releases/tag/bun-v1.4.5).
Hermes' locked cryptography wheel also has a compatible package override for
50.0.2 with OpenSSL 4.0.3, checked with AES-GCM, X.509, and a local TLS handshake.
Its Brotli Python binding is similarly patched to brotlicffi 1.2.1.0, with the
loaded native decoder version and compression round trip checked directly.

| Component | Schedule, Eastern time | Validation and recovery |
| --- | --- | --- |
| NixOS and Linux kernel | Daily 01:05–01:20 | Refresh only the stable and small NixOS inputs with the full system deployment safeguards |
| Pending kernel reboot | 02:10–04:40 every 30 minutes | Verify the boot target, check health and idle clients twice, respect shutdown inhibitors |
| System and flake inputs | Sunday 03:00–03:15 | Full flake tests and system build; service, DNS and application health; generation and application-state recovery |
| Codex CLI | Daily 04:30–04:45 | Full build and tests, core service checks, deployed CLI verification, and idle remote-server refresh every five minutes |
| Hermes | Sunday 05:00–05:15 | Latest stable release, idle gateway gate, package/runtime version and backend health |
| Hermes MCP dependencies | Tuesday 05:00–05:15 | npm/pip and installed Google API/OAuth updates, Python refresh, browser/MCP smoke checks, directory rollback |
| AdGuard Home | Wednesday 05:00–05:15 | Image pull, config snapshot, HTTP and DNS checks, image/config rollback |
| Gluetun and Transmission | Wednesday 05:30–05:45 | Coordinated image/config updates, healthy tunnel, shared namespace, firewall and authenticated RPC checks |
| GitHub Actions runners | Hourly retry; package rebuild at least weekly | Official stable vendor image, Ubuntu package updates, Node 24 checks, idle replacement, registration health and image rollback |
| Development boxes | Sunday 07:00 and hourly retry | Refreshed Node 24/Bun/Codex/Claude/uv pins, package rebuild, runtime/tool checks, existing agent/project locks, image/config rollback |

Warden updates use the dedicated `warden-nixpkgs` input for Node 22.23.5
and npm 10.9.11. Revisit this pin when Warden accepts newer Node minor
versions. Its launcher follows
the installed manifest, keeping older releases on Node 24 and restoring that
runtime choice on rollback. Browser tooling continues to use Node 24.

Maintenance does not advance user skills/plugin locks or modify project source.
Stopped dev projects and on-demand Sonarr/Radarr stay stopped. Docker upgrades
quiesce idle CI/dev workloads and restore their prior running set; active or unknown
work defers deployment. Live restore provides additional protection during daemon
replacement. The TokenEye proxy holds a development shell for its lifetime.
Before Docker or its project image can change, the owner checks Codex threads,
background terminals, both routing listeners and live connections twice. An
idle proxy is stopped under the host deployment lock. Normal fleet and dev
locks still apply. After the project locks are released the owner restores the
previously active proxy and verifies both routes, including on failure. The
system updater records a busy proxy in
`/var/lib/nixos-updates/waiting-for-headroom`. A 30-minute timer probes again
before starting a fresh guarded update. Dev runtime maintenance retries hourly.
The hourly TokenEye binary updater also checks idle clients before building
and again before replacing the live proxy. An active conversation defers
the upgrade without interrupting its connection.

Runner and development image builds share the system updater's maintenance
lock. When busy, their hourly timers retry. The daily Nix store optimizer
also skips a busy maintenance window. The scheduled shopping backup
waits up to eight hours for the same lock before starting its snapshot.
Nix maintenance runs with low I/O priority and an 8 MB/s write limit per
service on the root SSD. Host writeback starts at 32 MiB of dirty memory
and throttles writers at 256 MiB.

## Source and state ownership

`/etc/nixos` remains the editable configuration. Each successful system generation
exposes its immutable flake source at `/etc/nixos-deployed`. Automatic maintenance
copies that deployed source into `/var/lib/nixos-updates`, updates its pins, builds
and tests it, and deploys only that candidate. Uncommitted work in `/etc/nixos`
cannot block maintenance or become an accidental deployment.

After success, changed source pins are copied back only when the corresponding
editable file still matches the deployed baseline. Concurrent administrative edits
win; a warning identifies pins that need reconciliation before a manual rebuild.
Automatic maintenance does not commit or push unrelated administrator work.

Application snapshots quiesce writers, preserve ownership and permissions, and
include a PostgreSQL dump for Nextcloud. Uploaded files, media downloads, and
excluded dependency caches are not deleted during state recovery. Failed updates
retain their candidate, logs, and recovery state. These local snapshots protect an
update transaction; they are not an off-machine disaster-recovery backup.
Successful transactions older than 30 days are pruned, keeping at least the newest
three; failed transactions remain available for inspection.

Nextcloud snapshots stop the cron timer, cron process group, and PHP workers
before copying state or dumping the database. Backups do not enable maintenance
mode, so an interrupted backup cannot leave that flag behind. Updates defer if
Nextcloud is already in maintenance, needs a database upgrade, reports unknown
readiness, or has setup/database maintenance running. Intentional maintenance
remains under administrator control; recovery never clears it automatically.

The recovery timer checks every minute and starts stopped critical services and
Nextcloud's cron timer when no deployment or MCP refresh holds their locks.
Recovery remains available throughout Nix downloads and builds. Health
checks exercise Nextcloud's status, login page, and WebDAV authentication. They
also require the cron timer to remain active. Failed rollbacks retain their
snapshots for manual inspection rather than overwriting newly accepted work.

Scheduled updates wait for the preceding update to release the maintenance
lock. Deployments and rollbacks verify that the running system and
boot default match the intended generation. Codex updates that leave application,
Nginx, and Tailscale units unchanged allow the recovery timer to monitor Hermes
and the private HTTPS endpoints independently. Hermes changes still require the gateway's idle and readiness
checks. Tailnet HTTPS checks report a deferral when Tailscale requires login or
device approval. Local TLS and authentication checks remain active.

## Inspection and recovery

```sh
systemctl list-timers --all
systemctl --failed
system-update --check
sudo systemctl start nixos-flake-update.service
sudo journalctl -u nixos-flake-update.service -n 100
sudo cat /var/lib/nixos-updates/latest.json
```

Failed jobs activate `maintenance-alert@JOB.service` and leave a dated record under
`/var/lib/nixos-updates/failures/JOB`, named for the actual failed unit. These are
local journal and filesystem records, not external notifications. Review the
failed job's journal and retained transaction before attempting a manual restore.
Do not restore databases while their applications are writing.

`nixos-os-update.service` follows the release pinned in `flake.nix`, including
its default kernel and matching modules. It can run independently of application
release lookups. A busy proxy leaves `waiting-for-os` for the half-hour retry.
Use `sudo systemctl start nixos-os-update.service` to run the same job manually.
Preserve `system.stateVersion` across release migrations.

The updater records a kernel change in `/var/lib/nixos-updates/reboot-required`.
Only `nixos-kernel-reboot.timer` requests the restart. It never catches up a
missed window during the day. It checks the booted kernel, marker, active and
default generations, GRUB entry, service health and Tailscale. It defers during
maintenance, SSH or local sessions, open Samba files, active web transfers,
development work, busy Codex or Hermes sessions, or active GitHub runners.
An open SSH tunnel also defers reboot. The host must be up for at least 30 minutes.
Inspect deferrals with `journalctl -u nixos-kernel-reboot.service`. The next
check clears the marker once the intended kernel is running.

## External limits

- Editor-owned SSH servers update when an updated VS Code/Windsurf/Devin desktop
  client reconnects. This server cannot update that workstation's editor.
- The project-owned TokenEye Headroom proxy follows its dev-box base updates,
  but Headroom and its private Python version are pinned in the project's
  `.dev/tools.lock.json`. Updating those dependencies requires the project's
  tests and release process. Its user service retries across box maintenance.
- GitHub's current runner retains a legacy Node 20 compatibility payload. Managed
  action execution and internal tools are explicitly configured to use patched
  Node 24; vendor files are not modified.
- CloakBrowser's upstream Nix package currently contains Chromium 146. Newer
  vendor binaries require a license; no license is available here. Dependency
  updates preserve the existing stealth-browser behavior and cannot certify that
  old browser as current.
- Bitwarden CLI prefers the newer package from the independent `runtime-nixpkgs`
  input when stable is behind (currently 2026.9.1 versus stable's 2026.4.2).
  Full system maintenance refreshes that input; daily Codex updates leave it
  pinned so they do not change Hermes's Bitwarden tools or require an idle gateway.
  Warden's supported `BW_BIN` selects that Nix command; Warden 0.2.60 separately
  bundles CLI 2026.10.0. Both graphs retain dependencies flagged by npm audit
  (`tmp`, `node-forge`, and `multer`); selecting `BW_BIN` does not remove that
  risk. No existing locked Nix input provides 2026.10.0, and the latest vendor
  release still has affected dependencies. Upstream fixes remain necessary.
