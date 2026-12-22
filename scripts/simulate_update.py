"""FrameScale 应用内更新本地模拟验收脚本（零线上发布依赖、支持限速/异常模拟与中文空格路径）。

典型用法：
  1) 一键搭建沙盒、启动限速本地更新源并拉起伪装旧版 (0.1.0 -> 0.2.0) 桌面窗口：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --launch --throttle-kbps 2500

  2) 复用同一沙盒重启旧版（验收「稍后」/「跳过该版本」持久化）：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --sandbox-dir "<沙盒路径>" --reuse-sandbox --launch

  3) 复用同一沙盒并将远端清单升版至 0.3.0（验收更高版本打破跳过）：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --sandbox-dir "<沙盒路径>" --reuse-sandbox --version 0.3.0 --launch

  4) 测试 zip 目录包替换模式：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --package-type zip --launch --throttle-kbps 2500

  5) 测试校验失败回滚（--corrupt-hash）或下载中断（--abort-after-kb 512）：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --corrupt-hash --launch

  6) 无头自动化冒烟验收（下载、校验、--self-test、替换、保留用户数据）：
     .\\.venv\\Scripts\\python.exe scripts\\simulate_update.py --smoke-test --package-type exe
"""
from __future__ import annotations

import argparse
import hashlib
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = REPO_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from framescale import config
from framescale import updater
from framescale import version

DEFAULT_EXE_PATH = (
    REPO_ROOT / "dist" / "FrameScale" / "FrameScale.exe"
    if (REPO_ROOT / "dist" / "FrameScale" / "FrameScale.exe").is_file()
    else REPO_ROOT / "FrameScale.exe"
)
DEFAULT_NOTES = (
    "• 切换为目录版安装形态并支持文件级增量更新\n"
    "• 支持「跳过该版本」与更高版本自动恢复提示\n"
    "• 支持更新前完整性校验、启动预检与失败自动回滚"
)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def _is_onedir_exe(source_exe: Path) -> bool:
    return (source_exe.parent / "_internal").is_dir()


