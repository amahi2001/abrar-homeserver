{ config, pkgs, ... }:
{
  systemd.services.tailscale-expiry-alert = {
    description = "Warn the owner before the Tailscale node key expires";
    after = [
      "network-online.target"
      "tailscaled.service"
    ];
    wants = [
      "network-online.target"
      "tailscaled.service"
    ];
    serviceConfig = {
      Type = "oneshot";
      User = "hermes";
      EnvironmentFile = "/var/lib/hermes/env";
      StateDirectory = "tailscale-expiry-alert";
      StateDirectoryMode = "0700";
      UMask = "0077";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      PrivateTmp = true;
      TimeoutStartSec = "40s";
      ExecStart = "${pkgs.python3}/bin/python -I ${./scripts/tailscale-expiry-alert.py} ${config.services.tailscale.package}/bin/tailscale";
    };
  };

  systemd.timers.tailscale-expiry-alert = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "5min";
      OnCalendar = "hourly";
      Persistent = true;
    };
  };
}
