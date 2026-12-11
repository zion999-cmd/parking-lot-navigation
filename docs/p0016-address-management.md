# P0016 · 统一设备发现、地址管理与网络自动恢复（实施）

> 审计原文见 [`p0016-address-audit.md`](p0016-address-audit.md)。本文档写**实施后的系统**：
> 协议、记录契约、消费者矩阵、场景验证，以及仍然做不到的事。
>
> 基线 `6a8eb42`。固件 `0.3.0`。标注惯例沿用审计：[源码确认] / [推断] / [待现场]。

---

## 1. 设计一句话

**身份与地址分开，发现与验证分开，写入只有一个进程，读取每次重来。**

审计发现的三处缓存（`OverviewSources`、`beacon.py`、`camera_watch.sh`）都是同一个错误的三种形态：
把"启动时问到的地址"当成了"现在的地址"。所以这一轮的核心不是新增协议，而是：

| 之前 | 现在 |
|---|---|
PC 只知道板子的**地址** | PC 还知道板子的 **`device_id`**（Wi-Fi MAC） |
地址在启动时算一次 | 每一轮 / 每一拍 / 每一次重连都重算 |
PC 扫描网段找板子 | 板子**回答**、PC 记账 |
`run/camera.txt` 是唯一来源且多个写者 | `run/devices.json` 单一写者，`camera.txt` 降级为提示 |
"能 ping 通" = 好了 | 发现 / 可达 / 业务恢复三件事分别确认 |

---

## 2. 发现协议（proto 2）

```
PC  -> 广播:9999        "PARKINGLOT/1 {"host":"<pc>","vision_port":8010,"ota_port":8000,"proto":2}"
设备 -> PC:9999 (单播)   "PARKINGLOT/1 REPLY {"device_id":"esp32-3c71bfa1b2c3","proto":2,
                                              "type":"camera","firmware":"0.3.0","ip":"..."}"
```

### 2.1 规则（都在代码里，不只是文档）

| 规则 | 实现 |
|---|---|
**兼容旧固件**：请求格式没变 | `beacon.payload()` 仍然是 `MAGIC + " " + json`；0.2.89 照常能用 |
**回复不是请求** | 固件 `discovery.c`：`strstr(buf, " REPLY") != NULL → continue`；PC `parse_reply()` 只认带 ` REPLY` 的包 |
**不会形成循环** | 上面两条合起来：A 的回复不可能触发 B 的回复 |
**单播回给请求方** | `sendto(sock, ..., &from)`，用的是收到的那个 `sockaddr` —— 不会落回广播域 |
**频率有界** | 固件 `REPLY_MIN_INTERVAL_US = 1 s`；被限速的次数记在 `beacon.replies_suppressed`，所以"限速"不会被误读成"PC 没在广播" |
**报文有界** | 固件 `REPLY_MAX_BYTES = 320`，超了就不发（不发半截包）；PC `MAX_PACKET = 512`，`recvfrom` 一次 ≤16 个 |
**拒绝不合协议** | PC `parse_reply()`：必须是 `PARKINGLOT/1 REPLY {json}`，`device_id` 限 `[A-Za-z0-9._:-]{1,63}`，`proto` 必须是 ≥1 的 int。7 个反例在 `test_malformed_replies_are_rejected` |
**PC 地址每轮重算** | `Beacon.payload()` 每次调 `interface_ipv4()` |
**广播目标按网段算** | `broadcast_for(ip, netmask)`：`/24 → .255`、`/28 → .15`、`/16 → x.y.255.255`；之前写死 `.255` |
**板子地址可作为单播目标** | `--to <board>`；`start.sh` 传的就是子网广播 + `camera.txt` 里的板子地址 |

### 2.2 device_id 是什么、不是什么

- **是**：`esp_read_mac(ESP_MAC_WIFI_STA)` → `esp32-3c71bfa1b2c3`。跨重启、跨 DHCP、跨 OTA 不变。
- **是**：用来回答"回来的还是不是同一块板子"。
- **不是**：密码学身份。MAC 可伪造，协议是明文 UDP。
- **不是**：固件版本。`identity.device_id` / `identity.device_type` / `identity.firmware` 是三个独立字段
  [源码确认，`/api/diag` 实测输出]。
- **不覆盖**：谁能访问这个 LAN。这个项目的**唯一**真实认证是 OTA manifest 的 HMAC，而且只管固件。
  见 §9「信任边界」。

### 2.3 设备不参与端口协商

固件的 URL 是编译期常量，发现机制**只改主机名**（`urlhost.c`，22 项主机单元测试）。
所以端口发生变化需要重刷固件——这一点写在这里，而不是让读者从"发现成功"推断出来。

---

## 3. 地址记录契约

`run/devices.json`，schema `p0016.devices/1`：

```json
{
  "schema": "p0016.devices/1",
  "generation": 7,
  "updated_at": 1796900000,
  "devices": {
    "esp32-3c71bfa1b2c3": {
      "device_id": "esp32-3c71bfa1b2c3",
      "host": "192.168.3.118",
      "source": "beacon-reply",
      "type": "camera",
      "firmware": "0.3.0",
      "proto": 2,
      "first_seen": 1796800000,
      "last_seen": 1796900000,
      "verified_at": 1796900000,
      "generation": 7
    }
  }
}
```

### 3.1 五个状态，不是一个布尔

| 状态 | 含义 | 谁可以据此下结论 |
|---|---|---|
`verified` | **同一身份**在这个地址上被确认过（收到它的回复，或 HTTP 探针返回同一 `device_id`），且在 `STALE_AFTER_S`（20 s）内 | 可以当作"板子在这里" |
`discovered` | 知道地址，但没有身份确认（来自 `camera.txt` 或编译期默认值） | 只能当作"试试看" |
`stale` | 曾经 verified，但已超时 | 可以**尝试**连接（广播被过滤时它往往是唯一线索），但不能声称身份 |
`ambiguous` | 同类型设备**不止一个**在应答 | 不能选；必须报给操作者 |
`unknown` | 什么都不知道 | 不能连、不能猜 |

