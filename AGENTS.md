# talos-cluster AI assistant guide

This is a home Kubernetes cluster monorepo managed with GitOps (Talos Linux, Flux, Renovate,
GitHub Actions). This file is the tool-agnostic conventions guide, read by Codex, Copilot, Cursor and
others. Claude Code loads it via an `@AGENTS.md` import in the repository's local `CLAUDE.md`.

> ⚠️ **This repository is PUBLIC.** Anything committed is world-visible. **Never commit** LAN IPs,
> `.lan` / `.internal` hostnames, device names, deployment topology, MACs, disk serials, or
> vendor-specific identifiers that map the home network. Use the `${SECRET_DOMAIN}` /
> `${SECRET_INTERNAL_DOMAIN}` placeholders, which Flux substitutes from `cluster-secrets` at
> apply-time. Address and lookup tables that need real device addresses must be templated inside an
> `ExternalSecret`'s `target.template.data` block and mounted from the rendered Secret, never
> rendered into a ConfigMap in Git.
>
> **It also covers personal service accounts, not just network coordinates.** Membership of a
> private tracker, a paid service, or any invite-only community is disclosed by naming it in a
> metric name, an alert name, a dashboard panel or a commit subject — and on some of those,
> disclosure carries a real cost to the account and to whoever vouched for you. Name the
> _category_ instead: `games_*` not the site, "games tracker" not its brand. This happened on
> 2026-09-20 and needed a full history rewrite, which stripped every commit signature in the
> repository to remove 47 lines.
>
> > **This covers prose, not just files.** Commit messages and pull request bodies are equally
> > world-visible, and a squash merge copies the PR body verbatim into the commit message on `main`,
> > where it is permanent. That is how a LAN IP and the internal zone name reached history in #3803.
> > Write the _why_ without the coordinates: `${SECRET_DOMAIN}` rather than the real name, "the NAS
> > endpoint" rather than its address, "a delegated internal zone" rather than the directory-service
> > rebuild that caused it. Do not append AI session links or co-author trailers.
> > `.github/scripts/check_internal_identifiers.py --text-file` enforces this at `commit-msg` via
> > lefthook and on PR title and body via `.github/workflows/pr-hygiene.yml`, reusing the same patterns
> > as the tracked-file scan so prose and files cannot drift apart. The internal-zone regex arrives at
> > runtime via `INTERNAL_DOMAIN_RE` (a repository secret in CI, a gitignored `.mise.local.toml`
> > locally) rather than hardcoded, since the script itself is public.

## Repository structure

```text
kubernetes/
├── apps/                  # App manifests by namespace
│   └── <namespace>/
│       ├── kustomization.yaml   # Lists apps + components for the namespace (alphabetical)
│       ├── namespace.yaml
│       └── <app>/
│           ├── ks.yaml          # Flux Kustomization (entry point)
│           └── app/
│               ├── helmrelease.yaml     # chart source inline (spec.chart, kind OCIRepository)
│               ├── externalsecret.yaml  # optional
│               ├── httproute.yaml       # optional (inline route: in HR values is preferred)
│               └── kustomization.yaml
├── components/            # Reusable Kustomize components (global-vars, alerts, volsync, homepage, kopiur, …)
└── flux/                  # Core Flux bootstrap config (cluster/ks.yaml = root Kustomization)
bootstrap/                 # Cluster bootstrap (just tasks + helmfile)
talos/                     # Talos OS machine configs (talconfig.yaml + patches)
.agents/                   # Tool-agnostic agent instructions + skills (see "Agent tooling" below)
```

## Key technologies

