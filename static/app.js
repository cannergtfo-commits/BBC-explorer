// BBC Explorer SPA — read-only block explorer & token tracker for Blazar Bot Chain.
// Pure vanilla ES2020+, zero external dependencies, strict-CSP safe, BigInt-safe token math.
(() => {
  const $ = (s, p = document) => p.querySelector(s);
  const view = $("#view"), chip = $("#chip"), qInput = $("#q");
  const addrModeBtn = $("#addr-mode-btn");
  const liveStatusEl = $("#live-status"), liveToggleBtn = $("#live-toggle");

  let LABELS = {};
  let fullAddrs = localStorage.getItem("bbc_full_addrs") === "1";
  let liveEnabled = localStorage.getItem("bbc_live") !== "0";
  let liveTimer = null;
  let routeSeq = 0;

  // --- DOM helper (strictly safe textContent, never innerHTML on untrusted data)
  const el = (tag, attrs, ...kids) => {
    const n = document.createElement(tag);
    if (attrs) {
      for (const [k, v] of Object.entries(attrs)) {
        if (v == null || v === false) continue;
        if (k === "class") n.className = v;
        else if (k === "style" && typeof v === "object") Object.assign(n.style, v);
        else if (k.startsWith("on") && typeof v === "function") n.addEventListener(k.slice(2), v);
        else if (k === "dataset" && typeof v === "object") Object.assign(n.dataset, v);
        else n.setAttribute(k, v === true ? "" : String(v));
      }
    }
    for (const c of kids.flat(2)) {
      if (c == null || c === false) continue;
      n.appendChild(typeof c === "string" || typeof c === "number" ? document.createTextNode(String(c)) : c);
    }
    return n;
  };

  // --- BigInt-safe number & amount formatting (never converts u128 base units or big decimals to Number)
  const fmtInt = (v) => {
    if (v == null || v === "") return "—";
    const s = String(v).replace(/[^0-9-]/g, "");
    if (!s) return "—";
    return s.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
  };

  const fmtAmount = (str, maxFrac = 8) => {
    if (str == null || str === "") return "—";
    const raw = String(str).trim();
    if (!/^-?\d+(\.\d+)?$/.test(raw)) return raw;
    const neg = raw.startsWith("-");
    const clean = neg ? raw.slice(1) : raw;
    const [intPart, fracPart = ""] = clean.split(".");
    const intFmt = intPart.replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    let frac = fracPart.replace(/0+$/, "");
    if (frac.length > maxFrac) frac = frac.slice(0, maxFrac).replace(/0+$/, "");
    return (neg ? "-" : "") + (frac ? (intFmt + "." + frac) : intFmt);
  };

  const fmtShareBigInt = (partUnits, totalUnits, fallbackShare) => {
    try {
      const p = BigInt(String(partUnits || "0"));
      const t = BigInt(String(totalUnits || "0"));
      if (t > 0n) {
        const bps = (p * 10000n) / t;
        if (bps === 0n && p > 0n) return "< 0.01%";
        const whole = bps / 100n;
        const frac = (bps % 100n).toString().padStart(2, "0");
        return whole + "." + frac + "%";
      }
    } catch (_) {}
    if (typeof fallbackShare === "number" && isFinite(fallbackShare)) {
      const pct = fallbackShare * 100;
      return pct > 0 && pct < 0.01 ? "< 0.01%" : (pct.toFixed(2) + "%");
    }
    return "0.00%";
  };

  const sharePctNum = (partUnits, totalUnits, fallbackShare) => {
    try {
      const p = BigInt(String(partUnits || "0"));
      const t = BigInt(String(totalUnits || "0"));
      if (t > 0n) return Number((p * 10000n) / t) / 100;
    } catch (_) {}
    return typeof fallbackShare === "number" && isFinite(fallbackShare) ? fallbackShare * 100 : 0;
  };

  // --- PST time formatting (always America/Los_Angeles)
  const pstFormatter = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Los_Angeles",
    year: "numeric", month: "short", day: "numeric",
    hour: "numeric", minute: "2-digit", second: "2-digit",
    timeZoneName: "short",
  });
  const pstShortFmt = new Intl.DateTimeFormat("en-US", {
    timeZone: "America/Los_Angeles",
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZoneName: "short",
  });

  const fmtPst = (ts) => ts ? pstFormatter.format(new Date(ts * 1000)) : "—";
  const fmtPstShort = (ts) => ts ? pstShortFmt.format(new Date(ts * 1000)) : "—";
  const fmtRel = (ts) => {
    if (!ts) return "—";
    const s = Math.max(0, Math.floor(Date.now() / 1000) - ts);
    if (s < 60) return s + "s ago";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  };
  const timeCell = (ts, verbose = false) => {
    if (!ts) return el("span", { class: "muted" }, "—");
    if (verbose) {
      return el("span", { class: "num" }, fmtRel(ts), " · ", el("span", { class: "muted" }, fmtPst(ts)));
    }
    return el("span", { class: "num nowrap", title: fmtPst(ts) }, fmtRel(ts), " ", el("span", { class: "muted", style: { fontSize: ".8em" } }, "(" + fmtPstShort(ts) + ")"));
  };

  // --- Copy button + short/long formatting
  const shortHash = (s, a = 10, b = 8) => (!s || fullAddrs || s.length <= a + b + 3) ? (s || "—") : (s.slice(0, a) + "…" + s.slice(-b));

  const copyBtn = (text) => {
    if (!text) return null;
    const btn = el("button", {
      type: "button", class: "copy-btn", title: "Copy to clipboard", "aria-label": "Copy to clipboard",
      onclick: async (e) => {
        e.preventDefault(); e.stopPropagation();
        try {
          await navigator.clipboard.writeText(text);
        } catch (_) {
          const ta = el("textarea", { style: { position: "fixed", opacity: "0" } }, text);
          document.body.appendChild(ta); ta.select();
          try { document.execCommand("copy"); } catch (_) {}
          ta.remove();
        }
        btn.textContent = "✓";
        btn.classList.add("copied");
        setTimeout(() => { btn.textContent = "Copy"; btn.classList.remove("copied"); }, 1200);
      },
    }, "Copy");
    return btn;
  };

  const labelBadge = (addr, withExternal = false) => {
    const info = addr && LABELS[addr.toLowerCase()];
    if (!info) return null;
    const cls = info.category === "pool" ? "badge-cyan"
      : info.category === "staking" ? "badge-purple"
      : info.category === "treasury" ? "badge-gold" : "badge-muted";
    if (withExternal && info.url) {
      return el("a", {
        href: info.url, target: "_blank", rel: "noopener noreferrer",
        class: "badge " + cls, title: "Open " + info.label,
      }, info.label, " ↗");
    }
    return el("span", { class: "badge " + cls }, info.label);
  };

  const addrEl = (addr, opts = {}) => {
    if (!addr) return el("span", { class: "muted" }, "—");
    const showFull = opts.full || fullAddrs;
    const display = showFull ? addr : (addr.length > 22 ? (addr.slice(0, 12) + "…" + addr.slice(-8)) : addr);
    const parts = [el("a", { href: "#/address/" + addr, class: "mono" + (showFull ? "" : " nowrap"), title: addr }, display)];
    const lb = labelBadge(addr, opts.withExternal);
    if (lb) parts.push(lb);
    if (opts.copy) parts.push(copyBtn(addr));
    return el("span", { class: "addr-wrap" }, parts);
  };

  const txLink = (txid, opts = {}) => {
    if (!txid) return el("span", { class: "muted" }, "—");
    const display = (opts.full || fullAddrs) ? txid : (txid.slice(0, 10) + "…" + txid.slice(-8));
    const parts = [el("a", { href: "#/tx/" + txid, class: "mono" + ((opts.full || fullAddrs) ? "" : " nowrap"), title: txid }, display)];
    if (opts.copy) parts.push(copyBtn(txid));
    return el("span", { class: "addr-wrap" }, parts);
  };

  const blockLink = (h) => h != null ? el("a", { href: "#/block/" + h, class: "num nowrap" }, "#" + fmtInt(h)) : el("span", { class: "muted" }, "—");

  const statusBadge = (st) => {
    const s = (st || "unknown").toLowerCase();
    const cls = s === "success" ? "badge-good" : s === "failed" ? "badge-bad" : "badge-gold";
    const lbl = s === "success" ? "Success" : s === "failed" ? "Failed" : (st || "Pending");
    return el("span", { class: "badge " + cls }, lbl);
  };

  const KIND_META = {
    reward_claim: ["Reward Claim", "badge-good"],
    swap_out: ["Swap Out", "badge-cyan"],
    swap_in: ["Swap In", "badge-cyan"],
    liquidity_add: ["Add Liquidity", "badge-purple"],
    liquidity_remove: ["Remove Liquidity", "badge-purple"],
    lp_mint: ["LP Mint", "badge-purple"],
    lp_burn: ["LP Burn", "badge-bad"],
    campaign_fund: ["Campaign Fund", "badge-gold"],
    transfer: ["Transfer", "badge-cyan"],
    mint: ["Mint", "badge-good"],
    burn: ["Burn", "badge-bad"],
    create: ["Create", "badge-gold"],
    approve: ["Approve", "badge-muted"],
  };
  const kindBadge = (k) => {
    const [lbl, cls] = KIND_META[k] || [k || "Transfer", "badge-muted"];
    return el("span", { class: "badge " + cls }, lbl);
  };

  const tokenSymLink = (tid, sym) => el("a", {
    href: "#/token/" + tid, class: "tok-sym-pill", title: tid,
  }, sym || ((tid || "").slice(0, 8) + "…"));

  // Deterministic miner color for ribbon & leaderboard
  const minerColor = (addr) => {
    if (!addr) return "#4ce8f5";
    let h = 2166136261;
    for (let i = 0; i < addr.length; i++) h = Math.imul(h ^ addr.charCodeAt(i), 16777619);
    const hue = Math.abs(h) % 360;
    return "hsl(" + hue + ", 74%, 60%)";
  };

  // --- API client
  const api = async (path) => {
    const r = await fetch(path, { headers: { Accept: "application/json" } });
    if (r.status === 404) return null;
    if (!r.ok) {
      let msg = "HTTP " + r.status;
      try { const j = await r.json(); if (j && j.error) msg = j.error; } catch (_) {}
      throw new Error(msg);
    }
    return r.json();
  };

  const showLoading = (title = "Loading…") => {
    view.replaceChildren(
      el("h1", null, title),
      el("div", { class: "skel skel-block" }),
      el("div", { class: "stats-grid" }, ...Array.from({ length: 4 }, () =>
        el("div", { class: "stat-card" },
          el("div", { class: "skel", style: { width: "45%", height: ".7rem", marginBottom: ".5rem" } }),
          el("div", { class: "skel", style: { width: "75%", height: "1.3rem" } }),
        ),
      )),
      el("div", { class: "skel skel-block", style: { height: "160px" } }),
    );
  };

  const showError = (msg, retryFn) => {
    view.replaceChildren(
      el("div", { class: "notice" },
        el("span", null, msg || "Could not load data from the explorer."),
        retryFn ? el("button", { type: "button", class: "btn", onclick: retryFn }, "Retry") : null,
      ),
    );
  };

  const addIf = (parent, node) => { if (node) parent.appendChild(node); };
  const showEmpty = (title, body) => el("div", { class: "empty-state" }, el("strong", null, title), el("span", null, body));

  const setNav = (id) => {
    for (const a of document.querySelectorAll("nav.top-nav a")) {
      if (a.id === id) a.setAttribute("aria-current", "page");
      else a.removeAttribute("aria-current");
    }
  };

  const updateChip = (st) => {
    if (!st) return;
    if (st.node_ok) {
      chip.className = "chip ok num";
      const lag = st.best_height != null && st.indexed_height != null ? st.best_height - st.indexed_height : 0;
      chip.textContent = lag > 2
        ? ("syncing #" + fmtInt(st.indexed_height) + "/" + fmtInt(st.best_height))
        : ("#" + fmtInt(st.indexed_height != null ? st.indexed_height : st.best_height));
    } else {
      chip.className = "chip bad";
      chip.textContent = st.error || "offline";
    }
  };

  // --- Controls: short/long addresses, live updates, universal search
  const syncAddrBtn = () => {
    addrModeBtn.textContent = fullAddrs ? "Full addrs" : "Short addrs";
    addrModeBtn.classList.toggle("active", fullAddrs);
  };
  syncAddrBtn();
  addrModeBtn.addEventListener("click", () => {
    fullAddrs = !fullAddrs;
    localStorage.setItem("bbc_full_addrs", fullAddrs ? "1" : "0");
    syncAddrBtn();
    dispatch(true);
  });

  const syncLiveBtn = () => {
    liveStatusEl.textContent = liveEnabled ? "Live updates on (6s)" : "Live updates paused";
    liveToggleBtn.textContent = liveEnabled ? "Pause" : "Resume";
  };
  syncLiveBtn();
  liveToggleBtn.addEventListener("click", () => {
    liveEnabled = !liveEnabled;
    localStorage.setItem("bbc_live", liveEnabled ? "1" : "0");
    syncLiveBtn();
    scheduleLive();
  });

  $("#search").addEventListener("submit", async (e) => {
    e.preventDefault();
    const term = qInput.value.trim();
    if (!term) return;
    try {
      const res = await api("/api/search?q=" + encodeURIComponent(term));
      if (!res) {
        view.prepend(el("div", { class: "notice warn" },
          el("span", null, 'No block, transaction, address, token, or label matched "' + term + '".'),
          el("button", { type: "button", class: "btn", onclick: (ev) => ev.currentTarget.parentElement.remove() }, "Dismiss"),
        ));
        return;
      }
      qInput.blur();
      location.hash = "#/" + res.type + "/" + res.ref;
    } catch (err) {
      showError("Search failed: " + err.message);
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "/" && document.activeElement !== qInput && !["INPUT", "TEXTAREA"].includes(document.activeElement && document.activeElement.tagName)) {
      e.preventDefault();
      qInput.focus();
      qInput.select();
    }
  });

  // =========================================================================
  // VIEW: HOME (#/)
  // =========================================================================
  async function renderHome(silent = false) {
    const seq = ++routeSeq;
    setNav("nav-home");
    if (!silent) showLoading("Blazar Bot Chain Explorer");
    try {
      const [st, rib, blks, txs, miners] = await Promise.all([
        api("/api/status"),
        api("/api/ribbon"),
        api("/api/blocks?limit=10"),
        api("/api/txs?limit=10"),
        api("/api/miners?window=2880"),
      ]);
      if (seq !== routeSeq) return;
      updateChip(st);

      const frag = document.createDocumentFragment();
      if (st && !st.node_ok) {
        frag.appendChild(el("div", { class: "notice" }, el("span", null, "Node status: " + (st.error || "unreachable") + ". Showing cached index.")));
      }
      if (st && st.token_backfill_left > 0) {
        frag.appendChild(el("div", { class: "notice info" },
          el("span", null, "Token transfer backfill running in background (" + fmtInt(st.token_backfill_left) + " contract txs remaining)."),
        ));
      }

      const stats = [
        { k: "Block Height", v: st && st.indexed_height != null ? ("#" + fmtInt(st.indexed_height)) : "—", sub: st && st.avg_block_time ? (st.avg_block_time.toFixed(1) + "s avg block") : "30s target" },
        { k: "Network Hashrate", v: (st && st.hashrate_text) || "—", sub: st && st.miners_24h != null ? (fmtInt(st.miners_24h) + " active miners (24h)") : "" },
        { k: "Circulating BBC", v: st && st.supply ? (fmtAmount(st.supply, 2) + " BBC") : "—", sub: st && st.current_reward ? (fmtAmount(st.current_reward, 4) + " BBC / block") : "", gold: true },
        { k: "BBC Holders", v: st && st.holder_count != null ? fmtInt(st.holder_count) : "—", sub: "non-zero addresses" },
        { k: "Tokens & Transfers", v: fmtInt((st && st.token_count) || 0) + " / " + fmtInt((st && st.token_transfer_count) || 0), sub: "tracked assets & moves", gold: true },
        { k: "Total Transactions", v: st && st.tx_count != null ? fmtInt(st.tx_count) : "—", sub: st && st.nft_items != null ? (fmtInt(st.nft_items) + " NFT items") : "" },
      ];
      frag.appendChild(el("div", { class: "stats-grid" }, stats.map((s) =>
        el("div", { class: "stat-card" + (s.gold ? " gold" : "") },
          el("div", { class: "k" }, s.k),
          el("div", { class: "v num" }, s.v),
          s.sub ? el("div", { class: "sub" }, s.sub) : null,
        ),
      )));

      if (rib && rib.blocks && rib.blocks.length) {
        const bars = rib.blocks.map((b) => {
          const w = Math.max(1, Math.min(8, Math.round((b.dt || 15) / 10)));
          return el("a", {
            href: "#/block/" + b.height,
            class: b.dt > 90 ? "slow" : "",
            style: { flex: w + " 1 0", background: minerColor(b.miner) },
            title: "Block #" + fmtInt(b.height) + " · " + b.dt + "s · " + b.ntx + " txs",
          });
        });
        frag.appendChild(el("div", { class: "ribbon-wrap" },
          el("div", { class: "ribbon-head" },
            el("span", { class: "ribbon-title" }, "Recent " + rib.blocks.length + " Blocks Ribbon"),
            el("span", { class: "muted", style: { fontSize: ".78rem" } }, "Width = block interval · Color = miner · Red bar = >90s"),
          ),
          el("div", { class: "ribbon" }, bars),
          el("div", { class: "ribbon-cap" },
            el("span", null, "Oldest: #" + fmtInt(rib.blocks[0].height)),
            el("span", null, "Latest: #" + fmtInt(rib.blocks[rib.blocks.length - 1].height) + " · " + fmtPst(st && st.tip && st.tip.timestamp)),
          ),
        ));
      }

      const blocksTbl = (blks && blks.blocks && blks.blocks.length) ? el("div", { class: "tablewrap" }, el("table", null,
        el("thead", null, el("tr", null, el("th", null, "Block"), el("th", null, "Time (PST)"), el("th", { class: "r" }, "Txs"), el("th", null, "Miner"))),
        el("tbody", null, blks.blocks.map((b) => el("tr", null,
          el("td", null, blockLink(b.height)),
          el("td", null, timeCell(b.timestamp)),
          el("td", { class: "r num" }, b.ntx),
          el("td", null, el("span", { class: "dot", style: { background: minerColor(b.miner) } }), addrEl(b.miner)),
        ))),
      )) : showEmpty("No blocks indexed yet", "Waiting for node sync.");

      const txsTbl = (txs && txs.txs && txs.txs.length) ? el("div", { class: "tablewrap" }, el("table", null,
        el("thead", null, el("tr", null, el("th", null, "Tx"), el("th", null, "Type / Activity"), el("th", { class: "r" }, "Amount"), el("th", null, "Status"))),
        el("tbody", null, txs.txs.map((t) => {
          const activity = [];
          if (t.token_transfers && t.token_transfers.length) {
            const first = t.token_transfers[0];
            activity.push(kindBadge(first.kind));
            activity.push(" ", el("strong", { class: "num", style: { color: "var(--gold)" } }, fmtAmount(first.amount, 4)), " ", tokenSymLink(first.token_id, first.symbol));
            if (t.token_transfer_count > 1) activity.push(" ", el("span", { class: "muted" }, "+" + (t.token_transfer_count - 1)));
          } else if (t.pool_payout) {
            activity.push(el("span", { class: "badge badge-cyan" }, "Pool Payout"));
          } else {
            activity.push(el("span", { class: "badge badge-muted" }, t.entry || t.action || "Tx"));
          }
          const amtText = (t.token_transfers && t.token_transfers.length)
            ? (fmtAmount(t.token_transfers[0].amount, 4) + " " + (t.token_transfers[0].symbol || "TOKEN"))
            : (t.amount ? (fmtAmount(t.amount, 4) + " BBC") : "0 BBC");
          return el("tr", null,
            el("td", null, txLink(t.txid), el("div", { class: "muted", style: { fontSize: ".78rem" } }, blockLink(t.height), " · ", fmtRel(t.ts))),
            el("td", null, el("div", { style: { display: "flex", gap: ".35rem", flexWrap: "wrap", alignItems: "center" } }, activity)),
            el("td", { class: "r num nowrap" }, amtText),
            el("td", null, statusBadge(t.status)),
          );
        })),
      )) : showEmpty("No transactions yet", "Transactions will appear here as blocks arrive.");

      frag.appendChild(el("div", { class: "cols", style: { marginTop: "1.25rem" } },
        el("section", null,
          el("h2", { style: { marginTop: "0" } }, "Latest Blocks", el("a", { href: "#/miners", class: "sub-h" }, "Miners →")),
          blocksTbl,
        ),
        el("section", null,
          el("h2", { style: { marginTop: "0" } }, "Latest Transactions", el("a", { href: "#/tokens", class: "sub-h" }, "Token Tracker →")),
          txsTbl,
        ),
      ));

      if (miners && miners.miners && miners.miners.length) {
        frag.appendChild(el("section", null,
          el("h2", null, "Top Miners (Last 2,880 Blocks ~24h)", el("a", { href: "#/miners", class: "sub-h" }, "Full leaderboard →")),
          el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "Miner"), el("th", { class: "r" }, "Blocks"), el("th", { class: "r" }, "Share"), el("th", { class: "r" }, "Paid"))),
            el("tbody", null, miners.miners.slice(0, 6).map((m) => el("tr", null,
              el("td", null, el("span", { class: "dot", style: { background: minerColor(m.address) } }), addrEl(m.address)),
              el("td", { class: "r num" }, fmtInt(m.blocks)),
              el("td", { class: "r num" }, (m.share * 100).toFixed(1) + "%", el("span", { class: "bar-share" }, el("i", { style: { width: Math.min(100, m.share * 100) + "%" } }))),
              el("td", { class: "r num nowrap" }, fmtAmount(m.paid, 2) + " BBC"),
            ))),
          )),
        ));
      }

      view.replaceChildren(frag);
    } catch (err) {
      if (!silent) showError("Failed to load home view: " + err.message, () => renderHome(false));
    }
  }

  // =========================================================================
  // VIEW: BLOCK (#/block/<ref>)
  // =========================================================================
  async function renderBlock(ref) {
    const seq = ++routeSeq;
    setNav("nav-home");
    showLoading("Block " + ref);
    try {
      const b = await api("/api/block/" + encodeURIComponent(ref));
      if (seq !== routeSeq) return;
      if (!b) return view.replaceChildren(showEmpty("Block not found", 'No block matched "' + ref + '".'));

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null,
        "Block #" + fmtInt(b.height),
        b.height > 0 ? el("a", { href: "#/block/" + (b.height - 1), class: "btn" }, "← Prev") : null,
        el("a", { href: "#/block/" + (b.height + 1), class: "btn" }, "Next →"),
      ));

      frag.appendChild(el("dl", { class: "kv" },
        el("dt", null, "Timestamp (PST)"), el("dd", null, timeCell(b.timestamp, true)),
        el("dt", null, "Block Hash"), el("dd", null, el("span", { class: "addr-wrap" }, el("span", { class: "mono" }, b.id), copyBtn(b.id))),
        el("dt", null, "Previous Block"), el("dd", null, b.height > 0 ? el("a", { href: "#/block/" + (b.height - 1), class: "mono" }, b.prev_id) : el("span", { class: "muted" }, "Genesis")),
        el("dt", null, "Miner"), el("dd", null, addrEl(b.miner, { full: true, copy: true, withExternal: true })),
        el("dt", null, "Block Reward"), el("dd", { class: "num" }, fmtAmount(b.reward, 6) + " BBC ", el("span", { class: "muted" }, "(subsidy " + fmtAmount(b.subsidy, 6) + " + tips " + fmtAmount(b.tips, 6) + ")")),
        el("dt", null, "Gas Used / Limit"), el("dd", { class: "num" }, fmtInt(b.gas_used) + " / " + fmtInt(b.gas_limit)),
        el("dt", null, "Confirmations"), el("dd", { class: "num" }, b.confirmations != null ? fmtInt(b.confirmations) : "—"),
        el("dt", null, "Interval"), el("dd", { class: "num" }, b.interval != null ? (b.interval + "s") : "—"),
      ));

      frag.appendChild(el("h2", null, "Transactions (" + ((b.txs && b.txs.length) || 0) + ")"));
      if (b.txs && b.txs.length) {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "Txid"), el("th", null, "Action"), el("th", null, "From"), el("th", null, "To"), el("th", { class: "r" }, "Amount"), el("th", null, "Status"))),
          el("tbody", null, b.txs.map((t) => el("tr", null,
            el("td", null, txLink(t.txid)),
            el("td", null, el("span", { class: "badge badge-muted" }, t.action)),
            el("td", null, addrEl(t.from)),
            el("td", null, addrEl(t.to)),
            el("td", { class: "r num nowrap" }, t.amount ? (fmtAmount(t.amount, 6) + " BBC") : "0 BBC"),
            el("td", null, statusBadge(t.status)),
          ))),
        )));
      } else {
        frag.appendChild(showEmpty("No user transactions in this block", "Only coinbase mining reward was included."));
      }

      if (b.coinbase && b.coinbase.length) {
        frag.appendChild(el("h2", null, "Coinbase Outputs"));
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "Recipient"), el("th", { class: "r" }, "Amount"))),
          el("tbody", null, b.coinbase.map((c) => el("tr", null,
            el("td", null, addrEl(c.address, { copy: true })),
            el("td", { class: "r num nowrap" }, fmtAmount(c.amount, 6) + " BBC"),
          ))),
        )));
      }
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load block: " + err.message, () => renderBlock(ref));
    }
  }

  // =========================================================================
  // VIEW: TRANSACTION (#/tx/<txid>)
  // =========================================================================
  async function renderTx(txid) {
    const seq = ++routeSeq;
    setNav("nav-home");
    showLoading("Transaction");
    try {
      const t = await api("/api/tx/" + encodeURIComponent(txid));
      if (seq !== routeSeq) return;
      if (!t) return view.replaceChildren(showEmpty("Transaction not found", 'No transaction matched "' + txid + '".'));

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "Transaction", statusBadge(t.status)));

      if (t.token_transfers && t.token_transfers.length) {
        frag.appendChild(el("div", { class: "xfer-highlight" },
          el("div", { class: "xfer-highlight-title" }, "Token Transfers (" + t.token_transfers.length + ")"),
          ...t.token_transfers.map((x) => el("div", { class: "xfer-row" },
            kindBadge(x.kind),
            el("span", { class: "xfer-amt" }, fmtAmount(x.amount, 8)),
            tokenSymLink(x.token_id, x.symbol),
            !x.decimals_known ? el("span", { class: "badge badge-gold" }, "raw units (unknown decimals)") : null,
            el("span", { class: "muted" }, "from"),
            x.from ? addrEl(x.from, { copy: true }) : el("span", { class: "badge badge-good" }, "Mint / Protocol"),
            el("span", { class: "xfer-arrow" }, "→"),
            x.to ? addrEl(x.to, { copy: true }) : el("span", { class: "badge badge-bad" }, "Burn"),
          )),
        ));
      }

      if (t.token_approval) {
        const ap = t.token_approval;
        frag.appendChild(el("div", { class: "xfer-highlight" },
          el("div", { class: "xfer-highlight-title" }, "Token Approval (Module 1)"),
          el("div", { class: "xfer-row" },
            kindBadge("approve"),
            el("span", { class: "xfer-amt" }, fmtAmount(ap.amount, 8)),
            tokenSymLink(ap.token_id, ap.symbol),
            el("span", { class: "muted" }, "owner"), addrEl(ap.owner),
            el("span", { class: "xfer-arrow" }, "→ spender"), addrEl(ap.spender, { copy: true }),
            ap.expires_at ? el("span", { class: "muted" }, "expires block #" + fmtInt(ap.expires_at)) : null,
          ),
        ));
      }

      const info = t.info || {};
      const kvItems = [
        el("dt", null, "Transaction ID"), el("dd", null, el("span", { class: "addr-wrap" }, el("span", { class: "mono" }, t.txid), copyBtn(t.txid))),
        el("dt", null, "Status"), el("dd", null, statusBadge(t.status), t.confirmations != null ? el("span", { class: "muted", style: { marginLeft: ".5rem" } }, fmtInt(t.confirmations) + " confirmations") : null),
        el("dt", null, "Block"), el("dd", null, blockLink(t.height), t.ts ? el("span", { style: { marginLeft: ".6rem" } }, timeCell(t.ts, true)) : null),
        el("dt", null, "Action"), el("dd", null, el("span", { class: "badge badge-muted" }, t.action || "—"), info.entry ? el("span", { class: "mono", style: { marginLeft: ".5rem", color: "var(--cyan)" } }, info.entry + "()") : null),
        el("dt", null, "From"), el("dd", null, addrEl(t.from, { full: true, copy: true, withExternal: true })),
        el("dt", null, "To"), el("dd", null, t.to ? addrEl(t.to, { full: true, copy: true, withExternal: true }) : el("span", { class: "muted" }, "Protocol / Native Call")),
        el("dt", null, "BBC Value"), el("dd", { class: "num" }, t.amount ? (fmtAmount(t.amount, 8) + " BBC") : "0 BBC"),
        el("dt", null, "Gas Used"), el("dd", { class: "num" }, t.gas_used != null ? fmtInt(t.gas_used) : "—"),
        el("dt", null, "Fees"), el("dd", { class: "num" }, "Miner pool: " + fmtAmount(t.fee_to_miner_pool || "0", 8) + " BBC · Vault: " + fmtAmount(t.fee_to_vault || "0", 8) + " BBC · Tip: " + fmtAmount(t.tip || "0", 8) + " BBC"),
        el("dt", null, "Nonce"), el("dd", { class: "num" }, t.nonce != null ? fmtInt(t.nonce) : "—"),
      ];
      if (t.contract_address) {
        kvItems.push(el("dt", null, "Deployed Contract"), el("dd", null, addrEl(t.contract_address, { full: true, copy: true })));
      }
      frag.appendChild(el("dl", { class: "kv" }, kvItems));

      if (t.pool_payout) {
        frag.appendChild(el("h2", null,
          (t.pool || "Pool") + " Payout Batch (" + ((t.internal_transfers && t.internal_transfers.length) || 0) + " miners)",
          t.internal_total ? el("span", { class: "sub-h num" }, "Total: " + fmtAmount(t.internal_total, 6) + " BBC") : null,
        ));
        if (t.internal_transfers && t.internal_transfers.length) {
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "#"), el("th", null, "Miner Address"), el("th", { class: "r" }, "Amount (BBC)"))),
            el("tbody", null, t.internal_transfers.map((x) => el("tr", null,
              el("td", { class: "num muted" }, x.index + 1),
              el("td", null, addrEl(x.to, { copy: true })),
              el("td", { class: "r num nowrap" }, fmtAmount(x.amount, 8) + " BBC"),
            ))),
          )));
        } else {
          frag.appendChild(showEmpty(t.internal_indexed ? "No payout rows decoded" : "Indexing payout batch…", "Refresh in a moment to view individual miner payouts."));
        }
      }

      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load transaction: " + err.message, () => renderTx(txid));
    }
  }

  // =========================================================================
  // VIEW: TOKENS LIST (#/tokens)
  // =========================================================================
  async function renderTokens(page = 0, query = "") {
    const seq = ++routeSeq;
    setNav("nav-tokens");
    showLoading("Token Tracker");
    try {
      const qs = new URLSearchParams({ page: String(page), limit: "50" });
      if (query) qs.set("q", query);
      const data = await api("/api/tokens?" + qs);
      if (seq !== routeSeq) return;

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "Token Tracker", el("span", { class: "badge badge-gold" }, fmtInt(data.count) + " assets")));

      if (data.backfill_left > 0) {
        frag.appendChild(el("div", { class: "notice info" },
          el("span", null, "Background token-transfer backfill in progress (" + fmtInt(data.backfill_left) + " contract txs remaining)."),
        ));
      }

      const fInput = el("input", { type: "search", placeholder: "Filter by symbol, name, creator, or asset id…", value: query });
      frag.appendChild(el("form", {
        class: "filter",
        onsubmit: (e) => { e.preventDefault(); renderTokens(0, fInput.value.trim()); },
      }, fInput, el("button", { type: "submit", class: "btn btn-primary" }, "Filter"),
        query ? el("button", { type: "button", class: "btn", onclick: () => renderTokens(0, "") }, "Clear") : null));

      if (data.tokens && data.tokens.length) {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null,
            el("th", null, "Token"),
            el("th", null, "Asset ID"),
            el("th", { class: "r" }, "Total Supply"),
            el("th", { class: "r" }, "Max Supply"),
            el("th", { class: "r" }, "Holders"),
            el("th", { class: "r" }, "Transfers"),
            el("th", { class: "r" }, "Decimals"),
          )),
          el("tbody", null, data.tokens.map((t) => el("tr", null,
            el("td", null,
              el("div", { style: { display: "flex", alignItems: "center", gap: ".5rem", flexWrap: "wrap" } },
                tokenSymLink(t.id, t.symbol),
                el("a", { href: "#/token/" + t.id, style: { fontWeight: "600", color: "var(--ink)" } }, t.name || "Unnamed Token"),
                el("span", { class: "badge badge-muted" }, t.kind),
              ),
            ),
            el("td", null, el("span", { class: "addr-wrap" }, el("a", { href: "#/token/" + t.id, class: "mono", title: t.id }, shortHash(t.id, 10, 8)), copyBtn(t.id))),
            el("td", { class: "r num nowrap" }, fmtAmount(t.total_supply, 6) + (t.decimals_known ? "" : " (raw)")),
            el("td", { class: "r num nowrap muted" }, t.max_supply && t.max_supply !== "0" ? fmtAmount(t.max_supply, 6) : "—"),
            el("td", { class: "r num" }, fmtInt(t.holders)),
            el("td", { class: "r num" }, fmtInt(t.transfer_count)),
            el("td", { class: "r num" }, t.decimals_known ? t.decimals : el("span", { class: "badge badge-gold" }, "Unknown")),
          ))),
        )));
        addIf(frag, pager(page, data.more, (p) => renderTokens(p, query)));
      } else {
        frag.appendChild(showEmpty("No tokens found", query ? ('No token matched "' + query + '".') : "No native or contract tokens indexed yet."));
      }

      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load tokens: " + err.message, () => renderTokens(page, query));
    }
  }

  // =========================================================================
  // VIEW: TOKEN DETAIL (#/token/<id>)
  // =========================================================================
  async function renderToken(tid, tab = "transfers", page = 0) {
    const seq = ++routeSeq;
    setNav("nav-tokens");
    showLoading("Token Details");
    try {
      const [tok, xfers, holders] = await Promise.all([
        api("/api/token/" + encodeURIComponent(tid)),
        tab === "transfers" ? api("/api/token/" + encodeURIComponent(tid) + "/transfers?page=" + page + "&limit=25") : Promise.resolve(null),
        tab === "holders" ? api("/api/token/" + encodeURIComponent(tid) + "/holders?page=" + page + "&limit=50") : Promise.resolve(null),
      ]);
      if (seq !== routeSeq) return;
      if (!tok) return view.replaceChildren(showEmpty("Token not found", 'No token matched "' + tid + '".'));

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null,
        el("span", { class: "tok-sym-pill", style: { fontSize: "1rem", padding: ".22rem .65rem" } }, tok.symbol || "TOKEN"),
        tok.name || "Unnamed Asset",
        el("span", { class: "badge " + (tok.kind === "lp" ? "badge-purple" : "badge-muted") }, tok.kind === "native" ? "Module-1 Native Asset" : (tok.kind === "lp" ? "DEX LP Share Token" : tok.kind)),
      ));

      if (!tok.decimals_known) {
        frag.appendChild(el("div", { class: "notice warn" },
          el("span", null, "This token has unknown decimals; amounts are shown in raw base units."),
        ));
      }

      frag.appendChild(el("div", { class: "stats-grid" },
        el("div", { class: "stat-card gold" }, el("div", { class: "k" }, "Total Supply"), el("div", { class: "v num" }, fmtAmount(tok.total_supply, 6)), el("div", { class: "sub" }, tok.symbol || "raw units")),
        el("div", { class: "stat-card" }, el("div", { class: "k" }, "Max Supply"), el("div", { class: "v num" }, tok.max_supply && tok.max_supply !== "0" ? fmtAmount(tok.max_supply, 6) : "Uncapped"), el("div", { class: "sub" }, tok.decimals_known ? (tok.decimals + " decimals") : "unknown decimals")),
        el("div", { class: "stat-card" }, el("div", { class: "k" }, "Holders"), el("div", { class: "v num" }, fmtInt(tok.holders)), el("div", { class: "sub" }, "addresses with balance")),
        el("div", { class: "stat-card" }, el("div", { class: "k" }, "Transfers"), el("div", { class: "v num" }, fmtInt(tok.transfer_count)), el("div", { class: "sub" }, "native + contract moves")),
      ));

      frag.appendChild(el("dl", { class: "kv" },
        el("dt", null, "Asset ID"), el("dd", null, el("span", { class: "addr-wrap" }, el("span", { class: "mono" }, tok.id), copyBtn(tok.id))),
        el("dt", null, "Creator"), el("dd", null, addrEl(tok.creator, { full: true, copy: true, withExternal: true })),
        el("dt", null, "Created Block"), el("dd", null, blockLink(tok.created_height), tok.created_txid ? el("span", { style: { marginLeft: ".6rem" } }, "tx ", txLink(tok.created_txid)) : null),
        tok.pair ? [el("dt", null, "Liquidity Pair"), el("dd", null, tokenSymLink(tok.pair.token_id, tok.pair.symbol), " / ", el("span", { class: "badge badge-cyan" }, tok.pair.quote || "BBC"), " on ", addrEl(tok.pair.dex))] : [],
        el("dt", null, "Raw Base Units"), el("dd", { class: "mono muted" }, "Supply: " + tok.total_supply_units + " / Max: " + tok.max_supply_units),
      ));

      frag.appendChild(el("div", { class: "tabs" },
        el("button", { type: "button", class: "tab-btn" + (tab === "transfers" ? " active" : ""), onclick: () => renderToken(tid, "transfers", 0) },
          "Recent Transfers", el("span", { class: "tab-count" }, fmtInt(tok.transfer_count))),
        el("button", { type: "button", class: "tab-btn" + (tab === "holders" ? " active" : ""), onclick: () => renderToken(tid, "holders", 0) },
          "Top Holders", el("span", { class: "tab-count" }, fmtInt(tok.holders))),
      ));

      if (tab === "transfers") {
        if (xfers && xfers.transfers && xfers.transfers.length) {
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "Tx"), el("th", null, "Time (PST)"), el("th", null, "Type"), el("th", null, "From"), el("th", null, "To"), el("th", { class: "r" }, "Amount"))),
            el("tbody", null, xfers.transfers.map((x) => el("tr", null,
              el("td", null, txLink(x.txid), el("div", { class: "muted", style: { fontSize: ".76rem" } }, blockLink(x.height))),
              el("td", null, timeCell(x.ts)),
              el("td", null, kindBadge(x.kind)),
              el("td", null, x.from ? addrEl(x.from) : el("span", { class: "badge badge-good" }, "Mint")),
              el("td", null, x.to ? addrEl(x.to) : el("span", { class: "badge badge-bad" }, "Burn")),
              el("td", { class: "r num nowrap" }, el("strong", { style: { color: "var(--gold)" } }, fmtAmount(x.amount, 6)), " ", tok.symbol || ""),
            ))),
          )));
          addIf(frag, pager(page, xfers.more, (p) => renderToken(tid, "transfers", p)));
        } else {
          frag.appendChild(showEmpty("No transfers recorded", "Token movements will appear here as they are indexed."));
        }
      } else {
        if (holders && holders.holders && holders.holders.length) {
          if (holders.balance_source) {
            frag.appendChild(el("p", { class: "muted", style: { fontSize: ".8rem", margin: "0 0 .5rem" } }, "Balance source: " + holders.balance_source));
          }
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "#"), el("th", null, "Address"), el("th", { class: "r" }, "Balance"), el("th", { class: "r" }, "Share"))),
            el("tbody", null, holders.holders.map((h) => {
              const pctStr = fmtShareBigInt(h.balance_units, tok.total_supply_units, h.share);
              const pctNum = sharePctNum(h.balance_units, tok.total_supply_units, h.share);
              return el("tr", null,
                el("td", { class: "num muted" }, h.rank),
                el("td", null, addrEl(h.address, { copy: true })),
                el("td", { class: "r num nowrap" }, fmtAmount(h.balance, 6), " ", tok.symbol || ""),
                el("td", { class: "r num" }, pctStr, el("span", { class: "bar-share" }, el("i", { style: { width: Math.min(100, pctNum) + "%" } }))),
              );
            })),
          )));
          addIf(frag, pager(page, holders.more, (p) => renderToken(tid, "holders", p)));
        } else {
          frag.appendChild(showEmpty("No holders found", "No addresses currently hold a non-zero balance."));
        }
      }

      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load token: " + err.message, () => renderToken(tid, tab, page));
    }
  }

  // =========================================================================
  // VIEW: ADDRESS (#/address/<addr>)
  // =========================================================================
  async function renderAddress(addr, tab = "txs", page = 0) {
    const seq = ++routeSeq;
    setNav("nav-holders");
    showLoading("Address");
    try {
      const [a, tokXfers] = await Promise.all([
        api("/api/address/" + encodeURIComponent(addr) + "?page=" + (tab === "txs" ? page : 0) + "&limit=25"),
        tab === "tokens" ? api("/api/address/" + encodeURIComponent(addr) + "/token-transfers?page=" + page + "&limit=25") : Promise.resolve(null),
      ]);
      if (seq !== routeSeq) return;
      if (!a) return view.replaceChildren(showEmpty("Invalid or unknown address", 'Could not load "' + addr + '".'));

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null,
        "Address",
        labelBadge(a.address, true),
        a.is_contract ? el("span", { class: "badge badge-purple" }, "Smart Contract") : null,
      ));

      const txTotal = a.tx_count != null ? a.tx_count : ((a.txs && a.txs.length) || 0);
      frag.appendChild(el("dl", { class: "kv" },
        el("dt", null, "Address"), el("dd", null, el("span", { class: "addr-wrap" }, el("span", { class: "mono" }, a.address), copyBtn(a.address))),
        el("dt", null, "BBC Balance"), el("dd", { class: "num" }, el("strong", { style: { fontSize: "1.1rem", color: "var(--cyan)" } }, fmtAmount(a.balance || "0", 8) + " BBC"),
          a.holder_rank ? el("span", { class: "muted", style: { marginLeft: ".6rem" } }, "Rank #" + fmtInt(a.holder_rank) + " of " + fmtInt(a.holder_count) + " (" + (a.share * 100).toFixed(2) + "%)") : null),
        el("dt", null, "Activity"), el("dd", { class: "num" }, fmtInt(txTotal) + " transactions · " + fmtInt(a.token_transfer_count || 0) + " token transfers" + (a.blocks_mined ? (" · " + fmtInt(a.blocks_mined) + " blocks mined") : "")),
        a.nonce != null ? [el("dt", null, "Nonce"), el("dd", { class: "num" }, fmtInt(a.nonce))] : [],
      ));

      if (a.token_holdings && a.token_holdings.length) {
        frag.appendChild(el("h2", null, "Token Balances (" + a.token_holdings.length + ")",
          a.token_balance_source ? el("span", { class: "sub-h" }, "Source: " + a.token_balance_source) : null));
        frag.appendChild(el("div", { class: "tok-bal-grid" }, a.token_holdings.map((th) => el("div", { class: "tok-bal-card" },
          el("div", { style: { display: "flex", justifyContent: "space-between", alignItems: "center", gap: ".5rem" } },
            tokenSymLink(th.id, th.symbol),
            el("span", { class: "muted", style: { fontSize: ".78rem" } }, th.name || ""),
          ),
          el("div", { class: "num", style: { fontSize: "1.12rem", fontWeight: "750", color: "var(--ink)", marginTop: ".2rem" } }, fmtAmount(th.balance, 6)),
          el("div", { class: "mono muted", style: { fontSize: ".74rem" } }, shortHash(th.id, 10, 8)),
        ))));
      }

      const payoutCount = a.internal_count != null ? a.internal_count : ((a.internal_transfers && a.internal_transfers.length) || 0);
      const nftCount = (a.nft_holdings && a.nft_holdings.length) || 0;
      frag.appendChild(el("div", { class: "tabs" },
        el("button", { type: "button", class: "tab-btn" + (tab === "txs" ? " active" : ""), onclick: () => renderAddress(addr, "txs", 0) },
          "Transactions", el("span", { class: "tab-count" }, fmtInt(txTotal))),
        el("button", { type: "button", class: "tab-btn" + (tab === "tokens" ? " active" : ""), onclick: () => renderAddress(addr, "tokens", 0) },
          "Token Transfers", el("span", { class: "tab-count" }, fmtInt(a.token_transfer_count || 0))),
        payoutCount > 0 ? el("button", { type: "button", class: "tab-btn" + (tab === "payouts" ? " active" : ""), onclick: () => renderAddress(addr, "payouts", 0) },
          "Pool Payouts", el("span", { class: "tab-count" }, fmtInt(payoutCount))) : null,
        nftCount > 0 ? el("button", { type: "button", class: "tab-btn" + (tab === "nfts" ? " active" : ""), onclick: () => renderAddress(addr, "nfts", 0) },
          "NFTs", el("span", { class: "tab-count" }, fmtInt(nftCount))) : null,
      ));

      if (tab === "txs") {
        if (a.txs && a.txs.length) {
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "Tx"), el("th", null, "Block"), el("th", null, "Action"), el("th", null, "Counterparty"), el("th", { class: "r" }, "Amount"), el("th", null, "Status"))),
            el("tbody", null, a.txs.map((t) => {
              const out = t.from === a.address;
              const other = out ? t.to : t.from;
              return el("tr", null,
                el("td", null, txLink(t.txid)),
                el("td", null, blockLink(t.height)),
                el("td", null, el("span", { class: "badge " + (out ? "badge-gold" : "badge-good") }, out ? "OUT" : "IN"), " ", el("span", { class: "badge badge-muted" }, t.action)),
                el("td", null, other ? addrEl(other) : el("span", { class: "muted" }, "Protocol")),
                el("td", { class: "r num nowrap" }, t.amount ? (fmtAmount(t.amount, 6) + " BBC") : "0 BBC"),
                el("td", null, statusBadge(t.status)),
              );
            })),
          )));
          addIf(frag, pager(page, a.more, (p) => renderAddress(addr, "txs", p)));
        } else {
          frag.appendChild(showEmpty("No transactions", "This address has no direct transactions yet."));
        }
      } else if (tab === "tokens") {
        if (tokXfers && tokXfers.transfers && tokXfers.transfers.length) {
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "Tx"), el("th", null, "Time (PST)"), el("th", null, "Dir / Type"), el("th", null, "Counterparty"), el("th", { class: "r" }, "Amount"))),
            el("tbody", null, tokXfers.transfers.map((x) => {
              const dirCls = x.direction === "in" ? "badge-good" : x.direction === "out" ? "badge-gold" : "badge-muted";
              const other = x.direction === "out" ? x.to : x.from;
              return el("tr", null,
                el("td", null, txLink(x.txid), el("div", { class: "muted", style: { fontSize: ".76rem" } }, blockLink(x.height))),
                el("td", null, timeCell(x.ts)),
                el("td", null, el("span", { class: "badge " + dirCls }, x.direction.toUpperCase()), " ", kindBadge(x.kind)),
                el("td", null, other ? addrEl(other) : el("span", { class: "muted" }, "Protocol")),
                el("td", { class: "r num nowrap" }, el("strong", { style: { color: "var(--gold)" } }, fmtAmount(x.amount, 6)), " ", tokenSymLink(x.token_id, x.symbol)),
              );
            })),
          )));
          addIf(frag, pager(page, tokXfers.more, (p) => renderAddress(addr, "tokens", p)));
        } else {
          frag.appendChild(showEmpty("No token transfers", "This address has no indexed token transfers yet."));
        }
      } else if (tab === "payouts") {
        const rows = a.internal_transfers || [];
        if (rows.length) {
          frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
            el("thead", null, el("tr", null, el("th", null, "Tx"), el("th", null, "Block"), el("th", null, "Pool"), el("th", { class: "r" }, "Amount (BBC)"))),
            el("tbody", null, rows.map((p) => el("tr", null,
              el("td", null, txLink(p.txid)),
              el("td", null, blockLink(p.height)),
              el("td", null, addrEl(p.from)),
              el("td", { class: "r num nowrap" }, fmtAmount(p.amount, 8) + " BBC"),
            ))),
          )));
        } else {
          frag.appendChild(showEmpty("No pool payouts", "No pool payouts received by this address."));
        }
      } else if (tab === "nfts") {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "Collection"), el("th", null, "Item ID"), el("th", { class: "r" }, "Amount"))),
          el("tbody", null, (a.nft_holdings || []).map((n) => el("tr", null,
            el("td", null, el("a", { href: "#/nft/" + n.collection }, n.name || shortHash(n.collection, 10, 8))),
            el("td", { class: "num" }, el("a", { href: "#/nft/" + n.collection + "/" + n.item_id }, "#" + n.item_id)),
            el("td", { class: "r num" }, n.amount),
          ))),
        )));
      }

      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load address: " + err.message, () => renderAddress(addr, tab, page));
    }
  }

  // =========================================================================
  // VIEW: HOLDERS (#/holders)
  // =========================================================================
  async function renderHolders(page = 0, query = "") {
    const seq = ++routeSeq;
    setNav("nav-holders");
    showLoading("BBC Holders");
    try {
      const qs = new URLSearchParams({ page: String(page), limit: "50" });
      if (query) qs.set("q", query);
      const data = await api("/api/holders?" + qs);
      if (seq !== routeSeq) return;

      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "BBC Holders",
        el("span", { class: "badge badge-cyan" }, fmtInt(data.holder_count) + " addresses"),
        data.balance_source ? el("span", { class: "sub-h" }, "Source: " + data.balance_source) : null,
      ));

      const fInput = el("input", { type: "search", placeholder: "Filter by address…", value: query });
      frag.appendChild(el("form", { class: "filter", onsubmit: (e) => { e.preventDefault(); renderHolders(0, fInput.value.trim()); } },
        fInput, el("button", { type: "submit", class: "btn btn-primary" }, "Filter"),
        query ? el("button", { type: "button", class: "btn", onclick: () => renderHolders(0, "") }, "Clear") : null));

      if (data.holders && data.holders.length) {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "#"), el("th", null, "Address"), el("th", { class: "r" }, "Balance (BBC)"), el("th", { class: "r" }, "Share"))),
          el("tbody", null, data.holders.map((h) => el("tr", null,
            el("td", { class: "num muted" }, h.rank),
            el("td", null, addrEl(h.address, { copy: true })),
            el("td", { class: "r num nowrap" }, fmtAmount(h.balance, 6) + " BBC"),
            el("td", { class: "r num" }, (h.share * 100).toFixed(2) + "%", el("span", { class: "bar-share" }, el("i", { style: { width: Math.min(100, h.share * 100) + "%" } }))),
          ))),
        )));
        addIf(frag, pager(page, data.more, (p) => renderHolders(p, query)));
      } else {
        frag.appendChild(showEmpty("No holders found", "Try a different filter."));
      }
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load holders: " + err.message, () => renderHolders(page, query));
    }
  }

  // =========================================================================
  // VIEW: NFTs (#/nfts, #/nft/<cid>, #/nft/<cid>/<item>)
  // =========================================================================
  async function renderNfts(page = 0) {
    const seq = ++routeSeq;
    setNav("nav-nfts");
    showLoading("NFT Collections");
    try {
      const data = await api("/api/nfts?page=" + page + "&limit=50");
      if (seq !== routeSeq) return;
      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "NFT Collections", el("span", { class: "badge badge-purple" }, fmtInt(data.count) + " collections")));
      if (data.collections && data.collections.length) {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "Name"), el("th", null, "Collection ID"), el("th", null, "Creator"), el("th", { class: "r" }, "Items"))),
          el("tbody", null, data.collections.map((c) => el("tr", null,
            el("td", null, el("a", { href: "#/nft/" + c.id, style: { fontWeight: "650" } }, c.name || "Unnamed")),
            el("td", null, el("span", { class: "addr-wrap" }, el("a", { href: "#/nft/" + c.id, class: "mono" }, shortHash(c.id, 10, 8)), copyBtn(c.id))),
            el("td", null, addrEl(c.creator)),
            el("td", { class: "r num" }, fmtInt(c.items)),
          ))),
        )));
        addIf(frag, pager(page, data.more, (p) => renderNfts(p)));
      } else {
        frag.appendChild(showEmpty("No NFT collections", "No collections indexed yet."));
      }
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load NFTs: " + err.message, () => renderNfts(page));
    }
  }

  async function renderNftCollection(cid, page = 0) {
    const seq = ++routeSeq;
    setNav("nav-nfts");
    showLoading("NFT Collection");
    try {
      const data = await api("/api/nft/" + encodeURIComponent(cid) + "?page=" + page + "&limit=50");
      if (seq !== routeSeq) return;
      if (!data) return view.replaceChildren(showEmpty("Collection not found", 'No collection matched "' + cid + '".'));
      const c = data.collection || data;
      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, c.name || "NFT Collection", el("span", { class: "badge badge-purple" }, fmtInt(c.items) + " items")));
      frag.appendChild(el("dl", { class: "kv" },
        el("dt", null, "Collection ID"), el("dd", null, el("span", { class: "addr-wrap" }, el("span", { class: "mono" }, c.id), copyBtn(c.id))),
        el("dt", null, "Creator"), el("dd", null, addrEl(c.creator, { full: true, copy: true })),
        el("dt", null, "Created Block"), el("dd", null, blockLink(c.created_height)),
      ));
      if (data.items && data.items.length) {
        frag.appendChild(el("h2", null, "Items"));
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "Item ID"), el("th", null, "Owner"), el("th", { class: "r" }, "Supply"))),
          el("tbody", null, data.items.map((it) => el("tr", null,
            el("td", { class: "num" }, el("a", { href: "#/nft/" + c.id + "/" + it.item_id }, "#" + it.item_id)),
            el("td", null, it.owner ? addrEl(it.owner) : el("span", { class: "muted" }, "Multi-holder")),
            el("td", { class: "r num" }, it.supply),
          ))),
        )));
        addIf(frag, pager(page, data.more, (p) => renderNftCollection(cid, p)));
      }
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load collection: " + err.message, () => renderNftCollection(cid, page));
    }
  }

  async function renderNftItem(cid, itemId) {
    const seq = ++routeSeq;
    setNav("nav-nfts");
    showLoading("NFT #" + itemId);
    try {
      const data = await api("/api/nft/" + encodeURIComponent(cid) + "/" + encodeURIComponent(itemId));
      if (seq !== routeSeq) return;
      if (!data) return view.replaceChildren(showEmpty("NFT item not found", "Item #" + itemId + " not found."));
      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "Item #" + itemId, el("a", { href: "#/nft/" + cid, class: "btn" }, "← Collection")));
      frag.appendChild(el("dl", { class: "kv" },
        el("dt", null, "Collection"), el("dd", null, el("a", { href: "#/nft/" + cid, class: "mono" }, cid)),
        el("dt", null, "Owner"), el("dd", null, data.item && data.item.owner ? addrEl(data.item.owner, { full: true, copy: true }) : el("span", { class: "muted" }, "—")),
        el("dt", null, "Supply"), el("dd", { class: "num" }, (data.item && data.item.supply) || "1"),
        el("dt", null, "Metadata"), el("dd", { class: "mono muted" }, (data.item && data.item.metadata) || "—"),
      ));
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load NFT item: " + err.message, () => renderNftItem(cid, itemId));
    }
  }

  // =========================================================================
  // VIEW: MINERS (#/miners)
  // =========================================================================
  async function renderMiners(win = 2880) {
    const seq = ++routeSeq;
    setNav("nav-miners");
    showLoading("Miners");
    try {
      const data = await api("/api/miners?window=" + win);
      if (seq !== routeSeq) return;
      const frag = document.createDocumentFragment();
      frag.appendChild(el("h1", null, "Miners",
        el("div", { style: { display: "flex", gap: ".4rem" } },
          ...[1000, 2880, 10000].map((w) => el("button", {
            type: "button", class: "btn" + (w === win ? " btn-primary" : ""),
            onclick: () => renderMiners(w),
          }, fmtInt(w) + " blocks")),
        ),
      ));
      if (data.miners && data.miners.length) {
        frag.appendChild(el("div", { class: "tablewrap" }, el("table", null,
          el("thead", null, el("tr", null, el("th", null, "#"), el("th", null, "Miner Address"), el("th", { class: "r" }, "Blocks"), el("th", { class: "r" }, "Share"), el("th", { class: "r" }, "Rewards Paid"))),
          el("tbody", null, data.miners.map((m, i) => el("tr", null,
            el("td", { class: "num muted" }, i + 1),
            el("td", null, el("span", { class: "dot", style: { background: minerColor(m.address) } }), addrEl(m.address, { copy: true })),
            el("td", { class: "r num" }, fmtInt(m.blocks)),
            el("td", { class: "r num" }, (m.share * 100).toFixed(2) + "%", el("span", { class: "bar-share" }, el("i", { style: { width: Math.min(100, m.share * 100) + "%" } }))),
            el("td", { class: "r num nowrap" }, fmtAmount(m.paid, 4) + " BBC"),
          ))),
        )));
      } else {
        frag.appendChild(showEmpty("No miners in window", "Try a wider block window."));
      }
      view.replaceChildren(frag);
    } catch (err) {
      showError("Failed to load miners: " + err.message, () => renderMiners(win));
    }
  }

  // --- Shared pager
  function pager(page, more, onPage) {
    if (page === 0 && !more) return null;
    return el("div", { class: "pager" },
      el("button", { type: "button", class: "btn", disabled: page <= 0, onclick: () => onPage(page - 1) }, "← Previous"),
      el("span", { class: "muted num" }, "Page " + (page + 1)),
      el("button", { type: "button", class: "btn", disabled: !more, onclick: () => onPage(page + 1) }, "Next →"),
    );
  }

  // --- Router + live auto-refresh on Home
  function scheduleLive() {
    if (liveTimer) { clearInterval(liveTimer); liveTimer = null; }
    const h = (location.hash || "#/").slice(1);
    if (liveEnabled && (h === "/" || h === "")) {
      liveTimer = setInterval(() => {
        const cur = (location.hash || "#/").slice(1);
        if (liveEnabled && (cur === "/" || cur === "") && document.visibilityState === "visible") {
          renderHome(true);
        }
      }, 6000);
    }
  }

  function dispatch(keepScroll = false) {
    if (!keepScroll) window.scrollTo(0, 0);
    const raw = (location.hash || "#/").replace(/^#/, "");
    const parts = raw.split("/").filter(Boolean);
    scheduleLive();
    if (parts.length === 0) return renderHome(false);
    if (parts[0] === "block" && parts[1]) return renderBlock(decodeURIComponent(parts[1]));
    if (parts[0] === "tx" && parts[1]) return renderTx(decodeURIComponent(parts[1]));
    if (parts[0] === "address" && parts[1]) return renderAddress(decodeURIComponent(parts[1]));
    if (parts[0] === "holders") return renderHolders(0);
    if (parts[0] === "tokens") return renderTokens(0);
    if (parts[0] === "token" && parts[1]) return renderToken(decodeURIComponent(parts[1]));
    if (parts[0] === "nfts") return renderNfts(0);
    if (parts[0] === "nft" && parts[1] && parts[2]) return renderNftItem(decodeURIComponent(parts[1]), decodeURIComponent(parts[2]));
    if (parts[0] === "nft" && parts[1]) return renderNftCollection(decodeURIComponent(parts[1]));
    if (parts[0] === "miners") return renderMiners(2880);
    return renderHome(false);
  }

  window.addEventListener("hashchange", () => dispatch(false));

  api("/api/labels").then((l) => { if (l) LABELS = l; }).catch(() => {}).finally(() => {
    dispatch(false);
    setInterval(() => {
      if (document.visibilityState === "visible") {
        api("/api/status").then(updateChip).catch(() => {});
      }
    }, 15000);
  });
})();
