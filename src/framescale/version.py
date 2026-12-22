"""FrameScale 单一版本号真源、SemVer 解析与更新源环境变量配置。"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass

APP_VERSION = "1.0.0"

# 默认正式更新清单地址（支持 FRAMESCALE_UPDATE_MANIFEST_URL 环境变量覆盖）
DEFAULT_UPDATE_MANIFEST_URL = (
    "https://github.com/cknrsz/FrameScale/releases/latest/download/latest.json"
)

# Inno Setup 固定 AppId GUID、卸载注册表子键与单实例互斥量（长期不变以识别覆盖升级）
APP_ID_GUID = "{A7E4C912-6B3F-4D8E-9A21-5C8F3E1D4B70}"
APP_UNINSTALL_REG_SUBKEY = (
    rf"Software\Microsoft\Windows\CurrentVersion\Uninstall\{APP_ID_GUID}_is1"
)
APP_MUTEX_NAME = "FrameScale_SingleInstance_Mutex_A7E4C912"

UPDATE_MANIFEST_URL_ENV = "FRAMESCALE_UPDATE_MANIFEST_URL"
UPDATE_CURRENT_VERSION_ENV = "FRAMESCALE_UPDATE_CURRENT_VERSION"

_SEMVER_RE = re.compile(
    r"^[vV]?(?P<major>0|[1-9]\d*)\.(?P<minor>0|[1-9]\d*)\.(?P<patch>0|[1-9]\d*)"
    r"(?:-(?P<prerelease>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)


@dataclass(frozen=True)
class SemVer:
    major: int
    minor: int
    patch: int
    prerelease: tuple[str, ...] = ()
    build: str = ""

    def _prerelease_key(self) -> tuple[tuple[int, int | str], ...]:
        items: list[tuple[int, int | str]] = []
        for ident in self.prerelease:
            if ident.isdigit():
                items.append((0, int(ident)))
            else:
                items.append((1, ident))
        return tuple(items)

    def _compare(self, other: SemVer) -> int:
        base_self = (self.major, self.minor, self.patch)
        base_other = (other.major, other.minor, other.patch)
        if base_self != base_other:
            return -1 if base_self < base_other else 1
        if not self.prerelease and not other.prerelease:
            return 0
        if not self.prerelease:
            return 1
        if not other.prerelease:
            return -1
        for a, b in zip(self._prerelease_key(), other._prerelease_key()):
            if a != b:
                return -1 if a < b else 1
        if len(self.prerelease) != len(other.prerelease):
            return -1 if len(self.prerelease) < len(other.prerelease) else 1
        return 0

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) < 0

    def __le__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) <= 0

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) > 0

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) >= 0

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, SemVer):
            return NotImplemented
        return self._compare(other) == 0

    @property
    def normalized(self) -> str:
        core = f"{self.major}.{self.minor}.{self.patch}"
        if self.prerelease:
            return f"{core}-{'.'.join(self.prerelease)}"
        return core


def parse_semver(raw: str) -> SemVer:
    """解析 SemVer 版本字符串；格式非法时抛出 ValueError。"""
    if not isinstance(raw, str):
        raise ValueError(f"版本号必须为字符串，收到：{raw!r}")
    text = raw.strip()
    m = _SEMVER_RE.match(text)
    if not m:
        raise ValueError(f"无效的语义化版本号：{raw!r}")
    pre_raw = m.group("prerelease")
    prerelease = tuple(pre_raw.split(".")) if pre_raw else ()
    for ident in prerelease:
        if len(ident) > 1 and ident.isdigit() and ident.startswith("0"):
            raise ValueError(f"预发布版本号不允许前导零：{raw!r}")
    return SemVer(
        major=int(m.group("major")),
        minor=int(m.group("minor")),
        patch=int(m.group("patch")),
        prerelease=prerelease,
        build=m.group("build") or "",
    )


def normalize_version(raw: str | None) -> str | None:
    """将有效 SemVer 规范化（去掉前导 v 与 build 元数据）；空值返回 None。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ValueError(f"版本号必须为字符串或 null，收到：{raw!r}")
    text = raw.strip()
    if not text:
        return None
    return parse_semver(text).normalized


def compare_versions(a: str, b: str) -> int:
    """按 SemVer 比较两个版本号，返回 -1 / 0 / 1。"""
    va = parse_semver(a)
    vb = parse_semver(b)
    if va < vb:
        return -1
    if va > vb:
        return 1
    return 0


def is_newer_version(remote: str, local: str) -> bool:
    """判断远端版本是否严格高于本地版本。"""
    return compare_versions(remote, local) > 0


def get_current_version() -> str:
    """获取当前应用版本号（支持测试/模拟验收用环境变量覆盖）。"""
    env_ver = os.environ.get(UPDATE_CURRENT_VERSION_ENV, "").strip()
    if env_ver:
        try:
            return parse_semver(env_ver).normalized
        except ValueError:
            pass
    return parse_semver(APP_VERSION).normalized


def get_manifest_url() -> str:
    """获取当前生效的更新清单 URL（优先读取环境变量覆盖，未配置时返回空字符串）。"""
    env_url = os.environ.get(UPDATE_MANIFEST_URL_ENV, "").strip()
    if env_url:
        return env_url
    return DEFAULT_UPDATE_MANIFEST_URL.strip()
