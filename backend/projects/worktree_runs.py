"""Isolate parallel writers in a local snapshot and apply only their merged delta."""

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from backend.paths import SESSION_DIR, is_session_path
from backend.projects.workspace_files import SNAPSHOT_SKIP

EXCLUDES = tuple(f"{name}/" for name in sorted(SNAPSHOT_SKIP | {".room-data", "pytest-of-*", f"**/{SESSION_DIR}"}))


def git(cwd, *args):
    return _git_bytes(cwd, *args).decode("utf8", "replace").strip()


def _git_bytes(cwd, *args, data=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    proc = subprocess.run(
        [
            "git",
            "-c",
            f"core.hooksPath={os.devnull}",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=Room Agent",
            "-c",
            "user.email=room@localhost",
            "-C",
            str(cwd),
            *args,
        ],
        capture_output=True,
        input=data,
        timeout=90,
        env=env,
    )
    if proc.returncode:
        message = (proc.stderr or proc.stdout).decode("utf8", "replace").strip()
        raise ValueError(message[:1600] or "Git 操作失败")
    return proc.stdout


def head(cwd):
    try:
        root = Path(git(cwd, "rev-parse", "--show-toplevel")).resolve()
    except ValueError as exc:
        if "not a git repository" not in str(exc).lower():
            raise
        root = None
    if root != cwd.resolve():
        # Never silently change the workspace or initialise a repository in a parent directory.
        children = []
        for child in cwd.iterdir():
            if child.is_dir() and (child / ".git").exists():
                children.append(child.name)
                if len(children) == 3:
                    break
        hint = "。检测到子目录仓库：" + "、".join(children) if children else ""
        raise ValueError(f"项目目录「{cwd.name}」不是 Git 仓库根目录{hint}。请用实际仓库根目录打开项目")
    try:
        return git(cwd, "rev-parse", "--verify", "HEAD")
    except ValueError as exc:
        raise ValueError("无法读取 Git 基线，请确认仓库已有提交。" + str(exc)) from exc


def _file_list(names):
    shown = "、".join(names[:12])
    return shown if len(names) <= 12 else f"{shown}，另有 {len(names) - 12} 个文件"


def clean(cwd, *, merge_head=None, tips=(), seats=()):
    # Porcelain -z keeps Unicode and spaces intact. Avoid the second path field
    # of rename records so each entry has one status and one path.
    raw = _git_bytes(cwd, "status", "--porcelain", "--no-renames", "-z")
    changes = [(r[:2], r[3:]) for r in raw.decode("utf8", "replace").split("\0") if r]
    if merge_head is None:
        if changes:
            raise ValueError("主目录有未提交的修改：" + _file_list([name for _, name in changes]))
        return
    merging = merge_head.exists()
    conflicts = [(code, name) for code, name in changes if "U" in code or code in ("AA", "DD")]
    if conflicts:
        left, right = "暂存分支", "待合入分支"
        incoming = merge_head.read_text("utf8").strip() if merging else None
        if incoming and incoming in tips:
            index = tips.index(incoming)
            parties = [f"@{seats[n]}" if n < len(seats) else f"第 {n + 1} 席" for n in range(index + 1)]
            right = parties[-1]
            if index:
                left = parties[0] if index == 1 else "已合入方（" + "、".join(parties[:-1]) + "）"
        actions = {"UU": "双方修改", "AA": "双方新增", "DD": "双方删除",
                   "DU": f"{left} 删除，{right} 修改", "UD": f"{left} 修改，{right} 删除",
                   "AU": f"{left} 新增", "UA": f"{right} 新增"}
        files = [f"{name}（{actions[code]}）" for code, name in conflicts]
        raise ValueError(f"席位间文件冲突：{left} 和 {right} 在 {len(files)} 个文件上有冲突。{_file_list(files)}")
    if changes or merging:
        files = _file_list([name for _, name in changes])
        message = "合并仍在等待提交" if merging else "仍有未提交的修改"
        raise ValueError(f"暂存工作树待提交：{message}" + (f"。{files}" if files else ""))


def worktree_path(root, rid, run_id):
    return root / "worktrees" / rid / str(run_id)


def _files(folder, cache, data_root):
    # Use each repository's own ignore rules and tracked paths. For a plain
    # directory use the empty cache index, never a repository above the project.
    args = () if (folder / ".git").exists() else (f"--git-dir={cache}", f"--work-tree={folder}")
    skip = [f"--exclude={pattern}" for pattern in EXCLUDES]
    if data_root.is_relative_to(folder):
        skip.append(f"--exclude=/{data_root.relative_to(folder).as_posix()}/")
    paths = _git_bytes(folder, *args, "ls-files", "-z", "--cached", "--others", "--deduplicate",
                       "--exclude-standard", *skip)
    for name in paths.decode("utf8").split("\0"):
        if not name or is_session_path(name):  # Git ignores do not cover already tracked files.
            continue
        path = folder / name
        if data_root.is_relative_to(folder) and path.is_relative_to(data_root):
            continue
        if path.is_symlink() or path.is_junction() or path.resolve() != path:
            continue
        if path.is_file():
            yield path
        elif path.is_dir() and (path / ".git").exists():
            yield from _files(path, cache, data_root)


def snapshot(root, cwd, rid):
    """Record on-disk contents, including drafts, without changing the user's Git index."""
    cwd, root = cwd.resolve(strict=True), root.resolve()
    if not cwd.is_dir() or cwd == root:
        raise ValueError("请检查项目目录和工作台数据目录")
    key = uuid.uuid4().hex
    cache = worktree_path(root, rid, f"snapshot-{key}.git")
    if not cache.resolve().is_relative_to(root / "worktrees"):
        raise ValueError("本地快照目录超出工作台存档范围")
    cache.mkdir(parents=True)
    try:
        git(cache, "init", "--bare", "--template=", "-q")
        # Preserve exact bytes even on Windows and never invoke project LFS filters.
        (cache / "info").mkdir(exist_ok=True)
        (cache / "info" / "attributes").write_text("* -text -filter -ident -working-tree-encoding\n", "utf8")
        (cache / "info" / "exclude").write_text("\n".join(EXCLUDES) + "\n", "utf8")
        (cache / "source").write_text(str(cwd), "utf8")
        with tempfile.TemporaryDirectory(dir=cache) as tmp:
            for path in _files(cwd, cache, root):
                dest = Path(tmp) / path.relative_to(cwd)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy(path, dest)
            args = (f"--git-dir={cache}", f"--work-tree={tmp}")
            git(tmp, *args, "add", "--force", "--all")
            git(tmp, *args, "commit", "--allow-empty", "-qm", "并行开始前的本地快照")
        return f"local:{key}:{git(cache, 'rev-parse', 'HEAD')}"
    except Exception:
        shutil.rmtree(cache, ignore_errors=True)
        raise


def _base(root, cwd, rid, baseline):
    if not baseline.startswith("local:"):
        return cwd, baseline  # Existing worktrees created before local snapshots.
    match = re.fullmatch(r"local:([0-9a-f]{32}):([0-9a-f]{40}|[0-9a-f]{64})", baseline)
    if not match:
        raise ValueError("本地快照编号无效")
    cache = worktree_path(root, rid, f"snapshot-{match[1]}.git")
    if not (cache / "HEAD").is_file() or not (cache / "source").is_file():
        raise ValueError("本地快照缺失，请检查工作台存档")
    if Path((cache / "source").read_text("utf8")) != cwd.resolve(strict=True):
        raise ValueError("项目目录已改变，不能写回其他项目")
    return cache, match[2]


def checkout(root, cwd, rid, run_id, baseline):
    local = baseline.startswith("local:")
    cwd, baseline = _base(root, cwd, rid, baseline)
    path = worktree_path(root, rid, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    branch = f"room/{rid}/{run_id}"
    if not path.exists():
        git(cwd, "worktree", "add", "-b", branch, str(path), baseline)
    if git(path, "branch", "--show-current") != branch:
        raise ValueError("工作树分支与运行记录不一致")
    if local and Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != cwd.resolve():
        raise ValueError("工作树与并行快照不一致")
    return path, branch


def commit(path):
    git(path, "add", "--all", "--", ".", f":(exclude,icase,glob)**/{SESSION_DIR}/**")
    staged = _git_bytes(path, "diff", "--cached", "--name-only", "--no-renames", "-z")
    if any(is_session_path(name) for name in staged.decode("utf8", "replace").split("\0")):
        raise ValueError("暂存区已包含本地会话，无法提交。")
    if staged:
        git(path, "commit", "-m", "记录群聊成员的实现")
    return git(path, "rev-parse", "HEAD")


def _blob(path, width):
    if not path.exists():
        return "0" * width
    if not path.is_file():
        raise ValueError(f"本地路径不是普通文件：{path}")
    digest = hashlib.new("sha1" if width == 40 else "sha256")
    with path.open("rb") as stream:
        digest.update(f"blob {os.fstat(stream.fileno()).st_size}\0".encode())
        while chunk := stream.read(256 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _write_back(root, cwd, cache, base, merged):
    """Preflight the entire delta before writing. Never stage files in the source project."""
    cwd, root = cwd.resolve(strict=True), root.resolve()
    diff = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", base, merged)
    raw = _git_bytes(cache, *diff, "--raw", "--no-abbrev", "-z")
    fields = iter(raw.decode("utf8").split("\0"))
    conflicts, pending = [], {}
    already_applied = False
    for record in fields:
        if not record:
            break
        old_mode, new_mode, before, after, _ = record[1:].split()
        name = next(fields)
        path = cwd / name
        if (not path.is_relative_to(cwd) or ".." in path.parts or path.resolve() != path or is_session_path(name)
                or path.is_symlink() or path.is_junction() or ".git" in name.casefold().split("/")
                or (root.is_relative_to(cwd) and path.is_relative_to(root))
                or {old_mode, new_mode} - {"000000", "100644", "100755"}):
            raise ValueError(f"不能自动写回链接或特殊路径：{name}")
        actual = _blob(path, len(before))
        if actual == after and before != after:
            already_applied = True
            continue  # Recovery after writing files but before storing the receipt.
        if actual != before:
            conflicts.append(name)
        else:
            pending[name] = after
    if conflicts:
        raise ValueError(f"主目录文件已变化：并行期间有 {len(conflicts)} 个文件被修改，未写回。{_file_list(conflicts)}")
    if pending:
        # Avoid Windows command-line length limits for a large initial writeback.
        paths = pending if already_applied else ()
        patch = _git_bytes(cache, "--literal-pathspecs", *diff, "--binary", "--full-index", "--no-color",
                           "--src-prefix=a/", "--dst-prefix=b/", "--", *paths)
        _git_bytes(cwd, f"--git-dir={cache}", f"--work-tree={cwd}", "apply", "--whitespace=nowarn", data=patch)
        missing = [name for name, oid in pending.items() if _blob(cwd / name, len(oid)) != oid]
        if missing:
            raise ValueError("本地写回未完成，请核对文件：" + "、".join(missing))


def integrate(root, cwd, rid, contract, baseline, tips, *, resume=False, seats=()):
    repo, base = _base(root, cwd, rid, baseline)
    local = baseline.startswith("local:")
    if not local and (current := head(cwd)) != baseline:
        staging = worktree_path(root, rid, f"merge-{contract}")
        if (resume and staging.is_dir() and head(staging) == current
                and git(staging, "branch", "--show-current") == f"room/{rid}/merge-{contract}"
                and all(git(staging, "merge-base", current, tip) == tip for tip in tips)):
            clean(cwd)
            return current
        raise ValueError("项目 HEAD 已改变，请核对工作树并手动合并")
    if not local:
        clean(cwd)
    staging, branch = checkout(root, cwd, rid, f"merge-{contract}", baseline)
    merge_head = Path(git(staging, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD"
    if merge_head.exists():
        clean(staging, merge_head=merge_head, tips=tips, seats=seats)
        # Someone finished the pending merge during the check. Do not skip
        # any remaining seats or write back an unverified intermediate tip.
        raise ValueError("暂存工作树的合并状态已变化，请核对最新提交")
    for tip in tips:
        try:
            git(staging, "merge", "--no-edit", tip)
        except ValueError:
            clean(staging, merge_head=merge_head, tips=tips, seats=seats)
            raise
    clean(staging, merge_head=merge_head, tips=tips, seats=seats)
    if local:
        merged = head(staging)
        _write_back(root, cwd, repo, base, merged)
        return merged
    clean(cwd)
    if head(cwd) != baseline:
        raise ValueError("合并前项目 HEAD 已改变")
    git(cwd, "merge", "--ff-only", branch)
    return git(cwd, "rev-parse", "HEAD")
