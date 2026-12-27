# nixpkgs is pinned so local development and CI use identical tool versions
# (a floating channel can silently change them between runs).
# Current pin: a build of the nixpkgs-unstable channel (version 26.05pre998534,
# commit d233902), chosen because it is the revision the project template was
# developed and tested against, not for any specific package version.
# To bump: pick a channel revision, compute its hash with
#   nix-prefetch-url --unpack https://github.com/NixOS/nixpkgs/archive/<rev>.tar.gz
# update the url and sha256 below, then run `just validate`.
{ pkgs ? import
    (fetchTarball {
      url = "https://github.com/NixOS/nixpkgs/archive/d233902339c02a9c334e7e593de68855ad26c4cb.tar.gz";
      sha256 = "1485vqhb8cwym1m75v61i10j427vazszaklkwj2wmm80k8sijjyz";
    })
    {
      # Allow evaluating Linux-targeted Home Assistant derivations on macOS dev machines.
      config = { allowUnsupportedSystem = true; };
    }
}:

let
  # Disable upstream package test suites that require a Linux D-Bus/udev daemon
  # when building on macOS.
  darwinCoreOverrides = _final: prev:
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

  darwinHaBase = (pkgs.home-assistant.override {
    packageOverrides = darwinCoreOverrides;
  }).overridePythonAttrs (_: { doCheck = false; });

  # On Linux (including CI), use upstream pkgs.home-assistant unmodified so all
  # derivations hit cache.nixos.org directly.
  ha =
    if pkgs.stdenv.isDarwin then
      (pkgs.home-assistant.override {
        packageOverrides = final: prev:
          (darwinCoreOverrides final prev)
          // {
            homeassistant = final.toPythonModule darwinHaBase;
          };
      }).overridePythonAttrs (_: { doCheck = false; })
    else
      pkgs.home-assistant;

  pythonEnv = ha.python.withPackages (ps: with ps; [
    homeassistant
    pytest-homeassistant-custom-component
    pytest
    pytest-asyncio
    pytest-cov
    mypy
    watchdog
    sqlalchemy
    fnv-hash-fast
  ]);
in
pkgs.mkShell {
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
}