| Category | Tool                         | Purpose                                     |
| -------- | ---------------------------- | ------------------------------------------- |
| OS       | Talos Linux (immutable)      | Node OS; pins kubelet + node together       |
| GitOps   | Flux                         | Deploys configs from Git to Kubernetes      |
| CI       | Renovate + GitHub Actions    | Dependency updates, validation              |
| CNI      | Cilium                       | Pod networking                              |
| Ingress  | Envoy Gateway (Gateway API)  | L7 routing via `HTTPRoute` (not Ingress)    |
| DNS      | external-dns + cloudflared   | Internal (OPNsense) + external (Cloudflare) |
| Secrets  | external-secrets + 1Password | Secret management                           |
| Storage  | Rook-Ceph + miroir           | Block + node-local volumes                  |
| Backups  | VolSync (Kopia) → NFS/remote | PVC snapshots and backups                   |
| Charts   | bjw-s `app-template`         | The chart most apps use                     |

## GitOps flow

```text
Git push → Flux detects change → reconciles Kustomizations → deploys HelmReleases
```

The top-level Kustomization (`kubernetes/flux/cluster/ks.yaml`) recursively discovers every app under
`kubernetes/apps/` and applies default patches to each child Kustomization, including
`postBuild.substituteFrom` injecting `cluster-secrets` (from 1Password via ExternalSecret) and the
HelmRelease install/upgrade/rollback strategy defaults.

## App conventions

Every app follows the same shape. The `ks.yaml` is the Flux entry point and uses YAML anchors
(`&app`, `&namespace`, `*app`) for DRY references; it sets `targetNamespace: *namespace`, and any
`components` (`volsync`, `alerts`, `homepage`, `kopiur`, `pocket-id`) plus their `postBuild.substitute` values
(`APP: *app`, `VOLSYNC_CAPACITY`) live in `ks.yaml`, never duplicated into `app/kustomization.yaml`.

Each `ks.yaml` takes its source from the app's own `ExternalArtifact` (`sourceRef.kind:
ExternalArtifact`, named after the app directory, in the app's namespace), not from the
`flux-system` GitRepository. The `apps` ArtifactGenerator in
`kubernetes/apps/flux-system/artifactgenerator.yaml` builds one per app directory with the shared
components, so a commit reconciles only the apps whose files it touches. A manifest that reads a
file outside its own app directory and `kubernetes/components/` will not find it.

Inside `app/`:

- **The chart source is inline in the HelmRelease**: `spec.chart.kind: OCIRepository` with
  `spec.chart.spec.url` and `ref.tag` (app-template is `oci://ghcr.io/bjw-s-labs/helm/app-template`).
  Flux creates the source as `<namespace>-<release>`, so a chart bump and the values it needs land
  in one file. There is no `ocirepository.yaml` and no `chartRef`. A chart published only to an
  HTTP Helm repository (`coder`) uses `spec.chart.spec.sourceRef` to a `HelmRepository` instead.
- **HelmRelease `spec` order** is `interval` → `chart` → `dependsOn` → `values`. Most HRs omit
  `install`/`upgrade` and inherit them from the root Kustomization.
- **Routing** is usually an inline `route:` in HR values on the `envoy-internal` / `envoy-external`
  listeners (namespace `network`); a standalone `httproute.yaml` is the rarer case. Hosts are
  `${APP}.${SECRET_DOMAIN}`, one hostname per route, whichever gateway it attaches to. Do not add a
  `${SECRET_INTERNAL_DOMAIN}` alias: it resolves to the same gateway as the primary domain, so it
  buys no extra restriction, and each alias still costs an OPNsense row; there is no longer a
  publishing ceiling, but keep aliases purposeful (see `docs/docs/architecture/split-dns.md`).
- **App names avoid hyphens so the host stays clean.** The route host follows
  `{{ .Release.Name }}.${SECRET_DOMAIN}`, so a hyphen in the app name leaks into the URL. Name new
  apps hyphen-free end-to-end (directory, `ks.yaml` `&app`, HelmRelease, controller, PVC): use
  `reactiveresume`, not `reactive-resume`. Keep the standard `{{ .Release.Name }}` host instead
  of hardcoding a stripped literal. External identifiers a rename would churn (the 1Password item,
  the database name, S3 bucket) can stay as-is. Existing hyphenated apps predate this and are left
  alone.

### Secrets

