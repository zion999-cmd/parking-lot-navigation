# P0015 · 运行时可观测性与故障诊断

实现提交见文末。本文档是设计与数据契约，代码里的注释负责解释"为什么这样做"，
这里负责回答"它由什么组成、每个字段能证明什么"。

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
               "connected": true, "last_frame_at": 1796799999, "last_frame_age_s": 0.2,
               "frames_received": 15230, "frames_skipped": 3, "decode_failures": 0,
               "reconnects": 1, "receive_fps": 27.5, "last_error": ""},
  "analysis": {"frames_analyzed": 15200, "last_analyzed_at": 1796799999,
               "last_analyzed_age_s": 0.3, "analyze_fps": 26.9},
  "publish":  {"ok": true, "error": "", "last_write_at": 1796800000, "write_failures": 0}
}
```

关键区分：

- **`source_configured` ≠ `source_effective`** —— 前者是 `--source` 说了什么，后者是实际连上的。
  两者不同往往就是"换了相机/换了网络"。
- **`connected` 与 `last_frame_age_s` 是两件事**。HTTP 流连着、却没有新帧，是这个系统最常见的形态，
  合并成一个字段就再也分不开（S2）。
- **从未收到帧时 `last_frame_age_s` 是 `null`**，不是 `0.0`。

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

只读。**不取相机帧、不拉状态文档、不动舵机、不发网络请求。**

```json
{"schema":"p0015.diag/1","source":"board",
 "identity":{"firmware":"0.2.87","ip":"...","wifi":"connected","rssi_dbm":-38,"uptime_ms":549000},
 "server":  {"host":"192.168.3.102","configured":"192.168.3.102","source":"beacon","certainty":"known"},
 "beacon":  {"count":412,"last_age_ms":900,"last_from":"192.168.3.102","last_changed_age_ms":55000},
 "camera":  {"fps":27.8,"frames_sent":15230,"clients":1,
             "vsync":{"rising":15230,"intervals":15229,"certainty":"known"}},
 "led":     {"status":"ok","url":"http://...","last_fetch":"ok","http_code":200,
             "last_attempt_age_ms":120,"last_fetch_ok_age_ms":120,"last_parse_ok_age_ms":120,
             "document_ts":1796800000,"document_age_ms":620,
             "mode":"business","blank_reason":"",
             "bays":{"known":48,"empty":46,"occupied":2,"other":0},
             "output":{"computed":"business","physically_verified":false,"reason":"..."}},
 "gate":    {"state":"open","switch":{"level":true,"debounced":true},"hold_age_ms":4500,
             "servo_us":1900,"arm_position":{"commanded_us":1900,"confirmed":false,
                                            "certainty":"inferred"}},
 "rfid":    {"state":"tag-present","reads":8123},
 "mag":     {"state":"ok","channels":4,"reads":90012,"errors":3}}
