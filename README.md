# Search gno.land

A search engine for gno.land, mainnet and testnet: every realm page, package and its source, account
and transaction, ranked by how the chain is really used. Results arrive as you type, pages open in
place, and there is a free open API. How it works and the rules that keep it correct: AGENTS.md.

## Layout

```
gnosearch/     crawler, index, indexer reader, HTTP server (Python 3, standard library only)
web/           the app (index.html, app.js), the API page (api.html), the Auth tool (auth.html, auth.js),
               shared base.css and theme.js
web/vendor/    marked and DOMPurify, unchanged copies under their own licenses
tests/         unit tests (python3 -m unittest discover -s tests) and smoke.sh for a running site
dev/shot.mjs   screenshots and a layout-shift check in headless Chrome
dev/authshot.mjs  the Auth page in headless Chrome with a stand-in wallet: every state and the messages it signs
dev/boxflow.mjs   the search box with slow answers: Enter, typing on after a page opened, the way back
mcp/           gno.land search as tools for AI agents (MCP): see mcp/README.md
```

## Run

You need a gno.land node's RPC and, for history and usage, read-only access to a Postgres
transaction indexer with the tables listed in AGENTS.md.

```
export GNOSEARCH_DB=$PWD/data/index.db            # the index file (required, no default)
export GNOSEARCH_NODE=http://127.0.0.1:26657      # a gno.land node
export INDEXER_RO_URL=postgres://...              # read-only indexer login
python3 -m gnosearch.crawl full                   # build the index (daily)
python3 -m gnosearch.crawl follow &               # keep it fresh within seconds
python3 -m gnosearch.crawl recheck                # pages that change with no transaction (hourly)
MALLOC_ARENA_MAX=2 python3 -m gnosearch.server    # http://127.0.0.1:8960 (why 2: AGENTS.md, Traps)
```

The server reads the index in `GNOSEARCH_WORKERS` worker processes (4 by default), so that many searches run at
once, each on its own core: give it one per core you can spare.

`follow` renders a realm again within seconds of a transaction calling it. Pages that change with no call (a clock,
a countdown, a dashboard reading other realms) are for `recheck`, run hourly: it learns which realms change on their
own and renders them every few hours, and looks at every other realm about once a week, for at most
`GNOSEARCH_RECHECK_BUDGET` seconds a run (600 by default; what is left waits for the next run). The daily `full`
renders only the realms missing from the index or whose last render failed, so its first run builds the whole index
and later ones do not grow with the chain.

For a testnet index next to it, run a second set of crawls with its own `GNOSEARCH_DB`,
`GNOSEARCH_NODE` and `GNOSEARCH_CHAIN=onyx-1`, and give the server `GNOSEARCH_DB_TEST` and
`GNOSEARCH_NODE_TEST`. Requests to the node are paced (`GNOSEARCH_NODE_GAP`, 0.5 s) so a crawl
never crowds the node it reads from.

## API and agents

`GET /api/search?q=...&net=main|test`, `GET /api/page?u=...`, `GET /api/stats`, `GET /api/auth?addr=g1...`:
see `/api` on a running server. Agents such as Gnosh, and any other MCP client, can use it through `mcp/`.

## Auth

`/tools/auth` (the Tools menu, on computers): connect the Adena wallet extension and see what can act for the
wallet, its session keys and the token approvals that still hold, read live from the chain; revoke one, or all
in one go. The page builds the revoke messages and the wallet shows and signs each transaction.

## License

GNO Network General Public License, version 6 or later (a fork of the GNU AGPL 3): see LICENSE.md.
If you run a modified version as a service, its users are entitled to its source.
`web/vendor/` holds marked (MIT) and DOMPurify (Apache 2.0 or MPL 2.0), each under its own license, kept next to it.
