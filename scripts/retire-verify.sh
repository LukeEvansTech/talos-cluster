#!/usr/bin/env bash
# After an archive PR merges, list what of the app is still live. Prints only names, never values.
# Runbook: docs/docs/operations/retiring-an-app.md, steps 4-6 and "Done when".
# Usage: retire-verify.sh <namespace> <app> [keep-regex]
#   keep-regex: objects kept on purpose (e.g. 'loupe-runner'), listed as kept rather than left.
# Objects are matched by the app's name, so leftovers of a release named otherwise (memini's
# llama-embed) are not found: check the archived manifests for such names by hand.
set -euo pipefail

# mise points KUBECONFIG at the checkout root, and the gitignored file is only in the main one.
[ "${KUBECONFIG:-}" != "$(git rev-parse --show-toplevel)/kubeconfig" ] || [ -r "$KUBECONFIG" ] || {
    echo "no kubeconfig at $KUBECONFIG; in a worktree, link the main checkout's there" >&2
    exit 2
}

ns=${1:?namespace}
app=${2:?app}
keep=${3:-}
# An invalid regex would make every filtered grep fail quietly and report leftovers as gone.
if [ -n "$keep" ]; then
    status=0
    grep -E -q -- "$keep" <<<"" 2>/dev/null || status=$?
    [ "$status" -le 1 ] || {
        echo "keep-regex is not a valid extended regex: $keep" >&2
        exit 2
    }
fi
[[ "$app" =~ ^[a-z0-9][a-z0-9-]*$ ]] || {
    echo "app must be a plain name" >&2
    exit 2
}
m="(^|[/[:space:]])${app}([-[:space:]]|$)"
# just runs module recipes from kubernetes/; the git pathspecs below are relative to the root.
cd "$(git rev-parse --show-toplevel)"
left=0
report() { # <label> <lines>
    if [ -n "$2" ]; then
        echo "LEFT  $1:"
        awk '{ print "        " $0 }' <<<"$2"
        left=1
    else
        echo "gone  $1"
    fi
}

# Each inventory is captured on its own line so a failed query reports BLIND, never "gone".
inventory() { # <label> <filter regex> <command...>
    local label=$1 re=$2 out
    shift 2
    if ! out=$("$@"); then
        echo "BLIND $label: the query failed"
        left=1
        return
    fi
    out=$(grep -E "$re" <<<"$out" || true)
    if [ -n "$keep" ] && [ -n "$out" ]; then
        grep -E -- "$keep" <<<"$out" | awk -v l="$label" '{ print "kept  " l ": " $0 }' || true
        out=$(grep -v -E -- "$keep" <<<"$out" || true)
    fi
    report "$label" "$out"
}

inventory "Flux Kustomizations" "$m" flux get kustomizations -A --no-header
inventory "Flux HelmReleases" "$m" flux get helmreleases -A --no-header
# "/([^/]*-)?" also catches StatefulSet claims, named <template>-<app>-<ordinal>.
inventory "objects in $ns" "/([^/]*-)?${app}(-|$)" kubectl -n "$ns" get \
    deploy,statefulset,cronjob,pvc,replicationsource,replicationdestination,httproute,externalsecret -o name
inventory "LiteLLM virtual key and PushSecret" "/${app}$" kubectl -n ai get litellmvirtualkeys,pushsecrets -o name

# The key list is queried inside the litellm pod, which holds the master key, with a live alias as
# the control so an empty answer from a broken query cannot pass.
control=$(kubectl -n ai get litellmvirtualkeys -o jsonpath='{.items[0].spec.keyAlias}')
counts=$(kubectl -n ai exec deploy/litellm -c litellm -- python3 -c '
import json, os, sys, urllib.request
def n(alias):
    req = urllib.request.Request(
        "http://localhost:4000/key/list?return_full_object=true&size=100&key_alias=" + alias,
        headers={"Authorization": "Bearer " + os.environ["LITELLM_MASTER_KEY"]})
    d = json.load(urllib.request.urlopen(req, timeout=30))
    return d.get("total_count", len(d.get("keys", [])))
print(n(sys.argv[1]), n(sys.argv[2]))
' "$app" "$control")
read -r app_keys control_keys <<<"$counts"
if [ "$control_keys" -lt 1 ]; then
    echo "BLIND LiteLLM key list: control alias '$control' not found, so the query proves nothing"
    left=1
elif [ "$app_keys" -gt 0 ]; then
    echo "LEFT  LiteLLM key alias '$app' ($app_keys)"
    left=1
else
    echo "gone  LiteLLM key alias (control '$control' found)"
fi

field="LITELLM_$(tr 'a-z-' 'A-Z_' <<<"$app")_API_KEY"
# git grep exits 1 on no match and above 1 on error; only the error is a failed query.
# shellcheck disable=SC2329 # invoked through inventory
readers() {
    git grep -n -e "$field" origin/main -- kubernetes || [ $? -eq 1 ]
}
git fetch -q origin main
inventory "readers of 1Password field $field on origin/main" "." readers
echo "check 1Password by hand: delete field $field from the litellm item once it has no readers"

# The script needs PyYAML, which the repo venv lacks; same call as the check-archived-app-refs hook.
env -u VIRTUAL_ENV uv run -q --no-project --with pyyaml python3 .github/scripts/check_archived_app_refs.py || left=1
exit "$left"
