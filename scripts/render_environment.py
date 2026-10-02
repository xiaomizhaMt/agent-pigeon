"""Render reviewed lock data; never solve dependencies or install an environment."""

from __future__ import annotations

import argparse
import hashlib
import subprocess
import sys
import tomllib
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--work-dir", type=Path, required=True, help="New scratch directory outside the repository"
    )
    args = parser.parse_args()
    repo = Path(__file__).resolve().parents[1]
    work = args.work_dir.expanduser().resolve()
    if work.is_relative_to(repo):
        parser.error("--work-dir must be outside the repository")
    config = tomllib.loads((repo / "pyproject.toml").read_text(encoding="utf-8"))
    settings = config["tool"]["conda-lock"]
    if settings["channels"] != ["conda-forge"] or settings["platforms"] != ["win-64"]:
        parser.error("This renderer requires conda-forge only and win-64")
    lock = repo / "locks" / "conda-lock.yml"
    original = lock.read_bytes()
    work.mkdir(parents=True, exist_ok=False)
    for kind in ("explicit", "env"):
        subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                "-m",
                "conda_lock",
                "render",
                "--kind",
                kind,
                "--platform",
                "win-64",
                "--dev-dependencies",
                "--extras",
                "tooling",
                "--filename-template",
                str(work / (kind + "-{platform}.lock")),
                str(lock),
            ],
            cwd=repo,
            check=True,
            timeout=60,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    if lock.read_bytes() != original:
        raise RuntimeError("Lock file changed during rendering; outputs were not published")
    explicit = (work / "explicit-win-64.lock").read_text(encoding="utf-8")
    environment = (work / "env-win-64.lock.yml").read_text(encoding="utf-8")
    channel_section = "channels:\n  - conda-forge\ndependencies:\n"
    if environment.count(channel_section) != 1:
        raise RuntimeError("Unexpected rendered channels; outputs were not published")
    urls = [line for line in explicit.splitlines() if line and not line.startswith(("#", "@"))]
    if not urls or any(
        not line.startswith("https://conda.anaconda.org/conda-forge/") or "#" not in line
        for line in urls
    ):
        raise RuntimeError("Expected only checksum-pinned conda-forge package URLs")
    environment = environment.replace(
        channel_section, "channels:\n  - conda-forge\n  - nodefaults\ndependencies:\n"
    )
    header = (
        "# Derived by scripts/render_environment.py; do not edit dependency versions here.\n"
        f"# Source locks/conda-lock.yml SHA-256: {hashlib.sha256(original).hexdigest()}\n"
        "# Includes main, dev and tooling. No environment has been installed by this script.\n"
    )
    (repo / "locks" / "conda-win-64.lock").write_text(
        header + explicit, encoding="utf-8", newline="\n"
    )
    (repo / "environment.yml").write_text(header + environment, encoding="utf-8", newline="\n")
    print(f"Rendered win-64: {len(urls)} packages; environment installation was not performed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
