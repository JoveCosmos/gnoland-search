"""The search index: one SQLite file per network with full-text search (FTS5) and the ranking signals.

GNOSEARCH_DB (mainnet) and GNOSEARCH_DB_TEST (testnet) have no default (2026-11-15): a hand-run
script that falls back to the production file is how dev code reaches production, so every entry
point must say which file it means. Writers (the crawler) only ever use the "main" slot; a testnet
crawler simply points GNOSEARCH_DB at the testnet file.

An entry has a kind: realm (a rendered page), pkg (a package: readme and source), code (a realm's
source), user (an account). A new kind must be added here (KIND_WEIGHT), in the extractor
(crawl.py), in page() if it is not rendered live, and in the result card (app.js meta()).
"""
import collections
import json
import math
import os
import re
import sqlite3
import threading
import time
import unicodedata

HI0, HI1 = "\x02", "\x03"  # highlight markers in snippets; the app turns them into mark elements
TITLE_MAX, BODY_MAX, MD_MAX = 160, 50_000, 200_000
WORDS_MAX, WORD_MAX, PREFIX_MIN = 8, 40, 2   # query cost limits; prefix='2 3' below serves PREFIX_MIN
SNIP_TOKENS, SNIP_SPAN = 14, 160             # the words in a snippet, and the characters looked at either side of its matches
SNIP_HITS, SNIP_LOOK = 300, 3000             # the matches of a word a snippet weighs, and the places it looks for them
PER_REALM, PER_NS = 3, 5                     # results one entry, and one namespace, may hold
MAX_RESULTS = 100                            # how deep "More results" may page (offset + n)
KIND_WEIGHT = {"realm": 1.0, "pkg": 1.0, "code": 0.6, "user": 0.9, "token": 1.0}
# a gno.land address (bech32 characters). \Z, not $: $ also matches before a last newline, which let chain input
# ending in one into the approvals table and so into the Auth check's expressions (2026-12-07)
ADDR = re.compile(r"^g1[02-9ac-hj-np-z]{38}\Z")
HASH = re.compile(r"^[0-9A-Fa-f]{8,64}$")    # a transaction hash, or the start of one
# a package path typed as such: with or without https:// and gno.land, a leading or trailing slash,
# a :sub-page or $source; path segments as the node allows them
PATH = re.compile(r"^(?:https?://)?(?:gno\.land)?/?([rp](?:/[A-Za-z0-9_\-.]{1,100}){1,12})/?((?::[^\s]{0,300})|\$source)?$")
HOLDERS = re.compile(r"^- ([\d,]{1,20}) holders$", re.M)  # as token_md writes it
TOKEN = re.compile(r"[^\W_]+")                # a word of a page's text, as the index splits it
# letters with accents as the index reads them (remove_diacritics), one for one, so a place in the text stays a place in it
FOLD = {c: unicodedata.normalize("NFD", chr(c))[0].lower() for c in (*range(0xC0, 0x250), *range(0x1E00, 0x1F00))
        if len(unicodedata.normalize("NFD", chr(c))) > 1}
OWN_PAGES, CHILDREN = 3, 5  # an exact path shows itself, a few of its own pages, then its sub-paths

SCHEMA = """
pragma journal_mode=wal;
create table if not exists pages(
  url text primary key,      -- 'gno.land/r/x/y', 'gno.land/r/x/y:sub', 'gno.land/p/x$source', 'user:g1...'
  realm text not null,       -- the entry it belongs to: a package path, or 'user:g1...'
  title text, body text, md text,
  crawled_at integer, height integer, kind text not null default 'realm');
create virtual table if not exists fts using fts5(
  url unindexed, title, path, body,
  tokenize='unicode61 remove_diacritics 2', prefix='2 3');
create table if not exists realms(   -- one row per entry (realm, package or user) with its signals
  realm text primary key, inbound integer default 0, calls integer default 0,
  crawled_at integer,       -- when its pages were last rendered and saved, changed or not (a realm's)
  users integer default 0, imports integer default 0, last_height integer default 0, code_done integer default 0,
  gnot integer default 0,   -- ugnot sent in through calls over the usage window; shown, not ranked
  uweight real default 0,   -- users weighted by active days (indexer.usage); ranked, while users is shown
  call_at integer,          -- when follow last took a call to it to render it again, even if that render failed
  failed_at integer,        -- when a scheduled crawl (full, recheck) last failed to render it
  self_at integer,          -- when its pages last changed with no call to explain it (crawl.learn)
  self_n integer default 0);  -- how often that was seen
create index if not exists pages_kind on pages(kind);  -- find_token runs on every search (2026-11-16)
create table if not exists imports(src text, dst text, primary key(src, dst)) without rowid;
create table if not exists tx(hash text primary key, height integer, time text, ok integer,
  caller text, kind text, pkg text, func text, coins text) without rowid;  -- of its first message
-- transactions with several messages (put_messages); one that is not here has one, up to the height read (meta msgs_height).
-- A table of its own, not a column of tx: code from before it can still write to the same file
create table if not exists tx_msgs(hash text primary key,
  n integer not null, coins text not null,  -- how many, and what all of them sent, summed per denomination
  first text not null) without rowid;       -- JSON: [kind, pkg, func, coins] of the first MSGS_MAX
create table if not exists meta(k text primary key, v text);
drop table if exists owners;  -- the dropped directory realm's entries (2026-11-15)
-- token approvals a wallet gave, as its last call left them (put_approvals); the Auth page checks each live
create table if not exists approvals(
  owner text not null, pkg text not null,
  shape text not null,    -- how it is read and undone: grc20, factory or operator (shape_of)
  ref text not null,      -- the factory token's symbol, '' for the others
  spender text not null,  -- who may spend (grc20, factory) or move every token (operator)
  amount text not null,   -- the last amount approved, a decimal string ('1' for an operator)
  height integer not null, tx text not null,
  primary key(owner, pkg, shape, ref, spender)) without rowid;
create table if not exists approve_api(pkg text, func text, shape text not null, rtype text not null,
  primary key(pkg, func)) without rowid;  -- shape_of once per package and function: deployed code never changes
create table if not exists token_meta(realm text, symbol text, name text, decimals integer,
  primary key(realm, symbol)) without rowid;
"""
ADDED = {"pages": [("kind", "text not null default 'realm'")], "tx": [("coins", "text")],
         "realms": [("users", "integer default 0"), ("imports", "integer default 0"),
                    ("last_height", "integer default 0"), ("code_done", "integer default 0"), ("gnot", "integer default 0"),
                    ("uweight", "real default 0"), ("call_at", "integer"), ("failed_at", "integer"), ("self_at", "integer"),
                    ("self_n", "integer default 0")]}
