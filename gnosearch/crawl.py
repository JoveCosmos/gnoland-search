"""Crawls gno.land: renders each realm's pages and follows its sub-page links, reads the source of
packages and realms once, and builds account and transaction entries from the indexer.

Usage: python3 -m gnosearch.crawl follow    # always on: renders again the realms each new block calls or deploys
       python3 -m gnosearch.crawl recheck   # hourly: the realms that change on their own, and a slice of the others
       python3 -m gnosearch.crawl full      # daily, off-peak: missing and failed renders, source, usage and signals
The network is whatever GNOSEARCH_DB, GNOSEARCH_NODE and GNOSEARCH_CHAIN say; where() prints them.
"""
import collections
import math
import re
import os
import sys
import time

from . import chain, indexer, store

MAX_PAGES = 30   # sub-pages crawled per realm
MAX_DEPTH = 2
USAGE_BLOCKS = 740_000  # about 30 days of blocks, for the usage ranking
FILE_BUDGET = 1500      # source files read per full run; code never changes, so the rest follow next run
SRC_MAX = 40_000        # characters of one file kept
DROP_MAX = 0.1          # share of indexed paths one full crawl may drop; paths never leave the chain
FAILS_MAX = 5           # realms in a row whose crawl failed before a crawl asks the node whether it is up
# Rendering every realm every night took as long as the chain was big (testnet: 53 minutes for 2,175 realms on
# 2026-12-05, killed at its hour on 2026-12-06 with 2,763), though follow renders a called realm again within a
# block or two: only pages that change without a call need another look, and recheck learns which (2026-12-08).
# Seconds one recheck spends rendering, checked between realms (a realm is never cut halfway); the rest waits an hour.
RECHECK_BUDGET = float(os.environ.get("GNOSEARCH_RECHECK_BUDGET", "600"))
SELF_DAYS = 7           # a realm stays in the self-changing set this long after it last changed on its own
SELF_EVERY = 4 * 3600   # and is rendered again by recheck once its last turn is this old, a few times a day
ROUND = 168             # hourly rechecks in which the discovery slices go round all the others once: a week
DISCOVER_MIN = 5        # realms in one discovery slice at least
LATE = 6 * 86400        # a realm whose turn is this old joins the next slice, so none waits a week (the health check)
MSG_READS = 2           # reads of transactions with several messages per follow step (messages)
SETTLE = 10             # seconds after a change before the indexer is asked for calls: it reads a block a little late
IMPORT = re.compile(r'"(gno\.land/[pr]/[A-Za-z0-9_./\-]{1,200})"')

LINK = re.compile(r"""(?:\]\(|href=["'])(/r/[^)"'\s#]+)""")


def one_line(e):
    # node errors span lines (stack traces); a log line per event keeps the logs readable
    return " ".join(str(e).split())[:160]


def split(link):
    """'/r/x/y:sub' -> ('gno.land/r/x/y', 'sub'); skips source and help views."""
    path, _, sub = link.partition(":")
    if "$" in path or sub.startswith("$") or "$" in sub:
        return None
    return "gno.land" + path.rstrip("/"), sub


def unlink(t, mark, keep):
    """t with every mark...](...) gone (mark is "![" or "["), its words kept or a space left. One pass: as a pattern,
    [^\\]]* read to the end of the page from every "[", so one realm of 200,000 "[" held the crawler for minutes, and no
    page of that network was renewed meanwhile (2026-12-22)."""
    out, done, close, end, at = [], 0, -1, -1, t.find(mark)
    while at >= 0:
        words = at + len(mark)
        if close < words:
            close = t.find("]", words)
        if close < 0:
            break
        if t.startswith("(", close + 1):
            if end < close + 2:
                end = t.find(")", close + 2)
            if end < 0:
                break
            out += (t[done:at], t[words:close] if keep else " ")
            done = end + 1
            at = t.find(mark, done)
        else:
            at = t.find(mark, at + 1)
    return "".join(out) + t[done:]


def upto(t, last):
    """t in two: up to its last `last`, and the rest, where a pattern that ends in it would only search in vain."""
    head, end, rest = t.rpartition(last)
    return head + end, rest


