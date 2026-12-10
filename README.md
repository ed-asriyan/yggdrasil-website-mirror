# 🪞 Yggdrasil Website Mirror
A zero-friction, declarative Docker Compose setup to mirror standard HTTPS clearnet website to the Yggdrasil network for Alfis DNS.

No manual configuration files required. It spins up an Yggdrasil node and an Nginx reverse proxy sharing the same network namespace, handling SNI and Host headers automatically.

## 🚀 Quick Start
### 1. Generate an Yggdrasil Private Key
You need a static private key so your node's IPv6 address remains constant across reboots. Generate one instantly with this one-liner:

```bash
docker run --rm --entrypoint sh ghcr.io/yggdrasil-network/yggdrasil-go:latest -c 'yggdrasil -genconf > /tmp/c.conf && grep PrivateKey /tmp/c.conf && yggdrasil -useconffile /tmp/c.conf -address'
```

Save the generated private key and IP address, you will need it in the next steps.

### 2. Run the Mirror
You don't need to clone this repository. Run the setup directly using the raw Compose file:
```bash
YGG_PRIV_KEY="<YOUR_GENERATED_PRIVATE_KEY>" \
YGG_PEERS="tcp://1.2.3.4:12345 tls://5.6.7.8:9012" \
TARGET_DOMAIN="https://asriyan.me" \
ADDITIONAL_DOMAINS="https://api.asriyan.me https://cdn.asriyan.me" \
docker compose -p my-website -f <(curl -fsSL https://raw.githubusercontent.com/ed-asriyan/yggdrasil-website-mirror/master/docker-compose.yml) up -d
```

