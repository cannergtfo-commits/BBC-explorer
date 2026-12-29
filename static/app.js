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

const TOKEN_ID = /^(?:[0-9a-f]{64}|[a-z]{3,4}1[02-9ac-hj-np-z]{38,90})$/;
const ITEM_ID = /^\d{1,20}$/;
function link(kind, ref, text, cls) {
  const ok = (kind === "block" && (HEIGHT.test(ref) || HEX64.test(ref))) ||
             (kind === "tx" && HEX64.test(ref)) || (kind === "address" && ADDR.test(ref)) ||
             (kind === "token" && TOKEN_ID.test(ref)) || (kind === "nft" && TOKEN_ID.test(ref));
  if (!ok) return el("span", { class: cls }, text ?? ref);
  return el("a", { href: `#/${kind}/${ref}`, class: cls }, text ?? ref);
}
function nftItemLink(coll, item, text) {
  if (!TOKEN_ID.test(coll) || !ITEM_ID.test(String(item))) return el("span", null, text ?? item);
  return el("a", { href: `#/nft/${coll}/${item}` }, text ?? String(item));
}
function filterForm(placeholder, value, onsubmit) {
  const input = el("input", { type: "search", placeholder, value: value || "", autocomplete: "off", spellcheck: "false" });
  const form = el("form", { class: "filter" }, input, el("button", { type: "submit" }, "Filter"));
  form.addEventListener("submit", (e) => { e.preventDefault(); onsubmit(input.value.trim()); });
  return form;
}
function setNav(id) {
  for (const n of ["home", "holders", "tokens", "nfts", "miners"]) {
    const a = $("#nav-" + n);
    if (a) a.removeAttribute("aria-current");
  }
  if (id) $("#nav-" + id)?.setAttribute("aria-current", "page");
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
    ["Miners (24 h)", fmtInt(s.miners_24h)], ["Holders", fmtInt(s.holder_count)],
    ["Tokens", fmtInt(s.token_count)], ["NFT collections", fmtInt(s.nft_collections)]];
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
    ["Contract call", t.info && t.info.entry ? el("span", { class: "mono" }, t.info.entry) : null],
    ["Native module", t.info && t.info.module != null ? String(t.info.module) : null],
    ["Native method", t.info && t.info.native && t.info.native.method_name ? t.info.native.method_name : null],
    ["Token id", t.info && t.info.native && t.info.native.id ? link("token", t.info.native.id, t.info.native.id, "mono") : null],
    ["Collection", t.info && t.info.native && t.info.native.collection ? link("nft", t.info.native.collection, t.info.native.collection, "mono") : null]]));
}

// ---------------------------------------------------------------- address
async function addressPage(a, page = 0) {
  const d = await api(`address/${encodeURIComponent(a)}?page=${page}`);
  if (!d) return notFound("Address not found.");
  const tokRows = (d.token_holdings || []).map((h) => el("tr", null,
    el("td", null, link("token", h.id, h.symbol || short(h.id, 10, 6))),
    el("td", null, h.name || "–"), el("td", null, h.kind),
    el("td", { class: "r num" }, h.balance)));
  const nftRows = (d.nft_holdings || []).map((h) => el("tr", null,
    el("td", null, link("nft", h.collection, h.name || short(h.collection, 10, 6))),
    el("td", null, nftItemLink(h.collection, h.item_id, h.item_id)),
    el("td", { class: "r num" }, h.amount)));
  const tok = await api(`address/${encodeURIComponent(a)}/tokens`).catch(() => null);
  const live = tok && tok.items && tok.items.length ? table(["Asset", "Kind", "Symbol", "Amount (base units)"], tok.items.map((h) => el("tr", null,
    el("td", { class: "mono" }, short(h.asset, 10, 6)), el("td", null, h.module === 1 ? "Token" : "NFT / item"),
    el("td", null, String(h.symbol)), el("td", { class: "num" }, String(h.amount))))) : null;
  const holdings = tokRows.length ? table(["Token", "Name", "Kind", "Balance"], tokRows, [3])
    : el("p", { class: "muted" }, "No indexed token holdings.");
  const nfts = nftRows.length ? table(["Collection", "Item", "Amount"], nftRows, [2])
    : el("p", { class: "muted" }, "No indexed NFT holdings.");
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
    ["Holder rank", d.holder_rank == null ? "–" : fmtInt(d.holder_rank) + " of " + fmtInt(d.holder_count)],
    ["Indexed balance", (d.indexed_balance || "0") + " BBC"],
    ["Share of indexed holdings", d.share == null ? null : (d.share * 100).toFixed(4) + "%"],
    ["Blocks mined", el("span", null, fmtInt(d.blocks_mined || 0),
      d.last_mined != null ? [", last at ", link("block", String(d.last_mined), fmtInt(d.last_mined))] : null)],
    ["Code hash", d.code_hash ? el("span", { class: "mono" }, d.code_hash) : null]]),
    ...(mined ? [el("h2", null, "Recently mined"), mined] : []),
    el("h2", null, "Tokens"), holdings, el("h2", null, "NFTs"), nfts,
    ...(live ? [el("h2", null, "Live node holdings"), live] : []),
    el("h2", null, "Transactions"), txs,
    el("div", { class: "pager" }, page > 0 ? el("a", { href: `#/address/${d.address}/${page - 1}` }, "Newer") : null,
      d.more_txs ? el("a", { href: `#/address/${d.address}/${page + 1}` }, "Older") : null));
}

