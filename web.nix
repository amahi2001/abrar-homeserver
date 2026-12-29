# Public-facing web stack: ACME, Nginx, Cloudflare DDNS, DuckDNS
{
  config,
  pkgs,
  lib,
  ...
}:
let
  tailnetHost = "nix-server.tailcb7cdb.ts.net";
  mobilePort = 9444;
  umamiPort = 9445;
  umamiBackend = "http://127.0.0.1:${toString config.services.umami.settings.PORT}";
  umamiWebsite = "9e544862-49ed-4ab9-abd0-61e976e2db73";
  umamiRead = path: {
    proxyPass = "${umamiBackend}${path}";
    recommendedProxySettings = false;
    extraConfig = ''
      limit_except GET { deny all; }
      proxy_pass_request_headers off;
      proxy_pass_request_body off;
      proxy_set_header Content-Length "";
      access_log off;
    '';
  };
  umamiCollect = path: size: {
    proxyPass = "${umamiBackend}${path}";
    recommendedProxySettings = false;
    extraConfig = ''
      limit_except POST { deny all; }
      client_max_body_size ${size};
      client_body_buffer_size ${size};
      proxy_pass_request_headers off;
      proxy_set_header Content-Type $content_type;
      proxy_set_header User-Agent $http_user_agent;
      proxy_set_header X-Forwarded-For $remote_addr;
      proxy_set_header X-Umami-Website-Id $http_x_umami_website_id;
      proxy_set_header X-Umami-Hostname $host;
      proxy_set_header X-Umami-Cache $http_x_umami_cache;
      access_log off;
    '';
  };
  webapp = {
    enabled = true;
    host = "127.0.0.1";
    port = 9120;
    public_url = "https://${tailnetHost}:${toString mobilePort}";
  };
  hermesPython = config.services.hermes-agent.package.hermesVenv;
  hermesWebuiDir = "/var/lib/hermes/hermes-webui";
  hermesWebui = pkgs.writeShellScript "hermes-webui" ''
    set -eu
    : "''${HERMES_WEBUI_PASSWORD:?Set HERMES_WEBUI_PASSWORD in ${hermesWebuiDir}/.env}"
    export HERMES_HOME=/var/lib/hermes/.hermes
    export HERMES_WEBUI_STATE_DIR=/var/lib/hermes/.hermes/webui
    export HERMES_WEBUI_PYTHON=${hermesPython}/bin/python3
    HERMES_WEBUI_AGENT_DIR="$(${hermesPython}/bin/python3 -I -B -c 'import importlib.util, os; print(os.path.dirname(importlib.util.find_spec("run_agent").origin))')"
    export HERMES_WEBUI_AGENT_DIR
    export HERMES_WEBUI_SERVER_CWD=/var/lib/hermes/workspace
    export HERMES_WEBUI_TRUST_FORWARDED_PROTO=1 HERMES_WEBUI_DISABLE_LOCAL_VENV=1
    export HERMES_WEBUI_PRESERVE_ENV=1 PYTHONDONTWRITEBYTECODE=1
    exec ${hermesPython}/bin/python3 ${hermesWebuiDir}/bootstrap.py \
      --no-browser --foreground --skip-agent-install --host 127.0.0.1 8787
  '';
  hermesWebuiStart = pkgs.writeShellScriptBin "hermes-webui-start" ''
    exec /run/wrappers/bin/sudo -n ${pkgs.systemd}/bin/systemctl start hermes-webui.service
  '';
  # Only the existing installation opts in during its client migration.
  legacyTransmissionHost = import ./tailnet-legacy-host.nix;
  tailnetListen = [
    {
      addr = "100.91.234.17";
      port = 443;
      ssl = true;
    }
    {
      addr = "[fd7a:115c:a1e0::3601:eaab]";
      port = 443;
      ssl = true;
    }
  ];
