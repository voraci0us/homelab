# Edit this configuration file to define what should be installed on
# your system.  Help is available in the configuration.nix(5) man page
# and in the NixOS manual (accessible by running ‘nixos-help’).

{ config, pkgs, lib, ... }:

{
  imports =
    [ # Include the results of the hardware scan.
      /etc/nixos/hardware-configuration.nix
      (fetchTarball "https://github.com/nix-community/nixos-vscode-server/tarball/master")
      "${fetchTarball {
        # Pinned: the last sops-nix revision whose go.mod needs Go 1.25 (nixos-25.11 ships 1.25.x).
        # The next commit (16954c1) bumps to Go 1.26 and breaks sops-install-secrets on this channel.
        url = "https://github.com/Mic92/sops-nix/archive/13616fff713a9f94055c66f15687ebdc17a335df.tar.gz";
        sha256 = "1b6qa0qgyfnz76llc7xpnxhxyvnn7v9hgm1kb1bjq9bldwyqqsz0";
      }}/modules/sops"
    ];

  # Bootloader.
  boot.loader.systemd-boot.enable = true;
  boot.loader.efi.canTouchEfiVariables = true;
  boot.supportedFilesystems = [ "zfs" ];

  networking.hostName = "linus"; # Define your hostname.
  # networking.wireless.enable = true;  # Enables wireless support via wpa_supplicant.

  # Configure network proxy if necessary
  # networking.proxy.default = "http://user:password@proxy:port/";
  # networking.proxy.noProxy = "127.0.0.1,localhost,internal.domain";

  # Enable networking
  networking.networkmanager.enable = true;
  networking.hostId = "deadbeef";

  # Set your time zone.
  time.timeZone = "America/Los_Angeles";

  # Select internationalisation properties.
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

  # Configure keymap in X11
  services.xserver.xkb = {
    layout = "us";
    variant = "";
  };

  # Define a user account. Don't forget to set a password with ‘passwd’.
  users.users.voraci0us = {
    isNormalUser = true;
    description = "voraci0us";
    extraGroups = [ "networkmanager" "wheel" ];
    openssh.authorizedKeys.keys = [
      "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIFaT+GTdbZakPGhVyPuB8V9dfvpZbzqjfXyAm11ctfJA voraci0us"
    ];
    packages = with pkgs; [];
  };

  # List packages installed in system profile. To search, run:
  # $ nix search wget
  environment.systemPackages = with pkgs; [
     vim # Do not forget to add an editor to edit configuration.nix! The Nano editor is also installed by default.
  #  wget
     fluxcd
     git
     kubernetes-helm
     gnupg
     sqlite
     tmux
  ];

  # Some programs need SUID wrappers, can be configured further or are
  # started in user sessions.
  # programs.mtr.enable = true;
  # programs.gnupg.agent = {
  #   enable = true;
  #   enableSSHSupport = true;
  # };

  # List services that you want to enable:

  # Enable the OpenSSH daemon.
  services.openssh = {
    enable = true;
    settings = {
      PasswordAuthentication = true;
    };
  };

  boot.kernel.sysctl = {
    "net.core.rmem_max" = 7340032;
    "net.core.wmem_max" = 7340032;
  };

  services.tailscale = {
    enable = true;
  };

  # Shape traffic entering the Tailscale tunnel (the Jellyfin stream to the lucy edge) so
  # bursts cannot fill the home uplink's queue. Without this, tunnel RTT to lucy spiked
  # to 1-2.5 s during a stream (p90 ~1.2 s); with it, p50 ~20-40 ms. 8 Mbit/s (with a 4 Mbit/s remote stream cap) sits just
  # under the point where the uplink (~23 Mbit/s up) starts adding latency; rtt matches the
  # ~15 ms path to lucy. See lucy/TROUBLESHOOTING.md.
  boot.kernelModules = [ "sch_cake" ];
  systemd.services.tailscale0-cake = {
    description = "cake shaper on tailscale0";
    after = [ "tailscaled.service" ];
    partOf = [ "tailscaled.service" ];
    wantedBy = [ "multi-user.target" "tailscaled.service" ];
    path = [ pkgs.iproute2 ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      for i in $(seq 1 30); do
        ip link show tailscale0 >/dev/null 2>&1 && break
        sleep 1
      done
      tc qdisc replace dev tailscale0 root cake bandwidth 8Mbit rtt 25ms besteffort
    '';
  };

  services.k3s = {
    enable = true;
    role = "server";
  };

  # Open ports in the firewall.
  # networking.firewall.allowedTCPPorts = [ ... ];
  # networking.firewall.allowedUDPPorts = [ ... ];
  # Or disable the firewall altogether.
  networking.firewall.enable = false;

  # This value determines the NixOS release from which the default
  # settings for stateful data, like file locations and database versions
  # on your system were taken. It‘s perfectly fine and recommended to leave
  # this value at the release version of the first install of this system.
  # Before changing this value read the documentation for this option
  # (e.g. man configuration.nix or on https://nixos.org/nixos/options.html).
  system.stateVersion = "25.11"; # Did you read the comment?

  security.sudo.wheelNeedsPassword = false;

  systemd.services.zfs-load-keys = {
    description = "Load ZFS encryption keys and mount datasets";
    wantedBy = [ "multi-user.target" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    script = ''
      load_key() {
        local ds=$1 keyfile=$2
        if [ "$(${pkgs.zfs}/bin/zfs get -H -o value keystatus "$ds")" != "available" ]; then
          ${pkgs.zfs}/bin/zfs load-key -L "file://$keyfile" "$ds"
        fi
      }

      ${pkgs.zfs}/bin/zpool import -a

      load_key tank/media  /root/keys/zfs-tank.key
      load_key fast/vm     /root/keys/zfs-fast.key
      load_key fast/k8s    /root/keys/zfs-fast.key
      load_key fast/data   /root/keys/zfs-fast.key

      ${pkgs.zfs}/bin/zfs mount -a || true
    '';
  };

  sops.gnupg.home = "/root/.gnupg";
  sops.gnupg.sshKeyPaths = [];
  sops.defaultSopsFile = ./secrets.yaml;
  sops.secrets.ssh_private_key = {
    owner = "voraci0us";
    mode = "0600";
    path = "/home/voraci0us/.ssh/id_ed25519";
  };

  programs.ssh.knownHosts = {
    github = {
      hostNames = [ "github.com" ];
      publicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl";
    };
  };

  systemd.services.clone-homelab-repo = {
    description = "Clone homelab repo if not present";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" "sops-nix.service" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.git pkgs.openssh ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      User = "voraci0us";
    };
    script = ''
      if [ ! -d /home/voraci0us/homelab ]; then
        git clone git@github.com:voraci0us/homelab.git /home/voraci0us/homelab
      fi
    '';
  };

  system.activationScripts.nixos-symlinks = {
    deps = [ "setupSecrets" ];
    text = ''
      repo=/home/voraci0us/homelab/nixos
      if [ -d "$repo" ]; then
        for f in configuration.nix secrets.yaml; do
          target=/etc/nixos/$f
          if [ -f "$repo/$f" ]; then
            if [ -e "$target" ] && [ ! -L "$target" ]; then
              rm "$target"
            fi
            ln -sf "$repo/$f" "$target"
          fi
        done
      fi
    '';
  };

  services.litestream = {
    enable = true;
    settings = {
      dbs = [
        {
          path = "/var/lib/rancher/k3s/server/db/state.db";
          replicas = [
            {
              path = "/tank/k3s-sqlite";
            }
          ];
        }
      ];
    };
  };

  # k3s db is root-owned; litestream must run as root to read it
  systemd.services.litestream = {
    after = [ "k3s.service" ];
    requires = [ "k3s.service" ];
    serviceConfig = {
      User = lib.mkForce "root";
      Group = lib.mkForce "root";
      DynamicUser = lib.mkForce false;
    };
  };

  services.vscode-server.enable = true;
  systemd.user.services.auto-fix-vscode-server.wantedBy = [ "default.target" ];
}