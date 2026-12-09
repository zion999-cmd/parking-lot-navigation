# P0016 · 系统级地址管理与动态网络拓扑审计

> 基线 `4b70c19`（审计）→ `6a8eb42` → **实施见 [`p0016-address-management.md`](p0016-address-management.md)**。
> 本文档是审计原文，保留不动：实施阶段按批准的方案重做了地址管理，但没有推翻下面的发现，
> 每一条都能在 §10 的整改表里找到对应。
>
> 结论分三类标注：**[源码确认]** 在代码里可直接指到行；**[推断]** 由源码结构推出但未实测；
> **[待现场]** 需要板子/网络现场才能定论。

---

## 0. 结论摘要

系统里**同一件事有四套实现**：PC 发现板子（`run/camera.txt` + 默认地址）、板子发现 PC
（`beacon.py` → `discovery.c`）、浏览器跟随地址（相对路径）、以及各工具自己的 `--host`。

| 结论 | 证据 |
|---|---|
**板子跟着 PC 走的链路是真的、而且是运行期持续解析的** | 固件每轮拉取都调 `discovery_url()`（LED 每 500 ms、QR 每 3 s、OTA 每次检查），`urlhost.c` 只改主机名、保留端口 |
**PC 侧有一处会让 overview 页永远指向旧板子** | `OverviewSources.__init__` 里 `self.board = _find_board()`，构造后再不重解析 |
**`beacon.py` 的 PC 地址只在启动时算一次** | `host = local_address()` 在 `while True` 之前，`payload` 也只构造一次 |
**`camera_watch.sh` 里的路径来自另一台机器** | `ROOT=/Users/lancy/WorkBuddy/...`，本机是 `/Users/bx/Esp32/...` |
**手机的恢复边界是"页面生命周期"**：页面用相对路径，会跟着它自己那个地址走 | 见 §5.11 |

三处**已确认的地址管理缺陷**（§5）都不需要新协议即可修，也不需要引入新模块。

---

## 1. 系统网络拓扑

### 1.1 节点与端口

| 节点 | 地址来源 | 端口 | 协议 | 方向 |
|---|---|---|---|---|
PC `serve.py` | DHCP（en0） | 8010 | HTTP | 板子→PC，手机/浏览器→PC |
PC `main.py`（vision） | — | 8020 标注 / 8021 原始 | MJPEG over HTTP | 浏览器→PC |
PC `ota-server` | — | 8000 | HTTP | 板子→PC |
PC `beacon.py` | — | 9999 | UDP 广播/单播 | PC→板子 |
PC `label_server.py`（可选） | — | 8030 | HTTP | 浏览器→PC |
PC `mag_test_server.py`（可选） | — | 8040 | HTTP | 浏览器→PC |
ESP32 HTTP 服务 | DHCP | 80 | HTTP | PC→板子 |
ESP32 `/stream` | 同上 | 80 | MJPEG over HTTP | PC→板子（**单槽**，只允许一个消费者）|
RFID 读写器 | USB 串口 | — | 4D 私有帧 | PC→读写器 |
地磁 ×4 | I2C（板内） | — | I²C via TCA9548A | 板内 |
LCD 二维码 | 板内 SPI | — | — | 板内 |

### 1.2 拓扑图

```mermaid
graph LR
  subgraph PC["PC（地址来自 DHCP，会变）"]
    SERVE["serve.py :8010<br/>页面 / api / 契约"]
    VISION["main.py :8020 :8021<br/>视觉"]
    OTA["ota-server :8000"]
    BEACON["beacon.py UDP :9999"]
    LABEL["label_server :8030<br/>（可选）"]
    MAGTEST["mag_test_server :8040<br/>（可选）"]
    CACHE[("run/camera.txt<br/>板子地址缓存")]
  end

  subgraph BOARD["ESP32-S3-CAM（地址来自 DHCP，会变）"]
    HTTP["HTTP :80<br/>/ /stream /api/*"]
    LED["led.c"]
    QR["qr_dynamic.c"]
    OTAC["ota.c"]
    DISC["discovery.c<br/>s_host"]
  end

  PHONE["手机浏览器"]
  RFID["RFID 读写器"]
  MAG["地磁 ×4"]

  PHONE -- "相对路径 → 它自己那个地址:8010" --> SERVE
  PHONE -- "location.hostname:8020" --> VISION
  LABEL --> VISION
  MAGTEST --> HTTP
  VISION -- "--source（启动时定）" --> HTTP
  SERVE -- "契约文件（本地）" --> CACHE

  DISC -. "被 beacon 覆盖" .-> BEACON
  LED -- "discovery_url 每 500 ms" --> SERVE
  LED -- "discovery_url 每 500 ms" --> SERVE
  QR -- "discovery_url 每 3 s" --> SERVE
  OTAC -- "discovery_url 每次检查" --> OTA

  RFID -- "USB 串口" --> HTTP
  MAG --> HTTP

  BEACON -. "广播 255.255.255.255 + 子网.255 + 板子单播" .-> DISC
  CACHE -. "读" .-> SERVE
  CACHE -. "读" .-> VISION
```

