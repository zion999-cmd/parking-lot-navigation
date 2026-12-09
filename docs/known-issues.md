# 已知问题与未完成项

这份文档记录**当前仍然存在的问题**和**还没做的事**，包括本次会话里明确没处理的。
已经修好的东西写在提交信息里，不在这里重复；这里只写"现在还会出问题的地方"。

版本：HEAD `fde75bd` 之后。测试：`pytest vision/tests` → **440 passed, 3 skipped**；
`tools/tests/*.js` 三个 harness 全绿。

---

## 1. hero 丢失后仍需按流程重启（**未解决**）

**现象**：hero 认错之后，除了重启 `main.py`（或 `./start.sh restart`）没有可靠的自愈手段。

**已经做过的**（`3c95867`）：`HeroBelief` 的外观 profile 学会 25 次后锁定，
只接受 ≥0.75 置信度的证据继续学。长跑实例实测 `profile_updates 9830` + `locked`，
它认的是几个小时前学到的外观，所以换车/换光就认错；新进程 profile 为空，用当前场景重学，因此"重启就好"。
现在 `takeover`（跟踪器持久跳到新位置）会调 `reset_profile()`，只丢外观、保留位置与状态。

**为什么还不够**：`takeover` 只覆盖"profile 被别的物体抓走"这一类。
其它错误（认到的东西一直稳定停留、永不触发 takeover）依然只能重启。

**要真正自愈，需要先有数据**：出错时把 `parking_state.json` 里的
`vehicle.profile_updates` / `vehicle.profile_locked` / `vehicle.confidence` / `hero_state`
四个值记下来，才能定义一个**有测量依据**的"错"判据。**目前没有这种判据，不猜。**

---

## 1b. ~~headless 掉线即退出~~ ⇒ ✅ 已修（`msg106`）

**现象**：板子掉线时日志出现 `Host is down` → `Connection refused` → `no frames for 20 s`，
然后 **headless 模式直接退出** ✗。

**为什么看起来像"hero 又跳回错误位置"**：进程退出后 `start.sh` 监管的 vision 接管 ✓
→ 那是**另一个进程** ✓ **空 profile** ✓ → 找到的 hero 位置不同 ✓ ✓
—— 不是修好的东西回归了 ✗，是**持有 profile 的那个进程没了** ✗。

**修法**：`MJPEGStream` 本来就会自动重连（`camera.py` docstring 原文：
"the node rebooting (or an OTA) must not kill the viewer"）✓
→ "20 秒无帧"**不表示**源头没了 ✓，只表示读者线程正在重连 ✓
→ headless 现在**只警告一次、继续等** ✓（和窗口模式一致 ✓）。

---

## 1c. ~~手动 main.py + `start.sh` 抢相机~~ ⇒ ✅ 已修（`msg107`）

**现象**：只跑手动 `main.py` → hero 一直正确 ✓；一开 `start.sh` → 没多久 hero 就跑掉 ✗。

**根因（代码可查 ✓）**：
- `tools/run-vision.sh` 启动 `main.py` 时**也绑 `--annotated-port 8020 --raw-port 8021`** ✗
  → 和手动 `main.py` **抢同一组端口** ✗；
- 绑定失败时 `main.py` 返回 **rc=2** ✗ —— 和"相机打不开"**同一个退出码** ✗
  → `run-vision.sh` 当成"板子还在启动" ✓ → **每 3 秒无限重试** ✗（日志里 **55577 次**
  `Address already in use` ✗）；
- **每次重试都会去连相机** ✗ → 板子只有**一个**流槽 ✗ → 正在工作那个实例的**帧被饿死** ✗
  → hero 丢位 / 跳走 ✗ ✓。

**修法**：
- `main.py` 所有权冲突 → **返回 3** ✓（可重试 ≠ 永久失败 ✓ 监管脚本必须能区分 ✓）；
- `run-vision.sh` 收到 3 → **停止循环** ✓ 并打印怎么办 ✓（不再抢相机 ✓）。

**端到端验证 ✓**：手动实例占着状态时，托管副本打印持有者的 pid + 命令 ✓，
退出 3 ✓，监管**只尝试一次**就停 ✓（`Not restarting in a loop` ✓）。