def text_of(md):
    t, rest = upto(md, "```")
    t = re.sub(r"```.*?```", " ", t, flags=re.S) + rest                # code blocks
    t = unlink(t, "![", False)                                         # images
    t = unlink(t, "[", True)                                           # links keep their words
    t, rest = upto(t, ">")
    t = re.sub(r"<[^>]+>", " ", t) + rest                              # html and gno tags
    t = re.sub(r"data:[^\s)]+", " ", t)                                # inline data blobs
    t = re.sub(r"[#>*_`|~\-]{1,}", " ", t)                             # markdown marks
    return re.sub(r"\s+", " ", t).strip()


def title_of(md, url):
    m = re.search(r"^\s{0,3}#{1,3}\s+(.+)$", md, flags=re.M)
    if m:
        # strip emphasis and link marks, but keep an underscore inside a name (memba_arcade_leaderboard_v1)
        marks = r"\*\*?|`|\[|\]|(?<!\w)_+|(?<!_)_+(?!\w)"
        head, rest = upto(m.group(1), ")")
        return (re.sub(marks + r"|\(.*?\)", "", head) + re.sub(marks, "", rest)).strip()[:160]
    return url.replace("gno.land/r/", "")


def crawl_realm(realm):
    """All pages of one realm, breadth first. Returns (pages, the other realms it links to). Only the node's
    own answer (QueryError) drops a page; a request that fails raises, because saving what a hiccup left
    would replace the realm's pages with fewer (2026-11-25)."""
    pages, seen, out = [], set(), set()
    queue = collections.deque([("", 0)])
    while queue and len(pages) < MAX_PAGES:
        sub, depth = queue.popleft()
        if sub in seen:
            continue
        seen.add(sub)
        try:
            md = store.clean(chain.render(realm, sub), store.MD_MAX)
        except chain.QueryError as e:
            if sub == "":  # no Render at all: still findable by name and functions
                try:
                    funcs = chain.funcs(realm)
                except Exception:
                    funcs = []
                body = "realm without a page. functions: " + " ".join(funcs)
                pages.append((realm, realm.replace("gno.land/r/", ""), body, ""))
            continue
        url = realm if sub == "" else f"{realm}:{sub}"
        pages.append((url, title_of(md, url), text_of(md), md))
        for link in LINK.findall(md):
            s = split(link)
            if not s:
                continue
            other, osub = s
            if other == realm:
                if depth + 1 <= MAX_DEPTH and osub not in seen:
                    queue.append((osub, depth + 1))
            else:
                out.add(other)
    return pages, out


class Tally:
    """What one crawl did, filled as it goes, so a crawl that stops still says it: the realms rendered and failed,
    and for each realm whose markdown a scheduled crawl found changed, (its store.before, when that was seen)."""

    def __init__(self):
        self.rendered, self.failed, self.changed = [], [], {}


def node_down():
    try:
        chain.height()
        return False
    except Exception:
        return True


def crawl(realms, h, budget=None, turn=False, tally=None):
    """Crawl realms one after another, in the order given, and start none once budget seconds have passed (a realm
    is never cut halfway). A realm whose pages are saved notes when (realms.crawled_at, whether they changed or not).
    One whose render fails keeps its pages; in a scheduled crawl (turn: full, recheck) it has had its turn and waits
    behind the others (store.failed), while follow leaves it its place in line. FAILS_MAX failures in a row stop the
    crawl if the node then does not answer its status either; when it does, those realms failed on their own (a
    Render past the node's time limit), and stopping there would let a few such realms stop every run. Returns the
    Tally; the realms after the last one in it are left for a later run. Sequential on purpose, so a crawl never
    crowds the node it reads from. Inbound votes are read from the stored pages (inbound), not from one run's renders."""
    t0, fails, tally = time.monotonic(), 0, tally if tally is not None else Tally()
    for r in realms:
        if budget is not None and time.monotonic() - t0 >= budget:
            break
        ts = int(time.time())
        try:
            pages, _ = crawl_realm(r)
        except Exception as e:  # its pages stay as they were until a crawl gets through
            print("crawl error:", r, one_line(e), flush=True)
            if turn:
                store.failed(r, ts)
            tally.failed.append(r)
            fails += 1
            if fails >= FAILS_MAX:
                if node_down():
                    raise RuntimeError(f"{fails} realms in a row could not be crawled and the node does not answer; is it up?")
                fails = 0
            continue
        fails = 0
        was = store.before(r) if turn else None
        # only the node's own answer, the markdown: a change to how the crawler reads a title or text rewrites pages
        # that did not change, and every realm would have looked as if it changed on its own
        if store.put_realm(r, pages, ts, h) == 2 and turn:
            tally.changed[r] = (was, time.monotonic())
        tally.rendered.append(r)
    return tally


