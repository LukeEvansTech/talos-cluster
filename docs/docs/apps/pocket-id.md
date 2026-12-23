# Pocket ID

Pocket ID is the cluster's OIDC identity provider (`kubernetes/apps/security/pocket-id`). Other
apps authenticate against it as OIDC clients.

## Email verification

Until #3990, the manifest set `EMAILS_VERIFIED: "true"` unconditionally. Pocket ID writes that flag
whenever a user signs up or edits their own email address, and stamps it straight into the
`email_verified` OIDC claim with no proof the user controls the address. `AllowOwnAccountEdit`
defaults to true and this cluster does not override it, so any signed-in user could type any
address into their own profile and have Pocket ID assert it as verified to every relying party.

The fix dropped `EMAILS_VERIFIED` and set `EMAIL_VERIFICATION_ENABLED: "true"` instead, a separate
setting that also defaults to false. Pocket ID v2.19.0 renamed it to `EMAIL_VERIFICATION`
(`disabled`, `optional` or `required`); the manifest now sets `optional`, the same behaviour, since the
old name is only honoured by a shim due to go in v3. It gates the real "verify your email" flow: Pocket ID sends a
confirmation link and only claims `email_verified: true` once the user completes it. Both settings
matter independently. Enabling verification without dropping the old flag would have left the old
flag in place, and dropping the old flag without enabling verification would leave every new or
changed address permanently unverified with no prompt to fix it. The change was not a lockout
risk: `EmailVerified` only feeds the OIDC claim and was never used to gate login, and since the
flag is written only at signup or on an email change, existing rows were untouched.

## GeoLite2 cache

