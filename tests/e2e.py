#!/usr/bin/env python3
"""End-to-end test of docker-compose.yml.

Brings up docker-compose.yml together with tests/compose.ci.yml (a mock origin,
tests/origin/server.py, serving site.test, api.test and cdn.test) and checks
the result.

Scenario `mirror`: the mirror peers with a Yggdrasil node started on the test
host, and every request goes over Yggdrasil to http://[<mirror address>]:<port>,
as a real visitor's would. Checks, in parallel:

  * routing: each port reaches its domain, with the right Host and SNI;
  * link rewriting: no real address is left in response bodies;
  * redirects to any mirrored domain stay on the mirror;
  * caching: HIT on repeat, keyed by cookie and domain, Set-Cookie responses
    not cached;
  * response headers larger than nginx's default buffers;
  * the page in headless Chromium: every resource loads through the mirror;
  * YGG_NODE_NAME is published in NodeInfo.

Scenario `dynamic`: regex entries of ADDITIONAL_DOMAINS (hosts mirrored on
ports of the dynamic pool), over Yggdrasil like `mirror`, with three
deployments: the main one (default pool and TTL, exact and regex entries side
by side), one with a two-port pool (exhaustion) and one with a two-port pool
and a 10-second DYNAMIC_PORT_TTL (release and reuse of ports). Checks:

  * every way a matched host can appear in a body is rewritten to a pool port,
    hosts that don't match the (anchored) regex are left alone, exact entries
    keep their fixed ports, and each pool port reaches its host;
  * redirects to matched hosts; one port per host for every visitor, also
    under concurrent first requests; cache HITs rewritten with the same ports;
  * Cache-Control max-age capped at the TTL; binary bodies and server-sent
    events passed through unchanged, events without being buffered;
  * exact domains are still rewritten as by `mirror`; the page in headless
    Chromium; assignments survive recreating the proxy container;
  * 404 on pool ports with no host; pool exhaustion leaves hosts unrewritten
    and logs a warning; ports are released after the TTL without use (requests
    and mentions, cached or not, count as use), a returning host gets its
    previous port back if it is free.

Scenario `config`: configuration handling, no Yggdrasil connectivity needed:
missing required variables, domains without a scheme, invalid dynamic pool
settings, a minimal setup (TARGET_DOMAIN only) with the generated Yggdrasil and
nginx configs, and the ports nginx listens on with regex entries.

Requirements on the host: docker compose, yggdrasil, openssl; for `mirror` and
`dynamic` also Python Playwright with Chromium, root (or passwordless sudo) and
IPv6.

Usage:
  tests/e2e.py --scenario mirror
  tests/e2e.py --scenario dynamic
  tests/e2e.py --scenario config --artifacts out/
"""

from __future__ import annotations

import argparse
import concurrent.futures
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlencode, urlsplit

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"
COMPOSE_FILES = [REPO / "docker-compose.yml", TESTS / "compose.ci.yml"]
YGG_LISTEN_PORT = 12345

TARGET_DOMAIN = "https://site.test"
ADDITIONAL_DOMAINS = "https://api.test:8443 http://cdn.test:8080"
# Characters the compose entrypoint has to escape for JSON and for sed.
NODE_NAME = 'e2e "mirror" \\ a&b|c ёлка'


@dataclass(frozen=True)
class Upstream:
    mirror_port: int  # port the mirror listens on
    scheme: str
    host: str
    port: int


# TARGET_DOMAIN on 80, ADDITIONAL_DOMAINS on 81, 82
UPSTREAMS = [
    Upstream(80, "https", "site.test", 443),
    Upstream(81, "https", "api.test", 8443),
    Upstream(82, "http", "cdn.test", 8080),
]
LEAK_RE = re.compile(r"(site|api|cdn)\.test")

# --- scenario `dynamic` settings ---
# Regex entries: *.dyn.test (one label) over https, cdn2.test and its subdomains over http.
DYN_REGEX_ENTRIES = r"https://~[a-z0-9]+\.dyn\.test http://~(.+\.)?cdn2\.test"
# pinned.dyn.test matches the regex too, but is listed exactly: it keeps fixed port 83.
DYN_ADDITIONAL_DOMAINS = f"{ADDITIONAL_DOMAINS} https://pinned.dyn.test {DYN_REGEX_ENTRIES}"
DYN_UPSTREAMS = [*UPSTREAMS, Upstream(83, "https", "pinned.dyn.test", 443)]
DYN_POOL_DEFAULT = range(10000, 11024)  # DYNAMIC_PORTS_START/END defaults
DYN_TTL_DEFAULT = 2592000
DYN_SMALL_POOL = range(10000, 10002)  # deployments testing exhaustion and the TTL
DYN_SHORT_TTL = 10
DYN_ENV_VARS = ("DYNAMIC_PORTS_START", "DYNAMIC_PORTS_END", "DYNAMIC_PORT_TTL")
REGEX_ENTRY = r"https://~[a-z0-9]+\.dyn\.test"  # scenario `config`

