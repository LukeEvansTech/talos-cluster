set default-list
set default-script
set lazy
set positional-arguments := true
set quiet := true
set script-interpreter := ['bash', '-euo', 'pipefail']
set shell := ['bash', '-euo', 'pipefail', '-c']

[doc('Apply local Flux Kustomization')]
apply-ks ns ks:
    just kube render-local-ks "{{ ns }}" "{{ ks }}" | kubectl apply --server-side --field-manager=kustomize-controller --force-conflicts -f -

[doc('Browse a PVC')]
browse-pvc namespace claim:
    kubectl browse-pvc -n {{ namespace }} -i mirror.gcr.io/alpine:latest {{ claim }}

[doc('Delete local Flux Kustomization')]
delete-ks ns ks:
    just kube render-local-ks "{{ ns }}" "{{ ks }}" | kubectl delete -f -

[doc('Render a HelmRelease offline with flate (postBuild substitutions resolved)')]
flate-build-hr ns hr:
    flate build hr "{{ hr }}" --namespace "{{ ns }}" --path "{{ source_directory() }}/flux/cluster" --allow-missing-kinds Secret,ConfigMap

[doc('Render a Kustomization offline with flate (postBuild substitutions resolved)')]
flate-build-ks ns ks:
    flate build ks "{{ ks }}" --namespace "{{ ns }}" --path "{{ source_directory() }}/flux/cluster" --allow-missing-kinds Secret,ConfigMap

[doc('Test all manifests offline with flate (flux-local test equivalent)')]
flate-test:
    flate test all --path "{{ source_directory() }}/flux/cluster" --allow-missing-kinds Secret,ConfigMap

