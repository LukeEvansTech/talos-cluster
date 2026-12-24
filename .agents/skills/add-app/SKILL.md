---
name: add-app
description: Scaffold a new bjw-s app-template application for the talos-cluster repository
---

# Add new application

Scaffold a new application for this repository's **single-cluster** Flux layout.

## Repository-specific assumptions

- App manifests live in `kubernetes/apps/<namespace>/<app>/`: a Flux entrypoint `ks.yaml` plus the
  rendered resources under `app/`.
- The chart source is inline in the HelmRelease: `spec.chart.kind: OCIRepository` with
  `spec.chart.spec.url: oci://ghcr.io/bjw-s-labs/helm/app-template` and `ref.tag`. Flux creates the
  source itself (named `<namespace>-<app>`), so there is no `ocirepository.yaml` and no `chartRef`.
- The app is registered (alphabetically) in `kubernetes/apps/<namespace>/kustomization.yaml`.
- Secrets use `external-secrets` with the `onepassword-connect` `ClusterSecretStore` (reads the
  `Talos` 1Password vault). ES-using apps `dependsOn` `onepassword-connect`.
- Ingress is Envoy Gateway via the app-template `route:` values (preferred) on the
  `envoy-internal` / `envoy-external` listeners in the `network` namespace.
- This repository is **PUBLIC**. Never write LAN IPs, `.lan`/`.internal` hostnames, or device names.
  Hosts use `${SECRET_DOMAIN}` / `${SECRET_INTERNAL_DOMAIN}` (Flux substitutes them at apply time).
  Any literal `${VAR}` that must survive Flux substitution has to be escaped as `$${VAR}`.

## Workflow

### Step 1: Collect application details

Ask the user for the following (in Claude Code, use the **AskUserQuestion** tool):

1. App name
2. Namespace (existing dir under `kubernetes/apps/`, e.g. `default`, `media`, `downloads`, `observability`)
3. Image repository
4. Image tag
5. app-template chart version for the HelmRelease `spec.chart.spec.ref.tag`
6. Primary service port
7. Whether the app needs an `ExternalSecret`
8. Whether the app needs persistence (PVC `existingClaim`, `emptyDir`, NFS, …)
9. Whether the app needs a route, and if so internal-only (`envoy-internal`) or external (`envoy-external`)
10. Any Flux `dependsOn` entries, and whether it uses components (`volsync`, `alerts`, `homepage`, `kopiur`)

Always confirm before writing files.

### Step 2: Inspect neighbouring apps

Before generating files:

1. Read 1–2 existing apps in the **same namespace** (`kubernetes/apps/<namespace>/*/`).
2. Match local patterns for probes, persistence, routes, resources, and secret templates.
   When the workload already runs elsewhere (a NAS container, a script on another host), size its
   resources from that host's measured usage (`docker stats`, `kubectl top`); a neighbour's limits fit the neighbour.
3. Note the namespace's `kustomization.yaml` components (typically `global-vars` + `alerts`).

### Step 3: Create the app directory

Create `kubernetes/apps/<namespace>/<app>/` with `ks.yaml`, `app/kustomization.yaml` and
`app/helmrelease.yaml`. Add `app/externalsecret.yaml` only if secrets are
needed. Prefer the inline `route:` value over a standalone `app/httproute.yaml` (the latter is the
rarer case, e.g. catch-all routes).

### Step 4: Generate the Flux Kustomization (`ks.yaml`)

`kubernetes/apps/<namespace>/<app>/ks.yaml`:

```text
---
# yaml-language-server: $schema=https://k8s-schemas.home-operations.com/kustomize.toolkit.fluxcd.io/kustomization_v1.json
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
  name: &app <app>
  namespace: &namespace <namespace>
spec:
  commonMetadata:
    labels:
      app.kubernetes.io/name: *app
  interval: 1h
  path: ./kubernetes/apps/<namespace>/<app>/app
  postBuild: {}
  prune: true
  retryInterval: 2m
  sourceRef:
    kind: ExternalArtifact
    name: <app>
    namespace: <namespace>
  targetNamespace: *namespace
  timeout: 5m
  wait: true
```

The `sourceRef` names the app's own artifact: the `apps` ArtifactGenerator publishes every
`kubernetes/apps/<namespace>/<app>` directory, plus the shared components, as an
`ExternalArtifact` called `<app>` in `<namespace>`, so the app reconciles only when its own
files or a component change. The name is the directory name, even when one `ks.yaml` holds
several Kustomizations.

If the app uses an `ExternalSecret`, add a `dependsOn` (alphabetically, after `commonMetadata`):

```text
  dependsOn:
    - name: onepassword-connect
      namespace: external-secrets
```

If the app uses components (volsync/alerts/etc.), add `spec.components` and replace `postBuild: {}`
with the matching substitutes. Component paths are `../../../../components/...` relative to the app:

```text
  components:
    - ../../../../components/volsync
  postBuild:
    substitute:
      APP: *app
      VOLSYNC_CAPACITY: 5Gi
```