> ⚠️ 图里的 `LED --> SERVE` 画了两次是刻意的：LED 拉**两个**不同的 URL（state 与 route），
> 它们的诊断状态在固件里是分开的（P0015 整改内容）。

### 1.3 地址传导链

```mermaid
sequenceDiagram
  participant PC as PC serve.py
  participant BC as beacon.py
  participant B as ESP32 discovery.c
  participant LED as led.c / qr_dynamic.c / ota.c

  Note over PC: PC 启动，en0 拿到 DHCP 地址
  BC->>BC: local_address()（只算一次！）
  loop 每 2 秒
    BC->>B: UDP 广播，源地址 = PC 地址
  end
  B->>B: note_beacon()：用**报文源地址**写 s_host，记 s_seen_us
  LED->>B: discovery_host()
  B-->>LED: s_host（若 ≤15 秒内收到过）否则 ""
  LED->>PC: GET 被改写成 http://<PC 当前地址>:8010/...
```

关键点 [源码确认]：**板子用的是报文源地址，不是 payload 里的字段**
（`discovery.c` note_beacon：`snprintf(s_host, ..., from_ip)`）。所以 PC 换地址后，
只要广播能到板子，下一个包就把板子的目标地址改过来。

---

## 2. 地址来源与消费者矩阵

### 2.1 PC 侧：板子地址从哪里来，谁在用

| # | 消费者 | 源码位置 | 访问什么 | 地址来源 | 解析时机 | 缓存 | 失效 | 重连 | 已确认问题 |
|---|---|---|---|---|---|---|---|---|---|
1 | `BoardPoller` | `diagnostics.py` `BoardPoller.host`；接线在 `serve.py:949`（`resolve=None if fixed else _board_address`） | `GET /api/diag` | `run/camera.txt`（经 `serve._board_address`） | **每次 `snapshot()` / `peek()`**，且**在锁内** | 只有读到的文档（按地址归属，地址变即丢弃） | 地址变化 / 预算到期 | 是，下一拍 | — |
2 | `OverviewSources`（总览页 mag/RFID） | `serve.py:831` `self.board = _find_board()` | `/api/mag`、`/api/rfid` | 同上 | **构造时一次** | 永久 | **无** | **无** | **✗ 换地址后总览页永远打旧板子** |
3 | `main.py --source` | `main.py:1135` 默认值 | `/stream` | `start.sh` 传入（`find_camera()` 或 `--source`） | 进程启动时 | 无 | — | `MjpegHttpReader._reconnect()` **对同一 URL** | 地址变了要重启进程（`run-vision.sh` 会因流断而重启，但**重启后仍是同一个 URL**） |
4 | `start.sh` `find_camera()` | `start.sh:417` | 板子状态页 `/` | 缓存优先，否则扫本机 /24，按页面标题识别 | 每次 `start` | `run/camera.txt` | 缓存不响应即删除并重扫 | — | 只在 `start` 时跑；`beacon_targets()` 也在启动时算一次 |
5 | `beacon.py` | `tools/beacon.py:80` | 目标地址 | `ipconfig getifaddr en0` → 路由表 | **启动时一次** | `payload` 也只构造一次 | 无 | 无 | **✗ PC 换地址后它继续播旧地址** |
6 | `camera_watch.sh` | `tools/camera_watch.sh:22` | 板子地址 | 扫 /24 + 提示文件 | 每 5 秒 | 写 `run/camera.txt` | 地址变即重启 vision | 是 | **✗ `ROOT` 硬编码为另一台机器的路径**；且 `start.sh` 不管理它 |
7 | `run.sh` | `run.sh:86` | `--source` 默认 | `run/camera.txt` → `http://192.168.3.118/stream` | 启动时 | — | — | — | 回退地址是**未验证候选**，但启动时无提示 |
8 | `mag_test_server.py` | `tools/mag_test_server.py:90` | `/api/mag` | 显式 → `camera.txt` → 扫 /24 | 启动时 | 内存 | 无 | 无 | 单机工具，可接受 |
9 | `mag_baseline.MagPoller` | `mag_baseline.py:58` | `/api/mag` | 构造时传入 URL | 构造时 | — | — | **同一 URL 重试**，不重解析 | 依赖构造方（#2 永不更新） |
10 | `rfid_presence.py` / `rssi_survey.py` | `--host` 默认 `192.168.3.118` | `/api/rfid` | 命令行 | 启动时 | — | — | — | 台架工具，可接受；默认值是**候选** |
11 | `label_server.py` | `label_server.py:62` | `/stream` | `DEFAULT_STREAM`（硬编码）/ `--stream` | 启动时 | — | — | 重连同 URL | 与 #3 同 |
12 | `tools/bench/*` | 各自默认值 | `/stream`、`/api/mag` | 命令行 | 启动时 | — | — | — | 台架工具 |

