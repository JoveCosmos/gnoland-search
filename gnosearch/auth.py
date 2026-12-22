"""What can act for a wallet (GET /api/auth): the session keys it gave and the token approvals it gave that still
hold, read live from the node for one address at a time.

Nothing here signs or sends: the Auth page builds the revoke messages from these rows and the person's own wallet
signs them. Session keys live in the chain's auth store and are listed whole by one query. Approvals are what the
wallet last approved (store.approvals, folded from the indexer), each checked against the token itself, a package
at a time in one request ([]int64{Allowance(..), ..}), since a spender may have used part or all of it since.
"""
import base64
import hashlib
import math
import re
import threading
import time

from . import chain, store

ROWS_MAX = 60      # approvals checked per request, the most recent first; the rest wait for a revoke and a recheck
PKGS_MAX = 12      # packages per request, one node request each (paced like every node request)
SESSIONS_MAX = 50  # a longer session list is not the chain's (it allows 16 an account) and fails the look
# the key types a revoke of one session can name (the key's bytes in the PubKey message); any other key the chain
# takes (a multisig) is listed too and goes with Revoke all
ONE_KEY = {"/tm.PubKeySecp256k1": 33, "/tm.PubKeyEd25519": 32}
# The node is shared with the live pages and answers one request at a time (chain._get): every Auth request waits
# at most NODE_WAIT for its turn and NODE_TIMEOUT for the answer, and a look stops asking BUDGET seconds after its
# request came, its wait in line included, showing what is left as not checked. With the crawler's defaults (no limit
# on the wait, 20 s an answer) a slow node held one look for minutes, over a dozen requests (2026-12-05).
NODE_TIMEOUT, NODE_WAIT, BUDGET = 4, 3, 15
LATE_BLOCKS = 200  # approvals read this far behind the node's block (about 12 minutes) are said to be incomplete
ANSWER_SECS = 0.1  # a node request's own time on top of chain.GAP, for the line's estimate of the looks ahead
# All looks together ask one node at most NODE_PER_SEC times a second, in bursts of NODE_BURST (two whole looks): a
# visitor's own limit let a few addresses keep both Auth slots asking, a dozen paced requests a look, which also took
# the node's turn from the live pages (2026-12-07). A look is charged its requests (cost) before it waits for a slot,
# and one the budget cannot cover now is refused at once (Busy) with the seconds until it can.
NODE_PER_SEC, NODE_BURST = 1.0, 2 * (1 + PKGS_MAX)
UNLIMITED = 2 ** 62  # an approval this large is "unlimited" in every way that matters to its owner


class Busy(Exception):
    """The node's budget for Auth is spent for now: try again after `retry` seconds."""

    def __init__(self, retry):
        super().__init__(f"try again in {retry} s")
        self.retry = retry


_left, _left_lock = {}, threading.Lock()  # per node: (requests left, when that was counted)


def charge(node, n, now=None):
    """Take n requests from the node's budget, or take nothing and raise Busy with the whole seconds until there are
    n. A negative n gives requests back (a look that never asked)."""
    now = time.monotonic() if now is None else now
    with _left_lock:
        left, t = _left.get(node, (NODE_BURST, now))
        left = min(NODE_BURST, left + (now - t) * NODE_PER_SEC)
        if n > left:
            _left[node] = (left, now)
            raise Busy(max(1, math.ceil((n - left) / NODE_PER_SEC)))
        _left[node] = (min(NODE_BURST, left - n), now)


class _Ticket:
    __slots__ = ("cost", "ready")

    def __init__(self, cost):
        self.cost, self.ready = cost, threading.Event()


