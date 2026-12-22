"""多语言（i18n）词典完整性、禁词红线、配置持久化与桌面端资源加载测试。"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import tkinter as tk
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from framescale import config
from framescale import desktop
from framescale.api import create_app
from framescale.backend import MockUpscaleBackend
from framescale.service import FrameScaleService

REPO_ROOT = Path(__file__).resolve().parent.parent
LOCALES_DIR = REPO_ROOT / "frontend" / "locales"
EXPECTED_LANGS = ("zh-CN", "zh-TW", "en", "ja", "ko", "ru", "es", "de", "fr")
PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")

# 全局红线：严禁工程腔术语回流到任意语言的用户文案中
BANNED_TERMS_CASE_INSENSITIVE = (
    "atomic publish",
    "frame index",
    "metadata",
    "stream info",
    "override",
    "pre-analysis",
    "frame mapping",
    "inference device",
    "subprocess",
    "flushed to disk",
    "desktop.py",
    "checkpoint",
)
BANNED_TERMS_WORD_BOUNDARY = ("gop", "cfr", "hash")
BANNED_TERMS_CJK = (
    "原子發布",
    "原子发布",
    "中繼資料",
    "元数据",
    "覆寫",
    "預分析",
    "预分析",
    "子行程",
    "子进程",
    "落盤",
    "落盘",
    "检查点",
    "檢查點",
    "推理设备",
    "推理設備",
    "推理",
)


def _load_all_locales() -> dict[str, dict[str, str]]:
    result: dict[str, dict[str, str]] = {}
    for lang in EXPECTED_LANGS:
        path = LOCALES_DIR / f"{lang}.json"
        assert path.is_file(), f"缺少词典文件：{path}"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict) and data, f"词典格式无效：{path}"
        result[lang] = data
    return result


def test_locale_files_key_parity_placeholders_and_non_empty():
    locales = _load_all_locales()
    base = locales["zh-CN"]
    base_keys = set(base.keys())

    for lang, data in locales.items():
        keys = set(data.keys())
        missing = sorted(base_keys - keys)
        extra = sorted(keys - base_keys)
        assert not missing, f"{lang}.json 缺少键：{missing}"
        assert not extra, f"{lang}.json 多出键：{extra}"

        for key, value in data.items():
            assert isinstance(value, str), f"{lang}:{key} 必须为字符串"
            assert value.strip() != "", f"{lang}:{key} 不能为空字符串"
            base_ph = set(PLACEHOLDER_RE.findall(base[key]))
            cur_ph = set(PLACEHOLDER_RE.findall(value))
            assert cur_ph == base_ph, f"{lang}:{key} 占位符不一致：{cur_ph} != {base_ph}"


def test_locale_files_no_banned_engineering_terms():
    locales = _load_all_locales()
    for lang, data in locales.items():
        for key, value in data.items():
            lower = value.lower()
            for term in BANNED_TERMS_CASE_INSENSITIVE:
                assert term not in lower, f"{lang}:{key} 命中禁词 {term!r}：{value!r}"
            for word in BANNED_TERMS_WORD_BOUNDARY:
                assert not re.search(rf"\b{re.escape(word)}\b", lower), (
                    f"{lang}:{key} 命中禁词 {word!r}：{value!r}"
                )
            for term in BANNED_TERMS_CJK:
                assert term not in value, f"{lang}:{key} 命中禁词 {term!r}：{value!r}"


def test_frontend_i18n_keys_exist_and_no_hardcoded_chinese_in_js():
    locales = _load_all_locales()
    base_keys = set(locales["zh-CN"].keys())

    index_html = (REPO_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    html_keys = re.findall(r'data-i18n(?:-[a-z]+)?="([^"]+)"', index_html)
    assert html_keys, "index.html 未找到 data-i18n 绑定"
    for key in html_keys:
        assert key in base_keys, f"index.html 引用了不存在的词典键：{key}"

    t_call_re = re.compile(r'\bt\(\s*"([a-zA-Z0-9_.-]+)"')
    tp_call_re = re.compile(r'\btPlural\(\s*"([a-zA-Z0-9_.-]+)"')
    cjk_re = re.compile(r"[\u4e00-\u9fff]")

    for rel in ("frontend/js/app.js", "frontend/js/review.js", "frontend/js/utils.js"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        for key in t_call_re.findall(src):
            assert key in base_keys, f"{rel} t() 引用了不存在的词典键：{key}"
        for base_key in tp_call_re.findall(src):
            assert f"{base_key}_one" in base_keys and f"{base_key}_other" in base_keys, (
                f"{rel} tPlural() 缺少 _one/_other 词典键：{base_key}"
            )
        # 校验非注释代码行中无硬编码中文 UI 字符串
        for lineno, line in enumerate(src.splitlines(), 1):
            stripped = line.strip()
            if stripped.startswith("//") or stripped.startswith("*") or stripped.startswith("/*"):
                continue
            code_part = stripped.split("//", 1)[0]
            assert not cjk_re.search(code_part), f"{rel}:{lineno} 存在硬编码中文：{code_part}"


def test_language_config_persistence_and_fallback(tmp_path: Path):
    cfg_path = tmp_path / "framescale.config.json"
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"))
    svc = FrameScaleService(cfg=cfg, config_path=cfg_path, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        client = TestClient(create_app(svc))
        for lang in EXPECTED_LANGS:
            res = client.patch("/api/config", json={"language": lang})
            assert res.status_code == 200, (lang, res.text)
            assert res.json()["language"] == lang
            reloaded = config.load_app_config(cfg_path)
            assert reloaded.language == lang

        # 非法语言通过 API 写入仍返回 400
        assert client.patch("/api/config", json={"language": "pt-BR"}).status_code == 400

        # 磁盘配置文件缺失 language 或包含不支持值时，load_app_config 安全回退 zh-CN
        raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        raw["language"] = "it-IT"
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        assert config.load_app_config(cfg_path).language == "zh-CN"

        del raw["language"]
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        assert config.load_app_config(cfg_path).language == "zh-CN"
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_desktop_locale_loading_source_and_frozen_mode(tmp_path: Path, monkeypatch):
    # 1. 源码态加载所有 9 种语言
    for lang in EXPECTED_LANGS:
        ft = desktop.build_video_file_types(lang)
        assert len(ft) == 4
        assert "*.mp4" in ft[0]

    assert desktop.build_video_file_types("en")[0].startswith("Videos & Images")
    assert desktop.build_video_file_types("ja")[0].startswith("動画・画像")
    assert desktop.build_video_file_types("zh-TW")[0].startswith("影片與圖片")
    assert desktop.build_video_file_types("ko")[0].startswith("동영상 및 이미지")
    assert desktop.build_video_file_types("ru")[0].startswith("Видео и изображения")
    assert desktop.build_video_file_types("es")[0].startswith("Vídeos e imágenes")
    assert desktop.build_video_file_types("de")[0].startswith("Videos & Bilder")
    assert desktop.build_video_file_types("fr")[0].startswith("Vidéos et images")
    # 不支持语言自动回退 zh-CN
    assert desktop.build_video_file_types("xx-YY")[0].startswith("视频与图片")

    # 2. 拖放预校验按语言返回错误原因
    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("hi", encoding="utf-8")
    res_en = desktop.filter_dropped_paths([str(bad_file)], lang="en")
    assert "Unsupported .txt format" in res_en["ignored"][0]["reason"]
    res_ja = desktop.filter_dropped_paths([str(bad_file)], lang="ja")
    assert ".txt" in res_ja["ignored"][0]["reason"] and "未対応" in res_ja["ignored"][0]["reason"]
    for lang, expected_substr in (
        ("ko", ".txt"),
        ("ru", ".txt"),
        ("es", ".txt"),
        ("de", ".txt"),
        ("fr", ".txt"),
    ):
        res = desktop.filter_dropped_paths([str(bad_file)], lang=lang)
        reason = res["ignored"][0]["reason"]
        assert expected_substr in reason
        assert reason != desktop.t_desktop("desktop.drop.unsupported_ext", "zh-CN", ext=".txt")

    # 3. 模拟 PyInstaller 冻结态（_MEIPASS）加载词典
    fake_meipass = tmp_path / "_meipass"
    fake_locales = fake_meipass / "frontend" / "locales"
    fake_locales.mkdir(parents=True)
    for lang in EXPECTED_LANGS:
        (fake_locales / f"{lang}.json").write_text(
            (LOCALES_DIR / f"{lang}.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(fake_meipass), raising=False)
    desktop._LOCALE_CACHE.clear()
    assert desktop.resolve_locales_dir() == fake_locales.resolve()
    assert desktop.t_desktop("desktop.splash.initial", "en") == "Initializing environment…"
    assert desktop.t_desktop("desktop.splash.initial", "ja") == "実行環境を初期化中…"
    for lang in ("ko", "ru", "es", "de", "fr"):
        splash_text = desktop.t_desktop("desktop.splash.initial", lang)
        assert splash_text and splash_text != desktop.SPLASH_STATUS_INITIAL
        ft_frozen = desktop.build_video_file_types(lang)
        assert len(ft_frozen) == 4 and "*.mp4" in ft_frozen[0]
        assert not ft_frozen[0].startswith("视频与图片")


def test_desktop_bridge_set_window_language_updates_review_windows(tmp_path: Path):
    cfg = config.AppConfig(data_dir=str(tmp_path / "data"), output_dir=str(tmp_path / "out"), language="zh-CN")
    svc = FrameScaleService(cfg=cfg, backend_factory=lambda c: MockUpscaleBackend(c))
    try:
        bridge = desktop.DesktopBridge(svc, base_url="http://127.0.0.1:9999")

        class _FakeReviewWin:
            def __init__(self, title: str):
                self.title = title
                self.titles: list[str] = [title]
                self.js_calls: list[str] = []

            def set_title(self, new_title: str):
                self.title = new_title
                self.titles.append(new_title)

            def evaluate_js(self, code: str):
                self.js_calls.append(code)

        fake_win = _FakeReviewWin("帧复查 - clip.mp4 | FrameScale")
        fake_rbridge = desktop.ReviewWindowBridge("v1")
        bridge._review_windows["v1"] = (fake_win, fake_rbridge)
        bridge._review_titles["v1"] = "clip.mp4"

        assert bridge.set_window_language("en") is True
        assert fake_win.title == "Frame Review - clip.mp4 | FrameScale"
        assert any('__setAppLanguage("en")' in c for c in fake_win.js_calls)

        assert bridge.set_window_language("ja") is True
        assert fake_win.title == "フレーム確認 - clip.mp4 | FrameScale"
        assert any('__setAppLanguage("ja")' in c for c in fake_win.js_calls)

        for lang in ("ko", "ru", "es", "de", "fr"):
            assert bridge.set_window_language(lang) is True
            assert "clip.mp4" in fake_win.title and "FrameScale" in fake_win.title
            assert any(f'__setAppLanguage("{lang}")' in c for c in fake_win.js_calls)
    finally:
        svc.shutdown(mode="pause", timeout=2.0)


def test_natural_language_splash_allows_all_languages():
    from PyInstaller.building.splash import Splash

    spec_text = (REPO_ROOT / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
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
        tmp_tcl = Path(tmp) / "splash_i18n.tcl"
        dummy = object.__new__(splash_cls)
        dummy.script_name = str(tmp_tcl)
        with patch.object(Splash, "generate_script", return_value=sample_script):
            patched = splash_cls.generate_script(dummy)

    tcl = tk.Tcl()
    tcl.eval(
        "proc mock_canvas {cmd tag opt {val \"\"}} { global _last_text; "
        'if {$cmd eq "itemcget"} { return $_last_text }; '
        'if {$cmd eq "itemconfigure" && $opt eq "-text"} { set _last_text $val } }'
    )
    tcl.eval('set _last_text ""')
    tcl.eval(patched)

    def _run_update(value: str) -> str:
        tcl.setvar("status_text", value)
        tcl.eval("canvas_text_update mock_canvas vartext status_text {} w")
        return str(tcl.getvar("_last_text"))

    for lang in EXPECTED_LANGS:
        for key in (
            "desktop.splash.initial",
            "desktop.splash.modules",
            "desktop.splash.service",
            "desktop.splash.window",
            "desktop.splash.opening",
        ):
            msg = desktop.t_desktop(key, lang)
            assert _run_update(msg) == msg, (lang, key, msg)

    # 原始解压路径依然被拦截，并按当前配置语言回退
    expected_zh = desktop.t_desktop("desktop.splash.unpacking", "zh-CN")
    assert _run_update(r"frontend\locales\en.json") == expected_zh
    assert _run_update("python312.dll") == expected_zh


def test_natural_language_splash_unpack_text_follows_config_language(tmp_path: Path, monkeypatch):
    from PyInstaller.building.splash import Splash

    monkeypatch.delenv("FRAMESCALE_APP_ROOT", raising=False)
    monkeypatch.delenv("_PYI_ARCHIVE_FILE", raising=False)
    spec_text = (REPO_ROOT / "installer" / "framescale_desktop.spec").read_text(encoding="utf-8")
    ns: dict[str, object] = {}
    exec(spec_text.split("datas = ", 1)[0], ns)
    splash_cls = ns["NaturalLanguageSplash"]

    sample_script = (
        "proc canvas_text_update {canvas tag _var - -} {\n"
        "upvar $_var var\n"
        "$canvas itemconfigure $tag -text $var\n"
        "}\n"
        'set status_text "正在解压运行环境…"\n'
    )
    tmp_tcl = tmp_path / "splash_unpack_i18n.tcl"
    dummy = object.__new__(splash_cls)
    dummy.script_name = str(tmp_tcl)
    with patch.object(Splash, "generate_script", return_value=sample_script):
        patched = splash_cls.generate_script(dummy)

    assert patched.isascii()
    assert len(patched) == len(patched.encode("utf-8"))
    assert "set status_text $::_fs_unpack_text" in patched

    def _eval_with_app_root(app_root: Path) -> tuple[str, str, str, str]:
        monkeypatch.setenv("FRAMESCALE_APP_ROOT", str(app_root))
        tcl = tk.Tcl()
        tcl.eval(
            "proc mock_canvas {cmd tag opt {val \"\"}} { global _last_text; "
            'if {$cmd eq "itemcget"} { return $_last_text }; '
            'if {$cmd eq "itemconfigure" && $opt eq "-text"} { set _last_text $val } }'
        )
        tcl.eval('set _last_text ""')
        tcl.eval(patched)
        initial_var = str(tcl.getvar("status_text"))
        tcl.setvar("status_text", "python312.dll")
        tcl.eval("canvas_text_update mock_canvas vartext status_text {} w")
        after_dll = str(tcl.getvar("_last_text"))
        tcl.setvar("status_text", desktop.t_desktop("desktop.splash.unpacking", "zh-CN"))
        tcl.eval("canvas_text_update mock_canvas vartext status_text {} w")
        after_default = str(tcl.getvar("_last_text"))
        tcl.setvar("status_text", desktop.t_desktop("desktop.splash.initial", "en"))
        tcl.eval("canvas_text_update mock_canvas vartext status_text {} w")
        after_en_init = str(tcl.getvar("_last_text"))
        return initial_var, after_dll, after_default, after_en_init

    # 覆盖全部 9 种受支持语言，且包含中文路径目录
    unicode_root = tmp_path / "中文目录"
    unicode_root.mkdir()
    for lang in EXPECTED_LANGS:
        (unicode_root / "framescale.config.json").write_text(
            json.dumps({"language": lang}, ensure_ascii=False),
            encoding="utf-8",
        )
        expected = desktop.t_desktop("desktop.splash.unpacking", lang)
        initial_var, after_dll, after_default, after_en_init = _eval_with_app_root(unicode_root)
        assert initial_var == expected, (lang, initial_var, expected)
        assert after_dll == expected, (lang, after_dll, expected)
        assert after_default == expected, (lang, after_default, expected)
        assert after_en_init == desktop.t_desktop("desktop.splash.initial", "en")

    # 未知语言、损坏 JSON、缺失配置文件均安全回退至 zh-CN
    expected_zh = desktop.t_desktop("desktop.splash.unpacking", "zh-CN")
    (unicode_root / "framescale.config.json").write_text('{"language": "it-IT"}', encoding="utf-8")
    assert _eval_with_app_root(unicode_root)[0] == expected_zh

    (unicode_root / "framescale.config.json").write_text('{"language": "en"', encoding="utf-8")
    assert _eval_with_app_root(unicode_root)[0] == expected_zh

    missing_root = tmp_path / "不存在的配置目录"
    missing_root.mkdir()
    assert _eval_with_app_root(missing_root)[0] == expected_zh

    # 带 UTF-8 BOM 的配置文件（例如记事本/PowerShell 写入）也能正常识别
    (unicode_root / "framescale.config.json").write_bytes(
        '\ufeff{\r\n  "language": "en"\r\n}\r\n'.encode("utf-8")
    )
    assert _eval_with_app_root(unicode_root)[0] == desktop.t_desktop("desktop.splash.unpacking", "en")

    # 通过 _PYI_ARCHIVE_FILE（PyInstaller 启动器默认环境变量）定位同目录配置
    monkeypatch.delenv("FRAMESCALE_APP_ROOT", raising=False)
    monkeypatch.setenv("_PYI_ARCHIVE_FILE", str(unicode_root / "FrameScale.exe"))
    archive_tcl = tk.Tcl()
    archive_tcl.eval(
        "proc mock_canvas {cmd tag opt {val \"\"}} { global _last_text; "
        'if {$cmd eq "itemcget"} { return $_last_text }; '
        'if {$cmd eq "itemconfigure" && $opt eq "-text"} { set _last_text $val } }'
    )
    archive_tcl.eval('set _last_text ""')
    archive_tcl.eval(patched)
    assert str(archive_tcl.getvar("status_text")) == desktop.t_desktop("desktop.splash.unpacking", "en")


def test_backend_activity_log_i18n_keys_exist_in_all_locales():
    locales = _load_all_locales()
    key_re = re.compile(r'"(logs\.(?:stage|msg|reason|error)\.[a-zA-Z0-9_]+)"')
    referenced: set[str] = set()
    for rel in ("src/framescale/service.py", "src/framescale/common.py"):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        referenced.update(key_re.findall(src))
    assert referenced, "未在后端代码中找到任何活动日志 i18n 键"
    for lang, data in locales.items():
        missing = sorted(referenced - set(data.keys()))
        assert not missing, f"{lang}.json 缺少后端日志键：{missing}"
