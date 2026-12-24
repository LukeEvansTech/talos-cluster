# Networking

## CNI: Cilium

Pod networking is Cilium. Pod and service CIDRs are the standard cluster-internal ranges and are not
sensitive. Network policy is enforced with `CiliumNetworkPolicy` (mind the gotchas around empty
rules, `ingressDeny`, and egress-to-world).
Every namespace is default-deny for ingress; a missing allow shows up as a timeout, not a refusal.
World ingress reaches only the pods behind LoadBalancer services, so a new LoadBalancer needs its
own `allow-world-ingress` rule in that namespace's `netpol.yaml`. Stage new or widened policies with
`enableDefaultDeny: {ingress: false}` and enforce in a follow-up PR ([KB-209](../troubleshooting/kb/209-netpol-enforcement-before-clusterwide-allow.md)),
and verify with `just kube hubble-drops` and `just kube lb-probe`.

## Ingress: Envoy Gateway (Gateway API)

Ingress is Envoy Gateway using the Gateway API (`HTTPRoute`), not classic Ingress. Three Gateways
exist in the `network` namespace, addressed by role rather than by IP here:

- **`envoy-internal`** (LAN-only),
- **`envoy-external`** (reachable via the Cloudflare tunnel), and
- **`envoy-household`** (LAN-only, for the few apps shared with the household).

A tailnet rule can only name an address and a port, so an invited user is given the address of
`envoy-household` and cannot reach any other app. To share an app, add `envoy-household` to its
`parentRefs` beside `envoy-internal` and its name to the hostname annotation on `envoy-household`. Once
that is live, annotate the route `external-dns.alpha.kubernetes.io/controller: none` in a second
merge: in one merge the record can be deleted before the new one is made.

Most apps declare an inline `route:` in their HelmRelease values targeting `envoy-internal` or `envoy-external`.
Every route uses a single hostname, `${APP}.${SECRET_DOMAIN}`, whichever Gateway it attaches to:
internal-only vs public exposure is decided by the Gateway, not by the domain. Routes do not carry
`${SECRET_INTERNAL_DOMAIN}` aliases: an alias resolves to the same Gateway as the primary hostname,
so it buys no extra restriction, and each one still costs an OPNsense host-override record, so keep
aliases purposeful (see [Split DNS](split-dns.md)). "Available under `${SECRET_DOMAIN}`" for a home app
usually means internal DNS on `envoy-internal`, not public exposure.

## DNS

- **Internal**: external-dns publishes records to the on-prem firewall's resolver.
- **External**: Cloudflare DNS plus a `cloudflared` tunnel for the handful of publicly-exposed apps.

See [Split DNS](split-dns.md) for how the internal and external views are kept separate, and the
[Envoy Gateway migration](../migrations/envoy-gateway.md) for how ingress reached its current shape.

## TLS

cert-manager issues a single wildcard certificate (`*.${SECRET_DOMAIN}`) via Let's Encrypt ACME,
and every Gateway serves it. The wildcard entry is visible in certificate-transparency logs (which is
why the domain itself is not treated as secret), but individual app subdomains are not enumerated
there, and internal hostnames are kept out of Git.
