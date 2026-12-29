"""Update a stopped workbench using a fixed release and a private recovery copy."""

import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from zipfile import BadZipFile, ZipFile

from backend import ROOT, self_update as releases

MANIFEST = "UPDATE_FILES.json"
REQUIRED = {"VERSION", "main.py", "updater.py", "workbench", "workbench.cmd", "backend/room_app.py",
            "backend/self_update.py", "web/index.html"}
TOP = {"backend", "web", "assets", "tests", "docx", "native"}
FILES = {"AGENT.md", "AGENTS.md", "README.md", "GUIDE.md", "LICENSE", ".gitattributes", ".gitignore",
         ".runtime/package.json", ".runtime/package-lock.json", MANIFEST} | REQUIRED
ERRORS = (OSError, HTTPException, ValueError, RuntimeError, BadZipFile, subprocess.SubprocessError, sqlite3.Error)


def git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, timeout=120,
                            env=dict(os.environ, GIT_TERMINAL_PROMPT="0"))
    if result.returncode:
        raise ValueError("Git 操作失败，请检查网络、分支和本地改动。" + result.stderr.decode("utf8", "replace")[-300:])
    return result.stdout.decode("utf8").strip()


def clean_head(root):
    if git(root, "branch", "--show-current") != "main" or git(root, "status", "--porcelain"):
        raise ValueError("仅可更新干净的 main 分支，请先保存本地改动并切换回 main")
    return git(root, "rev-parse", "HEAD")


def managed(name):
    parts = name.split("/")
    return ((name in FILES or (len(parts) > 1 and parts[0] in TOP))
            and not any(p in ("", ".", "..", ".git", ".room-data", ".workbench-updates")
                        or p.endswith((" ", ".")) or "\\" in p or ":" in p or "\0" in p
                        or re.fullmatch(r"(?i)(con|prn|aux|nul|com[0-9]|lpt[0-9])(\..*)?", p) for p in parts))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(root):
    path = root / MANIFEST
    if path.is_symlink():
        raise ValueError("程序清单不能是符号链接")
    entries = json.loads(path.read_text("utf8"))
    if (not isinstance(entries, dict) or not REQUIRED <= entries.keys() or MANIFEST in entries
            or len({n.casefold() for n in entries}) != len(entries)):
        raise ValueError("程序文件清单不完整")
    for name, expected in entries.items():
        file = root / name
        if not managed(name) or file.resolve() != file or not file.is_file() or digest(file) != expected:
            raise ValueError(f"文件缺失或有本地修改，已停止更新：{name}")
    return set(entries) | {MANIFEST}


def unpack(archive, stage, expected):
    seen = set()
    with ZipFile(archive) as package:
        if len(package.infolist()) > 5000 or sum(f.file_size for f in package.infolist()) > 180 * 1024**2:
            raise ValueError("解压后文件过多或过大")
        for entry in package.infolist():
            if entry.is_dir():
                continue
            prefix, _, name = entry.filename.partition("/")
            if prefix != "Agent-Workbench" or name.casefold() in seen or stat.S_ISLNK(entry.external_attr >> 16):
                raise ValueError("更新包结构错误")
            seen.add(name.casefold())
            # Portable installers carry an offline Python archive. An in-place upgrade keeps the installed runtime.
            if name == "PYTHON-LICENSE.txt" or re.fullmatch(r"\.runtime/cpython-[\w.+-]+\.tar\.gz", name):
                continue
            if not managed(name):
                raise ValueError("包中含程序以外的文件")
            target = stage / name
            target.parent.mkdir(exist_ok=True, parents=True)
            target.write_bytes(package.read(entry))
    names = inventory(stage)
    if releases.version(stage) != expected:
        raise ValueError("包内版本与发布标签不一致")
    (stage / "workbench").chmod(0o755)
    return names


def copy_program(src, dst, names):
    for name in sorted(names):
        out = dst / name
        if out.resolve() != out:
            raise ValueError("无法写入符号链接路径")
        out.parent.mkdir(exist_ok=True, parents=True)
        fd, tmp = tempfile.mkstemp(dir=out.parent)
        os.close(fd)
        try:
            shutil.copy2(src / name, tmp)
            os.replace(tmp, out)
        finally:
            Path(tmp).unlink(missing_ok=True)