function notFound(msg) { view.replaceChildren(el("h1", null, "Not found"), el("p", null, msg), el("a", { href: "#/" }, "Back to the chain")); }

// ---------------------------------------------------------------- router
async function holdersPage(page = 0, q = "") {
  const d = await api("holders?page=" + page + "&limit=50" + (q ? "&q=" + encodeURIComponent(q) : ""));
  const rows = (d.holders || []).map((h) => el("tr", null,
    el("td", { class: "num" }, fmtInt(h.rank)),
    el("td", null, minerDot(h.address), addrLink(h.address, false)),
    el("td", { class: "r num" }, t8(h.balance)),
    el("td", { class: "r num" }, (h.share * 100).toFixed(4) + "%")));
  view.replaceChildren(el("h1", null, "Holders"),
    el("p", { class: "muted" }, fmtInt(d.holder_count) + " addresses with a native BBC balance, ranked by actual on-chain holdings. Share is of the holdings listed."),
    filterForm("Address", q, (v) => holdersPage(0, v)),
    rows.length ? table(["Rank", "Address", "Balance (BBC)", "Share of supply"], rows, [2, 3])
      : el("p", { class: "muted" }, "No holders indexed yet."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: "#/holders/" + (page - 1) + (q ? "/" + encodeURIComponent(q) : "") }, "Previous") : null,
      d.more ? el("a", { href: "#/holders/" + (page + 1) + (q ? "/" + encodeURIComponent(q) : "") }, "Next") : null));
}

async function tokensPage(page = 0, q = "") {
  const d = await api("tokens?page=" + page + "&limit=50" + (q ? "&q=" + encodeURIComponent(q) : ""));
  const rows = (d.tokens || []).map((t) => el("tr", null,
    el("td", null, link("token", t.id, t.symbol || short(t.id, 10, 6))),
    el("td", null, t.name || "–"), el("td", null, t.kind),
    el("td", null, addrLink(t.creator)),
    el("td", { class: "r num" }, t.total_supply),
    el("td", { class: "r num" }, fmtInt(t.holders))));
  view.replaceChildren(el("h1", null, "Tokens"),
    el("p", { class: "muted" }, fmtInt(d.count) + " native module-1 tokens and contract tokens, keyed by id."),
    filterForm("Id, creator, name or symbol", q, (v) => tokensPage(0, v)),
    rows.length ? table(["Token", "Name", "Kind", "Creator", "Supply", "Holders"], rows, [4, 5])
      : el("p", { class: "muted" }, "No tokens indexed yet."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: "#/tokens/" + (page - 1) }, "Previous") : null,
      d.more ? el("a", { href: "#/tokens/" + (page + 1) }, "Next") : null));
}

