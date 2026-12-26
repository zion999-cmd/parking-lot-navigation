# 故障诊断报告：会场 Wi-Fi 下的视频流异常（2026-12-26）

只读取证。本轮**没有**重启服务/板子、没有清日志、没有改代码、没有改参数、没有升级固件。
固件版本 **0.3.4**，提交 **`9d34538`**（HEAD）。

> **地址口径（先看这条）**：新环境是手机热点 `172.20.10.0/28`，板是 **`172.20.10.12`**（热点 DHCP）。
> `192.168.3.118` 是**旧环境**的地址，只出现在"旧环境健康基线"和两处历史遗留（`run/target.json` 的
> `host` 字段、`DEFAULT_HOST`）里，**不是板现在的地址**。

> 一句话结论：证据支持"**无线链路质量崩塌**（丢包/时延）是触发条件"，并**发现三处会放大故障的
> 自身缺陷**（PC 侧超时预算比链路时延还短、MJPEG 无帧率上限、`events` 环形缓冲只有 200 条）。
> 板侧历史（uptime/重启、RSSI/信道、相机 FPS、发送失败）**已不可得**，所以"板子自己有没有问题"
> 目前**无法证实也无法排除**。

---

## 1. 现有日志与诊断能力清单

### 1.1 现场保全（先做，未改动任何在跑进程）

快照目录 **`/Users/bx/Desktop/incident-2026-12-26/raw/`**（`cp -p`，保留 mtime；281 MB），内容：

| 文件 | 大小 | 最后写入 | 说明 |
|---|---|---|---|
| `vision.log` | 289,731,585 B / **2,739,785 行** | 12-26 21:46:45 | 只追加，跨数周；无轮转 |
| `serve.log` | 2,007,396 B | 12-26 21:46:14 | 事件 + HTTP 访问行 |
| `beacon.log` | 2,130,940 B | 12-26 21:46:09 | 每 30 轮一行计数 |
| `ota.log` | 539,280 B | 12-26 10:50:20 | OTA 服务器访问日志 |
| `devices.json` | 450 B | 12-26 10:50:53 | 设备记录（beacon 唯一写者）|
| `target.json` / `camera.txt` | 172 / — | 12-10、11-15 | 绑定与地址提示 |
| `events.json` | 27,814 B | 12-26 10:50:58 | **最近 200 条**事件（环形）|
| `events_board.json` | 30,595 B | 12-26 10:50:54 | 同上（板侧/链路）|
| `runtime_diag.json` | 1,703 B | 12-26 21:46:45 | PC 侧最后一秒的运行事实 |
| `parking_state.json` | 4,072 B | 12-26 21:46:45 | 48 车位最终状态（全 UNKNOWN）|
| `parking_map.json` / `route.json` | 43,667 / 294 B | 12-26 10:07 / 12-13 | 地图与路线 |

### 1.2 每份日志的时间戳能力（**这是本轮最大的取证障碍**）

| 来源 | 时间戳 | 精度 |
|---|---|---|
| `vision.log` | 仅 `--- main.py exited (rc=N) at HH:MM:SS` 这类行有**时分秒**（**无日期**）| 秒级、无日期 |
| `vision.log` 其余 | 无（`t= 85.6s` 是**进程内相对时间**，每次重启归零）| — |
| `serve.log` | 无；只有 `/api/route?...&t=<epoch_ms>` 的查询串里带绝对时间 | 取决于有没有页面在轮询 |
| `beacon.log` | 无；用"已发 N 包/收 N 回"计数（每轮 2 s、按目标数计包）间接推 | ±数分钟 |
| `ota.log` | 无 | — |
| `events.json` / `events_board.json` | **每条都有 epoch**（`at`），但只保留最近 **200 条**（`vision/src/events.py:54` `MAX_EVENTS = 200`）| 秒级 |
| `runtime_diag.json` / `parking_state.json` | 有 epoch，但**每次覆盖**，只有"最后一秒" | 秒级 |
| ESP32 `/api/diag`、`/api/camera-diag` | **只有当前值**，无历史、无环形缓冲 | — |