| Variable | Required | Description |
| -------- | -------- | ----------- |
| `YGG_PRIV_KEY` | Yes | Your Yggdrasil private key. |
| `TARGET_DOMAIN` | Yes | The clearnet domain to proxy to. Must include the scheme (e.g., `https://asriyan.me` or `http://example.com:8080`). |
| `YGG_PEERS` | Yes | A space-separated list of Yggdrasil peers. *Find active public peers at [Yggdrasil Public Peers](https://publicpeers.neilalexander.dev).* |
| `YGG_NODE_NAME` | No | Human-readable node name, published in the Yggdrasil [NodeInfo](https://yggdrasil-network.github.io/configurationref.html) (`name` key). Network maps and crawlers show it instead of just the public key/IPv6. Not set by default. |
| `ADDITIONAL_DOMAINS` | No | A space-separated list of additional domains to proxy to (e.g., API endpoints, CDN domains, auth servers) required by the main site. Each entry **must include the scheme** (`http://` or `https://`) and is either an exact domain, optionally with a port (e.g., `https://api.asriyan.me` or `http://xftp.example.com:8080`), or a regular expression matching a whole family of hosts, written as `~` followed by the regex in place of the host (e.g., `https://~[a-z0-9-]+\.cdn2go\.net`). See [Dynamic domains (regex)](#-dynamic-domains-regex). |
| `DYNAMIC_PORTS_START` | No | First port of the pool that hosts matched by regex entries of `ADDITIONAL_DOMAINS` get their ports from. Default: `10000`. |
| `DYNAMIC_PORTS_END` | No | Last port (inclusive) of that pool. Default: `11023` (1024 ports). |
| `DYNAMIC_PORT_TTL` | No | Seconds after which an unused dynamic port is released and can be given to another host. Default: `2592000` (30 days). |

*Also you can replace `my-website` with your preferred project name. It will be used as the container name prefix.*

Each mirrored domain gets its own listening port (`TARGET_DOMAIN` on 80, each exact `ADDITIONAL_DOMAINS` entry on 81, 82, ..., hosts matched by regex entries on ports from the dynamic pool). Responses are cached by Nginx (`proxy_cache`, 100MB, entries expire after 10 minutes) to reduce load and request rate on the origin servers. Nginx also rewrites occurrences of the real domain (with or without scheme, including bare `"host"`/`"host:port"` strings found in API/JSON responses) to point back to the mirror, and does the same for redirects (`Location` headers) to any of the mirrored domains, so clients don't leak or connect directly to the original clearnet addresses. Cookies set by the origins are made usable on the plain-http mirror: their `Domain` is rewritten to the mirror host, the `Secure` flag is dropped and `SameSite` is set to `Lax` (otherwise browsers silently discard them and logins don't stick).

### 3. Register in Alfis DNS (optional)
1. Open your [Alfis GUI](https://alfis.name).
2. Mine a new key if you haven't done it before
3. Register your target .ygg domain.
4. Create an AAAA record pointing to the IPv6 address obtained in Step 1.

## 🔀 Dynamic domains (regex)
Some sites load resources from hosts that can't be listed in advance: per-region or per-shard CDN subdomains, per-user subdomains and so on. For them, put a regex entry into `ADDITIONAL_DOMAINS` (`~` followed by the regex in place of the host):

```bash
ADDITIONAL_DOMAINS="https://api.asriyan.me https://~[a-z0-9-]+\.cdn2go\.net http://~(.+\.)?static\.example\.com"
```

- The regex (JavaScript syntax) is matched against the **whole host name**, case-insensitively: it is anchored implicitly, so don't add `^`/`$` (`$` would also be interpolated by Compose in `.env` files). Entries are space-separated, so the regex can't contain spaces.
- The port is not part of the regex: a matched host is mirrored with the port from the URL it was found in, or with the default port of the entry's scheme.
- The entry's scheme is the one used to connect to the matched hosts; links to them are rewritten whether they use `http://` or `https://`, as for exact entries.
- A host is checked against the regexes where it looks like a link: after `//` (`\/\/` in JSON), a quote or `/`, e.g. `https://a.example.com/x`, `//a.example.com`, `"a.example.com:8443"`. A bare host in plain text (`see a.example.com`) is left as it is.
- Exact entries win: a host listed exactly keeps its fixed port even if a regex matches it too. `TARGET_DOMAIN` is always exact.
- The proxy refuses to start if a regex is empty, `DYNAMIC_PORTS_START`/`DYNAMIC_PORTS_END` is not a port number (1–65535), the start is greater than the end, the pool overlaps port 80 or the fixed ports, or `DYNAMIC_PORT_TTL` is not a positive number of seconds.

How it works:

- A matched host gets a free port from the pool (`DYNAMIC_PORTS_START`–`DYNAMIC_PORTS_END`) the first time a response going through the mirror mentions it, in the body or in a `Location` redirect. The mention is rewritten to `http://<mirror>:<port>`, the same way as for exact domains, and requests to that port are proxied to the host. A request to a pool port with no host assigned returns `404`.
- Assignments are global (every visitor gets the same host on the same port) and are stored in the `proxy-state` volume, so they survive restarts. `docker compose down -v` resets them.
- A port is released after `DYNAMIC_PORT_TTL` seconds without use. Use is a request to the port or a response mentioning its host, including responses served from the Nginx cache. A host that shows up again gets its previous port back if that port is still free; otherwise released ports are reused, the one released longest ago first.
- Responses that get rewritten have their `Cache-Control` `max-age` capped at `DYNAMIC_PORT_TTL`, so browsers don't keep pages pointing to released ports.
- When the pool is exhausted, newly seen hosts are left as they are (the browser would load them from the clearnet directly) and a warning is logged. Widen the pool if that happens.

Trade-offs:

- With at least one regex entry, responses are rewritten by an [njs](https://nginx.org/en/docs/njs/) script instead of Nginx `sub_filter`, and each response is **buffered in full** before it is rewritten and sent: large text responses reach the browser later and take memory while being processed. Media and binary responses (images other than SVG, audio, video, fonts, archives, PDF, WebAssembly, `application/octet-stream`) and server-sent events (`text/event-stream`) are passed through unchanged and unbuffered, and bodies larger than 16 MB are sent as they are, unrewritten. Without regex entries nothing changes.
- A browser origin is scheme + host + **port**: when a released port is given to another host, that host inherits the browser-side storage (localStorage, IndexedDB, Service Workers) the previous one left in browsers that visited it. Keep `DYNAMIC_PORT_TTL` well above how long visitors keep pages open.
- Every pool port is a listening socket inside the container, about 4 KB of kernel memory each (~4 MB for the default 1024 ports). The ports live in the container's own network namespace, so mirrors running side by side on one machine don't conflict, and nothing is exposed on the host. Keep the pool clear of port 80 and of the fixed ports (81, 82, ...), and preferably out of the Linux ephemeral port range (`32768`–`60999` by default) used for outgoing connections.

## 🧪 Tests
End-to-end tests ([`tests/e2e.py`](tests/e2e.py), run by the [e2e workflow](.github/workflows/e2e.yml) on every push and pull request) bring up `docker-compose.yml` against a mock origin ([`tests/origin/server.py`](tests/origin/server.py), serving `site.test`, `api.test:8443`, `cdn.test:8080` and the hosts matched by the regex entries of the `dynamic` scenario):

- **`mirror`**: the mirror peers with a Yggdrasil node started on the test host, and every request goes over Yggdrasil, as a visitor's would. Checks routing (Host, SNI) of every domain, link rewriting, redirects, caching (per domain and cookie, no caching of `Set-Cookie` responses), cookie rewriting (`Domain`, `Secure`, `SameSite`), large upstream headers, the page in headless Chromium (every resource loads through the mirror) and the `YGG_NODE_NAME` published in NodeInfo.
- **`dynamic`**: regex entries of `ADDITIONAL_DOMAINS`, over Yggdrasil as in `mirror`, on three deployments (default pool and TTL; a two-port pool; a two-port pool with a 10-second TTL). Checks the rewriting of matched hosts in every form (and of nothing else, as the regex is anchored) to pool ports that reach them, exact entries winning over regexes, redirects, one port per host for every visitor and under concurrent first requests, cache HITs, `Cache-Control` capped at the TTL, binary bodies and server-sent events passed through (events unbuffered), the page in headless Chromium, assignments surviving a recreated proxy container, `404` on unassigned pool ports, pool exhaustion, and the release and reuse of ports after the TTL.
- **`config`**: missing required variables, domains without a scheme, invalid dynamic pool settings, the generated Yggdrasil and Nginx configs of a minimal setup, and the ports Nginx listens on with regex entries.

Run locally (needs Docker, [`yggdrasil`/`yggdrasilctl`](https://github.com/yggdrasil-network/yggdrasil-go/releases), `openssl`; for `mirror` and `dynamic` also root or passwordless sudo, IPv6 and Playwright):
```bash
pip install -r tests/requirements.txt && python -m playwright install chromium
python3 tests/e2e.py --scenario mirror   # or: --scenario dynamic, --scenario config
```
Logs of every container and a screenshot go to `--artifacts` (default: `<workdir>/artifacts`); `--keep` leaves the deployment running for debugging.
