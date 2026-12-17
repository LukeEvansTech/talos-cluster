# T3 Code

## Purpose

[T3 Code](https://github.com/pingdotgg/t3code) runs coding agents (Codex, Claude Code) and
terminals on the cluster. The server owns the agents, so a Mac is only a client: close the browser
and the work carries on. The pod is a single replica with two volumes and a tool environment built
from a Nix flake.

## Design

| Part | Choice | Why |
| ---- | ------ | --- |
| Server | `docker.io/wodby/t3code`, pinned by digest | Runs as uid 1000 with no root step, installs the upstream release by checksum, and is rebuilt within a day of each T3 Code release. |
| Tools | `app/resources/flake.nix` and `flake.lock`, built into a profile on the `/nix` volume | One lock file pins every tool, Codex and Claude Code included. A tool change needs no image build and no pod restart. |
| Home | `t3code` volume at `/data`, 50Gi, VolSync | T3 Code state, provider logins, Git and `gh` config, repositories and worktrees. |
| Nix store | `t3code-nix` volume at `/nix`, 100Gi, no backup | Rebuildable from the lock file. Also holds `~/.cache` (`XDG_CACHE_HOME=/nix/.cache`). |

The image ships no Nix store, so the `/nix` volume hides nothing. The `nix-seed` init container
copies a Nix installation onto the empty volume once. The `nix-env` init container then runs
`apply-env.sh`, which builds the flake into the profile `/nix/var/nix/profiles/workspace` and
skips the build when the flake and lock are unchanged, so a restart does not download anything.

A Nix-built image was the alternative. It would rebuild and restart the pod for every tool
change, and its store would still need copying to a volume for `nix develop` to keep anything.

`PATH` puts the profile ahead of the image, so the image's own unpinned Codex is never the one
that runs.

## First sign-in

1. Issue a pairing link, which is valid for a few minutes:
   `kubectl -n default exec deploy/t3code -c app -- t3 auth pairing create --base-url https://t3code.<domain>`.
   The server also prints a link at every start, so its stdout is discarded to keep that
   credential out of the log collector; server logs are in `/data/.t3/userdata/logs`.
2. Open the link. The browser is then paired; the desktop and mobile apps pair
   the same way with a link or its QR code. A session unused for 30 days must pair again.
3. In Settings → Providers, sign in to Codex (device code; enable device-code sign-in in the
   ChatGPT security settings first) and Claude (paste the code from claude.ai back into T3 Code).
   Both use the subscription login, not an API key.

Nothing uses the hosted T3 Connect relay.

## More provider accounts

Each account is a provider instance with its own home directory. In Settings → Providers add an
instance and set its home path to a new directory under `/data`, such as `/data/.codex-work` or
`/data/.claude-work`, then sign in on that instance. A thread can move between instances only if
they share a home.

## GitHub

Run `gh auth login` in a T3 Code terminal, then `gh auth setup-git`. The login is stored on the
home volume. Use a fine-grained token limited to the repositories the agents should touch: every
agent in the pod can read it.

## Tools

The flake has a core set and four optional sets (`cloud`, `kubernetes`, `go`, `rust`), all on.

- **Add or remove a default tool:** edit `flake.nix` and merge. About a minute later the mounted
  flake updates; run `workspace-apply` in a terminal. Every command started after that uses the
  new profile, in existing terminals too. A process already running keeps its old version, and
  that includes the Codex server T3 Code shares across threads, so a new Codex or Claude Code
  version takes effect at the next pod restart. The last three generations are kept.
- **Per-project tools:** a repository's own `flake.nix` with `use flake` in `.envrc` (direnv and
  nix-direnv are set up), or `nix develop` and `nix shell`. Agents run non-interactive shells, so
  tell them to use `direnv exec . <command>` or `nix develop -c <command>`.
- **Unfree tools** (Claude Code, Terraform) are named in the flake's `unfree` list. Terraform is
  not in the public cache and compiles for a few minutes when its version changes.
- **Space:** the full environment is about 8GB. Nix frees unreferenced paths itself when the
  volume has under 10GB left; `nix-collect-garbage --delete-older-than 14d` does it by hand.

## Security

- Non-root (uid 1000), read-only root filesystem, all capabilities dropped, `RuntimeDefault`
  seccomp, no service account token, internal route only. T3 Code's own pairing guards the route.
- `t3code-egress` limits the pod to DNS and public addresses. It takes effect only because the
  cluster-wide `allow-all-egress` policy excludes this app; the two change together. It cannot reach another pod, a
  node, the Kubernetes API or a private address. `kubectl`, `flux` and `talosctl` are therefore
  installed but cannot reach this cluster; opening that is a deliberate edit to the policy.
- **Nix builds are not sandboxed** (`sandbox = false`). The sandbox needs namespaces the pod
  cannot create.
- **Codex and Claude Code cannot sandbox their commands** for the same reason. The pod is the
  boundary: an agent can read everything on `/data`, including every provider and GitHub login.
  Supervised modes that depend on the sandbox will not work; choose the access mode knowing that.
- **The built-in browser runs without Chrome's sandbox** (`T3CODE_SERVER_BROWSER_SANDBOX=0`).
  Sandboxed, it exits with "No usable sandbox" in this pod, for the same reason. This is an
  accepted risk: a web page that exploits the renderer can read the provider and GitHub logins on
  `/data` and send them out. The fix is a seccomp profile that lets the pod create user
  namespaces. To remove the exposure meanwhile, delete the variable and turn off agent browser
  access in T3 Code's settings.

## What survives what

| Event | Running agents and terminals | History | Logins | Repositories | Tools |
| ----- | ---------------------------- | ------- | ------ | ------------ | ----- |
| Client disconnects, browser refresh, switching Mac | Kept | Kept | Kept | Kept | Kept |
| Container restart, pod deletion, upgrade | **Lost**; threads resume from history, terminals do not | Kept | Kept | Kept | Kept |
| Node failure | **Lost**; the pod restarts elsewhere once the volumes detach | Kept | Kept | Kept | Kept |
| Home volume restored | Lost | As of the snapshot | As of the snapshot; a rotated token needs a new sign-in | As of the snapshot | Kept |
| Nix volume lost | Lost (pod restart) | Kept | Kept | Kept | Rebuilt at start from the lock file |

Volumes never preserve a process. After a restart T3 Code resumes active threads by itself.
A thread waiting for an approval, an answer or a secret stays paused, and one whose unfinished
turn has crashed three times in a row waits for you.

## Upgrades

Renovate opens a PR for each T3 Code release and a weekly one for `flake.lock`; nothing under
this app auto-merges, because an image change restarts the pod. Merge the image PR when no agent
is mid-task. A `flake.lock` PR restarts nothing: merge it, then run `workspace-apply`. If the new
environment fails to build at pod start the pod stays in `Init`; revert the lock.

## Recovery

VolSync snapshots the home volume. After any restore, check the databases before starting work
([restore test](restoretest.md)). The file must exist and be non-empty, since SQLite reports `ok`
for a database it has just created:

```sh
db=/data/.t3/userdata/statev2.sqlite
test -s "$db" && nix shell nixpkgs#sqlite -c sqlite3 -readonly "$db" 'pragma quick_check'
```

To rebuild the tool volume, delete the `t3code-nix` claim and the pod, wait for the claim to go,
then run `flux reconcile helmrelease t3code -n default --force`: Helm owns the claim and drift
correction is off, so nothing else recreates it.
