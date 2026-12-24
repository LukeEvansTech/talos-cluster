# Reactive Resume

## Purpose

Reactive Resume is a resume builder, backed by CloudNativePG, Dragonfly and Garage S3. The app
renders PDFs itself, so there is no printer or browser sidecar.

## v6 upgrade

v6 moved the image to `ghcr.io/reactive-resume/reactive-resume`. Its startup migration drops
columns v5 reads, so a v5 pod must never start against the migrated database. The controller
uses the `Recreate` strategy, and the HelmRelease remediates a failed upgrade by uninstalling
rather than rolling back (the data PVC belongs to the VolSync component, not the release). `STRICT_SCHEMA_CHECK` makes a failed migration fail the pod rather
than surface later as request errors. The rollback path is a restore of the pre-upgrade backup;
upstream's `rollback.sql` leaves the migration recorded as applied (see the
[upstream guide](https://docs.rxresu.me/self-hosting/upgrading-to-v6)).

## Database TLS

`DATABASE_URL` sets `sslmode=verify-full` with `sslrootcert=/etc/postgres-ca/ca.crt`, the CA mounted
from the `postgres-ca` ConfigMap. The app and its startup migration both connect with this URL, and
their driver (`pg` with `pg-connection-string` v2) reads both parameters.

Until December 2026 the app ran with `NODE_TLS_REJECT_UNAUTHORIZED=0`, which switched off certificate
checks for every outbound TLS connection the app made, not only the database. Do not bring it back.
Redis and S3 traffic for this app carry no TLS.
