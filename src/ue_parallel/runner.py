"""Parallel job orchestration, CPU/RAM budgeting, and safety controls for UE builds."""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import sys
import time
import warnings
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .overlay import (
    EngineInfo,
    MemoryInfoMB,
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    ensure_clean_env_build_config,
    get_memory_info_mb,
    preserve_build_configuration,
    read_user_max_parallel_actions,
    validate_engine_safety,
    write_build_configuration,
)

BASE_UBA_PORT = 13460
DEFAULT_JOB_TIMEOUT_SEC = 3600.0
MB_PER_COMPILE_ACTION = 2048
OS_HEADROOM_MB = 4096


@dataclass
class BuildJob:
    name: str
    args: list[str]
    project_file: Path | None = None
    isolate_project: bool = False
    kind: str = "uat"  # "uat" | "ubt" | "editor" | "custom"
    timeout_sec: float | None = DEFAULT_JOB_TIMEOUT_SEC
    extra_env: dict[str, str] = field(default_factory=dict)


@dataclass
class JobResult:
    name: str
    slot_index: int
    exit_code: int
    duration_sec: float
    log_file: Path
    command: list[str]
    uba_port: int
    max_parallel_actions: int
    slot_engine_dir: Path
    slot_project_dir: Path | None = None
    timed_out: bool = False
    cleanup_errors: list[str] = field(default_factory=list)


