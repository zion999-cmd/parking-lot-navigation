# P0014 现场异常调查：ESP32 地址不可达，但 `parking_state.json` 持续更新

> 只读调查。**没有修改**任何视觉、固件或识别逻辑。
> 结论按「已证实 / 推断 / 未验证」三类分开写。

## 0. 一句话结论

三件不同的事被同一个症状串在了一起，它们**都不是**"ESP32 掉线"：

1. **网络切换过**：会话中途 PC 从 `172.20.10.x`（热点）回到 `192.168.3.x`（路由器），板子地址随之变化。
   用旧网段的地址去 ping，必然 100% 丢包 —— 那只证明**网络变了**，不证明板子坏了。
2. **状态文档的 `timestamp` 是"文档发布时间"，不是"收到新帧的时间"**。
   相机不供帧时，`main.py` 仍会每约 2 秒重写一次文档，`timestamp` 每次都是新的，而 48 个车位全是 `UNKNOWN`。
   所以"JSON 一直在更新"**不能**用来证明视觉感知仍在有效工作。
3. **断帧后主动发布 `UNKNOWN` 是当前系统有意的故障保护行为，不是缺陷。**
   它属于"独立感知新鲜度表达不足"这一类**设计待改进**问题：状态**没有**撒谎说车位空/满，
   但消费者拿不到一个能直接判断"这一轮是不是从画面得出的"的独立信号。

> 关于灯带全黑：**两条传导链都有源码依据，但历史现场到底走了哪一条，缺少同步串口证据。**
> 见 §2.1 的"推断"标注，不要当已证实事实读。

## 1. 已证实的事实

### 1.1 `main.py` 的启动参数与当前视频源

```
$ ps -p $(cat vision/out/main.pid) -o command=
/usr/local/Caskroom/miniconda/base/envs/vision-dev/bin/python -u \
  .../vision/src/main.py --source http://192.168.3.118/stream \
  --annotated-port 8020 --raw-port 8021
```

```
$ grep -a "source:" run/vision.log | tail -1
  source: http://192.168.3.118/stream (backend mjpeg-http)
```

- 由 `./start.sh` → `tools/run-vision.sh` 启动（父进程是 `run-vision.sh`）。
- 唯一消费者：`Clients 1`，`:8020` / `:8021` 都由这个进程转播一条流。

### 1.2 视频源确实是 ESP32，不是别的摄像头，也不是本地视频

| 证据 | 值 |
|---|---|
| 板子状态页 `<title>` | `Parking Lot Camera` |
| `Sensor` | `OV3660` |
| `Resolution` | `800x600 (SVGA)` / `JPEG (quality 12)` |
| `Firmware` | `0.2.86 (slot ota_1)` |
| `Clients` | `1 (28 get/s)` ← 与 `main.py` 单消费者一致 |
| `WiFi` | `HUAWEI-1B9C59, RSSI -38 dBm` |
| 后端名 | `backend mjpeg-http`（不是 `cv2.VideoCapture` 本地文件） |

排除项：`--source` 里没有 `.jpg`/`.mp4` 后缀（`STILL_EXT` 分支未走），日志无
`source: still image`。

### 1.3 ESP32 的实际 IP 与 Beacon 结果

```
PC   en0 : 192.168.3.102
板子     : 192.168.3.118   ping 0% 丢包，GET / → 200，FPS 27.8~28.5
Beacon   : 每 2 s 广播 {"host":"172.20.10.8", ...}  ← 见下方「不一致」
```

`beacon.py` 的 payload 取自 `ipconfig getifaddr en0`，**当时** en0 是热点地址
`172.20.10.8`；现在 en0 是 `192.168.3.102`。

### 1.4 `timestamp` 是"文档发布时间" —— **实测**（在隔离环境，不是生产现场）

用一个会"发三帧然后沉默但不关闭连接"的假 MJPEG 源（`drip.py`），
另起一个**独立** `main.py`（独立 `--state-out`、独立端口 `8099/8098`，不碰生产）：

