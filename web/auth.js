// Auth: what can act for a wallet, and taking it back. The page reads /api/auth (session keys, and token approvals
// that still hold, checked live) and builds every revoke message itself; the person's own wallet (Adena) shows each
// transaction and signs it, nothing is sent from here. Chain text (paths, names, amounts) only ever reaches the page
// as text nodes, never as HTML. Phone and tablet browsers take no wallet extension, so they get one line instead
// (body.au-hand) unless Adena is there after all; a touch laptop is a computer and gets the tool.
const $ = id => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; };
const short = a => a ? `${a.slice(0, 8)}…${a.slice(-4)}` : "";
// a path as people read it: without gno.land/, an address inside it cut to its ends (namespaces are addresses)
const path = p => (p || "").replace(/^gno\.land\//, "").replace(/g1[02-9ac-hj-np-z]{38}/g, a => `${a.slice(0, 6)}…${a.slice(-4)}`);
const day = s => new Date(s * 1000).toISOString().slice(0, 10);
const minute = s => new Date(s * 1000).toISOString().slice(0, 16).replace("T", " ") + " UTC";
const CHAINS = { "gnoland-1": "main", "onyx-1": "test" };  // Adena's network ids for the two networks searched here
const NETS = { main: { name: "Mainnet", chain: "gnoland-1" }, test: { name: "Testnet", chain: "onyx-1" } };
// revokes per transaction: each transaction is one check in Adena, and a dozen calls stay well inside any gas limit
const PER_TX = 12;
// A row a confirmed revoke took back stays off the list this long even if a recheck still lists it: the node this
// site reads may be a block behind the one the wallet sent to. Past that, the chain's answer stands.
const SETTLE_MS = 30000, SETTLE_RECHECK_MS = 5000;
const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
// A wallet call that answers at once (not one that waits for the person, like a signature): null after `ms`, so a
// wallet that stopped answering (an extension updated or reloaded under the open page) never leaves the page waiting.
const within = (call, ms = 10000) => new Promise(answer => {
  setTimeout(() => answer(null), ms);
  try { Promise.resolve(call()).then(answer, () => answer(null)); } catch { answer(null); }
});

let wallet = null, net = null, nets = ["main"], rows = [], more = false, busy = false, checkedAt = 0, checkedH = 0, done = null;
let late = "";  // what to say when the search's list of approvals stands behind the chain
let reads = 0, reading = false, settle = 0;  // the latest list read (only its answer is drawn), one in flight, its follow-up
const taken = new Map();  // row id -> when a confirmed revoke took it back (SETTLE_MS)

// ---------- day/night: theme.js applies it before first paint; the button flips it and the canvas follows ----------
$("theme").onclick = () => {
  const pick = document.documentElement.hasAttribute("data-dark") ? "light" : "dark";
  window.theme.remember(pick); window.theme.look(pick); orbit.theme();
};
matchMedia("(prefers-color-scheme: dark)").addEventListener("change", () => orbit.theme());

// ---------- the orbit: the wallet in the middle, each auth a star on its ring, its line carrying a pulse outward
// (the permission leaving the wallet); a scan sweeps while the chain is read, a revoked one is cut loose and drifts
// off, nothing given is a calm shield. It shows what the list says; the list is what screen readers get. ----------
const orbit = (() => {
  const cv = $("orbit"), g = cv.getContext("2d"), nodes = new Map();
  let W = 0, H = 0, DPR = 1, tok = {}, mode = "idle", hotId = null, dust = [], live = false;
  const RING = { session: 0, tok: 1, op: 2 }, SPEED = [.018, -.012, .008];
  function theme() {
    const s = getComputedStyle(document.documentElement), v = k => s.getPropertyValue(k).trim();
    tok = { session: v("--accent"), tok: v("--violet"), op: v("--amber"), danger: v("--danger"), dim: v("--dim"),
      ink: v("--ink"), bg: v("--bg"), ln: v("--ln"), card: v("--card-on"), mono: v("--mono") };
    draw();
  }
  function size() {
    const r = cv.getBoundingClientRect();
    DPR = Math.min(devicePixelRatio || 1, 2); W = r.width; H = r.height;
    cv.width = Math.round(W * DPR); cv.height = Math.round(H * DPR);
    dust = Array.from({ length: Math.round(Math.min(90, W * H / 9000)) }, () => ({ x: Math.random(), y: Math.random(), r: Math.random() * 1.1 + .3, p: Math.random() * 6.3 }));
    draw();
  }
  // the outer ring and its stars stay clear of the HUD lines at the top and bottom (a short stage, under 980px wide)
  const geo = () => { const R = Math.max(80, Math.min(W * .44, H * .42, (H / 2 - 60) / .92, 340)); return { x: W / 2, y: H / 2 + 4, R, rings: [R * .42, R * .68, R * .92] }; };
  // rows -> stars: a new star is born from the middle, a star whose row went is cut loose
  function set(list) {
    const now = performance.now(), ids = new Set(list.map(r => r.id)), per = [0, 0, 0], idx = [0, 0, 0];
    for (const [id, n] of nodes) if (!ids.has(id) && !n.gone) n.gone = now;
    for (const r of list) per[RING[r.kind]]++;
    for (const r of list) {
      const ring = RING[r.kind], n = nodes.get(r.id) || { id: r.id, born: now, phase: Math.random() };
      n.kind = r.kind; n.ring = ring; n.old = !!r.expired; n.label = r.label; n.gone = 0;
      const to = -Math.PI / 2 + (idx[ring]++ + (ring ? .5 : 0)) * Math.PI * 2 / per[ring];
      if (n.to === undefined || still) { n.from = n.to = to; n.moved = now; }
      else if (to !== n.to) { n.from = turn(n, now); n.to = to; n.moved = now; }  // the others close up the gap, gliding
      nodes.set(r.id, n);
    }
    draw();
  }
  function pending(ids, on) { for (const id of ids) { const n = nodes.get(id); if (n) n.pending = on; } draw(); }
  function hot(id) { hotId = id; draw(); }
  function turn(n, t) {  // the slot angle, on its way from the last slot to the new one by the short way round
    const f = Math.min(1, (t - n.moved) / 700), d = ((n.to - n.from + Math.PI * 3) % (Math.PI * 2)) - Math.PI;
    return n.from + d * (1 - Math.pow(1 - f, 3));
  }
  function where(n, t) {
    const o = geo(), b = Math.min(1, (t - n.born) / 650), e = 1 - Math.pow(1 - b, 3), a = turn(n, t) + (still ? 0 : t / 1000 * SPEED[n.ring]);
    const go = n.gone ? Math.min(1, (t - n.gone) / 1100) : 0, r = o.rings[n.ring] * (.15 + .85 * e) + go * 70;
    return { x: o.x + Math.cos(a) * r, y: o.y + Math.sin(a) * r, a, e, go };
  }
  function pick(x, y) {
    const t = performance.now(); let best = null, bd = 18;
    for (const n of nodes.values()) { if (n.gone) continue; const p = where(n, t), d = Math.hypot(p.x - x, p.y - y); if (d < bd) { bd = d; best = n.id; } }
    return best;
  }
  const alpha = (hex, a) => { const c = hex.replace("#", ""); if (c.length !== 6) return hex; return `rgba(${parseInt(c.slice(0, 2), 16)},${parseInt(c.slice(2, 4), 16)},${parseInt(c.slice(4, 6), 16)},${a})`; };
  function glyph(kind, x, y, s, fill, line) {
    g.beginPath();
    if (kind === "session") { g.moveTo(x, y - s); g.lineTo(x + s, y); g.lineTo(x, y + s); g.lineTo(x - s, y); g.closePath(); }
    else if (kind === "op") { for (let i = 0; i < 6; i++) { const a = Math.PI / 6 + i * Math.PI / 3; g[i ? "lineTo" : "moveTo"](x + Math.cos(a) * s, y + Math.sin(a) * s); } g.closePath(); }
    else g.arc(x, y, s * .85, 0, 6.283);
    if (fill) { g.fillStyle = fill; g.fill(); }
    if (line) { g.strokeStyle = line; g.lineWidth = 1.4; g.stroke(); }
  }
  function frame(t) {
    if (!W) return;
    g.setTransform(DPR, 0, 0, DPR, 0, 0); g.clearRect(0, 0, W, H);
    const o = geo(), ln = a => `rgba(${tok.ln},${a})`, rot = still ? 0 : t / 1000 * .02;
    // glow, dust and the drafting rings
    const gl = g.createRadialGradient(o.x, o.y, 0, o.x, o.y, o.R * 1.1);
    gl.addColorStop(0, ln(.10)); gl.addColorStop(1, ln(0)); g.fillStyle = gl; g.fillRect(0, 0, W, H);
    for (const d of dust) { g.fillStyle = ln((still ? .5 : .3 + .3 * Math.sin(t / 900 + d.p)) * .7); g.beginPath(); g.arc(d.x * W, d.y * H, d.r, 0, 6.283); g.fill(); }
    g.lineWidth = 1;
    for (let i = 0; i < 12; i++) {
      const a = rot + i * Math.PI / 6; g.strokeStyle = ln(.05); g.beginPath();
      g.moveTo(o.x + Math.cos(a) * o.R * .2, o.y + Math.sin(a) * o.R * .2); g.lineTo(o.x + Math.cos(a) * o.R, o.y + Math.sin(a) * o.R); g.stroke();
    }
    g.setLineDash([2, 6]);
    for (const r of o.rings) { g.strokeStyle = ln(.24); g.beginPath(); g.arc(o.x, o.y, r, 0, 6.283); g.stroke(); }
    g.setLineDash([]);
    for (let i = 0; i < 60; i++) {
      const a = -rot * 2 + i * Math.PI / 30, k = i % 5 ? 4 : 10, r0 = o.R * 1.02;
      g.strokeStyle = ln(i % 5 ? .16 : .34); g.beginPath();
      g.moveTo(o.x + Math.cos(a) * r0, o.y + Math.sin(a) * r0); g.lineTo(o.x + Math.cos(a) * (r0 + k), o.y + Math.sin(a) * (r0 + k)); g.stroke();
    }
    // the scan: a sweep and rings sent out from the wallet
    if (mode === "scan") {
      const a = (t / 1000 * 2.4) % 6.283, sw = g.createConicGradient(a - .9, o.x, o.y);
      sw.addColorStop(0, ln(0)); sw.addColorStop(.14, ln(.26)); sw.addColorStop(.145, ln(0)); sw.addColorStop(1, ln(0));
      g.fillStyle = sw; g.beginPath(); g.arc(o.x, o.y, o.R, 0, 6.283); g.fill();
      for (let k = 0; k < 2; k++) { const f = ((t / 1400) + k / 2) % 1; g.strokeStyle = ln((1 - f) * .45); g.beginPath(); g.arc(o.x, o.y, 26 + f * o.R, 0, 6.283); g.stroke(); }
    }
    // nothing given: a shield around the wallet
    if (mode === "empty") {
      for (const [r, a, dash] of [[54, .9, []], [68, .35, [3, 7]]]) {
        g.setLineDash(dash); g.strokeStyle = ln(a); g.lineWidth = 1.5; g.beginPath();
        for (let i = 0; i < 6; i++) { const q = (r === 68 ? rot * 3 : 0) + i * Math.PI / 3 - Math.PI / 2; g[i ? "lineTo" : "moveTo"](o.x + Math.cos(q) * r, o.y + Math.sin(q) * r); }
        g.closePath(); g.stroke();
      }
      g.setLineDash([]); g.lineWidth = 1;
      g.fillStyle = tok.dim; g.font = `500 11px ${tok.mono}`; g.textAlign = "center"; g.textBaseline = "top";
      g.fillText("ALL CLEAR", o.x, Math.min(H - 40, o.y + 92));
    }
    // the stars, their lines and pulses
    const many = nodes.size > 10 || W < 520;
    for (const n of nodes.values()) {
      const p = where(n, t), col = n.pending ? tok.danger : n.old ? tok.dim : tok[n.kind];
      if (p.go >= 1) { nodes.delete(n.id); continue; }
      const fade = 1 - p.go, hotN = n.id === hotId, c0 = 26, dx = Math.cos(p.a), dy = Math.sin(p.a);
      const sx = o.x + dx * c0, sy = o.y + dy * c0, mx = (sx + p.x) / 2, my = (sy + p.y) / 2, cut = p.go * 26;
      g.globalAlpha = fade * p.e; g.lineWidth = hotN || n.pending ? 1.8 : 1.1;
      const lg = g.createLinearGradient(sx, sy, p.x, p.y); lg.addColorStop(0, alpha(col, .06)); lg.addColorStop(1, alpha(col, n.old ? .35 : .7));
      g.strokeStyle = lg; if (n.pending || n.old) g.setLineDash([5, 4]);
      if (n.gone) {  // cut in the middle, both ends pulled back
        g.beginPath(); g.moveTo(sx, sy); g.lineTo(mx - dx * cut, my - dy * cut); g.stroke();
        g.beginPath(); g.moveTo(mx + dx * cut, my + dy * cut); g.lineTo(p.x, p.y); g.stroke();
      } else { g.beginPath(); g.moveTo(sx, sy); g.lineTo(p.x, p.y); g.stroke(); }
      g.setLineDash([]);
      if (!n.gone && !n.old && !still) {
        const f = (t / 1000 * .42 + n.phase) % 1;
        g.globalAlpha = fade * p.e * (1 - f) * .95; g.fillStyle = col;
        g.beginPath(); g.arc(sx + (p.x - sx) * f, sy + (p.y - sy) * f, n.pending ? 2.8 : 2.2, 0, 6.283); g.fill();
      }
      if (n.gone) {  // sparks where it was cut
        g.fillStyle = col;
        for (let k = 0; k < 7; k++) { const q = n.phase * 9 + k * .9, d = p.go * 34; g.globalAlpha = fade * .8; g.beginPath(); g.arc(mx + Math.cos(q) * d, my + Math.sin(q) * d, 1.4, 0, 6.283); g.fill(); }
      }
      g.globalAlpha = fade * p.e; g.shadowColor = col; g.shadowBlur = n.old ? 0 : hotN ? 22 : 12;
      const s = (hotN ? 9 : 6.5) * (.6 + .4 * p.e);
      glyph(n.kind, p.x, p.y, s, n.old ? null : col, n.old ? col : null);
      g.shadowBlur = 0;
      if (hotN) {  // a lock-on: four brackets turning round the star
        const q0 = still ? 0 : t / 700, d = 17;
        g.strokeStyle = col; g.lineWidth = 1.5;
        for (let k = 0; k < 4; k++) { const q = q0 + k * Math.PI / 2; g.beginPath(); g.arc(p.x, p.y, d, q - .35, q + .35); g.stroke(); }
      }
      if ((!many || hotN) && n.label && !n.gone) {
        const lab = n.label.length > 26 ? n.label.slice(0, 25) + "…" : n.label, right = dx >= 0;
        g.font = `${hotN ? 600 : 500} 11px ${tok.mono}`; g.textBaseline = "middle"; g.textAlign = right ? "left" : "right";
        const lx = p.x + (right ? 14 : -14), ly = p.y;
        if (hotN) { const w = g.measureText(lab).width + 14; g.fillStyle = alpha(tok.card, .92); g.strokeStyle = col; g.lineWidth = 1;
          g.beginPath(); g.roundRect(right ? lx - 7 : lx - w + 7, ly - 11, w, 22, 6); g.fill(); g.stroke(); }
        g.fillStyle = hotN ? tok.ink : tok.dim; g.fillText(lab, lx, ly);
      }
      g.globalAlpha = 1;
    }
    // the wallet: a core with two arcs turning round it
    const core = g.createRadialGradient(o.x, o.y, 0, o.x, o.y, 64);
    core.addColorStop(0, ln(live ? .45 : .18)); core.addColorStop(1, ln(0));
    g.fillStyle = core; g.beginPath(); g.arc(o.x, o.y, 64, 0, 6.283); g.fill();
    const breathe = still ? 1 : .92 + .08 * Math.sin(t / 650);
    g.beginPath(); g.arc(o.x, o.y, 15 * breathe, 0, 6.283);
    if (live) { g.fillStyle = tok.session; g.shadowColor = tok.session; g.shadowBlur = 24; g.fill(); g.shadowBlur = 0; }
    else { g.strokeStyle = tok.session; g.lineWidth = 1.5; g.stroke(); }
    g.strokeStyle = ln(.5); g.lineWidth = 1; g.beginPath(); g.arc(o.x, o.y, 23, 0, 6.283); g.stroke();
    g.strokeStyle = tok.session; g.lineWidth = 2;
    for (const q of [rot * 6, rot * 6 + Math.PI]) { g.beginPath(); g.arc(o.x, o.y, 31, q, q + .9); g.stroke(); }
    g.lineWidth = 1;
    if (live) { g.fillStyle = tok.bg; g.font = `600 8.5px ${tok.mono}`; g.textAlign = "center"; g.textBaseline = "middle"; g.fillText("YOU", o.x, o.y + .5); }
  }
  let raf = 0;
  function loop(t) { frame(t); raf = still || document.hidden ? 0 : requestAnimationFrame(loop); }
  function draw() { if (still || !raf) frame(performance.now()); if (!still && !raf && !document.hidden) raf = requestAnimationFrame(loop); }
  document.addEventListener("visibilitychange", draw);
  cv.addEventListener("pointermove", e => { const r = cv.getBoundingClientRect(), id = pick(e.clientX - r.left, e.clientY - r.top); cv.style.cursor = id ? "pointer" : ""; if (id !== hotId) { hotId = id; light(id); draw(); } });
  cv.addEventListener("pointerleave", () => { hotId = null; light(null); draw(); });
  cv.addEventListener("click", e => { const r = cv.getBoundingClientRect(), id = pick(e.clientX - r.left, e.clientY - r.top); if (id) rowOf(id)?.scrollIntoView({ block: "nearest", behavior: still ? "auto" : "smooth" }); });
  new ResizeObserver(size).observe(cv);
  return { theme, set, pending, hot, mode: (m, on) => { mode = m; live = on; draw(); } };
})();

// ---------- the list ----------
const GLYPH = {
  session: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="15" r="4"/><path d="M11 12l9-9M16.5 6.5l3 3M14 9l2 2"/></svg>',
  tok: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><ellipse cx="12" cy="6.5" rx="7" ry="3"/><path d="M5 6.5V12c0 1.7 3.1 3 7 3s7-1.3 7-3V6.5M5 12v5.5c0 1.7 3.1 3 7 3s7-1.3 7-3V12"/></svg>',
  op: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"><rect x="4" y="4" width="7" height="7" rx="1.5"/><rect x="13" y="4" width="7" height="7" rx="1.5"/><rect x="4" y="13" width="7" height="7" rx="1.5"/><rect x="13" y="13" width="7" height="7" rx="1.5"/></svg>',
};
const glyphs = {};
for (const [k, svg] of Object.entries(GLYPH)) { const t = document.createElement("template"); t.innerHTML = svg; glyphs[k] = t.content.firstChild; }  // our own markup, never chain text

const rowOf = id => [...$("list").children].find(e => e.dataset && e.dataset.id === id);
function light(id) { for (const e of $("list").querySelectorAll(".au-row")) e.classList.toggle("hot", e.dataset.id === id); }

// what a session key may do, in words: its allowed routes and paths (chain text, shortened, never interpreted).
// The chain matches a path by whole segments (the path itself or anything under it), so vm/exec:gno.land and
// vm/exec:gno.land/r each reach every realm there is.
const any = p => p === "vm/exec" || /^vm\/exec:gno\.land(\/r)?\/?$/.test(p);
function scope(paths) {
  if (paths.includes("*")) return "Can do anything this wallet can";
  const calls = paths.filter(p => p.startsWith("vm/exec:") && !any(p)).map(p => path(p.slice(8))), out = [];
  if (paths.some(any)) out.push("calls any realm");
  else if (calls.length) out.push(`calls ${calls[0]}` + (calls.length > 1 ? ` and ${calls.length - 1} more` : ""));
  if (paths.includes("vm/run")) out.push("runs any code");  // a script of its own, calling any realm
  if (paths.includes("bank/send") || paths.includes("bank/multisend")) out.push("sends coins");
  const s = out.join(", ") || "Can do nothing";
  return s[0].toUpperCase() + s.slice(1);
}
// the same in a few characters, for the star's label
function brief(paths) {
  if (paths.includes("*")) return "anything";
  const call = paths.find(p => p.startsWith("vm/exec:") && !any(p));
  return paths.some(any) ? "any realm" : paths.includes("vm/run") ? "any code" : call ? path(call.slice(8))
    : paths.some(p => p.startsWith("bank/")) ? "sends coins" : paths.length ? paths[0] : "nothing";
}
// A session's spending limit counts the chain's own coins (fees, coins sent, what a realm's banker spends), not
// tokens: a key that may call realms or run code moves whatever tokens those realms let it, whatever its limit says.
const reaches = paths => paths.some(p => p === "*" || p === "vm/run" || p === "vm/exec" || p.startsWith("vm/exec:"));
function every(sec) {  // a spending period in words: "every 30 days", "every hour", "every 90 minutes"
  for (const [n, unit] of [[86400, "day"], [3600, "hour"], [60, "minute"]]) {
    const k = sec / n;
    if (Number.isInteger(k) || n === 60) { const r = Math.max(1, Math.round(k)); return r === 1 ? `every ${unit}` : `every ${r} ${unit}s`; }
  }
}
// the share of a spending limit used, when both are one amount of one coin ("3343379688ugnot" of "10000000000ugnot")
function used(s) {
  const c = x => /^(\d{1,30})([a-z][a-z0-9/:._-]{1,127})$/.exec(x || ""), u = c(s.used), l = c(s.limit);
  return u && l && u[2] === l[2] && BigInt(l[1]) > 0n ? Math.min(1, Number(BigInt(u[1]) * 1000n / BigInt(l[1])) / 1000) : null;
}
function sessionRow(s) {
  // the end first, then the limit: the row cuts what does not fit, which on a laptop was the end (2026-12-22), and
  // how much is used is the hairline under it
  const tok = reaches(s.paths);
  const spend = (s.limit_text ? (s.period ? `${s.limit_text} ${every(s.period).replace("every", "per")}` : `Up to ${s.limit_text}`) : tok ? "Spends no GNOT" : "Spends nothing")
    + (tok ? ", no token limit" : "");
  const until = s.expires ? (s.expired ? `Expired ${day(s.expires)}` : `Until ${day(s.expires)}`) : "No end date";
  // a key the chain holds but a revoke of one key cannot name (a multisig key: the list has none for it) goes back
  // only with every session key, and its button says so
  return { id: "s:" + s.addr, kind: "session", expired: s.expired, label: brief(s.paths), meter: s.expired ? null : used(s),
    title: scope(s.paths), detail: `${until}, ${spend[0].toLowerCase() + spend.slice(1)}`,
    tip: `Session key ${s.addr}\n${s.expires ? `${s.expired ? "Ended" : "Ends"} ${minute(s.expires)}` : "No end date"}\n${s.key ? "" : "Only Revoke all keys takes this one back, with every other session key\n"}${s.limit_text ? `${s.used_text || "Nothing"} used of ${s.limit_text}${s.period ? ` ${every(s.period)}` : ""}\n` : ""}`
      + `${tok ? "Its limit counts GNOT only: tokens it moves through the realms it may call are not counted\n" : ""}${s.paths.join("\n")}`,
    chip: s.expired ? "expired" : "", key: s.key || null, addr: s.addr, whole: !s.key };
}
function approvalRow(a) {
  // a token whose decimals are not known (null) has its amount in base units, never read as whole tokens
  const kind = a.shape === "operator" ? "op" : "tok", what = a.symbol || `${path(a.pkg)} tokens`, units = a.decimals == null && a.amount_text !== "unlimited";
  return { id: `a:${a.pkg}|${a.shape}|${a.ref}|${a.spender}`, kind, label: path(a.who) || short(a.spender),
    title: path(a.who) || short(a.spender),
    detail: kind === "op" ? `Can move every token of ${path(a.pkg)}` : units ? `Can spend ${a.amount_text} base units of ${what}` : `Can spend ${a.amount_text} ${what}`,
    tip: `${a.spender}\n${a.pkg}${kind !== "op" && units ? "\nThis token's decimals are not known here, so the amount is in its smallest unit" : ""}`,
    chip: a.checked ? "" : "not checked", pkg: a.pkg, shape: a.shape, ref: a.ref, spender: a.spender };
}
function rowEl(r) {
  const e = el("div", "au-row" + (r.kind === "tok" ? " tok" : r.kind === "op" ? " op" : "") + (r.expired ? " old" : ""));
  e.dataset.id = r.id; e.title = r.tip;
  const gl = el("div", "au-glyph"); gl.append(glyphs[r.kind].cloneNode(true));
  const t = el("div", "au-t"); t.append(el("span", null, r.title)); if (r.chip) t.append(el("span", "au-chip", r.chip));
  const txt = el("div", "au-txt"); txt.append(t, el("div", "au-d", r.detail));
  if (r.meter != null) { const m = el("div", "au-meter"), f = el("i"); f.style.setProperty("--f", r.meter); m.append(f); e.append(m); }
  // busy is aria-disabled, not disabled: a disabled button drops the keyboard's focus to the page's start
  const x = el("button", "au-x", r.whole ? "Revoke all keys" : "Revoke"); x.onclick = () => revoke([r], false);
  if (busy) x.setAttribute("aria-disabled", "true");
  // the button names its row in full: two approvals to one spender differ only in their detail line
  x.setAttribute("aria-label", r.whole ? `Revoke every session key, with this one: ${r.title}, ${r.detail}` : `Revoke: ${r.title}, ${r.detail}`);
  e.append(gl, txt, x);
  e.addEventListener("mouseenter", () => orbit.hot(r.id)); e.addEventListener("mouseleave", () => orbit.hot(null));
  e.addEventListener("focusin", () => { orbit.hot(r.id); light(r.id); }); e.addEventListener("focusout", () => { orbit.hot(null); light(null); });
  return e;
}
function draw() {
  // a keyboard user's place: the Revoke they were on, or the one that took its place, keeps the focus (a mouse
  // click focuses its button too, but nobody is kept there by it, and the row it lights would stay lit)
  const f = document.activeElement, kb = !!f?.matches?.(":focus-visible"), at = kb ? [...$("list").querySelectorAll(".au-x")].indexOf(f) : -1;
  const fid = at >= 0 ? f.closest(".au-row")?.dataset.id : null, onAll = kb && f === $("all");
  const ses = rows.filter(r => r.kind === "session"), apr = rows.filter(r => r.kind !== "session"), list = [];
  const group = text => { const g = el("div", "au-group", text); g.setAttribute("role", "heading"); g.setAttribute("aria-level", "2"); return g; };
  // an AI agent's keys (Adena's agents sign with session keys) outlive the agent: turning it off only pauses them
  if (ses.length) list.push(group(`Session keys ${ses.length}`), ...ses.map(rowEl),
    el("div", "au-more", "AI agent keys show here too. Turning agents off in Adena does not end them."));
  if (apr.length) list.push(group(`Token approvals ${apr.length}`), ...apr.map(rowEl));
  // the search's own list of approvals can stand behind the chain; then nothing found is not all clear
  if (!rows.length) {
    const e = el("div", "au-empty"), d = el("div");
    d.append(...(late ? [el("b", null, "Nothing found yet"), `No session keys. ${late}`]
      : [el("b", null, "All clear"), "No session keys, and no token approval that still holds."]));
    e.append(d); list.push(e);
  } else if (late) list.push(el("div", "au-more", late));
  if (more) list.push(el("div", "au-more", "Only the 60 most recent approvals are checked at a time. Revoke these, then check again for the rest."));
  $("list").replaceChildren(...list);
  // the count is what can act now: an expired key is listed (the chain keeps it until it is revoked) but cannot sign
  const old = rows.filter(r => r.expired).length;
  $("count").textContent = rows.length - old;
  $("count-l").replaceChildren(...(old ? ["can act for this wallet,", el("br"), `${old} more ${old === 1 ? "has" : "have"} expired`] : ["can act for", el("br"), "this wallet"]));
  const all = $("all"); all.hidden = rows.length < 2; all.textContent = `Revoke all ${rows.length}`;
  if (busy) all.setAttribute("aria-disabled", "true"); else all.removeAttribute("aria-disabled");
  if (at >= 0 || (onAll && all.hidden)) {
    const xs = [...$("list").querySelectorAll(".au-x")];
    ((fid && rowOf(fid)?.querySelector(".au-x")) || xs[Math.min(Math.max(at, 0), xs.length - 1)] || $("list")).focus();
  }
  orbit.set(rows); orbit.mode(rows.length ? "live" : "empty", true);
}
// the one status line: a sentence, at most one inline link after it, then what followed. A long line is cut on
// screen; its title holds all of it, and screen readers hear all of it.
function status(text, cls = "", link = null, tail = "") {
  const s = $("status"); s.className = "au-status" + (cls ? " " + cls : ""); s.replaceChildren(text);
  if (link) {
    s.append(", ");
    const a = link.href ? el("a", null, link.text) : el("button", null, link.text);
    if (link.href) { a.href = link.href; a.target = "_blank"; a.rel = "noopener"; } else a.onclick = link.go;
    s.append(a);
  }
  if (tail) s.append(tail);
  s.title = s.textContent;
}
const again = { text: "check again", go: () => scan() };
function idle() {
  if (done) return status(done.text, done.cls, done.link, done.tail);
  // the block the read ended at (the chain's own clock, the same on every screen); the time only if the node did not say
  if (checkedAt) status(checkedH ? `Checked at block ${checkedH.toLocaleString("en-US")}` : `Checked at ${new Date(checkedAt).toTimeString().slice(0, 5)}`, "", again);
}
function hud(state) {
  $("hud-who").textContent = wallet ? `${short(wallet.addr)} / ${NETS[net]?.name.toUpperCase() || "?"}` : "NO WALLET";
  const at = checkedH ? "#" + checkedH.toLocaleString("en-US") : new Date(checkedAt).toTimeString().slice(0, 8);
  $("hud-state").replaceChildren(...(state === "LIVE" ? ["LIVE ", el("b", null, at)] : [state]));
}

// Read the list. Only the latest read is drawn (an older answer arriving last would bring back what a newer one
// had not). A quiet read (the recheck after a revoke) keeps the revoke's note when it fails.
async function scan(quiet) {
  if (!wallet || !net) return;
  const me = wallet.addr, on = net, my = ++reads;
  if (!quiet) { done = null; status("Reading the chain"); }
  orbit.mode("scan", true); hud("SCANNING"); reading = true;
  try {
    const r = await fetch(`/api/auth?addr=${encodeURIComponent(me)}&net=${on}`).catch(() => null);
    if (!r) throw new Error("Could not reach the search, check the connection");
    // how long the server asks to wait (it knows when its budget for node reads has room again)
    const n = parseInt(r.headers.get("Retry-After") || "", 10), wait = n > 0 && n <= 600 ? `, wait ${n} second${n === 1 ? "" : "s"}` : "";
    if (r.status === 429) throw new Error(`Checked too often${wait || ", wait a few seconds"}`);
    if (r.status === 503) throw new Error(`The chain is busy right now${wait}`);
    if (!r.ok) throw new Error("Could not read this wallet");
    const d = await r.json().catch(() => null);
    if (my !== reads || !wallet || wallet.addr !== me || net !== on) return;  // a newer read, another wallet or network
    if (!d || !Array.isArray(d.sessions) || !Array.isArray(d.approvals)) throw new Error("Could not read this wallet");
    checkedAt = Date.now(); checkedH = Number.isSafeInteger(d.height) && d.height > 0 ? d.height : 0; more = !!d.more;
    late = d.approvals_late ? (d.approvals_height > 0 ? `Token approvals given after block ${Number(d.approvals_height).toLocaleString("en-US")} are not listed yet, check again later.`
      : "Token approvals are still being read, check again later.") : "";
    let list = [...d.sessions.map(sessionRow), ...d.approvals.map(approvalRow)];
    // revoked moments ago and still listed: this read may be a block behind the wallet's, so look again shortly
    const now = Date.now();
    for (const [id, t] of taken) if (now - t > SETTLE_MS) taken.delete(id);
    if (list.some(x => taken.has(x.id))) {
      list = list.filter(x => !taken.has(x.id));
      clearTimeout(settle); settle = setTimeout(() => scan(true), SETTLE_RECHECK_MS);
    }
    rows = list;
    draw(); hud("LIVE"); idle();
  } catch (e) {
    if (my !== reads) return;
    orbit.mode(rows.length ? "live" : "idle", !!rows.length); hud(rows.length ? "LIVE" : "STANDBY");
    if (!(quiet && done)) status(e.message || "Could not read this wallet", "bad", again);
  } finally {
    if (my === reads) reading = false;
  }
}

// ---------- revoking: messages built here, checked and signed in the wallet ----------
function wrap(b64) {  // a session key as the chain's Any wants it: the PubKey message (field 1, the key's bytes)
  const raw = Uint8Array.from(atob(b64), c => c.charCodeAt(0)), out = new Uint8Array(raw.length + 2);
  out[0] = 0x0a; out[1] = raw.length; out.set(raw, 2);
  return btoa(String.fromCharCode(...out));
}
// a session row reaching message() has a key; one that has none goes back with every session key (plan)
function message(r) {
  const me = wallet.addr, call = (func, args) => ({ type: "/vm.m_call", value: { caller: me, send: "", pkg_path: r.pkg, func, args } });
  if (r.kind === "session") return { type: "/auth.m_revoke_session", value: { creator: me, session_key: { type_url: r.key.type, value: wrap(r.key.value) } } };
  if (r.shape === "operator") return call("SetApprovalForAll", [r.spender, "false"]);
  if (r.shape === "factory") return call("Approve", [r.ref, r.spender, "0"]);
  return call("Approve", [r.spender, "0"]);
}
// One or more transactions of at most PER_TX messages. Session keys go back with one /auth.m_revoke_all_sessions
// when Revoke all asks (unlike a revoke of one key it cannot fail on a key already gone, which would refuse the
// whole transaction, approvals and all) or when a key cannot be named alone (r.whole); every session row goes then.
// The keys go first, in transactions of their own (2026-12-22): a transaction runs whole or not at all and a token's
// own code may refuse its part, so one frozen token kept every session key alive, on the button for a stolen one.
function plan(list, all) {
  const ses = list.filter(r => r.kind === "session"), out = [];
  if (ses.length && (all || ses.some(r => r.whole))) out.push({ rows: rows.filter(r => r.kind === "session"), msg: { type: "/auth.m_revoke_all_sessions", value: { creator: wallet.addr } } });
  else ses.forEach(r => out.push({ rows: [r], msg: message(r) }));
  const txs = [], split = ms => { for (let i = 0; i < ms.length; i += PER_TX) txs.push(ms.slice(i, i + PER_TX)); };
  split(out);
  split(list.filter(r => r.kind !== "session").map(r => ({ rows: [r], msg: message(r) })));
  return txs.map(t => ({ rows: t.flatMap(m => m.rows), msgs: t.map(m => m.msg) }));
}
function hexOf(h) {  // the wallet's hash, in hex (base64 from older wallet libraries); the search finds it in hex
  if (/^[0-9a-f]{64}$/i.test(h || "")) return h.toUpperCase();
  try { const b = [...atob(h)]; return b.length === 32 ? b.map(c => c.charCodeAt(0).toString(16).padStart(2, "0")).join("").toUpperCase() : ""; } catch { return ""; }
}
// Why a transaction did not go through, in the page's own words. The chain's log can carry a realm's panic text,
// which anyone can write, so it is never shown; the kind of error comes from the wallet library's error name.
function why(r, n, keys) {
  if (!r) return "Adena did not answer";
  // Adena will not let a session account (a key it signs with for the main one, Ledger owners' everyday key) revoke
  // keys, and its window can then only cancel, so a cancelled key revoke says what to do
  // It tries a transaction before anyone may sign, and when the try fails its window can only cancel as well
  if (/REJECT/.test(r.type || "")) return keys ? "Cancelled in Adena (only the main account can revoke keys, not a session account)"
    : n > 1 ? `Cancelled. If Adena would not approve it, revoke these ${n} one at a time` : "Cancelled in Adena";
  const d = r.data || {}, e = [d.error, d.check_tx?.ResponseBase?.Error?.["@type"], d.deliver_tx?.ResponseBase?.Error?.["@type"]]
    .filter(x => typeof x === "string").join(" ");
  if (/out of gas|OutOfGas/i.test(e)) return "It ran out of gas";
  if (/insufficient.?(funds|coins|fee)/i.test(e)) return "Not enough GNOT for the fee";
  if (/SessionNotFound/i.test(e)) return "A session key in it was already gone";
  if (/invalid.?sequence/i.test(e)) return "Adena's count of this account's transactions was behind, try again";
  if (/unauthorized/i.test(e)) return "The chain refused it as not authorized";
  if (/timed? ?out/i.test(e)) return "Not confirmed in time, it may still go through";  // the node stopped waiting for the block
  if (r.type === "TRANSACTION_FAILED" || e) return n > 1 ? `The chain refused one of these ${n}, revoke them one at a time to see which` : "The chain refused it";
  if (r.type === "NETWORK_TIMEOUT") return "Adena's network did not answer";
  if (r.type === "ACCOUNT_MISMATCH") return "Adena is on another account now";
  return r.message ? `Adena says: ${String(r.message).slice(0, 120)}` : "Adena could not send it";
}
function setBusy(on) {
  busy = on;
  for (const b of document.querySelectorAll(".au-x, #all")) on ? b.setAttribute("aria-disabled", "true") : b.removeAttribute("aria-disabled");
}
async function revoke(list, all) {
  if (busy || !wallet || !list.length) return;
  const me = wallet.addr, on = net, txs = plan(list, all), gone = [], moved = () => !wallet || wallet.addr !== me || net !== on;
  setBusy(true); done = null; clearTimeout(settle);
  let last = "", failed = "", sent = false, other = false;
  for (let i = 0; i < txs.length; i++) {
    const t = txs[i], ids = t.rows.map(r => r.id);
    // the wallet signs on whatever network and account it is on now, not the one this list was read for: stop if
    // either moved (Adena refuses another account's messages itself, but not another network)
    const n = await within(() => window.adena.GetNetwork());
    if (moved()) break;
    if (n?.status !== "success" || CHAINS[n.data?.chainId] !== on) {
      failed = !n ? "Adena did not answer, so nothing more was sent" : n.status === "success" ? "Adena changed network, so nothing more was sent"
        : n.type === "WALLET_LOCKED" ? "Adena is locked, unlock it and revoke again" : `Adena says: ${String(n.message || n.type).slice(0, 120)}`;
      break;
    }
    status(`Check and sign in Adena${txs.length > 1 ? `, ${i + 1} of ${txs.length}` : ""}`); hud("SIGNING");
    orbit.pending(ids, true);
    let r;
    // commit: Adena answers once the transaction is in a block and has run. Without it Adena answers as soon as a
    // node takes the transaction into its queue, and a revoke the chain then refuses would read as done.
    try { r = await window.adena.DoContract({ messages: t.msgs, memo: "", commit: true }); } catch { r = null; }
    sent = true; other = r?.type === "ACCOUNT_MISMATCH";
    orbit.pending(ids, false);
    if (moved()) break;  // the old wallet's answer: another wallet's list is on screen now
    const res = r && r.data || {}, err = res.check_tx?.ResponseBase?.Error || res.deliver_tx?.ResponseBase?.Error;
    if (r?.status === "success" && !err && !res.height) { failed = "Sent, the chain has not confirmed it yet"; break; }  // a wallet that did not wait
    if (!r || r.status !== "success" || err) { failed = why(r, t.msgs.length, t.msgs.some(m => /^\/auth\.m_revoke/.test(m.type))); break; }
    last = hexOf(res.hash); gone.push(...t.rows);
    for (const id of ids) { taken.set(id, Date.now()); rowOf(id)?.classList.add("gone"); }
    rows = rows.filter(x => !ids.includes(x.id)); orbit.set(rows);
  }
  setBusy(false);
  if (moved()) return;  // another wallet or network is on screen now, and account() reads it afresh
  hud("LIVE");
  const tail = failed && gone.length ? `. The rest stopped: ${/^Adena/.test(failed) ? failed : failed[0].toLowerCase() + failed.slice(1)}` : "";
  done = gone.length ? { text: `Revoked ${gone.length}`, cls: "ok", link: last ? { text: "see the transaction", href: `/?q=${last}&net=${on}` } : null, tail }
    : failed ? { text: failed, cls: "bad", link: again } : null;
  idle();
  if (other) return account(true);  // Adena moved to another account without telling the page: read it afresh
  // then the list follows the chain: the rows that went fold away first, and a cancelled or failed one is read again
  // too (closing Adena's window after it sent reads as cancelled)
  if (sent) setTimeout(() => { draw(); scan(true); }, gone.length && !still ? 900 : 0);
}
$("all").onclick = () => revoke(rows.slice(), true);

// ---------- the wallet ----------
function gate(h, p, btns, fine, bad) {
  $("v-gate").hidden = false; $("v-list").hidden = true;
  $("gate-h").textContent = h; $("gate-p").textContent = p;
  $("gate-btns").replaceChildren(...btns);
  $("gate-fine").textContent = fine; $("gate-fine").style.color = bad ? "var(--danger)" : "";
}
function button(text, go, primary) { const b = el("button", "au-btn" + (primary ? " go" : ""), text); b.onclick = go; return b; }
const connectBtn = $("connect");
function connectGate(fine, bad) {
  gate("See what your wallet allows", "Apps, AI agents and other accounts can hold a session key or a token approval that lets them act for you. Find every one this wallet has given, and take any of them back.",
    [connectBtn], fine || "Reading is free. Each revoke is a transaction you check and sign in Adena.", bad);
}
function showWallet() {
  $("net").hidden = !wallet; $("wal").hidden = !wallet;
  if (wallet) { $("net-name").textContent = NETS[net].name; $("wal").textContent = short(wallet.addr); $("wal").title = wallet.addr; }
}
async function account(silent) {
  const a = window.adena;
  const r = await within(() => a.GetAccount());
  if (!r || r.status !== "success" || !r.data?.address) {
    wallet = null; showWallet(); orbit.mode("idle", false); orbit.set([]); hud("STANDBY");
    return silent ? connectGate() : connectGate(r?.message ? `Adena says: ${r.message}` : "Adena did not answer. Unlock it and try again.", true);
  }
  const chain = r.data.chainId || (await within(() => a.GetNetwork()))?.data?.chainId, on = CHAINS[chain];
  if (!on || !nets.includes(on)) {
    wallet = null; showWallet(); orbit.mode("idle", false); orbit.set([]); hud("STANDBY");
    const n = await within(() => a.GetNetwork()), name = n?.data?.networkName || chain || "another network";
    return gate(`Adena is on ${name}`, "Auth reads gno.land mainnet and the Onyx testnet. Switch Adena to one of them.",
      nets.map(k => button(`Switch to ${NETS[k].name}`, () => switchTo(k), k === "main")), "");
  }
  const changed = !wallet || wallet.addr !== r.data.address || net !== on;
  wallet = { addr: r.data.address }; net = on;
  try { localStorage.setItem("auth-on", "1"); } catch {}
  showWallet();
  $("v-gate").hidden = true; $("v-list").hidden = false;
  // another wallet or network: nothing of the last one stays on screen, and no "All clear" before the chain says so
  if (changed) {
    rows = []; more = false; late = ""; checkedAt = 0; checkedH = 0; done = null; taken.clear(); clearTimeout(settle); orbit.set([]); $("list").replaceChildren(); $("all").hidden = true;
    $("count").textContent = "…"; $("count-l").replaceChildren("can act for", el("br"), "this wallet");
  }
  else if (reading || Date.now() - checkedAt < 3000) return;  // the same wallet, read now or just now (a switch also sends changedNetwork)
  hud("SCANNING");
  scan();
}
async function switchTo(k) {
  const s = await within(() => window.adena.SwitchNetwork(NETS[k].chain), 300000);  // Adena asks the person first
  if (s?.status === "success" || s?.type === "REDUNDANT_CHANGE_REQUEST") return account(true);
  $("gate-fine").style.color = "var(--danger)";
  $("gate-fine").textContent = s?.type === "UNADDED_NETWORK" ? `${NETS[k].name} is not in Adena yet. Add it there, then switch.`
    : /REJECT/.test(s?.type || "") ? "Switch cancelled in Adena." : s?.message ? `Adena says: ${s.message}` : "Adena did not answer.";
}
async function connect() {
  const a = window.adena;
  if (!a) return noAdena();
  connectBtn.disabled = true; $("gate-fine").textContent = "Approve the connection in Adena"; $("gate-fine").style.color = "";
  const r = await within(() => a.AddEstablish("Search gno.land"), 300000);  // Adena asks the person first
  connectBtn.disabled = false;
  if (!r || (r.status !== "success" && r.type !== "ALREADY_CONNECTED")) {
    return connectGate(/REJECT/.test(r?.type || "") ? "Connection cancelled in Adena." : (r?.message || "Adena did not answer."), true);
  }
  account(false);
}
connectBtn.onclick = connect;
function noAdena() {
  const get = el("a", "au-btn go", "Get Adena"); get.href = "https://www.adena.app/"; get.target = "_blank"; get.rel = "noopener noreferrer";
  gate("Adena is not in this browser", "Auth works with the Adena wallet extension. Add it to this browser, then load this page again.", [get], "");
}
// the extension adds window.adena as the page loads; give it a moment before saying it is missing
const adena = async () => { for (let i = 0; i < 20 && !window.adena; i++) await new Promise(r => setTimeout(r, 100)); return window.adena; };

async function start() {
  orbit.theme(); hud("STANDBY");
  try { nets = (await (await fetch("/api/stats")).json()).nets || ["main"]; } catch {}
  const a = await adena();
  if (!a) return noAdena();
  a.On?.("changedAccount", () => account(true));
  a.On?.("changedNetwork", () => account(true));
  let on = false;
  try { on = localStorage.getItem("auth-on") === "1"; } catch {}
  if (on) account(true);  // connected before: no popup, just the account if the wallet still allows this site
}
// as the Tools menu (app.js): wherever Adena is, the tool; a phone or tablet without it, one line at once
const phoneOrTablet = () => !!navigator.userAgentData?.mobile || /Android|iPhone|iPad|iPod|Mobi/i.test(navigator.userAgent)
  || (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1);
if (!phoneOrTablet()) start();
else {
  document.body.classList.add("au-hand");
  adena().then(a => { if (a) { document.body.classList.remove("au-hand"); start(); } });
}