### 2.2 PC 侧：自己的地址从哪里来，谁在用

| # | 消费者 | 源码位置 | 用途 | 来源 | 解析时机 | 已确认问题 |
|---|---|---|---|---|---|---|
13 | `qr_data.navigation_url` | `qr_data.py:29` | 二维码内容 | **请求的 Host 头** | 每次请求 | 端口 8010 硬编码（`qr_data.py:64`）——若改端口会错 |
14 | 控制台示例地址 | `serve.py:102` `PUBLIC_BASE` | 文案 | 常量 127.0.0.1 | — | 只是示例，页面已说明 |
15 | 诊断页 / 导航页 | `*.html` | 自身 API | **相对路径** + `location.hostname` | 每次请求 | 换地址后页面自身无法跟随（§5.11） |
16 | `beacon.py` payload | `beacon.py:81` | 供日志看 | `local_address()` | 启动时一次 | 与 #5 同源 |

### 2.3 板子侧：PC 地址从哪里来，谁在用

| # | 消费者 | 源码位置 | 访问什么 | 地址来源 | 解析时机 | 已确认问题 |
|---|---|---|---|---|---|---|
17 | LED 状态文档 | `led.c:854` | `/out/parking_state.json` | `discovery_url(CONFIG_LED_STATE_URL)` | **每次轮询（500 ms）** | — |
18 | LED 路线文档 | `led.c:504,860` | `/out/route.json` | 同上（独立 URL） | **每次轮询** | — |
19 | QR 拉取 | `qr_dynamic.c:217` | `/api/qr` | `discovery_url(CONFIG_QR_DATA_URL)` | **每 3 秒**；地址变化时先 `fail(source, "serving PC changed")` 让旧 QR 失效（`qr_dynamic.c:218-223`） | — |
20 | OTA 清单 | `ota.c:89` | `/manifest.json` | `discovery_url(CONFIG_OTA_MANIFEST_URL)`；**没有 beacon 时返回空串，不去拉** | 每次检查 | 设计正确：宁可不拉，也不打旧地址 |
21 | 编译期默认值 | `sdkconfig:605/616/617/672` | 上述全部 | `http://192.168.3.102:...` | 无 beacon 时回退 | 回退到**编译期地址**，可能与现场不符——但 `server.source` 会如实报告 `config` |

### 2.4 硬编码地址的全仓分布（分类，不是缺陷清单）

| 类别 | 位置 | 判定 |
|---|---|---|
**生产默认回退** | `serve.py:574,914`、`main.py:1135`、`calibration.py:1177`、`run.sh:92`、`label_server.py:62`、7 个 `tools/bench|rfid` 的 `--host` 默认值 | **候选地址**。多数会在 UI/日志里标注来源；`run.sh` 与 `label_server` 不标注 |
**固件编译期** | `sdkconfig` 4 个 URL、`Kconfig.projbuild` 4 个 default | **明确是回退**，且 `server.source=config` 会暴露 |
**回环/绑定** | `127.0.0.1` ×80、`0.0.0.0` ×22、`live_view` 默认 `0.0.0.0`、`label_server` 绑 `0.0.0.0` | 合理：`0.0.0.0` 是监听，`127.0.0.1` 是页面/示例 |
**测试夹具** | `tools/tests/*.c`、`vision/tests/*`、`diag_fixture.c` | 合理 |
**文档/示例** | `README.md` ×28、`docs/*` ×41、`project.md` ×8 | 历史记录；`docs/diagnostics.md` 里已声明"未验证" |
**历史调查记录** | `docs/p0014-field-investigation.md` ×19 | 记录的是当时的地址，属证据而非配置 |
**另一台机器的路径** | `tools/camera_watch.sh:22-23` | **✗ 真实缺陷**（§5.3） |