def compute_cpu_budget(
    concurrent_jobs: int,
    total_cores: int | None = None,
    explicit_per_slot: int | None = None,
    user_max_actions: int | None = None,
    available_ram_mb: int | None = None,
    total_ram_mb: int | None = None,
) -> int:
    """Partition CPU cores AND physical memory across concurrent builds while honoring user limits."""
    if explicit_per_slot is not None and explicit_per_slot > 0:
        return explicit_per_slot

    cores = total_cores or (os.cpu_count() or 4)
    effective_cores = min(cores, user_max_actions) if (user_max_actions and user_max_actions > 0) else cores
    workers = max(1, concurrent_jobs)
    cpu_cap = max(1, effective_cores // workers)

    # Also enforce RAM headroom (~2 GB per compile action + 4 GB OS headroom).
    avail_mb = available_ram_mb
    tot_mb = total_ram_mb
    if avail_mb is None or tot_mb is None:
        mem: MemoryInfoMB | None = get_memory_info_mb()
        if mem is not None:
            if avail_mb is None:
                avail_mb = mem.available_mb
            if tot_mb is None:
                tot_mb = mem.total_mb

    if avail_mb is not None and tot_mb is not None:
        usable_mb = max(MB_PER_COMPILE_ACTION, avail_mb - OS_HEADROOM_MB)
        per_slot_mb = usable_mb // workers
        ram_cap = max(1, per_slot_mb // MB_PER_COMPILE_ACTION)
        return max(1, min(cpu_cap, ram_cap))

    return max(1, cpu_cap)


def _find_bundled_dotnet(engine_root: Path) -> Path | None:
    dotnet_root = engine_root / "Engine" / "Binaries" / "ThirdParty" / "DotNet"
    if not dotnet_root.is_dir():
        return None
    exe_name = "dotnet.exe" if os.name == "nt" else "dotnet"
    candidates = sorted(dotnet_root.rglob(exe_name), reverse=True)
    return candidates[0] if candidates else None


def _find_prebuilt_ubt_dll(engine_root: Path, info: EngineInfo) -> Path | None:
    if info.is_ue4:
        exe = engine_root / "Engine" / "Binaries" / "DotNET" / "UnrealBuildTool.exe"
        return exe if exe.is_file() else None
    dll = engine_root / "Engine" / "Binaries" / "DotNET" / "UnrealBuildTool" / "UnrealBuildTool.dll"
    return dll if dll.is_file() else None


def _find_prebuilt_uat_binary(engine_root: Path, info: EngineInfo) -> Path | None:
    if info.is_ue4:
        exe = engine_root / "Engine" / "Binaries" / "DotNET" / "AutomationTool.exe"
        return exe if exe.is_file() else None
    dll = engine_root / "Engine" / "Binaries" / "DotNET" / "AutomationTool" / "AutomationTool.dll"
    return dll if dll.is_file() else None


def _resolve_launcher(slot_engine_root: Path, kind: str, info: EngineInfo) -> tuple[list[str], Path | None]:
    is_win = os.name == "nt"
    if kind == "uat":
        rel = Path("Engine/Build/BatchFiles/RunUAT.bat") if is_win else Path("Engine/Build/BatchFiles/RunUAT.sh")
        return [str(slot_engine_root / rel)], None

    if kind == "ubt":
        if info.is_source_build and not info.is_ue4:
            slot_ubt_dll = slot_engine_root / "Engine" / "Binaries" / "DotNET" / "UnrealBuildTool" / "UnrealBuildTool.dll"
            dotnet_bin = _find_bundled_dotnet(slot_engine_root) or (
                Path(shutil.which("dotnet")) if shutil.which("dotnet") else None
            )
            if slot_ubt_dll.is_file() and dotnet_bin is not None:
                return [str(dotnet_bin), str(slot_ubt_dll)], slot_engine_root / "Engine" / "Source"

        if is_win:
            return [str(slot_engine_root / "Engine/Build/BatchFiles/Build.bat")], None

        for rel in (
            Path("Engine/Build/BatchFiles/RunUBT.sh"),
            Path(f"Engine/Build/BatchFiles/{'Mac' if sys.platform == 'darwin' else 'Linux'}/Build.sh"),
            Path("Engine/Build/BatchFiles/Build.sh"),
        ):
            cand = slot_engine_root / rel
            if cand.exists():
                return [str(cand)], None
        fallback = Path("Engine/Build/BatchFiles/Mac/Build.sh") if sys.platform == "darwin" else Path("Engine/Build/BatchFiles/RunUBT.sh")
        return [str(slot_engine_root / fallback)], None

    if kind == "editor":
        editor_name = "UE4Editor-Cmd" if info.is_ue4 else "UnrealEditor-Cmd"
        if is_win:
            return [str(slot_engine_root / "Engine/Binaries/Win64" / f"{editor_name}.exe")], None
        plat_dir = "Mac" if sys.platform == "darwin" else "Linux"
        return [str(slot_engine_root / "Engine/Binaries" / plat_dir / editor_name)], None

    return [], None


def prewarm_source_tools(engine_root: Path, jobs: Sequence[BuildJob], info: EngineInfo) -> None:
    """Compile missing UBT/UAT tools once sequentially on Source Builds before parallel slots launch."""
    if not info.is_source_build:
        return

    needs_ubt = any(j.kind in ("ubt", "uat") for j in jobs)
    needs_uat = any(j.kind == "uat" for j in jobs)
    env = os.environ.copy()

    if needs_ubt and _find_prebuilt_ubt_dll(engine_root, info) is None:
        csproj = engine_root / "Engine" / "Source" / "Programs" / "UnrealBuildTool" / "UnrealBuildTool.csproj"
        dotnet_bin = _find_bundled_dotnet(engine_root) or (
            Path(shutil.which("dotnet")) if shutil.which("dotnet") else None
        )
        if not info.is_ue4 and csproj.is_file() and dotnet_bin is not None:
            subprocess.run(
                [str(dotnet_bin), "build", str(csproj), "-c", "Development", "-v", "quiet"],
                cwd=str(csproj.parent),
                env=env,
                check=False,
            )
            subprocess.run(
                [
                    str(dotnet_bin),
                    "publish",
                    str(csproj),
                    "-c",
                    "Development",
                    "--no-build",
                    "--output",
                    str(engine_root / "Engine" / "Binaries" / "DotNET" / "UnrealBuildTool"),
                    "-v",
                    "quiet",
                ],
                cwd=str(csproj.parent),
                env=env,
                check=False,
            )

    if needs_uat and _find_prebuilt_uat_binary(engine_root, info) is None:
        uat_script = (
            engine_root / "Engine" / "Build" / "BatchFiles" / ("RunUAT.bat" if os.name == "nt" else "RunUAT.sh")
        )
        if uat_script.is_file():
            subprocess.run([str(uat_script), "-Help"], env=env, check=False)


def _norm_path_key(p: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p))))


