# Security policy

## Reporting a vulnerability

Please report security problems privately through GitHub's
[private vulnerability reporting](https://github.com/carlos-sarmiento/domovoy/security/advisories/new)
for this repository. Do not open a public issue for a vulnerability.

Include the Domovoy version, the relevant part of your configuration (with
secrets removed), and steps to reproduce. You should get a first answer within
a week.

## Supported versions

Only the latest release receives security fixes.

## Deployment notes

Domovoy's web API can run apps' webhooks, restart and reload apps, and read
logs. Keep `webapi.auth_token` set and the authentication defaults on, and do
not expose the web API port to untrusted networks.

Releases up to 0.12.1 served a read-only `/graphql` endpoint without
authentication on all interfaces (`0.0.0.0:8081`). It listed app names,
classes, module file paths, status and registered callbacks, and had no
mutations. From 0.14 the web API binds to `127.0.0.1` by default and
`/graphql` requires `webapi.auth_token`. If you ran 0.12.1 or earlier with
that port reachable from other machines, upgrade.
