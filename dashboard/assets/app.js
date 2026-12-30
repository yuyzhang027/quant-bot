"use strict";
const $ = (id) => document.getElementById(id);
const demo = new URLSearchParams(location.search).get("demo") === "1";
const hour = 3600000;
const stamp = (ts) => new Date(ts).toISOString().slice(5, 16).replace("T", " ");
const signed = (n) => (n > 0 ? "+" : "") + n.toFixed(2);
const pct = (n) => (n == null ? "—" : n.toFixed(1) + "%");
const tone = (n) => (n == null || n === 0 ? "" : n > 0 ? "up" : "down");
const coin = (symbol) => symbol.replace(/USDT$/, "");
let showBTC = true;
let feed,
  changes,
  range = 0,
  metric = "ret",
  limit = 6,
  busy = false;
function node(tag, value, cls = "") {
  const el = document.createElement(tag);
  el.className = cls;
  el.textContent = value;
  return el;
}

function graph() {
  if (!feed) return;
  const chart = $("chart"),
    end = feed.series.at(-1);
  const points = range ? feed.series.filter((p) => end.ts - p.ts <= range * 24 * hour) : feed.series;
  const dd = metric === "dd";
  const keys = dd ? ["dd"] : showBTC ? ["ret", "btc"] : ["ret"];
  const val = (p, k) => (k === "dd" ? -p.dd : p[k]);
  const values = points.flatMap((p) => keys.map((k) => val(p, k))).filter(Number.isFinite);
  const lo = Math.min(0, ...values),
    hi = Math.max(0, ...values);
  const tick = Math.max(0.01, (hi - lo) / 4);
  const scale = 10 ** Math.floor(Math.log10(tick));
  const step = ([1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((n) => n * scale >= tick) ?? 10) * scale;
  const ymin = Math.floor(lo / step) * step,
    ymax = hi === lo ? step : Math.ceil(hi / step) * step;
  const w = chart.clientWidth,
    h = chart.clientHeight;
  if (!w) return;
  const left = 2,
    right = w - 47,
    bottom = h - 30;
  const duration = end.ts - points[0].ts;
  const x = (p) =>
    duration ? left + ((right - left) * (p.ts - points[0].ts)) / duration : (left + right) / 2;
  const y = (n) => bottom - ((n - ymin) / (ymax - ymin)) * (bottom - 12);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  function add(tag, attrs, parent = svg) {
    const item = document.createElementNS(svg.namespaceURI, tag);
    for (const [k, v] of Object.entries(attrs)) item.setAttribute(k, v);
    parent.append(item);
    return item;
  }
  svg.setAttribute("width", w);
  svg.setAttribute("height", h);
  for (let i = 0; i <= Math.round((ymax - ymin) / step); i++) {
    const n = ymin + i * step;
    add("line", {
      x1: left,
      x2: right,
      y1: y(n),
      y2: y(n),
      stroke: Math.abs(n) < 1e-9 ? "#c1c6cf" : "#e4e6ea",
      "stroke-dasharray": Math.abs(n) < 1e-9 ? "4 4" : "2 4",
    });
    add("text", { x: right + 12, y: y(n) + 4, "text-anchor": "start" }).textContent = +n.toFixed(3) + "%";
  }
  const labels = Math.min(
    points.length,
    w < 500 ? 3 : 6,
    duration > 24 * hour ? 1 + Math.floor(duration / (24 * hour)) : Infinity,
  );
  for (let i = 0; i < labels; i++) {
    const f = labels === 1 ? 0.5 : i / (labels - 1);
    const ts = points[0].ts + duration * f;
    add("text", {
      x: left + f * (right - left),
      y: h - 6,
      "text-anchor": f === 0 ? "start" : f === 1 ? "end" : "middle",
    }).textContent =
      duration <= 24 * hour
        ? stamp(ts).slice(6)
        : duration > 300 * 24 * hour
          ? new Date(ts).toISOString().slice(0, 7)
          : stamp(ts).slice(0, 5);
  }
  const accent = dd ? "#ec5261" : "#0878ef";
  chart.parentNode.style.setProperty("--accent", accent);
  const gradient = add("linearGradient", { id: "wash", x1: 0, x2: 0, y1: 0, y2: 1 });
  add("stop", { offset: 0, "stop-color": accent, "stop-opacity": 0.17 }, gradient);
  add("stop", { offset: 1, "stop-color": accent, "stop-opacity": 0 }, gradient);
  for (const k of keys) {
    const btc = k === "btc",
      color = btc ? "#9ea6b2" : accent;
    let path = "",
      continuous = false;
    for (const p of points) {
      const n = val(p, k);
      if (!Number.isFinite(n)) {
        continuous = false;
        continue;
      }
      path += (continuous ? "L" : "M") + x(p) + " " + y(n);
      continuous = true;
    }
    if (!btc)
      add("path", {
        d:
          path +
          "L" +
          x(end) +
          " " +
          (dd ? y(0) : bottom) +
          "L" +
          x(points[0]) +
          " " +
          (dd ? y(0) : bottom) +
          "Z",
        fill: "url(#wash)",
      });
    add("path", {
      d: path,
      fill: "none",
      stroke: color,
      "stroke-width": btc ? 1.6 : 2.5,
      "stroke-dasharray": btc ? "4 4" : "none",
      "stroke-linejoin": "round",
    });
    if (continuous && !btc)
      add("circle", { cx: x(end), cy: y(val(end, k)), r: 9, fill: color, opacity: 0.13 });
    if (continuous)
      add("circle", {
        cx: x(end),
        cy: y(val(end, k)),
        r: 4.5,
        fill: color,
        stroke: "#fff",
        "stroke-width": 1.5,
      });
  }
  const cursor = add("line", {
    y1: 10,
    y2: bottom,
    stroke: "#748d84",
    "stroke-dasharray": "4 3",
    visibility: "hidden",
  });
  const focus = add("circle", {
    r: 5,
    fill: accent,
    stroke: "#fff",
    "stroke-width": 2,
    visibility: "hidden",
  });
  const tip = node("div", "", "tip");
  tip.hidden = true;
  tip.setAttribute("aria-live", "polite");
  chart.replaceChildren(svg, tip);
  let idx = points.length - 1;
  function show(i) {
    idx = Math.max(0, Math.min(i, points.length - 1));
    const p = points[idx],
      px = x(p);
    cursor.setAttribute("x1", px);
    cursor.setAttribute("x2", px);
    cursor.setAttribute("visibility", "visible");
    focus.setAttribute("cx", px);
    focus.setAttribute("cy", y(val(p, keys[0])));
    focus.setAttribute("visibility", "visible");
    tip.hidden = false;
    tip.textContent = [
      stamp(p.ts) + " UTC",
      "权益  " + p.equity.toFixed(2) + " U",
      "累计收益  " + signed(p.ret) + "%",
      "BTC  " + (p.btc == null ? "—" : signed(p.btc) + "%"),
      "回撤  " + p.dd.toFixed(2) + "%",
    ].join("\n");
    tip.style.left = Math.max(0, px + tip.offsetWidth + 15 > w ? px - tip.offsetWidth - 10 : px + 10) + "px";
  }
  chart.onpointermove = chart.onpointerdown = (e) => {
    const px = e.clientX - chart.getBoundingClientRect().left;
    show(points.reduce((best, p, i) => (Math.abs(x(p) - px) < Math.abs(x(points[best]) - px) ? i : best), 0));
  };
  chart.onpointerleave = chart.onblur = () => {
    tip.hidden = true;
    cursor.setAttribute("visibility", "hidden");
    focus.setAttribute("visibility", "hidden");
  };
  chart.onkeydown = (e) => {
    if (["ArrowLeft", "ArrowRight"].includes(e.key)) {
      e.preventDefault();
      show(idx + (e.key === "ArrowLeft" ? -1 : 1));
    }
  };
  $("primary").textContent = dd ? "回撤 " + end.dd.toFixed(2) + "%" : "账户 " + signed(end.ret) + "%";
  $("benchmark").hidden = dd;
  $("benchmark").textContent = "BTC " + (end.btc == null ? "暂无基准" : signed(end.btc) + "%");
  $("asof").textContent = (points.length === 1 ? "仅 1 个样本 · " : "") + "截至 " + stamp(end.ts) + " UTC";
  chart.setAttribute("aria-label", (dd ? "回撤" : "收益") + "曲线，可用左右方向键逐点查看");
}

function compare(a, b) {
  if (!a?.positions || !b.positions) return [];
  const map = (list) => new Map(list.map((p) => [p.symbol, p]));
  const before = map(a.positions),
    after = map(b.positions);
  return [...new Set([...before.keys(), ...after.keys()])].map((symbol) => {
    const prev = before.get(symbol),
      next = after.get(symbol);
    const delta = (next?.weight ?? 0) - (prev?.weight ?? 0);
    const dir = (p) => (p.side === "LONG" ? "多" : "空");
    const label = !prev
      ? "新增" + dir(next) + "仓"
      : !next
        ? dir(prev) + "仓归零"
        : prev.side !== next.side
          ? dir(prev) + "转" + dir(next)
          : dir(next) + "仓" + (delta > 0 ? "占比升" : "占比降");
    return {
      symbol,
      label,
      prev,
      next,
      delta,
      ts: b.ts,
      significant: !prev || !next || prev.side !== next.side || Math.abs(delta) >= 0.5 - 1e-9,
    };
  });
}

function timeline() {
  const rows = changes.filter((c) => !$("filter").value || c.symbol === $("filter").value);
  $("events").replaceChildren();
  for (const c of rows.slice(0, limit)) {
    const row = node("div", "", "event");
    row.append(
      node("time", stamp(c.ts)),
      node("b", coin(c.symbol) + "USDT"),
      node("span", c.label, c.next?.side === "LONG" ? "bull" : c.next ? "bear" : ""),
      node("span", pct(c.prev?.weight) + " → " + pct(c.next?.weight)),
    );
    $("events").append(row);
  }
  if (!rows.length) $("events").append(node("p", "暂无可比较的仓位变化。", "note"));
  $("more").hidden = rows.length <= limit;
}

function assetIcon(name) {
  const art = {
    ETH: ["#627eea", "M16 4 9 16 16 20 23 16ZM9 18 16 28 23 18 16 22Z"],
    SOL: ["#20212a", "M10 8H25L22 12H7ZM7 14H22L25 18H10ZM10 20H25L22 24H7Z"],
    XRP: [
      "#22252b",
      "M5 9H9L14 14Q16 16 18 14L23 9H27L20 16Q16 19 12 16ZM5 24H9L14 19Q16 17 18 19L23 24H27L20 17Q16 14 12 17Z",
    ],
    DOGE: ["#c5a34c", "M10 6H16C29 6 29 26 16 26H10V17H7V15H10ZM14 9V15H19V17H14V23H16C24 23 24 9 16 9Z"],
  };
  const icon = node("i", "", "asset-icon");
  icon.setAttribute("aria-hidden", "true");
  if (!art[name]) {
    icon.textContent = name[0];
    return icon;
  }
  const [color, path] = art[name];
  icon.style.background = color;
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 32 32");
  const mark = document.createElementNS(svg.namespaceURI, "path");
  mark.setAttribute("fill", name === "SOL" ? "#65edd1" : "white");
  mark.setAttribute("fill-rule", "evenodd");
  mark.setAttribute("d", path);
  svg.append(mark);
  icon.append(svg);
  return icon;
}

function sparkline(symbol) {
  const rows = feed.history.filter((r) => r.ts >= feed.snapshot.ts - 24 * hour);
  const samples = rows.map((r) =>
    r.positions ? (r.positions.find((p) => p.symbol === symbol)?.weight ?? 0) : null,
  );
  const values = samples.filter(Number.isFinite);
  const el = node("div", "", "spark");
  if (values.length < 2) return el;
  const min = Math.min(...values),
    max = Math.max(...values);
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  svg.setAttribute("viewBox", "0 0 104 36");
  svg.setAttribute("aria-label", "仓位权重从 " + pct(values[0]) + " 到 " + pct(values.at(-1)));
  const path = document.createElementNS(svg.namespaceURI, "path");
  let d = "";
  for (const [i, value] of samples.entries()) {
    if (value == null) continue;
    const x = 2 + (100 * (rows[i].ts - rows[0].ts)) / (rows.at(-1).ts - rows[0].ts);
    const y = max === min ? 18 : 30 - (24 * (value - min)) / (max - min);
    d += (samples[i - 1] == null ? "M" : "L") + x + " " + y;
  }
  path.setAttribute("d", d);
  path.setAttribute("stroke-linejoin", "round");
  path.setAttribute("stroke-linecap", "round");
  path.setAttribute("stroke-width", "2");
  path.setAttribute("fill", "none");
  path.setAttribute("stroke", "currentColor");
  svg.append(path);
  el.append(svg);
  return el;
}

function portfolio(s) {
  $("count").textContent = s.count == null ? "待核实" : s.count + " 个仓位";
  $("gross").textContent = pct(s.gross);
  $("net").textContent = s.net == null ? "—" : signed(s.net) + "%";
  const long = s.gross == null ? null : (s.gross + s.net) / 2;
  $("long").textContent = pct(long);
  $("short").textContent = pct(long == null ? null : s.gross - long);
  $("split").className = s.gross ? "" : "empty";
  $("split").style.setProperty("--ratio", (s.gross ? long / s.gross : 0) * 100 + "%");
  const prior = compare(feed.history.at(-2), s);
  $("positions").replaceChildren();
  for (const p of s.positions || []) {
    const c = prior.find((item) => item.symbol === p.symbol);
    const same = c?.prev?.side === p.side;
    const row = node("div", "", "position");
    const name = node("div", "", "asset");
    name.append(node("b", coin(p.symbol)), node("span", p.side === "LONG" ? "多仓" : "空仓"));
    const value = node("div", "", "quote");
    value.append(
      node("b", pct(p.weight)),
      node("span", same ? signed(c.delta) : (c?.label ?? "—"), same ? tone(c.delta) : ""),
    );
    row.append(assetIcon(coin(p.symbol)), name, sparkline(p.symbol), value);
    $("positions").append(row);
  }
  if (!s.positions?.length)
    $("positions").append(
      node("p", s.count == null ? "熔断后仓位待核实" : s.count ? "币种明细未公开" : "本期无持仓", "note"),
    );
  changes = feed.history
    .flatMap((r, i) => compare(feed.history[i - 1], r))
    .filter((c) => c.significant)
    .reverse();
  const filter = $("filter"),
    current = filter.value;
  filter.replaceChildren(new Option("全部币种", ""));
  for (const sym of new Set(changes.map((c) => c.symbol))) filter.add(new Option(coin(sym), sym));
  filter.value = changes.some((c) => c.symbol === current) ? current : "";
  timeline();
}

function render() {
  $("journal").hidden = false;
  const s = feed.snapshot,
    end = feed.series.at(-1);
  $("mode").textContent = {
    live: "实盘 · 延迟 ≥ 1h",
    testnet: "测试网 · 延迟 ≥ 1h",
    paper: "模拟盘 · 延迟 ≥ 1h",
    sample: "示例数据 · 非实盘",
  }[feed.mode];
  $("mode").className = demo ? "demo" : "";
  $("days").textContent = "运行第 " + (1 + Math.floor((s.ts - feed.start) / (24 * hour))) + " 天";
  $("state").textContent = { halted: "已熔断", paused: "手动暂停", throttled: "回撤降档", observed: "" }[
    s.status
  ];
  $("stamp").textContent = "更新于 " + new Date(s.ts).toISOString().slice(0, 16).replace("T", " ") + " UTC";
  $("equity").textContent = end.equity.toFixed(2);
  $("ret").textContent = (end.ret > 0 ? "↑ " : end.ret < 0 ? "↓ " : "") + signed(end.ret) + "%";
  const pnl = end.equity - s.initial;
  $("pnl").textContent = signed(pnl) + " USDT";
  $("pnl").className = tone(pnl);
  $("ret").className = tone(end.ret);
  const alpha = end.btc == null ? null : end.ret - end.btc;
  $("alpha").textContent = alpha == null ? "—" : signed(alpha) + " pp";
  $("alpha").className = tone(alpha);
  $("maxdd").textContent = feed.max_dd.toFixed(2) + "%";
  $("tier").textContent = s.tier;
  $("weights").replaceChildren();
  s.weights.forEach((value, i) => {
    const row = node("div", "", "weight"),
      track = node("div", ""),
      bar = node("i", "");
    bar.style.width = value * 100 + "%";
    track.append(bar);
    row.append(node("span", ["趋势跟踪", "动量轮动", "资金费率"][i]), track, node("b", pct(value * 100)));
    $("weights").append(row);
  });
  $("maker").textContent = pct(s.maker);
  $("free").textContent = pct(s.free);
  $("initial").textContent = s.initial.toFixed(2) + " U";
  $("version").textContent = "v" + s.version;
  portfolio(s);
  graph();
}

async function update() {
  if (busy) return;
  busy = true;
  const msg = $("message");
  $("refresh").disabled = true;
  try {
    const res = await fetch(demo ? "./data/metrics.sample.json" : "./data/feed.json", {
      cache: "no-store",
      signal: AbortSignal.timeout(15000),
    });
    if (!res.ok) throw Error("No feed");
    const next = await res.json();
    if (
      !(demo ? next.mode === "sample" : ["live", "testnet", "paper"].includes(next.mode)) ||
      !next.series?.length ||
      !next.history?.length ||
      !next.snapshot ||
      next.series.at(-1).ts > next.snapshot.ts ||
      next.history.at(-1).ts !== next.snapshot.ts ||
      (!demo && next.snapshot.ts > Date.now() - hour) ||
      (feed && (feed.mode !== next.mode || feed.snapshot.ts > next.snapshot.ts))
    )
      throw Error("Invalid feed");
    const stale = !demo && Date.now() - Math.min(next.snapshot.ts, next.series.at(-1).ts) > 4 * hour;
    const prev = feed;
    feed = next;
    try {
      render();
    } catch (error) {
      feed = prev;
      if (feed) render();
      throw error;
    }
    msg.hidden = !stale;
    if (stale) msg.textContent = "数据已超过 4 小时未更新，请以图表和仓位的快照时间为准。";
  } catch {
    msg.hidden = false;
    $("journal").hidden = !feed;
    msg.textContent = feed ? "更新失败，保留上次读取的快照。" : "暂无可用快照。";
    if (!feed && !demo) {
      const link = node("a", " 浏览示例看板 →");
      link.href = "?demo=1";
      msg.append(link);
    }
  } finally {
    busy = false;
    $("refresh").disabled = false;
  }
}
for (const group of ["metric", "window"]) {
  $(group).onclick = (e) => {
    if (!e.target.dataset.key) return;
    for (const btn of $(group).children) btn.setAttribute("aria-pressed", btn === e.target);
    if (group === "metric") metric = e.target.dataset.key;
    else range = Number(e.target.dataset.key);
    graph();
  };
}
$("benchmark").onclick = () => {
  showBTC = !showBTC;
  $("benchmark").setAttribute("aria-pressed", String(showBTC));
  graph();
};
$("filter").onchange = () => {
  limit = 6;
  timeline();
};
$("more").onclick = () => {
  limit += 10;
  timeline();
};
$("refresh").onclick = update;
if (demo) {
  $("demo").textContent = "返回延迟看板";
  $("demo").href = "./";
}
new ResizeObserver(graph).observe($("chart"));
update();
if (!demo) setInterval(update, 300000);