# What each line of DYN_LINKS (tests/origin/server.py) must become. {M} is the mirror host,
# {host:port} the pool port assigned to that upstream (the same everywhere it appears).
DYN_LINKS_EXPECTED = [
    ("https://a.dyn.test/p", "http://{M}:{a.dyn.test:443}/p"),
    # either scheme in the link; the entry's scheme (https) is used upstream
    ("http://a.dyn.test/p", "http://{M}:{a.dyn.test:443}/p"),
    # the port is taken from the link: another upstream, another pool port
    ("https://a.dyn.test:8443/p", "http://{M}:{a.dyn.test:8443}/p"),
    ("//a.dyn.test/p", "//{M}:{a.dyn.test:443}/p"),
    ('"a.dyn.test"', '"{M}:{a.dyn.test:443}"'),
    ('"a.dyn.test:8443"', '"{M}:{a.dyn.test:8443}"'),
    # hosts are matched case-insensitively
    ("https://UPPER.DYN.TEST/p", "http://{M}:{upper.dyn.test:443}/p"),
    ("http://s1.cdn2.test/p", "http://{M}:{s1.cdn2.test:80}/p"),
    ("https://s1.cdn2.test:8080/p", "http://{M}:{s1.cdn2.test:8080}/p"),
    ("http://cdn2.test/p", "http://{M}:{cdn2.test:80}/p"),
    # exact entries win over regex entries
    ("https://pinned.dyn.test/p", "http://{M}:83/p"),
    ('"pinned.dyn.test"', '"{M}:83"'),
    # exact domains are still rewritten next to regex entries
    ("https://site.test/p", "http://{M}/p"),
    ("https://api.test:8443/p", "http://{M}:81/p"),
    ('"cdn.test:8080"', '"{M}:82"'),
    # the regex must match the whole host: none of these does
    ("https://x.y.dyn.test/p", "https://x.y.dyn.test/p"),
    ("https://a.dyn.test.evil.test/p", "https://a.dyn.test.evil.test/p"),
    ("https://xdyn.test/p", "https://xdyn.test/p"),
    ("https://xcdn2.test/p", "https://xcdn2.test/p"),
    ("https://other.test/p", "https://other.test/p"),
]
# Content types passed through without rewriting (README: "Media and binary responses").
DYN_PASSTHROUGH_TYPES = [
    "image/png", "audio/mpeg", "video/mp4", "font/woff2", "application/zip",
    "application/pdf", "application/wasm", "application/octet-stream",
]


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("check", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


def as_root(cmd: list[str]) -> list[str]:
    return cmd if os.geteuid() == 0 else ["sudo", "-n", *cmd]


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


class CheckFailed(Exception):
    pass


def expect(cond: bool, msg: str) -> None:
    if not cond:
        raise CheckFailed(msg)


def describe(e: Exception) -> str:
    if isinstance(e, CheckFailed):
        return str(e)
    if isinstance(e, subprocess.CalledProcessError):
        cmd = " ".join(e.cmd[:2] + [a for a in e.cmd[2:] if not a.startswith("/")])
        out = (e.stderr or e.stdout or "").strip().splitlines()
        return f"`{cmd}` exited with {e.returncode}: {out[-1] if out else ''}"
    return f"{type(e).__name__}: {e}"


def retry(name: str, fn, deadline: float, interval: float = 3) -> Result:
    """Run `fn` until it returns (detail) without raising, or the deadline passes."""
    attempt = 0
    while True:
        attempt += 1
        try:
            detail = fn()
            return Result(name, True, f"{detail} (attempt {attempt})" if attempt > 1 else detail)
        except Exception as e:  # noqa: BLE001 - report any failure
            last = describe(e)
        if time.monotonic() > deadline:
            return Result(name, False, last)
        time.sleep(interval)


def once(name: str, fn) -> Result:
    try:
        return Result(name, True, fn())
    except Exception as e:  # noqa: BLE001 - report any failure
        return Result(name, False, describe(e))


# --- yggdrasil ---------------------------------------------------------------


def ygg_genconf() -> dict:
    return json.loads(run(["yggdrasil", "-genconf", "-json"], capture_output=True).stdout)


def ygg_identity(private_key: str, workdir: Path) -> tuple[str, str]:
    """(IPv6 address, public key) of a node with this private key."""
    path = workdir / f"ygg-{private_key[:8]}.json"
    path.write_text(json.dumps({"PrivateKey": private_key}))
    address = run(["yggdrasil", "-useconffile", str(path), "-address"], capture_output=True).stdout.strip()
    public = run(["yggdrasil", "-useconffile", str(path), "-publickey"], capture_output=True).stdout.strip()
    return address, public


class YggNode:
    """The test host's own Yggdrasil node: the mirror peers with it."""

    def __init__(self, workdir: Path, artifacts: Path):
        self.workdir = workdir
        self.artifacts = artifacts
        self.socket = workdir / "yggdrasil-client.sock"
        self.proc: subprocess.Popen | None = None

    def start(self) -> None:
        conf = ygg_genconf()
        conf.update(
            Listen=[f"tcp://0.0.0.0:{YGG_LISTEN_PORT}"],
            Peers=[],
            MulticastInterfaces=[],
            AdminListen=f"unix://{self.socket}",
            IfName="ygg-e2e",
        )
        path = self.workdir / "yggdrasil-client.json"
        path.write_text(json.dumps(conf))
        log_file = open(self.artifacts / "yggdrasil-client.log", "w")
        self.proc = subprocess.Popen(
            as_root(["yggdrasil", "-useconffile", str(path)]), stdout=log_file, stderr=subprocess.STDOUT
        )
        address, _ = ygg_identity(conf["PrivateKey"], self.workdir)
        log(f"Yggdrasil test node: {address}, listening on :{YGG_LISTEN_PORT}")

    def ctl(self, *args: str) -> dict:
        out = run(
            as_root(["yggdrasilctl", "-json", f"-endpoint=unix://{self.socket}", *args]),
            capture_output=True, timeout=30,
        ).stdout
        return json.loads(out)

    def stop(self) -> None:
        if self.proc:
            run(as_root(["kill", str(self.proc.pid)]), check=False)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass


# --- deployment --------------------------------------------------------------


class Deployment:
    def __init__(self, project: str, workdir: Path, artifacts: Path, env: dict[str, str]):
        self.project = project
        self.workdir = workdir
        self.artifacts = artifacts
        self.env = {
            **{k: v for k, v in os.environ.items()
               if k not in ("YGG_PRIV_KEY", "YGG_PEERS", "YGG_NODE_NAME", "TARGET_DOMAIN", "ADDITIONAL_DOMAINS",
                            *DYN_ENV_VARS)},
            "E2E_ORIGIN_DIR": str(TESTS / "origin"),
            "E2E_ORIGIN_CERTS": str(origin_certs(workdir)),
            **env,
        }

    def compose(self, *args: str, **kw) -> subprocess.CompletedProcess:
        files = [arg for f in COMPOSE_FILES for arg in ("-f", str(f))]
        return run(["docker", "compose", "-p", self.project, *files, *args], env=self.env, **kw)

    def up(self) -> None:
        log(f"Starting {self.project}")
        self.compose("up", "-d", "--quiet-pull", capture_output=True)

    def logs(self, service: str) -> str:
        return self.compose("logs", "--no-log-prefix", "--no-color", service, capture_output=True).stdout

    def container(self, service: str) -> dict:
        cid = self.compose("ps", "-a", "-q", service, capture_output=True).stdout.strip()
        expect(bool(cid), f"no {service} container")
        return json.loads(run(["docker", "inspect", cid], capture_output=True).stdout)[0]

    def exec(self, service: str, *cmd: str) -> str:
        return self.compose("exec", "-T", service, *cmd, capture_output=True).stdout

    def dump_logs(self) -> None:
        out = self.compose("logs", "--no-color", "--timestamps", check=False, capture_output=True)
        (self.artifacts / f"{self.project}.log").write_text(out.stdout + out.stderr)
        ps = self.compose("ps", "-a", check=False, capture_output=True)
        (self.artifacts / f"{self.project}-ps.txt").write_text(ps.stdout + ps.stderr)

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False, capture_output=True)


def origin_certs(workdir: Path) -> Path:
    """Self-signed certificate of the mock origin (nginx does not verify upstreams)."""
    certs = workdir / "certs"
    if not (certs / "origin.crt").exists():
        certs.mkdir(parents=True, exist_ok=True)
        run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=site.test",
            "-addext", "subjectAltName=DNS:site.test,DNS:api.test,DNS:cdn.test",
            "-keyout", str(certs / "origin.key"), "-out", str(certs / "origin.crt"),
        ], capture_output=True)
        # read by the origin container, whatever its user
        (certs / "origin.key").chmod(0o644)
    return certs


# --- scenario: mirror --------------------------------------------------------


@dataclass
class Response:
    status: int
    headers: http.client.HTTPMessage
    body: str


