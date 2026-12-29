"""Build a Windows x64 release from committed files. Run python -m tests.package_windows."""

import argparse
import hashlib
import json
import io
import re
import stat
import subprocess
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / "dist"
PREFIX = "Agent-Workbench/"
OUTPUT = "Agent-Workbench-Windows-x64.zip"
FILES = ("updater.py", "VERSION", "UPDATE_FILES.json", ".gitattributes", ".gitignore", ".runtime/package.json", ".runtime/package-lock.json",
         "AGENT.md", "AGENTS.md", "LICENSE", "README.md", "GUIDE.md", "docx/AGENTS.md", "main.py",
         "workbench", "workbench.cmd", "native/discussion/.agents/agents/workbench-discussion.md")
TYPES = {"backend": {".py", ".mjs"}, "web": {".js", ".html", ".css"},
         "tests": {".py", ".cjs"}, "assets": {".png", ".jpg", ".gif", ".svg", ".webp"}}


def runtime(launcher):
    """Read the version and expected hash from the packaged launcher, not the working tree."""
    build = re.search(r'set "build=([\d.]+\+(\d{8}))"', launcher)
    digest = re.search(r'=="AMD64" \([^)]*set "digest=([a-f0-9]{64})"', launcher)
    if not build or not digest:
        raise ValueError("Cannot identify the Windows x64 runtime in workbench.cmd")
    path = DIST / f"cpython-{build[1]}-AMD64.tar.gz"
    if path.exists():
        data = path.read_bytes()
    else:
        url = (f"https://github.com/astral-sh/python-build-standalone/releases/download/{build[2]}/"
               f"cpython-{build[1]}-x86_64-pc-windows-msvc-install_only_stripped.tar.gz")
        with urlopen(url, timeout=90) as response:
            data = response.read()
    if hashlib.sha256(data).hexdigest() != digest[1]:
        raise ValueError(f"Python checksum mismatch: {path.name}")
    if not path.exists():
        path.write_bytes(data)
    return path.name, data


def write_package(payload, name):
    with zipfile.ZipFile(payload) as package:
        if bad := package.testzip():
            raise ValueError(f"Corrupt release file: {bad}")
    checksum = hashlib.sha256(payload.getbuffer()).hexdigest()
    (DIST / name).write_bytes(payload.getbuffer())
    (DIST / (name + ".sha256")).write_bytes(f"{checksum}  {name}\n".encode("ascii"))
    print(checksum, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", action="store_true", help="Refresh the inventory from the Git index before committing")
    parser.add_argument("--source-only", action="store_true", help="Skip the Windows runtime and only build the source ZIP")
    args = parser.parse_args()
    DIST.mkdir(exist_ok=True)
    ref = subprocess.check_output(["git", "write-tree"], cwd=ROOT, text=True).strip() if args.manifest else "HEAD"
    source = subprocess.check_output(["git", "-c", "core.autocrlf=false", "archive", "--format=zip", "--prefix=" + PREFIX,
                                      ref, "--", *FILES, *TYPES], cwd=ROOT)
    payload = io.BytesIO(source)
    with zipfile.ZipFile(payload, "a") as package:
        for info in package.infolist():
            if info.is_dir():
                continue
            name = info.filename.removeprefix(PREFIX)
            path = PurePosixPath(name)
            allowed = name in FILES or (path.suffix in TYPES.get(path.parts[0], ()) and
                                         not any(p.startswith(".") or p == "node_modules" for p in path.parts))
            if not allowed or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError(f"Unexpected release file: {name}")
        for name in FILES:
            package.getinfo(PREFIX + name)
        files = {i.filename.removeprefix(PREFIX): hashlib.sha256(package.read(i)).hexdigest()
                 for i in package.infolist() if not i.is_dir() and i.filename != PREFIX + "UPDATE_FILES.json"}
        if args.manifest:
            (ROOT / "UPDATE_FILES.json").write_text(json.dumps(files, sort_keys=True, indent=2) + "\n", "utf8", newline="\n")
            return
        if files != json.loads(package.read(PREFIX + "UPDATE_FILES.json")):
            raise ValueError("Release files changed. Refresh and commit UPDATE_FILES.json before packaging.")
        write_package(io.BytesIO(source), "Agent-Workbench-source.zip")
        if args.source_only:
            return
        launcher = package.read(PREFIX + "workbench.cmd").decode("ascii")
        name, data = runtime(launcher)
        stamp = package.getinfo(PREFIX + "workbench.cmd").date_time
        package.writestr(zipfile.ZipInfo(PREFIX + ".runtime/" + name, stamp), data)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            license_text = archive.extractfile("python/LICENSE.txt").read()
        package.writestr(zipfile.ZipInfo(PREFIX + "PYTHON-LICENSE.txt", stamp), license_text)
        print("Commit:", package.comment.decode("ascii"))
    write_package(payload, OUTPUT)


if __name__ == "__main__":
    main()