def plan(realms, state, now):
    """What one recheck renders, in this order: (due, discovery). due: the realms of the self-changing set (a change
    on their own within SELF_DAYS) whose last turn is SELF_EVERY old, the oldest first. discovery: a slice of the
    others, those never rendered first, then the longest since their turn (follow's renders count), sized so that
    ROUND hourly runs go round them all (slice_size), so a realm that starts changing on its own is found within a
    week; and every one whose turn is LATE old, so runs missed or cut short catch up before the health check's week.
    state = store.renders()."""
    def at(r):
        return store.turn(state.get(r))
    due = sorted((r for r in realms if in_set(state.get(r), now) and (at(r) or 0) <= now - SELF_EVERY), key=lambda r: (at(r) or 0, r))
    rest = sorted((r for r in realms if not in_set(state.get(r), now)), key=lambda r: (at(r) is not None, at(r) or 0, r))
    late = sum((at(r) or 0) <= now - LATE for r in rest)
    return due, rest[:max(slice_size(len(realms)), late)]


def in_set(s, now):
    """Whether a realm (its store.Render) is in the self-changing set: it changed on its own within SELF_DAYS."""
    return s is not None and s.self_at is not None and s.self_at >= now - SELF_DAYS * 86400


def slice_size(n):
    """Realms in one discovery slice when the chain has n: enough that ROUND hourly runs go round them all."""
    return max(DISCOVER_MIN, math.ceil(n / ROUND))


def unrendered(realms, state):
    """The realms a full crawl renders: those with no rendered pages, those whose last render failed (a scheduled
    one, failed after crawled) and those follow took a call to and could not render after it (call after crawled),
    in that order, the longest waiting first. state = store.renders()."""
    def after(t, s):
        return t is not None and (s.crawled is None or t > s.crawled)
    new = sorted(r for r in realms if not (r in state and state[r].pages))
    old = [r for r in realms if r in state and state[r].pages and (after(state[r].failed, state[r]) or after(state[r].call, state[r]))]
    return new + sorted(old, key=lambda r: (store.turn(state[r]) or 0, r))


def inbound(realms):
    """Inbound votes from the stored pages of realms (the live ones): for each realm linked to, the distinct other
    namespaces whose pages link to it, so a link repeated a thousand times, or twenty realms of one owner linking to
    their own target, is one vote (or none). Read from the index, not from one night's renders, so a realm left for a
    later night still votes (2026-12-08). The text is the one crawl_realm read the links from: the render as cleaned
    and cut (store.clean, MD_MAX) before both, which storing it again leaves unchanged."""
    votes, live = collections.defaultdict(set), set(realms)
    for r, md in store.db().execute("select realm, md from pages where kind='realm'"):
        if r not in live:
            continue
        for link in LINK.findall(md or ""):
            s = split(link)
            if s and store.namespace(s[0]) != store.namespace(r):
                votes[s[0]].add(store.namespace(r))
    return {t: len(v) for t, v in votes.items()}


def follow_height():
    """The last block whose calls follow has taken (meta follow_height; meta height before follow wrote its own)."""
    return int(store.meta("follow_height") or store.meta("height") or 0)


