// The Auth page in headless Chrome with a stand-in wallet: screenshots of every state at computer sizes, light and
// dark, the phone note, the Tools menu on the search page, and the exact messages handed to the wallet for one revoke
// and for Revoke all. The stand-in (window.adena) exists only in this script; /api/auth answers come from FIXTURE so a
// revoke shows its effect, plus one run on the real API for REAL (a wallet with session keys and approvals).
//   node --experimental-websocket dev/authshot.mjs [--url URL] [--out DIR] [--real g1...] [--port N]
import { spawn } from "node:child_process";
import { mkdtempSync, writeFileSync, mkdirSync, rmSync } from "node:fs";
import { join } from "node:path";

const A = process.argv.slice(2), opt = (k, d) => { const i = A.indexOf(k); return i < 0 ? d : A[i + 1]; };
const URL0 = opt("--url", "http://127.0.0.1:8961/"), OUT = opt("--out", "/tmp/gnosearch-authshots");
const REAL = opt("--real", "g1manfred47kzduec920z88wfr64ylksmdcedlf5");
mkdirSync(OUT, { recursive: true });
// Chrome's debugging port: --port when several runs share a machine, else a random one
const PORT = +opt("--port", 9800 + Math.floor(Math.random() * 100)), PROFILE = mkdtempSync("/tmp/gsx-");
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--hide-scrollbars", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${PROFILE}`, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let tab;
for (let i = 0; i < 50 && !tab; i++) {
  try { tab = (await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()).find(t => t.type === "page"); } catch { await sleep(200); }
}
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener("open", r));
let seq = 0, fails = 0; const waiting = new Map(), logs = [];
const bad = (...m) => { fails++; console.log("FAIL", ...m); };
const W = "g1qyfled5ulf6wmu2u4smstn8rlzazanmqt0n8kh", POOL = "g1dexaf6aqkkyr9yfy9d5up69lsn7ra80af34g5v", ROUTER = "g1vc883gshu5z7ytk5cdynhc8c2dh67pdp4cszkp";
const KEY = "A3ilB8HYcqXYw9w7ZMQMOx1PW6En7q1O5BaXUlxOtffn";
const FIXTURE = {
  sessions: [
    { addr: "g1plws43vrxxzpaqv6fnqm0jypnm6zytgam6cgzs", key: { type: "/tm.PubKeySecp256k1", value: KEY }, expires: 1806180869, expired: false,
      paths: ["vm/exec:gno.land/r/gnoswap", "vm/exec:gno.land/r/gnoland/wugnot", "vm/exec:gno.land/r/demo/defi/grc20factory"],
      limit: "10000000000ugnot", limit_text: "10,000 GNOT", used: "3343379688ugnot", used_text: "3,343.379688 GNOT", period: 2592000 },
    { addr: "g1zlkxnvj2velp8ghgs7fl5fvl74fm8xax0sx2wj", key: { type: "/tm.PubKeySecp256k1", value: "AmqOWx6HsvX8Xe5N66OwjXA2FBbYP7URy+yQmriWZEcd" },
      expires: 0, expired: false, paths: ["*"], limit: "5000000ugnot", limit_text: "5 GNOT", used: "", used_text: "", period: 0 },
    { addr: "g1qy4hwzpfxp6gxxm7rw3xcjqahgrghmrxu32dkc", key: { type: "/tm.PubKeySecp256k1", value: "A9rJCFjGy3y3C9YcGMnuSLzsO+Nnsun23/zwXpCwzkhx" },
      expires: 1793216561, expired: true, paths: ["vm/exec:gno.land/r", "<img src=x onerror=alert(1)>"], limit: "100000000ugnot",
      limit_text: "100 GNOT", used: "1844530ugnot", used_text: "1.84453 GNOT", period: 0 },
    // a multisig key: the API gives no key for it, and only revoking every session key takes it back
    { addr: "g1yyxdu66rudvh59zsul3y3fexklrnt7ccpkfglf", key: null, expires: 0, expired: false, paths: ["vm/exec:gno.land/r/gnoswap/router"],
      limit: "", limit_text: "", used: "", used_text: "", period: 0 }],
  approvals: [
    { pkg: "gno.land/r/gnoland/wugnot", shape: "grc20", ref: "", spender: POOL, who: "gno.land/r/gnoswap/pool", amount: "210377",
      amount_text: "210,377", symbol: "wugnot", token: "wrapped GNOT", decimals: 0, height: 2067837, tx: "FF", checked: true },
    { pkg: "gno.land/r/gnoswap/gns", shape: "grc20", ref: "", spender: ROUTER, who: "gno.land/r/gnoswap/router", amount: "9223372036854775807",
      amount_text: "unlimited", symbol: "GNS", token: "Gnoswap", decimals: 6, height: 2067788, tx: "EE", checked: true },
    { pkg: "gno.land/r/demo/defi/grc20factory", shape: "factory", ref: "PERUN", spender: ROUTER, who: "<b>not bold</b>", amount: "10000000",
      amount_text: "10", symbol: "PERUN", token: "Perun", decimals: 6, height: 2029790, tx: "DD", checked: false },
    { pkg: "gno.land/r/gnoswap/gnft", shape: "operator", ref: "", spender: "g1q6d4ns7zkr492rgl0pcgf5ajaf2dlz0nnptky3", who: "gno.land/r/gnoswap/staker",
      amount: "1", amount_text: "", symbol: "", token: "", decimals: 0, height: 2067848, tx: "CC", checked: true }],
};
let removed = new Set();
const answer = () => ({ addr: W, net: "main", more: false, checked_at: 0,
  sessions: FIXTURE.sessions.filter(s => !removed.has("s:" + s.addr)), approvals: FIXTURE.approvals.filter(a => !removed.has("a:" + a.spender + a.pkg)) });