**结论**：今天的故障窗口能精确到秒的证据，只剩 `events*.json` 覆盖的
**10:35:20 – 10:50:58**（15.6 分钟）—— 200 条在 15 分钟内就被写满，**故障更早的部分已经被自己覆盖**。
`vision.log` 虽大，但跨周共用一份、绝大多数行无时间戳，只能靠"行序 + 相对 t= + 少数 HH:MM:SS"推断。

### 1.3 已知的日志缺陷（保守记录，本轮不修）

1. **无轮转**：`vision.log` 289 MB / 2.7 M 行，跨周共用；`serve.log`/`beacon.log` 同样。
2. **无时间戳**：除 `events*.json` 外都缺。**跨机/跨周对时不可能**。
3. **累计值混进瞬时判断**：`./start.sh status` 打印的"重启次数"取自**整份日志**（见 §6.1，还另有一个时区 bug）。
4. **事件环太小**：`MAX_EVENTS = 200`（`events.py:54`），本次故障期间平均 **每 5.0 s 一条事件**
   （200 条 / 14.9 min ≈ 每 4.5 s 一条）→ **超过 ~15 分钟的故障，开头必被覆盖**。
5. **重复行刷屏**：无可信输入时 `main.py:950` 每次 `resolve()` 打两行，本次 18,231 次 → 36,462 行
   （`vision.log` 尾部的 96%）。

---

## 2. 今日异常与恢复时间线

> 时间以 macOS 本地时间（+08:00）。锚点是 `run/*.started` 的 mtime、`events*.json` 的 epoch、
> `runtime_diag.json`、`devices.json`、git 提交时间。**无法锚定的段落已标"（推断）"**。

| 时间 | 事件 | 证据 |
|---|---|---|
| 09:38:20 | Mac 开机 | `pmset -g log`；`uptime` 到 21:57 为 up 12:19 |
| 09:29:03–09:33:13 | vision **22 次 `rc=2` 重启**（间隔 3 s，末条 attempt 19）| `vision.log` L2700902..L2701174，末行 `(attempt 19)` 09:33:13 |
| 10:01:44–49 | `./start.sh` 拉起整套（ota/beacon/serve/vision）| `run/ota.started`、`beacon.started`、`serve.started`、`vision.started` mtime |
| 10:02:02 | **第一帧**（`first_frame_at`），源 `http://172.20.10.12/stream` | `runtime_diag.json` `input.first_frame_at=1798250522` |
| 10:02:42 – 10:02:47 | 固件 0.3.4 编译完成并发布 OTA 清单 | `firmware/.../build/parking-lot-cam.bin`、`tools/ota-server/manifest.json` mtime |
| 10:07:37 | `parking_map.json` 重写（启动时的地图重算）| mtime |
| 10:08:37 | 提交 `9d34538`（配网触发 + `start.sh status` 改动）| `git log` |
| 10:35:20 – 10:50:58 | **故障主窗口**（有秒级证据的那 15.6 分钟，见下） | `events*.json` |
| 10:50:52 | **最后一帧**（`last_frame_at`）→ 之后一帧都没有 | `runtime_diag.json` |
| 10:50:53 | `devices.json` 最后写入（板 `172.20.10.12`, fw 0.3.4, **generation 10**）| mtime + 内容 |
| 10:50:58 | `video_link connected -> reconnecting`（最后一次事件）| `events.json` 末条 |
| 10:51 – 21:46 | **11 小时的拒绝循环**：18,231 次 `camera: target not admitted (stale: ...)` | `vision.log:2701724..EOF`（36,462 行）|
| （未知） | Mac 离开热点；beacon 报 `no target to broadcast to (no address?)` 共 110 行；广播目标从 `172.20.10.x` → `192.168.66.255` → `192.168.3.255` | `beacon.log` 尾段 |
| 21:42:30 | Mac 重新连上 **HUAWEI-1B9C59**（192.168.3.102）| `ipconfig getsummary en0` 的 `LeaseStartTime` |
| 21:46:09–45 | 服务全部停止、日志停止；`run/*.pid` **已不存在**（`start.sh stop` 的清理行为）| mtime + 缺 pid 文件 |
| 21:53 | 本次取证开始 | — |

**10:35:20–10:50:58 的密度**（`events.json` 200 条 / `events_board.json` 200 条）：

