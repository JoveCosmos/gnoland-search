"""HTTP: the search API and the single-page app.

GET /api/search?q=...&net=test   results as you type (net: main by default, or test)
GET /api/page?u=...&net=test     a realm page rendered live from chain (falls back to the index
                                 copy); packages, source, users and transactions from the index
GET /api/stats?net=test          counts and the indexed block height
GET /api/importers?u=...         packages and realms that import a package, most used first
GET /api/auth?addr=g1...         what can act for an address: its session keys and the token approvals
                                 that still hold, read live from the node (the Auth page, /tools/auth)
(/api/search also takes kind=realm|pkg|code|user|token|tx)
The API is open (any site may call it) and documented at /api, which describes the same routes:
change both together.
"""
import importlib.util
import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import auth, chain, pool, store

# The MCP tools (mcp/gnoland_search_mcp.py, also a standalone download) served at /mcp too: one implementation.
_spec = importlib.util.spec_from_file_location("gnoland_search_mcp", os.path.join(os.path.dirname(__file__), "..", "mcp", "gnoland_search_mcp.py"))
mcp = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mcp)

WEB = os.path.join(os.path.dirname(__file__), "..", "web")
PORT = int(os.environ.get("GNOSEARCH_PORT", "8960"))
# The public address, for link previews (social sites need full URLs and run no script). Unset, they stay relative.
SITE = os.environ.get("GNOSEARCH_SITE", "").rstrip("/")
mcp.SITE = SITE  # where the wallet_access tool tells an agent the wallet's owner revokes
BIND = os.environ.get("GNOSEARCH_BIND", "127.0.0.1")
STATIC = {"/": ("index.html", "text/html; charset=utf-8"), "/app.js": ("app.js", "text/javascript; charset=utf-8"),
          "/robots.txt": ("robots.txt", "text/plain; charset=utf-8"), "/api": ("api.html", "text/html; charset=utf-8"),
          "/base.css": ("base.css", "text/css; charset=utf-8"), "/theme.js": ("theme.js", "text/javascript; charset=utf-8"),
          "/api.js": ("api.js", "text/javascript; charset=utf-8"), "/favicon.ico": ("icon-32.png", "image/png"),
          "/icon-32.png": ("icon-32.png", "image/png"), "/icon-192.png": ("icon-192.png", "image/png"),
          "/og.jpg": ("og.jpg", "image/jpeg"),
          "/tools/auth": ("auth.html", "text/html; charset=utf-8"), "/auth.js": ("auth.js", "text/javascript; charset=utf-8"),
          "/vendor/marked-12.0.2.min.js": ("vendor/marked-12.0.2.min.js", "text/javascript; charset=utf-8"),
          "/vendor/dompurify-3.5.0.min.js": ("vendor/dompurify-3.5.0.min.js", "text/javascript; charset=utf-8")}
LIVE_URL = re.compile(r"^gno\.land/r/[A-Za-z0-9_./\-]{1,200}(:[^\s]{0,500})?$")   # rendered from the node
INDEX_URL = re.compile(r"^(gno\.land/[rp]/[A-Za-z0-9_./\-]{1,200}(\$source)?|user:g1[0-9a-z]{38}|tx:[0-9A-F]{64}|token:gno\.land/r/[A-Za-z0-9_./\-]{1,250})$")
NODES = {"main": chain.NODE, "test": os.environ.get("GNOSEARCH_NODE_TEST", "")}
# img-src 'self': chain pages may embed images, and loading them would let any realm author
# see who reads their page. The reader shows them as links instead. 'self' only lets the site's own icon load.
# script-src 'self': the markdown parser and the sanitizer that cleans chain pages are served from web/vendor, so no
# outside host can change the code that stands between a realm's text and the reader (2026-11-25).
CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' "
       "https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self'; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
# requests per second and burst, per visitor; crawlers getting 429 is by design
LIMITS = {"/mcp": (4, 20), "/api/search": (8, 30), "/api/page": (1, 6), "/api/stats": (1, 5), "/api/importers": (2, 10),
          "/api/auth": (0.2, 4)}  # a look and a recheck after each revoke; every one is a few node requests
