"use strict";
// All chain-sourced text is inserted with textContent (never innerHTML), and every link
// target is built only from values that passed the patterns below.
const $ = (s) => document.querySelector(s);
const view = $("#view");
let timer = null;

const HEX64 = /^[0-9a-f]{64}$/;
const ADDR = /^[a-z]{3,4}1[02-9ac-hj-np-z]{38,90}$/;
const HEIGHT = /^\d{1,12}$/;

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k === "style") e.setAttribute("style", v);
    else e.setAttribute(k, v);
  }
  for (const k of kids.flat()) {
    if (k == null || k === false) continue;
    e.append(k.nodeType ? k : document.createTextNode(String(k)));
  }
  return e;
}
const t8 = (v) => { const [a, b = ""] = String(v).split("."); return b.length > 8 ? a + "." + b.slice(0, 8) : String(v); };
const fmtInt = (n) => (n == null ? "–" : Number(n).toLocaleString("en-US"));
const short = (s, a = 10, b = 6) => (s && s.length > a + b + 1 ? s.slice(0, a) + "…" + s.slice(-b) : s || "");
function ago(ts) {
  const d = Math.max(0, Math.floor(Date.now() / 1000 - ts));
  if (d < 90) return d + "s ago";
  if (d < 5400) return Math.round(d / 60) + " min ago";
  if (d < 129600) return Math.round(d / 3600) + " h ago";
  return Math.round(d / 86400) + " d ago";
}
const when = (ts) => new Date(ts * 1000).toLocaleString();
function hue(s) { let h = 0; for (let i = 0; i < s.length; i++) h = (h * 31 + s.charCodeAt(i)) >>> 0; return h % 360; }
const color = (addr) => `hsl(${hue(addr || "none")} 55% 52%)`;

function link(kind, ref, text, cls) {
  const ok = (kind === "block" && (HEIGHT.test(ref) || HEX64.test(ref))) ||
             (kind === "tx" && HEX64.test(ref)) || (kind === "address" && ADDR.test(ref));
  if (!ok) return el("span", { class: cls }, text ?? ref);
  return el("a", { href: `#/${kind}/${ref}`, class: cls }, text ?? ref);
}
const addrLink = (a, full) => (a ? link("address", a, full ? a : short(a, 12, 6), "mono") : el("span", { class: "muted" }, "–"));
const minerDot = (a) => el("span", { class: "dot", style: `background:${color(a)}` });

async function api(path) {
  const r = await fetch("/api/" + path, { cache: "no-store" });
  if (r.status === 404) return null;
  if (!r.ok) throw new Error("HTTP " + r.status);
  return r.json();
}

function table(heads, rows, rightCols = []) {
  return el("div", { class: "tablewrap" }, el("table", null,
    el("thead", null, el("tr", null, heads.map((h, i) => el("th", { class: rightCols.includes(i) ? "r" : "" }, h)))),
    el("tbody", null, rows)));
}
function kv(pairs) {
  const dl = el("dl", { class: "kv" });
  for (const [k, v] of pairs) if (v != null) dl.append(el("dt", null, k), el("dd", null, v));
  return dl;
}

// ---------------------------------------------------------------- status chip
function setChip(s) {
  const c = $("#chip");
  if (!s) { c.className = "chip bad"; c.textContent = "explorer offline"; return; }
  if (!s.node_ok) { c.className = "chip bad"; c.textContent = "node unreachable"; return; }
  const behind = s.best_height - (s.indexed_height ?? -1);
  c.className = "chip ok";
  c.textContent = behind > 2 ? `indexing ${fmtInt(s.indexed_height)} / ${fmtInt(s.best_height)}` : `${s.network} · block ${fmtInt(s.best_height)}`;
}