| 事件 | 次数 | 平均间隔 |
|---|---|---|
| `video frames → stalled`（**no frames for 2.0s**）| 93 | 每 **10.0 s** 一次 |
| `video stalled → frames` | 93 | — |
| `video_link connected → reconnecting`（stream ended or failed to read）| 7 | 每 **134 s** 一次 |
| `board_link reachable → unreachable`（timed out / URLError）| 38 | 每 **24.7 s** 一次 |
| `board_link unreachable → reachable` | 37 | — |
| `led_mode business ↔ dark-unknown` | 42 + 41 | 每 **12 s** 两次 |
| `led_fetch ok → http`（PC 状态文档取不到）| 6 | — |
| `led_mode → dark-stale` | 5 | — |

**同一次 vision 运行（L2701724，`source: 172.20.10.12`）整段 49 分钟的统计**：

- `t=` 行 576 条（每 5 s 一行）：`fps=`（分析循环）28 → 44；**`src=`（`cam.stats.fps()` = 收到的帧/运行秒数）0.2 → 1.3**，末值 1.2
- `runtime_diag.json`：`frames_received 3599`，`first_frame_at 10:02:02` → `last_frame_at 10:50:52`（2928 s）
  → 平均 **1.23 fps**
- 该段 `event video`：353 次 stall / 352 次恢复；`video_link` 32 次断 / 31 次恢复
- 对照：**旧环境**（**旧地址** `192.168.3.118`，不是新环境热点）里的最后一次健康运行
  `vision.log:2615959`，`src` 峰值 **26.9** → 同一固件、同一相机，**差约 22 倍**。
  ⚠️ 这条基线**跨环境**：今天的环境是热点 `172.20.10.0/28`，板是 `172.20.10.12`；
  **热点上没有取到健康基线**（见 §7.1）

---

## 3. 已确认事实与原始证据

**F1 链路质量崩塌（会场热点期）**
- ping `172.20.10.12`：2 发 1 收（50%），RTT **1581 ms**（2026-12-26 约 10:0x 实测，本轮现场会话）
- `/api/diag`：http 200，**1.82 s**（同一会话）
- 板 `identity.rssi_dbm = −52 / −55`，`wifi=connected`（`/api/diag`）

**F2 视频吞吐降到 1/22**：`src` 峰值 26.9（健康）→ 0.2–1.3（故障，`vision.log:2701724` 段，
`runtime_diag.json` `frames_received 3599 / 2928 s = 1.23 fps`）。

**F3 板在弱网期间仍在采集、仍在答话**：`/api/camera-diag` 的 `frame_complete 21644`、
`vsync_isr 21660`、`start_failed 10`、`fb_overflow 0`；`/api/diag` 的
`camera.fps 0.77 / 1.39`、`frames_sent 180→194`、`clients 0`。→ **相机没坏，是发不出去**。

**F4 无 IP 冲突**
- `arp -n 172.20.10.12` → `14:c1:9f:28:a1:c8` = `device_id esp32-14c19f28a1c8` 的后 12 位
- 连打 8 次 `/api/diag`：6 次应答、**全部** `esp32-14c19f28a1c8`，0 次他人
- `run/devices.json`：**只有 1 台**设备；`generation 10`
- 板 `beacon.last_from = 172.20.10.4`（本机），`last_changed_age_ms` 899,490 ms（≈15 min 前才变过）
  → 板上没有收到第二个 PC 的 beacon

**F5 身份/准入链路按设计工作**：10:50:58 之后板不可达 → beacon 无 reply → 记录 20 s 后 stale →
`input.last_error = 'input not trusted: no usable address; the current input is not trusted'`
（`runtime_diag.json`）；同时 `publish.ok = true / failures 0`，**UNKNOWN 文档仍在写**
（`parking_state.json` 48/48 `UNKNOWN`，`reason: no frames for 3.0s`）。

**F6 取证机现在不在热点上，所以读不到板**：取证时 `en0 = 192.168.3.102/24`（HUAWEI-1B9C59），
与热点 `172.20.10.0/28` **不同网段** → 板的新环境地址 `172.20.10.12` 100% 丢包。
**这不是"板离线"**：是取证机不在那张网里。板侧历史（uptime/重启/RSSI/信道/相机 FPS/发送失败）
因此取不到 —— 等取证机回到热点上才能读，且 `/api/diag` 只给当前值，**历史补不回来**。

