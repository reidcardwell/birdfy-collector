# `proxy-header` with Tailscale Serve

Tailscale Serve publishes the page at a name on your tailnet and, for requests from a signed-in
tailnet user, adds the header `Tailscale-User-Login` holding that user's login. The collector
accepts a request only when the header carries the value you chose.

**The proxy must remove that header from incoming requests.** Serve sets the identity headers
itself, replacing any value a client sent, but do not take that on trust: run the check at the
end. Do not use Tailscale Funnel with this setup; Funnel is the public internet.

## Settings

The page value must be one login. Use the login of the person who may read the page.

```
BIRDFY_COLLECTOR_PAGE_ACCESS=proxy-header
BIRDFY_COLLECTOR_PROXY_HEADER_NAME=Tailscale-User-Login
BIRDFY_COLLECTOR_PROXY_HEADER_VALUE=reader@example.com
BIRDFY_COLLECTOR_PAGE_ORIGIN=https://feeder-host.example.ts.net:8444
BIRDFY_COLLECTOR_LISTEN_PORT=8791
```

`listen_address` is not set, so the program listens on `127.0.0.1` only. Leave it that way:
anything that can reach the port directly can send the header itself.

## Publish the page

```
tailscale serve --bg --https=8444 http://127.0.0.1:8791
```

The page is then at `https://feeder-host.example.ts.net:8444` for people on your tailnet.
Use another HTTPS port than 443 if something else already uses it. To stop publishing it:
`tailscale serve --https=8444 off`.

## Check it

From a device signed in to Tailscale as a login **other than** `reader@example.com`, send the
allowed login in the header yourself. You must get `403`, because Serve replaces your header with
your real login:

```
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'Tailscale-User-Login: reader@example.com' \
  https://feeder-host.example.ts.net:8444/
```

If this prints `200`, the header you sent got through. Stop and fix the proxy before using the page.
