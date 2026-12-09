# P0014 现场异常调查：ESP32 地址不可达，但 `parking_state.json` 持续更新

> 只读调查。**没有修改**任何视觉、固件或识别逻辑。
> 结论按「已证实 / 推断 / 未验证」三类分开写。

## 0. 一句话结论

三件不同的事被同一个症状串在了一起，它们**都不是**"ESP32 掉线"：

1. **网络切换过**：本次会话中途 PC 从 `172.20.10.x`（热点）回到 `192.168.3.x`（路由器），
   板子也跟着换了地址。用旧网段的地址去 ping，必然是 100% 丢包 —— 那只证明**网络变了**，不证明板子坏了。
2. **状态文档的 `timestamp` 不是"收到新帧"的时间**：它是文档**写出的**时间。
   相机不供帧时，`main.py` 仍然每 ~2 秒重写一次文档，`timestamp` 每次都变新，而 48 个车位全部是 `UNKNOWN`。
   所以"JSON 一直在更新"**不能**用来证明视觉输入正常。
3. **灯带全黑的机制因此是"全 UNKNOWN → 黑"，不是"超过 10 秒没变化 → 主动熄灭"**。
   后者需要 `timestamp` 停住才触发；而它恰恰不会停住。

---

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

### 1.4 `timestamp` 与"真的收到新帧"没有关系 —— **实测**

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
  这是 `contract.unknown_state()` 的设计（`contract.py:150-158`，`timestamp: int(time.time())`）。
- `reason` 的计数器在 t+11 归零，说明 `MJPEGStream` 重连成功又拿到 3 帧 ——
  这正是"相机时好时坏"的真实形态：**连接不断，帧断**。

### 1.5 断开视频源后，会持续发布"看起来新鲜"的旧状态吗？

**不会发布旧的占用状态，但会发布新鲜的 `timestamp`。**

| 问题 | 答案 |
|---|---|
| 会不会继续显示旧 `EMPTY`/`OCCUPIED`？ | **不会**。`STALE_AFTER_S = 2.0` 之后走 `unknown_state()`，全部 `UNKNOWN` |
| `timestamp` 会不会停在旧值？ | **不会**。每次重写都盖当前时间 |
| 那"文件在更新"说明了什么？ | 只说明 `main.py` 活着，**不说明相机在供帧** |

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

  同一台 PC、同一个端口、同一套 beacon 地址 ⇒ **板子 → PC:8010 是通的**。

---

## 2. 推断（有证据链，但没有直接观测）

### 2.1 灯带"全黑"的两条不同路径

| 路径 | 触发条件 | 固件行为 | 本次是否发生 |
|---|---|---|---|
| **A. 全 UNKNOWN** | `timestamp` 在变，但所有车位 `UNKNOWN` | `build_frame()` 把非 `EMPTY/OCCUPIED` 一律画成黑（`led.c`：*"Anything else, including UNKNOWN, stays dark"*）| **是**。生产日志里出现过连续整场 `UNKNOWN` |
| **B. 拉不到文档** | 地址不可达 / `timestamp` 超过 `LED_STATE_STALE_MS=10000` 不变 | `frame_all_dark()` 并打 `no fresh state - strip blanked` | 在热点网段期间**是**（LED URL 写的是 `192.168.3.102`，那时不可达）|

⚠️ 我此前把"全黑"归给 B，并说"10 秒没变化就主动熄灭"——**这只对了一半**：
B 只在 `timestamp` **停住**时触发，而 A 的场景里 `timestamp` 一直在变。
两条路径都会黑，但**A 不会在串口里留下 `stale`**，串口只会一直说 `led=ok`。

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
| 生产环境里一次真实的"相机断帧 → 灯带黑"完整串口日志 | 需要 USB 串口线接板子，取 `led=` 字段的实时值 |
| `beacon.py` 广播能否被这块板子收到 | `beacon.py` 侧无回执（协议就没有 ACK），只能看板子串口 `server is X (beacon: ...)` |
| 热点（iPhone/HUAWEI）是否转发 UDP 广播到客户端 | 需要在热点网段里实测板子串口输出 |
| `POST /api/bench` 对 `vision` 的实际影响幅度 | 只测了板子自身 FPS（28.0 → 18.3）；vision 侧 `src=` 帧率的同步记录没做 |

---

## 4. 与运行时缺陷有关的、但**本次没有修改**的东西

| # | 观察 | 为什么不动 |
|---|---|---|
| 1 | `timestamp` 表示"文档写出时间"而非"最后一帧时间"，任何把它当新鲜度用的消费者都会被误导 | 改契约字段属于改数据契约；需要单独提 Proposal，且要同时改消费者（固件 `led.c`、`overview.py`、导航页） |
| 2 | `camera_diag_register()` 全仓库无调用点，`GET /api/camera-diag` 实测 **404** | §5 禁止改固件；控制台已把它列为"声明了但没注册"，并给出实测 404 的证据 |
| 3 | 板子状态页不显示 `led=` / `gate=`，只有串口有 | 同上，属固件 UI |
| 4 | `beacon.py` 只发广播，不单播到已知设备 IP | 属工具层，但会改变现场发现行为，需要单独评估 |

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
| 「全黑 = 10 秒没变化所以固件主动熄灭」 | 那是路径 B。当前的路径是 **A：全 UNKNOWN → 黑**，串口会一直报 `led=ok` |
| 「`/api/camera-diag` 是个可用但没写进控制台的接口」 | 它是**死代码**：注册函数无调用点，实测 404 |