class Line:
    """The looks on one node, one at a time in the order they came (2026-12-07). The node answers one request at a
    time anyway (chain._get), so two looks at once only made both slower; and two slots shared by both networks, taken
    outside the look's budget, let mainnet looks leave the testnet none, served looks take 25 s, and most of a crowd
    wait 10 s for a 503. A look waits inside its budget: refused at once when the looks ahead would take the time it
    has left, and given up while waiting when only one request's time is left."""

    def __init__(self):
        self.lock, self.waiting, self.running, self.ahead = threading.Lock(), [], None, 0

    def check(self, cost, until):
        """Busy, with the seconds until the looks ahead are done, when they would take the time `until` leaves."""
        per = chain.GAP + ANSWER_SECS
        with self.lock:
            if (self.ahead + cost) * per > until - time.monotonic():
                raise Busy(max(1, math.ceil(self.ahead * per)))

    def enter(self, cost, until):
        """Wait for this node's turn, a look of `cost` requests that must end by `until` (time.monotonic): the ticket
        to leave() with, or Busy with the seconds until the looks ahead are done."""
        per, t = chain.GAP + ANSWER_SECS, _Ticket(cost)
        with self.lock:
            if (self.ahead + cost) * per > until - time.monotonic():
                raise Busy(max(1, math.ceil(self.ahead * per)))
            self.ahead += cost
            if self.running is None:
                self.running = t
                return t
            self.waiting.append(t)
        t.ready.wait(max(0.0, until - per - time.monotonic()))
        with self.lock:  # a hand-over sets running under this lock, so one that lands as the wait runs out is kept
            if self.running is t:
                return t
            self.waiting.remove(t)
            self.ahead -= cost
            raise Busy(max(1, math.ceil(self.ahead * per)))

    def leave(self, t):
        """The look is done: the next in line goes."""
        with self.lock:
            self.ahead -= t.cost
            self.running = self.waiting.pop(0) if self.waiting else None
            if self.running:
                self.running.ready.set()


_lines, _lines_lock = {}, threading.Lock()


def line(node):
    """The node's Line: one per node, so a look on one network never waits for the other's."""
    with _lines_lock:
        return _lines.setdefault(node, Line())


def room(node, until):
    """Busy when this node could not take even a one-request look now (its budget spent, or its line longer than the
    time `until` leaves), taking nothing: a crowd is turned away before each of its looks reads the index."""
    now = time.monotonic()
    with _left_lock:
        left, t = _left.get(node, (NODE_BURST, now))
        left = min(NODE_BURST, left + (now - t) * NODE_PER_SEC)
    if left < 1:
        raise Busy(max(1, math.ceil((1 - left) / NODE_PER_SEC)))
    line(node).check(1, until)


_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"


def _polymod(values):
    chk = 1
    for v in values:
        b = chk >> 25
        chk = (chk & 0x1ffffff) << 5 ^ v
        for i, g in enumerate((0x3b6a57b2, 0x26508e6d, 0x1ea119fa, 0x3d4233dd, 0x2a1462b3)):
            chk ^= g if (b >> i) & 1 else 0
    return chk


def _hrp(hrp):
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def valid_addr(addr):
    """A gno.land address with a good checksum: the node answers anything else with an error, and a typo
    should read as a typo, not as an account with nothing given."""
    if not isinstance(addr, str) or not store.ADDR.match(addr):
        return False
    return _polymod(_hrp("g") + [_CHARSET.index(c) for c in addr[2:]]) == 1


def pkg_addr(path):
    """The address of a realm: the first 20 bytes of sha256("pkgPath:" + path), as the chain derives it. A
    spender that is a realm (a router, a pool) is shown by its path."""
    data, acc, bits, five = hashlib.sha256(("pkgPath:" + path).encode()).digest()[:20], 0, 0, []
    for byte in data:
        acc, bits = (acc << 8) | byte, bits + 8
        while bits >= 5:
            bits -= 5
            five.append((acc >> bits) & 31)
    if bits:
        five.append((acc << (5 - bits)) & 31)
    pm = _polymod(_hrp("g") + five + [0] * 6) ^ 1
    return "g1" + "".join(_CHARSET[c] for c in five + [(pm >> 5 * (5 - i)) & 31 for i in range(6)])


_realms, _realms_lock = {}, threading.Lock()


def realm_at(addr, net="main"):
    """The realm path at an address, if it is an indexed realm. The map is rebuilt when the realm count changes."""
    c = store.db(net)
    n = c.execute("select count(*) from realms where realm like 'gno.land/r/%'").fetchone()[0]
    with _realms_lock:
        have = _realms.get(net)
        if not have or have[0] != n:
            have = _realms[net] = (n, {pkg_addr(r): r for (r,) in c.execute("select realm from realms where realm like 'gno.land/r/%'")})
    return have[1].get(addr)


def who(addr, net="main"):
    """How a spender is known: a realm's path (derived from the address, so it cannot lie), an account's username
    from the name registry, or nothing. Never a validator's name, which the account page's title falls back to: anyone
    may register one, in free words ("GnoSwap Router"), and an account given an approval would read as the realm a
    person trusts (2026-12-07)."""
    r = realm_at(addr, net)
    if r:
        return r
    row = store.db(net).execute("select md from pages where url=?", ("user:" + addr,)).fetchone()
    names = re.findall(r"^- Username (\S+)$", row[0] or "", flags=re.M) if row else []  # crawl.users, oldest first
    return names[-1] if names else ""