Flow is 1Password → ExternalSecret → Kubernetes Secret. Per-app `externalsecret.yaml` files use
`secretStoreRef.kind: ClusterSecretStore`, `name: onepassword-connect`, which reads the `Talos`
1Password vault. Apps with an ExternalSecret should `dependsOn` `onepassword-connect` in
`external-secrets`. Never commit plain-text secrets.

The ExternalSecret is named after the app, but the Secret it writes is usually
`<app>-secret` (`spec.target.name`; read it before querying). To pick up a 1Password change
before the 1h refresh, run `kubectl -n <ns> annotate externalsecret <app> force-sync=$(date +%s) --overwrite`.
Reloader rolls a workload when its Secret changes only if the workload itself (the Deployment,
not the pod template) carries `reloader.stakater.com/auto: "true"`; in app-template that is
`controllers.<app>.annotations`.

### House rules

- Namespace `kustomization.yaml` lists apps **alphabetically** and references the namespace's
  components (typically `global-vars` + `alerts`).
- `ConfigMap` resources must set `metadata.namespace` explicitly (Checkov CKV_K8S_21 fails the
  `default` namespace).
- Flux `postBuild` replaces `${VAR}` against `cluster-secrets`, and **undefined vars become empty
  strings**. Any literal `${VAR}` you want preserved (Grafana dashboards, envsubst templates, shell
  snippets) must be escaped as `$${VAR}`.
- **Gatus monitoring is automatic.** The gatus-sidecar chart watches HTTPRoutes cluster-wide, so a
  new app's route gets an uptime check with no per-app config (the old `gatus/guarded` component is
  gone). Opt a route out with a `gatus.home-operations.com/enabled: "false"` annotation; opt a
  Service in with `"true"` plus an optional `gatus.home-operations.com/endpoint:` YAML block for
  name and group overrides.
- GPU workloads use `runtimeClassName: nvidia`.
- **Comments state a reason the code cannot, in one or two short sentences.** A comment earns its
  place with a constraint, a workaround, the evidence behind a threshold, or a rejected alternative;
  it never describes what the next lines do. Longer history goes in `docs/docs/apps/<app>.md` or a
  KB entry, and the comment points there by that repository path. Comments inside a YAML block
  scalar, or in a file a ConfigMap ships verbatim, are rendered content: editing them changes what
  deploys.

## Provisioning a new app

The `.agents/skills/add-app` skill scaffolds the four manifests; the cluster-specific work is the
out-of-band prerequisites and the validation the skill cannot do.

- **Secrets and external stores are provisioned outside Git, then referenced by an ExternalSecret.**
  Create the item in the `Talos` 1Password vault first; the app's `externalsecret.yaml` then
  `extract`s it. Generate values with `openssl rand -hex 32` and never echo them or put them in
  argv. Pick the category by whether a person signs in to the app in a browser:
- **Browser login: a `Login` item carrying the app's URL.**
  `op item create --vault Talos --category Login --title <app> --url https://<app>.<domain> --generate-password=letters,digits,32 username=<user>`.
  The template reads `.username` and `.password`: a Login's built-in fields are always labelled
  that, so don't add `ADMIN_PASSWORD`-style custom copies of the pair. Then set the site to
  **Only fill on this exact host** in the 1Password app (edit the item, site autofill
  options). `op` cannot set it, and the default fills on every subdomain, so the login would be
  offered on every other app's sign-in page.
- **No browser login (API keys, tokens, database passwords): `API Credential` or `Password`
  with no URL.** Leaving the URL off keeps the browser extension from offering a machine
  credential on a sign-in page.
- **The title is the app name and stays fixed.** ExternalSecrets find items by title and fields
  by label, so renaming an item or relabelling a field breaks its Secret. One item per app; add
  fields to it rather than creating a second item.