⚠️ **地址口径**：新环境（热点）里板是 **`172.20.10.12`**；`192.168.3.118` 是**旧环境**的地址。
仓库里还留着两处旧地址，都是**会误导排查但不会改路由**的东西：
`run/target.json` 的 `host` 字段（绑定按 `device_id`，`host` 只是记录当时的写法，**不可当现值用**）
和 `vision/src/device_registry.py:555` 的编译期候选 `DEFAULT_HOST`（`source=default`、永不 verified）。

**F7 停止原因不是掉电**：Mac 09:38:20 开机后一直运行到 21:57（`uptime 12:19`）；
21:46 服务停止、`run/*.pid` 消失 → 是**有人执行了 `./start.sh stop`**（或等价动作），不是机器断电。

---

## 4. 根因候选（不预设结论）

| # | 候选 | 支持证据 | 反对证据 | 可信度 |
|---|---|---|---|---|
| A | **无线信道竞争/干扰**（会场大量 2.4 GHz 设备 + 各自热点）| 50% 丢包 + RTT 1.6 s 同时出现；同板换网络后 `src` 26.9；RSSI 好而链路差（典型干扰/排队而非距离）| 缺 Mac 侧信道/BSSID/重传率历史；`ssid/BSSID` 被 macOS 隐藏 | **高** |
| B | **Wi-Fi 速率下降 / 关联异常**（低 MCS、重关联）| ping RTT 1.6 s；并发 UDP（beacon 每个 30 轮只到 ~100 包）| 板 `wifi=connected`、RSSI −52；无 `disconnect` 证据；缺 PHY 速率 | 中低 |
| C | **热点与 ESP32 之间的省电调度** | 热点（iPhone）对客户端的缓冲/省电调度是已知问题 | 固件 `wifi.cpp:200` 显式 `esp_wifi_set_ps(WIFI_PS_NONE)` 并读回校验（`:204-208`），`main.c:242` 在已连接时还会重新断言 → **板侧不是 modem sleep** | 低（板侧）／无法评（热点侧） |
| D | **TCP 重传与拥塞退避** | 1.6 s RTT + 50% 丢包下必然触发；`led_fetch ok→http`、`board_link` 超时、`reconnecting` | 无法区分"因"与"果"：重传是丢包的结果 | **高（作为放大器/症状）** |
| E | **固件发送阻塞/资源异常** | `camera.fps 0`、`clients 0`（无人连）；PC 侧 1 s 预算频繁超时 | `fb_overflow 0`、`vsync` 正常、`start_failed 10`（少量）；板对 `/api/diag` 仍能答 | 中（**无板侧历史，不能定论**）|
| F | **PC 服务异常 / 重连风暴** | 09:29–09:33 19 次 `rc=2`；`run-vision.sh:73` 固定 3 s 重试；日志里历史有 56,367 次退出 | 10:02 之后**没有**进程重启（无 `main.py exited`）；服务一直在跑 | 中（**放大**已确认，**根因**不成立）|
| G | **IP 冲突 / 身份问题** | — | F4（ARP/身份/单设备/beacon 源） | **已排除** |

**因果链（有证据支持的部分）**：
`会场空口质量崩塌(A) + 热点侧调度(不确定)` → `丢包 50% / RTT 1.6 s (F1)` → `TCP 重传/退避(D)`
→ `板 JPEG 发不出去、PC 侧 1.0 s / 1.5 s 预算必然超时` → `video stall 每 10 s 一次、1.23 fps (F2)`
→ 一旦彻底断开，`beacon 无 reply → 记录 stale → 准入拒绝`，进入 11 小时拒绝循环。

**不能排除的**：板侧在弱网下是否出现 httpd/TCP 资源耗竭（E）；关联速率是否掉到最低档（B）。

---

## 5. 重连后性能恢复的可能机制

