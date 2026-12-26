# ue-parallel

Run **parallel Unreal Engine builds** (UE4 `4.x` and UE5 `5.0–5.8+`) across multiple projects OR multiple targets for the same project (for example **Android APK + Dedicated Server simultaneously**) on a **single laptop** sharing **one Installed UE installation** — with zero engine duplication.

[![PyPI version](https://img.shields.io/pypi/v/ue-parallel)](https://pypi.org/project/ue-parallel/)
[![Python versions](https://img.shields.io/pypi/pyversions/ue-parallel)](https://pypi.org/project/ue-parallel/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

## Why Unreal Engine blocks parallel builds

By default, Unreal Engine enforces single-instance locks on a single machine:

1. **UBT / UAT path-hashed global mutexes** (`GlobalSingleInstanceMutex`, `ProcessSingleton`): hashes the logical path of `UnrealBuildTool` / `AutomationTool` and the project/engine directories.
2. **Installed Build shared XML race** (`WritableEngineDirectory`): on Installed Builds (`InstalledBuild.txt`), `XmlConfig` writes `UnrealBuildTool.Env.BuildConfiguration.xml` under `%LOCALAPPDATA%\UnrealEngine\Intermediate\Build\`, causing sharing violations (`ExitCode=6`) when two builds start concurrently with `UnrealBuildTool_*` environment variables.
3. **Engine & Project writable intermediate/log collisions**: `Engine\Saved`, `Engine\Intermediate\UbtRuns`, `Engine\Intermediate\Turnkey`, UAT logs (`uebp_LogFolder`), and `<Project>\Intermediate` / `<Project>\Saved` lock or overwrite each other during parallel compiles.
4. **UBA port conflicts (UE 5.4+)**: Unreal Build Accelerator defaults to port `1345`.

## Safety & Resource Guarantees

- **Refuses Source Builds by Default:** If `Engine\Build\InstalledBuild.txt` is missing (a mutable Git/Perforce source engine where `Engine\Binaries` is writable), `ue-parallel` refuses to run with exit code `2` so concurrent slots cannot corrupt your real engine binaries. (Pass `--allow-source-build` only if you explicitly accept that responsibility on a prebuilt source engine with isolated targets.)
- **All Engine Versions (`4.x`, `5.0–5.3`, `5.4–5.8+`):** Reads `Engine/Build/Build.version` and gates UBA flags (`-UBAPort`, `<UnrealBuildAccelerator>`) strictly to UE `>= 5.4`, adapting UE4/UE5 launcher binaries and batch scripts automatically.
- **Canonical Project Isolation:** Rewrites `-project=...` and `.uproject` arguments regardless of path casing, forward/back slashes, or relative paths — failing loudly if isolation cannot be verified.
- **Preserves Your `BuildConfiguration.xml`:** When running with `isolate_project=false`, backs up and restores `<Project>\Saved\UnrealBuildTool\BuildConfiguration.xml` in `finally:` and deletes temporary configs if none existed prior.
- **RAM + User Thread Ceiling Budgeting:** Reads your own `<MaxParallelActions>` from UBT's `BuildConfiguration.xml` search paths AND checks free physical RAM (~2 GB per action + 4 GB OS headroom) before partitioning threads across slots.
- **Per-Job Timeouts (`--timeout`, default `3600s`):** Hung builds kill the process tree (`taskkill /F /T` / process-group `SIGKILL`) and return exit code `124`.
- **Fresh File Sync & Strict Cleanup Reporting:** `--keep-slots` refreshes modified `.uproject`/config files automatically, and locked slot files emit explicit cleanup warnings (or fail with `--strict-cleanup`).

## Installation

Zero runtime dependencies — pure Python stdlib (`>=3.10`):

```bash
pip install ue-parallel
# or with uv
uv tool install ue-parallel
```

## Quick Start

### 1. Build Android APK + Dedicated Server simultaneously for one project

```bash
ue-parallel multi-target \
  --engine "D:\UE\UE_5.8" \
  --project "D:\Projects\MyGame\MyGame.uproject" \
  --targets Android Win64Server \
  --config Development \
  --archive-dir "D:\Builds\MyGame"
```

Preview commands and slot allocation first without executing:

```bash
ue-parallel multi-target \
  --engine "D:\UE\UE_5.8" \
  --project "D:\Projects\MyGame\MyGame.uproject" \
  --targets Android Win64Server \
  --dry-run --json
```

### 2. Compile / package two different UE projects at the same time

Create `jobs.json`:

```json
{
  "jobs": [
    {
      "name": "ProjectAlpha",
      "kind": "uat",
      "project": "D:/Projects/Alpha/Alpha.uproject",
      "isolate_project": false,
      "args": [
        "BuildCookRun",
        "-project=D:/Projects/Alpha/Alpha.uproject",
        "-noP4",
        "-platform=Win64",
        "-clientconfig=Development",
        "-build",
        "-cook"
      ]
    },
    {
      "name": "ProjectBeta",
      "kind": "uat",
      "project": "D:/Projects/Beta/Beta.uproject",
      "isolate_project": false,
      "args": [
        "BuildCookRun",
        "-project=D:/Projects/Beta/Beta.uproject",
        "-noP4",
        "-platform=Android",
        "-clientconfig=Development",
        "-build",
        "-cook"
      ]
    }
  ]
}
```

Run them concurrently on one Installed Engine:

```bash
ue-parallel run --engine "D:\UE\UE_5.8" --config-file jobs.json
```

### 3. Persistent IDE / Unreal Editor multi-instance slots

```bash
ue-parallel slot create --engine "D:\UE\UE_5.8" --slot-dir "D:\UE\Slots\UE_5.8_Slot2"
# Clean up safely without touching D:\UE\UE_5.8:
ue-parallel slot clean --slot-dir "D:\UE\Slots\UE_5.8_Slot2"
```

## License

MIT
