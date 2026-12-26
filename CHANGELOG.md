# Changelog

## 0.1.0 - 2026-12-26

- Initial release of `ue-parallel` zero-dependency CLI and Python library.
- Zero-copy NTFS directory junction / POSIX symlink Virtual Engine Slots avoiding UBT/UAT `GlobalSingleInstanceMutex` collisions without duplicating the ~60 GB engine.
- Zero-copy Project Shadow Overlays allowing simultaneous multi-target builds (such as Android Client APK + Win64/Linux Dedicated Server) on the same `.uproject`.
- Safety & engine compatibility hardening across UE4 (`4.x`) and UE5 (`5.0-5.8+`): refuses non-installed Source Builds by default (`InstalledBuild.txt` guard, `--allow-source-build` opt-in), version-gates UBA options to `>= 5.4`, normalizes path case/slashes for guaranteed project isolation, backs up and restores `Saved/UnrealBuildTool/BuildConfiguration.xml`, respects user `<MaxParallelActions>` settings + physical RAM limits, enforces `--timeout` process-tree kills, refreshes modified files on `--keep-slots`, and reports locked-slot cleanup errors.
