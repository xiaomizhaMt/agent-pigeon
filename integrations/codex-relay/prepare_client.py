"""Prepare the optional desktop client from its pinned release. Never run npm lifecycle hooks."""

import argparse
import base64
import hashlib
import io
import json
import re
import shutil
import subprocess
import tarfile
import urllib.request
from pathlib import Path

VERSION = "2.7.11"
URL = f"https://registry.npmjs.org/@minhspark/codex-mcp-bridge/-/codex-mcp-bridge-{VERSION}.tgz"
SRI = (
    "uIyu5M4xOje3074zwrMh34ExJVmUx7PML1AIu6NNQZira3Douo8I3RcYVZIjFwtCqyVd8Wnj8Y7ayB8VUcWl+g=="
)
FILES = ["LICENSE", "package.json"] + [
    f"src/{name}.mjs"
    for name in (
        "bridge-account-context", "claude-desktop-context", "codex-account-context",
        "desktop-account-context", "file-identity", "hardened-root-policy", "install-paths",
        "native-creation-receipts", "native-relay", "peer-protocol", "platform", "project-policy",
        "recipient-preflight", "reload-control", "windows-pipe-acl",
    )
]


LOCK_URL = (
    "https://raw.githubusercontent.com/buidangminh23/codex-mcp-bridge/"
    "bf720c5c5cd2e2c322104a2bc084f69af2a804d7/package-lock.json"
)
LOCK = "e0823d273dd5711a9ded598ef60d2eae1dbb416b945a9aa99f0b2a947aa397be"


def prepare(blob: bytes, dest: Path, *, desktop: bool = False) -> None:
    if hashlib.sha512(blob).digest() != base64.b64decode(SRI):
        raise ValueError("Release digest mismatch")
    if dest.exists():
        raise FileExistsError("Use an empty new versioned directory")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as package:
        content = {}
        names = FILES
        if desktop:
            names = ["LICENSE", "package.json"] + [
                path.removeprefix("package/") for path in package.getnames()
                if re.fullmatch(r"package/src/[a-z0-9_-]+\.mjs", path)
            ]
        for name in names:
            member = package.getmember("package/" + name)
            if not member.isfile() or member.size > 300000:
                raise ValueError(name)
            stream = package.extractfile(member)
            if stream is None:
                raise ValueError(name)
            content[name] = stream.read()
    dest.mkdir(parents=True, exist_ok=False)
    (dest / "src").mkdir()
    for name, raw in content.items():
        with (dest / name).open("xb") as target:
            target.write(raw)


def desktop_dependencies(dest: Path) -> None:
    with urllib.request.urlopen(LOCK_URL, timeout=30) as response:
        lock = json.loads(response.read(1024 * 1024))
    data = json.dumps(lock, sort_keys=True, separators=(",", ":")).encode()
    if hashlib.sha256(data).hexdigest() != LOCK:
        raise ValueError("Dependency lock changed")
    npm = shutil.which("npm.cmd")
    if not npm:
        raise ValueError("Windows npm not found")
    (dest / "package-lock.json").write_text(json.dumps(lock), encoding="utf8")
    subprocess.run(
        [npm, "ci", "--ignore-scripts", "--no-audit", "--no-fund", "--omit=dev",
         "--omit=optional", "--no-bin-links"],
        cwd=dest, check=True,
    )


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    cli.add_argument("--archive", type=Path, help="Use a previously downloaded release")
    cli.add_argument("--desktop", action="store_true", help="Include Windows host dependencies")
    args = cli.parse_args()
    if args.archive:
        data = args.archive.read_bytes()
    else:
        with urllib.request.urlopen(URL, timeout=30) as response:
            data = response.read(5 * 1024 * 1024)
    prepare(data, args.destination, desktop=args.desktop)
    if args.desktop:
        desktop_dependencies(args.destination)
    print(f"Client {VERSION} ready. No service, MCP or Desktop settings changed.")