// ---------------------------------------------------------------- home
async function home() {
  const [s, rib, bl, mi] = await Promise.all([api("status"), api("ribbon"), api("blocks?limit=15"), api("miners?window=1000")]);
  setChip(s);
  const out = [];
  if (s.reorgs_seen) out.push(el("div", { class: "notice" },
    `Reorg seen: ${s.last_reorg.depth} block${s.last_reorg.depth > 1 ? "s" : ""} replaced from height ${fmtInt(s.last_reorg.fork_height)} (${ago(s.last_reorg.time)}). Wait for ${s.recommended_confirmations ?? "more"} confirmations before treating a payment as final.`));

  const bs = rib.blocks;
  const cells = bs.map((b) => {
    const a = link("block", String(b.height), "");
    a.setAttribute("style", `flex:${Math.max(b.dt, 2)} 1 0;background:${color(b.miner)}`);
    a.setAttribute("title", `#${b.height} · ${b.dt}s after previous · ${b.ntx} tx · ${short(b.miner, 10, 6)}`);
    a.setAttribute("aria-label", `Block ${b.height}, ${b.dt} seconds after the previous block`);
    if (b.dt > 90) a.classList.add("slow");
    return a;
  });
  const span = bs.reduce((t, b) => t + b.dt, 0);
  const ownMiners = new Set(bs.map((b) => b.miner)).size;
  out.push(el("div", { class: "ribbon-wrap" },
    el("div", { class: "ribbon", role: "list" }, cells),
    el("div", { class: "ribbon-cap" },
      el("span", null, `Last ${bs.length} blocks, oldest to newest. Width = time since the previous block, colour = miner, red base = over 90 s.`),
      el("span", { class: "num" }, `${Math.round(span / 60)} min span · ${ownMiners} miner${ownMiners === 1 ? "" : "s"}`))));

  const st = [["Height", fmtInt(s.best_height)], ["Network hashrate", s.hashrate_text || "–"],
    ["Difficulty", s.difficulty ? (s.difficulty / 1e9).toFixed(2) + " G" : "–"],
    ["Avg block time", s.avg_block_time ? s.avg_block_time.toFixed(1) + " s" : "–"],
    ["Block reward", s.current_reward ? Number(s.current_reward).toFixed(4) + " BBC" : "–"],
    ["Mined supply", s.supply ? Number(s.supply).toLocaleString("en-US", { maximumFractionDigits: 2 }) + " BBC" : "–"],
    ["Miners (24 h)", fmtInt(s.miners_24h)]];
  out.push(el("dl", { class: "stats" }, st.map(([k, v]) => el("div", null, el("dt", null, k), el("dd", { class: "num" }, v)))));

  const rows = bl.blocks.map((b) => el("tr", null,
    el("td", { class: "num" }, link("block", String(b.height), fmtInt(b.height))),
    el("td", { class: "muted", title: when(b.timestamp) }, ago(b.timestamp)),
    el("td", null, minerDot(b.miner), addrLink(b.miner)),
    el("td", { class: "r num" }, b.ntx),
    el("td", { class: "r num" }, Number(b.reward).toFixed(4))));
  const mrows = mi.miners.slice(0, 8).map((m) => el("tr", null,
    el("td", null, minerDot(m.address), addrLink(m.address),
      el("span", { class: "bar-share" }, el("i", { style: `width:${(m.share * 100).toFixed(1)}%;background:${color(m.address)}` }))),
    el("td", { class: "r num" }, m.blocks), el("td", { class: "r num" }, (m.share * 100).toFixed(1) + "%")));
  out.push(el("div", { class: "cols" },
    el("section", null, el("h2", null, "Latest blocks"), table(["Height", "Age", "Miner", "Txs", "Reward"], rows, [3, 4]),
      el("p", null, el("a", { href: "#/blocks/" + (s.best_height - 15) }, "Older blocks"))),
    el("section", null, el("h2", null, "Miners, last 1,000 blocks"), table(["Address", "Blocks", "Share"], mrows, [1, 2]),
      el("p", null, el("a", { href: "#/miners" }, "All miners")))));
  view.replaceChildren(...out);
  timer = setTimeout(() => route(true), 6000);
}

async function blocksPage(before) {
  const d = await api("blocks?limit=50&before=" + (Number(before) + 1));
  const rows = d.blocks.map((b) => el("tr", null,
    el("td", { class: "num" }, link("block", String(b.height), fmtInt(b.height))),
    el("td", { class: "muted", title: when(b.timestamp) }, ago(b.timestamp)),
    el("td", null, minerDot(b.miner), addrLink(b.miner)),
    el("td", { class: "r num" }, b.ntx), el("td", { class: "r num" }, Number(b.reward).toFixed(4))));
  const last = d.blocks.length ? d.blocks[d.blocks.length - 1].height : 0;
  view.replaceChildren(el("h1", null, "Blocks"), table(["Height", "Age", "Miner", "Txs", "Reward"], rows, [3, 4]),
    el("div", { class: "pager" }, last > 0 ? el("a", { href: "#/blocks/" + (last - 1) }, "Older") : null, el("a", { href: "#/" }, "Latest")));
}

