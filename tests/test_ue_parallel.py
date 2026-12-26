"""Unit and integration tests for ue-parallel."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
import warnings
from io import StringIO
from pathlib import Path
from unittest import mock

from ue_parallel.cli import main
from ue_parallel.overlay import (
    EMPTY_ENV_XML,
    SourceBuildError,
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    detect_engine_info,
    ensure_clean_env_build_config,
    preserve_build_configuration,
    read_user_max_parallel_actions,
    write_build_configuration,
)
from ue_parallel.runner import BuildJob, compute_cpu_budget, parse_job_spec, run_parallel_jobs


def _make_fake_engine(
    root: Path,
    installed: bool = True,
    major: int = 5,
    minor: int = 8,
    patch: int = 0,
) -> None:
    """Create a minimal Unreal Engine tree (UE4/UE5, Installed or Source build)."""
    for sub in (
        "Binaries",
        "Build/BatchFiles",
        "Config",
        "Content",
        "DerivedDataCache",
        "Intermediate/ScriptModules",
        "Intermediate/Build/BuildRules",
        "Intermediate/Build/Win64",
        "Intermediate/Turnkey",
        "Platforms",
        "Plugins",
        "Programs/AutomationTool",
        "Saved/Logs",
        "Shaders",
        "Source/Programs/UnrealBuildTool",
    ):
        (root / "Engine" / sub).mkdir(parents=True, exist_ok=True)

    (root / "Engine" / "Build" / "Build.version").write_text(
        json.dumps({"MajorVersion": major, "MinorVersion": minor, "PatchVersion": patch}),
        encoding="utf-8",
    )
    if installed:
        (root / "Engine" / "Build" / "InstalledBuild.txt").write_text("", encoding="utf-8")

    (root / "Engine" / "Intermediate" / "TargetInfo.json").write_text("{}", encoding="utf-8")
    (root / "Engine" / "Binaries" / "sentinel.bin").write_text("DO_NOT_DELETE", encoding="utf-8")
    (root / "Engine" / "Build" / "BatchFiles" / "RunUAT.bat").write_text("@echo off\r\nexit /b 0\r\n", encoding="utf-8")
    (root / "Engine" / "Build" / "BatchFiles" / "RunUAT.sh").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (root / "Templates").mkdir(parents=True, exist_ok=True)
    (root / "zen-manifest.json").write_text("{}", encoding="utf-8")


def _make_fake_project(root: Path, name: str = "MyGame") -> Path:
    (root / "Content").mkdir(parents=True, exist_ok=True)
    (root / "Content" / "Hero.uasset").write_text("HERO_DATA", encoding="utf-8")
    (root / "Source").mkdir(parents=True, exist_ok=True)
    (root / "Config").mkdir(parents=True, exist_ok=True)
    (root / "Intermediate").mkdir(parents=True, exist_ok=True)
    (root / "Saved").mkdir(parents=True, exist_ok=True)
    uproj = root / f"{name}.uproject"
    uproj.write_text('{"FileVersion": 3}', encoding="utf-8")
    return uproj


class TestOverlayAndSafety(unittest.TestCase):
    def test_refuses_source_build_without_opt_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_Source"
            _make_fake_engine(engine, installed=False, major=5, minor=6)
            proj = _make_fake_project(base / "MyGame")

            with self.assertRaises(SourceBuildError):
                create_engine_slot(base / "slot_0", engine)

            buf = StringIO()
            with mock.patch("sys.stderr", buf):
                rc = main([
                    "multi-target",
                    "--engine", str(engine),
                    "--project", str(proj),
                    "--targets", "Android", "Win64Server",
                    "--dry-run",
                ])
            self.assertEqual(rc, 2)
            self.assertIn("InstalledBuild.txt is missing", buf.getvalue())

    def test_source_build_opt_in_isolates_turnkey_rules_and_script_modules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_Source"
            _make_fake_engine(engine, installed=False, major=5, minor=5)
            (engine / "Engine" / "Intermediate" / "Build" / "BuildRules" / "UE5Rules.dll").write_text("x", encoding="utf-8")
            (engine / "Engine" / "Intermediate" / "ScriptModules" / "Scripts.json").write_text("{}", encoding="utf-8")
            (engine / "Engine" / "Intermediate" / "Turnkey" / "PostTurnkeyVariables.bat").write_text("rem", encoding="utf-8")

            slot = base / "slot_0"
            create_engine_slot(slot, engine, allow_source_build=True)

            # BuildRules, Turnkey, and ScriptModules must be independent folders, not junctions sharing writes
            self.assertTrue((slot / "Engine" / "Intermediate" / "Build" / "BuildRules").is_dir())
            self.assertFalse((slot / "Engine" / "Intermediate" / "Build" / "BuildRules" / "UE5Rules.dll").exists())
            self.assertFalse((slot / "Engine" / "Intermediate" / "Turnkey" / "PostTurnkeyVariables.bat").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "ScriptModules" / "Scripts.json").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "Build" / "UnrealBuildTool.Env.BuildConfiguration.xml").exists())
            cleanup_slot(slot)

    def test_engine_slot_create_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            slot = base / "slots" / "slot_0"
            _make_fake_engine(engine, installed=True)

            create_engine_slot(slot, engine)

            self.assertTrue((slot / "Engine" / "Binaries" / "sentinel.bin").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "TargetInfo.json").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "ScriptModules").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "Build" / "Win64").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "UbtRuns").is_dir())
            self.assertTrue((slot / "Engine" / "Intermediate" / "Turnkey").is_dir())
            self.assertTrue((slot / "Engine" / "Programs" / "AutomationTool" / "Saved").is_dir())

            (slot / "Engine" / "Saved" / "slot_only.txt").write_text("isolated", encoding="utf-8")
            self.assertFalse((engine / "Engine" / "Saved" / "slot_only.txt").exists())

            errs = cleanup_slot(slot)
            self.assertEqual(errs, [])
            self.assertFalse(slot.exists())
            self.assertEqual(
                (engine / "Engine" / "Binaries" / "sentinel.bin").read_text(encoding="utf-8"),
                "DO_NOT_DELETE",
            )

    def test_cleanup_reports_locked_slot_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            slot = Path(tmp) / "locked_slot"
            slot.mkdir()
            if os.name == "nt":
                fake_proc = mock.Mock(returncode=5, stderr="Access is denied.")
                with mock.patch("ue_parallel.overlay.subprocess.run", return_value=fake_proc):
                    with warnings.catch_warnings(record=True) as caught:
                        warnings.simplefilter("always")
                        errs = cleanup_slot(slot, strict=False)
                    self.assertTrue(errs)
                    self.assertTrue(any("Failed to fully remove slot" in str(w.message) for w in caught))
                    with warnings.catch_warnings(record=True):
                        warnings.simplefilter("always")
                        with self.assertRaises(OSError):
                            cleanup_slot(slot, strict=True)
            else:
                def _fail_rmtree(_path: Path, onerror: object = None) -> None:
                    assert callable(onerror)
                    onerror(os.unlink, str(slot), (PermissionError, PermissionError("locked"), None))

                with mock.patch("ue_parallel.overlay.shutil.rmtree", side_effect=_fail_rmtree):
                    with warnings.catch_warnings(record=True):
                        warnings.simplefilter("always")
                        errs = cleanup_slot(slot, strict=False)
                    self.assertTrue(errs)

    def test_project_slot_refreshes_modified_uproject_when_reused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_proj = base / "MyGame"
            uproj = _make_fake_project(src_proj)
            slot_proj = base / "slot_proj"

            create_project_slot(slot_proj, src_proj)
            self.assertIn('"FileVersion": 3', (slot_proj / uproj.name).read_text(encoding="utf-8"))

            # Simulate user editing .uproject before next `--keep-slots` build
            uproj.write_text('{"FileVersion": 3, "Plugins": ["NewPlugin"]}', encoding="utf-8")
            create_project_slot(slot_proj, src_proj)
            self.assertIn("NewPlugin", (slot_proj / uproj.name).read_text(encoding="utf-8"))
            cleanup_slot(slot_proj)

    def test_preserve_build_configuration_restores_original_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "Proj"
            cfg_file = proj / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml"
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            original = "<Configuration><BuildConfiguration><MaxParallelActions>8</MaxParallelActions></BuildConfiguration></Configuration>"
            cfg_file.write_text(original, encoding="utf-8")

            with preserve_build_configuration(proj, 13460, Path(tmp) / "uba", 4, include_uba=True):
                self.assertIn("<MaxParallelActions>4</MaxParallelActions>", cfg_file.read_text(encoding="utf-8"))

            self.assertEqual(cfg_file.read_text(encoding="utf-8"), original)

            # And if there was no original file, temporary file must be removed afterward
            proj2 = Path(tmp) / "ProjClean"
            proj2.mkdir()
            with preserve_build_configuration(proj2, 13460, Path(tmp) / "uba", 4):
                self.assertTrue((proj2 / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml").exists())
            self.assertFalse((proj2 / "Saved" / "UnrealBuildTool" / "BuildConfiguration.xml").exists())

    def test_ensure_clean_env_build_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = ensure_clean_env_build_config(Path(tmp))
            assert out is not None
            self.assertEqual(out.read_text(encoding="utf-8"), EMPTY_ENV_XML)

    def test_write_build_configuration_version_gating(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "Proj"
            uba_root = Path(tmp) / "uba"
            cfg_58 = write_build_configuration(proj, 13462, uba_root, 6, include_uba=True)
            self.assertIn("<UnrealBuildAccelerator>", cfg_58.read_text(encoding="utf-8"))

            cfg_427 = write_build_configuration(proj, 13462, uba_root, 6, include_uba=False)
            text_427 = cfg_427.read_text(encoding="utf-8")
            self.assertIn("<MaxParallelActions>6</MaxParallelActions>", text_427)
            self.assertNotIn("<UnrealBuildAccelerator>", text_427)


class TestRunnerAndBudgets(unittest.TestCase):
    def test_budget_honors_user_thread_limit_and_memory(self) -> None:
        # User limit 8 on 12-core machine, generous RAM -> 1 build gets 8 (not 12!), 2 builds get 4.
        self.assertEqual(
            compute_cpu_budget(1, total_cores=12, user_max_actions=8, available_ram_mb=40000, total_ram_mb=65536),
            8,
        )
        self.assertEqual(
            compute_cpu_budget(2, total_cores=12, user_max_actions=8, available_ram_mb=40000, total_ram_mb=65536),
            4,
        )
        # 32 GB laptop with ~18 GB free across 2 builds: (18000 - 4096) / 2 = 6952 MB -> 6952 // 2048 = 3 actions/slot
        self.assertEqual(
            compute_cpu_budget(2, total_cores=16, user_max_actions=None, available_ram_mb=18000, total_ram_mb=32768),
            3,
        )

    def test_read_user_max_parallel_actions_from_xml(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            xml = Path(tmp) / "BuildConfiguration.xml"
            xml.write_text(
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<Configuration xmlns="https://www.unrealengine.com/BuildConfiguration">\n'
                "  <BuildConfiguration><MaxParallelActions>8</MaxParallelActions></BuildConfiguration>\n"
                "</Configuration>",
                encoding="utf-8",
            )
            self.assertEqual(read_user_max_parallel_actions(config_paths=[xml]), 8)

    def test_project_isolation_rewrites_case_and_forward_slashes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            _make_fake_engine(engine, installed=True, major=5, minor=8)
            proj_dir = base / "MyGame"
            uproj = _make_fake_project(proj_dir)

            # Pass opposite slashes / case compared to resolved uproj
            slashed_alt = str(uproj).replace("\\", "/")
            if os.name == "nt":
                slashed_alt = slashed_alt.lower()

            job = BuildJob(
                name="Android",
                args=["BuildCookRun", f"-project={slashed_alt}", "-platform=Android"],
                project_file=uproj,
                isolate_project=True,
                kind="uat",
            )
            results = run_parallel_jobs(engine, [job], base / "work", dry_run=True)
            cmd = " ".join(results[0].command)
            self.assertIn("project_0_Android", cmd)
            self.assertNotIn(f"-project={slashed_alt}", cmd)

            # If args reference a different .uproject, isolation must fail loudly rather than run unisolated
            bad_job = BuildJob(
                name="Mismatch",
                args=["BuildCookRun", f"-project={base / 'OtherGame' / 'Other.uproject'}"],
                project_file=uproj,
                isolate_project=True,
                kind="uat",
            )
            with self.assertRaises(ValueError):
                run_parallel_jobs(engine, [bad_job], base / "work", dry_run=True)

    def test_ue4_and_ue52_omit_uba_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ue4 = base / "UE_4.27"
            _make_fake_engine(ue4, installed=True, major=4, minor=27)
            uproj = _make_fake_project(base / "Game4")
            self.assertTrue(detect_engine_info(ue4).is_ue4)
            self.assertFalse(detect_engine_info(ue4).supports_uba)

            res4 = run_parallel_jobs(
                ue4,
                [BuildJob(name="Android", args=["BuildCookRun", f"-project={uproj}"], project_file=uproj, isolate_project=True)],
                base / "w4",
                dry_run=True,
            )
            self.assertNotIn("UBAPort", " ".join(res4[0].command))

            ue52 = base / "UE_5.2"
            _make_fake_engine(ue52, installed=True, major=5, minor=2)
            res52 = run_parallel_jobs(
                ue52,
                [BuildJob(name="Android", args=["BuildCookRun", f"-project={uproj}"], project_file=uproj, isolate_project=True)],
                base / "w52",
                dry_run=True,
            )
            self.assertNotIn("UBAPort", " ".join(res52[0].command))

    def test_job_timeout_kills_hanging_process_and_reports_124(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            _make_fake_engine(engine, installed=True)
            hang_job = BuildJob(
                name="HungJob",
                kind="custom",
                args=[sys.executable, "-c", "import time; time.sleep(30)"],
                timeout_sec=0.3,
            )
            with mock.patch("ue_parallel.runner.ensure_clean_env_build_config"):
                results = run_parallel_jobs(engine, [hang_job], base / "work")

            self.assertTrue(results[0].timed_out)
            self.assertEqual(results[0].exit_code, 124)
            self.assertIn("timed out", results[0].log_file.read_text(encoding="utf-8"))

    def test_parse_job_spec(self) -> None:
        job = parse_job_spec('Android=BuildCookRun -project="D:/P/Game.uproject" -platform=Android')
        self.assertEqual(job.name, "Android")
        self.assertEqual(job.project_file, Path("D:/P/Game.uproject"))
        self.assertTrue(job.isolate_project)
        self.assertIn("-platform=Android", job.args)

    def test_cli_multi_target_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            proj_dir = base / "MyGame"
            _make_fake_engine(engine, installed=True, major=5, minor=8)
            uproj = _make_fake_project(proj_dir)

            buf = StringIO()
            with mock.patch("sys.stdout", buf):
                rc = main([
                    "multi-target",
                    "--engine", str(engine),
                    "--project", str(uproj),
                    "--targets", "Android", "Win64Server",
                    "--work-dir", str(base / "work"),
                    "--dry-run",
                    "--json",
                ])

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload), 2)
            self.assertEqual(payload[0]["uba_port"], 13460)
            self.assertEqual(payload[1]["uba_port"], 13461)
            cmd0 = " ".join(payload[0]["command"])
            cmd1 = " ".join(payload[1]["command"])
            self.assertIn("-UbtArgs=-UBAPort=13460", cmd0)
            self.assertIn("-UbtArgs=-UBAPort=13461", cmd1)
            self.assertIn("project_0_Android", cmd0)
            self.assertIn("project_1_Win64Server", cmd1)

    def test_parallel_custom_jobs_execute_and_clean_slots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            work = base / "work"
            out_dir = base / "out"
            out_dir.mkdir(parents=True, exist_ok=True)
            _make_fake_engine(engine, installed=True)

            py = sys.executable
            script = (
                "import os, pathlib, sys; "
                "p = pathlib.Path(sys.argv[1]); "
                "assert 'UnrealBuildTool_Leak' not in os.environ; "
                "assert os.environ.get('uebp_LogFolder'); "
                "p.write_text(os.environ['uebp_EngineSavedFolder'], encoding='utf-8')"
            )
            jobs = [
                BuildJob(name="jobA", kind="custom", args=[py, "-c", script, str(out_dir / "a.txt")]),
                BuildJob(name="jobB", kind="custom", args=[py, "-c", script, str(out_dir / "b.txt")]),
            ]

            with mock.patch("ue_parallel.runner.ensure_clean_env_build_config") as mock_clean:
                with mock.patch.dict(os.environ, {"UnrealBuildTool_Leak": "1"}):
                    results = run_parallel_jobs(
                        engine_root=engine,
                        jobs=jobs,
                        work_dir=work,
                        max_workers=2,
                        keep_slots=False,
                    )
                mock_clean.assert_called_once()

            self.assertEqual([r.exit_code for r in results], [0, 0])
            self.assertEqual(results[0].cleanup_errors, [])
            self.assertFalse((work / "slot_0_jobA").exists())
            self.assertFalse((work / "slot_1_jobB").exists())


if __name__ == "__main__":
    unittest.main()
