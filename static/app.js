const state = {
  account: null,
  scan: null,
  paper: null,
  selected: null,
  lastRiskPayload: null,
};

const fmtINR = (v, dec = 2) => {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const num = Number(v);
  return "₹" + num.toLocaleString("en-IN", { minimumFractionDigits: dec, maximumFractionDigits: dec });
};

const fmtSignedINR = (v) => {
  const n = Number(v || 0);
  return (n >= 0 ? "+" : "-") + fmtINR(Math.abs(n));
};

function updateISTClock() {
  const now = new Date();
  const ist = new Date(now.toLocaleString("en-US", { timeZone: "Asia/Kolkata" }));
  const hh = ist.getHours(), mm = ist.getMinutes(), ss = ist.getSeconds();
  const pad = (x) => String(x).padStart(2, "0");
  const targetSec = 15 * 3600 + 15 * 60;
  const curSec = hh * 3600 + mm * 60 + ss;
  const cdEl = document.getElementById("misCountdown");
  if (curSec < targetSec && ist.getDay() >= 1 && ist.getDay() <= 5) {
    const rem = targetSec - curSec;
    const rh = Math.floor(rem / 3600);
    const rm = Math.floor((rem % 3600) / 60);
    const rs = rem % 60;
    cdEl.textContent = `Flat-by 15:15 IST: ${pad(rh)}:${pad(rm)}:${pad(rs)}`;
    cdEl.classList.toggle("urgent", rem <= 1800);
  } else {
    cdEl.textContent = `IST ${pad(hh)}:${pad(mm)}:${pad(ss)} (Post 15:15 cutoff)`;
    cdEl.classList.remove("urgent");
  }
}

async function loadAccount() {
  const res = await fetch("/api/account");
  const data = await res.json();
  if (data.error) throw new Error(data.error);
  state.account = data;

  const ms = data.market_status;
  const pill = document.getElementById("marketPill");
  pill.textContent = `NSE ${ms.state} • ${ms.now_ist.slice(11, 16)} IST`;
  pill.className = "status-pill " + (ms.is_open ? "open" : "closed");

  const mp = document.getElementById("modePill");
  mp.textContent = data.live_orders_enabled ? "LIVE FLAG ON (MANUAL CONFIRM)" : "PAPER / DRY-RUN";
  mp.className = "mode-pill" + (data.live_orders_enabled ? " live" : "");

  document.getElementById("kpiCash").textContent = fmtINR(data.margin.clear_cash);
  document.getElementById("kpiMarginUsed").textContent = `Margin used: ${fmtINR(data.margin.net_margin_used)}`;
  document.getElementById("kpiBuyingPower").textContent = fmtINR(data.margin.est_5x_buying_power);
  document.getElementById("kpiSpendable").textContent = `90% cash after buffer: ${fmtINR(data.margin.clear_cash * 0.9)}`;

  const hs = data.holdings_summary;
  document.getElementById("kpiPortfolio").textContent = fmtINR(hs.total_current);
  const pnlEl = document.getElementById("kpiPnl");
  pnlEl.innerHTML = `P&amp;L: <span class="${hs.total_pnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(hs.total_pnl)} (${hs.total_pnl_pct >= 0 ? "+" : ""}${hs.total_pnl_pct}%)</span>`;
  document.getElementById("holdingsBadge").textContent = hs.count;
  document.getElementById("holdingsSummaryLine").textContent =
    `${hs.count} holdings • Invested ${fmtINR(hs.total_invested)} • Current ${fmtINR(hs.total_current)} • P&L ${fmtSignedINR(hs.total_pnl)} (${hs.total_pnl_pct}%)`;

  renderPositions(data.positions || []);
  renderHoldings(data.holdings || []);
}

async function loadPicks(forceRefresh = false) {
  const btn = document.getElementById("btnRescan");
  const statusEl = document.getElementById("scanStatusText");
  btn.disabled = true;
  statusEl.textContent = forceRefresh ? "Scanning all 495 NIFTY 500 stocks + live Groww MIS leverage…" : "Loading today's MIS picks…";

  try {
    const maxLoss = document.getElementById("inpMaxLoss").value || "150";
    const buf = (Number(document.getElementById("inpBuffer").value || 10) / 100).toFixed(2);
    const res = await fetch(`/api/picks?refresh=${forceRefresh}&max_loss=${maxLoss}&buffer=${buf}`);
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    state.scan = data;

    const b = data.breadth;
    document.getElementById("kpiBreadth").textContent = `${b.orb_breakouts} ORB / ${b.scanned_intraday}`;
    document.getElementById("kpiScanTime").textContent = `${data.mode} • ${data.scan_time_ist.slice(11, 19)} IST (${data.elapsed_sec}s)`;
    statusEl.textContent = `${b.mis_verified_picks} verified (${b.mis_leveraged_picks} MIS leveraged) • ${data.scan_time_ist.slice(11, 16)} IST`;

    renderPicks();
    if (!state.selected && data.picks && data.picks.length) {
      selectPick(data.picks[0]);
    }
  } catch (err) {
    statusEl.textContent = "Scan error: " + err.message;
  } finally {
    btn.disabled = false;
  }
}

function getRecomputedSizing(p) {
  const cash = state.account ? state.account.margin.clear_cash : (state.scan?.account?.available_cash_inr || 0);
  const maxLoss = Math.max(10, Number(document.getElementById("inpMaxLoss").value || 150));
  const buf = Math.min(0.5, Math.max(0, Number(document.getElementById("inpBuffer").value || 10) / 100));
  const spendable = cash * (1 - buf);
  const marginPerSh = Math.max(p.total_req_per_share || p.entry, 0.01);
  const byMargin = Math.floor(spendable / marginPerSh);
  const byRisk = Math.floor(maxLoss / Math.max(p.risk_per_share, 0.05));
  const qty = Math.min(byMargin, byRisk);
  const notional = qty * p.entry;
  const marginUsed = qty * marginPerSh;
  const riskPos = qty * p.risk_per_share;
  const gross2R = qty * (p.target_2r - p.entry);
  const brok = Math.min(20, Math.max(5, notional * 0.0005)) * 2;
  const charges = qty > 0 ? brok + notional * (0.00025 + 0.000065 + 0.000002 + 0.00003) + brok * 0.18 : 0;
  return { qty, byMargin, byRisk, notional, marginUsed, riskPos, gross2R, charges, net2R: gross2R - charges };
}

