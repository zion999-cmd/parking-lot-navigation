# P0015 · 运行时可观测性与故障诊断

实现提交见文末。本文档是设计与数据契约，代码里的注释负责解释"为什么这样做"，
这里负责回答"它由什么组成、每个字段能证明什么"。

> **第二轮整改（如实记录）**：第一版有几个"数据不真实"的缺陷，评审指出了，本版修掉并
> 补了生产者级回归测试。逐条见 §10「第一版缺陷与整改证据」。

---

## 1. 它要回答的问题，和它刻意不回答的问题

系统要能回答这十二个问题，而且**每一条的答案都必须能追到实际观测**：

| # | 问题 | 由谁回答 | 字段 |
|---|---|---|---|
1 | 当前连的是哪块设备？ | 板子自己 | `identity.ip` / `identity.firmware` |
2 | 当前视频源是什么？ | PC | `pc.input.source_configured` 与 `source_effective` |
3 | 相机是否持续产生新帧？ | 板子 | `camera.fps` / `camera.frames_sent` |
4 | PC 是否持续获得新帧？ | PC | `pc.input.last_frame_age_s` |
5 | 视觉识别是否正常运行？ | PC | `pc.analysis.*` |
6 | 状态文档是否持续发布？ | PC | `publish.state_document_age_s` / `write_ok` |
7 | ESP32 是否成功拉取并解析？ | 板子 | `led.last_fetch` / `last_fetch_ok_age_ms` / `last_parse_ok_age_ms` |
8 | 灯带输出是什么、由什么决定？ | 板子 | `led.mode` + `led.blank_reason` |
9 | 道闸处于什么状态？ | 板子 | `gate.state` / `gate.switch` |
10 | RFID 与地磁是否正常采集？ | 板子 | `rfid.state` / `mag.state` + `errors` |
11 | Beacon 是否被板子收到？ | **板子** | `beacon.count` / `last_age_ms` |
12 | 异常后系统是否真的恢复？ | 诊断事件 | `events` 里的 `stalled → frames` |

**它刻意不回答的**：

- ✗ 灯珠是否真的在发光。WS2812 是单向协议，没有回读，也没有装光电或摄像头校验。
  `led.output.physically_verified` 永远是 `false`，页面写"未验证"。
- ✗ 道闸机械臂的真实位置。舵机开环，只有指令脉宽。`arm_position.confirmed` 永远是 `false`。
- ✗ 一个全局的"系统正常"布尔值。见 §3。

---

## 2. 三个数据契约

### 2.1 `out/runtime_diag.json` —— PC 侧运行时（`p0015.runtime/1`）

由 `main.py` 写，**最多每 0.5 秒一次**（按时间节流，不是按帧）。**新增文件，不改任何现有契约。**

```json
{
  "schema": "p0015.runtime/1",
  "published_at": 1796800000,
  "process":  {"pid": 4242, "uptime_s": 1234.5},
  "input":    {"source_configured": "...", "source_effective": "...", "backend": "mjpeg-http",
               "connected": true, "connected_since": 1796800000, "connected_for_s": 1234.5,
               "last_frame_at": 1796799999, "last_frame_age_s": 0.2, "first_frame_at": 1796798000,
               "frames_received": 15230, "frames_skipped": 3, "decode_failures": 0,
               "connect_attempts": 4, "reconnects": 3, "reconnect_failures": 1,
               "last_reconnect_ok": true, "last_reconnect_age_s": 30.0,
               "last_disconnect_reason": "", "receive_fps": 27.5, "last_error": ""},
  "analysis": {"iterations": 15250, "new_frames": 15200, "cached_frames": 50,
               "frames_analyzed": 15200, "last_analyzed_age_s": 0.3,
               "last_new_frame_age_s": 0.3, "analyze_fps": 26.9, "loop_fps": 27.0},
  "publish":            {"ok": true, "error": "", "attempts": 900, "failures": 0,
                         "last_success_at": 1796800000, "last_success_age_s": 0.1},
  "diagnostics_write":  {"ok": true, "error": "", "attempts": 900, "failures": 0,
                         "last_success_at": 1796800000, "last_success_age_s": 0.1}
}
```

关键区分：

- **`source_configured` ≠ `source_effective`** —— 前者是 `--source` 说了什么，后者是实际连上的。
- **`connected` 来自 socket 生命周期**（`camera.py` 的 `StreamStats`），**不是**由"有没有收到过帧"推断。
  推断在两头都会错：开了连接但没供帧会显示成"未连接"，供过一帧然后卡住会显示成"已连接"——
  后者才是这里真正会遇到的故障。
