{
  description = "GPU lease broker with a dashboard and an MCP server";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-26.05";

  outputs =
    { self, nixpkgs }:
    let
      # aarch64 so the CLI can go on the DGX Sparks too.
      systems = [
        "x86_64-linux"
        "aarch64-linux"
      ];
      forAllSystems = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      packages = forAllSystems (pkgs: rec {
        gpu-broker = pkgs.callPackage ./nix/package.nix { };
        default = gpu-broker;
      });
      checks = forAllSystems (pkgs: {
        # The package build runs the test suite.
        gpu-broker = self.packages.${pkgs.stdenv.hostPlatform.system}.gpu-broker;
      });
      nixosModules.default = import ./nix/module.nix self;
      formatter = forAllSystems (pkgs: pkgs.nixfmt);
    };
}
