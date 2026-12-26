# Forgejo

Forgejo (`forgejo.${SECRET_DOMAIN}`, internal only) stores private pull mirrors of GitHub
repositories. The `gickup` and `githubmetadata` CronJobs run independently in `default`.
All schedules below use UTC.

## What is mirrored

- All repositories owned by the account, including forks with unmerged work.
- Other accessible repositories, including private organisation and collaborator projects,
  except forks and the organisation explicitly excluded from personal backups.
- Public stars with the same exclusions and the owner-name exception in `gickup/app/externalsecret.yaml`.
- Git branches, tags and wikis that Forgejo picked up during migration.

Each upstream owner has a private Forgejo organisation. The same repository name under two
different owners therefore maps to two separate mirrors. Forgejo rejects reserved organisation
names. An eligible project under such an owner will fail verification until the conflict is
resolved. The starred projects add tens of GB to each backup target.

The `gickup` vault item holds the excluded organisation's login for Gickup and its numeric ID
for discovery and metadata export. Keep these fields paired if the organisation changes its
login. GitHub can return a partial inventory when SSO blocks an organisation. The jobs only
accept this response when the excluded ID is the sole omission reported by GitHub.

## Git sync and verification

At half past every odd hour, Gickup registers new mirrors and asks Forgejo to refresh existing
ones. The 23:30 run precedes both the midnight NAS snapshot and the 00:30 R2 snapshot. Forgejo's
own 24-hour timer remains a fallback. Times are start times and a slow clone can miss a snapshot.

1. The `token` init container replaces the previous Gickup API token using the administrator
   credentials from `forgejo-secret`. The token lives in an emptyDir. Its scopes are
   `read:misc,read:user,write:organization,write:repository`.
2. `capture` uses the credential in `gickup-secret` to resolve the excluded owner ID on GitHub.
   If the login cannot be confirmed in both exclusion lists, the sync stops. Once confirmed,
   a discovery failure allows the sync to run and fails the final check. Discovery has three
   minutes to record default-branch commit IDs.
3. `app` runs Gickup. The two authenticated passes separate owned repositories from other
   accessible repositories. The star pass uses its own token, limited to public
   repositories, because Gickup stores the source credential on every mirror it creates.
   The token has no expiry. GitHub answers 401 to a revoked token even on a public repository,
   so replacing it stops the star mirrors created with it from syncing.
4. `verify` checks that each target is a private mirror and that Forgejo can return each sampled
   commit. It retries while fetches finish, with a 20-minute deadline. Empty sources have no
   commit to check.
   `GickupBackupStale` warns after four hours without a successful Job plus a 15-minute grace period.

This checks commit availability. Branch pointers, every tag, wiki contents and repositories no
longer visible to the source credential still need a separate audit. A rename can leave the old
mirror behind. Before syncing a reused path, preserve any unique refs from the previous project.

## GitHub metadata

At 20:15, `githubmetadata` exports the owned and shared set, including personal forks. It skips
star-only projects. The output lives on the separate `gickup` claim, backed up through
[VolSync](../operations/backups.md) to the NAS and R2. A Forgejo outage does not block the export.

Each numeric GitHub repository ID has a gzip-compressed JSON Lines file. Every line has a `type`
and a `data` object. The export includes repository settings visible to the token, issues and
PR conversations, PR details and reviews, inline review comments and release metadata. The REST
issues feed also contains PRs. Use the repository ID and issue or PR number to join records.
Release records describe assets. The backup excludes binary downloads, Git LFS objects, gists,
Actions artifacts, Discussions, Projects, issue timelines and standalone label and milestone
definitions.

Files are replaced individually only after complete pagination. A failure leaves the previous
file for that project in place. The exporter attempts later projects before failing the Job. The ID-to-name map in `inventory.json` is
updated only after the entire run succeeds. A removed project can still have a file on disk.
Treat the map and the archives as private. `GitHubMetadataBackupStale` warns after 26 hours
without a successful export.

To inspect a restored claim offline, look up the numeric ID in the inventory. Validate the
archive and count records by type without printing the contents.

```bash
gzip -t "$id.jsonl.gz"
gzip -dc "$id.jsonl.gz" | jq -r '.type' | sort | uniq -c
```

## Runbook

Wait for any scheduled run to finish before starting a manual one. A second Gickup run rotates
the first one's token. Overlapping metadata exports share output paths.

```bash
kubectl -n default create job --from=cronjob/gickup gickup-manual
kubectl -n default wait --for=condition=complete job/gickup-manual --timeout=30m
kubectl -n default logs job/gickup-manual -c verify
kubectl -n default create job --from=cronjob/githubmetadata githubmetadata-manual
kubectl -n default logs -f job/githubmetadata-manual -c app
```

If discovery reports a missing repository or unresolved default branch, compare the numbered
batch of 25 GitHub IDs with the accessible repositories and eligible stars in a private session.
Check for a deleted star or a repository with no valid default branch. Never publish this list.

During startup, inspect the `capture` and `app` init containers. The `app` log contains private
repository names. A failed migration can fail the whole run. The initial import can take hours
and has a six-hour deadline. A timeout on the 30-minute wait above leaves the Job running.

Forgejo runs Git during migration. The original 256Mi limit led to out-of-memory restarts during
clones, so the limit is 2Gi. Large clones can also exceed the default ten-minute migration
timeout, which is set to one hour here.

Forgejo runs SQLite on the `forgejo` claim. Its size exceeds the regular
[restore test](restoretest.md) limit. Run that test with `ONLY=default/forgejo` to exercise
both restore paths, read all files and check the restored database. Use
`ONLY=default/gickup` to check the independent metadata claim.
