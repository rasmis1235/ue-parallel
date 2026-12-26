# Changelog

## 0.1.0 - 2026-12-26

- Initial release of `ue-parallel` zero-dependency CLI and Python library.
- Zero-copy NTFS directory junction / POSIX symlink Virtual Engine Slots avoiding UBT/UAT `GlobalSingleInstanceMutex` collisions without duplicating the ~60 GB engine.
- Zero-copy Project Shadow Overlays allowing simultaneous multi-target builds (such as Android Client APK + Win64/Linux Dedicated Server) on the same `.uproject`.
- Automatic per-slot UBA ports, UAT log isolation, `Env.BuildConfiguration.xml` contention guard, and laptop CPU core partitioning (`MaxParallelActions`).