| 机制 | 说明 | 现有证据 |
|---|---|---|
| 空口回到无竞争/低丢包 | 丢包一消失，TCP 重传与 RTT 立刻回落，`src` 由 1.2 回到 26.9 | 14:50 之后（换网后）**健康段 `src` 26.9** 的对照存在；但缺"重连瞬间"的秒级曲线 |
| 重新关联重建 TCP | 关联重建后旧 socket 全部失效，PC 侧 `reconnects`/`board_link` 从头计数，**假死连接被清掉** | `events_board.json` 的"unreachable→reachable 37 次"说明状态会翻转；板侧无记录 |
| 板侧 httpd 任务复位 | httpd 单任务 + `lru_purge_enable=true`（`stream.c:816`）在连接失效时回收 socket | 源码可读，**无现场计数** |
| 客户端/热点侧省电睡眠结束 | iPhone 热点在无流量时会压链路；重连后恢复活跃 | 无证据 |

**注意**：`src` 26.9 那个健康段来自**旧环境、旧地址（192.168.3.118）**，**不是**"同一热点重连后恢复"
的直接证据。用户描述的"重连后恢复"若发生在热点上，本轮**没有取到那次重连的秒级记录** ——
热点 `172.20.10.0/28` 上没有留过健康基线。

---

## 6. 当前源码中发现的潜在缺陷（只读审查，未修）

### 6.1 `start.sh` 的"最近 10 分钟重启 N 次"**时区错位**（本轮新发现，我上一轮引入）
- 位置：`start.sh:760`，`awk -v now="$(date +%s)"` 用 **epoch → UTC 时分秒**，日志里的
  `at HH:MM:SS` 是**本地时间** → 窗口整体偏 **8 小时**。
- 实测：21:53 运行 `./start.sh status` 报"最近 10 分钟 401 次"；逐行核对，这 401（脚本算出 402）
  条的 `at` 全是 **13:44:27–13:54:24**，且位于 `vision.log` **L35962–L380036**，
  而今天的日志段在 **L≈2,700,900** 之后 → **是另一天下午的重启风暴，不是最近 10 分钟**。
- 另外它统计的是 `main.py` **进程重启**（`run-vision.sh` 的循环），不是连接重建。
- 结论：**"304 次/401 次"这个数字目前不可信**（数字本身来自另一天 13:44–13:54 的真实风暴，
  attempt 计数到 2681+）。

### 6.2 PC 侧超时预算比链路时延还短（**放大故障**）
- `diagnostics.py:68` `BOARD_BUDGET_S = 1.0`（/api/diag 每秒最多一次）——链路 1.8 s ⇒ **每次都超时**，
  表现为 `board_link` 每 ~25 s 翻一次（F: 38 次/15.6 min）。
- `mag_baseline.py:58` `rate_hz=4.0, timeout=1.5` ⇒ 对一台 1.8 s 时延的板子，**每秒最多 4 个在途请求**。
  这是 PC→板请求量的最大来源，却正好在故障时最没用。
- `device_registry.py:697` 身份探测 `timeout=2.0`、`PROBE_BUDGET_S=30`（1 次/30 s/地址，
  且会**阻塞调用方**最多 2 s：serve 的 `/api/overview`、mag poller 的准入回调都会走到）。

### 6.3 固件 MJPEG **没有帧率上限**
- `sdkconfig:603` `CONFIG_STREAM_MAX_FPS=0` → 不节流，800x600 SVGA 约 24–27 fps ≈ **~320 KB/s**
  往已经丢包 50% 的空口灌（`stream.c:46-47` 的节流分支未启用）。
- `stream.c:469` 的注释本身就写了"pacing 能把空口时间和平均发射电流减半"，但默认是关的。

### 6.4 板子侧的下行轮询也偏密
- `CONFIG_LED_POLL_MS=500`（板每 0.5 s 拉一次状态文档，`led.c:440` 超时 5 s）
- `CONFIG_QR_POLL_MS=3000`（`qr_dynamic.c:227`，超时 2 s）
- 合计板→PC ≈ 2.3 req/s。弱网下这些请求和视频流**抢同一个 TCP 队列**。

### 6.5 `run-vision.sh` 对 `rc=2` 固定 3 s 重试（**重连风暴**）
- `tools/run-vision.sh:73`：`rc=2` 时 `delay=3` 且**不递增**。09:29–09:33 的 19 次、以及历史日志里
  13:44–13:54 的 402 次/10 min，都是这个循环。板只有一路流；每次重连都会挤掉/争抢正在恢复的连接。