def calls_above(h):
    """The realms the indexer lists as called or deployed above height h (follow's): those follow has not rendered
    again yet. None when it cannot say: follow is more than FOLLOW_SPAN blocks behind, or the indexer cannot be read."""
    try:
        if indexer.top_height() - h > indexer.FOLLOW_SPAN:
            print(f"follow is more than {indexer.FOLLOW_SPAN} blocks behind the indexer", flush=True)
            return None
        return indexer.touched_since(h)[0]
    except Exception as e:
        print("indexer error:", one_line(e), flush=True)
        return None


def learn(changed, since):
    """Mark the realms that changed on their own (store.self_changed), from those whose markdown a scheduled crawl
    found changed (Tally.changed). A realm changed on its own when it had been rendered before, follow took no call to it
    after that render (realms.call_at, noted even when follow's own render after the call failed), and the indexer
    lists no call to it above since, follow's height when the run began: a call follow has not taken yet explains a
    change too. Changes to a realm that shows the time, or reads other realms, are what this finds. The indexer is
    asked SETTLE seconds after the last change at the earliest, since it reads a block a little after the node has
    run it. Returns the realms marked, or None when the indexer could not say (then none is marked)."""
    own = {r: at for r, (was, at) in changed.items() if was and was[0] is not None and not (was[1] is not None and was[1] > was[0])}
    if not own:
        return []
    time.sleep(max(0.0, SETTLE - (time.monotonic() - max(own.values()))))
    called = calls_above(since)
    if called is None:
        return None
    found = sorted(set(own) - called)
    store.self_changed(found, int(time.time()))
    return found


def is_source(name):
    # tests and file tests are most of a package's bytes and none of what it offers
    return name.endswith((".gno", ".md", ".toml")) and not name.endswith("_test.gno") and not name.startswith("z_")


def read_code(entry, budget):
    """Index the source of one package or realm, once (deployed code never changes). Returns files read.
    Any file that fails fails the whole read, so a package is never marked read with files missing."""
    names = [n for n in chain.files(entry) if is_source(n)][:40]
    if len(names) + 1 > budget:
        return 0
    texts, imports = [], set()
    for n in names:
        src = store.clean(chain.file(entry, n), SRC_MAX)
        texts.append((n, src))
        if n.endswith(".gno"):
            imports.update(i for i in IMPORT.findall(src) if i != entry)
    readme = next((t for n, t in texts if n.lower() == "readme.md"), "")
    docs = " ".join(re.findall(r"^\s*//\s?(.*)$", " ".join(t for n, t in texts if n.endswith(".gno")), flags=re.M))
    code = "\n".join(t for n, t in texts if n.endswith(".gno"))
    md = (readme + "\n\n" if readme else "") + "\n\n".join(
        f"### {n}\n\n```{'go' if n.endswith('.gno') else ''}\n{t}\n```" for n, t in texts if n.lower() != "readme.md")
    ts, short = int(time.time()), entry.removeprefix("gno.land")
    if entry.startswith("gno.land/p/"):
        body = " ".join([text_of(readme), docs, code])
        store.put_realm(entry, [(entry, title_of(readme, short) if readme else short, body, md)], ts, 0, kind="pkg")
    else:
        store.put_realm(entry, [(entry + "$source", f"{short} source", " ".join([docs, code]), md)], ts, 0, kind="code")
    store.put_imports(entry, imports)
    return len(names) + 1


def code(entries):
    """Read source for entries not read yet, within FILE_BUDGET requests."""
    done = {r for (r,) in store.db().execute("select realm from realms where code_done=1")}
    budget = FILE_BUDGET
    for e in entries:
        if e in done:
            continue
        try:
            used = read_code(e, budget)
        except Exception as ex:
            # left unread, so a later run reads it: a deploy can be unreadable for a while (parked until it
            # is approved), and marking it read kept its source out for good (2026-11-25: 8 gnoswap realms)
            print("source error:", e, one_line(ex), flush=True)
            budget -= 1
            continue
        if not used:
            break
        budget -= used
    print(f"source: {FILE_BUDGET - budget} files read", flush=True)


