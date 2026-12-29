"""Exercise a ZIP upgrade with a simulated release, a real browser, restart and CLI rollback."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from zipfile import ZipFile

from backend import ROOT
from backend.self_update import version
from tests.test_self_update import manifest
from updater import inventory, unpack


START = """
import shutil, sys
from pathlib import Path
from backend import self_update, room_app
source = Path(sys.argv.pop(1))
self_update._metadata = lambda _: dict(tag_name="v9.9.9", body="## 更新说明\\n支持工作台自动升级，保留群聊和项目。")
self_update.download = lambda release, method, target: shutil.copyfile(source, target)
room_app.main()
"""


def main():
    with tempfile.TemporaryDirectory(prefix="workbench-ui-") as temp:
        home = Path(temp).resolve()
        app, data = home / "workbench", home / "自选 存档"
        app.mkdir()
        unpack(ROOT / "dist" / "Agent-Workbench-source.zip", app, version())
        new = home / "new"
        unpack(ROOT / "dist" / "Agent-Workbench-source.zip", new, version())
        (new / "VERSION").write_text("9.9.9\n", "utf8")
        manifest(new)
        archive = home / "release.zip"
        with ZipFile(archive, "w") as out:
            for path in inventory(new):
                out.write(new / path, "Agent-Workbench/" + path)
        data.mkdir()
        (data / "marker").write_text("keep")
        command = [sys.executable, "-E", "-B", "-X", "utf8"]
        env = dict(HOME=temp, USERPROFILE=temp, PATH=str(Path(sys.executable).parent), LANG="C.UTF-8")
        process = subprocess.Popen([*command, "-c", START, str(archive), "--port", "0", "--data", str(data)],
                                   cwd=app, env=env, stdout=subprocess.PIPE, encoding="utf8")
        try:
            greeting = process.stdout.readline()
            assert greeting.startswith("工作台 http://127.0.0.1:"), greeting
            subprocess.run(["node", "tests/verify_update.cjs"], cwd=ROOT, check=True, timeout=65,
                           input=json.dumps(dict(url=greeting.split()[1], version=version())).encode())
            assert version(app) == "9.9.9"
            assert (data / "marker").read_text() == "keep"
        finally:
            if process.poll() is None:
                process.send_signal(signal.SIGINT)
            process.wait(timeout=20)
            process.stdout.close()
        (data / "marker").write_text("after")
        subprocess.run([*command, "main.py", "rollback", "--data", str(data)], cwd=app, env=env, check=True, timeout=30)
        assert version(app) == version()
        assert (data / "marker").read_text() == "after"
        inventory(app)
        print("网页升级、原端口重启和命令行回滚通过")


if __name__ == "__main__":
    main()