class Mirror:
    """HTTP client for the mirror, over Yggdrasil."""

    def __init__(self, address: str, upstreams: list[Upstream] = UPSTREAMS):
        self.address = address
        self.upstreams = upstreams
        # what the mirror substitutes for the real domains ($host)
        self.host = f"[{address}]"
        self.pool_url_re = re.compile(rf"(?:http:)?//{re.escape(self.host)}:(\d+)")

    def url(self, port: int, path: str = "/") -> str:
        return f"http://{self.host}{'' if port == 80 else f':{port}'}{path}"

    def get(self, port: int, path: str, headers: dict[str, str] | None = None) -> Response:
        # http.client: no redirects followed, no proxy from the environment
        conn = http.client.HTTPConnection(self.address, port, timeout=15)
        try:
            conn.request("GET", path, headers=headers or {})
            r = conn.getresponse()
            return Response(r.status, r.headers, r.read().decode("utf-8", "replace"))
        finally:
            conn.close()

    def rewritten(self, url: str) -> str:
        """What the mirror must turn a real URL (or bare host[:port]) into."""
        for u in self.upstreams:
            port = "" if u.mirror_port == 80 else f":{u.mirror_port}"
            default = 443 if u.scheme == "https" else 80
            real = u.host if u.port == default else f"{u.host}:{u.port}"
            for scheme in ("https", "http"):
                url = url.replace(f"{scheme}://{real}", f"http://{self.host}{port}")
            url = url.replace(f'"{real}"', f'"{self.host}:{u.mirror_port}"')
        return url

    def body(self, text: str, headers: dict[str, str] | None = None, **params: str) -> Response:
        """The origin's /body route on TARGET_DOMAIN: `text` served as is (type=, cc= set headers).
        A fresh query every time, so the response is never a cache HIT."""
        query = urlencode({"text": text, **params, "n": uuid.uuid4().hex})
        r = self.get(80, f"/body?{query}", headers)
        expect(r.status == 200, f"/body: HTTP {r.status}")
        return r

    def pool_port(self, line: str) -> int | None:
        """The mirror port a rewritten line points to, None if it was left as it was."""
        mt = self.pool_url_re.search(line)
        return int(mt[1]) if mt else None

    def mention(self, *hosts: str) -> list[int | None]:
        """Have the main domain mention `hosts` (one https link each) and return the port each
        link was rewritten to, None for those left as they were."""
        links = [f"https://{h}/p" for h in hosts]
        lines = self.body("\n".join(links)).body.splitlines()
        expect(len(lines) == len(links), f"{len(lines)} lines for {len(links)} links")
        ports = []
        for link, line in zip(links, lines):
            port = self.pool_port(line)
            want = f"http://{self.host}:{port}/p" if port else link
            expect(line == want, f"{link!r} became {line!r}")
            ports.append(port)
        return ports


def check_upstream(m: Mirror, u: Upstream) -> str:
    r = m.get(u.mirror_port, "/links")
    expect(r.status == 200, f"HTTP {r.status}")
    h = r.headers
    expect(h["X-Echo-Port"] == str(u.port), f"reached origin port {h['X-Echo-Port']}, expected {u.port}")
    expect(h["X-Echo-Scheme"] == u.scheme, f"upstream scheme {h['X-Echo-Scheme']}, expected {u.scheme}")
    expect(h["X-Echo-Host"].split(":")[0] == u.host, f"upstream Host {h['X-Echo-Host']!r}, expected {u.host!r}")
    sni = h["X-Echo-Sni"]
    expect(sni == (u.host if u.scheme == "https" else ""), f"upstream SNI {sni!r}")
    expect(h["X-Echo-Accept-Encoding"] == "", f"Accept-Encoding sent upstream: {h['X-Echo-Accept-Encoding']!r}")
    return f"{u.scheme}://{u.host}:{u.port}, Host {h['X-Echo-Host']!r}, SNI {sni!r}"


def check_rewrite(m: Mirror, u: Upstream) -> str:
    r = m.get(u.mirror_port, "/links")
    expect(r.status == 200, f"HTTP {r.status}")
    original = (TESTS / "origin" / "server.py").read_text()
    links = re.search(r'^LINKS = """\\\n(.*?)"""', original, re.S | re.M)[1]
    want = m.rewritten(links)
    if r.body != want:
        diff = [f"{o!r} -> got {g!r}, want {w!r}"
                for o, g, w in zip(links.splitlines(), r.body.splitlines(), want.splitlines()) if g != w]
        raise CheckFailed("; ".join(diff) or f"got {r.body!r}, want {want!r}")
    return f"{len(want.splitlines())} links rewritten"


def check_no_leaks(m: Mirror, u: Upstream) -> str:
    paths = ["/", "/app.js", "/links"]
    for path in paths:
        r = m.get(u.mirror_port, path)
        expect(r.status == 200, f"{path}: HTTP {r.status}")
        leaks = sorted({mt.group(0) for mt in LEAK_RE.finditer(r.body)})
        expect(not leaks, f"{path}: real address(es) left in the body: {leaks}")
    return f"{', '.join(paths)} clean"


def check_redirect(m: Mirror, u: Upstream, to: Upstream | None = None) -> str:
    """A redirect to a mirrored domain (`to`, or the same one) must stay on the mirror."""
    to = to or u
    query = f"to={to.host.split('.')[0]}&" if to != u else ""
    r = m.get(u.mirror_port, f"/redirect?{query}{uuid.uuid4().hex}")
    expect(r.status == 302, f"HTTP {r.status}")
    want = m.url(to.mirror_port, "/target")
    expect(r.headers["Location"] == want, f"Location {r.headers['Location']!r}, expected {want!r}")
    return f"Location {want!r}"


def check_cache(m: Mirror) -> str:
    path = f"/cache?{uuid.uuid4().hex}"

    def get(cookie: str | None = None) -> tuple[str, str]:
        r = m.get(80, path, {"Cookie": cookie} if cookie else None)
        expect(r.status == 200, f"HTTP {r.status}")
        return r.headers["X-Cache-Status"], r.headers["X-Origin-Count"]

    steps = [
        (None, ("MISS", "1"), "first request"),
        (None, ("HIT", "1"), "repeat"),
        ("session=a", ("MISS", "2"), "other cookie"),
        ("session=a", ("HIT", "2"), "repeat with that cookie"),
        (None, ("HIT", "1"), "back to no cookie"),
    ]
    for cookie, want, what in steps:
        got = get(cookie)
        expect(got == want, f"{what}: X-Cache-Status/X-Origin-Count {got}, expected {want}")
    return "MISS, HIT; keyed by cookie"


def check_cache_per_domain(m: Mirror) -> str:
    """The same path on different domains (ports of the same mirror host) must not share cache entries."""
    path = f"/cache?{uuid.uuid4().hex}"
    for u in UPSTREAMS:
        r = m.get(u.mirror_port, path)
        expect(r.status == 200, f":{u.mirror_port}: HTTP {r.status}")
        got = (r.headers["X-Echo-Port"], r.headers["X-Cache-Status"])
        want = (str(u.port), "MISS")
        expect(got == want, f":{u.mirror_port}: origin port/X-Cache-Status {got}, expected {want}")
    return "every domain has its own entry"


def check_set_cookie_not_cached(m: Mirror) -> str:
    path = f"/set-cookie?{uuid.uuid4().hex}"
    for n in ("1", "2"):
        r = m.get(80, path)
        expect(r.status == 200, f"HTTP {r.status}")
        expect(r.headers["X-Origin-Count"] == n, f"request {n} answered from cache: {dict(r.headers)}")
        # SameSite=Lax is added by the mirror (see check_cookie_rewrite)
        expect(r.headers["Set-Cookie"] == f"session={n}; Path=/; SameSite=Lax", f"Set-Cookie {r.headers['Set-Cookie']!r}")
    return "both requests reached the origin"