统计（排除 `build/`，含本文件自身 16 次）：`127.0.0.1` 84 次、`192.168.3.118` 75 次、
`192.168.3.102` 50 次、`0.0.0.0` 27 次。数量本身不是问题——问题在"是否被当作**已验证的当前地址**"。

---

## 3. 地址生命周期

### 3.1 PC 地址

| 阶段 | 实现 | 说明 |
|---|---|---|
**产生** | 路由器/热点 DHCP 分配给 en0 | 系统外 |
**发现** | `beacon.local_address()`（`ipconfig getifaddr en0`，回退为路由表查询） | **[源码确认]** 只在 `beacon.py` 启动时执行一次 |
**发布** | `beacon.py` 每 2 秒 UDP 广播；`start.sh` 额外加子网广播 + 板子单播 | payload 里带 `host`，但**板子不用它**，用报文源地址 |
**保存** | 板子 `discovery.c` 的 `s_host`（RAM，掉电丢失） | 15 秒无包即视为失效，回退编译期地址 |
**解析** | 固件 `discovery_host()` → `discovery_url()`（`urlhost.c` 只换主机，保留端口与路径） | 每轮拉取时解析 |
**消费** | LED（state/route）、QR、OTA | 见 §2.3 |
**失效** | 15 秒未收到 beacon（`DISCOVERY_STALE_MS`） | 之后所有 URL 回落到编译期地址 |
**传播** | 下一个 beacon 包 → 下一次拉取即生效 | 最坏延迟 ≈ 2 s（beacon 间隔）+ 一个轮询周期 |
**自动重连** | 是：每个消费者每轮自己重新解析 | 无需人工 |
**需要人工** | 若广播被网络拦截（热点/访客 VLAN）：**没有任何机制**，只能改编译期地址重刷或把板子移到能收到广播的网段 | §5.9 |

### 3.2 ESP32 地址

| 阶段 | 实现 | 说明 |
|---|---|---|
**产生** | DHCP | 系统外 |
**发现** | `start.sh find_camera()`：缓存 → 扫本机 /24、**按页面标题 `Parking Lot Camera` 识别**（不靠地址）；`camera_watch.sh` 每 5 秒扫一次（但见 §5.3） | **[源码确认]** 识别依据是内容而不是地址，这是关键的正确设计 |
**发布** | 写 `run/camera.txt`（内容是完整 URL `http://ip/stream`） | 三个写者：`start.sh --source`、`start.sh find_camera`、`camera_watch.sh` |
**保存** | `run/camera.txt`；`main.py` 进程内的 `--source` | 缓存会被"不响应"证伪后删除 |
**解析** | `serve.board_address()` / `_board_address()`（每次调用重读）；`_find_board()`（另一份实现，被 `OverviewSources` 用一次） | **两份实现**，行为不同（§5.1） |
**消费** | `BoardPoller`、`OverviewSources`、`run.sh`、`rfid-test.sh`、`mag-test.sh`、`run-vision-local.sh`、`mag_test_server.py` | — |
**失效** | `start.sh`：缓存不响应即删；`BoardPoller`：一次失败即丢弃缓存文档 | — |
**传播** | `camera.txt` 变化 → 下一次 `_board_address()` 读取 | `main.py` 不重读：**必须重启** |
**自动重连** | 诊断：是；视觉：**否**（`MjpegHttpReader` 只重连同 URL） | §5.5 |
**需要人工** | 板子换地址后重启 `start.sh`（或让 `camera_watch.sh` 工作，但它在当前机器上是坏的） | §5.3 |

---

## 4. 已确认的地址管理问题（带源码证据）

### 4.1 【源码确认】`OverviewSources` 把板子地址永久定格

`vision/src/serve.py:831`

