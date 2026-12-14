{ pkgs, lib, ... }:

{
  # Load the AMD watchdog before the service manager starts on the real root.
  boot.initrd.kernelModules = [ "sp5100_tco" ];
  # Give PID 1 headroom during cold builds on the shared system disk.
  systemd.settings.Manager.RuntimeWatchdogSec = "5min";

  # Percentage defaults let a cold build queue gigabytes of writes on the
  # root SSD before writeback throttles the writer. Bound that backlog.
  boot.kernel.sysctl = {
    "vm.dirty_background_bytes" = 32 * 1024 * 1024;
    "vm.dirty_bytes" = 256 * 1024 * 1024;
  };

  services.journald = {
    storage = "persistent";
    extraConfig = ''
      SyncIntervalSec=30s
    '';
  };

  services.sysstat = {
    enable = true;
    collect-frequency = "*:00/2";
    collect-args = "-S XALL 1 1";
  };
  # sadc fixes the day's activity set when it creates the file. Include disks
  # in the boot record too, or the first day's samples silently omit them.
  systemd.services.sysstat.serviceConfig.ExecStart =
    lib.mkForce "${pkgs.sysstat}/lib/sa/sa1 --boot -S XALL";
  services.smartd.enable = true;
  environment.systemPackages = [
    pkgs.sysstat
    pkgs.smartmontools
  ];

  systemd.services.wifi-recovery = {
    description = "Recover the host Wi-Fi link after sustained gateway loss";
    after = [ "NetworkManager.service" ];
    path = [
      pkgs.networkmanager
      pkgs.iputils
    ];
    environment.LC_ALL = "C";
    serviceConfig = {
      Type = "oneshot";
      TimeoutStartSec = "65s";
      RuntimeDirectory = "wifi-recovery";
      RuntimeDirectoryPreserve = "yes";
    };
    script = builtins.readFile ./scripts/wifi-recovery.sh;
  };

  systemd.timers.wifi-recovery = {
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnBootSec = "3min";
      OnUnitInactiveSec = "90s";
      AccuracySec = "5s";
    };
  };
}