- **Each shared data service needs its own step.** One top-level item per service:
- **CNPG Postgres.** Declare the database and role as a tenant file in
  `kubernetes/apps/database/cloudnative-pg/tenants/` (copy `paperless.yaml`; role = database name;
  list it in that `kustomization.yaml`) and `dependsOn` `cloudnative-pg-tenants`. No init
  container, no superuser in the app Secret. Connect with
  `sslmode=require`. Node and `pg` apps also need `NODE_TLS_REJECT_UNAUTHORIZED=0`, because the
  bundled driver verifies the cert-manager CA it cannot reach from the app namespace.
- **Dragonfly (Redis).** Authenticated. Template
  `redis://default:{{ .DRAGONFLY_PASSWORD }}@dragonfly.database.svc.cluster.local:6379` from the
  `dragonfly` item. A client without the password fails silently at runtime.
- **GitHub API (read).** Extract the `github-readonly` item (field `token`), a fine-grained
  read-only PAT. Unauthenticated calls share the home IP's 60 requests an hour and fail with 403.
- **Garage (S3).** Provision a bucket and access key with the `/garage` CLI inside `garage-0`
  (`storage` namespace), store the key in the `garage` item, and point the app at
  `http://garage.storage.svc.cluster.local:3900` (region `us-east-1`, path-style).
- **Anchored ports are unquoted integers** (`PORT: &port 3000`). Kubernetes rejects a quoted `"3000"`
  reused for a probe `httpGet.port` at apply time ("must contain at least one letter").
- **Validate** with `kustomize build <appDir>` and flate, but note they check the HelmRelease and
  Kustomization, not the rendered Deployment. API-level errors surface only when Flux applies. If a
  first deploy fails, read the HelmRelease `status` for the apply error.
- Provisioning uses biometric `op` and `kubectl` / `/garage` with the sandbox disabled.

## Archiving an app

Both methods rely on `prune: true`: removing an app from the namespace `kustomization.yaml` makes
Flux delete its live HelmRelease, PVC, and everything else it owns.

- **Archive (permanent):** `git mv kubernetes/apps/<ns>/<app> .archive/kubernetes/apps/<ns>/<app>`
  and delete its `./<app>/ks.yaml` line from the namespace `kustomization.yaml`. `.archive/` is a
  top-level directory outside the Flux-watched `kubernetes/` tree, so the manifests are kept for
  reference but never reconciled. Also drop any homepage tile and `dependsOn` references.
- **Disable in place (temporary):** comment out the `# - ./<app>/ks.yaml` line with a reason
  (`# Disabled, using X instead`). Quick to re-enable, and Flux still prunes the live resources.

Either way Flux **prunes the PVC**. Take a VolSync snapshot or copy the data out
(`just kube browse-pvc`) first if it matters.

Before closing an archive, read `docs/docs/operations/retiring-an-app.md`.

### Flux pruning beyond app removal

Removing an app is the obvious prune. The same `prune: true` also fires on changes that look like
refactors, because a Flux `Kustomization`'s inventory is keyed by its name and namespace:

- **Renaming a `Kustomization`** (a new `&app` anchor, a new `metadata.name`) creates a new
  inventory; the old object prunes everything it applied that the new one has not adopted yet.
- **Moving one to another namespace** is a delete plus a create, with the same effect.
- **Changing `spec.path` or `spec.targetNamespace`**, or dropping a component from
  `spec.components`, prunes whatever the old render produced and the new one does not.

Before any of these, say which stateful objects are in the inventory and how they are protected.
Every `namespace.yaml` here carries `kustomize.toolkit.fluxcd.io/prune: disabled`; a PVC that must
survive a rename needs the same annotation, or `helm.sh/resource-policy: keep` when Helm owns it.
Children use Flux's default `deletionPolicy: MirrorPrune`, so a deleted `Kustomization` deletes
what it manages only when it has `prune: true`. Setting `spec.prune: false` on the old
`Kustomization` therefore guards a rename or move as well as an in-place change to `spec.path`,
`spec.targetNamespace` or `spec.components`; otherwise the annotation is the per-object guard, so
add it and reconcile first. The root `cluster-apps` is `deletionPolicy: Orphan`: deleting it
leaves every child and its objects running. The failure mode when this is skipped is a pod stuck
`Pending` with `persistentvolumeclaim "<name>" not found`, and the data is gone.