def candidates(addr, net="main"):
    """The index's part (a turn of the server's): what the owner last approved, named, with its token. A token the
    index cannot tell (not in the indexer's token list, or one of several in its realm) has decimals None: its
    amounts are base units, never read as whole tokens (2026-12-07: a 6-decimal token not in that list showed every
    amount a million times too large). With them, whether there are more, and the block approvals were read to."""
    read_to = int(store.meta("approvals_height", net=net) or 0)  # before the rows: it may only say too little
    rows = store.approvals_of(addr, net, ROWS_MAX + 1)
    out = []
    for pkg, shape, ref, spender, amt, height, tx, rtype in rows[:ROWS_MAX]:
        tok = store.token_of(pkg, ref or None, net) if shape != "operator" else None
        out.append({"pkg": pkg, "shape": shape, "ref": ref, "spender": spender, "who": who(spender, net),
                    "amount": amt, "height": height, "tx": tx, "rtype": rtype,
                    "symbol": tok[0] if tok else (ref or ""), "token": tok[1] if tok else "", "decimals": tok[2] if tok else None})
    return out, len(rows) > ROWS_MAX, read_to


def amount_text(raw, decimals):
    """An amount in whole tokens, or in base units when the decimals are not known (None)."""
    return "unlimited" if int(raw) >= UNLIMITED else store.amount(int(raw), decimals or 0)


def _groups(rows):
    """Rows by package and read, in order, each with whether a look asks the node about it: a read the search
    knows how to make, for at most PKGS_MAX packages."""
    groups, out, asked = {}, [], 0
    for r in rows:
        groups.setdefault((r["pkg"], r["shape"], r["rtype"]), []).append(r)
    for (pkg, shape, rtype), rs in groups.items():
        ask = rtype in store.INTS | {"bool"} and asked < PKGS_MAX
        asked += ask
        out.append((pkg, shape, rtype, rs, ask))
    return out


def cost(rows):
    """The node requests one look at these rows makes: the session list, then one per package asked."""
    return 1 + sum(ask for *_, ask in _groups(rows))


def _limits(until):
    """(wait, timeout) for one node request of a look that must end by `until` (None: no end), so that the look
    ends near its budget; (0, 0) when its time is up."""
    left = NODE_WAIT + NODE_TIMEOUT if until is None else until - time.monotonic()
    return (min(NODE_WAIT, left), min(NODE_TIMEOUT, left)) if left > 0 else (0, 0)


def live(addr, rows, node=None, until=None):
    """Ask each token whether its approvals still hold, one request per package, and keep those that do.
    A package whose answer cannot be read, or is not asked before `until` (time.monotonic), keeps its rows
    marked unchecked: shown, never silently dropped."""
    kept = []
    for pkg, shape, rtype, rs, ask in _groups(rows):
        wait, timeout = _limits(until)
        if not ask or not wait:
            kept += [{**r, "checked": False} for r in rs]
            continue
        # every value put into the expression was checked when it was stored: addresses, and symbols by SYMBOL
        calls = [f'IsApprovedForAll("{addr}","{r["spender"]}")' if shape == "operator" else
                 f'Allowance("{r["ref"]}","{addr}","{r["spender"]}")' if shape == "factory" else
                 f'Allowance("{addr}","{r["spender"]}")' for r in rs]
        try:
            out = chain.evaluate(pkg, f"[]{rtype}{{{','.join(calls)}}}", node=node, timeout=timeout, wait=wait)
            vals = re.findall(r"\((-?\d+|true|false) [a-z0-9]+\)", out)
        except Exception:  # the node's error, a timeout, no turn in time or an answer of another shape: one package unchecked
            vals = []
        if len(vals) != len(rs):
            kept += [{**r, "checked": False} for r in rs]
            continue
        for r, v in zip(rs, vals):
            if v == "true":
                kept.append({**r, "checked": True, "amount": "1"})
            elif v not in ("false", "0") and not v.startswith("-"):
                kept.append({**r, "checked": True, "amount": v})
    return kept


