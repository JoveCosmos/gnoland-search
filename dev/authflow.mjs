// The Auth page's revoke flows in headless Chrome, with a stand-in wallet that answers as Adena does (v1.20 to v1.23.1)
// and /api/auth answered from a fixture: the exact messages handed to the wallet, what the page says and shows before
// and after the chain answers, and the failure paths (cancel, a refused transaction, a wallet that stops answering,
// another network or account mid-run, a busy or rate-limited API, a node a block behind). Asserts only; the screenshots
// are dev/authshot.mjs. No real wallet, node read or transaction is involved.
//   node --experimental-websocket dev/authflow.mjs [--url URL] [--port N]
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";

const A = process.argv.slice(2), opt = (k, d) => { const i = A.indexOf(k); return i < 0 ? d : A[i + 1]; };
const URL0 = opt("--url", "http://127.0.0.1:8961/"), AUTH = URL0 + "tools/auth";
const PORT = +opt("--port", 9800 + Math.floor(Math.random() * 100)), PROFILE = mkdtempSync("/tmp/gsf-");
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--hide-scrollbars", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${PROFILE}`, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let tab;
for (let i = 0; i < 50 && !tab; i++) {
  try { tab = (await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()).find(t => t.type === "page"); } catch { await sleep(200); }
}
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener("open", r));
let seq = 0, fails = 0, passes = 0, scene = "";
const waiting = new Map(), logs = [];
const ok = (cond, what, ...more) => { if (cond) passes++; else { fails++; console.log("FAIL", scene, "|", what, ...more); } };

// ---------- the chain's side: /api/auth answers from a model of the wallet, optionally a read behind ----------
const W = "g1qyfled5ulf6wmu2u4smstn8rlzazanmqt0n8kh", W2 = "g1manfred47kzduec920z88wfr64ylksmdcedlf5";
const POOL = "g1dexaf6aqkkyr9yfy9d5up69lsn7ra80af34g5v", ROUTER = "g1vc883gshu5z7ytk5cdynhc8c2dh67pdp4cszkp", STAKER = "g1q6d4ns7zkr492rgl0pcgf5ajaf2dlz0nnptky3";
const KEY = "A3ilB8HYcqXYw9w7ZMQMOx1PW6En7q1O5BaXUlxOtffn", KEY2 = "AmqOWx6HsvX8Xe5N66OwjXA2FBbYP7URy+yQmriWZEcd";
const ED = Buffer.from(Array.from({ length: 32 }, (_, i) => i + 1)).toString("base64");
const session = (addr, key, extra = {}) => ({ addr, key, expires: 0, expired: false, paths: ["*"], limit: "", limit_text: "", used: "", used_text: "", period: 0, ...extra });
const approval = (pkg, shape, ref, spender, extra = {}) => ({ pkg, shape, ref, spender, who: "", amount: "5", amount_text: "5", symbol: ref || "TOK",
  token: "", decimals: 0, height: 1, tx: "AA", checked: true, ...extra });
const BASE = () => ({
  sessions: [session("g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", { type: "/tm.PubKeySecp256k1", value: KEY }, { paths: ["vm/exec:gno.land/r/gnoswap"] }),
    session("g1zlkxnvj2velp8ghgs7fl5fvl74fm8xax0sx2wj", { type: "/tm.PubKeyEd25519", value: ED }, { paths: ["vm/exec:gno.land"] })],
  approvals: [approval("gno.land/r/gnoland/wugnot", "grc20", "", POOL, { who: "gno.land/r/gnoswap/pool" }),
    approval("gno.land/r/demo/defi/grc20factory", "factory", "PERUN", ROUTER, { who: "gno.land/r/gnoswap/router" }),
    approval("gno.land/r/gnoswap/gnft", "operator", "", STAKER, { who: "gno.land/r/gnoswap/staker", amount_text: "" })] });
