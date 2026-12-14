# Critical service availability

The critical services already start at boot through their NixOS modules. The
recovery timer covers services left stopped after startup or dependency failures
and services without native automatic restarts. Existing restart policies and
native start limits, including PostgreSQL's database protection, remain in
effect.

`critical-services-recovery.timer` runs two minutes after boot and one minute
after each check finishes. It checks SSH, Tailscale, nginx, Docker, AdGuard,
Gluetun, Transmission, Vaultwarden, Jellyfin, Prowlarr, FlareSolverr, PostgreSQL,
Nextcloud PHP/Redis, Samba, and the Hermes gateway, dashboard, and WebUI.

The job starts inactive or failed critical services without restarting running
ones. It respects native start limits and leaves services that are starting or
stopping alone. The existing network and fail-closed VPN dependencies still
control startup. Sonarr, Radarr, development containers and CI runners retain
their existing on-demand or maintenance-controlled lifecycle.

Recovery takes the MCP maintenance and host deployment locks without waiting.
It continues during long Nix builds and skips checks while a deployment or MCP
refresh owns either lock. This protects stopped applications during backups and
restores. A manually stopped critical service will otherwise be started again
on the next check. Remove it from the managed set before a permanent shutdown.

Health checks verify local DNS, the AdGuard UI, Nextcloud HTTPS readiness,
Vaultwarden, Jellyfin and Hermes. Hermes uses the local TLS listener and checks
tailnet HTTPS whenever Tailscale is enrolled. An unhealthy running service is reported
without killing active work. Failed checks appear in the journal and local
maintenance records. See [external monitoring](EXTERNAL_AVAILABILITY.md)
for the independent public probes and private Tailscale expiration warnings.

PID 1 services the SP5100 hardware watchdog every 150 seconds or sooner. A
five-minute timeout allows for storage pressure during maintenance. Confirm
the driver is armed with `cat /sys/class/watchdog/watchdog0/{state,timeout}`.
The persistent journal syncs every 30 seconds. Use `journalctl --list-boots`
and `sar -A -f /var/log/sa/saDD` to inspect earlier boots and two-minute
resource samples. SMART monitoring covers both SATA disks.

`wifi-recovery.timer` checks the local IPv4 gateway over Wi-Fi every 90 seconds.
Three consecutive failed probes trigger a NetworkManager reconnect. A sustained
outage spaces retries about ten minutes apart. Disabling the Wi-Fi radio
suspends recovery.

```bash
systemctl status critical-services-recovery.timer
journalctl -u critical-services-recovery.service -n 30
sudo system-update --check
sudo systemctl start critical-services-recovery.service
systemctl --failed
```

Hardware, storage, network, account authentication and external provider outages
still need their underlying problem resolved. These policies restore stopped
services; they do not guarantee uninterrupted uptime or automatically restart
unresponsive services that still have a running process.