def session_rows(raw, now=None):
    """The node's session list as rows the page can show and revoke. Every field is chain input, and every session
    the node lists is shown: one whose key a revoke of one session cannot name (ONE_KEY) has key None, and the page
    takes it back with Revoke all. An entry that is not a session account fails the look (chain.QueryError), like a
    list that was not read: a list with one left out would read as all of them (2026-12-07: a session given to a
    multisig key was left out, and a wallet with only that one read as all clear)."""
    now = now if now is not None else int(time.time())
    if not isinstance(raw, list) or len(raw) > SESSIONS_MAX:
        raise chain.QueryError("sessions: not a session list")
    text = lambda v: v if isinstance(v, str) else "" if v is None else None
    out = []
    for s in raw:
        b = s.get("BaseSessionAccount") if isinstance(s, dict) else None
        a = b.get("BaseAccount") if isinstance(b, dict) else None
        addr = a.get("address") if isinstance(a, dict) else None
        if not valid_addr(addr):  # so s, b and a are objects
            raise chain.QueryError("sessions: an entry that is not a session account")
        paths, limit, used = s.get("allow_paths") or [], text(b.get("spend_limit")), text(b.get("spend_used"))
        if not isinstance(paths, list) or limit is None or used is None:
            raise chain.QueryError("sessions: an entry that is not a session account")
        key = a.get("public_key") if isinstance(a.get("public_key"), dict) else {}
        typ, val = key.get("@type"), key.get("value")
        try:
            one = ONE_KEY.get(typ) == len(base64.b64decode(val, validate=True))
        except (TypeError, ValueError):
            one = False
        num = lambda v: int(v) if re.fullmatch(r"\d{1,19}", str(v)) else 0  # absent when 0 (omitempty)
        exp, period, reset = num(b.get("expires_at")), num(b.get("spend_period")), num(b.get("spend_reset"))
        paths = [store.clean(p, 200) for p in paths[:16] if isinstance(p, str)]
        limit, used = store.clean(limit, 300), store.clean(used, 300)
        if period and now >= reset + period:
            # the period ran out: the chain counts nothing spent until the session spends again, while the stored
            # spend_used still holds the old period's total (2026-12-07: a live session showed a third of its
            # 10,000 GNOT spent when it could spend all of it)
            used = ""
        out.append({"addr": addr, "key": {"type": typ, "value": val} if one else None, "expires": exp,
                    "expired": bool(exp and exp <= now), "paths": paths, "limit": limit,
                    "limit_text": store.coins_text(limit) if limit else "",
                    "used": used, "used_text": store.coins_text(used) if used else "", "period": period})
    return out


def answer(addr, net, rows, more, read_to=None, node=None, until=None):
    """The node's part: live sessions and the approvals that hold, ready for the page, ending near `until` (the
    look's budget from its request; BUDGET from now if None). A sessions list that cannot be read fails the whole
    look (chain.QueryError): half of what can act for a wallet must not read as all of it."""
    until = time.monotonic() + BUDGET if until is None else until
    wait, timeout = _limits(until)
    try:
        if not wait:
            raise TimeoutError("the look's time is up")
        raw = chain.sessions(addr, node=node, timeout=timeout, wait=wait)
    except Exception as e:  # no answer, a timeout, no turn in time or an answer of another shape
        raise chain.QueryError(f"sessions: {type(e).__name__}") from e
    sessions = session_rows(raw)
    approvals = []
    for r in live(addr, rows, node=node, until=until):
        r = {k: v for k, v in r.items() if k != "rtype"}
        r["amount_text"] = "" if r["shape"] == "operator" else amount_text(r["amount"], r["decimals"])
        approvals.append(r)
    # the block the look ended at, which the page shows rather than a clock: the chain's own measure, the same on every
    # screen (2026-12-08). A query's own answer says Height 0 on gno, so the node is asked once more; no answer, no block
    height = None
    try:
        wait, timeout = _limits(until)
        height = chain.height(node=node, timeout=timeout, wait=wait) if wait else None
    except Exception:
        pass
    # which approvals there are comes from the index, only what they still allow is asked live: with the index standing
    # still, a new one was missing under "All clear, checked at" the newest block (2026-12-22)
    late = height is not None and read_to is not None and height - read_to > LATE_BLOCKS
    return {"addr": addr, "net": net, "sessions": sessions, "approvals": approvals, "more": more,
            "checked_at": int(time.time()), "height": height, "approvals_height": read_to, "approvals_late": late}
