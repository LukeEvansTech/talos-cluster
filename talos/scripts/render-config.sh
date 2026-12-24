#!/usr/bin/env bash
# Renders one node's machine config to stdout and refuses any render that would lock the cluster out
# of its data. The output holds every cluster credential.
#
# Usage: render-config.sh <node> < secrets-bundle.yaml
# Env:   TALOS_LUKS_FALLBACK, the LUKS slot-1 passphrase
#        TALOS_RESEAL_TPM=1, allow a render without the TPM slot, only to re-seal it (KB-207)
set -Eeuo pipefail

node=${1:?usage: render-config.sh <node>}
cd "$(dirname "$0")/.."
fail() {
    echo "render-config: $node: $*" >&2
    exit 1
}

[ -f "nodes/controlplane/$node.yaml" ] || fail "no nodes/controlplane/$node.yaml"
[ "${#TALOS_LUKS_FALLBACK}" -ge 32 ] || fail "TALOS_LUKS_FALLBACK is empty or too short"
bundle=$(cat)
[ -n "$bundle" ] || fail "the secrets bundle is empty"
# talosctl checks the bundle itself, so a null or malformed key fails here and not on the node.
talosctl gen config check https://check:6443 --with-secrets /dev/stdin --output-types talosconfig --output - \
    <<<"$bundle" >/dev/null 2>&1 || fail "talosctl rejected the secrets bundle"
export TALOS_LUKS_FALLBACK
secretbox=$(yq -r '.secrets.secretboxencryptionsecret // ""' <<<"$bundle")

version() { yq -r -e ".$1" talenv.yaml; }
defines=(
    -D "node=$node"
    -D "installer_image=$(version installerImage)"
    -D "talos_version=$(version talosVersion)"
    -D "kubernetes_version=$(version kubernetesVersion)"
)
# Only the first stderr line is kept: the rest of a minijinja error quotes nearby secret values.
template() {
    local err
    err=$(mktemp)
    if ! minijinja-cli --strict --env --autoescape none --trim-blocks --lstrip-blocks --format yaml \
        "${defines[@]}" "$1" - <<<"$bundle" 2>"$err"; then
        head -n 1 "$err" >&2
        rm -f "$err"
        return 1
    fi
    rm -f "$err"
}

# Assigned one at a time so that a failed layer stops the script instead of vanishing from the merge.
cluster=$(template cluster.yaml.j2) || fail "cluster.yaml.j2 did not render"
role=$(template controlplane.yaml.j2) || fail "controlplane.yaml.j2 did not render"
config=$(talosctl machineconfig patch <(printf '%s\n' "$cluster") \
    -p @<(printf '%s\n' "$role") -p @"nodes/controlplane/$node.yaml") || fail "the layers did not merge"

# A secretbox key not named key2 stops every apiserver decrypting Secrets.
[ "$(secretbox=$secretbox yq '[select(.kind == "KubeEtcdEncryptionConfig")
    | select((.config.resources | length) == 1)
    | .config.resources[0].providers[0].secretbox.keys
    | select(length == 1 and .[0].name == "key2" and (.[0].secret | length) >= 32 and .[0].secret == strenv(secretbox))] | length' <<<"$config" | grep -c '^1$')" = 1 ] ||
    fail "etcd encryption is not a single secretbox key named key2 that matches the bundle"
# Talos deletes a LUKS slot the config omits.
want=2
[ "${TALOS_RESEAL_TPM:-}" != 1 ] || want=1
for volume in STATE EPHEMERAL; do
    slots=$(volume=$volume yq -r 'select(.kind == "VolumeConfig" and .name == strenv(volume)) | .encryption.keys
        | map(select((.slot == 0 and has("tpm")) or (.slot == 1 and .static.passphrase == strenv(TALOS_LUKS_FALLBACK)))) | length' <<<"$config")
    fallback=$(volume=$volume yq -r 'select(.kind == "VolumeConfig" and .name == strenv(volume)) | .encryption.keys
        | map(select(.slot == 1 and .static.passphrase == strenv(TALOS_LUKS_FALLBACK))) | length' <<<"$config")
    [ "$fallback" = 1 ] && [ "$slots" -ge "$want" ] || fail "$volume does not carry both LUKS slots"
done
talosctl validate --mode metal --config /dev/stdin <<<"$config" >/dev/null || fail "talosctl validate rejected the config"

printf '%s\n' "$config"