```

**"未测量"与"测得为零"必须不同**：能缺的字段一律 `null` + `certainty: "unknown"` + `reason`。
例如相机 VSYNC 探针没编进固件时，`rising` 是 `null` 而不是 `0`。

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

### 3.3 年龄在原地算

- 板子的计数器：板子用**自己的单调时钟**（`esp_timer_get_time()`）算年龄，PC 原样透传。
- PC 的文件：用 PC 的 `now - published_at`。
- **两边从不互相减。** 板子时钟与 PC 时钟没有同步，做差没有意义。

---

## 4. 请求预算

| 谁 | 频率 | 为什么 |
|---|---|---|
`main.py` 写 runtime_diag | ≤ 2 次/秒 | 与状态文档同一套节流思路 |
`main.py` 写 events | 只在转换时 | 稳态下不写 |
`GET /api/diag`（PC 聚合） | 页面 2 秒一次 | 与文档能变化的速率一致 |
板子 `GET /api/diag` | **≤ 1 次/秒，且缓存共享** | 板子只有一个帧队列；页面开着手机不能变成负载 |
`POST /api/bench` | 页面**从不**调用 | 它固定占用相机 20 秒 |

`BoardPoller` 的缓存是单飞的：一秒内重复调用复用同一份结果（测试
`test_S10_the_board_is_polled_on_a_budget`）。

---

## 5. 每个状态能证明什么

页面用三个徽标，含义固定：

| 徽标 | 含义 | 什么时候用 |
|---|---|---|
**实测** `observed` | 这次请求读到的，或计数器在本进程/本设备内维护的 | 文件时间戳、板子计数器 |
**推断** `inferred` | 由别的观测推出来的 | 舵机位置（由脉宽推）、无 beacon 时的服务地址 |
**未知** `unknown` | 没读到，或来源没在运行 | 板子不可达、探针没编进固件 |

页面把未知**渲染成灰色 + 原因**，不渲染成 `0`、`—` 或绿色。

---

## 6. 故障注入结果（S1–S10）

全部在隔离环境执行，驱动的是真实代码与真实 socket。

| 场景 | 结论 | 证据 |
|---|---|---|
**S1** 正常 | 五个分区齐全、各带来源/年龄/确定性；无全局布尔 | `test_S1_*` |
**S2** 连接在、无新帧 | `connected=true` 同时 `last_frame_age_s=8.11`；车位全 `UNKNOWN` 带原因；`publish` 仍新鲜 | 合成源注入实测 + `test_S2_*` |
**S3** 发布停止 | `write_ok=false` + `No space left` + 旧文档显旧；同时 `input.last_frame_age_s<1` | `test_S3_*` |
**S4** 板子拉不到 | `board.certainty=unknown`，`data` 字段不存在 | `test_S4_*` |
**S5** 全 UNKNOWN | `certainty=observed`（文档新鲜）+ `all_unknown_reason`；与通信故障分开 | `test_S5_*` + 实测截图 |
**S6** Beacon | 计数与来源来自**板子**；`count=0` 是合法答案 | `test_S6_*` |
**S7** RFID | `no-tag` / `error` / `no-data` / `tag-present` 四态分开 | `test_S7_*` + 固件分类 |
**S8** 地磁 | `errors` 单独上报，不与 `reads` 合并 | `test_S8_*` |
**S9** 恢复 | 只有真的读到新帧才出现 `stalled → frames`；仅等时间不产生事件 | 实测事件链 + `test_S9_*` |
**S10** 诊断自身异常 | 板子不可达、写盘失败、`/api/diag` 500 都不影响页面与业务 | `test_S10_*` |

实测的事件链（合成源，S2 → S9）：

```
video       None      -> frames
publish     None      -> ok
video_link  None      -> connected
video       frames    -> stalled       no frames for 2.0s     ← 注入停帧
video_link  connected -> reconnecting  1 reconnect(s)
video       stalled   -> frames                               ← 恢复，由新帧确认
```

---

## 7. 性能对比

**合成源（固定 15 fps，无相机、无板子），交替 3 轮 × 16 秒：**

| | 主循环中位 | 接收中位 |
|---|---|---|
不开诊断 | 14.9 fps | 14.1 fps |
开诊断 | 14.5 fps | 14.1 fps |

- 主循环差异在噪声范围内（±0.4 fps，样本 9 vs 6）；**接收帧率完全相同** ——
  诊断没有引入新的流消费者。
- 磁盘：`runtime_diag.json` 763 字节，`events.json` 495 字节（稳态不写）；5000 次转换后 27 KB，保留 200 条。
- 板子 `GET /api/diag`：每请求一次 snprintf + 一次 4 KB 栈缓冲，不取帧、不发网络请求。

⚠️ **未实测**：ESP32 侧内存占用与相机帧率影响的**真机**对比 —— 见 §9。

---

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
固件 0.2.87 **已编译、已发布**（1421712 字节，SHA256 `214be212…`） | ✅ 构建与发布完成 | — |
固件 0.2.87 **未部署到板子** | ✗ 待现场 | 板子在部署前掉线（`ping` 100% 丢包、ARP `incomplete`、全 /24 的 :80 无响应） |
板子 `/api/diag`、`/api/camera-diag` 的**真实 200** | ✗ 待现场 | 同上。当前所有板子侧字段来自**固件格式化器的真实输出**（`tools/tests/diag_fixture.c` 用 `diag_json.c` 生成），不是手写 JSON |
`POST /api/bench` 对视觉帧率的影响幅度 | ✗ 未测 | 需要板子 |
ESP32 内存占用前后对比 | ✗ 未测 | 需要板子串口日志 |
LED 两条全黑链路哪条成立 | ✗ 待现场 | 需要串口 `led=` 与 PC 侧 `reason` 时间对齐 |

**截图说明**：`docs/p0015/diag-normal.jpg`、`diag-fault.jpg`、`diag-recovered.jpg`
渲染的是**合成板子夹具**（值虚构、结构由固件格式化器生成）；
`diag-board-offline.jpg` 是生产环境真实状态（板子确实离线）。
