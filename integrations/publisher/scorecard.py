"""Render a static README image from the same delayed series as the dashboard."""

from quant_bot.reporting.public_metrics import _iso_utc

from .delayed import HOUR

LABELS = {
    "sample": "示例数据 · 非实盘",
    "live": "实盘 · 延迟至少 1 小时",
    "paper": "模拟盘 · 延迟至少 1 小时",
    "testnet": "测试网 · 延迟至少 1 小时",
}


def scorecard(feed):
    end = feed["series"][-1]
    recent = [p for p in feed["series"] if p["ts"] >= end["ts"] - 168 * HOUR]
    lo = min(p["equity"] for p in recent)
    span = max(p["equity"] for p in recent) - lo
    duration = end["ts"] - recent[0]["ts"]
    day = 1 + (end["ts"] - feed["start"]) // (24 * HOUR)
    points = []
    for p in recent:
        x = 1080 - 598 * (end["ts"] - p["ts"]) / (duration or 1)
        y = 235 - 141 * (p["equity"] - lo) / span if span else 166
        points.append(f"{x:.1f},{y:.1f}")
    path = " ".join(points)
    area = f"482,252 {path} 1080,252" if duration else ""
    value = f"{end['equity']:,.2f}"
    size = min(70, 460 // len(value))
    change = end["ret"]
    color = "#008656" if change >= 0 else "#d63d4a"
    date = _iso_utc(end["ts"]).replace("T", " ")[:16]
    start = _iso_utc(recent[0]["ts"])[5:10]
    label = LABELS[feed["mode"]]
    return f'''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1120 316" width="1120" height="316">
<title>100U · {label} · 权益 {value} USDT · 收益 {change:+.2f}%</title>
<defs><linearGradient id="fill" x1="0" y1="0" x2="0" y2="1">
<stop stop-color="#0878ef" stop-opacity=".18"/><stop offset="1" stop-color="#0878ef" stop-opacity="0"/>
</linearGradient></defs>
<rect x="1" y="1" width="1118" height="314" rx="26" fill="#fff" stroke="#e2e5ea"/>
<g font-family="-apple-system,BlinkMacSystemFont,Helvetica Neue,Arial,sans-serif" fill="#696e78" font-size="18">
<circle cx="45" cy="46" r="5" fill="{"#ef9a0f" if feed["mode"] == "sample" else "#0878ef"}"/>
<text x="60" y="52">{label}</text>
<text x="1080" y="52" text-anchor="end">{date} UTC</text>
<text x="40" y="106" font-size="21" fill="#22252c" font-weight="500">账户权益 · USDT</text>
<text x="37" y="181" fill="#1d1d1f" font-size="{size}" font-weight="650" letter-spacing="-3">{value}</text>
<text x="40" y="225" font-size="28" fill="{color}" font-weight="600">{change:+.2f}%</text>
<text x="40" y="279">第 {day} 天　 ·　 最大回撤 {feed["max_dd"]:.2f}%</text>
<path d="M482 104H1080M482 167H1080M482 230H1080" stroke="#d6dde6" stroke-dasharray="3 5"/>
<polygon points="{area}" fill="url(#fill)"/>
<polyline points="{path}" fill="none" stroke="#0878ef" stroke-width="3" stroke-linejoin="round"/>
<circle cx="1080" cy="{y:.1f}" r="11" fill="#0878ef" opacity=".15"/>
<circle cx="1080" cy="{y:.1f}" r="6" stroke="white" stroke-width="2" fill="#0878ef"/>
<text x="482" y="279">{start}</text>
<text x="1080" y="279" text-anchor="end">{date[5:10]}</text>
</g></svg>'''