function renderPicks() {
  const tbody = document.getElementById("picksTbody");
  if (!state.scan || !state.scan.picks) return;

  const q = (document.getElementById("searchPicks").value || "").trim().toLowerCase();
  const misOnly = document.getElementById("fltMisOnly").checked;
  const fitsCash = document.getElementById("fltFitsCash").checked;
  const posR = document.getElementById("fltPosR").checked;

  const rows = state.scan.picks.filter((p) => {
    if (misOnly && !p.mis_eligible) return false;
    const sz = getRecomputedSizing(p);
    if (fitsCash && sz.byMargin < 1) return false;
    if (posR && p.tm_avg_r <= 0) return false;
    if (q && !p.symbol.toLowerCase().includes(q) && !(p.industry || "").toLowerCase().includes(q) && !(p.company || "").toLowerCase().includes(q)) {
      return false;
    }
    return true;
  });

  document.getElementById("picksBadge").textContent = rows.length;
  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="12" class="empty-row">No setups match current filters. Try unchecking a filter or clicking "Scan NIFTY 500".</td></tr>`;
    return;
  }

  tbody.innerHTML = rows.map((p, idx) => {
    const sz = getRecomputedSizing(p);
    const isSel = state.selected && state.selected.symbol === p.symbol;
    const levTag = p.mis_leverage >= 4 ? "tag-green" : (p.mis_eligible ? "tag-amber" : "");
    const rCls = p.tm_avg_r >= 0.05 ? "pos" : (p.tm_avg_r < 0 ? "neg" : "warn");
    return `
      <tr class="${isSel ? "selected" : ""}" data-sym="${p.symbol}">
        <td>${idx + 1}</td>
        <td>
          <div class="sym-cell">
            <span class="sym-name">${p.symbol} <span class="${p.day_chg_pct >= 0 ? "pos" : "neg"}" style="font-size:11px">${p.day_chg_pct >= 0 ? "+" : ""}${p.day_chg_pct}%</span></span>
            <span class="sym-sub">${p.industry || p.company}</span>
            <div class="tag-row">
              ${p.setups.slice(0, 3).map((t) => `<span class="tag ${t.includes("MIS") ? "tag-green" : t.includes("20D") ? "tag-blue" : ""}">${t}</span>`).join("")}
            </div>
          </div>
        </td>
        <td>
          <span class="tag ${levTag}">${p.mis_leverage}x MIS</span>
          <div class="sym-sub">${fmtINR(p.mis_margin_per_share)}/sh</div>
        </td>
        <td class="num"><strong>${fmtINR(p.entry)}</strong><div class="sym-sub">+${p.above_orh_pct}% ORH</div></td>
        <td class="num neg">${fmtINR(p.stop)}<div class="sym-sub">-${p.risk_pct}% (${p.stop_rule})</div></td>
        <td class="num pos">${fmtINR(p.target_15r)}<div class="sym-sub">2R: ${fmtINR(p.target_2r)}</div></td>
        <td class="num"><strong>${sz.qty}</strong><div class="sym-sub">max ${sz.byMargin}</div></td>
        <td class="num">${fmtINR(sz.marginUsed)}<div class="sym-sub">notl ${fmtINR(sz.notional, 0)}</div></td>
        <td class="num">
          <span class="neg">-${fmtINR(sz.riskPos)}</span>
          <div class="${sz.net2R >= 0 ? "pos" : "neg"}" style="font-size:11px">${fmtSignedINR(sz.net2R)} net</div>
        </td>
        <td class="num"><strong>${p.rel_vol}x</strong></td>
        <td class="num ${rCls}">${p.tm_avg_r >= 0 ? "+" : ""}${p.tm_avg_r.toFixed(3)}R</td>
        <td><button class="btn btn-ghost btn-xs">Plan</button></td>
      </tr>
    `;
  }).join("");

  tbody.querySelectorAll("tr[data-sym]").forEach((tr) => {
    tr.addEventListener("click", () => {
      const sym = tr.getAttribute("data-sym");
      const found = state.scan.picks.find((x) => x.symbol === sym);
      if (found) selectPick(found);
    });
  });
}

function selectPick(p) {
  state.selected = p;
  state.lastRiskPayload = null;
  document.getElementById("detEmpty").classList.add("hidden");
  document.getElementById("detBody").classList.remove("hidden");
  document.getElementById("riskBox").classList.add("hidden");
  document.getElementById("btnCopyJson").disabled = true;

  document.getElementById("detSymbol").textContent = `${p.symbol} (${p.exchange})`;
  document.getElementById("detMeta").textContent = `${p.company} • ${p.industry}`;
  document.getElementById("detLev").textContent = `${p.mis_leverage}x Groww MIS (${fmtINR(p.mis_margin_per_share)}/sh)`;

  document.getElementById("detOR").textContent = `${fmtINR(p.or_low)} – ${fmtINR(p.or_high)}`;
  document.getElementById("detTM").textContent = `${p.tm_avg_r >= 0 ? "+" : ""}${p.tm_avg_r.toFixed(3)}R (${p.tm_target_pct}% T / ${p.tm_stop_pct}% S)`;
  document.getElementById("detHist").textContent = p.hist_orb;
  document.getElementById("detVol").textContent = `₹${p.turnover_cr} Cr • ${p.rel_vol}x RVOL`;

  const sz = getRecomputedSizing(p);
  document.getElementById("edEntry").value = p.entry.toFixed(2);
  document.getElementById("edStop").value = p.stop.toFixed(2);
  document.getElementById("edTarget").value = p.target_2r.toFixed(2);
  document.getElementById("edQty").value = Math.max(sz.qty, 1);

  renderPicks();
  updateLiveCalcAndChart();
}

function updateLiveCalcAndChart() {
  const p = state.selected;
  if (!p) return;
  const entry = Number(document.getElementById("edEntry").value || p.entry);
  const stop = Number(document.getElementById("edStop").value || p.stop);
  const target = Number(document.getElementById("edTarget").value || p.target_2r);
  const qty = Math.max(1, parseInt(document.getElementById("edQty").value || "1", 10));

  const riskSh = Math.max(entry - stop, 0);
  const rewSh = Math.max(target - entry, 0);
  const rr = riskSh > 0 ? (rewSh / riskSh) : 0;
  const notional = qty * entry;
  const marginPerSh = p.total_req_per_share || entry;
  const marginReq = qty * marginPerSh;
  const maxLoss = qty * riskSh;
  const grossProfit = qty * rewSh;
  const brok = Math.min(20, Math.max(5, notional * 0.0005)) * 2;
  const charges = brok + notional * (0.00025 + 0.000065 + 0.000002 + 0.00003) + brok * 0.18;
  const netProfit = grossProfit - charges;
  const cash = state.account ? state.account.margin.clear_cash : 0;

  document.getElementById("calcSummary").innerHTML = `
    <div>Notional: <strong>${fmtINR(notional)}</strong></div>
    <div>Groww MIS Margin: <strong class="${marginReq <= cash ? "pos" : "neg"}">${fmtINR(marginReq)}</strong></div>
    <div>Max Loss @ Stop: <strong class="neg">-${fmtINR(maxLoss)}</strong></div>
    <div>R:R Ratio: <strong class="${rr >= 1.5 ? "pos" : "neg"}">${rr.toFixed(2)} : 1</strong></div>
    <div>Gross Target Profit: <strong class="pos">+${fmtINR(grossProfit)}</strong></div>
    <div>Est. Net (after ₹${charges.toFixed(1)} chg): <strong class="${netProfit >= 0 ? "pos" : "neg"}">${fmtSignedINR(netProfit)}</strong></div>
  `;

  drawCandlestickChart(p.today_bars || [], { entry, stop, target2: target, target15: entry + 1.5 * riskSh, orHigh: p.or_high, orLow: p.or_low });
}

function drawCandlestickChart(bars, levels) {
  const svg = document.getElementById("intradayChart");
  if (!bars.length) {
    svg.innerHTML = `<text x="260" y="105" text-anchor="middle" fill="#8b9bb4" font-size="12">No 5m intraday candles available</text>`;
    return;
  }
  const W = 520, H = 210, padL = 8, padR = 54, padT = 10, padB = 18;
  const prices = [levels.entry, levels.stop, levels.target2, levels.orHigh, levels.orLow];
  bars.forEach((b) => { prices.push(b.high, b.low); });
  const minP = Math.min(...prices) * 0.9985;
  const maxP = Math.max(...prices) * 1.0015;
  const span = Math.max(maxP - minP, 0.1);
  const yOf = (v) => padT + ((maxP - v) / span) * (H - padT - padB);

  const plotW = W - padL - padR;
  const step = plotW / Math.max(bars.length, 1);
  const cw = Math.max(2, Math.min(8, step * 0.65));

  let html = "";
  // Opening range band + distinct ORH / ORL dashed lines
  const yORH = yOf(levels.orHigh), yORL = yOf(levels.orLow);
  html += `<rect x="${padL}" y="${Math.min(yORH, yORL)}" width="${plotW}" height="${Math.max(1, Math.abs(yORL - yORH))}" fill="rgba(245,158,11,0.10)" />`;
  html += `<line x1="${padL}" y1="${yORH}" x2="${W - padR}" y2="${yORH}" stroke="#f59e0b" stroke-width="1" stroke-dasharray="2,3" opacity="0.85" />`;
  html += `<line x1="${padL}" y1="${yORL}" x2="${W - padR}" y2="${yORL}" stroke="#f59e0b" stroke-width="1" stroke-dasharray="2,3" opacity="0.65" />`;

  // Candles
  bars.forEach((b, i) => {
    const x = padL + i * step + step / 2;
    const up = b.close >= b.open;
    const col = up ? "#00d09c" : "#f43f5e";
    const yH = yOf(b.high), yL = yOf(b.low), yO = yOf(b.open), yC = yOf(b.close);
    html += `<line x1="${x}" y1="${yH}" x2="${x}" y2="${yL}" stroke="${col}" stroke-width="1" />`;
    html += `<rect x="${x - cw / 2}" y="${Math.min(yO, yC)}" width="${cw}" height="${Math.max(1.5, Math.abs(yC - yO))}" fill="${col}" rx="1" />`;
  });

  // Level lines
  const drawLvl = (val, color, label, dash = "4,3") => {
    const y = yOf(val);
    html += `<line x1="${padL}" y1="${y}" x2="${W - padR}" y2="${y}" stroke="${color}" stroke-width="1.2" stroke-dasharray="${dash}" />`;
    html += `<text x="${W - padR + 4}" y="${y + 3}" fill="${color}" font-size="9.5" font-weight="600">${label} ${val.toFixed(1)}</text>`;
  };
  drawLvl(levels.target2, "#00d09c", "2R");
  drawLvl(levels.target15, "#2dd4bf", "1.5", "2,4");
  drawLvl(levels.entry, "#38bdf8", "IN", "");
  drawLvl(levels.stop, "#f43f5e", "SL");

  // Time labels
  if (bars.length >= 2) {
    html += `<text x="${padL}" y="${H - 4}" fill="#8b9bb4" font-size="9.5">${bars[0].hhmm} IST</text>`;
    html += `<text x="${W - padR}" y="${H - 4}" text-anchor="end" fill="#8b9bb4" font-size="9.5">${bars[bars.length - 1].hhmm} IST</text>`;
  }
  svg.innerHTML = html;
}

async function runRiskCheck() {
  const p = state.selected;
  if (!p) return;
  const box = document.getElementById("riskBox");
  box.classList.remove("hidden", "pass", "block");
  box.textContent = "Running NSE MIS risk check against live Groww cash…";

  const body = {
    symbol: p.symbol,
    exchange: p.exchange,
    entry: Number(document.getElementById("edEntry").value),
    stop: Number(document.getElementById("edStop").value),
    target: Number(document.getElementById("edTarget").value),
    quantity: parseInt(document.getElementById("edQty").value, 10),
    max_loss_limit_inr: Number(document.getElementById("inpMaxLoss").value || 150),
    daily_loss_limit_inr: Number(document.getElementById("inpMaxLoss").value || 150) * 2.5,
    product: "MIS",
    save_ticket: true,
  };

  try {
    const res = await fetch("/api/risk-check", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    state.lastRiskPayload = data.groww_place_order;
    document.getElementById("btnCopyJson").disabled = false;

    const pass = data.status === "PASS";
    box.classList.add(pass ? "pass" : "block");
    box.innerHTML = `
      <div><strong>RISK VERDICT: ${data.status}</strong> (fp: <code>${data.fingerprint}</code> • ${data.checked_at_ist})</div>
      <div style="margin-top:4px;color:var(--muted);">
        Mode: <strong>${data.mode}</strong> • Groww MIS (${data.mis_leverage}x): Margin <strong>${fmtINR(data.margin_required_inr)}</strong> of ${fmtINR(data.available_cash_inr)} • Flat by ${data.flat_by_ist}
      </div>
      ${data.reasons.length ? `<ul style="margin:6px 0 0 16px;color:var(--red);">${data.reasons.map((r) => `<li>${r}</li>`).join("")}</ul>` : `<div style="margin-top:6px;color:var(--green);">Saved ticket to <code>trader_in/orders.json</code> &amp; <code>trader_in/state/risk.json</code>. Confirm in Antigravity chat ("yes") to place via <code>groww_place_order</code>.</div>`}
      <pre>${JSON.stringify(data.groww_place_order, null, 2)}</pre>
    `;
  } catch (err) {
    box.classList.add("block");
    box.textContent = "Error: " + err.message;
  }
}

function renderPositions(positions) {
  const el = document.getElementById("positionsContainer");
  const open = (positions || []).filter((p) => Number(p.quantity || 0) !== 0);
  if (!open.length) {
    el.innerHTML = `No open intraday positions right now. (All MIS positions must be squared off by <strong>15:15 IST</strong>.)`;
    return;
  }
  el.innerHTML = `
    <table class="data-table">
      <thead><tr><th>Symbol</th><th>Product</th><th class="num">Qty</th><th class="num">Avg</th><th class="num">P&amp;L</th></tr></thead>
      <tbody>
        ${open.map((p) => `<tr><td><strong>${p.trading_symbol}</strong></td><td>${p.product}</td><td class="num">${p.quantity}</td><td class="num">${fmtINR(p.net_price || p.average_price)}</td><td class="num">${fmtSignedINR(p.realised_pnl || p.pnl || 0)}</td></tr>`).join("")}
      </tbody>
    </table>
  `;
}

function renderHoldings(holdings) {
  const tbody = document.getElementById("holdingsTbody");
  const q = (document.getElementById("searchHoldings").value || "").trim().toLowerCase();
  const list = holdings.filter((h) => !q || h.symbol.toLowerCase().includes(q));
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-row">No holdings match filter.</td></tr>`;
    return;
  }
  tbody.innerHTML = list.map((h) => `
    <tr>
      <td><strong>${h.symbol}</strong></td>
      <td class="num">${h.qty}</td>
      <td class="num">${fmtINR(h.avg_price)}</td>
      <td class="num">${fmtINR(h.ltp)}</td>
      <td class="num ${h.day_chg_pct >= 0 ? "pos" : "neg"}">${h.day_chg_pct !== null ? ((h.day_chg_pct >= 0 ? "+" : "") + h.day_chg_pct + "%") : "—"}</td>
      <td class="num">${fmtINR(h.invested)}</td>
      <td class="num"><strong>${fmtINR(h.current)}</strong></td>
      <td class="num ${h.pnl >= 0 ? "pos" : "neg"}">${fmtSignedINR(h.pnl)} (${h.pnl_pct >= 0 ? "+" : ""}${h.pnl_pct}%)</td>
    </tr>
  `).join("");
}

