set default-list
set default-script
set lazy
set positional-arguments := true
set quiet := true
set script-interpreter := ['bash', '-euo', 'pipefail']
set shell := ['bash', '-euo', 'pipefail', '-c']

[doc('Render the machine config of a node to stdout (it holds every cluster credential)')]
render-config node:
    # Assigned separately so that a failed read stops the recipe.
    TALSECRET=$(op document get talsecret --vault Talos)
    TALOS_LUKS_FALLBACK=$(op read "op://Talos/talos-luks-fallback/password")
    export TALOS_LUKS_FALLBACK
    "{{ source_directory() }}/scripts/render-config.sh" "$(just talos node "{{ node }}" name)" <<<"${TALSECRET}"

[doc('Check that every node renders and validates, using a throwaway secrets bundle')]
validate:
    TALSECRET=$(talosctl gen secrets --output-file -)
    TALOS_LUKS_FALLBACK=$(openssl rand -hex 32)
    export TALOS_LUKS_FALLBACK
    for file in "{{ source_directory() }}"/nodes/controlplane/*.yaml; do
        node=$(basename "${file}" .yaml)
        "{{ source_directory() }}/scripts/render-config.sh" "${node}" <<<"${TALSECRET}" > /dev/null
        just log info "Config is valid" "stage" "{{ recipe_name() }}" "node" "${node}"
    done

[doc('Generate secret if missing (stored as the talsecret document in 1Password)')]
gen-secret:
    if op document get talsecret --vault Talos > /dev/null 2>&1; then
        just log info "Talos secret already exists in 1Password" "stage" "{{ recipe_name() }}"
    else
        just log info "Generating Talos secret..." "stage" "{{ recipe_name() }}"
        TALSECRET=$(mktemp)
        trap 'rm -f "${TALSECRET}"' EXIT
        talosctl gen secrets --force --output-file "${TALSECRET}"
        op document create "${TALSECRET}" --vault Talos --title talsecret --file-name talsecret.yaml > /dev/null
    fi

[doc('Write the talosconfig client file from the secrets bundle in 1Password')]
gen-talosconfig:
    TALSECRET=$(op document get talsecret --vault Talos)
    [[ -n "${TALSECRET}" ]]
    IPS=()
    for file in "{{ source_directory() }}"/nodes/controlplane/*.yaml; do
        IPS+=("$(just talos node "$(basename "${file}" .yaml)" ip)")
    done
    umask 077
    mkdir -p "$(dirname "${TALOSCONFIG}")"
    talosctl gen config kubernetes "https://${IPS[0]}:6443" --with-secrets /dev/stdin --output-types talosconfig --output "${TALOSCONFIG}" --force <<<"${TALSECRET}"
    chmod 600 "${TALOSCONFIG}"
    talosctl config endpoint "${IPS[@]}"
    talosctl config node "${IPS[@]}"

[doc('Apply the rendered Talos config to a node; try --dry-run first')]
apply-node node *args:
    just log info "Applying Talos config to node..." "stage" "{{ recipe_name() }}" "node" "{{ node }}"
    IP=$(just talos node "{{ node }}" ip)
    CONFIG=$(just talos render-config "{{ node }}")
    talosctl --nodes "${IP}" apply-config --file /dev/stdin "${@:2}" <<<"${CONFIG}"

[confirm('Upgrade Talos on node? [y|N]')]
[doc('Upgrade Talos on a specific node')]
upgrade-node node:
    just log info "Upgrading Talos on node..." "stage" "{{ recipe_name() }}" "node" "{{ node }}"
    IP=$(just talos node "{{ node }}" ip)
    TALOS_IMAGE=$(yq -r -e '.installerImage + ":" + .talosVersion' "{{ source_directory() }}/talenv.yaml")
    TALOS_VERSION=$(yq -r -e '.talosVersion' "{{ source_directory() }}/talenv.yaml")
    talosctl --nodes "${IP}" upgrade --image "${TALOS_IMAGE}" --timeout=10m
    # talosctl upgrade exits 0 even when the bootloader reverts to the old version. The Node object
    # keeps its pre-reboot osImage until the new kubelet reports, so allow it five minutes.
    RUNNING=""
    for _ in $(seq 1 30); do
        RUNNING=$(kubectl get nodes -o json | jq -r --arg ip "${IP}" '.items[] | select(any(.status.addresses[]; .address == $ip)) | .status.nodeInfo.osImage | capture("[(](?<v>.+)[)]").v') || RUNNING=""
        [[ "${RUNNING}" == "${TALOS_VERSION}" ]] && break
        sleep 10
    done
    if [[ "${RUNNING}" != "${TALOS_VERSION}" ]]; then
        just log error "Node is not on the requested Talos version, see Upgrade didn't take in docs/docs/operations/talos-upgrades.md" "stage" "{{ recipe_name() }}" "want" "${TALOS_VERSION}" "running" "${RUNNING:-unknown}"
        exit 1
    fi
    just log info "Upgrade verified" "stage" "{{ recipe_name() }}" "running" "${RUNNING}"

[confirm('Upgrade Kubernetes on the cluster? [y|N]')]
[doc('Upgrade Kubernetes version')]
upgrade-k8s:
    just log info "Upgrading Kubernetes..." "stage" "{{ recipe_name() }}"
    CONTROLLER=$(talosctl config info --output json | jq -r -e '.endpoints[0]')
    K8S_VERSION=$(yq -r -e '.kubernetesVersion' "{{ source_directory() }}/talenv.yaml")
    talosctl --nodes "${CONTROLLER}" upgrade-k8s --to "${K8S_VERSION}"

# Bootstrap passes addresses, people pass names.
[private]
node node field:
    for file in "{{ source_directory() }}"/nodes/controlplane/*.yaml; do
        name=$(basename "${file}" .yaml)
        ip=$(yq -r -e 'select(.kind == "LinkConfig") | .addresses[0].address | sub("/.*", "")' "${file}")
        if [[ "{{ node }}" == "${name}" || "{{ node }}" == "${ip}" ]]; then
            if [[ "{{ field }}" == ip ]]; then echo "${ip}"; else echo "${name}"; fi
            exit 0
        fi
    done
    just log error "No such node" "stage" "{{ recipe_name() }}" "node" "{{ node }}"
    exit 1

[doc('Rolling reboot guards: up (noout + tuppr silences) before the first node, down after the last')]
roll-guards action:
    "{{ source_directory() }}/scripts/roll-guards.sh" {{ action }}

[doc('Drain, detach miroir loops, reboot (or upgrade) and re-gate one node; phase full|skip|finish|check')]
roll-node node phase="full" mode="":
    "{{ source_directory() }}/scripts/roll-node.sh" {{ node }} {{ phase }} {{ mode }}

[doc('Reset cluster nodes to maintenance mode')]
reset:
    gum confirm "This will destroy your cluster and reset the nodes back to maintenance mode. Continue?" --default=false || exit 0
    just log warn "Resetting cluster..." "stage" "{{ recipe_name() }}"
    for file in "{{ source_directory() }}"/nodes/controlplane/*.yaml; do
        IP=$(just talos node "$(basename "${file}" .yaml)" ip)
        talosctl --nodes "${IP}" reset --reboot --system-labels-to-wipe STATE --system-labels-to-wipe EPHEMERAL --graceful=false --wait=false
    done
