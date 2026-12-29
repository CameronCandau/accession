{
  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs =
    { nixpkgs, ... }:
    let
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = nixpkgs.lib.genAttrs systems;
      mkDevShell =
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
          dev = pkgs.writeShellApplication {
            name = "accession-dev";
            runtimeInputs = with pkgs; [
              coreutils
              mkcert
              openssl
              python313
              uv
            ];
            text = builtins.readFile ./scripts/dev.sh;
          };
        in
        pkgs.mkShellNoCC {
          LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath [ pkgs.stdenv.cc.cc.lib ];
          UV_PYTHON = "${pkgs.python313}/bin/python";
          UV_PYTHON_DOWNLOADS = "never";
          packages = with pkgs; [
            dev
            curl
            ffmpeg
            jq
            mkcert
            nssTools
            podman
            python313
            ruff
            skopeo
            sqlite
            uv
          ];
        };
    in
    {
      formatter = forAllSystems (system: nixpkgs.legacyPackages.${system}.nixfmt-tree);
      devShells = forAllSystems (system: {
        default = mkDevShell system;
      });
      checks = forAllSystems (system: {
        dev-shell = mkDevShell system;
      });
    };
}