- **`connected` 与 `last_frame_age_s` 是两件事**（S2）。
- **`reconnects` 是累计尝试次数，"现在是否在重连"看 `last_reconnect_ok` + `reconnect_failures`。**
  第一版用 `reconnects > 0` 判断，结果开机后永久显示"正在重连"。
- **`analysis` 有三个计数**：`iterations`（主循环跑了多少圈）、`new_frames`（真正拿到新帧）、
  `cached_frames`（拿不到新帧、重算上一张）。**只有 `new_frames` 推进 `last_analyzed_at`**：
  一个在原地空转的循环不是"在分析"。
- **"从未发生"一律是 `null`**：`last_frame_age_s`、`connected_for_s`、`last_reconnect_ok`、`last_success_age_s`。
- **`publish` 与 `diagnostics_write` 是两件事**：前者是 `parking_state.json`（业务契约）的写入结果，
  后者是 `runtime_diag.json`（诊断）的写入结果。第一版共用一个 `publish_ok`，于是"诊断文件写成功"
  把"业务文件写失败"覆盖掉了——页面报告发布健康，而导航页读的是过期文件。
  两者都有 `ok / attempts / failures / last_success_age_s`，且 **`ok` 初值是 `null`**（未尝试 ≠ 成功）。
- **首帧到达前也会发布**：`connected, 但还没有帧` 正是最需要知道的事实。

### 2.2 `out/events.json` —— 状态转换（`p0015.events/1`）

```json
{"schema": "p0015.events/1", "generated_at": 1796800000, "limit": 200,
 "events": [{"at": 1796799980, "source": "video", "from": "frames", "to": "stalled",
             "reason": "no frames for 2.1s"}],
 "write_failures": 0}
```

- **只记转换，不记状态。** 同一个值重复出现不写；所以文件随**故障次数**增长，不随秒数增长。
- **有界**：保留最新 200 条（实测 5000 次转换后文件 27 KB）。
- **恢复是观测，不是等待。** `to: "frames"` 只会在真的解码到一帧之后出现。
- 受监控的源白名单在 `events.WATCHED`；不在白名单里的名字会**抛错**，避免拼错名字导致静默失效。

### 2.3 板子 `GET /api/diag` ——（`p0015.diag/1`）

只读。**不取相机帧、不拉状态文档、不动舵机、不发网络请求、不调用 `/api/camera-diag`**
（那个探针会做多次 SCCB 寄存器读，适合一次性检查，不适合页面轮询）。

```json
{"schema":"p0015.diag/1","source":"board",
 "identity":{"firmware":"0.2.88","ip":"...","wifi":"connected","rssi_dbm":-38,"uptime_ms":549000},
 "server":  {"host":"192.168.3.102","configured":"...","source":"beacon","certainty":"known"},
 "beacon":  {"count":412,"last_age_ms":900,"last_from":"192.168.3.102",
             "last_changed_age_ms":55000,"certainty":"known"},
 "camera":  {"fps":27.8,"frames_sent":15230,"clients":1,
             "vsync":{"rising":15230,"falling":15230,"intervals":15229,
                      "avg_us":35900,"min_us":33000,"max_us":41000,"certainty":"known"}},
 "led":     {"status":"ok","url":"...","route_url":"...",
             "pipeline":{"http":"ok","json":"ok","spots":"ok","fresh":"ok"},
             "http_code":200,
             "route":{"http":"ok","parsed":"ok"},
             "last_attempt_age_ms":120,"last_http_ok_age_ms":120,
             "last_json_ok_age_ms":120,"last_spots_ok_age_ms":120,
             "doc_ts_changed_age_ms":400,"document_ts":1796800000,
             "document_age_ms":null,"document_age_reason":"the board's clock and the PC's are not synchronised; use doc_ts_changed_age_ms",
             "mode":"business","blank_reason":"",
             "bays":{"known":48,"empty":46,"occupied":2,"unknown":0,"navigation":0},
             "rmt":{"ok":1,"failures":0},
             "output":{"computed":"business","physically_verified":false,"reason":"..."}},
 "gate":    {"state":"open","switch":{"level":true,"debounced":true},"hold_age_ms":4500,
             "servo_us":1900,"arm_position":{"commanded_us":1900,"confirmed":false,
                                            "certainty":"inferred"}},
 "rfid":    {"state":"tag-present","current":"ok","stale_after_ms":1600,
             "last_round":"ok","last_round_ok":true,
             "last_round_age_ms":240,"tags":1,"history":{"polls":8123,"errors":2}},
 "mag":     {"state":"ok","channels":4,"ok_channels":4,"stale_channels":0,
             "failing_channels":0,"last_ok_age_ms":180,
             "channels_detail":[
               {"channel":0,"state":"ok","ok":true,"reads":22000,"errors":0,"last_ok_age_ms":150},
               {"channel":1,"state":"stale","ok":false,"reads":21003,"errors":0,"last_ok_age_ms":4200}],
             "history":{"reads":90012,"errors":3}}}
```

