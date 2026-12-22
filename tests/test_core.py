"""Core checks without a browser or network: query parsing, cleaning, extraction, ranking.
Run: python3 -m unittest discover -s tests"""
import contextlib
import io
import os
import re
import tempfile
import time
import types
import unittest

_tmp = tempfile.TemporaryDirectory(prefix="gnosearch-test-")  # removed when the run ends (mkdtemp left one a run)
os.environ["GNOSEARCH_DB"] = os.path.join(_tmp.name, "index.db")

from gnosearch import auth, chain, crawl, indexer, store  # noqa: E402


@contextlib.contextmanager
def stub(module, **fakes):
    """Replace module attributes for one block, quietly (the crawler prints progress)."""
    old = {k: getattr(module, k) for k in fakes}
    for k, v in fakes.items():
        setattr(module, k, v)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            yield
    finally:
        for k, v in old.items():
            setattr(module, k, v)


@contextlib.contextmanager
def web():
    """The web server on a free port, with fresh rate limits: its address."""
    import threading
    from http.server import ThreadingHTTPServer
    from gnosearch import server
    srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        with stub(server, visitors=server.Bucket()):
            yield f"http://127.0.0.1:{srv.server_address[1]}"
    finally:
        srv.shutdown()
        srv.server_close()


def fail(e):
    def raise_(*a, **k):
        raise e
    return raise_


