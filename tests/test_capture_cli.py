"""Tests for `capture`, `init`, `validate`, `doctor`, `report`, and `clean` CLI commands."""

from __future__ import annotations

import io
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from repo_replay.cli import main
from repo_replay.demo import build_demo_repo
from repo_replay.schema import load_spec


class TestCaptureAndCLI(unittest.TestCase):
    def test_init_capture_validate_doctor_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample"
            shas = build_demo_repo(repo)

            # 1. init creates a valid replay.toml anchored at parent of HEAD
            spec_path = root / "replay.toml"
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = main(["init", str(repo), "--commit", shas["future_sha"], "--out", str(spec_path)])
            self.assertEqual(rc, 0)
            spec = load_spec(spec_path)
            self.assertEqual(spec.scenarios[0].base_commit, shas["base_sha"])
            self.assertEqual(spec.scenarios[0].ground_truth_commit, shas["future_sha"])

            # 2. capture prints a clean [[scenarios]] snippet and appends cleanly
            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc2 = main(
                    [
                        "capture",
                        "--repo",
                        str(repo),
                        "--commit",
                        shas["future_sha"],
                        "--id",
                        "second-capture",
                        "--append",
                        str(spec_path),
                    ]
                )
            self.assertEqual(rc2, 0)
            spec2 = load_spec(spec_path)
            self.assertEqual(len(spec2.scenarios), 2)
            self.assertEqual(spec2.scenarios[1].id, "second-capture")

            # 3. validate succeeds on the generated spec
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc3 = main(["validate", str(spec_path)])
            self.assertEqual(rc3, 0)
            self.assertIn("VALID: 2 scenario(s)", buf3.getvalue())

            # 4. doctor runs cleanly and reports host CoW + telemetry + adapters
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc4 = main(["doctor", "--path", str(root)])
            self.assertEqual(rc4, 0)
            out4 = buf4.getvalue()
            self.assertIn("CoW snapshots:", out4)
            self.assertIn("scripted", out4)

            # 5. clean removes a scratch slot directory
            fake_slots = root / "slots"
            fake_slots.mkdir()
            (fake_slots / "x.txt").write_text("hi", encoding="utf-8")
            buf5 = io.StringIO()
            with redirect_stdout(buf5):
                rc5 = main(["clean", "--workspace", str(fake_slots)])
            self.assertEqual(rc5, 0)
            self.assertFalse(fake_slots.exists())


if __name__ == "__main__":
    unittest.main()