### 6.6 `events` 环形缓冲只有 200 条
- `events.py:54` `MAX_EVENTS = 200`。本次 **14.9 分钟**写满 200 条（每 4.5 s 一条）⇒ **超过 ~15 分钟的故障，开头必丢**。
- 这是"事后无法还原故障起点"的直接原因。

### 6.7 日志缺时间戳 / 无轮转
- 见 §1.2。`vision.log` 289 MB 跨周，`serve.log` 无时间戳；`serve.log` 里的
  `event ...` 行只能靠位置猜时间。

### 6.8 拒绝分支刷屏
- `main.py:950-953`：每次 `resolve()` 打两行。11 小时里 18,231 次 = 36,462 行，
  占 `vision.log` 尾部的 96%，把真正有用的行挤到几百 MB 之前。

### 6.9 板侧可能的资源问题（**源码无证据，仅列假设**）
- `stream.c:629-646` 第二路客户端"允许但分摊帧率"；若旧连接在 TCP 半开状态下仍计入 `s_clients`，
  新连接会被降速而不是被拒 → 与 `camera.clients 0` 但 `fps 0.77` 的观察**不完全吻合**，
  缺板侧 `/api/diag` 历史无法判定。

---

## 7. 后续最小化验证建议 + 缺失数据

### 7.1 已缺失、无法补（不得推断）
- 板侧：**uptime/重启原因**、RSSI/BSSID/**信道**历史、关联 PHY 速率、`camera.fps` 历史、
  MJPEG 发送失败/阻塞计数、httpd socket 峰值 —— `/api/diag` **只给当前值**。
- Mac 侧：`airportd` 的关联/漫游日志未采集（`log show`），DHCP 租约历史只有当前一条。
- **热点上的健康基线**：`src` 26.9 的对照来自旧环境；今天在热点上没有取过"正常时"的 `src`，
  所以"热点上能做到多少"没有实测数（只能拿旧环境当上限参考）。
- **取证机离开热点之后**（约 10:51 起）板在 172.20.10.12 的状态：无记录；现在拿不到。
- event 环形缓冲 10:36 之前的部分已覆盖。

### 7.2 下次复现时**最小采集集**（不改代码也能做）
1. **一旦异常开始**，立刻每 5 s 落一行到独立文件（`>>`，不覆盖）：
   `date +%s` + `curl -m 3 /api/diag`（`.identity.uptime_ms/.rssi/.channel` 若可选）+
   `ping -c1 -t2` + `netstat -i`。
2. 同时记录 **Mac 侧**：`/System/Library/PrivateFrameworks/Apple80211.framework/.../airport -I`
   （或 `wdutil info`）+ `ipconfig getsummary en0`（信道/BSSID/租约）。
3. 保留 `events*.json` 的**副本**：异常开始后立刻 `cp` 一次，之后每 5 分钟 `cp` 一次
   （它们会被 200 条上限覆盖）。
4. 板侧只看两个当前值即可判断"板忙不忙"：`/api/diag` 的 `camera.fps`、`led.last_http_ok_age_ms`。

### 7.3 需要改代码才能做（**本轮不做，待讨论**）
- `start.sh:760` 时区 bug（换 `date +%H%M%S` 本地或写成绝对时间）。
- 事件环 `MAX_EVENTS` 提到 5000，或改成按时间切文件。
- 给 `vision.log` 每行加日期前缀。
- 弱网下把 `BOARD_BUDGET_S`/`MagPoller` 的请求降频（链路差时不该每秒 4 次）。
- 固件开 `STREAM_MAX_FPS`（或按客户端 RTT 动态降）。
- `run-vision.sh` 对 `rc=2` 改成退避（3→6→12→…）。

---

## 附：本轮取证命令与产物

- 快照：`/Users/bx/Desktop/incident-2026-12-26/raw/`（17 个文件，281 MB）
- 未重启、未清日志、未改代码/参数/固件；板子在 172.20.10.12 100% 丢包，**未做任何写入性请求**。
- 报告：`docs/incident-2026-12-26-network.md`（本文件）
