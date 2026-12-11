# NixOS module for the gpu-broker daemon.
#
#   services.gpu-broker = {
#     enable = true;
#     user = "alice";
#     path = [ config.hardware.nvidia.package.bin ];
#     settings = { hosts = [ ... ]; devices = [ ... ]; };
#   };
#
# The daemon listens on 127.0.0.1:7878 by default; put it on the tailnet
# with a Tailscale Service (or any proxy) and list that name in
# settings.server.allowed_hosts. See config.example.toml for the settings.
self:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.gpu-broker;
  toml = pkgs.formats.toml { };
  configFile = toml.generate "gpu-broker.toml" cfg.settings;
in
{
  options.services.gpu-broker = {
    enable = lib.mkEnableOption "the gpu-broker daemon";
    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.gpu-broker;
      description = "The gpu-broker package.";
    };
    user = lib.mkOption {
      type = lib.types.str;
      description = ''
        User the daemon runs as. Remote hosts are probed with this user's
        SSH keys and config, so its keys must reach them without an agent.
        If any device sets idle_service, this user must be allowed to start
        and stop those systemd units without sudo (e.g. via polkit).
      '';
    };
    settings = lib.mkOption {
      type = toml.type;
      default = { };
      description = "Contents of the TOML config file; see config.example.toml.";
    };
    path = lib.mkOption {
      type = lib.types.listOf lib.types.package;
      default = [ ];
      description = ''
        Extra packages on the daemon's PATH. It needs nvidia-smi, usually
        config.hardware.nvidia.package.bin, and optionally docker to name
        containers.
      '';
    };
  };

  config = lib.mkIf cfg.enable {
    services.gpu-broker.settings.server = {
      bind = lib.mkDefault "127.0.0.1";
      port = lib.mkDefault 7878;
      state_dir = lib.mkDefault "/var/lib/gpu-broker";
    };
    # The CLI and the stdio MCP server, `gpu-broker mcp`.
    environment.systemPackages = [ cfg.package ];
    systemd.services.gpu-broker = {
      description = "GPU broker (dashboard, leases, MCP)";
      wantedBy = [ "multi-user.target" ];
      wants = [ "network-online.target" ];
      after = [ "network-online.target" ];
      # The probe script runs `sh -s` here and over ssh.
      path =
        cfg.path
        ++ (with pkgs; [
          bash
          coreutils
          gawk
          gnugrep
          openssh
          procps
        ]);
      environment = {
        HOME = config.users.users.${cfg.user}.home;
        PYTHONUNBUFFERED = "1";
      };
      restartTriggers = [ configFile ];
      serviceConfig = {
        User = cfg.user;
        ExecStart = "${lib.getExe cfg.package} --config ${configFile} serve";
        StateDirectory = "gpu-broker";
        StateDirectoryMode = "0750";
        Restart = "always";
        RestartSec = 5;
        NoNewPrivileges = true;
        PrivateTmp = true;
        # Not ProtectHome: ssh needs the user's keys and known_hosts, and
        # not PrivateDevices: nvidia-smi needs /dev/nvidia*.
        ProtectSystem = "full";
      };
    };
  };
}