`usable`（值得连）与 `verified`（可以下结论）是两个不同的判断，这是刻意的：
广播被网络拦截时，只有 `stale` 的地址能救命，但它不足以证明对面是谁。

### 3.2 单一写者

`run/devices.json` 的写者**只有** `tools/beacon.py`（唯一收到回复的进程）。
`test_only_the_beacon_owns_the_registry_writer` 会扫描 `vision/src` 与 `tools` 全树，
任何其他模块构造 `Writer` 都会让测试失败。

`run/camera.txt` 保留为**兼容提示**：只有 `start.sh`（人工 `--source`，或启动时扫到的一次）写它。
它的内容是完整 URL，读取方仍能按旧方式工作。

### 3.3 原子更新

写入走 `contract.write_json`（同目录临时文件 + rename）。
`test_the_registry_is_written_atomically` 断言没有残留临时文件；`test_a_corrupt_registry_is_treated_as_empty_not_as_fatal`
断言文件损坏时退化为空记录而不是崩溃。

### 3.4 人工固定地址

`./start.sh --source http://<ip>/stream` 仍然是最高优先级的**显式**输入：
- `start.sh` 把它写进 `run/camera.txt`（提示）；
- `run-vision.sh` 把它原样传给 `main.py`，`main.py` 在显式模式下**不启用发现**（见 §5）。

即：人工指定 → 一直用它；不指定 → 发现说了算。

---

## 4. 地址解析入口

```
device_registry.Resolver.resolve()  ->  Resolution(host, source, state, device, reason)
```

优先级（`Resolver.resolve`）：

1. `verified` 的设备（唯一一个时）
2. `discovered` 的设备（唯一一个时）
3. `camera.txt` 的提示（标记 `camera-txt`）
4. 编译期默认地址（标记 `default`，`verified=False`）

**不再有任何模块自己解析地址。** 审计里的三份实现（`board_address` / `_board_address` / `_find_board`）
已收敛为 `serve.board_resolution()` + `_board_address()`（后者是前者的兼容包装）。

---

## 5. 消费者迁移矩阵

| 消费者 | 之前 | 现在 | 证据 |
|---|---|---|---|
`BoardPoller`（`/api/diag`） | 每拍重解析（已正确） | 改为走 `Resolver` | `serve.py:949`；`test_the_address_is_resolved_every_time_...` |
`OverviewSources`（总览页 mag/RFID） | **构造时一次** | `_board_base()` 每拍重解析 | `test_the_overview_sources_re_resolve_between_ticks`（还原旧实现→失败） |
`mag_baseline.MagPoller` | 构造时传入完整 URL | 支持 `resolver=`，每拍 `current_url()`；无可信地址时**不轮询** | `test_the_magnetometer_poller_re_resolves`、`..._does_not_poll_a_guess` |
`main.py` / `MjpegHttpReader` | `_reconnect()` 重连同 URL | `resolver=` 在每次重连前重解析；`source_switches` 计数 | `test_the_vision_reader_follows_the_address_it_is_given` |
`run-vision.sh` | `SOURCE="${1:?...}"` 钉死 | 默认 `auto`，交给 `main.py` | §6 |
`start.sh` | 解析一次地址并写 `camera.txt`，之后冻结 | 传 `auto`；`find_camera()` 只作为**提示** | §6 |
`run.sh` | `camera.txt` → 硬编码 | 不变（一次性手动启动，提示文件即其输入） | — |
`tools/beacon.py` | 地址算一次 | 每轮重算；接收回复；唯一写者 | `test_S2_the_pc_address_is_recomputed_every_round` |
`camera_watch.sh` | 另一台机器的绝对路径；冒充满血 supervisor | 路径由脚本位置推导；**明确标注为手动工具**，不进 `start.sh` | `test_S14_the_vision_supervisor_is_run_vison_only` |
`label_server.py` / `tools/bench/*` / `tools/rfid/*` | 各自的 `--host` 默认值 | 保留（一次性台架工具），默认值仍是候选；`serve` 的文档把它们列出来 | 见控制台工具表 |
端口 | `serve.py` / `qr_data.py` / `start.sh` / `live_view.py` 各写一份 | `vision/src/service_ports.py`；`start.sh` 导出环境变量 | `test_S15_the_ports_are_declared_once` |

### 5.1 唯一 supervisor 与唯一写者

- vision 的 supervisor 只有 `tools/run-vision.sh`（由 `start.sh` 管理）。
- `tools/camera_watch.sh` 保留但**不是**启动流程的一部分；它是"发现彻底不可用"时的手动工具。
- `run/devices.json` 只有 `beacon.py` 写；`run/camera.txt` 只有 `start.sh` 写。
  `test_S14_*` 与 `test_only_the_beacon_owns_the_registry_writer` 会失败于任何回归。

---

## 6. 视觉连接生命周期

`main.py` 有三种输入模式，只有第一种跟发现：

| 模式 | 触发 | 地址行为 |
|---|---|---|
**auto** | 不给 `--source`，或 `--source auto` | 每次重连前用 `Resolver` 重解析；地址变了就换过去 |
**explicit** | `--source http://...` | 原样使用，**永不替换** |
**still / 本地** | `--source *.jpg` 或数字索引 | 原样使用，**永不替换** |

[源码确认] `main.py` 的 `source_is_auto` 决定是否把 `_discovered_stream_url` 作为 `resolver=`
传给 `open_camera()`；`MjpegHttpReader._resolve_new_url()` 在 `resolver is None` 时直接返回 `None`。
`test_S12_*` 两条用例分别锁住这两个方向。

