"""The smallest local service that lets the page ask for a route.

    python src/serve.py
    # then open http://localhost:8010/web/index.html and click a bay

It serves the static files and these small endpoints:

    GET /api/route?spot=38      ->  the route document, as src/plan.py writes it
    GET /api/route?clear=1      ->  the same document, saying there is no target any more
    GET /api/qr                 ->  current /go URL and QR module matrix

That is the whole of it. The handler reads the two contract documents, calls route.plan() and
writes out/route.json, the same call src/plan.py makes. No vision, no bay selection, no state
logic: the refusals come from the planner with its own codes, unchanged.

The clear form exists because a route document is only ever written, never removed: the bay
lights read out/route.json to decide which pixel is yellow, so a navigation that simply stops
would otherwise leave a target lit forever. The page calls it when it cancels or arrives.

The HTTP status stays 200 when the route is refused, deliberately. The document says whether
there is a route, through ok/code/reason; wrapping that in a status code would give two places to
look for one answer. A malformed request - no bay named - is a 400, which is a different thing
and worth distinguishing.

Why one server rather than an API plus `python -m http.server`: the page and its endpoint then
share an origin, so there is no CORS to arrange, one command to remember, and no way to start
half of it.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import contract
import device_registry
import diagnostics
import events as events_module
import nav_lifecycle                                            # noqa: E402
import overview                                                 # noqa: E402
import mag_baseline                                             # noqa: E402
import qr_data                                                  # noqa: E402
import service_ports                                            # noqa: E402
import route                                                    # noqa: E402

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
API_PATH = "/api/route"

# ==========================================================================
# Console: capability discovery
#
# The index page at "/" drifted out of date twice, and both times the reason was the same: it was a
# hand-written list of strings next to code that could grow on its own. This part walks the actual
# tree instead - web pages, the firmware's registered URIs, the tools directory, start.sh's dispatch,
# the docs allowlist - so a new capability shows up on the page without anyone remembering to add it,
# and vision/tests/test_console.py fails if it does not.
#
# Descriptions are curated (they cannot be derived); membership is not.
# ==========================================================================

REPO = os.path.abspath(os.path.join(ROOT, ".."))
WEB_DIR = os.path.join(ROOT, "web")
OUT_DIR = os.path.join(ROOT, "out")
DOCS_DIR = os.path.join(REPO, "docs")
TOOLS_DIR = os.path.join(REPO, "tools")
FIRMWARE_MAIN = os.path.join(REPO, "firmware", "esp32-s3-cam", "main")
START_SH = os.path.join(REPO, "start.sh")

# Only these documents are reachable over HTTP, by exact name. The console must not become a way to
# read the repository: vision/config/parking_spots.json is the operator's calibration, and
# vision/data/labels is training data, and neither belongs to anyone who can see the network. An
# allowlist rather than a blocklist, because a blocklist fails open on the file nobody thought of.
DOC_ALLOW = (
    "architecture.md",
    "known-issues.md",
    "deploy.md",
    "hero-pipeline.md",
    "geomagnetic.md",
    "rfid.md",
    "ota-dynamic.md",
    "qr-dynamic.md",
    "audit-2026-10-20.md",
    "benchmark-plan-2026-10-20.md",
    "p0014-field-investigation.md",
    "diagnostics.md",
    "p0016-address-audit.md",
    "p0016-address-management.md",
)

DOCS_PATH = "/docs/"

# serve.py's own listening port, for the copy-pasteable examples on the console. The page cannot know
# the port it was served from before main() parsed --port, and a placeholder in a command someone is
# meant to paste is worse than a fixed default that is wrong only if they changed it.
DEFAULT_PORT = service_ports.HTTP_PORT
PUBLIC_BASE = "http://127.0.0.1:%d" % DEFAULT_PORT

_DOC_NOTES = {
    "architecture.md": "整体架构：三路感知、数据流、模块边界",
    "known-issues.md": "<b>当前仍然存在的问题与未完成项</b> —— 排障先看这份",
    "deploy.md": "部署与运维：烧写、OTA、灯带/相机排障",
    "hero-pipeline.md": "HERO 识别全流程：HSV+形状定位、red_arrow 朝向、信念层、参数来源",
    "geomagnetic.md": "地磁：QMC5883P + TCA9548A、基线、阈值测量过程",
    "rfid.md": "RFID：4D 四天线、轮询方案、RSSI 可分性",
    "ota-dynamic.md": "OTA 动态地址：板子如何跟着 PC 换地址",
    "qr-dynamic.md": "二维码动态内容：内容随本机地址变化",
    "audit-2026-10-20.md": "2026-10-20 审计记录",
    "benchmark-plan-2026-10-20.md": "2026-10-20 基准计划",
    "p0016-address-audit.md": ("P0016 地址管理审计：网络拓扑、地址来源与消费者矩阵、"
                               "生命周期、网络变化场景、已确认问题与最小改动建议"),
    "p0016-address-management.md": ("P0016 实施：双向发现协议、设备记录契约、消费者迁移矩阵、"
                                    "S1–S15 验证与现场验收清单"),
    "diagnostics.md": ("P0015 运行诊断：三个契约、五类来源、三条硬规则、请求预算、"
                       "故障注入 S1–S10 与性能对比"),
    "p0014-field-investigation.md": ("P0014 现场异常调查：为什么「板子不可达」与「状态文件在更新」可以同时成立"
                                    "（含 timestamp 语义的实测）"),
}

PAGE_NOTES = {
    "index.html": "工程用：地图路线调试，点节点看边、看最短路径",
    "board.html": "展示用：分析画面 + 车位按钮 + 点空位直接规划",
    "navigation.html": "车载导航：点空位出路线，手机可用（二维码就指向这里）",
    "overview.html": "三路总览：B1–B4 视觉 vs 地磁、RFID 标签、各源新鲜度",
    "diagnostics.html": ("运行诊断：视频输入、视觉处理、数据发布、板子、灯带、道闸、RFID/地磁、"
                         "Beacon、故障事件、有证据的传导链。只读"),
}

# The three contracts are fixed system capability, not runtime artefacts: they are the interface the
# whole thing is built on, and they exist whether or not anything has written them yet. Showing only
# the ones that happen to be on disk made the console look emptier on a fresh clone than the system
# is - and worse, would have quietly hidden a contract that stopped being produced. So all three are
# always listed, each with whether the file is currently present. Presence is described as exactly
# that and nothing more: a file existing says nothing about whether what is inside it is any good.
CONTRACT_NOTES = {
    "parking_state.json": ("main.py", "导航页、灯带、总览页、route 规划",
                           "每个车位的 EMPTY/OCCUPIED/UNKNOWN + 车辆位姿 + 新鲜度；灯带读它"),
    "parking_map.json": ("emit_map.py / main.py", "serve.py 的规划接口、两个编辑器",
                         "车位多边形、入口、道路网络、坐标系"),
    "route.json": ("serve.py 的 /api/route", "导航页、灯带（黄灯指目标）",
                   "当前导航目标与路线节点；clear=1 时表示没有目标"),
}

CONTRACT_ORDER = ("parking_map.json", "parking_state.json", "route.json")

# The PC-side HTTP API, described from Handler.do_GET. "只读" means the request changes nothing on
# disk; "有副作用" means it does, even though it is a GET. Planning a route and clearing one both
# write out/route.json, so neither may be reachable from an ordinary link - a crawler, a prefetch, a
# mis-click or simply reloading the page would change the system's state. They are listed with their
# effect and a copy-pasteable command, and nothing on this page links to them.
PC_API = {
    "/api/overview": ("GET", "只读",
                      "视觉 + 地磁 + RFID 三路汇总 JSON，每个源带自己的新鲜度"),
    "/api/route?spot=<id>": ("GET", "有副作用：写 out/route.json",
                             "规划到某个车位，并把目标写进路线文档（灯带据此点黄灯）。"
                             "被拒绝时返回拒绝码，不会覆盖已有目标"),
    "/api/route?clear=1": ("GET", "有副作用：写 out/route.json",
                           "清除导航目标。路线文档只能写不能删，所以结束导航必须显式清一次，"
                           "否则黄灯会一直指着上一个目标"),
    "/api/qr": ("GET", "只读", "当前导航地址的二维码模块矩阵，板子面板用"),
    "/go": ("GET", "只读（302 跳转）", "短地址，跳到 /web/navigation.html。面板上的二维码用它"),
    "/api/diag": ("GET", "只读",
                  "运行时诊断聚合：PC 的视频/处理/发布 + 板子的 LED/道闸/Beacon/RFID/地磁，"
                  "每段带来源、年龄与确定性。板子最多每秒问一次，结果共享"),
    "/docs/<名字>": ("GET", "只读",
                     "项目文档，按白名单逐个文件放行。名字必须与白名单完全一致，"
                     "而且解析后的真实路径必须仍在 docs/ 内（防符号链接越界）"),
}

# Where each thing on the page comes from. The point is that the reader can tell how much weight a
# line deserves: a directory listing is strong, a regex over C source is a hint, and "it worked when
# we ran it" is neither of those two.
DISCOVERY_KINDS = (
    ("自动发现", "列目录得到",
     "web/*.html、tools/ 下的脚本、docs/ 里实际存在的文件。文件在，它就在。"),
    ("源码静态分析", "正则 + 名称匹配得到，**不是**可达性证明",
     "固件注册了哪些 URI、start.sh 分派哪些子命令。能看出「源码里写了」，看不出「运行时真的响应」；"
     "camera-diag 就是写了但没被调用、实测 404 的例子。"),
    ("静态能力清单", "人工维护，用于无法从文件推断的东西",
     "端口与协议、硬件引脚、每个接口和工具的用途说明、契约的生产者/消费者。"),
    ("实际 HTTP 验证", "本轮人工跑过并记录结果，页面不重放",
     "见 docs/p0014-field-investigation.md 与提交信息。打开本页不会去连板子。"),
    ("实时运行状态", "本页不提供",
     "谁在跑、状态文件是否新鲜，用 ./start.sh status。本页的端口表是静态清单，不是心跳。"),
)

# The board is found the same way the other tools find it: run/camera.txt first (written by
# --source and by the camera watcher), then a last-resort default. The console prints which one it
# used, because "the camera is at X" is only true until the router hands out a different address.
BOARD_ROUTE_NOTES = {
    "/": ("GET", "只读", "板子状态页：IP、传感器、分辨率、FPS、客户端数、RSSI、固件版本、OTA、QR 状态"),
    "/stream": ("GET", "只读", "MJPEG 视频流。板子只有一路帧队列，多个客户端会分摊帧率——用 :8020/:8021 转播"),
    "/api/mag": ("GET", "只读", "4 颗 QMC5883P 的 XYZ、field_ut、量程、reads/errors"),
    "/api/rfid": ("GET", "只读", "UHF 标签 EPC、RSSI、端口、读取次数、四端口统计"),
    "/api/qr-status": ("GET", "只读", "面板二维码有效性：是否有效、上次成功时间、当前 URL"),
    "/api/diag": ("GET", "只读",
                  "板子运行时诊断：身份/网络、服务地址与来源、Beacon 接收计数、相机计数与 VSYNC、"
                  "LED 拉取与逻辑输出、道闸状态、RFID/地磁。不取帧、不拉文档、不动舵机"),
    "/api/camera-diag": ("GET", "只读",
                         "相机被动探针：VSYNC 边沿计数与间隔。P0015 之前这个 URI 从未被注册"
                         "（注册函数没有调用点），实测 404；现在已接上"),
    "/api/ota/check": ("POST", "主动操作", "触发一次固件升级检查。会访问网络拉清单，秒级返回"),
    "/api/bench": ("POST", "主动操作", "纯相机吞吐测量，固定跑 20 秒，期间独占帧队列，现有 vision 会掉帧"),
    "/api/wifi/clear": ("POST", "主动操作",
                        "抹掉保存的 Wi-Fi 并进入配网门户（等同串口 clearwifi / 长按 BOOT 5 秒）。"
                        "答复先发，随后应用服务器关闭、80 端口交给门户"),
}

# Declared in the firmware source but never registered with the HTTP server: camera_diag_register()
# exists and is declared in the header, and nothing calls it. Measured on the live board: 404. Listed
# here so the absence is a documented fact rather than an omission, and so nobody "re-adds" it to the
# console thinking it works.
# Empty since P0015: camera_diag_register() was the only entry, and it is now called from
# stream_server_start(). Kept as a table rather than prose so that a future dead registration
# has somewhere to be reported instead of being quietly filtered out of the list above.
BOARD_ROUTE_DEAD = {}

SERVICE_ROWS = (
    # name, port, proto, where, how it starts, optional?, note
    ("serve.py", "8010", "TCP/HTTP", "PC", "./start.sh（默认启动）", False,
     "页面、/api/route、/api/overview、/api/qr、/go、数据契约。灯带和二维码都依赖它"),
    ("main.py（vision）", "8020 标注 / 8021 原始", "TCP/HTTP (MJPEG)", "PC", "./start.sh → tools/run-vision.sh", False,
     "把相机流变成 parking_state.json。它是 run 不是 daemon，由 run-vision.sh 重启"),
    ("ota-server", "8000", "TCP/HTTP", "PC", "./start.sh（默认启动，--no-ota 关闭）", False,
     "固件镜像与 manifest.json，板子自己来拉"),
    ("beacon.py", "9999", "UDP", "PC", "./start.sh（默认启动，--no-beacon 关闭）", False,
     "广播本机地址，板子据此决定灯带状态地址和二维码地址"),
    ("label_server.py", "8030", "TCP/HTTP", "PC", "./start.sh label", True,
     "标注页：给帧打标签，产出 labels.json"),
    ("tools/mag-test.sh", "8040", "TCP/HTTP", "PC", "./tools/mag-test.sh", True,
     "地磁测试页：四路卡片、一键建 baseline"),
    ("板子 HTTP 服务", "80", "TCP/HTTP", "ESP32-S3-CAM",
     "固件自带，上电即启动", False,
     "状态页 / 视频流 / 固件接口。地址见下方「设备地址」"),
)

START_ROWS = (
    # command, note
    ("./start.sh start", "（子命令形式）与不带参数等价"),
    ("./start.sh", "启动整套里还没跑的部分（serve + vision + beacon + ota）。重复执行是安全的：已在跑的服务会被识别并沿用，不会起第二份"),
    ("./start.sh status", "一屏看：谁在跑、状态文件新不新鲜、灯带能不能拿到数据"),
    ("./start.sh stop", "停掉本脚本启动的服务"),
    ("./start.sh stop --all", "连同本项目所有测试/实验进程一起停（tools/hero_lab、vision/tests、标注页等）"),
    ("./start.sh restart", "stop 再 start"),
    ("./start.sh edit [--source URL]", "打开车位编辑器。会先停整栈，退出时再起回来"),
    ("./start.sh logs [名字]", "跟踪一个日志：serve / vision / beacon / ota / label，不给名字则列出可选项"),
    ("./start.sh label", "把标注页（:8030）作为受管服务启动"),
    ("./start.sh beacon", "只启动发现信标（UDP 9999）"),
    ("./start.sh ota", "只启动 OTA 服务器（:8000）"),
    ("./start.sh --source URL", "（start/restart 的参数）指定相机流；不给则在局域网里找"),
    ("./start.sh --no-ota", "（start/restart 的参数）不启动 OTA 服务器"),
    ("./start.sh --no-beacon", "（start/restart 的参数）不启动信标；板子会用它编译进去的地址"),
    ("./start.sh --ota / --beacon", "兼容用；这两个服务默认就启动"),
    ("./start.sh -h | --help", "打印上面这份用法"),
    ("./run.sh", "手动跑 main.py（带窗口，可按 r 采参考图）。会接管，退出时恢复整栈"),
)

TOOL_GROUPS = (
    # (path, 用途, 正确命令, 前置条件, 是否需要真实硬件)
    ("视觉 / HERO 基准", (
        ("tools/bench/hero_bench.py", "固定时间窗测 HERO 检测，逐帧记录留档",
         "python tools/bench/hero_bench.py --seconds 60", "相机可达（:8021 或 --source）", True),
        ("tools/bench/hero_dynamic.py", "真实推车录制 + 回放对比新旧实现。静态帧测不出运动",
         "python tools/bench/hero_dynamic.py record --seconds 60 --label A", "相机 + 有人推车", True),
        ("tools/bench/hero_belief_bench.py", "HERO 信念层消融：哪一部分真正止住了跳动",
         "python tools/bench/hero_belief_bench.py --capture 60 --truth X,Y", "相机或已存帧", True),
        ("tools/bench/check_hog_removed.py", "回归检查：HOG 已完全离开运行路径，位置/朝向逐帧不变",
         "python tools/bench/check_hog_removed.py", "无（离线）", False),
        ("tools/bench/occupancy_bench.py", "车位占用检测 vs 人工判定，输出混淆矩阵",
         "python tools/bench/occupancy_bench.py --snapshot", "相机（取快照）", True),
    )),
    ("HERO 实验台 tools/hero_lab", (
        ("tools/hero_lab/README.md", "实验台说明与索引，先看这个",
         "读 tools/hero_lab/README.md", "无", False),
        ("tools/hero_lab/capture_reference.py", "抓一帧候选参考图，不碰生产用的那一个",
         "python tools/hero_lab/capture_reference.py", "相机", True),
        ("tools/hero_lab/diff_reference.py", "三路对比：成品 / 候选掩码 / 参考图差分",
         "python tools/hero_lab/diff_reference.py", "已标定的帧", False),
        ("tools/hero_lab/eval_labels.py", "用车位手绘标注给现有车辆流水线打分（不训练）",
         "python tools/hero_lab/eval_labels.py", "vision/data/labels 里的标注", False),
        ("tools/hero_lab/hero_capture.py", "采集 P(hero) 训练样本：从实时转播抓帧、拖框、保存",
         "python tools/hero_lab/hero_capture.py", "相机（:8021）", True),
        ("tools/hero_lab/hero_full.py", "HOG 找车框 + 车顶箭头定方向（旧路径，留作对照）",
         "python tools/hero_lab/hero_full.py", "相机或帧", True),
        ("tools/hero_lab/live_detect.py", "在实时画面上跑训练好的 HOG+SVM，报告代价",
         "python tools/hero_lab/live_detect.py", "已训练模型 + 相机", True),
        ("tools/hero_lab/demo_live.py", "逐帧演示：HOG 找车、箭头定方向（小到能读完）",
         "python tools/hero_lab/demo_live.py", "相机", True),
        ("tools/hero_lab/train_hog.py", "用采集的样本训练 P(hero)，HOG + 线性 SVM",
         "python tools/hero_lab/train_hog.py", "先跑 hero_capture.py", False),
        ("tools/hero_lab/mine_negatives.py", "难负样本挖掘：把检测器自己的错误反馈成训练负样本",
         "python tools/hero_lab/mine_negatives.py", "已训练模型 + 帧", False),
        ("tools/hero_lab/hsv_calib_report.py", "逐位置看 HERO 的 HSV 标定说了什么",
         "python tools/hero_lab/hsv_calib_report.py", "已跑过标定（calibration.jsonl）", False),
        ("tools/hero_lab/shape_feature_ablation.py", "形状到底该做门限还是做特征？三种策略同一批 32 帧",
         "python tools/hero_lab/shape_feature_ablation.py", "已存帧", False),
        ("tools/hero_lab/arrow_test.py", "车顶箭头能不能被模板匹配找到，角度可用吗",
         "python tools/hero_lab/arrow_test.py", "已存帧", False),
        ("tools/hero_lab/fragment_grouping.py", "箭头碎片能不能重新聚成形状检测认得出的东西",
         "python tools/hero_lab/fragment_grouping.py", "已存帧", False),
        ("tools/hero_lab/ncc_compare.py", "哪种归一化能把箭头从裁剪里救回来",
         "python tools/hero_lab/ncc_compare.py", "已存帧", False),
        ("tools/hero_lab/angle_sweep/angle_sweep.py", "角度扫描：头/尾判定是否各向异性",
         "python tools/hero_lab/angle_sweep/angle_sweep.py", "标注帧", False),
        ("tools/hero_lab/angle_sweep/gate_sequence.py", "门限序列：一次转弯如何被吸收，瞬时跳变要多久才被相信",
         "python tools/hero_lab/angle_sweep/gate_sequence.py", "标注帧", False),
        ("tools/hero_lab/heading_spike/heading_eval.py", "七种朝向方法在同一批帧上对比，含时序检查",
         "python tools/hero_lab/heading_spike/heading_eval.py", "已存帧", False),
        ("tools/hero_lab/heading_spike/pca_heading.py", "PCA 主轴 + 六种判断哪端是车头的方法",
         "python tools/hero_lab/heading_spike/pca_heading.py", "已存帧", False),
        ("tools/hero_lab/hsv_spike/hsv_candidates.py", "阶段 1：只做 HSV 红候选，看还剩几个",
         "python tools/hero_lab/hsv_spike/hsv_candidates.py", "已存帧", False),
        ("tools/hero_lab/hsv_spike/shape_match.py", "阶段 2：候选的形状能不能把箭头和红色杂物分开",
         "python tools/hero_lab/hsv_spike/shape_match.py", "已存帧", False),
        ("tools/hero_lab/hsv_spike/template_match.py", "阶段 3：角度——形状给不出朝向，旋转模板可以",
         "python tools/hero_lab/hsv_spike/template_match.py", "已存帧 + 模板", False),
    )),
    ("地磁", (
        ("tools/bench/mag_map.py", "实测哪个 TCA9548A 通道对应哪个车位（不假设 B1=CH0）",
         "python tools/bench/mag_map.py --host <板子> --bays B1 B2 B3 B4 --write",
         "板子在线 + 磁力计", True),
        ("tools/bench/mag_bench.py", "单格磁力计能不能分出「空」和「有车」：基线、噪声、Δ",
         "python tools/bench/mag_bench.py --host <板子>", "板子在线 + 磁铁/小车", True),
        ("tools/bench/mag_watch.py", "减掉基线后的实时磁力计读数",
         "python tools/bench/mag_watch.py --host <板子> --seconds 120", "板子在线", True),
        ("tools/bind.py", "选择本安装跟踪哪块板子（绑定/换绑/解绑）；只有它会写 run/target.json",
         "./tools/bind.py --auto   或   ./tools/bind.py <device_id>",
         "需要板子已应答过至少一次", True),
        ("tools/mag-test.sh", "地磁测试网页（:8040）：四路卡片、一键建 baseline",
         "./tools/mag-test.sh", "板子在线；独立端口，不与整栈冲突", True),
        ("tools/mag_test_server.py", "上面那个页面的服务端（被 mag-test.sh 调用，一般不用直接跑）",
         "python tools/mag_test_server.py", "板子在线", True),
    )),
    ("RFID", (
        ("tools/rfid-test.sh", "存在检测：现在读到哪些标签，PRESENT/ABSENT",
         "./tools/rfid-test.sh", "4D 读写器接在 USB 串口", True),
        ("tools/rfid/rssi_survey.py", "RSSI 到底能不能分出位置（between/within ≥ 2 才算能分）",
         "python tools/rfid/rssi_survey.py --positions A1 A2 B1 B2 --seconds 12", "读写器 + 标签", True),
        ("tools/rfid/e310_live.py", "四天线模块的实时标签视图（每 200 ms 一轮）",
         "python tools/rfid/e310_live.py --port /dev/cu.usbserial-XXXX", "读写器", True),
        ("tools/rfid/e310_probe.py", "串口帧格式探针，排查协议/校验问题",
         "python tools/rfid/e310_probe.py --port /dev/cu.usbserial-XXXX", "读写器", True),
        ("tools/rfid/e310_antenna_matrix.py", "哪个天线看到哪个标签：4×N 矩阵，靠测量",
         "python tools/rfid/e310_antenna_matrix.py --port ... --rounds 4", "读写器 + 多个标签", True),
        ("tools/rfid/rfid_presence.py", "总览页用的存在判定模块（也可单独跑）",
         "python tools/rfid/rfid_presence.py", "板子在线", True),
    )),
    ("路线 / 地图 / 标定", (
        ("tools/bench/route_bench.py", "批量跑规划并计时。离线，不碰相机、不碰 HTTP",
         "python tools/bench/route_bench.py --starts 12", "无（读 out/ 下的文档）", False),
        ("tools/pick_region.py", "在参考帧上点四个角，画出 lot_region（不想开窗口时用）",
         "python tools/pick_region.py --frame <图>", "无", False),
        ("tools/label_server.py", "标注页（:8030）：给帧打标签",
         "./start.sh label", "无；占用 8030", False),
    )),
    ("相机 / 设备 / 二维码", (
        ("tools/camera_watch.sh", "在本地 /24 里扫出板子，把相机地址守住",
         "./tools/camera_watch.sh", "本机能访问板子所在网段", True),
        ("tools/run-vision.sh", "vision 监管循环（start.sh 用它；单独跑用于排障）。第二个实例会以 rc=3 拒绝",
         "./tools/run-vision.sh http://<板子>/stream", "相机", True),
        ("tools/run-vision-local.sh", "在网络命名空间受限时用本机 shell 跑 vision",
         "./tools/run-vision-local.sh", "相机", True),
        ("tools/camera_diag_sample.py", "围绕已有相机基准读诊断计数器，不写寄存器",
         "python tools/camera_diag_sample.py", "相机在线", True),
        ("tools/image_diag.py", "在哪一步丢的分辨率：逐阶段打印帧尺寸",
         "python tools/image_diag.py --image <图>", "无（离线）", False),
        ("tools/watch_device.py", "不用串口线盯板子：是断电、在重启、还是活着",
         "python tools/watch_device.py --host <板子>", "板子在线", True),
        ("tools/serial_capture.py", "读板子控制台到文件，带时间戳，不让它停在复位",
         "python tools/serial_capture.py --port /dev/cu.usbserial-XXXX --out run/serial.log",
         "USB 串口线", True),
        ("tools/beacon.py", "发现信标（整栈已包含，这里单跑用于排查）",
         "python tools/beacon.py --to <子网广播地址>", "无", False),
        ("tools/make-qr.py", "用生产编码器离线生成二维码矩阵/头信息",
         "python tools/make-qr.py --url http://<本机>:8010/go", "无", False),
        ("tools/make-aruco-marker.py", "打印一个 OpenCV 真能认出来的标记（带文字标签）",
         "python tools/make-aruco-marker.py --id 7", "无", False),
    )),
    ("OTA", (
        ("tools/ota-server/server.py", "OTA 服务器（:8000）。只发两样东西：manifest.json 和固件镜像",
         "./start.sh ota", "无；占用 8000", False),
        ("tools/ota-server/run.sh", "OTA 服务器的独立启动脚本",
         "./tools/ota-server/run.sh", "无", False),
        ("tools/ota-server/publish.sh", "把编译好的固件发到 OTA 服务器并更新 manifest",
         "./tools/ota-server/publish.sh", "先 idf.py build；密钥要与固件一致", False),
        ("tools/ota-server/manifest_sign.py", "给 manifest 加上发布者 HMAC",
         "python tools/ota-server/manifest_sign.py --manifest <文件>", "有 OTA 密钥", False),
    )),
    ("测试", (
        ("vision/tests", "视觉层单元/集成测试",
         "python -m pytest vision/tests", "OpenCV/numpy", False),
        ("tools/tests/nav_continuity_test.js", "导航页连续性：朝向门限、吸附、滑行",
         "node tools/tests/nav_continuity_test.js", "node", False),
        ("tools/tests/nav_loss_recovery_test.js", "导航页丢失恢复 + 路线吸附 + displayPoint",
         "node tools/tests/nav_loss_recovery_test.js", "node", False),
        ("tools/tests/nav_refusal_dedupe_test.js", "拒绝提示去重 + 拒绝不得覆盖 ROUTE",
         "node tools/tests/nav_refusal_dedupe_test.js", "node", False),
        ("tools/tests/autotip_test.js", "提示条自动消失的时序",
         "node tools/tests/autotip_test.js", "node", False),
        ("tools/tests/run.sh", "固件侧检查（16 项）",
         "bash tools/tests/run.sh", "C 编译器", False),
        ("tools/tests/ota_manifest_test.py", "动态 OTA 的发布者签名测试（纯标准库）",
         "python tools/tests/ota_manifest_test.py", "无", False),
        ("tools/tests/test_rfid_presence.py", "RFID 存在判定：一轮安静不等于离开，读写器坏不等于场地空",
         "python tools/tests/test_rfid_presence.py", "无", False),
        ("tools/tests/urlhost_test.c", "板子 URL 主机名解析的 C 单测",
         "bash tools/tests/run.sh", "C 编译器", False),
        ("tools/tests/led_diag_state_test.c", "灯带诊断状态机的生产者级测试：逐阶段、路由独立、"
                                              "RMT 结果、目标像素",
         "bash tools/tests/run.sh", "C 编译器", False),
        ("tools/tests/diag_document_test.py", "板子 /api/diag 文档的真实 JSON 解析与语义检查"
                                              "（只查平衡不够）",
         "python3 tools/tests/diag_document_test.py", "C 编译器 + python3", False),
        ("tools/tests/uri_budget_test.py", "路由注册数与 max_uri_handlers 的静态核对："
                                           "0.3.0 因此丢了 /api/diag 与 /api/camera-diag",
         "python3 tools/tests/uri_budget_test.py", "无", False),
    )),
)

_EMPTY = object()


def web_pages() -> list:
    """Every page this server can actually serve, from the directory it serves."""
    try:
        return sorted(n for n in os.listdir(WEB_DIR) if n.endswith(".html"))
    except OSError:
        return []


def data_contracts() -> list:
    """The three contracts, always, in a fixed order. Existence is reported, not used as a filter.

    These are the system's interface, not artefacts of a run: a fresh clone with an empty out/ still
    has all three contracts, it just has no files yet. Filtering by os.path.exists() made the console
    thinner the less the system had been run, and would have silently dropped a contract that stopped
    being produced - the one failure a capability list must not have.
    """
    return list(CONTRACT_ORDER)


def contract_state(name: str) -> bool:
    """Whether the file is on disk right now. Says nothing about whether it is any good."""
    return os.path.exists(os.path.join(OUT_DIR, name))


def available_docs() -> list:
    """The allowlisted documents that exist. Never anything outside DOC_ALLOW."""
    return [n for n in DOC_ALLOW if os.path.exists(os.path.join(DOCS_DIR, n))]


def board_routes() -> list:
    """URIs the firmware registers, inferred from a regex over the C source.

    This is source analysis, not proof of what a running board answers. It is right often enough to
    be worth doing and wrong often enough that the page says so: see DISCOVERY_KINDS.

    The one distinction it does try to make is whether the registering function is called at all.
    stream_server_start() calls ESP_ERROR_CHECK(httpd_register_uri_handler(s_server, &x))
    unconditionally, and is itself called from boot. camera_diag.c has its own camera_diag_register()
    that nothing calls - and a live GET returns 404 - so a registration whose function has no other
    caller is marked "unreachable" and listed separately rather than advertised as an endpoint.

    No call graph, no macro expansion beyond the handful of macros this file uses, no attempt to be a
    C parser. Those are big enough to be their own project, and this tree does not need them: it needs
    to notice when a route is added or removed, which a name match already does.
    """
    try:
        names = [f for f in os.listdir(FIRMWARE_MAIN) if f.endswith(".c")]
    except OSError:
        return []
    bodies = {}
    for name in names:
        try:
            bodies[name] = open(os.path.join(FIRMWARE_MAIN, name), encoding="utf-8",
                                errors="replace").read()
        except OSError:
            continue

    # Which symbols register a handler, and from which function. Parsed per file: `uri` is a
    # local variable name, and two files both having one is normal C, not a conflict - reading
    # the concatenation made diag.c's `uri` answer for camera_diag.c's, which is how this got
    # missed the first time.
    registrars = []                 # (file, symbol, enclosing function)
    for name, text in bodies.items():
        for match in re.finditer(r"httpd_register_uri_handler\s*\([^,]+,\s*&(\w+)\s*\)", text):
            symbol = match.group(1)
            registrars.append((name, symbol, _enclosing_function(text, match.start())))

    # Reachability, from the whole tree: a registering function that nothing calls is dead code.
    every = "\n".join(bodies.values())
    routes = []
    for name, symbol, func in registrars:
        reachable = func in ("stream_server_start", "app_main") or \
            len(re.findall(r"\b%s\s*\(" % re.escape(func), every)) > 1
        uri, method = _uri_and_method(bodies[name], symbol)     # same file, always
        if uri is None:
            continue
        entry = (uri, method, "reachable" if reachable else "unreachable")
        if entry not in routes:
            routes.append(entry)
    order = {"GET": 0, "POST": 1}
    return sorted(routes, key=lambda r: (r[2] != "reachable", order.get(r[1], 9), r[0]))


def _enclosing_function(text: str, position: int) -> str:
    """The name of the function whose body contains this offset. Used only on this firmware."""
    head = text[:position]
    matches = list(re.finditer(r"^(?:static\s+)?\w[\w \*]*?\b(\w+)\s*\([^;]*\)\s*$", head, re.M))
    return matches[-1].group(1) if matches else ""


def _uri_and_method(text: str, symbol: str):
    """Pull .uri and .method out of the httpd_uri_t initialiser for this symbol."""
    block = re.search(
        r"httpd_uri_t\s+%s\s*=\s*\{(.*?)\};" % re.escape(symbol), text, re.S)
    if block is None:
        block = re.search(
            r"static\s+const\s+httpd_uri_t\s+%s\s*=\s*\{(.*?)\};" % re.escape(symbol), text, re.S)
    if block is None:
        return None, None
    body = block.group(1)
    uri = re.search(r"\.uri\s*=\s*([^,\n]+)", body)
    method = re.search(r"\.method\s*=\s*(\w+)", body)
    if uri is None:
        return None, None
    value = uri.group(1).strip()
    # ".uri = STREAM_PATH" is a macro; resolve the macros this file actually uses.
    if not value.startswith('"'):
        value = _resolve_macro(text, value)
    else:
        value = value.strip('"')
    method_name = {"HTTP_GET": "GET", "HTTP_POST": "POST"}.get(
        method.group(1) if method else "", method.group(1) if method else "GET")
    return value, method_name


_MACRO_FILES = ("stream.h",)


def _resolve_macro(text: str, macro: str) -> str:
    pattern = r"#define\s+%s\s+\"([^\"]+)\"" % re.escape(macro)
    for name in _MACRO_FILES:
        try:
            header = open(os.path.join(FIRMWARE_MAIN, name), encoding="utf-8",
                          errors="replace").read()
        except OSError:
            continue
        found = re.search(pattern, header)
        if found:
            return found.group(1)
    found = re.search(pattern, text)
    return found.group(1) if found else macro


def start_commands() -> list:
    """The subcommands start.sh actually dispatches, parsed from its case block."""
    try:
        text = open(START_SH, encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    # Several `case "$cmd" in` blocks exist (is_managed has one too); the dispatch is the one that
    # actually runs a command, so anchor on that rather than on the first match.
    blocks = re.findall(r'case "\$cmd" in(.*?)\n\s*esac', text, re.S)
    dispatch = next((b for b in blocks if "cmd_start" in b), None)
    if dispatch is None:
        return []
    return sorted(set(re.findall(r"^\s+(\w+)\)", dispatch, re.M)))


def board_resolution(now=None):
    """The one place this server asks where the board is.

    Replaces three implementations the audit found in this file: `board_address()` (returned
    a url and a source string), `_board_address()` (returned just the url) and `_find_board()`
    (a second copy with a bare default). All three read run/camera.txt; only one of them said
    where the answer came from, and the one that did not was the one the overview page used.
    """
    return device_registry.Resolver(now=now).resolve(now)


def _board_resolution():
    """The production resolution: registry + binding, re-read on every call."""
    return device_registry.Resolver().resolve()


def board_address() -> tuple:
    """(url, source) - kept because the console and its tests read it that way."""
    resolution = board_resolution()
    return resolution.url or f"http://{device_registry.DEFAULT_HOST}", resolution.source


def _esc(text: str) -> str:
    return (str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _table(rows) -> str:
    """Cells are HTML already - the callers build <code>/<a>/<span> deliberately.

    An earlier version escaped every cell, which turned the console into a page of visible
    "&lt;code&gt;" tags: the descriptions are markup, the *data* inside them is what needs escaping,
    and that is escaped where it is interpolated.
    """
    out = ["<table>"]
    for cells in rows:
        out.append("<tr>" + "".join("<td>%s</td>" % c for c in cells) + "</tr>")
    out.append("</table>")
    return "\n".join(out)


def render_index(port: int = DEFAULT_PORT) -> str:
    """Build the console from what is actually here. Never from a list that can rot."""
    base = "http://127.0.0.1:%d" % port
    board, board_source = board_address()
    routes = board_routes()
    live = [r for r in routes if r[2] == "reachable"]
    dead = [r for r in routes if r[2] != "reachable"]

    parts = ["""<!doctype html><meta charset=utf-8><title>停车场系统控制台</title>