**读者的"当前"与"历史"必须分开**：`rfid.current` 是 `ok/stale/error/never`，
`stale_after_ms` 把判据也报出来（三个轮询周期 + 1 秒，来自 `CONFIG_RFID_POLL_MS`）；
累计 `history` 只是历史。轮询停了就报 `stale`，**不会长期顶着 `no-tag`**——
"读写器停了"和"场地里没有标签"是两件事。地磁同理，只是粒度是逐通道：
一个通道坏了不该被另外三个健康通道盖住，全部过期也不该报 `ok`。

**"未测量"与"测得为零"必须不同**：能缺的字段一律 `null` + `certainty: "unknown"` + `reason`；
`pipeline` 里的阶段用 `"not-reached"` 表示前一步就失败了，**不等于** `"failed"`。

**时钟规则（硬性）**：板子只报自己的单调年龄，**不把 PC 的 `timestamp` 与自己的时钟相减**。
`document_ts` 是原始值，`doc_ts_changed_age_ms` 是"我们这边的单调时钟看到它最后一次变化的年龄"，
两者都不依赖跨设备同步。`document_age_ms` 永远是 `null` 并附原因。

### 2.4 `GET /api/diag`（PC 聚合，`p0015.diag/1`）

```json
{"schema":"p0015.diag/1","generated_at":1796800000,
 "sections":{
   "pc":         {"certainty":"observed","source":".../runtime_diag.json","age_s":0.4,
                  "process":{...},"input":{...},"analysis":{...}},
   "perception": {"certainty":"observed","age_s":0.4,"counts":{"EMPTY":46,"OCCUPIED":2,"UNKNOWN":0},
                  "all_unknown_reason":"","vehicle":{...}},
   "publish":    {"certainty":"observed","state_document_age_s":0.4,"map_present":true,
                  "route_present":true,"route_target":"B3","write_ok":true,"write_failures":0},
   "board":      {"certainty":"observed","source":"http://.../api/diag","age_s":0.3,"data":{...}},
   "events":     {"certainty":"observed","state":{...},"recent":[...],"count":6}},
 "notes":[...]}
```

---

## 3. 三条硬规则（代码强制，不是文档约定）

### 3.1 没有全局布尔

`build()` 出来的是**分区**，不是 `{"ok": true}`。测试 `test_S1_every_section_is_present_and_scoped`
断言文档里不出现 `ok` / `online` 这类全局字段。

原因很具体：这个场地真实发生过的四种故障，在布尔值上完全一样 —

```
帧到了但相机卡住         → 输入停、发布继续
视觉正常但全场 UNKNOWN   → 发布健康、答案是空
链路全好但灯带拉不到     → 故障在板子侧
板子离线                → 板子侧一无所知
```

### 3.2 缓存的板子读数不得当作实时

板子不可达时，`board` 分区变成 `certainty: "unknown"`，**且不带 `data` 字段**。
旧读数被丢弃，不是"继续显示但标灰"——后者是最有说服力的错误。

测试：`test_S4_unreachable_board_is_unknown_and_carries_no_data`、
`test_S10_board_failure_after_success_reports_failure_not_the_old_values`。

### 3.3 只有一个 board 契约算数

HTTP 200 加任意 JSON 不是诊断。文档必须带 `schema: p0015.diag/1`、`source: board` 和八个分区对象，
否则分区标记为 `invalid` 且**不携带 data**。捕获门、错地址、版本不匹配都会落进这一类。

### 3.4 一个分区坏掉不能拖垮其他分区

每个分区各自在 guard 里构建。时间戳类型错、字段类型错，都是那个分区的问题——
`section_errors` 会记下来，页面照样打开。

### 3.5 年龄在原地算

- 板子的计数器：板子用**自己的单调时钟**（`esp_timer_get_time()`）算年龄，PC 原样透传。
- PC 的文件：用 PC 的 `now - published_at`。
- **两边从不互相减。** 板子时钟与 PC 时钟没有同步，做差没有意义。

---

## 4. 请求预算

