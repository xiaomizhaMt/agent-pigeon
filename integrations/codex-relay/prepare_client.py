"""Prepare the optional desktop client from its pinned release. Never run npm lifecycle hooks."""

import argparse
import base64
import hashlib
import io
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


def prepare(blob: bytes, dest: Path) -> None:
    if hashlib.sha512(blob).digest() != base64.b64decode(SRI):
        raise ValueError("Release digest mismatch")
    if dest.exists():
        raise FileExistsError("Use an empty new versioned directory")
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as package:
        content = {}
        for name in FILES:
            member = package.getmember("package/" + name)
            if not member.isfile() or member.size > 131072:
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


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("destination", type=Path)
    cli.add_argument("--archive", type=Path, help="Use a previously downloaded release")
    args = cli.parse_args()
    if args.archive:
        data = args.archive.read_bytes()
    else:
        with urllib.request.urlopen(URL, timeout=30) as response:
            data = response.read(5 * 1024 * 1024)
    prepare(data, args.destination)
    print(f"Client {VERSION} ready. No service, MCP or Desktop settings changed.")