in
{
  environment.etc = lib.optionalAttrs (legacyTransmissionHost != null) {
    "buildfleet/transmission-legacy-host".text = legacyTransmissionHost + "\n";
  };
  environment.systemPackages = [ hermesWebuiStart ];

  # Hermes Mobile uses the gateway's Webapp and its existing sign-in providers.
  services.hermes-agent.settings.webapp = webapp;
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [
    mobilePort
    umamiPort
  ];
  systemd.tmpfiles.rules = [ "d /var/lib/hermes-webapp 0755 root root -" ];

  services.umami = {
    enable = true;
    settings = {
      PORT = 3010;
      APP_SECRET_FILE = "/var/lib/umami/app-secret";
      PRIVATE_MODE = true;
      DISABLE_TELEMETRY = true;
    };
  };
  systemd.services.umami.after = [ "postgresql-setup.service" ];

  # Self-hosted Umami keeps recordings indefinitely, including saved ones.
  systemd.timers.umami-replay-retention.timerConfig.Persistent = true;
  systemd.services.umami-replay-retention = {
    description = "Expire portfolio and demo session replays after 30 days";
    startAt = "hourly";
    after = [ "postgresql.service" ];
    path = [ config.services.postgresql.package ];
    serviceConfig = {
      Type = "oneshot";
      User = "umami";
      NoNewPrivileges = true;
      ProtectSystem = "strict";
      ProtectHome = true;
    };
    script = ''
      psql -X -v ON_ERROR_STOP=1 -d umami <<'SQL'
      WITH expired AS (
        DELETE FROM session_replay
        WHERE website_id IN ('${umamiWebsite}', 'bade8f79-ae24-47d8-90b1-4974cd860861')
          AND created_at < now() - interval '30 days'
        RETURNING website_id, visit_id
      )
      DELETE FROM session_replay_saved s USING expired e
      WHERE s.website_id = e.website_id AND s.visit_id = e.visit_id;
      SQL
    '';
  };

  systemd.services.hermes-webui = {
    description = "Hermes WebUI for Hermex";
    wantedBy = [ "multi-user.target" ];
    after = [ "hermes-agent.service" ];
    environment.PATH = lib.mkForce "/run/current-system/sw/bin:/run/wrappers/bin";
    serviceConfig = {
      User = "hermes";
      Group = "hermes";
      WorkingDirectory = hermesWebuiDir;
      EnvironmentFile = [
        "-/var/lib/hermes/.hermes/.env"
        "${hermesWebuiDir}/.env"
      ];
      UMask = "0077";
      # A failed ExecStartPost kills a still-loading WebUI and fails the whole
      # system switch. The updater checks readiness after activation instead.
      Type = "exec";
      ExecStart = hermesWebui;
      Restart = "always";
      RestartSec = "5s";
      TimeoutStopSec = "120s";
    };
  };

  # Update SSH directly in Cloudflare; DuckDNS remains an independent fallback.
  services.ddclient = {
    enable = true;
    protocol = "cloudflare";
    username = "token";
    zone = "amahi.dev";
    domains = [ "ssh.amahi.dev" ];
    passwordFile = "/var/lib/secrets/cloudflare-ddns-token";
    interval = "5min";
    usev4 = "webv4, webv4=ipify-ipv4";
    usev6 = "";
    extraConfig = "ttl=300";
  };

  # DuckDNS dynamic DNS
  services.duckdns = {
    enable = true;
    domains = [ "buildfleet" ];
    tokenFile = "/var/lib/secrets/duckdns-token.txt";
  };

  # Retry transient provider failures within the five-minute update interval.
  # Keep the token in the credential file and curl's stdin, never its argv.
  systemd.services.duckdns = {
    after = [
      "network-online.target"
      "docker-adguardhome.service"
    ];
    wants = [
      "network-online.target"
      "docker-adguardhome.service"
    ];
    serviceConfig = {
      Type = lib.mkForce "oneshot";
      TimeoutStartSec = "180s";
    };
    script = lib.mkForce ''
      set -euo pipefail
      token="$(${pkgs.systemd}/bin/systemd-creds cat DUCKDNS_TOKEN_FILE)"
      domains=${lib.escapeShellArg (lib.concatStringsSep "," config.services.duckdns.domains)}

      if ! response="$(${pkgs.curl}/bin/curl --fail --silent --show-error \
        --connect-timeout 10 --max-time 20 \
        --retry 24 --retry-all-errors --retry-delay 5 --retry-max-time 120 \
        --config - <<< "url = \"https://www.duckdns.org/update?verbose=true&domains=$domains&token=$token&ip=\"")"; then
        echo "DuckDNS update failed after bounded retries; the next timer run will retry."
        exit 1
      fi
      unset token

      read -r result <<< "$response"
      if [ "$result" != "OK" ]; then
        echo "DuckDNS rejected the update; check the configured domains and credential."
        exit 1
      fi
      echo "DuckDNS update succeeded."
    '';
  };

  # ACME / Let's Encrypt: HTTP validation for amahi.dev, DNS for legacy names.
  security.acme = {
    acceptTerms = true;
    defaults = {
      email = "buildfleet@proton.me";
      group = "nginx";
      dnsPropagationCheck = true;
    };
    certs."amahi.dev" = {
      extraDomainNames = [ "www.amahi.dev" ];
      dnsProvider = "cloudflare";
      credentialFiles."CF_DNS_API_TOKEN_FILE" = "/var/lib/secrets/cloudflare-ddns-token";
      webroot = null;
      reloadServices = [ "nginx" ];
    };
    certs."router.amahi.dev" = {
      dnsProvider = "cloudflare";
      credentialFiles."CF_DNS_API_TOKEN_FILE" = "/var/lib/secrets/cloudflare-ddns-token";
      webroot = null;
      reloadServices = [ "nginx" ];
    };
    certs."agent.amahi.dev" = {
      dnsProvider = "cloudflare";
      credentialFiles."CF_DNS_API_TOKEN_FILE" = "/var/lib/secrets/cloudflare-ddns-token";
      webroot = null;
      reloadServices = [ "nginx" ];
    };
    certs."buildfleet.duckdns.org" = {
      domain = "buildfleet.duckdns.org";
      extraDomainNames = [ ];
      dnsProvider = "duckdns";
      credentialFiles = {
        "DUCKDNS_TOKEN_FILE" = "/var/lib/secrets/duckdns-token-value";
      };
      dnsPropagationCheck = true;
      reloadServices = [ "nginx" ];
      webroot = null;
    };
    certs."jellyfin.buildfleet.duckdns.org" = {
      domain = "jellyfin.buildfleet.duckdns.org";
      dnsProvider = "duckdns";
      credentialFiles = {
        "DUCKDNS_TOKEN_FILE" = "/var/lib/secrets/duckdns-token-value";
      };
      dnsPropagationCheck = true;
      reloadServices = [ "nginx" ];
      webroot = null;
    };
    # Cloudflare delegates _acme-challenge.hermes.amahi.dev to the existing
    # DuckDNS challenge record, so renewal needs no public HTTP endpoint.
    certs."hermes.amahi.dev" = {
      dnsProvider = "duckdns";
      credentialFiles."DUCKDNS_TOKEN_FILE" = "/var/lib/secrets/duckdns-token-value";
      reloadServices = [ "nginx" ];
      webroot = null;
    };
  };

  # Nginx reverse proxy
  services.nginx = {
    enable = true;
    recommendedProxySettings = true;
    recommendedTlsSettings = true;
    recommendedOptimisation = true;
    recommendedGzipSettings = true;

    # The separate loopback TLS listener checks the same proxy and certificate
    # even when the tailnet address is unavailable.
    virtualHosts."hermes.amahi.dev" = {
      listen = tailnetListen ++ [
        {
          addr = "127.0.0.1";
          port = 9443;
          ssl = true;
        }
      ];
      enableACME = true;
      onlySSL = true;
      extraConfig = ''
        allow 127.0.0.1;
        allow 100.64.0.0/10;
        allow fd7a:115c:a1e0::/48;
        deny all;
      '';
      locations."/" = {
        proxyPass = "http://127.0.0.1:8787";
        proxyWebsockets = true;
        extraConfig = ''
          proxy_buffering off;
          proxy_read_timeout 3600s;
          proxy_send_timeout 3600s;
          access_log off;
        '';
      };
    };

    # Legacy clients may still pin the old name to the tailnet address.
    # Only fixed filenames can be selected. A missing legacy certificate on a
    # new installation affects only clients requesting that retired hostname.
    appendHttpConfig = ''
      map $ssl_server_name $transmission_directory {
        default .;
        include /var/lib/tailscale-nginx-cert/published-*.map;
      }
    '';
    # Open only after verifying the owner-bound Nous provider on its dedicated listener.
    virtualHosts.hermes-portal = {
      serverName = "agent.amahi.dev";
      enableACME = true;
      forceSSL = true;
      extraConfig = ''
        if ($host != agent.amahi.dev) { return 421; }
        access_log off;
      '';
      locations."/" = {
        proxyPass = "http://127.0.0.1:9121";
        proxyWebsockets = true;
        recommendedProxySettings = false;
        extraConfig = ''
          if (!-f /var/lib/hermes-webapp/ready) { return 503; }
          proxy_set_header Host $host;
          proxy_set_header X-Forwarded-Host $host;
          proxy_set_header X-Forwarded-Proto https;
          proxy_set_header X-Forwarded-For $remote_addr;
          proxy_set_header X-Real-IP $remote_addr;
          proxy_buffering off;
          proxy_read_timeout 3600s;
          proxy_send_timeout 3600s;
        '';
      };
    };
    virtualHosts.hermes-mobile = {
      serverName = tailnetHost;
      listen = map (addr: addr // { port = mobilePort; }) tailnetListen;
      onlySSL = true;
      inherit (config.services.nginx.virtualHosts.${tailnetHost}) sslCertificate sslCertificateKey;
      extraConfig = ''
        if ($host != ${tailnetHost}) { return 421; }
        allow 100.64.0.0/10;
        allow fd7a:115c:a1e0::/48;
        deny all;
        access_log off;
      '';
      locations."/" = {
        proxyPass = "http://${webapp.host}:${toString webapp.port}";
        proxyWebsockets = true;
        # Keep the port for Hermes Host/Origin checks and replace client-supplied forwarding headers.
        recommendedProxySettings = false;
        extraConfig = ''
          if (-f /var/lib/hermes-webapp/ready) { return 303 https://agent.amahi.dev/; }
          proxy_set_header Host $host:$server_port;
          proxy_set_header X-Forwarded-Host $host:$server_port;
          proxy_set_header X-Forwarded-Proto $scheme;
          proxy_set_header X-Forwarded-For $remote_addr;
          proxy_set_header X-Real-IP $remote_addr;
          proxy_buffering off;
          proxy_read_timeout 3600s;
          proxy_send_timeout 3600s;
        '';
      };
    };
    virtualHosts.umami = {
      serverName = tailnetHost;
      listen = map (addr: addr // { port = umamiPort; }) tailnetListen;
      onlySSL = true;
      inherit (config.services.nginx.virtualHosts.${tailnetHost}) sslCertificate sslCertificateKey;
      extraConfig = ''
        if ($host != ${tailnetHost}) { return 421; }
        # Keep first login on loopback until the default password is replaced.
        if (!-f /var/lib/umami/ready) { return 503; }
        allow 100.64.0.0/10;
        allow fd7a:115c:a1e0::/48;
        deny all;
        access_log off;
      '';
      # The website overview includes the full analytics sidebar.
      locations."= /".return = "302 /websites/${umamiWebsite}?date=30day";
      locations."/".proxyPass = umamiBackend;
    };

    virtualHosts.${tailnetHost} = {
      default = legacyTransmissionHost != null;
      serverAliases = lib.optional (legacyTransmissionHost != null) legacyTransmissionHost;
      listen = tailnetListen;
      onlySSL = true;
      sslCertificate = "/var/lib/tailscale-nginx-cert/$transmission_directory/cert.pem";
      sslCertificateKey = "/var/lib/tailscale-nginx-cert/$transmission_directory/key.pem";
      extraConfig = ''
        allow 100.64.0.0/10;
        allow fd7a:115c:a1e0::/48;
        deny all;
      '';
      locations."/" = {
        proxyPass = "http://127.0.0.1:9091";
        proxyWebsockets = true;
      };
      # Share the tailnet certificate for inference. Administration uses SSH forwarding.
      locations."/9router/v1/" = {
        proxyPass = "http://127.0.0.1:20128/v1/";
        extraConfig = ''
          proxy_buffering off;
          proxy_read_timeout 600s;
          access_log off;
        '';
      };
    };

    virtualHosts."buildfleet.duckdns.org" = {
      enableACME = true;
      forceSSL = true;
      # Reject unrelated PocketBase requests before redirecting to Nextcloud.
      locations."^~ /pb/api/collections/".return = 404;
      locations."~ ^/vault(?:/([^\\r\\n]*))?$" = {
        extraConfig = "return 308 https://vault.amahi.dev/$1$is_args$args;";
      };
      locations."/" = {
        extraConfig = "return 308 https://cloud.amahi.dev$request_uri;";
      };
    };

    # Only the two scripts, public recorder settings and ingestion routes leave the static release.
    virtualHosts."amahi.dev" = {
      forceSSL = true;
      enableACME = true;
      root = "/srv/www/portfolio/current";
      locations."= /stats/script.js" = umamiRead "/script.js";
      locations."= /stats/recorder.js" = umamiRead "/recorder.js";
      locations."= /stats/api/websites/${umamiWebsite}/recorder" =
        umamiRead "/api/websites/${umamiWebsite}/recorder";
      locations."= /stats/api/send" = umamiCollect "/api/send" "64k";
      # Umami splits replay uploads into chunks of at most 500,000 bytes.
      locations."= /stats/api/record" = umamiCollect "/api/record" "512k";
      locations."/".tryFiles = "$uri $uri/ =404";
      # Pages and text files revalidate on every visit (cheap with ETags), so
      # a new release and its headers reach returning visitors at once.
      locations."/".extraConfig = "expires -1;";
      locations."= /index.md".extraConfig = "types { } default_type text/markdown; expires -1;";
      # `expires` sets Cache-Control without add_header, so the server-level
      # security headers below still apply inside these locations.
      locations."/_astro/".extraConfig = "expires 1y;";
      locations."/assets/".extraConfig = "expires 1d;";
      extraConfig = ''
        autoindex off;
        add_header X-Content-Type-Options nosniff always;
        add_header Referrer-Policy strict-origin-when-cross-origin always;
        add_header Content-Security-Policy "default-src 'none'; script-src 'self'; connect-src 'self'; img-src 'self'; style-src 'self'; font-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'" always;
      '';
    };

    virtualHosts."www.amahi.dev" = {
      forceSSL = true;
      useACMEHost = "amahi.dev";
      locations."/".return = "308 https://amahi.dev$request_uri";
    };

    virtualHosts."router.amahi.dev" = {
      enableACME = true;
      forceSSL = true;
      locations."/".return = "404";
      locations."/v1/" = {
        proxyPass = "http://127.0.0.1:20128/v1/";
        extraConfig = ''
          # The public API accepts bearer credentials. 9Router validates the key.
          if ($http_authorization !~* "^Bearer [^ ]+$") { return 401; }
          proxy_pass_request_headers off;
          proxy_set_header Authorization $http_authorization;
          proxy_set_header Content-Type $http_content_type;
          proxy_set_header Accept $http_accept;
          proxy_buffering off;
          proxy_read_timeout 600s;
          access_log off;
        '';
      };
    };

    virtualHosts."cloud.amahi.dev" = {
      enableACME = true;
      forceSSL = true;
      locations."^~ /pb/api/collections/".return = 404;
    };

    virtualHosts."vault.amahi.dev" = {
      enableACME = true;
      forceSSL = true;
      locations."/" = {
        proxyPass = "http://127.0.0.1:8222";
        proxyWebsockets = true;
      };
    };

    virtualHosts."jellyfin.amahi.dev" = {
      enableACME = true;
      forceSSL = true;
      locations = config.services.nginx.virtualHosts."jellyfin.buildfleet.duckdns.org".locations;
    };

    # Keep Jellyfin at the root of its own hostname so existing LAN and
    # Tailscale clients do not need a Jellyfin Base URL change.
    virtualHosts."jellyfin.buildfleet.duckdns.org" = {
      enableACME = true;
      forceSSL = true;
      locations."/" = {
        proxyPass = "http://127.0.0.1:8096";
        proxyWebsockets = true;
        extraConfig = ''
          proxy_buffering off;
          proxy_read_timeout 3600s;
          proxy_send_timeout 3600s;
          # Jellyfin may put API keys in URLs; do not record request paths.
          access_log off;
        '';
      };
    };
  };

  # Vaultwarden password manager
  services.vaultwarden = {
    enable = true;
    config = {
      DOMAIN = "https://vault.amahi.dev";
      # The administrative account already exists; keep public registration
      # closed on this Internet-facing endpoint.
      SIGNUPS_ALLOWED = false;

      ROCKET_ADDRESS = "127.0.0.1";
      ROCKET_PORT = 8222;
      ROCKET_LOG = "critical";
    };
  };

  # Vaultwarden to Bitwarden synchronization service and timer
  systemd.services.bitwarden-sync = {
    description = "Vaultwarden to Bitwarden synchronization service";
    path = with pkgs; [
      bitwarden-cli
      bun
    ];
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.bun}/bin/bun run ${./scripts/bitwarden-sync.ts}";
      EnvironmentFile = "/var/lib/secrets/bitwarden-sync.env";
      UMask = "0077";
      LimitCORE = 0;
      User = "root";
    };
  };

  systemd.timers.bitwarden-sync = {
    description = "Daily timer for Vaultwarden to Bitwarden synchronization";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 01:00:00 America/New_York";
      Persistent = true;
    };
  };
}