| 谁 | 频率 | 为什么 |
|---|---|---|
**后台采集线程（`BoardPoller.start()`）** | 0.5 秒一拍，实际请求受 1 秒预算限制 | 见下 |
浏览器读诊断 | **0 次额外请求**（只读快照，且在锁内解析地址） | 页面刷新不能消耗采集预算 |
`main.py` 写 runtime_diag | ≤ 2 次/秒 | 与状态文档同一套节流思路 |
`main.py` 写 events | 只在转换时 | 稳态下不写 |
`GET /api/diag`（PC 聚合） | 页面 2 秒一次 | 与文档能变化的速率一致 |
板子 `GET /api/diag` | **≤ 1 次/秒，且缓存共享** | 板子只有一个帧队列；页面开着手机不能变成负载 |
`POST /api/bench` | 页面**从不**调用 | 它固定占用相机 20 秒 |

**采集是服务的一部分，不是请求的一部分。** 第一版只在有 HTTP 请求时去问板子，于是"历史"只存在于
有人看着的时候：凌晨两点的故障不留痕迹，事后再打开页面看到的是一个从未出过问题的系统。
现在 `serve()` 启动时 `BoardPoller.start()` 起一个守护线程，按自己的节拍采集；
HTTP 读者走 `peek()`，**只读快照、不发请求**。服务关闭时 `server_close()` 会先 `stop()` 采集线程。

`BoardPoller` 的缓存是单飞的：锁**罩住整个请求与地址解析**，第二个调用者等第一个拿回结果再复用，
所以"每秒最多一次"在两个手机同时打开页面时依然成立。地址解析也放进同一把锁——否则一次地址切换
可能落在请求中间，把旧设备的文档记成新设备的读数。**成功和失败共用同一个预算**；
预算用 `time.monotonic()`：它是限速，不是时间戳，不能被系统对时拨走。

地址：显式传入的地址固定；否则每次重新解析（`run/camera.txt` 这一套既有发现机制），
地址一变就丢弃缓存。

**地址每次请求重新解析**（复用 `run/camera.txt` 这一套既有发现机制），
地址一变就丢弃缓存：新设备不能继承旧设备的观测。

---

## 5. 每个状态能证明什么

页面用三个徽标，含义固定：

| 徽标 | 含义 | 什么时候用 |
|---|---|---|
**实测** `observed` | 这次请求读到的，或计数器在本进程/本设备内维护的 | 文件时间戳、板子计数器 |
**推断** `inferred` | 由别的观测推出来的 | 舵机位置（由脉宽推）、无 beacon 时的服务地址 |
**过期** `stale` | 读到了，但太旧，不能当作"现在" | 运行时文档 >5 秒、状态文档 >5 秒、板子回答 >3 秒 |
**不符合契约** `invalid` | 有东西回答了，但不是我们要的文档 | 200 + 非契约 JSON、地址指错设备 |
**历史** `historical` | 留着做参考，**明确不是现在的证据** | 过期分区里的数字 |
**未知** `unknown` | 没读到，或来源没在运行 | 板子不可达、探针没编进固件 |

页面把未知**渲染成灰色 + 原因**，不渲染成 `0`、`—` 或绿色。
**只有 `observed` 允许驱动结论**：页面里的"故障传导链"逐条检查 `certainty === "observed"`，
不是当前的证据会单独列在"未参与推断"里，而不是被悄悄用上。

---

## 6. 故障注入结果（S1–S10，按层级分开报告）

评审要求「不得混用验收层级」，所以结果分四类，各自标明证据来源。

### 6.1 契约与格式测试（主机，无硬件）

| 内容 | 位置 | 结果 |
|---|---|---|
板子文档能被 `json.loads` 解析 | `tools/tests/diag_document_test.py` | ✅ |
八个分区齐全、schema/source 正确 | 同上 | ✅ |
LED pipeline 四阶段、route 两阶段分开 | 同上 | ✅ |
`document_age_ms` 恒为 null 且有原因 | 同上 | ✅ |
`avg_us` 落在 min/max 之间 | 同上 | ✅ |
RFID/地磁"当前"与"历史"分开 | 同上 | ✅ |
RMT 从未发送 ≠ 发送成功 | 同上 | ✅ |
格式化器缓冲截断可检测、转义正确 | `tools/tests/diag_json_test.c` | ✅ 30 项 |

⚠️ **第一版只做括号平衡检查，漏掉了一个真实的 JSON 语法错误**（LED 与 gate 之间少一个逗号）。
上面这条 `json.loads` 检查是为此加的。

### 6.2 生产者故障注入（主机，驱动真实代码）

