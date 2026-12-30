# 100U 起步，从零做量化

第一天，账户里有 100 USDT。写下第一条交易规则，让程序自己执行，然后把每一次仓位变化、每一段回撤和每一次改版都记下来。

<!-- report:start -->
[![100U 量化日志 · 示例数据，非实盘业绩](dashboard/scorecard.sample.svg)](docs/dashboard.png)

[桌面预览](docs/dashboard.png)　·　[手机预览](docs/dashboard-mobile.png)　·　[本地运行](#先看一遍)　·　[接入 GitHub Pages](deploy/PAGES.md)
<!-- report:end -->

## 这 100U 经历了什么？

打开看板，先看账户还剩多少钱。切到「回撤」，能看到它离上一次高点有多远。灰色虚线是同期 BTC 的涨跌幅，点图例可以隐藏。

每个币种旁边的小图记录最近 24 小时的仓位权重。点开「仓位记录」，可以按币种回看多空反转、持仓出现和归零。价格变化也会改变权重，单凭快照无法判断是否成交。

公开快照至少延迟一小时。图表和持仓分别标明 UTC 时间。断流时保留上次快照，示例只在主动打开时显示。

## 先看一遍

本地预览只需 Python，无需交易所账户。

```bash
python3 -m http.server 8080 --bind 127.0.0.1 --directory dashboard
```

打开 [示例看板](http://127.0.0.1:8080/?demo=1)，选「1 日」和「回撤」，再筛选 XRP 查看多空反转。默认首页只读取发布器生成的延迟数据。

## 机器人的规则

信号由 Python 根据已收盘的 4 小时 K 线计算。趋势策略观察不同周期的价格走势，动量策略在币种之间比较强弱。两个策略的目标仓位先合并，再按交易所限制执行。AI 参与离线研究和代码迭代，下单路径不调用模型。

| 账户权益 | 趋势目标 | 轮动目标 | 资金费率预留 | 回撤熔断阈值 |
| --- | ---: | ---: | ---: | ---: |
| ≤ 100 U | 60% | 40% | 0% | 35% |
| 1,000 U | 55% | 30% | 15% | 25% |
| ≥ 5,000 U | 35% | 20% | 45% | 16% |

默认使用[平滑过渡](core/quant_bot/portfolio/capital_tiers.py)，表中三个参考点之间按权益的对数插值。500 U 和 3,000 U 是档位标签的分界。阈值不保证实际损失上限。当前[执行器](core/quant_bot/engine/runner.py)只将趋势和轮动仓位送入净额计算，资金费率模块负责筛选候选标的。

## 怎么核对记录

| 数据 | 口径 |
| --- | --- |
| 累计收益 | 当前权益 ÷ 运行起始基数 − 1。100U 是实验起点，图表按记录中的基数计算。出入金会影响收益，当前未剔除现金流。 |
| BTC 基准 | 从首个权益采样点的 BTCUSDT 标记价格开始计算，不包含持币交易成本。 |
| 最大回撤 | 小时记录中最大的回撤值，可能漏掉小时内的低点。最近 30 天展示小时点，更早的记录展示每日最后一点。 |
| 仓位权重 | 仓位名义价值 ÷ 账户权益。多空分别汇总，总敞口可以超过 100%。 |
| 变化记录 | 对比相邻快照，保留方向变化和至少 0.5 个百分点的权重变化。发布器开始采集之前的仓位不补写。 |

[策略配置](config/strategy.json) · [版本记录](config/changelog.json) · [计算口径与延迟发布代码](integrations/publisher/delayed.py) · [部署和数据边界](deploy/PAGES.md)

## 复现与开发

使用 Python 3.11 或更新版本。先跑离线测试。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest -q
```

拉取历史行情并回测，结果与实盘分开保存。

```bash
quant-bot fetch-data --days 1460
quant-bot backtest --save-summary
```

在新的本地副本中运行模拟盘。保留已有的配置文件。

```bash
test -f .env || (umask 077 && cp .env.example .env)
quant-bot run --mode paper
```

已有运行记录时，用 `quant-bot review --mode paper --days 7 --save` 生成周报。使用 [Docker Compose](deploy/docker-compose.yml) 前确认 `BOT_MODE=paper`，再执行 `docker compose -f deploy/docker-compose.yml up -d --build`。交易进程和 Watchdog 分开运行。

Telegram 是可选的私有控制通道。配置允许的聊天后，支持 `/status`、`/positions`、`/review`、`/pause`、`/resume` 和 `/health`。公开看板不提供交易操作。

**风险提示**　永续合约可能导致本金全部损失。订单超时、止损判定和熔断处理有离线回归测试，仍需交易所环境验证。公开记录由程序自行生成，未经第三方审计，仅供研究，不构成投资建议。