async function tokenPage(id, page = 0) {
  const [t, hs, xf] = await Promise.all([
    api("token/" + encodeURIComponent(id)),
    api("token/" + encodeURIComponent(id) + "/holders?page=" + page),
    api("token/" + encodeURIComponent(id) + "/transfers?page=" + page)]);
  if (!t) return notFound("Token not found (it may not be indexed yet).");
  const hrows = ((hs && hs.holders) || []).map((h) => el("tr", null,
    el("td", { class: "num" }, fmtInt(h.rank)), el("td", null, addrLink(h.address)),
    el("td", { class: "r num" }, h.balance), el("td", { class: "r num" }, (h.share * 100).toFixed(2) + "%")));
  const xrows = ((xf && xf.transfers) || []).map((x) => el("tr", null,
    el("td", null, link("tx", x.txid, short(x.txid, 10, 6), "mono")),
    el("td", null, link("block", String(x.height), fmtInt(x.height))),
    el("td", null, x.kind), el("td", null, x.from ? addrLink(x.from) : el("span", { class: "muted" }, "mint")),
    el("td", null, x.to ? addrLink(x.to) : el("span", { class: "muted" }, "burn")),
    el("td", { class: "r num" }, x.amount)));
  view.replaceChildren(el("h1", null, t.symbol || "Token"), kv([
    ["Id", el("span", { class: "mono" }, t.id)], ["Name", t.name || "–"], ["Kind", t.kind],
    ["Decimals", String(t.decimals)], ["Creator", t.creator ? addrLink(t.creator, true) : null],
    ["Total supply", t.total_supply], ["Max supply", t.max_supply],
    ["Holders", fmtInt(t.holders)],
    ["Created", t.created_height == null ? null : link("block", String(t.created_height), fmtInt(t.created_height))],
    ["Creation tx", t.created_txid ? link("tx", t.created_txid, t.created_txid, "mono") : null]]),
    el("h2", null, "Holders"),
    hrows.length ? table(["Rank", "Address", "Balance", "Share"], hrows, [2, 3]) : el("p", { class: "muted" }, "No holders."),
    el("h2", null, "Transfers"),
    xrows.length ? table(["Transaction", "Block", "Kind", "From", "To", "Amount"], xrows, [5]) : el("p", { class: "muted" }, "No transfers."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: "#/token/" + t.id + "/" + (page - 1) }, "Newer") : null,
      (hs && hs.more) || (xf && xf.more) ? el("a", { href: "#/token/" + t.id + "/" + (page + 1) }, "Older") : null));
}

async function nftsPage(page = 0, q = "") {
  const d = await api("nfts?page=" + page + "&limit=50" + (q ? "&q=" + encodeURIComponent(q) : ""));
  const rows = (d.collections || []).map((c) => el("tr", null,
    el("td", null, link("nft", c.id, c.name || short(c.id, 10, 6))),
    el("td", null, c.kind), el("td", null, addrLink(c.creator)),
    el("td", { class: "r num" }, fmtInt(c.items)),
    el("td", null, [c.semi_fungible ? "semi-fungible" : "unique", c.soulbound ? "soulbound" : null].filter(Boolean).join(", "))));
  view.replaceChildren(el("h1", null, "NFT collections"),
    el("p", { class: "muted" }, fmtInt(d.count) + " native module-2 collections and contract collections, keyed by id."),
    filterForm("Id, creator or name", q, (v) => nftsPage(0, v)),
    rows.length ? table(["Collection", "Kind", "Creator", "Items", "Flags"], rows, [3])
      : el("p", { class: "muted" }, "No collections indexed yet."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: "#/nfts/" + (page - 1) }, "Previous") : null,
      d.more ? el("a", { href: "#/nfts/" + (page + 1) }, "Next") : null));
}

async function nftCollectionPage(id, page = 0) {
  const d = await api("nft/" + encodeURIComponent(id) + "?page=" + page);
  if (!d) return notFound("Collection not found (it may not be indexed yet).");
  const items = (d.item_list || []).map((it) => el("tr", null,
    el("td", null, nftItemLink(d.id, it.item_id, it.item_id)),
    el("td", { class: "r num" }, it.supply),
    el("td", null, it.owner ? addrLink(it.owner) : el("span", { class: "muted" }, "–")),
    el("td", { class: "mono" }, it.metadata || "–"),
    el("td", null, it.frozen ? "frozen" : "")));
  view.replaceChildren(el("h1", null, d.name || "Collection"), kv([
    ["Id", el("span", { class: "mono" }, d.id)], ["Kind", d.kind],
    ["Creator", d.creator ? addrLink(d.creator, true) : null],
    ["Items", fmtInt(d.item_count)], ["Flags", [d.semi_fungible ? "semi-fungible" : "unique", d.soulbound ? "soulbound" : "transferable"].join(", ")],
    ["Royalty (signalled)", d.royalty_bps == null ? null : d.royalty_bps + " bps"],
    ["Created", d.created_height == null ? null : link("block", String(d.created_height), fmtInt(d.created_height))]]),
    el("h2", null, "Items"),
    items.length ? table(["Item", "Supply", "Owner", "Metadata", ""], items, [1]) : el("p", { class: "muted" }, "No items."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: "#/nft/" + d.id + "/p/" + (page - 1) }, "Previous") : null,
      d.more ? el("a", { href: "#/nft/" + d.id + "/p/" + (page + 1) }, "Next") : null));
}

