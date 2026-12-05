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
| `ADDITIONAL_DOMAINS` | No | A space-separated list of additional domains to proxy to (e.g., API endpoints, CDN domains, auth servers) required by the main site. Each entry **must include the scheme** (`http://` or `https://`) and can optionally specify a port (e.g., `https://api.asriyan.me` or `http://xftp.example.com:8080`). |

*Also you can replace `my-website` with your preferred project name. It will be used as the container name prefix.*

Each mirrored domain gets its own listening port (`TARGET_DOMAIN` on 80, each `ADDITIONAL_DOMAINS` entry on 81, 82, ...). Responses are cached by Nginx (`proxy_cache`, 100MB, entries expire after 10 minutes) to reduce load and request rate on the origin servers. Nginx also rewrites occurrences of the real domain (with or without scheme, including bare `"host"`/`"host:port"` strings found in API/JSON responses) to point back to the mirror, and does the same for redirects (`Location` headers) to any of the mirrored domains, so clients don't leak or connect directly to the original clearnet addresses. Cookies set by the origins are made usable on the plain-http mirror: their `Domain` is rewritten to the mirror host, the `Secure` flag is dropped and `SameSite` is set to `Lax` (otherwise browsers silently discard them and logins don't stick).

### 3. Register in Alfis DNS (optional)
1. Open your [Alfis GUI](https://alfis.name).
2. Mine a new key if you haven't done it before
3. Register your target .ygg domain.
4. Create an AAAA record pointing to the IPv6 address obtained in Step 1.

## 🧪 Tests
End-to-end tests ([`tests/e2e.py`](tests/e2e.py), run by the [e2e workflow](.github/workflows/e2e.yml) on every push and pull request) bring up `docker-compose.yml` against a mock origin ([`tests/origin/server.py`](tests/origin/server.py), serving `site.test`, `api.test:8443` and `cdn.test:8080`):

- **`mirror`**: the mirror peers with a Yggdrasil node started on the test host, and every request goes over Yggdrasil, as a visitor's would. Checks routing (Host, SNI) of every domain, link rewriting, redirects, caching (per domain and cookie, no caching of `Set-Cookie` responses), cookie rewriting (`Domain`, `Secure`, `SameSite`), large upstream headers, the page in headless Chromium (every resource loads through the mirror) and the `YGG_NODE_NAME` published in NodeInfo.
- **`config`**: missing required variables, domains without a scheme, and the generated Yggdrasil and Nginx configs of a minimal setup.

Run locally (needs Docker, [`yggdrasil`/`yggdrasilctl`](https://github.com/yggdrasil-network/yggdrasil-go/releases), `openssl`; for `mirror` also root or passwordless sudo, IPv6 and Playwright):
```bash
pip install -r tests/requirements.txt && python -m playwright install chromium
python3 tests/e2e.py --scenario mirror   # or: --scenario config
```
Logs of every container and a screenshot go to `--artifacts` (default: `<workdir>/artifacts`); `--keep` leaves the deployment running for debugging.