The `volsync` component goes in `ks.yaml` `spec.components` **only**, never also in
`app/kustomization.yaml` (Flux applies ks.yaml components on top of the path build; listing in both
double-applies). Keep `spec` keys alphabetical (this repository's ks.yaml convention).

The `homepage` component needs `HOMEPAGE_NAME`, `HOMEPAGE_DESCRIPTION` and
`HOMEPAGE_ICON: /icons/dracula/<app>.svg`. Generate that icon: add a row to
`kubernetes/apps/default/homepage/app/icons/sources.tsv`, run `uv run scripts/homepage_icons.py <app>`,
and list `icons/<app>.svg` under the `homepage-icons` generator's `files` in
`kubernetes/apps/default/homepage/app/kustomization.yaml`. `check_homepage_icons.py` enforces it.

### Step 5: Generate `app/kustomization.yaml`

```text
---
# yaml-language-server: $schema=https://json.schemastore.org/kustomization
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - ./helmrelease.yaml
```

Add `./externalsecret.yaml` and/or `./httproute.yaml` lines only when those files exist.

### Step 6: Generate `app/helmrelease.yaml`

`spec` order is `interval` → `chart` → (`dependsOn`) → `values` (this repository omits `install`/`upgrade`
on most HRs, because the root kustomization injects those defaults):

```text
---
# yaml-language-server: $schema=https://raw.githubusercontent.com/bjw-s-labs/helm-charts/main/charts/other/app-template/schemas/helmrelease-helm-v2.schema.json
apiVersion: helm.toolkit.fluxcd.io/v2
kind: HelmRelease
metadata:
  name: <app>
spec:
  interval: 1h
  chart:
    kind: OCIRepository
    spec:
      url: oci://ghcr.io/bjw-s-labs/helm/app-template
      ref:
        tag: <chart-version>
  values:
    controllers:
      <app>:
        containers:
          app:
            image:
              repository: <image-repository>
              tag: <image-tag>
            probes:
              liveness:
                enabled: true
              readiness:
                enabled: true
            resources:
              requests:
                cpu: 10m
              limits:
                memory: 512Mi
            securityContext:
              allowPrivilegeEscalation: false
              readOnlyRootFilesystem: true
              capabilities:
                drop:
                  - ALL
    defaultPodOptions:
      securityContext:
        runAsNonRoot: true
        runAsUser: 1000
        runAsGroup: 1000
        fsGroup: 1000
        fsGroupChangePolicy: OnRootMismatch
    service:
      app:
        ports:
          http:
            port: <port>
```

If the app needs a route, add (internal-only default, so both hostnames resolve via `envoy-internal`):

```text
    route:
      app:
        hostnames:
          - "{{ .Release.Name }}.${SECRET_DOMAIN}"
        parentRefs:
          - name: envoy-internal
            namespace: network
```

For **external** exposure, use `name: envoy-external` instead (and confirm the intent, since this repository is
public). For GPU workloads, claim a card with `resourceClaimTemplateName: any-nvidia-gpu`; copy the `resourceClaims`
and `claims` blocks from `kubernetes/apps/media/jellyfin/app/helmrelease.yaml`. Set no `runtimeClassName`.
The template exists only in `ai`, `custom` and `media`; another namespace needs its own copy.

The route is auto-monitored by the gatus-sidecar (no component needed). To opt out, annotate the
route: `route.app.annotations` → `gatus.home-operations.com/enabled: "false"`.

### Step 7: Generate `app/externalsecret.yaml` (only if needed)

```text
---
# yaml-language-server: $schema=https://k8s-schemas.home-operations.com/external-secrets.io/externalsecret_v1.json
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: <app>
spec:
  secretStoreRef:
    kind: ClusterSecretStore
    name: onepassword-connect
  target:
    name: <app>-secret
    template:
      data: {}
  dataFrom:
    - extract:
        key: <app>
```

Mirror the templated `target.template.data` keys from a similar existing app rather than forcing a
generic template. The 1Password item must live in the `Talos` vault. Create it as a `Login` with
the app URL when people sign in through a browser (see "Provisioning prerequisites" below).

### Step 8: Register the app in the namespace kustomization

Add the app's `ks.yaml` to `kubernetes/apps/<namespace>/kustomization.yaml` `resources`, keeping the
list alphabetical. Match the exact reference style used by neighbours (e.g. `./<app>/ks.yaml`).

### Step 9: Verify

1. `kubernetes/apps/<namespace>/<app>/` contains `ks.yaml` and `app/` with the expected files.
2. The namespace `kustomization.yaml` references the new app.
3. The HelmRelease has an inline `spec.chart` (`kind: OCIRepository`), not a `chartRef`.
4. No plain-text secrets, LAN IPs, or internal hostnames were introduced.
5. Render and validate with flate (just wrappers add `--allow-missing-kinds Secret,ConfigMap`):

   ```bash
   just kube flate-build-hr <namespace> <app>
   just kube flate-test
   ```

## Provisioning prerequisites

The scaffold above covers the manifests. These steps happen outside it.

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
  container, no superuser in the app Secret. Mount the `postgres-ca` ConfigMap at
  `/etc/postgres-ca` and connect with `sslmode=verify-full&sslrootcert=/etc/postgres-ca/ca.crt`. The
  namespace needs the label `trust-manager/postgres-ca: "true"`. Not every driver reads those two
  parameters, so check that a wrong CA is refused.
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
- **Validate** with `kustomize build kubernetes/apps/<namespace>/<app>/app` and flate, but note they check the HelmRelease and
  Kustomization, not the rendered Deployment. API-level errors surface only when Flux applies. If a
  first deploy fails, read the HelmRelease `status` for the apply error.
- Provisioning uses biometric `op` and `kubectl` / `/garage` with the sandbox disabled.

## Notes

- Do **not** create an `OCIRepository` file or a `chartRef`; the chart source is inline in the HelmRelease.
- Prefer minimal scaffolding that matches existing apps in the same namespace.
- If the workload is not a good fit for `app-template`, stop and ask the user before continuing.