| 场景 | 证据 | 结果 |
|---|---|---|
**S2** 连接在、无新帧 | `camera` + `runtime_diag`：`connected=true` 同时 `last_frame_age_s=9.99`；`iterations 945 / new_frames 465 / cached 480` | ✅ |
**S2'** 首连失败、从未收到帧 | `camera.MjpegHttpReader` 抛错 + `StreamStats.age_of_last_frame() is None` | ✅ |
**S3** 发布停止 | `write_ok=false` + 旧文档显旧；分区 `stale` 时 `write_ok=None`（不冒充正常） | ✅ |
**S5** 全 UNKNOWN | `certainty=observed` + `all_unknown_reason`；`historical` 不参与传导链 | ✅ |
**S9** 恢复 | 只有真的解码到新帧才 `stalled → frames`；等时间不产生事件 | ✅ |
**S10** 分区隔离 | 一个分区抛错 → `section_errors` 记录，其余照常 | ✅ |
LED 逐阶段 | `tools/tests/led_diag_state_test.c`：HTTP 失败 → json `not-reached`；JSON 失败 → spots `not-reached`；json 失败不改 http 的成功时间；RMT 失败不被成功覆盖；全 UNKNOWN + 目标黄灯 → `business` | ✅ 40 项 |
年龄反例 | 缺失/空串/非数字/0/负数/未来/布尔/列表/字典 → 全部 `None` | ✅ |

**后台采集（本轮新增）**

| 场景 | 证据 | 结果 |
|---|---|---|
不访问任何页面/接口 | 采集线程 2.5 秒内发出请求并写出 `events_board.json` | ✅ |
读者不增加请求 | 5 次 `/api/diag` 前后 `board.requests` 差值 0 | ✅ |
服务关闭 | `server_close()` 后 `poller.running == False`，之后 1.2 秒内无新请求 | ✅ |

### 6.3 真实 HTTP 集成（本机 socket，真实服务器）

| 场景 | 结果 |
|---|---|
**S1** 正常 | 五分区 `observed`，各带来源/年龄/确定性 | ✅ |
**S4** 板子不可达 | `unknown` 且**无 `data`** | ✅ |
**S6** Beacon | 计数/来源来自板子；`count=0` 是合法答案 | ✅ |
**S7/S8** 读者 | 四态 RFID、逐通道地磁 | ✅（固件分类 + 页面渲染） |
**S10** 并发 | 5 个客户端同时请求 → **board 请求 1 次** | ✅ |
**S10** 板子失败不影响页面 | `/api/diag` 200 + 页面 200 | ✅ |
板子 200 但非契约 | 5 种伪造响应全部 `invalid` 且不带 data | ✅ |
成功→失败 | 直接报 `unknown`，不留旧值 | ✅ |
失败→恢复 | 一次成功回答即恢复 | ✅ |
运行中换地址 | 新地址的固件版本可见，旧地址读数不继承 | ✅ |
事件不依赖浏览器 | 服务端观测 → 写 `events_board.json` → 下次请求可见 | ✅ |
事件写入后可被读到 | `MergedEvents` 每次重读，新事件立刻出现 | ✅ |

固件 fixture 是**用固件自己的格式化器**生成的（`tools/tests/diag_fixture.c` → `diag_json.c`），
不是手写的 JSON。

### 6.4 真实固件与硬件验证

| 项目 | 状态 |
|---|---|
固件 0.2.89 编译 | ✅ `0x15c240` 字节，应用分区剩余 65% |
固件 0.2.89 发布到 OTA 服务器 | ✅ `sha256 37a5148cc57476b3f248604578f3f217577eca1359eaaf6c85d2b5ee8bc25b15` |
固件 0.2.89 刷入板子 | ❌ **HARDWARE BLOCKED** —— 板子不可达（`ping` 100% 丢包，ARP `incomplete`）|
板子 `/api/diag`、`/api/camera-diag` 真实 200 | ❌ 同上，**未验证** |
ESP32 内存占用前后对比 | ❌ 需要板子串口 |
LED 两条全黑链路哪条成立 | ❌ 需要串口 `led=` 与 PC `reason` 时间对齐 |
`POST /api/bench` 对视觉帧率的影响 | ❌ 需要板子 |

**不得把 6.1–6.3 当作 6.4 通过。** 板子侧的每一个字段目前都只在主机上验证过。

## 7. 性能对比

**合成源（固定 15 fps，无相机、无板子），交替 3 轮 × 16 秒：**

| | 主循环中位 | 接收中位 |
|---|---|---|
不开诊断 | 14.9 fps | 14.1 fps |
开诊断 | 14.5 fps | 14.1 fps |

- 主循环差异在噪声范围内；**接收帧率完全相同** —— 诊断没有引入新的流消费者。
- 磁盘：`runtime_diag.json` 763 字节，`events.json` 495 字节（稳态不写）；
  5000 次转换后 27 KB，保留 200 条。
- 板子 `GET /api/diag`：一次 snprintf + 一次 4 KB 静态缓冲，**不取帧、不发网络请求**。
- 事件文件现在是两个（一写者一个），每个上限 200 条，所以磁盘上限翻倍：
  两个最坏情况 200 条 × ~140 字节 ≈ 56 KB。