KINDS = {"realm", "pkg", "code", "user", "token", "tx"}
LIVE_PER_SEC = 2  # live renders from the node for everyone together; above it, pages come from the index
# a live read waits at most LIVE_WAIT for the node's turn and LIVE_TIMEOUT for its answer, then the page comes
# from the index: renders take 15 to 90 ms, and a node that stopped answering held every page for 20 s (2026-12-05)
LIVE_TIMEOUT, LIVE_WAIT = 4, 1
# Index reads run in WORKERS worker processes (pool.py, 2026-12-06), one per core the server may use. A request waits
# up to WAIT seconds for its turn, then gets 503, and a worker that has not answered after CALL_TIMEOUT is replaced.
# A turn is taken only around the index read itself: a page read live from the node, or an Auth look asking it,
# holds none.
WORKERS, WAIT, CALL_TIMEOUT = int(os.environ.get("GNOSEARCH_WORKERS", "4")), 10, 10
POOL = pool.Pool(WORKERS, CALL_TIMEOUT)
# /api/auth reads the index in a turn like the rest, then asks the node outside it (a few paced requests that
# would hold a turn for seconds): each look is charged its node requests (auth.charge, one budget per node for all
# visitors), then waits for its node's line (auth.Line: one look at a time per node, in order), all within the
# look's auth.BUDGET from its request; when either cannot take it, 503 at once with Retry-After


class Bucket:
    def __init__(self):
        self.lock, self.b = threading.Lock(), {}

    def take(self, key, rate, burst):
        now = time.monotonic()
        with self.lock:
            if len(self.b) > 50_000:
                self.b.clear()
            tokens, t = self.b.get(key, (burst, now))
            tokens = min(burst, tokens + (now - t) * rate)
            if tokens < 1:
                self.b[key] = (tokens, now)
                return False
            self.b[key] = (tokens - 1, now)
            return True


visitors, live = Bucket(), Bucket()


