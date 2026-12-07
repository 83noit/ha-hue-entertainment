{
  description = "Hue Entertainment Bridge for Home Assistant";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";
    flake-utils.url = "github:numtide/flake-utils";
  };

  outputs = { self, nixpkgs, flake-utils }:
    flake-utils.lib.eachDefaultSystem (system:
      let
        pkgs = nixpkgs.legacyPackages.${system};
        # One environment, so that the shell sets no PYTHONPATH: packages
        # listed on their own would put theirs ahead of a virtualenv's.
        python = pkgs.python314.withPackages (ps: [
          ps.cffi
          ps.pytest
          ps.pytest-asyncio
          ps.aiohttp
          ps.zeroconf
          ps.mypy
        ]);
      in
      {
        devShells.default = pkgs.mkShell {
          packages = [
            python
            pkgs.openssl
            pkgs.ruff
            pkgs.pre-commit
            pkgs.uv
          ];

          shellHook = ''
            # pre-commit's own Python packages end up on PYTHONPATH and would
            # shadow those of this project's virtualenv; nothing here needs it.
            unset PYTHONPATH
            export LD_LIBRARY_PATH="${pkgs.openssl.out}/lib:$LD_LIBRARY_PATH"
            export DYLD_LIBRARY_PATH="${pkgs.openssl.out}/lib:$DYLD_LIBRARY_PATH"
            echo "Hue Entertainment dev shell"
            echo "  Python: $(python3 --version)"
            echo "  OpenSSL: $(openssl version)"
            echo "  libssl: ${pkgs.openssl.out}/lib"
          '';
        };
      }
    );
}