⚠️ **未实测**：ESP32 侧内存与相机帧率影响的**真机**对比 —— 板子不可达，见 §6.4。

## 8. P0014 遗留事项（本轮已收口）

| 事项 | 处理 |
|---|---|
PC API 完整性检查静默忽略新常量 | 改为从 `serve.py` 源码中发现 `*_PATH`，遇到未解析的路径常量**直接失败** |
`p0014-field-investigation.md` §6 把 LED 全黑路径 A 写成已证实 | 回查后确认 §6 是"对之前结论的更正"表；§2.1 已分列 PC 侧证据/灯带侧证据，本次再次核对措辞 |
控制台纳入新页面与新接口 | `/web/diagnostics.html` 与 `/api/diag` 已进控制台；`/api/camera-diag` 从"死代码"改为"已接上" |

---

## 9. 未验证（必须标明，不得当作通过）

| 项目 | 状态 | 原因 |
|---|---|---|
固件 0.2.88 编译 + 发布 | ✅ 完成 | sha256 `9fd8dc57…`，1425040 字节 |
固件 0.2.88 刷入板子 | ❌ **HARDWARE BLOCKED** | 板子不可达（`ping` 100% 丢包、ARP `incomplete`）|
板子 `/api/diag`、`/api/camera-diag` 真实 200 | ❌ 未验证 | 同上 |
ESP32 内存占用前后对比 | ❌ 未测 | 需要板子串口 |
`POST /api/bench` 对视觉帧率的影响 | ❌ 未测 | 需要板子 |
LED 两条全黑链路哪条成立 | ❌ 仍未证实 | 需要串口 `led=` 与 PC 侧 `reason` 时间对齐 |

**截图说明**：`docs/p0015/diag-normal.jpg`、`diag-fault.jpg`、`diag-recovered.jpg`
渲染的是**合成板子夹具**（值虚构，**结构由固件自己的格式化器生成**）；
`diag-board-offline.jpg` 是生产环境真实状态（板子确实离线，状态文档已过期）。

## 10. 第一版缺陷与整改证据

评审指出的每一条，以及对应的、**在旧实现上会失败的**回归测试。

| # | 缺陷 | 整改 | 会失败的测试 |
|---|---|---|---|
1 | `connected` 由 `last_frame_at > 0` 推断 | `StreamStats.connected` 由 socket 生命周期维护 | `test_camera_reports_connected_before_any_frame` |
2 | 累计 `reconnects > 0` 就永久判定"正在重连" | `last_reconnect_ok` + `reconnect_failures` | `test_reconnects_being_non_zero_does_not_mean_reconnecting_now` |
3 | 缓存帧重算也算"分析"，刷新分析时间 | `note_iteration(is_new_frame)`；只有新帧推进时间 | `test_a_cached_pass_does_not_advance_the_analysis_time` |
4 | 板子地址只在启动时解析一次 | 每次请求重新解析 + 地址变化丢弃缓存 | `test_the_address_is_resolved_every_time_and_a_change_discards_the_cache` |
5 | 失败后立即重试 | 成功/失败共用单调时间预算 | `test_the_budget_covers_success_and_failure_alike` |
6 | 任意 JSON 被当成板子诊断 | `validate_board_document()`，六项契约检查 | `test_an_http_200_that_is_not_the_contract_is_rejected` |
7 | `serve.py` 只读一次 `events.json` | `MergedEvents` 每次重读；一写者一文件 | `test_the_reader_sees_events_written_after_it_started` |
8 | 拉取成功与解析成功共用时间戳 | HTTP/JSON/spots/新鲜度各自记录 | `led_diag_state_test.c`（"last_json_ok 未推进"）|
9 | JSON/spots 失败时保留旧输出模式 | 失败分支一律 `led_diag_output(MODE_STALE, …)` | 同上（json 失败 → 模式随帧） |
10 | RMT 失败被外层 `transmit_ok = true` 覆盖 | `led_diag_rmt()` 在 `led_show()` 里记录，调用方不再写 | 同上（失败不被成功覆盖） |
11 | 从未发送默认"成功" | `rmt_ok` 初值 -1，格式化器输出 `null` | 同上 + `diag_document_test.py` |
12 | 全 UNKNOWN 但有导航目标时误报全黑 | 目标像素计入 `navigation`，`lit = empty+occupied+navigation` | 同上（"one target pixel means not dark"）|
13 | 跨设备减时钟当数据年龄 | `document_age_ms` 恒 null + 原因；改为 `doc_ts_changed_age_ms` | `diag_document_test.py`（三份文档都检查）|
14 | 过期运行时文件仍报"发布正常" | 过期时 `write_ok = None`，分区 `stale` | `test_a_broken_timestamp_in_the_runtime_document_is_not_a_current_reading` |
15 | `age=None` 格式化异常 | `_age()` 对 9 类非法输入返回 None（含未来时间） | `test_age_is_null_for_every_impossible_timestamp` |
16 | 单分区异常拖垮整页 | 每分区独立 guard + `section_errors` | `test_a_section_that_fails_does_not_take_the_others_down` |
17 | RFID 用累计错误比例代表当前健康 | 最近一轮结果 + 年龄；累计标注 history | `diag_document_test.py`（last_round / history）|
18 | 地磁无逐通道状态 | `mag_diag_channels()` + `ok/failing/last_ok_age_ms` | 同上 |
19 | VSYNC 平均值被标成 max，未知 min 伪装成 0 | `avg_us/min_us/max_us` 三个数，未测为 null | `diag_document_test.py`（avg 落在 min..max）|
20 | 板子文档有 JSON 语法错误却通过测试 | 新增 `diag_document_test.py` 做 `json.loads` | 该文件本身（旧实现必失败）|
21 | 页面把历史/累计/未知当当前正常 | `isCurrent()` 门禁；`historical`/`stale`/`invalid` 独立徽标；传导链只用 `observed` | 页面断言 + CDP 检查 |
22 | P0014 调查报告 §6 把路径 A 写成已证实 | 已改写为"仍未证实，需串口证据"（`git diff` 可见） | 人工复核 |

