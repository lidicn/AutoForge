"""AF-860（2026-12-17）出站 HTTP UA 默认值 ＋ paul.ren 白名单缺省——谚语腿两前置的能力面判据。

三面同判：
1. UA：`HTTPAdapter.call` 默认带 `DEFAULT_USER_AGENT`（浏览器形态）真上请求头；
   `params.ua` 显式覆盖生效。形状镜像 paul.ren 实测（UA 非浏览器 ⇒ 403）。
2. 白名单：`build_runtime` 缺省（`http_allowed_hosts=None`）⇒ `DEFAULT_HTTP_ALLOWED_HOSTS`
   （现含 paul.ren）；显式 `()` 仍一律拒（fail-closed 不松动）；显式 tuple 原样生效。
   watch 装配腿（`af_cli._make_runtime`）显式传缺省词表（W45 实证过它根本没传）。
3. 编译期：`svc.build` 对 paul.ren 的 http do 放行；其它未列域名仍 `HTTP_NOT_WHITELISTED`
   （caiyunapp 等另批，闸不松动）。

变异亲打（见文末 _MUTATIONS 注释＋本文件头部对照）：
- M1 摘 UA 注入 ⇒ E1/E2 红（UA 形状判据打在注入点）；
- M2 白名单缺省词表摘 paul.ren（置 ()）⇒ E3/E4/E6 红。
"""

import http.server
import json
import threading

import pytest

from autoforge.af_adapters import DEFAULT_HTTP_ALLOWED_HOSTS, DEFAULT_USER_AGENT, HTTPAdapter
from autoforge.af_ir import load_graph
from autoforge.af_service import build as svc_build
from autoforge.af_scanner import StaticScanner


# ---------- 本地回显/镜像服务器（不用外网，形状镜像 paul.ren 的 403/200 实测） ----------

class _PaulRenMirror(http.server.BaseHTTPRequestHandler):
    """UA 非浏览器形态 ⇒ 403（paul.ren 实测形状）；浏览器 UA ⇒ 200 + 回显 UA。"""

    def do_GET(self):  # noqa: N802
        ua = self.headers.get("User-Agent", "")
        if ua.startswith("Mozilla"):
            body = json.dumps({"data": {"id": 185, "content": "测试一言", "author": "测试作者"}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(403)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args):  # 静音
        pass


@pytest.fixture()
def mirror():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _PaulRenMirror)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_port}/api/say"
    srv.shutdown()


def _http_ir(url: str, ua: str | None = None) -> dict:
    params = {"url": url}
    if ua is not None:
        params["ua"] = ua
    return {
        "id": "af860_probe", "name": "af860 探针", "ir_version": "0.2.1", "version": 1,
        "mode": "single",
        "nodes": [
            {"id": "d1", "kind": "do", "adapter": "http", "action": "http_get", "params": params},
            {"id": "p1", "kind": "pass", "name": "x"},
        ],
        "edges": [{"from": "d1", "to": "p1", "kind": "then"}],
    }


# ---------- E1/E2：UA 默认值真上请求头；params.ua 每请求覆盖；paul.ren 403 形状 ----------

def test_e1_default_ua_really_on_the_wire(mirror):
    adapter = HTTPAdapter(allowed_hosts=("127.0.0.1",), dry_run=False)
    out = adapter.call("http_get", {"url": mirror})
    assert out.success, out.error
    # 200 只在 UA 是浏览器形态时发生——UA 没上头，这里就是 403/!ok
    assert out.data["status"] == 200


def test_e2_per_request_ua_override_hits_paul_ren_shape(mirror):
    adapter = HTTPAdapter(allowed_hosts=("127.0.0.1",), dry_run=False)
    # 覆盖成脚本形态 UA ⇒ 镜像 403（等价于容器内默认 UA 拉 paul.ren 的实测结果）
    out = adapter.call("http_get", {"url": mirror, "ua": "Python-urllib/3.14"})
    assert not out.success
    assert "403" in (out.error or "")
    # 覆盖成另一浏览器 UA ⇒ 200（覆盖值本身生效，不是恰好默认）
    out2 = adapter.call("http_get", {"url": mirror, "ua": "Mozilla/5.0 (Windows NT 10.0) Test"})
    assert out2.success and out2.data["status"] == 200


def test_e3_default_ua_constant_shape():
    # 形状钉：默认 UA 必须是浏览器形态，绝不能回退成 Python-urllib（那等于没修）
    assert DEFAULT_USER_AGENT.startswith("Mozilla/5.0")
    assert "Python-urllib" not in DEFAULT_USER_AGENT


# ---------- E3：白名单命中 / 未列域名拒绝（fail-closed 不松动） ----------

def test_e4_default_whitelist_hits_paul_ren_deny_others():
    adapter = HTTPAdapter(dry_run=True)  # 缺省 allowed_hosts=() 但走 build_runtime 的才带缺省——直接 new 保持显式口径
    hit = HTTPAdapter(allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS, dry_run=True)
    r = hit.call("http_get", {"url": "https://paul.ren/api/say"})
    assert r.success, r.error
    deny = hit.call("http_get", {"url": "https://evil.example.com/exfil"})
    assert not deny.success
    assert "白名单" in (deny.error or "")
    # caiyunapp 等未批域名同样拒（另批前闸不松动）
    deny2 = hit.call("http_get", {"url": "https://api.caiyunapp.com/v2.7/x"})
    assert not deny2.success


