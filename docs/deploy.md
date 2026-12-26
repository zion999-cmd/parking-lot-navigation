# 从零部署：这个仓库里有什么、还需要自己做什么

仓库里有全部**源码**，但**不包含任何一台具体设备的现场数据**。直接在别处 `git clone` 之后，
代码能编译、单测能跑，但系统**不会立刻工作** —— 缺三样必须现场生成的东西。

本文说清这三样是什么、怎么生成、以及漏了会看到什么现象。

---

## 1. 仓库里有什么 / 没有什么

| 项 | 在仓库 | 说明 |
|---|---|---|
| 固件源码（相机/LCD/灯带/道闸/地磁/RFID） | ✅ | `firmware/esp32-s3-cam/main/` |
| PC 视觉代码 + 356 个单测 | ✅ | `vision/src/`、`vision/tests/` |
| HOG 模型（历史资产）| ✅ | `vision/data/hero_hog.yml`、`tools/hero_lab/hero_hog.yml`。**运行时不再加载** —— HERO 的位置来自 HSV+shape，朝向来自 `red_arrow`；HOG 已退出执行路径，保留只为可复现那段否决记录（见 `docs/hero-pipeline.md`）|
| HSV 标记参考轮廓 | ✅ | `vision/data/hsv_marker/reference_arrow.json` |
| 车位多边形（默认标定） | ✅ | `vision/config/parking_spots.json` —— 是**作者那张桌子**的标定 |
| **占用检测参考图** | ❌ | `vision/data/reference/reference.jpg` **必须自己拍**（唯一真正的运行时缺失）|
| **地磁标定样本** | ❌ | `vision/data/hsv_marker/calibration.jsonl`，按需重新采 |
| **HOG 训练数据集** | ❌ | `tools/hero_lab/data/`，重新训练才需要 |

被排除的原因：参考图、标定、数据集都是**某一台设备的测量结果**，不是源码，跟着仓库走只会误导。
（见 `.gitignore` 里的注释。）

⭐ **反过来说，有两个东西是「故意留着」的**：`vision/data/hero_hog.yml`（7.0 MB）和
`tools/hero_lab/hero_hog.yml`（4.2 MB）。它们**运行时不被任何代码加载**（HOG 已退出执行路径，
位置改由 HSV+shape 给出），保留是为了让 `docs/hero-pipeline.md` 第 9 节的否决结论**可复现** ——
`tools/bench/check_hog_removed.py` 用它们验证「HOG 一次都没被调用」。要清理时删掉这两个文件并加
`.gitignore` 即可，不影响 `hero-v1-static` tag。


---

## 2. 新克隆后必须做的三件事

### 2.1 拍参考图（不做则占用检测完全失效）

```bash
./start.sh edit          # 打开实时窗口，车库画面
# 把 48 个车位全部清空，然后按 r
```

生成 `vision/data/reference/reference.jpg`。

⚠️ **漏了会看到**：48 个车位全部 `changed_ratio = 0.000`、`state = EMPTY`，无论车上不上桌。
程序里 `ref MISSING - press r` 就是这个意思。

⚠️ **拍错会看到**：如果拍的时候桌上有车，之后所有车位都读 0（参考图里已经有车了）。
恢复办法：清空车位，重新按 `r`。

### 2.2 确认或重标车位多边形

```bash
./start.sh edit          # 切到 [ Parking Spots ] 层
```

- `a` Auto Detect 只**增加**候选，不会动已有工作
- `A` 把全部车位对齐到当前帧（相机漂移补偿，不增不删）
- 拖角、整体移动、`s` 保存

标定结果写进 `vision/config/parking_spots.json`（**这个文件仓库里有默认值，但几乎一定需要按你的桌子重标**）。

### 2.3 烧固件

```bash
cd firmware/esp32-s3-cam
idf.py build
idf.py -p /dev/cu.usbserial-XXXX flash      # 串口烧录
# 或者走 OTA：
cd ../.. && ./tools/ota-server/publish.sh 0.2.77
```

⚠️ **两件事**：
- 板子的 USB 口有两个（标 `TTL` 的是 UART0 桥，可用于烧录和日志；标 `OTG` 的是原生 USB，但
  **GPIO19/20 被 LCD 占用**，所以 OTG 口只能供电）
- `sdkconfig` 是**本地生成**的，不入库；`sdkconfig.defaults` 入库。第一次 build 会按 defaults 生成。

---

## 3. 启动与验收

```bash
./start.sh start --source http://<板子IP>/stream
./start.sh status
```

应看到：

```
serve    up        # 页面 http://127.0.0.1:8010
vision   up        # 主循环
ota      up        # 固件发布
state document: 0 s old, 48 bays
bays match the calibration
N occupied, M empty, 0 unknown
```

验收清单：