ws.addEventListener("message", async m => {
  const d = JSON.parse(m.data);
  if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  if (d.method === "Runtime.exceptionThrown") logs.push("EXCEPTION: " + d.params.exceptionDetails.exception?.description);
  if (d.method === "Log.entryAdded" && d.params.entry.level === "error") logs.push("LOG: " + d.params.entry.text);
  if (d.method === "Fetch.requestPaused") {
    const body = Buffer.from(JSON.stringify(answer())).toString("base64");
    cdp("Fetch.fulfillRequest", { requestId: d.params.requestId, responseCode: 200, body,
      responseHeaders: [{ name: "Content-Type", value: "application/json" }, { name: "Cache-Control", value: "no-store" }] });
  }
});
const cdp = (method, params = {}) => new Promise(r => { const id = ++seq; waiting.set(id, r); ws.send(JSON.stringify({ id, method, params })); });
const ev = async expr => (await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;
const shot = async name => { const r = await cdp("Page.captureScreenshot", { format: "png" }); writeFileSync(join(OUT, name + ".png"), Buffer.from(r.result.data, "base64")); };
const tap = async sel => {  // a real pointer click where the element is, scrolled into view first
  const c = await ev(`(() => { const e = document.querySelector(${JSON.stringify(sel)}); e?.scrollIntoView({ block: "center" }); const r = e?.getBoundingClientRect(); return r && [r.x + r.width / 2, r.y + r.height / 2]; })()`);
  if (!c) return bad("nothing to tap", sel);
  for (const type of ["mouseMoved", "mousePressed", "mouseReleased"]) await cdp("Input.dispatchMouseEvent", { type, x: c[0], y: c[1], button: "left", clickCount: 1 });
};
// the stand-in wallet: records every call, answers as Adena does (status, type, data): with commit, once the
// transaction ran in a block (a height); without it, as soon as a node queued it (no height). dev/authflow.mjs
// drives the failure paths.
const WALLET = (addr, chain) => `(() => {
  const S = window.__adena = { calls: [], addr: ${JSON.stringify(addr)}, chain: ${JSON.stringify(chain)} };
  const ok = (type, data) => Promise.resolve({ status: "success", type, code: 0, message: "", data });
  window.adena = {
    AddEstablish: n => { S.calls.push(["AddEstablish", n]); return ok("CONNECTION_SUCCESS", {}); },
    GetAccount: () => ok("GET_ACCOUNT", { address: S.addr, chainId: S.chain }),
    GetNetwork: () => ok("GET_NETWORK", { chainId: S.chain, networkName: S.chain === "dev" ? "Gno.land Local" : S.chain }),
    SwitchNetwork: c => { S.calls.push(["SwitchNetwork", c]); S.chain = c; return ok("SWITCH_NETWORK_SUCCESS", { chainId: c }); },
    DoContract: p => { S.calls.push(["DoContract", JSON.parse(JSON.stringify(p))]);
      const hash = Array.from({ length: 32 }, (_, i) => i.toString(16).padStart(2, "0")).join("").toUpperCase();
      return new Promise(r => setTimeout(() => r({ status: "success", type: "TRANSACTION_SUCCESS", code: 0, message: "",
        data: p.commit === true ? { hash, height: "2070000", check_tx: { ResponseBase: { Error: null } }, deliver_tx: { ResponseBase: { Error: null } } }
          : { hash, error: null, data: null, Log: "" } }), 400)); },
    On: () => true };
})()`;
let script = null;
// a phone or tablet says so in its user agent, and the pages go by that, not by a touch screen (a touch laptop is a
// computer); a computer gets headless Chrome's own back
const DESK = (await cdp("Browser.getVersion")).result?.userAgent || await ev("navigator.userAgent");
const PHONE = "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36";
const device = phone => cdp("Emulation.setUserAgentOverride", phone
  ? { userAgent: PHONE, userAgentMetadata: { platform: "Android", platformVersion: "14", architecture: "", model: "Pixel 8", mobile: true } }
  : { userAgent: DESK, userAgentMetadata: { platform: "Linux", platformVersion: "", architecture: "x86", model: "", mobile: false } });
async function page(url, { w = 1440, h = 900, scheme = "dark", wallet = null, mobile = false, touch = mobile, fixture = true } = {}) {
  if (script) await cdp("Page.removeScriptToEvaluateOnNewDocument", { identifier: script });
  script = wallet ? (await cdp("Page.addScriptToEvaluateOnNewDocument", { source: WALLET(...wallet) })).result.identifier : null;
  await cdp(fixture ? "Fetch.enable" : "Fetch.disable", fixture ? { patterns: [{ urlPattern: "*/api/auth*" }] } : {});
  await cdp("Emulation.setDeviceMetricsOverride", { width: w, height: h, deviceScaleFactor: mobile ? 2 : 1, mobile });
  await cdp("Emulation.setTouchEmulationEnabled", { enabled: touch, maxTouchPoints: touch ? 5 : 1 });
  await device(mobile);
  await cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: scheme }, { name: "prefers-reduced-motion", value: "no-preference" }] });
  await cdp("Page.navigate", { url: URL0 }); await sleep(250);
  await ev(`localStorage.clear()`);
  await cdp("Page.navigate", { url }); await sleep(1100);
}
const wide = () => ev(`document.documentElement.scrollWidth > innerWidth + 1`);
const calls = () => ev(`JSON.stringify(window.__adena?.calls || [])`).then(JSON.parse);
const wrap = b64 => { const raw = Buffer.from(b64, "base64"); return Buffer.concat([Buffer.from([0x0a, raw.length]), raw]).toString("base64"); };

