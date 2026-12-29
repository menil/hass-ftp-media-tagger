# Backwards-compatible nix-shell entrypoint backed by flake.nix + flake.lock via
# flake-compat, keeping local `nix-shell --run "just validate"`, pre-commit hooks,
# and CI workflows completely synchronized with `nix develop`.
#
# Exclude `.git` (and transient caches) from `src` so flake-compat does not call
# `builtins.fetchGit` on shallow CI checkouts (`actions/checkout` fetch-depth: 1).
(import
  (
    let
      lock = builtins.fromJSON (builtins.readFile ./flake.lock);
      nodeName = lock.nodes.root.inputs.flake-compat;
      locked = lock.nodes.${nodeName}.locked;
    in
    fetchTarball {
      url =
        locked.url
          or "https://github.com/${locked.owner}/${locked.repo}/archive/${locked.rev}.tar.gz";
      sha256 = locked.narHash;
    }
  )
  {
    src = builtins.path {
      path = ./.;
      name = "hass-ftp-media-tagger-source";
      filter =
        path: _type:
        !(builtins.elem (baseNameOf path) [
          ".git"
          ".beads"
          ".direnv"
          ".mypy_cache"
          ".pytest_cache"
          ".ruff_cache"
          "__pycache__"
        ]);
    };
  }
).shellNix