- [ ] `vision/out/parking_state.json` 每秒刷新
- [ ] `curl -s http://127.0.0.1:8010/out/parking_state.json` 里 `vehicle` 有位置
- [ ] `GET /api/mag`（板子）返回 4 条地磁
- [ ] `GET /api/rfid`（板子）返回标签表 + 每口计数
- [ ] `python -m pytest vision/tests -q` → 356 passed

---

## 4. 其余子命令

```bash
./start.sh edit                        # 前台跑 main.py（标定/看细节）
./start.sh label                       # 标注工具 http://127.0.0.1:8030
./start.sh logs vision                 # 看日志
./start.sh stop                        # 全停
```

`label` 有三种标定模式（下拉框）：

- **车框（4 角）** —— 旧的车位/车辆标注
- **特征块（自由多边形）** —— 点若干点、右键闭合
- **HSV 标定（点一下箭头）** —— 点箭头 → 按 S，把颜色/几何/三阈值结果写进
  `vision/data/hsv_marker/calibration.jsonl`（**这个目录被 gitignore**，属于现场数据）

---

## 5. 依赖

| 用途 | 需要 |
|---|---|
| 固件 | ESP-IDF v5.5 |
| 视觉 | Python 3 + numpy + OpenCV（`start.sh` 默认用 `PY_VISION`，可用环境变量覆盖）|
| 单测 | `pytest` |
| RFID/地磁测试工具 | 纯标准库 + OpenCV（`tools/rfid/*.py` 只用 termios/select，不需要 pyserial）|
| PDF 资料阅读（可选）| `pip install pypdf` |

`start.sh` 里的默认解释器路径是作者机器的（`/usr/local/Caskroom/miniconda/.../vision-dev/bin/python`），
换机器时用 `PY_VISION=/path/to/python` 覆盖。

---

## 6. 常见故障与对应现象

| 现象 | 原因 | 处理 |
|---|---|---|
| 48 个车位全 `EMPTY`，`changed_ratio` 全 0 | 没有参考图，或参考图里有车 | 清空车位后按 `r` 重拍 |
| 页面卡住不动、`state.json` 不刷新 | `serve`/`vision` 没起来 | `./start.sh status`，看 `run/*.log` |
| 相机初始化失败 → 板子重启 | 有别的驱动占用了 SCCB 的 I2C 控制器 | SCCB 在 **控制器 1**，地磁必须用**控制器 0** |
| 地磁读到的 |B| 差 20 倍 | 量程判断错误 | QMC5883P 的量程要按实测反推（25–65 µT 校验）|
| RFID 突然只回响应、不出标签 | 之前发过"连续盘点"命令，模块状态被改且**跨 ESP32 重启保留** | **给模块断电**，只重启 ESP32 无效 |
| RFID 全部 select 失败 | 选通帧漏了校验字节 | 帧长必须 9 字节：`BB 00 1B 00 02 01 <n> <sum> 7E` |

---

## 7. 硬件接线

| 外设 | 参考 |
|---|---|
| 相机 / LCD / 灯带 / 道闸 | `README.md` §17（含舵机供电实测）|
| 地磁（TCA9548A + 4× QMC5883P）| `docs/geomagnetic.md` |
| RFID（4 天线 UHF）| `docs/rfid.md` §8 |

**GPIO 占用**（源码与 sdkconfig 核对过）：相机 4–18、LCD 19/20/21/38/45/47、灯带 14、红外 39、
舵机 40、地磁 41/42（I2C0）、控制台 43/44（UART0）、RFID 1/2（UART1）、flash 26–32、
Octal PSRAM 33–37。真正空闲：0、3、46、48（其中 0/3/46 是 strapping 脚）。

⚠️ **外部 JTAG 不可用**（39/41/40/42 全被占用），**原生 USB 不可用**（19/20 被 LCD 占用）
→ **43/44 是唯一的烧录与调试通道**，任何新外设都不能占这两个脚。

---

## 8. 换一台电脑（或换一个网络）时

`192.168.3.102` 这类地址在仓库里只是**默认模板**：板子会用 UDP beacon（`CONFIG_DISCOVERY_PORT`，默认 9999）
找到 PC，然后改写 `QR_DATA_URL` / LED 状态 / OTA manifest 的 host。所以换机器本身不需要改固件，
但下面每一条都要成立，否则表现各不相同、都不像原因本身。

**启动后 60 秒内逐条确认：**

