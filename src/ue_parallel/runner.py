"""Parallel job orchestration and CPU budgeting for Unreal Engine builds."""

from __future__ import annotations

import os
import shlex
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

from .overlay import (
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    ensure_clean_env_build_config,
    write_build_configuration,
)

BASE_UBA_PORT = 13460


@dataclass
class BuildJob:
    name: str
    args: list[str]
    project_file: Path | None = None
    isolate_project: bool = False
    kind: str = "uat"  # "uat" | "ubt" | "editor" | "custom"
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


def compute_cpu_budget(
    concurrent_jobs: int,
    total_cores: int | None = None,
    explicit_per_slot: int | None = None,
) -> int:
    """Partition logical CPU cores across simultaneous jobs so a single laptop avoids OOM/thrash."""
    if explicit_per_slot is not None and explicit_per_slot > 0:
        return explicit_per_slot
    cores = total_cores or (os.cpu_count() or 4)
    workers = max(1, concurrent_jobs)
    return max(2, cores // workers)


def _resolve_launcher(slot_engine_root: Path, kind: str) -> str:
    is_win = os.name == "nt"
    if kind == "uat":
        rel = Path("Engine/Build/BatchFiles/RunUAT.bat") if is_win else Path("Engine/Build/BatchFiles/RunUAT.sh")
    elif kind == "ubt":
        rel = Path("Engine/Build/BatchFiles/Build.bat") if is_win else Path("Engine/Build/BatchFiles/Build.sh")
    elif kind == "editor":
        rel = Path("Engine/Binaries/Win64/UnrealEditor-Cmd.exe") if is_win else Path("Engine/Binaries/Linux/UnrealEditor-Cmd")
    else:
        return ""
    return str(slot_engine_root / rel)


def _rewrite_project_args(args: Sequence[str], orig_uproject: Path, shadow_uproject: Path) -> list[str]:
    orig_str = str(orig_uproject)
    rewritten: list[str] = []
    for a in args:
        if orig_str in a:
            rewritten.append(a.replace(orig_str, str(shadow_uproject)))
        else:
            rewritten.append(a)
    return rewritten


def _run_one_job(
    job: BuildJob,
    slot_idx: int,
    engine_root: Path,
    slots_root: Path,
    max_actions: int,
    dry_run: bool,
) -> JobResult:
    slot_dir = slots_root / f"slot_{slot_idx}_{job.name}"
    log_dir = slots_root / f"logs_{slot_idx}_{job.name}"
    uba_dir = slots_root / f"uba_{slot_idx}_{job.name}"
    uba_port = BASE_UBA_PORT + slot_idx
    stdout_log = log_dir / "stdout.log"

    slot_project_dir: Path | None = None
    args = list(job.args)

    if job.project_file is not None:
        proj_dir = job.project_file.parent
        if job.isolate_project:
            slot_project_dir = slots_root / f"project_{slot_idx}_{job.name}"
            shadow_uproj = slot_project_dir / job.project_file.name
            args = _rewrite_project_args(args, job.project_file, shadow_uproj)
            if not dry_run:
                create_project_slot(slot_project_dir, proj_dir)
                write_build_configuration(slot_project_dir, uba_port, uba_dir, max_actions)
        elif not dry_run:
            write_build_configuration(proj_dir, uba_port, uba_dir, max_actions)

    if not dry_run:
        create_engine_slot(slot_dir, engine_root)
        log_dir.mkdir(parents=True, exist_ok=True)
        uba_dir.mkdir(parents=True, exist_ok=True)

    launcher = _resolve_launcher(slot_dir, job.kind)
    if job.kind == "ubt" and not any("-ubaport=" in a.lower() for a in args):
        args.extend([f"-UBAPort={uba_port}", f"-UBARootDir={uba_dir}", f"-MaxParallelActions={max_actions}"])
    elif (
        job.kind == "uat"
        and args
        and args[0].lower() == "buildcookrun"
        and not any("-ubtargs=" in a.lower() for a in args)
    ):
        args.append(f"-UbtArgs=-UBAPort={uba_port} -MaxParallelActions={max_actions}")
    cmd = ([launcher] + args) if launcher else list(args)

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

    env = os.environ.copy()
    for k in list(env.keys()):
        if k.lower().startswith("unrealbuildtool_"):
            del env[k]
    env["uebp_LogFolder"] = str(log_dir)
    env["uebp_FinalLogFolder"] = str(log_dir)
    env["uebp_EngineSavedFolder"] = str(slot_dir / "Engine" / "Programs" / "AutomationTool" / "Saved")
    env.update(job.extra_env)

    t0 = time.monotonic()
    with open(stdout_log, "w", encoding="utf-8") as fh:
        proc = subprocess.run(cmd, env=env, stdout=fh, stderr=subprocess.STDOUT, check=False)
    elapsed = round(time.monotonic() - t0, 2)

    return JobResult(
        name=job.name,
        slot_index=slot_idx,
        exit_code=proc.returncode,
        duration_sec=elapsed,
        log_file=stdout_log,
        command=cmd,
        uba_port=uba_port,
        max_parallel_actions=max_actions,
        slot_engine_dir=slot_dir,
        slot_project_dir=slot_project_dir,
    )


def run_parallel_jobs(
    engine_root: Path,
    jobs: Sequence[BuildJob],
    work_dir: Path,
    max_workers: int | None = None,
    max_actions_per_slot: int | None = None,
    keep_slots: bool = False,
    dry_run: bool = False,
) -> list[JobResult]:
    """Execute multiple UE5 builds concurrently using zero-copy virtual engine slots."""
    if not jobs:
        return []

    worker_count = max(1, min(len(jobs), max_workers or len(jobs)))
    actions_per_slot = compute_cpu_budget(worker_count, explicit_per_slot=max_actions_per_slot)

    if not dry_run:
        work_dir.mkdir(parents=True, exist_ok=True)
        ensure_clean_env_build_config()

    results: list[JobResult] = []
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futures = {
            pool.submit(_run_one_job, job, idx, engine_root, work_dir, actions_per_slot, dry_run): idx
            for idx, job in enumerate(jobs)
        }
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda r: r.slot_index)

    if not dry_run and not keep_slots:
        for r in results:
            cleanup_slot(r.slot_engine_dir)
            if r.slot_project_dir is not None:
                cleanup_slot(r.slot_project_dir)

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
