# Contributing

This is a GitOps monorepo: declare what you want in Git, open a pull request, and let Flux reconcile
it. Start with the [Architecture overview](architecture/overview.md) for the big picture, then follow
the conventions below.

## Agent tooling

Tool-agnostic agent instructions and skills live under `.agents/` so any assistant (Codex, Copilot,
Cursor, Claude Code) can apply the same conventions:

- `.agents/instructions/sorting.instructions.md`: YAML sorting conventions (alphabetical defaults
  plus app-template-specific ordering). Apply this when asked to sort YAML.
- `.agents/skills/add-app/SKILL.md`: a skill that scaffolds a new app-template application
  following the conventions below. Agent tools that read `.agents/skills/` can invoke it directly.
- `.agents/skills/health-check/`: a read-only skill (plus `snapshot.sh`) that takes the
  [health verdict](operations/health-verdict.md) snapshot and reports healthy / benign-warn /
  regression / blind against the previous one.

`AGENTS.md` at the repository root is the canonical, tool-agnostic conventions guide. The local
`CLAUDE.md` imports it via an `@AGENTS.md` include and adds Claude-Code-specific specifics on top
(kubeconfig usage, `just` command reference, Flux reconciliation steps).

## Adding a new app

Use the `add-app` skill to scaffold, or follow the shape by hand. Every app lives at
`kubernetes/apps/<namespace>/<app>/` and follows the same pattern:

- **`ks.yaml`** is the Flux entry point:
  - Use YAML anchors (`&app`, `&namespace`, `*app`) for DRY references and set
    `targetNamespace: *namespace`.
  - Declare any `components` (`volsync`, `alerts`, `homepage`) here, along with their
    `postBuild.substitute` values (`APP: *app`, `VOLSYNC_CAPACITY`). Do not duplicate components into
    `app/kustomization.yaml`. (Gatus monitoring is automatic: the gatus-sidecar chart auto-discovers
    HTTPRoutes, so there is no per-app `gatus/guarded` component anymore.)
  - Add `dependsOn` `onepassword-connect` in `external-secrets` if the app uses an ExternalSecret.
- **Inside `app/`**:
  - Put the chart source inline in the HelmRelease: `spec.chart.kind: OCIRepository` with
    `spec.chart.spec.url: oci://ghcr.io/bjw-s-labs/helm/app-template` and `ref.tag`. There is no
    `ocirepository.yaml` and no `chartRef`.
  - Order the HelmRelease `spec` as `interval` → `chart` → `dependsOn` → `values`; most HRs omit
    `install`/`upgrade` and inherit them from the root Kustomization.
  - Prefer an inline `route:` in the HelmRelease values on the `envoy-internal` / `envoy-external`
    listener (namespace `network`) over a standalone `httproute.yaml`. Hosts are
    `${APP}.${SECRET_DOMAIN}`, one hostname per route; do not add a `${SECRET_INTERNAL_DOMAIN}`
    alias.
  - Add a per-app `externalsecret.yaml` if it needs secrets (see [Secrets](architecture/secrets.md)).
- **Register the app** in the namespace's `kustomization.yaml`, keeping the list **alphabetical**, and
  reference the namespace's components (typically `global-vars` + `alerts`).

### House rules to respect

- `ConfigMap` resources must set `metadata.namespace` explicitly. Checkov (CKV_K8S_21) scans raw YAML
  before Flux applies `targetNamespace` and flags `default`.
- Escape any literal `${VAR}` you want preserved as `$${VAR}`; Flux substitutes unescaped `${VAR}`
  against `cluster-secrets`/`cluster-settings`, and undefined vars become empty strings.
- GPU workloads claim a card with `resourceClaimTemplateName: any-nvidia-gpu` and set no `runtimeClassName`.
- Keep the repository public-safe: no LAN IPs, node or device hostnames, MACs, or internal hostnames
  in Git. The security-scans CI guard enforces this. See [Secrets](architecture/secrets.md).

## Validate before pushing

PR renders and diffs are posted by the in-cluster Konflate as a native commit status plus a PR comment.
That status is advisory; the strict check is the `Strict render` job (`.github/workflows/render.yaml`),
which fails when a resource does not render or a built-in kind does not match its Kubernetes schema.
It does not see inside the private source repositories, and it does not check custom resources, Secrets
or CRDs against a schema.
GitHub Actions also run security scans (Checkov/Trivy) and super-linter. Mirror the render locally first with flate, preferably via the `just` wrappers defined in
`kubernetes/mod.just` (the raw `flate` invocations underneath are shown for reference):

```bash
# Render a single app's HelmRelease / Kustomization
just kube flate-build-hr <namespace> <app>
just kube flate-build-ks <namespace> <app>

# Test all Kustomizations + HelmReleases
just kube flate-test
```

```bash
# Underlying flate invocations
flate build hr <app> -n <namespace> --path kubernetes/flux/cluster --allow-missing-kinds Secret,ConfigMap
flate test all --path kubernetes/flux/cluster --allow-missing-kinds Secret,ConfigMap
```

### Pre-commit hooks (lefthook)

Lefthook runs automatically on `git commit`. Per `.lefthook.toml`, it formats YAML (`yamlfmt`,
`prettier`) and JSON/JSON5 (`prettier`), and lints shell scripts (`shellcheck`), GitHub Actions
workflows (`actionlint`, `zizmor`). It also mirrors several super-linter checks in report-only
mode (`yamllint`, `codespell`, `markdownlint`, `editorconfig-checker`), scoped to staged files so
their findings surface at commit time instead of in CI. `.lefthook.toml` is the source of truth for
the exact command/glob/exclude for each hook.

## Operational pages agents should know about

Four pages exist specifically for anyone acting on the cluster without the history of how a
problem was last diagnosed:

- [Known noise and non-remediation](troubleshooting/known-noise.md): read before "fixing" an alert.
- [Health verdict](operations/health-verdict.md): the cross-cutting post-change check.
- [Upgrade playbooks](operations/upgrade-playbooks.md): per-component knowledge for the
  protected-infra set Renovate never auto-merges.
- [Hardening backlog](operations/hardening-backlog.md): false greens and fail-open guards found
  while doing other work. Append to it; mark resolved entries rather than deleting them.

## Where AI planning artifacts go

AI planning artifacts (specs, plans, scratch notes from superpowers-style workflows) live in the
gitignored `docs/superpowers/` directory. They are not committed. Durable knowledge that future
maintainers and agents need is promoted into this knowledge base instead, so the published site stays
the single source of truth.