| # | 检查 | 命令 | 失败时的现象 |
|---|---|---|---|
| 1 | **Python 依赖装齐** | `python -c "import qrcode, cv2, numpy"` | **`serve` 起不来 → 屏幕 "QR unavailable"** ← 最容易漏 |
| 2 | beacon 在跑 | `./start.sh status`（`beacon up`）| 板子用回编译时的默认 IP → 页面/QR/OTA 全指向不存在的机器 |
| 3 | serve 在跑 | `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8010/` → 200 | 同上 |
| 4 | 本机在板子的网段 | `ipconfig getifaddr en0` | 板子上报 `PC_NOT_FOUND` |
| 5 | 板子 IP 与 `--source` 一致 | `./start.sh status` 里 `camera:` 一行 | vision 拉不到流，画面卡住 |
| 6 | QR 端点对 LAN 可服务 | `curl -H "Host: <本机IP>:8010" http://127.0.0.1:8010/api/qr` → 200 | 用 `127.0.0.1` 当 Host 会被**故意**拒成 400（`loopback Host is not reachable by a phone`）|

**一个真实的排查顺序**（2026-11-16 换第三台机器时走的）：

```
屏幕显示 "QR unavailable"
  → 红外正常、道闸正常        ⇒ 固件本地逻辑没坏，问题在 PC 侧
  → ./start.sh status         ⇒ serve DOWN
  → tail run/serve.log        ⇒ ModuleNotFoundError: No module named 'qrcode'
  → pip install qrcode        ⇒ serve up，QR 恢复
```

**先看 `run/serve.log` 的最后 20 行**，PC 侧的问题几乎都能在里面直接读到，不用去猜固件。

---

## 8b. 网络不通时，怎么让板子重新选 Wi-Fi

**板子自己会进配网门户，但只在两种情况下**：开机 60 s 连不上 AP（`STA_CONNECT_TIMEOUT_MS`），
或者连着的时候掉线满 5 分钟（`RECONNECT_FALLBACK_MS`）。**如果它"连着"一个没用的网络**——
会场 AP、塞满设备的热点——这两个条件都不会触发，它就钉在那儿了。2026-12 在会场实测到过：
板子 `wifi=connected`、RSSI −52 dBm，但 ping 一半丢包、RTT 1.6 s，画面 0.25 fps，
而且**没有任何办法让它换一个网络**（只能插 USB 敲串口）。

现在有三条路（0.3.4 起）：

| 方式 | 怎么做 | 什么时候用 |
|---|---|---|
| **BOOT 键长按 5 秒** | 按住板子上的 BOOT（GPIO0）不放，看到屏幕/日志进门户再松手 | **完全不需要网络** —— 网络坏了就靠这条 |
| HTTP | `curl -X POST http://<板子IP>/api/wifi/clear` | 板子还答话，但连的是错的那张网（手机浏览器也行）|
| 串口 | USB 连接，控制台里敲 `clearwifi` | 前两条都不方便时（老固件只有这条）|

三条路做的是同一件事：抹掉 NVS 里保存的 Wi-Fi，停掉 STA，起 SoftAP 门户（名字/网址见屏幕）。
BOOT 键是 `CONFIG_PROVISION_BUTTON_GPIO`（默认 0，-1 关闭）和 `CONFIG_PROVISION_BUTTON_HOLD_MS`
（默认 5000）；选 5 秒是刻意的——短了会在搬板子时误触，而误触的代价是板子离开当前网络。

⚠️ 板子进门户后**要有人重新选一次网络**才会回到线上（它不会自己选回去）。

---

## 9. 灯带不亮 / 只亮几颗 / 全黑

灯带的显示**不是**判断它好坏的依据 —— 板子在**拿不到状态**时会主动把灯带清黑（宁可黑，也不显示过期的绿）。
所以"全黑"有两个完全不同的原因，先分清再动手：

| 观察 | 含义 | 下一步 |
|---|---|---|
板子状态页 `OTA state: PC_NOT_FOUND` | 板子**找不到 PC** → 拿不到 `parking_state.json` → 灯带被清黑 ✓ | 检查 PC 的 `serve`(:8010) 和 `beacon` 是否在跑；确认状态页里的 `OTA server` 是**当前** PC 地址 |
板子状态页 `OTA state: OTA_AVAILABLE` + 灯带仍黑/只亮几颗 | 数据是好的 ✓，问题在**板子/灯带硬件** ✗ | 做下面的断电自检 |
**断电重启**时灯带整条做一次 `0→64→0` 呼吸（`CONFIG_LED_SELFTEST=y`）| 灯带、供电、数据线**都好** ✓ | 回到软件侧查（状态/映射）|
呼吸时只有开头几颗亮，或一个都不亮 | **供电或数据线** ✗ | 量 5V（48 颗全天亮度约 0.36 A，自检峰值约 0.7 A）、查 GND 共地、查 DIN 线 |

⭐ 实测踩过一次：`OTA_AVAILABLE` 正常、映射 48 条全部对得上、state 里 38 EMPTY + 10 OCCUPIED，
**逻辑上应全亮**，最后发现是**灯带的一根线断了** ✗ —— 所以硬件外观问题不要先在软件里找。

⚠️ 灯的"亮度上限"是 `CONFIG_LED_BRIGHTNESS=32`（约 1/8），这是为供电留的余量，不是缺陷。