await cdp("Runtime.enable"); await cdp("Page.enable"); await cdp("Log.enable");
const AUTH = URL0 + "tools/auth";

// 1. every state at computer sizes, both themes
for (const scheme of ["dark", "light"]) for (const [name, w, h] of [["1280", 1280, 800], ["1440", 1440, 900], ["1920", 1920, 1080], ["narrow", 900, 760]]) {
  const tag = `${name}-${scheme}`;
  removed = new Set();
  await page(AUTH, { w, h, scheme, wallet: [W, "gnoland-1"] });
  await shot(`${tag}-1-gate`);
  const top = sel => ev(`(() => { const r = document.querySelector("${sel}").getBoundingClientRect(); return JSON.stringify([r.left, r.top + scrollY, r.width, r.height]); })()`);  // page position, scroll aside
  const head0 = await top(".au-panel");
  await tap("#connect"); await sleep(1400);
  await shot(`${tag}-2-list`);
  const n = await ev(`document.querySelectorAll(".au-row").length`);
  if (n !== 8) bad(tag, "rows", n);
  if (await ev(`document.body.innerHTML.includes("<b>not bold</b>") || !!document.querySelector(".au-list b:not(.au-empty b)")`)) bad(tag, "chain text became markup");
  const heights = await ev(`JSON.stringify([...new Set([...document.querySelectorAll(".au-row")].map(r => r.offsetHeight))])`);
  if (heights !== "[68]") bad(tag, "row heights", heights);
  if (await wide()) bad(tag, "horizontal scroll");
  const head1 = await top(".au-panel");
  if (head0 !== head1) bad(tag, "panel moved", head0, head1);
  await ev(`document.querySelectorAll(".au-row")[3].dispatchEvent(new MouseEvent("mouseenter"))`); await sleep(300);
  await shot(`${tag}-3-hover`);
  if (name === "1440") {
    // one revoke: a session key, by its own message
    const count0 = await top(".au-head");
    await tap(".au-row .au-x"); removed.add("s:" + FIXTURE.sessions[0].addr); await sleep(250);
    await shot(`${tag}-4-signing`); await sleep(900);
    await shot(`${tag}-5-revoked`);
    const c = (await calls()).filter(x => x[0] === "DoContract");
    const want = [{ type: "/auth.m_revoke_session", value: { creator: W, session_key: { type_url: "/tm.PubKeySecp256k1", value: wrap(KEY) } } }];
    if (JSON.stringify(c[0]?.[1]) !== JSON.stringify({ messages: want, memo: "", commit: true })) bad(tag, "one revoke sent", JSON.stringify(c[0]?.[1]));
    const link = await ev(`document.querySelector("#status a")?.getAttribute("href")`);
    if (link !== "/?q=000102030405060708090A0B0C0D0E0F101112131415161718191A1B1C1D1E1F&net=main") bad(tag, "tx link", link);
    await sleep(1500);
    if (await ev(`document.querySelectorAll(".au-row").length`) !== 7) bad(tag, "after recheck", await ev(`document.querySelectorAll(".au-row").length`));
    const count1 = await top(".au-head");
    if (count0 !== count1) bad(tag, "count line moved", count0, count1);
    // Revoke all: one message for every session key, in a transaction of its own, then one per approval
    await tap("#all");
    for (const s of FIXTURE.sessions) removed.add("s:" + s.addr);
    for (const a of FIXTURE.approvals) removed.add("a:" + a.spender + a.pkg);
    await sleep(1400); await shot(`${tag}-6-all`);
    const all = (await calls()).filter(x => x[0] === "DoContract").slice(1, 3).map(x => x[1]);
    const call = (pkg, func, args) => ({ type: "/vm.m_call", value: { caller: W, send: "", pkg_path: pkg, func, args } });
    const wantAll = [{ messages: [{ type: "/auth.m_revoke_all_sessions", value: { creator: W } }], memo: "", commit: true }, { messages: [
      call("gno.land/r/gnoland/wugnot", "Approve", [POOL, "0"]), call("gno.land/r/gnoswap/gns", "Approve", [ROUTER, "0"]),
      call("gno.land/r/demo/defi/grc20factory", "Approve", ["PERUN", ROUTER, "0"]),
      call("gno.land/r/gnoswap/gnft", "SetApprovalForAll", ["g1q6d4ns7zkr492rgl0pcgf5ajaf2dlz0nnptky3", "false"])], memo: "", commit: true }];
    if (JSON.stringify(all) !== JSON.stringify(wantAll)) bad(tag, "revoke all sent", JSON.stringify(all));
    await sleep(1500); await shot(`${tag}-7-empty`);
    if (!(await ev(`document.querySelector(".au-empty")?.textContent || ""`)).includes("All clear")) bad(tag, "empty state");
  }
}
// 2. the other gates: another network (and switching), no wallet at all
await page(AUTH, { wallet: [W, "dev"] }); await tap("#connect"); await sleep(900);
await shot("1440-dark-8-network");
if (!(await ev(`document.getElementById("gate-h").textContent`)).includes("Gno.land Local")) bad("network gate");
await tap("#gate-btns .au-btn"); await sleep(1500);
if (JSON.stringify((await calls()).find(x => x[0] === "SwitchNetwork")) !== JSON.stringify(["SwitchNetwork", "gnoland-1"])) bad("switch network");
if (await ev(`document.getElementById("v-list").hidden`)) bad("list after switching");
// a wallet that moved to another network after the list was read sends nothing
await page(AUTH, { wallet: [W, "gnoland-1"] }); await tap("#connect"); await sleep(1400);
await ev(`window.__adena.chain = "onyx-1"`); await tap(".au-row .au-x"); await sleep(700);
if ((await calls()).some(x => x[0] === "DoContract") || !(await ev(`document.getElementById("status").textContent`)).includes("changed network"))
  bad("network moved before signing", await ev(`document.getElementById("status").textContent`));
