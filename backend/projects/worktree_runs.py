"""Stage parallel changes on separate Git branches; publish only a clean fast-forward."""

import os
import subprocess
from pathlib import Path


def git(cwd, *args):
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
        encoding="utf8",
        errors="replace",
        timeout=90,
        env=dict(os.environ, GIT_TERMINAL_PROMPT="0"),
    )
    if proc.returncode:
        raise ValueError((proc.stderr or proc.stdout or "Git 操作失败").strip()[:1600])
    return proc.stdout.strip()


def head(cwd):
    if Path(git(cwd, "rev-parse", "--show-toplevel")).resolve() != cwd.resolve():
        raise ValueError("并行写入需要以项目目录为根的 Git 仓库")
    return git(cwd, "rev-parse", "--verify", "HEAD")


def clean(cwd):
    if git(cwd, "status", "--porcelain"):
        raise ValueError("请先处理项目目录中的未提交变更")


def worktree_path(root, rid, run_id):
    return root / "worktrees" / rid / str(run_id)


def checkout(root, cwd, rid, run_id, baseline):
    path = worktree_path(root, rid, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    branch = f"room/{rid}/{run_id}"
    if not path.exists():
        git(cwd, "worktree", "add", "-b", branch, str(path), baseline)
    if git(path, "branch", "--show-current") != branch:
        raise ValueError("工作树分支与运行记录不一致")
    return path, branch


def commit(path):
    git(path, "add", "--all")
    if git(path, "diff", "--cached", "--name-only"):
        git(path, "commit", "-m", "记录群聊成员的实现")
    return git(path, "rev-parse", "HEAD")


def integrate(root, cwd, rid, contract, baseline, tips, *, resume=False):
    current = head(cwd)
    if current != baseline:
        staging = worktree_path(root, rid, f"merge-{contract}")
        if (resume and staging.is_dir() and head(staging) == current
                and git(staging, "branch", "--show-current") == f"room/{rid}/merge-{contract}"
                and all(git(staging, "merge-base", current, tip) == tip for tip in tips)):
            clean(cwd)
            return current
        raise ValueError("项目 HEAD 已改变，请核对工作树并手动合并")
    clean(cwd)
    staging, branch = checkout(root, cwd, rid, f"merge-{contract}", baseline)
    if (Path(git(staging, "rev-parse", "--absolute-git-dir")) / "MERGE_HEAD").exists():
        raise ValueError(f"请在 {staging} 解决冲突并提交，再重试合并")
    for tip in tips:
        git(staging, "merge", "--no-edit", tip)
    clean(staging)
    clean(cwd)
    if head(cwd) != baseline:
        raise ValueError("合并前项目 HEAD 已改变")
    git(cwd, "merge", "--ff-only", branch)
    return git(cwd, "rev-parse", "HEAD")