def check_cookie_rewrite(m: Mirror) -> str:
    """Origin cookies (Domain=real host, Secure, SameSite=None) must be storable by a browser on the http mirror."""
    r = m.get(80, f"/secure-cookie?{uuid.uuid4().hex}")
    expect(r.status == 200, f"HTTP {r.status}")
    raw = r.headers["Set-Cookie"] or ""
    attrs = {}
    for part in raw.split(";")[1:]:
        k, _, v = part.strip().partition("=")
        attrs[k.lower()] = v
    expect(raw.split(";")[0] == "sid=1", f"cookie value changed: {raw!r}")
    expect(attrs.get("domain") == m.host, f"Domain not rewritten to the mirror host: {raw!r}")
    expect("secure" not in attrs, f"Secure flag kept: {raw!r}")
    expect(attrs.get("samesite", "").lower() == "lax", f"SameSite not Lax: {raw!r}")
    expect("httponly" in attrs and attrs.get("path") == "/", f"other attributes lost: {raw!r}")
    return f"Set-Cookie: {raw}"


def check_big_header(m: Mirror) -> str:
    r = m.get(80, f"/big-header?{uuid.uuid4().hex}")
    expect(r.status == 200, f"HTTP {r.status}")
    size = len(r.headers["X-Big"] or "")
    expect(size == 32 * 1024, f"X-Big header is {size} bytes")
    return f"{size}-byte header passed"


def check_browser(m: Mirror, shots: Path, path: str = "/", status_want: str = "all loaded: cdn-ok",
                  shot: str = "browser.png") -> str:
    """Open `path` of the main domain: the page's script sets #status, its image is #pixel."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        # Connect directly even if the environment sets an HTTP(S) proxy.
        browser = pw.chromium.launch(args=["--no-proxy-server"])
        try:
            page = browser.new_page()
            requests: list[str] = []
            failed: list[str] = []
            page.on("request", lambda req: requests.append(req.url))
            page.on("requestfailed", lambda req: failed.append(f"{req.url} ({req.failure})"))
            try:
                resp = page.goto(m.url(80, path), wait_until="load", timeout=30_000)
                expect(resp is not None and resp.status == 200, f"HTTP {resp.status if resp else None}")
                try:
                    page.wait_for_function(
                        "document.getElementById('status').textContent !== 'loading'", timeout=15_000
                    )
                except Exception:  # noqa: BLE001 - reported below with the failed requests
                    pass
                status = page.inner_text("#status")
                expect(status == status_want, f"page status {status!r}, failed requests: {failed}")
                pixel = page.evaluate("document.getElementById('pixel').naturalWidth")
                expect(pixel == 1, "image did not load")
            finally:
                page.screenshot(path=str(shots / shot), full_page=True)
            hosts = {urlsplit(u).netloc for u in requests}
            foreign = sorted(h for h in hosts if urlsplit(f"//{h}").hostname != m.address)
            expect(not foreign, f"browser connected outside the mirror: {foreign}")
            return f"{len(requests)} requests, all to the mirror ({', '.join(sorted(hosts))})"
        finally:
            browser.close()


def check_nodeinfo(node: YggNode, public_key: str) -> str:
    info = node.ctl("getNodeInfo", f"key={public_key}")
    name = find_key(info, "name")
    expect(name == NODE_NAME, f"NodeInfo name {name!r}, expected {NODE_NAME!r}: {info}")
    return f"name {name!r}"


def find_key(obj, key: str):
    if isinstance(obj, dict):
        if key in obj:
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            found = find_key(v, key)
            if found is not None:
                return found
    return None


def scenario_mirror(workdir: Path, artifacts: Path, timeout: int, keep: bool) -> list[Result]:
    private_key = ygg_genconf()["PrivateKey"]
    address, public_key = ygg_identity(private_key, workdir)
    log(f"Mirror: {address} (key {public_key})")
    node = YggNode(workdir, artifacts)
    dep = Deployment("e2e-mirror", workdir, artifacts, {
        "YGG_PRIV_KEY": private_key,
        "YGG_PEERS": f"tcp://host.docker.internal:{YGG_LISTEN_PORT}",
        "YGG_NODE_NAME": NODE_NAME,
        "TARGET_DOMAIN": TARGET_DOMAIN,
        "ADDITIONAL_DOMAINS": ADDITIONAL_DOMAINS,
    })
    m = Mirror(address)
    results: list[Result] = []
    try:
        node.start()
        dep.up()

        deadline = time.monotonic() + timeout
        log("Waiting for the mirror to answer over Yggdrasil")
        ready = retry("mirror reachable over Yggdrasil", lambda: check_reachable(m), deadline)
        results.append(ready)
        if not ready.ok:
            return results

        checks = []
        for u in UPSTREAMS:
            checks += [
                (f"upstream :{u.mirror_port}", check_upstream, (m, u)),
                (f"link rewriting :{u.mirror_port}", check_rewrite, (m, u)),
                (f"no real addresses :{u.mirror_port}", check_no_leaks, (m, u)),
                (f"redirect :{u.mirror_port}", check_redirect, (m, u)),
            ]
        checks += [
            (f"redirect :{UPSTREAMS[0].mirror_port} to {to.host}", check_redirect, (m, UPSTREAMS[0], to))
            for to in UPSTREAMS[1:]
        ]
        checks += [
            ("cache", check_cache, (m,)),
            ("cache separate per domain", check_cache_per_domain, (m,)),
            ("Set-Cookie not cached", check_set_cookie_not_cached, (m,)),
            ("cookies usable over http", check_cookie_rewrite, (m,)),
            ("large response headers", check_big_header, (m,)),
            ("browser", check_browser, (m, artifacts)),
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(once, name, lambda fn=fn, a=a: fn(*a)) for name, fn, a in checks]
            futures.append(pool.submit(
                retry, "NodeInfo name", lambda: check_nodeinfo(node, public_key), time.monotonic() + 60
            ))
            results += [f.result() for f in futures]
    except Exception as e:  # noqa: BLE001 - any setup failure fails the run
        results.append(Result("setup", False, describe(e)))
    finally:
        dep.dump_logs()
        if not keep:
            dep.down()
        node.stop()
    return results


# --- scenario: dynamic -------------------------------------------------------

# as in tests/origin/server.py
SSE_PAUSE = 3
SSE_DATA = "https://a.dyn.test/x"


def match_template(line: str, template: str, mirror_host: str) -> dict[str, int] | None:
    """Match a rewritten line against a DYN_LINKS_EXPECTED template: {"host:port": pool port}."""
    keys, pattern = [], ""
    for part in re.split(r"(\{[^}]*\})", template):
        if part == "{M}":
            pattern += re.escape(mirror_host)
        elif part.startswith("{"):
            keys.append(part[1:-1])
            pattern += r"(\d+)"
        else:
            pattern += re.escape(part)
    mt = re.fullmatch(pattern, line)
    return None if mt is None else dict(zip(keys, map(int, mt.groups())))


def dyn_scheme(host: str) -> str:
    """Scheme of the regex entry (DYN_REGEX_ENTRIES) that matches `host`."""
    return "https" if host.endswith(".dyn.test") else "http"


def dyn_default_port(host: str) -> int:
    return 443 if dyn_scheme(host) == "https" else 80


def check_pool_upstream(m: Mirror, port: int, host: str, upstream_port: int) -> None:
    """Pool port `port` must reach `host`:`upstream_port`, with the entry's scheme, Host and SNI."""
    r = m.get(port, "/links")
    expect(r.status == 200, f":{port} ({host}:{upstream_port}): HTTP {r.status}")
    h = r.headers
    scheme = dyn_scheme(host)
    got = (h["X-Echo-Host"].split(":")[0].lower(), h["X-Echo-Port"], h["X-Echo-Scheme"])
    want = (host, str(upstream_port), scheme)
    expect(got == want, f":{port}: reached (Host, port, scheme) {got}, expected {want}")
    sni = (h["X-Echo-Sni"] or "").lower()
    expect(sni == (host if scheme == "https" else ""), f":{port}: upstream SNI {sni!r} for {host}")