<style>
 body{font:15px/1.6 -apple-system,"PingFang SC",system-ui;margin:2em auto;padding:0 1.2em;
      background:#0f1115;color:#e6e9ef;max-width:1000px}
 h1{font-size:20px;margin:0 0 2px} h2{font-size:14px;color:#93a0b4;margin:28px 0 6px;
      font-weight:600;border-bottom:1px solid #232833;padding-bottom:4px}
 a{color:#66d9ff;text-decoration:none} a:hover{text-decoration:underline}
 table{width:100%;border-collapse:collapse;table-layout:fixed}
 td{padding:3px 14px 3px 0;vertical-align:top;overflow-wrap:anywhere;word-break:break-word}
 td:first-child{width:26%}
 code{color:#d2a8ff;overflow-wrap:anywhere}
 .n{color:#93a0b4} .w{color:#ffb86c} .bad{color:#ff6b6b} .ok{color:#7ee787}
 .tag{font-size:11px;padding:1px 5px;border-radius:3px;background:#232833;color:#93a0b4}
 .tag.ro{background:#1d2b1d;color:#7ee787} .tag.act{background:#2b2119;color:#ffb86c}
</style>
<h1>停车场车位导航 · 系统控制台</h1>
<div class="n">三路感知：视觉 + 地磁 + RFID　·　开发 / 调试 / 部署 / 现场排障的统一入口</div>
<div class="n">本页混了四种强弱不同的来源：<b>列目录</b>得到的（可信）、<b>源码正则</b>得到的（是线索，'
'不是运行证明）、<b>人工维护</b>的清单、以及<b>本轮人工跑过</b>的实测。第 11 节逐项说明，'
'请按来源决定相信到什么程度。要不要看实时状态，用 <code>./start.sh status</code>，本页不做心跳。</div>
"""]

    # ---- 1 业务应用 ----
    parts.append("<h2>1 · 业务应用</h2>")
    rows = []
    for name in web_pages():
        note = PAGE_NOTES.get(name, "（未写说明）")
        rows.append((f'<a href="/web/{_esc(name)}">/web/{_esc(name)}</a>', note))
    rows.append(('<a href="/go">/go</a>', "302 → /web/navigation.html。短地址，面板上的二维码用它"))
    parts.append(_table(rows))

    # ---- 2 视觉感知与标定 ----
    parts.append("<h2>2 · 视觉感知与标定</h2>")
    parts.append(_table((
        ("<code>./start.sh edit</code>", "车位编辑器：拖多边形、改入口、画道路、<b>第三层是 Lot Region</b>（s/c/z/d 键，方向键微调）"),
        ("<code>./run.sh</code>", "带窗口跑 main.py。窗口里按 <code>r</code> 用当前画面重采参考图（所有车位要空）"),
        ("<code>/web/index.html</code>", "看道路网络与最短路径，点节点看边"),
        ("参考图", "<code>vision/data/reference/reference.jpg</code>。匹配度低于 70% 时日志会报 "
                   "<code>reference no longer matches the room</code>；这是<b>诊断</b>，不会把车位改黑"),
        ("标定文件", "<code>vision/config/parking_spots.json</code>（车位、道路、lot_region、地磁通道映射）"
                     "— <b>不随仓库提交</b>"),
        ("实时画面", '<a href="http://127.0.0.1:8020/">:8020 标注流</a>（车位框 + 差图 + 车辆）　'
                     '<a href="http://127.0.0.1:8021/">:8021 原始流</a>（板子画面，未标注）'),
    )))

    # ---- 3 硬件设备与接口 ----
    parts.append("<h2>3 · 硬件设备与接口</h2>")
    parts.append('<div class="n">板子地址：<code>%s</code> <span class="tag">来源：%s</span> '
                 '　下面的接口都在这个地址上。</div>' % (_esc(board), _esc(board_source)))
    parts.append("<h2 style=\"border:0;margin:12px 0 4px;font-size:13px\">板子已注册的 HTTP 接口</h2>")
    rows = []
    for uri, method, _state in live:
        kind = BOARD_ROUTE_NOTES.get(uri)
        if kind:
            _m, ro_or_act, note = kind
            tag = ('<span class="tag ro">只读</span>' if ro_or_act == "只读"
                   else '<span class="tag act">主动操作</span>')
            rows.append((f"<code>{method} {_esc(uri)}</code>", tag, note))
        else:
            rows.append((f"<code>{method} {_esc(uri)}</code>", '<span class="tag">?</span>',
                         "（固件里已注册，说明未补）"))
    parts.append(_table(rows))
    parts.append('<div class="n w">⚠️ <code>POST /api/bench</code> 固定占用相机 20 秒，期间只有它自己取帧，'
                 '现有 vision 会掉帧、状态可能短暂变 UNKNOWN。打开本页不会执行它，也没有任何 GET 链接触发它。'
                 '调用示例（手动）：<br><code>curl -s -X POST %s/api/bench --max-time 40</code><br>'
                 '实测：用时 20.09 s，返回 fps 13.89（camera_only），bench 前后板子 FPS 28.0 → 18.3。</div>'
                 % _esc(board))
    if dead:
        parts.append('<div class="n bad">固件源码里有声明、但<b>没有注册到 HTTP 服务</b>的接口：</div>')
        parts.append(_table([(f"<code>{_esc(u)}</code>",
                              BOARD_ROUTE_DEAD.get(u, "注册函数无调用点；实测应为 404"))
                             for u, _m, _s in dead]))
    parts.append("<h2 style=\"border:0;margin:12px 0 4px;font-size:13px\">其他硬件</h2>")
    parts.append(_table((
        ("WS2812 灯带", "GPIO14，48 像素。<b>没有 HTTP 控制接口</b>：固件每 500 ms 读一次 "
                        "<code>out/parking_state.json</code> 自己决定颜色。超过 10 秒没变化就主动熄灭"),
        ("道闸", "GPIO39（限位开关）+ GPIO40（舵机，LEDC TIMER_2/CH2）。<b>没有 HTTP 接口</b>，"
                 "由固件内部逻辑控制，本次不新增"),
        ("地磁", "4 × QMC5883P，TCA9548A 后面（I2C0 GPIO41/42），经 <code>/api/mag</code> 读出"),
        ("RFID", "4D 四天线 UHF，UART1 GPIO1(RX)/GPIO2(TX)，经 <code>/api/rfid</code> 读出"),
        ("TFT", "ST7789 240×240，GPIO19/20/21/38/45/47，显示状态和二维码"),
    )))

    # ---- 4 PC HTTP API ----
    parts.append("<h2>4 · PC HTTP API（本机 :%d）</h2>" % port)
    parts.append('<div class="n">这些是这台 PC 上 serve.py 自己提供的接口，分派逻辑见 '
                 '<code>Handler.do_GET</code>。<b>只读</b>与<b>有副作用</b>分开标注：'
                 '规划和清除导航都是 GET，但会写 <code>out/route.json</code>，'
                 '所以本页<b>不给它们做链接</b>，只给可复制的命令。'
                 '页面加载、预取、误点或刷新都不会改变系统状态。</div>')
    rows = []
    for path, (method, kind, note) in PC_API.items():
        tag = ('<span class="tag act">有副作用</span>' if kind.startswith("有副作用")
               else '<span class="tag ro">只读</span>')
        rows.append((f"<code>{_esc(method)} {_esc(path)}</code>", tag, _esc(kind), note))
    parts.append(_table(rows))
    parts.append('<div class="n">用法（复制到终端）：<br>'
                 '<code>curl -s %s/api/overview | head -c 400</code><br>'
                 '<code>curl -s "%s/api/route?spot=B3"</code>　← 会写路线文档<br>'
                 '<code>curl -s "%s/api/route?clear=1"</code>　← 会清掉目标<br>'
                 '<code>curl -s "%s/api/qr"</code>　← 必须用局域网地址，见第 10 节'
                 % (base, base, base, base))
    parts.append('</div>')
    parts.append('<div class="n"><code>/</code>（本页）、<code>/web/*</code>（静态页面）与 '
                 '<code>/out/*</code>（契约文件）走同一个处理器的静态文件服务，'
                 '根目录是 <code>vision/</code>，不在这里重复列出；它们的暴露范围见第 10 节。</div>')

    # ---- 5 系统数据契约 ----
    parts.append("<h2>5 · 系统数据契约</h2>")
    parts.append('<div class="n">这三个 JSON 是整个系统的接口。生产者写，其他所有东西读，谁都不解析日志。'
                 '它们是<b>固定的系统能力</b>，所以三个永远都在下面 —— 有没有文件是另一件事。</div>')
    rows = []
    for name in data_contracts():
        producer, consumers, what = CONTRACT_NOTES[name]
        if contract_state(name):
            present = '<span class="tag ro">已生成</span>'
            label = f'<a href="/out/{_esc(name)}">/out/{_esc(name)}</a>'
        else:
            present = '<span class="tag act">未生成</span>'
            label = f"<code>/out/{_esc(name)}</code>"
        rows.append((label, present, _esc(producer), _esc(consumers), what))
    parts.append(_table(rows))
    parts.append('<div class="n">"已生成"只说明<b>文件在磁盘上</b>，不说明里面的数据有效 —— '
                 '状态是不是从画面得出的，要看 <code>spots[*].reason</code> 是否为空。'
                 '文件不在也不影响本页：契约是能力，文件是产物。</div>')
    parts.append('<div class="n"><code>/out/main.pid</code> 是进程管理内部文件，用来防止两个 main.py '
                 '同时写状态，<b>不是业务数据契约</b>。</div>')

    # ---- 6 诊断与测试工具 ----
    parts.append("<h2>6 · 诊断与测试工具</h2>")
    parts.append('<div class="n w">⚠️ 下面每一条都<b>没有在本次任务中逐条执行</b>。'
                 '"需要硬件"一列是读代码判断的前置条件，不是验证结果。</div>')
    for group, tools in TOOL_GROUPS:
        parts.append(f'<h2 style="border:0;margin:14px 0 4px;font-size:13px">{_esc(group)}</h2>')
        rows = []
        for path, what, cmd, needs, needs_hw in tools:
            rows.append((f"<code>{_esc(path)}</code>", what, f"<code>{_esc(cmd)}</code>", _esc(needs),
                         '<span class="tag act">需要硬件</span>' if needs_hw
                         else '<span class="tag ro">离线可跑</span>'))
        parts.append(_table(rows))

    # ---- 7 服务拓扑及端口 ----
    parts.append("<h2>7 · 服务拓扑及端口</h2>")
    parts.append('<div class="n">这是<b>静态清单</b>，说明每个服务是什么、怎么起来。'
                 '要看谁现在真的在跑，用 <code>./start.sh status</code>，不要相信这一页。</div>')
    rows = []
    for name, port, proto, where, how, optional, note in SERVICE_ROWS:
        rows.append((f"<b>{_esc(name)}</b>", f"<code>{_esc(port)}</code>", f"<b>{_esc(proto)}</b>",
                     _esc(where), _esc(how), "可选" if optional else "默认启动", note))
    parts.append(_table(rows))
    parts.append('<div class="n">UDP 9999 是<b>广播</b>，不是网页，浏览器打不开；'
                 '要排查它请在终端跑 <code>./start.sh logs beacon</code>。</div>')

    # ---- 8 启停与运维命令 ----
    parts.append("<h2>8 · 启停与运维命令</h2>")
    parts.append('<div class="n">子命令来自 <code>start.sh</code> 的实际分派（%s）。'
                 '不知道是什么就 <code>./start.sh --help</code>。</div>'
                 % ("、".join(start_commands()) if start_commands() else "未解析到"))
    parts.append(_table([(f"<code>{_esc(c)}</code>", n) for c, n in START_ROWS]))

    # ---- 9 项目文档 ----
    parts.append("<h2>9 · 项目文档</h2>")
    docs = available_docs()
    parts.append('<div class="n">只读访问，<b>白名单</b>：只有下面这些文件名可读，其他一律 404。'
                 '没有把 HTTP 根目录提到仓库根，其他仓库文件依旧不可访问。</div>')
    parts.append(_table([(f'<a href="{DOCS_PATH}{_esc(name)}">{DOCS_PATH}{_esc(name)}</a>',
                          _DOC_NOTES.get(name, "")) for name in docs]))

    # ---- 10 安全与使用说明 ----
    parts.append("<h2>10 · 安全与使用说明</h2>")
    parts.append(_table((
        ("<code>/api/qr</code> 返回 400", "用 <code>127.0.0.1</code> / <code>localhost</code> 访问时"
                                          "<b>属于预期行为</b>——那样生成的二维码手机扫不到。"
                                          "请用本机局域网地址访问，例如 "
                                          "<code>http://&lt;本机IP&gt;:8010/api/qr</code>"),
        ("手机访问", "必须用这台电脑<b>实际可达的局域网地址</b>，不能用 127.0.0.1。"
                     "二维码里的地址就是这么来的"),
        ("HTTP 监听地址", "当前 <code>start.sh</code> 以 <code>--host 0.0.0.0</code> 启动 serve.py，"
                          "即<b>整个局域网都能访问</b>"),
        ("静态文件暴露范围", "serve.py 的根目录是 <code>vision/</code>，因此 <code>vision/</code> 下所有文件"
                             "（含 <code>config/parking_spots.json</code>、<code>data/labels/</code>、"
                             "<code>out/</code>）在局域网内可读"),
        ("⚠️ 没有认证", "<b>局域网可访问 ≠ 已具备身份认证或访问控制。</b>"
                        "本服务没有登录、没有令牌、没有 TLS。只在可信网络里使用。"
                        "本次只说明边界，<b>没有</b>修改监听地址、认证或静态文件策略"),
    )))

    # ---- 11 能力发现机制 ----
    parts.append("<h2>11 · 这一页的东西是怎么来的</h2>")
    parts.append(_table([(f"<b>{name}</b>", how, note) for name, how, note in DISCOVERY_KINDS]))
    parts.append('<div class="n w">⚠️ 第 3 节的固件接口来自<b>对 C 源码的正则匹配</b>，'
                 '它能回答"源码里注册了哪些 URI"，<b>不能</b>证明板子运行时真的响应。'
                 '本轮实测 <code>/api/camera-diag</code> 确实是 404，就是个反例。'
                 '要确认某个接口活着，请对板子发一次请求。</div>')
    parts.append('<div class="n">本页渲染时<b>不发起任何网络请求</b>：不 ping 板子、不拉状态、'
                 '不跑 bench。它的输入只有磁盘上的文件、固件源码和 start.sh 的文本。'
                 '所以它在地铁上、在没插相机的笔记本上、在 out/ 全空的冷启动环境里，'
                 '都应该照样打得开。</div>')

    parts.append('<div class="n" style="margin-top:28px;border-top:1px solid #232833;padding-top:10px">'
                 '能力清单与页面的一致性由 <code>vision/tests/test_console.py</code> 检查：'
                 '新增页面、PC 接口、固件接口、工具或文档而没进本页时，测试会失败；'
                 '清单里写了不存在的东西也会失败。</div>')
    return "\n".join(parts)


OVERVIEW_PATH = "/api/overview"
OVERVIEW_PAGE = "/web/overview.html"
MAG_BASELINE_PATH = os.path.join(ROOT, "data", "mag_baseline.json")
RFID_TOOL_DIR = os.path.abspath(os.path.join(ROOT, "..", "tools", "rfid"))
DIAG_PATH = "/api/diag"
RUNTIME_PATH = os.path.join(ROOT, "out", "runtime_diag.json")
EVENTS_PATH = os.path.join(ROOT, "out", "events.json")          # written by main.py
BOARD_EVENTS_PATH = os.path.join(ROOT, "out", "events_board.json")  # written by serve.py
QR_PATH = "/api/qr"
GO_PATH = "/go"
NAV_PATH = "/web/navigation.html"


class OverviewSources:
    """Board-facing collectors for the overview page.

    Reuses what already works instead of adding a second implementation: mag_baseline owns the
    magnetometer baseline and judgement, tools/rfid/rfid_presence.py owns "is this tag still here".
    Both are read-only; nothing here writes to main.py's state, the baseline or the reader.
    """

    def __init__(self, resolver=None):
        # Re-resolved on every tick, not once here. The audit's first finding was exactly
        # this line: a board address captured at construction meant the overview page kept
        # asking the old host forever while every other consumer had moved.
        self._resolver = resolver or device_registry.Resolver()
        self.board = ""
        self.poller = None
        self.baseline = None
        self.judge = None
        self.mapping = {}
        self.presence = None
        self.presence_module = None
        try:
            # The poller asks the resolver itself, so a change of address is picked up
            # between two samples rather than at the next restart.
            self.poller = mag_baseline.MagPoller(
                "/api/mag", resolver=lambda: self._board_base(),
                signature=lambda: self._signature(),
                admission=lambda: self._resolver.resolve())
            self.poller.start()
        except Exception:                              # noqa: BLE001
            self.poller = None
        self.baseline = mag_baseline.MagBaseline.load(MAG_BASELINE_PATH)
        self.mapping = _load_mapping()
        self.rfid_stale_responses = 0   # /api/rfid answers discarded because the target moved
        self.judge = mag_baseline.MagJudge(self.baseline)
        # The judgement runs on its own beat, not on page requests: the 1 s window needs several
        # samples, and a page that polls once a second would otherwise show UNKNOWN forever.
        self._states = {}
        self._stop = threading.Event()
        threading.Thread(target=self._tick, daemon=True, name="overview-mag").start()
        try:
            sys.path.insert(0, RFID_TOOL_DIR)
            import rfid_presence                        # noqa: PLC0415 - optional, tools-side
            self.presence_module = rfid_presence
            self.presence = rfid_presence.Presence()
        except Exception:                              # noqa: BLE001
            self.presence = None

    def _signature(self):
        """Identity + generation, so the magnetometer cache can tell "same situation" apart."""
        resolution = self._resolver.resolve()
        return resolution.signature()

    def _board_base(self) -> str:
        """Where the board is now, as a base URL, or "" when its data may not be used.

        This feeds the overview page's magnetometer and RFID cards, which are *business* data:
        they say what is happening in this car park. So the test is `allows_business_data`, not
        "is it worth a request" - a candidate address is worth probing and is not worth
        presenting.
        """
        resolution = self._resolver.resolve()
        self.board = resolution.url
        self.resolution = resolution
        return resolution.url if resolution.allows_business_data else ""

    def _tick(self, period=0.25):
        while not self._stop.is_set():
            try:
                self._board_base()
                if self.poller is not None and self.judge is not None:
                    now = time.time()
                    # One signature for both: the snapshot is taken *of* the target the judge
                    # is asked to judge. Two separate reads could disagree, and the window would
                    # then open with the previous generation's samples.
                    signature = self._signature()
                    self._states = self.judge.update(
                        self.poller.snapshot(now, signature=signature), now, signature=signature)
            except Exception:                          # noqa: BLE001
                pass
            self._stop.wait(period)

    def magnetometers(self, now):
        if self.poller is None:
            return None, self.mapping, self.baseline
        return self._states, self.mapping, self.baseline

    def rfid(self):
        base = self._board_base()
        if not base:
            # No trusted address: the presence table must not keep serving the last reading as
            # if it were current, and the sample has to be re-earned after a re-resolution.
            if self.presence is not None:
                self.presence.update(None, signature=self._signature())
            return None
        before = self._signature()
        document = _http_json(f"{base}/api/rfid")
        # Re-read the target *after* the answer arrived. The signature taken before the request
        # says what we asked; it says nothing about what happened meanwhile, and passing it to
        # update() compares the old situation with itself.
        current = self._resolver.resolve()
        after = current.signature()
        if not current.allows_business_data or after != before:
            self.rfid_stale_responses += 1
            if self.presence is not None:
                # Not adopted. update(None, after) still performs the generation reset, so the
                # table is emptied for the new target instead of keeping the old device's tags.
                self.presence.update(None, signature=after)
            return None
        if self.presence is not None:
            self.presence.update(document, signature=after)
        return document


def _http_json(url, timeout=2.0):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception:                                  # noqa: BLE001
        return None


def _board_address() -> str:
    """Where the board is *now*, re-resolved on every call.

    Delegates to the registry, which is the only thing that knows a device identity as well
    as an address. A cached answer here is how a console ends up asking a host nobody is
    listening on.
    """
    return board_resolution().url


def _load_mapping():
    path = os.path.join(ROOT, "config", "mag_bays.json")
    mapping = {bay: None for bay in ("B1", "B2", "B3", "B4")}
    try:
        with open(path, encoding="utf-8") as handle:
            for bay, entry in (json.load(handle).get("bays") or {}).items():
                mapping[bay] = (entry or {}).get("channel")
    except (OSError, ValueError):
        pass
    return mapping


def build_diag_sources(server, board_host: str = "", runtime_path: str = None,
                       events_path: str = None, board_events_path: str = None) -> dict:
    """Create the poller, its recorder and the read-only event view, and start collecting.

    Building and starting are one step because a poller that exists but is not collecting is
    a trap: readers would see an empty board section and nothing would ever fill it. The
    collector starts here, at service start, so the history exists whether or not anyone ever
    opens the page.
    """
    handler = server.RequestHandlerClass if hasattr(server, "RequestHandlerClass") else None
    events_file = events_path or getattr(handler, "events_path", None) or EVENTS_PATH
    board_file = board_events_path or getattr(handler, "board_events_path", None) \
        or BOARD_EVENTS_PATH
    recorder = events_module.EventLog(board_file)
    # An explicitly supplied address is fixed; otherwise re-resolve from discovery on every
    # look, because the address comes from DHCP and a cached one is a console pointed at a
    # host nobody is on.
    fixed = (board_host or "").rstrip("/")
    poller = diagnostics.BoardPoller(
        fixed or _board_address(),
        resolve=None if fixed else _board_address,
        # With a fixed address (tests, or an explicitly pinned board) there is no identity to
        # key on; otherwise the poller keys its cache on the device and its generation.
        resolutions=None if fixed else _board_resolution,
        observer=lambda observation: observe_board(server, observation),
    )
    sources = {
        "board": poller,
        "events": events_module.MergedEvents([events_file, board_file]),
        "recorder": recorder,
    }
    server.diag_sources = sources
    poller.start()
    return sources


def observe_board(server, observation: dict) -> None:
    """Record what a board poll learned, as transitions, into this server's own log.

    A module-level function rather than a handler method because the observer outlives any
    single request: it is a callback the poller holds for the life of the server.

    Two rules, both learned the hard way:

    * **Only a real observation may be recorded.** When the board did not answer there is
      nothing to say about its LED, its beacon or its readers - and in particular nothing
      that could look like a recovery. An unreachable board produces one event, not seven.
    * **The states are the firmware's own states.** The LED fetch is reported by the stage
      that failed (http / json / spots / stale), not as a generic "failed", because those
      four have four different fixes. The same for the output mode.
    """
    sources = getattr(server, "diag_sources", None) or {}
    recorder = sources.get("recorder")
    if recorder is None:
        return

    written = []
    if not observation.get("ok"):
        invalid = observation.get("invalid")
        written += recorder.note_many([(
            "board_link",
            "invalid" if invalid else "unreachable",
            invalid or observation.get("error") or "",
        )])
    else:
        written += recorder.note_many([("board_link", "reachable", "")])

        fetch = observation.get("led_fetch")
        # "unknown" is not a state the board reported; it means the document did not
        # establish one. Recording it would be inventing a transition, and a later real value
        # would then look like a recovery from something that never happened.
        if fetch and fetch != "unknown":
            written += recorder.note_many([(
                "led_fetch", fetch,
                "" if fetch == "ok" else f"the state document failed at the {fetch} stage",
            )])
        route = observation.get("led_route")
        if route:
            written += recorder.note_many([(
                "led_route", route,
                "" if route == "ok" else "the route document was not usable",
            )])
        mode = observation.get("led_mode")
        if mode:
            written += recorder.note_many([(
                "led_mode", mode,
                "" if mode == "business" else f"output mode: {mode}",
            )])
        beacon = observation.get("beacon")
        if beacon:
            written += recorder.note_many([(
                "beacon", beacon,
                "" if beacon == "heard" else
                ("board fell back to its compiled-in server address"
                 if beacon == "fallback" else "no beacon is in use"),
            )])
        host = observation.get("server_host")
        if host:
            written += recorder.note_many([(
                "server_host", host, "the board's effective server address changed",
            )])
        # RFID and the magnetometers are reported by the board's own states, which already
        # keep "no tag" apart from "reader stopped".
        document = observation.get("document") or {}
        rfid = (document.get("rfid") or {}).get("state")
        if rfid:
            written += recorder.note_many([("rfid", rfid, "")])
        mag = (document.get("mag") or {}).get("state")
        if mag:
            written += recorder.note_many([("mag", mag, "")])

    for event in written:
        sys.stderr.write("  event %s: %s -> %s%s\n" % (
            event["source"], event["from"], event["to"],
            f"  ({event['reason']})" if event["reason"] else ""))
    if written:
        recorder.flush()


class Handler(SimpleHTTPRequestHandler):
    """Static files, plus /api/route. Paths are set on the class by serve()."""

    map_path = os.path.join(ROOT, "out", "parking_map.json")
    state_path = os.path.join(ROOT, "out", "parking_state.json")
    route_path = os.path.join(ROOT, "out", "route.json")
    runtime_path = RUNTIME_PATH
    events_path = EVENTS_PATH
    board_events_path = BOARD_EVENTS_PATH

    # No caching anywhere: the page polls the state and the route, and a cached contract would
    # be the one thing worse than a stale one - a stale one you cannot tell is stale.
    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, fmt: str, *args) -> None:
        # The default writes to stderr on every icon request; this keeps one line per API call.
        if self.path.startswith(API_PATH):
            sys.stderr.write("  api %s\n" % (fmt % args))

    def do_GET(self) -> None:                                   # noqa: N802  (stdlib naming)
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/":
            return self._index()
        if parsed.path == GO_PATH:
            return self._go()
        if parsed.path == QR_PATH:
            return self._qr()
        if parsed.path == OVERVIEW_PATH:
            return self._overview()
        if parsed.path == DIAG_PATH:
            return self._diag()
        if parsed.path.startswith(DOCS_PATH):
            return self._doc(parsed.path)
        if parsed.path != API_PATH:
            return super().do_GET()
        self._api_route(urllib.parse.parse_qs(parsed.query))

    def _doc(self, path: str) -> None:
        """Serve exactly the allowlisted documents, and nothing else.

        The console needs the docs; the docs live outside the directory this server is rooted at, and
        the tempting shortcut - point --root at the repository - would publish vision/config/
        parking_spots.json and vision/data/labels along with them. So this is a separate, read-only
        route over an explicit allowlist.

        The requested name is compared against the allowlist as a whole string, after stripping the
        prefix. No os.path.join, no normalisation, no '../' handling: a name that is not literally in
        DOC_ALLOW cannot resolve to anything, which is a stronger guarantee than trying to sanitise
        the input. Measured: /docs/../vision/config/parking_spots.json, /docs/../../etc/passwd and
        /docs/%2e%2e%2fREADME.md all get 404.

        The allowlist answers "may this name be requested"; it says nothing about what the name
        resolves to. A symlink at docs/known-issues.md pointing at ../../.ssh/id_rsa is an allowlisted
        name, and checking the *parent* directory - which is what this used to do - passes it happily,
        because the parent of the link is still docs/. So the check is on the resolved *file*:
        os.path.realpath(full) must be inside the real docs directory. Tested with a symlink that
        escapes, in an isolated temporary tree.
        """
        name = path[len(DOCS_PATH):]
        if name not in DOC_ALLOW or not name.endswith(".md"):
            return self._json(404, {"error": "no such document",
                                    "hint": f"GET / 列出所有可用文档；只有白名单里的文件名可读"})
        full = os.path.join(DOCS_DIR, name)
        root = os.path.realpath(DOCS_DIR)
        real = os.path.realpath(full)                 # follows symlinks, the whole point
        if os.path.dirname(real) != root:
            # Either a symlink out of the directory, or a path that resolves somewhere else
            # entirely. Both are refused, and the two are not distinguished in the response: a
            # difference in the answer is a hint about the filesystem.
            return self._json(404, {"error": "no such document"})
        try:
            with open(real, "rb") as handle:
                body = handle.read()
        except OSError:
            return self._json(404, {"error": "document is allowlisted but missing on disk",
                                    "name": name})
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _diag(self) -> None:
        """GET /api/diag - the PC's view of everything, in one read-only document.

        Assembled from files this server already has and one budgeted request to the board.
        Nothing here writes a business document; the board is polled at most once a second
        and the answer is shared, because the camera behind it has a single frame queue and
        a diagnostics page left open must not cost frames.
        """
        try:
            document = self._diag_document()
        except Exception as exc:                       # noqa: BLE001 - a diagnostic must not 500
            return self._json(500, {"error": f"{type(exc).__name__}: {exc}",
                                    "schema": diagnostics.SCHEMA})
        return self._json(200, document)

    def _diag_document(self) -> dict:
        sources = self._diag_sources()
        return diagnostics.build(
            runtime_path=self.runtime_path,
            state_path=self.state_path,
            map_path=self.map_path,
            route_path=self.route_path,
            board=sources["board"],
            events=sources["events"],
        )

    def _diag_sources(self) -> dict:
        """The server's diagnostics sources. Created once, by serve(), under a lock."""
        lock = getattr(self.server, "diag_lock", None)
        if lock is None:
            lock = threading.Lock()
            self.server.diag_lock = lock
        with lock:
            if getattr(self.server, "diag_sources", None) is None:
                # Only reachable if something built the server without serve(); pass the
                # handler's own paths rather than falling back to the module defaults, which
                # would point at the real out/ directory in a test.
                self.server.diag_sources = build_diag_sources(
                    self.server, runtime_path=self.runtime_path,
                    events_path=self.events_path,
                    board_events_path=self.board_events_path)
            return self.server.diag_sources

    def _overview(self) -> None:
        """Vision, magnetometer and RFID in one document, each with its own freshness."""
        try:
            document = self._overview_document()
        except Exception as exc:                       # noqa: BLE001 - the page must still load
            return self._json(500, {"error": f"{type(exc).__name__}: {exc}"})
        return self._json(200, document)

    def _overview_document(self) -> dict:
        now = time.time()
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                state_doc = json.load(handle)
        except (OSError, ValueError):
            state_doc = None

        sources = self._sources()
        mag_states, mapping, baseline = sources.magnetometers(now)
        rfid_doc = sources.rfid()
        return overview.build(state_doc, mag_states, mapping, baseline, rfid_doc,
                              sources.presence, now=now, state_path=self.state_path)

    def _sources(self):
        """The board-facing collectors, created once per server rather than per request."""
        if getattr(self.server, "overview_sources", None) is None:
            self.server.overview_sources = OverviewSources()
        return self.server.overview_sources

    def _qr(self) -> None:
        """Return the current PC's navigation URL and its QR module matrix."""
        if not qr_data.available():
            return self._json(503, {
                "error": "the QR library is not installed in this interpreter",
                "hint": "pip install qrcode in the python that runs serve.py, "
                        "or run serve.py with the vision-dev interpreter",
                "interpreter": sys.executable})
        try:
            payload = qr_data.navigation_url(self.headers.get("Host", ""))
            document = qr_data.document(payload)
        except ValueError as exc:
            return self._json(400, {"error": str(exc),
                                    "hint": "use this PC's LAN address in the Host header"})
        self._json(200, document)

    def _go(self) -> None:
        """Short path for the QR code on the gate's panel.

        The panel holds a baked QR matrix, and a shorter payload means a lower
        version means bigger modules means a phone can read it from further away.
        /web/navigation.html is 45 characters and lands on version 3 (6 px per
        module on a 240 px panel); /go is 28 and lands on version 2 (7 px). Same
        code, one pixel larger, for a string nobody reads.

        A redirect rather than a copy of the page so there is still exactly one
        navigation page.
        """
        self.send_response(302)
        self.send_header("Location", NAV_PATH)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _index(self) -> None:
        """The console: everything this server and its neighbours actually offer.

        Rendered from what is on disk and in the firmware source (see render_index above), not from a
        list of strings. The previous version was hand-written and drifted twice - the overview page
        and the two MJPEG relays were only discoverable by reading the code, and the three data
        contracts were listed nowhere at all.
        """
        try:
            body = render_index().encode("utf-8")
        except Exception as exc:                       # noqa: BLE001 - the page must still load
            body = ("<!doctype html><meta charset=utf-8><title>console</title>"
                    "<p>console render failed: %s: %s</p>"
                    % (type(exc).__name__, exc)).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _api_route(self, query: dict) -> None:
        # "No target" has to be sayable. out/route.json is otherwise write-only, and the bay
        # lights would show the last target forever after a navigation ends.
        if (query.get("clear") or [""])[0] in ("1", "true", "yes"):
            document = route.navigation_ended().as_document()
            try:
                contract.write_json(self.route_path, document)
            except OSError as exc:
                sys.stderr.write(f"  could not write {self.route_path}: {exc}\n")
            return self._json(200, document)

        spot = (query.get("spot") or [""])[0].strip()
        if not spot:
            return self._json(400, {"error": "no spot named",
                                    "hint": f"GET {API_PATH}?spot=<bay id>"})

        map_doc = route.load_document(self.map_path)
        if not map_doc:
            return self._json(503, {"error": "no map",
                                    "hint": f"run src/emit_map.py (looked at {self.map_path})"})
        state_doc = route.load_document(self.state_path)
        if not state_doc:
            return self._json(503, {"error": "no state",
                                    "hint": f"run src/main.py (looked at {self.state_path})"})

        # The existing planning call, unchanged. Refusals are answers and are returned as they
        # are, with their own codes.
        planned = route.plan(map_doc, state_doc, spot)
        document = planned.as_document()
        if document.get("ok") is False:
            # A refusal is an answer, not a new target. This used to be written over route.json, and
            # that is how an active navigation lost its target: the page replans on a timer, the
            # target bay reads OCCUPIED rather than EMPTY - which a change in lighting is enough to
            # cause - the replan is refused with spot-not-free, and the refusal replaced the route.
            # The yellow light went out with the target still nominally set. Only an explicit clear,
            # an arrival or a stop elsewhere may end a target now.
            kept = route.load_document(self.route_path) or {}
            document["kept_target"] = kept.get("target_spot") if kept.get("ok") else None
            if document["kept_target"]:
                sys.stderr.write("  route refused (%s); keeping the target %s\n"
                                 % (document.get("code"), document["kept_target"]))
            return self._json(200, document)
        try:
            contract.write_json(self.route_path, document)
        except OSError as exc:
            sys.stderr.write(f"  could not write {self.route_path}: {exc}\n")
        self._json(200, document)

    def _json(self, status: int, body: dict) -> None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def start_lifecycle(state_path: str, route_path: str, period: float = 0.5):
    """End a navigation when the tracked vehicle settles, with or without a browser open.

    The page does this itself while it is open, and did so before this existed - which is why the
    target survived whenever nobody was looking at the navigation tab. Running it in the server makes
    the ending independent of who is watching.

    Returns the thread so a test can stop it.
    """
    lifecycle = nav_lifecycle.NavLifecycle(state_path, route_path)

    def loop():
        while True:
            try:
                outcome = lifecycle.step()
                if outcome:
                    sys.stderr.write("  nav ended: %s (%s)\n" % (outcome["ended"], outcome["reason"]))
            except Exception as exc:                   # noqa: BLE001 - never take the server down
                sys.stderr.write("  nav lifecycle: %s: %s\n" % (type(exc).__name__, exc))
            time.sleep(period)

    thread = threading.Thread(target=loop, daemon=True, name="nav-lifecycle")
    thread.lifecycle = lifecycle
    thread.start()
    return thread


def serve(port: int = 8010, root: str = ROOT, map_path: str = None,
          state_path: str = None, route_path: str = None,
          host: str = "127.0.0.1", runtime_path: str = None,
          events_path: str = None, board_events_path: str = None,
          board_host: str = "") -> ThreadingHTTPServer:
    """Build the server without starting it, so a test can drive it on a random port."""
    handler = type("BoundHandler", (Handler,), {
        "map_path": map_path or Handler.map_path,
        "state_path": state_path or Handler.state_path,
        "route_path": route_path or Handler.route_path,
        "runtime_path": runtime_path or Handler.runtime_path,
        "events_path": events_path or Handler.events_path,
        "board_events_path": board_events_path or Handler.board_events_path,
    })
    server = ThreadingHTTPServer((host, port),
                                 lambda *a, **kw: handler(*a, directory=root, **kw))

    # Diagnostics are part of the service, not of a request: build and start them here, so
    # the board is being observed before the first client arrives and after the last leaves.
    build_diag_sources(server, runtime_path=runtime_path, events_path=events_path,
                       board_events_path=board_events_path, **{"board_host": board_host})

    close = server.server_close

    def close_and_stop():
        sources = getattr(server, "diag_sources", None) or {}
        poller = sources.get("board")
        if poller is not None:
            poller.stop()
        close()

    server.server_close = close_and_stop
    return server


def main() -> int:
    ap = argparse.ArgumentParser(description="Serve the page and the route endpoint")
    ap.add_argument("--port", type=int, default=8010)
    ap.add_argument("--host", default="127.0.0.1",
                    help="interface to bind; 0.0.0.0 is needed for the camera node's bay "
                         "lights to read out/parking_state.json, and it exposes the whole "
                         "--root directory to the LAN, so it is not the default")
    ap.add_argument("--root", default=ROOT, help="static files are served from here")
    ap.add_argument("--map", dest="map_path", default=os.path.join(ROOT, "out", "parking_map.json"))
    ap.add_argument("--state", dest="state_path",
                    default=os.path.join(ROOT, "out", "parking_state.json"))
    ap.add_argument("--route-out", dest="route_path",
                    default=os.path.join(ROOT, "out", "route.json"))
    args = ap.parse_args()

    server = serve(args.port, args.root, args.map_path, args.state_path, args.route_path,
                   args.host)
    start_lifecycle(args.state_path, args.route_path)
    print(f"page     http://localhost:{args.port}/web/index.html")
    print(f"endpoint GET http://localhost:{args.port}{API_PATH}?spot=<bay id>")
    print(f"map      {args.map_path}")
    print(f"state    {args.state_path}")
    if args.host in ("127.0.0.1", "localhost"):
        print("bound    loopback only - the camera node cannot reach this;"
              " use --host 0.0.0.0 to let the bay lights read the state")
    else:
        print(f"bound    {args.host}:{args.port} - reachable from the LAN,"
              f" which means all of {args.root} is too")
    print("ctrl-c to stop")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