def users(h):
    """One entry per account: its names, how much it does and where."""
    names = indexer.names()
    ts = int(time.time())
    live, calls, last = set(), {}, {}
    for addr, n, first, latest, top in indexer.accounts():
        addr = store.clean(addr, 64)
        if not re.fullmatch(r"g1[0-9a-z]{38}", addr):
            continue
        own = [(k, store.clean(v, 64)) for k, v in names.get(addr, [])]
        label = next((v for k, v in reversed(own) if k == "name"), None) or next((v for k, v in reversed(own) if k == "validator"), None)
        title = label or f"{addr[:10]}…{addr[-4:]}"
        md = [f"# {title}", "", f"`{addr}`", ""]
        md += [f"- {'Username' if k == 'name' else 'Validator'} {v}" for k, v in own]
        md += [f"- {n:,} messages, first in block {first:,}, last in block {latest:,}", ""]
        if top:
            md += ["Most used:", ""] + [f"- [{p.removeprefix('gno.land')}]({p.removeprefix('gno.land')})" for p in top if p.startswith("gno.land/")]
        body = " ".join([v for _, v in own] + [addr, "validator" if any(k == "validator" for k, _ in own) else ""] + top)
        e = "user:" + addr
        store.put_realm(e, [(e, title, body, "\n".join(md))], ts, h, kind="user")
        live.add(e); calls[e] = n; last[e] = latest
    for (old,) in store.db().execute("select realm from realms where realm like 'user:%'").fetchall():
        if old not in live:
            store.drop_realm(old)
    return calls, last


def coins():
    """Record the indexer's coins coverage, and copy coins into transactions copied before the
    indexer had them. Returns the coverage, or None."""
    cov = indexer.coverage()
    if not cov:
        return None
    store.meta("coins_lo", cov[0]); store.meta("coins_hi", cov[1])
    # copied range [done_lo, done_hi]; coverage grows at both ends (the refill walks history back to
    # genesis while new blocks arrive), so each side is caught up on its own
    upto = min(cov[1], int(store.meta("tx_height") or 0))
    done_lo, done_hi = int(store.meta("coins_done_lo") or upto), int(store.meta("coins_done_hi") or upto)
    for lo, hi in ((cov[0] - 1, min(done_lo, upto)), (max(done_hi, cov[0] - 1), upto)):
        while lo < hi:
            step = min(lo + indexer.TX_SPAN, hi)
            store.put_coins(indexer.coins(lo, step))
            lo = step
    store.meta("coins_done_lo", min(done_lo, cov[0] - 1)); store.meta("coins_done_hi", max(done_hi, upto))
    return cov


def tokens(h):
    """One page per GRC20 token, grouped under its realm so it shares the realm's ranking signals and
    caps. Holders are shown, never ranked: airdropping dust to thousands of addresses is cheap."""
    cov = indexer.token_coverage()
    window_ok = bool(cov and cov[0] <= h - USAGE_BLOCKS and cov[1] >= h - 1000)
    by_realm = collections.defaultdict(list)
    for t in indexer.tokens(h - USAGE_BLOCKS, h):
        if t["realm"].startswith("gno.land/r/"):
            by_realm[t["realm"]].append(t)
    ts = int(time.time())
    for realm, toks in by_realm.items():
        pages = [("token:" + store.clean(t["token"], 250), f"{t['name']} ({t['symbol']})",
                  " ".join([t["name"], t["symbol"], "token grc20", store.path_words(realm)]), store.token_md(t, window_ok))
                 for t in toks]
        store.put_realm(realm, pages, ts, h, kind="token")
    for (old,) in store.db().execute("select distinct realm from pages where kind='token'").fetchall():
        if old not in by_realm:
            store.put_realm(old, [], ts, h, kind="token")
    return sum(len(v) for v in by_realm.values())


def txs(upto):
    """Copy new transactions from the indexer, TX_SPAN blocks per read."""
    h = int(store.meta("tx_height") or 0)
    while h < upto:
        hi = min(h + indexer.TX_SPAN, upto)
        store.put_txs(indexer.txs(h, hi))
        h = hi
        store.meta("tx_height", h)