def check_reachable(m: Mirror) -> str:
    status = m.get(80, "/links").status
    expect(status == 200, f"HTTP {status}")
    return f"HTTP {status} from {m.url(80)}"


def check_dynamic_links(m: Mirror, pool: range) -> str:
    source = (TESTS / "origin" / "server.py").read_text()
    links = re.search(r'^DYN_LINKS = """\\\n(.*?)"""', source, re.S | re.M)[1].splitlines()
    expect(links == [o for o, _ in DYN_LINKS_EXPECTED], "DYN_LINKS (server.py) and DYN_LINKS_EXPECTED differ")
    r = m.get(80, "/dyn-links")
    expect(r.status == 200, f"HTTP {r.status}")
    got = r.body.splitlines()
    expect(len(got) == len(links), f"{len(got)} lines, expected {len(links)}")

    ports: dict[str, int] = {}
    errors = []
    for (original, template), line in zip(DYN_LINKS_EXPECTED, got):
        found = match_template(line, template, m.host)
        if found is None:
            errors.append(f"{original!r} -> got {line!r}, want {template!r}")
            continue
        for key, port in found.items():
            if ports.setdefault(key, port) != port:
                errors.append(f"{key} rewritten to both :{ports[key]} and :{port}")
    if errors:
        raise CheckFailed("; ".join(errors))

    owners: dict[int, str] = {}
    for key, port in ports.items():
        expect(port in pool, f"{key} on :{port}, outside the pool {pool.start}-{pool.stop - 1}")
        expect(owners.setdefault(port, key) == key, f":{port} assigned to both {owners[port]} and {key}")
    for key, port in ports.items():
        host, _, upstream_port = key.rpartition(":")
        check_pool_upstream(m, port, host, int(upstream_port))
    return f"{len(got)} lines; " + ", ".join(f"{k} on :{p}" for k, p in sorted(ports.items()))


def check_dynamic_redirect(m: Mirror, pool: range) -> str:
    query = urlencode({"location": "https://d.dyn.test/target?x=1", "n": uuid.uuid4().hex})
    r = m.get(80, f"/redirect?{query}")
    expect(r.status == 302, f"HTTP {r.status}")
    location = r.headers["Location"] or ""
    port = m.pool_port(location)
    expect(port is not None and port in pool and location == f"http://{m.host}:{port}/target?x=1",
           f"Location {location!r}")
    check_pool_upstream(m, port, "d.dyn.test", 443)
    return f"Location {location!r}"


def check_dynamic_visitors(m: Mirror) -> str:
    """Visitors with different cookies (separate cache entries: every response is rewritten on its
    own) get the same port for the same host."""
    query = urlencode({"text": "https://b.dyn.test/p", "n": uuid.uuid4().hex})
    ports = []
    for cookie in (None, "session=1", "session=2"):
        r = m.get(80, f"/body?{query}", {"Cookie": cookie} if cookie else None)
        expect(r.status == 200, f"cookie {cookie}: HTTP {r.status}")
        expect(r.headers["X-Cache-Status"] == "MISS", f"cookie {cookie}: X-Cache-Status {r.headers['X-Cache-Status']}")
        ports.append(m.pool_port(r.body))
    expect(ports[0] is not None and len(set(ports)) == 1, f"b.dyn.test on ports {ports}")
    return f"b.dyn.test on :{ports[0]} for 3 visitors"


def check_dynamic_concurrent(m: Mirror) -> str:
    """A host mentioned for the first time by many responses at once still gets a single port."""
    n = 16
    with concurrent.futures.ThreadPoolExecutor(max_workers=n) as pool:
        ports = list(pool.map(lambda _: m.mention("e.dyn.test")[0], range(n)))
    expect(ports[0] is not None and len(set(ports)) == 1, f"e.dyn.test on ports {sorted(set(map(str, ports)))}")
    return f"{n} concurrent first mentions of e.dyn.test, all :{ports[0]}"


def check_dynamic_cache(m: Mirror) -> str:
    """The cache keeps the origin's body: a HIT is rewritten again, to the same port."""
    query = urlencode({"text": "https://c.dyn.test/p", "n": uuid.uuid4().hex})
    bodies = []
    for want in ("MISS", "HIT"):
        r = m.get(80, f"/body?{query}")
        expect(r.status == 200, f"HTTP {r.status}")
        expect(r.headers["X-Cache-Status"] == want, f"X-Cache-Status {r.headers['X-Cache-Status']}, expected {want}")
        bodies.append(r.body)
    port = m.pool_port(bodies[0])
    expect(port is not None and bodies[0] == bodies[1], f"MISS {bodies[0]!r}, HIT {bodies[1]!r}")
    return f"MISS and HIT both {bodies[1]!r}"


def check_cache_control(m: Mirror, ttl: int) -> str:
    r = m.body("https://c.dyn.test/p", cc="public, max-age=31536000, immutable")
    expect(m.pool_port(r.body) is not None, f"not rewritten: {r.body!r}")
    cc = r.headers["Cache-Control"] or ""
    ages = [int(a) for a in re.findall(r"(?<![-\w])max-age=(\d+)", cc)]
    expect(bool(ages) and all(a <= ttl for a in ages), f"Cache-Control {cc!r}, expected max-age <= {ttl}")
    return f"origin's max-age=31536000 became Cache-Control {cc!r}"


def check_dynamic_passthrough(m: Mirror) -> str:
    text = "BIN https://a.dyn.test/x https://api.test:8443/x a.dyn.test"
    for content_type in DYN_PASSTHROUGH_TYPES:
        r = m.body(text, type=content_type)
        expect(r.body == text, f"{content_type}: body changed to {r.body!r}")
    r = m.body(text, type="image/svg+xml")
    # (the bare a.dyn.test at the end is plain text, not a link: left as is)
    expect(LEAK_RE.search(r.body) is None and "//a.dyn.test" not in r.body, f"image/svg+xml not rewritten: {r.body!r}")
    return f"{len(DYN_PASSTHROUGH_TYPES)} types unchanged, SVG rewritten"


