# Guacamole

Remote desktop gateway in the `default` namespace (`kubernetes/apps/default/guacamole`). The web app
keeps its users, connections and permissions in the `guacamole` database on the shared `postgres18`
cluster; `guacd` makes the connections.

## Database schema

Two init containers prepare the database on each pod start:

1. `02-init-schema` copies the table definitions (`001-create-schema.sql`) out of the Guacamole image.
2. `03-init-migrations` looks for the table `guacamole_user`. If the table exists, it changes nothing.
   If not, it creates the schema in one transaction, so a failed run leaves nothing behind.

If the database cannot be reached or the SQL fails, the init container fails and the pod retries. The
app does not start until that is resolved; read the reason with
`kubectl -n default logs deploy/guacamole -c 03-init-migrations`.

The init containers do not upgrade an existing schema. When a Guacamole release changes it, run the
matching script from the image's `postgresql/schema/upgrade` directory by hand.

## First administrator in a new database

A new database has the tables and no accounts. This does not apply to a database restored from a
backup, which brings its accounts with it.

Guacamole matches a Pocket ID sign-in to the database user of the same name (the
`preferred_username` claim). Open `psql` on the primary as described in
[storage](../architecture/storage.md#postgresql-databases), connect to the `guacamole` database, and
create that user with every system permission:

```sql
BEGIN;

INSERT INTO guacamole_entity (name, type)
VALUES ('<your Pocket ID username>', 'USER');

-- The column is required; a random value means the account signs in through Pocket ID only.
INSERT INTO guacamole_user (entity_id, password_hash, password_date)
SELECT entity_id, sha256(gen_random_uuid()::text::bytea), CURRENT_TIMESTAMP
FROM guacamole_entity
WHERE name = '<your Pocket ID username>' AND type = 'USER';

INSERT INTO guacamole_system_permission (entity_id, permission)
SELECT entity_id, unnest(enum_range(NULL::guacamole_system_permission_type))
FROM guacamole_entity
WHERE name = '<your Pocket ID username>' AND type = 'USER';

COMMIT;
```

Create all other users and connections in the web interface.

## References

- `kubernetes/apps/default/guacamole/app/helmrelease.yaml`, the init containers.
- `kubernetes/apps/database/cloudnative-pg/tenants/guacamole.yaml`, the role and database.
- [Guacamole manual: database authentication](https://guacamole.apache.org/doc/gug/jdbc-auth.html)
