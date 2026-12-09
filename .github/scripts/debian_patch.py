"""Build, verify, and select a Debian security update for the Modal image."""
import argparse
import hashlib
import inspect
import json
import os
import re
import subprocess
import urllib.request
from collections import defaultdict
from functools import cache
from pathlib import Path

import modal

from audit_image import audit, deployed_image_id, run_in_image


TRACKER_URL = "https://security-tracker.debian.org/tracker/data/json"
IMAGE_ID = re.compile(r"im-[A-Za-z0-9]+")
RUNTIME_TEST = """
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

with TemporaryDirectory() as root:
    for name, content in json.loads(sys.argv[1]).items():
        Path(root, name).write_text(content)
    os.chdir(root)
    os.environ.update(BEARER_TOKEN="test-key", DEEPGRAM_API_KEY="test-deepgram")
    import runpy
    sys.path.insert(0, root)
    runpy.run_path("test_runtime.py", run_name="__main__")
"""


@cache
def version_at_least(version, minimum):
    result = subprocess.run(["dpkg", "--compare-versions", version, "ge", minimum], check=False)
    if result.returncode not in (0, 1):
        raise RuntimeError(f"Invalid Debian version comparison: {version}, {minimum}")
    return result.returncode == 0


def debian_versions(report):
    versions = defaultdict(set)
    for ecosystem, name, version in report.packages:
        if ecosystem.startswith("Debian:"):
            versions[name].add(version)
    return versions


def available_fixes(report, tracker):
    fixes = []
    for name, installed in sorted(debian_versions(report).items()):
        for advisory, issue in sorted(tracker.get(name, {}).items()):
            release = issue["releases"].get(report.codename, {})
            fixed = release.get("fixed_version")
            if release.get("status") != "resolved" or fixed in (None, "", "0"):
                continue
            if all(version_at_least(version, fixed) for version in installed):
                continue
            repositories = release.get("repositories", {})
            supported = (report.codename, f"{report.codename}-security", f"{report.codename}-updates")
            if not any(repo in repositories and version_at_least(repositories[repo], fixed) for repo in supported):
                continue
            fixes.append({"package": name, "advisory": advisory, "version": fixed})
    return fixes


def verify_patch(baseline, candidate, fixes):
    versions = debian_versions(candidate)
    missing = [
        fix["advisory"] for fix in fixes
        if not versions.get(fix["package"]) or not all(
            version_at_least(version, fix["version"]) for version in versions[fix["package"]]
        )
    ]
    if missing:
        raise SystemExit(f"Candidate is missing Debian fixes: {', '.join(missing)}")
    new_findings = candidate.findings - baseline.findings
    if new_findings:
        details = ", ".join(f"{name}: {advisory}" for _, name, advisory in sorted(new_findings))
        raise SystemExit(f"Candidate introduces new audit findings: {details}")
    if baseline.python_current and not candidate.python_current:
        raise SystemExit("Candidate regresses the CPython patch level")
    print(f"Confirmed {len(fixes)} Debian fixes. Remaining OSV findings: {len(candidate.findings)}.")


def prepare(manifest):
    import modal_app

    baseline_id = deployed_image_id()
    baseline = audit(baseline_id)
    with urllib.request.urlopen(TRACKER_URL, timeout=60) as response:
        fixes = available_fixes(baseline, json.load(response))
    if not fixes:
        print("No Debian fixes are available for the deployed package versions.")
        if baseline.findings or not baseline.python_current:
            raise SystemExit("Deployed image still has audit findings requiring review")
        return

    for fix in fixes:
        print(f"{fix['package']} {fix['advisory']} needs {fix['version']}")

    # Build outside the shared image cache so an unapproved candidate cannot
    # replace the image selected by an ordinary deployment.
    os.environ["MODAL_IGNORE_CACHE"] = "1"
    app = modal.App.lookup("streaming-dictation", environment_name="main")
    with modal.enable_output():
        image_id = modal_app.build_image().build(app).object_id
    os.environ.pop("MODAL_IGNORE_CACHE")
    if image_id == baseline_id:
        raise SystemExit("Modal returned the deployed image instead of a new candidate")
    verify_patch(baseline, audit(image_id), fixes)
    sources = {
        "modal_app.py": Path("modal_app.py").read_text(),
        "test_runtime.py": Path(".github/scripts/test_runtime.py").read_text(),
    }
    print(run_in_image(image_id, RUNTIME_TEST, json.dumps(sources)).strip())
    manifest.write_text(json.dumps({
        "baseline_id": baseline_id, "image_id": image_id, "fixes": fixes,
    }, indent=2) + "\n")


def read_manifest(path):
    data = json.loads(path.read_text())
    for key in ("baseline_id", "image_id"):
        if not IMAGE_ID.fullmatch(data[key]):
            raise SystemExit(f"Invalid Modal image ID in candidate manifest: {key}")
    if not data["fixes"] or data["baseline_id"] == data["image_id"]:
        raise SystemExit("Candidate manifest must describe a new image with Debian fixes")
    return data


def production_selection(manifest):
    import modal_app

    recipe = hashlib.sha256()
    recipe.update(modal_app.PYTHON_BASE_IMAGE.encode())
    recipe.update(inspect.getsource(modal_app.build_image).encode())
    recipe.update(Path("requirements.txt").read_bytes())
    patch_tag = f"debian-{recipe.hexdigest()[:24]}"

    if manifest:
        data = read_manifest(manifest)
        active_id = deployed_image_id()
        if active_id not in (data["baseline_id"], data["image_id"]):
            raise SystemExit("Production image changed since this candidate was verified. Run the audit again.")
        if active_id != data["image_id"]:
            verify_patch(audit(active_id), audit(data["image_id"]), data["fixes"])
        return data["image_id"], patch_tag

    try:
        modal.App.lookup("streaming-dictation", environment_name="main")
    except modal.exception.NotFoundError:
        pass
    else:
        history = json.loads(subprocess.check_output(
            ["modal", "app", "history", "--env", "main", "--json", "streaming-dictation"], text=True,
        ))
        if history and history[0].get("Tag") == patch_tag:
            return deployed_image_id(), patch_tag

    return "", subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("manifest", type=Path)
    commands.add_parser("select").add_argument("manifest", type=Path, nargs="?")
    commands.add_parser("verify-deployed").add_argument("manifest", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.manifest)
    elif args.command == "select":
        image_id, tag = production_selection(args.manifest)
        if image_id and not IMAGE_ID.fullmatch(image_id):
            raise SystemExit("Unexpected image ID in deployment selection")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
            print(f"image_id={image_id}\ntag={tag}", file=output)
    else:
        data = read_manifest(args.manifest)
        active_id = deployed_image_id()
        if active_id != data["image_id"]:
            raise SystemExit("Production image does not match the approved candidate")
        verify_patch(audit(data["baseline_id"]), audit(active_id), data["fixes"])


if __name__ == "__main__":
    main()
