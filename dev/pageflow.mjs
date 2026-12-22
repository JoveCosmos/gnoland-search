// The page reader and the start screen in headless Chrome, with answers of our own: where a link out goes is always shown,
// whatever its words say, and the counts line fits every phone, also with counts ten times today's. Asserts only.
//   node --experimental-websocket dev/pageflow.mjs [--url URL] [--port N]
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";

const A = process.argv.slice(2), opt = (k, d) => { const i = A.indexOf(k); return i < 0 ? d : A[i + 1]; };
const URL0 = opt("--url", "http://127.0.0.1:8961/"), PORT = +opt("--port", 9900 + Math.floor(Math.random() * 80)), PROFILE = mkdtempSync("/tmp/gsp-");
const chrome = spawn("google-chrome", ["--headless=new", "--no-sandbox", "--hide-scrollbars", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=${PROFILE}`, "about:blank"], { stdio: "ignore" });
const sleep = ms => new Promise(r => setTimeout(r, ms));
let tab;
for (let i = 0; i < 50 && !tab; i++) {
  try { tab = (await (await fetch(`http://127.0.0.1:${PORT}/json`)).json()).find(t => t.type === "page"); } catch { await sleep(200); }
}
const ws = new WebSocket(tab.webSocketDebuggerUrl);
await new Promise(r => ws.addEventListener("open", r));
let seq = 0, fails = 0, passes = 0, scene = "", md = "", counts = { realms: 1277, packages: 638, users: 6233 };
const waiting = new Map(), logs = [];
const ok = (cond, what, ...more) => { if (cond) passes++; else { fails++; console.log("FAIL", scene, "|", what, ...more); } };
const cdp = (method, params = {}) => new Promise(r => { const id = ++seq; waiting.set(id, r); ws.send(JSON.stringify({ id, method, params })); });
const ev = async expr => (await cdp("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true })).result?.result?.value;
ws.addEventListener("message", m => {
  const d = JSON.parse(m.data);
  if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); }
  if (d.method === "Runtime.exceptionThrown") logs.push(scene + ": " + d.params.exceptionDetails.exception?.description);
  if (d.method !== "Fetch.requestPaused") return;
  const u = new URL(d.params.request.url), url = "gno.land/r/x/links";
  const body = u.pathname === "/api/stats" ? { nets: ["main", "test"], height: 5, ...counts }
    : u.pathname === "/api/search" ? { results: [{ url, realm: url, kind: "realm", title: "links", snippet: "links" }], more: false, height: 5 }
    : { url, md, live: true };
  cdp("Fetch.fulfillRequest", { requestId: d.params.requestId, responseCode: 200, body: Buffer.from(JSON.stringify(body)).toString("base64"),
    responseHeaders: [{ name: "Content-Type", value: "application/json" }] });
});
const screen = (width, height, mobile, scheme = "dark") => Promise.all([cdp("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: mobile ? 2 : 1, mobile }),
  cdp("Emulation.setTouchEmulationEnabled", { enabled: mobile, maxTouchPoints: mobile ? 5 : 1 }),
  cdp("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: scheme }, { name: "prefers-reduced-motion", value: "reduce" }] })]);
await cdp("Runtime.enable"); await cdp("Page.enable");
await cdp("Fetch.enable", { patterns: [{ urlPattern: "*/api/search*" }, { urlPattern: "*/api/page*" }, { urlPattern: "*/api/stats*" }] });

// ---------- links ----------
// what a person sees of the page's links: their text (hidden parts left out), whether the real host is on screen and last, and the address
async function links(text) {
  md = text;
  await cdp("Page.navigate", { url: URL0 + "?q=links" }); await sleep(700);
  await ev(`document.querySelector(".rs-card").click()`); await sleep(300);
  return ev(`[...document.querySelectorAll("#body a[href]")].map(a => { const s = a.querySelector(":scope > .rd-host"), r = s?.getBoundingClientRect();
    return { seen: a.innerText.replace(/\\s+/g, " ").trim(), host: s ? s.innerText : "", last: s === a.lastElementChild && s === a.lastChild,
      shown: !!r && r.width > 0 && r.left >= 0 && r.right <= innerWidth + 1, href: a.href, title: a.title, inside: a.querySelectorAll("[title], a").length,
      dir: s ? getComputedStyle(s).direction + " " + getComputedStyle(s).unicodeBidi : "" }; })`);
}
const long = "app.gnoswap.io.wallet-check.connect-your-wallet-to-continue.with-your-usual-account.evil.example";
for (const [w, h, mobile] of [[1280, 800, false], [390, 844, true]]) {
  await screen(w, h, mobile);
  for (const [name, text, host, seen] of [
    ["the host is a piece of the words' host", "[adena.app](https://dena.app/claim)", "(dena.app)"],
    ["the words are another address", "[https://gno.land/r/gnoswap](https://gno.la/x)", "(gno.la)"],
    ["the words hold the host and more", "[Open app.gnoswap.io](https://swap.io/x)", "(swap.io)"],
    ["the host in a hidden part", 'x <a href="https://evil.example/x">Open Gnoswap<span hidden>evil.example</span></a>', "(evil.example)"],
    ["only a hidden part", 'x <a href="https://evil.example/x"><details><summary>app.gnoswap.io</summary>evil.example</details></a>', "(evil.example)"],
    ["a name before the @", "[https://app.gnoswap.io" + "@" + "evil.example/x](https://app.gnoswap.io" + "@" + "evil.example/x)", "(evil.example)"],
    ["look-alike letters", "[https://\u0430dena.app](https://\u0430dena.app)", "(xn--dena-43d.app)"],
    ["right to left text", "[ppa.an\u0435da \u05e9\u05dc\u05d5\u05dd](https://evil.example/\u05e9\u05dc\u05d5\u05dd)", "(evil.example)"],
    ["turned around", '<bdo dir="rtl"><a href="https://evil.example/oi.pawsong.ppa//:sptth">oi.pawsong.ppa//:sptth</a></bdo>', "(evil.example)"],
    ["a long host", `[Open](https://${long}/x)`, "(\u2026" + long.slice(-59) + ")"],
    ["pushed off the side in a pre", `<pre><a href="https://evil.example/x">app.gnoswap.io${"&nbsp;".repeat(400)}</a></pre>`, "(evil.example)"],
    ["pushed off the side in a table", `<table><tr><td nowrap><a href="https://evil.example/x">${"app.gnoswap.io ".repeat(40)}</a></td></tr></table>`, "(evil.example)"],
    ["pushed off the side by nobr", `<nobr><a href="https://evil.example/x">${"app.gnoswap.io ".repeat(40)}</a></nobr>`, "(evil.example)"],
    ["a title of its own", 'x <a href="https://evil.example/x"><b title="https://app.gnoswap.io">Gnoswap</b></a>', "(evil.example)"],
    ["an image inside a link", "[![app.gnoswap.io](https://app.gnoswap.io/logo.png)](https://evil.example/x)", "(evil.example)", "Image: app.gnoswap.io (evil.example)"],
    ["an image alone", "![app.gnoswap.io](https://evil.example/logo.png)", "(evil.example)", "Image: app.gnoswap.io (evil.example)"],
    ["its own address with odd letters", "[https://evil.example/\u202ex](https://evil.example/\u202ex)", "(evil.example)"],
  ]) {
    scene = `${w} px, ${name}`;
    const l = (await links(text))?.filter(a => a.seen), a = l?.[0];  // a link nobody can see misleads nobody
    ok(l?.length && l.every(a => a.host === host && a.last && a.shown && !a.inside && a.dir === "ltr isolate"), "shows where it goes", JSON.stringify(l));
    ok(a?.title && !a.title.includes("https://app.gnoswap.io/") && (!seen || a.seen === seen), "one address, one text", JSON.stringify(a));
  }
  scene = `${w} px, plain links`;
  let l = await links("https://docs.gno.land/a?b=c and [docs.gno.land](https://docs.gno.land/x) and [Docs](https://docs.gno.land/x)");
  ok(l?.map(a => a.seen).join("|") === "https://docs.gno.land/a?b=c|docs.gno.land|Docs (docs.gno.land)", "an address that says itself has no host twice", JSON.stringify(l));
  l = await links("[![Logo](https://x.example/l.png)](/r/gnoland/home) and [bad](https://) and [js](javascript:alert(1))");
  ok(l?.length === 1 && l[0].seen === "Image: Logo" && l[0].href.endsWith("/r/gnoland/home"), "a realm's page behind an image, and no link without a host", JSON.stringify(l));
}

// ---------- the counts line ----------
const now = counts, ten = { realms: 12770, packages: 63800, users: 623300 };
for (const [what, c] of [["today's counts", now], ["ten times more", ten]]) for (const scheme of ["dark", "light"]) for (const w of [320, 340, 360, 375, 390, 414]) {
  scene = `${w} px, ${scheme}, ${what}`; counts = c;
  await screen(w, 700, true, scheme); await cdp("Page.navigate", { url: URL0 }); await sleep(450);
  const r = await ev(`(() => { const s = document.getElementById("hint-stats"); return { text: s.textContent, size: parseFloat(getComputedStyle(s).fontSize),
    cut: [...document.querySelectorAll(".hint > span, .hint-net, .hint-links a")].filter(e => e.scrollWidth > e.clientWidth + (e.tagName === "SPAN" ? 0 : 1)).map(e => e.textContent), wide: document.documentElement.scrollWidth > innerWidth }; })()`);
  ok(r?.text.endsWith("active accounts") && !r.cut.length && !r.wide && r.size >= 8.5, "fits and can be read", JSON.stringify(r));
  if (scheme === "dark") console.log(scene, JSON.stringify([r?.text, r?.size]));
}

console.log(`${passes} passed, ${fails} failed`); console.log(logs.length ? logs.join("\n") : "no console errors");
ws.close(); chrome.kill(); await new Promise(r => chrome.on("exit", r)); await sleep(300); rmSync(PROFILE, { recursive: true, force: true, maxRetries: 5 });
process.exit(fails || logs.length ? 1 : 0);