def _rewrite_project_args(args: Sequence[str], orig_uproject: Path, shadow_uproject: Path) -> list[str]:
    """Safely rewrite any case/slash/relative variant of `orig_uproject` inside `args` to `shadow_uproject`."""
    orig_key = _norm_path_key(orig_uproject)
    rewritten: list[str] = []
    replaced = False

    for a in args:
        low = a.lower()
        if low.startswith("-project="):
            raw_val = a.split("=", 1)[1].strip('"').strip("'")
            if _norm_path_key(Path(raw_val)) == orig_key:
                rewritten.append(f"-project={shadow_uproject}")
                replaced = True
            else:
                rewritten.append(a)
        elif low.endswith(".uproject") and _norm_path_key(Path(a.strip('"').strip("'"))) == orig_key:
            rewritten.append(str(shadow_uproject))
            replaced = True
        else:
            rewritten.append(a)

    # Fallback check: fail if a raw unrewritten .uproject argument still points to the real project.
    for tok in rewritten:
        low = tok.lower()
        if ".uproject" in low:
            val = tok.split("=", 1)[1] if "=" in tok else tok
            val_clean = val.strip('"').strip("'")
            if _norm_path_key(Path(val_clean)) == orig_key:
                raise ValueError(f"Failed to isolate project argument cleanly: {tok}")

    if not replaced and any("-project=" in a.lower() or a.lower().endswith(".uproject") for a in args):
        # Caller specified a different .uproject in args than job.project_file: fail closed rather than silently running unisolated.
        raise ValueError(
            f"Project isolation enabled for {orig_uproject}, but arguments referenced a different .uproject: {args}"
        )

    return rewritten


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except Exception:
            proc.kill()


def _execute_with_timeout(
    cmd: list[str],
    cwd: Path | None,
    env: dict[str, str],
    stdout_log: Path,
    timeout_sec: float | None,
) -> tuple[int, float, bool]:
    t0 = time.monotonic()
    timed_out = False
    kwargs: dict[str, object] = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True

    with open(stdout_log, "w", encoding="utf-8") as fh:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=fh,
            stderr=subprocess.STDOUT,
            text=True,
            **kwargs,  # type: ignore[arg-type]
        )
        try:
            rc = proc.wait(timeout=timeout_sec)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc)
            proc.wait()
            fh.write(f"\n[ue-parallel] ERROR: Job timed out after {timeout_sec}s and process tree was terminated.\n")
            rc = 124

    elapsed = round(time.monotonic() - t0, 2)
    return rc, elapsed, timed_out


