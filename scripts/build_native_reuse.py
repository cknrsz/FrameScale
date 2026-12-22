"""编译纯 C99 原生帧判重加速库（reuse_accel.dll / libreuse_accel.so）。"""
from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_C = REPO_ROOT / "native" / "reuse_accel.c"


def output_library_path(repo_root: Path = REPO_ROOT) -> Path:
    if os.name == "nt":
        return repo_root / "reuse_accel.dll"
    return repo_root / "libreuse_accel.so"


def discover_compiler() -> tuple[str, str]:
    """返回 (kind, path)，kind 为 'gcc'、'clang' 或 'msvc'。"""
    env_cc = os.environ.get("FRAMESCALE_CC", "").strip()
    if env_cc:
        p = Path(env_cc)
        resolved = str(p) if p.is_file() else shutil.which(env_cc)
        if resolved:
            name = Path(resolved).stem.lower()
            kind = "msvc" if name == "cl" else ("clang" if "clang" in name else "gcc")
            return kind, resolved

    for exe in ("gcc", "clang"):
        found = shutil.which(exe)
        if found:
            return exe, found

    if os.name == "nt":
        for candidate in (
            r"E:\Qt\Tools\mingw1310_64\bin\gcc.exe",
            r"C:\msys64\ucrt64\bin\gcc.exe",
            r"C:\msys64\mingw64\bin\gcc.exe",
            r"C:\mingw64\bin\gcc.exe",
            r"C:\MinGW\bin\gcc.exe",
            r"C:\Program Files\LLVM\bin\clang.exe",
        ):
            if Path(candidate).is_file():
                kind = "clang" if "clang" in candidate.lower() else "gcc"
                return kind, candidate

    cl = shutil.which("cl")
    if cl:
        return "msvc", cl

    raise RuntimeError("未找到可用的 C 编译器（支持 FRAMESCALE_CC / gcc / clang / cl）")


def verify_library(lib_path: Path) -> dict[str, object]:
    lib = ctypes.CDLL(str(lib_path))
    lib.reuse_accel_abi_version.restype = ctypes.c_int
    lib.reuse_accel_abi_version.argtypes = []
    lib.reuse_accel_has_avx2.restype = ctypes.c_int
    lib.reuse_accel_has_avx2.argtypes = []
    abi = int(lib.reuse_accel_abi_version())
    if abi != 2:
        raise RuntimeError(f"ABI 版本不匹配：expected=2, got={abi}")
    has_avx2 = bool(lib.reuse_accel_has_avx2())
    return {
        "path": str(lib_path),
        "abi_version": abi,
        "avx2": has_avx2,
        "size_bytes": lib_path.stat().st_size,
    }


def build_native_reuse(*, force: bool = False) -> Path:
    if not SRC_C.is_file():
        raise FileNotFoundError(f"未找到原生源码：{SRC_C}")
    out_lib = output_library_path()
    if not force and out_lib.is_file() and out_lib.stat().st_mtime >= SRC_C.stat().st_mtime:
        info = verify_library(out_lib)
        print(f"[build_native_reuse] 复用现有编译产物：{info}")
        return out_lib

    kind, cc = discover_compiler()
    out_lib.parent.mkdir(parents=True, exist_ok=True)
    rel_src = os.path.relpath(SRC_C, REPO_ROOT)
    rel_out = os.path.relpath(out_lib, REPO_ROOT)
    env = dict(os.environ)
    cc_dir = str(Path(cc).resolve().parent)
    env["PATH"] = cc_dir + os.pathsep + env.get("PATH", "")
    if kind == "msvc":
        cmd = [
            cc,
            "/O2",
            "/LD",
            rel_src,
            f"/Fe:{rel_out}",
        ]
    else:
        cmd = [
            cc,
            "-O3",
            "-msse2",
            "-std=c99",
            "-shared",
            "-Wall",
            "-Wextra",
            "-o",
            rel_out,
            rel_src,
        ]
        if os.name == "nt":
            if kind == "gcc":
                cmd.append("-static-libgcc")
        else:
            cmd.extend(["-fPIC", "-lm"])

    print(f"[build_native_reuse] 编译命令: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        raise RuntimeError(f"编译原生加速库失败（exit={proc.returncode}）")
    if proc.stderr:
        sys.stderr.write(proc.stderr)

    info = verify_library(out_lib)
    print(f"[build_native_reuse] 编译并自检通过：{info}")
    return out_lib


def main() -> int:
    force = "--force" in sys.argv[1:]
    try:
        build_native_reuse(force=force)
    except Exception as exc:
        print(f"[build_native_reuse] 错误：{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
