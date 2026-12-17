{
  description = "Default tool environment for the t3code workspace";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs =
    { nixpkgs, ... }:
    let
      # Tool sets added to the core set. Delete a name to drop its tools from the workspace.
      enabled = [
        "cloud"
        "kubernetes"
        "go"
        "rust"
      ];

      unfree = [
        "claude-code"
        "terraform"
      ];

      envFor =
        system:
        let
          pkgs = import nixpkgs {
            inherit system;
            config.allowUnfreePredicate = pkg: builtins.elem (nixpkgs.lib.getName pkg) unfree;
          };

          core = with pkgs; [
            # Nix updates itself with the rest of the environment.
            nix
            cacert

            bashInteractive
            zsh
            starship
            direnv
            nix-direnv

            git
            gh
            openssh
            curl
            wget
            jq
            yq-go
            ripgrep
            fd
            fzf
            sops
            age

            python3
            uv
            nodejs
            pnpm

            codex
            claude-code
          ];

          sets = with pkgs; {
            cloud = [
              azure-cli
              powershell
              terraform
              opentofu
              terragrunt
            ];
            kubernetes = [
              kubectl
              kubernetes-helm
              kustomize
              fluxcd
              talosctl
            ];
            go = [ go ];
            # gcc is the linker rustc calls.
            rust = [
              cargo
              rustc
              clippy
              rustfmt
              rust-analyzer
              gcc
            ];
          };
        in
        pkgs.buildEnv {
          name = "t3code-workspace";
          # getAttr, because Flux substitution would blank a braced interpolation in this file.
          paths = core ++ builtins.concatMap (name: builtins.getAttr name sets) enabled;
        };
    in
    {
      packages = nixpkgs.lib.genAttrs [ "x86_64-linux" "aarch64-linux" ] (system: {
        default = envFor system;
      });
    };
}
