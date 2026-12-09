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


def test_camera_diag_is_now_actually_registered():
    """P0015 wired up camera_diag_register(); before that it had no caller and answered 404.

    This test used to assert the opposite. It is inverted rather than deleted because the fact
    it guards - "is this endpoint reachable" - is still the thing worth knowing, and the
    reachability inference is still only source analysis: the board was offline when this was
    written, so the 200 is not asserted here, only the registration.
    """
    state = {uri: s for uri, _m, s in serve.board_routes()}
    assert state.get("/api/camera-diag") == "reachable", \
        "camera_diag_register() 现在由 stream_server_start() 调用"
    assert not serve.BOARD_ROUTE_DEAD, "没有已知的死接口"


def test_the_diag_endpoints_are_documented():
    live = {uri: method for uri, method, state in serve.board_routes() if state == "reachable"}
    for uri in ("/api/diag", "/api/camera-diag"):
        assert uri in live, uri
        assert uri in serve.BOARD_ROUTE_NOTES, f"{uri} 没有说明"
        assert live[uri] == "GET"
        assert serve.BOARD_ROUTE_NOTES[uri][1] == "只读", f"{uri} 必须标为只读"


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
# the PC-side API: every branch of Handler.do_GET is on the page
# ---------------------------------------------------------------------------

def _path_constants() -> dict:
    """Every `NAME_PATH = "/..."` in serve.py, resolved from the module's own source.

    The first version of this check carried a hand-written dict of five constants, which meant a
    sixth path added to the handler was silently invisible to the completeness test - the check
    passed by not looking. Now the constants are discovered from the source, so a new one is
    either resolved here or fails the test loudly.
    """
    import inspect
    source = inspect.getsource(serve)
    found = dict(re.findall(r'^(\w+_PATH)\s*=\s*"([^"]+)"\s*$', source, re.M))
    # Constants built with os.path.join (file paths, not URL paths) are not dispatch keys.
    assert found, "没有从 serve.py 解析到任何 *_PATH 常量"
    return found


def _do_get_paths() -> set:
    """The dispatch paths Handler.do_GET actually compares against.

    This is the check the review asked for: the page's PC API table must cover what the handler
    dispatches, so an endpoint added to serve.py cannot stay invisible.
    """
    import inspect
    source = inspect.getsource(serve.Handler.do_GET)
    constants = _path_constants()
    found = set()
    unresolved = set()
    for token in re.findall(r"parsed\.path\s*(?:==|!=|\.startswith\()\s*([A-Za-z_][A-Za-z0-9_]*)",
                            source):
        if token in constants:
            found.add(constants[token])
        elif token.startswith(("GO_", "QR_", "OVERVIEW_", "API_", "DOCS_", "DIAG_")):
            unresolved.add(token)
    assert not unresolved, (
        f"do_GET 用了这些常量但没有解析到它们的值: {sorted(unresolved)} —— "
        "补上 _path_constants 的解析规则，否则完整性检查会静默漏掉这个分支")
    assert found, "没能从 do_GET 解出任何路径"
    return found


def _api_prefix(key: str) -> str:
    """The dispatch path a documented API key belongs to.

    "/api/route?spot=<id>" dispatches as API_PATH; "/docs/<名字>" dispatches as DOCS_PATH. Strip the
    query for the first, the placeholder for the second, so the comparison is between paths.
    """
    return re.sub(r"<[^>]*>", "", key.split("?")[0])


def test_every_pc_api_branch_is_documented():
    dispatched = _do_get_paths()
    documented = {_api_prefix(path) for path in serve.PC_API}
    # "/" and the static-file fallthrough are described in prose; the constants are the API surface.
    assert dispatched <= documented, (
        f"do_GET 分派了但控制台没写: {sorted(dispatched - documented)}")


def test_pc_api_has_no_stale_entries():
    dispatched = _do_get_paths()
    documented = {_api_prefix(path) for path in serve.PC_API}
    assert documented <= dispatched, (
        f"控制台写了但 do_GET 不分派: {sorted(documented - dispatched)}")


