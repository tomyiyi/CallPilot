import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENGINE_DIR = ROOT / "engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

from test_callpilot_p0 import TestCallPilotP0  # noqa: E402, F401


class TestCallPilotV21(unittest.TestCase):
    def test_cli_help_runs_cleanly_from_tmp(self):
        cli_path = ROOT / "engine" / "callpilot_cli.py"
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(
                [sys.executable, str(cli_path), "--help"],
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=15,
            )
        self.assertEqual(
            proc.returncode,
            0,
            f"callpilot_cli.py --help failed (rc={proc.returncode}): {proc.stderr}",
        )
        self.assertIn("--live", proc.stdout)
        self.assertIn("--broadcast", proc.stdout)

    def test_build_script_has_v21_gates(self):
        build_sh = ROOT / "scripts" / "build_app.sh"
        self.assertTrue(build_sh.is_file(), f"Missing {build_sh}")
        txt = build_sh.read_text(encoding="utf-8")
        self.assertIn('APP_VERSION="2.1.0"', txt)
        self.assertIn("-warnings-as-errors", txt)
        self.assertIn("unittest discover", txt)
        self.assertIn("/tmp", txt)

    def test_no_hardcoded_personal_home_in_swift_or_build(self):
        swift_files = sorted((ROOT / "app" / "Sources" / "CallPilot").glob("*.swift"))
        self.assertTrue(swift_files, "No Swift sources found under app/Sources/CallPilot")
        targets = swift_files + [ROOT / "scripts" / "build_app.sh"]
        for path in targets:
            content = path.read_text(encoding="utf-8")
            self.assertNotIn(
                "/Users/tom",
                content,
                f"Found hardcoded personal home path in {path.relative_to(ROOT)}",
            )

    def test_no_blocking_pipe_wait_in_app_state(self):
        app_state = ROOT / "app" / "Sources" / "CallPilot" / "AppState.swift"
        self.assertTrue(app_state.is_file(), f"Missing {app_state}")
        content = app_state.read_text(encoding="utf-8")
        self.assertNotIn(
            "waitUntilExit()",
            content,
            "AppState.swift must not call blocking waitUntilExit() directly",
        )


if __name__ == "__main__":
    unittest.main()
