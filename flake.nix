{
  description = "Vendor-agnostic Home Assistant custom integration that tags FTP camera uploads with smart detection events and pairs thumbnails.";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    # Consumed by shell.nix via flake.lock for backwards-compatible `nix-shell` support
    # and tracked here so Dependabot keeps its locked revision up to date.
    flake-compat = {
      url = "github:edolstra/flake-compat";
      flake = false;
    };
  };

  outputs =
    { nixpkgs, ... }:
    let
      supportedSystems = [
        "x86_64-linux"
        "aarch64-linux"
        "aarch64-darwin"
        "x86_64-darwin"
      ];
      forAllSystems = nixpkgs.lib.genAttrs supportedSystems;
    in
    {
      devShells = forAllSystems (
        system:
        let
          pkgs = import nixpkgs {
            inherit system;
            # Allow evaluating Linux-targeted Home Assistant derivations on macOS dev machines.
            config = {
              allowUnsupportedSystem = true;
            };
          };

          # Disable upstream package test suites that require a Linux D-Bus/udev daemon
          # when building on macOS.
          darwinCoreOverrides =
            _final: prev:
            let
              noCheck = pkg: pkg.overridePythonAttrs (_: { doCheck = false; });
            in
            {
              uart-devices = noCheck prev.uart-devices;
              dbus-fast = noCheck prev.dbus-fast;
              bluetooth-adapters = noCheck prev.bluetooth-adapters;
              bluetooth-auto-recovery = noCheck prev.bluetooth-auto-recovery;
              habluetooth = noCheck prev.habluetooth;
              isal = noCheck prev.isal;
              aiohttp-fast-zlib = noCheck prev.aiohttp-fast-zlib;
              snitun = noCheck prev.snitun;
              hass-nabucasa = noCheck prev.hass-nabucasa;
              astral = noCheck prev.astral;
              home-assistant-intents = noCheck prev.home-assistant-intents;
              home-assistant-bluetooth = noCheck prev.home-assistant-bluetooth;
              pytest-homeassistant-custom-component =
                prev.pytest-homeassistant-custom-component.overridePythonAttrs (_: {
                  doCheck = false;
                  pythonImportsCheck = [ ];
                });
            };

          darwinHaBase =
            (pkgs.home-assistant.override {
              packageOverrides = darwinCoreOverrides;
            }).overridePythonAttrs
              (_: {
                doCheck = false;
              });

          # On Linux (including CI), use upstream pkgs.home-assistant unmodified so all
          # derivations hit cache.nixos.org directly.
          ha =
            if pkgs.stdenv.hostPlatform.isDarwin then
              (pkgs.home-assistant.override {
                packageOverrides =
                  final: prev:
                  (darwinCoreOverrides final prev)
                  // {
                    homeassistant = final.toPythonModule darwinHaBase;
                  };
              }).overridePythonAttrs
                (_: {
                  doCheck = false;
                })
            else
              pkgs.home-assistant;

          # nixpkgs migrated home-assistant from `passthru.python` (`python.override`)
          # to `passthru.python3Packages` (`pythonPackages.overrideScope`); support both.
          haPythonPackages = ha.python.pkgs or ha.python3Packages;

          pythonEnv = haPythonPackages.python.buildEnv.override {
            extraLibs = with haPythonPackages; [
              homeassistant
              pytest-homeassistant-custom-component
              pytest
              pytest-asyncio
              pytest-cov
              mypy
              watchdog
              sqlalchemy
              fnv-hash-fast
            ];
          };
        in
        {
          default = pkgs.mkShell {
            buildInputs = with pkgs; [
              git
              gh
              just
              jq
              ruff
              pythonEnv
            ];

            shellHook = ''
              echo "❄️ Welcome to the hass-ftp-media-tagger shell!"
            '';
          };
        }
      );
    };
}