# The first file to gain self_at seeds the self-changing set from history (seed_self): realms whose current pages
# were last written by a crawl that rewrote at least SEED_BATCH realms at once, within SEED_DAYS.
SEED_DAYS, SEED_BATCH = 14, 5

_local = threading.local()
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f​-‏‪-‮⁦-⁩]")


def path(net="main"):
    p = os.environ.get("GNOSEARCH_DB" if net == "main" else "GNOSEARCH_DB_TEST")
    if not p:
        raise SystemExit(f"no index file for the {net} network: set GNOSEARCH_DB" + ("" if net == "main" else "_TEST"))
    return p


def nets():
    return ["main"] + (["test"] if os.environ.get("GNOSEARCH_DB_TEST") else [])


def db(net="main"):
    cache = getattr(_local, "c", None)
    if cache is None:
        cache = _local.c = {}
    c = cache.get(net)
    if c is None:
        c = cache[net] = connect(path(net))
    return c


def connect(p):
    """A connection to the index file p, which gains the tables and columns it lacks (ADDED) in place."""
    os.makedirs(os.path.dirname(p), exist_ok=True)
    c = sqlite3.connect(p, timeout=30, check_same_thread=False)
    c.executescript(SCHEMA)

    def missing():
        return [(t, col, decl) for t, cols in ADDED.items() for col, decl in cols
                if col not in {r[1] for r in c.execute(f"pragma table_info({t})")}]
    if missing():
        # one process adds them: the web server, its workers and the crawlers open the file at the same time
        c.execute("begin immediate")
        try:
            todo = missing()
            for t, col, decl in todo:
                c.execute(f"alter table {t} add column {col} {decl}")
            if ("realms", "self_at") in [(t, col) for t, col, _ in todo]:
                n = seed_self(c, int(time.time()))
                c.execute("insert or replace into meta values('self_seeded', ?)", (str(n),))
                print(f"self-changing set seeded with {n} realms from the crawls of the last {SEED_DAYS} days", flush=True)
            c.commit()
        except BaseException:
            c.rollback()
            raise
    return c


def seed_self(c, now):
    """Seed the self-changing set (realms.self_at) when the index first gains it, so the first rechecks know where
    to look (2026-12-08). Until then one crawl stamped every page it rewrote with one time, and the daily full crawl
    rendered every realm again, while follow renders only the few realms a block calls: a realm whose current pages
    were last written by a crawl that rewrote at least SEED_BATCH realms at once, within SEED_DAYS, changed while
    no call made follow render it, so it is taken to change on its own until a week of rechecks says otherwise.
    A crawl that wrote more than half of the realms is an index's first build, not a change. Returns how many."""
    rows = c.execute("""select realm, max(crawled_at) from pages where kind='realm' and realm like 'gno.land/r/%'
                        group by realm""").fetchall()
    batch = collections.Counter(ts for _, ts in rows if ts and ts >= now - SEED_DAYS * 86400)
    big = {ts for ts, n in batch.items() if SEED_BATCH <= n <= len(rows) / 2}
    seeds = [r for r, ts in rows if ts in big]
    # self_n 0: a guess, which a realm's first recheck confirms with a change on its own or clears (unseed)
    c.executemany("update realms set self_at=?, self_n=0 where realm=?", [(now, r) for r in seeds])
    return len(seeds)


def clean(s, n):
    """Chain text as stored: no control or bidi characters (which also keeps our snippet markers
    unforgeable), at most n characters."""
    return _CTRL.sub("", s or "")[:n]


def namespace(entry):
    # 'gno.land/r/gnoswap/pool' -> 'gnoswap'; one deployer's namespace is one voice in the results
    if entry.startswith("user:"):
        return entry
    return re.sub(r"^gno\.land/[rp]/", "", entry).split("/")[0]


def path_words(url):
    # 'gno.land/r/gnoswap/pool:x' -> 'gnoswap pool x' so names are searchable as words
    return " ".join(w for w in re.split(r"[/:._\-$?=&]+", re.sub(r"^gno\.land/|^user:", "", url)) if w)


def _note(col):
    return f"insert into realms(realm,{col}) values(?,?) on conflict(realm) do update set {col}=excluded.{col}"


# What a page says without its numbers (2026-12-08): a page that prints the block height, a clock, a countdown or a
# counter changes at every render while the words a search finds in it stay the same. Numbers with their separators
# become 0, the word after a number loses its plural ("1 vote", "2 votes"), and long hex strings (hashes) become #.
NUMBER = re.compile(r"\d+(?:[.,:/\-]\d+)*")
HEX = re.compile(r"\b[0-9a-fA-F]{16,}\b")
COUNTED = re.compile(r"\b0 ([A-Za-z]+)")


def _one(word):
    w = word.lower()
    if w.endswith("ies") and len(w) > 4:
        return w[:-3] + "y"
    if w.endswith(("ses", "xes", "ches", "shes")):
        return w[:-2]
    return w[:-1] if w.endswith("s") and not w.endswith("ss") and len(w) > 2 else w


def gist(md):
    """A page's markdown with its numbers and hashes masked: two renders with the same gist say the same words."""
    return COUNTED.sub(lambda m: "0 " + _one(m.group(1)), NUMBER.sub("0", HEX.sub("#", md or "")))


def put_realm(entry, pages, ts, height, kind="realm"):
    """Replace the pages of one kind of one entry. pages = [(url, title, body, md)]. Unchanged
    entries are not rewritten: the disks are worn, and most do not change between crawls. Returns whether it
    rewrote them: 0 when it did not, 1 when only what the crawler reads from the markdown changed (a title or text,
    after a change to how pages are read) or only its numbers did (gist: a block height, a clock, a counter), 2 when
    the markdown's words did, the node's own answer, which is what a recheck learns from (crawl.learn).
    Rendered pages (kind realm) also note when they were rendered, realms.crawled_at, changed or not; source,
    tokens and accounts do not: tokens() wrote it every night, which said a realm was rendered when it was not."""
    pages = [(u, clean(t, TITLE_MAX), clean(b, BODY_MAX), clean(m, MD_MAX)) for u, t, b, m in pages]
    c = db()
    old = c.execute("select url, title, body, md from pages where realm=? and kind=? order by url", (entry, kind)).fetchall()
    changed = sorted(old) != sorted(pages)
    said = sorted((u, gist(m)) for u, _, _, m in old) != sorted((u, gist(m)) for u, _, _, m in pages)  # its words changed
    with c:
        if changed:
            c.executemany("delete from fts where url=?", [(r[0],) for r in old])
            c.execute("delete from pages where realm=? and kind=?", (entry, kind))
            for url, title, body, md in pages:
                c.execute("insert or replace into pages(url,realm,title,body,md,crawled_at,height,kind) values(?,?,?,?,?,?,?,?)",
                          (url, entry, title, body, md, ts, height, kind))
                c.execute("insert into fts(url,title,path,body) values(?,?,?,?)", (url, title, path_words(url), body))
        if kind == "realm":
            c.execute(_note("crawled_at"), (entry, ts))
        else:
            c.execute("insert or ignore into realms(realm) values(?)", (entry,))
    return 2 if said else 1 if changed else 0