class Query(unittest.TestCase):
    def test_words_are_quoted_and_last_is_prefix(self):
        self.assertEqual(store.fts_query("Board game"), '"board" "game"*')

    def test_operators_are_plain_text(self):
        self.assertEqual(store.fts_query('a" OR title:x NEAR(y) *'), '"a" "or" "title" "x" "near" "y"')

    def test_short_last_word_is_not_a_prefix(self):
        self.assertEqual(store.fts_query("b"), '"b"')

    def test_caps(self):
        fq = store.fts_query(" ".join(chr(97 + i) + "w" * 100 for i in range(20)))
        self.assertEqual(fq.count('"') // 2, store.WORDS_MAX)
        self.assertNotIn("w" * (store.WORD_MAX + 1), fq)

    def test_a_repeated_word_is_asked_once(self):
        # "b" typed eight times took 4 s and made everybody else's searches ten times slower (2026-12-22)
        self.assertEqual(store.fts_query("nft NFT nft swap nft"), '"nft" "swap"*')

    def test_nothing_to_search(self):
        self.assertIsNone(store.fts_query("<>!? ..."))


class Snippets(unittest.TestCase):
    def cut(self, body, q):
        return store.snippet(body, store.markers(q)).replace(store.HI0, "[").replace(store.HI1, "]")

    def test_the_words_as_the_index_matches_them(self):
        self.assertEqual(self.cut("Vote in the Gov DAO today", "dao gov vo"), "[Vote] in the [Gov] [DAO] today")  # the last is a prefix
        self.assertEqual(self.cut("a daoist dao", "dao x"), "a daoist [dao]")  # the others are whole words
        self.assertEqual(self.cut("memba_arcade is a memba arcade", "memba_arcade"), "[memba_arcade] is a [memba arcade]")
        self.assertEqual(self.cut("Un Café à Zürich, İzmir", "cafe zurich izmir"), "Un [Café] à [Zürich], [İzmir]")
        self.assertEqual(self.cut("only the title matched here", "gnoswap"), "only the title matched here")
        self.assertEqual(self.cut("", "x"), "")

    def test_a_short_stretch_where_the_most_words_meet(self):
        far = "swap " + "filler " * 200 + "then you can swap any token here " + "filler " * 200
        s = self.cut(far, "swap token")
        self.assertIn("[swap] any [token]", s)
        self.assertTrue(s.startswith("…") and s.endswith("…"))
        self.assertLessEqual(len(s.split()), store.SNIP_TOKENS + 1)
        self.assertTrue(self.cut("One thing. " + "word " * 30 + "end. Pool of tokens and more words follow it here now", "tokens").startswith("…Pool of [tokens]"))

    def test_no_page_makes_it_slow(self):
        # FTS5's snippet() took over a second on one such page, and a few of them took the word off the search
        for body, q in (("nft " * 12500, "nft"), ("a" * 50000, "a"), ("xnft" * 12500, "nft"), ("é " * 25000, "e x"),
                        ("nft___" * 8000, "nft_nft"), ("b c " * 12500, "b c d e f g h")):
            t = time.perf_counter()
            self.assertLess(len(self.cut(body, q)), 1000)
            self.assertLess(time.perf_counter() - t, 0.1, q)


class Clean(unittest.TestCase):
    def test_markers_and_controls_removed(self):
        self.assertEqual(store.clean("a\x02b\x03c\x00‮d\n", 100), "abcd\n")

    def test_capped(self):
        self.assertEqual(len(store.clean("x" * 10_000, 160)), 160)


class Extract(unittest.TestCase):
    def test_split(self):
        self.assertEqual(crawl.split("/r/a/b:page/2"), ("gno.land/r/a/b", "page/2"))
        self.assertIsNone(crawl.split("/r/a/b$source"))

    def test_text_and_title(self):
        md = "# Hello *World*\n\n![x](https://e/x.png) [link words](https://e) `code`\n```go\nsecret\n```"
        self.assertEqual(crawl.title_of(md, "gno.land/r/a"), "Hello World")
        self.assertEqual(crawl.title_of("# memba_arcade_leaderboard_v1", "x"), "memba_arcade_leaderboard_v1")
        self.assertEqual(crawl.title_of("# _Big_ **news** [here](/r/x)", "x"), "Big news here")
        t = crawl.text_of(md)
        self.assertIn("link words", t)
        self.assertNotIn("secret", t)
        self.assertNotIn("x.png", t)
        self.assertEqual(crawl.text_of("[![badge](https://e/b.svg)](https://e) [a [b](/r/x) [c] (d) <b>bold</b> 1 < 2"), "a [b [c] (d) bold 1 < 2")

    def test_no_page_makes_it_slow(self):
        # "[" 200,000 times kept the crawler busy for minutes, and no other page of that network was renewed (2026-12-22)
        n = store.MD_MAX
        for bit in ("[", "![", "<", "](", "[a]", "[a](", "![a](", "# (", "# _", "```", "()", "\n#"):
            for md in (bit * (n // len(bit)), "# a" + bit * (n // len(bit) - 3) + "b"):
                t = time.perf_counter()
                crawl.text_of(md), crawl.title_of(md, "gno.land/r/x")
                self.assertLess(time.perf_counter() - t, 1, bit)


class Ranking(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        c = store.db()
        for t in ("pages", "fts", "realms"):
            c.execute(f"delete from {t}")
        put = lambda r, title, body: store.put_realm(r, [(r, title, body, body)], 1, 1)
        put("gno.land/r/real/dex", "Dex", "swap tokens on a dex")
        put("gno.land/r/spam/dex", "dex dex dex swap swap", "dex swap dex swap dex swap dex swap")
        for i in range(8):
            put(f"gno.land/r/flood/dex{i}", "dex swap", "dex swap")
        store.put_realm("gno.land/r/big/site", [(f"gno.land/r/big/site:{i}", "swap page", "swap", "swap") for i in range(6)], 1, 1)
        store.set_signals(users={"gno.land/r/real/dex": 200}, uweight={"gno.land/r/real/dex": 150.0},
                          inbound={"gno.land/r/real/dex": 5}, calls={"gno.land/r/spam/dex": 100_000})

    def test_used_realm_beats_keyword_stuffing(self):
        self.assertEqual(store.search("dex swap")["results"][0]["realm"], "gno.land/r/real/dex")

    def test_one_namespace_cannot_fill_the_page(self):
        rs = store.search("dex swap", 50)["results"]
        self.assertLessEqual(sum(r["realm"].startswith("gno.land/r/flood/") for r in rs), store.PER_NS)

    def test_one_realm_at_most_three(self):
        rs = store.search("swap", 50)["results"]
        self.assertLessEqual(sum(r["realm"] == "gno.land/r/big/site" for r in rs), store.PER_REALM)

    def test_snippet_markers_only_from_us(self):
        store.put_realm("gno.land/r/evil/x", [("gno.land/r/evil/x", "evil", "zebra \x02<img src=x onerror=alert(1)>\x03", "")], 1, 1)
        s = store.search("zebra")["results"][0]["snippet"]
        self.assertEqual(s.count("\x02"), 1)  # only the match marker we added

    def test_unchanged_realm_is_not_rewritten(self):
        r = "gno.land/r/real/dex"
        before = store.db().execute("select rowid from fts where url=?", (r,)).fetchone()
        store.put_realm(r, [(r, "Dex", "swap tokens on a dex", "swap tokens on a dex")], 2, 2)
        self.assertEqual(before, store.db().execute("select rowid from fts where url=?", (r,)).fetchone())


class Kinds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        store.put_realm("gno.land/p/demo/tree", [("gno.land/p/demo/tree", "tree - balanced tree", "balanced tree code", "")], 1, 1, kind="pkg")
        store.put_realm("gno.land/p/spam/tree", [("gno.land/p/spam/tree", "tree tree tree", "balanced tree tree tree", "")], 1, 1, kind="pkg")
        for i in range(4):
            store.put_imports(f"gno.land/r/app{i}/x", ["gno.land/p/demo/tree"])
        store.set_signals(imports=store.import_counts())
        a = "g1" + "q" * 38
        store.put_realm("user:" + a, [("user:" + a, "alice", f"alice {a}", "# alice")], 1, 1, kind="user")
        store.put_txs([("ab" * 32, 7, "2026-11-15 00:00:00", True, a, "call", "gno.land/r/x/y", "Do<b>", "")])

    def test_imported_package_beats_stuffed_one(self):
        r = store.search("balanced tree")["results"][0]
        self.assertEqual((r["url"], r["kind"], r["imports"]), ("gno.land/p/demo/tree", "pkg", 4))

    def test_code_and_realm_pages_replace_separately(self):
        e = "gno.land/r/both/x"
        store.put_realm(e, [(e, "page", "words", "")], 1, 1)
        store.put_realm(e, [(e + "$source", "src", "code", "")], 1, 1, kind="code")
        store.put_realm(e, [(e, "page", "new words", "")], 2, 2)
        self.assertIsNotNone(store.page(e + "$source"))

    def test_user_by_name_and_address_prefix(self):
        self.assertEqual(store.search("alice")["results"][0]["kind"], "user")
        self.assertEqual(store.search("g1qqqq")["results"][0]["title"], "alice")

    def test_tx_by_hash_prefix_any_case(self):
        r = store.search("ABABABAB")["results"][0]
        self.assertEqual((r["kind"], r["url"]), ("tx", "tx:" + "AB" * 32))
        self.assertIn("/r/x/y.Do<b>", r["snippet"])  # raw here; the app writes it as text
        self.assertIn("Block 7", store.page(r["url"])["md"])

    def test_not_a_hash(self):
        self.assertEqual(store.find_tx("abc"), [])
        self.assertEqual(store.find_tx("zz" * 10), [])

    def test_no_testnet_without_its_file(self):
        self.assertEqual(store.nets(), ["main"])


class Urls(unittest.TestCase):
    def test_page_addresses(self):
        from gnosearch import server
        ok = ["gno.land/r/a/b", "gno.land/r/a/b:x/y", "gno.land/p/a/b", "gno.land/r/a/b$source", "user:g1" + "a" * 38, "tx:" + "A" * 64]
        bad = ["javascript:alert(1)", "gno.land/p/a/b:x", "user:g1<img>", "tx:zz", "gno.land/r/../../etc", "gno.land/x/a"]
        good = lambda u: bool(server.LIVE_URL.match(u) or server.INDEX_URL.match(u))
        self.assertTrue(all(good(u) for u in ok))
        self.assertEqual([u for u in bad if good(u)], ["gno.land/r/../../etc"])  # dots are path text to the node, never a file path


class Scripts(unittest.TestCase):
    def test_scripts_come_from_this_site(self):
        # the policy allows scripts from this site only (2026-11-25): a tag naming a CDN, or a library upgrade
        # that renames its file in one place and not the other, fails here instead of breaking the reader
        from gnosearch import server
        self.assertIn("script-src 'self';", server.CSP)
        for page in ("index.html", "api.html", "auth.html"):
            with open(os.path.join(server.WEB, page)) as f:
                for src in re.findall(r'<script[^>]* src="([^"]*)"', f.read()):
                    self.assertIn(src, server.STATIC, f"{page} loads {src}")
                    self.assertTrue(os.path.exists(os.path.join(server.WEB, server.STATIC[src][0])), src)


class Turns(unittest.TestCase):
    def test_busy_server_says_so(self):
        # every turn taken (2026-11-30): an index request waits WAIT seconds, then gets 503 with Retry-After,
        # and answers again once a turn is free, so a crowd queues instead of holding memory all at once
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from gnosearch import server
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/stats"
        turns = server.POOL.start()
        try:
            with stub(server, WAIT=0.2):
                held = [turns.take("someone", 1) for _ in range(server.WORKERS)]
                try:
                    with self.assertRaises(urllib.error.HTTPError) as e:
                        urllib.request.urlopen(url, timeout=5)
                    self.assertEqual((e.exception.code, e.exception.headers["Retry-After"]), (503, "2"))
                finally:
                    for w in held:
                        turns.give("someone", w)
                with urllib.request.urlopen(url, timeout=5) as r:
                    self.assertEqual(r.status, 200)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_turns_go_round_the_visitors(self):
        # one visitor's crowd of searches cannot hold up anyone else's (2026-12-06): a free worker goes to the
        # waiting visitor holding the fewest, then to the one served longest ago, and within one visitor in order
        import threading
        from gnosearch import pool
        t, order = pool.Turns(["w1", "w2"]), []
        mine = [t.take("a", 1), t.take("a", 1)]

        def ask(who):
            w = t.take(who, 5)
            order.append(who)
            if who == "b":  # b keeps its worker, so a's two then share the other one, in turn
                return
            time.sleep(0.05)
            t.give(who, w)
        asks = []
        for who in ("a", "a", "b"):  # a asks twice more before b asks once
            asks.append(threading.Thread(target=ask, args=(who,)))
            asks[-1].start()
            while len(t.waiting) < len(asks):
                time.sleep(0.001)
        t.give("a", mine.pop())  # a still holds one, b none: b is next, though a asked first
        time.sleep(0.1)
        self.assertEqual(order, ["b"])
        t.give("a", mine.pop())
        for a in asks:
            a.join(5)
        self.assertEqual(order, ["b", "a", "a"])
        t.take("b", 1)  # b now holds both
        with self.assertRaises(pool.Busy):  # nobody waits past their wait, and a visitor gone is forgotten
            t.take("c", 0.05)
        self.assertEqual((t.waiting, t.held, set(t.last)), ([], {"b": 2}, {"b"}))

    def test_workers_answer_and_are_replaced(self):
        # index reads run in worker processes (2026-12-06): a call answers what the index says, an error comes back
        # by name, and a worker that dies or runs past the timeout is replaced: its call is Busy, the next answered
        from gnosearch import pool
        store.put_realm("gno.land/r/w/kept", [("gno.land/r/w/kept", "Kept", "kept", "# Kept")], 1, 1)
        p = pool.Pool(1, 10)
        try:
            self.assertEqual(p.call("a", 1, "page", "gno.land/r/w/kept", "main"), store.page("gno.land/r/w/kept"))
            with self.assertRaises(pool.Failed) as e:
                p.call("a", 1, "page", None, "main")
            self.assertEqual(str(e.exception), "AttributeError")
            dead = p.turns.idle[0]
            dead.proc.kill()
            dead.proc.join()
            with self.assertRaises(pool.Busy):
                p.call("a", 1, "stats", "main")
            self.assertEqual(p.call("a", 1, "stats", "main"), store.stats("main"))
            slow = p.turns.idle[0]
            with stub(p, timeout=0):
                with self.assertRaises(pool.Busy):
                    p.call("a", 1, "stats", "main")
            self.assertFalse(slow.proc.is_alive())
            self.assertEqual(p.call("a", 1, "stats", "main")["height"], store.stats("main")["height"])
            self.assertEqual(len(p.turns.idle), 1)
        finally:
            for w in p.turns.idle:
                w.stop()

    def test_a_failure_is_in_the_log_without_what_was_asked(self):
        # 2026-12-22: with a damaged text index every search answered 500 and nothing was written anywhere
        from gnosearch import pool
        store.search("x")  # the file and its tables are there

        def broken(*a):
            store.db().execute("select body from no_such_table where 'secret words' = ''")
        try:
            broken()
        except Exception as e:
            line = pool.failure("search (main)", e)
        self.assertRegex(line, r"^search \(main\) failed: OperationalError SQLITE_ERROR, at test_core\.py:\d+ broken < ")
        self.assertNotIn("secret", line)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for _ in range(3):
                pool.note(line)
        self.assertEqual(out.getvalue().count("\n"), 1)  # the same failure once a minute, not once a visitor


class Nodes(unittest.TestCase):
    """A slow or silent node (2026-12-05): a live page holds no search turn, one node does not hold up the
    other, and a visitor gets the indexed copy instead of waiting for a node that does not answer."""
    @classmethod
    def setUpClass(cls):
        import base64
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from gnosearch import server
        cls.server = server

        def node(delay):
            class Node(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def do_GET(self):
                    time.sleep(delay)
                    body = json.dumps({"result": {"response": {"ResponseBase": {
                        "Data": base64.b64encode(b"# Live page").decode(), "Error": None}}}}).encode()
                    try:
                        self.send_response(200)
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                    except OSError:
                        pass  # the caller gave up first, as it should
            s = ThreadingHTTPServer(("127.0.0.1", 0), Node)
            threading.Thread(target=s.serve_forever, daemon=True).start()
            return s
        cls.nodes = [node(0), node(3)]
        cls.fast, cls.slow = (f"http://127.0.0.1:{s.server_address[1]}" for s in cls.nodes)
        cls.web = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.web.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.web.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        for s in cls.nodes + [cls.web]:
            s.shutdown()
            s.server_close()

    def page(self, u, who="one"):
        import json
        import urllib.request
        with urllib.request.urlopen(urllib.request.Request(f"{self.base}/api/page?u={u}", headers={"X-Who": who}), timeout=10) as r:
            return r.status, json.load(r)

    def refused(self, u):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as e:
            self.page(u)
        return e.exception.code

    def test_live_page_needs_no_turn(self):
        s = self.server
        turns = s.POOL.start()
        with stub(s, WAIT=0.2, NODES={"main": self.fast, "test": ""}), stub(chain, GAP=0):
            held = [turns.take("someone", 1) for _ in range(s.WORKERS)]
            try:
                status, d = self.page("gno.land/r/a/live")
            finally:
                for w in held:
                    turns.give("someone", w)
        self.assertEqual((status, d["live"], d["md"]), (200, True, "# Live page"))

    def test_silent_node_gives_the_indexed_copy(self):
        s = self.server
        store.put_realm("gno.land/r/a/kept", [("gno.land/r/a/kept", "Kept", "kept", "# Kept page")], 1, 1)
        with stub(s, LIVE_TIMEOUT=0.3, NODES={"main": self.slow, "test": ""}), stub(chain, GAP=0):
            t0 = time.monotonic()
            status, d = self.page("gno.land/r/a/kept")
        self.assertEqual((status, d["live"], d["md"]), (200, False, "# Kept page"))
        self.assertLess(time.monotonic() - t0, 2)

    def test_one_slow_page_does_not_take_the_node_from_everyone(self):
        # 2026-12-22: a page that ran out of time was asked again at once, and one visitor opening it every second
        # turned live pages and Auth looks off for everyone
        s, asked = self.server, []

        def render(realm, sub="", node=None, timeout=20, wait=None):
            asked.append(f"{realm}:{sub}")
            chain._mine.held = 4.0 if "slow" in realm else 0.05
            if "slow" in realm:
                raise TimeoutError
            return "# Live page"
        store.put_realm("gno.land/r/a/slow", [("gno.land/r/a/slow", "Slow", "slow", "# Stored page")], 1, 1)
        fresh = dict(visitors=s.Bucket(), live=s.Bucket(), node_time=s.Bucket(), kept=s.Kept(), LIVE_PER_SEC=100)
        with stub(s, NODES={"main": "http://node", "test": ""}, **fresh), stub(chain, render=render):
            who, s.Handler.visitor = s.Handler.visitor, lambda h: h.headers.get("X-Who", "one")
            try:
                for _ in range(3):  # asked once, then the stored copy stands in
                    self.assertEqual(self.page("gno.land/r/a/slow")[1]["md"], "# Stored page")
                self.assertEqual(asked, ["gno.land/r/a/slow:"])
                self.assertEqual(self.refused("gno.land/r/a/slow:other"), 503)  # another name for it: the visitor's share is spent
                self.assertEqual(self.refused("gno.land/r/a/quick"), 503)
                self.assertEqual(len(asked), 1)
                for _ in range(3):  # everybody else is served live, a repeat within seconds from the answer kept
                    self.assertEqual(self.page("gno.land/r/a/quick", "two")[1]["live"], True)
                self.assertEqual(asked[1:], ["gno.land/r/a/quick:"])
            finally:
                s.Handler.visitor = who

    def test_slow_pages_opened_at_once_count_one_after_the_other(self):
        # the second waited behind the first and was let through before the first one's time was counted
        import threading
        s, asked, got = self.server, [], []

        def render(realm, sub="", node=None, timeout=20, wait=None):
            asked.append(sub)
            time.sleep(0.2)
            chain._mine.held = 4.0
            raise TimeoutError
        fresh = dict(visitors=s.Bucket(), live=s.Bucket(), node_time=s.Bucket(), kept=s.Kept())
        with stub(s, NODES={"main": "http://node", "test": ""}, **fresh), stub(chain, render=render):
            ts = [threading.Thread(target=lambda i=i: got.append(self.refused(f"gno.land/r/a/slower:{i}"))) for i in range(3)]
            [t.start() for t in ts]
            [t.join() for t in ts]
        self.assertEqual((got, len(asked)), ([503] * 3, 1))

    def test_a_visitors_share_of_the_node_comes_back(self):
        b = self.server.Bucket()
        self.assertTrue(b.spend("a", 0, 10, 0.5))
        self.assertFalse(b.spend("a", 0.55, 10, 0.5))
        self.assertTrue(b.spend("b", 0, 10, 0.5))
        time.sleep(0.05)
        self.assertTrue(b.spend("a", 0, 10, 0.5))

    def test_a_page_is_missing_only_when_the_node_says_so(self):
        # 2026-12-22: with the live reads of the second spent, or the node slow, a real sub-page that is not in the
        # index read "No page at this address"
        s, u = self.server, "gno.land/r/a/blog:p/only-on-chain"
        for error, spent, code in ((chain.QueryError("no such page"), False, 404), (TimeoutError(), False, 503),
                                   (chain.NodeBusy(), False, 503), (ConnectionRefusedError(), False, 503), (None, True, 503)):
            fresh = dict(visitors=s.Bucket(), live=s.Bucket(), node_time=s.Bucket(), kept=s.Kept())
            if spent:
                fresh["LIVE_PER_SEC"] = 0
            with stub(s, NODES={"main": "http://node", "test": ""}, **fresh), stub(chain, render=fail(error)):
                self.assertEqual(self.refused(u), code, repr(error))
        with stub(s, NODES={"main": "", "test": ""}, visitors=s.Bucket()):  # no node here: the index is all there is
            self.assertEqual(self.refused(u), 404)

    def test_a_long_answer_is_refused(self):
        # 2026-12-07: nothing cuts a session list, tens of MB that the web server held whole to show one look
        with stub(chain, GAP=0, ANSWER_MAX=20), self.assertRaises(ValueError):
            chain.render("gno.land/r/a/b", "", self.fast, timeout=2, wait=1)
        with stub(chain, GAP=0):
            self.assertEqual(chain.render("gno.land/r/a/b", "", self.fast, timeout=2, wait=1), "# Live page")

    def test_each_node_has_its_own_turn(self):
        import threading
        with stub(chain, GAP=0):
            held = threading.Thread(target=lambda: chain.render("gno.land/r/a/b", "", self.slow, timeout=5))
            held.start()
            time.sleep(0.2)  # the slow node is busy answering
            t0 = time.monotonic()
            self.assertEqual(chain.render("gno.land/r/a/b", "", self.fast, timeout=2, wait=1), "# Live page")
            self.assertLess(time.monotonic() - t0, 1)
            with self.assertRaises(TimeoutError):  # its own queue: a visitor stops waiting after wait seconds
                chain.render("gno.land/r/a/b", "", self.slow, timeout=5, wait=0.2)
            held.join()


class Accounts(unittest.TestCase):
    def test_address_shape(self):
        self.assertTrue(store.ADDR.match("g1qqqqr2u6rfydqjkm56a7s54397vfp4kmvnuwev"))
        for bad in ["g1qqqq", "g1QQQQr2u6rfydqjkm56a7s54397vfp4kmvnuwev", "g1bbbbr2u6rfydqjkm56a7s54397vfp4kmvnuwev", "x1qqqqr2u6rfydqjkm56a7s54397vfp4kmvnuwev"]:
            self.assertIsNone(store.ADDR.match(bad), bad)  # b is not a bech32 character

    def test_genesis_account_page(self):
        a = "g1qqqqr2u6rfydqjkm56a7s54397vfp4kmvnuwev"
        md = store.account_md(a, {"address": a, "coins": "26426135ugnot", "sequence": "0",
                                  "vesting": {"original_vesting": "25369090ugnot", "start_time": "1789225200", "end_time": "1852383600"}})
        self.assertIn("- Balance 26.426135 GNOT", md)
        self.assertIn("- Vesting 25.36909 GNOT, from 2026-09-12 to 2028-09-12", md)
        self.assertIn("- No transactions yet", md)

    def test_a_searched_address_comes_first(self):
        # 2026-12-22: the account ranked like any text, below the realms that mention it, and past the results asked for
        # the server put a card in its place that said "No transactions yet"
        import json
        import urllib.request
        a, new = "g1" + "z" * 37 + "q", "g1" + "z" * 37 + "y"
        store.put_realm("user:" + a, [("user:" + a, "someone", f"{a} 29 messages", "# someone")], 1, 1, kind="user")
        for i in range(6):
            r = f"gno.land/r/addr{i}/home"
            store.put_realm(r, [(r, a, f"{a} {a} {new}", f"# {a}")], 1, 1)
        self.assertEqual(store.search(a, 5)["results"][0]["url"], "user:" + a)
        self.assertEqual([x["url"] for x in store.search(a, 5, kind="user")["results"]], ["user:" + a])
        with web() as base:
            get = lambda q: json.load(urllib.request.urlopen(f"{base}/api/search?q={q}", timeout=10))["results"]
            self.assertEqual([x["url"] for x in get(a + "&n=1")], ["user:" + a])
            self.assertNotIn("user", {x["kind"] for x in get(new + "&kind=realm")})  # another kind asked for
            found = get(new + "&n=3")
            self.assertEqual((len(found), found[0]["url"], found[0]["txs"]), (3, "user:" + new, None))
            self.assertNotIn("No transactions", found[0]["snippet"])  # the index lacks it: what it did is not known

    def test_no_account(self):
        self.assertIn("No account at this address", store.account_md("g1" + "q" * 38, None))


class Tokens(unittest.TestCase):
    def test_amounts_exact_with_decimals(self):
        self.assertEqual(store.amount(137286378825477, 6), "137,286,378.825477")
        self.assertEqual(store.amount(6844096763335, 0), "6,844,096,763,335")
        self.assertEqual(store.amount(2**70, 18), "1,180.591620717411303424")

    def test_token_page_and_search(self):
        r = "gno.land/r/gnoswap/gns"
        t = {"token": r + ".GNS.0000000", "realm": r, "name": "Gnoswap", "symbol": "GNS", "decimals": 6, "created": 5,
             "holders": 623, "supply": 2_000_000, "moves": 3, "moved": 1_500_000, "top": [("g1" + "a" * 38, 1_000_000)]}
        md = store.token_md(t, True)
        self.assertIn("- Supply 2 GNS", md)
        self.assertIn("1.5 GNS moved in the last 30 days", md)
        self.assertIn("[g1aaaaaaaa…aaaa](/u/g1" + "a" * 38 + ") 1 GNS (50.0%)", md)
        self.assertNotIn("moved", store.token_md(t, False))  # outside token coverage moves are unknown, not zero
        store.put_realm(r, [("token:" + t["token"], "Gnoswap (GNS)", "Gnoswap GNS token grc20", md)], 1, 1, kind="token")
        store.put_realm(r, [(r, "Gnoswap", "GNS GNS GNS emission of GNS", "")], 1, 1)  # a page full of the symbol
        store.set_signals(users={r: 131, "gno.land/r/x/pct": 1}, uweight={r: 98.7, "gno.land/r/x/pct": 0.3})
        self.assertEqual(store.search("GNS")["results"][0]["url"], "token:" + t["token"])
        self.assertEqual(store.search("gnoswap")["results"][0]["url"], "token:" + t["token"])  # the exact name too
        # % and _ typed in the box are text, not wildcards that make any token an exact match
        for q in ("%", "%%", "g_s", "_ns", "gnosw%"):
            self.assertEqual(store.find_token(q), [], q)
        store.put_realm("gno.land/r/x/pct", [("token:gno.land/r/x/pct.P_C.0000000", "100% (P_C)", "token grc20", "")], 1, 1, kind="token")
        store.set_signals(users={r: 131, "gno.land/r/x/pct": 1}, uweight={r: 98.7, "gno.land/r/x/pct": 0.3})
        self.assertEqual([x["url"] for x in store.find_token("p_c")], ["token:gno.land/r/x/pct.P_C.0000000"])
        self.assertEqual([x["url"] for x in store.find_token("100%")], ["token:gno.land/r/x/pct.P_C.0000000"])

    def test_a_copied_name_does_not_pass_the_token_in_use(self):
        # 2026-12-22: anybody makes a token of any name in one call to a public factory; six copies hid the real one, and
        # the token registry's page for each (38 packages import the registry) came first for whatever name it was given
        real, other, factory, reg = "gno.land/r/fake/real", "gno.land/r/fake/other", "gno.land/r/fake/factory", "gno.land/r/fake/reg"
        token = lambda realm, i, name, sym, holders: (f"token:{realm}.{sym}.{i}", f"{name} ({sym})", f"{name} {sym} token grc20", f"- {holders:,} holders\n")
        store.put_realm(real, [token(real, 0, "Zedcoin", "ZED", 40)], 1, 1, kind="token")
        store.put_realm(real, [(real, "Zedcoin home", "about zedcoin", "x")], 1, 1)
        store.put_realm(other, [token(other, 0, "Zedcoin", "ZED", 5000)], 1, 1, kind="token")  # its own realm, barely used
        store.put_realm(factory, [token(factory, i, "Zedcoin", s, 9999) for i, s in enumerate(("ZED", "zed", "Zed", "ZEd", "zED", "zEd"))]
                        + [token(factory, 9, "Walletx", "WALX", 9999)], 1, 1, kind="token")
        store.put_realm(reg, [(reg, "Token registry", "every token", "x"), (reg + ":walx", "Walletx", "walletx walletx", "# Walletx")], 1, 1)
        store.put_realm("gno.land/r/fake/wallet", [("gno.land/r/fake/wallet", "A walletx", "a walletx for you", "x")], 1, 1)
        use = {real: 50.0, other: 0.4, factory: 7.0, "gno.land/r/fake/wallet": 3.0}
        store.set_signals(uweight=use, users={k: int(v) + 1 for k, v in use.items()}, imports={reg: 38}, inbound={reg: 2})
        for q in ("zed", "ZED", "zedcoin"):
            rs = store.search(q)["results"]
            self.assertEqual(rs[0]["url"], f"token:{real}.ZED.0", q)
            self.assertEqual([r["users"] for r in rs if r["realm"] == factory][:1], [0], q)  # the factory's users are not the copy's
        rs = store.search("walletx")["results"]
        self.assertEqual(rs[0]["url"], "gno.land/r/fake/wallet")
        self.assertEqual([(r["imports"], r["links"]) for r in rs if r["url"] == reg + ":walx"], [(0, 0)])
        self.assertEqual([(r["imports"], r["links"]) for r in store.search("token registry")["results"] if r["url"] == reg], [(38, 2)])
        self.assertEqual(store.find_token("walletx"), [])  # nobody uses one of that name in a realm of its own


class Paging(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        for i in range(60):  # 60 owners, so the per-realm and per-namespace caps do not thin the list
            r = f"gno.land/r/owner{i:02d}/pager"
            store.put_realm(r, [(r, f"pager {i}", "pagerword " * (1 + i % 7), "")], 1, 1)

    def test_pages_join_without_gaps_or_repeats(self):
        whole = [x["url"] for x in store.search("pagerword", 60)["results"]]
        paged = []
        for off in (0, 20, 40):
            r = store.search("pagerword", 20, offset=off)
            paged += [x["url"] for x in r["results"]]
        self.assertEqual(paged, whole)
        self.assertEqual(len(set(paged)), 60)

    def test_more_flag(self):
        self.assertTrue(store.search("pagerword", 20)["more"])
        self.assertFalse(store.search("pagerword", 20, offset=40)["more"])  # exactly 60 matches

    def test_depth_is_capped(self):
        r = store.search("pagerword", 50, offset=store.MAX_RESULTS + 50)
        self.assertLessEqual(len(r["results"]), 1)
        self.assertFalse(r["more"])

    def test_every_page_has_snippets_and_no_row_ids(self):
        for off in (0, 20, 40):
            for r in store.search("pagerword", 20, offset=off)["results"]:
                self.assertIn("\x02pagerword\x03", r["snippet"])
                self.assertNotIn("_row", r)
        self.assertIn("\x02", store.search("pagerword", 5, kind="realm")["results"][0]["snippet"])


class ExactPath(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        b = "gno.land/r/gnoland/blog"
        store.put_realm(b, [(b, "Gnoland's Blog", "posts", ""), (b + ":p/hello", "Hello", "post", ""),
                            (b + ":p/second", "Second", "post", "")], 1, 1)
        store.put_realm(b, [(b + "$source", "blog source", "code", "")], 1, 1, kind="code")
        store.put_realm(b + "/archive", [(b + "/archive", "Archive", "old posts", "")], 1, 1)
        store.put_realm("gno.land/p/gnoland/blog/v0", [("gno.land/p/gnoland/blog/v0", "blog", "gnoland blog gnoland blog", "")], 1, 1, kind="pkg")
        u = "user:g1" + "m" * 38  # an account whose text is nothing but the query's words
        store.put_realm(u, [(u, "manfred", "gno land r gnoland blog gnoland blog " * 20, "")], 1, 1, kind="user")
        store.set_signals(uweight={u: 500.0})

    def test_exact_path_is_first_in_every_spelling(self):
        for q in ["gno.land/r/gnoland/blog", "r/gnoland/blog", "/r/gnoland/blog", "gno.land/r/gnoland/blog/",
                  "https://gno.land/r/gnoland/blog", "  r/gnoland/blog/  "]:
            self.assertEqual(store.search(q)["results"][0]["url"], "gno.land/r/gnoland/blog", q)

    def test_own_pages_then_sub_paths_follow(self):
        urls = [r["url"] for r in store.search("r/gnoland/blog")["results"]]
        self.assertEqual(urls[:5], ["gno.land/r/gnoland/blog", "gno.land/r/gnoland/blog:p/hello",
                                    "gno.land/r/gnoland/blog:p/second", "gno.land/r/gnoland/blog$source",
                                    "gno.land/r/gnoland/blog/archive"])
        self.assertEqual(len(urls), len(set(urls)))  # no page twice

    def test_sub_page_and_package_paths(self):
        self.assertEqual(store.search("gno.land/r/gnoland/blog:p/second")["results"][0]["url"], "gno.land/r/gnoland/blog:p/second")
        self.assertEqual(store.search("p/gnoland/blog/v0")["results"][0]["url"], "gno.land/p/gnoland/blog/v0")

    def test_unknown_or_not_a_path_falls_back_to_text(self):
        self.assertEqual(store.find_path("r/nobody/here"), [])
        self.assertEqual(store.find_path("gnoland blog"), [])
        self.assertEqual(store.find_path("r/a%/b"), [])


class PathName(unittest.TestCase):
    def test_tails(self):
        self.assertEqual(store.path_tails("gno.land/r/gov/dao"), {"dao", "govdao"})
        self.assertEqual(store.squash("Gov_DAO-x 2"), "govdaox2")

    def test_path_that_spells_the_query_beats_a_busier_mention(self):
        g, w = "gno.land/r/pnq/zork", "gno.land/r/busy/drop"
        store.put_realm(g, [(g, "PnqZork", "the pnqzork realm", "")], 1, 1)
        store.put_realm(w, [(w, "Drop", "claim here, vote in pnqzork pnqzork", "")], 1, 1)
        store.set_signals(uweight={w: 60.0, g: 1.5})
        self.assertEqual(store.search("pnqzork")["results"][0]["url"], g)


class Votes(unittest.TestCase):
    def test_imports_count_owners_not_packages(self):
        for i in range(20):
            store.put_imports(f"gno.land/p/farm/x{i}", ["gno.land/p/farm/target", "gno.land/p/lib/util"])
        store.put_imports("gno.land/p/other/app", ["gno.land/p/lib/util"])
        n = store.import_counts()
        self.assertNotIn("gno.land/p/farm/target", n)       # own namespace: no vote
        self.assertEqual(n["gno.land/p/lib/util"], 2)        # farm (once) + other

    def test_links_count_owners_not_realms(self):
        realms = [f"gno.land/r/farm/a{i}" for i in range(20)] + ["gno.land/r/other/y"]
        for r in realms:
            store.put_realm(r, [(r, "t", "b", "[t](/r/target/x) [a](/r/farm/a0) [t again](/r/target/x)")], 1, 1)
        got = crawl.inbound(realms)
        self.assertEqual(got["gno.land/r/target/x"], 2)      # farm + other, not 21
        self.assertEqual(got.get("gno.land/r/farm/a0", 0), 1)  # only other links from outside the farm

    def test_jump_is_logged_after_a_baseline(self):
        import io, contextlib
        store.set_signals(uweight={"gno.land/r/real/dex": 2.0})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            crawl.jumps({"gno.land/r/real/dex": 40.0, "gno.land/r/spam/dex": 3.0})
        self.assertIn("rank jump: gno.land/r/real/dex user weight 2.0 -> 40.0", out.getvalue())
        self.assertNotIn("spam", out.getvalue())  # below the floor


class Coins(unittest.TestCase):
    def test_gnot_is_exact_past_2_53(self):
        self.assertEqual(store.gnot(2**60), "1,152,921,504,606.846976")
        self.assertEqual(store.gnot(3_540_000), "3.54")
        self.assertEqual(store.coins_text("3540000ugnot,7/gno.land/r/x:y"), "3.54 GNOT, 7 /gno.land/r/x:y")
        self.assertEqual(store.coins_text(""), "nothing")

    def test_tx_amount_only_inside_coverage(self):
        store.put_txs([("cd" * 32, 50, "2026-11-15 00:00:00", True, "g1" + "a" * 38, "send", "", "", ""),
                       ("ef" * 32, 5, "2026-11-15 00:00:00", True, "g1" + "a" * 38, "send", "", "", "")])
        store.put_coins([("cd" * 32, "2000000ugnot")])
        store.meta("coins_lo", 10); store.meta("coins_hi", 100)
        store.db().execute("delete from meta where k='msgs_height'")
        self.assertNotIn("- Sent 2", store.page("tx:" + "CD" * 32)["md"])  # not read yet whether it has more messages
        store.meta("msgs_height", 100)
        self.assertIn("Sent 2 GNOT", store.page("tx:" + "CD" * 32)["md"])
        self.assertNotIn("Sent nothing", store.page("tx:" + "EF" * 32)["md"])  # below coverage: unknown, not "nothing"
        store.meta("coins_lo", 0)  # coverage from genesis (2026-11-15: 0 once read as "no coverage")
        self.assertIn("Sent nothing", store.page("tx:" + "EF" * 32)["md"])

    def test_every_message_counts(self):
        # a swap from GNOT: Approve, Deposit of 8 GNOT, Swap. The page said "Sent nothing", from the first alone
        a, ht = "g1" + "a" * 38, 60
        three = [("call", "gno.land/r/gnoland/wugnot", "Approve", ""), ("call", "gno.land/r/gnoland/wugnot", "Deposit", "8000000ugnot"),
                 ("call", "gno.land/r/gnoswap/router", "Swap", "500000ugnot,7/gno.land/r/x:y")]
        none = [("call", "gno.land/r/x/y", "Vote", "")] * 40
        for h, ms, ok in (("a1", three, True), ("a2", three, False), ("a3", none, True), ("a4", none[:1], True)):
            store.put_txs([(h * 32, ht, "2026-12-22 00:00:00", ok, a, *ms[0])])
        store.meta("coins_lo", 0); store.meta("coins_hi", 100); store.meta("msgs_height", 59)
        for h in ("A1", "A2", "A3", "A4"):  # an index from before: nothing is claimed until the messages were read
            self.assertNotIn("Sent", store.page("tx:" + h * 32)["md"])
        store.put_messages([(h * 32, *m) for h, ms in (("a1", three), ("a2", three), ("a3", none)) for m in ms])
        store.meta("msgs_height", 100)
        md = store.page("tx:" + "A1" * 32)["md"]
        self.assertIn("- 3 messages, listed below\n- Sent 8.5 GNOT, 7 /gno.land/r/x:y in all\n", md)
        self.assertTrue(store.find_tx("a1" * 32)[0]["snippet"].endswith("Approve, and 2 more messages"))  # its card says so too
        self.assertIn("1. Called /r/gnoland/wugnot.Approve\n2. Called /r/gnoland/wugnot.Deposit, sent 8 GNOT\n3. Called /r/gnoswap/router.Swap, sent 0.5 GNOT", md)
        self.assertEqual((md.count("[Open /r/gnoland/wugnot]"), md.count("[Open /r/gnoswap/router]")), (1, 1))
        self.assertIn("(failed, so nothing moved)", store.page("tx:" + "A2" * 32)["md"])
        store.put_txs([("a5" * 32, ht, "2026-12-22 00:00:00", True, a, "send", "", "", "1000000ugnot")])
        store.put_messages([("a5" * 32, "send", "", "", "1000000ugnot"), ("a5" * 32, "send", "", "", "2000000ugnot")])
        self.assertIn("- Sent 3 GNOT in all\n\n1. Sent 1 GNOT\n2. Sent 2 GNOT\n", store.page("tx:" + "A5" * 32)["md"])
        md = store.page("tx:" + "A3" * 32)["md"]
        self.assertIn("- 40 messages, listed below\n- Sent nothing\n", md)  # true of all of them
        self.assertIn("30. Called", md); self.assertNotIn("31. Called", md); self.assertIn("and 10 more", md)
        self.assertIn("- Called /r/x/y.Vote\n- Sent nothing\n", store.page("tx:" + "A4" * 32)["md"])  # one message, as before
        store.meta("coins_lo", 70)  # outside the coins coverage: the messages, and nothing about coins
        md = store.page("tx:" + "A1" * 32)["md"]
        self.assertIn("3 messages", md); self.assertNotIn("ent ", md)

    def test_messages_catch_up_in_small_steps(self):
        reads = []
        span = crawl.indexer.TX_SPAN
        with stub(crawl.indexer, messages=lambda lo, hi: reads.append((lo, hi)) or []):
            store.db().execute("delete from meta where k='msgs_height'")
            store.meta("tx_height", 3 * span + 5); store.meta("coins_lo", 0)
            crawl.messages(2)  # one follow step
            self.assertEqual((reads, store.meta("msgs_height")), ([(0, span), (span, 2 * span)], str(2 * span)))
            crawl.messages(2)
            self.assertEqual((reads[2:], store.meta("msgs_height")), ([(2 * span, 3 * span), (3 * span, 3 * span + 5)], str(3 * span + 5)))
            crawl.messages(2); crawl.messages()
            self.assertEqual(len(reads), 4)  # nothing new, nothing read
            store.meta("msgs_height", 0); store.meta("coins_lo", 500)  # coins not recorded from there on yet: wait
            crawl.messages()
            self.assertEqual((len(reads), store.meta("msgs_height")), (4, "0"))

    def test_coins_follow_coverage_at_both_ends(self):
        calls = []
        old = (crawl.indexer.coverage, crawl.indexer.coins)
        crawl.indexer.coins = lambda lo, hi: calls.append((lo, hi)) or []
        try:
            store.meta("tx_height", 1000)
            for k in ("coins_done_lo", "coins_done_hi"):
                store.db().execute("delete from meta where k=?", (k,))
            crawl.indexer.coverage = lambda: (801, 1000); crawl.coins()
            calls.clear()
            crawl.indexer.coverage = lambda: (301, 1000); crawl.coins()  # the refill reached further back
            self.assertEqual(calls, [(300, 800)])
        finally:
            crawl.indexer.coverage, crawl.indexer.coins = old


class Source(unittest.TestCase):
    def test_tests_are_skipped(self):
        self.assertEqual([n for n in ["a.gno", "a_test.gno", "z_1_filetest.gno", "README.md", "gnomod.toml"] if crawl.is_source(n)],
                         ["a.gno", "README.md", "gnomod.toml"])

    def test_imports(self):
        self.assertEqual(crawl.IMPORT.findall('import (\n "gno.land/p/nt/avl/v0"\n "strings"\n)'), ["gno.land/p/nt/avl/v0"])

    def test_a_failed_read_is_read_again_later(self):
        e, done = "gno.land/r/parked/x", lambda e: store.db().execute(
            "select 1 from realms where realm=? and code_done=1", (e,)).fetchone()
        with stub(chain, files=fail(chain.QueryError("invalid package"))):
            crawl.code([e])  # a deploy parked until it is approved
        self.assertIsNone(done(e))
        with stub(chain, files=lambda p: ["a.gno", "b.gno"], file=lambda p, n: fail(TimeoutError())() if n == "b.gno" else "package x"):
            crawl.code([e])  # one file failing fails the read: never marked read with files missing
        self.assertIsNone(done(e))
        with stub(chain, files=lambda p: ["a.gno"], file=lambda p, n: "package x // parked"):
            crawl.code([e])
        self.assertTrue(done(e))
        self.assertIn("parked", store.page(e + "$source")["md"])

    def test_marked_read_without_source_is_read_again(self):
        store.put_imports("gno.land/r/old/bug", [])  # how a failed read was marked until 2026-11-25
        store.reread_missing_source()
        self.assertEqual(store.db().execute("select code_done from realms where realm='gno.land/r/old/bug'").fetchone(), (0,))


class Paths(unittest.TestCase):
    def test_the_node_is_asked_for_all_and_a_full_list_is_refused(self):
        asked = []
        listing = lambda n: lambda path, data, **k: asked.append(path) or "\n".join(f"gno.land/r/a/x{i}" for i in range(n))
        with stub(chain, abci=listing(1000)):
            self.assertEqual(len(chain.paths("gno.land/r/")), 1000)
        self.assertEqual(asked, [f"vm/qpaths?limit={chain.PATHS_MAX}"])  # the node lists 1,000 unless asked
        with stub(chain, abci=listing(chain.PATHS_MAX)), self.assertRaises(chain.QueryError):
            chain.paths("gno.land/r/")

    def test_a_short_list_drops_nothing(self):
        have = [f"gno.land/r/a/x{i:03d}" for i in range(200)]
        self.assertEqual(crawl.stale(have, set(have[:197])), have[197:])  # a few touched paths that never deployed
        with self.assertRaises(SystemExit):
            crawl.stale(have, set(have[:150]))

    def test_deploys_waiting_for_approval_go_without_stopping_the_crawl(self):
        # 2026-12-12: 102 of 915 mainnet paths were hackathon deploys parked for a package approver, and full refused
        have = [f"gno.land/r/a/x{i:03d}" for i in range(200)]
        parked = set(have[150:])
        self.assertEqual(crawl.stale(have, set(have[:150]), parked), have[150:])
        with self.assertRaises(SystemExit):  # a list cut short still stops it, waiting deploys or not
            crawl.stale(have, set(have[:100]), parked)

    def test_the_node_is_asked_for_its_parked_deploys(self):
        asked = []
        with stub(chain, abci=lambda path, data, **k: asked.append((path, data)) or "gno.land/r/a/x\ngno.land/p/a/y\n"):
            self.assertEqual(chain.inert_paths("gno.land/"), ["gno.land/r/a/x", "gno.land/p/a/y"])
        self.assertEqual(asked, [(f"vm/qinertpaths?limit={chain.PATHS_MAX}", "gno.land/")])
        with stub(chain, abci=lambda path, data, **k: "\n".join(f"gno.land/r/a/x{i}" for i in range(chain.PATHS_MAX))), \
                self.assertRaises(chain.QueryError):
            chain.inert_paths("gno.land/")
        # a node that cannot list them leaves them counted as missing: past the limit, refused rather than dropped
        out = io.StringIO()
        with stub(chain, inert_paths=fail(chain.QueryError("unknown query path"))), contextlib.redirect_stdout(out):
            self.assertEqual(crawl.waiting(), set())
        self.assertIn("parked list error", out.getvalue())


class Crawl(unittest.TestCase):
    def test_a_failed_request_keeps_the_pages(self):
        r = "gno.land/r/keep/x"
        store.put_realm(r, [(r, "Keep", "kept words", "# Keep"), (r + ":sub", "Sub", "sub words", "# Sub")], 1, 1)
        with stub(chain, render=lambda realm, sub="", node=None: "# Keep\n[s](/r/keep/x:sub)" if sub == "" else fail(TimeoutError())()):
            crawl.crawl([r], 2)  # the sub-page timed out
        self.assertEqual(store.page(r + ":sub")["title"], "Sub")

    def test_the_node_running_out_of_time_is_no_answer(self):
        # 2026-12-07: the node answers a query that ran past its own time limit with an error, which read as its answer
        def node(typ):
            return lambda url, timeout, wait=None: {"result": {"response": {"ResponseBase": {
                "Error": {"@type": typ}, "Log": "--= Error =--", "Data": None}}}}
        r = "gno.land/r/keep/slow"
        store.put_realm(r, [(r, "Slow", "slow words", "# Slow"), (r + ":sub", "Sub", "sub words", "# Sub")], 1, 1)
        with stub(chain, _get=node("/std.QueryTimeoutError")), self.assertRaises(TimeoutError):
            chain.render(r)
        with stub(chain, _get=node("/std.QueryTimeoutError")):
            crawl.crawl([r], 2)  # its Render ran out of time: not a realm without a page
        self.assertEqual((store.page(r)["title"], store.page(r + ":sub")["title"]), ("Slow", "Sub"))
        # a token's package is asked for its functions again next step, not taken as having none for good
        tok = "gno.land/r/t/slowtok"
        rows = [(OWNER, tok, "Approve", 2, POOL, "5", "", 30, "ab")]
        with stub(indexer, approvals=lambda lo, hi: rows, token_meta=lambda: []), stub(store, meta=lambda k, v=None, net="main": None):
            with stub(chain, _get=node("/std.QueryTimeoutError")), self.assertRaises(TimeoutError):
                crawl.approvals(40)
            self.assertIsNone(store.approve_shape(tok, "Approve"))
            with stub(chain, _get=node("/vm.InvalidPkgPathError")):  # the node's own answer: no such package
                crawl.approvals(40)
            self.assertEqual(store.approve_shape(tok, "Approve"), ("", ""))

    def test_a_dead_node_stops_the_crawl(self):
        with stub(chain, render=fail(ConnectionRefusedError()), height=fail(ConnectionRefusedError())), self.assertRaises(RuntimeError):
            crawl.crawl([f"gno.land/r/dead/x{i}" for i in range(crawl.FAILS_MAX + 2)], 1)

    def test_realms_that_fail_on_their_own_do_not_stop_it(self):
        # the node still answers its status: these realms fail on their own (a Render past the node's time limit), and
        # a few of them in a row must not stop every run, now that a full crawl renders the failed ones together
        rs = [f"gno.land/r/slowown/x{i}" for i in range(crawl.FAILS_MAX * 2 + 1)]
        render = lambda realm, sub="", node=None: "# ok" if realm == rs[-1] else fail(TimeoutError("the node's own time limit"))()
        with stub(chain, render=render, height=lambda: 7000):
            t = crawl.crawl(rs, 1, turn=True)
        self.assertEqual((t.failed, t.rendered), (rs[:-1], rs[-1:]))
        self.assertTrue(all(store.renders()[r].failed for r in rs[:-1]))  # each had its turn and waits behind the others

    def test_a_realm_without_render_still_gets_its_functions(self):
        r = "gno.land/r/norender/x"
        with stub(chain, render=fail(chain.QueryError("no Render")), funcs=lambda realm, node=None: ["Transfer"]):
            crawl.crawl([r], 1)
        self.assertEqual(store.db().execute("select body from pages where url=?", (r,)).fetchone(),
                         ("realm without a page. functions: Transfer",))


class Nightly(unittest.TestCase):
    """The full crawl (2026-12-08): it renders only the realms missing or whose last render failed, follow and recheck
    keep the others fresh, and inbound votes come from the stored pages."""

    def test_put_realm_says_whether_it_rewrote(self):
        r = "gno.land/r/rewrite/x"
        self.assertEqual(store.put_realm(r, [(r, "A", "a", "# A")], 1, 1), 2)
        self.assertEqual(store.put_realm(r, [(r, "A", "a", "# A")], 2, 2), 0)  # the same pages are not written again
        self.assertEqual((store.renders()[r].crawled, store.page(r)["crawled_at"]), (2, 1))  # but it was rendered
        self.assertEqual(store.put_realm(r, [(r, "A", "a", "# A, later")], 3, 3), 2)  # the node said something else
        self.assertEqual(store.page(r)["crawled_at"], 3)
        self.assertEqual(store.put_realm(r, [(r, "A title read anew", "a", "# A, later")], 4, 4), 1)  # only the reading
        self.assertEqual(store.put_realm(r, [(r, "A", "a", "# A, later"), (r + ":p", "P", "p", "# P")], 5, 5), 2)  # a new page
        self.assertTrue(store.put_realm(r, [(r + "$source", "src", "code", "")], 6, 0, kind="code"))
        self.assertEqual(store.renders()[r].crawled, 5)  # source is not a render (tokens() wrote one every night)

    def test_the_budget_is_checked_between_realms(self):
        clock, started = [0.0], []

        def realm(r):  # each realm takes 100 s
            started.append(clock[0])
            clock[0] += 100
            return [(r, "t", "b", "")], set()
        rs = [f"gno.land/r/turnbudget/x{i}" for i in range(10)]
        with stub(crawl, crawl_realm=realm), stub(crawl.time, monotonic=lambda: clock[0]):
            self.assertEqual(crawl.crawl(rs, 1, budget=250, turn=True).rendered, rs[:3])
        self.assertEqual(started, [0, 100, 200])  # the third ends past the budget: a realm is never cut halfway
        self.assertEqual(sorted(r for r in rs if r in store.renders()), rs[:3])  # the rest wait for a later run

    def test_a_failed_render_waits_for_its_next_turn(self):
        # left first in line, realms that keep failing would stand together at the front of every run, and FAILS_MAX
        # of them in a row would stop it
        bad, ok, wait, new = "gno.land/r/turnfail/a", "gno.land/r/turnfail/b", "gno.land/r/turnfail/c", "gno.land/r/turnfail/d"
        for r, ts in ((bad, 10), (ok, 20), (wait, 30)):
            store.put_realm(r, [(r, "Kept", "kept words", "# Kept")], ts, 1)
        render = lambda realm, sub="", node=None: fail(TimeoutError())() if realm in (bad, new) else "# New"
        with stub(chain, render=render):
            self.assertEqual(crawl.crawl([new, bad], 2).failed, [new, bad])  # follow, while the node fails: no turn taken
        self.assertEqual(crawl.plan([bad, wait, new], store.renders(), 10_000)[1], [new, bad, wait])
        with stub(chain, render=render):
            t = crawl.crawl([bad, ok], 2, turn=True)  # a scheduled crawl's turn
        self.assertEqual((t.rendered, t.failed), ([ok], [bad]))
        self.assertEqual((store.page(bad)["title"], store.page(ok)["title"]), ("Kept", "New"))
        self.assertEqual(crawl.plan([bad, ok, wait], store.renders(), int(time.time()) + 10)[1], [wait, bad, ok])
        self.assertEqual(crawl.unrendered([bad, ok, wait, new], store.renders()), [new, bad])  # the next full crawl tries again

    def test_votes_from_the_stored_pages_match_the_crawls_own_count(self):
        site = {  # (realm, sub-page): what the node renders
            ("gno.land/r/vote/a", ""): "# A\n[p](/r/vote/a:p1) [t](/r/other/t) [b](/r/vote/b) [src](/r/other/t$source)"
                                       " [gone](/r/gone/x) [u](/r/oth\u200ber/u)",  # read as /r/other/u once cleaned
            ("gno.land/r/vote/a", "p1"): "x" * store.MD_MAX + "[late](/r/late/z)",  # past MD_MAX: never read, never stored
            ("gno.land/r/vote/b", ""): "[t](/r/other/t)",
            ("gno.land/r/other/t", ""): "[a](/r/vote/a) <a href='/r/vote/b'>b</a>",
            ("gno.land/r/other/u", ""): "# U",
            ("gno.land/r/late/z", ""): "# Z",
            ("gno.land/r/deep/d", ""): "[1](/r/deep/d:s1)",
            ("gno.land/r/deep/d", "s1"): "[2](/r/deep/d:s2)",
            ("gno.land/r/deep/d", "s2"): "[3](/r/deep/d:s3) [b](/r/vote/b)",
            ("gno.land/r/deep/d", "s3"): "[a](/r/vote/a)",  # deeper than MAX_DEPTH: never rendered
        }
        realms = sorted({r for r, _ in site} | {"gno.land/r/third/c"})  # third/c has no Render

        def render(realm, sub="", node=None):
            if (realm, sub) not in site:
                raise chain.QueryError("no such page")
            return site[(realm, sub)]
        outs, crawl_realm = {}, crawl.crawl_realm

        def spy(r):  # the links crawl_realm read from each render, which crawl() counted votes from until 2026-12-08
            pages, out = crawl_realm(r)
            outs[r] = out
            return pages, out
        with stub(chain, render=render, funcs=lambda realm, node=None: []), stub(crawl, crawl_realm=spy):
            self.assertEqual(crawl.crawl(realms, 1).rendered, realms)
        gone = "gno.land/r/notlive/q"  # pages of a path the node no longer lists: crawl() never rendered it
        store.put_realm(gone, [(gone, "Q", "q", "[a](/r/vote/a)")], 1, 1)
        counted = {}  # crawl()'s own count until then: distinct other namespaces, kept for live realms (full)
        for r, out in outs.items():
            for target in out:
                if store.namespace(target) != store.namespace(r):
                    counted.setdefault(target, set()).add(store.namespace(r))
        live = set(realms)
        counted = {t: len(v) for t, v in counted.items() if t in live}
        stored = {t: n for t, n in crawl.inbound(realms).items() if t in live}
        self.assertEqual(stored, counted)
        self.assertEqual(stored, {"gno.land/r/other/t": 1, "gno.land/r/other/u": 1, "gno.land/r/vote/a": 1, "gno.land/r/vote/b": 2})
        outs.clear()
        with stub(chain, render=render, funcs=lambda realm, node=None: []), stub(crawl, crawl_realm=spy):
            crawl.crawl(["gno.land/r/deep/d"], 2)  # a night that reaches one realm
        self.assertEqual(outs, {"gno.land/r/deep/d": {"gno.land/r/vote/b"}})  # all that night's own count would have had
        self.assertEqual({t: n for t, n in crawl.inbound(realms).items() if t in live}, stored)  # the others still vote

    def test_full_renders_only_the_missing_and_the_failed(self):
        # 2026-12-08: rendering every realm every night took as long as the chain was big; follow renders a called
        # realm again within a block or two, and recheck the realms that change on their own
        p, other = lambda n: "gno.land/r/fullonly/" + n, "gno.land/r/fullother/t"
        for n in ("fine", "failed", "called", "calledok"):
            store.put_realm(p(n), [(p(n), "old", "old", f"# old\n[t]({other.removeprefix('gno.land')})")], 100, 1)
        store.put_realm(other, [(other, "T", "t", "# T")], 100, 1)
        store.put_realm(p("src"), [(p("src") + "$source", "src", "code", "")], 100, 0, kind="code")  # its source only
        store.failed(p("failed"), 150)  # a scheduled render failed after the last good one
        store.called([p("called")], 150)  # follow took a call to it and could not render it after
        store.called([p("calledok")], 90)  # and this one it rendered after the call
        realms = [p(n) for n in ("fine", "failed", "called", "calledok", "src", "new")] + [other]
        self.assertEqual(crawl.unrendered(realms, store.renders()), [p("new"), p("src"), p("called"), p("failed")])
        store.meta("follow_height", 7000)
        asked, signals, out = [], [], io.StringIO()

        def realm(r):
            asked.append(r)
            return [(r, "new", "new", "# new")], set()
        with stub(chain, height=lambda: 7000, paths=lambda prefix: realms if prefix == "gno.land/r/" else [],
                  inert_paths=lambda prefix: []), \
                stub(crawl, crawl_realm=realm, stale=lambda have, live, parked: [], code=lambda e: None, jumps=lambda w: None,
                     users=lambda h: ({}, {}), tokens=lambda h: 0, txs=lambda top: None, messages=lambda *n: None, approvals=lambda top: None,
                     coins=lambda: None, SETTLE=0), \
                stub(indexer, usage=lambda lo, hi: ({}, {}, {}, {}), top_height=lambda: 7003, token_meta=lambda: [],
                     touched_since=lambda h: (set(), h)), \
                stub(store, set_signals=lambda **cols: signals.append(cols), put_token_meta=lambda rows: None), \
                contextlib.redirect_stdout(out):
            crawl.full()
        self.assertEqual(asked, [p("new"), p("src"), p("called"), p("failed")])
        self.assertEqual({k: store.meta(k) for k in ("full_realms", "full_todo", "full_rendered")},
                         {"full_realms": "7", "full_todo": "4", "full_rendered": "4"})
        # the failed realm changed with no call to explain it; the called one's change is the call's
        self.assertIn("full crawl: 4 of 4 realms missing or failed rendered, 1 changed on their own, not every realm:"
                      " follow and recheck keep the other 3 fresh,", out.getvalue())
        self.assertEqual([r for r in realms if store.renders()[r].self_at], [p("failed")])
        # fine and calledok were not rendered and their stored pages still vote, called and failed no longer link
        self.assertEqual(signals[0]["inbound"], {other: 1})


class Recheck(unittest.TestCase):
    """The hourly recheck (2026-12-08): the realms that change on their own, learnt from what calls cannot explain,
    and a slice of the others so that every realm is looked at about once a week."""

    def test_a_change_is_the_realms_own_only_when_no_call_explains_it(self):
        p = lambda n: "gno.land/r/selfwhy/" + n
        names = ("clock", "called", "lagging", "same", "reread", "newish")
        for n in names[:-1]:
            store.put_realm(p(n), [(p(n), "old", "old", "# old")], 100, 1)
        store.put_realm(p("reread"), [(p("reread"), "Old Title", "old", "# old")], 100, 1)  # read by an older crawler
        store.called([p("called")], 200)  # follow took a call to it, and its render after the call failed
        render = lambda realm, sub="", node=None: "# old" if realm in (p("same"), p("reread")) else "# new"
        # lagging was called above follow's height: follow has not taken that call yet, so it explains the change
        above = lambda h: ({p("lagging")}, 5003) if h == 5000 else (set(), h)
        with stub(chain, render=render), stub(crawl, SETTLE=0), stub(indexer, top_height=lambda: 5003, touched_since=above):
            t = crawl.crawl([p(n) for n in names], 9, turn=True)
            # same did not change, and reread only in how its title is read: the node's markdown is the same
            self.assertEqual(sorted(t.changed), [p(n) for n in ("called", "clock", "lagging", "newish")])
            self.assertEqual(store.page(p("reread"))["title"], "old")
            self.assertEqual(crawl.learn(t.changed, 5000), [p("clock")])  # newish had no render to change from
        s = store.renders()
        self.assertEqual([n for n in names if s[p(n)].self_at], ["clock"])
        self.assertEqual(store.db().execute("select self_n from realms where realm=?", (p("clock"),)).fetchone(), (1,))
        with stub(chain, render=lambda realm, sub="", node=None: "# newer"):
            t = crawl.crawl([p(n) for n in names], 10)
        self.assertEqual((len(t.rendered), t.changed), (len(names), {}))  # follow's renders never teach it

    def test_only_numbers_changing_is_not_a_change_of_words(self):
        g = store.gist
        for a, b in (("Height 2,115,262, updated 3 hours ago", "Height 2,115,301, updated 1 hour ago"),
                     ("12 votes, 1 reply", "13 votes, 2 replies"),
                     ("Ends 2026-12-08 21:00:00 UTC (in 4h 12m), 99.5% sold", "Ends 2026-12-09 21:00:00 UTC (in 23h 59m), 100% sold"),
                     ("last block 5f3a9c0d2e1b4a7f8c6d", "last block a1b2c3d4e5f60718293a")):
            self.assertEqual(g(a), g(b), a)
        for a, b in (("Day 8: a sled", "Day 9: a sled and a star"), ("winner g1abc", "winner g1xyz"), ("12 votes", "12 vetoes")):
            self.assertNotEqual(g(a), g(b), a)
        r = "gno.land/r/numbers/clock"
        store.put_realm(r, [(r, "Clock", "c", "# Clock\nheight 100, 3 hours ago")], 1, 1)
        self.assertEqual(store.put_realm(r, [(r, "Clock", "c", "# Clock\nheight 160, 1 hour ago")], 2, 2), 1)  # nothing to learn
        self.assertIn("height 160", store.page(r)["md"])  # but the fresh numbers are kept
        self.assertEqual(store.put_realm(r, [(r, "Clock", "c", "# Clock\nheight 170, 1 hour ago\nA new post")], 3, 3), 2)

    def test_a_seed_is_confirmed_or_cleared_by_its_first_recheck(self):
        p, now = (lambda n: "gno.land/r/seedcheck/" + n), int(time.time())
        pages = {p("flat"): "# page at height 100", p("digits"): "# page at height 160",
                 p("moving"): "# page at height 100\nand a new post", p("known"): "# page at height 100"}
        for r in pages:
            store.put_realm(r, [(r, "t", "b", "# page at height 100")], 100, 1)
        c = store.db()
        with c:
            c.executemany("update realms set self_at=?, self_n=0 where realm=?", [(now, p(n)) for n in ("flat", "digits", "moving")])
            c.execute("update realms set self_at=?, self_n=1 where realm=?", (now, p("known")))  # changed on its own once
        store.meta("follow_height", 4999)
        with stub(chain, render=lambda realm, sub="", node=None: pages[realm], height=lambda: 9, paths=lambda prefix: sorted(pages)), \
                stub(crawl, SETTLE=0), stub(indexer, top_height=lambda: 5000, touched_since=lambda h: (set(), h)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            crawl.recheck()
        s = store.renders()
        self.assertEqual({n: bool(s[p(n)].self_at) for n in ("flat", "digits", "moving", "known")},
                         {"flat": False, "digits": False, "moving": True, "known": True})
        self.assertIn("2 seeds cleared", out.getvalue())
        self.assertEqual(store.meta("recheck_cleared"), "2")

    def test_nothing_is_marked_when_the_indexer_cannot_say(self):
        r = "gno.land/r/selfwhy/blind"
        store.put_realm(r, [(r, "old", "old", "# old")], 100, 1)
        changed = {r: (store.before(r), time.monotonic())}
        for reads in (dict(top_height=lambda: 5001 + indexer.FOLLOW_SPAN, touched_since=lambda h: (set(), h)),  # follow far behind
                      dict(top_height=fail(indexer.IndexerError("canceling statement due to statement timeout")))):
            with stub(indexer, **reads), stub(crawl, SETTLE=0):
                self.assertIsNone(crawl.learn(changed, 5000))
        self.assertIsNone(store.renders()[r].self_at)

    def test_the_indexer_is_asked_once_a_change_has_settled(self):
        r, slept = "gno.land/r/selfwhy/settle", []
        store.put_realm(r, [(r, "old", "old", "# old")], 100, 1)
        changed = {r: (store.before(r), 50.0)}
        clock = types.SimpleNamespace(monotonic=lambda: 53.0, sleep=slept.append, time=time.time)  # crawl's own time only
        with stub(crawl, time=clock), stub(indexer, top_height=lambda: 5000, touched_since=lambda h: (set(), h)):
            self.assertEqual(crawl.learn(changed, 5000), [r])
        self.assertEqual(slept, [crawl.SETTLE - 3.0])  # it reads a block a little after the node has run it

    def test_follow_notes_the_call_before_it_renders_and_keeps_its_own_height(self):
        r = "gno.land/r/selfwhy/followed"
        store.put_realm(r, [(r, "old", "old", "# old")], 100, 1)
        store.meta("height", 9999)  # a full crawl wrote the node's height at its end
        store.meta("follow_height", 6000)
        asked = []

        class Stop(Exception):
            pass

        def sleep(s):
            raise Stop()  # one step, then out of the loop
        with stub(indexer, touched_since=lambda h: asked.append(h) or ({r}, 6100), top_height=lambda: 6100), \
                stub(chain, render=fail(TimeoutError())), \
                stub(crawl, txs=lambda top: None, messages=lambda *n: None, approvals=lambda top: None, coins=lambda: None, code=lambda e: None,
                     time=types.SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=sleep)):
            with self.assertRaises(Stop):
                crawl.follow()
        self.assertEqual(asked, [6000])  # from its own height: from full's it would skip the calls between
        s = store.renders()[r]
        self.assertGreater(s.call, s.crawled)  # its render failed: the call is left to explain a change
        self.assertIsNone(s.failed)  # and follow takes no turn
        self.assertEqual((store.meta("follow_height"), store.meta("height")), ("6100", "6100"))
        self.assertIn(r, crawl.unrendered([r], store.renders()))  # the next full crawl renders it

    def test_a_realm_joins_the_set_and_leaves_it_after_a_week(self):
        now, hour, R = 10_000_000, 3600, store.Render
        state = {
            "a": R(now - 5 * hour, None, None, now - 6 * 86400, True),  # changed on its own 6 days ago: in the set, due
            "b": R(now - 9 * hour, None, None, now - 3600, True),  # due too, and rendered longer ago
            "c": R(now - 2 * hour, None, None, now - 3600, True),  # in the set, rendered 2 h ago: not due yet
            "d": R(now - 9 * hour, None, None, now - 8 * 86400, True),  # its last change on its own 8 days ago: left it
            "e": R(now - 3 * 86400, None, None, None, True),  # never changed on its own
            "f": R(now - 86400, now - 100, None, None, True),  # its render failed a moment ago: its turn was just now
        }  # g: never rendered
        due, part = crawl.plan(list("abcdefg"), state, now)
        self.assertEqual((due, part), (["b", "a"], ["g", "e", "d", "f"]))

    def test_discovery_goes_round_every_realm_in_a_week(self):
        self.assertEqual([crawl.slice_size(n) for n in (0, 475, 2763, 16800)], [5, 5, 17, 100])
        R, now = store.Render, 10_000_000
        realms = [f"x{i:04d}" for i in range(2763)]
        # turns spread over the last two days, as follow and a last full crawl left them; four realms change on their own
        state = {r: R(now - 2 * 86400 + i * 60, None, None, now if i % 700 == 1 else None, True) for i, r in enumerate(realms)}
        seen, worst = set(), 0
        for hour in range(168):
            due, part = crawl.plan(realms, state, now)
            self.assertEqual(len(due), 4 if hour % 4 == 0 else 0)  # every four hours
            for r in due + part:
                state[r] = state[r]._replace(crawled=now)
            seen.update(part)
            worst = max(worst, now - min(store.turn(s) for s in state.values()))
            now += 3600
        self.assertEqual(len(seen), 2763 - 4)
        self.assertLessEqual(worst, 6 * 86400 + 3600)  # never near the week the health check allows
        state = {r: R(now - (7 if i < 30 else 1) * 86400 + i, None, None, None, True) for i, r in enumerate(realms[:300])}
        self.assertEqual(crawl.plan(realms[:300], state, now)[1], realms[:30])  # a run that catches up takes every late one

    def test_a_run_takes_the_due_then_the_slice_within_its_budget(self):
        p, now = lambda n: "gno.land/r/rerun/" + n, int(time.time())
        for n, age in (("a", 7), ("b", 6), ("c", 5), ("e", 48)):
            store.put_realm(p(n), [(p(n), "old", "old", "# old")], now - age * 3600, 1)
        store.self_changed([p("a"), p("b"), p("c")], now - 86400)
        realms = [p(n) for n in "abcde"]
        store.meta("follow_height", 7000)
        clock, out = [0.0], io.StringIO()

        def realm(r):  # each realm takes 100 s, and every page changed
            clock[0] += 100
            return [(r, "new", "new", "# new")], set()
        fake = types.SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=lambda s: None)
        with stub(chain, height=lambda: 7010, paths=lambda prefix: realms), \
                stub(crawl, crawl_realm=realm, RECHECK_BUDGET=250, SETTLE=0, time=fake), \
                stub(indexer, top_height=lambda: 7005, touched_since=lambda h: (set(), h)), contextlib.redirect_stdout(out):
            crawl.recheck()
        # the third realm ends past the budget, and d and e wait for the next run
        self.assertIn("recheck: 3 of 3 self-changing realms due rendered, 0 of 2 in the discovery slice, 0 failed, 3 changed on"
                      " their own (3 in the set, 0 seeds cleared), 300s, 2 left for the next run, the oldest turn 2.0 days ago, height 7010",
                      out.getvalue())
        m = {k: store.meta("recheck_" + k) for k in ("due", "due_rendered", "slice", "slice_rendered", "found", "left", "self")}
        self.assertEqual(m, {"due": "3", "due_rendered": "3", "slice": "2", "slice_rendered": "0", "found": "3", "left": "2", "self": "3"})
        self.assertGreaterEqual(int(store.meta("recheck_at")), now)

    def test_a_dead_node_stops_the_run_and_it_says_so(self):
        realms, out = [f"gno.land/r/rerun/dead{i}" for i in range(6)], io.StringIO()
        heights = iter([7010])  # the node answers the run's first question, then nothing
        store.meta("recheck_at", 1)
        with stub(chain, height=lambda: next(heights), paths=lambda prefix: realms, render=fail(ConnectionRefusedError())), \
                stub(crawl, FAILS_MAX=3, SETTLE=0), stub(indexer, top_height=lambda: 7005, touched_since=lambda h: (set(), h)), \
                contextlib.redirect_stdout(out), self.assertRaises(RuntimeError):
            crawl.recheck()
        self.assertIn("recheck: 0 of 0 self-changing realms due rendered, 0 of 6 in the discovery slice, 3 failed,", out.getvalue())
        self.assertEqual(store.meta("recheck_at"), "1")  # a run that stopped did not finish
        self.assertEqual([bool(store.renders().get(r, store.Render(*[None] * 5)).failed) for r in realms], [True] * 3 + [False] * 3)

    def test_an_index_gaining_the_set_seeds_it_from_the_crawls_that_rewrote_many_realms(self):
        import sqlite3

        def old_index(name, rows):  # an index from before the set: pages and realms as they were
            f = os.path.join(_tmp.name, name)
            c = sqlite3.connect(f)
            c.executescript("""create table pages(url text primary key, realm text not null, title text, body text, md text,
                                 crawled_at integer, height integer, kind text not null default 'realm');
                               create table realms(realm text primary key, inbound integer default 0, calls integer default 0,
                                 crawled_at integer, users integer default 0, imports integer default 0,
                                 last_height integer default 0, code_done integer default 0, gnot integer default 0,
                                 uweight real default 0);
                               create table meta(k text primary key, v text);""")
            for r, ts in rows:
                for url in (r, r + ":sub"):
                    c.execute("insert into pages values(?,?,?,?,?,?,?,?)", (url, r, "t", "b", "", ts, 1, "realm"))
                c.execute("insert into realms(realm, crawled_at) values(?,?)", (r, ts))
            c.execute("insert into pages values('gno.land/p/seed/lib', 'gno.land/p/seed/lib', 't', 'b', '', ?, 0, 'pkg')", (rows[0][1],))
            c.commit()
            c.close()
            return f
        now, s = int(time.time()), lambda n, ts, k: [(f"gno.land/r/seed/{n}{i}", ts) for i in range(k)]
        f = old_index("seed.db", s("night", now - 2 * 86400, 6)  # one crawl rewrote six at once: no call made them change
                      + s("step", now - 86400, 3)  # three at once: a follow step
                      + s("old", now - 20 * 86400, 6)  # longer ago than SEED_DAYS
                      + [(f"gno.land/r/seed/one{i}", now - 1000 * i - 7) for i in range(4)])  # follow, one at a time
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            c = store.connect(f)
        # seeds are guesses (self_n 0) until a recheck confirms or clears them
        self.assertEqual(sorted(r for (r,) in c.execute("select realm from realms where self_at >= ? and self_n = 0", (now,))),
                         [f"gno.land/r/seed/night{i}" for i in range(6)])
        self.assertEqual(c.execute("select v from meta where k='self_seeded'").fetchone(), ("6",))
        self.assertIn("self-changing set seeded with 6 realms", out.getvalue())
        c.execute("update realms set self_at = null")
        c.commit()
        self.assertIsNone(store.connect(f).execute("select 1 from realms where self_at is not null").fetchone())  # once only
        # an index first built in the last two weeks: one crawl wrote most of it, which says nothing about changes
        f = old_index("first.db", s("build", now - 86400, 8) + s("call", now - 60, 2))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(store.connect(f).execute("select v from meta where k='self_seeded'").fetchone(), ("0",))


class Follow(unittest.TestCase):
    def reads(self, window, after=None):  # rows as indexer.query returns them; psql writes a lone NULL as a blank line
        return lambda sql, **p: ([[after]] if after else [[]]) if "min(height)" in sql else window

    def test_packages_and_realms_are_touched(self):
        with stub(indexer, query=self.reads([["gno.land/p/a/b", "1010"], ["gno.land/r/a/c", "1005"], ["", "1020"]])):
            self.assertEqual(indexer.touched_since(1000), ({"gno.land/p/a/b", "gno.land/r/a/c"}, 1020))

    def test_a_quiet_stretch_longer_than_a_step_is_crossed(self):
        with stub(indexer, query=self.reads([], "90001")):
            self.assertEqual(indexer.touched_since(1000), (set(), 90000))

    def test_at_the_newest_block_it_waits(self):
        with stub(indexer, query=self.reads([])):
            self.assertEqual(indexer.touched_since(1000), (set(), 1000))

    def test_a_failed_approvals_read_does_not_hold_follow(self):
        class Stop(Exception):
            pass

        def sleep(s):
            raise Stop()  # one step, then out of the loop
        store.meta("height", 5000)
        store.meta("follow_height", 5000)
        with stub(indexer, touched_since=lambda h: (set(), 5100), top_height=lambda: 5100), \
                stub(crawl, txs=lambda top: None, messages=lambda *n: None, approvals=fail(RuntimeError("statement timeout")), coins=lambda: None), \
                stub(crawl.time, sleep=sleep):
            with self.assertRaises(Stop):
                crawl.follow()
        self.assertEqual((store.meta("height"), store.meta("follow_height")), ("5100", "5100"))

    def test_a_failed_approvals_read_does_not_stop_the_full_crawl(self):
        # 2026-12-07: it stopped full after the whole crawl, so the day's signals, height and full_at were never written
        store.meta("full_at", 0)
        signals = []
        with stub(chain, height=lambda: 7000, paths=lambda prefix: [], inert_paths=lambda prefix: []), \
                stub(crawl, stale=lambda have, live, parked: [], crawl=lambda realms, h, budget=None, turn=False, tally=None: crawl.Tally(),
                     code=lambda e: None, jumps=lambda w: None,
                     users=lambda h: ({}, {}), tokens=lambda h: 0, txs=lambda top: None, messages=lambda *n: None,
                     approvals=fail(RuntimeError("statement timeout")), coins=lambda: None), \
                stub(indexer, usage=lambda lo, hi: ({}, {}, {}, {}), top_height=lambda: 7100, token_meta=lambda: []), \
                stub(store, set_signals=lambda **cols: signals.append(sorted(cols))):
            crawl.full()
        self.assertEqual((store.meta("height"), len(signals)), ("7000", 1))
        self.assertNotEqual(store.meta("full_at"), "0")

    def test_a_lone_null_reads_as_an_empty_row(self):
        old = indexer.subprocess.run
        indexer.subprocess.run = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "min\n\n", "stderr": ""})()
        os.environ["INDEXER_RO_URL"], had = "postgres://test", os.environ.get("INDEXER_RO_URL")
        try:
            self.assertEqual(indexer.query("select min(height)"), [[]])  # what tripped follow on its first quiet poll
        finally:
            indexer.subprocess.run = old
            if had is None:
                del os.environ["INDEXER_RO_URL"]
            else:
                os.environ["INDEXER_RO_URL"] = had


REALM_ARG = {"Name": "cur", "Type": "interface {.seal func(); Address func() .uverse.address; Previous func() .uverse.realm}"}
S = lambda *pairs: [{"Name": n, "Type": t} for n, t in pairs]
GRC20_SIGS = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("spender", "string"), ("amount", "int64")), "Results": []},
              {"FuncName": "Allowance", "Params": S(("owner", "string"), ("spender", "string")), "Results": S(("", "int64"))}]
NFT_SIGS = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("approved", "string"), ("tid", "string")), "Results": S(("", "error"))},
            {"FuncName": "SetApprovalForAll", "Params": [REALM_ARG] + S(("operator", "string"), ("approved", "bool")), "Results": []},
            {"FuncName": "IsApprovedForAll", "Params": S(("owner", "string"), ("operator", "string")), "Results": S(("", "bool"))}]