---


## 1d. `timestamp` 不是"最后一帧的时间"（**未修，已实测**）

状态文档的 `timestamp` 是**文档写出时间**（`contract.py:155`：`int(time.time())`），
不是"最后一次收到帧的时间"。相机停供帧时，`main.py` 仍然每约 2 秒重写一次文档，
`timestamp` 每次都是新的，而 48 个车位全是 `UNKNOWN`。

**实测**（假 MJPEG 源：发 3 帧后沉默但不关连接）：

```
t+ 0.0s ts=...048  EMPTY 47 / OCCUPIED 1
t+ 2.2s ts=...050  UNKNOWN 48   reason="no frames for 2.4s"
t+ 4.4s ts=...052  UNKNOWN 48   reason="no frames for 4.5s"
```

**它造成的误判**：
- 任何把 `timestamp` 当新鲜度用的消费者（灯带固件、总览页、导航页）都会认为数据是新的；
- 灯带因此**不会**走"10 秒没变化 → 主动熄灭"那条路，而是走"全 UNKNOWN → 逐条画黑"，
  串口里始终是 `led=ok`，看起来像"固件没反应"。

**正确的读法**：看 `spots[*].reason`。`reason` 非空 ⇒ 那一轮不是从画面得出的结论。

⚠️ **没有修** —— 改它等于改数据契约字段语义，必须同时改所有消费者
（固件 `led.c`、`overview.py`、两个页面）。属独立 Proposal。

---

## 1e. `GET /api/camera-diag` 是死代码（**实测 404**）

`camera_diag.c` 里有 `camera_diag_register()`，`camera_diag.h` 里有声明，
但**全仓库没有调用点**，所以这个 URI 从未注册到 HTTP 服务器。

```
$ curl -o /dev/null -w '%{http_code}' http://<板子>/api/camera-diag
404
```

控制台已把它列在"声明了但没注册"之下，并附上实测结果，避免有人误以为可用。
⚠️ **没有修** —— 属固件改动。

---

## 1f. 板子状态页不显示灯带/道闸状态（**未修**）

`led_status()` / `gate_status()` 只出现在 `main.c` 的**串口日志**里
（`... led=ok|stale|no-data|disabled gate=...`），板子网页没有这两行。
排障 LED 目前**必须**接 USB 串口线。

---

## 2. 识别层的数据抖动（**未解决，页面只能掩盖**）

**现象**：纸车在阈值边缘时，`parking_state.json` 的 `vehicle.visible` 每秒翻几次。
实测 20 秒 79 次采样里 **18 次翻转**。

**页面侧的缓解**（已做）：
- 图标透明**缓动**（每帧 1/4，约 66 ms 到位），不是硬切；
- `CAR_LOST_POLLS = 2`，单次丢失不算丢失；
- 相机跟随 `car.visible`（显示位姿），不跟实时 flag；
- 状态文字**不表现**丢失（丢失只在图标上），约定见 `navigation.html` 里 `routeSituation` 的注释。

**根治要改识别**：例如"连续 N 帧才切换 visible"或改阈值。
属于 `vision` 侧的算法改动，**需要授权，且要用 `tools/bench/hero_dynamic.py` 做前后对比**。
没有授权就不动。

---

## 3. 纸车作为 hero 的置信度与"垃圾"重叠（**未解决**）

纸车实测置信度 **~0.2**，低于 `HERO_MIN_CONFIDENCE = 0.60`；
而垃圾候选的置信度区间是 **0.25–0.49**。**没有任何阈值能把两者分开。**

两条出路，都需要用户决定：
1. 换更强的标记（饱和/不透明的红、面积更大）；
2. 授权改识别算法。

---

## 4. 参考图需要重拍（**未做**）

当前参考图**匹配度 67%**（阈值 70%），13–28 个车位被误判为 OCCUPIED。
需要：**清空所有车位 → 按 `R` 重拍**。

---

## 5. 现场验收未完成（**未做**）

P0011 / P0013 的**手机端**验收清单还没走：