// Event Wiring
document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => {
    document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    tab.classList.add("active");
    document.getElementById("tab-" + tab.dataset.tab).classList.add("active");
  });
});

document.getElementById("btnRescan").addEventListener("click", () => loadPicks(true));
document.getElementById("btnRefreshAccount").addEventListener("click", () => loadAccount());
document.getElementById("btnRiskCheck").addEventListener("click", runRiskCheck);
document.getElementById("btnCopyJson").addEventListener("click", async () => {
  if (!state.lastRiskPayload) return;
  await navigator.clipboard.writeText(JSON.stringify(state.lastRiskPayload, null, 2));
  const b = document.getElementById("btnCopyJson");
  b.textContent = "Copied!";
  setTimeout(() => { b.textContent = "Copy Groww JSON"; }, 1400);
});

["searchPicks", "fltMisOnly", "fltFitsCash", "fltPosR", "inpMaxLoss", "inpBuffer"].forEach((id) => {
  document.getElementById(id).addEventListener("input", () => {
    renderPicks();
    if (state.selected) {
      const sz = getRecomputedSizing(state.selected);
      document.getElementById("edQty").value = Math.max(sz.qty, 1);
      updateLiveCalcAndChart();
    }
  });
});

["edEntry", "edStop", "edTarget", "edQty"].forEach((id) => {
  document.getElementById(id).addEventListener("input", updateLiveCalcAndChart);
});