def check_sse(m: Mirror) -> str:
    conn = http.client.HTTPConnection(m.address, 80, timeout=30)
    events = []
    try:
        start = time.monotonic()
        conn.request("GET", f"/sse?{uuid.uuid4().hex}")
        r = conn.getresponse()
        expect(r.status == 200, f"HTTP {r.status}")
        while line := r.readline():
            line = line.decode().rstrip("\r\n")
            if line.startswith("data:"):
                events.append((time.monotonic() - start, line))
    finally:
        conn.close()
    got = [e for _, e in events]
    want = [f"data: {SSE_DATA} 1", f"data: {SSE_DATA} 2"]
    expect(got == want, f"events {got}, expected {want} (unchanged)")
    first, second = events[0][0], events[1][0]
    expect(first < SSE_PAUSE - 0.5, f"first event after {first:.1f}s: held back until the origin sent the next one")
    return f"first event after {first:.1f}s, second after {second:.1f}s, both unchanged"


def check_dynamic_persistence(dep: Deployment, m: Mirror, timeout: int) -> str:
    hosts = ["b.dyn.test", "s1.cdn2.test"]
    before = m.mention(*hosts)
    expect(None not in before, f"ports {before} for {hosts}")
    volumes = run(["docker", "volume", "ls", "-q", "--filter", f"label=com.docker.compose.project={dep.project}"],
                  capture_output=True).stdout.split()
    expect(any(v.endswith("proxy-state") for v in volumes), f"no proxy-state volume: {volumes}")
    time.sleep(3)  # give the assignments time to reach the disk
    dep.compose("up", "-d", "--force-recreate", "--no-deps", "proxy", capture_output=True)

    # the stored assignments route requests before anything mentions the hosts again
    def routed() -> str:
        for host, port in zip(hosts, before):
            check_pool_upstream(m, port, host, dyn_default_port(host))
        return "routed"

    raise_on_fail(retry("pool ports after recreating the proxy", routed, time.monotonic() + timeout))
    after = m.mention(*hosts)
    expect(after == before, f"ports {before} before recreating the proxy, {after} after")
    return f"{dict(zip(hosts, before))} kept"


def check_pool_exhaustion(dep: Deployment, m: Mirror) -> str:
    pool = DYN_SMALL_POOL
    for port in pool:
        r = m.get(port, "/links")
        expect(r.status == 404, f":{port} with no host assigned: HTTP {r.status}, expected 404")
    hosts = ["a.dyn.test", "b.dyn.test", "c.dyn.test"]
    ports = m.mention(*hosts)
    assigned = {h: p for h, p in zip(hosts, ports) if p is not None}
    left = [h for h, p in zip(hosts, ports) if p is None]
    expect(sorted(assigned.values()) == list(pool), f"ports {ports} for {hosts}: expected each pool port used once")

    def warned() -> str:
        lines = [ln for ln in dep.logs("proxy").splitlines() if left[0] in ln and "pool" in ln.lower()]
        expect(bool(lines), f"no warning about the pool mentioning {left[0]} in the proxy logs")
        return lines[-1].strip()

    warning = raise_on_fail(retry("pool exhaustion warning", warned, time.monotonic() + 15, interval=1))
    again = m.mention(*hosts)
    expect(again == ports, f"ports {again} on the second mention, {ports} on the first")
    for host, port in assigned.items():
        check_pool_upstream(m, port, host, 443)
    return f"{assigned}, {left[0]} left as is, logged {warning[-100:]!r}"


def check_ttl(dep: Deployment, m: Mirror) -> str:
    del dep  # only requests and responses: what is observable from outside
    ttl, pool, steps = DYN_SHORT_TTL, set(DYN_SMALL_POOL), []

    def use(port: int, host: str) -> None:  # a request to the port: counts as use
        check_pool_upstream(m, port, host, 443)

    pa, = m.mention("a.dyn.test")
    expect(pa in pool, f"a.dyn.test on {pa}")
    time.sleep(2)
    pb, = m.mention("b.dyn.test")
    expect(pb in pool and pb != pa, f"b.dyn.test on {pb}, a.dyn.test on {pa}")
    expect(m.mention("c.dyn.test") == [None], "c.dyn.test rewritten with both pool ports taken")
    steps.append(f"a:{pa} b:{pb}, c left (pool full)")

    # b is kept in use by requests to its port; a is not used at all
    until = time.monotonic() + ttl + 4
    while time.monotonic() < until:
        use(pb, "b.dyn.test")
        time.sleep(2)
    r = m.get(pa, "/links")
    expect(r.status == 404, f"a.dyn.test's :{pa} after {ttl}s without use: HTTP {r.status}, expected 404")
    pc, = m.mention("c.dyn.test")
    expect(pc == pa, f"c.dyn.test on {pc}, expected a.dyn.test's released :{pa}")
    use(pc, "c.dyn.test")
    expect(m.mention("a.dyn.test") == [None], "a.dyn.test rewritten although b (in use) and c hold the pool")
    steps.append(f"a released after {ttl}s, c on :{pc}, b kept by requests")

    # keep c in use a little longer, so that b is released well before c
    for _ in range(3):
        time.sleep(2)
        use(pc, "c.dyn.test")
    time.sleep(ttl + 3)
    # both released, b first: c still gets its previous port back, a new host gets the other one
    pc2, = m.mention("c.dyn.test")
    expect(pc2 == pc, f"c.dyn.test back on {pc2}, expected its previous :{pc} (free)")
    pd, = m.mention("d.dyn.test")
    expect(pd == pb, f"d.dyn.test on {pd}, expected b.dyn.test's released :{pb}")
    use(pd, "d.dyn.test")
    steps.append(f"b and c released, c back on :{pc2}, d on :{pb}")

    # c is kept in use only by a response mentioning it, served from the cache; d is not used
    query = urlencode({"text": "https://c.dyn.test/p", "n": uuid.uuid4().hex})
    statuses = set()
    until = time.monotonic() + ttl + 4
    while time.monotonic() < until:
        r = m.get(80, f"/body?{query}")
        expect(r.status == 200 and m.pool_port(r.body) == pc2, f"mention of c.dyn.test: HTTP {r.status} {r.body!r}")
        statuses.add(r.headers["X-Cache-Status"])
        time.sleep(2)
    expect("HIT" in statuses, f"the mention was never served from the cache: {statuses}")
    pe, = m.mention("e.dyn.test")
    expect(pe == pd, f"e.dyn.test on {pe}, expected d.dyn.test's released :{pd}")
    expect(m.mention("a.dyn.test") == [None], "a.dyn.test rewritten: c released although cached responses mentioned it")
    steps.append(f"cached mentions kept c, d released, e on :{pe}")

    steps.append(check_cache_control(m, ttl))
    return "; ".join(steps)