### 第二轮（最终接线收口）

| # | 缺陷 | 整改 | 会失败的测试 |
|---|---|---|---|
23 | 板子诊断只由 HTTP 请求驱动，没人看就没有历史 | `BoardPoller.start()` 在 `serve()` 里起守护线程；读者用 `peek()`，零请求 | `test_the_collector_runs_with_no_client_at_all`、`test_reading_the_diagnostics_adds_no_board_request` |
24 | 采集线程不随服务结束 | `server_close()` 先 `poller.stop()` 再关闭 | `test_the_collector_stops_with_the_server` |
25 | 地址解析在锁外，切换可能与请求交错 | 解析放进锁内，`_requested_host` 与当前地址不符即丢弃 | `test_the_address_changes_while_the_server_is_running` |
26 | `_observation()` 读已删除的 `led.last_fetch`，LED 事件永远不产生 | 读 `led.pipeline` 四阶段，取第一个失败阶段 | `test_the_led_fetch_event_names_the_stage_that_failed` |
27 | LED 输出模式被压缩成统一的 "dark" | `WATCHED["led_mode"]` 保存四个模式 | `test_the_led_mode_states_stay_distinguishable` |
28 | Beacon 事件只看 `count` 非零，历史包也算"在用" | 按板子**实际生效的 server.source** 判定 heard/fallback/silent | `test_the_beacon_event_follows_the_effective_address_not_the_count` |
29 | 板子无回答时仍会尝试生成 LED/Beacon 事件（可能造出假恢复） | 观测为空时只记 `board_link` | `test_an_unreachable_board_produces_no_led_or_beacon_events` |
30 | 地磁逐通道数据算了但没进文档 | `mag_ch[]` 进 snapshot、JSON、页面表格 | `diag_document_test.py`（channels_detail 6 字段 × 4） |
31 | 地磁聚合漏掉 `stale`，全过期时报 `ok` | 逐通道计数 ok/stale/failing，全过期报 `stale` | 同上（`stale_channels`） |
32 | RFID 轮询停了仍长期报 `no-tag` | `current = ok/stale/error/never`，阈值来自轮询周期 | `diag_document_test.py`（`current` + `stale_after_ms`） |
33 | 诊断文件写成功覆盖了业务文件写失败 | `_WriteRecord` 两条独立记录 | `test_a_successful_diagnostic_write_does_not_clear_a_business_write_failure` |
34 | 未尝试写入就报成功 | `ok` 初值为 `None` | `test_an_untried_write_is_not_reported_as_success` |
35 | 诊断写失败时每帧重试 | 节流在尝试前扣掉 | `test_a_failed_diagnostic_write_is_throttled_too` |
36 | 首帧到达前不发布诊断 | `frame is None` 分支也写 | `test_the_runtime_document_exists_before_the_first_frame` |
37 | `_age()` 接受 NaN/Infinity | `math.isfinite` 门禁 | `test_age_rejects_non_finite_values` |
38 | 测试用手写 JSON 驱动消费者，与被测契约脱节 | 测试现场编译固件格式化器生成文档 | `test_diagnostics_truth.py` 的模块级 fixture |