class Handler(BaseHTTPRequestHandler):
    server_version = "gnosearch"
    sys_version = ""

    def log_message(self, *a):
        pass


    def visitor(self):
        # a local proxy or tunnel connects from this machine and names the real visitor; trust that header only then
        ip = self.client_address[0]
        return (self.headers.get("CF-Connecting-IP") or ip)[:64] if ip == "127.0.0.1" else ip

    def index(self, name, *args):
        """pool.CALLS[name](*args) in a worker, in this visitor's turn (pool.Busy, pool.Failed)."""
        return POOL.call(self.visitor(), WAIT, name, *args)

    def send(self, code, body, ctype="application/json", cache="no-store", extra=()):
        b = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if self.path.startswith("/api/"):
            self.send_header("Access-Control-Allow-Origin", "*")  # the open API: wallets and explorers may call it
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(b)

    def do_POST(self):
        """/mcp: MCP over HTTP, without sessions (one request, one answer). The tools read this server's own
        API on this machine, naming the visitor, so each agent has the same rate limits as a person."""
        if urllib.parse.urlsplit(self.path).path != "/mcp":
            return self.send(404, {"error": "not found"})
        if not visitors.take((self.visitor(), "/mcp"), *LIMITS["/mcp"]):
            return self.send(429, {"error": "too many requests"}, extra=[("Retry-After", "2")])
        origin = self.headers.get("Origin")
        if origin and urllib.parse.urlsplit(origin).hostname != (self.headers.get("Host") or "").split(":")[0]:
            return self.send(403, {"error": "origin not allowed"})  # a web page may not drive an agent's tools
        try:
            size = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            size = -1
        if not 0 < size <= 65536:
            return self.send(413 if size > 65536 else 400, {"error": "a JSON-RPC message up to 64 KB is expected"})
        try:
            msg = json.loads(self.rfile.read(size))
        except ValueError:
            return self.send(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "not JSON"}})
        who = {"CF-Connecting-IP": self.visitor()}
        fetch = lambda route, **p: mcp.api(route, base=f"http://127.0.0.1:{PORT}", headers=who, **p)
        msgs = msg if isinstance(msg, list) else [msg]
        replies = [r for r in (mcp.handle(m, fetch) for m in msgs[:20] if isinstance(m, dict)) if r is not None]
        if not replies:
            return self.send(202, b"")  # notifications only
        return self.send(200, replies if isinstance(msg, list) else replies[0])

    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        q = dict(urllib.parse.parse_qsl(u.query[:2000]))
        if u.path in LIMITS and not visitors.take((self.visitor(), u.path), *LIMITS[u.path]):
            return self.send(429, {"error": "too many requests"}, extra=[("Retry-After", "2")])
        net = q.get("net", "main")
        if u.path.startswith("/api/") and net not in store.nets():
            return self.send(400, {"error": "unknown network"})
        try:
            if u.path == "/api/search":
                try:
                    n = max(1, min(int(q.get("n", 20)), 50))
                except ValueError:
                    n = 20
                try:
                    offset = max(0, min(int(q.get("offset", 0)), store.MAX_RESULTS - 1))
                except ValueError:
                    offset = 0
                term = q.get("q", "")[:200]
                kind = q.get("kind") or None
                if kind and kind not in KINDS:
                    return self.send(400, {"error": "unknown kind"})
                r = self.index("search", term, n, net, kind, offset)
                addr = term.strip()
                if offset == 0 and store.ADDR.match(addr) and not any(x["url"] == "user:" + addr for x in r["results"]):
                    # any address is findable, even one we never indexed: most exist only from genesis
                    r["results"].insert(0, {"url": "user:" + addr, "realm": "user:" + addr, "kind": "user",
                                            "title": f"{addr[:10]}…{addr[-4:]}", "snippet": "No transactions yet. Open it to see its balance.",
                                            "users": 0, "links": 0, "imports": 0, "txs": 0, "last": 0, "gnot": ""})
                return self.send(200, r)
            if u.path == "/api/page":
                url = q.get("u", "")
                if not (LIVE_URL.match(url) or INDEX_URL.match(url)):
                    return self.send(400, {"error": "bad page address"})
                realm, _, sub = url.partition(":")
                t0 = time.perf_counter()
                md, is_live = None, False
                if LIVE_URL.match(url) and NODES[net] and live.take("all", LIVE_PER_SEC, LIVE_PER_SEC * 2):
                    try:
                        md, is_live = store.clean(chain.render(realm, sub, NODES[net], LIVE_TIMEOUT, LIVE_WAIT), store.MD_MAX), True
                    except Exception:
                        pass
                if md is None:
                    # a turn only for the index: waiting on a node never holds one, so a slow node cannot stall searches
                    p = self.index("page", url, net)
                    if p:
                        md = p["md"] or ""
                    elif not url.startswith("user:"):
                        return self.send(404, {"error": "page not found"})
                if url.startswith("user:") and NODES[net] and live.take("all", LIVE_PER_SEC, LIVE_PER_SEC * 2):
                    # balance and vesting are live from the node, for indexed and never-indexed accounts alike
                    try:
                        acct, is_live = chain.account(url[5:], NODES[net], LIVE_TIMEOUT, LIVE_WAIT), True
                        live_md = store.account_md(url[5:], acct)
                        if md:  # the live lines go under the address, above the indexed activity
                            head, rest = md.split("\n")[:4], md.split("\n")[4:]
                            md = "\n".join(head + [l for l in live_md.splitlines()[4:] if l.startswith("- ")] + rest)
                        else:
                            md = live_md
                    except Exception:
                        pass
                if md is None:
                    return self.send(503, {"error": "busy, try again"})
                funcs = []
                if not md.strip() and is_live:  # no page: list what the realm can do instead
                    try:
                        funcs = chain.funcs(realm, NODES[net], LIVE_TIMEOUT, LIVE_WAIT)[:60]
                    except Exception:
                        pass
                return self.send(200, {"url": url, "md": md, "live": is_live, "funcs": funcs,
                                       "took_ms": round((time.perf_counter() - t0) * 1000, 1)})
            if u.path == "/mcp":
                return self.send(405, {"error": "POST JSON-RPC messages here; this server keeps no event stream"},
                                 extra=[("Allow", "POST")])
            if u.path == "/api/auth":
                until = time.monotonic() + auth.BUDGET  # the look's time counts from here, its wait in line included
                addr, node = q.get("addr", "").strip(), NODES[net]
                if not auth.valid_addr(addr):
                    return self.send(400, {"error": "not a gno.land address"})
                if not node:
                    return self.send(503, {"error": "no node for this network"})
                try:  # the node's budget for every look together, then its line: refused at once when either is full,
                    # and before the index read when not even a one-request look would fit
                    auth.room(node, until)
                    rows, more, read_to = self.index("candidates", addr, net)
                    cost = auth.cost(rows)
                    auth.charge(node, cost)
                    try:
                        turn = auth.line(node).enter(cost, until)
                    except auth.Busy:
                        auth.charge(node, -cost)  # it never asked the node
                        raise
                except auth.Busy as e:
                    return self.send(503, {"error": "busy, try again"}, extra=[("Retry-After", str(e.retry))])
                try:
                    return self.send(200, auth.answer(addr, net, rows, more, read_to, node=node, until=until))
                except chain.QueryError:  # the sessions query failed (auth.answer): nothing half-known is shown
                    return self.send(503, {"error": "the chain did not answer, try again"}, extra=[("Retry-After", "5")])
                finally:
                    auth.line(node).leave(turn)
            if u.path == "/api/importers":
                path = q.get("u", "")
                if not re.fullmatch(r"gno\.land/[rp]/[A-Za-z0-9_./\-]{1,200}", path):
                    return self.send(400, {"error": "bad package path"})
                rows = self.index("importers", path, net)
                return self.send(200, {"path": path, "importers": [{"path": p, "kind": k, "users": u} for p, k, u in rows]})
            if u.path == "/api/stats":
                return self.send(200, {**self.index("stats", net), "nets": store.nets()})
            if u.path in STATIC:
                name, ctype = STATIC[u.path]
                if not os.path.exists(os.path.join(WEB, name)):
                    return self.send(404, {"error": "not found"})  # the logo files stay out of the public code
                with open(os.path.join(WEB, name), "rb") as f:
                    body = f.read()
                if SITE and ctype.startswith("text/html"):
                    body = body.replace(b'content="/', b'content="' + SITE.encode() + b"/")
                # a vendored library's name carries its version, so its content never changes: browsers keep it a year
                keep = name.startswith("vendor/")
                return self.send(200, body, ctype, "public, max-age=31536000, immutable" if keep else "no-cache")
            return self.send(404, {"error": "not found"})
        except (BrokenPipeError, ConnectionResetError):
            return  # the visitor left: each key typed drops the search before it; answering again only fails again
        except pool.Busy:
            return self.send(503, {"error": "busy, try again"}, extra=[("Retry-After", "2")])
        except pool.Failed as e:
            return self.send(500, {"error": str(e)})
        except Exception as e:
            pool.note(pool.failure(u.path, e))
            return self.send(500, {"error": type(e).__name__})


class Server(ThreadingHTTPServer):
    # connections not accepted yet wait in this queue; past it the kernel drops them and the caller tries again a
    # second or more later. At the default 5, 300 searches sent at once took up to 6.6 s (2026-12-06); at 128 a fifth
    # of them still waited a second; at 1024 all were answered within 0.6 s.
    request_queue_size = 1024


def main():
    for n in store.nets():
        store.db(n)  # the index files gain new tables and columns here, once, before any worker reads them
    POOL.start()
    print(f"serving {os.path.realpath(WEB)} on {BIND}:{PORT} with {WORKERS} workers, " + ", ".join(
        f"{n}: index {store.path(n)} node {NODES[n] or 'none'}" for n in store.nets()), flush=True)
    Server((BIND, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