```python
def __init__(self):
    self.board = _find_board()          # ← 构造一次
    ...
    self.poller = mag_baseline.MagPoller(f"{self.board}/api/mag")   # ← URL 也是此刻拼死
```

后果：板子换地址后，总览页的地磁卡片和 RFID 卡片**永远**指向旧地址，直到重启 `serve.py`。
`MagPoller` 会在旧 URL 上无限重试（它不重新解析），所以现象是"总览页一直 UNKNOWN，
但诊断页一切正常"——因为诊断页走的是 `BoardPoller`，它每拍都重解析。

同一文件里还有**两份发现实现**：`board_address()`（`serve.py:563`，返回 `(url, source)`）
与 `_find_board()`（`serve.py:904`，只返回 url）。它们读同一个文件、逻辑重复、只有一个
标了来源。这就是"不同模块独立缓存地址"的具体形态。

### 4.2 【源码确认】`beacon.py` 只在启动时算一次 PC 地址

`tools/beacon.py:80-86`

```python
host = local_address()          # ← 只算一次
payload = (MAGIC + " " + json.dumps({"host": host, ...})).encode()
...
while True:
    ...
    sock.sendto(payload, (target, args.port))    # ← 永远发这一份
```

后果：PC 换地址（换 WiFi、DHCP 续租换到别的地址）后，`beacon.py` 继续播**旧地址**。
板子按源地址取值——源地址其实是对的（内核选的），所以**单看"板子能不能找到 PC"这一环，
它其实还能工作**；但 payload 里的 `host` 字段、以及 `start.sh` 一次性算出的
`--to <子网>.255` 与板子单播目标，都会指向旧网段。

**[推断]** 这解释了一个真实观察到的组合：换到热点后，板子的 LED/QR 有时仍能工作
（源地址对了），但整栈日志里显示的目标地址是旧的。**待现场**用 `curl /api/diag` 的
`server.source` 与 `beacon.last_from` 对照确认。

### 4.3 【源码确认】`camera_watch.sh` 会在本机写到不存在的路径

`tools/camera_watch.sh:22-23`

```bash
ROOT=/Users/lancy/WorkBuddy/2026-11-14-10-09-25/parking-lot-navigation
PY=/usr/local/Caskroom/miniconda/base/envs/vision-dev/bin/python
```

本机是 `/Users/bx/Esp32/parking-lot-navigation`，`/Users/lancy` 不存在。
所以这个"唯一在运行期维护 `run/camera.txt` 的组件"在本机**一启动就失败**
（`printf > $ROOT/run/camera.txt` 报错、`$PY` 也可能不存在），而且 `start.sh` 不管理它
（`grep camera_watch start.sh` 无结果）。

后果：`camera.txt` 事实上只在 `./start.sh` 启动时被写一次。板子换地址后，
除了重跑 `start.sh` 没有自动路径。

### 4.4 【源码确认】视觉进程不随 `camera.txt` 更新

`vision/src/main.py:1135` 的 `--source` 是进程级常量；`MjpegHttpReader._reconnect()`
（`camera.py`）重连的是**同一个 URL**。`run-vision.sh` 在 `main.py` 退出后重启它，
但重启时传给 `main.py` 的 `$SOURCE` 仍是 `run-vision.sh` 启动时的那个参数（`run-vision.sh:30`）。

所以：板子换地址 → 流断 → `main.py` 重连旧地址成功率为 0 → 20 秒后不退出（P0014 的修复是"继续等"）
→ **永久停在那**，直到人工重跑 `start.sh`。

### 4.5 【源码确认】`QR` 端口与 `serve.py` 端口各自硬编码

- `qr_data.py:64`：`authority += ":8010"`（Host 没带端口时硬补 8010）
- `serve.py:101`：`DEFAULT_PORT = 8010`
- `start.sh:53`：`VISION_PORT=8010`

三处一致，但**没有单一来源**。若有人改端口，二维码会指向错误的端口（`qr_data` 不会跟随）。

### 4.6 【源码确认】`/api/qr` 的地址来自请求 Host，这一点是对的

`qr_data.navigation_url(host)` 用调用方请求的 Host，并拒绝回环/未指定地址。
板子用 beacon 学到的地址来请求它 → 二维码里的地址**正好是板子证明过可达的那个**。
这是全系统里地址处理最正确的一处，应作为设计基准保留。

---

## 5. 网络变化场景分析

图例：✅ 自动恢复｜⚠️ 部分自动 / 需重启某进程｜❌ 需人工｜❓ 证据不足