### 第三轮（三处生产接线错误）

| # | 缺陷 | 整改 | 会失败的测试 |
|---|---|---|---|
39 | `note_state_write()` 每帧调用，**被节流跳过的遍也计一次写入尝试**，`last_success_at` 每帧刷新 | 只在 `write_state()` 真的写了时调用；跳过不计数、不刷新、`ok` 保持 `None` | `test_a_throttled_write_is_not_counted_as_a_write` |
40 | 节流遍仍会生成 `publish: ok` 事件 → 假恢复 | 只有真写入才产生 publish 事件 | `test_no_publish_event_is_emitted_for_a_throttled_pass` |
41 | `video_link` 用**累计** `reconnects` 判断当前连接 | 用 `stats.connected` 实时状态；`reconnects` 只作历史 | `test_video_link_follows_the_live_connection_not_the_counter` |
42 | `_observation()` 把未建立的 pipeline 判成 `ok`（循环从 `ok` 开始，遇 `not-reached` 直接 break） | 只有四个必要阶段**全部** `ok` 才报 `ok`；否则 `failed` 阶段或 `unknown`；`unknown` 不产生事件 | `test_the_led_pipeline_reports_ok_only_when_it_is_established`（9 个参数化用例）、`test_an_unestablished_pipeline_produces_no_led_event` |
43 | `peek()` 在**取锁之前**访问 `self.host`，而 host 属性会改缓存；`set_host()` 完全不加锁 | 两者都进同一把锁 | `test_peek_and_set_host_mutate_the_cache_under_the_same_lock` |

三处都做了"临时还原旧实现 → 测试必须失败"的验证：
还原 #39/#41 → 2 项失败；还原 #42 → 3 项失败；恢复后全绿。

### 第四轮（提取时丢了一次 flush）

| # | 缺陷 | 整改 | 会失败的测试 |
|---|---|---|---|
44 | 把 `record_diagnostics()` 从主循环提取出来时，**没有把 `event_log.flush()` 一起搬进去**：事件进了内存环形缓冲、被打印、然后随进程消失。所有读者都是**重新读文件**的（页面、`MergedEvents`、`Logs`），所以磁盘上永远没有事件 | 恢复 `flush()`；`dirty` 门禁与"写失败保留 dirty、下遍重试"都仍是 `flush()` 自己的语义 | `test_record_diagnostics_persists_its_events`（用**另一个** `EventLog` 实例从磁盘重载）、`test_a_failed_event_write_is_retried_on_the_next_pass`、`test_a_pass_with_nothing_to_say_writes_nothing` |

这一条的关键在测试写法：**只检查原实例的内存曾经会通过**（内存里确实有事件）。测试必须新建一个
`EventLog(path)` 从磁盘读，才能证明写入发生过。端到端也验证过：真跑 `main.py` 后
`events.json` 落盘 495 字节 3 条事件；注入停帧后变成 6 条，含 `frames -> stalled`。

## 11. 现场操作（Owner 需要做的）

板子在整改期间不可达（`ping` 100% 丢包、ARP `incomplete`），所以固件**没有刷入**。
固件已编译并发布，板子回到网络后可以自己拉取：

```bash
# 1) 确认板子在网
ping -c 3 192.168.3.118
curl -s -o /dev/null -w '%{http_code}
' http://192.168.3.118/

# 2) 让板子检查更新（它也会在开机时自己检查）
curl -s -X POST http://192.168.3.118/api/ota/check

# 3) 确认版本
curl -s http://192.168.3.118/ | grep -oE 'Firmware</td><td>[0-9.]+'

# 4) 读板子的诊断
curl -s http://192.168.3.118/api/diag | python3 -m json.tool | head -40
curl -s -o /dev/null -w '%{http_code}
' http://192.168.3.118/api/camera-diag   # 应为 200

# 5) 现场对照（需要 USB 串口线）
python3 tools/serial_capture.py --port /dev/cu.usbserial-XXXX --out run/serial.log
#   在串口里看 led= 字段，同时看 PC 侧 curl -s :8010/api/diag 的 led.pipeline
```

要验证的两条 LED 链路：

| 场景 | 期望 |
|---|---|
正常 | `led.pipeline` 四阶段全 `ok`，`mode=business`，`rmt.ok=1` |
拔掉 PC 的网（板子还在） | `pipeline.http = failed`，`mode=dark-stale`，串口 `led=stale` |
PC 在但视觉停帧 | `pipeline.http = ok`，`mode=dark-unknown`，串口 `led=ok` |

第 2、3 行的区别就是这次整改要区分的东西：**板子在线但取不到文档** vs **文档正常但内容画不出颜色**。