FACTORY_SIGS = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("symbol", "string"), ("spender", "string"), ("amount", "int64"))},
                {"FuncName": "Allowance", "Params": S(("symbol", "string"), ("owner", "string"), ("spender", "string")), "Results": S(("", "int64"))}]
OWNER, ROUTER, POOL = "g1manfred47kzduec920z88wfr64ylksmdcedlf5", "g1vc883gshu5z7ytk5cdynhc8c2dh67pdp4cszkp", "g1dexaf6aqkkyr9yfy9d5up69lsn7ra80af34g5v"
SESSIONS = [{"@type": "/gno.SessionAccount", "BaseSessionAccount": {
                "BaseAccount": {"address": "g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc", "public_key": {"@type": "/tm.PubKeySecp256k1",
                                "value": "A3ilB8HYcqXYw9w7ZMQMOx1PW6En7q1O5BaXUlxOtffn"}},
                "master_address": OWNER, "expires_at": "1793216561", "spend_limit": "100000000ugnot", "spend_used": "1844530ugnot"},
             "allow_paths": ["vm/exec:gno.land/r"]},
            {"@type": "/gno.SessionAccount", "BaseSessionAccount": {
                "BaseAccount": {"address": "g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", "public_key": {"@type": "/tm.PubKeySecp256k1",
                                "value": "AmqOWx6HsvX8Xe5N66OwjXA2FBbYP7URy+yQmriWZEcd"}},
                "expires_at": "1806180869", "spend_limit": "10000000000ugnot", "spend_period": "2592000"},
             "allow_paths": ["vm/exec:gno.land/r/gnoswap", "<img src=x onerror=alert(1)>"]},
            # any key the chain takes can be a session key, a multisig one too: listed, and taken back by Revoke all
            {"@type": "/gno.SessionAccount", "BaseSessionAccount": {
                "BaseAccount": {"address": "g1qm5xxesmy4x43xtzrx2cv46y32j6m7w7t46t4y", "public_key": {"@type": "/tm.PubKeyMultisig",
                                "threshold": "1", "pubkeys": [{"@type": "/tm.PubKeySecp256k1", "value": "A3ilB8HYcqXYw9w7ZMQMOx1PW6En7q1O5BaXUlxOtffn"}]}},
                "master_address": OWNER, "spend_limit": "5000000ugnot"},
             "allow_paths": ["*"]}]


