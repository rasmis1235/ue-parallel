"""Parallel Unreal Engine (UE4 & UE5) builds on one shared engine installation."""

from .overlay import (
    EngineInfo,
    MemoryInfoMB,
    SourceBuildError,
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    detect_engine_info,
    ensure_clean_env_build_config,
    get_memory_info_mb,
    preserve_build_configuration,
    read_user_max_parallel_actions,
    validate_engine_safety,
    write_build_configuration,
)
from .runner import BuildJob, JobResult, compute_cpu_budget, prewarm_source_tools, run_parallel_jobs

__all__ = [
    "BuildJob",
    "EngineInfo",
    "JobResult",
    "MemoryInfoMB",
    "SourceBuildError",
    "cleanup_slot",
    "compute_cpu_budget",
    "create_engine_slot",
    "create_project_slot",
    "detect_engine_info",
    "ensure_clean_env_build_config",
    "get_memory_info_mb",
    "prewarm_source_tools",
    "preserve_build_configuration",
    "read_user_max_parallel_actions",
    "run_parallel_jobs",
    "validate_engine_safety",
    "write_build_configuration",
]
