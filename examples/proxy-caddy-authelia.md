# `proxy-header` with Caddy and Authelia

Caddy asks Authelia whether the visitor is signed in. Only when Authelia says yes does Caddy
forward the request to the collector, adding a header that carries a secret. The collector
accepts a request only when that header carries the secret.

**The proxy must remove that header from incoming requests.** Here Caddy does it in two ways:
`request_header -X-Birdfy-Auth` strips any value a visitor sent, and `header_up` then sets the
header after Authelia has approved. Keep both lines.

## Settings

Make a long random secret, for example with `openssl rand -hex 32`. Use the same value in
both places.

```
BIRDFY_COLLECTOR_PAGE_ACCESS=proxy-header
BIRDFY_COLLECTOR_PROXY_HEADER_NAME=X-Birdfy-Auth
BIRDFY_COLLECTOR_PROXY_HEADER_VALUE=<the secret>
BIRDFY_COLLECTOR_PAGE_ORIGIN=https://birdfy.example.com
```

If Caddy runs on the same machine, leave `listen_address` unset: the program then listens on
`127.0.0.1` only. If Caddy is on another machine, set `BIRDFY_COLLECTOR_LISTEN_ADDRESS` to
the collector's own address (for example `192.0.2.10`) and let only Caddy's address reach port 8099
in your firewall. Anything else that can reach the port can send the header itself.

## Caddyfile

Give Caddy the same secret as the environment variable `BIRDFY_PROXY_SECRET`.

```
birdfy.example.com {
	request_header -X-Birdfy-Auth

	forward_auth authelia.example.com:9091 {
		uri /api/authz/forward-auth
		copy_headers Remote-User Remote-Groups
	}

	reverse_proxy 192.0.2.10:8099 {
		header_up X-Birdfy-Auth {env.BIRDFY_PROXY_SECRET}
	}
}
```

Adjust the Authelia address, and its access-control rules so that only the people who may
read the page can sign in to `birdfy.example.com`.

## Check it

Send the header yourself without signing in. You must not get the page:

```
curl -s -o /dev/null -w '%{http_code}\n' \
  -H 'X-Birdfy-Auth: guess' https://birdfy.example.com/
```

Authelia should answer with a redirect to its sign-in page, not `200`.