async function nftItemPage(coll, item, page = 0) {
  const d = await api("nft/" + encodeURIComponent(coll) + "/" + encodeURIComponent(item) + "?page=" + page);
  if (!d) return notFound("Item not found (it may not be indexed yet).");
  const holds = (d.holders || []).map((h) => el("tr", null,
    el("td", null, addrLink(h.address, true)), el("td", { class: "r num" }, h.amount)));
  const xrows = (d.transfers || []).map((x) => el("tr", null,
    el("td", null, link("tx", x.txid, short(x.txid, 10, 6), "mono")),
    el("td", null, link("block", String(x.height), fmtInt(x.height))),
    el("td", null, x.kind),
    el("td", null, x.from ? addrLink(x.from) : el("span", { class: "muted" }, "mint")),
    el("td", null, x.to ? addrLink(x.to) : el("span", { class: "muted" }, "burn")),
    el("td", { class: "r num" }, x.amount)));
  view.replaceChildren(el("h1", null, "Item ", d.item.item_id), kv([
    ["Collection", link("nft", d.collection.id, d.collection.name || d.collection.id)],
    ["Collection id", el("span", { class: "mono" }, d.collection.id)],
    ["Supply", d.item.supply], ["Owner", d.item.owner ? addrLink(d.item.owner, true) : "–"],
    ["Metadata", el("span", { class: "mono" }, d.item.metadata || "–")],
    ["Frozen", d.item.frozen ? "yes" : "no"],
    ["Created", d.item.created_height == null ? null : link("block", String(d.item.created_height), fmtInt(d.item.created_height))]]),
    el("h2", null, "Holders"),
    holds.length ? table(["Address", "Amount"], holds, [1]) : el("p", { class: "muted" }, "No holders."),
    el("h2", null, "Transfers"),
    xrows.length ? table(["Transaction", "Block", "Kind", "From", "To", "Amount"], xrows, [5]) : el("p", { class: "muted" }, "No transfers."),
    el("div", { class: "pager" },
      page > 0 ? el("a", { href: `#/nft/${coll}/${item}/${page - 1}` }, "Newer") : null,
      d.more ? el("a", { href: `#/nft/${coll}/${item}/${page + 1}` }, "Older") : null));
}

async function route(refresh) {
  clearTimeout(timer);
  const p = location.hash.replace(/^#\/?/, "").split("/");
  setNav(null);
  try {
    if (!p[0]) { setNav("home"); await home(); }
    else if (p[0] === "miners") { setNav("miners"); await miners(); }
    else if (p[0] === "holders") { setNav("holders"); await holdersPage(Number(p[1]) || 0, decodeURIComponent(p[2] || "")); }
    else if (p[0] === "tokens") { setNav("tokens"); await tokensPage(Number(p[1]) || 0, decodeURIComponent(p[2] || "")); }
    else if (p[0] === "token" && TOKEN_ID.test(p[1] || "")) { setNav("tokens"); await tokenPage(p[1], Number(p[2]) || 0); }
    else if (p[0] === "nfts") { setNav("nfts"); await nftsPage(Number(p[1]) || 0, decodeURIComponent(p[2] || "")); }
    else if (p[0] === "nft" && TOKEN_ID.test(p[1] || "") && p[2] === "p") { setNav("nfts"); await nftCollectionPage(p[1], Number(p[3]) || 0); }
    else if (p[0] === "nft" && TOKEN_ID.test(p[1] || "") && ITEM_ID.test(p[2] || "")) { setNav("nfts"); await nftItemPage(p[1], p[2], Number(p[3]) || 0); }
    else if (p[0] === "nft" && TOKEN_ID.test(p[1] || "")) { setNav("nfts"); await nftCollectionPage(p[1], 0); }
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
    else notFound(`Nothing found for “${q}”. Try a block height, a 64-character hash, a bbc1… address, or a token/collection id.`);
  } catch { notFound("Search is unavailable right now."); }
});
addEventListener("hashchange", () => route(false));
route(false);