**"连上"不等于"恢复"**：`StreamStats.connected` 是 socket 状态；`frames`/`last_frame_age_s` 是画面状态。
地址切换后，只有**解码到新地址的帧**才让 `frames` 增长。
`test_the_vision_reader_follows_the_address_it_is_given` 断言的是 `frames` 增长，不是 `connected`。

**旧地址仍能响应但已不是目标设备**（S5）：因为身份来自 `device_id`，
新设备在同一地址上会得到**不同的记录**，两者同时存在时状态是 `ambiguous`，
`Resolver` 返回空地址并说明原因（`test_the_same_address_with_a_different_device_is_a_different_device`）。

---

## 7. 固件侧

`led.c`、`qr_dynamic.c`、`ota.c` 继续每轮调 `discovery_url()`，**没有改动**其业务逻辑。
本轮固件改动只有 `discovery.c`：

- 收到请求 → 单播回复（限速 1 Hz、≤320 字节、拒绝 ` REPLY` 包）
- `discovery_device_id()`（Wi-Fi MAC）
- `/api/diag` 的 `identity` 增加 `device_id` / `device_type` / `discovery_proto`，
  `beacon` 增加 `replies` / `last_reply_age_ms` / `replies_suppressed`

**未改动** [按 §6 要求]：LED 颜色/亮度/映射/过期保护、QR 内容与失效原则、OTA 升级保护、
RFID/地磁业务规则、道闸控制。

固件 host 测试断言了回环规则（`tools/tests/diag_json_test.c`）：
`strstr("PARKINGLOT/1 REPLY {}", DISCOVERY_REPLY_TAG) != NULL` 且普通请求不含它。

---

## 8. 场景验证（S1–S15）

测试文件：`vision/tests/test_address_management.py`（39 项）+ 现有 P0015 集成测试。

| 场景 | 用例 | 结果 |
|---|---|---|
S1 正常双向发现 | `test_S1_a_beacon_reply_records_the_device`、`test_S1_the_board_still_learns_the_pcs_address` | ✅ 真实 UDP socket |
S2 PC 地址变化 | `test_S2_the_pc_address_is_recomputed_every_round`（含 /28 → .15） | ✅ |
S3 板子地址变化 | `test_S3_the_registry_follows_the_device_to_a_new_address`、`test_the_vision_reader_follows_the_address_it_is_given`（两个真实 MJPEG 服务器） | ✅ |
S4 双方同时变化 | S2 + S3 的组合；`Resolver` 无状态、每次重读 | ✅（机制上） |
S5 旧地址有别的设备 | `test_the_same_address_with_a_different_device_is_a_different_device` | ✅ 状态 `ambiguous`，不选 |
S6 重启换 IP 仍识别 | `test_S6_a_device_that_restarts_on_a_new_address_is_the_same_device` | ✅ |
S7 多设备不静默选 | `test_S7_two_devices_answering_do_not_get_chosen_between` | ✅ `best()` 返回 None |
S8 Beacon 丢失/恢复 | `test_S8_a_device_that_stops_answering_becomes_stale_and_then_recovers` | ✅ 恢复靠新观测 |
S9 发现≠可达 | `test_S9_a_discovered_address_is_not_a_verified_one`、`test_S9_http_answering_is_not_the_same_as_the_right_device` | ✅ |
S10 HTTP 正常但无帧 | `test_camera_distinguishes_a_stall_from_a_disconnection`、（P0015）`test_S2_*` | ✅ 不报视觉恢复 |
S11 旧固件 | `test_S11_a_beacon_without_replies_leaves_the_consumer_on_the_hint` | ✅ 降级到提示，状态非 verified |
S12 显式输入不被覆盖 | `test_S12_an_explicit_source_is_not_replaced_by_discovery`、`test_S12_auto_mode_does_replace_the_address` | ✅ |
S13 手机页面 | 见 §10（提示文案，非自动迁移） | ✅ 文档 + 页面提示 |
S14 进程生命周期 | `test_S14_the_vision_supervisor_is_run_vison_only`、`test_only_the_beacon_owns_the_registry_writer` | ✅ |
S15 端口一致性 | `test_S15_the_ports_are_declared_once`、`test_S15_an_inconsistent_port_is_reported`、`test_start_sh_exports_the_ports_it_uses` | ✅ |

**反向验证**（旧实现必须失败）：把 `OverviewSources`、`beacon.payload()`、`MagPoller.current_url()`
分别还原成"只算一次"，对应用例立即失败（3 + 1 项）；恢复后全绿。

**全量回归**：`pytest vision/tests` → **620 passed, 3 skipped**；
`tools/tests/run.sh` → 7 组（新增回环断言）；`node nav_*` → 3 组全绿。

---

## 9. 信任边界（必须明说）

- 协议是**明文 UDP**，没有签名、没有挑战应答、没有加密。
- `device_id` 是 MAC，**可伪造**。声称"设备身份"仅指"同一台机器"，不指"可信机器"。
- 适用场景：受信任的停车场局域网。**不适用**于开放/敌对网络。
- 任何人能发广播就能让板子把 LED/QR/OTA 指向自己（OTA 有 manifest HMAC 兜底，LED/QR 没有）。
- 这一轮**没有**引入认证，也没有假装引入了：`/api/diag` 的 `identity` 与
  `docs/p0016-*` 都写的是 identity，不是 authentication。

---

## 10. 手机页面的恢复边界

保持不变，也不承诺改变：

- 页面用**相对路径**（`/api/route`、`../out/state.json`）和 `location.hostname`；
- PC 换地址后，已打开的页面把请求发往**旧地址**，全部失败，刷新也不会好；
- 二维码内容来自**请求的 Host**，而板子用 beacon 学到的地址去请求，所以**面板上的码是对的**；
- 唯一的恢复方式是重新扫面板上的二维码或手工输入新地址。