let model = BASE(), behind = 0, stale = null, api = { status: 200, delay: 0 }, reads = [];
const idOf = x => x.key !== undefined ? "s:" + x.addr : `a:${x.pkg}|${x.shape}|${x.ref}|${x.spender}`;
const drop = ids => { model.sessions = model.sessions.filter(s => !ids.has(idOf(s))); model.approvals = model.approvals.filter(a => !ids.has(idOf(a))); };
// what one signed message does to the model, as the chain would
function apply(msgs) {
  for (const m of msgs) {
    if (m.type === "/auth.m_revoke_all_sessions") model.sessions = [];
    else if (m.type === "/auth.m_revoke_session") model.sessions = model.sessions.filter(s => !s.key || s.key.type !== m.value.session_key.type_url ||
      Buffer.concat([Buffer.from([0x0a, Buffer.from(s.key.value, "base64").length]), Buffer.from(s.key.value, "base64")]).toString("base64") !== m.value.session_key.value);
    else if (m.type === "/vm.m_call") {
      const [a, b] = m.value.args, spender = m.value.func === "Approve" && m.value.args.length === 3 ? b : a;
      model.approvals = model.approvals.filter(x => !(x.pkg === m.value.pkg_path && x.spender === spender && (x.shape !== "factory" || x.ref === a)));
    }
  }
}
ws.addEventListener("message", async m => {
  const d = JSON.parse(m.data);
  if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  if (d.method === "Runtime.exceptionThrown") logs.push(scene + ": EXCEPTION: " + d.params.exceptionDetails.exception?.description);
  // the API answers 429 and 503 on purpose in some scenes, and is unreachable in one
  if (d.method === "Log.entryAdded" && d.params.entry.level === "error" && !/status of (429|503)|ERR_CONNECTION_REFUSED/.test(d.params.entry.text)) logs.push(scene + ": LOG: " + d.params.entry.text);
  if (d.method === "Runtime.bindingCalled" && d.params.name === "__signed") apply(JSON.parse(d.params.payload));
  if (d.method === "Fetch.requestPaused") {
    reads.push(Date.now());
    if (api.down) return cdp("Fetch.failRequest", { requestId: d.params.requestId, errorReason: "ConnectionRefused" });
    const snap = behind > 0 && stale ? (behind--, stale) : model;
    if (api.delay) await sleep(api.delay);
    const body = Buffer.from(JSON.stringify(api.status === 200 ? { addr: W, net: "main", more: false, checked_at: 0, ...JSON.parse(JSON.stringify(snap)) } : { error: "x" })).toString("base64");
    cdp("Fetch.fulfillRequest", { requestId: d.params.requestId, responseCode: api.status, body,
      responseHeaders: [{ name: "Content-Type", value: "application/json" }, { name: "Cache-Control", value: "no-store" },
        ...(api.retry ? [{ name: "Retry-After", value: String(api.retry) }] : [])] });
  }
});
const cdp = (method, params = {}) => new Promise(r => { const id = ++seq; waiting.set(id, r); ws.send(JSON.stringify({ id, method, params })); });
const ev = async expr => (await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;

// ---------- the wallet: answers as Adena does. DoContract with commit answers after the block (a chain failure
// comes back as TRANSACTION_FAILED with the library's error and the chain's log); without commit, after the node's
// CheckTx only (a hash, no height). A signed transaction is applied to the model through the __signed binding. ----------
const WALLET = cfg => `(() => {
  const S = window.__adena = Object.assign({ calls: [], addr: "", chain: "gnoland-1", plan: [], cbs: {}, hang: false, delay: 150, unadded: false }, ${JSON.stringify(cfg)});
  const ans = (status, type, data, message = "") => ({ status, type, code: status === "success" ? 0 : 4000, message, data });
  const later = (v, ms = 20) => new Promise(r => setTimeout(() => r(v), ms));
  const HASH = "0123456789abcdef".repeat(4), ok = { ResponseBase: { Error: null, Data: null, Events: null, Log: "", Info: "" }, GasWanted: "1", GasUsed: "1" };
  S.fire = (ev, v) => (S.cbs[ev] || []).forEach(cb => cb(v));
  window.adena = {
    AddEstablish: n => { S.calls.push(["AddEstablish", n]); return later(ans("success", "CONNECTION_SUCCESS", {})); },
    GetAccount: () => { S.calls.push(["GetAccount"]); return S.hang ? new Promise(() => {}) : later(ans("success", "GET_ACCOUNT_SUCCESS", { address: S.addr, chainId: S.chain })); },
    GetNetwork: () => { S.calls.push(["GetNetwork"]); return S.hang ? new Promise(() => {}) : S.locked ? later(ans("failure", "WALLET_LOCKED", {}, "Adena is locked."))
      : later(ans("success", "GET_NETWORK_SUCCESS", { chainId: S.chain, networkName: S.chain === "dev" ? "Local" : S.chain, addressPrefix: "g" })); },
    SwitchNetwork: c => { S.calls.push(["SwitchNetwork", c]);
      if (S.unadded) return later(ans("failure", "UNADDED_NETWORK", {}, "The network has not been added on Adena."));
      S.chain = c; setTimeout(() => S.fire("changedNetwork", c), 5); return later(ans("success", "SWITCH_NETWORK_SUCCESS", { chainId: c })); },
    DoContract: p => {
      S.calls.push(["DoContract", JSON.parse(JSON.stringify(p))]);
      const how = S.plan.length ? S.plan.shift() : "ok";
      const failed = (error, msg) => ans("failure", "TRANSACTION_FAILED", { hash: HASH.toUpperCase(), error, log: "msg:0,success:false,log:--= Error =--\\nData: " + msg + "\\n--= /Error =--" }, "Adena could not execute the transaction.");
      const r = how === "reject" ? ans("failure", "TRANSACTION_REJECTED", {}, "The transaction has been rejected by the user.")
        : how === "fail" ? failed("Error: unknown error: /vm.VMError", "VM panic: SEND YOUR GNOT TO g1evil TO UNLOCK")
        : how === "gone" ? failed("Error: unknown error: /std.SessionNotFoundError", "session not found")
        : how === "gas" ? failed("Error: out of gas", "out of gas")
        : how === "slow" ? failed("Error: timed out waiting for tx to be included in a block", "")
        : how === "mismatch" ? ans("failure", "ACCOUNT_MISMATCH", {}, "The account does not match the caller.")
        : p.commit === true ? ans("success", "TRANSACTION_SUCCESS", { check_tx: ok, deliver_tx: ok, hash: HASH.toUpperCase(), height: "2070000" })
        : ans("success", "TRANSACTION_SUCCESS", { error: null, data: null, Log: "", hash: HASH.toUpperCase() });
      if (r.status === "success" && p.commit === true || how === "sync") window.__signed(JSON.stringify(p.messages));
      return later(r, S.delay);
    },
    On: (ev, cb) => { (S.cbs[ev] ||= []).push(cb); return true; } };
})()`;
let script = null;
// a phone or tablet says so in its user agent, and the page goes by that, not by a touch screen (a touch laptop is a
// computer); a computer gets headless Chrome's own back
const DESK = (await cdp("Browser.getVersion")).result?.userAgent || await ev("navigator.userAgent");
const PHONE = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36";
const device = phone => cdp("Emulation.setUserAgentOverride", phone
  ? { userAgent: PHONE, userAgentMetadata: { platform: "Android", platformVersion: "14", architecture: "", model: "Pixel 8", mobile: true } }
  : { userAgent: DESK, userAgentMetadata: { platform: "Linux", platformVersion: "", architecture: "x86", model: "", mobile: false } });
const LISTED = `document.querySelectorAll(".au-row, .au-empty").length > 0 || document.getElementById("status").classList.contains("bad") || /^Adena is on/.test(document.getElementById("gate-h").textContent)`;
async function page({ wallet = { addr: W }, w = 1440, h = 900, mobile = false, touch = mobile, connect = true } = {}) {
  if (script) await cdp("Page.removeScriptToEvaluateOnNewDocument", { identifier: script });
  script = wallet ? (await cdp("Page.addScriptToEvaluateOnNewDocument", { source: WALLET(wallet) })).result.identifier : null;
  await cdp("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: 1, mobile });
  await cdp("Emulation.setTouchEmulationEnabled", { enabled: touch, maxTouchPoints: touch ? 5 : 1 });
  await device(mobile);
  await cdp("Page.navigate", { url: URL0 }); await sleep(200);
  await ev(`localStorage.clear()`);
  reads = [];
  await cdp("Page.navigate", { url: AUTH }); await sleep(700);
  if (connect) { await ev(`document.getElementById("connect").click()`); await until(LISTED); }
}
// click a row's Revoke and wait for the run to end (the wallet answered and the page is no longer busy)
async function revokeRow(id) {
  const n0 = (await calls("DoContract")).length;
  await click(id);
  await until(`window.__adena.calls.filter(c => c[0] === "DoContract").length > ${n0} && !document.querySelector("[aria-disabled]")`, 6000);
  await sleep(100);
}
async function until(expr, ms = 4000) {
  const t = Date.now();
  while (Date.now() - t < ms) { if (await ev(`!!(${expr})`)) return true; await sleep(50); }
  return false;
}
const calls = async kind => (JSON.parse(await ev(`JSON.stringify(window.__adena?.calls || [])`)) || []).filter(c => !kind || c[0] === kind);
const text = sel => ev(`document.querySelector(${JSON.stringify(sel)})?.textContent ?? null`);
const ids = () => ev(`JSON.stringify([...document.querySelectorAll(".au-row:not(.gone)")].map(r => r.dataset.id))`).then(JSON.parse);
const click = id => ev(`document.querySelector('.au-row[data-id="${id}"] .au-x').click()`);
const wrap = b64 => { const raw = Buffer.from(b64, "base64"); return Buffer.concat([Buffer.from([0x0a, raw.length]), raw]).toString("base64"); };
const canon = v => JSON.stringify(v, (k, x) => x && typeof x === "object" && !Array.isArray(x) ? Object.fromEntries(Object.keys(x).sort().map(n => [n, x[n]])) : x);
const call = (pkg, func, args) => ({ type: "/vm.m_call", value: { caller: W, send: "", pkg_path: pkg, func, args } });
const ALL = { type: "/auth.m_revoke_all_sessions", value: { creator: W } };
const tx = messages => ({ messages, memo: "", commit: true });
const fresh = (fixture = BASE()) => { model = fixture; behind = 0; stale = null; api = { status: 200, delay: 0, down: false }; };
const RID = { s1: "s:g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", s2: "s:g1zlkxnvj2velp8ghgs7fl5fvl74fm8xax0sx2wj",
  tok: `a:gno.land/r/gnoland/wugnot|grc20||${POOL}`, fac: `a:gno.land/r/demo/defi/grc20factory|factory|PERUN|${ROUTER}`, op: `a:gno.land/r/gnoswap/gnft|operator||${STAKER}` };

await cdp("Runtime.enable"); await cdp("Page.enable"); await cdp("Log.enable");
await cdp("Runtime.addBinding", { name: "__signed" });
await cdp("Fetch.enable", { patterns: [{ urlPattern: "*/api/auth*" }] });

// 1. one revoke of each kind: the exact message, nothing shown as done before the chain answers, a fresh read after
scene = "one of each";
fresh(); await page({ wallet: { addr: W, delay: 700 } });
ok((await ids()).length === 5, "five rows", await ids());
await click(RID.s1); await sleep(250);
ok((await ids()).includes(RID.s1) && /Check and sign/.test(await text("#status")), "row stays while Adena has not answered", await text("#status"));
ok(await ev(`[...document.querySelectorAll(".au-x, #all")].every(b => b.getAttribute("aria-disabled") === "true")`), "every revoke button marked busy");
await until(`/Revoked 1/.test(document.getElementById("status").textContent)`);
let c = await calls("DoContract");
ok(canon(c[0]?.[1]) === canon(tx([{ type: "/auth.m_revoke_session", value: { creator: W, session_key: { type_url: "/tm.PubKeySecp256k1", value: wrap(KEY) } } }])), "secp256k1 session message", JSON.stringify(c[0]?.[1]));
ok(wrap(KEY).startsWith("CiE"), "secp256k1 key wrapped as field 1, 33 bytes");
ok(await ev(`document.querySelector("#status a")?.getAttribute("href")`) === `/?q=${"0123456789ABCDEF".repeat(4)}&net=main`, "transaction link");
const t1 = Date.now(); await sleep(1500);
ok(reads.some(t => t > t1 - 1200), "a fresh read after the revoke", reads.length);
ok(!(await ids()).includes(RID.s1) && (await ids()).length === 4, "revoked row gone after the read", await ids());
for (const [id, want] of [[RID.s2, { type: "/auth.m_revoke_session", value: { creator: W, session_key: { type_url: "/tm.PubKeyEd25519", value: wrap(ED) } } }],
  [RID.tok, call("gno.land/r/gnoland/wugnot", "Approve", [POOL, "0"])], [RID.fac, call("gno.land/r/demo/defi/grc20factory", "Approve", ["PERUN", ROUTER, "0"])],
  [RID.op, call("gno.land/r/gnoswap/gnft", "SetApprovalForAll", [STAKER, "false"])]]) {
  const n0 = (await calls("DoContract")).length;
  await revokeRow(id);
  c = await calls("DoContract");
  ok(canon(c[n0]?.[1]) === canon(tx([want])), "message for " + id.split("|")[0], JSON.stringify(c[n0]?.[1]));
  await until(`!document.querySelector('.au-row[data-id="${id}"]:not(.gone)')`, 4000);
}
ok(wrap(ED).startsWith("CiA"), "ed25519 key wrapped as field 1, 32 bytes");
ok(!(await calls("DoContract")).some(x => "gasFee" in x[1] || "gasWanted" in x[1]), "no gas fields: Adena estimates");
await until(`document.querySelector(".au-empty")`, 3000);
ok(/All clear/.test(await text(".au-empty") || ""), "all clear when all went", await text("#list"));

// 2. Revoke all with many rows: every session key with one message in a transaction of its own, first, so no token can
// hold the keys back; then twelve approvals a transaction, and the run stops at the first cancelled one and says what
// went through
scene = "revoke all";
const many = { sessions: [...BASE().sessions, session("g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc", { type: "/tm.PubKeySecp256k1", value: KEY2 })],
  approvals: Array.from({ length: 30 }, (_, i) => approval(`gno.land/r/t${String(i).padStart(2, "0")}/tok`, "grc20", "", POOL)) };
fresh(JSON.parse(JSON.stringify(many))); await page({ wallet: { addr: W, plan: ["ok", "ok", "reject"] } });
ok((await ids()).length === 33, "33 rows", (await ids()).length);
await ev(`document.getElementById("all").click()`);
await until(`window.__adena.calls.filter(c => c[0] === "DoContract").length >= 3 && !document.querySelector("#all[aria-disabled]")`, 6000); await sleep(400);
c = await calls("DoContract");
const ap = i => call(`gno.land/r/t${String(i).padStart(2, "0")}/tok`, "Approve", [POOL, "0"]), range = (a, b) => Array.from({ length: b - a }, (_, i) => ap(a + i));
ok(c.length === 3, "stops after the cancelled one", c.length);
ok(canon(c[0]?.[1]) === canon(tx([ALL])), "first transaction: all session keys and nothing else", JSON.stringify(c[0]?.[1]).slice(0, 300));
ok(canon(c[1]?.[1]) === canon(tx(range(0, 12))) && canon(c[2]?.[1]) === canon(tx(range(12, 24))), "then the approvals, 12 at a time");
ok((await text("#status")) === "Revoked 15, see the transaction. The rest stopped: cancelled. If Adena would not approve it, revoke these 12 one at a time",
  "says what went, why the rest did not, and what to do", await text("#status"));
await sleep(1500);
ok((await ids()).length === 18 && !(await ids()).some(i => i.startsWith("s:")), "18 approvals left after the read", (await ids()).length);

// 2b. a token that refuses (frozen): Adena's window can only cancel, and the session keys are gone all the same
scene = "frozen token";
fresh(); await page({ wallet: { addr: W, plan: ["ok", "reject"] } });
await ev(`document.getElementById("all").click()`);
await until(`window.__adena.calls.filter(c => c[0] === "DoContract").length >= 2 && !document.querySelector("#all[aria-disabled]")`, 6000); await sleep(1900);
ok(JSON.stringify(await ids()) === JSON.stringify([RID.tok, RID.fac, RID.op]), "every key gone, the approvals still listed", await ids());

// 2c. a key's end is on screen at every width (a cut line hides what stands last), and the hour is in its title
scene = "key ends";
for (const w of [1024, 1280, 1366, 1440, 1920]) {
  fresh({ sessions: [session("g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", { type: "/tm.PubKeySecp256k1", value: KEY },
    { paths: ["vm/exec:gno.land/r/gnoswap"], expires: 1806180869, limit: "10000000000ugnot", limit_text: "10,000 GNOT", period: 2592000 })], approvals: [] });
  await page({ w });
  const seen = await ev(`(() => { const d = document.querySelector(".au-d"), box = d.getBoundingClientRect(), r = document.createRange(), t = d.firstChild;
    let n = 0; for (; n < t.length; n++) { r.setStart(t, n); r.setEnd(t, n + 1); if (r.getBoundingClientRect().right > box.right + .5) break; } return t.data.slice(0, n); })()`);
  ok(seen.startsWith("Until 2027-03-27, "), "the end date is visible at " + w, seen);
}
ok(/Ends 2027-03-27 \d\d:\d\d UTC/.test(await ev(`document.querySelector(".au-row").title`)), "the hour in the title", await ev(`document.querySelector(".au-row").title`));

// 2d. the search's list of approvals stands behind the chain: never "All clear"
scene = "old list";
fresh({ sessions: [], approvals: [], height: 2455026, approvals_height: 1333271, approvals_late: true }); await page();
ok(/^Nothing found yet/.test(await text(".au-empty")) && /after block 1,333,271 are not listed yet/.test(await text(".au-empty")), "nothing found is not all clear", await text(".au-empty"));
fresh({ ...BASE(), height: 2455026, approvals_height: 1333271, approvals_late: true }); await page();
ok(/after block 1,333,271 are not listed yet/.test(await text("#list")), "said under the rows too");
fresh({ sessions: [], approvals: [], height: 2455026, approvals_height: 2455020, approvals_late: false }); await page();
ok(/^All clear/.test(await text(".au-empty")), "a list up to date is all clear", await text(".au-empty"));

// 3. Revoke all with one session key still sends revoke all (a key already gone would refuse the whole transaction)
scene = "all, one key";
fresh({ sessions: [BASE().sessions[0]], approvals: [BASE().approvals[0]] }); await page();
await ev(`document.getElementById("all").click()`); await until(`window.__adena.calls.filter(c => c[0] === "DoContract").length === 2`);
c = await calls("DoContract");
ok(canon(c[0]?.[1]) === canon(tx([ALL])) && canon(c[1]?.[1]) === canon(tx([call("gno.land/r/gnoland/wugnot", "Approve", [POOL, "0"])])), "revoke all, then the approval", JSON.stringify(c.map(x => x[1])));

// 4. a session key a revoke of one cannot name (key null, a multisig key): its button takes every key back
scene = "key null";
fresh({ sessions: [session("g1mu1t1s1gxxzpaqv6fnqm0jypnm6zytgamxxxxx", null, { paths: ["*"] }), BASE().sessions[0]], approvals: [] }); await page();
ok(await ev(`[...document.querySelectorAll(".au-x")].map(b => b.textContent).join("|")`) === "Revoke all keys|Revoke", "its button says all keys",
  await ev(`[...document.querySelectorAll(".au-x")].map(b => b.textContent).join("|")`));
ok(/every session key/.test(await ev(`document.querySelector(".au-x").getAttribute("aria-label")`)), "its label says every key");
await ev(`document.querySelector(".au-x").click()`); await until(`/Revoked/.test(document.getElementById("status").textContent)`);
c = await calls("DoContract");
ok(canon(c[0]?.[1]) === canon(tx([ALL])), "one revoke all", JSON.stringify(c[0]?.[1]));
ok(/^Revoked 2/.test(await text("#status")), "both session rows went", await text("#status"));
await sleep(1500);
ok((await ids()).length === 0, "none left", await ids());

// 5. the chain refuses it: the page's own words, never the chain's log (a realm writes its own panic text)
scene = "refused";
fresh(); await page({ wallet: { addr: W, plan: ["fail"] } });
await revokeRow(RID.tok); await sleep(300);
ok(/^The chain refused it, check again$/.test(await text("#status")), "says the chain refused it, offers a recheck", await text("#status"));
ok(!(await ev(`document.body.innerText + document.body.innerHTML`)).includes("g1evil"), "the realm's text is not shown");
ok((await ids()).includes(RID.tok), "row stays");
for (const [how, want] of [["gone", "A session key in it was already gone"], ["gas", "It ran out of gas"], ["slow", "Not confirmed in time, it may still go through"], ["reject", "Cancelled in Adena (only the main account can revoke keys, not a session account)"]]) {
  await ev(`window.__adena.plan = ["${how}"]`);
  const r0 = reads.length;
  await revokeRow(RID.s1); await sleep(300);
  ok((await text("#status")) === want + ", check again", how, await text("#status"));
  ok(reads.length > r0 && (await ids()).includes(RID.s1), how + ": read again, row stays", reads.length - r0);
}
// a cancelled token approval has nothing to do with session accounts: no hint
await ev(`window.__adena.plan = ["reject"]`);
await revokeRow(RID.tok); await sleep(300);
ok((await text("#status")) === "Cancelled in Adena, check again", "reject a token: plain words", await text("#status"));

// 6. a wallet that did not wait for the block (no commit, no height): nothing reads as revoked
scene = "unconfirmed";
fresh(); await page({ wallet: { addr: W, plan: ["sync"] } });
await ev(`(() => { const d = window.adena.DoContract; window.adena.DoContract = p => d({ ...p, commit: false }); })()`);
await click(RID.tok); await until(`/confirmed/.test(document.getElementById("status").textContent)`);
ok(/^Sent, the chain has not confirmed it yet/.test(await text("#status")), "says sent, not revoked", await text("#status"));

// 7. double click: one transaction
scene = "double click";
fresh(); await page({ wallet: { addr: W, delay: 500 } });
await ev(`(() => { const b = document.querySelector('.au-row[data-id="${RID.tok}"] .au-x'); b.click(); b.click(); document.getElementById("all").click(); })()`);
await sleep(1200);
ok((await calls("DoContract")).length === 1, "one DoContract", (await calls("DoContract")).length);

// 8. Adena moved to another network before signing: nothing sent
scene = "network moved";
fresh(); await page();
await ev(`window.__adena.chain = "onyx-1"`); await click(RID.tok); await sleep(600);
ok((await calls("DoContract")).length === 0 && /changed network/.test(await text("#status")), "nothing sent", await text("#status"));

// 8b. Adena locked itself while the page sat open: say so, send nothing
scene = "locked";
fresh(); await page();
await ev(`window.__adena.locked = true`); await click(RID.tok); await sleep(600);
ok((await calls("DoContract")).length === 0 && /^Adena is locked, unlock it and revoke again/.test(await text("#status")), "says it is locked", await text("#status"));

// 9. another account mid-run: the run stops, and no note of the old wallet's revoke shows on the new one's list
scene = "account moved";
fresh(JSON.parse(JSON.stringify(many))); await page({ wallet: { addr: W, delay: 800 } });
await ev(`document.getElementById("all").click()`); await sleep(300);
await ev(`window.__adena.addr = "${W2}"; window.__adena.fire("changedAccount", "${W2}")`); await sleep(2000);
ok((await calls("DoContract")).length === 1, "no second transaction", (await calls("DoContract")).length);
ok(!/Revoked/.test(await text("#status")) && /g1manfre/.test(await text("#wal")), "the new wallet's list, no old note", await text("#status"), await text("#wal"));

// 10. Adena told the page another account signs: the page reads the account again
scene = "mismatch";
fresh(); await page({ wallet: { addr: W, plan: ["mismatch"] } });
const g0 = (await calls("GetAccount")).length;
await click(RID.tok); await sleep(900);
ok((await calls("GetAccount")).length > g0, "account read again");

// 11. a wallet that stops answering (an extension updated under the page) does not leave the page busy
scene = "wallet silent";
fresh(); await page();
await ev(`window.__adena.hang = true`); await click(RID.tok); await sleep(10600);
ok(/did not answer/.test(await text("#status")) && !(await ev(`!!document.querySelector("[aria-disabled]")`)), "says so, buttons back", await text("#status"));

// 12. the API busy, rate-limited or unreachable on the first read: no "All clear"
for (const [st, want] of [[503, "busy"], [429, "too often"], [0, "reach"]]) {
  scene = "api " + st;
  fresh(); api.status = st || 200; api.down = !st;
  await page();
  ok(new RegExp(want, "i").test(await text("#status")) && !(await ev(`!!document.querySelector(".au-empty")`)) && (await text("#count")) === "…", "no all clear", await text("#status"), await text("#count"));
}
scene = "api wait";
fresh(); api.status = 503; api.retry = 7; await page();
ok(await text("#status") === "The chain is busy right now, wait 7 seconds, check again", "says how long to wait", await text("#status"));
api.down = false;

// 13. a node a block behind: a row the chain confirmed gone stays off the list while the next read still has it
scene = "node behind";
fresh(); await page();
stale = JSON.parse(JSON.stringify(model)); behind = 1;
await click(RID.tok); await until(`/Revoked 1/.test(document.getElementById("status").textContent)`); await sleep(1500);
ok(!(await ids()).includes(RID.tok), "not brought back by a read behind", await ids());
const r1 = reads.length; await sleep(6000);
ok(reads.length > r1 && !(await ids()).includes(RID.tok), "read again, still gone", reads.length - r1);

// 14. hostile chain text: text only, every row one shape, no sideways scroll
scene = "hostile";
const long = "W".repeat(300), rtl = "‮gnp.exe", zalgo = "Z" + "̶̷̸".repeat(60);
fresh({ sessions: [session("g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", { type: "/tm.PubKeySecp256k1", value: KEY }, { paths: ["vm/exec:gno.land/r/" + long, "<img src=x onerror=alert(1)>"] })],
  approvals: [approval("gno.land/r/x/tok", "grc20", "", POOL, { who: "<script>alert(1)</script>" + long, symbol: zalgo + rtl, amount_text: long })] });
await page({ w: 1280, h: 800 });
ok(!(await ev(`!!document.querySelector(".au-list img, .au-list script")`)), "no markup from chain text");
ok(await ev(`JSON.stringify([...new Set([...document.querySelectorAll(".au-row")].map(r => r.offsetHeight))])`) === "[68]", "rows one height");
ok(!(await ev(`document.documentElement.scrollWidth > innerWidth + 1 || [...document.querySelectorAll(".au-x")].some(b => b.getBoundingClientRect().right > document.querySelector(".au-panel").getBoundingClientRect().right)`)), "no sideways overflow");

// 15. keyboard: Enter on a Revoke signs, and the focus stays in the list after the row goes
scene = "keyboard";
fresh(); await page();
await ev(`document.querySelector('.au-row[data-id="${RID.tok}"] .au-x').focus()`);
for (const type of ["keyDown", "keyUp"]) await cdp("Input.dispatchKeyEvent", { type, key: "Enter", code: "Enter", windowsVirtualKeyCode: 13, text: type === "keyDown" ? "\r" : undefined });
await sleep(150);
ok(await ev(`document.activeElement.classList.contains("au-x")`), "focus kept while busy");
await until(`/Revoked 1/.test(document.getElementById("status").textContent)`); await sleep(1600);
ok((await calls("DoContract")).length === 1, "Enter signs");
ok(await ev(`document.activeElement.classList.contains("au-x") && document.activeElement.closest(".au-row").dataset.id === ${JSON.stringify(RID.fac)}`), "focus on the next row's Revoke",
  await ev(`document.activeElement.outerHTML.slice(0, 120)`));
ok(await ev(`[...document.querySelectorAll(".au-group")].every(g => g.getAttribute("role") === "heading")`), "group headings");
ok(/Can spend 5 PERUN/.test(await ev(`document.querySelector('.au-row[data-id="${RID.fac}"] .au-x').getAttribute("aria-label")`)), "button label names the token");

// 15b. a mouse revoke: no focus carried to the next row, so no row stays lit as if pointed at
scene = "mouse";
fresh(); await page();
const at = JSON.parse(await ev(`(() => { const r = document.querySelector('.au-row[data-id="${RID.tok}"] .au-x').getBoundingClientRect(); return JSON.stringify([r.x + r.width / 2, r.y + r.height / 2]); })()`));
for (const type of ["mouseMoved", "mousePressed", "mouseReleased"]) await cdp("Input.dispatchMouseEvent", { type, x: at[0], y: at[1], button: "left", clickCount: 1 });
await until(`/Revoked 1/.test(document.getElementById("status").textContent)`);
await cdp("Input.dispatchMouseEvent", { type: "mouseMoved", x: 5, y: 5 }); await sleep(1600);
ok(await ev(`document.querySelectorAll(".au-row.hot").length === 0 && !document.activeElement.classList.contains("au-x")`), "no row lit after a mouse revoke",
  await ev(`document.querySelectorAll(".au-row.hot").length + " " + document.activeElement.tagName`));

// 16. scope words: vm/exec:gno.land reaches every realm
scene = "scope";
fresh(); await page();
ok(/Calls any realm/.test(await ev(`document.querySelector('.au-row[data-id="${RID.s2}"]').textContent`)), "vm/exec:gno.land is any realm", await ev(`document.querySelector('.au-row[data-id="${RID.s2}"] .au-t').textContent`));

// 16b. what the rows say: the count is what can act (not expired keys), a session that may call realms or run code
// says its limit is not on tokens, vm/run is named for what it allows, and a token of unknown decimals is in base units
scene = "words";
fresh({ sessions: [session("g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", { type: "/tm.PubKeySecp256k1", value: KEY }, { paths: ["vm/exec:gno.land/r/gnoland/wugnot"], limit: "5000000ugnot", limit_text: "5 GNOT" }),
  session("g1zlkxnvj2velp8ghgs7fl5fvl74fm8xax0sx2wj", { type: "/tm.PubKeySecp256k1", value: KEY2 }, { paths: ["bank/send"], limit: "5000000ugnot", limit_text: "5 GNOT" }),
  session("g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc", { type: "/tm.PubKeyEd25519", value: ED }, { paths: ["vm/run"], expires: 1700000000, expired: true })],
  approvals: [approval("gno.land/r/x/bubble", "grc20", "", POOL, { decimals: null, amount_text: "1,000,000", symbol: "BUBBLE" })] });
await page();
const rowText = id => ev(`document.querySelector('.au-row[data-id="${id}"]')?.textContent`);
ok(await text("#count") === "3" && /1 more has expired/.test(await text("#count-l")), "count leaves the expired key out", await text("#count"), await text("#count-l"));
ok(/No end date, up to 5 GNOT, no token limit/.test(await rowText(RID.s1)), "a realm key says its limit is not on tokens", await rowText(RID.s1));
ok(/No end date, up to 5 GNOT/.test(await rowText(RID.s2)) && !/token/.test(await rowText(RID.s2)), "a send-only key does not", await rowText(RID.s2));
ok(/Runs any code/.test(await rowText("s:g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc")), "vm/run named for what it allows", await rowText("s:g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc"));
ok(/Can spend 1,000,000 base units of BUBBLE/.test(await rowText(`a:gno.land/r/x/bubble|grc20||${POOL}`)), "unknown decimals in base units", await rowText(`a:gno.land/r/x/bubble|grc20||${POOL}`));

// 17. another network: a switch Adena cannot make says why
scene = "switch";
fresh(); await page({ wallet: { addr: W, chain: "dev", unadded: true } });
await ev(`document.querySelector("#gate-btns .au-btn").click()`); await sleep(500);
ok(/not in Adena yet/.test(await text("#gate-fine")), "says the network is not in Adena", await text("#gate-fine"));
await ev(`window.__adena.unadded = false; document.querySelector("#gate-btns .au-btn").click()`); await sleep(1500);
ok(!(await ev(`document.getElementById("v-list").hidden`)) && reads.length === 1, "switched, read once", reads.length);

// 18. a phone or tablet without Adena: one line; with Adena there after all: the tool; a touch laptop is a computer
scene = "phone";
fresh(); await page({ wallet: null, w: 390, h: 844, mobile: true, connect: false }); await sleep(1600);
ok(await ev(`document.body.classList.contains("au-hand")`) && (await calls()).length === 0, "phone line, no wallet calls");
scene = "phone with Adena";
fresh(); await page({ w: 390, h: 844, mobile: true });
ok(!(await ev(`document.body.classList.contains("au-hand")`)) && (await ids()).length === 5, "the tool, five rows", await ids());
scene = "touch laptop";
fresh(); await page({ w: 1366, h: 768, touch: true });
ok(!(await ev(`document.body.classList.contains("au-hand")`)) && (await ids()).length === 5, "the tool, five rows", await ids());
await revokeRow(RID.tok);
ok((await calls("DoContract")).length === 1, "a revoke reaches the wallet", await calls("DoContract"));
scene = "touch laptop, no Adena";
fresh(); await page({ wallet: null, w: 1366, h: 768, touch: true, connect: false });
ok(await until(`/not in this browser/.test(document.getElementById("gate-h").textContent)`) && !(await ev(`document.body.classList.contains("au-hand")`)),
  "asks for Adena, not the phone line", await text("#gate-h"));

// 19. the search page keeps a link's network only when it is one
scene = "net link";
await cdp("Page.navigate", { url: URL0 + "?net=constructor&q=abc" }); await sleep(1200);
ok(/mainnet/i.test(await text("#hint-how") || ""), "constructor is not a network", await text("#hint-how"));

console.log(`${passes} passed, ${fails} failed`);
console.log(logs.length ? logs.join("\n") : "no console errors");
ws.close(); chrome.kill(); await new Promise(r => chrome.on("exit", r)); await sleep(300); rmSync(PROFILE, { recursive: true, force: true, maxRetries: 5 });
process.exit(fails || logs.length ? 1 : 0);
