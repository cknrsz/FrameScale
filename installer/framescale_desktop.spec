# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for FrameScale desktop frontend (--onedir, console=False)."""
from __future__ import annotations

import json
from pathlib import Path
import re

from PyInstaller.building.splash import Splash
from PyInstaller.utils.hooks import collect_all, collect_submodules

block_cipher = None

# PyInstaller 的 Tcl 模板直接拼入 -family 参数；带空格的字体族需用 Tcl 大括号包住。
SPLASH_FONT_FAMILY = "Microsoft YaHei UI"
SPLASH_FONT = "{" + SPLASH_FONT_FAMILY + "}"
_DEFAULT_SPLASH_UNPACK_TEXT = "正在解压运行环境…"


def _load_splash_unpack_texts() -> dict[str, str]:
    """从 frontend/locales/*.json 加载启动图解压阶段文案（单一事实来源）。"""
    base_candidates: list[Path] = []
    spec_path = globals().get("SPECPATH")
    if spec_path:
        spec_dir = Path(str(spec_path))
        base_candidates.append(spec_dir.parent)
        base_candidates.append(spec_dir)
    base_candidates.append(Path.cwd())
    for base in base_candidates:
        locales_dir = base / "frontend" / "locales"
        if not locales_dir.is_dir():
            continue
        texts: dict[str, str] = {}
        for path in sorted(locales_dir.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            val = data.get("desktop.splash.unpacking") if isinstance(data, dict) else None
            if isinstance(val, str) and val.strip():
                texts[path.stem] = val.strip()
        if texts:
            texts.setdefault("zh-CN", _DEFAULT_SPLASH_UNPACK_TEXT)
            return texts
    return {"zh-CN": _DEFAULT_SPLASH_UNPACK_TEXT}


def _tcl_quote(text: str) -> str:
    escaped = (
        text.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("$", "\\$")
        .replace("[", "\\[")
        .replace("]", "\\]")
    )
    return f'"{escaped}"'


SPLASH_UNPACK_TEXTS = _load_splash_unpack_texts()
SPLASH_UNPACK_TEXT = SPLASH_UNPACK_TEXTS.get("zh-CN", _DEFAULT_SPLASH_UNPACK_TEXT)
_CANVAS_TEXT_UPDATE_RE = re.compile(
    r"proc canvas_text_update \{canvas tag _var - -\} \{\s*"
    r"upvar \$_var var\s*"
    r"\$canvas itemconfigure \$tag -text \$var\s*"
    r"\}"
)
_SET_STATUS_TEXT_RE = re.compile(r'(?m)^set status_text ".*"\s*$')
_RAISE_ROOT_RE = re.compile(r"(?m)^raise \.\s*$")


def _build_splash_unpack_i18n_tcl() -> str:
    """生成纯 Tcl 语言探测与解压文案解析逻辑，在 Python 启动前即读取 framescale.config.json。"""
    switch_lines = [
        f"{_tcl_quote(lang)} {{ return {_tcl_quote(text)} }}"
        for lang, text in sorted(SPLASH_UNPACK_TEXTS.items())
    ]
    default_expr = _tcl_quote(SPLASH_UNPACK_TEXT)
    switch_lines.append(f"default {{ return {default_expr} }}")
    switch_body = "\n".join(switch_lines)
    return (
        "proc _fs_append_config_candidates {var_name raw_path} {\n"
        "upvar 1 $var_name _cands\n"
        'if {[string trim $raw_path] eq ""} { return }\n'
        "catch {\n"
        "set _dir [file dirname [file normalize $raw_path]]\n"
        'lappend _cands [file join $_dir "framescale.config.json"]\n'
        "set _parent [file dirname $_dir]\n"
        'if {[string tolower [file tail $_dir]] eq "dist" && [file isfile [file join $_parent "src" "framescale" "desktop.py"]] && [file isfile [file join $_parent "src" "framescale" "config.py"]]} {\n'
        'lappend _cands [file join $_parent "framescale.config.json"]\n'
        '} elseif {[string tolower [file tail $_parent]] eq "dist"} {\n'
        "set _grand [file dirname $_parent]\n"
        'if {[file isfile [file join $_grand "src" "framescale" "desktop.py"]] && [file isfile [file join $_grand "src" "framescale" "config.py"]]} {\n'
        'lappend _cands [file join $_grand "framescale.config.json"]\n'
        "}\n"
        "}\n"
        "}\n"
        "}\n"
        "proc _fs_detect_splash_lang {} {\n"
        "set _cands {}\n"
        'if {[info exists ::env(FRAMESCALE_APP_ROOT)] && [string trim $::env(FRAMESCALE_APP_ROOT)] ne ""} {\n'
        'lappend _cands [file join [string trim $::env(FRAMESCALE_APP_ROOT)] "framescale.config.json"]\n'
        "}\n"
        "catch { _fs_append_config_candidates _cands [info nameofexecutable] }\n"
        'if {[info exists ::env(_PYI_ARCHIVE_FILE)] && [string trim $::env(_PYI_ARCHIVE_FILE)] ne ""} {\n'
        "catch { _fs_append_config_candidates _cands $::env(_PYI_ARCHIVE_FILE) }\n"
        "}\n"
        "foreach _cfg $_cands {\n"
        "if {[file isfile $_cfg]} {\n"
        'set _raw ""\n'
        "if {![catch {set _fh [open $_cfg r]}]} {\n"
        "catch {\n"
        "fconfigure $_fh -encoding utf-8\n"
        "set _raw [read $_fh]\n"
        "}\n"
        "catch {close $_fh}\n"
        'set _lbrace [string first "\\x7b" $_raw]\n'
        'set _rbrace [string last "\\x7d" $_raw]\n'
        'if {$_lbrace >= 0 && $_rbrace > $_lbrace && [regexp {(?:^|[\\x7b,\\s])"language"\\s*:\\s*"([A-Za-z-]+)"} $_raw _match _lang]} {\n'
        "return [string trim $_lang]\n"
        "}\n"
        "}\n"
        "}\n"
        "}\n"
        'return "zh-CN"\n'
        "}\n"
        "proc _fs_resolve_unpack_text {lang} {\n"
        "switch -exact -- $lang {\n"
        f"{switch_body}\n"
        "}\n"
        "}\n"
        f"set ::_fs_default_unpack_text {default_expr}\n"
        "set ::_fs_unpack_text [_fs_resolve_unpack_text [_fs_detect_splash_lang]]"
    )

def _escape_tcl_non_ascii(text: str) -> str:
    """将非 ASCII 字符转为 Tcl \\uXXXX 转义，规避 PyInstaller SplashWriter 按字符数记录 script_len 导致 UTF-8 截断的缺陷。"""
    return "".join(ch if ord(ch) < 128 else f"\\u{ord(ch):04x}" for ch in text)


_SPLASH_NO_SPLASH_PREFIX_TCL = (
    'if {[info exists ::env(FRAMESCALE_NO_SPLASH)] && $::env(FRAMESCALE_NO_SPLASH) eq "1"} {\n'
    "catch { wm withdraw . }\n"
    "}\n"
)

_SPLASH_SHADOW_TCL = """
if {[string equal [tk windowingsystem] "win32"]} {
catch {
proc _splash_draw_round_rect {canvas x1 y1 x2 y2 r color} {
if {$r <= 0} {
$canvas create rectangle $x1 $y1 $x2 $y2 -fill $color -outline ""
return
}
set d [expr {$r * 2.0}]
if {$d > ($x2 - $x1)} { set r [expr {($x2 - $x1) / 2.0}] }
if {$d > ($y2 - $y1)} { set r [expr {($y2 - $y1) / 2.0}] }
set d [expr {$r * 2.0}]
$canvas create rectangle [expr {$x1 + $r}] $y1 [expr {$x2 - $r}] $y2 -fill $color -outline ""
$canvas create rectangle $x1 [expr {$y1 + $r}] $x2 [expr {$y2 - $r}] -fill $color -outline ""
$canvas create oval $x1 $y1 [expr {$x1 + $d}] [expr {$y1 + $d}] -fill $color -outline ""
$canvas create oval [expr {$x2 - $d}] $y1 $x2 [expr {$y1 + $d}] -fill $color -outline ""
$canvas create oval $x1 [expr {$y2 - $d}] [expr {$x1 + $d}] $y2 -fill $color -outline ""
$canvas create oval [expr {$x2 - $d}] [expr {$y2 - $d}] $x2 $y2 -fill $color -outline ""
}
update idletasks
set _sx_base $x_position
set _sy_base $y_position
set _sw_base $image_width
set _sh_base $image_height
if {[winfo width .] > 1} { set _sw_base [winfo width .] }
if {[winfo height .] > 1} { set _sh_base [winfo height .] }
if {[winfo ismapped .]} {
set _sx_base [winfo rootx .]
set _sy_base [winfo rooty .]
}
set _splash_topmost [wm attributes . -topmost]
set _splash_shadow_windows {}
# 12-layer light drop shadow (ASCII-only comment to keep UTF-8 byte length == char length):
# {pad_left pad_top pad_right pad_bottom corner_radius layer_alpha}, outer to inner.
# Total spread: 12px X, 9px top, 15px bottom (3px downward offset), ~18.6% peak opacity.
set _splash_shadow_layers {
{12 9 12 15 10 0.0039}
{11 8 11 14 9 0.0039}
{10 8 10 12 8 0.0039}
{9 7 9 11 7 0.0078}
{8 6 8 10 6 0.0118}
{7 5 7 9 6 0.0157}
{6 4 6 8 5 0.0196}
{5 4 5 6 4 0.0196}
{4 3 4 5 3 0.0235}
{3 2 3 4 2 0.0275}
{2 2 2 2 2 0.0314}
{1 1 1 1 0 0.0353}
}
set _shadow_idx 0
if {[info exists ::env(FRAMESCALE_NO_SPLASH)] && $::env(FRAMESCALE_NO_SPLASH) eq "1"} {
catch { wm withdraw . }
set _splash_shadow_layers {}
}
foreach _spec $_splash_shadow_layers {
lassign $_spec _pl _pt _pr _pb _rad _alpha
set _sw ".splash_shadow_${_shadow_idx}"
incr _shadow_idx
set _swidth [expr {$_sw_base + $_pl + $_pr}]
set _sheight [expr {$_sh_base + $_pt + $_pb}]
set _sx [expr {$_sx_base - $_pl}]
set _sy [expr {$_sy_base - $_pt}]
toplevel $_sw -background magenta
wm overrideredirect $_sw 1
wm attributes $_sw -topmost $_splash_topmost
wm attributes $_sw -transparentcolor magenta
wm attributes $_sw -alpha $_alpha
catch { wm attributes $_sw -disabled 1 }
canvas $_sw.c -width $_swidth -height $_sheight -borderwidth 0 -highlightthickness 0 -background magenta
pack $_sw.c
_splash_draw_round_rect $_sw.c 0 0 $_swidth $_sheight $_rad #000000
wm geometry $_sw "${_swidth}x${_sheight}+${_sx}+${_sy}"
lappend _splash_shadow_windows $_sw
}
update idletasks
foreach _sw $_splash_shadow_windows {
lower $_sw .
}
bind . <Destroy> {
if {"%W" eq "." && [info exists _splash_shadow_windows]} {
foreach _sw $_splash_shadow_windows { catch { destroy $_sw } }
}
}
after idle {
catch {
if {[info exists _splash_shadow_windows]} {
foreach _sw $_splash_shadow_windows {
if {[winfo exists $_sw]} { lower $_sw . }
}
}
raise .
}
}
}
}
raise .
""".strip()


class NaturalLanguageSplash(Splash):
    """拦截 PyInstaller --onefile 解压阶段的原始文件路径，仅显示自然语言状态。"""

    def generate_script(self):
        script = super().generate_script()
        replacement = (
            "proc canvas_text_update {canvas tag _var - -} {\n"
            "upvar $_var var\n"
            "set _t $var\n"
            "if {![info exists ::_fs_unpack_text]} {\n"
            "set ::_fs_unpack_text [_fs_resolve_unpack_text [_fs_detect_splash_lang]]\n"
            "}\n"
            'set _has_cjk [regexp {[\\u3040-\\u30ff\\u4e00-\\u9fff\\uac00-\\ud7af]} $_t]\n'
            'set _has_phrase [regexp {[A-Za-z\\u00c0-\\u024f\\u0400-\\u04ff].*( |\\u2026|\\.\\.\\.)} $_t]\n'
            'if {($_t eq $::_fs_default_unpack_text) || (!$_has_cjk && !$_has_phrase) || '
            '[string first \\\\ $_t] >= 0 || [string first / $_t] >= 0 || '
            '[regexp -nocase {\\.(pyd|dll|so|exe|py|pyc|pyo|zip|bin|dat|json|xml|html|css|js|png|ico|txt|tcl|msg|enc)$} $_t]} {\n'
            "set _t $::_fs_unpack_text\n"
            "}\n"
            'if {![catch {set _fams [font families]}]} {\n'
            'set _ff ""\n'
            'if {[regexp {[\\u3040-\\u30ff]} $_t]} {\n'
            'foreach _cand {{Yu Gothic UI} {Meiryo} {Microsoft YaHei UI}} { if {[lsearch -exact $_fams $_cand] >= 0} { set _ff $_cand; break } }\n'
            '} elseif {[regexp {[\\uac00-\\ud7af]} $_t]} {\n'
            'foreach _cand {{Malgun Gothic} {Segoe UI} {Microsoft YaHei UI}} { if {[lsearch -exact $_fams $_cand] >= 0} { set _ff $_cand; break } }\n'
            '} elseif {[regexp {[\\u4e00-\\u9fff]} $_t]} {\n'
            'foreach _cand {{Microsoft YaHei UI} {Segoe UI}} { if {[lsearch -exact $_fams $_cand] >= 0} { set _ff $_cand; break } }\n'
            "} else {\n"
            'foreach _cand {{Segoe UI} {Microsoft YaHei UI}} { if {[lsearch -exact $_fams $_cand] >= 0} { set _ff $_cand; break } }\n'
            "}\n"
            'if {$_ff ne ""} { catch {$canvas itemconfigure $tag -font [list $_ff -12]} }\n'
            "}\n"
            "if {[$canvas itemcget $tag -text] ne $_t} {\n"
            "$canvas itemconfigure $tag -text $_t\n"
            "}\n"
            "}\n"
            + _build_splash_unpack_i18n_tcl()
        )
        patched, count = _CANVAS_TEXT_UPDATE_RE.subn(lambda _m: replacement, script, count=1)
        if count != 1:
            raise RuntimeError("未能定位 PyInstaller splash 脚本中的 canvas_text_update 过程")
        patched, status_count = _SET_STATUS_TEXT_RE.subn(
            "set status_text $::_fs_unpack_text",
            patched,
            count=1,
        )
        if status_count != 1 and 'set status_text "' in script:
            raise RuntimeError("未能定位 PyInstaller splash 脚本中的 set status_text 初始化语句")
        patched, shadow_count = _RAISE_ROOT_RE.subn(lambda _m: _SPLASH_SHADOW_TCL, patched, count=1)
        if shadow_count != 1 and "raise ." in script:
            raise RuntimeError("未能定位 PyInstaller splash 脚本中的 raise . 语句")
        patched = _SPLASH_NO_SPLASH_PREFIX_TCL + patched
        # PyInstaller SplashWriter 将 script_len 写为 len(script) 而非 UTF-8 字节数；
        # 强制全 ASCII 转义，确保字符数与字节数严格一致，避免脚本尾部被引导器截断。
        patched = _escape_tcl_non_ascii(patched)
        if len(patched) != len(patched.encode("utf-8")):
            raise RuntimeError("Splash Tcl 脚本存在非 ASCII 字符，可能导致引导器截断")
        with open(self.script_name, "w", encoding="utf-8") as script_file:
            script_file.write(patched)
        return patched

_REPO_ROOT = Path(str(globals().get("SPECPATH") or Path.cwd())).resolve()
if _REPO_ROOT.name.lower() == "installer" and (_REPO_ROOT.parent / "src" / "framescale").is_dir():
    _REPO_ROOT = _REPO_ROOT.parent
_SRC_ROOT = _REPO_ROOT / "src"

datas = [(str(_REPO_ROOT / "frontend"), "frontend"), (str(_REPO_ROOT / "assets" / "icon.ico"), "assets")]
binaries = []
for native_name in ("reuse_accel.dll", "libreuse_accel.so"):
    native_path = _REPO_ROOT / native_name
    if native_path.is_file():
        binaries.append((str(native_path), "."))
hiddenimports = [
    "certifi",
    "clr",
    "bottle",
    "proxy_tools",
    "h11",
    "pydantic",
    "PIL",
    "psutil",
    "numpy",
]

for pkg in ("webview", "pythonnet", "clr_loader", "av", "certifi"):
    pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_binaries
    hiddenimports += pkg_hidden

for pkg in ("uvicorn", "anyio", "starlette"):
    hiddenimports += collect_submodules(pkg)

hiddenimports = sorted(set(hiddenimports))

excludes = [
    "pytest",
    "_pytest",
    "httpx",
    "tkinter",
    "matplotlib",
    "scipy",
    "IPython",
    "notebook",
]

a = Analysis(
    [str(_SRC_ROOT / "framescale" / "desktop.py")],
    pathex=[str(_SRC_ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    win_no_prefer_redirects=False,
    win_private_assemblies=False,
    cipher=block_cipher,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

splash = NaturalLanguageSplash(
    str(_REPO_ROOT / "assets" / "splash.png"),
    binaries=a.binaries,
    datas=a.datas,
    # text_pos 以文本左下角为原点（anchor=sw）；text_size=-12 锁定 12px（96 DPI 下等同 9pt），与 400×116 位图主标题严格对齐。
    text_pos=(88, 80),
    text_size=-12,
    text_font=SPLASH_FONT,
    text_color="#7d8da3",
    text_default=SPLASH_UNPACK_TEXT,
    minify_script=True,
    always_on_top=True,
)

import sys as _sys
if str(_SRC_ROOT) not in _sys.path:
    _sys.path.insert(0, str(_SRC_ROOT))
from framescale import version as _fs_version

_parsed_ver = _fs_version.parse_semver(_fs_version.APP_VERSION)
_ver_tuple = (_parsed_ver.major, _parsed_ver.minor, _parsed_ver.patch, 0)
_ver_str = f"{_parsed_ver.major}.{_parsed_ver.minor}.{_parsed_ver.patch}.0"

_win_version_info = None
if _sys.platform == "win32":
    from PyInstaller.utils.win32.versioninfo import (
        FixedFileInfo,
        StringFileInfo,
        StringStruct,
        StringTable,
        VarFileInfo,
        VarStruct,
        VSVersionInfo,
    )

    _win_version_info = VSVersionInfo(
        ffi=FixedFileInfo(
            filevers=_ver_tuple,
            prodvers=_ver_tuple,
            mask=0x3F,
            flags=0x0,
            OS=0x40004,
            fileType=0x1,
            subtype=0x0,
            date=(0, 0),
        ),
        kids=[
            StringFileInfo(
                [
                    StringTable(
                        "040904B0",
                        [
                            StringStruct("CompanyName", "FrameScale"),
                            StringStruct("FileDescription", "FrameScale Desktop"),
                            StringStruct("FileVersion", _ver_str),
                            StringStruct("InternalName", "FrameScale"),
                            StringStruct("OriginalFilename", "FrameScale.exe"),
                            StringStruct("ProductName", "FrameScale"),
                            StringStruct("ProductVersion", _fs_version.APP_VERSION),
                        ],
                    )
                ]
            ),
            VarFileInfo([VarStruct("Translation", [0x0409, 1200])]),
        ],
    )

_win_manifest = None
if _sys.platform == "win32":
    _manifest_path = _REPO_ROOT / "installer" / "framescale.manifest"
    if _manifest_path.is_file():
        _win_manifest = str(_manifest_path)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.zipfiles,
    a.datas,
    splash,
    splash.binaries,
    [],
    name="FrameScale",
    icon=str(_REPO_ROOT / "assets" / "icon.ico"),
    version=_win_version_info,
    manifest=_win_manifest,
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