[待现场] 页面目前没有"本页地址可能已失效"的提示文案。这不在本轮批准的范围内
（§9 只要求"明确提示重新扫码"的边界说明，见审计 §7.3 与本文档），因此**本轮未改页面**，
仅在此记录为已知限制。

---

## 10b. 整改（设备身份绑定与地址切换闭环）

审计通过后的一轮整改，按"生产链路必须真的走通"补齐：

### 目标设备绑定

`run/target.json`（`p0016.target/1`），**只有 `tools/bind.py` 写**。它与 `run/devices.json`
分开：后者是**观测**（谁在应答、在哪、何时），前者是**决定**（这块场地要跟哪块板子）。
合在一起就意味着发现服务会重写操作者的选择。

- 没有绑定时，Resolver 只接受"唯一可证明身份的设备"；多台 → `ambiguous`，不选。
- 有绑定时，**只解析绑定的那台**。A 离线、B 上线、A 记录过期 → 答案永远是"A 不在了"，
  不是"现在跟 B"。换绑是操作者跑 `./tools/bind.py <id>`。
- `esp32-unknown` 这类占位 id 拒绝绑定（`is_provable_id`）。
- `./tools/bind.py --auto` 只在一台可见时成立；多台时**拒绝**并列出候选。

### 请求关联

请求带 `req`（每轮一个），固件原样回传（`copy_request_id`，只允许 `[A-Za-z0-9._-]`，
非法即不回传）。PC 只接受**自己发过、且未超时（6 秒）**的 id；重复应答按
`(device_id, req)` 去重。协议版本必须为 2，类型必须为 `camera`。

这是**关联**，不是认证：伪造的应答可以带上有效 id。它挡的是过期/延迟/意外/重复的包，
以及"看起来像应答就刷新记录"这种懒惰。

### 消费者拿到的是 Resolution，不是 URL

`Resolution` 带 `device_id / host / generation / source / state / bound_id`，以及两个能力判断：

| 判断 | 含义 |
|---|---|
`allows_probe` | 值得发 HTTP 请求（verified / discovered / stale） |
`allows_business_data` | 可以作为**本场地**的数据展示（必须 verified **且** 是绑定设备） |

`BoardPoller` 现在按 `signature() = (device_id, host, generation, state)` 缓存文档：
签名一变，旧文档立即丢弃；不可探测时返回空地址，不再留着旧地址。

### 视觉主动切换

`MjpegHttpReader.check_source()` 由主循环每次迭代调用（watchdog 节流），不再只依赖
`_reconnect()`。所以**旧连接仍在供图**时也会切换；切换时清空待消费帧
（`frames_discarded_on_switch`），只有新地址**解码出帧**才算恢复。`source_effective`
由 reader 回填，不再是启动时的字符串。

### 代次与观测缓存

| 缓存 | 清理时机 | 保留 |
|---|---|---|
地磁 `_readings` | `signature()` 变化（设备或代次） | `_scales`（来自传感器量程，不是样本） |
`BoardPoller._document` | 签名变化 / 不可探测 | — |
MJPEG `_pending` | 切换地址 / 不可探测 | 统计计数 |
baseline / 标定 / 业务配置 | **永不清理** | — |

重启用例：板子重启后 `reads` 从 1 开始，其中"与上一次相同即视为重复"的去重逻辑会因为
代次变化被清空缓存而重新计数，不会被误判为旧样本。

### 端口

`Beacon.payload()` 从 `service_ports` 取 `HTTP_PORT`/`OTA_PORT`；测试用真实函数 + monkeypatch
验证非默认端口（9010/9000）会传导到 payload 与二维码。

### 真机验证（板子回来了）

| 项目 | 结果 |
|---|---|
| 固件 0.3.2 通过 OTA 刷入 | ✅ `sha256 844b31bf…`，`Firmware 0.3.2 (slot ota_1)` |
| `GET /api/diag` | ✅ 200 / 2493 B |
| `GET /api/camera-diag` | ✅ 200 |
| `identity.device_id` | ✅ `esp32-14c19f28a1c8`（Wi-Fi MAC）|
| `beacon.replies` / `replies_suppressed` | ✅ 7 / 6（限速生效）|
| LED pipeline | ✅ 四阶段全 `ok`，`in_flight=false`，`mode=business`，48 车位 44 空 4 占，`rmt.ok=1` |
| 相机 | ✅ 12.9 fps，`vsync` known，avg 36.0 ms |
| 地磁 | ✅ `ok`，4 通道 |
| RFID | `no-data` / `never`（读写器未接，符合桌面状态）|
| PC 双向发现 | ✅ `run/devices.json`: `esp32-14c19f28a1c8 192.168.3.118 fw 0.3.2 gen 1` |
| PC 绑定 | ✅ `./tools/bind.py --auto` → `run/target.json` |
| PC 诊断 `address` 分区 | ✅ `verified` / `beacon-reply` / `device_id` 齐全 |
| 地址变化传播 | ✅ 手工改记录到 `127.0.0.1`，`generation 1→2`，诊断与 Resolver 同步跟随；改回后恢复 |

### 真机发现的两个固件缺陷（都是这次才有板子能发现的）

1. **`max_uri_handlers = 8` 但注册了 9 个路由** → `/api/camera-diag` 与 `/api/diag` 的注册
   失败（各打一行错误后继续跑）。**`GET /api/diag` 在 0.3.0 上一直是 404**，聚合诊断从未在
   现场工作过。→ 改为 12。
2. **快照在 poll 中途不一致**：`mode` 来自上一次完成的 pass，而 pipeline 已被
   `begin()` 重置，于是出现"`mode=business` 且四阶段 `not-reached`"这种自相矛盾的读数。
   → 增加 `led_diag_state_end()`，读侧只报**最后一次完成的 pass**，并带 `in_flight` 标志。

