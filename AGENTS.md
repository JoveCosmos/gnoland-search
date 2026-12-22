# AGENTS.md

How the search fits together, the rules that keep it correct, and the traps already hit.
Update this file in the same commit as any change that adds a rule, a moving part or a trap.

## Moving parts

```
gno.land node (GNOSEARCH_NODE)  --ABCI, paced--> crawl.py --put_realm--> GNOSEARCH_DB, GNOSEARCH_DB_TEST
tx indexer (INDEXER_RO_URL)     --psql, ro-----> indexer.py                 |      (SQLite, FTS5)
                                                                                         v
browser, other apps <-- web/ (index.html, app.js, api.html) <-- server.py (/api/search, /api/page, /api/stats)
Auth page (auth.html, auth.js) <-- /api/auth <-- auth.py: approvals from the index, checked live on the node,
                                                and the session keys, live; the person's wallet signs revokes
```

Three crawls (`crawl follow`, always on, `crawl recheck`, hourly, and `crawl full`, daily) per network, each with its
own `GNOSEARCH_DB`, `GNOSEARCH_NODE`, `GNOSEARCH_CHAIN`; one web server reads both (`GNOSEARCH_DB` and `GNOSEARCH_DB_TEST`; `?net=test` on every API route).

Entry kinds (`pages.kind`): `realm` (a rendered page, live from the node when read), `pkg` (a package:
readme, doc comments and source), `code` (a realm's source, url `...$source`), `user` (an account:
names, activity, most used realms, url `user:g1...`). Transactions are not pages: table `tx`, found
by hash prefix (`store.find_tx`), shown from `store.page("tx:...")`.