def scenario_dynamic(workdir: Path, artifacts: Path, timeout: int, keep: bool) -> list[Result]:
    node = YggNode(workdir, artifacts)

    def deployment(project: str, upstreams: list[Upstream], **env: str) -> tuple[Deployment, Mirror]:
        private_key = ygg_genconf()["PrivateKey"]
        address, public_key = ygg_identity(private_key, workdir)
        log(f"{project}: {address} (key {public_key})")
        dep = Deployment(project, workdir, artifacts, {
            "YGG_PRIV_KEY": private_key,
            "YGG_PEERS": f"tcp://host.docker.internal:{YGG_LISTEN_PORT}",
            "TARGET_DOMAIN": TARGET_DOMAIN,
            **env,
        })
        return dep, Mirror(address, upstreams)

    small_pool = {"DYNAMIC_PORTS_START": str(DYN_SMALL_POOL.start), "DYNAMIC_PORTS_END": str(DYN_SMALL_POOL.stop - 1)}
    main, m = deployment("e2e-dynamic", DYN_UPSTREAMS, ADDITIONAL_DOMAINS=DYN_ADDITIONAL_DOMAINS)
    small, ms = deployment("e2e-dynamic-small", UPSTREAMS[:1], ADDITIONAL_DOMAINS=DYN_REGEX_ENTRIES, **small_pool)
    short, mt = deployment("e2e-dynamic-ttl", UPSTREAMS[:1], ADDITIONAL_DOMAINS=DYN_REGEX_ENTRIES, **small_pool,
                           DYNAMIC_PORT_TTL=str(DYN_SHORT_TTL))
    deployments = [(main, m), (small, ms), (short, mt)]
    results: list[Result] = []
    try:
        node.start()
        for dep, _ in deployments:
            dep.up()

        deadline = time.monotonic() + timeout
        log("Waiting for the mirrors to answer over Yggdrasil")
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(deployments)) as pool:
            ready = list(pool.map(
                lambda dm: retry(f"{dm[0].project} reachable over Yggdrasil", lambda: check_reachable(dm[1]), deadline),
                deployments,
            ))
        results += ready
        if not all(r.ok for r in ready):
            return results

        checks = []
        for u in DYN_UPSTREAMS:
            checks += [
                (f"upstream :{u.mirror_port}", check_upstream, (m, u)),
                (f"link rewriting :{u.mirror_port}", check_rewrite, (m, u)),
                (f"no real addresses :{u.mirror_port}", check_no_leaks, (m, u)),
            ]
        checks += [(f"redirect :80 to {to.host}", check_redirect, (m, UPSTREAMS[0], to)) for to in UPSTREAMS[1:]]
        checks += [
            ("regex entries: links", check_dynamic_links, (m, DYN_POOL_DEFAULT)),
            ("regex entries: redirect", check_dynamic_redirect, (m, DYN_POOL_DEFAULT)),
            ("same port for every visitor", check_dynamic_visitors, (m,)),
            ("concurrent first mentions", check_dynamic_concurrent, (m,)),
            ("cache HIT rewritten the same", check_dynamic_cache, (m,)),
            ("Cache-Control capped at the TTL", check_cache_control, (m, DYN_TTL_DEFAULT)),
            ("binary bodies passed through", check_dynamic_passthrough, (m,)),
            ("server-sent events not buffered", check_sse, (m,)),
            ("browser", check_browser, (m, artifacts, "/dyn", "dyn loaded: cdn-ok", "browser-dynamic.png")),
            ("pool exhaustion", check_pool_exhaustion, (small, ms)),
            ("TTL: release and reuse of ports", check_ttl, (short, mt)),
        ]
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(once, name, lambda fn=fn, a=a: fn(*a)) for name, fn, a in checks]
            results += [f.result() for f in futures]
        # last: it restarts the proxy under the other checks' feet
        results.append(once("assignments survive recreating the proxy",
                            lambda: check_dynamic_persistence(main, m, timeout)))
    except Exception as e:  # noqa: BLE001 - any setup failure fails the run
        results.append(Result("setup", False, describe(e)))
    finally:
        for dep, _ in deployments:
            dep.dump_logs()
            if not keep:
                dep.down()
        node.stop()
    return results


# --- scenario: config --------------------------------------------------------