document.getElementById("searchHoldings").addEventListener("input", () => {
  if (state.account) renderHoldings(state.account.holdings || []);
});

// --- PAPER TRADING LAB (₹10,000 • 30-Session Learner) ---
async function loadPaper(refresh = true) {
  try {
    const res = await fetch(`/api/paper/status?refresh=${refresh}`);
    const data = await res.json();
    if (data.error) throw new Error(data.error);
    state.paper = data;
    renderPaper(data);
  } catch (err) {
    document.getElementById("paperLastTick").textContent = "Paper lab error: " + err.message;
  }
}

function renderPaper(d) {
  document.getElementById("paperBadge").textContent = d.open_trades.length;
  document.getElementById("paperOpenTag").textContent = `${d.open_trades.length} OPEN`;

  document.getElementById("pKpiEquity").textContent = fmtINR(d.equity_inr);
  document.getElementById("pKpiReturn").innerHTML =
    `Net Return: <span class="${d.total_return_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(d.total_return_inr)} (${d.total_return_pct >= 0 ? "+" : ""}${d.total_return_pct}%)</span>`;
  document.getElementById("pKpiCash").textContent = fmtINR(d.free_cash_inr);
  document.getElementById("pKpiMargin").textContent = `Locked MIS Margin: ${fmtINR(d.locked_margin_inr)}`;
  document.getElementById("pKpiSession").textContent = `Session ${d.session_number} / ${d.target_sessions}`;
  document.getElementById("pKpiStats").textContent =
    `${d.closed_count} closed (${d.wins}W/${d.losses}L, ${d.win_rate_pct}%) • Avg ${d.avg_hold_minutes}m • ${d.avg_r >= 0 ? "+" : ""}${d.avg_r}R`;
  document.getElementById("pKpiCharges").textContent = fmtINR(d.total_charges_inr);
  document.getElementById("pKpiGrossNet").innerHTML =
    `Realized Gross: ${fmtSignedINR(d.realized_gross_inr)} • Net: <span class="${d.realized_net_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(d.realized_net_inr)}</span>`;
  if (d.last_tick_ist) {
    document.getElementById("paperLastTick").textContent = `Live tick: ${d.last_tick_ist} • -5% SL / +10% Trailing Profit Floor (winners run!) • Smart momentum exit • Flat 15:15 IST`;
    const sp = document.getElementById("liveSyncPill");
    if (sp) sp.textContent = `● LIVE • ${d.last_tick_ist.slice(11, 19)}`;
  }

  // Open trades table
  const oBody = document.getElementById("paperOpenTbody");
  if (!d.open_trades.length) {
    oBody.innerHTML = `<tr><td colspan="10" class="empty-row">No open paper trades right now. Click "+ Scan & Enter Quick Trade" during 09:30–14:20 IST.</td></tr>`;
  } else {
    oBody.innerHTML = d.open_trades.map((t) => {
      const mtm = Number(t.unrealized_net_inr || 0);
      const gross = Number(t.unrealized_gross_inr || 0);
      return `
        <tr>
          <td>
            <div class="sym-cell">
              <span class="sym-name">${t.symbol}</span>
              <span class="sym-sub">${t.industry || t.company}</span>
              <div class="tag-row">${(t.setup_tags || []).slice(0, 3).map((x) => `<span class="tag tag-blue">${x}</span>`).join("")}</div>
            </div>
          </td>
          <td><span class="tag tag-green">${t.mis_leverage}x MIS</span><div class="sym-sub">Margin ${fmtINR(t.margin_used_inr)}</div></td>
          <td class="num"><strong>${t.quantity}</strong><div class="sym-sub">${fmtINR(t.notional_inr, 0)}</div></td>
          <td class="num">${fmtINR(t.entry_price)}<div class="sym-sub">${t.entry_hhmm} IST</div></td>
          <td class="num"><strong>${fmtINR(t.last_price)}</strong><div class="sym-sub">H:${t.highest_price} L:${t.lowest_price}</div></td>
          <td class="num">
            <span class="neg">SL ${fmtINR(t.stop_loss)}</span>${t.trailing_floor_roi_pct ? ` <span class="tag tag-green">+${t.trailing_floor_roi_pct}% FLOOR</span>` : (t.trailing_active ? ` <span class="tag tag-amber">BE TRAIL</span>` : "")}
            <div class="pos" style="font-size:11px">Trail @ +10% (Peak ${t.peak_roi_pct !== undefined ? (t.peak_roi_pct >= 0 ? "+" : "") + t.peak_roi_pct + "%" : "—"})</div>
            ${t.predicted_win_prob ? `<div class="sym-sub">ML WinP: <strong>${t.predicted_win_prob}%</strong></div>` : ""}
          </td>
          <td class="num"><strong>${t.elapsed_minutes || 0}m</strong><div class="sym-sub">Flat by 15:15 IST</div></td>
          <td class="num neg">-${fmtINR(t.est_charges_inr)}</td>
          <td class="num"><strong class="${mtm >= 0 ? "pos" : "neg"}">${fmtSignedINR(mtm)}</strong><div class="sym-sub">Gross ${fmtSignedINR(gross)}</div></td>
          <td><button class="btn btn-ghost btn-xs btn-close-paper" data-tid="${t.id}">Exit Now</button></td>
        </tr>
      `;
    }).join("");

    oBody.querySelectorAll(".btn-close-paper").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        btn.disabled = true;
        btn.textContent = "Closing…";
        const r = await fetch("/api/paper/close", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ trade_id: btn.dataset.tid }),
        });
        const j = await r.json();
        if (j.state) {
          state.paper = j.state;
          renderPaper(j.state);
        }
      });
    });
  }

  // Closed trades table
  const cBody = document.getElementById("paperClosedTbody");
  if (!d.closed_trades.length) {
    cBody.innerHTML = `<tr><td colspan="9" class="empty-row">No closed paper trades yet — exits log here automatically after 15–60 min or stop/target hit.</td></tr>`;
  } else {
    cBody.innerHTML = d.closed_trades.map((t) => {
      const chg = t.charges || {};
      const taxes = Number(chg.total_charges || 0) - Number(chg.brokerage || 0);
      return `
        <tr>
          <td><strong>${t.symbol}</strong><div class="sym-sub">${t.date}</div></td>
          <td>${fmtINR(t.entry_price)} (${t.entry_hhmm}) → ${fmtINR(t.exit_price)} (${t.exit_hhmm})</td>
          <td class="num">${t.hold_minutes}m</td>
          <td class="num">${t.quantity} (${t.mis_leverage}x)</td>
          <td class="num ${t.gross_pnl_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(t.gross_pnl_inr)}</td>
          <td class="num neg">-${fmtINR(chg.brokerage)}</td>
          <td class="num neg">-${fmtINR(taxes)}</td>
          <td class="num"><strong class="${t.net_pnl_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(t.net_pnl_inr)}</strong><div class="sym-sub">${t.r_multiple >= 0 ? "+" : ""}${t.r_multiple}R</div></td>
          <td><span class="tag ${t.net_pnl_inr >= 0 ? "tag-green" : "tag-amber"}">${t.exit_reason}</span></td>
        </tr>
      `;
    }).join("");
  }

  // Statutory charges summary
  const cb = d.charges_breakdown || {};
  document.getElementById("paperChargesSummary").innerHTML = `
    <div>Groww Brokerage: <strong>${fmtINR(cb.brokerage)}</strong></div>
    <div>STT (0.025% Sell): <strong>${fmtINR(cb.stt)}</strong></div>
    <div>NSE Exch Txn: <strong>${fmtINR(cb.exchange_txn)}</strong></div>
    <div>Stamp Duty (Buy): <strong>${fmtINR(cb.stamp_duty)}</strong></div>
    <div>SEBI + NSE IPFT: <strong>${fmtINR((cb.sebi || 0) + (cb.ipft || 0))}</strong></div>
    <div>GST (18%): <strong>${fmtINR(cb.gst)}</strong></div>
  `;

  // Learning weights, ML Brier calibration & lessons
  const learn = d.learning || {};
  const ml = d.ml_model || {};
  const oos = ml.oos_metrics || {};
  const lc = ml.live_calibration || {};
  document.getElementById("learnMeta").textContent =
    `ML Bootstrap: ${ml.bootstrap_samples || 0} trades (OOS Acc ${oos.oos_accuracy_pct || "—"}%, Brier ${oos.oos_brier_score || "—"}) • Live cal: ${lc.count || 0} (Brier ${lc.avg_brier ?? "—"})`;
  const wEntries = Object.entries(learn.weights || {});
  document.getElementById("learnWeights").innerHTML = wEntries.map(([k, v]) =>
    `<div class="weight-chip"><span>${k.replace(/_/g, " ")}</span><strong>${Number(v).toFixed(2)}</strong></div>`
  ).join("");
  document.getElementById("learnLessons").innerHTML = (learn.lessons || []).slice(0, 8).map((l) => `<li>${l}</li>`).join("");
}