class Auth(unittest.TestCase):
    def test_shapes_from_signatures(self):
        self.assertEqual(store.shape_of(GRC20_SIGS, "Approve"), ("grc20", "int64"))
        self.assertEqual(store.shape_of(FACTORY_SIGS, "Approve"), ("factory", "int64"))
        self.assertEqual(store.shape_of(NFT_SIGS, "SetApprovalForAll"), ("operator", "bool"))
        self.assertEqual(store.shape_of(NFT_SIGS, "Approve"), ("", ""))  # one NFT: nothing can undo it, it clears when the token moves
        claim = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("id", "string"))}]  # approving a claim, not a spender
        self.assertEqual(store.shape_of(claim, "Approve"), ("", ""))
        no_read = GRC20_SIGS[:1]  # nothing to check it with
        self.assertEqual(store.shape_of(no_read, "Approve"), ("", ""))

    def test_parameter_names_only_say_the_order(self):
        # real testnet tokens whose every approval was dropped while the names had to be word for word (2026-12-07)
        approve = {"FuncName": "Approve", "Params": [REALM_ARG] + S(("spender", "string"), ("amount", "int64"))}
        read = lambda *names: {"FuncName": "Allowance", "Params": S(*[(n, "string") for n in names]), "Results": S(("", "int64"))}
        self.assertEqual(store.shape_of([approve, read("o", "spender")], "Approve"), ("grc20", "int64"))  # the tusd tokens
        self.assertEqual(store.shape_of([approve, read("ownerAddr", "spender")], "Approve"), ("grc20", "int64"))  # ale_token
        self.assertEqual(store.shape_of([approve, read("spender", "owner")], "Approve"), ("", ""))  # read the other way round
        launchpad = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("id", "string"), ("spender", "string"), ("amount", "int64"))},
                     read("id", "owner", "spender")]  # a launchpad's tokens, keyed by id
        self.assertEqual(store.shape_of(launchpad, "Approve"), ("factory", "int64"))
        self.assertEqual(store.shape_of([launchpad[0], read("symbol", "owner", "spender")], "Approve"), ("", ""))  # another key
        faucet = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("id", "int64"), ("wantTo", "string"), ("wantAmount", "int64"))},
                  read("id", "owner", "spender")]  # approves a request, not a spender
        self.assertEqual(store.shape_of(faucet, "Approve"), ("", ""))
        swapped = NFT_SIGS[:2] + [{**NFT_SIGS[2], "Params": S(("operator", "string"), ("owner", "string"))}]
        self.assertEqual(store.shape_of(swapped, "SetApprovalForAll"), ("", ""))
        keyed = [{"FuncName": "SetApprovalForAll", "Params": [REALM_ARG] + S(("id", "string"), ("to", "string"), ("approved", "bool"))},
                 {"FuncName": "IsApprovedForAll", "Params": S(("id", "string"), ("owner", "string"), ("operator", "string")),
                  "Results": S(("", "bool"))}]  # an operator per collection: the page's revoke has no key to pass
        self.assertEqual(store.shape_of(keyed, "SetApprovalForAll"), ("", ""))

    def test_new_rules_ask_again_what_the_old_ones_turned_away(self):
        tusd, owner, spender = "gno.land/r/t/tusd", auth.pkg_addr("gno.land/r/t/holder"), auth.pkg_addr("gno.land/r/t/desk")
        sigs = [{"FuncName": "Approve", "Params": [REALM_ARG] + S(("spender", "string"), ("amount", "int64"))},
                {"FuncName": "Allowance", "Params": S(("o", "string"), ("spender", "string")), "Results": S(("", "int64"))}]
        store.put_approve_shape(tusd, "Approve", "", "")  # what the old rules decided, kept for good
        store.meta("approvals_height", 5000)
        store.db().execute("delete from meta where k = 'approve_rules'")
        store.db().commit()
        calls = [(owner, tusd, "Approve", 2, spender, "10000000000", "", 10, "aa")]
        read = lambda lo, hi: [r for r in calls if lo < r[7] <= hi]
        with stub(chain, signatures=lambda pkg, node=None: sigs), stub(indexer, approvals=read, token_meta=lambda: []), \
                stub(store, put_token_meta=lambda rows: None):
            crawl.approvals(5000)
        self.assertEqual(store.approve_shape(tusd, "Approve"), ("grc20", "int64"))
        self.assertIn((tusd, "grc20", "", spender, "10000000000"), [r[:5] for r in store.approvals_of(owner)])
        self.assertEqual((store.meta("approve_rules"), store.meta("approvals_height")), (store.APPROVE_RULES, "5000"))
        with stub(chain, signatures=fail(AssertionError("asked again"))), stub(indexer, approvals=read, token_meta=lambda: []):
            crawl.approvals(5000)  # once the rules are current, nothing is asked or folded again

    def test_last_call_stands_and_zero_removes(self):
        for pkg, sigs in (("gno.land/r/t/tok", GRC20_SIGS), ("gno.land/r/t/fac", FACTORY_SIGS), ("gno.land/r/t/nft", NFT_SIGS)):
            for func in ("Approve", "SetApprovalForAll"):
                store.put_approve_shape(pkg, func, *store.shape_of(sigs, func))
        rows = [(OWNER, "gno.land/r/t/tok", "Approve", 2, ROUTER, "100", "", 10, "aa"),
                (OWNER, "gno.land/r/t/tok", "Approve", 2, POOL, "5", "", 11, "bb"),
                (OWNER, "gno.land/r/t/tok", "Approve", 2, ROUTER, "0", "", 12, "cc"),       # taken back
                (OWNER, "gno.land/r/t/tok", "Approve", 2, POOL, "7", "", 13, "dd"),       # the last amount stands
                (OWNER, "gno.land/r/t/fac", "Approve", 3, "PERUN", POOL, "9", 14, "ee"),
                (OWNER, "gno.land/r/t/fac", "Approve", 3, "BAD\"SYM", POOL, "9", 14, "ff"),  # would reach an expression
                (OWNER, "gno.land/r/t/nft", "SetApprovalForAll", 2, ROUTER, "true", "", 15, "gg"),
                (OWNER, "gno.land/r/t/nft", "SetApprovalForAll", 2, POOL, "true", "", 16, "hh"),
                (OWNER, "gno.land/r/t/nft", "SetApprovalForAll", 2, POOL, "false", "", 17, "ii"),
                (OWNER, "gno.land/r/t/nft", "Approve", 2, ROUTER, "42", "", 18, "jj"),      # one NFT: not kept
                (OWNER, "gno.land/r/t/tok", "Approve", 2, "g1<img>", "1", "", 19, "kk"),
                (OWNER, "gno.land/r/t/tok", "Approve", 2, ROUTER, "-1", "", 20, "ll"),
                (OWNER, "gno.land/r/t/tok", "Approve", 2, ROUTER + "\n", "3", "", 21, "mm"),  # $ allowed a last newline
                (OWNER, "gno.land/r/t/fac", "Approve", 3, "PERUN\n", ROUTER, "3", 22, "nn")]
        store.put_approvals(rows)
        got = {(p, s, ref, sp, amt) for p, s, ref, sp, amt, *_ in store.approvals_of(OWNER)}
        self.assertEqual(got, {("gno.land/r/t/tok", "grc20", "", POOL, "7"), ("gno.land/r/t/fac", "factory", "PERUN", POOL, "9"),
                               ("gno.land/r/t/nft", "operator", "", ROUTER, "1")})
        self.assertEqual(store.approvals_of(OWNER)[0][0], "gno.land/r/t/nft")  # the most recent first

    def test_amounts_are_read_as_the_chain_read_them(self):
        # until v1.8 a call's integer argument could carry a sign: '+100' approved 100 and '-0' took it back
        store.put_approve_shape("gno.land/r/t/tok", "Approve", *store.shape_of(GRC20_SIGS, "Approve"))
        owner = auth.pkg_addr("gno.land/r/t/signed")
        store.put_approvals([(owner, "gno.land/r/t/tok", "Approve", 2, ROUTER, "+100", "", 40, "a1"),
                             (owner, "gno.land/r/t/tok", "Approve", 2, POOL, "+7", "", 41, "a2"),
                             (owner, "gno.land/r/t/tok", "Approve", 2, POOL, "-0", "", 42, "a3"),
                             (owner, "gno.land/r/t/tok", "Approve", 2, OWNER, "0042", "", 43, "a4"),
                             (owner, "gno.land/r/t/tok", "Approve", 2, auth.pkg_addr("x"), "-5", "", 44, "a5")])
        self.assertEqual({(sp, amt) for _, _, _, sp, amt, *_ in store.approvals_of(owner)}, {(ROUTER, "100"), (OWNER, "42")})

    def test_spenders_are_named_by_what_cannot_lie(self):
        # 2026-12-07: anyone may register a validator name in free words, and it made an account read as a realm
        acct, val, realm = auth.pkg_addr("acct"), auth.pkg_addr("val"), "gno.land/r/t/named"
        for a, title, lines in ((acct, "nym-alice001", "- Validator Old Name\n- Username nym-alice001\n"),
                                (val, "GnoSwap Router", "- Validator GnoSwap Router\n")):
            store.put_realm("user:" + a, [("user:" + a, title, title, f"# {title}\n\n`{a}`\n\n{lines}")], 1, 1, kind="user")
        store.put_realm(realm, [(realm, "Named", "named", "# Named")], 1, 1)
        self.assertEqual((auth.who(acct), auth.who(val), auth.who(auth.pkg_addr(realm)), auth.who(auth.pkg_addr("nobody"))),
                         ("nym-alice001", "", realm, ""))

    def test_an_approval_to_the_owner_itself_is_not_listed(self):
        store.put_approve_shape("gno.land/r/t/self", "Approve", *store.shape_of(GRC20_SIGS, "Approve"))
        me = auth.pkg_addr("gno.land/r/t/me")
        store.put_approvals([(me, "gno.land/r/t/self", "Approve", 2, me, "500", "", 30, "mm"),  # nothing else can use it
                             (me, "gno.land/r/t/self", "Approve", 2, POOL, "5", "", 31, "nn")])
        self.assertEqual([r[3] for r in store.approvals_of(me)], [POOL])

    def test_live_check_takes_one_request_per_package(self):
        asked = []

        def evaluate(pkg, expr, node=None, **limits):
            asked.append((pkg, expr))
            if pkg == "gno.land/r/t/broken":
                raise chain.QueryError("panic")
            return "(slice[(0 int64),(25 int64)] []int64)" if pkg == "gno.land/r/t/tok" else "(slice[(true bool)] []bool)"
        rows = [{"pkg": "gno.land/r/t/tok", "shape": "grc20", "ref": "", "spender": s, "rtype": "int64", "amount": "9"} for s in (ROUTER, POOL)]
        rows += [{"pkg": "gno.land/r/t/nft", "shape": "operator", "ref": "", "spender": ROUTER, "rtype": "bool", "amount": "1"},
                 {"pkg": "gno.land/r/t/broken", "shape": "grc20", "ref": "", "spender": POOL, "rtype": "int64", "amount": "3"}]
        with stub(chain, evaluate=evaluate):
            kept = auth.live(OWNER, rows)
        self.assertEqual(asked[0], ("gno.land/r/t/tok", f'[]int64{{Allowance("{OWNER}","{ROUTER}"),Allowance("{OWNER}","{POOL}")}}'))
        self.assertEqual(asked[1], ("gno.land/r/t/nft", f'[]bool{{IsApprovedForAll("{OWNER}","{ROUTER}")}}'))
        self.assertEqual([(r["spender"], r["amount"], r["checked"]) for r in kept],
                         [(POOL, "25", True), (ROUTER, "1", True), (POOL, "3", False)])  # spent ones go, a failed read stays, marked

    def test_a_slow_node_leaves_packages_unchecked(self):
        asked = []

        def evaluate(pkg, expr, node=None, timeout=20, wait=None):
            asked.append((pkg, timeout, wait))
            raise TimeoutError("the node is busy")  # no turn in time, or no answer: not a reason to fail the look
        rows = [{"pkg": p, "shape": "grc20", "ref": "", "spender": POOL, "rtype": "int64", "amount": "9"}
                for p in ("gno.land/r/t/tok", "gno.land/r/t/two")]
        with stub(chain, evaluate=evaluate):
            kept = auth.live(OWNER, rows)
            self.assertEqual([r["checked"] for r in kept], [False, False])
            self.assertEqual(asked[0][1:], (auth.NODE_TIMEOUT, auth.NODE_WAIT))  # never the crawler's unbounded wait
            asked.clear()
            kept = auth.live(OWNER, rows, until=time.monotonic() - 1)  # the look's time is up: nothing more is asked
        self.assertEqual((asked, [r["checked"] for r in kept]), ([], [False, False]))

    def test_one_node_budget_for_every_look(self):
        # 2026-12-07: a visitor's own limit let a few addresses keep both Auth slots asking the node
        rows = [{"pkg": f"gno.land/r/t/p{i}", "shape": "grc20", "ref": "", "spender": s, "rtype": "int64", "amount": "1"}
                for i in range(20) for s in (ROUTER, POOL)]
        odd = {"pkg": "gno.land/r/t/odd", "shape": "grc20", "ref": "", "spender": POOL, "rtype": "", "amount": "1"}
        self.assertEqual((auth.cost([]), auth.cost([odd]), auth.cost([odd] + rows[:4]), auth.cost(rows)),
                         (1, 1, 3, 1 + auth.PKGS_MAX))  # the sessions, then one a package asked, at most PKGS_MAX
        self.assertLessEqual(1 + auth.PKGS_MAX, auth.NODE_BURST)  # a whole look always fits
        with stub(auth, _left={}, NODE_PER_SEC=1.0):
            auth.charge("n", auth.NODE_BURST, now=100)
            with self.assertRaises(auth.Busy) as e:
                auth.charge("n", 3, now=101)  # one back after a second: two seconds more
            self.assertEqual(e.exception.retry, 2)
            auth.charge("other", 3, now=101)  # each node its own
            auth.charge("n", 3, now=103)
            auth.charge("n", -3, now=103)  # a look that never asked gives its requests back
            auth.charge("n", 3, now=103)
            with self.assertRaises(auth.Busy):
                auth.charge("n", 1, now=103)

    def test_looks_on_a_node_go_one_at_a_time_in_order(self):
        # 2026-12-07: two slots for both networks, taken outside the look's budget: under a crowd most looks got 503
        # after 10 s, served ones took 25 s, and mainnet looks left the testnet's node unasked
        import threading
        with stub(chain, GAP=0.5), stub(auth, ANSWER_SECS=0.1):  # 0.6 s a request in the line's estimate
            line, order = auth.Line(), []
            first = line.enter(2, time.monotonic() + 15)

            def look(name):
                t = line.enter(1, time.monotonic() + 15)
                order.append(name)
                line.leave(t)
            looks = []
            for name in ("a", "b"):
                looks.append(threading.Thread(target=look, args=(name,)))
                looks[-1].start()
                while len(line.waiting) < len(looks):
                    time.sleep(0.001)
            with self.assertRaises(auth.Busy) as e:  # the looks ahead would take its whole budget: refused at once
                line.enter(30, time.monotonic() + 15)
            self.assertEqual((e.exception.retry, order), (3, []))  # 4 requests ahead, 2.4 s; and one look at a time
            line.leave(first)
            for t in looks:
                t.join(5)
            self.assertEqual((order, line.running, line.waiting, line.ahead), (["a", "b"], None, [], 0))  # in order
            held = line.enter(1, time.monotonic() + 15)
            t0 = time.monotonic()
            with self.assertRaises(auth.Busy):  # still waiting when only one request's time is left: it gives up
                line.enter(1, time.monotonic() + 1.3)
            self.assertLess(time.monotonic() - t0, 1.2)
            self.assertEqual((line.waiting, line.ahead), ([], 1))
            line.leave(held)
        self.assertIsNot(auth.line("http://a"), auth.line("http://b"))  # a line a node: one network never waits on another
        self.assertIs(auth.line("http://a"), auth.line("http://a"))
        # before the index read: is there room for even a one-request look? It takes nothing either way
        with stub(auth, _left={"http://a": (0.5, time.monotonic())}), self.assertRaises(auth.Busy):
            auth.room("http://a", time.monotonic() + 15)
        with stub(auth, _left={}):
            auth.room("http://a", time.monotonic() + 15)
            self.assertEqual((auth._left, auth.line("http://a").ahead), ({}, 0))
            with self.assertRaises(auth.Busy):  # no time left for a single request
                auth.room("http://a", time.monotonic() + 0.1)

    def test_a_look_ends_within_its_budget(self):
        # the wait in line counts: each node request gets only the time left, and the session list none once it is up
        asked = []
        with stub(chain, sessions=lambda a, node=None, timeout=20, wait=None: asked.append((timeout, wait)) or []):
            auth.answer(OWNER, "main", [], False, node="n", until=time.monotonic() + 1.5)
            self.assertTrue(asked and 0 < asked[0][0] <= 1.5 and 0 < asked[0][1] <= 1.5)
            with self.assertRaises(chain.QueryError):  # no answer rather than half of one
                auth.answer(OWNER, "main", [], False, node="n", until=time.monotonic() - 0.1)
        self.assertEqual(len(asked), 1)

    def test_a_look_says_the_block_it_ended_at(self):
        # the page shows the block, not a clock (2026-12-08); the query's own answer says Height 0, so the node is asked
        quiet = dict(sessions=lambda a, node=None, **k: [])
        with stub(chain, height=lambda node=None, timeout=10, wait=None: 1716969 if node == "n" else 0, **quiet):
            self.assertEqual(auth.answer(OWNER, "test", [], False, node="n")["height"], 1716969)
        with stub(chain, height=fail(OSError("connection refused")), **quiet):
            self.assertIsNone(auth.answer(OWNER, "test", [], False, node="n")["height"])  # the time stands alone then

    def test_an_old_list_of_approvals_says_so(self):
        # 2026-12-22: with the index standing still a new approval was missing under "All clear, checked at" the newest block
        with stub(chain, sessions=lambda a, node=None, **k: [], height=lambda node=None, timeout=10, wait=None: 2_455_026):
            for read_to, late in ((2_455_020, False), (2_455_026 - auth.LATE_BLOCKS, False), (1_333_271, True), (0, True)):
                d = auth.answer(OWNER, "main", [], False, read_to, node="n")
                self.assertEqual((d["approvals_height"], d["approvals_late"]), (read_to, late))

    def test_a_token_the_index_cannot_tell_is_counted_in_base_units(self):
        # 2026-12-07: a 6-decimal token missing from the indexer's token list showed amounts a million times too large
        store.put_approve_shape("gno.land/r/t/untold", "Approve", *store.shape_of(GRC20_SIGS, "Approve"))
        owner = auth.pkg_addr("gno.land/r/t/untold-owner")
        store.put_approvals([(owner, "gno.land/r/t/untold", "Approve", 2, POOL, "2500000", "", 50, "u1")])
        store.meta("approvals_height", 77)
        rows, more, read_to = auth.candidates(owner)
        self.assertEqual(read_to, 77)
        self.assertEqual((rows[0]["decimals"], rows[0]["symbol"]), (None, ""))
        with stub(chain, sessions=lambda a, node=None, **k: [], evaluate=lambda p, e, node=None, **k: "(slice[(2500000 int64)] []int64)"):
            d = auth.answer(owner, "main", rows, more, node="n")
        self.assertEqual((d["approvals"][0]["decimals"], d["approvals"][0]["amount_text"]), (None, "2,500,000"))

    def test_every_session_is_listed(self):
        rows = auth.session_rows(SESSIONS, now=1796500000)
        self.assertEqual([r["addr"] for r in rows], ["g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc", "g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs",
                                                     "g1qm5xxesmy4x43xtzrx2cv46y32j6m7w7t46t4y"])
        self.assertTrue(rows[0]["expired"])
        self.assertFalse(rows[1]["expired"])
        self.assertEqual((rows[0]["limit_text"], rows[0]["used_text"], rows[1]["period"]), ("100 GNOT", "1.84453 GNOT", 2592000))
        self.assertEqual(rows[1]["paths"][1], "<img src=x onerror=alert(1)>")  # kept as text; the page writes it as text only
        self.assertEqual(rows[0]["key"], {"type": "/tm.PubKeySecp256k1", "value": "A3ilB8HYcqXYw9w7ZMQMOx1PW6En7q1O5BaXUlxOtffn"})
        # 2026-12-07: a multisig session key was left out, so a wallet with only that one read as all clear
        self.assertEqual((rows[2]["key"], rows[2]["paths"], rows[2]["limit_text"], rows[2]["expires"]), (None, ["*"], "5 GNOT", 0))
        wrong = {"@type": "/gno.SessionAccount", "BaseSessionAccount": {"BaseAccount": {
            "address": "g1qm5xxesmy4x43xtzrx2cv46y32j6m7w7t46t4y", "public_key": {"@type": "/tm.PubKeySecp256k1", "value": "AAAA"}}}}
        self.assertIsNone(auth.session_rows([wrong])[0]["key"])  # key bytes a revoke of one cannot name: still listed

    def test_a_list_that_cannot_be_read_fails_the_look(self):
        # never a list with an entry left out: it would read as all of them
        for bad in ([{"BaseSessionAccount": {"BaseAccount": {"address": "g1<script>"}}}], ["x"], [None], {"a": 1}, "[]",
                    [{**SESSIONS[0], "allow_paths": "*"}], [{**SESSIONS[0], "BaseSessionAccount": {
                        **SESSIONS[0]["BaseSessionAccount"], "spend_limit": ["100ugnot"]}}], SESSIONS * 20):
            with self.assertRaises(chain.QueryError):
                auth.session_rows(bad)
        self.assertEqual(auth.session_rows([]), [])

    def test_a_spending_period_that_ran_out_counts_nothing_spent(self):
        now = 1796683272

        def session(period, reset):
            s = {k: v for k, v in SESSIONS[1].items()}
            s["BaseSessionAccount"] = {**s["BaseSessionAccount"], "spend_used": "3343379688ugnot", "spend_period": str(period),
                                       "spend_reset": str(reset)}
            return s
        ran_out, running, lifetime = auth.session_rows([session(2592000, now - 2592000 - 60), session(2592000, now - 60),
                                                        session(0, now - 9_000_000)], now=now)
        self.assertEqual((ran_out["used"], ran_out["used_text"]), ("", ""))  # the chain counts nothing spent in this period
        self.assertEqual(running["used"], "3343379688ugnot")
        self.assertEqual(lifetime["used"], "3343379688ugnot")  # no period: what was spent stays spent

    def test_addresses(self):
        self.assertTrue(auth.valid_addr(OWNER))
        self.assertFalse(auth.valid_addr(OWNER[:-1] + "6"))  # one character off: a typo, not an empty wallet
        self.assertFalse(auth.valid_addr(OWNER + "\n"))  # was a ValueError, past a $ that matched before the newline
        self.assertEqual(auth.pkg_addr("gno.land/r/gnoswap/router"), ROUTER)
        self.assertEqual(auth.pkg_addr("gno.land/r/gnoswap/pool"), POOL)

    def test_route(self):
        import json
        import threading
        import urllib.error
        import urllib.request
        from http.server import ThreadingHTTPServer
        from gnosearch import server
        srv = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}/api/auth?addr="
        try:
            with stub(chain, sessions=lambda a, node=None, **k: SESSIONS, evaluate=lambda p, e, node=None, **k: "(slice[(0 int64)] []int64)"), \
                    stub(server, NODES={"main": "http://node", "test": ""}):
                with urllib.request.urlopen(base + OWNER, timeout=5) as r:
                    d = json.load(r)
                self.assertEqual((d["addr"], len(d["sessions"]), d["more"]), (OWNER, 3, False))
                for bad in ("g1%3Cimg%3E", OWNER[:-1] + "6", ""):
                    with self.assertRaises(urllib.error.HTTPError) as e:
                        urllib.request.urlopen(base + bad, timeout=5)
                    self.assertEqual(e.exception.code, 400)
            for sessions in (fail(TimeoutError("the node is busy")), lambda a, node=None, **k: SESSIONS[:1] + [{"x": 1}]):
                with stub(chain, sessions=sessions), \
                        stub(server, NODES={"main": "http://node", "test": ""}, visitors=server.Bucket()):  # a fresh rate limit
                    with self.assertRaises(urllib.error.HTTPError) as e:  # no sessions list, no answer: never half of it
                        urllib.request.urlopen(base + OWNER, timeout=5)
                    self.assertEqual(e.exception.code, 503)
            # the node's budget is spent: refused at once, before the index read and without asking the node
            asked = []
            with stub(chain, sessions=lambda a, node=None, **k: asked.append(a) or []), stub(auth, _left={"http://node": (0, time.monotonic())}), \
                    stub(server.Handler, index=lambda self, name, *a: asked.append(name) or ([], False, 0)), \
                    stub(server, NODES={"main": "http://node", "test": ""}, visitors=server.Bucket()):
                t0 = time.monotonic()
                with self.assertRaises(urllib.error.HTTPError) as e:
                    urllib.request.urlopen(base + OWNER, timeout=5)
                self.assertEqual(e.exception.code, 503)
                self.assertGreaterEqual(int(e.exception.headers["Retry-After"]), 1)
                self.assertLess(time.monotonic() - t0, 1)
                self.assertEqual(asked, [])
            # a long look holds the node's line (2026-12-07): a look that would not fit is refused at once and its
            # requests go back, with no room for even one request the index is not read, and a look on another node
            # is answered at once all the same
            four = [{"pkg": f"gno.land/r/t/p{i}", "shape": "grc20", "ref": "", "spender": POOL, "rtype": "int64", "amount": "1"}
                    for i in range(4)]
            line = auth.line("http://node")
            for ahead, read in ((22, ["candidates"]), (30, [])):
                held, asked = line.enter(ahead, time.monotonic() + 60), []
                try:
                    with stub(auth, _left={}), stub(server.Handler, index=lambda self, name, *a: asked.append(name) or (four, False, 0)), \
                            stub(server, NODES={"main": "http://node", "test": ""}, visitors=server.Bucket()):
                        t0 = time.monotonic()
                        with self.assertRaises(urllib.error.HTTPError) as e:
                            urllib.request.urlopen(base + OWNER, timeout=5)
                        self.assertEqual((e.exception.code, int(e.exception.headers["Retry-After"]) >= 13), (503, True))
                        self.assertLess(time.monotonic() - t0, 1)
                        self.assertEqual((asked, auth._left.get("http://node", (auth.NODE_BURST,))[0]), (read, auth.NODE_BURST))
                finally:
                    line.leave(held)
            with stub(chain, sessions=lambda a, node=None, **k: [], evaluate=lambda p, e, node=None, **k: "(slice[(0 int64)] []int64)"), \
                    stub(server, NODES={"main": "http://other", "test": ""}, visitors=server.Bucket()):
                held = line.enter(30, time.monotonic() + 60)
                try:
                    with urllib.request.urlopen(base + OWNER, timeout=5) as r:
                        self.assertEqual(r.status, 200)
                finally:
                    line.leave(held)
        finally:
            srv.shutdown()
            srv.server_close()




if __name__ == "__main__":
    unittest.main()