0.3.0 / 0.3.1 都没有 `req` 回传，PC 会按"未关联"拒收它们的应答——这是**有意的**：
旧固件仍能收到 beacon、LED/QR/OTA 继续工作，只是 PC 端不会把它的应答当成有效发现，
状态显示为 `camera-txt`/`default` 候选（S11）。

---

## 10c. 收口（业务准入与连接生命周期）

### 准入在生产者里生效

| 判断 | 谁用 | 效果 |
|---|---|---|
`allows_probe` | Resolver 内部、候选探测 | 值得发一次 HTTP（verified / discovered / stale）|
`allows_business_data` | 各消费者 | 只有 **verified 且是绑定设备** 的数据可以当成本场地的数据 |

`Resolver._resolve_bound()` 在绑定设备 `stale` 时会**探测**地址：若那里换成了别的设备
（`device_id` 不符），返回 `address-taken` 且**不给地址**——"B 占了 A 的旧地址"从此不是"A 换了地址"。

候选地址（`camera-txt` / 编译期默认）会先过 `probe_identity_cached()`（每地址 30 秒一次，有界缓存），
确认身份后落成 `http-probe` 记录；确认不了就只是 `discovered`，不能当业务数据。

### MJPEG 生命周期

- `check_source()` 的节流分支**返回上一次的结论**，不再默认 `True`（旧代码会让"无效"在下一拍被翻回来）。
- 无有效目标时 `read()` 直接返回 `None` 并清空队列；入队侧也拒绝（`_last_valid` 为假时）。
- **epoch**：每次 `force_reconnect()` 在同一把锁里递增；帧以 `(epoch, frame)` 入队，
  `read()` 丢弃旧 epoch。旧连接在途的解码因此进不了新队列。
- pump 在锁内取 `resp` 局部引用，`force_reconnect` 从别的线程关掉响应不会再让 pump 崩
  （现场发生过：`AttributeError: 'NoneType' object has no attribute 'read'`，vision 进入重启循环）。
- 无有效输入时**仍发布** `UNKNOWN` 状态（`write_state(stall=STALE_AFTER_S+1)`）并写诊断，
  不再 `continue` 跳过 —— 灯带与导航因此能正常进入失效链路。

### 代次

`Resolution.signature()` = `(device_id, host, generation, state, bound_id, allows_business_data)`；
绑定/解绑会改变它。缓存在签名变化时清理：

| 缓存 | 动作 |
|---|---|
`BoardPoller._document` | 丢弃；并核对响应里的 `identity.device_id` 是否等于解析出的身份 |
`MagPoller._readings` | 清空（`_scales` 保留）；请求开始与响应接纳各核对一次代次，在途响应计入 `stale_responses` |
`rfid_presence.Presence.tags` | 清空并重置帧计数门限（同一地址重启后计数器归零不会被当成"重复"）|
`MjpegHttpReader._pending` | 按 epoch 丢弃 |

### 诊断里的三个地址

`/api/diag` 的 `pc.input`：`target_url`（在问谁）/ `connected_url`（socket 在哪）/ `last_frame_url`
（最后一帧从哪来）。三者分开才有意义——切换已决定但还没连上时，它们本来就不同。

### 真机验收（0.3.3，`192.168.3.118`）

| 项目 | 结果 |
|---|---|
固件 | **0.3.3**，`sha256 2431ef76ef3b5b69ce7cf693c71984ebec0a59a0973d9068ea2df0b04fbbda30`，经 OTA 刷入 |
双向发现 | ✅ `run/devices.json`: `esp32-14c19f28a1c8 @ 192.168.3.118, fw 0.3.3`；`beacon.replies` 持续增长 |
身份确认 | ✅ 板子与 PC `address` 分区的 `device_id` 一致，`state=verified` |
地址变化 + 恢复 | ✅ 记录指向不可达地址 → `target_url` 变、`connected_url` 空、`last_frame_url` 保留、48 车位 `UNKNOWN` 且**状态文档仍在发布**（age 0.88 s）；写回真实地址后帧恢复，**PID 54766 未变** |
断开语义 | ✅ 期间 `reconnects` 未增长（没有 socket 可开），`frames_from_stale_connection` 反映切换 |
LED 链 A（文档正常但全 UNKNOWN） | ✅ `mode=dark-unknown`、`status=ok`、`pipeline` 四阶段 `ok`、`bays.unknown=48`、`rmt.ok=1` |
LED 链 B（板子取不到文档） | ✅ `mode=dark-stale`、`status=stale`、**`pipeline.http=failed` 且其余 `not-reached`**、`last_http_ok_age_ms` 14→18→22 s；恢复后 `business/ok` |
诊断一致性 | ✅ 板子 29.1 fps / PC 接收 24.1 fps；48 车位 47 空 1 占两边一致；地磁 `ok` 4 通道；`in_flight=false` |

**真机发现并修掉的三个固件/PC 缺陷**（都是这一轮才暴露的）：

1. `led.c` 的失败分支**没有调用 `led_diag_state_end()`**（Wi-Fi 断分支还重复调了两次），
   于是板上 `in_flight` 永远 `true`、pipeline 冻结在最后一次成功 —— 正是我上一轮加的这个字段在现场露馅。
   → 补上并去掉重复（0.3.3）。
2. `force_reconnect()` 与 pump 线程的竞态：pump 在锁外解引用 `self._resp`，被判空后崩溃，
   现场表现是 **vision 每换一次地址就重启一次**。→ 锁内取局部引用。
3. `stats.url` 之前根本不存在（`main.py` 读它），`source_effective` 因此从未更新过。→ 加字段并维护它。

### 仍未验证

