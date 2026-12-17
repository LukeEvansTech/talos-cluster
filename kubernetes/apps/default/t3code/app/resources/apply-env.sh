#!/usr/bin/env bash
# Builds the flake beside this script into the workspace profile. Runs before the server starts,
# and by hand (`workspace-apply`) to pick up a flake change without restarting the pod.
set -euo pipefail

src=$(dirname "$(readlink -f "$0")")
profile=/nix/var/nix/profiles/workspace
stamp=/nix/.workspace-rev

# The seeded Nix builds the first environment; after that the environment carries its own.
nix_bin=$profile/bin
[[ -x $nix_bin/nix ]] || nix_bin=/nix/var/nix/profiles/default/bin

want=$(cat "$src/flake.nix" "$src/flake.lock" | sha256sum | cut -d' ' -f1)
if [[ ! -e $profile || "$(cat "$stamp" 2>/dev/null || true)" != "$want" ]]; then
    work=$(mktemp -d)
    cp -L "$src/flake.nix" "$src/flake.lock" "$work/"
    "$nix_bin/nix" build "path:$work" --no-link --no-update-lock-file --profile "$profile"
    rm -rf "$work"
    echo "$want" >"$stamp"
    # Older generations stay for processes still running from them, and for a rollback.
    "$profile/bin/nix-env" --profile "$profile" --delete-generations +3
    echo "workspace environment updated: $(readlink -f "$profile")"
else
    echo "workspace environment is current"
fi

# Without a ~/.zshrc, zsh opens its first-run questionnaire in every new terminal.
[[ -e $HOME/.zshrc ]] || : >"$HOME/.zshrc"
if [[ ! -e $HOME/.config/direnv/direnvrc ]]; then
    mkdir -p "$HOME/.config/direnv"
    echo "source $profile/share/nix-direnv/direnvrc" >"$HOME/.config/direnv/direnvrc"
fi