def replace_program(root, src, original, replacement):
    copy_program(src, root, replacement)
    for name in original - replacement:
        path = root / name
        if path.resolve() != path:
            raise ValueError("程序路径已变更")
        path.unlink(missing_ok=True)


def write_json(path, value):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False), "utf8")
    os.replace(temp, path)


def busy(db):
    return db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running','stopping','waiting_user') "
                      "OR exit_guard IS NOT NULL LIMIT 1").fetchone() is not None


def verify_start(root, snapshot):
    # Run the new code in a fresh interpreter on a disposable copy. Never dispatch real tasks.
    with tempfile.TemporaryDirectory(dir=snapshot) as test:
        db = snapshot / "data" / "rooms.sqlite"
        if db.exists():
            shutil.copy2(db, Path(test) / "rooms.sqlite")
        result = subprocess.run([sys.executable, "-E", "-X", "utf8", "-B", "-c",
                                 "from main import main; from updater import probe; probe()", test], cwd=root,
                                timeout=60, capture_output=True)
        if result.returncode or b"WORKBENCH_READY" not in result.stdout:
            raise ValueError("新版启动或存档兼容性检查失败")


def probe():
    from backend.room_app import RoomService, instance_id, make_server
    from http.client import HTTPConnection
    from threading import Thread

    data = Path(sys.argv[1])
    service = RoomService(data, verify_only=True)
    try:
        if service.db.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("存档检查失败")
        with make_server(service, 0) as server:
            thread = Thread(target=server.handle_request, daemon=True)
            thread.start()
            client = HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            try:
                client.request("GET", "/api/clock")
                resp = client.getresponse()
                if resp.status != 200 or resp.getheader("X-Workbench-Instance") != instance_id(data):
                    raise ValueError("服务检查失败")
                resp.read()
            finally:
                client.close()
            thread.join(5)
        print("WORKBENCH_READY")
    finally:
        service.db.close()
        service.guard.close()


def prepare(root, folder, expected=None, rollback=False):
    """Pin the selected commit or validate the entire ZIP before stopping the web service."""
    method = releases.installation(root)
    current = releases.version(root)
    if rollback:
        last = root / ".workbench-updates" / "last.json"
        if not last.is_file():
            raise ValueError("没有可回滚的更新记录")
        record = json.loads(last.read_text("utf8"))
        if (record["to"] != current or record["method"] != method
                or not re.fullmatch(r"backup-[\w-]+", record["snapshot"])):
            raise ValueError("当前安装已变化，不能套用旧回滚记录")
        previous = last.parent / record["snapshot"]
        target = record["from"]
    else:
        info, release = releases.check(root)
        if info["status"] != "update":
            if expected:
                raise ValueError("版本状态已变化，请重新检查")
            return None
        target = info["latest"]
        if expected and target != expected:
            raise ValueError("最新版本已变化，请重新检查并确认")
    plan = dict(method=method, current=current, target=target, rollback=rollback)
    if method == "git":
        before = clean_head(root)
        if rollback:
            after = record["before"]
            if before != record["after"] or not re.fullmatch("[a-f0-9]{40}", after):
                raise ValueError("更新后有新提交，无法自动回滚")
        else:
            # Fetch no local tags. A stale or republished tag must not silently change our target.
            git(root, "fetch", "--no-tags", "--quiet", releases.GITHUB + ".git", "refs/tags/v" + target)
            after = git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
            git(root, "merge-base", "--is-ancestor", before, after)
            paths = git(root, "diff", "--no-renames", "--name-only", "-z", before, after)
            if not all(managed(path) for path in paths.split("\0") if path):
                raise ValueError("目标版本修改了程序清单范围以外的文件，请手动检查")
        if git(root, "show", after + ":VERSION") != target:
            raise ValueError("Git 版本和发布标签不匹配")
        plan.update(before=before, after=after)
    else:
        original = inventory(root)
        if rollback:
            src = previous / "program"
            replacement = inventory(src)
            if releases.version(src) != target:
                raise ValueError("备份版本不匹配")
        else:
            src = folder / "staged"
            src.mkdir()
            releases.download(release, method, folder / "release.zip")
            replacement = unpack(folder / "release.zip", src, target)
        plan.update(src=src, original=original, replacement=replacement)
    return plan


