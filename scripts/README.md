# 本地测试数据怎么更新

面板上的数据分两类，来源和风险完全不同。

## 1. 13F 缓存（`uploads/.dataroma_cache.json`）—— 随便跑

```bash
.venv/Scripts/python.exe scripts/fetch_dataroma.py
```

不耗任何配额，一次约 90–150 秒。面板上的「重抓」按钮走的是同一条代码路径。
季度数据，下一次真正变化要等 13F 截止日（面板上写着日期）。

## 2. IBKR 账户数据（`uploads/U*.json`）—— ⚠ 别在本地点「刷新 IBKR」

**`scripts/sync.env` 里有真 token，本地跑起来「刷新 IBKR」按钮是能打通的 ——
这正是问题所在。** IBKR 对一个 Flex query 约 24 小时只放行一次生成，按「上一次
**请求**」计时。本地点一次，饿死的是 droplet 第二天 10:00 UTC 那次调度（2026-11-04
前是 09:00，2026-10-07 前是 06:00，见主 README「自动同步」一节），而且
你在本地什么也看不出来（换回的 `1001` 就是花掉的配额）。

（`AUTO_SYNC` 默认 `off` 且 `sync.env` 没设，所以**本地启动本身不会**触发调度，
只有手点按钮会。）

**正确做法：从 droplet 把文件拷下来**，完全不碰 IBKR，拿到的还是线上一模一样的状态。
uploads 是 docker 具名卷 `app_data`，挂在容器的 `/app/uploads`：

```bash
bash scripts/pull_from_droplet.sh
```

拉两个账户的 JSON + snapshots、`.position_settings.json`、`.risk_settings.json`，覆盖前把本地旧文件
备份到 `uploads/.backup-before-pull/`；某个文件拉失败（ssh 不通、文件不存在）就保留本地那份。

服务器地址不写在仓库里：脚本先读环境变量 `DROPLET_HOST=user@host`，没有就读 `scripts/sync.env`
（gitignore）里的 `DROPLET_HOST=` 那一行，都没有就报错退出。**droplet 上没有 `deploy` 用户**，只能用 `root@`。下面「一次性配置」里的 `deploy@` 是给新建 droplet 的建议，不是现状。

`exec -T cat` 而不是 `docker compose cp`：不在 droplet 上落中间文件，也就不会忘了删。

**退路**：从 IBKR 网页版导出 Activity Statement，用面板上的「上传 CSV / PDF」传进去。
慢一点，但同样不碰 Flex 配额。

---

# 自动同步 IBKR 报表

> **⚠ bash + cron 路径已弃用。** 自动同步现在由 app 内置调度器完成：在
> `sync.env` 里设 `AUTO_SYNC=daily`（或 `weekly`，可配 `AUTO_SYNC_UTC_HOUR`
> / `AUTO_SYNC_UTC_DAY`），重启容器即可，无需 crontab。它与「刷新 IBKR」
> 按钮走同一条 Python 代码路径：同一把节流锁、同一套 token 脱敏、同一份
> 错误码表（含 1025 锁定识别），且每次尝试的结果显示在 dashboard 顶栏。
> 弃用原因：bash 脚本自带的重试梯子会把临时的 1001 一路重试到被 IBKR
> `1025` 拉黑（见 lesson.md 第 11 条），且从面板上完全看不见。
> 下面的内容仅留档。

`ibkr_sync.sh` 通过 IBKR **Flex Web Service** 拉取你的 Activity Flex Query，
然后 POST 到 dashboard 的 `/api/upload`。

## 一次性配置（在 droplet 上）

```bash
ssh deploy@<your-droplet-ip>   # 用普通用户，别用 root
cd /opt/ibkr-portfolio/scripts
cp sync.env.example sync.env
chmod 600 sync.env
vim sync.env   # 填入 token、query_id、basic auth、域名
```

`ACCOUNTS` 支持多账号，用空格分隔，每对 `TOKEN:QUERY_ID`：
```
ACCOUNTS="aaaaTOKEN1:1111111 bbbbTOKEN2:2222222"
```

## 手动跑一次确认能跑通

```bash
./ibkr_sync.sh
```
正常输出大致是：
```
[…] [111111] requesting statement (query=1111111)…
[…] [111111] ref=1234567890, polling…
[…] [111111] still generating (1/30)…
[…] [111111] downloaded 1472 lines
[…] [111111] uploading to https://your-domain.example/api/upload…
[…] [111111] uploaded OK (200)
[…] all accounts synced
```

## 加到 cron（每周六 16:00 AEST）

