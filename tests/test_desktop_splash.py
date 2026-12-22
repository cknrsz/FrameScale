from __future__ import annotations

import builtins
import sys
import threading
import types
from pathlib import Path

from PIL import Image

from framescale import config
from framescale import desktop


class _FakeSplashModule:
    def __init__(self) -> None:
        self.updates: list[str] = []
        self.close_calls = 0

    def update_text(self, message: str) -> None:
        self.updates.append(message)

    def close(self) -> None:
        self.close_calls += 1


class _FakeSplashController:
    def __init__(self) -> None:
        self.events: list[str] = []
        self.closed = False

    def update_stage(self, stage: int, message: str) -> bool:
        self.events.append(f"stage:{stage}:{message}")
        return True

    def update_text(self, message: str) -> bool:
        self.events.append(f"text:{message}")
        return True

    def close(self) -> bool:
        if self.closed:
            return False
        self.closed = True
        self.events.append("close")
        return True


class _FakeEvent:
    def __init__(self) -> None:
        self.handlers = []

    def __iadd__(self, handler):
        self.handlers.append(handler)
        return self

    def fire(self, *args) -> None:
        for handler in list(self.handlers):
            handler(*args)


class _FakeWindow:
    def __init__(self, *, event_log: list[str] | None = None) -> None:
        self.native = None
        self.js_calls: list[str] = []
        self.show_calls = 0
        self._event_log = event_log
        self.events = types.SimpleNamespace(
            closing=_FakeEvent(),
            shown=_FakeEvent(),
            loaded=_FakeEvent(),
            maximized=_FakeEvent(),
            restored=_FakeEvent(),
            resized=_FakeEvent(),
            closed=_FakeEvent(),
        )

    def show(self) -> None:
        self.show_calls += 1
        if self._event_log is not None:
            self._event_log.append("window.show")

    def evaluate_js(self, code: str) -> None:
        self.js_calls.append(code)


def test_splash_controller_safely_degrades_without_pyi_splash(monkeypatch):
    monkeypatch.delitem(sys.modules, "pyi_splash", raising=False)
    real_import = builtins.__import__

    def _fake_import(name, *args, **kwargs):
        if name == "pyi_splash":
            raise ModuleNotFoundError("No module named 'pyi_splash'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _fake_import)
    controller = desktop.SplashScreenController()

    assert controller.update_text("正在加载核心模块...") is False
    assert controller.update_stage(1, "正在加载核心模块...") is False
    assert controller.close() is False


def test_splash_controller_updates_monotonic_stages_and_closes_once(monkeypatch):
    fake_module = _FakeSplashModule()
    monkeypatch.setitem(sys.modules, "pyi_splash", fake_module)
    controller = desktop.SplashScreenController()

    assert controller.update_stage(2, "正在启动本地服务...") is True
    assert controller.update_stage(1, "正在加载核心模块...") is False
    assert controller.update_text("正在准备桌面窗口...") is True
    assert fake_module.updates == ["正在启动本地服务...", "正在准备桌面窗口..."]

    assert controller.close() is True
    assert controller.close() is False
    assert controller.update_text("不应再更新") is False
    assert fake_module.close_calls == 1


def test_self_test_closes_splash_before_running_selftest(monkeypatch):
    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)

    def _fake_self_test(report_path=None):
        fake_splash.events.append("self-test")
        return {"ok": True}

    monkeypatch.setattr(desktop, "run_self_test", _fake_self_test)
    assert desktop.main(["--self-test"]) == 0
    assert fake_splash.events[0] == "close"
    assert fake_splash.events[-1] == "self-test"


def test_error_dialog_closes_splash_before_message_box(monkeypatch):
    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)

    class _FakeUser32:
        @staticmethod
        def MessageBoxW(*_args):
            fake_splash.events.append("message-box")
            return 0

    monkeypatch.setattr(desktop, "os", types.SimpleNamespace(name="nt"))
    monkeypatch.setattr(
        desktop,
        "ctypes",
        types.SimpleNamespace(windll=types.SimpleNamespace(user32=_FakeUser32())),
    )

    desktop._show_error_dialog("启动失败", "测试错误")
    assert fake_splash.events == ["close", "message-box"]


def test_startup_exception_path_closes_splash(monkeypatch):
    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)
    monkeypatch.setattr(desktop, "_configure_logging", lambda _cfg: (_ for _ in ()).throw(RuntimeError("boom")))

    assert desktop.main([]) == 1
    assert fake_splash.closed is True


