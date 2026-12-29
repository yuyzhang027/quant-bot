(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);

  function fmtPct(v) {
    const n = Number(v || 0);
    const sign = n > 0 ? "+" : "";
    return `${sign}${n.toFixed(2)}%`;
  }

  function renderLineChart(containerId, series, lines, opts) {
    const el = $(containerId);
    if (!el) return;
    if (!series || series.length < 2) {
      el.innerHTML = `<div class="muted" style="padding:36px 0;text-align:center;">Awaiting at least 2 hourly snapshots...</div>`;
      return;
    }

    const W = opts.width || 720;
    const H = opts.height || 240;
    const pad = { top: 18, right: 16, bottom: 28, left: 48 };
    const innerW = W - pad.left - pad.right;
    const innerH = H - pad.top - pad.bottom;

    let minY = opts.minY !== undefined ? opts.minY : Infinity;
    let maxY = opts.maxY !== undefined ? opts.maxY : -Infinity;
    for (const pt of series) {
      for (const ln of lines) {
        const val = Number(pt[ln.key] || 0);
        if (val < minY) minY = val;
        if (val > maxY) maxY = val;
      }
    }
    if (minY === maxY) {
      minY -= 1;
      maxY += 1;
    }
    const yPad = (maxY - minY) * 0.1;
    minY -= yPad;
    maxY += yPad;

    const xAt = (i) => pad.left + (i / (series.length - 1)) * innerW;
    const yAt = (v) => pad.top + ((maxY - v) / (maxY - minY)) * innerH;

    const gridLines = [];
    for (let g = 0; g <= 4; g++) {
      const yVal = minY + ((maxY - minY) * g) / 4;
      const yPos = yAt(yVal);
      gridLines.push(
        `<line x1="${pad.left}" y1="${yPos.toFixed(1)}" x2="${W - pad.right}" y2="${yPos.toFixed(1)}" stroke="#1e293b" stroke-dasharray="3,3" />` +
          `<text x="${pad.left - 8}" y="${(yPos + 4).toFixed(1)}" fill="#94a3b8" font-size="11" text-anchor="end">${yVal.toFixed(1)}%</text>`
      );
    }

    const zeroLine =
      minY < 0 && maxY > 0
        ? `<line x1="${pad.left}" y1="${yAt(0).toFixed(1)}" x2="${W - pad.right}" y2="${yAt(0).toFixed(1)}" stroke="#475569" stroke-width="1" />`
        : "";

    const paths = lines.map((ln) => {
      const coords = series
        .map((pt, i) => `${xAt(i).toFixed(1)},${yAt(Number(pt[ln.key] || 0)).toFixed(1)}`)
        .join(" ");
      let fillSvg = "";
      if (ln.fill) {
        const baseY = yAt(0).toFixed(1);
        const area = `${pad.left},${baseY} ${coords} ${xAt(series.length - 1).toFixed(1)},${baseY}`;
        fillSvg = `<polygon points="${area}" fill="${ln.fill}" />`;
      }
      return (
        fillSvg +
        `<polyline fill="none" stroke="${ln.color}" stroke-width="${ln.width || 2.2}" stroke-linejoin="round" points="${coords}" />`
      );
    });

    const firstLbl = (series[0].iso || "").slice(0, 10);
    const midLbl = (series[Math.floor(series.length / 2)].iso || "").slice(0, 10);
    const lastLbl = (series[series.length - 1].iso || "").slice(0, 10);

    el.innerHTML = `
      <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
        ${gridLines.join("")}
        ${zeroLine}
        ${paths.join("")}
        <text x="${pad.left}" y="${H - 6}" fill="#94a3b8" font-size="11">${firstLbl}</text>
        <text x="${(pad.left + innerW / 2).toFixed(1)}" y="${H - 6}" fill="#94a3b8" font-size="11" text-anchor="middle">${midLbl}</text>
        <text x="${W - pad.right}" y="${H - 6}" fill="#94a3b8" font-size="11" text-anchor="end">${lastLbl}</text>
      </svg>`;
  }

  function renderDashboard(data, isSample) {
    const meta = data.meta || {};
    const s = data.summary || {};
    const ex = data.execution_quality || {};
    const alloc = data.allocation || {};
    const series = data.series || [];
    const changelog = data.changelog || [];

    $("project-name").textContent = meta.project_name || "Quant Bot 100U Live";
    $("version-badge").textContent = `v${meta.version || "0.1.0"}`;
    $("mode-badge").textContent = String(meta.mode || "paper").toUpperCase();
    if (isSample) {
      $("sample-badge").classList.remove("hidden");
    }
    $("updated-at").textContent = meta.updated_at_utc || "--";

    $("stop-coverage-pill").textContent = `Stop Coverage: ${Number(s.stop_loss_coverage_pct ?? 100).toFixed(0)}%`;
    $("run-state-pill").textContent = s.trading_paused
      ? "Engine: PAUSED"
      : s.drawdown_throttle_active
        ? "Engine: THROTTLED"
        : "Engine: ACTIVE";

    $("kpi-equity").textContent = `$${Number(s.equity_usd || 0).toFixed(2)}`;
    $("kpi-initial").textContent = `Initial: $${Number(meta.initial_capital_usd || 100).toFixed(2)}`;

    const retEl = $("kpi-return");
    retEl.textContent = fmtPct(s.total_return_pct);
    retEl.className = `kpi-value ${Number(s.total_return_pct || 0) >= 0 ? "pos" : "neg"}`;
    $("kpi-btc-alpha").textContent = `BTC: ${fmtPct(s.btc_benchmark_return_pct)} | Alpha: ${fmtPct(s.alpha_vs_btc_pct)}`;

    $("kpi-dd").textContent = `${Number(s.current_drawdown_pct || 0).toFixed(2)}% / ${Number(s.max_drawdown_pct || 0).toFixed(2)}%`;
    $("kpi-sharpe").textContent = `Annualized Sharpe: ${Number(s.sharpe_annualized || 0).toFixed(2)}`;

    $("kpi-tier").textContent = s.tier || "SMALL";
    const prog = Math.max(0, Math.min(100, Number(s.tier_progress_pct || 0)));
    $("tier-progress-fill").style.width = `${prog}%`;
    const th = meta.tier_thresholds_usd || { small_upper: 500, large_lower: 3000 };
    const nextTarget = s.tier === "SMALL" ? `$${th.small_upper}` : s.tier === "MEDIUM" ? `$${th.large_lower}` : "Max Tier";
    $("kpi-tier-sub").textContent = `Next tier (${nextTarget}): ${prog.toFixed(1)}%`;

    $("kpi-maker").textContent = `${Number(ex.maker_fill_ratio_pct || 0).toFixed(1)}%`;
    $("kpi-netting").textContent = `Maker Ratio | Netting Saved: $${Number(ex.saved_crossed_notional_usd || 0).toFixed(0)}`;

    $("kpi-exposure").textContent = `${Number(alloc.gross_exposure_pct || 0).toFixed(1)}%`;
    $("kpi-free-margin").textContent = `Net: ${fmtPct(alloc.net_exposure_pct)} | Free Margin: ${Number(alloc.free_margin_pct || 0).toFixed(1)}%`;

    renderLineChart(
      "return-chart",
      series,
      [
        { key: "return_pct", color: "#10b981", width: 2.4 },
        { key: "btc_return_pct", color: "#f59e0b", width: 1.8 },
      ],
      { width: 720, height: 240 }
    );

    const ddSeries = series.map((pt) => ({
      iso: pt.iso,
      neg_dd: -Math.abs(Number(pt.drawdown_pct || 0)),
    }));
    renderLineChart(
      "drawdown-chart",
      ddSeries,
      [{ key: "neg_dd", color: "#ef4444", width: 2.0, fill: "rgba(239, 68, 68, 0.18)" }],
      { width: 380, height: 240, maxY: 0 }
    );

    const engines = [
      { key: "tsmom", label: "Engine 1: CTA TSMOM (Trend)", color: "#38bdf8" },
      { key: "xsmom", label: "Engine 2: XSMOM (Dollar-Neutral)", color: "#a78bfa" },
      { key: "carry", label: "Engine 3: Funding Carry / Reserve", color: "#10b981" },
    ];
    const wts = alloc.engine_weights || {};
    $("engine-bars").innerHTML = engines
      .map((eng) => {
        const pct = Math.max(0, Math.min(100, Number(wts[eng.key] || 0) * 100));
        return `
          <div class="engine-row">
            <div class="engine-row-head">
              <span>${eng.label}</span>
              <strong>${pct.toFixed(1)}%</strong>
            </div>
            <div class="engine-track">
              <div class="engine-fill" style="width:${pct}%;background:${eng.color};"></div>
            </div>
          </div>`;
      })
      .join("");

    const positions = alloc.positions_summary || [];
    const tbody = $("positions-body");
    if (!positions.length) {
      tbody.innerHTML = `<tr><td colspan="5" class="muted">Flat / No open directional positions.</td></tr>`;
    } else {
      tbody.innerHTML = positions
        .map((p) => {
          const sideCls = p.side === "LONG" ? "side-long" : "side-short";
          const pnlCls = Number(p.unrealized_pnl_pct || 0) >= 0 ? "pos" : "neg";
          const stopTxt = p.stop_protected ? `<span class="pos">ACTIVE</span>` : `<span class="neg">MISSING</span>`;
          return `
            <tr>
              <td><strong>${p.symbol}</strong></td>
              <td><span class="side-tag ${sideCls}">${p.side}</span></td>
              <td>${Number(p.weight_pct || 0).toFixed(1)}%</td>
              <td class="${pnlCls}">${fmtPct(p.unrealized_pnl_pct)}</td>
              <td>${stopTxt}</td>
            </tr>`;
        })
        .join("");
    }

    const clEl = $("changelog-list");
    if (!changelog.length) {
      clEl.innerHTML = `<div class="muted">No iteration entries recorded yet.</div>`;
    } else {
      clEl.innerHTML = changelog
        .map(
          (item) => `
          <div class="changelog-item">
            <span class="cl-ver">v${item.version}</span>
            <span class="cl-date">${item.date}</span>
            <div class="cl-body"><strong>${item.title}</strong> — <span class="muted">${item.summary}</span></div>
          </div>`
        )
        .join("");
    }
  }

  async function boot() {
    const candidates = [
      { url: "./data/live_metrics.json", isSample: false },
      { url: "./data/metrics.sample.json", isSample: true },
    ];
    for (const c of candidates) {
      try {
        const res = await fetch(`${c.url}?t=${Date.now()}`, { cache: "no-store" });
        if (res.ok) {
          const data = await res.json();
          renderDashboard(data, c.isSample);
          return;
        }
      } catch (_err) {
        // try next fallback
      }
    }
  }

  boot();
})();