```
t+ 0.0s ts=1796800048 状态={'EMPTY': 47, 'OCCUPIED': 1}
t+ 2.2s ts=1796800050 状态={'UNKNOWN': 48} reason=no frames for 2.4s
t+ 4.4s ts=1796800052 状态={'UNKNOWN': 48} reason=no frames for 4.5s
t+ 6.6s ts=1796800055 状态={'UNKNOWN': 48} reason=no frames for 6.8s
t+ 8.8s ts=1796800057 状态={'UNKNOWN': 48} reason=no frames for 8.9s
t+11.0s ts=1796800059 状态={'UNKNOWN': 48} reason=no frames for 2.1s   ← 重连接上，又发了 3 帧
t+13.2s ts=1796800061 状态={'UNKNOWN': 48} reason=no frames for 4.4s
t+15.4s ts=1796800063 状态={'UNKNOWN': 48} reason=no frames for 6.5s
t+17.6s ts=1796800066 状态={'UNKNOWN': 48} reason=no frames for 8.8s
```

事实：

- **`timestamp` 每 2 秒都在变新**（★新），而**没有任何新帧到达**。
- 车位状态**没有**说谎：不会保留旧的 `EMPTY/OCCUPIED`，一律 `UNKNOWN` + `reason`。
  这是 `contract.unknown_state()` 的设计（`contract.py:150-158`，`timestamp: int(time.time())`），
  也是**正确的故障保护方向**：宁可不说话，也不报一个已经过去的判断。
- `reason` 的计数器在 t+11 归零，说明 `MJPEGStream` 重连成功又拿到 3 帧 ——
  这正是"相机时好时坏"的真实形态：**连接不断，帧断**。

### 1.5 断开视频源后，会持续发布"看起来新鲜"的旧状态吗？

**不会发布旧的占用状态，但会发布新鲜的 `timestamp`。**

| 问题 | 答案 |
|---|---|
| 会不会继续显示旧 `EMPTY`/`OCCUPIED`？ | **不会**。`STALE_AFTER_S = 2.0` 之后走 `unknown_state()`，全部 `UNKNOWN` |
| `timestamp` 会不会停在旧值？ | **不会**。每次重写都盖当前时间 |
| 那"文件在更新"说明了什么？ | 只说明 `main.py` 活着、正在发布，**不说明相机在供帧** |
| 这是 bug 吗？ | **不是**。发布 `UNKNOWN` 是设计好的保护行为。缺的是一个**独立的**新鲜度信号（见 §4 第 1 行） |

### 1.6 灯带固件实际使用的 PC 地址与可获得诊断

```
$ grep CONFIG_LED_STATE_URL firmware/esp32-s3-cam/sdkconfig
CONFIG_LED_STATE_URL="http://192.168.3.102:8010/out/parking_state.json"
```

- 这是**编译期默认值**。板子从 `beacon.py` 的广播里拿到本机地址后覆盖它
  （`discovery.c`：用**报文的源地址**，不是 payload 里的字段）。
- **LED 状态没有 HTTP 接口**。`led_status()` 只出现在 `main.c` 的**串口日志**行：
  `... led=ok|stale|no-data|disabled gate=...`
  板子状态页**不渲染** LED / Gate 两行（已实测：页面里没有这两项）。
- 可用的间接证据只有一个：`GET /api/qr-status` 证明板子**能**访问 PC:8010 ——

```
{"valid":true,"url":"http://192.168.3.102:8010/go",
 "source_url":"http://192.168.3.102:8010/api/qr",
 "last_attempt_age_ms":2234,"last_success_age_ms":2234,"error":""}
```

  **这能证明什么、不能证明什么，要说清楚：**

  | 能证明 | 不能证明 |
  |---|---|
  | 板子能解析并访问 `http://192.168.3.102:8010`，且 `/api/qr` 返回可用内容 | 灯带那条**独立的**拉取链路（`/out/parking_state.json`）也成功 |

  两者是同一个主机、同一个端口、同一套 beacon 地址，**通常**一起通；但那是推断，
  不是对 LED 拉取的直接验证。直接验证只能看板子串口里的 `led=` 字段（见 §3）。