def test_both_route_forms_are_documented_and_marked_side_effecting():
    assert "/api/route?spot=<id>" in serve.PC_API
    assert "/api/route?clear=1" in serve.PC_API
    for key in ("/api/route?spot=<id>", "/api/route?clear=1"):
        method, kind, _note = serve.PC_API[key]
        assert method == "GET", "方法不得改动：契约就是 GET"
        assert "副作用" in kind, f"{key} 会写 route.json，必须标注副作用"


def test_side_effecting_endpoints_are_not_links():
    """A GET that changes state must not be reachable by a click, a prefetch or a reload."""
    html = page()
    for key, (method, kind, _note) in serve.PC_API.items():
        if "副作用" not in kind:
            continue
        path = key.split("?")[0]
        for pattern in (r'href="[^"]*%s', r'src="[^"]*%s', r'action="[^"]*%s'):
            assert not re.search(pattern % re.escape(path), html), \
                f"{method} {key} 有副作用，不允许做成链接"


def test_read_only_endpoints_are_described_as_read_only():
    for key in ("/api/overview", "/api/qr", "/go"):
        _method, kind, _note = serve.PC_API[key]
        assert kind.startswith("只读"), key


# ---------------------------------------------------------------------------
# nothing that exists is missing from the page
# ---------------------------------------------------------------------------

def test_every_page_is_linked():
    html = page()
    for name in serve.web_pages():
        assert f"/web/{name}" in html, f"页面 {name} 没出现在控制台上"


def test_the_three_contracts_are_always_listed():
    """Fixed system capability, not runtime artefacts: an empty out/ must not empty this section.

    Discovered the hard way - filtering by os.path.exists() meant a fresh clone showed no contracts
    at all, and a contract that stopped being produced would have quietly disappeared instead of
    showing up as missing.
    """
    assert serve.data_contracts() == ["parking_map.json", "parking_state.json", "route.json"]
    html = page()
    for name in serve.CONTRACT_ORDER:
        assert f"/out/{name}" in html, f"数据契约 {name} 没出现在控制台上"


def test_contract_presence_is_reported_but_not_used_as_a_filter(tmp_path, monkeypatch):
    """With nothing in out/, all three are still listed and each says it is not generated."""
    monkeypatch.setattr(serve, "OUT_DIR", str(tmp_path))
    assert serve.data_contracts() == list(serve.CONTRACT_ORDER)
    assert serve.contract_state("parking_state.json") is False
    html = serve.render_index()
    for name in serve.CONTRACT_ORDER:
        assert f"/out/{name}" in html, name
    assert html.count(">未生成<") >= 3, "三个契约都应标成未生成"
    assert html.count(">已生成<") == 0, "空目录里不该有「已生成」标签"

    # And with the files present, they say so.
    for name in serve.CONTRACT_ORDER:
        (tmp_path / name).write_text("{}", encoding="utf-8")
    html = serve.render_index()
    assert html.count(">已生成<") >= 3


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
# how each line was obtained, and how much it is worth
# ---------------------------------------------------------------------------

def test_the_five_discovery_kinds_are_distinguished():
    """A directory listing, a regex over C, a hand-written table and a live HTTP check are not the
    same kind of evidence, and the page must not present them as if they were."""
    names = [name for name, _how, _note in serve.DISCOVERY_KINDS]
    assert names == ["自动发现", "源码静态分析", "静态能力清单", "实际 HTTP 验证", "实时运行状态"]
    html = page()
    for name in names:
        assert name in html, f"第 11 节缺少来源说明: {name}"


def test_firmware_routes_are_not_claimed_as_runtime_proof():
    html = page()
    # The page must say, in so many words, that the firmware section is source analysis.
    assert "正则" in html
    assert "不能" in html and "证明" in html, "必须说明源码分析不等于运行时可达性证明"
    # And it must point at the counter-example it measured.
    assert "/api/camera-diag" in html
    assert "404" in html


def test_console_does_not_claim_live_status():
    html = page()
    assert "不做心跳" in html or "不是心跳" in html
    assert "./start.sh status" in html


# ---------------------------------------------------------------------------
# cold start: no out/, nothing produced yet
# ---------------------------------------------------------------------------