def failed(entry, ts):
    """Note that a scheduled crawl (full, recheck) could not render a realm: its pages stay as they were, the next
    full crawl tries it again, and it waits behind the others for its next recheck. Left first in line, realms that
    keep failing would stand together at the front of every run, and FAILS_MAX of them in a row would stop it."""
    c = db()
    with c:
        c.execute(_note("failed_at"), (entry, ts))


def called(entries, ts):
    """Note that follow took a call to each of these realms (or a deploy) to render it again, before it renders:
    a change seen later is the call's when this is newer than the realm's last render (crawl.learn)."""
    c = db()
    with c:
        c.executemany(_note("call_at"), [(e, ts) for e in entries])


def self_changed(entries, ts):
    """Note that these realms' pages changed with no call to explain it (crawl.learn)."""
    c = db()
    with c:
        c.executemany("update realms set self_at=?, self_n=coalesce(self_n, 0) + 1 where realm=?", [(ts, e) for e in entries])


def unseed(entries):
    """Take the seeds (seed_self's guesses, self_n 0) among these realms out of the self-changing set: a recheck
    rendered them and their words did not change on their own, so history saw numbers move, or a call follow
    missed. Realms that once changed on their own (self_n 1 or more) stay for their week. Returns how many."""
    c = db()
    with c:
        return c.executemany("update realms set self_at=null where realm=? and self_n=0 and self_at is not null",
                             [(e,) for e in entries]).rowcount


def before(entry):
    """(when its pages were last rendered, when follow last took a call to it) for a realm with rendered pages, read
    before a crawl saves new ones, or None for a realm never rendered."""
    return db().execute("""select crawled_at, call_at from realms where realm=?
                           and exists (select 1 from pages where url=? and kind='realm')""", (entry, entry)).fetchone()


Render = collections.namedtuple("Render", "crawled failed call self_at pages")


def renders():
    """What the index knows of each realm's renders: {realm: Render}, the times of its last render (crawled), its
    last failed render in a scheduled crawl (failed), the last call follow took to render it (call) and its last
    change on its own (self_at), and whether it has rendered pages at all (pages)."""
    c = db()
    have = {r for (r,) in c.execute("select realm from pages where kind='realm' and url=realm")}
    return {r: Render(cr, fa, ca, sa, r in have) for r, cr, fa, ca, sa in c.execute(
        "select realm, crawled_at, failed_at, call_at, self_at from realms where realm like 'gno.land/r/%'")}


def turn(s):
    """When a crawl last had its turn at a realm (a Render): its last render or failed render, None if neither."""
    return max((t for t in (s.crawled, s.failed) if t is not None), default=None) if s else None


def drop_realm(entry):
    c = db()
    with c:
        old = [r[0] for r in c.execute("select url from pages where realm=?", (entry,))]
        c.executemany("delete from fts where url=?", [(u,) for u in old])
        c.execute("delete from pages where realm=?", (entry,))
        c.execute("delete from realms where realm=?", (entry,))
        c.execute("delete from imports where src=?", (entry,))


def set_signals(**cols):
    """set_signals(users={...}, inbound={...}, ...): each named column is reset, then set per entry."""
    c = db()
    with c:
        for col, vals in cols.items():
            if col not in ("users", "uweight", "inbound", "calls", "imports", "last_height", "gnot"):
                raise ValueError(col)
            if vals is not None:
                c.execute(f"update realms set {col}=0")
                c.executemany(f"update realms set {col}=? where realm=?", [(n, r) for r, n in vals.items()])


def put_imports(src, dsts):
    c = db()
    with c:
        c.execute("insert or ignore into realms(realm) values(?)", (src,))
        c.execute("delete from imports where src=?", (src,))
        c.executemany("insert or ignore into imports values(?,?)", [(src, d) for d in dsts])
        c.execute("update realms set code_done=1 where realm=?", (src,))


def reread_missing_source():
    """Entries marked read that have no source page go back to unread. Until 2026-11-25 a failed read
    marked them read, which kept the source of 8 gnoswap realms out of the index."""
    c = db()
    with c:
        c.execute("""update realms set code_done = 0 where code_done = 1 and realm like 'gno.land/%' and not exists
                     (select 1 from pages p where p.realm = realms.realm and p.kind in ('pkg', 'code'))""")


def import_counts():
    """Importers per package, counted by namespace: twenty packages of one owner importing a target
    are one vote, and an owner importing their own package is none."""
    votes = {}
    for src, dst in db().execute("select src, dst from imports"):
        if namespace(src) != namespace(dst):
            votes.setdefault(dst, set()).add(namespace(src))
    return {d: len(v) for d, v in votes.items()}


def weights():
    return dict(db().execute("select realm, uweight from realms where uweight > 0"))


def put_txs(rows):
    """rows = [(hash, height, time, ok, caller, kind, pkg, func, coins)], from the indexer."""
    c = db()
    with c:
        c.executemany("insert or ignore into tx(hash, height, time, ok, caller, kind, pkg, func, coins) values(?,?,?,?,?,?,?,?,?)",
                      [(h.upper(), ht, t, ok, clean(ca, 64), clean(k, 16), clean(p, 200), clean(f, 64), clean(co, 300))
                       for h, ht, t, ok, ca, k, p, f, co in rows])


def put_coins(rows):
    """rows = [(hash, coins)]: coins the indexer has filled in since a transaction was copied. Only
    rows that differ are written (worn disks)."""
    c = db()
    with c:
        c.executemany("update tx set coins=? where hash=? and coins is not ?", [(clean(co, 300), h.upper(), clean(co, 300)) for h, co in rows])


MSGS_MAX = 30  # messages kept and listed per transaction; the count and the coins are of all of them


