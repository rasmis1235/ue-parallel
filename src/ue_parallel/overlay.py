"""Zero-copy filesystem overlays for Unreal Engine 5 and UE projects."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

EMPTY_ENV_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration" />'
)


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


def cleanup_slot(slot_dir: Path) -> None:
    """Safely remove a slot directory without deleting inside linked targets."""
    if not slot_dir.exists() and not slot_dir.is_symlink():
        return
    if os.name == "nt":
        # Windows rmdir /s /q removes junction reparse points directly without traversing target trees.
        subprocess.run(["cmd", "/c", "rmdir", "/s", "/q", str(slot_dir)], check=False)
    else:
        shutil.rmtree(slot_dir, ignore_errors=True)


def ensure_clean_env_build_config(local_appdata: Path | None = None) -> Path | None:
    """Pre-seed UnrealBuildTool.Env.BuildConfiguration.xml in canonical empty state.

    When multiple UBT processes start simultaneously on an Installed Build, UBT calls
    WriteFileIfChanged on %LOCALAPPDATA%/UnrealEngine/Intermediate/Build/UnrealBuildTool.Env.BuildConfiguration.xml.
    Keeping the file present with identical empty XML and scrubbing UnrealBuildTool_* env vars
    prevents exclusive-write sharing violations across concurrent slots.
    """
    base = local_appdata
    if base is None:
        raw = os.environ.get("LOCALAPPDATA")
        if not raw:
            return None
        base = Path(raw)

    env_xml = base / "UnrealEngine" / "Intermediate" / "Build" / "UnrealBuildTool.Env.BuildConfiguration.xml"
    env_xml.parent.mkdir(parents=True, exist_ok=True)
    if not env_xml.exists() or env_xml.read_text(encoding="utf-8", errors="ignore") != EMPTY_ENV_XML:
        env_xml.write_text(EMPTY_ENV_XML, encoding="utf-8")
    return env_xml


def write_build_configuration(
    project_dir: Path,
    uba_port: int,
    uba_root: Path,
    max_parallel_actions: int,
) -> Path:
    """Write per-project Saved/UnrealBuildTool/BuildConfiguration.xml with isolated UBA and CPU caps."""
    cfg_dir = project_dir / "Saved" / "UnrealBuildTool"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "BuildConfiguration.xml"
    xml = (
        '<?xml version="1.0" encoding="utf-8" ?>\n'
        '<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration">\n'
        "  <BuildConfiguration>\n"
        f"    <MaxParallelActions>{max_parallel_actions}</MaxParallelActions>\n"
        "  </BuildConfiguration>\n"
        "  <UnrealBuildAccelerator>\n"
        f"    <Port>{uba_port}</Port>\n"
        f"    <RootDir>{uba_root}</RootDir>\n"
        "  </UnrealBuildAccelerator>\n"
        "</Configuration>\n"
    )
    cfg_path.write_text(xml, encoding="utf-8")
    return cfg_path


def create_engine_slot(slot_dir: Path, engine_root: Path) -> Path:
    """Provision a zero-copy Virtual Engine Slot pointing to `engine_root`.

    Each slot gets a distinct root path so Unreal's GlobalSingleInstanceMutex hashes
    (UBT, UAT, XmlConfig, RulesCompiler) are unique per worker while sharing read-only binaries/content.
    """
    src_engine = engine_root / "Engine"
    if not src_engine.is_dir():
        raise FileNotFoundError(f"Expected Engine directory under {engine_root}")

    slot_dir.mkdir(parents=True, exist_ok=True)
    for item in engine_root.iterdir():
        if item.name.lower() == "engine":
            continue
        dst = slot_dir / item.name
        if item.is_dir():
            link_directory(dst, item)
        elif not dst.exists():
            shutil.copy2(item, dst)

    dst_engine = slot_dir / "Engine"
    dst_engine.mkdir(parents=True, exist_ok=True)

    overlay_dirs = {"saved", "intermediate", "programs"}
    for item in src_engine.iterdir():
        dst = dst_engine / item.name
        if item.name.lower() in overlay_dirs:
            continue
        if item.is_dir():
            link_directory(dst, item)
        elif not dst.exists():
            shutil.copy2(item, dst)

    (dst_engine / "Saved" / "UnrealBuildTool").mkdir(parents=True, exist_ok=True)

    src_inter = src_engine / "Intermediate"
    dst_inter = dst_engine / "Intermediate"
    dst_inter.mkdir(parents=True, exist_ok=True)
    if src_inter.exists():
        for item in src_inter.iterdir():
            low = item.name.lower()
            dst = dst_inter / item.name
            if low == "ubtruns":
                dst.mkdir(parents=True, exist_ok=True)
                continue
            if low == "build":
                dst.mkdir(parents=True, exist_ok=True)
                for sub in item.iterdir():
                    sub_dst = dst / sub.name
                    if sub.is_dir():
                        link_directory(sub_dst, sub)
                    elif not sub.name.endswith((".xml", ".bin")) and not sub_dst.exists():
                        shutil.copy2(sub, sub_dst)
                continue
            if item.is_dir():
                link_directory(dst, item)
            elif not dst.exists():
                shutil.copy2(item, dst)
    (dst_inter / "UbtRuns").mkdir(parents=True, exist_ok=True)

    src_programs = src_engine / "Programs"
    dst_programs = dst_engine / "Programs"
    dst_programs.mkdir(parents=True, exist_ok=True)
    if src_programs.exists():
        for item in src_programs.iterdir():
            if item.name.lower() == "automationtool":
                continue
            dst = dst_programs / item.name
            if item.is_dir():
                link_directory(dst, item)
            elif not dst.exists():
                shutil.copy2(item, dst)
    (dst_programs / "AutomationTool" / "Saved" / "Logs").mkdir(parents=True, exist_ok=True)
    return slot_dir


def create_project_slot(slot_project_dir: Path, source_project_dir: Path) -> Path:
    """Create a zero-copy project shadow linking Content/Source/Config/Plugins and isolating Saved/Intermediate/Binaries."""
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
        elif not dst.exists():
            shutil.copy2(item, dst)

    for folder in ("Saved", "Intermediate", "Binaries"):
        (slot_project_dir / folder).mkdir(parents=True, exist_ok=True)
    return slot_project_dir
