"""Build a Windows x64 release from committed files. Run python -m tests.package_windows."""

import hashlib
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
FILES = (".gitattributes", ".gitignore", ".runtime/package.json", ".runtime/package-lock.json",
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


def main():
    DIST.mkdir(exist_ok=True)
    source = subprocess.check_output(["git", "archive", "--format=zip", "--prefix=" + PREFIX,
                                      "HEAD", "--", *FILES, *TYPES], cwd=ROOT)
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
        launcher = package.read(PREFIX + "workbench.cmd").decode("ascii")
        name, data = runtime(launcher)
        stamp = package.getinfo(PREFIX + "workbench.cmd").date_time
        package.writestr(zipfile.ZipInfo(PREFIX + ".runtime/" + name, stamp), data)
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
            license_text = archive.extractfile("python/LICENSE.txt").read()
        package.writestr(zipfile.ZipInfo(PREFIX + "PYTHON-LICENSE.txt", stamp), license_text)
        print("Commit:", package.comment.decode("ascii"))
    with zipfile.ZipFile(payload) as package:
        if bad := package.testzip():
            raise ValueError(f"Corrupt release file: {bad}")
    checksum = hashlib.sha256(payload.getbuffer()).hexdigest()
    (DIST / OUTPUT).write_bytes(payload.getbuffer())
    (DIST / (OUTPUT + ".sha256")).write_bytes(f"{checksum}  {OUTPUT}\n".encode("ascii"))
    print(checksum, OUTPUT)


if __name__ == "__main__":
    main()