---

## 2. 推断（有证据链，但没有直接观测）

### 2.1 灯带"全黑"的两条不同路径（**推断，未取得串口证据**）

> ⚠️ 下面两条链都能在源码里找到依据，但**本次没有拿到任何一种情况下的板子串口日志**，
> 所以"历史上到底走了哪一条"**没有证实**。两条都会导致全黑，肉眼无法区分。


| 路径 | 触发条件 | 固件行为 | PC 侧证据 | 灯带侧证据 |
|---|---|---|---|---|
| **A. 全 UNKNOWN** | `timestamp` 在变，但所有车位 `UNKNOWN` | `build_frame()` 把非 `EMPTY/OCCUPIED` 一律画成黑（`led.c`：*"Anything else, including UNKNOWN, stays dark"*）| **有**：20 秒采样里出现过 8 拍整场 `UNKNOWN`（30 秒采样里 48 个车位各变 9 次）| **无**：没有串口 `led=`，也没有对灯带本身的时间同步观测 |
| **B. 拉不到文档** | 地址不可达 / `timestamp` 超过 `LED_STATE_STALE_MS=10000` 不变 | `frame_all_dark()` 并打 `no fresh state - strip blanked` | **有**：热点网段期间 `curl http://192.168.3.102:8010/...` 从本机返回 `000`，而 LED URL 正指向该地址 | **无**：同上 |

**两栏的区别是这份文档的诚实处**：PC 侧的现象都被实测到了，灯带侧当时到底在做什么，
只有用户"全黑"的观察，没有与 PC 时间同步的板子日志。因此：

- A 与 B 的**机制**是源码事实；
- "当时触发的是 A（或 B）"是**推断**；
- 若要坐实，需要：接串口记录 `led=` 的同时记录 PC 侧 `reason` 与 `timestamp`，两者对齐。

⚠️ 我此前把"全黑"归给 B，并说"10 秒没变化就主动熄灭"——**这只对了一半**：
B 只在 `timestamp` **停住**时触发，而 A 的场景里 `timestamp` 一直在变。
两条路径都会黑。它们的差别只在串口：
**A 期间串口一直是 `led=ok`**（`timestamp` 一直在变，`stale` 判定不触发）；
**B 会在 10 秒后打 `no fresh state - strip blanked`，`led=stale`**。

⚠️ 所以"接上串口看一眼 `led=`"就能区分这两条 —— 这正是本次**没做**的那一步。
在拿到那行日志之前，本文件只把 A 当作**最可能的**路径，不作为已证实结论。

### 2.2 板子 → PC 的地址一致性

`beacon.py` 的 payload 在会话中期曾是 `172.20.10.8`（en0 当时的地址）。
在板子已经回到 `192.168.3.x` 网段之后，这个 payload 指向一个不可达地址。
当前 `GET /api/qr-status` 显示 `192.168.3.102` 且 `last_success_age_ms ≈ 2s`，
所以**现在是一致的**；不一致只发生在切换网段的那段时间。

### 2.3 关于"ping 不通"

`ping 172.20.10.2` 100% 丢包发生在 PC 已经回到 `192.168.3.x` 之后 —— 那个地址在
当前网段里本来就不存在。**用它判断"板子掉线"是错的**。反向同理：
`curl http://172.20.10.2/` 返回 `000` 也只说明"这个地址不可达"。

---

## 3. 未验证（需要现场或需要板子在线）

| 项目 | 为什么没验证 |
|---|---|
| 生产环境里一次真实的"相机断帧 → 灯带黑"完整串口日志 | 需要 USB 串口线接板子取 `led=`；**§2.1 的两条链哪条成立，取决于这一行日志** |
| `beacon.py` 广播能否被这块板子收到 | `beacon.py` 侧无回执（协议就没有 ACK），只能看板子串口 `server is X (beacon: ...)` |
| 热点（iPhone/HUAWEI）是否转发 UDP 广播到客户端 | 需要在热点网段里实测板子串口输出 |
| `POST /api/bench` 对 `vision` 的实际影响幅度 | 只测了板子自身 FPS（28.0 → 18.3）；vision 侧 `src=` 帧率的同步记录没做 |