// ---------------------------------------------------------------- miners
async function miners() {
  const d = await api("miners?window=1000"), d2 = await api("miners?window=5000");
  const day = new Map(d2.miners.map((m) => [m.address, m]));
  const rows = d.miners.map((m) => el("tr", null,
    el("td", null, minerDot(m.address), addrLink(m.address, false)),
    el("td", { class: "r num" }, m.blocks), el("td", { class: "r num" }, (m.share * 100).toFixed(1) + "%"),
    el("td", { class: "r num" }, day.get(m.address)?.blocks ?? "–"), el("td", { class: "r num" }, t8(m.paid))));
  view.replaceChildren(el("h1", null, "Miners"),
    el("p", { class: "muted" }, "Ranked by blocks found in the last 1,000 blocks (about 8 hours). A pool shows up as one address if it pays out through a single coinbase output."),
    table(["Address", "Blocks (1,000)", "Share", "Blocks (5,000)", "Paid (BBC)"], rows, [1, 2, 3, 4]));
}

// ---------------------------------------------------------------- block
function txTable(txs) {
  if (!txs.length) return el("p", { class: "muted" }, "No transactions in this block.");
  return table(["Transaction", "Type", "From", "To", "Amount", "Status"], txs.map((t) => el("tr", null,
    el("td", null, link("tx", t.txid, short(t.txid, 10, 6), "mono")), el("td", null, t.action),
    el("td", null, addrLink(t.from)), el("td", null, addrLink(t.to)),
    el("td", { class: "num" }, t.amount ?? "–"), el("td", { class: t.status === "success" ? "status-success" : "status-failed" }, t.status))));
}
async function blockPage(ref) {
  const b = await api("block/" + encodeURIComponent(ref));
  if (!b) return notFound("Block not found (it may not be indexed yet).");
  const nav = el("div", { class: "pager" },
    b.height > 0 ? link("block", String(b.height - 1), "← previous") : null,
    link("block", String(b.height + 1), "next →"));
  view.replaceChildren(el("h1", null, "Block ", fmtInt(b.height)), kv([
    ["Hash", el("span", { class: "mono" }, b.id)], ["Parent", link("block", b.prev_id, b.prev_id, "mono")],
    ["Time", `${when(b.timestamp)} (${ago(b.timestamp)})`],
    ["Since previous", b.interval == null ? null : b.interval + " s"],
    ["Confirmations", b.confirmations == null ? null : fmtInt(b.confirmations)],
    ["Miner", el("span", null, minerDot(b.miner), addrLink(b.miner, true))],
    ["Reward paid", b.reward + " BBC (subsidy " + b.subsidy + ", tips " + b.tips + ")"],
    ["Expected hashes", fmtInt(b.expected_hashes)], ["Nonce", String(b.nonce)],
    ["Gas used", `${fmtInt(b.gas_used)} of ${fmtInt(b.gas_limit)}`], ["Base fee", b.base_fee]]),
    el("h2", null, "Coinbase payouts"),
    table(["Address", "Amount (BBC)"], b.coinbase.map((o) => el("tr", null, el("td", null, addrLink(o.address, true)), el("td", { class: "r num" }, t8(o.amount)))), [1]),
    el("h2", null, `Transactions (${b.ntx})`), txTable(b.txs), nav);
}

// ---------------------------------------------------------------- tx
async function txPage(id) {
  const t = await api("tx/" + encodeURIComponent(id));
  if (!t) return notFound("Transaction not found.");
  view.replaceChildren(el("h1", null, "Transaction"), kv([
    ["Id", el("span", { class: "mono" }, t.txid)],
    ["Status", el("span", { class: t.status === "success" ? "status-success" : t.status === "failed" ? "status-failed" : "" }, t.status)],
    ["Block", t.height == null ? "pending" : link("block", String(t.height), fmtInt(t.height))],
    ["Confirmations", t.confirmations == null ? null : fmtInt(t.confirmations)],
    ["Type", t.action], ["From", t.from ? addrLink(t.from, true) : null], ["To", t.to ? addrLink(t.to, true) : null],
    ["Amount", t.amount ? t.amount + " BBC" : null], ["Nonce", t.nonce == null ? null : String(t.nonce)],
    ["Gas used", t.gas_used == null ? null : fmtInt(t.gas_used)],
    ["Fee to miner pool", t.fee_to_miner_pool ? t.fee_to_miner_pool + " BBC" : null],
    ["Fee to vault", t.fee_to_vault ? t.fee_to_vault + " BBC" : null], ["Tip to miner", t.tip ? t.tip + " BBC" : null],
    ["Contract created", t.contract_address ? addrLink(t.contract_address, true) : null],
    ["Contract call", t.info && t.info.entry ? el("span", { class: "mono" }, t.info.entry) : null]]));
}