## Inspecting the live cluster

Read-only inspection is always fine: `kubectl get/describe/logs/events`, `flux get`, `ceph -s`
through the toolbox, the read-only MCP servers. Two rules apply to how it is done:

- **Never dump Secrets.** No `kubectl get secret -o yaml`, no `-o json` on objects that inline
  secret data, no `just kube view-secret` in a transcript that will be kept. Secret values in a
  session log are a disclosure. Read the one field you need with a `jsonpath`, or confirm a value
  is set by its length. Notification and webhook URLs carry credentials in more than one part, so
  never print one at all; print the scheme.
- **Prefer narrow queries.** Namespace-scoped, label- or field-selected, `jsonpath` or `jq`
  projected. A cluster-wide `-o yaml` is slow, fills the context with nothing useful, and is the
  usual way a secret ends up on screen by accident.
- **Logs of a pod that is gone are in VictoriaLogs.** Failed Jobs are reaped after 24 hours and
  their pods with them, so `kubectl logs` has nothing; query LogsQL through the API proxy:
  `kubectl get --raw "/api/v1/namespaces/observability/services/victoria-logs-server:9428/proxy/select/logsql/query?query=<urlencoded>&start=<RFC3339>&limit=500"`
  with a query such as `kubernetes.pod_namespace:media AND kubernetes.pod_name:curatorfilmjudge-29830050* | sort by (_time)`.
- **Uptime and alerts have read-only APIs through the same proxy.** Gatus:
  `kubectl get --raw "/api/v1/namespaces/observability/services/gatus:8080/proxy/api/v1/endpoints/statuses?page=1&pageSize=500"`
  (count `.results[-1].success`). Firing alerts:
  `kubectl get --raw "/api/v1/namespaces/observability/services/kube-prometheus-stack-alertmanager:9093/proxy/api/v2/alerts?active=true&silenced=false&inhibited=false"`.

Before acting on an alert, read [known noise](docs/docs/troubleshooting/known-noise.md): it lists
the cases where the obvious fix is wrong. After any change to protected infrastructure, run the
[health verdict](docs/docs/operations/health-verdict.md) (the `health-check` skill under
`.agents/skills/`) and compare with the previous snapshot; the per-component checks are in the
[upgrade playbooks](docs/docs/operations/upgrade-playbooks.md). Anything found along the way that
is a false green, a fail-open guard, or a doc asserting a safety property the cluster does not
have goes in the [hardening backlog](docs/docs/operations/hardening-backlog.md).

## Validation