def _run_one_job(
    job: BuildJob,
    slot_idx: int,
    engine_root: Path,
    info: EngineInfo,
    slots_root: Path,
    max_actions: int,
    allow_source_build: bool,
    dry_run: bool,
) -> JobResult:
    slot_dir = slots_root / f"slot_{slot_idx}_{job.name}"
    log_dir = slots_root / f"logs_{slot_idx}_{job.name}"
    uba_dir = slots_root / f"uba_{slot_idx}_{job.name}"
    uba_port = BASE_UBA_PORT + slot_idx
    stdout_log = log_dir / "stdout.log"

    slot_project_dir: Path | None = None
    args = list(job.args)

    if job.project_file is not None and job.isolate_project:
        slot_project_dir = slots_root / f"project_{slot_idx}_{job.name}"
        shadow_uproj = slot_project_dir / job.project_file.name
        args = _rewrite_project_args(args, job.project_file, shadow_uproj)

    launcher_prefix, launcher_cwd = _resolve_launcher(slot_dir, job.kind, info)

    if info.is_source_build:
        lower_args = [a.lower() for a in args]
        if job.kind == "uat" and not any(x in lower_args for x in ("-nocompileuat", "-nocompile", "-compile")):
            args.append("-nocompileuat" if not info.is_ue4 else "-nocompile")
        elif job.kind == "ubt" and launcher_prefix and launcher_prefix[0].endswith("RunUBT.sh"):
            if "-skipubtbuild" not in lower_args:
                args.append("-SkipUBTBuild")

    if info.supports_uba:
        if job.kind == "ubt" and not any("-ubaport=" in a.lower() for a in args):
            args.extend([f"-UBAPort={uba_port}", f"-UBARootDir={uba_dir}", f"-MaxParallelActions={max_actions}"])
        elif (
            job.kind == "uat"
            and args
            and args[0].lower() == "buildcookrun"
            and not any("-ubtargs=" in a.lower() for a in args)
        ):
            args.append(f"-UbtArgs=-UBAPort={uba_port} -MaxParallelActions={max_actions}")

    cmd = launcher_prefix + args

    if dry_run:
        return JobResult(
            name=job.name,
            slot_index=slot_idx,
            exit_code=0,
            duration_sec=0.0,
            log_file=stdout_log,
            command=cmd,
            uba_port=uba_port,
            max_parallel_actions=max_actions,
            slot_engine_dir=slot_dir,
            slot_project_dir=slot_project_dir,
        )

    create_engine_slot(slot_dir, engine_root, allow_source_build=allow_source_build)
    log_dir.mkdir(parents=True, exist_ok=True)
    uba_dir.mkdir(parents=True, exist_ok=True)

    # Re-resolve launcher after slot creation (e.g. bundled dotnet/dll paths now exist in slot_dir).
    launcher_prefix, launcher_cwd = _resolve_launcher(slot_dir, job.kind, info)
    cmd = launcher_prefix + args

    env = os.environ.copy()
    for k in list(env.keys()):
        if k.lower().startswith("unrealbuildtool_"):
            del env[k]
    env["uebp_LogFolder"] = str(log_dir)
    env["uebp_FinalLogFolder"] = str(log_dir)
    env["uebp_EngineSavedFolder"] = str(slot_dir / "Engine" / "Programs" / "AutomationTool" / "Saved")
    if info.is_source_build:
        env["ForcePrecompiledUAT"] = "1"
    env.update(job.extra_env)

    timeout = None if (job.timeout_sec is not None and job.timeout_sec <= 0) else job.timeout_sec

    if job.project_file is not None:
        proj_dir = job.project_file.parent
        if job.isolate_project and slot_project_dir is not None:
            create_project_slot(slot_project_dir, proj_dir)
            write_build_configuration(
                slot_project_dir,
                uba_port,
                uba_dir,
                max_actions,
                include_uba=info.supports_uba,
            )
            rc, elapsed, timed_out = _execute_with_timeout(cmd, launcher_cwd, env, stdout_log, timeout)
        else:
            with preserve_build_configuration(
                proj_dir,
                uba_port,
                uba_dir,
                max_actions,
                include_uba=info.supports_uba,
            ):
                rc, elapsed, timed_out = _execute_with_timeout(cmd, launcher_cwd, env, stdout_log, timeout)
    else:
        rc, elapsed, timed_out = _execute_with_timeout(cmd, launcher_cwd, env, stdout_log, timeout)

    return JobResult(
        name=job.name,
        slot_index=slot_idx,
        exit_code=rc,
        duration_sec=elapsed,
        log_file=stdout_log,
        command=cmd,
        uba_port=uba_port,
        max_parallel_actions=max_actions,
        slot_engine_dir=slot_dir,
        slot_project_dir=slot_project_dir,
        timed_out=timed_out,
    )


