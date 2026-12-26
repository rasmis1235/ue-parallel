"""Unit and integration tests for ue-parallel."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ue_parallel.cli import main
from ue_parallel.overlay import (
    EMPTY_ENV_XML,
    cleanup_slot,
    create_engine_slot,
    create_project_slot,
    ensure_clean_env_build_config,
    write_build_configuration,
)
from ue_parallel.runner import BuildJob, compute_cpu_budget, parse_job_spec, run_parallel_jobs


def _make_fake_engine(root: Path) -> None:
    """Create a minimal Unreal Engine directory tree mimicking an Installed Build."""
    for sub in (
        "Binaries",
        "Build/BatchFiles",
        "Config",
        "Content",
        "DerivedDataCache",
        "Intermediate/ScriptModules",
        "Intermediate/Build/BuildRules",
        "Intermediate/Build/Win64",
        "Platforms",
        "Plugins",
        "Programs",
        "Saved/Logs",
        "Shaders",
        "Source",
    ):
        (root / "Engine" / sub).mkdir(parents=True, exist_ok=True)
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


class TestOverlay(unittest.TestCase):
    def test_engine_slot_create_and_safe_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            slot = base / "slots" / "slot_0"
            _make_fake_engine(engine)

            create_engine_slot(slot, engine)

            self.assertTrue((slot / "Engine" / "Binaries" / "sentinel.bin").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "TargetInfo.json").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "ScriptModules").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "Build" / "Win64").exists())
            self.assertTrue((slot / "Engine" / "Intermediate" / "UbtRuns").is_dir())
            self.assertTrue((slot / "Engine" / "Programs" / "AutomationTool" / "Saved").is_dir())
            self.assertTrue((slot / "zen-manifest.json").exists())

            # Writing inside isolated Engine\Saved must NOT touch original engine
            marker = slot / "Engine" / "Saved" / "slot_only.txt"
            marker.write_text("isolated", encoding="utf-8")
            self.assertFalse((engine / "Engine" / "Saved" / "slot_only.txt").exists())

            cleanup_slot(slot)
            self.assertFalse(slot.exists())
            # Critical: original engine files remain completely intact after cleanup
            self.assertEqual(
                (engine / "Engine" / "Binaries" / "sentinel.bin").read_text(encoding="utf-8"),
                "DO_NOT_DELETE",
            )

    def test_project_slot_isolates_saved_and_preserves_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            src_proj = base / "MyGame"
            uproj = _make_fake_project(src_proj)
            slot_proj = base / "slot_proj_android"

            create_project_slot(slot_proj, src_proj)

            self.assertTrue((slot_proj / uproj.name).exists())
            self.assertTrue((slot_proj / "Content" / "Hero.uasset").exists())
            self.assertTrue((slot_proj / "Saved").is_dir())
            self.assertTrue((slot_proj / "Intermediate").is_dir())

            (slot_proj / "Saved" / "android_temp.txt").write_text("1", encoding="utf-8")
            self.assertFalse((src_proj / "Saved" / "android_temp.txt").exists())

            cleanup_slot(slot_proj)
            self.assertFalse(slot_proj.exists())
            self.assertEqual((src_proj / "Content" / "Hero.uasset").read_text(encoding="utf-8"), "HERO_DATA")

    def test_ensure_clean_env_build_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            local_app = Path(tmp)
            out = ensure_clean_env_build_config(local_app)
            self.assertIsNotNone(out)
            assert out is not None
            self.assertTrue(out.exists())
            self.assertEqual(out.read_text(encoding="utf-8"), EMPTY_ENV_XML)

    def test_write_build_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "Proj"
            uba_root = Path(tmp) / "uba"
            cfg = write_build_configuration(proj, 13462, uba_root, 6)
            xml_text = cfg.read_text(encoding="utf-8")
            self.assertIn("<MaxParallelActions>6</MaxParallelActions>", xml_text)
            self.assertIn("<Port>13462</Port>", xml_text)
            self.assertIn(str(uba_root), xml_text)


class TestRunnerAndCLI(unittest.TestCase):
    def test_cpu_budget_partitioning(self) -> None:
        self.assertEqual(compute_cpu_budget(2, total_cores=16), 8)
        self.assertEqual(compute_cpu_budget(4, total_cores=8), 2)
        self.assertEqual(compute_cpu_budget(8, total_cores=8), 2)
        self.assertEqual(compute_cpu_budget(2, total_cores=16, explicit_per_slot=5), 5)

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
            _make_fake_engine(engine)
            uproj = _make_fake_project(proj_dir)

            from io import StringIO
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
            self.assertEqual(payload[0]["name"], "Android")
            self.assertEqual(payload[1]["name"], "Win64Server")
            self.assertEqual(payload[0]["uba_port"], 13460)
            self.assertEqual(payload[1]["uba_port"], 13461)
            cmd0 = " ".join(payload[0]["command"])
            cmd1 = " ".join(payload[1]["command"])
            self.assertIn("-platform=Android", cmd0)
            self.assertIn("-platform=Win64", cmd1)
            self.assertIn("-server", cmd1)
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
            _make_fake_engine(engine)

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
            a_saved = (out_dir / "a.txt").read_text(encoding="utf-8")
            b_saved = (out_dir / "b.txt").read_text(encoding="utf-8")
            self.assertNotEqual(a_saved, b_saved)
            self.assertIn("slot_0_jobA", a_saved)
            self.assertIn("slot_1_jobB", b_saved)
            # Slots automatically cleaned after completion
            self.assertFalse((work / "slot_0_jobA").exists())
            self.assertFalse((work / "slot_1_jobB").exists())

    def test_cli_run_config_file_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            engine = base / "UE_5.8"
            _make_fake_engine(engine)
            proj_a = _make_fake_project(base / "Alpha", "Alpha")
            proj_b = _make_fake_project(base / "Beta", "Beta")
            cfg = base / "jobs.json"
            cfg.write_text(
                json.dumps(
                    {
                        "jobs": [
                            {
                                "name": "Alpha",
                                "kind": "uat",
                                "project": str(proj_a),
                                "isolate_project": False,
                                "args": ["BuildCookRun", f"-project={proj_a}", "-platform=Win64"],
                            },
                            {
                                "name": "Beta",
                                "kind": "ubt",
                                "project": str(proj_b),
                                "isolate_project": False,
                                "args": ["BetaEditor", "Win64", "Development", str(proj_b)],
                            },
                        ]
                    }
                ),
                encoding="utf-8",
            )
            from io import StringIO
            buf = StringIO()
            with mock.patch("sys.stdout", buf):
                rc = main([
                    "run",
                    "--engine", str(engine),
                    "--config-file", str(cfg),
                    "--work-dir", str(base / "work"),
                    "--dry-run",
                    "--json",
                ])

            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(len(payload), 2)
            self.assertIn("-UbtArgs=-UBAPort=13460", " ".join(payload[0]["command"]))
            self.assertIn("-UBAPort=13461", " ".join(payload[1]["command"]))


if __name__ == "__main__":
    unittest.main()
