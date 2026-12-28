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


def _git_bytes(cwd, *args, data=None, index=None):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0")
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    if index:
        env["GIT_INDEX_FILE"] = str(index)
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


def _files(folder, cache, data_root, index):
    # Use each repository's own ignore rules and tracked paths. For a plain
    # directory use the empty cache index, never a repository above the project.
    args = () if (folder / ".git").exists() else (f"--git-dir={cache}", f"--work-tree={folder}")
    skip = [f"--exclude={pattern}" for pattern in EXCLUDES]
    if data_root.is_relative_to(folder):
        skip.append(f"--exclude=/{data_root.relative_to(folder).as_posix()}/")
    paths = _git_bytes(folder, *args, "ls-files", "-z", "--cached", "--others", "--deduplicate",
                       "--exclude-standard", *skip, index=index if args else None)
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
            yield from _files(path, cache, data_root, index)


def _disk_tree(root, cwd, cache):
    # Every scan has its own empty index, including plain directories with .gitignore.
    with tempfile.TemporaryDirectory(dir=cache) as tmp:
        index, folder = Path(tmp) / "index", Path(tmp) / "files"
        folder.mkdir()
        for path in _files(cwd, cache, root, index):
            dest = folder / path.relative_to(cwd)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, dest)
        args = (f"--git-dir={cache}", f"--work-tree={folder}")
        _git_bytes(folder, *args, "add", "--force", "--all", index=index)
        return _git_bytes(cache, "write-tree", index=index).decode().strip()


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
        tree = _disk_tree(root, cwd, cache)
        base = git(cache, "commit-tree", tree, "-m", "并行开始前的本地快照")
        git(cache, "update-ref", "HEAD", base)
        return f"local:{key}:{base}"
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


def _local(root, cwd, rid, baseline, *tips):
    if not baseline.startswith("local:"):
        raise ValueError("此操作仅支持本地快照")
    cache, base = _base(root, cwd, rid, baseline)
    for tip in tips:
        if not isinstance(tip, str) or len(tip) != len(base) or not re.fullmatch("[0-9a-f]+", tip):
            raise ValueError("快照提交编号无效")
        if git(cache, "merge-base", base, tip) != base:
            raise ValueError("提交与并行快照不一致")
    return cache, base


def capture(root, cwd, rid, baseline):
    """Pin the current project contents alongside the original snapshot in the same cache."""
    cache, base = _local(root, cwd, rid, baseline)
    tree = _disk_tree(root.resolve(), cwd.resolve(strict=True), cache)
    if tree == git(cache, "rev-parse", base + "^{tree}"):
        return base
    ref = f"refs/workbench/snapshots/{tree}"
    if existing := git(cache, "for-each-ref", "--format=%(objectname)", ref):
        return existing
    tip = git(cache, "commit-tree", tree, "-p", base, "-m", "合并前的项目快照")
    git(cache, "update-ref", ref, tip)
    return tip


def retain_backup(root, cwd, rid, baseline, key, current):
    """Keep a named local branch of the working directory before an explicit rollback."""
    cache, _ = _local(root, cwd, rid, baseline, current)
    branch = f"room/{rid}/{key}-backup"
    git(cache, "branch", branch, current)
    return branch


def _trees(root, cwd, rid, baseline, left, right):
    cache, _ = _local(root, cwd, rid, baseline, left, right)
    before, after = git(cache, "rev-parse", left + "^{tree}", right + "^{tree}").splitlines()
    return cache, before, after


def same_tree(root, cwd, rid, baseline, left, right):
    """A captured project and a seat's commit can have identical contents but different ancestry."""
    _, before, after = _trees(root, cwd, rid, baseline, left, right)
    return before == after