- `gnosearch/chain.py`: ABCI queries (`vm/qpaths`, `vm/qrender`, `vm/qfuncs`) and `/status`. Every
  request in a process to one node waits `GNOSEARCH_NODE_GAP` (0.5 s) after the previous one, one at a time;
  the web server's live reads wait at most `LIVE_WAIT` for that turn and `LIVE_TIMEOUT` for the answer, then
  the page comes from the index, or is "busy" (503) when the index lacks it: 404 only when the node itself said there is
  no such page. A live answer, or that a page ran out of time, is kept 20 times as long as the node took for it (3 s at
  least), and one visitor's live reads go one at a time and get a tenth of the node's time (`server.Kept`, `NODE_SHARE`).
  `paths()` asks for `PATHS_MAX` (the node's most) and fails on a list that long, which may be cut. An answer longer
  than `ANSWER_MAX` bytes is a failed request, and the node's own time limit for a query a timeout (2026-12-07).
- `gnosearch/indexer.py`: chain history. `touched_since(h)` tells follow which realms and packages changed,
  reading by transaction height (`gno_tx` has a height index, `gno_tx_msg` has none);
  `usage(lo, hi)` gives calls, users and last use per realm for the last ~30 days; `accounts()`,
  `names()` (usernames from `r/sys/namereg/v0` Register, validator names from `r/gnops/valopers`
  Register) and `txs(lo, hi)` feed the account and transaction entries.
- `gnosearch/crawl.py`: three crawls, each sequential and paced (2026-12-08):
  - `follow` (always on) renders again every realm a block calls or deploys, within a block or two, noting before it
    renders that it took a call to it (`realms.call_at`, which stands when that render fails), reads the source of new
    deploys (realms and packages) and copies new transactions. It keeps its own height (`meta.follow_height`).
  - `recheck` (hourly) renders the self-changing set, the realms that changed on their own within `SELF_DAYS` (7,
    `realms.self_at`), once their last turn is `SELF_EVERY` (4 h) old, the oldest first; then a discovery slice of the
    others, the longest since their turn first (`plan`): the realm count / `ROUND` (168) a run, at least `DISCOVER_MIN`,
    and every one whose turn is `LATE` (6 days) old, so each realm is looked at within a week and one that starts
    changing on its own is found. It renders for `GNOSEARCH_RECHECK_BUDGET` seconds (`RECHECK_BUDGET`, 600), checked
    between realms; the rest waits an hour. A realm whose markdown it found changed (`put_realm` returns 2) changed on
    its own (`learn`) when it had a render before, follow took no call to it after that render, and the indexer lists
    no call to it above follow's height (one follow has not taken yet); then `self_at` and `self_n` are noted. Full
    learns the same way from what it renders. Its work grows with the realms that change on their own (they show the
    time or read other realms), not with the chain.
  - `full` (daily, off-peak) drops what the node no longer lists, renders only the realms missing from the index or
    whose last render failed (`unrendered`), reads source not read yet (at most `FILE_BUDGET` files a run; deployed
    code never changes, so each package is read once), rebuilds accounts, tokens and approvals, copies new
    transactions and refreshes the signals, inbound votes from the stored pages of every live realm (`crawl.inbound`).
  For a health check, follow writes `meta.follow_at` (its last good step) and `follow_behind` (blocks between the
  indexer's newest transaction and the index) once a minute, full writes `full_at` when it finishes, and recheck
  writes `recheck_at` when it finishes, what it did (`recheck_due`, `recheck_found`, `recheck_left` and more) and
  `recheck_oldest`, the oldest turn of any live realm: a budget that no longer keeps up shows as that growing old.
- `gnosearch/store.py`: the index. `pages` holds each page with its kind, `fts` the full-text
  index, `realms` one row of signals per entry (users, inbound, calls, imports, last_height,
  code_done) and a realm's render times (crawled_at, failed_at, call_at, self_at), `imports` who imports whom,
  `tx` transactions, `meta` the indexed heights (`height`, `tx_height`, `follow_height`).
- `gnosearch/auth.py` (2026-12-05): what can act for a wallet, for `GET /api/auth?addr=` and the Auth page
  (`/tools/auth`, linked from the Tools menu). Session keys come live from the node (`auth/accounts/<addr>/sessions`,
  one query). Token approvals come from the index (`approvals`: what each owner last approved, folded from
  `indexer.approvals` by `store.put_approvals` in follow and full), and each is checked live against the token, one
  `vm/qeval` per package for all of a wallet's spenders there (`[]int64{Allowance(..), ..}`); only those that still
  hold are returned. Spenders are named by realm path (`pkg_addr` derives a realm's address as the chain does) or
  username (`auth.who`), never by a validator's name, which is free words anyone may register. Nothing on the server
  signs or sends: the page builds the revoke messages and the wallet signs them.
- `gnosearch/pool.py` (2026-12-06): the web server's index reads (`pool.CALLS`: search, page, importers, stats
  and the Auth page's candidates) run in `GNOSEARCH_WORKERS` worker processes, each keeping its own index
  connections, so that many run at once on as many cores. The server keeps the rest: rate limits, node reads,
  the query log, MCP. A free worker goes to the waiting visitor that holds the fewest, then to the one served
  longest ago (`Turns`), so one visitor may use every worker while nobody else asks and anyone else is next in
  line. A request waits at most `WAIT` for a worker, then gets 503; a worker that dies or does not answer within
  `CALL_TIMEOUT` is replaced. A new index read goes into `CALLS` and is called through `Handler.index`. Workers
  are spawned, not forked: a test that stubs a `store` function changes only its own process, never a worker.
- `mcp/gnoland_search_mcp.py`: the MCP server for agents (Gnosh or any MCP client), one
  standalone stdlib file over stdio that calls the public API (`GNOLAND_SEARCH_URL`); tools
  `search`, `find_package`, `read_page`, `who_imports`, `stats`, `wallet_access`. Read only. Every result starts
  with the untrusted-data notice and is capped (`MAX_TEXT`): chain text may try to instruct the
  agent. Its tools and the API routes change together (`/api/importers`, `kind=` were added for it).
  `wallet_access` (2026-12-08) is Auth's read (`/api/auth`) for agents: Adena's AI agents sign with session keys
  that outlive them (a restarted agent loses its key, the chain keeps the session up to 7 days), so an agent can
  check what it left open and ask the owner to revoke at `SITE/tools/auth` (`mcp.SITE`, the server's public
  address). It runs under `/api/auth`'s own per-visitor limits, never anything that signs.
  In every list chain text stands on one line, a result's title and text in quotes it cannot close, so nothing in a
  package can pass for one more result (`line`, `quoted`, 2026-12-22).
  The server also answers MCP at `POST /mcp` (no sessions: one request, one answer; GET is 405), loading
  this same file, so the two never differ. Its tools call the API on 127.0.0.1 naming the visitor, so each
  agent has its own rate limits; a foreign `Origin` is refused (a web page may not drive an agent's tools).
  Tested in `tests/test_mcp.py` and the smoke check; checked against Gnosh's own client by command and by URL.
- `web/`: the search page and the developers page (`api.html`: two copy-ready examples, for apps and
  for agents, filled with the site's own address by `api.js` so the repository names none, then a folded
  full reference; it documents the same routes as `server.py`: change both together). `base.css` holds the tokens both use; `theme.js` (a classic
  script in head, so no flash) applies the day/night choice. The reader turns a page's markdown into HTML with marked
  and cleans it with DOMPurify, unchanged copies in `vendor/` (see the rules). Class prefixes: `sr-` search bar,
  `rs-` results, `rd-` reader, `th-` day/night button, `hint` resting lines, `ad-` API page, `tl-` Tools menu,
  `au-` Auth page. Colours are tokens on `:root`; the dark set is written twice,
  under `prefers-color-scheme` and under `[data-theme="dark"]` (the button's choice, kept in
  localStorage), and both must change together. The public text names gno.land, never a brand.
  Scrollbars are themed once in `base.css` (accent thumb from `--ln`, no arrows) for every page. Chrome ignores
  the `::-webkit-scrollbar` rules on any element that sets `scrollbar-width` or `scrollbar-color`, so no page may
  set either; the standard pair sits behind `@supports` for Firefox only (2026-11-25: a stray `scrollbar-width: thin`
  on the results list had brought back the grey classic bar).

## Indexer dependency

`INDEXER_RO_URL` is a read-only Postgres login (SELECT only, short statement timeout, low
connection limit) to a gno.land transaction indexer. Tables and columns read (also in
`indexer.COLUMNS`, checked by `tests/test_indexer.py`):

- `gno_tx_msg` (a transaction's messages, `msg_index` from 0): `chain_id`, `tx_hash`, `msg_index`, `height`, `success`, `kind` (`call`, `addpkg`,
  `send`, `run`), `pkg_path`, `func`, `caller`, `args` (only `args[1]` of the two name registrations),
  `coins` (what a message sends, chain text like `3540000ugnot`, comma-joined; NULL when nothing)
  and `ugnot` (its ugnot part as numeric)
- `indexer_coverage(chain, 'gno_msg_coins')`: the heights whose coins are recorded
- `gno_tx`: `chain_id`, `hash`, `height`, `tx_index` (orders approvals within a block), `time`, `success`
- `gno_grc20_token` (`token`, `realm`, `name`, `symbol`, `decimals`, `created_height`),
  `gno_grc20_balance` (`token`, `address`, `balance`), `gno_grc20_transfer` (`height`, `token`,
  `from_addr`, `to_addr`, `amount`), and `indexer_coverage(chain, 'gno_grc20')`
- for Auth: `gno_tx_msg` `args[1..3]` of successful `Approve` and `SetApprovalForAll` calls (`indexer.approvals`),
  and every token's `realm`, `name`, `symbol`, `decimals` (`indexer.token_meta`, into `token_meta`)

Rules: read only; batched by height (follow reads at most `FOLLOW_SPAN` blocks per step; usage runs
once a day off-peak); never query it per search request; never write there. The index is fully
rebuildable from the indexer plus a node (`crawl full`, which renders every realm missing from the index).

## Rules that keep it correct

- This repository describes the search and nothing about where or how one instance runs: no hosts,
  paths, ports, logins, machines, neighbours on those machines, or incidents there. Code comments,
  docs and commit messages say what the code does and why in general terms; notes about a particular
  deployment stay with that deployment (2026-11-16). Chain vocabulary (validators, valopers, tokens)
  is fine: it is what the search indexes.

- Chain text is attacker input. It is cleaned (`store.clean`: control and bidi characters
  removed, which also keeps the snippet markers `\x02`/`\x03` unforgeable) and capped at index time
  (`TITLE_MAX`, `BODY_MAX`, `MD_MAX`). In the browser it reaches the page only as text nodes
  (results, highlights built as `mark` elements around text) or through DOMPurify plus `tame()`
  (pages). Never `innerHTML` a chain string.
- Pages never load images or embeds from chain links: CSP `img-src 'self'` (only the site's own icon),
  and `tame()` turns images into links (an image inside a link into its words). External links carry `nofollow noopener
  noreferrer` and always show their real host last, whatever their own words say (2026-12-22): left out only when the
  whole text is that same address in plain letters, cut at the start when long (the end says who owns it), on screen
  also in a `pre` or a table. `dev/pageflow.mjs` holds the ways round it that were found; add new ones there.
- Scripts load from this site only (CSP `script-src 'self'`, 2026-11-25). `web/vendor/` holds marked and DOMPurify
  byte for byte as their npm releases ship them, each with its license; never edit them. The file name carries the
  version, so browsers keep them a year: an upgrade is a new file, its `server.STATIC` line and its script tag,
  changed together (`Scripts` in `tests/test_core.py` checks they match). Before switching, check the new copy
  against the npm registry's integrity hash and compare what the old and new copies make of every indexed page
  (DOMPurify 3.1.6 to 3.5.0 changed only the order of attributes).
- A realm's render times are noted by crawls only (2026-12-08): `crawled_at` when its pages were rendered and saved,
  changed or not; `failed_at` when a scheduled crawl (full, recheck) could not render it, so one that keeps failing
  waits behind the others (its turn is the later of the two), while follow's failures leave it its place in line;
  `call_at` when follow took a call to it, before rendering. Source, tokens and accounts note none: `tokens()` wrote
  `crawled_at` every night, which read as a render.
- A change is a realm's own only when no call explains it (`crawl.learn`): it had a render before, follow took no
  call to it after that render, and the indexer lists none above follow's height, read `SETTLE` seconds after the
  change at the earliest. When the indexer cannot say (unreadable, or follow more than `FOLLOW_SPAN` behind) nothing
  is marked. A wrong mark costs a week of renders every few hours; a call taken for a change of its own would fill
  the set with every busy realm. Follow's renders never mark one, and neither does a realm's first render. Only the
  node's markdown counts (`put_realm` returns 2), and only its words (`store.gist` masks numbers, hashes and the
  plural after a number, so a page printing the block height or "3 hours ago" is not learned from, though its fresh
  numbers are still saved): a change to how the crawler reads a title or text rewrites pages
  that did not change, and would have marked every realm. A change to which pages are read or how they are cut
  (`MAX_PAGES`, `MAX_DEPTH`, `MD_MAX`, `clean`) changes the markdown itself, which the next rechecks would take for
  changes of their own: such a release must keep those first renders from teaching the set.
- Only the node's own answer drops indexed text: a realm whose crawl hits a failed request keeps its
  pages (`FAILS_MAX` failures in a row stop a crawl when the node then does not answer its status either: realms
  that fail on their own, a Render past the node's time limit, must not stop every run), a source read that fails leaves the entry
  unread for a later run, and a full crawl drops no path when more than `DROP_MAX` of them are missing
  from the node's list (`crawl.stale`). Deployed paths never leave the chain (2026-11-25). Deploys parked for a
  package approver (`chain.inert_paths`, the node's `vm/qinertpaths`) are not packages yet: full drops them
  without counting them toward that limit, and renders them as new realms once enabled (2026-12-12).
- Snippets are built only for the results returned (`store._snippets`), after ranking and caps, in Python
  (`store.snippet`), never with FTS5's `snippet()` (see Traps, 2026-12-22).
- The search box reaches SQL only through `fts_query`: word characters only, each word quoted and once,
  at most `WORDS_MAX` words of `WORD_MAX` characters, prefix match only from `PREFIX_MIN` letters.
- Whatever reads chain text runs in time that grows with its length, not its square: anyone can publish 200,000
  characters of whatever is slowest. Tests hold it (`test_no_page_makes_it_slow`, twice).
- Ranking will be gamed, so (2026-11-15):
  - users: a caller counts only if its account is `ESTABLISHED` blocks old and it called realms in
    two or more namespaces; it then weighs `days/ACTIVE_DAYS` (capped at 1) by the days it was
    active (height buckets of `BLOCKS_PER_DAY`). Ranking uses the summed weight (`realms.uweight`);
    cards show the plain count (`realms.users`). Funding source is NOT used: faucets, exchanges and
    treasuries fund thousands of unrelated real people .
  - inbound links and imports count distinct OTHER namespaces, so one owner's farm of realms is one
    vote and an owner's own realms none. Links are read from the stored pages of every live realm, so a realm
    no crawl rendered that day still votes (2026-12-08).
  - raw calls count little; one realm shows at most `PER_REALM` results and one namespace `PER_NS`.
  - what a realm earned is its own page's and its source's (2026-12-22, `store.part_of`): a sub-page, which a stranger
    may have written, ranks with `PART_USE` of its users' weight and no importers or links, and its card shows neither;
    a token of a realm that holds several (a factory, a launchpad) gets nothing from its realm.
  - `crawl.jumps` logs `rank jump:` lines in the full crawl's output when a realm's weight grows 5x in a day: read
    them before trusting a sudden climb.
- A query that is a known package path (with or without `https://`, `gno.land`, a leading or
  trailing slash, a `:sub-page` or `$source`) returns that exact page first, then up to `OWN_PAGES`
  of the entry's own pages and its source, then up to `CHILDREN` sub-paths by use (`store.find_path`),
  then the text results without repeats (2026-11-15). Tested in `ExactPath`.
- Tokens (2026-11-15): one `token` page per GRC20 token (`token:<token id>`), grouped under its
  realm so it shares the realm's signals and caps. Supply is the sum of balances; holders and top
  holders are shown, never ranked (dust airdrops are cheap). Transfers over the usage window show
  only when `gno_grc20` coverage spans it. A query that is exactly a token's symbol or name puts
  that token first (`store.find_token`): the most used one of that name with a realm of its own, holders breaking a
  tie; names are free, so any other is left to the text results (2026-12-22). Amounts are exact (`store.amount`, Decimal) with the
  token's own decimals: wugnot has 0, so 1 wugnot is 1 ugnot, as the chain defines it.
- Auth (2026-12-05):
  - A package's approvals are kept only in a shape the search can read and undo (`store.shape_of`, from the
    package's own signatures, asked once per package and function into `approve_api`): `grc20` (`Approve(spender,
    amount)` with `Allowance(owner, spender)`), `factory` (`Approve(key, spender, amount)` with `Allowance(key,
    owner, spender)`, the key a symbol or an id) and `operator` (`SetApprovalForAll(operator, bool)` with
    `IsApprovedForAll(owner, operator)`). Types decide; names only turn away a read with the owner and spender swapped.
    A change to these rules bumps `store.APPROVE_RULES`, and the next fold asks again what they had turned away.
    Other `Approve` functions approve claims, tasks or members (the testnet has dozens); a GRC721 approval of one
    token has no undo (the ledger refuses an empty address and clears it when the token moves), so neither is listed.
  - follow folds new approvals after each step's transactions (`crawl.approvals`, its own `meta.approvals_height`);
    a failed fold is logged ("approvals error") and tried again next step, and never holds follow's own height, nor
    stops the full crawl before its signals and `full_at` (2026-12-07: full let it through, after crawling everything).
  - The last call per (owner, token, spender) stands; one that approves 0 or false removes the row. An index row is a
    candidate, never an answer: the page shows only what the live check says still holds, and a package whose check
    fails is shown as "not checked", never dropped.
  - Every value that reaches a `vm/qeval` expression was checked when stored: addresses by shape, factory symbols by
    `store.SYMBOL`. Chain text reaches the page as text nodes only (auth.js builds every row with `textContent`).
  - Revoking: one session key is `/auth.m_revoke_session` (the key as the chain's Any wants it: the PubKey message,
    `0x0a`, length, key bytes, in base64, byte for byte what the wallet's own revoke builds), Revoke all takes every
    session back with one `/auth.m_revoke_all_sessions` (even when one is listed: unlike a revoke of one key it cannot
    fail on a key already gone, which would refuse the whole transaction), in a transaction of its own that goes first
    (2026-12-22: a token's code may refuse its part, and one frozen token kept every key alive), and so does the Revoke of a key the list
    cannot name: every session the node lists is shown, and one whose key that message cannot name (`auth.ONE_KEY`,
    a multisig key) has `key` null and a button that says "Revoke all keys"; an approval is the token's own call
    with 0 or false. At most `PER_TX` (12) messages a transaction; each is one check in the wallet. The page sends no
    gas (the wallet estimates it) and always `commit: true`, so the wallet answers after the block has run it.
  - The count is what can act now: an expired session key is listed (the chain keeps it until it is revoked) but not
    counted. A session's spend limit counts the chain's own coins only, so a key that may call realms or run code says
    "no token limit". A token whose decimals are unknown (`decimals` null) shows its amount in base units.
  - Which approvals there are comes from the index, so the answer says how far they were read (`approvals_height`) and
    `approvals_late` when that is more than `auth.LATE_BLOCKS` behind the node's block: the page and `wallet_access`
    then never say all clear (2026-12-22).
  - A row's line starts with what must not be cut: a key's end date, then its limit. Its title has all of it.
  - A row is gone only when the wallet says the transaction ran (a height, no error); then the list is read again,
    and a row the chain confirmed gone stays off for `SETTLE_MS` while a read still lists it (the node this site reads
    may be a block behind the wallet's), with another read after `SETTLE_RECHECK_MS`. After a cancel or a failure the
    list is read again too. A failure is said in the page's own words from the wallet library's error kind, never the
    chain's log: a realm writes its own panic text.
  - `/api/auth` reads the index in a turn like the other routes, then asks the node outside it (each look is a few
    paced node requests); its own rate limit is one look every five seconds per visitor. All visitors' looks share
    one budget per node (2026-12-07: `auth.NODE_PER_SEC` requests a second, bursts of `auth.NODE_BURST`, two whole
    looks): a look is charged its requests (`auth.cost`: the session list and one a package asked), then waits in its
    node's line (`auth.Line`: one look at a time per node, in the order they came, so one network never waits on the
    other). A look has `auth.BUDGET` from its request, its wait in line included: it gets 503 with Retry-After at
    once when the budget is spent or the looks ahead would take its time (before its index read, `auth.room`, when not
    even a one-request look fits), gives up waiting when only one request's time is left (its requests go back either
    way), and every node request gets at most what is left of it, within
    `auth.NODE_WAIT` for the node's turn and `auth.NODE_TIMEOUT` for the answer: a package not answered in time is
    "not checked", a sessions list not answered fails the look with 503 (never half of what can act). The Tools menu
    and the page go wherever Adena is: a computer (a touch laptop too) gets both, a phone or tablet (told by its
    user agent, `phoneOrTablet` in app.js and auth.js) gets one line and no menu unless `window.adena` turns up there.
- Accounts: the index holds active accounts (those that sent a transaction; `stats.users`, shown as
  "active accounts"). Most addresses exist only from genesis balances (3,262,486 on mainnet), so any
  full `g1` address searched is the first result (`store.find_user`), even if unindexed: that card says nothing about
  what the account did (`txs` null), since one that began after the last crawl is not in the index either (2026-12-22).
  An account page reads its
  balance, vesting and signed count live from the node (`chain.account`, `store.account_md`) under
  the live-render cap (2026-11-15).
- A new indexed field must be added to the schema (`SCHEMA` and `ADDED`, so existing files gain
  it), the extractor (`crawl.py`), the ranker (`store.search`) and the result card (`app.js`
  `meta()` plus the `.rs-card` rows) together. A new kind also needs `KIND_WEIGHT` and, if it is
  not rendered live, `store.page` and `server.INDEX_URL`.
- Packages rank by distinct importers, so one package importing another a hundred times is one
  vote; source is also only counted for paths the node lists.
- Paging (2026-11-17): `store.search(..., offset)` returns a slice of one ranking (`_ranked`) and
  `more`; pages join without gaps or repeats because ranking and caps are deterministic and applied in
  order, at most `MAX_RESULTS` (100) deep. The app's "More results" link appends the next 20 below.
- The resting screen has three lines: what is indexed, the network switch, and links to the API page, its
  agent (MCP) section and the source repository (2026-11-17).
- The count line is empty when the box is empty (2026-11-15); the network and block show
  only beside results, and the resting hint carries the network switch.
- Public text says gno.land and never a brand name (2026-11-15).
- Coins are read only inside `indexer_coverage(..., 'gno_msg_coins')`: outside it a NULL means "not
  recorded yet", never "sent nothing". GNOT in per realm is shown only when coverage spans the whole
  usage window; a transaction's amount only when its height is inside coverage (`meta.coins_lo/hi`).
  Only successful calls count. Sums are Python ints and leave the server as decimal strings
  (`store.gnot`), never JSON numbers: they can pass 2^53. GNOT in is shown, not ranked: money sent
  to a realm can be sent back by the same hand.
- What a transaction did is all of its messages (2026-12-22): one in 18 has several, and a swap from GNOT is Approve,
  Deposit, Swap, whose first sends nothing. `tx` keeps the first, `tx_msgs` those with several (how many, the coins
  summed over all, the first `MSGS_MAX` as JSON; a table of its own, so older code can still write to the same file).
  `crawl.messages` reads them by its own height (`meta.msgs_height`), in follow `MSG_READS` reads a step, so an index
  without them catches up by itself in a few dozen steps. Above that height nobody knows whether a transaction has more
  messages than its first, so its page says nothing about what was sent.
- The result card is one fixed shape (title, path, two snippet lines, meta; 128 px). The count
  line and list are laid out from the first paint. Fix shape problems on `.rs-card`, never per card.
- `GNOSEARCH_DB` has no default. Every entry point (services, dev scripts, tests) sets it.
- Text: no middle dot separator and no long dash anywhere; grep before every commit.

## Working

- Before a commit: `python3 -m unittest discover -s tests`, `tests/smoke.sh <base url>`, and after
  layout changes `node --experimental-websocket dev/shot.mjs --url <base url>` (phone 390x844,
  320x640, landscape, tablet, desktop, light and dark; it fails loudly if the bar, count line or
  list move) and look at the shots. After Auth changes, `node --experimental-websocket dev/authshot.mjs --url <base url>`:
  every state at 1280, 1440, 1920 and a narrow window, both themes, the phone line, the Tools menu, and the exact
  messages handed to a stand-in wallet for one revoke and for Revoke all (no real wallet or transaction is involved;
  the first real revoke is a person's, with their own wallet), and `node --experimental-websocket dev/authflow.mjs
  --url <base url>`: the revoke flows against a stand-in that answers as Adena does (every message kind exactly,
  Revoke all with the keys first and approvals 12 a transaction, cancel, a refused or unconfirmed transaction, a wallet that stops answering,
  another network or account mid-run, a busy API, a node a block behind, hostile chain text, the keyboard). Give
  both `--port` when other runs share the machine. After changes to the search box or to what opens and closes a page,
  `node --experimental-websocket dev/boxflow.mjs --url <base url>`: Enter before a slow answer, typing on after a page.
  After changes to how a page's links or the start screen's lines are shown, `dev/pageflow.mjs` the same way.

## Traps

- 2026-12-08: a full crawl rendered every realm every night, so it took as long as the chain was big: 53 minutes for
  the testnet's 2,175 realms on 2026-12-05, 2.5 times as many as two weeks before (11 for mainnet's 475), and the
  testnet had 2,763 three days later. Most of it was wasted: follow renders a realm within a block or two of a call,
  so the nightly render matters only for pages that change with no call to their realm. Measured on the indexes that
  day (a page last rewritten at a nightly crawl's time is one follow never saw change): on the testnet 19 realms on
  the 2026-12-05 night and 262 on the 2026-12-06 night, of 2,763; on mainnet 47 of 475 on the 2026-12-07 night.
  Nearly all show the time ("3 hours ago", advent calendars that open a door by date) or read other realms
  (dashboards). The source cannot tell them (half of all realms mention `time.Now`, mostly in transactions), so the
  index learns them: `recheck` renders the realms that changed on their own every few hours and a slice of the
  others, so that each is looked at within a week, and full renders only what is missing or failed. A rotation that
  rendered every realm in turn over a few nights within a budget was built first and dropped: a few nights is too
  long for a page to be off. The first index file to gain the columns seeds the set from that history
  (`store.seed_self`): one crawl stamped every page it rewrote with one time, and follow rewrites a few realms a step,
  so a time shared by `SEED_BATCH` or more realms within `SEED_DAYS` is a full crawl's, and its realms changed with no
  call (on the indexes of 2026-12-08: 393 testnet realms, 47 on mainnet). Crawls stamp each realm's own render time
  now, so the seed works only on an index from before. A first recheck of the seeded testnet set rendered 91 realms
  in 300 s, about 3.3 s each (such realms have many pages), and 53 had changed on their own: pages that print the
  block height, a token page counting accounts that calls to other realms add.
- 2026-12-08: most of those were numbers only, which a search does not need fresh: changes now count by words
  (`store.gist`), and seeds are guesses (`self_n` 0) that a realm's first recheck confirms or clears
  (`store.unseed`). Rechecked on a fresh testnet copy: 87 seeds rendered in 305 s, 16 changed their words (daily
  pages, payment streams and vesting, task boards), 71 were cleared. At that rate the 399 seeds settle to about 75
  realms within a day, a couple of minutes of renders an hour.
- 2026-12-08: what full and recheck needed besides: inbound votes come from the stored pages (crawl() had counted
  them from its own renders, and on the same pages the two agree, `Nightly` in `tests/test_core.py`: the links are
  read from the render as cleaned and cut to `MD_MAX`, which is the text stored); `tokens()` wrote
  `realms.crawled_at` every night through `put_realm`, which read as a render, so only rendered pages note one; a
  full crawl renders the failed realms together, where `FAILS_MAX` of them failing on their own would stop every
  run, so the crawl stops only when the node does not answer its status either; and full writes `meta.height` (the
  node's) at its end, so a follow that started again from it skipped the calls in between, which no nightly render
  covers any more: follow keeps `follow_height`.
- 2026-12-06: the web server ran its index reads as threads, each opening its own SQLite connections, under a CPU
  limit of half a core: at most 19 searches a second, a person typing waited 4 s behind one heavy user, and 300
  searches at once took up to a minute. More room alone was not the answer: given 8 cores the threads used about 4
  (SQLite runs outside the GIL, the rest of a search does not) for 107 a second, and 8 threads did worse than 4
  (89 a second, 422 MB). Worker processes that keep their connections answer about 580 a second on 8 cores (a
  third of the threads' cost per search: a fresh connection reads the schema and starts with a cold cache), the
  person typing in 13 ms, all in about 250 MB (`pool.py`). Python's listen queue of 5 also made a burst wait for
  the kernel's one-second retry (`server.Server`).
- 2026-12-05: session keys are invisible to the indexer: their messages (`/auth.m_create_session` and the revokes)
  arrive in `gno_tx.msg_types` as `UnexpectedMessage` with no `gno_tx_msg` row, so they are read live from the node.
  Expired ones stay listed by the node until revoked.
- 2026-12-05: several reads in one `vm/qeval` are one composite literal (`[]int64{Allowance(a, b), Allowance(a, c)}`);
  a function with two results (`GetApproved` returns an error too) cannot go into one, and one panic fails the whole
  literal (a factory symbol that does not exist), which is why a failed check marks its package's rows, not all.
- 2026-12-05: headless Chrome at a desktop size reports `(hover: none)`, which hid the Tools menu in the shots; real
  desktops say `hover`, but the menu and the Auth page now hide on `(pointer: coarse)` alone. A body class named like
  a component (`au-phone` on both) hid the whole page on phones: the body's flag is `au-touch`.
- 2026-12-08: the Auth page and `wallet_access` say the block a look ended at ("LIVE #1,716,969", "Checked at block
  1,716,969"), not a time: the chain's own measure, the same on every screen. `/api/auth` carries `height`, which
  `auth.answer` asks the node for after its reads (`chain.height(node=...)`), because an abci query's own answer says
  Height 0 on gno. No answer leaves `height` null, and the page falls back to the time.
- 2026-12-08: `(pointer: coarse)` also turned touch laptops away (a 2-in-1 without its keyboard, a touch-only
  screen), where Adena runs fine. Now Adena present wins, then the user agent decides (Android, iPhone, iPad, "Mobi",
  or a Mac with touch points, which is an iPad asking for the desktop site); the body flag is `au-hand`. The CSS still
  hides the menu on a coarse pointer until app.js marks it `.ok` or `.off`, so a phone never flashes it. The browser
  checks (shot, authshot, authflow) give phone sizes a phone user agent, or they would read as touch laptops.
- 2026-12-05: the Auth reads first used the crawler's defaults (`chain.abci`: no limit on the wait for the
  node's turn, 20 s an answer), so a slow node held one look for minutes over up to 13 requests, and one timed-out
  package failed the whole look. A web request that asks the node passes its own wait and timeout, always.
- 2026-12-05: a node that stops answering held the web server three ways: every live read waited its 20 s
  timeout in one queue for the whole process (the other network's pages too), and each waiting page held one
  of the `WORKERS` turns, so four of them stopped every search. Now each node has its own queue, a live read
  gives up after `LIVE_WAIT` + `LIVE_TIMEOUT` and serves the indexed copy, and `/api/page` takes a turn only
  around its index read (`tests/test_core.py` `Nodes`). A search the visitor typed over closes its connection
  before the answer; that is not an error (it filled the web log with broken pipes).
- 2026-12-05: `find_token` matched titles with LIKE, which reads `%` and `_` in the box as wildcards, so "%" put
  five unrelated tokens first as exact matches and "g_s" put GNS first. Search text in a LIKE is escaped
  (`escape '\'`); `find_path` escapes its sub-path pattern the same way.
- 2026-11-30: every request gets its own thread (`ThreadingHTTPServer`) with its own SQLite connections and
  needs about 28 MB at its peak, and glibc keeps what each thread's arena freed, so memory only grew: five
  days of light traffic left the server holding 446 MB, and 16 requests at once held 470 MB for good while
  answering fewer searches a second than one at a time. Now at most `WORKERS` (4) requests read the index
  at once and the rest wait their turn, up to `WAIT` seconds, then get 503 with Retry-After. Run the server
  with `MALLOC_ARENA_MAX=2` so freed memory is reused instead of kept per thread.
- 2026-11-25: `vm/qpaths` answers at most 1,000 paths unless the query path asks (`vm/qpaths?limit=N`, at
  most 10,000, no paging). The crawl took the first 1,000 as the whole chain and would have dropped every
  testnet realm past them; the testnet had 929.
- 2026-11-25: a source read that failed marked the entry read, so a deploy that was not readable yet
  (parked until approved) never got its source: 8 gnoswap realms on mainnet, 64 on testnet. Full now
  re-reads entries marked read without a source page (`store.reread_missing_source`).
- 2026-11-25: follow moved only to the last transaction it saw, so a span of `FOLLOW_SPAN` blocks with no
  transaction stopped it for good (the testnet had eleven); `touched_since` now steps to the block
  before the next transaction. It also polled `gno_tx_msg` by height, which has no height index: a
  full table scan every few seconds per network. Read windows by `gno_tx` height and join.
- 2026-11-25: `snippet()` in the ranking query ran for every match before `limit`, so "the" cost half a
  second to a second; ranking now reads bm25 only and `_snippets` builds the few that are shown.
- 2026-11-25: a crawl that hit a timeout saved what it had, so one node hiccup emptied a realm's pages.

- 2026-11-17: `.hint > span + span` (the second resting line's flex row) also matched the new third
  line and spread "API, MCP, GitHub" apart; the third line has its own `.hint > .hint-links` rule.

- 2026-11-16: the resting lines overflowed 360-375px phones with an ellipsis; they now scale one size
  together (`--hint-size`), and dev/shot.mjs fails on any cut text there, with 375 and 360 wide phones added.
- 2026-12-22: they were cut again at 375px and below once the counts passed 1,000: the size was worked out for a fixed
  number of characters. It now follows the text's own length (`--hint-chars`), and dev/pageflow.mjs checks 320 to 414 px
  with counts ten times and more today's. dev/shot.mjs had seen it and still exited 0; it exits 1 now on anything it finds.
- 2026-11-16: `find_token` ran on every search with no index on `pages.kind` (13 ms a search, enough to
  stop the serial rate-limit smoke test tripping); index `pages_kind`, and the smoke test now fires in parallel.

- 2026-11-15: a token id is `<realm>.<SYMBOL>.<serial>` and `gno.land` has a dot of its own, so the
  realm is everything but the last two dot parts, never the part before the first dot.

- 2026-11-15: a reload keeps `history.state`; the app replaces it with null on load, or back would
  land on a stale results entry. Navigation (start, results, page) lives in the history: no Close button.

- 2026-11-15: coins coverage from genesis has lo = 0, which a truthiness check read as "no
  coverage" and hid every amount; compare with None.
- 2026-11-15: an owners' directory realm (title, description, keywords) was built and dropped
  : keywords are spam bait, and the one thing a realm adds, proof of who wrote a listing, an
  off-chain signed message gives too. Search reads only what the chain itself records; no owner-written
  text, no keywords, no realm of our own.
- 2026-11-15: the day/night button sits in the corner, and the open bar (min(680px, 100vw - 32px),
  centred) reaches it below 820px wide; the shots now include a 768px tablet.
- Crawl one request at a time, paced (`GNOSEARCH_NODE_GAP`), so a crawl never crowds the node it
  reads from.
- 2026-11-15: the gno tx-indexer's GraphQL answers at most 10,000 elements per query and has no `le`
  filter. No longer used; history comes from the Postgres indexer.
- 2026-11-15: `curl -I` sends HEAD, which the server does not answer (501); check headers with GET.
- 2026-11-15: clearing the box left the block number under it; `clear()` must empty every field of the count line, and dev/shot.mjs now fails if anything is left.
- 2026-11-15: in systemd an `EnvironmentFile` overrides `-E`; scripts set every path themselves and
  print them.
- 2026-12-07: `auth.session_rows` left out every session whose key was not secp256k1 or ed25519, but the chain takes
  any key it knows as a session key, a multisig one too, and such a key signs for the wallet: a wallet whose only
  session had one read as all clear. Every listed session is shown now (`key` null when a revoke of one cannot name
  it), and an entry that is not a session account fails the look like a list that was not read.
- 2026-12-07: the node stops a query that runs past its own wall-clock limit (by default 2 ns per unit of query gas,
  6 s) and answers with the error `/std.QueryTimeoutError`, which depends on how busy it is. It read as the node's
  answer (`QueryError`): a token's package met during a busy moment was stored as having no approvals for good, and a
  realm whose Render ran out of time was saved as a realm without a page. `chain.abci` raises `TimeoutError` for it.
- 2026-12-07: in Python's `re`, `$` also matches before a final newline, so `store.ADDR` and `store.SYMBOL` let chain
  input ending in one into the approvals table and on into the Auth check's expression (a broken literal fails the
  whole package's batch), and `auth.valid_addr` raised on it. A pattern that guards stored or embedded chain input
  ends with `\Z` or is used with `re.fullmatch`.
- 2026-12-07: the chain asks for integer arguments in canonical form only since v1.8 (2026-11-07); before, `+100` was
  an approval of 100 and `-0` a revoke, and the approvals are folded from genesis. The fold took only bare digits, so
  an approval written `+100` was never listed while it stood. Read history the way the chain read it at the time.
- 2026-12-07: `auth.who` named an account spender by its page's title, which falls back to a validator's name: free
  words (`r/gnops/valopers` takes up to 32 letters, digits, spaces, `_` and `-`) that any account may register,
  so an account holding an approval could read as "GnoSwap Router". Only a realm's path or a registry username names
  a spender now; anything else shows as its address.
- 2026-12-07: the node cuts every vm answer at 1 MiB, but not an account's session list, which only the transactions
  that made it bound (16 sessions, each up to 1 MB of allowed paths): `chain._get` read whatever came, whole, into
  the web server for one look. It reads at most `chain.ANSWER_MAX` now.
- 2026-12-07: `shape_of` required the read's parameter names word for word (`owner`, `spender`, `symbol`), so seven
  testnet tUSD tokens (`Allowance(o, spender)`), ALE (`Allowance(ownerAddr, spender)`) and a launchpad keyed by `id`
  were stored as "not a token" for good, and standing allowances there (10,000 tUSD, 9.6 ALE) never showed. Reads
  are positional: types decide, names only refuse a swapped order. `approve_api` keeps a decision forever, so a
  rules change must bump `APPROVE_RULES`, which forgets the refusals and folds every call again (a superset: on the
  testnet 25 rows more in exactly those packages, on mainnet the same 2,116 rows).
- 2026-12-07: a session's `spend_used` stays as it was when its `spend_period` runs out; the chain counts nothing
  spent from `spend_reset + spend_period` on, until the session spends again. The page showed a live session as a
  third spent (3,343 of 10,000 GNOT a month) when it could spend all of it; `session_rows` now reads `spend_reset`.
- 2026-12-07: some wallets approve their own address (2 on mainnet, 3 on the testnet), and the page counted that as
  something that can act for them; nothing else can use such an allowance, so `approvals_of` leaves it out.
- 2026-12-07: Auth had two slots for both networks together, and a look's wait for one (up to 10 s) came before
  its 15 s budget: under a crowd (120 looks from 30 visitors) most looks got 503 only after waiting 10 s, the
  served ones took about 25 s, and mainnet looks holding both slots left the testnet's node unasked. Each node has
  its own line now (`auth.Line`), one look at a time in order, inside the look's budget from its request.
- 2026-12-07: `auth.candidates` gave decimals 0 to a token it could not tell (not in the indexer's token list, or one
  of several in its realm): the `bubble` realm's token has 6 and is not in that list, so 21 mainnet approvals would
  have shown amounts a million times too large. Such a token's decimals are null and its amounts base units.
- 2026-12-07: Adena's DoContract sends with the node's sync call unless the request says `commit: true` (every release
  from v1.20 to v1.23.1), so its success meant only that a node had queued the transaction, before any block ran it.
  The page called that revoked, folded the rows and read the list again 0.9 s later, often before the block, and the
  row came back. Now it sends `commit: true`, takes a row as gone only with a height, and keeps it off while a read
  lags (`SETTLE_MS`). The stand-ins in dev/ answer the way the wallet does, so a missing `commit` fails them.
- 2026-12-07: a disabled button hands the keyboard's focus back to the page's start: the Revoke buttons were disabled
  during a run and the list was rebuilt after it, so a keyboard or screen reader user lost their place twice. Busy is
  `aria-disabled` now, and a redraw puts the focus on the same Revoke or on the one that took its place.
- 2026-12-07: a failed transaction's log reads `msg:0,success:false,log:--= Error =--` with the realm's own panic text
  further in, and the page showed its first line. It now says why in its own words (out of gas, the fee, a key already
  gone, cancelled) from the wallet library's error kind, never from the log.
- 2026-12-07: a computer window under about 720 px wide (snapped to part of a screen) put the wallet chips over the
  Auth title, and under 480 px "Search gno.land" wrapped beneath them; the title gives way first, then the network
  chip, and dev/authshot.mjs checks 640 and 420 for parts of the top bar covering each other.
- 2026-12-07: the chain matches a session's allowed path by whole segments, so `vm/exec:gno.land` reaches every realm;
  the page said "Calls gno.land". And `p.get("net") in NETS` let `constructor` through as a network from a link: own
  keys only (`Object.hasOwn`).
- 2026-12-12: both chains park every deploy until a package approver enables it (the "inert" code submission
  policy). Follow indexes a deploy from its transaction, but `vm/qpaths` lists only enabled packages, so a day of
  hackathon deploys to mainnet left 102 of 915 indexed paths missing from the node's list, and full refused to run.
  `vm/qinertpaths` lists the parked ones; `crawl.stale` no longer counts them.
- 2026-12-22 (an audit of the whole search):
  - FTS5's `snippet()` weighs every match on a page against every other, so its time grows with their square, times the
    square of the words asked. "b" typed eight times took 4 s, and at five of those a second everybody else's median went
    from 25 to 250 ms; three pages of one word repeated took that word to 4 s, eight took it off the search. Words are
    asked once now and `store.snippet` reads a page once: 30 ms, and 14 ms with twenty such pages.
  - `\[[^\]]*\]\(` on a page of "[" reads to its end from every one: 200,000 of them held a crawl for minutes, no page of
    that network was renewed meanwhile, and a restart began with the same realm. `crawl.unlink` and `upto` read marks in
    one pass; on all 35,617 stored pages and 60,000 random texts they answer what the patterns did.
  - Every match for a token's exact name went first, in storage order, and a token page rewritten at night moved back:
    six copies from a public factory hid the token people use.
  - A search that failed for everyone wrote nothing and alerted nobody. Failures are in the server's log now (`pool.note`,
    the kind and the place, once a minute, never the search).
  - Enter opened the first result of the search before when the answer was still on its way, which 150 ms of distance is
    enough for, and the caret stayed in the box, so what was typed next was searched behind the open page.
  - The Auth page's tests read `textContent`, which is never cut, so an end date nobody could see passed them. A check of
    what a person can read measures what is drawn.
  - Nothing remembered that a page had run out of time, so one visitor opening one slow page every second held the node's
    turn: others got 1 of 8 pages live, and sub-pages the index lacks read "No page at this address". See `server.Kept`.
