"""Exercise the candidate audit and production selection without Modal calls."""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from audit_image import Audit
from debian_patch import available_fixes, production_selection, verify_patch


def report(version, findings=()):
    return Audit(
        "trixie", {("Debian:13", "libzstd", version)}, set(findings), python_current=True,
    )


def release(status, fixed=None, repositories=None):
    return {"releases": {"trixie": {
        "status": status, "fixed_version": fixed, "repositories": repositories or {},
    }}}


class DebianPatchTest(unittest.TestCase):
    def test_selects_only_fixes_shipped_for_trixie(self):
        def version_at_least(version, minimum):
            return int(version) >= int(minimum)

        tracker = {"libzstd": {
            "CVE-shipped": release("resolved", "2", {"trixie-security": "3"}),
            "CVE-pending": release("resolved", "4", {"trixie": "3"}),
            "CVE-backports-only": release("resolved", "4", {"trixie-backports": "5"}),
            "CVE-unfixed": release("open"),
            "CVE-not-affected": release("resolved", "0", {"trixie": "3"}),
        }}
        with patch("debian_patch.version_at_least", side_effect=version_at_least):
            self.assertEqual(available_fixes(report("1"), tracker), [
                {"package": "libzstd", "advisory": "CVE-shipped", "version": "2"},
            ])
            self.assertEqual(available_fixes(report("3"), tracker), [])

    def test_rejects_regression_but_accepts_existing_findings(self):
        existing = ("Debian:13", "apt", "CVE-existing")
        new = ("PyPI", "fastapi", "GHSA-new")
        fixes = [{"package": "libzstd", "advisory": "CVE-fixed", "version": "2"}]
        with patch("debian_patch.version_at_least", side_effect=lambda a, b: int(a) >= int(b)):
            verify_patch(report("1", [existing]), report("2", [existing]), fixes)
            with self.assertRaisesRegex(SystemExit, "new audit findings"):
                verify_patch(report("1", [existing]), report("2", [existing, new]), fixes)
            with self.assertRaisesRegex(SystemExit, "missing Debian fixes"):
                verify_patch(report("1"), report("1"), fixes)

    def test_candidate_cannot_replace_an_unrelated_production_image(self):
        with TemporaryDirectory() as directory:
            manifest = Path(directory, "candidate.json")
            manifest.write_text(json.dumps({
                "image_id": "im-Approved",
                "baseline_id": "im-Baseline",
                "fixes": [{"package": "libzstd", "advisory": "CVE-fixed", "version": "2"}],
            }))
            with patch("debian_patch.deployed_image_id", return_value="im-Newer"):
                with self.assertRaisesRegex(SystemExit, "Production image changed"):
                    production_selection(manifest)
            with patch("debian_patch.deployed_image_id", return_value="im-Approved"):
                image_id, tag = production_selection(manifest)
                self.assertEqual(image_id, "im-Approved")
                self.assertRegex(tag, r"^debian-[0-9a-f]{24}$")
                with patch("debian_patch.modal.App.lookup"), patch(
                    "debian_patch.subprocess.check_output", return_value=json.dumps([{"Tag": tag}]),
                ):
                    self.assertEqual(production_selection(None), (image_id, tag))


if __name__ == "__main__":
    unittest.main()
