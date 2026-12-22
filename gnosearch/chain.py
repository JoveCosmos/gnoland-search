"""Read-only ABCI queries on a gno.land node.

Every request from one process to one node is paced, so a crawl never crowds the node it reads from
(GNOSEARCH_NODE_GAP seconds apart, 0.5 by default) and callers run one at a time. The web server reads two
nodes (mainnet and testnet), each paced on its own, and passes a short timeout and wait: a visitor who
cannot have the node quickly gets the indexed copy instead of a place in a growing queue (2026-12-05).
"""
import base64
import json
import os
import threading
import time
import urllib.parse
import urllib.request

NODE = os.environ.get("GNOSEARCH_NODE", "http://127.0.0.1:26657")  # a gno.land node's RPC
GAP = float(os.environ.get("GNOSEARCH_NODE_GAP", "0.5"))
# vm/qpaths lists 1,000 paths unless the query asks for more, and never more than 10,000, with no paging
# (2026-11-25: the testnet passed 900 realms while every crawl took the first 1,000 as the whole chain)
PATHS_MAX = 10_000
# Bytes of one node answer read. The node cuts every vm answer at 1 MiB (1.4 MB as base64 in the JSON), but nothing
# cuts an account's session list but the transactions that made it: 16 sessions of 1 MB of allowed paths each, about
# 21 MB as the node sends it, all held in the web server to show one look (2026-12-07). A longer answer is an error.
ANSWER_MAX = 4 << 20

_paces, _paces_lock = {}, threading.Lock()  # per node: its lock and when its last request ended


class QueryError(Exception):
    pass


class NodeBusy(TimeoutError):
    """The node's turn did not come in time: it was never asked."""


_mine = threading.local()


def held():
    """Seconds the last request of this thread kept its node's turn, 0 when it never got it."""
    return getattr(_mine, "held", 0.0)


def _get(url, timeout, wait=None):
    """wait: seconds to wait for this node's turn, None for as long as it takes (the crawler). One node that
    stopped answering held every caller for its 20 s timeout, the other network's pages too (2026-12-05)."""
    with _paces_lock:
        lock, last = _paces.setdefault(urllib.parse.urlsplit(url).netloc, (threading.Lock(), [0.0]))
    _mine.held = 0.0
    if not lock.acquire(timeout=-1 if wait is None else wait):
        raise NodeBusy("the node is busy")
    t0 = time.monotonic()
    try:  # one request at a time per node, GAP apart
        gap = last[0] + GAP - t0
        if gap > 0:
            time.sleep(gap)
            t0 = time.monotonic()
        with urllib.request.urlopen(url, timeout=timeout) as r:
            body = r.read(ANSWER_MAX + 1)
    finally:
        last[0] = time.monotonic()
        _mine.held = last[0] - t0
        lock.release()
    if len(body) > ANSWER_MAX:  # not the node's answer about the query (QueryError): a request that failed
        raise ValueError(f"the node's answer is longer than {ANSWER_MAX} bytes")
    return json.loads(body)


# The node stops a query that runs past its wall-clock limit and answers with this error, which depends on how busy
# it is: no answer about the package, so it is a timeout, never a QueryError (2026-12-07: read as one, it marked a
# token's package as having no approvals for good, and saved a realm whose Render ran out of time as having no page).
NODE_TIMEOUT_ERROR = "/std.QueryTimeoutError"


def abci(path, data, timeout=20, node=None, wait=None):
    q = urllib.parse.urlencode({"path": f'"{path}"', "data": "0x" + data.encode().hex()})
    resp = _get(f"{node or NODE}/abci_query?{q}", timeout, wait)["result"]["response"]["ResponseBase"]
    if resp.get("Error"):
        if isinstance(resp["Error"], dict) and resp["Error"].get("@type") == NODE_TIMEOUT_ERROR:
            raise TimeoutError("the node's own time limit for a query")
        raise QueryError((resp.get("Log") or "query error")[:300])
    return base64.b64decode(resp.get("Data") or b"").decode("utf-8", "replace")


def paths(prefix):
    """All package paths under a prefix, e.g. 'gno.land/r/'. A list as long as the node's cap may be cut
    short, and a crawl that trusts it drops every path past the cut, so that is an error."""
    out = [p.strip() for p in abci(f"vm/qpaths?limit={PATHS_MAX}", prefix).splitlines() if p.strip()]
    if len(out) >= PATHS_MAX:
        raise QueryError(f"the node listed {len(out)} paths under {prefix}, its most; the list may be cut")
    return out


def inert_paths(prefix):
    """Deploys under a prefix that are parked until a package approver enables them (the "inert" code submission
    policy, gno v1.8): sent and accepted, but no package yet, so paths() does not list them. Capped like paths."""
    out = [p.strip() for p in abci(f"vm/qinertpaths?limit={PATHS_MAX}", prefix).splitlines() if p.strip()]
    if len(out) >= PATHS_MAX:
        raise QueryError(f"the node listed {len(out)} parked paths under {prefix}, its most; the list may be cut")
    return out


def render(realm, sub="", node=None, timeout=20, wait=None):
    """A realm page as markdown. realm = 'gno.land/r/x/y', sub = the part after ':'."""
    return abci("vm/qrender", f"{realm}:{sub}", timeout, node, wait)


def funcs(realm, node=None, timeout=20, wait=None):
    """Exported function names of a realm, for realms without a page."""
    import re
    return sorted(set(re.findall(r'"FuncName":"([A-Z]\w{0,63})"', abci("vm/qfuncs", realm, timeout, node, wait))))


def signatures(pkg, node=None):
    """Exported functions of a package with their parameters and results: [{FuncName, Params, Results}],
    each param {Name, Type}. A crossing function lists its realm argument first (Type names .uverse.realm);
    a transaction never passes that one."""
    return json.loads(abci("vm/qfuncs", pkg, node=node) or "[]")


def evaluate(pkg, expr, node=None, timeout=20, wait=None):
    """A read-only expression evaluated inside a package (vm/qeval), as the node prints it: '(5 int64)',
    '(slice[(0 int64),(7 int64)] []int64)'. Several calls in one composite literal take one request."""
    return abci("vm/qeval", f"{pkg}.{expr}", timeout, node, wait)


def sessions(addr, node=None, timeout=20, wait=None):
    """The session keys an account has given (tm2 auth): the node's JSON list, [] when there are none.
    Expired ones stay listed until revoked."""
    raw = abci(f"auth/accounts/{addr}/sessions", "", timeout, node, wait).strip()
    return json.loads(raw) if raw and raw != "null" else []


def files(pkg):
    """File names of a package or realm."""
    return [f.strip() for f in abci("vm/qfile", pkg).splitlines() if f.strip()]


def file(pkg, name):
    return abci("vm/qfile", f"{pkg}/{name}")


def account(addr, node=None, timeout=20, wait=None):
    """An account's state from the node (balance, vesting, signed count), or None if it has none.
    Most mainnet accounts exist only from the genesis airdrop (3.26 million) and never transacted,
    so they are looked up live instead of indexed (2026-11-15)."""
    raw = abci("auth/accounts/" + addr, "", timeout, node, wait)
    if not raw.strip() or raw.strip() == "null":
        return None
    a = json.loads(raw).get("BaseAccount") or {}
    return a if a.get("address") == addr else None


def height(node=None, timeout=10, wait=None):
    return int(_get(f"{node or NODE}/status", timeout, wait)["result"]["sync_info"]["latest_block_height"])