def prepare_sandbox(
    sandbox_dir: Path,
    source_exe: Path,
    *,
    reuse_sandbox: bool = False,
) -> dict[str, Path]:
    """在指定目录（支持中文与空格路径）搭建模拟用户级安装沙盒（兼容 --onedir 与 --onefile）。"""
    install_dir = sandbox_dir / "FrameScale 应用"
    server_dir = sandbox_dir / "release_server"
    install_dir.mkdir(parents=True, exist_ok=True)
    server_dir.mkdir(parents=True, exist_ok=True)

    sandbox_exe = install_dir / "FrameScale.exe"
    if not reuse_sandbox or not sandbox_exe.is_file():
        if _is_onedir_exe(source_exe):
            shutil.copytree(source_exe.parent, install_dir, dirs_exist_ok=True)
        else:
            shutil.copy2(source_exe, sandbox_exe)

    # 模拟 Inno Setup 生成的卸载程序文件（验证更新后绝不丢失）
    unins_exe = install_dir / "unins000.exe"
    unins_dat = install_dir / "unins000.dat"
    if not unins_exe.is_file():
        unins_exe.write_bytes(b"MOCK_INNO_UNINSTALLER_EXE")
    if not unins_dat.is_file():
        unins_dat.write_bytes(b"MOCK_INNO_UNINSTALLER_DAT")

    cfg_path = install_dir / config.DEFAULT_CONFIG_FILENAME
    data_dir = install_dir / "data"
    output_dir = install_dir / "output"
    data_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not reuse_sandbox or not cfg_path.is_file():
        cfg = config.AppConfig(
            data_dir=str(data_dir),
            output_dir=str(output_dir),
            language="zh-CN",
            strictness=35,
        )
        config.save_app_config(cfg, cfg_path)

    queue_marker = data_dir / "user_queue_marker.json"
    if not queue_marker.is_file():
        queue_marker.write_text(
            json.dumps({"marker": "keep-user-queue-data", "items": ["demo_clip.mp4"]}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    output_marker = output_dir / "existing_output.txt"
    if not output_marker.is_file():
        output_marker.write_text("existing user output must survive update\n", encoding="utf-8")

    return {
        "sandbox_dir": sandbox_dir,
        "install_dir": install_dir,
        "server_dir": server_dir,
        "sandbox_exe": sandbox_exe,
        "config_path": cfg_path,
        "queue_marker": queue_marker,
        "output_marker": output_marker,
        "unins_exe": unins_exe,
        "unins_dat": unins_dat,
    }


def build_simulated_release(
    server_dir: Path,
    source_exe: Path,
    *,
    target_version: str,
    package_type: str,
    notes: str,
    corrupt_hash: bool = False,
    include_incremental: bool = True,
) -> tuple[Path, dict[str, Any]]:
    """根据构建产物生成本地模拟载荷（exe / zip + 增量文件清单）与 latest.json 清单。"""
    server_dir.mkdir(parents=True, exist_ok=True)
    files_manifest_name: str | None = None
    files_manifest_path: Path | None = None

    if package_type == "exe":
        payload_name = f"FrameScale-{target_version}.exe"
        payload_path = server_dir / payload_name
        shutil.copy2(source_exe, payload_path)
    elif package_type == "zip":
        payload_name = f"FrameScale-{target_version}-win64.zip"
        payload_path = server_dir / payload_name
        with tempfile.TemporaryDirectory(prefix="framescale-sim-stage-") as stage_tmp:
            stage_root = Path(stage_tmp) / "FrameScale"
            if _is_onedir_exe(source_exe):
                shutil.copytree(source_exe.parent, stage_root)
            else:
                stage_root.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source_exe, stage_root / "FrameScale.exe")
            (stage_root / "release_marker.txt").write_text(
                f"version={target_version}\n",
                encoding="utf-8",
            )
            _zip_info, entries = updater.build_directory_update_archive(
                stage_root,
                payload_path,
                archive_url=payload_name,
                top_prefix="FrameScale",
            )
        if include_incremental:
            files_manifest_name = f"FrameScale-{target_version}-files.json"
            files_manifest_path = server_dir / files_manifest_name
            files_manifest_path.write_text(
                json.dumps(
                    {
                        "version": target_version,
                        "archive": payload_name,
                        "files": entries,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
    else:
        raise ValueError(f"不支持的模拟包类型：{package_type}")

    digest = sha256_file(payload_path)
    if corrupt_hash:
        digest = ("0" if digest[0] != "0" else "1") + digest[1:]

    manifest: dict[str, Any] = {
        "version": target_version,
        "package_type": package_type,
        "url": payload_name,
        "sha256": digest,
        "size": payload_path.stat().st_size,
        "notes": notes,
        "silent_args": [],
    }
    if files_manifest_name and files_manifest_path and files_manifest_path.is_file():
        manifest["files_manifest_url"] = files_manifest_name
        manifest["files_manifest_sha256"] = sha256_file(files_manifest_path)
        manifest["files_manifest_size"] = files_manifest_path.stat().st_size

    manifest_path = server_dir / "latest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest_path, manifest


class _ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def start_local_update_server(
    server_dir: Path,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    throttle_kbps: float = 0.0,
    abort_after_kb: float = 0.0,
    support_range: bool = True,
) -> tuple[_ThreadedHTTPServer, threading.Thread, str]:
    """启动支持 HTTP Range (206)、限速与中断模拟的本地静态 HTTP 更新源。"""
    root_dir = server_dir.resolve()

    class _ThrottledHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self._range_spec: tuple[int, int] | None = None
            super().__init__(*args, directory=str(root_dir), **kwargs)

        def log_message(self, format: str, *args: Any) -> None:
            return

        def send_head(self) -> Any:
            self._range_spec = None
            range_hdr = self.headers.get("Range") if support_range else None
            if range_hdr and range_hdr.strip().lower().startswith("bytes="):
                path_str = self.translate_path(self.path)
                p = Path(path_str)
                if p.is_file():
                    file_size = p.stat().st_size
                    spec = range_hdr.strip()[6:].split(",", 1)[0].strip()
                    start_s, _, end_s = spec.partition("-")
                    try:
                        start = int(start_s) if start_s else 0
                        end = int(end_s) if end_s else (file_size - 1)
                    except ValueError:
                        start, end = 0, file_size - 1
                    end = min(end, file_size - 1)
                    if 0 <= start <= end < file_size:
                        fh = open(p, "rb")
                        fh.seek(start)
                        length = end - start + 1
                        self._range_spec = (start, length)
                        self.send_response(206)
                        self.send_header("Content-type", self.guess_type(path_str))
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
                        self.send_header("Content-Length", str(length))
                        self.end_headers()
                        return fh
            return super().send_head()

        def copyfile(self, source: Any, outputfile: Any) -> None:
            is_manifest = self.path.split("?", 1)[0].endswith(".json")
            remaining_limit = self._range_spec[1] if self._range_spec is not None else None
            if remaining_limit is None and (is_manifest or (throttle_kbps <= 0 and abort_after_kb <= 0)):
                super().copyfile(source, outputfile)
                return

            chunk_size = 32 * 1024
            bytes_per_sec = throttle_kbps * 1024.0 if (not is_manifest and throttle_kbps > 0) else 0.0
            abort_bytes = int(abort_after_kb * 1024.0) if (not is_manifest and abort_after_kb > 0) else 0
            sent = 0
            started = time.monotonic()

            while True:
                to_read = chunk_size
                if remaining_limit is not None:
                    to_read = min(to_read, remaining_limit - sent)
                    if to_read <= 0:
                        break
                buf = source.read(to_read)
                if not buf:
                    break
                if abort_bytes > 0 and sent + len(buf) >= abort_bytes:
                    remain = max(0, abort_bytes - sent)
                    if remain > 0:
                        outputfile.write(buf[:remain])
                        outputfile.flush()
                    raise ConnectionResetError("Simulated download abort")
                outputfile.write(buf)
                outputfile.flush()
                sent += len(buf)
                if bytes_per_sec > 0:
                    expected_elapsed = sent / bytes_per_sec
                    actual_elapsed = time.monotonic() - started
                    if expected_elapsed > actual_elapsed:
                        time.sleep(expected_elapsed - actual_elapsed)

    httpd = _ThreadedHTTPServer((host, port), _ThrottledHandler)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True, name="framescale-sim-update-http")
    thread.start()
    base_url = f"http://{host}:{actual_port}"
    return httpd, thread, base_url


def run_smoke_test(
    *,
    source_exe: Path,
    package_type: str,
    target_version: str,
    old_version: str,
    throttle_kbps: float,
) -> int:
    """无头自动化冒烟验收：中文/空格路径沙盒 + 下载 + 校验 + --self-test + 替换 + 保留用户数据。"""
    with tempfile.TemporaryDirectory(prefix="FrameScale 更新模拟 ", ignore_cleanup_errors=True) as tmp_root:
        sandbox_dir = Path(tmp_root) / "用户目录 模拟"
        paths = prepare_sandbox(sandbox_dir, source_exe, reuse_sandbox=False)
        build_simulated_release(
            paths["server_dir"],
            source_exe,
            target_version=target_version,
            package_type=package_type,
            notes=DEFAULT_NOTES,
            corrupt_hash=False,
        )
        httpd, _thread, base_url = start_local_update_server(
            paths["server_dir"],
            throttle_kbps=throttle_kbps,
        )
        manifest_url = f"{base_url}/latest.json"
        try:
            # 1. 检查更新
            check_res = updater.check_for_update(
                mode="auto",
                manifest_url=manifest_url,
                current_version=old_version,
                skipped_version=None,
            )
            assert check_res["status"] == "update_available" and check_res["should_prompt"] is True, check_res

            # 2. 使用 UpdateManager 下载、校验、执行真实 --self-test 预检
            done_event = threading.Event()
            seen_phases: list[str] = []

            def _on_prog(snap: dict[str, Any]) -> None:
                ph = str(snap.get("phase") or "")
                if not seen_phases or seen_phases[-1] != ph:
                    seen_phases.append(ph)
                if ph in {"ready_to_restart", "error", "cancelled"}:
                    done_event.set()

            mgr = updater.UpdateManager(
                on_progress=_on_prog,
                has_active_tasks_fn=lambda: False,
                target_resolver=lambda: (paths["install_dir"], paths["sandbox_exe"]),
            )
            mgr.check(mode="manual", manifest_url=manifest_url)
            mgr.start_download(manifest_url=manifest_url)
            assert done_event.wait(timeout=150.0), f"下载/预检超时，当前状态：{mgr.get_status()}"
            st = mgr.get_status()
            assert st["phase"] == "ready_to_restart", st
            assert st["ready_to_apply"] is True

            # 3. 执行替换并验证用户配置与数据完好无损
            job = mgr._prepared_job
            assert job is not None
            apply_res = updater.apply_update_job(job)
            assert apply_res["ok"] is True

            assert paths["sandbox_exe"].is_file()
            assert paths["config_path"].is_file()
            assert paths["queue_marker"].is_file()
            assert paths["output_marker"].is_file()
            assert paths["unins_exe"].is_file()
            assert paths["unins_dat"].is_file()
            reloaded_cfg = config.load_app_config(paths["config_path"])
            assert reloaded_cfg.strictness == 35
            if package_type == "zip":
                assert (paths["install_dir"] / "release_marker.txt").is_file()

            # 4. 清理标记验证
            updater.write_cleanup_marker(
                paths["install_dir"],
                [Path(job["backup_path"]), Path(job["staging_root"])],
            )
            updater.cleanup_update_artifacts(paths["install_dir"])
            assert not Path(job["backup_path"]).exists()
            assert not Path(job["staging_root"]).exists()

            print(
                json.dumps(
                    {
                        "ok": True,
                        "package_type": package_type,
                        "update_mode": st.get("update_mode"),
                        "downloaded_bytes": st.get("downloaded_bytes"),
                        "total_bytes": st.get("total_bytes"),
                        "sandbox_dir": str(paths["install_dir"]),
                        "phases": seen_phases,
                        "target_version": target_version,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        finally:
            httpd.shutdown()
            httpd.server_close()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="FrameScale 应用内更新本地模拟验收工具")
    parser.add_argument("--exe-path", type=Path, default=DEFAULT_EXE_PATH, help="用于构建模拟载荷的 FrameScale.exe 路径")
    parser.add_argument("--sandbox-dir", type=Path, default=None, help="指定模拟安装沙盒目录（支持中文与空格路径）")
    parser.add_argument("--reuse-sandbox", action="store_true", help="复用已有沙盒中的配置与数据（用于连续验收稍后/跳过/升版）")
    parser.add_argument("--package-type", choices=("exe", "zip"), default="zip", help="模拟更新包类型（zip 或 exe）")
    parser.add_argument("--version", dest="target_version", default="1.0.1", help="模拟远端 latest.json 的目标版本号")
    parser.add_argument("--old-version", default="1.0.0", help="伪装沙盒旧版客户端的当前版本号")
    parser.add_argument("--port", type=int, default=0, help="本地 HTTP 更新源端口（默认 0 自动分配空闲端口）")
    parser.add_argument("--throttle-kbps", type=float, default=0.0, help="下载限速（KB/s，例如 2500 可清晰观察进度条与取消）")
    parser.add_argument("--corrupt-hash", action="store_true", help="在 latest.json 中写入错误校验值以测试校验失败回滚")
    parser.add_argument("--abort-after-kb", type=float, default=0.0, help="传输指定 KB 后主动断开连接以测试断网清理")
    parser.add_argument("--notes", default=DEFAULT_NOTES, help="自定义更新说明文本")
    parser.add_argument("--launch", action="store_true", help="自动启动沙盒中的旧版 FrameScale.exe 桌面窗口")
    parser.add_argument("--smoke-test", action="store_true", help="运行无头端到端模拟冒烟验收后自动退出")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    source_exe = args.exe_path.expanduser().resolve()
    if not source_exe.is_file():
        print(
            f"[simulate_update] 未找到桌面端 EXE：{source_exe}\n"
            "请先运行：.\\.venv\\Scripts\\python.exe scripts\\build_desktop.py",
            file=sys.stderr,
        )
        return 1

    if args.smoke_test:
        return run_smoke_test(
            source_exe=source_exe,
            package_type=args.package_type,
            target_version=args.target_version,
            old_version=args.old_version,
            throttle_kbps=args.throttle_kbps,
        )

    if args.sandbox_dir is not None:
        sandbox_dir = args.sandbox_dir.expanduser().resolve()
    else:
        sandbox_dir = Path(tempfile.gettempdir()) / "FrameScale 更新模拟 沙盒"

    paths = prepare_sandbox(sandbox_dir, source_exe, reuse_sandbox=args.reuse_sandbox)
    _manifest_path, manifest = build_simulated_release(
        paths["server_dir"],
        source_exe,
        target_version=args.target_version,
        package_type=args.package_type,
        notes=args.notes,
        corrupt_hash=args.corrupt_hash,
    )
    httpd, _thread, base_url = start_local_update_server(
        paths["server_dir"],
        port=args.port,
        throttle_kbps=args.throttle_kbps,
        abort_after_kb=args.abort_after_kb,
    )
    manifest_url = f"{base_url}/latest.json"

    print("=" * 68)
    print("FrameScale 本地更新模拟环境已就绪")
    print(f"  沙盒安装目录 : {paths['install_dir']}")
    print(f"  沙盒配置文件 : {paths['config_path']}")
    print(f"  伪装旧版本号 : v{args.old_version}")
    print(f"  模拟新版本号 : v{args.target_version} ({args.package_type}, {manifest['size'] / (1024 * 1024):.1f} MB)")
    print(f"  本地清单地址 : {manifest_url}")
    if args.throttle_kbps > 0:
        print(f"  下载限速     : {args.throttle_kbps:.0f} KB/s")
    if args.corrupt_hash:
        print("  异常模拟     : 已启用 --corrupt-hash（校验必然失败）")
    if args.abort_after_kb > 0:
        print(f"  异常模拟     : 已启用 --abort-after-kb {args.abort_after_kb:.0f} KB（传输中断）")
    print("=" * 68)

    if args.launch:
        env = os.environ.copy()
        env[version.UPDATE_MANIFEST_URL_ENV] = manifest_url
        env[version.UPDATE_CURRENT_VERSION_ENV] = args.old_version
        env["FRAMESCALE_APP_ROOT"] = str(paths["install_dir"])
        print(f"[simulate_update] 正在启动沙盒旧版窗口：{paths['sandbox_exe']}")
        subprocess.Popen([str(paths["sandbox_exe"])], cwd=str(paths["install_dir"]), env=env)

    print("按 Ctrl+C 停止本地模拟更新服务器。")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[simulate_update] 正在关闭本地模拟更新服务器...")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