- **真实 DHCP 换地址**：需要 Owner 在路由器上操作；本轮用"记录指向不可达地址"验证了同一条链路，
  但按 §7 要求，**手工改 generation/地址不作为真实换 IP 的证据**。
- **热点/访客网络广播转发**：需要换网络。
- **ESP32 内存**：`/api/diag` 不暴露 heap，需要 USB 串口日志。
- **两台同类设备的真机歧义**：只有一块板子。
- **物理断电重启**：需要 Owner 拔电。

---

## 10d. 结案修正（准入落到生产者，准入在响应接纳时再核对一次）

上一轮把 `allows_business_data` 写进了 `Resolution`，但**生产者仍在用 `allows_probe` / `usable`**
取业务输入：`main.py` 的 `/stream` 地址、`serve.py` 概览页的地磁与 RFID。判断写好了却没生效，
等于没有。本轮把五处接线补上，并逐条做了"撤掉修正就失败"的反向验证。

| 位置 | 之前 | 现在 | 为什么 |
|---|---|---|---|
| `main.py` `_discovered_stream_url()` | `allows_probe` | `allows_business_data` | 发现模式喂的是**业务**管线，候选地址值得看一眼，不值得当成这场地的相机 |
| `serve.py` `_board_base()` | `usable` | `allows_business_data` | 概览页的地磁/RFID 卡片是本场地的数据，不是"这台机器能连上谁" |
| `serve.py` `rfid()` | 把**请求前**的签名交给 `update()` | 响应到达后**重新解析**，比对代次 + 准入 | 用请求前的快照去比对，比的是自己；在途期间换板子看不见 |
| `diagnostics.py` `BoardPoller._fetch()` | 只比对 `identity.device_id` | 响应接纳时再解析一次：身份、代次、准入，缺一不采纳；计入 `late_responses` | 同一类在途问题，只是消费者不同 |
| `diagnostics.py` `BoardPoller` 身份缺失 | 无 `device_id` 也算可用 | **不采纳**（"连得上"不等于"是我们的板子"） | 旧固件分支被写成"兼容"，实际是盲接 |
| `device_registry.py` `Resolver._probe_candidate()` | 探测成功后 `Writer().note_device()` | **不写记录**，只在本次解析里用 | 记录是发现服务的观测，写者只能有一个；读者顺手改文件是"两个写者"换了个安静的样子 |

两个反例（本轮新增用例）：

- **已验证但未绑定**的设备：`allows_probe=True`、`allows_business_data=False` → 不给视觉输入，
  概览页也不显示。
- **记录有效但地址已被别人占用**：A 的记录还在有效期内（1 秒前 verified），地址上答话的是 B
  → 解析返回 `address-taken` 且**不给地址**，业务准入为假。

  ⚠️ **撤回上一轮的说法**：这条用例当时并没有覆盖它声称的场景 —— 它把时钟推到
  `STALE_AFTER_S + 2`，解析走的是**本来就带探测**的 stale 分支，"记录仍在有效期内"恰恰没被测到，
  verified 分支里**根本没人问地址上是谁**。测了别的东西的用例比没有用例更糟：它让缺口看起来已被覆盖。

旧固件（无 `identity` 端点，永远无法 `verified`）的独立路径是**显式地址**：`--source` 时不接
`resolver`，既不探测也不拒绝（`./start.sh --source http://<board>/stream`）。拒绝信息里会直接给出
这一行，而不是只说"not admitted"。

### 发布结果与输入失效是两件事

`record_diagnostics(..., publish_error=...)` 只管**写入**结果；`input not trusted` 属于输入事实。
之前 `main.py` 在没有可信输入的分支里把输入原因塞进 `publish_error`，于是"故意写入了一份 UNKNOWN
文档"被记成一次**发布失败**——健康的上报器看起来坏了，而真正出问题的地方（输入）反而不显眼。

现在：`publish_error` 只取 `publish_failure[0]`（writer 自己的错误），输入原因走
`record_diagnostics(..., input_error=f"input not trusted: {reason}")`，由它写进
`runtime_diag.json` 的 `input.last_error` 并在**同一次** `diag.publish()` 里落盘。
顺序很重要：`note_input_error()` 之后再 publish 才看得见，否则文档里留下的是计数器那句
"no new frame for 3.0 s"。

真机对照（未绑定 → 重新绑定，`esp32-14c19f28a1c8 @ 192.168.3.118`）：

| 时刻 | `address.current.business` | `input.last_error` | `publish.ok` | `parking_state.json` |
|---|---|---|---|---|
| 未绑定 | `False` | `input not trusted: no usable address; the current input is not trusted` | **`True`**（0 失败） | 48 车位全 `UNKNOWN`，0.6 s 新 |
| 重新绑定 12 s 后 | `True` | `''` | `True` | 44 空 / 4 占，0.8 s 新 |

### MJPEG 的计数在接纳处，不在解码处

`_decode()` 曾经自己 `stats.frames += 1` 并刷新 `last_frame_at`，于是**被拒绝的旧 epoch 帧**
也在刷新"有帧到达"——诊断显示每秒 20 帧、消费者实际拿到 0 帧。现在解码只解码，
计数与时间戳只在 `_accept()` 里、在 epoch 与准入都通过之后移动；`_pump_once()`（非线程后端）
也走同一条 `_accept()`，不再往队列里塞裸帧（那是 tuple 契约的另一半，之前只修了线程后端）。

恢复的定义也收紧了：**已接纳的地址** + **该地址上真的来了一帧**。`check_source()` 在切换后
返回 `False`（原因 `waiting for a frame from <url>`），`_accept()` 接受第一帧时才把状态翻成有效。
顺手补掉一个只有真实线程才会暴露的窗口：`force_reconnect()` 现在**先关连接、再换代次**，
否则 pump 可能在新代次下读到旧 socket 的帧，把它当成新目标的第一帧、确认一次并未发生的恢复。