def test_cold_start_console_serves_and_lists_the_contracts(tmp_path, monkeypatch):
    """A fresh clone has no out/. The console must still open, and still list all three contracts.

    Served with an explicitly empty root, so the static file server has nothing to give either: this
    is the closest thing to "git clone, run serve.py, open the page".
    """
    empty = tmp_path / "out"
    empty.mkdir()
    (tmp_path / "web").mkdir()
    monkeypatch.setattr(serve, "OUT_DIR", str(empty))
    server = serve.serve(0, root=str(tmp_path),
                         map_path=str(empty / "parking_map.json"),
                         state_path=str(empty / "parking_state.json"),
                         route_path=str(empty / "route.json"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_address[1]}"
        status, body = fetch(f"{base}/")
        assert status == 200
        html = body.decode("utf-8")
        for name in serve.CONTRACT_ORDER:
            assert f"/out/{name}" in html, f"冷启动时契约 {name} 消失了"
        assert html.count(">未生成<") >= 3
        assert html.count(">已生成<") == 0
        # The contract files genuinely are not there; the console says so rather than pretending.
        for name in serve.CONTRACT_ORDER:
            status, _b = fetch(f"{base}/out/{name}")
            assert status == 404, f"{name} 在冷启动时不该存在"
        # And the docs route still works with no runtime data at all.
        status, _b = fetch(f"{base}/docs/known-issues.md")
        assert status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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


@contextmanager
def server_with_docs(tmp_root, allow):
    """A console whose docs directory and allowlist are the ones given, in a throwaway tree."""
    docs = os.path.join(tmp_root, "docs")
    os.makedirs(docs, exist_ok=True)
    saved = (serve.DOCS_DIR, serve.DOC_ALLOW)
    serve.DOCS_DIR, serve.DOC_ALLOW = docs, tuple(allow)
    try:
        with console_server() as base:
            yield base, docs
    finally:
        serve.DOCS_DIR, serve.DOC_ALLOW = saved


def test_a_symlink_that_escapes_docs_is_refused(tmp_path):
    """The allowlist says a name may be requested; it says nothing about what the name resolves to.

    An earlier version checked realpath of the *parent* directory, which is docs/ for a symlink and
    therefore passes. Checking the resolved *file* is what closes it. Isolated tree: this does not
    touch the project's real documents.
    """
    secret = tmp_path / "outside" / "secret.md"
    secret.parent.mkdir()
    secret.write_text("# SECRET\nthis must not be served\n", encoding="utf-8")
    (tmp_path / "docs").mkdir(exist_ok=True)
    (tmp_path / "docs" / "known-issues.md").write_text("# 正常的\n", encoding="utf-8")
    os.symlink(secret, tmp_path / "docs" / "escaped.md")
    os.symlink(secret.parent, tmp_path / "docs" / "linkdir")

    with server_with_docs(str(tmp_path), ["known-issues.md", "escaped.md", "linkdir"]) as (base, _docs):
        status, body = fetch(f"{base}/docs/known-issues.md")
        assert status == 200, "正常文档必须仍然能读"
        assert b"SECRET" not in body

        status, body = fetch(f"{base}/docs/escaped.md")
        assert status == 404, "指向 docs/ 之外的符号链接必须被拒绝"
        assert b"SECRET" not in body, "越界内容泄漏了"

        # A symlinked *directory* plus an allowlisted-looking name must not work either.
        status, body = fetch(f"{base}/docs/linkdir/secret.md")
        assert status == 404
        assert b"SECRET" not in body


def test_a_symlink_inside_docs_is_still_allowed(tmp_path):
    """Refusing every symlink would be the wrong fix: one that stays inside docs/ is fine."""
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "real.md").write_text("# 真实内容\n", encoding="utf-8")
    os.symlink(tmp_path / "docs" / "real.md", tmp_path / "docs" / "alias.md")

    with server_with_docs(str(tmp_path), ["alias.md"]) as (base, _docs):
        status, body = fetch(f"{base}/docs/alias.md")
        assert status == 200
        assert "真实内容" in body.decode("utf-8")


def test_a_dangling_symlink_is_refused_not_treated_as_missing_file(tmp_path):
    (tmp_path / "docs").mkdir()
    os.symlink(tmp_path / "nope.md", tmp_path / "docs" / "gone.md")
    with server_with_docs(str(tmp_path), ["gone.md"]) as (base, _docs):
        status, _body = fetch(f"{base}/docs/gone.md")
        assert status == 404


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