---

## 4. 与运行时缺陷有关的、但**本次没有修改**的东西

| # | 观察 | 定性 | 为什么不动 |
|---|---|---|---|
| 1 | `timestamp` 表示"文档发布时间"而非"最后一帧时间"，消费者无法据此判断"这一轮是否来自画面" | **设计待改进：独立感知新鲜度表达不足**（不是缺陷，`UNKNOWN` 本身是对的） | 加独立字段/改语义属于改数据契约；需要单独 Proposal，并同时改所有消费者（固件 `led.c`、`overview.py`、两个页面） |
| 2 | `camera_diag_register()` 全仓库无调用点，`GET /api/camera-diag` 实测 **404** | 死代码 / 未接线 | §5 禁止改固件；控制台已列为"声明了但没注册"，并附实测证据 |
| 3 | 板子状态页不显示 `led=` / `gate=`，只有串口有 | 可观测性缺口 | 属固件 UI，§5 禁止改固件 |
| 4 | `beacon.py` 只发广播，不单播到已知设备 IP | 发现机制盲区 | 属工具层，但会改变现场发现行为，需要单独评估 |
| 5 | 灯带全黑无法从外部区分"全 UNKNOWN"与"拉不到文档" | 可观测性缺口 | 需要串口 `led=` 与 PC 侧 `reason` 同时记录；属固件+工具改动 |

---

## 5. 复现步骤（只读，不影响生产）

```bash
# 1) 现状：谁是视频源
ps -p "$(cat vision/out/main.pid)" -o command=
grep -a "source:" run/vision.log | tail -1

# 2) 板子在不在（用当前网段的地址，不要用旧网段的）
ipconfig getifaddr en0
curl -s --max-time 5 http://<板子>/ | grep -E "FPS|Clients|WiFi"

# 3) 板子能不能到 PC（这一步比 ping 有说服力）
curl -s --max-time 5 http://<板子>/api/qr-status

# 4) timestamp 到底在说什么
python3 - <<'PY'
import json, time
d = json.load(open('vision/out/parking_state.json'))
print('age', round(time.time() - d['timestamp'], 1))
print('states', {s['state'] for s in d['spots'].values()})
print('reason', next(iter(d['spots'].values())).get('reason', ''))
PY
```

判定规则：

- **`reason` 非空 ⇒ 那一轮不是从画面得出的结论。** 不管 `timestamp` 有多新。
- **`reason` 为空且状态里有 `EMPTY/OCCUPIED` ⇒ 视觉在供数据。**

---

## 6. 对之前结论的更正

| 之前的说法 | 实际情况 |
|---|---|
| 「板子掉线了，ping 100% 丢包」 | **网络切回了 `192.168.3.x`**；板子在 `192.168.3.118`，28 fps，RSSI −38 dBm |
| 「相机只有 5.1 fps，所以帧间隙超过 2 秒」 | 5.1 fps 是**热点网段**那台设备当时的读数（`172.20.10.2`）；当前 `192.168.3.118` 是 **27.8~28.5 fps** |
| 「全黑 = 10 秒没变化所以固件主动熄灭」 | **只对一半，而且不能反过来断言另半边。** 走的是哪条链**仍未证实**：路径 A（全 UNKNOWN → 逐条画黑）与路径 B（文档拉不到 → 主动熄灭）都有源码依据，PC 侧只观测到了 A 的前置条件（连续整场 UNKNOWN），板子当时处于哪条链**没有同步串口证据**。见 §2.1 的两栏证据表。 |
| 「`/api/camera-diag` 是个可用但没写进控制台的接口」 | 它是**死代码**：注册函数无调用点，实测 404 |