---

## 10e. 补漏（有效期内也要确认身份；地址三态；代次不串场）

上一轮的三件事没有做实，这一轮补上。三处都是"判断写好了但没接到会出问题的地方"。

### ① 新业务连接确认目标身份，冲突立即撤销

`_resolve_bound()` 只在 **stale** 分支里问"这个地址上是谁"。verified / discovered 分支直接放行 ——
所以"记录还在有效期内、但地址已经换人"这件事，生产代码里从来没有检查过。

现在两个分支走同一个判定 `_identity_conflict(bound_id, host, device, now)`：

| 探测回答 | 结果 |
|---|---|
| 别的 `device_id` | `address-taken`：不给地址，`allows_probe` 与 `allows_business_data` 全为假 |
| 就是绑定设备 | 正常放行 |
| 没答话 / 超时 / 无 identity | **不算冲突证据**（单槽板子忙不等于换了板子），按记录放行 |

**有界**：`probe_identity_cached` 每地址每 `PROBE_BUDGET_S`（30 s）一次。实测 101 次 `resolve()` 只发
**1 次** HTTP：首次 0.162 s（就是一次真探测），其后每次 0.28 ms。相对 `BoardPoller` 已有的 1 次/秒是
3% 的增量。

**撤销要留得住**：`_address_conflicts[(device_id, host)]` 记住"谁占了那个地址"，于是"下一次探测
超时"不会把刚撤销的地址放回来（fail closed）；反过来，只有**绑定设备自己又在这个地址上答话**才清掉
它 —— 撤销是硬的，但不是永久的，不需要重启。记忆是每进程的（一个安装一块板子），测试里每个 sandbox
会清空。

### ② `_reconnect()` 不再把"无可用目标"当成"地址没变"

`_resolve_new_url()` 用 `None` 同时表示"地址没变"和"没有可用地址"，于是 pump 在目标被判不可信之后
继续重连那个地址：连接看起来活着，帧一张都进不来（每一张都被准入拒掉）。

现在是三态 `_next_url() -> ("keep" | "switch" | "none", url)`：

- `keep` —— 地址没变（或显式输入，从不重解析）；
- `switch` —— 换地址，换代次、丢队列、撤销"已确认"；
- `none` —— **不建连**：撤销准入、丢弃队列、关闭连接、按原节拍重试并说明原因。

恢复仍是"已接纳 + 真帧"，并且 pump 自己在未接纳时会调一次 `check_source()`（带节流），
所以恢复不依赖"恰好有调用方在跑"。

### ③ 地磁判定不串代次

`MagJudge` 换代次时现在连 `_last_result` 一起清：那句
`no new sample; holding the last judgement` 的前提是**同一台设备仍在同一片磁场里**，跨代次保留就等于
用上一块板子的判断替这一块作答。

`MagPoller.snapshot(now, signature=...)` 只交出**该代次**的读数（`_meta.same_target`）：polling 与
判定跑在不同节拍上，换代次到下一次采样之间缓存里还是上一块板子的样本。serve 用**同一个** signature
取快照、喂判定 —— 两次独立解析可能不一致，而窗口一旦拿着旧样本打开，第一句判断就已经错了。

### 真机对照（板子在线，`esp32-14c19f28a1c8 @ 192.168.3.118`）

重启后 25 s：`address.current` = `state=verified / business=true`；视觉 964 帧、
`last_frame_age 0.01 s`；诊断 `board observed (1.1 s)`；地磁四车位 `CHANGED` 且带 delta；
`publish.write_ok=true`、0 次失败。启动最初一两秒地磁显示 `channel N not reported` 是**新代次还没
采到样本**，比之前"拿上一块板子的判断回答"要好。

---

## 10f. 现场反馈：`main.py` 单独跑 / `start.sh edit` 会"卡死然后自己退出"

现象（用户报）：`python vision/src/main.py` 和 `start.sh edit` 都会莫名卡住，过一会儿自己强退。

两个缺陷叠在一起，因果关系很直接：

**① 能连上的板子被拒绝（准入判据少了一条证据链）。** 绑定记录 20 s 没有 beacon reply 就变 stale，
而 `start.sh edit` 会**停掉整套服务**（含 beacon），单独跑 `main.py` 时也根本没有 beacon —— 于是
`allows_business_data=False`，视觉**拒绝自己的板子**，而那块板子正把画面送进我们的 socket。
`_resolve_bound()` 的 stale 分支本来就已经在做身份探测，只是把"探测答案是绑定设备"这个结果丢掉了。
现在它算**准入证据**（`source=http-probe`、`state=verified`、理由里写清"no beacon reply for N s"）：
beacon 说的和探测说的是同一件事，一个近、一个实时；记录本身仍然不被写。

**② 拒绝分支不泵 GUI 事件（这才是"卡死"）。** 没有可信输入时那个分支只
`if args.headless: time.sleep(0.05)` 然后 `continue` ——**窗口模式下从不调用 `cv2.waitKey`**：
画面冻住、键盘失灵、macOS 转彩球，只能强杀。下面那个"还没有帧"的分支一直有这行（注释里写着
上次修过同样的问题），拒绝分支漏了。恢复之后 `read()` 返回 `None` → 走"还没有帧"分支 →
`> 20 s` → `error: no frames at all` → break，这就是"过了一会自己强退"。

复现与验证（真机，`esp32-14c19f28a1c8`）：