- 遮住相机 5 秒 → 图标原地变淡、只提示一次、导航不结束；
- 松手 → 约 0.8 秒滑回；
- 车位 UNKNOWN→EMPTY→UNKNOWN → 提示重新出现；
- 停稳 2.5 秒 → 自动完成；
- 把车推离车道 → 图标吸附回车道。

⚠️ 其中"图标吸附"相关的**页面行为已变更**（见下），验收时按新行为检查：

| 行为 | 现在 |
|---|---|
| 导航中有路线 | 图标吸到**蓝色导航线**（`Nav.routePoint`） |
| 无路线 | 吸到车道中心线（`Nav.displayPoint`） |
| 在车位里 / 位置未知 | 原位不动 |
| 地图朝向 | 导航中**车头朝上**（`car.h` 驱动，丢失时保持不变），结束导航回正北 |
| hero 丢失 | **只有图标变淡**，不转、不缩、不跳、不偏移 |

---

## 6. 台架项（**未做**）

| 项目 | 状态 |
|---|---|
| **RFID 发射功率 A/B（10 vs 28 dBm）** 的 RSSI / 读卡率对比 | 未测 |
| **HERO 动态推车测试**（`tools/bench/hero_dynamic.py` 7 个场景） | 未跑 |
| **磁力计噪声基线**（灯带 + 舵机同时工作时） | 未测 |
| **OTA 回滚（SC-16）** | 未实测，见 `project.md` §2.3 |

---

## 7. 本次会话里被推翻的判断（留档，避免重复踩）

| 曾经的判断 | 实际情况 | 证据 |
|---|---|---|
| "`run.sh` 带 `--window` 影响识别" | **无关** | 22/27 vs 26/27 可见帧，日志去噪后无差异 |
| "重启能修好 hero" | **不是修复，是空 profile** | 长跑实例 `profile_updates 9830` + `locked` |
| "`displayPoint` 已经把图标吸到车道中心" | **吸附代码从没执行** | 实际 `kind` 是 `"road"`，判断写的是 `"floor"` |
| "吸到车道中心就等于在导航线上" | **两条不是同一条折线** | 距车道 0.2 px，距蓝线 **18.9 px** |
| "地图转是 `visible` 抖动引起的" | **真正原因是从实时文档读朝向** | `Nav.carHeading(v)` 在丢失时返回 null → 旋转归 0 |
| "导航页的拒绝要存进 `ROUTE`" | **存进去导致缩放抖动** | `poll()` 从 `route.json` 采纳好路线，两者互相覆盖 |

---

## 8. 约定（本轮确认的，写进代码注释）

- **丢失定位只表现在图标上**（半透明 ✓），**不进交互层**（状态文字、相机都不动）。
- **导航中车头朝上**，用**显示位姿** `car.h` 驱动；**只有结束导航**才回正北。
- **图标必须落在蓝色导航线上**，不是"看起来差不多"的车道线。
- **参考图检查只是诊断**，永远不替代车位状态（不因为遮挡就把车位全变黑）。

---

## 9. 控制台（P0014）
`http://<本机>:8010/` 现在是系统控制台，由**实际文件**生成（页面/固件 URI/工具/文档/start.sh 子命令），
一致性由 `vision/tests/test_console.py`（31 项）守着。文档是**白名单只读路由** `/docs/<名字>`，
不会把仓库根暴露出去。截图见 `docs/p0014/`，现场调查见 `docs/p0014-field-investigation.md`。

---

## 10. 运行时注意（会反复踩）

- ⚠️ `main.py` / `vision` **不会因为 `start.sh` 而自动换新代码** —— 改完 `vision/src` 必须
  `./start.sh restart`，否则跑的是旧进程。诊断字段不出现时先查这个。
- ⚠️ `vision/config/parking_spots.json` **永不提交**（用户标定数据，含 `lot_region`）。
- ⚠️ 固件编译需要 shim：`mkdir -p /tmp/py311 && ln -sf .../idf5.5_py3.11_env/bin/python /tmp/py311/python3`，
  否则 `idf.py build` 返回 127，`publish.sh` 会发旧二进制。
