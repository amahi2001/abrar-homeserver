{
  config,
  pkgs,
  lib,
  cloakbrowser,
  codexCli,
  runtimePackages,
  securityPackages,
  ...
}:
let
  legacyTransmissionHost = import ./tailnet-legacy-host.nix;
in
{
  imports = [
    ./shopping-research-mcp/preserved-runtime.nix
    ./shopping-research-mcp/shopping-research-mcp.nix
    ./hardware-configuration.nix
    ./desktop.nix
    ./web.nix
    ./containers.nix
    ./claude-mem.nix
    ./github-actions.nix
    ./development.nix
    ./token-eye.nix
    ./files.nix
    ./youtube.nix
    ./servarr.nix
    ./hermes.nix
    ./codex-assistant.nix
    ./tailscale.nix
    ./tailscale-expiry-alert.nix
    ./update.nix
    ./host-reliability.nix
    ./mcp-updates.nix
    ./runtime-security.nix
  ];

  # Bootloader
  boot.loader.grub.enable = true;
  boot.loader.grub.device = "/dev/sda";
  boot.loader.grub.useOSProber = true;

  # SCTP is unused here. Block loading it while the NGINX2ROOT kernel fix is pending.
  boot.extraModprobeConfig = ''
    install sctp ${pkgs.coreutils}/bin/false
  '';

  # Hostname
  networking.hostName = "buildfleet-server";

  # Networking
  networking.networkmanager.enable = true;
  # Wi-Fi is the only remote access path, so favour connection reliability over
  # the small savings from client-oriented Wi-Fi power saving.
  networking.networkmanager.wifi.powersave = false;

  # Time zone and locale
  time.timeZone = "America/New_York";
  i18n.defaultLocale = "en_US.UTF-8";
  i18n.extraLocaleSettings = {
    LC_ADDRESS = "en_US.UTF-8";
    LC_IDENTIFICATION = "en_US.UTF-8";
    LC_MEASUREMENT = "en_US.UTF-8";
    LC_MONETARY = "en_US.UTF-8";
    LC_NAME = "en_US.UTF-8";
    LC_NUMERIC = "en_US.UTF-8";
    LC_PAPER = "en_US.UTF-8";
    LC_TELEPHONE = "en_US.UTF-8";
    LC_TIME = "en_US.UTF-8";
  };

  # Users and groups
  users.users.amahi = {
    isNormalUser = true;
    description = "Amahi";
    uid = 1000;
    group = "users";
    home = "/home/amahi";
    autoSubUidGidRange = false;
    subUidRanges = [
      {
        startUid = 100000;
        count = 65536;
      }
    ];
    subGidRanges = [
      {
        startGid = 100000;
        count = 65536;
      }
    ];
    extraGroups = [
      "networkmanager"
      "wheel"
      "docker"
      "hermes"
      "nixconfig"
      "media"
      "files"
    ];
    packages = with pkgs; [ ];
  };

  users.groups.nixconfig = {
    gid = 1001;
  };

  # Sudo
  security.sudo.enable = true;
  security.sudo.extraRules = [
    {
      groups = [ "wheel" ];
      commands = [
        {
          command = "ALL";
          options = [
            "NOPASSWD"
            "SETENV"
          ];
        }
      ];
    }
  ];

  # System packages
  nixpkgs.config.allowUnfree = true;
  # Enforce security floors until nixpkgs catches up; never downgrade a newer package.
  nixpkgs.overlays = [
    (
      _final: prev:
      let
        atLeast =
          package: version: override:
          if lib.versionOlder package.version version then package.overrideAttrs override else package;
      in
      {
        nginxStable =
          if lib.versionOlder prev.nginxStable.version "1.30.7" then
            securityPackages.nginxStable
          else
            prev.nginxStable;
        # Keep host tools independent of the daily Codex input refresh.
        bitwarden-cli =
          let
            candidate = runtimePackages.bitwarden-cli;
          in
          if lib.versionOlder prev.bitwarden-cli.version candidate.version then
            candidate
          else
            prev.bitwarden-cli;
        bun = atLeast prev.bun "1.4.5" (_old: rec {
          version = "1.4.5";
          src = prev.fetchurl {
            url = "https://github.com/oven-sh/bun/releases/download/bun-v${version}/bun-linux-x64.zip";
            hash = "sha256-lFWbO1KJlaSUUvnyQEzsdPLv19BuCgAKjNIUsCw2Zus=";
          };
        });
      }
    )
  ];
  environment.systemPackages = with pkgs; [
    config.boot.kernelPackages.cpupower
    wget
    unzip
    vim
    pciutils
    iw
    gnumake
    git
    gh
    gcc
    bc
    linuxHeaders
    docker
    docker-compose
    ripgrep
    fd
    gzip
    certbot
    dnsutils
    btop
    lm_sensors
    bun
    # Codex Security's MCP server and Python helpers run on the host.
    nodejs_24
    python3
    # Latest release from the dedicated Codex flake, not the older stable
    # nixpkgs package. Updated by codex-cli-update.service.
    codexCli.packages.x86_64-linux.default
    rtk
    cloakbrowser.packages.x86_64-linux.default
    bitwarden-cli
  ];

  # schedutil is the kernel's built-in default. Setting cpuFreqGovernor
  # asks systemd-modules-load to load a nonexistent cpufreq_schedutil module.
  powerManagement.enable = true;

  # nix-ld for running non-Nix binaries
  programs.nix-ld.enable = true;
  programs.nix-ld.libraries = with pkgs; [
    stdenv.cc.cc
    openssl
    zlib
    libunwind
    libuuid
    curl
  ];

  # SSH
  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
    };
  };

  # Cockpit - Web-based server management
  services.cockpit = {
    enable = true;
    port = 9090;
    settings = {
      WebService = {
        Origins = lib.mkForce (
          lib.concatStringsSep " " (
            [
              "https://nix-server.tailcb7cdb.ts.net:9090"
              "https://100.91.234.17:9090"
            ]
            ++ lib.optional (legacyTransmissionHost != null) "https://${legacyTransmissionHost}:9090"
          )
        );
      };
    };
  };

  # Firewall
  networking.firewall.allowedTCPPorts = [
    22
    80
    443
    53
    8080
  ];
  networking.firewall.allowedUDPPorts = [ 53 ];
  networking.firewall.enable = true;
  networking.firewall.logRefusedConnections = true;

  # Keep the repository itself collaborative without recursively marking every
  # tracked source file executable on each rebuild.
  systemd.tmpfiles.rules = [
    "d /etc/nixos 0775 root nixconfig -"
  ];

  # Nix
  nix.settings.experimental-features = [
    "nix-command"
    "flakes"
  ];

  system.stateVersion = "26.05";
}
