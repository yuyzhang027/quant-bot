# 把 100U 日志发布到 GitHub Pages

发布器从已有的运行记录生成静态站点，只向指定仓库的 `gh-pages` 分支写入文件。默认没有定时任务。首次发布前确认允许公开币种、方向、权重、权益和版本。即使延迟一小时，读者仍可能推断持仓规模，Git 历史也会保留旧数据。

## 1. 隔离数据和凭据

在独立的 Linux 发布账户下使用源码副本、Python 3.11+ 和 Git。使用单独的 Git 凭据，并在仓库限制默认分支的写入权限。不要把 Git 凭据、私钥或远程仓库工作区放入交易容器。发布器不加载交易账户的 `.env`，也不访问交易所。

让发布账户只读以下三个文件。下文使用示例路径，替换为实际的只读目录。交易程序通过原子替换更新文件，容器部署时应保证读取到新文件。

| 输入 | 用途 |
| --- | --- |
| `public_metrics_binance_live.json` | 币种、方向、权重、运行版本、敞口和策略目标 |
| `public_metrics_binance_live.jsonl` | 全期权益、回撤、BTC 标记价格 |
| `heartbeat_binance_live.json` | 判断是否熔断，核对交易场所、模式和时间 |

每份数据只对应一个运行账户。模拟盘使用 `--tag paper` 和后缀 `_paper`，币安测试网使用 `--tag binance_testnet`（后缀 `_binance_testnet`），Hyperliquid 使用 `--tag hyperliquid_live` 或 `--tag hyperliquid_testnet`（对应后缀 `_hyperliquid_live` / `_hyperliquid_testnet`）。请为不同账户、模式和重置后的实验使用不同缓存及站点。不要混用历史文件。

## 2. 先在本机预览

在仓库根目录执行。缓存必须位于私有目录，预览使用单独的空目录。

```bash
deploy/scripts/publish_metrics.sh --state /srv/quant-input --tag binance_live \
  --cache "$HOME/.local/state/quant-journal" --preview "$HOME/quant-preview"
```

首次执行只会缓存。至少一小时后再次执行，再用下面的命令打开 [本地预览](http://127.0.0.1:8080/)。

```bash
python3 -m http.server 8080 --bind 127.0.0.1 --directory "$HOME/quant-preview"
```

- 每个 UTC 小时只接收第一份有效仓位快照。交易机时间和发布器接收时间都必须已过去至少一小时。两台机器应保持时钟同步。
- 权益曲线只取截至已到期仓位快照的历史点。BTC 基准从首点重算，首点无价格时不展示基准。权益和仓位可能有不同的采样时间。
- 仓位历史保留约 30 天的小时快照。旧版运行器没有持仓历史时，从首次采集开始记录，不推测往期仓位。隐藏币种和熔断状态不会显示为空仓。
- 检查 `data/feed.json` 和 `scorecard.svg`。仅预览目录可以作为本机站点，绝不能公开状态、缓存、源码根目录或 `quant-bot export-metrics` 的即时导出。

## 3. 开启定时更新

以下操作会写入远端。先确认发布权限、站点可见性和仓库地址。GitHub Free 的个人私有仓库不支持 Pages，其他方案见 [GitHub Pages 限制](https://docs.github.com/en/pages/getting-started-with-github-pages/github-pages-limits)。启用站点前先确认其内容可以公开。

在具备 Git 认证的发布账户下创建私有目录 `$HOME/.local/state/quant-journal`，确认使用正确的 Python 和源码路径。下面是一条 Linux crontab 示例，使用 `flock` 避免任务重叠。

```cron
*/10 * * * * flock -n "$HOME/.local/state/quant-journal/publish.lock" /srv/quant-bot/deploy/scripts/publish_metrics.sh --state /srv/quant-input --tag binance_live --cache "$HOME/.local/state/quant-journal" --push-to git@github.com:yuyzhang027/quant-bot.git
```

每 10 分钟检查一次，按小时采样，到期后才更新公开数据。每次使用全新的 Git 目录，按文件清单提交，内容相同则跳过。推送失败时保留本地缓存，下次从远端分支重建。不要手工向此分支添加其他文件。

首次推送成功后，在仓库 **Settings → Pages → Deploy from a branch** 选择 **gh-pages / (root)**。参见 [GitHub 发布源配置](https://docs.github.com/en/pages/getting-started-with-github-pages/configuring-a-publishing-source-for-your-github-pages-site)。

## 4. 让 README 跟着更新

确认站点、图卡和数据可访问后，将 README 中 `report:start` 和 `report:end` 之间的示例块一次性替换为以下两行。使用自定义域名或其他仓库时替换地址。

```markdown
[![100U 延迟快照](https://yuyzhang027.github.io/quant-bot/scorecard.svg)](https://yuyzhang027.github.io/quant-bot/)

[交互看板](https://yuyzhang027.github.io/quant-bot/) · [公开数据](https://yuyzhang027.github.io/quant-bot/data/feed.json) · [历史快照](https://github.com/yuyzhang027/quant-bot/commits/gh-pages/)
```

后续只更新 `gh-pages`。README 图片可能有缓存，以图卡时间为准。看板每 5 分钟检查新数据，超过 4 小时提示过期。网络请求失败时保留当前页面已加载的快照，首次加载失败时只提供示例入口。

旧版 `--push` 已停用。移除旧的 `PUBLIC_METRICS_REPO_DIR` 和 `PUBLIC_METRICS_GIT_BRANCH` 配置，保留 `PUBLIC_METRICS_OUTPUT_PATH` 为空。停止定时任务只会停止更新，已经公开的站点、Git 历史和外部缓存不会自动清除。
