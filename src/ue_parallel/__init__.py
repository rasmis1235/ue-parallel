"""Parallel Unreal Engine 5 builds on a single shared engine installation."""

from .overlay import (
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    ensure_clean_env_build_config,
    write_build_configuration,
)
from .runner import BuildJob, JobResult, compute_cpu_budget, run_parallel_jobs

__all__ = [
    "BuildJob",
    "JobResult",
    "cleanup_slot",
    "compute_cpu_budget",
    "create_engine_slot",
    "create_project_slot",
    "ensure_clean_env_build_config",
    "run_parallel_jobs",
    "write_build_configuration",
]