def test_window_ui_ready_shows_window_before_closing_splash(monkeypatch):
    fake_splash = _FakeSplashController()
    window = _FakeWindow(event_log=fake_splash.events)
    bridge = desktop.DesktopBridge(None)
    bridge.attach_window(window)
    trace_stages: list[str] = []
    trace = types.SimpleNamespace(mark=lambda stage, _label: trace_stages.append(stage))
    drop_bindings: list[object] = []
    monkeypatch.setattr(desktop, "_bind_native_drop", lambda win: drop_bindings.append(win))
    ready = threading.Event()

    desktop._bind_main_window_lifecycle(
        window,
        bridge,
        trace,
        splash=fake_splash,
        ready_event=ready,
        ui_ready_fallback_s=10.0,
    )
    window.events.shown.fire()
    assert "window_shown" in trace_stages
    assert fake_splash.closed is False

    window.events.loaded.fire()
    assert "window_loaded" in trace_stages
    assert drop_bindings == [window]
    assert any("__setWindowMaximized" in code for code in window.js_calls)
    # 页面 loaded 后仍保持启动图，直到前端首屏完成渲染并上报 ui_ready。
    assert fake_splash.closed is False
    assert window.show_calls == 0

    assert bridge.notify_ui_ready({"module_start_ms": 12.3, "queue_rendered_ms": 45.6, "first_raf_ms": 60.0}) is True
    assert window.show_calls == 1
    assert fake_splash.closed is True
    assert ready.is_set()
    assert "window_revealed" in trace_stages
    # 先显示已绘制好的主窗口，再关闭置顶启动图，防止空档闪烁。
    assert fake_splash.events.index("window.show") < fake_splash.events.index("close")
    # 重复上报必须幂等。
    assert bridge.notify_ui_ready({"first_raf_ms": 99.0}) is True
    assert window.show_calls == 1
    assert fake_splash.events.count("close") == 1


def test_window_loaded_fallback_reveals_when_ui_ready_missing(monkeypatch):
    fake_splash = _FakeSplashController()
    window = _FakeWindow(event_log=fake_splash.events)
    bridge = desktop.DesktopBridge(None)
    bridge.attach_window(window)
    trace = types.SimpleNamespace(mark=lambda _stage, _label: None)
    monkeypatch.setattr(desktop, "_bind_native_drop", lambda _win: None)
    ready = threading.Event()

    desktop._bind_main_window_lifecycle(
        window,
        bridge,
        trace,
        splash=fake_splash,
        ready_event=ready,
        ui_ready_fallback_s=0.02,
    )
    window.events.loaded.fire()
    assert ready.wait(timeout=1.0)
    assert window.show_calls == 1
    assert fake_splash.closed is True


def test_splash_watchdog_closes_only_when_window_never_becomes_ready():
    timeout_splash = _FakeSplashController()
    timeout_hits: list[str] = []
    timeout_thread = desktop._start_splash_watchdog(
        threading.Event(),
        timeout_s=0.01,
        splash=timeout_splash,
        on_timeout=lambda: (timeout_hits.append("timeout"), timeout_splash.close()),
    )
    timeout_thread.join(timeout=1.0)
    assert timeout_hits == ["timeout"]
    assert timeout_splash.closed is True

    ready_splash = _FakeSplashController()
    ready = threading.Event()
    ready.set()
    ready_thread = desktop._start_splash_watchdog(
        ready,
        timeout_s=0.01,
        splash=ready_splash,
    )
    ready_thread.join(timeout=1.0)
    assert ready_splash.closed is False


def test_desktop_module_does_not_eagerly_import_heavy_backend_modules():
    for name in ("uvicorn", "reuse", "create_app", "FrameScaleService"):
        assert name not in desktop.__dict__