def put_messages(rows):
    """rows = [(hash, kind, pkg, func, coins)], every message of transactions with several, in order. A transaction
    already stored is left alone: the chain never changes it."""
    txs = {}
    for h, *m in rows:
        txs.setdefault(h.upper(), []).append(m)
    out = []
    for h, ms in txs.items():
        total = {}
        for m in ms:
            for n, denom in coin_parts(clean(m[3], 300)):
                total[denom] = total.get(denom, 0) + n
        kept = [[clean(k, 16), clean(p, 200), clean(f, 64), clean(co, 300)] for k, p, f, co in ms[:MSGS_MAX]]
        out.append((h, len(ms), ",".join(f"{n}{d}" for d, n in total.items()), json.dumps(kept, ensure_ascii=False, separators=(",", ":"))))
    c = db()
    with c:
        c.executemany("insert or ignore into tx_msgs values(?,?,?,?)", out)


INTS = {"int", "int64", "int32", "uint", "uint64", "uint32"}
SYMBOL = re.compile(r"^[A-Za-z0-9_.\-]{1,32}\Z")  # a factory token's symbol, which the Auth check puts into an expression


def _plain(params):
    """(name, type) of a function's parameters as a transaction passes them: a crossing function's realm
    argument (a type naming .uverse.realm) comes from the chain, never from the caller."""
    out = [(p.get("Name", ""), p.get("Type", "")) for p in params or []]
    return out[1:] if out and ".uverse.realm" in out[0][1] else out


APPROVE_RULES = "2"  # the version of shape_of's rules: a change asks again what they turned away (crawl.approvals)


def shape_of(sigs, func):
    """How one package's Approve or SetApprovalForAll is read and undone, from its signatures (chain.signatures),
    as (shape, the read's result type), or ('', '') for anything else:
      grc20     Approve(spender, amount) and Allowance(owner, spender) -> integer; undone by Approve(spender, 0)
      factory   Approve(key, spender, amount) and Allowance(key, owner, spender), the key a symbol or an id, named
                alike in both; undone the same way
      operator  SetApprovalForAll(operator, bool) and IsApprovedForAll(owner, operator) bool; undone with false
    Reads are positional, so parameter names only turn away a read that names the spender (or operator) first or
    the owner second: names were once required word for word, and tokens whose Allowance says (o, spender) or
    (ownerAddr, spender), and a launchpad keyed by id, had every approval dropped (2026-12-07).
    Other Approve functions approve a claim, a task or a member, not a spender (the testnet has dozens), and a
    GRC721 Approve(to, token id) has no undo: the ledger refuses an empty address and clears it when the token moves."""
    by = {s.get("FuncName"): s for s in sigs or []}
    fn, plain = by.get(func), _plain((by.get(func) or {}).get("Params"))
    types, names = [t for _, t in plain], [n.lower() for n, _ in plain]

    def read(name, n):
        """(result type, parameter names) of name(n strings) with one result, else ('', [])."""
        s, ps = by.get(name), _plain((by.get(name) or {}).get("Params"))
        res = [r.get("Type", "") for r in (s or {}).get("Results") or []]
        if not s or len(ps) != n or any(t != "string" for _, t in ps) or len(res) != 1:
            return "", []
        return res[0], [p.lower() for p, _ in ps]

    def owner_first(owner, other, *others):
        return not any(w in owner for w in others) and "own" not in other
    if not fn:
        return "", ""
    if func == "Approve" and len(types) == 2 and types[0] == "string" and types[1] in INTS:
        rt, ns = read("Allowance", 2)
        return ("grc20", rt) if rt in INTS and owner_first(ns[0], ns[1], "spend") else ("", "")
    if func == "Approve" and len(types) == 3 and types[:2] == ["string", "string"] and types[2] in INTS and "spend" in names[1]:
        rt, ns = read("Allowance", 3)
        return ("factory", rt) if rt in INTS and ns[0] == names[0] and owner_first(ns[1], ns[2], "spend") else ("", "")
    if func == "SetApprovalForAll" and types == ["string", "bool"]:
        rt, ns = read("IsApprovedForAll", 2)
        return ("operator", "bool") if rt == "bool" and owner_first(ns[0], ns[1], "operat", "spend") else ("", "")
    return "", ""


def approve_shape(pkg, func):
    """The stored (shape, result type) of a package's function, or None if it was never looked at."""
    return db().execute("select shape, rtype from approve_api where pkg=? and func=?", (pkg, func)).fetchone()


def put_approve_shape(pkg, func, shape, rtype):
    c = db()
    with c:
        c.execute("insert or replace into approve_api values(?,?,?,?)", (pkg, func, shape, rtype))


def recheck_shapes():
    """After shape_of's rules change (APPROVE_RULES): forget the packages they turned away, so each is asked again,
    and fold every approval again from genesis, since a package's calls were skipped while its shape was unknown.
    Rows already folded stay until the new fold passes them: the last call per key stands either way."""
    c = db()
    with c:
        c.execute("delete from approve_api where shape = ''")
        c.execute("delete from meta where k = 'approvals_height'")
        c.execute("insert or replace into meta values('approve_rules', ?)", (APPROVE_RULES,))


def put_approvals(rows):
    """Fold approval calls (indexer.approvals, in chain order) into the approvals table: the last call for an
    (owner, token, spender) is what stands, and one that approves nothing (0, false) removes the row. Calls in
    packages whose shape is not known (approve_shape '') are skipped. Every field is chain input: addresses must
    look like addresses, amounts like integers, symbols like SYMBOL. An amount is read as the chain read it: until
    v1.8 a call's integer argument could carry a sign ('+100' approved 100, '-0' took it back), so the history from
    genesis has such calls, and only a negative amount is skipped (2026-12-07: '+100' was left out, and stood)."""
    c = db()
    shapes = {(p, f): s for p, f, s in c.execute("select pkg, func, shape from approve_api")}
    with c:
        for owner, pkg, func, n, a1, a2, a3, h, tx in rows:
            shape = shapes.get((pkg, func))
            if shape == "grc20" and n == 2:
                ref, spender, amt = "", a1, a2
            elif shape == "factory" and n == 3:
                ref, spender, amt = a1, a2, a3
            elif shape == "operator" and n == 2 and a2 in ("true", "false"):
                ref, spender, amt = "", a1, "1" if a2 == "true" else "0"
            else:
                continue
            if not (ADDR.match(owner) and ADDR.match(spender) and re.fullmatch(r"[+-]?[0-9]{1,40}", amt)) or (ref and not SYMBOL.match(ref)):
                continue
            key, amt = (owner, clean(pkg, 200), shape, ref, spender), int(amt)
            if amt == 0:
                c.execute("delete from approvals where owner=? and pkg=? and shape=? and ref=? and spender=?", key)
            elif amt > 0:
                c.execute("insert or replace into approvals values(?,?,?,?,?,?,?,?)", key + (str(amt), int(h), clean(tx, 64).upper()))