document.getElementById("btnPaperEnter").addEventListener("click", async () => {
  const b = document.getElementById("btnPaperEnter");
  b.disabled = true;
  b.textContent = "Scanning NIFTY 500 + Groww MIS…";
  try {
    const r = await fetch("/api/paper/enter", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ max_new: 2 }),
    });
    const j = await r.json();
    if (j.state) {
      state.paper = j.state;
      renderPaper(j.state);
    }
  } finally {
    b.disabled = false;
    b.textContent = "+ Scan & Enter Quick Trade";
  }
});

document.getElementById("btnPaperRefresh").addEventListener("click", () => loadPaper(true));
document.getElementById("btnPaperCopyReport").addEventListener("click", async () => {
  if (!state.paper || !state.paper.today_report_md) return;
  await navigator.clipboard.writeText(state.paper.today_report_md);
  const b = document.getElementById("btnPaperCopyReport");
  b.textContent = "Copied Statement!";
  setTimeout(() => { b.textContent = "Copy Daily P&L Statement"; }, 1600);
});

// --- OPTIONS LAB (CE / PE • ₹10,000) ---
async function loadOptions(refreshScan = false) {
  try {
    const res = await fetch(`/api/options/status?refresh=${refreshScan}`);
    const d = await res.json();
    if (d.error) throw new Error(d.error);
    renderOptions(d);
  } catch (err) {
    const el = document.getElementById("optLastTick");
    if (el) el.textContent = "Options lab error: " + err.message;
  }
}