| 场景 | 修复前 | 修复后 |
|---|---|---|
| beacon 停 27 s，`main.py --headless` | 每秒两行 `camera: target not admitted (stale: ...)`，从未开流 | `source: http://192.168.3.118/stream (discovered: http-probe, verified, device esp32-14c19f28a1c8)`，45 fps |
| 同上，`main.py --window` | 窗口冻结（无 waitKey） | 进程存活、20 fps、可 q 退出 |
| beacon 停 + 地址上没人答话 | 拒绝 | 仍拒绝（`registry-stale`，`allows_probe` 但仍不给业务数据） |
| 重新 `./start.sh start` | — | 四个服务 up，`beacon: running`，13 占 / 35 空 |

顺带说明：这也让 beacon 从"视觉输入的硬依赖"退回"发现与地址变化的来源"。`start.sh edit`
不必再为视觉而保留 beacon，但它停掉整套服务仍有别的代价（`serve` 无状态源），所以没有改。


---

## 11. 未验证（HARDWARE BLOCKED）

| 项目 | 状态 |
|---|---|
固件 0.3.2 编译 / 发布 / 刷入 | ✅ `0x15c830`，`sha256 844b31bffe451dc852e4030c0342c30e046577300c932953452566a2b1ee3450`，真机 0.3.2 |
真机双向发现与绑定 | ✅ 见 §10b |
真机 `/api/diag`、`/api/camera-diag` | ✅ 200 |
热点/访客网络是否转发广播 | ❌ **仍未验证**（本机在家庭路由器上，无法切换环境） |
两台同类设备的真机歧义场景 | ❌ 只有一台板子；逻辑用两台 fake device 覆盖 |
ESP32 内存对比（改前/改后） | ❌ 未做（需要串口日志） |
`POST /api/bench` 对视觉帧率的影响 | ❌ 未做 |

**主机测试通过 ≠ 硬件验收通过。** 真机验收清单见 §12。

---

## 12. 现场验收清单

```bash
# 1) 板子在网
ping -c 3 192.168.3.118 ; curl -s -o /dev/null -w '%{http_code}\n' http://192.168.3.118/

# 2) 刷 0.3.0（或让板子自己拉）
curl -s -X POST http://192.168.3.118/api/ota/check
curl -s http://192.168.3.118/ | grep -oE 'Firmware</td><td>[0-9.]+'      # 应为 0.3.0

# 3) 双向发现：beacon 日志里应出现 device
./start.sh
./start.sh logs beacon      # 期待: device esp32-xxxxxxxxxxxx at 192.168.3.118 (firmware 0.3.0, proto 2)
cat run/devices.json | python3 -m json.tool | head -20

# 4) 板子换了地址（路由器改 DHCP 或重启板子）
#    期待: beacon 日志 "device ... moved A -> B"，run/devices.json 的 generation 增加
curl -s http://127.0.0.1:8010/api/diag | python3 -c "
import json,sys; print(json.load(sys.stdin)['sections']['address'])"

# 5) PC 换地址（换 WiFi）
#    期待: beacon 日志 sending 目标变化；run/vision.log 里 source: ... (discovered: beacon-reply)
#          /api/diag 的 address.current.source == beacon-reply

# 6) 旧固件兼容（若手上有 0.2.89）
#    期待: beacon 无 reply；address.current.source == camera-txt 或 default，
#          state != verified，页面/诊断不声称"已确认身份"
#          业务输入会被拒绝（vision.log: "camera: target not admitted"），
#          要走 ./start.sh --source http://<board>/stream 这条显式路径

# 7) 准入与发布语义（约 30 秒，可回退；会让灯带短暂变暗）
python tools/bind.py --unbind
#    期待: address.current.business == False
#          pc.input.last_error 以 "input not trusted" 开头
#          publish.write_ok == True（写入 UNKNOWN 是成功，不是失败）
#          out/parking_state.json 48 车位全 UNKNOWN 且仍在刷新
python tools/bind.py --auto
#    期待: 12 秒内 business == True、frames 恢复、publish.write_ok == True

# 8) 地址身份冲突（台面上只有一块板子，所以用伪造的探测回答复现）
python3 - <<'PY'
import sys, time; sys.path.insert(0, "vision/src")
import device_registry as d
r = d.Resolver().resolve()                       # verified, business=True
d.probe_identity = lambda host, timeout=2.0: {"ok": True, "device_id": "esp32-ffffffffffff",
                                             "firmware": "0.3.3", "reason": ""}
d.forget_probe(r.host)
bad = d.Resolver().resolve()                     # 期待: address-taken, host=""
print(bad.state, repr(bad.host), bad.allows_business_data, bad.allows_probe)
PY
#    期待: address-taken, '', False, False —— 记录仍 verified（不改时钟、不改记录）
#    注意: 记忆只在"探测没答话"时兜底；板子自己在该地址重新答话就会清掉它
#    真实换板子：把另一块板子插到这个 IP 上，30 秒内同一条结论自然出现
```

---

## 13. 与审计 A–F 方案的差异（为什么没有照搬）

| 审计建议 | 实施 | 原因 |
|---|---|---|
A 删 `_find_board`、`OverviewSources` 重解析 | ✅ 做了 | 就是审计第一条 |
B `beacon.py` 每次重算地址 | ✅ 做了，并加了回复接收 | 只重算地址不解决"PC 不知道板子是谁" |
C `camera_watch.sh` 修路径、由 start.sh 管理 | 修路径 ✅，**不纳入启动流程** ✗ | 与"唯一 supervisor"冲突；`main.py` 现在自己跟随地址 |
D `run-vision.sh` 每次重启重读 `camera.txt` | 改成默认 `auto`，由 `main.py` 重解析 | 重启进程不是处理地址变化的正确手段（§5 明确要求） |
E 端口集中 | ✅ `service_ports.py` + `start.sh` 导出 | — |
F 回退地址标注为候选 | ✅ `source: default` + `verified: False` + 文档/诊断展示 | — |

审计没有预见、实施阶段补上的：**双向发现**（这是唯一能让 PC 知道"是谁"的机制）、
**单一写者**、**ambiguous 状态**。