def messages(reads=None):
    """Store every message of the transactions that have several, TX_SPAN blocks per read, from meta msgs_height (unset:
    from genesis, so an index made before 2026-12-22 is caught up by itself) to the last transaction copied. At most
    `reads` reads a call: follow takes MSG_READS a step, which keeps up with the chain and walks its history in minutes.
    A read waits until the indexer has recorded the coins from there on, since what is stored here is not read again."""
    h, upto, lo = int(store.meta("msgs_height") or 0), int(store.meta("tx_height") or 0), store.meta("coins_lo")
    while h < upto and lo is not None and int(lo) <= h + 1 and reads != 0:
        hi = min(h + indexer.TX_SPAN, upto)
        store.put_messages(indexer.messages(h, hi))
        h, reads = hi, reads and reads - 1
        store.meta("msgs_height", h)


def approvals(upto):
    """Fold new Approve and SetApprovalForAll calls into the approvals table, TX_SPAN blocks per read, from
    meta approvals_height (unset: from genesis, a one-off backfill of a few dozen reads). A package is asked
    for its signatures once, the first time it appears, to tell token approvals from other Approve functions
    (store.shape_of). The token names and decimals that amounts are shown in are read again with it."""
    if store.meta("approve_rules") != store.APPROVE_RULES:
        store.recheck_shapes()  # what the old rules turned away is asked again, and every call is folded again
    h, metas = int(store.meta("approvals_height") or 0), False
    while h < upto:
        hi = min(h + indexer.TX_SPAN, upto)
        rows = indexer.approvals(h, hi)
        for pkg, func in sorted({(r[1], r[2]) for r in rows}):
            if store.approve_shape(pkg, func) is None:
                try:
                    shape, rtype = store.shape_of(chain.signatures(pkg), func)
                except chain.QueryError:  # the node's own answer: no such package or no functions to read
                    shape, rtype = "", ""
                store.put_approve_shape(pkg, func, shape, rtype)  # a failed request raises and is asked again next step
                metas = metas or bool(shape)
        store.put_approvals(rows)
        h = hi
        store.meta("approvals_height", h)
    if metas or not store.db().execute("select 1 from token_meta limit 1").fetchone():
        store.put_token_meta(indexer.token_meta())


def jumps(new, factor=5, floor=5):
    """Log realms whose user weight jumped factor times since the last run: a burst of new accounts
    is how a ranking attack looks, and a person should look before it is trusted."""
    old = store.weights()
    if not old:  # the first run has nothing to compare with
        return
    for r, w in sorted(new.items(), key=lambda x: -x[1]):
        if w >= floor and w > factor * old.get(r, 0):
            print(f"rank jump: {r} user weight {old.get(r, 0):.1f} -> {w:.1f}", flush=True)


def where():
    print(f"index {store.path()}, node {chain.NODE} every {chain.GAP}s, history {indexer.CHAIN}"
          f" via {'INDEXER_RO_URL' if os.environ.get('INDEXER_RO_URL') else 'nothing (INDEXER_RO_URL unset)'}", flush=True)


def stale(have, live, parked=frozenset()):
    """Indexed paths the node no longer lists, to drop. Deployed paths never leave the chain, so only a few
    go (paths touched by transactions that never became packages); many missing means the node's list is
    wrong, and trusting it would empty the index, so the crawl stops before changing anything. A deploy parked
    until a package approver enables it (waiting) is no package yet: it goes too, without counting toward that
    limit, and comes back as a new realm once enabled (2026-12-12: 102 of 915 mainnet paths were hackathon
    deploys waiting for approval, and the crawl refused)."""
    gone = sorted(set(have) - set(live))
    lost = [p for p in gone if p not in parked]
    if len(lost) > max(10, DROP_MAX * len(have)):
        raise SystemExit(f"refused: {len(lost)} of {len(have)} indexed paths are missing from the node's list"
                         f" of {len(live)} and are not waiting for approval; nothing was changed")
    return gone


def waiting():
    """The node's parked deploys (chain.inert_paths). A node that cannot say leaves them counted as missing, as
    before the list existed: past the limit the crawl then refuses rather than drops."""
    try:
        return set(chain.inert_paths("gno.land/"))
    except chain.QueryError as e:
        print("parked list error:", one_line(e), flush=True)
        return set()