| # | 场景 | PC 侧 | 板子侧 | 结论 | 依据 |
|---|---|---|---|---|---|
1 | **PC DHCP 地址变化** | `beacon.py` 播旧地址（§4.2）→ ✗；`serve.py` 本身跟着系统走，页面用相对路径 ✅ | LED/QR/OTA 每轮重解析，且用**报文源地址** → 大概率 ✅ | ⚠️ | 源地址正确性**[推断]**，payload 与 `--to` 会错 **[源码确认]** |
2 | **ESP32 DHCP 地址变化** | `camera.txt` 不会自动更新（`camera_watch.sh` 坏，§4.3）；`BoardPoller` 重读缓存 → 仍指向旧地址 ✗；`main.py` 永久卡住 ✗ | 自身无关 | ❌ 需 `./start.sh` 重跑 | §4.3/4.4 |
3 | **PC 与板子同时换网** | 两端都不知道对方新地址 | 同上 | ❌ 需人工：先保证同网段，再 `./start.sh` | §3 |
4 | **家庭路由器 ↔ 手机热点** | 热点常隔离客户端、过滤广播 → beacon 可能完全到不了板子 | 收不到 beacon 15 秒后回落到**编译期地址**（`192.168.3.102`），在热点网段不可达 | ❌/❓ 需现场（P0014 调查里观测到过这种情况，但当时缺串口证据） | `discovery.c` `DISCOVERY_STALE_MS` |
5 | **ESP32 断电后重新上线** | 若地址不变：`main.py` 的 `MjpegHttpReader` 会自动重连 ✅；`BoardPoller` 自动恢复 ✅；若地址变了见 #2 ❌ | 重启后 `s_host` 清零，等 beacon（≤2 s）✅ | ⚠️ 取决于地址是否变 | `camera.py` `_reconnect`、`discovery.c` |
6 | **PC 服务重启** | `serve.py` 起来后 `BoardPoller` 立即重解析 ✅；页面重新加载 ✅ | LED 下一个 500 ms 拍即恢复 ✅（"文档没变化"的过期判定也在 10 s 后解除）| ✅ | `start.sh`、`led.c` |
7 | **Beacon 暂时不可用**（`beacon.py` 挂了） | 无影响 | 15 秒后回退编译期地址；若编译期地址恰好正确则**看不出来**，否则 LED/QR/OTA 全断 | ⚠️ 15 s 内无感，之后断 | `DISCOVERY_STALE_MS` |
8 | **地址缓存指向旧设备**（新设备拿到旧 IP） | `BoardPoller` 会把新设备的文档当成板子的 ✅ 正确；`start.sh find_camera` 按页面标题识别，**旧缓存若还能应答（另一台同类设备）会被误认** ❓ | — | ❓ 未构造过"两台同类设备"的场景 | `start.sh:417` |
9 | **广播被限制但单播可用** | `start.sh` 会额外发**子网广播 + 板子单播**（`beacon_targets()`），单播在客户端隔离的网络里通常也能过 | 只要收到过任意一个包即可 | ✅（依赖 `camera.txt` 里已有板子地址，否则单播目标算不出来） | `start.sh:204` |
10 | **新旧设备用过同一 IP** | 板子没有"设备身份"概念（无 MAC/序列号校验），全靠 IP 判定 | — | ❓ 未验证；`identity.firmware` 可以区分但没人校验 | `diag.h` 有 `firmware`/`ip`，仅展示 |
11 | **手机已打开导航页后 PC 地址变化** | 页面用相对路径（`/api/route`、`../out/state.json`）→ 请求发往**旧地址** → 全部失败；页面会进入"离线"分支每 2 秒重试**同一个旧地址** | — | ❌ **必然需要人工**：刷新不会好（还是旧地址），必须重新扫码/输入新地址 | `navigation.html:560`、`overview.html:152` |

### 5.1 不得混淆的两件事

- **网络物理不可达**（板子关机、热点隔离）→ 表现为超时，任何地址都对。
- **地址解析错误**（缓存指向旧地址）→ 表现为**立即**连接被拒/主机不可达。

区分方法 [源码确认]：`GET /api/diag` 的 `sections.board.reason` 里
`URLError: [Errno 64] Host is down` 与 `timed out` 是不同字符串；
`sections.board.source` 会打印**实际在问的地址**。当前生产环境正是前者
（板子关机/不在网），而不是地址解析错误——这一点在 P0015 的调查里被混淆过一次。