[doc('Watch Hubble drops for N minutes from a throwaway pod, one line per distinct flow (optional namespaces filter the destination)')]
hubble-drops minutes="10" *namespaces:
    # Runs in kube-system: hubble-relay admits same-namespace ingress, and the relay name does not
    # resolve from the cilium agent's host-network DNS.
    img=$(kubectl get ds cilium -n kube-system -o jsonpath='{.spec.template.spec.containers[0].image}')
    pod="hubble-drops-$(date +%s)"
    kubectl run "$pod" -n kube-system --restart=Never --image="$img" --command -- sleep $(( {{ minutes }} * 60 + 60 )) >/dev/null
    trap 'kubectl delete pod -n kube-system "$pod" --wait=false >/dev/null' EXIT
    kubectl wait -n kube-system pod/"$pod" --for=condition=Ready --timeout=120s >/dev/null
    filters=()
    for ns in {{ namespaces }}; do filters+=(--to-namespace "$ns"); done
    kubectl exec -n kube-system "$pod" -- timeout $(( {{ minutes }} * 60 )) hubble observe \
        --server hubble-relay.kube-system.svc.cluster.local:80 --follow --verdict DROPPED ${filters[@]+"${filters[@]}"} -o jsonpb \
        | jq --unbuffered -Rr 'fromjson? | .flow
            | def who(e): if (e.namespace // "") != "" then "\(e.namespace)/\((e.workloads // [])[0].name // e.pod_name // "?")"
                else ((e.labels // []) | map(select(startswith("reserved:"))) | join("+")) end;
            "\(.time[11:19]) \(.drop_reason_desc) \(who(.source)) -> \(who(.destination)):\(.l4.TCP.destination_port // .l4.UDP.destination_port // "icmp")"' \
        | awk '{ k = $0; sub(/^[^ ]+ /, "", k) } !seen[k]++ { print; fflush() }' && rc=0 || rc=("${PIPESTATUS[@]}")
    # 124 is the timeout ending the watch as planned; anything else means nothing was observed.
    if [[ "${rc[0]}" != 0 && "${rc[0]}" != 124 ]] || [[ "${rc[*]:1}" =~ [1-9] ]]; then
        echo "hubble-drops: observer failed (exit ${rc[*]}); nothing was watched" >&2
        exit 1
    fi
    echo "hubble-drops: watch ended"

[doc('TCP-connect to every LoadBalancer service port from this machine; diff the output before and after a policy change')]
lb-probe:
    kubectl get svc -A -o json \
        | jq -r '.items[] | select(.spec.type == "LoadBalancer") | . as $s
            | .spec.ports[] | select(.protocol == "TCP")
            | "\($s.metadata.namespace)/\($s.metadata.name) \($s.status.loadBalancer.ingress[0].ip) \(.port)"' \
        | while read -r name ip port; do
            if timeout 3 bash -c "</dev/tcp/$ip/$port" 2>/dev/null; then r=open; else r=CLOSED; fi
            echo "$name:$port $r"
        done

[doc('Open a shell on a node')]
node-shell node:
    kubectl debug node/{{ node }} -n default -it --image="mirror.gcr.io/alpine:latest" --profile sysadmin
    kubectl delete pod -n default -l app.kubernetes.io/managed-by=kubectl-debug

[doc('Prune pods in Failed, Pending, or Succeeded state')]
prune-pods:
    for phase in Failed Pending Succeeded; do
        kubectl delete pods -A --field-selector status.phase="$phase" --ignore-not-found=true
    done

[doc('Snapshot VolSync PVCs')]
snapshot:
    kubectl get replicationsources --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" patch replicationsources "$name" --type merge -p "{\"spec\":{\"trigger\":{\"manual\":\"$(date +%s)\"}}}"
    done

[doc('Trigger one VolSync ReplicationSource and wait for that sync to finish')]
snapshot-one ns rs:
    # Flux strips spec.trigger.manual on its next reconcile, so lastManualSync is no proof the run
    # happened; wait for lastSyncTime to pass the trigger time instead.
    # A paused source still advances lastSyncTime without taking a snapshot.
    if [ "$(kubectl -n "{{ ns }}" get replicationsource "{{ rs }}" -o jsonpath='{.spec.paused}')" = "true" ]; then
        echo "snapshot-one: {{ ns }}/{{ rs }} is paused; unpause it first" >&2
        exit 1
    fi
    deadline=$(( $(date +%s) + 3600 ))
    # A run in progress, or one parked on an error, would satisfy the timestamp check with a snapshot
    # taken before the trigger; idle means waiting with no sync started.
    until [[ "$(kubectl -n "{{ ns }}" get replicationsource "{{ rs }}" -o jsonpath='{.status.conditions[?(@.type=="Synchronizing")].reason}|{.status.lastSyncStartTime}')" == WaitingFor*"|" ]]; do
        (( $(date +%s) < deadline )) || { echo "snapshot-one: source still busy after 60m" >&2; exit 1; }
        sleep 15
    done
    start=$(date -u +%FT%TZ)
    kubectl -n "{{ ns }}" patch replicationsource "{{ rs }}" --type merge -p "{\"spec\":{\"trigger\":{\"manual\":\"$(date +%s)\"}}}" >/dev/null
    until [[ "$(kubectl -n "{{ ns }}" get replicationsource "{{ rs }}" -o jsonpath='{.status.lastSyncTime}')" > "$start" ]]; do
        (( $(date +%s) < deadline )) || { echo "snapshot-one: no sync completed within 60m" >&2; exit 1; }
        sleep 15
    done
    [ "$(kubectl -n "{{ ns }}" get replicationsource "{{ rs }}" -o jsonpath='{.spec.paused}')" != "true" ] \
        || { echo "snapshot-one: {{ ns }}/{{ rs }} was paused during the sync; no snapshot was taken" >&2; exit 1; }
    kubectl -n "{{ ns }}" get replicationsource "{{ rs }}" -o jsonpath='{.status.lastSyncTime} {.status.latestMoverStatus.result}{"\n"}'

[doc('Pin (suspend) or release (resume) zeroscaler HPAs during node drains')]
zeroscaler state:
    kubectl get hpa -A -l app.kubernetes.io/part-of=zeroscaler --no-headers | while read -r ns name _; do
        kubectl -n "$ns" patch hpa "$name" --type merge -p '{"spec":{"minReplicas":{{ if state == "suspend" { "1" } else { "0" } }}}}'
    done

[doc('Find past alerts whose labels match a phrase (case-insensitive regex), e.g. "blue screen". Window is capped by Prometheus retention (14d).')]
alert-history pattern window="14d":
    # Positional args (set positional-arguments): the phrase never passes through shell quoting.
    q=$(python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "last_over_time(ALERTS_FOR_STATE[$2])"); \
    kubectl get --raw "/api/v1/namespaces/observability/services/prometheus-operated:9090/proxy/api/v1/query?query=$q" \
      | jq -r --arg p "$1" '.data.result[] | .metric | del(.__name__) | select(tostring | test($p; "i"))
          | "\(.alertname)\t\(to_entries | map(select(.key != "alertname" and (.value | test($p; "i")))) | map("\(.key)=\(.value)") | join(" "))"' \
      | sort | uniq -c | sort -rn

[doc('Diff active alerts and rule health between two Prometheus-compatible services (namespace/service:port)')]
alert-parity first="observability/kube-prometheus-stack-prometheus:9090" second="observability/kube-prometheus-stack-prometheus:9090":
    python3 "{{ justfile_directory() }}/scripts/prom_parity.py" alerts "{{ first }}" "{{ second }}"

[doc('List dashboard panel expressions that return data on the first service and nothing on the second')]
dashboard-audit first="observability/kube-prometheus-stack-prometheus:9090" second="observability/kube-prometheus-stack-prometheus:9090" grafana="observability/grafana-service:3000":
    python3 "{{ justfile_directory() }}/scripts/prom_parity.py" dashboards "{{ first }}" "{{ second }}" --grafana "{{ grafana }}"

[doc('Diff series count and label names per job, one-sided jobs and down targets between two Prometheus-compatible services; tolerance is % of series')]
metrics-parity first="observability/kube-prometheus-stack-prometheus:9090" second="observability/kube-prometheus-stack-prometheus:9090" tolerance="1":
    python3 "{{ justfile_directory() }}/scripts/prom_parity.py" metrics "{{ first }}" "{{ second }}" --tolerance "{{ tolerance }}"

[doc('Suspend or resume VolSync')]
volsync state:
    flux -n volsync-system {{ state }} kustomization volsync
    flux -n volsync-system {{ state }} helmrelease volsync
    kubectl -n volsync-system scale deployment volsync --replicas {{ if state != "suspend" { "1" } else { "0" } }}

[doc('Sync ExternalSecrets')]
sync-es:
    kubectl get es --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite es "$name" force-sync="$(date +%s)"
    done

[doc('Sync GitRepositories')]
sync-git:
    kubectl get gitrepo --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite gitrepo "$name" reconcile.fluxcd.io/requestedAt="$(date +%s)"
    done

[doc('Sync HelmReleases')]
sync-hr:
    kubectl get hr --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite hr "$name" reconcile.fluxcd.io/requestedAt="$(date +%s)" reconcile.fluxcd.io/forceAt="$(date +%s)"
    done

[doc('Sync Kustomizations')]
sync-ks:
    kubectl get ks --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite ks "$name" reconcile.fluxcd.io/requestedAt="$(date +%s)"
    done

[doc('Sync OCIRepositories')]
sync-oci:
    kubectl get ocirepo --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite ocirepo "$name" reconcile.fluxcd.io/requestedAt="$(date +%s)"
    done

[doc('Count current Warning events by namespace, kind and reason, marking reasons the troubleshooting docs already cover. Messages are never printed: Flux ones embed credentialled URLs.')]
warnings:
    docs="{{ source_directory() }}/../docs/docs"; \
    kubectl get events -A --field-selector type=Warning -o json \
      | jq -r --rawfile noise "$docs/troubleshooting/known-noise.md" --rawfile backlog "$docs/operations/hardening-backlog.md" '
          # A row is documented when its reason and object name sit in code spans on one line of the page,
          # so the same reason on another object (the alertmanager Alert, say) stays UNKNOWN.
          def lines: [split("\n")[] | [scan("`[^`]+`") | scan("[A-Za-z][A-Za-z0-9-]*[A-Za-z0-9]")] | select(length > 1)];
          def documented($l): . as $e | any($l[]; index([$e.reason]) and index([$e.involvedObject.name]));
          ($noise | lines) as $n | ($backlog | lines) as $b
          | .items
          | map(.doc = (if documented($n) then "known-noise" elif documented($b) then "hardening-backlog" else "UNKNOWN" end))
          | group_by([.involvedObject.namespace, .involvedObject.kind, .involvedObject.name, .reason])
          | map({ns: (.[0].involvedObject.namespace // "-"), kind: .[0].involvedObject.kind, reason: .[0].reason, doc: .[0].doc,
                  count: (map(.series.count // .count // 1) | add),
                  object: .[0].involvedObject.name})
          | sort_by(-.count)
          | (["COUNT", "NAMESPACE", "KIND", "OBJECT", "REASON", "DOCUMENTED"] | @tsv),
            (.[] | [.count, .ns, .kind, .object, .reason, .doc] | @tsv)' \
      | column -t -s $'\t'

[doc('Summarise LiteLLM requests, spend and latency per key over N days')]
litellm-spend days="7":
    kubectl -n ai exec -i deploy/litellm -c litellm -- python3 - {{ days }} < "{{ justfile_directory() }}/scripts/litellm_spend.py"

[doc('Stop an app being retired and take a fresh VolSync sync of each destination (pass every Kustomization in its ks.yaml)')]
retire-backup ns +kss:
    "{{ justfile_directory() }}/scripts/retire-backup.sh" "$@"

[doc('After an archive PR merges, list what of the app is still live; keep is a regex for objects kept on purpose')]
retire-verify ns app keep="":
    "{{ justfile_directory() }}/scripts/retire-verify.sh" "$@"

[doc('View a secret')]
view-secret namespace secret:
    kubectl view-secret -n {{ namespace }} {{ secret }}

[private]
render-local-ks ns ks:
    flate build ks "{{ ks }}" --namespace "{{ ns }}" --path "{{ source_directory() }}/flux/cluster" --allow-missing-kinds Secret,ConfigMap