def approvals_of(owner, net="main", n=60):
    """The approvals an owner last left standing, the most recent first: [(pkg, shape, ref, spender, amount,
    height, tx, result type)]. Whether each still holds is the node's to say (auth.live). An approval to the owner
    itself lets nothing else act for it, so it is not one (2026-12-07: wallets that approved their own address)."""
    return db(net).execute("""select a.pkg, a.shape, a.ref, a.spender, a.amount, a.height, a.tx, coalesce(s.rtype, '')
                              from approvals a left join approve_api s on s.pkg = a.pkg
                                and s.func = case a.shape when 'operator' then 'SetApprovalForAll' else 'Approve' end
                              where a.owner=? and a.spender <> a.owner order by a.height desc limit ?""", (owner, n)).fetchall()


def put_token_meta(rows):
    """rows = [(realm, name, symbol, decimals)] of every GRC20 token (indexer.token_meta), replacing what was
    there; an unchanged list is not rewritten (worn disks)."""
    new = sorted({(clean(r, 200), clean(s, 32)): (clean(r, 200), clean(s, 32), clean(n, 80), max(0, min(int(d), 30)))
                  for r, n, s, d in rows}.values())
    c = db()
    if new == sorted(c.execute("select realm, symbol, name, decimals from token_meta")):
        return
    with c:
        c.execute("delete from token_meta")
        c.executemany("insert into token_meta values(?,?,?,?)", new)


def token_of(realm, symbol=None, net="main"):
    """(symbol, name, decimals) of the token a realm keeps (a factory keeps one per symbol), or None if it
    keeps none or several and the symbol does not say which."""
    rows = db(net).execute("select symbol, name, decimals from token_meta where realm=?" + (" and symbol=?" if symbol else ""),
                           (realm, symbol) if symbol else (realm,)).fetchall()
    return rows[0] if len(rows) == 1 else None


def amount(raw, decimals):
    """'1,234.5' from an integer amount and the token's decimals, exact (Decimal): amounts pass 2^53."""
    from decimal import Decimal
    g = Decimal(int(raw)) / (Decimal(10) ** max(0, min(int(decimals), 30)))
    whole, _, frac = f"{g:f}".partition(".")
    frac = frac.rstrip("0")[:max(0, min(int(decimals), 30))]
    return f"{int(whole):,}" + (f".{frac}" if frac else "")


def token_md(t, window_ok):
    """The page of one GRC20 token. Names and symbols are chain input (cleaned by put_realm)."""
    sym, dec = clean(t["symbol"], 32), t["decimals"]
    realm = t["realm"].removeprefix("gno.land")
    md = [f"# {clean(t['name'], 80)} ({sym})", "", f"- Token of [{realm}]({realm})",
          f"- Supply {amount(t['supply'], dec)} {sym}", f"- {t['holders']:,} holders"]
    if window_ok:
        md.append(f"- {t['moves']:,} transfers, {amount(t['moved'], dec)} {sym} moved in the last 30 days")
    if t["created"]:
        md.append(f"- Created in block {t['created']:,}")
    if t["top"]:
        md += ["", "Top holders:", ""]
        for a, v in t["top"]:
            share = f" ({v * 100 / t['supply']:.1f}%)" if t["supply"] else ""
            a = clean(a, 64)
            md.append(f"1. [{a[:10]}…{a[-4:]}](/u/{a}) {amount(v, dec)} {sym}{share}")  # short text: phones wrap full addresses
    return "\n".join(md) + "\n"


def gnot(ugnot):
    """'1,234.5' from ugnot as an int: exact (Decimal), because sums can pass 2^53."""
    from decimal import Decimal
    g = Decimal(int(ugnot)) / Decimal(1_000_000)
    whole, _, frac = f"{g:f}".partition(".")
    frac = frac.rstrip("0")[:6]
    return f"{int(whole):,}" + (f".{frac}" if frac else "")


def coin_parts(coins):
    """'3540000ugnot,7/gno.land/r/x:y' -> [(3540000, 'ugnot'), (7, '/gno.land/r/x:y')]."""
    parts = (re.fullmatch(r"(\d{1,40})(\S{1,120})", part.strip()) for part in (coins or "").split(","))
    return [(int(m[1]), m[2]) for m in parts if m]


def coins_text(coins):
    """'3540000ugnot,7/gno.land/r/x:y' -> '3.54 GNOT, 7 /gno.land/r/x:y'; '' -> 'nothing'."""
    return ", ".join(f"{gnot(n)} GNOT" if d == "ugnot" else f"{n:,} {d}" for n, d in coin_parts(coins)) or "nothing"


def meta(k, v=None, net="main"):
    c = db(net)
    if v is None:
        r = c.execute("select v from meta where k=?", (k,)).fetchone()
        return r[0] if r else None
    with c:
        c.execute("insert or replace into meta values(?,?)", (k, str(v)))


def query_words(q):
    """The words of a search box value, each once: a word typed eight times asks for nothing more than once, and
    cost every other visitor seconds (2026-12-22)."""
    return list(dict.fromkeys(w[:WORD_MAX] for w in re.findall(r"\w+", q.lower())))[:WORDS_MAX]


def fts_query(q):
    """The FTS5 expression for a search box value, or None. Only word characters reach FTS5, each
    word quoted, so operators (NEAR, OR, column filters, quotes) typed in the box are plain text.
    Every word must match; the last is a prefix so results follow each key press, but only from
    PREFIX_MIN characters, because a one-letter prefix matches almost every row."""
    words = query_words(q)
    if not words:
        return None
    last = f'"{words[-1]}"' + ("*" if len(words[-1]) >= PREFIX_MIN else "")
    return " ".join([f'"{w}"' for w in words[:-1]] + [last])