def test_main_starts_service_bootstrap_before_window_and_reveals_on_ui_ready(monkeypatch, tmp_path):
    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)
    monkeypatch.setattr(desktop, "find_free_port", lambda _host: 43210)
    monkeypatch.setattr(desktop, "_configure_logging", lambda _cfg: None)
    monkeypatch.setattr(
        desktop.config,
        "load_app_config",
        lambda _path: config.AppConfig(
            data_dir=str(tmp_path / "data"),
            output_dir=str(tmp_path / "output"),
        ),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(desktop, "_bind_native_drop", lambda _window: None)

    order: list[str] = []
    create_kwargs: dict[str, object] = {}
    start_kwargs: dict[str, object] = {}

    class _FakeRuntime:
        def __init__(self) -> None:
            self.service = types.SimpleNamespace(has_active_tasks=lambda: False)
            self.shutdown_calls = 0

        def request_stop(self) -> None:
            order.append("runtime.request_stop")

        def shutdown(self, *, timeout: float = 6.0) -> None:
            self.shutdown_calls += 1
            order.append("runtime.shutdown")

    runtime = _FakeRuntime()

    class _FakeBootstrap:
        def __init__(self, *, config_path, host, port, trace) -> None:
            self.args = (config_path, host, port, trace)

        def start(self) -> None:
            order.append("bootstrap.start")

        def wait(self, *, timeout: float = 30.0):
            order.append("bootstrap.wait")
            assert "create_window" in order
            return runtime

        def cancel(self) -> None:
            order.append("bootstrap.cancel")

    monkeypatch.setattr(desktop, "_ServiceBootstrap", _FakeBootstrap)
    monkeypatch.setattr(desktop, "_start_splash_watchdog", lambda _ready, **_kw: None)

    fake_webview = types.ModuleType("webview")
    fake_webview.settings = {}
    window = _FakeWindow(event_log=fake_splash.events)

    def _create_window(*_args, **kwargs):
        order.append("create_window")
        create_kwargs.update(kwargs)
        return window

    def _start(**kwargs) -> None:
        order.append("webview.start")
        start_kwargs.update(kwargs)
        window.events.shown.fire()
        window.events.loaded.fire()
        assert fake_splash.closed is False
        bridge = create_kwargs["js_api"]
        assert bridge.notify_ui_ready({"first_raf_ms": 50.0}) is True
        assert window.show_calls == 1
        assert fake_splash.closed is True

    fake_webview.create_window = _create_window
    fake_webview.start = _start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    assert desktop.main([]) == 0
    assert create_kwargs.get("hidden") is True
    assert start_kwargs.get("debug") is False
    assert start_kwargs.get("private_mode") is False
    assert str(start_kwargs.get("storage_path", "")).endswith("webview")
    assert Path(str(start_kwargs["storage_path"])).is_dir()
    assert order.index("bootstrap.start") < order.index("create_window") < order.index("bootstrap.wait")
    assert order.index("bootstrap.wait") < order.index("webview.start")
    assert runtime.shutdown_calls == 1


def test_frontend_startup_lazy_loads_review_and_signals_ui_ready():
    repo_root = Path(__file__).resolve().parent.parent
    app_js = (repo_root / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    api_js = (repo_root / "frontend" / "js" / "api.js").read_text(encoding="utf-8")

    assert 'import { createReviewWorkbench } from "./review.js"' not in app_js
    assert 'import("./review.js")' in app_js
    assert "notifyUiReady" in api_js
    assert "notify_ui_ready" in api_js
    assert "notifyDesktopUiReadyOnce()" in app_js
    assert "initialSseConnectedHandled" in app_js
    assert "Promise.all([refreshAll(), refreshActivityLogs()])" not in app_js


def test_splash_asset_and_pyinstaller_spec_configuration():
    repo_root = Path(__file__).resolve().parent.parent
    image_path = repo_root / "assets" / "splash.png"
    with Image.open(image_path) as image:
        assert image.mode == "RGB"
        assert image.size == (400, 116)
        rgb = image
        # 1px 直角外边框 #223044
        assert rgb.getpixel((0, 0)) == (34, 48, 68)
        assert rgb.getpixel((399, 0)) == (34, 48, 68)
        assert rgb.getpixel((0, 115)) == (34, 48, 68)
        assert rgb.getpixel((399, 115)) == (34, 48, 68)
        assert rgb.getpixel((200, 0)) == (34, 48, 68)
        # 纯色哑光背景 #0d121a（无顶部高光线、无分隔线、无底部状态条底色）
        assert rgb.getpixel((12, 12)) == (13, 18, 26)
        assert rgb.getpixel((200, 1)) == (13, 18, 26)
        assert rgb.getpixel((200, 114)) == (13, 18, 26)

        # 右上角与右下角均应为纯底色（已移除 Desktop 徽标与 pyi_splash 水印）
        for y in range(1, 30):
            for x in range(280, 399):
                assert rgb.getpixel((x, y)) == (13, 18, 26)
        for y in range(86, 115):
            for x in range(1, 399):
                assert rgb.getpixel((x, y)) == (13, 18, 26)

        # 左侧 44×44 图标区域 (x=28..71, y=36..79) 与第一行主标题区域应已绘制内容
        assert any(
            rgb.getpixel((x, y)) != (13, 18, 26)
            for y in range(36, 80)
            for x in range(28, 72)
        )
        assert any(
            rgb.getpixel((x, y)) != (13, 18, 26)
            for y in range(35, 58)
            for x in range(88, 250)
        )

        # 右侧第二行（主标题下方 y=62..84）完全留白，供 pyi_splash 动态绘制状态文案
        for y in range(62, 85):
            for x in range(88, 390):
                assert rgb.getpixel((x, y)) == (13, 18, 26)

    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    for token in (
        "class NaturalLanguageSplash(Splash):",
        "NaturalLanguageSplash(",
        '"assets" / "splash.png"',
        "Microsoft YaHei UI",
        "text_pos=(88, 80)",
        "text_size=-12",
        'text_color="#7d8da3"',
        "SPLASH_UNPACK_TEXT = SPLASH_UNPACK_TEXTS.get(",
        "_build_splash_unpack_i18n_tcl",
        "text_default=SPLASH_UNPACK_TEXT",
        "minify_script=True",
        "splash.binaries",
    ):
        assert token in spec_text, f"missing spec token: {token}"

    build_text = (repo_root / "scripts" / "build_desktop.py").read_text(encoding="utf-8")
    assert "generate_splash.py" in build_text
    assert "_ensure_splash_asset" in build_text
    assert "st_mtime" in build_text


def test_app_icons_are_unified_across_svg_ico_frontend_and_spec():
    repo_root = Path(__file__).resolve().parent.parent
    svg_path = repo_root / "assets" / "icon.svg"
    frontend_svg_path = repo_root / "frontend" / "icon.svg"
    ico_path = repo_root / "assets" / "icon.ico"

    assert svg_path.is_file()
    assert frontend_svg_path.is_file()
    svg_text = svg_path.read_text(encoding="utf-8").strip()
    assert frontend_svg_path.read_text(encoding="utf-8").strip() == svg_text
    for token in (
        'viewBox="0 0 64 64"',
        'M13 35V18C13 15.24 15.24 13 18 13H35',
        'M19 42V24C19 21.24 21.24 19 24 19H42',
        'M36 32H44V40',
        'cx="33" cy="43" r="2.2"',
        "#131b27",
        "#243247",
        "#34d399",
        "#38bdf8",
    ):
        assert token in svg_text, f"missing svg token: {token}"

    assert ico_path.is_file()
    with Image.open(ico_path) as ico:
        sizes = set(ico.info.get("sizes", ()))
        for expected in ((16, 16), (32, 32), (48, 48), (64, 64), (256, 256)):
            assert expected in sizes, f"missing ico size: {expected}"

    index_html = (repo_root / "frontend" / "index.html").read_text(encoding="utf-8")
    assert 'href="/static/icon.svg"' in index_html
    assert "M13 35V18C13 15.24 15.24 13 18 13H35" in index_html
    assert "M36 32H44V40" in index_html

    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    assert 'icon=str(_REPO_ROOT / "assets" / "icon.ico")' in spec_text
    assert '(str(_REPO_ROOT / "assets" / "icon.ico"), "assets")' in spec_text

    assert desktop.resolve_app_icon_path() == ico_path


def test_natural_language_splash_filters_unpack_paths_in_tcl():
    import tempfile
    import tkinter as tk
    from unittest.mock import patch

    from PyInstaller.building.splash import Splash

    repo_root = Path(__file__).resolve().parent.parent
    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(spec_text.split("datas = ", 1)[0], ns)
    splash_cls = ns["NaturalLanguageSplash"]

    sample_script = (
        "proc canvas_text_update {canvas tag _var - -} {\n"
        "upvar $_var var\n"
        "$canvas itemconfigure $tag -text $var\n"
        "}\n"
    )
    with tempfile.TemporaryDirectory() as tmp:
        tmp_tcl = Path(tmp) / "splash_test.tcl"
        dummy = object.__new__(splash_cls)
        dummy.script_name = str(tmp_tcl)
        with patch.object(Splash, "generate_script", return_value=sample_script):
            patched = splash_cls.generate_script(dummy)
        assert tmp_tcl.read_text(encoding="utf-8") == patched

    tcl = tk.Tcl()
    tcl.eval(
        "proc mock_canvas {cmd tag opt {val \"\"}} { global _last_text; "
        'if {$cmd eq "itemcget"} { return $_last_text }; '
        'if {$cmd eq "itemconfigure"} { set _last_text $val } }'
    )
    tcl.eval('set _last_text ""')
    tcl.eval(patched)

    def _run_update(value: str) -> str:
        tcl.setvar("status_text", value)
        tcl.eval("canvas_text_update mock_canvas vartext status_text {} w")
        return str(tcl.getvar("_last_text"))

    expected_zh = desktop.t_desktop("desktop.splash.unpacking", "zh-CN")
    for raw_path in (
        r"numpy\_core\_multiarray_umath.cp312-win_amd64.pyd",
        "frontend/index.html",
        r"av\video\frame.pyd",
        "python312.dll",
        r"中文目录\foo.pyd",
        "libssl-3.dll",
    ):
        assert _run_update(raw_path) == expected_zh, raw_path

    for msg in (
        desktop.SPLASH_STATUS_UNPACKING,
        desktop.SPLASH_STATUS_INITIAL,
        desktop.SPLASH_STATUS_MODULES,
        desktop.SPLASH_STATUS_SERVICE,
        desktop.SPLASH_STATUS_WINDOW,
        desktop.SPLASH_STATUS_OPENING,
    ):
        assert _run_update(msg) == msg


def test_natural_language_splash_injects_soft_shadow_in_full_script():
    import re as _re
    import tempfile
    import tkinter as tk
    from unittest.mock import patch

    from PyInstaller.building import splash_templates
    from PyInstaller.building.splash import Splash

    repo_root = Path(__file__).resolve().parent.parent
    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(spec_text.split("datas = ", 1)[0], ns)
    splash_cls = ns["NaturalLanguageSplash"]

    raw_script = splash_templates.build_script(
        text_options={
            "pad_x": 88,
            "pad_y": 80,
            "color": "#7d8da3",
            "font": "{Microsoft YaHei UI}",
            "font_size": -12,
            "default_text": desktop.SPLASH_STATUS_UNPACKING,
        },
        always_on_top=True,
    )
    # 与 PyInstaller Splash.generate_script(minify_script=True) 行为一致：先去注释与多余空白
    full_script = "\n".join(
        line for line in map(str.strip, raw_script.splitlines())
        if not line.startswith("#") and line
    )
    full_script = _re.sub(" +", " ", full_script)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_tcl = Path(tmp) / "splash_shadow.tcl"
        dummy = object.__new__(splash_cls)
        dummy.script_name = str(tmp_tcl)
        with patch.object(Splash, "generate_script", return_value=full_script):
            patched = splash_cls.generate_script(dummy)
        assert tmp_tcl.read_text(encoding="utf-8") == patched
    assert "set status_text $::_fs_unpack_text" in patched

    # 回归校验：PyInstaller SplashWriter 将 script_len 写为 len(script) 而非 UTF-8 字节数；
    # 若脚本含非 ASCII 字符，引导器会截断尾部阴影与 raise . 语句。
    encoded = patched.encode("utf-8")
    assert patched.isascii()
    assert len(encoded) == len(patched)
    assert encoded[: len(patched)].decode("utf-8") == patched

    for token in (
        "_splash_draw_round_rect",
        "_splash_shadow_layers",
        "_splash_topmost",
        "update idletasks",
        ".splash_shadow_",
        "-topmost $_splash_topmost",
        "-transparentcolor magenta",
        "-alpha $_alpha",
        "-disabled 1",
        "lower $_sw .",
        "bind . <Destroy>",
    ):
        assert token in patched, f"missing shadow token: {token}"
    assert patched.rstrip().endswith("raise .")

    # 校验分层阴影几何与透明度曲线
    match = _re.search(r"set _splash_shadow_layers \{(.*?)\n\}", patched, _re.S)
    assert match is not None
    layer_rows = [
        tuple(float(v) for v in row.split())
        for row in _re.findall(r"\{([0-9. ]+)\}", match.group(1))
    ]
    assert len(layer_rows) >= 12
    # 从外到内：外扩边距严格非增、最内层圆角为 0 以贴合 400×116 直角启动图
    pls = [int(r[0]) for r in layer_rows]
    pts = [int(r[1]) for r in layer_rows]
    prs = [int(r[2]) for r in layer_rows]
    pbs = [int(r[3]) for r in layer_rows]
    rads = [int(r[4]) for r in layer_rows]
    alphas = [r[5] for r in layer_rows]
    assert pls == prs
    assert pls == sorted(pls, reverse=True)
    assert pts == sorted(pts, reverse=True)
    assert pbs == sorted(pbs, reverse=True)
    assert 10 <= pls[0] <= 14
    assert 2 <= (pbs[0] - pts[0]) // 2 <= 4  # 下偏 2~4px
    assert pls[-1] == 1 and pts[-1] == 1 and rads[-1] == 0
    assert rads == sorted(rads, reverse=True)
    assert all(1.0 / 255.0 - 1e-4 <= a <= 0.10 for a in alphas)
    assert alphas == sorted(alphas)
    trans = 1.0
    for a in alphas:
        trans *= 1.0 - a
    cum_opacity = 1.0 - trans
    assert 0.16 <= cum_opacity <= 0.22

    # 用 Tcl 解释器校验阴影脚本片段自身语法有效
    shadow_block = patched.split('if {[string equal [tk windowingsystem] "win32"]}', 1)[1]
    tcl = tk.Tcl()
    assert tcl.eval(f"info complete {{if {{[string equal [tk windowingsystem] \"win32\"]}}{shadow_block}}}") == "1"


def test_splash_shadow_runtime_geometry_zorder_and_destroy_on_win32():
    import re as _re
    import sys
    import tempfile
    import tkinter as tk
    from unittest.mock import patch

    import pytest
    from PyInstaller.building import splash_templates
    from PyInstaller.building.splash import Splash

    if sys.platform != "win32":
        pytest.skip("Win32-only splash shadow runtime check")

    repo_root = Path(__file__).resolve().parent.parent
    splash_png = repo_root / "assets" / "splash.png"
    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(spec_text.split("datas = ", 1)[0], ns)
    splash_cls = ns["NaturalLanguageSplash"]

    raw_script = splash_templates.build_script(
        text_options={
            "pad_x": 88,
            "pad_y": 80,
            "color": "#7d8da3",
            "font": "{Microsoft YaHei UI}",
            "font_size": -12,
            "default_text": desktop.SPLASH_STATUS_UNPACKING,
        },
        always_on_top=True,
    )
    full_script = "\n".join(
        line for line in map(str.strip, raw_script.splitlines())
        if not line.startswith("#") and line
    )
    full_script = _re.sub(" +", " ", full_script)
    with tempfile.TemporaryDirectory() as tmp:
        tmp_tcl = Path(tmp) / "splash_runtime.tcl"
        dummy = object.__new__(splash_cls)
        dummy.script_name = str(tmp_tcl)
        with patch.object(Splash, "generate_script", return_value=full_script):
            patched = splash_cls.generate_script(dummy)

    # 剥离 IPC 与 $_image_data，并将外层 catch 改为显式抛错，确保零静默异常
    body = patched[patched.index("proc canvas_text_update "):]
    body = body.replace("package require Tk\n", "", 1)
    body = body.replace(
        "catch {\nproc _splash_draw_round_rect",
        "if {[catch {\nproc _splash_draw_round_rect",
        1,
    )
    tail = "\n}\n}\nraise ."
    assert body.rstrip().endswith(tail)
    body = body.rstrip()[:-len(tail)] + '\n} _shadow_err]} { error "shadow failed: $_shadow_err" }\n}\nraise .'

    try:
        root = tk.Tk()
    except tk.TclError as exc:
        pytest.skip(f"Tk display unavailable: {exc}")

    try:
        png_path = str(splash_png).replace("\\", "/")
        root.tk.eval(f"image create photo splash_image -file {{{png_path}}}")
        root.tk.eval(body)
        root.update_idletasks()
        root.update()

        assert root.tk.call("set", "status_text") == desktop.SPLASH_STATUS_UNPACKING
        assert root.tk.call(".root.canvas", "itemcget", "vartext", "-text") == desktop.SPLASH_STATUS_UNPACKING

        # update_text 生命周期正常
        root.tk.setvar("status_text", desktop.SPLASH_STATUS_SERVICE)
        assert root.tk.call(".root.canvas", "itemcget", "vartext", "-text") == desktop.SPLASH_STATUS_SERVICE

        shadow_wins = [str(w) for w in root.tk.call("set", "_splash_shadow_windows")]
        layers = root.tk.call("set", "_splash_shadow_layers")
        assert len(shadow_wins) == len(layers) >= 12

        # 先核验 Z 序（Tk 8.6 Win32 下读取 `wm attributes -topmost` 会触发 UpdateWrapper 重排窗口栈）。
        import ctypes

        user32 = ctypes.windll.user32
        enum_proc_type = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

        def _top_hwnd(win_name: str) -> int:
            inner = int(root.tk.call("winfo", "id", win_name), 16)
            return user32.GetParent(inner) or inner

        hwnd_to_name = {_top_hwnd("."): "."}
        for sw in shadow_wins:
            hwnd_to_name[_top_hwnd(sw)] = sw

        win32_front_to_back: list[str] = []

        def _enum_cb(hwnd: int, _lparam: int) -> bool:
            name = hwnd_to_name.get(hwnd)
            if name is not None:
                win32_front_to_back.append(name)
            return True

        user32.EnumWindows(enum_proc_type(_enum_cb), 0)
        stack = [str(w) for w in root.tk.call("wm", "stackorder", ".")]
        assert win32_front_to_back == [".", *reversed(shadow_wins)], (
            f"win32={win32_front_to_back} tk={stack}"
        )
        assert stack[-1] == "." and stack[:-1] == shadow_wins, (
            f"win32={win32_front_to_back} tk={stack}"
        )

        # 再通过 Win32 只读 API 核验 WS_EX_TOPMOST、colorKey、alpha 与几何对齐
        gwl_exstyle = -20
        ws_ex_topmost = 0x00000008
        ws_ex_layered = 0x00080000
        rx, ry = root.winfo_rootx(), root.winfo_rooty()
        rw, rh = root.winfo_width(), root.winfo_height()
        assert (rw, rh) == (400, 116)
        assert bool(user32.GetWindowLongW(_top_hwnd("."), gwl_exstyle) & ws_ex_topmost)

        for sw, spec in zip(shadow_wins, layers):
            pl, pt, pr, pb, _rad, alpha = (float(v) for v in spec)
            hwnd = _top_hwnd(sw)
            exstyle = user32.GetWindowLongW(hwnd, gwl_exstyle)
            assert int(root.tk.call("winfo", "ismapped", sw)) == 1
            assert bool(exstyle & ws_ex_topmost)
            assert bool(exstyle & ws_ex_layered)
            color_key = ctypes.c_uint32(0)
            layer_alpha = ctypes.c_ubyte(0)
            lwa_flags = ctypes.c_uint32(0)
            assert user32.GetLayeredWindowAttributes(
                hwnd,
                ctypes.byref(color_key),
                ctypes.byref(layer_alpha),
                ctypes.byref(lwa_flags),
            ) == 1
            assert color_key.value == 0xFF00FF  # magenta
            assert abs(layer_alpha.value - round(alpha * 255)) <= 1
            assert int(root.tk.call("wm", "attributes", sw, "-disabled")) == 1
            assert int(root.tk.call("winfo", "rootx", sw)) == rx - int(pl)
            assert int(root.tk.call("winfo", "rooty", sw)) == ry - int(pt)
            assert int(root.tk.call("winfo", "width", sw)) == rw + int(pl) + int(pr)
            assert int(root.tk.call("winfo", "height", sw)) == rh + int(pt) + int(pb)

        # 验证销毁主窗口时所有阴影窗口同步销毁
        root.destroy()
        root = None
    finally:
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass


def test_windows_manifest_enables_dpi_aware_and_wired_in_spec():
    import xml.etree.ElementTree as ET

    repo_root = Path(__file__).resolve().parent.parent
    manifest_path = repo_root / "installer" / "framescale.manifest"
    assert manifest_path.is_file()

    tree = ET.parse(manifest_path)
    root = tree.getroot()
    texts_by_local_tag: dict[str, list[str]] = {}
    for elem in root.iter():
        local = elem.tag.rsplit("}", 1)[-1]
        texts_by_local_tag.setdefault(local, []).append((elem.text or "").strip())

    assert "true" in texts_by_local_tag.get("dpiAware", [])
    assert "true" in texts_by_local_tag.get("longPathAware", [])
    raw_xml = manifest_path.read_text(encoding="utf-8")
    assert "Microsoft.Windows.Common-Controls" in raw_xml
    assert 'level="asInvoker"' in raw_xml

    spec_text = (repo_root / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    tail = spec_text.split("datas = ", 1)[1]
    assert 'framescale.manifest' in tail
    assert "manifest=_win_manifest" in tail


def test_detect_windows_webview2_runtime_cases(monkeypatch, tmp_path):
    import sys

    fake_os = types.SimpleNamespace(name="nt", environ={})
    monkeypatch.setattr(desktop, "os", fake_os)

    class _FakeKey:
        def __init__(self, data):
            self._data = data

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    def _make_winreg(entries: dict[tuple[str, str], dict[str, object]]):
        mod = types.ModuleType("winreg")
        mod.HKEY_LOCAL_MACHINE = "HKLM"
        mod.HKEY_CURRENT_USER = "HKCU"

        def _open_key(hive, subkey):
            if (hive, subkey) not in entries:
                raise OSError(2, "not found")
            return _FakeKey(entries[(hive, subkey)])

        def _query_value_ex(key, name):
            if name not in key._data:
                raise OSError(2, "value not found")
            return key._data[name], 1

        mod.OpenKey = _open_key
        mod.QueryValueEx = _query_value_ex
        return mod

    net_subkey = r"SOFTWARE\Microsoft\NET Framework Setup\NDP\v4\Full"
    rt_guid = desktop._WEBVIEW2_CLIENT_GUIDS[0]
    rt_hkcu = rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{rt_guid}"

    # 1. 自定义运行时路径存在
    custom_dir = tmp_path / "wv2"
    custom_dir.mkdir()
    fake_os.environ = {"WEBVIEW2_RUNTIME_PATH": str(custom_dir)}
    res = desktop._detect_windows_webview2_runtime()
    assert res["ok"] is True and res["reason"] == "custom_runtime_path"
    fake_os.environ = {}

    # 2. 缺少 .NET Framework 4.6.2
    monkeypatch.setitem(sys.modules, "winreg", _make_winreg({("HKLM", net_subkey): {"Release": 379893}}))
    res = desktop._detect_windows_webview2_runtime()
    assert res == {"ok": False, "reason": "missing_dotnet", "version": None}

    # 3. 仅有 .NET 但缺少 WebView2
    monkeypatch.setitem(sys.modules, "winreg", _make_winreg({("HKLM", net_subkey): {"Release": 533320}}))
    res = desktop._detect_windows_webview2_runtime()
    assert res == {"ok": False, "reason": "missing_runtime", "version": None}

    # 4. 版本过旧
    monkeypatch.setitem(
        sys.modules,
        "winreg",
        _make_winreg(
            {
                ("HKLM", net_subkey): {"Release": 533320},
                ("HKCU", rt_hkcu): {"pv": "85.0.500.0"},
            }
        ),
    )
    res = desktop._detect_windows_webview2_runtime()
    assert res == {"ok": False, "reason": "missing_runtime", "version": None}

    # 5. 正常安装版本
    monkeypatch.setitem(
        sys.modules,
        "winreg",
        _make_winreg(
            {
                ("HKLM", net_subkey): {"Release": 533320},
                ("HKCU", rt_hkcu): {"pv": "131.0.2903.86"},
            }
        ),
    )
    res = desktop._detect_windows_webview2_runtime()
    assert res == {"ok": True, "reason": "ok", "version": "131.0.2903.86"}


def test_webview2_error_log_watcher_extracts_summary_and_triggers_once():
    import logging

    hits: list[str] = []
    done = threading.Event()

    def _on_fail(detail: str) -> None:
        hits.append(detail)
        done.set()

    watcher = desktop._WebView2ErrorLogWatcher(_on_fail)
    sandbox_msg = (
        "WebView2 initialization failed with exception:\n"
        " Couldn't find a compatible Webview2 Runtime installation to host WebViews. "
        "---> System.IO.FileNotFoundException: 无法解析包依赖项条件。\n"
        "   at Microsoft.Web.WebView2.Core.CoreWebView2Environment.<CreateAsync>d__102.MoveNext()"
    )
    # 无关日志不应触发
    other = logging.LogRecord("pywebview", logging.ERROR, __file__, 1, "unrelated error", (), None)
    watcher.emit(other)
    assert watcher.triggered is False

    rec1 = logging.LogRecord("pywebview", logging.ERROR, __file__, 1, sandbox_msg, (), None)
    rec2 = logging.LogRecord("pywebview", logging.ERROR, __file__, 1, sandbox_msg, (), None)
    watcher.emit(rec1)
    watcher.emit(rec2)
    assert done.wait(timeout=2.0)
    assert len(hits) == 1
    assert hits[0] == "Couldn't find a compatible Webview2 Runtime installation to host WebViews."


def test_show_webview2_missing_dialog_opens_download_url_on_yes(monkeypatch):
    import webbrowser

    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)
    monkeypatch.setattr(desktop, "os", types.SimpleNamespace(name="nt"))
    captured: dict[str, object] = {}

    class _FakeUser32:
        @staticmethod
        def MessageBoxW(_hwnd, message, title, flags):
            captured["title"] = title
            captured["message"] = message
            captured["flags"] = flags
            return desktop._IDYES

    monkeypatch.setattr(
        desktop,
        "ctypes",
        types.SimpleNamespace(windll=types.SimpleNamespace(user32=_FakeUser32())),
    )
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url))

    assert desktop._show_webview2_missing_dialog("zh-CN", reason="missing_runtime") is True
    assert fake_splash.closed is True
    assert captured["flags"] == (desktop._MB_YESNO | desktop._MB_ICONERROR)
    assert desktop.WEBVIEW2_DOWNLOAD_URL in str(captured["message"])
    assert opened == [desktop.WEBVIEW2_DOWNLOAD_URL]


