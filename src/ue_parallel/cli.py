"""CLI entry point for ue-parallel."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .overlay import SourceBuildError, cleanup_slot, create_engine_slot
from .runner import DEFAULT_JOB_TIMEOUT_SEC, BuildJob, run_parallel_jobs


def _build_multi_target_jobs(
    uproject: Path,
    targets: list[str],
    config: str,
    archive_dir: Path | None,
    timeout_sec: float | None,
) -> list[BuildJob]:
    jobs: list[BuildJob] = []
    out_root = archive_dir or (uproject.parent / "Builds")
    for raw_target in targets:
        lower = raw_target.lower()
        archive = out_root / raw_target
        if "server" in lower:
            platform = "Linux" if "linux" in lower else "Win64"
            args = [
                "BuildCookRun",
                f"-project={uproject}",
                "-noP4",
                f"-platform={platform}",
                f"-serverconfig={config}",
                "-server",
                "-noclient",
                "-build",
                "-cook",
                "-stage",
                "-pak",
                "-archive",
                f"-archivedirectory={archive}",
            ]
        elif "android" in lower:
            args = [
                "BuildCookRun",
                f"-project={uproject}",
                "-noP4",
                "-platform=Android",
                f"-clientconfig={config}",
                "-cook",
                "-build",
                "-stage",
                "-pak",
                "-archive",
                f"-archivedirectory={archive}",
            ]
        else:
            args = [
                "BuildCookRun",
                f"-project={uproject}",
                "-noP4",
                f"-platform={raw_target}",
                f"-clientconfig={config}",
                "-cook",
                "-build",
                "-stage",
                "-pak",
                "-archive",
                f"-archivedirectory={archive}",
            ]
        jobs.append(
            BuildJob(
                name=raw_target,
                args=args,
                project_file=uproject,
                isolate_project=True,
                kind="uat",
                timeout_sec=timeout_sec,
            )
        )
    return jobs


def _parse_job_config(path: Path, default_timeout_sec: float | None) -> list[BuildJob]:
    data = json.loads(path.read_text(encoding="utf-8"))
    jobs: list[BuildJob] = []
    for entry in data.get("jobs", []):
        proj = Path(entry["project"]) if entry.get("project") else None
        jobs.append(
            BuildJob(
                name=entry["name"],
                args=list(entry["args"]),
                project_file=proj,
                isolate_project=bool(entry.get("isolate_project", proj is not None)),
                kind=entry.get("kind", "uat"),
                timeout_sec=entry.get("timeout_sec", default_timeout_sec),
            )
        )
    return jobs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ue-parallel",
        description="Run parallel Unreal Engine 4/5 builds on a single machine using zero-copy virtual engine slots.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # multi-target
    mt = sub.add_parser("multi-target", help="Build Android APK + Server (or other targets) simultaneously for one .uproject")
    mt.add_argument("--engine", required=True, type=Path, help="Path to UE root (e.g. D:\\UE\\UE_5.8)")
    mt.add_argument("--project", required=True, type=Path, help="Path to .uproject file")
    mt.add_argument("--targets", nargs="+", required=True, help="Targets e.g. Android Win64Server LinuxServer")
    mt.add_argument("--config", default="Development", help="Build configuration (default: Development)")
    mt.add_argument("--archive-dir", type=Path, default=None, help="Output folder for packaged builds")
    mt.add_argument("--work-dir", type=Path, default=Path("./.ue-parallel-work"), help="Scratch slot root")
    mt.add_argument("--max-actions", type=int, default=None, help="MaxParallelActions per worker slot")
    mt.add_argument("--timeout", type=float, default=DEFAULT_JOB_TIMEOUT_SEC, help="Per-job timeout in seconds (0 = unlimited, default 3600)")
    mt.add_argument("--keep-slots", action="store_true", help="Keep slot overlay directories after completion")
    mt.add_argument("--allow-source-build", action="store_true", help="Opt in for non-installed source engine builds (dangerous if targets compile engine binaries)")
    mt.add_argument("--strict-cleanup", action="store_true", help="Fail if any slot cleanup encounters locked files")
    mt.add_argument("--dry-run", action="store_true", help="Print slot layout and commands without executing")
    mt.add_argument("--json", action="store_true", help="Emit JSON output")

    # run
    rn = sub.add_parser("run", help="Run multiple projects or UAT/UBT jobs in parallel on the same engine")
    rn.add_argument("--engine", required=True, type=Path, help="Path to UE root (e.g. D:\\UE\\UE_5.8)")
    rn.add_argument("--config-file", required=True, type=Path, help="JSON file defining parallel build jobs")
    rn.add_argument("--work-dir", type=Path, default=Path("./.ue-parallel-work"), help="Scratch slot root")
    rn.add_argument("--max-workers", type=int, default=None, help="Max concurrent builds")
    rn.add_argument("--max-actions", type=int, default=None, help="MaxParallelActions per worker slot")
    rn.add_argument("--timeout", type=float, default=DEFAULT_JOB_TIMEOUT_SEC, help="Per-job timeout in seconds (0 = unlimited, default 3600)")
    rn.add_argument("--keep-slots", action="store_true", help="Keep slot directories after completion")
    rn.add_argument("--allow-source-build", action="store_true", help="Opt in for non-installed source engine builds")
    rn.add_argument("--strict-cleanup", action="store_true", help="Fail if any slot cleanup encounters locked files")
    rn.add_argument("--dry-run", action="store_true", help="Print slot layout and commands without executing")
    rn.add_argument("--json", action="store_true", help="Emit JSON output")

    # slot create/clean
    sl = sub.add_parser("slot", help="Create or remove a persistent zero-copy Virtual Engine Slot")
    sl.add_argument("action", choices=["create", "clean"])
    sl.add_argument("--engine", type=Path, help="Path to UE root (required for create)")
    sl.add_argument("--slot-dir", required=True, type=Path, help="Destination directory for the virtual engine slot")
    sl.add_argument("--allow-source-build", action="store_true", help="Opt in for non-installed source engine builds")
    sl.add_argument("--strict-cleanup", action="store_true", help="Fail if slot cleanup hits locked files")

    args = parser.parse_args(argv)

    try:
        if args.command == "slot":
            if args.action == "create":
                if not args.engine:
                    parser.error("--engine is required for 'slot create'")
                create_engine_slot(
                    args.slot_dir.resolve(),
                    args.engine.resolve(),
                    allow_source_build=args.allow_source_build,
                )
                print(f"Created zero-copy UE slot at {args.slot_dir.resolve()}")
            else:
                errs = cleanup_slot(args.slot_dir.resolve(), strict=args.strict_cleanup)
                if errs:
                    for e in errs:
                        print(f"WARNING: {e}", file=sys.stderr)
                    return 1
                print(f"Removed UE slot at {args.slot_dir.resolve()}")
            return 0

        timeout_val = None if args.timeout <= 0 else args.timeout
        if args.command == "multi-target":
            jobs = _build_multi_target_jobs(args.project.resolve(), args.targets, args.config, args.archive_dir, timeout_val)
            results = run_parallel_jobs(
                engine_root=args.engine.resolve(),
                jobs=jobs,
                work_dir=args.work_dir.resolve(),
                max_actions_per_slot=args.max_actions,
                keep_slots=args.keep_slots,
                allow_source_build=args.allow_source_build,
                strict_cleanup=args.strict_cleanup,
                dry_run=args.dry_run,
            )
        else:
            jobs = _parse_job_config(args.config_file.resolve(), timeout_val)
            results = run_parallel_jobs(
                engine_root=args.engine.resolve(),
                jobs=jobs,
                work_dir=args.work_dir.resolve(),
                max_workers=args.max_workers,
                max_actions_per_slot=args.max_actions,
                keep_slots=args.keep_slots,
                allow_source_build=args.allow_source_build,
                strict_cleanup=args.strict_cleanup,
                dry_run=args.dry_run,
            )
    except SourceBuildError as err:
        print(f"ERROR: {err}", file=sys.stderr)
        return 2

    if args.json:
        payload = [
            {
                "name": r.name,
                "slot": r.slot_index,
                "exit_code": r.exit_code,
                "duration_sec": r.duration_sec,
                "timed_out": r.timed_out,
                "uba_port": r.uba_port,
                "max_parallel_actions": r.max_parallel_actions,
                "log_file": str(r.log_file),
                "command": r.command,
                "cleanup_errors": r.cleanup_errors,
            }
            for r in results
        ]
        print(json.dumps(payload, indent=2))
    else:
        for r in results:
            status_extra = " [TIMEOUT]" if r.timed_out else ""
            print(
                f"[slot {r.slot_index}: {r.name}] exit={r.exit_code}{status_extra} time={r.duration_sec}s "
                f"uba_port={r.uba_port} max_actions={r.max_parallel_actions} cmd={' '.join(r.command)}"
            )
            for err in r.cleanup_errors:
                print(f"  cleanup warning: {err}", file=sys.stderr)

    return 0 if all(r.exit_code == 0 for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
