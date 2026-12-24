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
> _category_ instead: `games_*` not the site, "games tracker" not its brand.
>
> > **This covers prose, not just files.** Commit messages and pull request bodies are equally
> > world-visible, and a squash merge copies the PR body verbatim into the commit message on `main`,
> > where it is permanent.
> > Write the _why_ without the coordinates: `${SECRET_DOMAIN}` rather than the real name, "the NAS
> > endpoint" rather than its address, "a delegated internal zone" rather than the directory-service
> > rebuild that caused it. Do not append AI session links or co-author trailers.
> > `.github/scripts/check_internal_identifiers.py --text-file` enforces this at `commit-msg`
> > (lefthook) and on PR title and body (`.github/workflows/pr-hygiene.yml`); its internal-zone regex
> > comes from `INTERNAL_DOMAIN_RE` (a repository secret in CI, a gitignored `.mise.local.toml` locally).

## Stack and layout

Talos Linux nodes (immutable; the image pins kubelet and node together); Flux deploys from Git; Renovate and GitHub Actions for updates and validation;
Cilium CNI; Envoy Gateway with Gateway API `HTTPRoute` (no Ingress); external-dns (OPNsense
internal, Cloudflare + cloudflared external); external-secrets + 1Password; Rook-Ceph block and
miroir node-local storage; VolSync (Kopia) backups to NFS and remote; most apps use the bjw-s
`app-template` chart.

Repository layout and the GitOps flow from the root Kustomization
(`kubernetes/flux/cluster/ks.yaml`): `docs/docs/architecture/overview.md`.

## App conventions

Every app lives at `kubernetes/apps/<namespace>/<app>/` and follows the same shape. The `ks.yaml`
is the Flux entry point and uses YAML anchors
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
  `${SECRET_INTERNAL_DOMAIN}` alias (see `docs/docs/architecture/split-dns.md`).
- **App names avoid hyphens so the host stays clean.** Name new apps hyphen-free end-to-end
  (directory, `ks.yaml` `&app`, HelmRelease, controller, PVC) and keep the standard
  `{{ .Release.Name }}` host instead of hardcoding a stripped literal. External identifiers a
  rename would churn (the 1Password item, the database name, S3 bucket) can stay as-is. Existing
  hyphenated apps are left alone.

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
- GPU workloads claim a card with `resourceClaimTemplateName: any-nvidia-gpu` and set no `runtimeClassName`.
  The template is per namespace (`ai`, `custom` and `media` have one).
- **Comments state a reason the code cannot, in one or two short sentences.** A comment earns its
  place with a constraint, a workaround, the evidence behind a threshold, or a rejected alternative;
  it never describes what the next lines do. Longer history goes in `docs/docs/apps/<app>.md` or a
  KB entry, and the comment points there by that repository path. Comments inside a YAML block
  scalar, or in a file a ConfigMap ships verbatim, are rendered content: editing them changes what
  deploys.

## Provisioning a new app

The `.agents/skills/add-app` skill scaffolds the four manifests; the cluster-specific work is the
out-of-band prerequisites and the validation the skill cannot do.

Read `.agents/skills/add-app/SKILL.md` ("Provisioning prerequisites") before provisioning an app:
1Password item category, shared data services (CNPG, Dragonfly, GitHub API, Garage), anchored
ports and first-deploy validation.

## Archiving an app

Both methods rely on `prune: true`: removing an app from the namespace `kustomization.yaml` makes
Flux delete its live HelmRelease, PVC, and everything else it owns.

- **Archive (permanent):** `git mv kubernetes/apps/<ns>/<app> .archive/kubernetes/apps/<ns>/<app>`
  and delete its `./<app>/ks.yaml` line from the namespace `kustomization.yaml`. `.archive/` is
  outside the Flux-watched tree.
- **Disable in place (temporary):** comment out the `# - ./<app>/ks.yaml` line with a reason
  (`# Disabled, using X instead`). Quick to re-enable, and Flux still prunes the live resources.

Either way Flux **prunes the PVC**. Take a VolSync snapshot or copy the data out
(`just kube browse-pvc`) first if it matters.

Before closing an archive, read `docs/docs/operations/retiring-an-app.md` (`dependsOn`
references, homepage tiles, credentials, backups).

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
through the toolbox, the read-only MCP servers. How it is done:

- **Never dump Secrets.** No `kubectl get secret -o yaml`, no `-o json` on objects that inline
  secret data, no `just kube view-secret` in a transcript that will be kept. Secret values in a
  session log are a disclosure. Read the one field you need with a `jsonpath`, or confirm a value
  is set by its length. Notification and webhook URLs carry credentials in more than one part, so
  never print one at all; print the scheme.
- **Prefer narrow queries.** Namespace-scoped, label- or field-selected, `jsonpath` or `jq`
  projected. A cluster-wide `-o yaml` is slow, fills the context with nothing useful, and is the
  usual way a secret ends up on screen by accident.
- **Logs of a deleted pod, Gatus status and firing alerts** come through the API-server proxy:
  read `.agents/instructions/cluster-ops.instructions.md` ("Querying the live cluster") before
  querying them.

Before acting on an alert, read [known noise](docs/docs/troubleshooting/known-noise.md): it lists
the cases where the obvious fix is wrong. After any change to protected infrastructure, run the
[health verdict](docs/docs/operations/health-verdict.md) (the `health-check` skill under
`.agents/skills/`) and compare with the previous snapshot; the per-component checks are in the
[upgrade playbooks](docs/docs/operations/upgrade-playbooks.md). Anything found along the way that
is a false green, a fail-open guard, or a doc asserting a safety property the cluster does not
have goes in the [hardening backlog](docs/docs/operations/hardening-backlog.md).

## Validation

Before pushing, run `just kube flate-test` (every Kustomization and HelmRelease, the full local
render check). Single-app renders and what Konflate and GitHub Actions check on a PR:
`docs/docs/contributing.md` ("Validate before pushing").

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
- A GPU workload that sets `runtimeClassName`. Talos 1.15 has no `nvidia` runtime, so the pod never starts.
- An `emptyDir` mounted over an app's config or data directory that holds state the app cannot
  rebuild, such as a saved login or token. Every restart loses it. Rebuildable caches belong on
  `emptyDir`.
- A new subPath on an existing PVC without an init container that creates and chowns it: the
  kubelet makes it root-owned and a non-root app cannot write there. Pattern in
  `docs/docs/architecture/storage.md` ("Adding a subPath to an existing PVC").
- A new comment that narrates the manifest or runs past two short sentences.
- Documentation moved out of a comment that states more than the comment did: a wider scope, two
  facts merged into one, or a conclusion the comment never drew.
- A new scheduled pipeline (a CronJob, or an app with its own in-process scheduler) with no
  absence-of-success alert. Liveness and `/health` stay green while the work fails. Mirror `GickupBackupStale` or
  `CustomAppLate`: alert on the age of the last success, not on errors.
- An emergency-priority alert on `up` for an exporter scraped one target per pod. A pod stranded
  on a dead node keeps its own `up` series at 0 after its replacement is healthy, and that series
  pages. Scrape through the Service, as `nut-exporter` does, or aggregate with `max()`.
- An alert meant to catch a single event that uses only `increase()` or `rate()` on a counter the
  exporter creates at that first event (LiteLLM, most Python clients). The first sample is never
  counted; also match `X unless X offset 1h`. Ask for a test in `.github/scripts/tests/prometheus/`
  that feeds the series as absent then 1.
- A change to the `curatorfilm` engine or `curatorfilmjudge` with no matching change to `curatortv` or
  `curatortvjudge`, or the reverse, unless the PR body says why the sibling differs. The TV pair
  is a fork of the film pair.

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
- In-cluster service DNS names (`<svc>.<ns>.svc.cluster.local`). They are derivable from the
  tree. The public-repository rule targets LAN addresses, `.lan` / `.internal` hostnames, and
  device names, not names that only resolve inside the cluster.
- Scale and count details ("about N sources share one repository", request rates, retention
  counts). The rule prohibits coordinates (an address, a hostname, a device name), not how much of
  something there is.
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

Tool-agnostic agent instructions and skills (`add-app`, `health-check`) live under `.agents/`;
Claude Code discovers each skill via a local `.claude/skills/<name>` symlink.

- `.agents/instructions/sorting.instructions.md` holds YAML sorting conventions (alphabetical
  defaults plus app-template-specific ordering). Apply when asked to sort YAML.
- `.agents/instructions/cluster-ops.instructions.md` lists operational traps whose symptom points
  at the wrong cause: linting this repository locally, querying the live cluster with `kubectl`,
  changing an app's state through its API, and batch-merging Renovate pull requests. Read it
  before any of those.
