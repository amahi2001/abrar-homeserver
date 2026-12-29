# Build maintenance candidates from the last deployed flake, never an editor's
# working tree. All deployments run tests, back up service state, and check health.
{
  config,
  pkgs,
  lib,
  deployedFlake,
  ...
}:
let
  stateHook = pkgs.writeShellScript "service-state" ''
    exec ${pkgs.python3}/bin/python -P ${./scripts/service-state.py} "$@"
  '';
  updater = pkgs.writeShellApplication {
    name = "system-update";
    runtimeInputs = with pkgs; [
      nix
      nixos-rebuild
      git
      gh
      systemd
      curl
      dnsutils
      tailscale
      docker
      util-linux
      coreutils
      postgresql
      rsync
    ];
    text = ''
      export HEADROOM_PYTHON=${codexRefreshPython}/bin/python
      exec ${pkgs.python3}/bin/python -P ${./scripts}/system-update.py "$@" --backup-hook ${stateHook}
    '';
  };
  updateJob = task: {
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    onFailure = [ "maintenance-alert@%n.service" ];
    restartIfChanged = false;
    stopIfChanged = false;
    environment = {
      NIX_CONFIG = "max-jobs = 1\ncores = 2\nmax-substitution-jobs = 2";
      FLEET_MAINTENANCE_MODULE = "${./scripts/fleet-state.py}";
      RUNNER_MAINTENANCE_MODULE = "${./github-actions/maintain.py}";
      RUNNER_REPOSITORIES = builtins.toJSON (import ./github-actions/repositories.nix);
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${updater}/bin/system-update ${task}";
      LoadCredential = "github-token:/var/lib/secrets/github-actions-token";
      TimeoutStartSec = "8h";
      TimeoutStopSec = "30min";
      UMask = "0077";
      Nice = 10;
      MemoryHigh = "10G";
      MemorySwapMax = "2G";
      # Root can use Nix's local store instead of the daemon, so bound this
      # transaction as well as nix-daemon's builders.
      IOWeight = 10;
      IOSchedulingClass = "idle";
      IOReadIOPSMax = "/nix/store 1500";
      # A separate write IOPS cap stalled shared ext4 writeback for minutes.
      IOWriteBandwidthMax = "/nix/store 8M";
    };
  };
  calendar = value: {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = value;
      Persistent = true;
      RandomizedDelaySec = "15min";
    };
  };
  codexRefreshPython = pkgs.python3.withPackages (ps: [ ps.websocket-client ]);
