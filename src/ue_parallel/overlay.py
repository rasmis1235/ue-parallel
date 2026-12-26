"""Zero-copy filesystem overlays and resource budgeting for Unreal Engine (UE4 & UE5)."""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import shutil
import subprocess
import sys
import warnings
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Sequence

EMPTY_ENV_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration" />'
)


class SourceBuildError(RuntimeError):
    """Raised when an unsafe non-installed Source Engine build is targeted without opt-in."""


@dataclass(frozen=True)
class EngineInfo:
    major: int
    minor: int
    patch: int
    installed: bool
    branch_name: str = ""

    @property
    def is_source_build(self) -> bool:
        return not self.installed

    @property
    def is_ue4(self) -> bool:
        return self.major < 5

    @property
    def supports_uba(self) -> bool:
        return (self.major, self.minor) >= (5, 4)


@dataclass(frozen=True)
class MemoryInfoMB:
    total_mb: int
    available_mb: int


def detect_engine_info(engine_root: Path) -> EngineInfo:
    """Inspect Engine/Build/Build.version and InstalledBuild.txt for any UE4/UE5 installation."""
    engine_dir = engine_root / "Engine"
    installed = (engine_dir / "Build" / "InstalledBuild.txt").is_file()
    version_file = engine_dir / "Build" / "Build.version"

    if version_file.is_file():
        try:
            data = json.loads(version_file.read_text(encoding="utf-8"))
            return EngineInfo(
                major=int(data.get("MajorVersion", 5)),
                minor=int(data.get("MinorVersion", 0)),
                patch=int(data.get("PatchVersion", 0)),
                installed=installed,
                branch_name=str(data.get("BranchName", "")),
            )
        except (OSError, ValueError, TypeError):
            pass

    is_ue4 = (
        (engine_dir / "Binaries" / "DotNET" / "UnrealBuildTool.exe").is_file()
        or (engine_dir / "Binaries" / "Win64" / "UE4Editor-Cmd.exe").is_file()
        or (engine_dir / "Binaries" / "Linux" / "UE4Editor-Cmd").is_file()
        or (engine_dir / "Binaries" / "Mac" / "UE4Editor-Cmd").is_file()
    )
    if is_ue4:
        return EngineInfo(major=4, minor=27, patch=0, installed=installed)
    return EngineInfo(major=5, minor=0, patch=0, installed=installed)


def validate_engine_safety(engine_root: Path, allow_source_build: bool = False) -> EngineInfo:
    """Validate that `engine_root` is safe for zero-copy virtual engine slots.

    Refuses by default when Engine/Build/InstalledBuild.txt is missing because source builds
    share writable Engine/Binaries across junctions where concurrent builds can overwrite files.
    """
    src_engine = engine_root / "Engine"
    if not src_engine.is_dir():
        raise FileNotFoundError(f"Expected Engine directory under {engine_root}")

    info = detect_engine_info(engine_root)
    if info.is_source_build and not allow_source_build:
        raise SourceBuildError(
            f"Refusing to run parallel slots against source engine {engine_root}: "
            "Engine/Build/InstalledBuild.txt is missing. Parallel slots link Engine/Binaries "
            "so concurrent builds can overwrite source engine binaries and bypass Unreal's lock. "
            "Create an Installed Build first, or pass --allow-source-build only when engine tools "
            "are already built and targets compile strictly inside isolated projects."
        )
    return info


