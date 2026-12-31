{
  description = "BuildFleet NixOS Configuration";

  inputs = {
    nixpkgs.url = "github:nixos/nixpkgs/nixos-26.11";
    # Jellyfin 12 changes its database and plugin API. Migrate the media library separately.
    media-nixpkgs.url = "github:nixos/nixpkgs/nixos-26.05";
    # Supplies stable security fixes before the full channel advances.
    security-nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.11-small";
    # Codex's Warden pin and older Hermes snapshots require Node 22.23.x.
    warden-nixpkgs.url = "github:NixOS/nixpkgs/69467f449339164b3f036b1dfa27b1b0c5e38925";
    hermes-agent.url = "github:NousResearch/hermes-agent/v1.0.3";
    cloakbrowser.url = "github:CloakHQ/CloakBrowser";
    # Tracks OpenAI Codex CLI releases independently of stable nixpkgs.
    codex-cli.url = "github:sadjow/codex-cli-nix";
    # Host tools update with system maintenance, independently of Codex's inputs.
    runtime-nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    # Source for the Caveman skills used by managed Hermes.
    caveman = {
      url = "github:JuliusBrussee/caveman/v5.1.0";
      flake = false;
    };
  };

  outputs =
    {
      self,
      nixpkgs,
      security-nixpkgs,
      media-nixpkgs,
      warden-nixpkgs,
      hermes-agent,
      cloakbrowser,
      codex-cli,
      runtime-nixpkgs,
      caveman,
    }:
    let
      system = "x86_64-linux";
      # The account-rename VM runs the receipt tests that need Linux user xattrs.
      maintenanceScripts = nixpkgs.lib.cleanSourceWith {
        src = ./scripts;
        filter = path: _: baseNameOf path != "test_token_eye_ca_alias.py";
      };
      buildfleet-server = nixpkgs.lib.nixosSystem {
        system = "x86_64-linux";
        specialArgs = {
          inherit cloakbrowser caveman;
          mediaPackages = media-nixpkgs.legacyPackages.${system};
          securityPackages = security-nixpkgs.legacyPackages.${system};
          wardenNode = warden-nixpkgs.legacyPackages.${system}.nodejs_22;
          codexCli = codex-cli;
          runtimePackages = runtime-nixpkgs.legacyPackages.${system};
          hermesAgent = hermes-agent;
          deployedFlake = self.outPath;
        };
        modules = [
          ./configuration.nix
          hermes-agent.nixosModules.default
        ];
      };
    in
    {
      nixosConfigurations.buildfleet-server = buildfleet-server;
      packages.${system}.dev = buildfleet-server.pkgs.callPackage ./development/package.nix { };

      # Make `nix flake check` evaluate and build the exact system closure that
      # `nixos-rebuild` deploys, rather than merely checking flake syntax.
      checks.${system} = {
        nixos = buildfleet-server.config.system.build.toplevel;
        account-rename = buildfleet-server.pkgs.testers.runNixOSTest (import ./tests/account-rename.nix);
        media-queue =
          buildfleet-server.pkgs.runCommand "media-queue-tests"
            { nativeBuildInputs = [ buildfleet-server.pkgs.python3 ]; }
            ''
              export PYTHONDONTWRITEBYTECODE=1
              python -m unittest discover -s ${./skills/media-queue}/tests -p 'test_*.py'
              python -m unittest discover -s ${./skills/media-cleanup}/tests -p 'test_*.py'
              touch "$out"
            '';
        maintenance =
          buildfleet-server.pkgs.runCommand "maintenance-tests"
            {
              nativeBuildInputs = [
                (buildfleet-server.pkgs.python3.withPackages (ps: [ ps.websocket-client ]))
                buildfleet-server.pkgs.git
                buildfleet-server.pkgs.rsync
                buildfleet-server.pkgs.util-linux
              ];
            }
            ''
              export PYTHONDONTWRITEBYTECODE=1
              python -m unittest discover -s ${maintenanceScripts} -p 'test_*.py' -v
              python -m unittest discover -s ${./shopping-research-mcp} -p 'test_*.py' -v
              touch "$out"
            '';
        github-actions =
          buildfleet-server.pkgs.runCommand "github-actions-maintenance-tests"
            { nativeBuildInputs = [ buildfleet-server.pkgs.python3 ]; }
            ''
              export PYTHONDONTWRITEBYTECODE=1
              python -m unittest discover -s ${./github-actions} -p test_maintain.py -v
              touch "$out"
            '';
        development =
          buildfleet-server.pkgs.runCommand "development-tests"
            {
              nativeBuildInputs = with buildfleet-server.pkgs; [
                bun
                git
                util-linux
                bash
              ];
            }
            ''
              export HOME="$TMPDIR/home"
              mkdir -p "$HOME"
              for script in ${./development}/*.sh; do bash -n "$script"; done
              bun test --timeout 30000 ${./development}/dev.test.ts
              touch "$out"
            '';
        youtube-queue =
          buildfleet-server.pkgs.runCommand "youtube-queue-tests"
            { nativeBuildInputs = [ buildfleet-server.pkgs.python3 ]; }
            ''
              export PYTHONDONTWRITEBYTECODE=1
              python -m unittest discover -s ${./skills/youtube-queue}/tests -v
              touch "$out"
            '';
        bitwarden-sync =
          buildfleet-server.pkgs.runCommand "bitwarden-sync-tests"
            {
              nativeBuildInputs = [ buildfleet-server.pkgs.bun ];
              SYNC_TEST_SCRIPT = ./scripts/bitwarden-sync.ts;
            }
            ''
              bun test --timeout 30000 ${./scripts/bitwarden-sync.test.ts}
              touch "$out"
            '';
      };

      formatter.${system} = nixpkgs.legacyPackages.${system}.nixfmt;
    };
}