in
{
  environment.etc."nixos-deployed".source = deployedFlake;
  environment.systemPackages = [ updater ];
  systemd.tmpfiles.rules = [ "d /var/lib/nixos-updates 0700 root root -" ];

  # Cold builds previously starved live services on this host's shared SSD.
  nix.settings.max-substitution-jobs = 4;
  systemd.services.nix-daemon.serviceConfig = {
    IOWeight = 10;
    IOSchedulingClass = lib.mkForce "idle";
    IOReadIOPSMax = "/nix/store 1500";
    IOWriteBandwidthMax = "/nix/store 8M";
  };

  systemd.services.nixos-flake-update = lib.recursiveUpdate (updateJob "all") {
    description = "Build, test, deploy, and verify the latest stable system inputs";
    serviceConfig.SuccessExitStatus = [ 75 ];
  };
  systemd.timers.nixos-flake-update = calendar "Sun *-*-* 03:00:00 America/New_York";
  # A failed application release lookup must not block OS security updates.
  systemd.services.nixos-os-update = lib.recursiveUpdate (updateJob "os") {
    description = "Update the pinned NixOS release and its kernel";
    serviceConfig.SuccessExitStatus = [ 75 ];
  };
  systemd.timers.nixos-os-update = calendar "*-*-* 01:05:00 America/New_York";
  systemd.services.nixos-kernel-reboot = {
    description = "Reboot into a verified kernel only during an idle maintenance window";
    unitConfig.ConditionPathExists = "/var/lib/nixos-updates/reboot-required";
    environment = {
      HEADROOM_PYTHON = "${codexRefreshPython}/bin/python";
      RUNNER_REPOSITORIES = builtins.toJSON (import ./github-actions/repositories.nix);
      RUNNER_MAINTENANCE_MODULE = "${./github-actions/maintain.py}";
    };
    path = [ config.system.path ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.python3}/bin/python -P ${./scripts}/kernel_reboot.py --reboot";
      LoadCredential = "github-token:/var/lib/secrets/github-actions-token";
      TimeoutStartSec = "4min";
      UMask = "0077";
    };
  };
  systemd.timers.nixos-kernel-reboot = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 02,03,04:10,40:00 America/New_York";
      # Never catch up a missed reboot outside the maintenance window.
      Persistent = false;
    };
  };
  systemd.services.nixos-flake-retry = {
    description = "Retry deferred system updates after Headroom clients drain";
    unitConfig.ConditionPathExists = [
      "|/var/lib/nixos-updates/waiting-for-headroom"
      "|/var/lib/nixos-updates/waiting-for-os"
    ];
    serviceConfig.Type = "oneshot";
    environment.HEADROOM_PYTHON = "${codexRefreshPython}/bin/python";
    script = ''
      ${pkgs.python3}/bin/python -P ${./scripts}/headroom_maintenance.py retry
    '';
  };
  systemd.timers.nixos-flake-retry = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "15min";
      OnCalendar = "*:00/30";
    };
  };
  systemd.services.codex-cli-update = (updateJob "codex") // {
    description = "Build, test, deploy, and verify the latest Codex CLI";
  };
  systemd.timers.codex-cli-update = calendar "*-*-* 04:30:00 America/New_York";
  systemd.services.hermes-flake-update = (updateJob "hermes") // {
    description = "Build, test, deploy, and verify the latest stable Hermes release";
  };
  systemd.timers.hermes-flake-update = calendar "Sun *-*-* 05:00:00 America/New_York";
  systemd.services.adguardhome-update.onFailure = [ "maintenance-alert@%n.service" ];
  systemd.services.vpn-container-update.onFailure = [ "maintenance-alert@%n.service" ];
  systemd.services.github-actions-maintenance.onFailure = [ "maintenance-alert@%n.service" ];
  systemd.services.dev-runtime-maintenance.onFailure = [ "maintenance-alert@%n.service" ];
  systemd.services.adguardhome-update.serviceConfig.TimeoutStopSec = lib.mkForce "20min";
  systemd.services.vpn-container-update.serviceConfig.TimeoutStopSec = lib.mkForce "20min";

  # A separate autoUpgrade switch could otherwise deploy unvalidated dirty work.
  system.autoUpgrade.enable = lib.mkForce false;

  systemd.services."maintenance-alert@" = {
    description = "Record a failed maintenance job";
    scriptArgs = "%i";
    serviceConfig = {
      Type = "oneshot";
      UMask = "0077";
    };
    script = ''
      failed_unit="$1"
      mkdir -p /var/lib/nixos-updates/failures
      date --iso-8601=seconds > /var/lib/nixos-updates/failures/"$failed_unit"
      echo "Maintenance job $failed_unit failed. Inspect: journalctl -u $failed_unit" >&2
    '';
  };

  systemd.services.critical-services-recovery = {
    description = "Recover stopped critical services and check application health";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    onFailure = [ "maintenance-alert@%n.service" ];
    restartIfChanged = false;
    stopIfChanged = false;
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${updater}/bin/system-update --recover";
      TimeoutStartSec = "5min";
      UMask = "0077";
      Nice = 10;
    };
  };
  systemd.timers.critical-services-recovery = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "2min";
      OnUnitInactiveSec = "1min";
      AccuracySec = "1s";
    };
  };

  systemd.services.codex-app-server-refresh = {
    description = "Refresh outdated remote Codex app servers when idle";
    serviceConfig = {
      Type = "oneshot";
      User = "amahi";
      Group = "users";
      ExecStart = "${codexRefreshPython}/bin/python -P ${./scripts/codex-app-server-refresh.py} --socket /home/amahi/.codex/app-server-control/app-server-control.sock";
      TimeoutStartSec = "2min";
      UMask = "0077";
    };
  };

  systemd.services.codex-remote-control = {
    description = "Keep Codex Remote Control enabled and running";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    restartIfChanged = false;
    stopIfChanged = false;
    environment.HOME = "/home/amahi";
    serviceConfig = {
      Type = "oneshot";
      User = "amahi";
      Group = "users";
      WorkingDirectory = "/home/amahi";
      ExecStart = "/run/current-system/sw/bin/bash -lc 'exec ${codexRefreshPython}/bin/python -P ${./scripts}/codex-remote-control.py'";
      # Codex detaches its daemon; keep it alive after this command exits.
      KillMode = "process";
      TimeoutStartSec = "2min";
      UMask = "0077";
    };
  };
  # The native daemon can outlive the starter. Keep routine probes in a
  # separate cgroup so systemd never restarts a unit containing live sessions.
  systemd.services.codex-remote-control-check = {
    description = "Check Codex Remote Control and request recovery if disconnected";
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    environment.HOME = "/home/amahi";
    serviceConfig = {
      Type = "oneshot";
      User = "amahi";
      Group = "users";
      WorkingDirectory = "/home/amahi";
      ExecCondition = "${pkgs.bash}/bin/bash -c 'if ${codexRefreshPython}/bin/python -P ${./scripts}/codex-remote-control.py --check; then exit 1; fi'";
      ExecStart = "+${pkgs.systemd}/bin/systemctl start codex-remote-control.service";
      TimeoutStartSec = "3min";
      UMask = "0077";
    };
  };
  systemd.timers.codex-remote-control = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      Unit = "codex-remote-control-check.service";
      OnBootSec = "30s";
      OnUnitInactiveSec = "30s";
      AccuracySec = "1s";
    };
  };

  systemd.timers.codex-app-server-refresh = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "5min";
      OnUnitActiveSec = "5min";
    };
  };

  nix.gc = {
    automatic = true;
    dates = "Sat *-*-* 02:00:00 America/New_York";
    options = "--delete-older-than 7d";
  };
  nix.optimise.automatic = true;
  # The full-store scan can compete with an overnight build for several GiB.
  systemd.services.nix-optimise.serviceConfig = {
    ExecStart = lib.mkForce "${pkgs.util-linux}/bin/flock -n -F -E 75 /run/lock/nixos-flake-update.lock ${config.nix.package}/bin/nix-store --optimise";
    SuccessExitStatus = [ 75 ];
  };
}