def full():
    """Daily: drop the paths the node no longer lists, render the realms missing from the index or whose last render
    failed (unrendered: follow and recheck keep the others fresh, 2026-12-08), read new source, and rebuild accounts,
    tokens, transactions, approvals and every ranking signal."""
    where()
    t0 = time.time()
    h = chain.height()
    realms, pkgs, parked = chain.paths("gno.land/r/"), chain.paths("gno.land/p/"), waiting()
    have = [r for (r,) in store.db().execute("select realm from realms where realm like 'gno.land/%'")]
    gone = stale(have, set(realms) | set(pkgs), parked)
    for old in gone:
        store.drop_realm(old)
    if parked:
        print(f"parked: {len(parked)} deploys wait for a package approver, {sum(p in parked for p in gone)} of them"
              f" dropped from the index until enabled", flush=True)
    live = set(realms) | set(pkgs)
    since, todo = follow_height(), unrendered(realms, store.renders())
    done = crawl(todo, h, turn=True)
    found = learn(done.changed, since)
    store.reread_missing_source()
    code(pkgs + realms)
    calls, users_, weight, last = indexer.usage(h - USAGE_BLOCKS, h)
    jumps(weight)
    ucalls, ulast = users(h)
    ntok = tokens(h)
    top = indexer.top_height()
    txs(top)
    try:  # as in follow: the Auth page's approvals keep their own height and follow tries again, so a failed fold
        # must not cost the day's signals and full_at (2026-12-07: it stopped the full crawl after the whole crawl)
        approvals(top)
        store.put_token_meta(indexer.token_meta())  # daily, for tokens made since a package was first seen
    except Exception as e:
        print("approvals error:", one_line(e), flush=True)
    cov = coins()
    try:
        messages()
    except Exception as e:  # as with the approvals: follow goes on from there
        print("messages error:", one_line(e), flush=True)
    # GNOT in is shown only when the indexer's coins cover the whole window; a partly covered window
    # would read as "little was sent" when it was only not recorded yet
    gnot = indexer.gnot_in(h - USAGE_BLOCKS, h) if cov and cov[0] <= h - USAGE_BLOCKS and cov[1] >= h - 1000 else {}
    store.set_signals(inbound={r: n for r, n in inbound(realms).items() if r in live}, calls={**calls, **ucalls},
                      users=users_, uweight=weight, imports=store.import_counts(), last_height={**last, **ulast}, gnot=gnot)
    store.meta("full_realms", len(realms)); store.meta("full_todo", len(todo)); store.meta("full_rendered", len(done.rendered))
    store.meta("height", h)
    store.meta("full_at", int(time.time()))  # for a health check: when the last full crawl finished
    s = store.stats()
    again = f", {len(done.failed)} failed" if done.failed else ""
    own = f", {len(found)} changed on their own" if found else ""
    print(f"full crawl: {len(done.rendered)} of {len(todo)} realms missing or failed rendered{again}{own}, not every realm:"
          f" follow and recheck keep the other {len(realms) - len(todo)} fresh, {len(pkgs)} packages, {ntok} tokens,"
          f" {s['users']} users, {s['txs']} transactions, {time.time() - t0:.0f}s, height {h}", flush=True)


