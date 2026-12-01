let
  pkgs = import <nixpkgs> { };
in
pkgs.testers.runNixOSTest {
  name = "kitty-gate1-criu";
  qemu.forceAccel = true;
  enableOCR = true;
  skipLint = true;
  skipTypeCheck = true;
  nodes.machine = { pkgs, ... }:
    let
      icewmStartup = pkgs.writeScript "icewm-startup" ''
        #!${pkgs.bash}/bin/bash
        exec ${pkgs.kitty}/bin/kitty \
          -o allow_remote_control=socket-only \
          --listen-on unix:/home/alice/kitty1.sock
      '';
    in
    {
      system.stateVersion = "26.11";
      networking.hostName = "kitty-guest";
      virtualisation.memorySize = 3072;
      virtualisation.cores = 2;
      virtualisation.diskSize = 4096;
      virtualisation.restrictNetwork = true;
      virtualisation.writableStore = false;
      boot.loader.grub.enable = false;
      users.users.alice = {
        isNormalUser = true;
        initialPassword = "alice";
        description = "Gate Alice";
      };
      services.xserver.enable = true;
      services.xserver.displayManager.lightdm.enable = true;
      services.xserver.windowManager.icewm.enable = true;
      services.displayManager.defaultSession = "none+icewm";
      fonts.packages = [ pkgs.dejavu_fonts ];
      environment.sessionVariables.LIBGL_ALWAYS_SOFTWARE = "1";
      # Root-owned startup file, executed by alice's ordinary IceWM session.
      # The shell inside Kitty is stock; there is no shell wrapper or multiplexer.
      # install(1) is used because environment.etc symlinks remain non-executable.
      system.activationScripts.icewmStartup = ''
        install -d -m 0755 /etc/icewm
        install -m 0755 ${icewmStartup} /etc/icewm/startup
      '';
      environment.systemPackages = with pkgs; [
        kitty criu vim xdotool xauth procps util-linux
      ];
    };
  testScript = builtins.readFile ./gate1-kitty-criu.py;
}
