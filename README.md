# Hurtigruten 余票监控（多客户版）

每 10 分钟查一次 Hurtigruten 港到港航线，发现符合客户条件的舱位就通过邮件 / 微信提醒。
**只提醒，不自动下单，不保证一定能订到。**

## 客户资料放在哪
客户的联系方式和行程**不放进仓库**（这是公开仓库，任何人都能看到文件和运行日志）：
- 云端：GitHub Secret `CUSTOMERS_JSON`（加密存储，日志里自动打码）
- 本地：`customers.json`（已在 `.gitignore` 里，不会被提交）

格式见 [`customers.example.json`](customers.example.json)。每个客户：

| 字段 | 说明 |
|---|---|
| `id` | 客户编号，日志里只显示这个，如 `C001` |
| `note` | 备注（小红书昵称、订单号），只你自己看 |
| `routes` | 航线，港口代码：TOS=Tromsø，SVJ=Svolvær，BOO=Bodø（其他港口的代码在官网搜索时从接口请求里看） |
| `dates` | 出发日期（挪威当地日期，可多个） |
| `adults` | 人数（同住一间），默认 2 |
| `categories` | 要盯的舱型：`PolarInside` 内舱无窗、`PolarOutside` 外舱有窗、`ArcticSuperior` 高级外舱、`ExpeditionSuite` 套房、`DECK` 大厅座位 |
| `notify` | 提醒渠道，填任意几个：`email`（列表）、`serverchan`（Server酱 SendKey）、`pushplus`（PushPlus token）、`wecom`（企业微信群机器人 key） |
| `expires` | 服务截止日，过了自动停，默认最后一个出发日 |
| `max_alerts` | 最多提醒几次，0 = 不限 |
| `paused` | `true` = 暂停（客户已订到 / 退款） |

## 接单流程
1. 让客户填问卷：航线、日期、人数、舱型偏好、提醒方式（推荐微信：让客户关注 Server酱 或 PushPlus 拿到 key 发给你）
2. 本地运行 `python manage.py add`，按提示录入
3. `python manage.py push` 上传到 GitHub Secret（需要先装 [GitHub CLI](https://cli.github.com) 并 `gh auth login`）
4. Actions → Hurtigruten 余票监控 → Run workflow，mode 填 `test-notify`，target 填客户编号，确认客户收到测试消息
5. 客户订到后：`python manage.py pause C001` 再 `push`

## 需要的 Secrets（Settings → Secrets and variables → Actions）
| 名称 | 说明 |
|---|---|
| `CUSTOMERS_JSON` | 客户列表（`manage.py push` 自动设置） |
| `SMTP_USER` / `SMTP_PASS` | 发件邮箱和 SMTP 授权码（用邮件渠道时需要） |
| `SMTP_HOST` / `SMTP_PORT` | 可选，默认 `smtp.gmail.com` / `465` |
| `ADMIN_NOTIFY` | 可选，你自己的告警渠道，格式同 `notify`，如 `{"serverchan":"SCT..."}`；不填就发到 `SMTP_USER` |

## 异常告警
- 连续 3 次查询失败（官网改版、限流）→ 给管理员发告警，之后每 3 小时提醒一次，恢复后再通知
- 客户有票但所有渠道都发送失败 → 给管理员发告警，并在下一轮重试

## 对官网友好
- 所有客户的需求合并查询：同一航线 + 人数只请求一次，日期取并集
- 请求之间随机间隔，定时任务随机推迟 0–90 秒
- 遇到限流（HTTP 429）立即停止本轮
- 如果 GitHub 服务器被官网拦截，在 Variables 里加 `USE_BROWSER=true`，改用无头浏览器查询

## 工作原理
调用官网搜索页自己用的接口 `POST /nellie-coastal-v2/api/availability`。
同一舱位只提醒一次，价格降了会再提醒。提醒记录存在 Actions 缓存里，不提交到仓库。
