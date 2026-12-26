# ue-parallel

Run **parallel Unreal Engine 5 builds** across multiple projects OR multiple targets for the same project (for example **Android APK + Dedicated Server simultaneously**) on a **single laptop** sharing **one UE installation** — with zero engine duplication.

[![PyPI version](https://img.shields.io/pypi/v/ue-parallel)](https://pypi.org/project/ue-parallel/)
[![Python versions](https://img.shields.io/pypi/pyversions/ue-parallel)](https://pypi.org/project/ue-parallel/)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

## Why Unreal Engine blocks parallel builds

By default, Unreal Engine 5 enforces several single-instance locks on a single machine:

1. **UBT / UAT path-hashed global mutexes** (`GlobalSingleInstanceMutex`, `ProcessSingleton`): hashes the logical path of `UnrealBuildTool.dll`, `AutomationTool.dll`, and the project/engine directories.
2. **Installed Build shared XML race** (`WritableEngineDirectory`): on Launcher/Installed Builds (`InstalledBuild.txt`), `XmlConfig` writes `UnrealBuildTool.Env.BuildConfiguration.xml` under `%LOCALAPPDATA%\UnrealEngine\Intermediate\Build\`, causing sharing violations (`ExitCode=6`) when two builds start concurrently with `UnrealBuildTool_*` environment variables.
3. **Engine & Project writable intermediate/log collisions**: `Engine\Saved`, `Engine\Intermediate\UbtRuns`, UAT logs (`uebp_LogFolder`), and `<Project>\Intermediate` / `<Project>\Saved` lock or overwrite each other during parallel compiles.
4. **UBA port conflicts**: Unreal Build Accelerator defaults to port `1345`.

## How `ue-parallel` solves it (Zero-Copy Virtual Engine Slots)

`ue-parallel` creates lightweight **Virtual Engine Slots** (using Windows NTFS Directory Junctions `mklink /J` or POSIX symlinks) in ~0.5–2 seconds with **0 bytes of duplicated engine binaries or assets**:

- Gives each concurrent job a distinct logical Engine root path (`slot_0_<name>`, `slot_1_<name>`, …) so UBT/UAT global mutex hashes never collide.
- Keeps read-only directories (`Binaries`, `Content`, `Config`, `Shaders`, `Source`, `Plugins`, prebuilt `ScriptModules` and `Intermediate\Build` subfolders) zero-copy linked while giving each slot private writable `Engine\Saved`, `Engine\Intermediate\UbtRuns`, `Engine\Programs\AutomationTool\Saved`, and unique `uebp_*` log folders.
- Scrubs `UnrealBuildTool_*` environment variables and pre-seeds canonical empty `UnrealBuildTool.Env.BuildConfiguration.xml` in `%LOCALAPPDATA%\UnrealEngine` to eliminate Installed Build XML write races.
- Isolates per-project writable `Intermediate` / `Saved` overlays (linking heavy `Content/` without copying) when building multiple targets for the same `.uproject`.
- Assigns isolated **UBA ports** (`13460 + slot_index`), isolated UBA caches, and automatically partitions `MaxParallelActions` across concurrent slots so your laptop does not OOM or thrash CPU.

> Empirically verified on Windows 11 with Installed **UE 5.8 (`D:\UE\UE_5.8`)**: two simultaneous `RunUAT BuildPlugin` builds against the same engine completed with `ExitCode=0 (Success)` on both slots concurrently.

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

### 2. Compile / package two different UE 5.8 projects at the same time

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

Run them concurrently on one UE 5.8 engine:

```bash
ue-parallel run --engine "D:\UE\UE_5.8" --config-file jobs.json
```

### 3. Persistent IDE / Unreal Editor multi-instance slots

Create a zero-copy virtual engine slot so you can open or compile a second UE 5.8 project while another UE 5.8 build is running:

```bash
ue-parallel slot create --engine "D:\UE\UE_5.8" --slot-dir "D:\UE\Slots\UE_5.8_Slot2"
# Clean up safely without touching D:\UE\UE_5.8:
ue-parallel slot clean --slot-dir "D:\UE\Slots\UE_5.8_Slot2"
```

## Safe Cleanup Guarantee

On Windows, removing junction-backed directories with naive recursive Python deletion can traverse links in edge cases. `ue-parallel cleanup_slot()` uses native `cmd /c rmdir /s /q` on Windows (and non-following symlink removal on POSIX), which unlinks directory junctions safely **without ever deleting files inside your source UE engine or project `Content/` folder**.

## License

MIT