---

## 6. 现有可复用能力

| 能力 | 位置 | 为什么值得保留 |
|---|---|---|
**按内容识别设备** | `start.sh find_camera()`：抓 `/` 看标题 `Parking Lot Camera` | 这是全系统最正确的一条：**身份不是 IP**。应当推广，而不是新造 |
**报文源地址优先** | `discovery.c note_beacon()`、`beacon.py` 注释 | 不需要协议协商就能拿到"PC 在这个网段上的真实地址" |
**只改主机、保留端口与路径** | `urlhost.c` + `urlhost_test.c`（22 项断言） | 端口是服务配置、主机是环境，这条边界划得对 |
**过期即回退、且拒绝打旧地址** | `discovery.c` 15 s；`ota.c` 没 beacon 时返回空串不去拉 | "宁可不拉，也不打旧地址" |
**地址变化即让旧 QR 失效** | `qr_dynamic.c:218` `fail(source, "serving PC changed")` | 避免新 PC 继承旧 PC 的二维码 |
**请求 Host 生成 QR** | `qr_data.navigation_url` | 地址来源是"已经证明可达的那个" |
**每拍重解析 + 锁内缓存归属** | `diagnostics.BoardPoller`（P0015） | 已经实现了正确形态，只差别人没用它 |
**发现状态可观测** | `/api/diag`：`server.source`、`beacon.count/last_age`、`board.source` | 审计和排障的基础设施已经在了 |

---

## 7. 最小化统一地址管理设计建议

### 7.1 原则（从上面的证据里长出来的，不是先验）

1. **IP 是设备的动态属性，不是身份。** 现有代码已经在 `find_camera()` 里这么做了
   （按标题识别）；需要的是把这条原则推到所有消费方。
2. **服务路径与端口集中。** 现在 8010 出现在 3 处、8020/8021 出现在 `live_view` 默认值、
   `start.sh`、页面模板、固件 `urlhost` 测试里。
3. **同一侧共享一个有效地址来源。** PC 侧已有 `board_address()`；`_find_board()` 是它的重复实现。
4. **地址变化后所有消费方自动重解析。** `BoardPoller` 已做到；`OverviewSources` 和 `main.py` 没有。
5. **发现 / 可达 / 业务恢复分别确认。** `/api/diag` 已经能表达；建议把它作为唯一判据。
6. **缓存失效 ≠ 设备离线。** 现有 `board_address()` 返回 `(url, source)` 已经区分了
   "来自缓存" 与 "编译期默认值"，但**默认值被当成了地址**，应当标注为"候选"。
7. **默认地址只能是候选。** 现在 `run.sh`、`label_server`、7 个 bench 工具的默认值
   没有任何提示。

### 7.2 建议的最小改动集（本轮不实施）

| # | 改动 | 规模 | 解决 |
|---|---|---|---|
**A** | 删掉 `_find_board()`，`OverviewSources` 改用 `_board_address()` 并在每拍重解析（或直接复用 `BoardPoller` 已有的地址） | ~15 行 | §4.1 |
**B** | `beacon.py` 每次广播前重算 `local_address()` 与 payload（顺带按当前网段重算子网广播地址） | ~10 行 | §4.2 |
**C** | `camera_watch.sh` 的 `ROOT`/`PY` 改为从脚本位置推导（与 `run.sh`、`run-vision.sh` 同样的写法），并由 `start.sh` 作为可选服务管理 | ~10 行 | §4.3 |
**D** | `run-vision.sh` 在每次重启 `main.py` 前重读 `run/camera.txt`（而不是沿用启动参数） | ~5 行 | §4.4 |
**E** | 端口常量集中：`start.sh` 的值导出为环境变量，`serve.py`/`qr_data.py`/`live_view` 从环境读，缺省保持现值 | ~10 行 | §4.5 |
**F** | 所有"默认地址"在启动日志与 `/api/diag` 里标注为 `candidate`（未验证），而不是当成 `observed` | ~10 行 | §7.1-6/7 |

**不建议做**（在本轮证据下）：

- **双向 Beacon（板子回 ACK）**：能解决"PC 不知道板子收没收到"，但 §4.2 的问题根源是
  **PC 自己的地址只在启动时算一次**，加 ACK 不解决它。先做 B。