def recheck():
    """Hourly: render the self-changing realms whose last turn is SELF_EVERY old, then a discovery slice of the others
    (plan), within RECHECK_BUDGET, and learn which of them changed on their own (learn); what is left waits for the
    next run. Its work grows with the realms that change on their own, not with the chain: follow renders a called
    realm again within a block or two. One line says what it did, and meta keeps it for a health check."""
    where()
    t0, now = time.monotonic(), int(time.time())
    h, realms = chain.height(), chain.paths("gno.land/r/")
    since, state = follow_height(), store.renders()
    due, part = plan(realms, state, now)
    done, stop = Tally(), None
    try:
        crawl(due + part, h, RECHECK_BUDGET, turn=True, tally=done)
    except RuntimeError as e:  # the node stopped answering: what was rendered before that still counts
        print("recheck stopped:", one_line(e), flush=True)
        stop = e
    found = learn(done.changed, since)
    # a seed is history's guess (store.seed_self): its first recheck confirms it with a change of words on its own
    # (learn) or clears it, so a page that only prints the block height stops costing a render every few hours
    cleared = store.unseed(sorted(set(done.rendered) - set(found))) if found is not None else 0
    state, secs = store.renders(), time.monotonic() - t0
    members = sum(in_set(state.get(r), now) for r in realms)
    oldest = min((t for t in (store.turn(state.get(r)) for r in realms) if t is not None), default=None)
    first = len(set(done.rendered) & set(due))
    also, left = len(done.rendered) - first, len(due) + len(part) - len(done.rendered) - len(done.failed)
    for k, v in (("self", members), ("due", len(due)), ("due_rendered", first), ("slice", len(part)), ("slice_rendered", also),
                 ("failed", len(done.failed)), ("found", "" if found is None else len(found)), ("cleared", cleared), ("left", left),
                 ("secs", round(secs)), ("oldest", "" if oldest is None else oldest)):
        store.meta("recheck_" + k, v)
    own = "not known how many (see above)" if found is None else len(found)
    age = "" if oldest is None else f", the oldest turn {(time.time() - oldest) / 86400:.1f} days ago"
    print(f"recheck: {first} of {len(due)} self-changing realms due rendered, {also} of {len(part)} in the discovery slice,"
          f" {len(done.failed)} failed, {own} changed on their own ({members} in the set, {cleared} seeds cleared), {secs:.0f}s, {left} left for"
          f" the next run{age}, height {h}", flush=True)
    if stop:
        raise stop
    store.meta("recheck_at", int(time.time()))  # for a health check: when the last recheck finished


def follow(every=3.0):
    """Re-crawl realms as transactions touch them, within a block or two, and copy the new transactions."""
    where()
    h = follow_height() or chain.height()
    store.meta("follow_at", int(time.time()))  # a health check gives a first step that hangs ten minutes
    checked = beat = 0.0
    while True:
        try:
            if time.time() - checked > 600:  # coverage costs a second or more, so every ten minutes
                checked = time.time()
                coins()
            touched, top = indexer.touched_since(h)
            realms = sorted(p for p in touched if p.startswith("gno.land/r/"))
            if realms:
                t0 = time.time()
                store.called(realms, int(t0))  # before the render: one that fails leaves the call to explain a change
                crawl(realms, top)
                print(f"height {top}: re-crawled {len(realms)} realm(s) in {time.time() - t0:.1f}s", flush=True)
            new = sorted(p for p in touched if p.startswith(("gno.land/r/", "gno.land/p/")) and not store.db().execute(
                "select 1 from realms where realm=? and code_done=1", (p,)).fetchone())
            if new:
                code(new)  # a fresh deploy is searchable by its source within seconds too
            if top > h:  # the indexer is the clock: only heights it has read are done
                txs(top)
                try:
                    messages(MSG_READS)
                except Exception as e:  # its own height too: until it is read, a page says nothing about what was sent
                    print("messages error:", one_line(e), flush=True)
                try:
                    approvals(top)
                except Exception as e:  # the Auth page's candidates keep their own height and are tried again next
                    # step; a failed read there must not hold search's own follow (it re-crawled the same realms each step)
                    print("approvals error:", one_line(e), flush=True)
                h = top
                # follow's own height too: full writes height at its end, and a follow that started again from it
                # would skip the calls between, which no nightly render covers since 2026-12-08
                store.meta("height", h); store.meta("follow_height", h)
            if time.time() - beat > 60:
                # for a health check: when follow last got through a step, and how many blocks the
                # indexer's newest transaction is ahead of the index (a stuck follow grows it)
                beat = time.time()
                store.meta("follow_at", int(beat))
                store.meta("follow_behind", max(0, indexer.top_height() - h))
        except Exception as e:
            print("follow error:", one_line(e), flush=True)
            time.sleep(30)  # an indexer or node outage logs twice a minute, not every few seconds
        time.sleep(every)


if __name__ == "__main__":
    {"full": full, "follow": follow, "recheck": recheck}[sys.argv[1] if len(sys.argv) > 1 else "full"]()
