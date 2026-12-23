import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import project_app


class BuildRetentionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.projects = self.root / "projects"
        self.projects.mkdir()
        patcher = mock.patch.object(project_app, "PROJECTS_ROOT", self.projects)
        patcher.start()
        self.addCleanup(patcher.stop)

        metadata = project_app.create_project("Retention test")
        self.project_id = metadata["id"]
        self.project_dir = self.projects / self.project_id
        self.builds = self.project_dir / "builds"
        self.builds.mkdir()
        (self.project_dir / "files" / "main.tex").write_text("Example source", encoding="utf-8")
        metadata["main"] = "main.tex"
        project_app.save_project(metadata)

        self.bin = self.root / "bin"
        self.bin.mkdir()
        engine = self.bin / "tectonic"
        engine.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "if os.environ.get('FAKE_TECTONIC_FAIL') == '1':\n"
            "    print('Compilation failed')\n"
            "    raise SystemExit(1)\n"
            "output = Path(sys.argv[sys.argv.index('--outdir') + 1])\n"
            "(output / (Path(sys.argv[-1]).stem + '.pdf')).write_bytes(b'compiled pdf')\n",
            encoding="utf-8",
        )
        engine.chmod(0o755)

    def add_build(self, number, status="success", finished_at=None):
        build_id = f"{number:016x}"
        build = self.builds / build_id
        (build / "source").mkdir(parents=True)
        (build / "source" / "main.tex").write_text(f"historical source {number}", encoding="utf-8")
        (build / "output").mkdir()
        (build / "output" / "main.pdf").write_bytes(f"pdf {number}".encode())
        result = {
            "id": build_id,
            "project_id": self.project_id,
            "status": status,
            "finished_at": finished_at or f"2001-01-01T00:00:{number:02d}+00:00",
            "pdf": "output/main.pdf",
        }
        (build / "result.json").write_text(json.dumps(result), encoding="utf-8")
        # Older builds deliberately have newer filesystem timestamps.
        os.utime(build, (2_000_000_000 - number, 2_000_000_000 - number))
        return build_id

    def set_preview(self, build_id):
        metadata = project_app.get_project(self.project_id)
        metadata["last_successful_compile"] = build_id
        metadata["last_compile"] = {"id": build_id, "status": "success"}
        project_app.save_project(metadata)

    def compile(self, fail=False):
        env = {"PATH": str(self.bin), "FAKE_TECTONIC_FAIL": "1" if fail else "0"}
        with mock.patch.dict(os.environ, env):
            queued = project_app.start_compile(self.project_id, "main.tex")
            with project_app.COMPILE_LOCKS[self.project_id]:
                pass
        return project_app.compile_result(self.project_id, queued["id"])

    def test_failed_compile_keeps_preview_three_latest_and_unfinished_records(self):
        preview = self.add_build(1)
        for number in range(2, 6):
            self.add_build(number, status="failed")
        running = self.add_build(6, status="running")
        queued = self.add_build(7, status="queued")
        corrupt = self.add_build(8)
        (self.builds / corrupt / "result.json").write_text("{", encoding="utf-8")
        external = self.root / "external"
        external.mkdir()
        (external / "important.tex").write_text("important", encoding="utf-8")
        symlink = self.builds / "0000000000000009"
        symlink.symlink_to(external, target_is_directory=True)
        self.set_preview(preview)

        result = self.compile(fail=True)

        self.assertEqual(result["status"], "failed")
        self.assertEqual(
            {entry.name for entry in self.builds.iterdir()},
            {preview, f"{4:016x}", f"{5:016x}", running, queued, corrupt, symlink.name, result["id"]},
        )
        self.assertEqual((external / "important.tex").read_text(), "important")
        preview_result = project_app.compile_result(self.project_id, preview)
        self.assertEqual(project_app.compiled_pdf_path(self.project_id, preview, preview_result).read_bytes(), b"pdf 1")
        self.assertEqual((self.project_dir / "files" / "main.tex").read_text(), "Example source")

    def test_successful_compile_discards_older_completed_builds(self):
        for number in range(1, 5):
            build_id = self.add_build(number)
        self.set_preview(build_id)

        result = self.compile()

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            {entry.name for entry in self.builds.iterdir()},
            {f"{3:016x}", f"{4:016x}", result["id"]},
        )
        metadata = project_app.get_project(self.project_id)
        self.assertEqual(metadata["last_successful_compile"], result["id"])
        self.assertEqual((self.project_dir / "files" / "main.pdf").read_bytes(), b"compiled pdf")

    def test_builds_tied_at_retention_boundary_are_preserved(self):
        timestamp = "2001-01-01T00:00:00+00:00"
        for number in range(1, 6):
            build_id = self.add_build(number, finished_at=timestamp)
        self.set_preview(build_id)

        result = self.compile()

        self.assertEqual(result["status"], "success")
        self.assertEqual(
            {entry.name for entry in self.builds.iterdir()},
            {f"{number:016x}" for number in range(1, 6)} | {result["id"]},
        )

    def test_previous_preview_survives_until_the_next_compile(self):
        preview = self.add_build(1)
        for number in range(2, 6):
            self.add_build(number, status="failed")
        self.set_preview(preview)

        first = self.compile()

        self.assertEqual(first["status"], "success")
        self.assertTrue((self.builds / preview / "result.json").exists())
        second = self.compile()
        self.assertEqual(second["status"], "success")
        self.assertFalse((self.builds / preview).exists())

    def test_cleanup_error_does_not_change_a_successful_compile(self):
        for number in range(1, 5):
            build_id = self.add_build(number)
        self.set_preview(build_id)

        with mock.patch.object(project_app.shutil, "rmtree", side_effect=PermissionError("read only")):
            with mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
                result = self.compile()

        self.assertEqual(result["status"], "success")
        self.assertIn("Could not clean old build", stderr.getvalue())
        self.assertTrue((self.builds / f"{1:016x}").exists())
        self.assertEqual(project_app.get_project(self.project_id)["last_successful_compile"], result["id"])

    def test_refuses_a_symlinked_builds_directory(self):
        self.builds.rmdir()
        external = self.root / "external_builds"
        external.mkdir()
        (external / "important.tex").write_text("important", encoding="utf-8")
        self.builds.symlink_to(external, target_is_directory=True)

        with self.assertRaises(ValueError):
            project_app.prune_project_builds(self.project_id)

        self.assertEqual((external / "important.tex").read_text(), "important")


if __name__ == "__main__":
    unittest.main()