def find_tx(q, net="main", n=5):
    q = q.strip()
    if not HASH.match(q):
        return []
    lo = q.upper()
    rows = db(net).execute("""select t.hash, t.height, t.time, t.ok, t.caller, t.kind, t.pkg, t.func, coalesce(m.n, 1)
                              from tx t left join tx_msgs m on m.hash = t.hash where t.hash >= ? and t.hash < ? limit ?""",
                           (lo, lo + "G", n)).fetchall()
    return [{"url": f"tx:{h}", "realm": f"tx:{h}", "kind": "tx", "title": f"Transaction {h[:12]}",
             "snippet": tx_line(ca, k, p, f, ok) + (f", and {msgs - 1} more message{'s' if msgs > 2 else ''}" if msgs > 1 else ""),
             "height": ht, "time": t} for h, ht, t, ok, ca, k, p, f, msgs in rows]


def tx_what(kind, pkg, func, ok):
    what = {"call": f"called {pkg.removeprefix('gno.land')}.{func}", "addpkg": f"deployed {pkg.removeprefix('gno.land')}",
            "send": "sent coins", "run": "ran a script"}.get(kind, kind or "sent a transaction")
    return what + ("" if ok else ", failed")


def tx_line(caller, kind, pkg, func, ok):
    return f"{caller or 'Someone'} {tx_what(kind, pkg, func, ok)}"


def entry_result(url, net="main"):
    """One page as a result, with the same fields search() gives, or None."""
    r = db(net).execute("""select p.url, p.realm, p.kind, p.title, substr(p.body, 1, 200), coalesce(r.users,0), coalesce(r.inbound,0),
                                  coalesce(r.imports,0), coalesce(r.calls,0), coalesce(r.last_height,0), coalesce(r.gnot,0)
                           from pages p left join realms r on r.realm=p.realm where p.url=?""", (url,)).fetchone()
    if not r:
        return None
    url, realm, kind, title, snip, users, inbound, imports, calls, last, ug = r
    if part_of(url, realm, kind, shared_tokens(net) if kind == "token" else ()):
        inbound = imports = 0
        users = 0 if kind == "token" else users
    return {"url": url, "realm": realm, "kind": kind, "title": title, "snippet": snip, "users": users, "links": inbound,
            "imports": imports, "txs": calls if kind == "user" else 0, "last": last,
            "gnot": gnot(ug) if ug and ":" not in url and kind == "realm" else ""}


def find_user(q, net="main"):
    """The account a full address names, whatever pages mention it: as text it stood below its own realms (2026-12-22)."""
    r = entry_result("user:" + q.strip(), net) if ADDR.match(q.strip()) else None
    return [r] if r else []


def find_path(q, net="main"):
    """Results for a query that is a package path (2026-11-15: an exact path must come first): the
    exact page, then the entry's own pages and source, then its sub-paths by use. [] otherwise."""
    m = PATH.match(q.strip())
    if not m:
        return []
    entry, tail = "gno.land/" + m[1], m[2] or ""
    c = db(net)
    if not c.execute("select 1 from pages where realm=? limit 1", (entry,)).fetchone():
        return []
    urls = [entry + tail, entry]
    urls += [u for (u,) in c.execute("select url from pages where realm=? and url like ? order by length(url), url limit ?",
                                     (entry, entry + ":%", OWN_PAGES))]
    urls.append(entry + "$source")
    urls += [r for (r,) in c.execute("""select realm from realms where realm like ? escape '\\' and realm <> ?
                                         order by uweight desc, realm limit ?""",
                                     (entry.replace("_", "\\_").replace("%", "\\%") + "/%", entry, CHILDREN))]
    out, seen = [], set()
    for u in urls:
        if u in seen:
            continue
        seen.add(u)
        r = entry_result(u, net)
        if r:
            out.append(r)
    return out


PART_USE = 0.5   # the share of its realm's users' weight a page inside a realm ranks with (part_of)
PATH_NAME = 1.5  # enough for a path that spells the query to pass a busier realm that only mentions it


def shared_tokens(net="main"):
    """Realms holding several tokens: launchpads and factories, where anyone may add one."""
    return {r for (r,) in db(net).execute("select realm from pages where kind='token' group by realm having count(*) > 1")}


def part_of(url, realm, kind, shared):
    """Whether a page is one of many in its realm that somebody else may have written: a sub-page, or a token of a realm
    that holds several. What the realm earned is not theirs (2026-12-22): a registry imported by 38 packages has a page
    for every token anybody registers, under whatever name they chose, and each came first for that name with "imported
    by 38" beneath it."""
    return (kind == "realm" and ":" in url) or (kind == "token" and realm in shared)


def squash(s):
    """'Gov DAO', 'gov_dao' and 'gov-dao' all become 'govdao'."""
    return re.sub(r"[^a-z0-9]", "", s.lower())


def path_tails(realm):
    """Every run of trailing path parts, squashed: r/gov/dao gives {'dao', 'govdao'}."""
    parts = realm.split("/")[2:]  # after gno.land/r
    return {squash("".join(parts[i:])) for i in range(len(parts))}


def find_token(q, net="main"):
    """The token whose symbol or name is exactly the query, any case: typing a symbol means that token, the one in real
    use. Names are free: a public factory gives anyone a token of any name in one call, and with every match put first,
    in no order, copies pushed the real one down and then out (2026-12-22). So it is the most used one of those with a
    realm of their own, holders breaking a tie; the others, and a name no used token has, are left to the text results.
    The title is 'Name (SYMBOL)', so both halves are matched without a column of their own."""
    t = q.strip().lower()
    if not t or len(t) > 80:
        return []
    # the box's % and _ are text here, not LIKE wildcards: "%" put five unrelated tokens first (2026-12-05)
    e = t.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    rows = db(net).execute("""select p.url, p.realm, r.uweight, p.md from pages p join realms r on r.realm = p.realm
                              where p.kind='token' and r.uweight > 0 and
                              (lower(p.title) = ? or lower(p.title) like ? escape '\\' or lower(p.title) like ? escape '\\')""",
                           (t, "% (" + e + ")", e + " (%")).fetchall()
    shared = shared_tokens(net) if rows else ()
    held = lambda md: int((HOLDERS.search(md or "") or ["", "0"])[1].replace(",", ""))
    rows = sorted((-uw, -held(md), url) for url, realm, uw, md in rows if realm not in shared)
    return [r for r in (entry_result(u, net) for _, _, u in rows[:1]) if r]


def importers(dst, net="main", n=50):
    """Packages and realms importing dst, most used first: [(path, kind, users)]."""
    return db(net).execute("""select i.src, case when i.src like 'gno.land/p/%' then 'pkg' else 'realm' end, coalesce(r.users, 0)
                              from imports i left join realms r on r.realm=i.src where i.dst=?
                              order by coalesce(r.uweight,0) desc, i.src limit ?""", (dst, n)).fetchall()