def apply(root, data, plan):
    from backend.room_app import data_lock

    store = root / ".workbench-updates"
    if (store.resolve() != store or root.is_relative_to(data) or data.is_relative_to(store)
            or data.is_relative_to(root / ".git")):
        raise ValueError("程序、存档和备份目录不能互相覆盖")
    if (data / "rooms.sqlite").is_symlink():
        raise ValueError("存档数据库不能使用符号链接")
    if not data.is_dir() or not (data / "rooms.sqlite").is_file():
        raise ValueError("未找到既有存档，请先启动工作台或用 --data 指定实际存档")
    store.mkdir(mode=0o700, exist_ok=True)
    is_git = plan["method"] == "git"
    with data_lock(store), data_lock(data):
        if releases.version(root) != plan["current"]:
            raise ValueError("本机版本已变更，请重新检查")
        if data.is_relative_to(root) and data.relative_to(root).parts[0] in TOP | {".runtime"}:
            raise ValueError("请把存档放在 .room-data 或工作台目录外")
        if is_git:
            if clean_head(root) != plan["before"]:
                raise ValueError("本地提交已变更，请重新检查")
        else:
            if inventory(root) != plan["original"] or inventory(plan["src"]) != plan["replacement"]:
                raise ValueError("程序文件已变更，请重新检查")
            for name in plan["replacement"] - plan["original"]:
                path = root / name
                if path.exists() or path.resolve() != path:
                    raise ValueError(f"本地已有同名文件，已保留：{name}")
        db = sqlite3.connect((data / "rooms.sqlite").as_uri() + "?mode=rw", uri=True)
        try:
            if busy(db):
                raise ValueError("有任务在执行、排队或等待答复，请完成或停止任务后更新")
            if db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                raise ValueError("数据库正在使用，无法备份")
        finally:
            db.close()
        snap = Path(tempfile.mkdtemp(dir=store, prefix="backup-" + time.strftime("%Y%m%d-%H%M%S-")))
        print(f"备份存档到 {snap}", flush=True)
        shutil.copytree(data, snap / "data", symlinks=True,
                        ignore=lambda folder, names: ["service.lock"] if Path(folder) == data else [])
        if not is_git:
            copy_program(root, snap / "program", plan["original"])
        record = {"from":plan["current"], "to":plan["target"], "method":plan["method"], "snapshot":snap.name,
                  "before":plan.get("before"), "after":plan.get("after"), "data":str(data)}
        write_json(snap / "restore.json", record)
        try:
            if is_git:
                if plan["rollback"]:
                    git(root, "reset", "--keep", plan["after"])
                else:
                    git(root, "merge", "--ff-only", plan["after"])
                if clean_head(root) != plan["after"]:
                    raise ValueError("安装后的提交与目标不一致")
            else:
                replace_program(root, plan["src"], plan["original"], plan["replacement"])
                inventory(root)
            if releases.version(root) != plan["target"]:
                raise ValueError("安装后的版本与目标不一致")
            verify_start(root, snap)
            write_json(store / "last.json", record)
        except BaseException:
            print("验证失败，正在恢复原程序。原存档未用于试运行。", flush=True)
            if is_git:
                if git(root, "rev-parse", "HEAD") == plan["after"]:
                    git(root, "reset", "--keep", plan["before"])
            else:
                replace_program(root, snap / "program", plan["replacement"], plan["original"])
            raise
        print(f"已切换到 v{plan['target']}，验证通过。", flush=True)
        return snap


def cli(args):
    try:
        if args.check:
            if args.action != "update":
                raise ValueError("--check 只能与 update 一起使用")
            info, _ = releases.check()
            print(f"当前 v{info['version']} · 最新正式版 v{info['latest']} · {info['method']}")
            print("可运行 workbench update 安装更新" if info["status"] == "update" else "无需更新")
            return
        with tempfile.TemporaryDirectory(prefix="workbench-update-") as temp:
            plan = prepare(ROOT, Path(temp), rollback=args.action == "rollback")
            if plan:
                apply(ROOT, args.data.resolve(), plan)
                print("请从原目录重新启动工作台。")
            else:
                print("无需更新。")
    except ERRORS as exc:
        raise SystemExit(f"未完成操作，{exc}") from None