为什么是周六下午 16:00 AEST：
- 对应美东周五 01:00–02:00（取决于美国夏令时），美股周五收盘已 8–9 小时
- Realized statement 此时已生成完毕
- IBKR 周末维护窗口通常在美东周六下午开始（≈ AEST 周日凌晨），不会撞车

```bash
crontab -e
```
加一行：
```
0 16 * * 6 /opt/ibkr-portfolio/scripts/ibkr_sync.sh >> /var/log/ibkr_sync.log 2>&1
```

cron 用 droplet 的系统时区。检查 / 切到澳洲：
```bash
timedatectl                                          # 查看当前时区
sudo timedatectl set-timezone Australia/Sydney       # NSW 含夏令时
# 或 Australia/Brisbane                              # QLD 全年 AEST 不调时
```

## 重试机制

IBKR 周末有计划维护窗口（一般 2–4 小时），脚本内置 2 次重试，
分别在首次失败后 **+2 小时** 和 **+4 小时** 重跑，总覆盖约 4 小时。
配置在 `ibkr_sync.sh` 顶部的 `RETRY_DELAYS` 数组。

永久错误（无效 token / 无效 query / 参数错）会立即放弃，不浪费时间重试。
列表在 `PERMANENT_CODES` 变量里。

## 常见问题

- **`Statement generation in progress` 卡很久**: 每次拉取的轮询预算是
  `FLEX_MAX_POLLS × FLEX_POLL_INTERVAL`，代码默认 120 × 15s = 30 分钟，本
  部署 2026-09-16 起是 240 × 15s = **3600 秒**，也就是 `BUDGET_CEILING_SEC`
  的上限。刷新按钮不会因此卡住 —— 它拿到 202 就返回，进度走
  `/api/refresh/status`。

  **先看周几**：只有「需要并入一个新交易日」的日子才慢。内容没变化的日子
  （周一、假期后）是秒回 —— 09-07 是 18 秒，09-14 是 57 秒，抓回来的字节数
  和上一次逐字节相同。

  慢的那些日子，生成耗时在**持续增长**：09-08 1340s、09-10 1837s、
  09-12 1794s、09-15 2337s，约 +142 秒/天。同一周报表只大了 1.9%
  （StatementOfFunds 957 → 975 行），所以**耗时和数据量已经脱钩**。

  **2026-10-07 的判断：慢在发起得太早，不在报表。** 这些都是 06:00 UTC（美东
  凌晨 2 点）发起的，按「拿到报表的时刻」排：06:12（09-05）→ 06:22 → 06:30 →
  06:29 → 06:38 → 06:39（09-23）→ 06:48（10-06，2863s）—— 往后推的是 IBKR
  夜间后台处理完的时间。因此调度已挪到 **09:00 UTC**（2026-11-04 再挪到 10:00），原因和改时间的注意事项
  见主 README「自动同步」一节。

  09:00 那次若仍要 40 分钟以上，说明还是报表本身慢，再走下面这条：不是继续
  加数字（也加不动了，3600 就是上限），而是把报表本身改小 —— 把
  `StatementOfFunds`（2005 行，最大的一块）拆成单独的低频 query。`NAV` 每
  账户 262 行**不能动** —— 净值曲线和年度收益率全靠它。详见 `lesson.md`
  第 19 条。
- **`ErrorCode 1001` Statement could not be generated**: 暂时不可用（维护或
  限流），脚本会自动 backoff 重试，无需手动干预。
- **`ErrorCode 1019` 限流**: 同上，会自动重试。
- **Token 过期（每年一次）**: IBKR 邮件提醒续期，去 Account Management 重新
  生成 token，更新 `sync.env`。
- **403 from upload**: basic auth 写错了，或者哈希在 Caddyfile 里被改了。

## 刷新按钮失败时去哪看细节

`/api/refresh` 会把 IBKR 的**原始响应**记到日志（token 已打码），错误码列表
解释不了的情况就靠它。三个地方都能读到同一份信息：

- 本地：`run-local.ps1` 的终端输出
- droplet：`docker compose logs -f app`
- 浏览器：DevTools → Network → `/api/refresh/status` 响应里 `last.results[].raw`
  （`/api/refresh` 本身只回一个 202，真正的结果在 status 里）

**成功**的那次也会记一行，列出这份报表实际包含哪些 section，例如：

```
[154914] fetched 182304 bytes, sections: NAV[2], OpenPositions[91], CashTransactions[47], StatementOfFunds[210]
```

面板缺数据时先看这行 —— 比如分红是空的，但 section 列表里没有
`CashTransactions` 也没有 `StatementOfFunds`，那就是 Flex Query 没勾，
不是解析器的问题。