await page(AUTH, {}); await sleep(2300);
await shot("1440-dark-9-no-wallet");
if (!(await ev(`document.getElementById("gate-h").textContent`)).includes("not in this browser")) bad("no wallet gate");
// 3. a phone or tablet without Adena gets one line and no Tools on the search page; with Adena there after all, the
// tool; a touch laptop is a computer: Tools, and the tool
for (const scheme of ["dark", "light"]) {
  await page(AUTH, { w: 390, h: 844, scheme, mobile: true });
  await shot(`phone-${scheme}-auth`);
  if (!(await ev(`document.body.classList.contains("au-hand")`))) bad("phone note", scheme);
  if (await wide()) bad("phone horizontal scroll", scheme);
  await page(URL0, { w: 390, h: 844, scheme, mobile: true }); await sleep(1000);
  if (await ev(`getComputedStyle(document.getElementById("tools")).display !== "none"`)) bad("Tools on a phone", scheme);
  await page(AUTH, { w: 390, h: 844, scheme, mobile: true, wallet: [W, "gnoland-1"] }); await tap("#connect"); await sleep(1400);
  await shot(`phone-${scheme}-adena`);
  if (await ev(`document.body.classList.contains("au-hand") || !document.querySelector(".au-row")`)) bad("phone with Adena: no tool", scheme);
  if (await wide()) bad("phone with Adena horizontal scroll", scheme);
  await page(URL0, { w: 1366, h: 768, scheme, touch: true });
  if (await ev(`getComputedStyle(document.getElementById("tools")).display === "none"`)) bad("no Tools on a touch laptop", scheme);
  await page(AUTH, { w: 1366, h: 768, scheme, touch: true, wallet: [W, "gnoland-1"] }); await tap("#connect"); await sleep(1400);
  await shot(`1366-${scheme}-touch`);
  if (await ev(`document.body.classList.contains("au-hand") || !document.querySelector(".au-row")`)) bad("touch laptop: no tool", scheme);
}
// 3b. narrow computer windows (a window snapped to part of a screen): the top bar's parts never cover each other
for (const scheme of ["dark", "light"]) for (const w of [640, 420]) {
  removed = new Set();
  await page(AUTH, { w, h: 900, scheme, wallet: [W, "gnoland-1"] }); await tap("#connect"); await sleep(1400);
  await shot(`${w}-${scheme}-list`);
  const hit = await ev(`(() => { const p = [...document.querySelectorAll(".au-back, .au-title, .au-side > *")].filter(e => e.offsetWidth).map(e => e.getBoundingClientRect());
    return p.some((a, i) => p.some((b, j) => i < j && a.right > b.left && b.right > a.left && a.bottom > b.top && b.bottom > a.top)); })()`);
  if (hit) bad(`${w}-${scheme}`, "top bar parts overlap");
  if (await wide()) bad(`${w}-${scheme}`, "horizontal scroll");
}
// 4. the Tools menu on the search page, computers
for (const scheme of ["dark", "light"]) {
  await page(URL0, { w: 1440, h: 900, scheme });
  await tap("#tools-btn"); await sleep(400);
  await shot(`1440-${scheme}-tools`);
  if (await ev(`getComputedStyle(document.getElementById("tools-menu")).visibility`) !== "visible")
    bad("menu did not open", scheme, await ev(`JSON.stringify([getComputedStyle(document.getElementById("tools")).display, matchMedia("(hover: none)").matches, matchMedia("(pointer: coarse)").matches, document.getElementById("tools").className])`));
  await tap(".tl-item"); await sleep(1200);
  if (!(await ev(`location.pathname`)).startsWith("/tools/auth")) bad("menu link", scheme);
}
// 5. a transaction link opens the search on it
await page(URL0 + "?q=AD7D3390&net=main", { w: 1440, h: 900 }); await sleep(900);
await shot("1440-dark-txlink");
if (await ev(`location.search`) !== "" || !(await ev(`document.body.classList.contains("open")`)) || await ev(`document.getElementById("q").value`) !== "AD7D3390") bad("tx link search");
// 6. the real API for a real wallet
await page(AUTH, { w: 1440, h: 900, wallet: [REAL, "gnoland-1"], fixture: false });
await tap("#connect"); await sleep(6000);
await shot("1440-dark-real");
console.log("real wallet:", await ev(`document.querySelector(".au-count").textContent + " | " + document.getElementById("status").textContent`));
await page(AUTH, { w: 1440, h: 900, scheme: "light", wallet: [REAL, "gnoland-1"], fixture: false });
await tap("#connect"); await sleep(6000);
await shot("1440-light-real");

console.log(fails ? `${fails} checks failed` : "all checks passed");
console.log(logs.length ? logs.join("\n") : "no console errors");
ws.close(); chrome.kill(); await new Promise(r => chrome.on("exit", r)); await sleep(300); rmSync(PROFILE, { recursive: true, force: true, maxRetries: 5 });
process.exit(fails ? 1 : 0);
