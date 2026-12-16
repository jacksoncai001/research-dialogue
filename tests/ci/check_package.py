"""Check the actual npm tarball from a clean temporary directory."""

import json
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Approve shipped paths explicitly so a newly included workspace fails the build.
PACKAGE_FILES = {
    "AGENTS.md",
    "LICENSE",
    "README.md",
    "assets/icon.png",
    "cordis.patch.yml",
    "docs/development.md",
    "dsh/launch.mjs",
    "dsh/plugin.mjs",
    "dsh/turns.mjs",
    "examples/dialogues.md",
    "locale/en.json",
    "locale/zh.json",
    "package.json",
    "pyproject.toml",
    "skills/research-dialogue/SKILL.md",
    "skills/research-dialogue/references/report.md",
    "src/research_dialogue/__init__.py",
    "src/research_dialogue/papers.py",
    "src/research_dialogue/display.py",
    "src/research_dialogue/quality.py",
    "src/research_dialogue/server.py",
    "src/research_dialogue/workflow.py",
    "src/research_dialogue/workspace.py",
    "uv.lock",
}


def check_package(target: Path) -> None:
    npm = "npm.cmd" if os.name == "nt" else "npm"
    subprocess.run(
        [npm, "pack", "--ignore-scripts", "--silent", "--pack-destination", str(target)],
        cwd=ROOT, check=True,
    )
    archive, = target.glob("*.tgz")
    with tarfile.open(archive) as bundle:
        expected = {"package/" + name for name in PACKAGE_FILES}
        actual = set(bundle.getnames())
        if actual != expected or any(not entry.isfile() for entry in bundle):
            raise ValueError(f"Unexpected package manifest: missing={expected - actual}, extra={actual - expected}")
        bundle.extractall(target, filter="data")

    package = target / "package"
    manifest = json.loads((package / "package.json").read_text("utf-8"))
    project = tomllib.loads((package / "pyproject.toml").read_text("utf-8"))["project"]
    if project["version"] != manifest["version"]:
        raise ValueError("The Python and DSH versions must match.")
    icon = (package / manifest["icon"]).read_bytes()
    if not icon.startswith(b"\x89PNG\r\n\x1a\n") or len(icon) > 256 * 1024:
        raise ValueError("The plugin icon must be a PNG of at most 256 KiB.")
    readme = (package / "README.md").read_text("utf-8")
    for expected_link in (manifest["icon"], "examples/dialogues.md", "docs/development.md",
                          f"releases/download/v{manifest['version']}/{archive.name}"):
        if expected_link not in readme:
            raise ValueError(f"Missing installation or documentation link: {expected_link}")

    subprocess.run(["node", ROOT / "tests/ci/check_skill.mjs"], cwd=package, check=True)
    subprocess.run(["node", "--check", "dsh/launch.mjs"], cwd=package, check=True)
    subprocess.run(
        [sys.executable, "-B", "-m", "research_dialogue.server", "--doctor"],
        cwd=package / "src", check=True,
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="rd-package-") as directory:
        check_package(Path(directory))
