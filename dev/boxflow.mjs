// The search box in headless Chrome, with answers held back as a far-away visitor gets them: Enter opens the first result
// of what the box says, also when it is pressed before the answer; after a page opens, typing or clicking the box shows
// results again, and the keys scroll the page. Asserts only; the screenshots are dev/shot.mjs.
//   node --experimental-websocket dev/boxflow.mjs [--url URL] [--port N]
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";

const A = process.argv.slice(2), opt = (k, d) => { const i = A.indexOf(k); return i < 0 ? d : A[i + 1]; };
const URL0 = opt("--url", "http://127.0.0.1:8961/"), PORT = +opt("--port", 9900 + Math.floor(Math.random() * 80)), PROFILE = mkdtempSync("/tmp/gsb-");
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--hide-scrollbars", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${PROFILE}`, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let tab;
for (let i = 0; i < 50 && !tab; i++) {
  try { tab = (await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()).find(t => t.type === "page"); } catch { await sleep(200); }
}
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener("open", r));
let seq = 0, fails = 0, passes = 0, scene = "", hold = 0, status = 200;
const waiting = new Map(), logs = [];
const ok = (cond, what, ...more) => { if (cond) passes++; else { fails++; console.log("FAIL", scene, "|", what, ...more); } };
const cdp = (method, params = {}) => new Promise(r => { const id = ++seq; waiting.set(id, r); ws.send(JSON.stringify({ id, method, params })); });
const ev = async expr => (await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;
// a stand-in index: every word finds one realm named after it, "nothing" finds none
const FOUND = { gnoswap: "gno.land/r/gnoswap/gns", govdao: "gno.land/r/gov/dao", wallet: "gno.land/r/demo/wallet" };
ws.addEventListener("message", async m => {
  const d = JSON.parse(m.data);
  if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  if (d.method === "Runtime.exceptionThrown") logs.push(scene + ": " + d.params.exceptionDetails.exception?.description);
  if (d.method !== "Fetch.requestPaused") return;
  const u = new URL(d.params.request.url), q = u.searchParams.get("q") || "", st = u.pathname === "/api/search" ? status : 200;
  if (u.pathname === "/api/search") await sleep(hold);
  const url = FOUND[q] || (q && q !== "nothing" ? "gno.land/r/x/" + q.replace(/\W/g, "") : "");
  const body = u.pathname === "/api/search" ? { results: url ? [{ url, realm: url, kind: "realm", title: q, snippet: q }, { url: url + "2", realm: url + "2", kind: "realm", title: q + " 2", snippet: q }] : [], more: false, height: 5 }
    : { url: u.searchParams.get("u"), md: "# Page\n\n" + "line\n\n".repeat(400), live: true };
  cdp("Fetch.fulfillRequest", { requestId: d.params.requestId, responseCode: st, body: Buffer.from(JSON.stringify(body)).toString("base64"),
    responseHeaders: [{ name: "Content-Type", value: "application/json" }] }).catch(() => {});
});
const key = async (k, code = k, text = "") => { for (const type of ["keyDown", "keyUp"]) await cdp("Input.dispatchKeyEvent", { type, key: k, code, text: type === "keyDown" ? text : "", windowsVirtualKeyCode: { Enter: 13, PageDown: 34, ArrowDown: 40, Escape: 27 }[k] || 0 }); };
const enter = () => key("Enter", "Enter", "\r"), type = async s => { for (const ch of s) { await cdp("Input.insertText", { text: ch }); await sleep(25); } };
const clickBox = async () => { const [x, y] = await ev(`(() => { const r = document.getElementById("q").getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()`);
  for (const t of ["mousePressed", "mouseReleased"]) await cdp("Input.dispatchMouseEvent", { type: t, x, y, button: "left", clickCount: 1 }); };
const empty = () => ev(`(() => { const q = document.getElementById("q"); q.focus(); q.select(); })()`);
const at = () => ev(`(() => ({ reading: document.body.classList.contains("reading"), page: document.getElementById("src").textContent, box: document.getElementById("q").value,
  typing: document.activeElement === document.getElementById("q"), first: document.querySelector(".rs-u")?.textContent || "", scroll: document.getElementById("reader").scrollTop }))()`);
async function fresh(ms) { hold = 0; status = 200; await cdp("Page.navigate", { url: URL0 }); await sleep(900); hold = ms; await key("/", "Slash", "/"); await sleep(200); }

await cdp("Runtime.enable"); await cdp("Page.enable");
await cdp("Fetch.enable", { patterns: [{ urlPattern: "*/api/search*" }, { urlPattern: "*/api/page*" }] });
await cdp("Emulation.setDeviceMetricsOverride", { width: 1280, height: 720, deviceScaleFactor: 1, mobile: false });

for (const ms of [0, 60, 300, 900]) {
  scene = `Enter at once, answers ${ms} ms away`;
  await fresh(ms); await type("govdao"); await enter(); await sleep(ms + 400);
  let s = await at(); ok(s.reading && s.page === "/r/gov/dao", "opens the first result of what was typed", s);
  scene += ", second search"; await empty(); await sleep(150); await type("wallet"); await enter(); await sleep(ms + 400);
  s = await at(); ok(s.reading && s.page === "/r/demo/wallet", "not the result of the search before", s);
}
scene = "typing on after a page opened";
await fresh(0); await type("gnoswap"); await sleep(300); await enter(); await sleep(400);
let s = await at(); ok(s.reading && !s.typing, "a page is open and the box let go", s);
await key("PageDown", "PageDown"); await sleep(400); s = await at(); ok(s.scroll > 100, "PageDown scrolls the page", s);
await clickBox(); await sleep(300); s = await at(); ok(!s.reading && s.typing && s.first === "/r/gnoswap/gns", "a click on the box shows the results", s);
await empty(); await type("wallet"); await sleep(400); s = await at(); ok(!s.reading && s.first === "/r/demo/wallet", "and typing searches in sight", s);
await enter(); await sleep(400); await ev(`history.back()`); await sleep(400); s = await at(); ok(!s.reading && s.typing, "Back from a page Enter opened: the caret is in the box", s);
await key("ArrowDown", "ArrowDown"); await enter(); await sleep(400); s = await at(); ok(s.reading && s.page === "/r/demo/wallet2", "arrow and Enter open the second result", s);
await ev(`document.getElementById("q").focus()`); await sleep(100); await type("x"); await sleep(300); s = await at(); ok(!s.reading && s.box.endsWith("x"), "typing with a page open shows results", s);

scene = "changed after Enter"; await fresh(500); await type("govdao"); await enter(); await sleep(100); await type("s"); await sleep(1100);
s = await at(); ok(!s.reading, "the text changed, so nothing opens by itself", s);
scene = "nothing found"; await fresh(100); await type("nothing"); await enter(); await sleep(500); await enter(); await sleep(300); s = await at(); ok(!s.reading, "stays on the search", s);
scene = "busy, then again"; await fresh(50); status = 503; await type("govdao"); await enter(); await sleep(400); s = await at(); ok(!s.reading, "a busy answer opens nothing", s);
status = 200; await enter(); await sleep(500); s = await at(); ok(s.reading && s.page === "/r/gov/dao", "Enter again asks again and opens it", s);
scene = "phone"; await cdp("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 1, mobile: true }); await cdp("Emulation.setTouchEmulationEnabled", { enabled: true });
await fresh(300); await type("govdao"); await enter(); await sleep(900); s = await at(); ok(s.reading && !s.typing, "the page opens and the keyboard goes", s);
await ev(`history.back()`); await sleep(400); s = await at(); ok(!s.reading && !s.typing, "Back does not bring the keyboard up", s);

console.log(`${passes} passed, ${fails} failed`); console.log(logs.length ? logs.join("\n") : "no console errors");
ws.close(); chrome.kill(); await new Promise(r => chrome.on("exit", r)); await sleep(300); rmSync(PROFILE, { recursive: true, force: true, maxRetries: 5 });
process.exit(fails || logs.length ? 1 : 0);