def get_memory_info_mb() -> MemoryInfoMB | None:
    """Return `(total_mb, available_mb)` physical RAM using stdlib only."""
    try:
        if os.name == "nt":
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_uint32),
                    ("dwMemoryLoad", ctypes.c_uint32),
                    ("ullTotalPhys", ctypes.c_uint64),
                    ("ullAvailPhys", ctypes.c_uint64),
                    ("ullTotalPageFile", ctypes.c_uint64),
                    ("ullAvailPageFile", ctypes.c_uint64),
                    ("ullTotalVirtual", ctypes.c_uint64),
                    ("ullAvailVirtual", ctypes.c_uint64),
                    ("ullAvailExtendedVirtual", ctypes.c_uint64),
                ]

            stat = _MemoryStatusEx()
            stat.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):  # type: ignore[attr-defined]
                return MemoryInfoMB(
                    total_mb=int(stat.ullTotalPhys // (1024 * 1024)),
                    available_mb=int(stat.ullAvailPhys // (1024 * 1024)),
                )
        else:
            meminfo = Path("/proc/meminfo")
            if meminfo.is_file():
                kv: dict[str, int] = {}
                for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                    parts = line.split()
                    if len(parts) >= 2 and parts[1].isdigit():
                        kv[parts[0].rstrip(":")] = int(parts[1]) // 1024
                if "MemTotal" in kv:
                    avail = kv.get("MemAvailable", kv.get("MemFree", kv["MemTotal"] // 2))
                    return MemoryInfoMB(total_mb=kv["MemTotal"], available_mb=avail)
    except Exception:
        return None
    return None


def _default_user_build_config_paths(
    project_dir: Path | None = None,
    engine_root: Path | None = None,
) -> list[Path]:
    """Return UBT's standard XmlConfig search locations in priority order."""
    paths: list[Path] = []
    if os.name == "nt":
        for env_key in ("APPDATA", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if base:
                paths.append(Path(base) / "Unreal Engine" / "UnrealBuildTool" / "BuildConfiguration.xml")
        home = Path.home()
        paths.append(home / "Documents" / "Unreal Engine" / "UnrealBuildTool" / "BuildConfiguration.xml")
    else:
        xdg = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        paths.append(xdg / "Unreal Engine" / "UnrealBuildTool" / "BuildConfiguration.xml")
        paths.append(Path.home() / ".config" / "Unreal Engine" / "UnrealBuildTool" / "BuildConfiguration.xml")

    if engine_root is not None:
        paths.append(engine_root / "Engine" / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml")
    if project_dir is not None:
        paths.append(project_dir / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml")
    return paths


def read_user_max_parallel_actions(
    config_paths: Sequence[Path] | None = None,
    project_dir: Path | None = None,
    engine_root: Path | None = None,
) -> int | None:
    """Read `<MaxParallelActions>` from user/project BuildConfiguration.xml files if configured."""
    candidates = list(config_paths) if config_paths is not None else _default_user_build_config_paths(project_dir, engine_root)
    effective: int | None = None
    for cfg in candidates:
        if not cfg.is_file():
            continue
        try:
            root = ET.fromstring(cfg.read_text(encoding="utf-8", errors="ignore"))
        except ET.ParseError:
            continue
        for elem in root.iter():
            tag = elem.tag.split("}", 1)[-1]
            if tag == "MaxParallelActions" and elem.text and elem.text.strip().isdigit():
                val = int(elem.text.strip())
                if val > 0:
                    effective = val
    return effective


def _sync_file(src: Path, dst: Path) -> None:
    """Copy `src` to `dst` whenever missing or modified (prevents stale copies with --keep-slots)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        s_stat = src.stat()
        d_stat = dst.stat()
        if s_stat.st_size == d_stat.st_size and s_stat.st_mtime_ns == d_stat.st_mtime_ns:
            return
    shutil.copy2(src, dst)


def link_directory(link_path: Path, target_path: Path) -> None:
    """Create a zero-copy directory link (NTFS Junction on Windows, symlink on POSIX)."""
    if link_path.exists() or link_path.is_symlink():
        return
    if os.name == "nt":
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_path)],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    else:
        os.symlink(target_path, link_path, target_is_directory=True)


def cleanup_slot(slot_dir: Path, strict: bool = False) -> list[str]:
    """Safely remove a slot directory without deleting inside linked targets.

    Returns a list of error/warning messages if any files remained locked; raises OSError if `strict=True`.
    """
    if not slot_dir.exists() and not slot_dir.is_symlink():
        return []

    errors: list[str] = []
    if os.name == "nt":
        # Windows rmdir /s /q removes junction reparse points directly without traversing target trees.
        proc = subprocess.run(
            ["cmd", "/c", "rmdir", "/s", "/q", str(slot_dir)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if proc.returncode != 0 or slot_dir.exists():
            detail = (proc.stderr or "").strip() or f"rmdir exited with code {proc.returncode}"
            errors.append(f"Failed to fully remove slot {slot_dir}: {detail}")
    else:
        def _on_err(_func: object, path: str, exc_info: object) -> None:
            errors.append(f"Failed to remove {path}: {exc_info}")

        shutil.rmtree(slot_dir, onerror=_on_err)
        if slot_dir.exists() and not errors:
            errors.append(f"Slot directory still exists after cleanup: {slot_dir}")

    if errors:
        for msg in errors:
            warnings.warn(msg, RuntimeWarning, stacklevel=2)
        if strict:
            raise OSError("; ".join(errors))
    return errors


def _seed_env_xml(env_xml: Path) -> Path:
    env_xml.parent.mkdir(parents=True, exist_ok=True)
    if not env_xml.exists() or env_xml.read_text(encoding="utf-8", errors="ignore") != EMPTY_ENV_XML:
        env_xml.write_text(EMPTY_ENV_XML, encoding="utf-8")
    return env_xml


def ensure_clean_env_build_config(local_appdata: Path | None = None) -> Path | None:
    """Pre-seed UnrealBuildTool.Env.BuildConfiguration.xml in canonical empty state."""
    base = local_appdata
    if base is None:
        raw = os.environ.get("LOCALAPPDATA")
        if not raw:
            return None
        base = Path(raw)

    env_xml = base / "UnrealEngine" / "Intermediate" / "Build" / "UnrealBuildTool.Env.BuildConfiguration.xml"
    return _seed_env_xml(env_xml)


def write_build_configuration(
    project_dir: Path,
    uba_port: int,
    uba_root: Path,
    max_parallel_actions: int,
    include_uba: bool = True,
) -> Path:
    """Write per-project Saved/UnrealBuildTool/BuildConfiguration.xml with CPU caps (and UBA on UE >= 5.4)."""
    cfg_dir = project_dir / "Saved" / "UnrealBuildTool"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "BuildConfiguration.xml"
    uba_block = ""
    if include_uba:
        uba_block = (
            "  <UnrealBuildAccelerator>\n"
            f"    <Port>{uba_port}</Port>\n"
            f"    <RootDir>{uba_root}</RootDir>\n"
            "  </UnrealBuildAccelerator>\n"
        )
    xml = (
        '<?xml version="1.0" encoding="utf-8" ?>\n'
        '<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration">\n'
        "  <BuildConfiguration>\n"
        f"    <MaxParallelActions>{max_parallel_actions}</MaxParallelActions>\n"
        "  </BuildConfiguration>\n"
        f"{uba_block}"
        "</Configuration>\n"
    )
    cfg_path.write_text(xml, encoding="utf-8")
    return cfg_path


@contextlib.contextmanager
def preserve_build_configuration(
    project_dir: Path,
    uba_port: int,
    uba_root: Path,
    max_parallel_actions: int,
    include_uba: bool = True,
) -> Iterator[Path]:
    """Temporarily apply BuildConfiguration.xml and restore the user's prior state on exit."""
    cfg_path = project_dir / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml"
    had_file = cfg_path.is_file()
    backup_bytes = cfg_path.read_bytes() if had_file else None
    try:
        yield write_build_configuration(
            project_dir,
            uba_port,
            uba_root,
            max_parallel_actions,
            include_uba=include_uba,
        )
    finally:
        if had_file and backup_bytes is not None:
            cfg_path.parent.mkdir(parents=True, exist_ok=True)
            cfg_path.write_bytes(backup_bytes)
        elif not had_file and cfg_path.exists():
            cfg_path.unlink(missing_ok=True)


def _mirror_program_tool(src_tool: Path, dst_tool: Path) -> None:
    """Isolate Saved/Intermediate inside a Programs tool folder while syncing files and linking static dirs."""
    dst_tool.mkdir(parents=True, exist_ok=True)
    if src_tool.is_dir():
        for item in src_tool.iterdir():
            low = item.name.lower()
            dst = dst_tool / item.name
            if low in {"saved", "intermediate", "logs"}:
                dst.mkdir(parents=True, exist_ok=True)
            elif item.is_dir():
                link_directory(dst, item)
            else:
                _sync_file(item, dst)


def create_engine_slot(
    slot_dir: Path,
    engine_root: Path,
    allow_source_build: bool = False,
) -> Path:
    """Provision a zero-copy Virtual Engine Slot pointing to `engine_root`.

    Refuses non-installed source builds unless `allow_source_build=True`.
    Refreshes any copied files automatically when reusing an existing `--keep-slots` folder.
    """
    info = validate_engine_safety(engine_root, allow_source_build=allow_source_build)
    src_engine = engine_root / "Engine"

    slot_dir.mkdir(parents=True, exist_ok=True)

    skip_root = {"engine", ".git", ".vs"}
    for item in engine_root.iterdir():
        if item.name.lower() in skip_root:
            continue
        dst = slot_dir / item.name
        if item.is_dir():
            link_directory(dst, item)
        else:
            _sync_file(item, dst)

    dst_engine = slot_dir / "Engine"
    dst_engine.mkdir(parents=True, exist_ok=True)

    overlay_dirs = {"saved", "intermediate", "programs"}
    for item in src_engine.iterdir():
        dst = dst_engine / item.name
        if item.name.lower() in overlay_dirs:
            continue
        if item.is_dir():
            link_directory(dst, item)
        else:
            _sync_file(item, dst)

    (dst_engine / "Saved" / "UnrealBuildTool").mkdir(parents=True, exist_ok=True)

    src_inter = src_engine / "Intermediate"
    dst_inter = dst_engine / "Intermediate"
    dst_inter.mkdir(parents=True, exist_ok=True)

    isolated_inter = {"ubtruns", "turnkey"}
    isolated_build_subdirs = {"buildrules", "buildrulesprojects"} if info.is_source_build else set()

    if src_inter.exists():
        for item in src_inter.iterdir():
            low = item.name.lower()
            dst = dst_inter / item.name
            if low in isolated_inter:
                dst.mkdir(parents=True, exist_ok=True)
                continue
            if low == "scriptmodules" and info.is_source_build and item.is_dir():
                shutil.copytree(item, dst, dirs_exist_ok=True)
                continue
            if low == "build":
                dst.mkdir(parents=True, exist_ok=True)
                for sub in item.iterdir():
                    sub_dst = dst / sub.name
                    if sub.is_dir():
                        if sub.name.lower() in isolated_build_subdirs:
                            sub_dst.mkdir(parents=True, exist_ok=True)
                        else:
                            link_directory(sub_dst, sub)
                    elif not sub.name.endswith((".xml", ".bin")):
                        _sync_file(sub, sub_dst)
                continue
            if item.is_dir():
                link_directory(dst, item)
            else:
                _sync_file(item, dst)

    (dst_inter / "UbtRuns").mkdir(parents=True, exist_ok=True)
    (dst_inter / "Turnkey").mkdir(parents=True, exist_ok=True)
    if info.is_source_build:
        _seed_env_xml(dst_inter / "Build" / "UnrealBuildTool.Env.BuildConfiguration.xml")

    src_programs = src_engine / "Programs"
    dst_programs = dst_engine / "Programs"
    dst_programs.mkdir(parents=True, exist_ok=True)
    mirrored_programs = {"automationtool", "unrealbuildtool"}
    if src_programs.exists():
        for item in src_programs.iterdir():
            low = item.name.lower()
            dst = dst_programs / item.name
            if low in mirrored_programs:
                _mirror_program_tool(item, dst)
                continue
            if low == "saved":
                dst.mkdir(parents=True, exist_ok=True)
                continue
            if item.is_dir():
                link_directory(dst, item)
            else:
                _sync_file(item, dst)
    (dst_programs / "AutomationTool" / "Saved" / "Logs").mkdir(parents=True, exist_ok=True)
    return slot_dir


def create_project_slot(slot_project_dir: Path, source_project_dir: Path) -> Path:
    """Create/refresh a zero-copy project shadow linking Content/Source/Config and isolating Saved/Intermediate/Binaries."""
    if not source_project_dir.is_dir():
        raise FileNotFoundError(f"Project directory not found: {source_project_dir}")

    slot_project_dir.mkdir(parents=True, exist_ok=True)
    isolated = {"saved", "intermediate", "binaries", "deriveddatacache", ".vs", ".git"}
    for item in source_project_dir.iterdir():
        low = item.name.lower()
        dst = slot_project_dir / item.name
        if low in isolated:
            continue
        if item.is_dir():
            link_directory(dst, item)
        else:
            # Always sync .uproject and root files so `--keep-slots` never builds stale project settings.
            _sync_file(item, dst)

    for folder in ("Saved", "Intermediate", "Binaries"):
        (slot_project_dir / folder).mkdir(parents=True, exist_ok=True)
    return slot_project_dir