- **mDNS**：需要在固件里加组件（flash 成本）、且热点/访客网络同样常过滤组播，
  并不比现有广播更有优势。现有 `discovery.c` 的注释已经论证过这一点。
- **新的地址管理模块**：现有 `board_address()` + `BoardPoller` 已经是正确形态，
  缺的是"所有人都用它"。新增模块会把重复实现的数目从 2 变成 3。

### 7.3 手机浏览器的恢复边界（必须明说）

页面的地址就是**浏览器地址栏里的那个**。PC 换地址后：

- 已打开的页面：相对路径请求发往旧地址，**全部失败**，页面进入离线重试（每 2 秒，同一地址）。
  **刷新不会恢复**——刷新仍打到旧地址。
- 恢复方式只有一个：**重新拿到新地址**（重新扫面板上的二维码，或手工输入）。
- 二维码本身会跟着变（`/api/qr` 用板子的 Host；板子用 beacon 的源地址），
  所以**面板上的码是对的**，只是已经打开的那个 tab 不会自己变。

建议（下一轮可做，非本轮）：页面在连续失败 N 次后，显示"本页地址可能已经失效"并提示重新扫码；
不要假装能自动恢复。

---

## 8. 后续实施范围与验收建议

### 8.1 建议分两批

**批 1（A+B+C+D，纯修复，无新概念）**

验收：

- 换 PC 地址：`beacon.py` 日志里的 host 在 **≤1 个广播周期**内变成新地址；
  `curl /api/diag` 的 `beacon.last_from` 与板子 `server.host` 一致。
- 换板子地址：`OverviewSources` 的地磁/RFID 在 **≤2 个轮询周期**内恢复；
  `main.py` 不需要人工重启（依赖 D）。
- `camera_watch.sh` 在任意检出路径下都能工作（用 `mktemp` 目录跑一次即可验证）。

**批 2（E+F）**

验收：

- 改端口只改一处，`/api/qr` 生成的 URL 随之变化（现在不会）。
- 所有回退地址在 `/api/diag` 与启动日志里可见 `candidate` 标记。

### 8.2 场景验收（对应 §5）

| 场景 | 判据 |
|---|---|
PC 换地址 | 板子 LED/QR 在 ≤3 秒恢复；`/api/diag` `beacon.count` 持续增长且 `server.source=beacon` |
板子换地址 | 诊断页 `board.source` 变成新地址；总览页地磁/ RFID 自动恢复 |
两端同换 | 需要人工 `./start.sh`，但**之后**不需要再动 |
Beacon 停 | 15 秒后 `server.source` 变 `config`，其它状态如实降级 |
手机页面 | 明确告知需要重新扫码（不改代码也要写进文档） |

### 8.3 待现场验证（本轮无法定论）

1. 手机热点是否转发 UDP 广播到客户端 —— 决定 §5.4 与 §5.9 的真实边界。
2. 板子的 `s_host` 是否真的能在报文源地址变化后立刻跟随（源码是对的，但没有现场日志）。
3. 两台同类设备先后使用同一 IP 时，`find_camera()` 会不会认错（§5.8）。
4. `/Users/lancy` 路径是否还存在于原开发机 —— 若存在，说明这是从别处搬过来的脚本。

---

## 9. 附：本轮审计方法与可复现命令

```bash
# 地址字面量分布（排除 build/）
grep -rhoE '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' --include=*.py --include=*.c --include=*.h \
  --include=*.sh --include=*.md --include=*.html --include=*.js --include=*.projbuild \
  --include=sdkconfig . | sort | uniq -c | sort -rn

# camera.txt 的写者与读者
grep -rn "camera.txt" --include=*.py --include=*.sh .

# 固件里每个 URL 是否走发现
grep -rn "discovery_url\|CONFIG_.*_URL" firmware/esp32-s3-cam/main/*.c

# 谁在运行期重解析 / 谁只解析一次（人工核对，见 §2 矩阵）
```

三个"解析一次"的实现：`OverviewSources.__init__`（`serve.py:831`）、
`beacon.py:80`、`start.sh beacon_targets()`（每次 `start` 一次）。
一个"每拍解析"的实现：`diagnostics.BoardPoller`（P0015 引入）。
固件侧全部按轮询解析。

---

**本轮无代码改动。** 审计结论全部来自源码与已提交的实测记录；
[推断] 与 [待现场] 已逐条标注，没有把它们写成已证实。
