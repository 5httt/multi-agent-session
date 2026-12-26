"""Run the workbench's isolated acceptance suites and keep a log for each check."""

import argparse
import datetime
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

from backend.agents import cli_paths


ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, "-X", "utf8", "-B", "-m"]


def check(name, command, folder, env, *, require_empty=False):
    print(f"开始 {name}", flush=True)
    started = time.monotonic()
    path = folder / (name + ".log")
    with path.open("wb") as log:
        try:
            result = subprocess.run(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
            ok = result.returncode == 0
        except OSError as exc:
            log.write(str(exc).encode("utf-8"))
            ok = False
    output = path.read_text("utf-8", errors="replace")
    if require_empty and output.strip():
        ok = False
    if name in ("python", "posix"):
        ok = ok and bool(re.search(r"^Ran [1-9]\d* tests?\b", output, re.M))
    if name == "posix":
        # The Windows free-port check is intentionally skipped on POSIX.
        ok = ok and bool(re.search(r"\btest_clean_start_serves_ui_and_catalog_then_releases_data_lock .* \.\.\. ok$", output, re.M))
    if name == "node":
        ok = ok and bool(re.search(r"^# tests [1-9]\d*", output, re.M))
    line = f"{'PASS' if ok else 'FAIL'} {name} ({time.monotonic() - started:.1f}s)"
    print(line, flush=True)
    if not ok:
        print(output[-1600:], flush=True)
    with (folder / "summary.txt").open("a", encoding="utf-8") as summary:
        print(line, file=summary)
        if name in ("python", "posix", "node"):
            for item in output.splitlines():
                if item.startswith(("Ran ", "OK", "FAILED", "FAIL:", "ERROR:", "# tests ", "# pass ",
                                    "# fail ", "# skipped ", "# cancelled ")) or "... skipped " in item:
                    print(item, file=summary)
    return ok


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", default="msedge" if os.name == "nt" else "chromium")
    parser.add_argument("--local-cli", action="store_true",
                        help="Use installed clients with temporary homes and loopback model fixtures.")
    parser.add_argument("--wsl", metavar="DISTRO", help="Also run the POSIX shutdown check in this WSL distribution.")
    args = parser.parse_args()
    folder = ROOT / "test-results" / datetime.datetime.now().strftime("workbench-%Y%m%d-%H%M%S-%f")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    env = dict(os.environ, PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONOPTIMIZE", None)  # Browser and local CLI fixtures use assertions.
    with (folder / "summary.txt").open("w", encoding="utf-8") as summary:
        print(f"Python {sys.version.split()[0]} · {sys.platform} · {args.channel} · local_cli={args.local_cli}", file=summary)
        if not args.local_cli:
            print("SKIP room, drivers (requires --local-cli)", file=summary)
        if not (ROOT / ".git").exists():
            print("SKIP Git checks (no .git)", file=summary)
    binaries = {"CODEX": "codex.exe" if os.name == "nt" else "codex", "CLAUDE": "claude",
                "PI": "pi", "DSH": "dsh", "AGY": "agy"}
    for client, binary in binaries.items():
        key = "WORKBENCH_TEST_" + client
        supplied = env.pop(key, None)
        if args.local_cli:
            path = supplied or cli_paths.which(binary)
            if not path and client == "AGY":
                path = ROOT / ".runtime" / "agy" / ("agy.exe" if os.name == "nt" else "agy")
            if path and Path(path).is_file():
                env[key] = str(Path(path).absolute())
            else:
                print(f"SKIP {client} 未找到客户端，详见 python.log", flush=True)
    passed = []

    def run(name, command, **kwargs):
        passed.append(check(name, command, folder, env, **kwargs))

    if (ROOT / ".git").exists():
        run("unmerged", ["git", "ls-files", "--unmerged"], require_empty=True)
        run("unstaged", ["git", "-c", "core.safecrlf=false", "diff", "--check"])
        run("staged", ["git", "-c", "core.safecrlf=false", "diff", "--cached", "--check"])
    run("python", [*PYTHON, "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"])
    if args.wsl:
        run("posix", ["wsl.exe", "-d", args.wsl, "--cd", str(ROOT), "--", "python3", "-X", "utf8",
                      "-B", "-m", "unittest", "-v", "tests.test_entrypoint"])
    scripts = sorted(str(p.relative_to(ROOT)) for p in (ROOT / "tests").glob("test_*.cjs"))
    if not scripts:
        raise SystemExit("未找到 Node 测试文件")
    run("node", ["node", "--test", "--test-reporter=tap", *scripts])
    for name, flags in (("web", []), ("liaison", ["--liaison"]), ("presets", ["--presets"])):
        run(name, [*PYTHON, "tests.verify_web", "--channel", args.channel, *flags])
    run("bench", [*PYTHON, "tests.bench_workbench"])
    if args.local_cli:
        with tempfile.TemporaryDirectory(prefix="workbench-wires-") as temp:
            env.update(TEMP=temp, TMP=temp, TMPDIR=temp, PATH=cli_paths.search_path())
            run("room", [*PYTHON, "tests.verify_room"])
            run("drivers", [*PYTHON, "tests.verify_drivers"])
    print(folder / "summary.txt")
    return 0 if all(passed) else 1


if __name__ == "__main__":
    raise SystemExit(main())