def search(q, n=20, net="main", kind=None, offset=0):
    """Ranked results offset..offset+n (up to MAX_RESULTS deep), and whether more follow."""
    t0 = time.perf_counter()
    offset = max(0, min(int(offset), MAX_RESULTS - 1))
    if kind:  # one kind only (agents asking for packages): rank as usual, then keep that kind
        ranked = [x for x in _ranked(q, 200, net) if x["kind"] == kind]
    else:
        ranked = _ranked(q, min(offset + n + 1, MAX_RESULTS + 1), net)
    end = min(offset + n, MAX_RESULTS)
    return {"results": _snippets(q, ranked[offset:end], net), "more": len(ranked) > end and end < MAX_RESULTS,
            "took_ms": round((time.perf_counter() - t0) * 1000, 1)}


def markers(q):
    """What finds a query's words in a page's text as the index matched them (whole words in any case, accents aside, the
    last one as a prefix): for each, how it starts and the expression that must match there."""
    words, out, gap = query_words(q), [], r"[\W_]{1,3}"  # the index splits words at _ too
    for i, w in enumerate(words):
        parts = [p for p in w.translate(FOLD).lower().split("_") if p]
        if parts:
            tail = r"[^\W_]{0,60}" if i == len(words) - 1 and len(w) >= PREFIX_MIN else ""
            out.append((parts[0], re.compile(gap.join(map(re.escape, parts)) + tail + r"(?![^\W_])")))
    return out


def places(text, words):
    """Where the words (markers) stand in a lower-case text, in order: [(start, end, which word)], for each word its first
    SNIP_HITS at most, among the first SNIP_LOOK places that start like it."""
    hits = []
    for n, (head, rx) in enumerate(words):
        at, left, found = text.find(head), SNIP_LOOK, 0
        while at >= 0 and left and found < SNIP_HITS:
            m = rx.match(text, at) if not at or not text[at - 1].isalnum() else None
            if m:
                hits.append((at, m.end(), n))
                found += 1
            left -= 1
            at = text.find(head, m.end() if m else at + 1)
    return sorted(hits)


