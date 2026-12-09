"""The console must not drift out of date, and the docs route must not leak the repository.

Two things are checked here, and they are different in kind.

The first is completeness. The index page at "/" was hand-written and drifted twice: the overview
page and the two MJPEG relays existed but were only discoverable by reading the code, and the three
data contracts were listed nowhere at all. So the page is now rendered from what is actually on disk
and in the firmware source, and this file checks the consequences: every page, every registered
firmware URI, every data contract, every allowlisted document, every start.sh subcommand and every
tool that exists must appear on the page. Add one and forget the page, and this fails.

The second is containment. /docs/<name> exists because the documents live outside the directory the
server is rooted at, and the obvious shortcut - move the root up to the repository - would publish
the operator's calibration and the training labels with them. The route is an allowlist compared as a
whole string, and the traversal cases below are the reason it is written that way.

Run:  python -m pytest vision/tests/test_console.py
"""

from __future__ import annotations

import os
import re
import sys
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

import serve                                                    # noqa: E402

ROOT = serve.ROOT
REPO = serve.REPO


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

@contextmanager
def console_server():
    server = serve.serve(0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def fetch(url: str):
    """(status, bytes). A 4xx is a result, not an exception."""
    try:
        with urllib.request.urlopen(url, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def page() -> str:
    return serve.render_index()


# ---------------------------------------------------------------------------
# the discovery functions describe reality, not a wish
# ---------------------------------------------------------------------------

def test_every_web_page_is_discovered():
    on_disk = sorted(n for n in os.listdir(os.path.join(ROOT, "web")) if n.endswith(".html"))
    assert serve.web_pages() == on_disk
    assert on_disk, "there are pages; discovering none would hide all of them"


def test_every_registered_firmware_uri_is_discovered():
    """Parsed from the C source, and cross-checked against the source by hand here."""
    found = {uri for uri, _method, _state in serve.board_routes()}
    source = ""
    for name in os.listdir(serve.FIRMWARE_MAIN):
        if name.endswith(".c"):
            source += open(os.path.join(serve.FIRMWARE_MAIN, name), encoding="utf-8",
                           errors="replace").read()
    # Every literal URI mentioned anywhere must be accounted for, reachable or not.
    literals = set(re.findall(r'\.uri\s*=\s*"(/[^"]*)"', source))
    for macro in re.findall(r"\.uri\s*=\s*(STREAM_\w+)", source):
        for header in ("stream.h",):
            text = open(os.path.join(serve.FIRMWARE_MAIN, header), encoding="utf-8").read()
            hit = re.search(r'#define\s+%s\s+"([^"]+)"' % macro, text)
            if hit:
                literals.add(hit.group(1))
    assert literals <= found, f"注册了但没被发现的 URI: {sorted(literals - found)}"


def test_bench_and_ota_are_parsed_as_post():
    methods = {uri: method for uri, method, _s in serve.board_routes()}
    assert methods.get("/api/bench") == "POST"
    assert methods.get("/api/ota/check") == "POST"
    assert methods.get("/api/mag") == "GET"


def test_camera_diag_is_marked_unreachable():
    """camera_diag_register() has no caller; a live GET returns 404. It must not be advertised."""
    state = {uri: s for uri, _m, s in serve.board_routes()}
    assert state.get("/api/camera-diag") == "unreachable", \
        "camera_diag 只有在被调用时才有效，现在没有调用点"
    assert "/api/camera-diag" not in [u for u, _m, s in serve.board_routes() if s == "reachable"]


def test_start_subcommands_are_discovered():
    found = set(serve.start_commands())
    assert {"start", "stop", "restart", "status", "edit", "logs", "label", "beacon", "ota"} <= found


def test_docs_allowlist_covers_every_document():
    on_disk = {n for n in os.listdir(serve.DOCS_DIR) if n.endswith(".md")}
    assert on_disk, "docs/ should have documents"
    assert on_disk == set(serve.DOC_ALLOW), (
        f"文档与白名单不一致: 磁盘有而白名单无 {sorted(on_disk - set(serve.DOC_ALLOW))}, "
        f"白名单有而磁盘无 {sorted(set(serve.DOC_ALLOW) - on_disk)}")
    # available_docs() preserves the allowlist order on purpose (the page lists them that way);
    # what matters here is that the set matches the disk exactly.
    assert set(serve.available_docs()) == on_disk


# ---------------------------------------------------------------------------
# nothing that exists is missing from the page
# ---------------------------------------------------------------------------

def test_every_page_is_linked():
    html = page()
    for name in serve.web_pages():
        assert f"/web/{name}" in html, f"页面 {name} 没出现在控制台上"


def test_every_data_contract_is_linked():
    html = page()
    for name in serve.data_contracts():
        assert f"/out/{name}" in html, f"数据契约 {name} 没出现在控制台上"
    assert serve.data_contracts(), "out/ 里应该有契约文件"


def test_every_live_firmware_uri_is_listed_with_its_method():
    html = page()
    for uri, method, state in serve.board_routes():
        if state != "reachable":
            continue
        assert re.search(r"%s\s*%s" % (method, re.escape(uri)), html), \
            f"固件接口 {method} {uri} 没出现在控制台上"


def test_every_start_subcommand_is_documented():
    html = page()
    for cmd in serve.start_commands():
        assert re.search(r"start\.sh\s+%s\b" % re.escape(cmd), html), \
            f"start.sh {cmd} 没出现在控制台上"


def test_every_allowlisted_doc_is_linked():
    html = page()
    for name in serve.DOC_ALLOW:
        assert f"{serve.DOCS_PATH}{name}" in html, f"文档 {name} 没出现在控制台上"


def test_every_tool_on_disk_is_documented():
    """Every script under tools/ appears, so a new diagnostic cannot be invisible."""
    html = page()
    missing = []
    for base, _dirs, files in os.walk(serve.TOOLS_DIR):
        rel_dir = os.path.relpath(base, REPO)
        for name in sorted(files):
            if not name.endswith((".py", ".sh")):
                continue
            rel = os.path.join(rel_dir, name)
            if name in ("__init__.py",):
                continue
            stem = rel[:-3] if rel.endswith(".py") else rel
            if rel not in html and stem not in html:
                missing.append(rel)
    assert not missing, f"这些工具没出现在控制台上: {missing}"


def test_every_declared_port_is_listed():
    html = page()
    ports = []
    with open(os.path.join(REPO, "start.sh"), encoding="utf-8") as handle:
        text = handle.read()
    for name in ("VISION_PORT", "OTA_PORT", "BEACON_PORT", "ANNOTATED_PORT"):
        hit = re.search(r"^%s=(\d+)$" % name, text, re.M)
        if hit:
            ports.append(hit.group(1))
    for port in ports + ["8030", "8040"]:
        assert port in html, f"端口 {port} 没出现在控制台上"


def test_udp_beacon_is_not_presented_as_a_web_page():
    """Port 9999 is a broadcast socket; a <a href> to it would be a lie a browser cannot dismiss."""
    html = page()
    assert "9999" in html
    assert not re.search(r'href="[^"]*:9999', html), "9999 是 UDP 广播，不能做成网页链接"
    assert "UDP" in html


def test_bench_is_described_as_a_blocking_operation_and_not_linkable():
    html = page()
    assert "/api/bench" in html
    assert re.search(r"20\s*秒", html), "bench 固定跑 20 秒，必须写明"
    assert "POST" in html
    # No incidental trigger: no anchor or img/form may point at it.
    for pattern in (r'href="[^"]*/api/bench', r'src="[^"]*/api/bench', r'action="[^"]*/api/bench'):
        assert not re.search(pattern, html), "不允许用 GET 链接触发 POST /api/bench"


def test_page_does_not_claim_live_service_status():
    """The port table is a static description; ./start.sh status is where liveness lives."""
    html = page()
    assert "静态清单" in html
    assert "./start.sh status" in html


# ---------------------------------------------------------------------------
# the curated descriptions stay in step with the discovered reality
# ---------------------------------------------------------------------------

def test_page_notes_have_no_stale_entries():
    pages = set(serve.web_pages())
    assert set(serve.PAGE_NOTES) <= pages, \
        f"PAGE_NOTES 里有不存在的页面: {sorted(set(serve.PAGE_NOTES) - pages)}"


def test_contract_notes_have_no_stale_entries():
    on_disk = set(serve.data_contracts())
    assert set(serve.CONTRACT_NOTES) <= on_disk, \
        f"CONTRACT_NOTES 里有不存在的文件: {sorted(set(serve.CONTRACT_NOTES) - on_disk)}"


def test_board_route_notes_have_no_stale_entries():
    live = {uri for uri, _m, state in serve.board_routes() if state == "reachable"}
    assert set(serve.BOARD_ROUTE_NOTES) == live, (
        "固件接口说明与实测不一致: 缺说明 "
        f"{sorted(live - set(serve.BOARD_ROUTE_NOTES))}, 多说明 "
        f"{sorted(set(serve.BOARD_ROUTE_NOTES) - live)}")


def test_tool_groups_only_name_files_that_exist():
    missing = [path for _group, tools in serve.TOOL_GROUPS for path, *_rest in tools
               if not os.path.exists(os.path.join(REPO, path))]
    assert not missing, f"工具清单里有不存在的路径: {missing}"


def test_start_rows_only_reference_real_commands():
    """No invented syntax: each documented command must start with a real subcommand or flag."""
    commands = set(serve.start_commands())
    flags = {"--source", "--no-ota", "--no-beacon", "--ota", "--beacon", "--all", "-h", "--help"}
    for line, _note in serve.START_ROWS:
        first = line.split()[0]
        if first in ("./start.sh",):
            parts = line.split()
            if len(parts) < 2:
                continue
            second = parts[1]
            ok = second in commands or second in flags or second.startswith("--source")
            assert ok, f"start.sh 不认这个子命令: {line}"
        elif first == "./run.sh":
            continue
        else:
            raise AssertionError(f"未知工具: {line}")


def test_curated_tool_commands_are_not_invented():
    """Every documented command must be runnable syntax, and its script must exist."""
    for _group, tools in serve.TOOL_GROUPS:
        for path, _what, cmd, _needs, _hw in tools:
            assert cmd and cmd.strip(), f"{path} 没有执行命令"
            exe = cmd.split()[0]
            if exe == "python":
                target = cmd.split()[1]
                if target == "-m":
                    # python -m <module> <dir>: the module is a package name, not a path; the
                    # argument after it is the path and that is what must exist.
                    words = [w for w in cmd.split()[2:] if not w.startswith("-")]
                    target = words[1] if len(words) > 1 else ""
                if target:
                    assert os.path.exists(os.path.join(REPO, target)), f"{path}: 不存在 {target}"
            elif exe == "node":
                assert os.path.exists(os.path.join(REPO, cmd.split()[1]))
            elif exe == "bash":
                assert os.path.exists(os.path.join(REPO, cmd.split()[1]))
            elif exe.startswith("./"):
                assert os.path.exists(os.path.join(REPO, exe.lstrip("./"))), f"{path}: 不存在 {exe}"


def test_no_tool_is_described_as_verified():
    """The audit did not run them; the page must say so rather than imply a green tick."""
    html = page()
    assert "没有在本次任务中逐条执行" in html


# ---------------------------------------------------------------------------
# /docs/<name>: exactly the allowlist, nothing else
# ---------------------------------------------------------------------------

def test_allowlisted_document_is_served():
    with console_server() as base:
        status, body = fetch(f"{base}{serve.DOCS_PATH}known-issues.md")
        assert status == 200
        assert body, "文档内容不能为空"
        assert "已知问题" in body.decode("utf-8")


def test_every_allowlisted_document_is_served():
    with console_server() as base:
        for name in serve.available_docs():
            status, body = fetch(f"{base}{serve.DOCS_PATH}{name}")
            assert status == 200, name
            assert body, name


def test_traversal_and_non_allowlisted_names_are_refused():
    attempts = [
        "/docs/../vision/config/parking_spots.json",
        "/docs/../../README.md",
        "/docs/%2e%2e%2f%2e%2e%2fREADME.md",
        "/docs/..%2fvision%2fconfig%2fparking_spots.json",
        "/docs/",
        "/docs/README.md",
        "/docs/parking_spots.json",
        "/docs/known-issues.md.bak",
        "/docs//known-issues.md",
        "/docs/KNOWN-ISSUES.md",
    ]
    with console_server() as base:
        for attempt in attempts:
            status, body = fetch(f"{base}{attempt}")
            assert status == 404, f"{attempt} 应该被拒绝，实际 {status}"
            assert b"parking_spots" not in body and b"# " not in body, attempt


def test_repository_files_outside_docs_are_still_unreachable():
    """The reason the docs route exists instead of raising --root to the repository.

    Note on the encoding: urllib normalises "/../x" to "/x" before sending, so a literal dot-dot never
    reaches the server and proves nothing. The escaped forms below do get through, and are what the
    handler must refuse. The server's root is vision/, so vision/README.md is legitimately readable -
    that is the pre-existing exposure the console documents, not something this change introduced.
    """
    with console_server() as base:
        attempts = [
            "/%2e%2e/start.sh",
            "/%2e%2e/docs/known-issues.md",
            "/%2e%2e/vision/config/parking_spots.json",
            "/..%2fstart.sh",
            "/out/../../start.sh",
            "/web/../../start.sh",
        ]
        for path in attempts:
            status, body = fetch(f"{base}{path}")
            assert status in (403, 404), f"{path} 不该可读，实际 {status}"
            assert b"#!/usr/bin/env bash" not in body, path
        # And the repository root itself must not be enumerable through the docs route.
        status, _body = fetch(f"{base}/docs/")
        assert status == 404


# ---------------------------------------------------------------------------
# the page itself
# ---------------------------------------------------------------------------

def test_console_serves_over_http_and_has_every_section():
    with console_server() as base:
        status, body = fetch(f"{base}/")
        assert status == 200
        html = body.decode("utf-8")
        for heading in ("业务应用", "视觉感知与标定", "硬件设备与接口", "系统数据契约",
                        "诊断与测试工具", "服务拓扑及端口", "启停与运维命令",
                        "项目文档", "安全与使用说明"):
            assert heading in html, f"缺少章节: {heading}"


def test_console_explains_the_qr_loopback_400():
    html = page()
    assert "/api/qr" in html
    assert "预期行为" in html
    assert "127.0.0.1" in html


def test_console_states_the_security_boundary_without_changing_it():
    html = page()
    assert "没有认证" in html or "没有登录" in html
    assert "0.0.0.0" in html
    # It must not claim access control that does not exist.
    assert "局域网可访问 ≠ 已具备身份认证" in html


def test_render_index_is_cheap_and_does_not_touch_the_network():
    """Rendering must not call the board: the console loads on a laptop with no camera."""
    html = render_without_network()
    assert "系统控制台" in html


def render_without_network() -> str:
    import socket
    original = socket.socket.connect

    def refuse(*_a, **_kw):
        raise AssertionError("render_index 不应该建立网络连接")

    socket.socket.connect = refuse
    try:
        return serve.render_index()
    finally:
        socket.socket.connect = original


if __name__ == "__main__":
    raise SystemExit(
        __import__("pytest").main([__file__, "-q"]))