def run_parallel_jobs(
    engine_root: Path,
    jobs: Sequence[BuildJob],
    work_dir: Path,
    max_workers: int | None = None,
    max_actions_per_slot: int | None = None,
    keep_slots: bool = False,
    allow_source_build: bool = False,
    strict_cleanup: bool = False,
    dry_run: bool = False,
) -> list[JobResult]:
    """Execute multiple UE4/UE5 builds concurrently via zero-copy virtual engine slots."""
    if not jobs:
        return []

    info = validate_engine_safety(engine_root, allow_source_build=allow_source_build)
    if info.is_source_build:
        warnings.warn(
            f"Running with --allow-source-build on {engine_root}; ensure Engine/Binaries are already built.",
            RuntimeWarning,
            stacklevel=2,
        )

    # Guard against concurrent jobs writing to the same non-isolated project directory.
    non_isolated_seen: set[str] = set()
    for j in jobs:
        if j.project_file is not None and not j.isolate_project:
            key = _norm_path_key(j.project_file.parent)
            if key in non_isolated_seen:
                raise ValueError(
                    f"Multiple jobs target the same project directory without isolate_project=True: {j.project_file.parent}"
                )
            non_isolated_seen.add(key)

    worker_count = max(1, min(len(jobs), max_workers or len(jobs)))

    # Determine lowest user-configured MaxParallelActions across engine and target projects.
    user_caps: list[int] = []
    eng_cap = read_user_max_parallel_actions(engine_root=engine_root)
    if eng_cap is not None:
        user_caps.append(eng_cap)
    for j in jobs:
        if j.project_file is not None:
            proj_cap = read_user_max_parallel_actions(project_dir=j.project_file.parent, engine_root=engine_root)
            if proj_cap is not None:
                user_caps.append(proj_cap)
    user_cap = min(user_caps) if user_caps else None

    mem = get_memory_info_mb()
    if mem is not None and not dry_run and (mem.available_mb // worker_count) < 4096:
        warnings.warn(
            f"Low available RAM ({mem.available_mb} MB) for {worker_count} parallel UE builds; throttling compile actions.",
            RuntimeWarning,
            stacklevel=2,
        )

    actions_per_slot = compute_cpu_budget(
        worker_count,
        explicit_per_slot=max_actions_per_slot,
        user_max_actions=user_cap,
        available_ram_mb=mem.available_mb if mem else None,
        total_ram_mb=mem.total_mb if mem else None,
    )

    if not dry_run:
        work_dir.mkdir(parents=True, exist_ok=True)
        ensure_clean_env_build_config()
        prewarm_source_tools(engine_root, jobs, info)

    results: list[JobResult] = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(
                _run_one_job,
                job,
                idx,
                engine_root,
                info,
                work_dir,
                actions_per_slot,
                allow_source_build,
                dry_run,
            ): idx
            for idx, job in enumerate(jobs)
        }
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda r: r.slot_index)

    if not dry_run and not keep_slots:
        for r in results:
            errs = cleanup_slot(r.slot_engine_dir, strict=strict_cleanup)
            if r.slot_project_dir is not None:
                errs.extend(cleanup_slot(r.slot_project_dir, strict=strict_cleanup))
            r.cleanup_errors = errs

    return results


def parse_job_spec(raw: str) -> BuildJob:
    """Parse `--job name=RunUAT_args...` or `--job RunUAT_args...` into a BuildJob."""
    if "=" in raw and not raw.lstrip().startswith("-"):
        name, rest = raw.split("=", 1)
    else:
        name, rest = "job", raw
    tokens = shlex.split(rest, posix=(os.name != "nt"))
    cleaned: list[str] = []
    for tok in tokens:
        t = tok.strip('"') if os.name == "nt" else tok
        if os.name == "nt" and "=" in t:
            k, v = t.split("=", 1)
            v_clean = v.strip('"')
            t = f"{k}={v_clean}"
        cleaned.append(t)
    uproject: Path | None = None
    for tok in cleaned:
        low = tok.lower()
        if low.startswith("-project="):
            uproject = Path(tok.split("=", 1)[1].strip('"'))
            break
    return BuildJob(name=name.strip(), args=cleaned, project_file=uproject, isolate_project=uproject is not None)