def test_main_exits_early_when_webview2_preflight_fails(monkeypatch, tmp_path):
    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)
    monkeypatch.setattr(desktop, "_configure_logging", lambda _cfg: tmp_path / "app.log")
    monkeypatch.setattr(
        desktop.config,
        "load_app_config",
        lambda _path: config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "output")),
    )
    monkeypatch.setattr(desktop, "os", types.SimpleNamespace(name="nt", environ=dict(desktop.os.environ)))
    monkeypatch.setattr(
        desktop,
        "_detect_windows_webview2_runtime",
        lambda: {"ok": False, "reason": "missing_runtime", "version": None},
    )
    dialogs: list[dict[str, object]] = []
    monkeypatch.setattr(
        desktop,
        "_show_webview2_missing_dialog",
        lambda lang, **kw: (dialogs.append({"lang": lang, **kw}), False)[1],
    )
    bootstrap_started: list[bool] = []
    monkeypatch.setattr(
        desktop,
        "_ServiceBootstrap",
        lambda **_kw: bootstrap_started.append(True),
    )

    assert desktop.main([]) == 1
    assert fake_splash.closed is True
    assert bootstrap_started == []
    assert len(dialogs) == 1
    assert dialogs[0]["reason"] == "missing_runtime"


def test_main_intercepts_webview2_init_failure_without_showing_blank_window(monkeypatch, tmp_path):
    import logging

    fake_splash = _FakeSplashController()
    monkeypatch.setattr(desktop, "_SPLASH", fake_splash)
    monkeypatch.setattr(desktop, "find_free_port", lambda _host: 43211)
    monkeypatch.setattr(desktop, "_configure_logging", lambda _cfg: tmp_path / "app.log")
    monkeypatch.setattr(
        desktop,
        "_detect_windows_webview2_runtime",
        lambda: {"ok": True, "reason": "ok", "version": "131.0.0.0"},
    )
    monkeypatch.setattr(
        desktop.config,
        "load_app_config",
        lambda _path: config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "output")),
    )
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setattr(desktop, "_start_splash_watchdog", lambda _ready, **_kw: None)

    dialogs: list[dict[str, object]] = []
    monkeypatch.setattr(
        desktop,
        "_show_webview2_missing_dialog",
        lambda lang, **kw: (dialogs.append({"lang": lang, **kw}), False)[1],
    )

    class _FakeRuntime:
        def __init__(self) -> None:
            self.service = types.SimpleNamespace(has_active_tasks=lambda: False)
            self.shutdown_calls = 0

        def request_stop(self) -> None:
            pass

        def shutdown(self, *, timeout: float = 6.0) -> None:
            self.shutdown_calls += 1

    runtime = _FakeRuntime()

    class _FakeBootstrap:
        def __init__(self, **_kw) -> None:
            pass

        def start(self) -> None:
            pass

        def wait(self, *, timeout: float = 30.0):
            return runtime

        def cancel(self) -> None:
            pass

    monkeypatch.setattr(desktop, "_ServiceBootstrap", _FakeBootstrap)

    destroyed = threading.Event()

    class _DestroyableFakeWindow(_FakeWindow):
        def destroy(self) -> None:
            destroyed.set()

    window = _DestroyableFakeWindow(event_log=fake_splash.events)
    fake_webview = types.ModuleType("webview")
    fake_webview.settings = {}
    fake_webview.create_window = lambda *_args, **_kwargs: window

    def _start(**_kwargs) -> None:
        logging.getLogger("pywebview").error(
            "WebView2 initialization failed with exception:\n"
            " Couldn't find a compatible Webview2 Runtime installation to host WebViews."
        )
        assert destroyed.wait(timeout=2.0)

    fake_webview.start = _start
    monkeypatch.setitem(sys.modules, "webview", fake_webview)

    pywebview_logger = logging.getLogger("pywebview")
    handlers_before = list(pywebview_logger.handlers)
    assert desktop.main([]) == 1
    assert list(pywebview_logger.handlers) == handlers_before
    assert window.show_calls == 0
    assert fake_splash.closed is True
    assert runtime.shutdown_calls == 1
    assert len(dialogs) == 1
    assert "Couldn't find a compatible Webview2 Runtime" in str(dialogs[0]["error_detail"])


def test_all_locales_contain_webview2_error_keys():
    import json

    repo_root = Path(__file__).resolve().parent.parent
    locales_dir = repo_root / "frontend" / "locales"
    required = (
        "desktop.error.webview2_missing_title",
        "desktop.error.webview2_missing_body",
        "desktop.error.webview2_init_failed_detail",
        "desktop.error.webview2_open_download_prompt",
    )
    locale_files = sorted(locales_dir.glob("*.json"))
    assert len(locale_files) == 9
    for path in locale_files:
        data = json.loads(path.read_text(encoding="utf-8"))
        for key in required:
            assert key in data and isinstance(data[key], str) and data[key].strip(), f"{path.name} missing {key}"
        assert "{url}" in data["desktop.error.webview2_missing_body"], path.name
        assert "{detail}" in data["desktop.error.webview2_init_failed_detail"], path.name