def config_env(**overrides: str | None) -> dict[str, str]:
    env = {
        "YGG_PRIV_KEY": ygg_genconf()["PrivateKey"],
        # nothing listens there: this scenario does not need connectivity
        "YGG_PEERS": "tcp://127.0.0.1:1 tls://127.0.0.1:2",
        "TARGET_DOMAIN": TARGET_DOMAIN,
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


def check_missing_var(workdir: Path, artifacts: Path, var: str) -> str:
    dep = Deployment(f"e2e-config-missing-{var.lower()}", workdir, artifacts, config_env(**{var: None}))
    p = dep.compose("config", "-q", check=False, capture_output=True)
    expect(p.returncode != 0, "docker compose config succeeded")
    expect(f"{var} is required" in p.stderr, f"unexpected error: {p.stderr.strip()!r}")
    return f"rejected: {p.stderr.strip().splitlines()[-1]}"


def check_proxy_rejects(workdir: Path, artifacts: Path, name: str, error: str, keep: bool, **env: str) -> str:
    """The proxy must refuse to start and log `error` (a regex)."""
    dep = Deployment(f"e2e-config-{name}", workdir, artifacts, config_env(**env))
    try:
        dep.up()

        def failed() -> str:
            logs = dep.logs("proxy")
            state = dep.container("proxy")["State"]
            expect(re.search(error, logs) is not None, f"no {error!r} in proxy logs")
            expect(state["ExitCode"] == 1, f"proxy state {state['Status']}, exit code {state['ExitCode']}")
            expect("Generated Nginx Config" not in logs, "nginx config generated anyway")
            return f"proxy exited with code 1: {re.search(error, logs)[0]!r}"

        return raise_on_fail(retry(name, failed, time.monotonic() + 60, interval=1))
    finally:
        dep.dump_logs()
        if not keep:
            dep.down()


def check_minimal(workdir: Path, artifacts: Path, keep: bool) -> str:
    env = config_env()
    dep = Deployment("e2e-config-minimal", workdir, artifacts, env)
    try:
        dep.up()

        def nginx() -> str:
            conf = dep.exec("proxy", "nginx", "-T")
            listens = re.findall(r"^\s*listen\s+([^;]*);", conf, re.M)
            expect(listens == ["[::]:80 default_server"], f"nginx listens on {listens}")
            upstreams = re.findall(r"^\s*proxy_pass\s+([^;]*);", conf, re.M)
            expect(upstreams == ["https://site.test:443"], f"proxy_pass {upstreams}")
            return "only [::]:80 -> https://site.test:443"

        def ygg() -> str:
            conf = json.loads(dep.exec(
                "yggdrasil", "yggdrasil", "-useconffile", "/etc/yggdrasil/yggdrasil.conf", "-normaliseconf", "-json"
            ))
            expect(conf["PrivateKey"] == env["YGG_PRIV_KEY"], "PrivateKey differs from YGG_PRIV_KEY")
            expect(conf["Peers"] == env["YGG_PEERS"].split(), f"Peers {conf['Peers']}")
            expect(conf.get("NodeInfo") in ({}, None), f"NodeInfo {conf.get('NodeInfo')} without YGG_NODE_NAME")
            return "PrivateKey and Peers from env, empty NodeInfo"

        deadline = time.monotonic() + 120
        return "; ".join(raise_on_fail(retry(n, fn, deadline, interval=1)) for n, fn in
                         (("nginx", nginx), ("yggdrasil", ygg)))
    finally:
        dep.dump_logs()
        if not keep:
            dep.down()


def port_ranges(ports: list[int]) -> str:
    """80, 81, 10000-11023"""
    out: list[str] = []
    for port in sorted(ports):
        if out and port == int(out[-1].split("-")[-1]) + 1:
            out[-1] = f"{out[-1].split('-')[0]}-{port}"
        else:
            out.append(str(port))
    return ", ".join(out)


def check_dynamic_listens(workdir: Path, artifacts: Path, keep: bool, name: str, pool: range, **env: str) -> str:
    """With a regex entry, nginx listens on 80, the fixed ports and every port of the pool."""
    dep = Deployment(f"e2e-config-{name}", workdir, artifacts,
                     config_env(ADDITIONAL_DOMAINS=f"https://api.test:8443 {REGEX_ENTRY}", **env))
    try:
        dep.up()

        def nginx() -> str:
            conf = dep.exec("proxy", "nginx", "-T")
            ports: list[int] = []
            for listen in re.findall(r"^\s*listen\s+([^;]*);", conf, re.M):
                mt = re.fullmatch(r"\[::\]:(\d+)(?:-(\d+))?", listen.split()[0])
                expect(mt is not None, f"unexpected listen {listen!r}")
                ports += range(int(mt[1]), int(mt[2] or mt[1]) + 1)
            want = [80, 81, *pool]
            expect(sorted(ports) == want, f"nginx listens on {port_ranges(ports)}, expected {port_ranges(want)}")
            return f"listens on {port_ranges(ports)}"

        return raise_on_fail(retry(name, nginx, time.monotonic() + 120, interval=1))
    finally:
        dep.dump_logs()
        if not keep:
            dep.down()


def raise_on_fail(r: Result) -> str:
    if not r.ok:
        raise CheckFailed(r.detail)
    return r.detail


def scenario_config(workdir: Path, artifacts: Path, timeout: int, keep: bool) -> list[Result]:
    del timeout  # every case has its own short deadline
    checks = [
        (f"missing {var}", lambda var=var: check_missing_var(workdir, artifacts, var))
        for var in ("YGG_PRIV_KEY", "YGG_PEERS", "TARGET_DOMAIN")
    ]
    checks += [
        ("TARGET_DOMAIN without scheme", lambda: check_proxy_rejects(
            workdir, artifacts, "target-no-scheme",
            # the quotes around the value are eaten by the outer sh -c '...' quoting
            r"Error: TARGET_DOMAIN '?site\.test'? is missing http:// or https:// scheme prefix\.", keep,
            TARGET_DOMAIN="site.test",
        )),
        ("ADDITIONAL_DOMAINS entry without scheme", lambda: check_proxy_rejects(
            workdir, artifacts, "additional-no-scheme",
            r"Error: Domain '?cdn\.test:8080'? in ADDITIONAL_DOMAINS is missing http:// or https:// scheme prefix\.",
            keep, ADDITIONAL_DOMAINS="https://api.test:8443 cdn.test:8080",
        )),
        ("minimal configuration", lambda: check_minimal(workdir, artifacts, keep)),
        ("regex entry: default pool", lambda: check_dynamic_listens(
            workdir, artifacts, keep, "dynamic-default", DYN_POOL_DEFAULT,
        )),
        ("regex entry: custom pool", lambda: check_dynamic_listens(
            workdir, artifacts, keep, "dynamic-custom", range(20000, 20010),
            DYNAMIC_PORTS_START="20000", DYNAMIC_PORTS_END="20009",
        )),
    ]
    # the proxy must refuse to start: (name, error regex, env)
    invalid = [
        ("DYNAMIC_PORTS_START not a number", "dynamic-start-nan",
         r"Error: DYNAMIC_PORTS_START '?abc'? is not a port number\.",
         dict(ADDITIONAL_DOMAINS=REGEX_ENTRY, DYNAMIC_PORTS_START="abc")),
        ("DYNAMIC_PORTS_END above 65535", "dynamic-end-range",
         r"Error: DYNAMIC_PORTS_END '?70000'? is not a port number\.",
         dict(ADDITIONAL_DOMAINS=REGEX_ENTRY, DYNAMIC_PORTS_END="70000")),
        ("DYNAMIC_PORTS_START greater than DYNAMIC_PORTS_END", "dynamic-inverted",
         r"Error: DYNAMIC_PORTS_START \(11000\) is greater than DYNAMIC_PORTS_END \(10000\)\.",
         dict(ADDITIONAL_DOMAINS=REGEX_ENTRY, DYNAMIC_PORTS_START="11000", DYNAMIC_PORTS_END="10000")),
        ("dynamic pool overlapping the fixed ports", "dynamic-overlap",
         r"Error: The dynamic port pool 82-90 overlaps the fixed ports 80-82\.",
         dict(ADDITIONAL_DOMAINS=f"https://api.test:8443 http://cdn.test:8080 {REGEX_ENTRY}",
              DYNAMIC_PORTS_START="82", DYNAMIC_PORTS_END="90")),
        ("DYNAMIC_PORT_TTL not a number of seconds", "dynamic-ttl",
         r"Error: DYNAMIC_PORT_TTL '?30d'? is not a positive number of seconds\.",
         dict(ADDITIONAL_DOMAINS=REGEX_ENTRY, DYNAMIC_PORT_TTL="30d")),
        ("regex entry with an empty regex", "dynamic-empty-regex",
         r"Error: Domain '?https://~'? in ADDITIONAL_DOMAINS has an empty regex\.",
         dict(ADDITIONAL_DOMAINS="https://api.test:8443 https://~")),
    ]
    checks += [
        (title, lambda name=name, error=error, env=env: check_proxy_rejects(workdir, artifacts, name, error, keep, **env))
        for title, name, error, env in invalid
    ]
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        futures = [pool.submit(once, name, fn) for name, fn in checks]
        return [f.result() for f in futures]


SCENARIOS = {"mirror": scenario_mirror, "dynamic": scenario_dynamic, "config": scenario_config}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scenario", choices=sorted(SCENARIOS), required=True)
    ap.add_argument("--workdir", type=Path, help="working directory (default: temporary)")
    ap.add_argument("--artifacts", type=Path, help="logs and screenshots (default: <workdir>/artifacts)")
    ap.add_argument("--timeout", type=int, default=180, help="seconds for the mirror to come up")
    ap.add_argument("--keep", action="store_true", help="do not tear the deployments down")
    args = ap.parse_args()

    workdir = (args.workdir or Path(tempfile.mkdtemp(prefix=f"e2e-{args.scenario}-"))).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    artifacts = (args.artifacts or workdir / "artifacts").resolve()
    artifacts.mkdir(parents=True, exist_ok=True)

    results = SCENARIOS[args.scenario](workdir, artifacts, args.timeout, args.keep)

    log("")
    for r in results:
        log(f"{'PASS' if r.ok else 'FAIL'}  {r.name}: {r.detail}")
    ok = bool(results) and all(r.ok for r in results)
    log(f"\n{'OK' if ok else 'FAILED'}: {sum(r.ok for r in results)}/{len(results)} checks passed; artifacts in {artifacts}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