def snippet(body, words):
    """About SNIP_TOKENS words of a page's text round the first place where the most different words of the query (markers)
    stand together, each match between HI0 and HI1; the start of the text when only the title or path matched. The work
    is bounded by the page's length: FTS5's own snippet() weighs every match against every other, so a page of one word
    repeated took seconds, and a few such pages took that word off the search (2026-12-22)."""
    text = body.lower()
    hits = places(text, words) if len(text) == len(body) else []
    if len({n for _, _, n in hits}) < len(words) and not body.isascii():
        hits = places(body.translate(FOLD).lower(), words)  # "cafe" finds "café"; one for one, so the places still hold
    best, lo, hi, first, here = 0, 0, 0, 0, collections.Counter()
    for start, end, word in hits:
        here[word] += 1
        while end - hits[first][0] > SNIP_SPAN and hits[first][0] < start:
            here[hits[first][2]] -= 1
            first += 1
        n = sum(c > 0 for c in here.values())
        if n > best:
            best, lo, hi = n, hits[first][0], end
    a, b = max(0, lo - SNIP_SPAN), min(len(body), hi + SNIP_SPAN)
    toks = [(m.start(), m.end()) for m in TOKEN.finditer(body, a, b)]
    if toks and a and toks[0][0] == a and TOKEN.match(body, a - 1):
        toks.pop(0)  # the end of a word that starts before the stretch read
    if len(toks) > 1 and b < len(body) and toks[-1][1] == b and TOKEN.match(body, b):
        toks.pop()
    if not toks:
        return body[lo:hi][:SNIP_SPAN]
    before = sum(e <= lo for _, e in toks)
    inside = sum(s < hi and e > lo for s, e in toks)
    # it reads best from the start of the text or of a sentence, when the matches still fit after it
    starts = [k for k in range(max(0, before + inside - SNIP_TOKENS), before + 1)
              if (k == 0 and a == 0) or (k and re.search(r"[.:!?]\s", body[toks[k - 1][1]:toks[k][0]]))] if before < len(toks) else []
    i = starts[0] if starts else max(0, min(before - max(0, SNIP_TOKENS - inside) // 2, len(toks) - SNIP_TOKENS))
    last = min(i + SNIP_TOKENS, len(toks)) - 1
    start = max(0, toks[i][0] - 20) if i == 0 and a == 0 else toks[i][0]
    end = min(len(body), toks[last][1] + 20) if last == len(toks) - 1 and b == len(body) else toks[last][1]
    out, at = "…" if start else "", start
    for s, e, _ in hits:
        if s >= start and e <= end:
            out += body[at:s] + HI0 + body[s:e] + HI1
            at = e
    return out + body[at:end] + ("…" if end < len(body) else "")


def _snippets(q, results, net):
    """Fill in the snippets of text results, for the rows returned only. A snippet re-reads its page's
    text; building one for every match before the list was cut made a common word like "the" cost half
    a second to a second (2026-11-25)."""
    want = {r["url"]: r for r in results if r.pop("_text", None)}
    if want:
        words = markers(q)
        for url, body in db(net).execute(f"select url, body from pages where url in ({','.join('?' * len(want))})", list(want)):
            want[url]["snippet"] = snippet(body or "", words)
    return results


def _ranked(q, n, net):
    """The first n results for q, best first: transaction, exact address, path and token matches, then text."""
    out = find_tx(q, net) + find_user(q, net) + find_path(q, net)
    out += [r for r in find_token(q, net) if r["url"] not in {x["url"] for x in out}]
    fq = fts_query(q)
    if not fq:
        return out[:n]
    rows = db(net).execute(
        """select f.url, p.realm, p.kind, p.title, substr(p.body, 1, 20),
                  bm25(fts, 0, 8.0, 4.0, 1.0), coalesce(r.inbound,0), coalesce(r.calls,0), coalesce(r.users,0),
                  coalesce(r.imports,0), coalesce(r.last_height,0), coalesce(r.gnot,0), coalesce(r.uweight,0)
           from fts f join pages p on p.url=f.url left join realms r on r.realm=p.realm
           where fts match ? order by bm25(fts, 0, 8.0, 4.0, 1.0) limit 200""", (fq,)).fetchall()
    scored, shared = [], shared_tokens(net)
    for url, realm, kind, title, head, bm, inbound, calls, users, imports, last, ug, uw in rows:
        # Ranking will be gamed, so text match alone decides little. Real use counts most: uw is users
        # weighted by account age, breadth and active days (see indexer.usage). Inbound and imports
        # count distinct other namespaces linking here or importing it. Raw calls count little,
        # because one bot makes thousands. A page others may have written has a part of its realm's use at most.
        if part_of(url, realm, kind, shared):
            uw, users = (0, 0) if kind == "token" else (uw * PART_USE, users)  # a factory's users are not one token's
            calls = inbound = imports = 0
        boost = (1 + 0.45 * math.log1p(uw) + 0.05 * math.log1p(calls) + 0.25 * math.log1p(inbound)
                 + 0.3 * math.log1p(imports) + (0.3 if ":" not in url and "$" not in url else 0))
        if ":" not in url and "$" not in url and squash(q) in path_tails(realm):
            boost *= PATH_NAME  # "govdao" means r/gov/dao: a path is owned, unlike a title anyone can copy
        if (head or "").startswith("realm without a page"):
            boost *= 0.35  # a realm with something to read beats one that is only a name
        boost *= KIND_WEIGHT.get(kind, 1.0)
        scored.append((bm * boost, url, realm, kind, title, users, inbound, imports, calls, last, ug))  # bm25 < 0: lower is better
    scored.sort()
    per_realm, per_ns, seen = {}, {}, {r["url"] for r in out}
    for r in out:  # exact-path results count towards the caps too
        per_realm[r["realm"]] = per_realm.get(r["realm"], 0) + 1
    for _, url, realm, kind, title, users, inbound, imports, calls, last, ug in scored:
        ns = namespace(realm)
        if url in seen:
            continue
        if per_realm.get(realm, 0) >= PER_REALM or per_ns.get(ns, 0) >= PER_NS:
            continue  # one entry, or one namespace full of look-alikes, cannot fill the page
        per_realm[realm] = per_realm.get(realm, 0) + 1
        per_ns[ns] = per_ns.get(ns, 0) + 1
        out.append({"url": url, "realm": realm, "kind": kind, "title": title, "snippet": "", "_text": True, "users": users,
                    "links": inbound, "imports": imports, "txs": calls if kind == "user" else 0, "last": last,
                    "gnot": gnot(ug) if ug and ":" not in url and kind == "realm" else ""})
        if len(out) >= n:
            break
    return out[:n]


def tx_md(row, net="main"):
    """Markdown of a transaction: every message when it has several, and what they sent together. What was sent is said
    only when it is known: inside the indexer's coins coverage, and once it was read whether there are more messages than
    the first (meta msgs_height). A swap from GNOT is Approve, Deposit, Swap: the first sends nothing, and "Sent nothing"
    stood on 4,785 such pages (2026-12-22)."""
    h, ht, t, ok, ca, k, p, f, co = row
    many = db(net).execute("select n, coins, first from tx_msgs where hash=?", (h,)).fetchone()
    lo, hi, read = (meta(x, net=net) for x in ("coins_lo", "coins_hi", "msgs_height"))  # None until known; 0 is genesis
    covered = lo is not None and int(lo) <= ht <= int(hi) and co is not None
    n, total, first = (many[0], many[1], json.loads(many[2])) if many else (1, co, [[k, p, f, co]])

    def did(m, sent=""):  # sent: what one of several messages sent, said on its own line of the list
        w = f"sent {sent}" if sent and m[0] == "send" else tx_what(m[0], m[1], m[2], True) + (f", sent {sent}" if sent else "")
        return w[:1].upper() + w[1:]
    md = (f"# Transaction\n\n`{h}`\n\n- Block {ht:,}\n- {t[:19].replace('T', ' ')} UTC\n- {'Succeeded' if ok else 'Failed'}\n"
          f"- From [{ca}](/u/{ca})\n" + (f"- {n} messages, listed below\n" if many else f"- {did(first[0])}\n"))
    if covered and (many or (read is not None and ht <= int(read))):
        md += f"- Sent {coins_text(total)}{' in all' if many and total else ''}{'' if ok else ' (failed, so nothing moved)'}\n"
    if many:
        md += "\n" + "".join(f"{i}. {did(m, coins_text(m[3]) if covered and m[3] else '')}\n" for i, m in enumerate(first, 1))
        if n > len(first):
            md += f"\nand {n - len(first)} more\n"
    for r in dict.fromkeys(m[1].removeprefix("gno.land") for m in first if m[1].startswith("gno.land/r/")):
        md += f"\n[Open {r}]({r})\n"
    return md


def page(url, net="main"):
    if url.startswith("tx:"):
        r = db(net).execute("select hash, height, time, ok, caller, kind, pkg, func, coins from tx where hash=?", (url[3:],)).fetchone()
        return {"url": url, "realm": url, "title": "Transaction", "md": tx_md(r, net), "crawled_at": 0, "height": r[1]} if r else None
    r = db(net).execute("select url, realm, title, md, crawled_at, height from pages where url=?", (url,)).fetchone()
    return dict(zip(["url", "realm", "title", "md", "crawled_at", "height"], r)) if r else None


def account_md(addr, acct):
    """Markdown for an account read live from the node (chain.account). Values are chain input."""
    if not acct:
        return f"# {addr[:10]}…{addr[-4:]}\n\n`{addr}`\n\nNo account at this address on chain yet.\n"
    md = [f"# {addr[:10]}…{addr[-4:]}", "", f"`{addr}`", "", f"- Balance {coins_text(clean(acct.get('coins'), 300))}"]
    v = acct.get("vesting") or {}
    if v.get("original_vesting"):
        when = lambda t: time.strftime("%Y-%m-%d", time.gmtime(int(t))) if str(t).isdigit() else "?"
        md.append(f"- Vesting {coins_text(clean(v['original_vesting'], 300))}, from {when(v.get('start_time'))} to {when(v.get('end_time'))}")
    md.append("- No transactions yet" if str(acct.get("sequence", "0")) == "0" else f"- Signed {int(acct['sequence']):,} transactions")
    return "\n".join(md) + "\n"


def stats(net="main"):
    c = db(net)
    kinds = dict(c.execute("select kind, count(*) from pages group by kind"))
    return {"pages": kinds.get("realm", 0), "realms": c.execute("select count(*) from realms where realm like 'gno.land/r/%'").fetchone()[0],
            "packages": kinds.get("pkg", 0), "users": kinds.get("user", 0),
            "txs": c.execute("select count(*) from tx").fetchone()[0], "height": int(meta("height", net=net) or 0)}