function renderOptions(d) {
  document.getElementById("optBadge").textContent = d.open_trades.length;
  document.getElementById("optOpenTag").textContent = `${d.open_trades.length} OPEN`;
  document.getElementById("oKpiEquity").textContent = fmtINR(d.equity_inr);
  document.getElementById("oKpiReturn").innerHTML =
    `Net Return: <span class="${d.total_return_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(d.total_return_inr)} (${d.total_return_pct >= 0 ? "+" : ""}${d.total_return_pct}%)</span>`;

  const sc = d.scan || {};
  document.getElementById("oKpiSpot").innerHTML =
    `${sc.spot ? sc.spot.toLocaleString("en-IN") : "—"} <span class="${(sc.spot_day_chg_pct || 0) >= 0 ? "pos" : "neg"}" style="font-size:13px">${sc.spot_day_chg_pct >= 0 ? "+" : ""}${sc.spot_day_chg_pct || 0}%</span>`;
  document.getElementById("oKpiBias").textContent =
    `${sc.bias || "—"} • PCR ${sc.pcr || "—"} • Sup ${sc.oi_support || "—"} / Res ${sc.oi_resistance || "—"}`;
  document.getElementById("oKpiVix").textContent = sc.india_vix ? `VIX ${sc.india_vix}` : "—";
  document.getElementById("oKpiExpiry").textContent = `Expiry ${sc.expiry || "—"} • Lot ${sc.lot_size || 65} • Flat 15:15 IST`;
  document.getElementById("oKpiCharges").textContent = fmtINR(d.total_charges_inr);
  document.getElementById("oKpiStats").textContent =
    `${d.closed_count} closed (${d.wins}W/${d.losses}L, ${d.win_rate_pct}%) • Realized Net ${fmtSignedINR(d.realized_net_inr)}`;

  const oBody = document.getElementById("optOpenTbody");
  if (!d.open_trades.length) {
    oBody.innerHTML = `<tr><td colspan="9" class="empty-row">No open option trades right now.</td></tr>`;
  } else {
    oBody.innerHTML = d.open_trades.map((t) => `
      <tr>
        <td><strong>${t.contract}</strong><div class="sym-sub">${t.moneyness} • Bias ${t.bias_at_entry}</div></td>
        <td class="num"><strong>${t.quantity}</strong><div class="sym-sub">${fmtINR(t.lot_cost_inr)}</div></td>
        <td class="num">${fmtINR(t.entry_price)}<div class="sym-sub">${t.entry_hhmm} IST</div></td>
        <td class="num"><strong>${fmtINR(t.last_price)}</strong><div class="sym-sub">H:${t.highest_price} L:${t.lowest_price}</div></td>
        <td class="num"><span class="neg">SL ${fmtINR(t.stop_loss)}</span>${t.trailing_floor_roi_pct ? ` <span class="tag tag-green">+${t.trailing_floor_roi_pct}% FLOOR</span>` : (t.trailing_active ? ` <span class="tag tag-amber">BE TRAIL</span>` : "")}<div class="pos" style="font-size:11px">Trail @ +10% (Peak ${t.peak_roi_pct !== undefined ? (t.peak_roi_pct >= 0 ? "+" : "") + t.peak_roi_pct + "%" : "—"})</div>${t.predicted_win_prob ? `<div class="sym-sub">ML WinP: <strong>${t.predicted_win_prob}%</strong></div>` : ""}</td>
        <td class="num">${t.iv_at_entry}%<div class="sym-sub">PCR ${t.pcr_at_entry}</div></td>
        <td class="num neg">-${fmtINR(t.est_charges_inr)}</td>
        <td class="num"><strong class="${t.unrealized_net_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(t.unrealized_net_inr)} (${t.roi_pct >= 0 ? "+" : ""}${t.roi_pct}%)</strong><div class="sym-sub">Gross ${fmtSignedINR(t.unrealized_gross_inr)}</div></td>
        <td><button class="btn btn-ghost btn-xs btn-close-opt" data-tid="${t.id}">Exit Now</button></td>
      </tr>
    `).join("");

    oBody.querySelectorAll(".btn-close-opt").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "Closing…";
        const r = await fetch("/api/options/close", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ trade_id: btn.dataset.tid }),
        });
        const j = await r.json();
        if (j.state) renderOptions(j.state);
      });
    });
  }

  const pBody = document.getElementById("optPicksTbody");
  const picks = (sc.top_picks || []);
  if (!picks.length) {
    pBody.innerHTML = `<tr><td colspan="8" class="empty-row">No affordable option contracts found right now.</td></tr>`;
  } else {
    pBody.innerHTML = picks.map((p) => `
      <tr>
        <td><strong>${p.contract}</strong><div class="sym-sub">${p.moneyness} ${p.aligned_with_bias ? "• BIAS ALIGNED" : ""}</div></td>
        <td><span class="tag ${p.option_type === "CE" ? "tag-green" : "tag-amber"}">${p.option_type}</span></td>
        <td class="num"><strong>${fmtINR(p.ltp)}</strong></td>
        <td class="num">${fmtINR(p.lot_cost_inr)}</td>
        <td class="num neg">${fmtINR(p.stop_loss)}</td>
        <td class="num pos">${fmtINR(p.target_price)}</td>
        <td class="num pos">+${fmtINR(p.net_target_inr)}<div class="sym-sub">chg -₹${p.est_charges_inr}</div></td>
        <td class="num">${p.iv}%<div class="sym-sub">OI ${(p.oi / 1000).toFixed(1)}k</div></td>
      </tr>
    `).join("");
  }

  const cBody = document.getElementById("optClosedTbody");
  if (!d.closed_trades.length) {
    cBody.innerHTML = `<tr><td colspan="5" class="empty-row">No closed option trades yet.</td></tr>`;
  } else {
    cBody.innerHTML = d.closed_trades.map((t) => `
      <tr>
        <td style="white-space:nowrap;"><strong>${t.date || "—"}</strong><div class="sym-sub">${t.entry_hhmm || "—"} → ${t.exit_hhmm || "—"} IST</div></td>
        <td><strong>${t.contract}</strong><div class="sym-sub">₹${Number(t.entry_price || 0).toFixed(2)} → ₹${Number(t.exit_price || 0).toFixed(2)}</div></td>
        <td class="num">${t.hold_minutes}m</td>
        <td class="num"><strong class="${t.net_pnl_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(t.net_pnl_inr)}</strong><div class="sym-sub">${t.roi_pct >= 0 ? "+" : ""}${t.roi_pct}%</div></td>
        <td><span class="tag">${t.exit_reason}</span></td>
      </tr>
    `).join("");
  }

  document.getElementById("optLessons").innerHTML = (d.lessons || []).slice(0, 8).map((l) => `<li>${l}</li>`).join("");
}

async function triggerOptEnter(preferType = null) {
  const r = await fetch("/api/options/enter", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ prefer_type: preferType }),
  });
  const j = await r.json();
  if (j.state) renderOptions(j.state);
}

