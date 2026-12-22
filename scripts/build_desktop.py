"""构建并自检 FrameScale Windows 桌面端单文件版（PyInstaller --onefile，直接输出到项目根目录 FrameScale.exe）。"""
from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))
from framescale import version

SPEC_PATH = REPO_ROOT / "installer" / "framescale_desktop.spec"
EXE_PATH = REPO_ROOT / "FrameScale.exe"
SPLASH_IMAGE_PATH = REPO_ROOT / "assets" / "splash.png"
ICON_ICO_PATH = REPO_ROOT / "assets" / "icon.ico"
ICON_SVG_PATH = REPO_ROOT / "assets" / "icon.svg"
SPLASH_GENERATOR_PATH = REPO_ROOT / "scripts" / "generate_splash.py"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="打包 FrameScale 前端桌面端 EXE 并运行冻结态冒烟自检"
    )
    parser.add_argument("--skip-self-test", action="store_true", help="跳过构建后的 EXE --self-test 验收")
    parser.add_argument("--no-clean", action="store_true", help="跳过 PyInstaller --clean")
    return parser.parse_args(argv)


def _ensure_splash_asset() -> bool:
    splash_exists = SPLASH_IMAGE_PATH.is_file() and SPLASH_IMAGE_PATH.stat().st_size > 0
    ico_exists = ICON_ICO_PATH.is_file() and ICON_ICO_PATH.stat().st_size > 0
    generator_exists = SPLASH_GENERATOR_PATH.is_file()
    source_mtime = max(
        (p.stat().st_mtime for p in (SPLASH_GENERATOR_PATH, ICON_SVG_PATH) if p.is_file()),
        default=0.0,
    )
    if (
        splash_exists
        and ico_exists
        and (
            source_mtime == 0.0
            or (
                SPLASH_IMAGE_PATH.stat().st_mtime >= source_mtime
                and ICON_ICO_PATH.stat().st_mtime >= source_mtime
            )
        )
    ):
        return True
    if not generator_exists:
        print(
            f"[build_desktop] 未找到启动图/图标及生成脚本：{SPLASH_IMAGE_PATH} / {ICON_ICO_PATH}",
            file=sys.stderr,
        )
        return False
    reason = "生成脚本或矢量图标已更新" if (splash_exists and ico_exists) else "启动图或图标资源缺失"
    print(f"[build_desktop] {reason}，正在自动生成...")
    proc = subprocess.run(
        [sys.executable, str(SPLASH_GENERATOR_PATH)],
        cwd=REPO_ROOT,
        check=False,
    )
    if proc.returncode != 0 or not SPLASH_IMAGE_PATH.is_file() or not ICON_ICO_PATH.is_file():
        print(
            f"[build_desktop] 启动图或图标生成失败：{SPLASH_IMAGE_PATH} / {ICON_ICO_PATH}",
            file=sys.stderr,
        )
        return False
    return True


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if importlib.util.find_spec("PyInstaller") is None:
        print(
            "当前 Python 环境未安装 PyInstaller。请先运行：\n"
            "  .\\.venv\\Scripts\\pip.exe install -r requirements/desktop.txt",
            file=sys.stderr,
        )
        return 1
    if not SPEC_PATH.is_file():
        print(f"未找到 PyInstaller spec 文件：{SPEC_PATH}", file=sys.stderr)
        return 1
    if not _ensure_splash_asset():
        return 1

    native_lib = REPO_ROOT / "reuse_accel.dll"
    native_src = REPO_ROOT / "native" / "reuse_accel.c"
    if native_src.is_file() and (
        not native_lib.is_file() or native_lib.stat().st_mtime < native_src.stat().st_mtime
    ):
        build_native_script = REPO_ROOT / "scripts" / "build_native_reuse.py"
        if build_native_script.is_file():
            print("[build_desktop] 正在检查/编译原生判重加速库...")
            n_proc = subprocess.run([sys.executable, str(build_native_script)], cwd=REPO_ROOT, check=False)
            if n_proc.returncode != 0:
                print(
                    "[build_desktop] 警告：原生判重加速库编译失败，将继续以 NumPy 回退模式打包。",
                    file=sys.stderr,
                )

    started = time.monotonic()
    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--distpath",
        str(REPO_ROOT),
    ]
    if not args.no_clean:
        cmd.append("--clean")
    cmd.append(str(SPEC_PATH))

    print(f"[build_desktop] 开始构建 (--onefile v{version.APP_VERSION})：{EXE_PATH}")
    proc = subprocess.run(cmd, cwd=REPO_ROOT, check=False)
    if proc.returncode != 0:
        print(
            "\n[build_desktop] PyInstaller 构建失败。"
            "若出现权限拒绝/文件占用错误，请先关闭正在运行的 FrameScale.exe 后重试。",
            file=sys.stderr,
        )
        return proc.returncode or 1

    if not EXE_PATH.is_file():
        print(f"[build_desktop] 构建完成但未找到目标 EXE：{EXE_PATH}", file=sys.stderr)
        return 1

    if not args.skip_self_test:
        print("[build_desktop] 正在运行冻结态 --self-test 冒烟自检...")
        with tempfile.TemporaryDirectory(prefix="framescale-exe-selftest-") as tmp:
            report_path = Path(tmp) / "selftest_report.json"
            test_proc = subprocess.run(
                [str(EXE_PATH), "--self-test", "--self-test-report", str(report_path)],
                cwd=REPO_ROOT,
                timeout=60,
                check=False,
            )
            if not report_path.is_file():
                print(
                    f"[build_desktop] --self-test 未生成报告文件（exit={test_proc.returncode}）。",
                    file=sys.stderr,
                )
                return test_proc.returncode or 1
            report = json.loads(report_path.read_text(encoding="utf-8"))
            print(json.dumps(report, ensure_ascii=False, indent=2))
            if test_proc.returncode != 0 or not report.get("ok"):
                print(f"[build_desktop] --self-test 未通过：{report.get('error')}", file=sys.stderr)
                return test_proc.returncode or 1
            if report.get("frozen") is not True:
                print("[build_desktop] --self-test 断言失败：frozen 不为 True", file=sys.stderr)
                return 1
            if report.get("version") != version.APP_VERSION:
                print(
                    f"[build_desktop] --self-test 断言失败：version={report.get('version')} != {version.APP_VERSION}",
                    file=sys.stderr,
                )
                return 1
            if Path(report["app_root"]).resolve() != REPO_ROOT.resolve():
                print(
                    f"[build_desktop] --self-test 断言失败：app_root={report['app_root']} != {REPO_ROOT}",
                    file=sys.stderr,
                )
                return 1

    elapsed = time.monotonic() - started
    print(f"[build_desktop] 构建完成：{EXE_PATH}（耗时 {elapsed:.1f}s）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