def checkout(root, cwd, rid, run_id, baseline, *, start=None):
    local = baseline.startswith("local:")
    cwd, baseline = _base(root, cwd, rid, baseline)
    path = worktree_path(root, rid, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    branch = f"room/{rid}/{run_id}"
    if not path.exists():
        git(cwd, "worktree", "add", "-b", branch, str(path), start or baseline)
    if git(path, "branch", "--show-current") != branch:
        raise ValueError("工作树分支与运行记录不一致")
    if local and Path(git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")).resolve() != cwd.resolve():
        raise ValueError("工作树与并行快照不一致")
    return path, branch


def _stage(path):
    git(path, "add", "--all", "--", ".", f":(exclude,icase,glob)**/{SESSION_DIR}/**")
    staged = _git_bytes(path, "diff", "--cached", "--name-only", "--no-renames", "-z")
    if any(is_session_path(name) for name in staged.decode("utf8", "replace").split("\0")):
        raise ValueError("暂存区已包含本地会话，无法提交。")
    return staged


def commit(path):
    if _stage(path):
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


def _changes(root, cwd, cache, diff):
    """Validate all paths before materializing any part of a diff."""
    raw = _git_bytes(cache, *diff, "--raw", "--no-abbrev", "-z")
    fields = iter(raw.decode("utf8").split("\0"))
    changes = []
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
        changes.append((name, path, before, after))
    return changes


def _write_back(root, cwd, cache, base, merged, *, verify_only=False):
    """Preflight the entire delta before writing. Never stage files in the source project."""
    cwd, root = cwd.resolve(strict=True), root.resolve()
    diff = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", base, merged)
    conflicts, pending = [], {}
    already_applied = False
    for name, path, before, after in _changes(root, cwd, cache, diff):
        actual = _blob(path, len(before))
        if actual == after and (before != after or verify_only):
            already_applied = True
            continue  # Recovery after writing files but before storing the receipt.
        if verify_only or actual != before:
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


def _resolution(root, cwd, rid, baseline, key, left, right, *, create=False):
    cache, base = _local(root, cwd, rid, baseline, left, right)
    if not isinstance(key, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", key):
        raise ValueError("合并工作树编号无效")
    path = worktree_path(root.resolve(), rid, key)
    if path.resolve() != path or (not create and not path.is_dir()):
        raise ValueError("合并工作树缺失或路径已变化")
    branches = [f"room/{rid}/{key}-{side}" for side in ("left", "right")]
    info = {}
    if create:
        # Check the initial checkout too. Both sides may contain the same unsafe path.
        if left != base:
            _changes(root.resolve(), cwd.resolve(), cache, ("diff", "--no-renames", base, left))
        changes = _changes(root.resolve(), cwd.resolve(), cache, ("diff", "--no-renames", left, right))
        info = dict(left_branch=branches[0], right_branch=branches[1], files=[name for name, *_ in changes])
    for branch, tip in zip(branches, (left, right)):
        pinned = git(cache, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}")
        if not pinned and create and not path.exists():
            git(cache, "branch", branch, tip)
        elif pinned != tip:
            raise ValueError("保留分支与合并记录不一致")
    staging, _ = checkout(root, cwd, rid, key, baseline, start=left)
    pending = Path(git(staging, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD"
    current = head(staging)
    if pending.exists():
        if current != left or pending.read_text("utf8").strip() != right:
            raise ValueError("暂存工作树的合并来源已改变")
    elif create and current == left:
        try:
            git(staging, "merge", "--no-commit", "--no-ff", "--no-edit", right)
        except ValueError:
            if not pending.exists() or not _unmerged(staging):
                raise
    elif any(git(staging, "merge-base", current, tip) != tip for tip in (left, right)):
        raise ValueError("暂存工作树未包含两个合并分支")
    return cache, base, staging, pending, info


def _unmerged(staging):
    raw = _git_bytes(staging, "diff", "--name-only", "--diff-filter=U", "-z")
    return [name for name in raw.decode("utf8").split("\0") if name]


def prepare_resolution(root, cwd, rid, baseline, key, left, right):
    """Retain both choices and let the designated seat work on a third branch."""
    _, _, staging, _, info = _resolution(root, cwd, rid, baseline, key, left, right, create=True)
    return dict(info, conflicts=_unmerged(staging))


def finalize_resolution(root, cwd, rid, baseline, key, left, right):
    """Commit an edited merge only in the scratch worktree. Keep failed attempts retryable."""
    cache, base, staging, pending, _ = _resolution(root, cwd, rid, baseline, key, left, right)
    if unresolved := _unmerged(staging):
        # AUTO_MERGE is the exact tree left by Git, including conflict markers and
        # binary/modify-delete choices. Unedited choices require explicit git add/rm.
        try:
            edited = _git_bytes(staging, "diff", "--no-renames", "--name-only", "-z", "AUTO_MERGE", "--")
        except ValueError:
            edited = b""  # Older Git versions require explicit staging.
        unchanged = sorted(set(unresolved) - set(edited.decode("utf8").split("\0")))
        if unchanged:
            raise ValueError("仍有未处理的冲突，请修改或用 git add/rm 确认：" + _file_list(unchanged))
    staged = _stage(staging)
    tree = git(staging, "write-tree")
    # Validate the proposed tree even if the seat already committed changes itself.
    diff = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv", base, tree)
    _changes(root.resolve(), cwd.resolve(), cache, diff)
    patch = _git_bytes(cache, *diff, "--no-color", "-U0")
    if re.search(rb"(?m)^\+(?:<{7,}|>{7,}|\|{7,}|={7})(?:[ \t\r]|$)", patch):
        raise ValueError("仍有文件包含合并冲突标记，请先解决冲突")
    if staged or pending.exists():
        git(staging, "commit", "-m", "合并两个保留分支")
    clean(staging, merge_head=pending)
    return head(staging)


def publish(root, cwd, rid, baseline, expected, target):
    """Recheck the entire project, then apply only the selected branch's delta."""
    cache, before, after = _trees(root, cwd, rid, baseline, expected, target)
    actual = _disk_tree(root.resolve(), cwd.resolve(strict=True), cache)
    if actual not in (before, after):
        raise ValueError("主目录文件已再次变化，未写回。请核对最新项目快照")
    # A target-tree match can hide files that just became ignored. Verify each
    # destination without touching those files on a possible receipt replay.
    _write_back(root, cwd, cache, expected, target, verify_only=actual == after)


def integrate(root, cwd, rid, contract, baseline, tips, *, resume=False, seats=(), stage_only=False):
    repo, base = _base(root, cwd, rid, baseline)
    local = baseline.startswith("local:")
    if stage_only and not local:
        raise ValueError("仅本地快照支持暂存合并")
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
        if not stage_only:
            _write_back(root, cwd, repo, base, merged)
        return merged
    clean(cwd)
    if head(cwd) != baseline:
        raise ValueError("合并前项目 HEAD 已改变")
    git(cwd, "merge", "--ff-only", branch)
    return git(cwd, "rev-parse", "HEAD")