Since v3 the database lives at the default `/app/cache/GeoLite2-City.mmdb`. `/app/cache` is an
`emptyDir` capped at 512Mi, not the VolSync-backed PVC at `/app/data`. Pocket ID downloads the
GeoLite2-City database on start if it is missing and refreshes it every 14 days, writing a temp
file and renaming it into place in the same directory. The database is a rebuildable copy of a
public MaxMind artifact rather than state, so it follows the same rule as this cluster's other
rebuildable caches (tracearr's poster cache, #4561): keep it off the backed-up PVC.

## Putting an app behind Pocket ID

The `pocket-id` component (`kubernetes/components/pocket-id`) signs people in at the gateway, so
the app itself needs no login code. It adds an Envoy Gateway `SecurityPolicy` with OIDC on the
HTTPRoute named `${APP}`: a browser with no session is sent to `https://id.${SECRET_DOMAIN}`, comes
back to `/oauth2/callback`, and gets a cookie for that app's host. `/oauth2/logout` clears it. The
Pocket ID session itself lasts 30 days (`SESSION_DURATION`), so after the first sign-in each further
app costs one redirect and no prompt.

To put an app behind it:

1. Create a Pocket ID OIDC client whose ID is the app name, with the callback URL
   `https://<app>.${SECRET_DOMAIN}/oauth2/callback`, PKCE on, consent skipped and access restricted
   to one access tier (below). Create a client secret and store it as `POCKET_ID_CLIENT_SECRET` in
   a 1Password item of its own, `<app>-pocket-id` (`Talos` vault).
2. Add `../../../../components/pocket-id` to `components` in the app's `ks.yaml`.
3. Keep the route that serves the browser named `${APP}`. A HelmRelease with more than one route
   names them `<app>-<key>`, so set `forceRename: "{{ .Release.Name }}"` on `route.app`.
4. Give any path that must work without a browser session its own route on the same host,
   with `PathPrefix` rules: API clients with their own keys, webhooks, images a mail client
   loads. The policy only targets `${APP}`, and the gateway sends each request to the longest
   matching prefix across both routes.
5. The component sets the route's Gatus check to expect the 302 to Pocket ID, which proves the
   gateway and sign-in path but not the app. To check the app too, annotate its Service with
   `gatus.home-operations.com/enabled: "true"` and an endpoint named `<app>-service` (the sidecar
   names a Service's endpoint after it, which would collide with the route's).

The policy covers traffic through the gateway only. A pod that can reach the Service skips it, so
this relies on the namespace's network policies admitting ingress from `network` and the
namespace itself, as `custom` does.

Network policies do not cover a second pod interface (Multus). An app that has one listens on
`status.podIP` only, as zigbee2mqtt does. That closes the second address, but a device on that network
could still route to the pod address, so the app also keeps a password of its own.

## Access tiers

Pocket ID groups describe what a member is trusted with, not which app they use, and every OIDC
client is restricted to exactly one of them. No client is open to every user, so a new account
reaches nothing until it joins a group. Pocket ID has no nested groups, so the owner is a member of
all three.

| Group | Trusted with | Notes |
| --- | --- | --- |
| `infra` | Anything that can reach or change the estate | Clients require re-authentication |
| `personal` | The owner's private data | |
| `household` | What other household members share | |

If an app maps groups onto its own roles, those groups are named after the app
(`paperless-admins`), not added as tiers.

An app whose iPhone client calls the API through the same route adds the `pocket-id-phone`
component after `pocket-id`. The phone app signs in to Pocket ID as its own public client,
`<app>-ios`, restricted to the same tier, and sends the token it gets; the gateway accepts that
token in place of the browser sign-in and refuses a token issued to any other client. A TV client,
or any other that cannot sign in this way, still cannot sit behind the gateway redirect; such an
app keeps its own OIDC login, restricted to a tier in the same way.

The same component lets a program read an app's API. A program has its own confidential Pocket ID
client with no callback, named `agent-<who>`; it swaps the client's secret for a one-hour token
(client credentials) and sends that. The gateway accepts the token on `GET` and refuses any
request from it that changes state. The component lists the accepted program clients.
`agent-bellhop`, which gathers every app's alerts, may read `/api/v1/notifications` and nothing else.

An app that keeps something per person adds the `pocket-id-person` component after
`pocket-id-phone`. The gateway then sends the signed-in account's Pocket ID user ID in
`X-Signed-In-Account`, for a browser and the phone app alike, and drops any copy the caller sent. A
program's ID is `client-<client ID>`. The app decides who each ID is: Acreage reads
`ACREAGE_PEOPLE` and refuses an ID that is not on it, so list the programs too.

VictoriaLogs, Prometheus and Alertmanager accept one program client of their own, `agent-monitoring`,
which no other app accepts. It reads those three and nothing else, so a scheduled run that only
checks on the cluster holds no key to the apps.

An app that a program should also write to adds the `pocket-id-agent-writes` component after
`pocket-id-phone` to remove that refusal for the whole app (`agent-bellhop` stays held to its one address). Sleeper instead limits the refusal
to bid decisions on `/snipes` and `/api/v1/snipes`. A program can still record grading submissions.

## One login per app

A person signs in once per app. Which sign-in that is depends on the app:

- **No login of its own** (kopia, cupdate): the gateway component is the sign-in.
- **Its own login, with OIDC support** (termix, filebrowser): the app signs in against Pocket ID
  itself and the gateway component is left off. The client keeps the app's name and tier, with
  the app's callback (termix `/plugin-api/sso/callback`, filebrowser `/api/auth/oidc/callback`),
  and the app reads the secret from the same `<app>-pocket-id` item through its own
  ExternalSecret. Filebrowser sends no PKCE challenge, so its client has PKCE off; change that
  before the cutover or Pocket ID rejects every sign-in. Filebrowser creates a new user on the
  first OIDC sign-in and refuses one whose username matches an existing password user, so check
  for a clash first. termix links an existing account to SSO instead, so it keeps the gateway and
  its password login until the owner has linked theirs, then loses both in one change.
  Pinchflat (the NGX fork) has no login until its `OIDC_*` variables are set. They cover the web
  pages. The management API then refuses every call until `BASIC_AUTH_USERNAME` and
  `BASIC_AUTH_PASSWORD` are set too. Some paths need no sign-in: `/api/spec` is public,
  `/api/share/intake` takes a share token, the OPML list takes its route token, and podcast feeds
  and media streams open to anyone holding the item's UUID.
  The login pages of Open WebUI, RomM, Miniflux and Audiobookshelf offer Pocket ID only.
  To link an Open WebUI account by email address, turn on `OAUTH_MERGE_ACCOUNTS_BY_EMAIL` for one
  sign-in and remove it again, because it does not check that the address is verified.
  `ENABLE_PASSWORD_AUTH: "false"` makes the server refuse passwords; the form itself is hidden by
  `ui.enable_login_form` in the `config` table, which overrides the environment. RomM refuses to link an account that has a password: set `oidc_issuer`
  and `oidc_sub` (the Pocket ID user's ID) on its row in the `users` table once. It then replaces
  the account's email address with the one from Pocket ID at every sign-in. `DISABLE_USERPASS_LOGIN`
  only hides the form: RomM's API still accepts the password, and its API tokens are unaffected.
  Miniflux also creates no account. Link an existing one by setting `openid_connect_id` (the Pocket
  ID user's ID) on its row in the `users` table.
  `DISABLE_LOCAL_AUTH` refuses the password on the web and in the API, so API clients need an API key.
  Actual had no password set, so Pocket ID is its only login. If its very first start cannot reach
  Pocket ID, anyone can still set a password: check that `/account/needs-bootstrap` answers
  `"bootstrapped":true`, and restart the pod if not. The first person to sign in becomes
  the owner, and it refuses anyone else until the owner adds them.
  Audiobookshelf reads no OpenID setting from the environment. The client, its secret and the
  endpoints are in the `server-settings` row of its own database, so a new client secret has to be
  entered in the app. The account is linked by `authOpenIDSub` in the user's `extraData`. The phone
  app signs in through the second callback, `/auth/openid/mobile-redirect`. Password login is off
  because `authActiveAuthMethods` in that row holds only `openid`; to get back in without Pocket
  ID, add `local` to it and restart the pod.
- **Its own login that can be switched off** (backrest): switch it off and keep the gateway.
  Backrest's config is seeded with auth disabled on each start.
- **Its own login that can neither use Pocket ID nor be switched off** (certwarden): keep both
  until the app can. CertWarden's OIDC requires a custom scope that Pocket ID grants only to
  requests carrying an RFC 8707 `resource` parameter, which CertWarden does not send.

## References

- `kubernetes/apps/security/pocket-id/app/helmrelease.yaml`, the email verification and GeoLite2
  settings.
- [#3990](https://github.com/LukeEvansTech/talos-cluster/pull/3990), the email verification fix.
- [#4562](https://github.com/LukeEvansTech/talos-cluster/pull/4562), enabling GeoLite2 geolocation.
- `kubernetes/components/pocket-id`, the gateway sign-in component; `sakuga` is its first consumer.
