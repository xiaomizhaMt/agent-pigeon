"""Build the opt-in Agent Pigeon wheel without altering any running installation."""

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PACKAGE = Path("src/agent_context_hub")
RUNTIME = PACKAGE / "infrastructure/runtime"


def stage(root: Path) -> None:
    # A private build directory is not a checkout. Only copy the package inputs.
    for name in ("pyproject.toml", "LICENSE", "README.md", "MANIFEST.in"):
        shutil.copyfile(REPO / name, root / name)
    for src in (REPO / PACKAGE).rglob("*"):
        if src.suffix not in {".py", ".js", ".css", ".html", ".sql"} or not src.is_file():
            continue
        if src.resolve() != src or not src.resolve().is_relative_to(REPO / PACKAGE):
            raise ValueError("Unexpected source alias")
        dest = root / src.relative_to(REPO)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if src.suffix == ".py":
            dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
        else:
            shutil.copyfile(src, dest)
    for name in ("desktop_relay.py", "desktop_relay.js"):
        if not (root / RUNTIME / name).is_file():
            raise ValueError(f"Missing integrated runtime file: {name}")
    project = root / "pyproject.toml"
    text = project.read_text(encoding="utf-8")
    if '"desktop_relay.js"' not in text:
        raise ValueError("Missing desktop relay package data")
    # Give this build a distinct version so it cannot collide with the standard wheel.
    base = 'version = "0.1.0.dev0"'
    if text.count(base) != 1:
        raise ValueError("Review the new base version before packaging")
    version_file = root / PACKAGE / "__init__.py"
    version_file.write_text(
        version_file.read_text(encoding="utf-8").replace("0.1.0.dev0", "0.1.0.dev0+desktoprelay.2"),
        encoding="utf-8", newline="\n",
    )
    project.write_text(
        text.replace(base, 'version = "0.1.0.dev0+desktoprelay.2"'),
        encoding="utf-8", newline="\n",
    )


def build(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="agent-pigeon-build-") as temporary:
        root = Path(temporary)
        stage(root)
        subprocess.run(
            [sys.executable, "-B", "-m", "build", "--no-isolation", "--wheel", "."],
            cwd=root, check=True,
        )
        wheel, = (root / "dist").glob("*.whl")
        with zipfile.ZipFile(wheel) as z:
            for src in (root / PACKAGE).rglob("*"):
                if src.is_file() and src.suffix in {".py", ".js", ".css", ".html", ".sql"}:
                    if z.read(src.relative_to(root / "src").as_posix()) != src.read_bytes():
                        raise ValueError("Wheel content mismatch")
        data = wheel.read_bytes()
        with (out / wheel.name).open("xb") as f:
            f.write(data)
        print(wheel.name, hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--out", type=Path, default=REPO / "dist/desktop-relay")
    build(cli.parse_args().out.resolve())