The in-cluster **Konflate** posts PR renders and diffs as a native `Konflate` commit status plus a PR
comment. There is no GitHub Actions render workflow. GitHub Actions still run security
scans (Checkov/Trivy → Code Scanning) and super-linter. Mirror the render locally before pushing
with [flate](https://github.com/home-operations/flate) (in the mise toolchain), via the just
wrappers:

```bash
# Render a single app's HelmRelease / Kustomization
just kube flate-build-hr <namespace> <app>
just kube flate-build-ks <namespace> <app>

# Test all Kustomizations + HelmReleases (the full CI-equivalent check)
just kube flate-test
```

## Code review rules

Codex code review reads this section, as does any other reviewer that honours this file. A
Renovate-facing reviewer already runs here: the `claude/renovate-review` commit status is the **gate**
on dependency PRs (upstream changelog research, breaking-change verdict, required check on `main`).
Reviews driven by this section are **advisory**, so spend them on how the diff wires into _this_
repository rather than on re-deriving upstream release notes.

Flag consequential, repository-specific breakage. Prefer silence over style commentary.

### Always flag

- **Internal coordinates in a public repository.** LAN IPs, `.lan` / `.internal` hostnames, device or
  node names, deployment topology (VLAN IDs, storage array and disk names), MACs, disk serials, in files and equally in the PR title and body,
  since a squash merge copies the body into `main` permanently. Safe path: the `${SECRET_DOMAIN}` /
  `${SECRET_INTERNAL_DOMAIN}` placeholders, or a real address templated inside an `ExternalSecret`'s
  `target.template.data` and mounted from the rendered Secret. Never a `ConfigMap` in Git.
- **Plaintext secrets.** Every secret arrives via 1Password → ExternalSecret. A literal token,
  password, or key in a manifest is a blocker regardless of how narrowly scoped it looks.
- **A literal `${VAR}` left unescaped.** Flux `postBuild` substitutes `${VAR}` against
  `cluster-secrets` and **undefined vars become empty strings**. A Grafana dashboard, envsubst
  template, or shell snippet that needs the literal must escape it as `$${VAR}`. This fails
  silently: the config deploys blank instead of erroring.
- **An app removal that prunes data.** The root Kustomization sets `prune: true`, so deleting an
  app's line from the namespace `kustomization.yaml` makes Flux delete its PVC. Flag unless the PR
  shows a VolSync snapshot or copy-out happened first.

### Worth flagging

- A `ConfigMap` with no explicit `metadata.namespace`. Checkov CKV_K8S_21 fails the `default`
  namespace.
- A quoted anchored port (`PORT: &port "3000"`) reused as a probe `httpGet.port`. Kubernetes rejects
  it at apply time with "must contain at least one letter"; ports are unquoted integers.
- A new app whose name contains a hyphen. The route host is `{{ .Release.Name }}.${SECRET_DOMAIN}`,
  so the hyphen leaks into the URL. Name new apps hyphen-free end-to-end. Existing hyphenated apps
  predate the rule and are left alone.
- A second route hostname, or a `${SECRET_INTERNAL_DOMAIN}` alias beside the primary domain. It
  resolves to the same gateway so it buys no extra restriction, and each alias still costs an
  OPNsense row; there is no longer a publishing ceiling, but keep aliases purposeful.
- An app with an `externalsecret.yaml` that does not `dependsOn` `onepassword-connect` in
  `external-secrets`.
- Components (`volsync`, `alerts`, `homepage`, `kopiur`) or their `postBuild.substitute` values
  declared in `app/kustomization.yaml` instead of `ks.yaml`.
- A bump to cluster-critical infrastructure that needs a repo-side change the PR does not make: a
  renamed Helm value, a CRD version the manifests still pin, a required migration step. The
  "Protected infra" `packageRules` entry in `.renovaterc.json5` is the source of truth (Cilium,
  Rook-Ceph, Flux, Talos, cert-manager, external-secrets, Envoy Gateway, CloudNativePG, …).
- A GPU workload missing `runtimeClassName: nvidia`.
- An `emptyDir` mounted over an app's config or data directory that holds state the app cannot
  rebuild, such as a saved login or token. Every restart loses it; `epicgames` emailed a fresh
  sign-in link on each run until #5691 moved its config to a PVC. Rebuildable caches belong on
  `emptyDir`.
- A new subPath on an existing PVC without an init container that creates and chowns it: the
  kubelet makes it root-owned and a non-root app cannot write there. Pattern in
  `docs/docs/architecture/storage.md` ("Adding a subPath to an existing PVC").
- A new comment that narrates the manifest or runs past two short sentences.
- Documentation moved out of a comment that states more than the comment did: a wider scope, two
  facts merged into one, or a conclusion the comment never drew.
- A new scheduled pipeline (a CronJob, or an app with its own in-process scheduler) with no
  absence-of-success alert. Liveness and `/health` stay green while the work fails: lurcher crashed
  mid-run every day for twelve days with its pod healthy. Mirror `GickupBackupStale` or
  `LurcherNotDelivering`: alert on the age of the last success, not on errors.
- An emergency-priority alert on `up` for an exporter scraped one target per pod. A pod stranded
  on a dead node keeps its own `up` series at 0 after its replacement is healthy, and that series
  pages. Scrape through the Service, as `nut-exporter` does, or aggregate with `max()`.
- An alert meant to catch a single event that uses only `increase()` or `rate()` on a counter the
  exporter creates at that first event (LiteLLM, most Python clients). The first sample is never
  counted; also match `X unless X offset 1h`. Ask for a test in `.github/scripts/tests/prometheus/`
  that feeds the series as absent then 1.
- A change to the `curatorfilm` engine or `curatorfilmjudge` with no matching change to `curatortv` or
  `curatortvjudge`, or the reverse, unless the PR body says why the sibling differs. The TV pair
  is a fork of the film pair, and a defect in one has twice been live in the other.

### Never flag these

- Bare `${VAR}` in manifests. That is the Flux substitution mechanism, not an undefined variable.
- YAML anchors (`&app`, `&namespace`, `*app`) in `ks.yaml`. They are the house DRY pattern, not
  duplication.
- Digest-pinned container tags (`tag@sha256:…`). Renovate owns them; do not suggest stripping them.
- Flux `OCIRepository` tags that are **not** digest-pinned. Helm rejects an appended digest, so the
  carve-out is deliberate rather than drift from the digest-pinning convention.
- `HTTPRoute` with no `Ingress` anywhere. Routing is Envoy Gateway + Gateway API by design.
- Schema or kubeconform-style complaints about raw YAML. The source is meaningless until kustomize
  substitutes vars and merges components; real validation is `just kube flate-test`.
- Secrets referenced but absent from Git (the ExternalSecret is the mechanism), and anything under
  `.archive/` (kept for reference, never reconciled).
- Missing PDBs, extra replicas, or other production-grade HA asks. This is one homelab cluster of
  three control-plane nodes with no separate workers.
- HelmRelease `spec` key order, formatting, and line width. Super-linter, prettier, and yamlfmt own
  those.
- In-cluster service DNS names (`<svc>.<ns>.svc.cluster.local`). These are published by
  construction: the app's whole directory is in this repository, so the name is derivable from the
  tree and this file documents several of them itself. The public-repository rule targets LAN
  addresses, `.lan` / `.internal` hostnames, and device names, not names that only resolve inside
  the cluster.
- Scale and count details ("about N sources share one repository", request rates, retention
  counts). Operational magnitude is not deployment topology. The rule prohibits coordinates, meaning
  an address, a hostname, or a device name. It does not prohibit how much of something there is.
- Coverage gaps in `.github/scripts/check_internal_identifiers.py` for names the kernel or a
  runtime assigns at attach time (`/dev/dm-N`, `/dev/rbdN`, loop devices, container IDs). They change
  on every attach and map no hardware. The decided cases live as rows in
  `.github/scripts/tests/test_check_internal_identifiers.py`; propose a new pattern as a row there.
- A hyphen in the name of a **CR-only** app: one whose `app/` holds custom resources with no
  HelmRelease, controller, or route. The hyphen-free rule exists so the route host
  (`{{ .Release.Name }}.${SECRET_DOMAIN}`) stays clean, and an app with no Helm release has no such
  host. `truenas-exporter` and `nut-appliance` are the shape to compare against, and most of the
  `observability` namespace follows them.

## Agent tooling

Tool-agnostic agent instructions and skills live under `.agents/`:

- `.agents/instructions/sorting.instructions.md` holds YAML sorting conventions (alphabetical
  defaults plus app-template-specific ordering). Apply when asked to sort YAML.
- `.agents/instructions/cluster-ops.instructions.md` lists operational traps whose symptom points
  at the wrong cause: linting this repository locally, querying the live cluster with `kubectl`,
  changing an app's state through its API, and batch-merging Renovate pull requests. Read it
  before any of those.
- `.agents/skills/add-app/` is a skill that scaffolds a new app-template application following the
  conventions above. Claude Code discovers it via a local `.claude/skills/add-app` symlink.
- `.agents/skills/health-check/` is a read-only skill that snapshots cluster health
  (`snapshot.sh`) and reports a verdict against the previous snapshot, per
  `docs/docs/operations/health-verdict.md`. Same symlink convention.