// ---------------------------------------------------------------- address
async function addressPage(a, page = 0) {
  const d = await api(`address/${encodeURIComponent(a)}?page=${page}`);
  if (!d) return notFound("Address not found.");
  const tok = await api(`address/${encodeURIComponent(a)}/tokens`).catch(() => null);
  const holdings = tok && tok.items && tok.items.length ? table(["Asset", "Kind", "Symbol", "Amount"], tok.items.map((h) => el("tr", null,
    el("td", { class: "mono" }, short(h.asset, 10, 6)), el("td", null, h.module === 1 ? "Token" : "NFT / item"),
    el("td", null, String(h.symbol)), el("td", { class: "num" }, String(h.amount))))) : el("p", { class: "muted" }, "No tokens or NFTs.");
  const mined = d.recent_mined.length ? table(["Block", "Age", "Reward (BBC)"], d.recent_mined.map((m) => el("tr", null,
    el("td", null, link("block", String(m.height), fmtInt(m.height))), el("td", { class: "muted" }, ago(m.timestamp)),
    el("td", { class: "r num" }, t8(m.amount)))), [2]) : null;
  const txs = d.txs.length ? table(["Transaction", "Block", "Role", "Type", "Amount", "Status"], d.txs.map((t) => el("tr", null,
    el("td", null, link("tx", t.txid, short(t.txid, 10, 6), "mono")), el("td", null, link("block", String(t.height), fmtInt(t.height))),
    el("td", null, t.role), el("td", null, t.action), el("td", { class: "num" }, t.amount ?? "–"),
    el("td", { class: t.status === "success" ? "status-success" : "status-failed" }, t.status)))) : el("p", { class: "muted" }, "No transactions indexed for this address.");
  view.replaceChildren(el("h1", null, d.is_contract ? "Contract" : "Address"), kv([
    ["Address", el("span", { class: "mono" }, d.address)], ["Balance", d.balance + " BBC"],
    ["Spendable", d.spendable + " BBC"], ["Immature (locked)", d.locked + " BBC"], ["Nonce", String(d.nonce)],
    ["Blocks mined", el("span", null, fmtInt(d.blocks_mined || 0),
      d.last_mined != null ? [", last at ", link("block", String(d.last_mined), fmtInt(d.last_mined))] : null)],
    ["Code hash", d.code_hash ? el("span", { class: "mono" }, d.code_hash) : null]]),
    ...(mined ? [el("h2", null, "Recently mined"), mined] : []),
    el("h2", null, "Tokens and NFTs"), holdings, el("h2", null, "Transactions"), txs,
    el("div", { class: "pager" }, page > 0 ? el("a", { href: `#/address/${d.address}/${page - 1}` }, "Newer") : null,
      d.more_txs ? el("a", { href: `#/address/${d.address}/${page + 1}` }, "Older") : null));
}

function notFound(msg) { view.replaceChildren(el("h1", null, "Not found"), el("p", null, msg), el("a", { href: "#/" }, "Back to the chain")); }

// ---------------------------------------------------------------- router
async function route(refresh) {
  clearTimeout(timer);
  const p = location.hash.replace(/^#\/?/, "").split("/");
  $("#nav-home").removeAttribute("aria-current"); $("#nav-miners").removeAttribute("aria-current");
  try {
    if (!p[0]) { $("#nav-home").setAttribute("aria-current", "page"); await home(); }
    else if (p[0] === "miners") { $("#nav-miners").setAttribute("aria-current", "page"); await miners(); }
    else if (p[0] === "blocks" && HEIGHT.test(p[1] || "")) await blocksPage(p[1]);
    else if (p[0] === "block" && (HEIGHT.test(p[1]) || HEX64.test(p[1]))) await blockPage(p[1]);
    else if (p[0] === "tx" && HEX64.test(p[1])) await txPage(p[1]);
    else if (p[0] === "address" && ADDR.test(p[1])) await addressPage(p[1], Number(p[2]) || 0);
    else notFound("That page does not exist.");
  } catch (e) {
    setChip(null);
    if (!refresh) view.replaceChildren(el("div", { class: "notice" }, "Could not load data from the explorer service. Retrying…"));
    timer = setTimeout(() => route(true), 5000);
  }
  if (!refresh) window.scrollTo(0, 0);
}
$("#search").addEventListener("submit", async (e) => {
  e.preventDefault();
  const q = $("#q").value.trim();
  if (!q) return;
  try {
    const r = await api("search?q=" + encodeURIComponent(q));
    if (r) { location.hash = `#/${r.type}/${r.ref}`; $("#q").value = ""; }
    else notFound(`Nothing found for “${q}”. Try a block height, a 64-character hash, or a bbc1… address.`);
  } catch { notFound("Search is unavailable right now."); }
});
addEventListener("hashchange", () => route(false));
route(false);