document.getElementById("btnOptEnterAuto").addEventListener("click", () => triggerOptEnter(null));
document.getElementById("btnOptEnterCE").addEventListener("click", () => triggerOptEnter("CE"));
document.getElementById("btnOptEnterPE").addEventListener("click", () => triggerOptEnter("PE"));
document.getElementById("btnOptRefresh").addEventListener("click", () => loadOptions(true));

async function loadNews(forceRefresh = false) {
  const btn = document.getElementById("btnRefreshNews");
  if (btn) btn.disabled = true;
  try {
    const r = await fetch(`/api/news?refresh=${forceRefresh ? "true" : "false"}&limit=40`);
    const d = await r.json();
    if (d.error) return;
    renderNews(d);
  } catch (e) {
    console.warn("News fetch error:", e);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderNews(d) {
  const items = d.items || [];
  const badge = document.getElementById("newsBadge");
  if (badge) badge.textContent = d.total_items || items.length;
  const macro = document.getElementById("newsMacroPill");
  if (macro) {
    const score = Number(d.macro_sentiment_score || 0);
    macro.textContent = `Macro: ${score >= 0 ? "+" : ""}${score.toFixed(2)} (${d.macro_sentiment || "NEUTRAL"})`;
    macro.className = "tag " + (score >= 0.2 ? "tag-green" : score <= -0.2 ? "tag-amber" : "");
  }
  const sumEl = document.getElementById("newsSummaryLine");
  if (sumEl && d.fetched_at_ist) {
    sumEl.textContent = `Last updated: ${d.fetched_at_ist} • ${d.total_items || items.length} headlines across Telegram (@${(d.telegram_channels || []).join(", @")}) & Indian RSS`;
  }
  const tbody = document.getElementById("newsTbody");
  if (!tbody) return;
  if (!items.length) {
    tbody.innerHTML = `<tr><td colspan="6" class="empty-row">No news headlines fetched yet. Click Refresh News.</td></tr>`;
    return;
  }
  tbody.innerHTML = items.map((it) => {
    const sent = Number(it.sentiment_score || 0);
    const sCls = sent >= 0.25 ? "tag-green" : sent <= -0.25 ? "tag-amber" : "";
    const syms = (it.symbols || []).slice(0, 4).join(", ") || ((it.macro_tags || []).length ? it.macro_tags.slice(0, 2).join(", ") : "—");
    const ts = (it.published_ist || "").slice(-8, -3) || "—";
    const titleHtml = it.url
      ? `<a href="${it.url}" target="_blank" rel="noopener noreferrer" style="color:inherit;text-decoration:none;">${it.title}</a>`
      : it.title;
    return `
      <tr>
        <td class="num">${ts}</td>
        <td><span class="tag">${it.source || ""}</span></td>
        <td><span class="tag ${sCls}">${it.sentiment || "NEUTRAL"} (${sent >= 0 ? "+" : ""}${sent.toFixed(2)})</span></td>
        <td>${it.severity || "LOW"}</td>
        <td><strong>${syms}</strong></td>
        <td>${titleHtml}</td>
      </tr>
    `;
  }).join("");
}

const btnNews = document.getElementById("btnRefreshNews");
if (btnNews) btnNews.addEventListener("click", () => loadNews(true));

async function loadPremarket(forceRefresh = false) {
  const btn = document.getElementById("btnRefreshPremarket");
  if (btn) btn.disabled = true;
  try {
    const r = await fetch(`/api/premarket?refresh=${forceRefresh ? "true" : "false"}`);
    const d = await r.json();
    if (d.error) return;
    renderPremarket(d);
  } catch (e) {
    console.warn("Premarket fetch error:", e);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderPremarket(d) {
  const pill = document.getElementById("pmRegimePill");
  if (pill) {
    const sc = Number(d.composite_score || 0);
    pill.textContent = `${d.regime || "NEUTRAL"} (${sc >= 0 ? "+" : ""}${sc.toFixed(2)}) • Lean: ${d.options_open_lean || "NEUTRAL"}`;
    pill.className = "tag " + (sc >= 0.12 ? "tag-green" : sc <= -0.12 ? "tag-amber" : "");
  }
  const sum = document.getElementById("pmSummaryLine");
  if (sum && d.updated_at_ist) {
    const gn = d.gift_nifty || {};
    sum.textContent = `Updated ${d.updated_at_ist} • GIFT NIFTY: ${gn.direction || "—"} • ${d.total_overnight_headlines || 0} overnight headlines`;
  }
  const grid = document.getElementById("pmQuotesGrid");
  if (grid) {
    const q = d.quotes || {};
    const keys = ["sp500", "nasdaq", "nikkei", "hangseng", "brent", "usdinr", "us10y", "india_vix"];
    grid.innerHTML = keys.filter((k) => q[k]).map((k) => {
      const v = q[k];
      const cls = v.change_pct >= 0 ? "pos" : "neg";
      const s = v.change_pct >= 0 ? "+" : "";
      return `
        <div class="mini-stat">
          <span>${v.label}</span>
          <strong>${Number(v.price).toLocaleString("en-IN", { maximumFractionDigits: 2 })} <span class="${cls}">(${s}${v.change_pct}%)</span></strong>
        </div>
      `;
    }).join("");
  }
  const notes = document.getElementById("pmNotesLine");
  if (notes) {
    const parts = [];
    if ((d.sector_notes || []).length) parts.push("Sector Cues: " + d.sector_notes.join(" • "));
    if ((d.bullish_watchlist || []).length) parts.push("🟢 Overnight Bullish: " + d.bullish_watchlist.join(", "));
    if ((d.bearish_watchlist || []).length) parts.push("🔴 Caution: " + d.bearish_watchlist.join(", "));
    notes.textContent = parts.join("   |   ");
  }
}

const btnPm = document.getElementById("btnRefreshPremarket");
if (btnPm) btnPm.addEventListener("click", () => loadPremarket(true));

// ---------- Theme Toggle (Apple Light / Dark) ----------
function applyTheme(theme) {
  document.documentElement.setAttribute("data-theme", theme);
  localStorage.setItem("theme", theme);
  const bL = document.getElementById("btnThemeLight");
  const bD = document.getElementById("btnThemeDark");
  if (bL) bL.classList.toggle("active", theme === "light");
  if (bD) bD.classList.toggle("active", theme === "dark");
}
(function initThemeToggle() {
  const cur = document.documentElement.getAttribute("data-theme") || "dark";
  applyTheme(cur);
  document.querySelectorAll("[data-theme-set]").forEach((btn) => {
    btn.addEventListener("click", () => applyTheme(btn.getAttribute("data-theme-set")));
  });
})();

// ---------- Master Privacy Toggle (Hide Real Groww Portfolio Value) ----------
function applyPrivacy(hidden) {
  if (hidden) {
    document.documentElement.setAttribute("data-privacy", "true");
    localStorage.setItem("privacyMode", "true");
  } else {
    document.documentElement.removeAttribute("data-privacy");
    localStorage.setItem("privacyMode", "false");
  }
  const btn = document.getElementById("btnPrivacyToggle");
  if (btn) {
    btn.classList.toggle("active", hidden);
    btn.textContent = hidden ? "🙈 Hidden" : "👁️ Hide ₹";
  }
}
(function initPrivacyToggle() {
  const isHidden = localStorage.getItem("privacyMode") === "true";
  applyPrivacy(isHidden);
  const btn = document.getElementById("btnPrivacyToggle");
  if (btn) {
    btn.addEventListener("click", () => {
      applyPrivacy(document.documentElement.getAttribute("data-privacy") !== "true");
    });
  }
})();

// ---------- Learnings & Progression Tab ----------
async function loadLearnings() {
  const btn = document.getElementById("btnRefreshLearnings");
  if (btn) btn.disabled = true;
  try {
    const r = await fetch("/api/learnings");
    const d = await r.json();
    if (d.error) return;
    renderLearnings(d);
  } catch (e) {
    console.warn("Learnings fetch error:", e);
  } finally {
    if (btn) btn.disabled = false;
  }
}

function renderLearnings(d) {
  const sc = Number(d.sessions_completed || 0);
  const tgt = Number(d.target_sessions || 30);
  const badge = document.getElementById("learnBadge");
  if (badge) badge.textContent = (d.lessons || []).length;

  const sEl = document.getElementById("lrnSessions");
  if (sEl) sEl.textContent = `${sc} / ${tgt}`;
  const bar = document.getElementById("lrnProgressBar");
  if (bar) bar.style.width = `${Math.min(100, Math.round((sc / tgt) * 100))}%`;

  const cumEl = document.getElementById("lrnCumPnl");
  if (cumEl) {
    const net = Number(d.combined_net_inr || 0);
    cumEl.textContent = fmtSignedINR(net);
    cumEl.className = "kpi-value " + (net >= 0 ? "pos" : "neg");
  }
  const tcEl = document.getElementById("lrnTradesCount");
  if (tcEl) tcEl.textContent = `${d.total_trades || 0} completed trades`;

  const ml = d.ml_model || {};
  const mlEl = document.getElementById("lrnMlSamples");
  if (mlEl) mlEl.textContent = `${ml.live_samples || 0} live`;
  const brEl = document.getElementById("lrnMlBrier");
  if (brEl) {
    const calTxt = (ml.avg_pred_prob != null && ml.actual_win_rate != null)
      ? `Pred ${ml.avg_pred_prob}% vs Actual ${ml.actual_win_rate}% • Brier ${ml.avg_brier ?? "—"}`
      : `Bootstrap: ${ml.bootstrap_samples || 0} • Brier: ${ml.avg_brier ?? "—"}`;
    brEl.textContent = calTxt;
  }

  const ea = d.exit_audit || {};
  const eqA = ea.equity || {};
  const optA = ea.options || {};
  const totAud = ea.total_audited ?? ((eqA.audited || 0) + (optA.audited || 0));
  const totSaved = ea.total_saved ?? ((eqA.saved_downside || 0) + (optA.saved_downside || 0));
  const totMissed = ea.total_missed ?? ((eqA.missed_upside || 0) + (optA.missed_upside || 0));
  const aEl = document.getElementById("lrnAuditSummary");
  if (aEl) aEl.textContent = `${totAud} audited`;
  const arEl = document.getElementById("lrnAuditRatio");
  if (arEl) arEl.textContent = `Saved ${totSaved} • Premature ${totMissed}`;

  const tbody = document.getElementById("lrnSessionsTbody");
  const sessions = d.sessions || [];
  if (tbody) {
    if (!sessions.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-row">No completed sessions yet.</td></tr>`;
    } else {
      tbody.innerHTML = sessions.map((s) => `
        <tr>
          <td><strong>#${s.session_num}</strong> <span class="muted">${s.date}</span></td>
          <td class="num ${s.eq_net >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.eq_net)}</td>
          <td class="num ${s.opt_net >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.opt_net)}</td>
          <td class="num"><strong class="${s.combined_net_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.combined_net_inr)}</strong></td>
          <td class="num">${s.win_rate_pct}%</td>
          <td class="num ${s.cumulative_net_inr >= 0 ? "pos" : "neg"}">${fmtSignedINR(s.cumulative_net_inr)}</td>
        </tr>
      `).join("");
    }
  }

  const ac = document.getElementById("lrnAuditCards");
  if (ac) {
    ac.innerHTML = `
      <div class="mini-stat"><span>Equity Exit Policy</span><strong>Trail -${eqA.trail_drop_pct}% • BE +${eqA.breakeven_roi_pct ?? 5}%</strong></div>
      <div class="mini-stat"><span>Options Exit Policy</span><strong>Trail -${optA.trail_drop_pct}% • BE +${optA.breakeven_roi_pct ?? 7}%</strong></div>
    `;
  }

  const mf = document.getElementById("lrnMlFeatures");
  if (mf) {
    const feats = ml.top_features || [];
    mf.innerHTML = feats.length
      ? feats.map((f) => `<div class="weight-chip"><span>${f.name}</span><strong class="${f.weight >= 0 ? "pos" : "neg"}">${f.weight >= 0 ? "+" : ""}${f.weight}</strong></div>`).join("")
      : `<div class="muted">Training features will appear after live trades.</div>`;
  }

  const ll = document.getElementById("lrnLessonsList");
  if (ll) {
    const lessons = d.lessons || [];
    ll.innerHTML = lessons.length
      ? lessons.map((l) => {
          const cls = l.category.includes("Audit") ? "tag-amber" : (l.category === "Options" ? "tag-blue" : "tag-green");
          return `<li><div><span class="tag ${cls}">${l.category}</span></div><div>${l.text}</div></li>`;
        }).join("")
      : `<li>No lessons recorded yet.</li>`;
  }
}

const btnLrn = document.getElementById("btnRefreshLearnings");
if (btnLrn) btnLrn.addEventListener("click", () => loadLearnings());

// Boot & Real-Time Auto-Refresh Loops
updateISTClock();
setInterval(updateISTClock, 1000);
// Live Paper Trades (Equity + Options), MTM & Learner: every 15 seconds
setInterval(() => { loadPaper(true); loadOptions(false); }, 15000);
// Live Groww Cash & Open Positions: every 60 seconds
setInterval(() => loadAccount(), 60000);
// Live News, Pre-Market Cues & Learnings: every 3 minutes
setInterval(() => { loadNews(false); loadPremarket(false); loadLearnings(); }, 180000);
// Fresh NIFTY 500 MIS Picks + Option Chain scan: every 3 minutes while market is open
setInterval(() => {
  if (state.account?.market_status?.is_open) {
    loadPicks(true);
    loadOptions(true);
  }
}, 180000);
(async () => {
  await loadAccount();
  await Promise.all([loadPicks(false), loadPaper(true), loadOptions(false), loadNews(false), loadPremarket(false), loadLearnings()]);
})();