def test_e5_explicit_empty_whitelist_stays_fail_closed():
    # 显式 () ＝ 一律拒绝（既有语义不变——缺省词表不能被"顺手清空"绕开）
    adapter = HTTPAdapter(allowed_hosts=(), dry_run=True)
    r = adapter.call("http_get", {"url": "https://paul.ren/api/say"})
    assert not r.success
    assert not adapter.is_allowed("https://paul.ren/api/say")


# ---------- E6：build_runtime 缺省 ⇒ 缺省词表；显式 tuple 原样生效 ----------

def _minimal_graph() -> object:
    return load_graph({"automations": [_http_ir("https://paul.ren/api/say")]})


def test_e6_build_runtime_default_gets_default_whitelist():
    from autoforge.af_runtime import build_runtime

    runtime = build_runtime(_minimal_graph())  # 不传 http_allowed_hosts
    adapter = runtime.adapters.get("http")
    assert adapter.allowed_hosts == DEFAULT_HTTP_ALLOWED_HOSTS
    assert "paul.ren" in adapter.allowed_hosts


def test_e7_build_runtime_explicit_tuple_overrides():
    from autoforge.af_runtime import build_runtime

    runtime = build_runtime(_minimal_graph(), http_allowed_hosts=("example.com",))
    adapter = runtime.adapters.get("http")
    assert adapter.allowed_hosts == ("example.com",)
    assert not adapter.is_allowed("https://paul.ren/api/say")


def test_e8_build_runtime_explicit_empty_stays_empty():
    from autoforge.af_runtime import build_runtime

    runtime = build_runtime(_minimal_graph(), http_allowed_hosts=())
    adapter = runtime.adapters.get("http")
    assert adapter.allowed_hosts == ()
    assert not adapter.is_allowed("https://paul.ren/api/say")


# ---------- E9：watch 装配腿显式传缺省词表（W45 实证它原来根本没传） ----------

def test_e9_watch_assembly_passes_default_whitelist(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOFORGE_MQTT", raising=False)  # 桥环境门控：不设即 no-op
    from autoforge.af_cli import _make_runtime

    graph = _minimal_graph()
    runtime, _undo = _make_runtime(
        graph, None, "fake", dry_live=True,
        ha_url="http://127.0.0.1:9", ha_token="",
        store_root=str(tmp_path),
    )
    adapter = runtime.adapters.get("http")
    assert adapter.allowed_hosts == DEFAULT_HTTP_ALLOWED_HOSTS
    assert adapter.is_allowed("https://paul.ren/api/say")


# ---------- E10：编译期闸——paul.ren 放行、其它未列域名仍拒 ----------

def test_e10_build_face_whitelist_boundary_by_diagnostic_code():
    # 形状说明：`adapter == "http"` 恒判 L3（classify_action），L3_ACTION 在一切分支独立
    # 生效（DCD 裁定 2026-11-01，本卡不动）⇒ 编译面「ok 与否」不随白名单变化。白名单
    # 边界的可观测形状是 **HTTP_NOT_WHITELISTED 有无**：paul.ren（缺省词表）不该有，
    # 未列域名（caiyunapp 另批 / 纯粹域外）必须有。
    ok = svc_build(_http_ir("https://paul.ren/api/say"), use_catalog=False)
    assert not any(d["code"] == "HTTP_NOT_WHITELISTED" for d in ok["diagnostics"])
    assert any(d["code"] == "L3_ACTION" for d in ok["diagnostics"])  # L3 闸照常独立生效

    bad = svc_build(_http_ir("https://api.caiyunapp.com/v2.7/x"), use_catalog=False)
    assert any(d["code"] == "HTTP_NOT_WHITELISTED" for d in bad["diagnostics"])

    # 未列域名拒绝发生在编译期 StaticScanner（同源缺省词表，扫描器/运行期口径一致）
    scan = StaticScanner(load_graph({"automations": [_http_ir("https://evil.example.com/x")]}),
                         http_allowed_hosts=DEFAULT_HTTP_ALLOWED_HOSTS).scan()
    assert any(d.code == "HTTP_NOT_WHITELISTED" for d in scan.errors)


# ---------- 变异亲打：判定在注入点，不是等价形状 ----------
# M1 摘 UA 注入（HTTPAdapter.call 删 `req.add_header("User-Agent", ua)` 两行）⇒
#   E1/E2 红：默认 UA 缺席，镜像按非浏览器形态回 403。
# M2 缺省词表摘 paul.ren（DEFAULT_HTTP_ALLOWED_HOSTS = ()）⇒
#   E4（命中腿）/E6/E9/E10（paul.ren 绿腿）红；E5/E7/E8 的"显式口径"腿保持绿（判据锚没挪）。
# ⛔ 不用等价变异（如只改常量值）——必须打在注入点/装配点本身。
