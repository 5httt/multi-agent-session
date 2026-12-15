"""Import Skill folders and dispatch the directories selected for each seat and stage."""

import lzma
import re
import shutil
import stat
import tempfile
import threading
import zipfile
import zlib
from pathlib import Path

from backend.agents.native_history import client_home
from backend.projects.library_storage import relative_folder
from backend.workbench import ApiError, fields, project_name


STAGES = {
    "idea": "讨论起草", "critique": "讨论评议", "judge": "讨论裁判", "summary": "方案汇总",
    "alignment": "想法对齐", "scope_review": "范围判定", "backend": "后端写入",
    "review": "代码审查", "frontend": "前端写入", "single": "单人实施", "worktree": "并行实施",
    "direct": "定向任务", "direct_review": "定向审查",
}
CLASSIC = {"intake": "idea", "debate": "critique", "synthesis": "summary"}
SHARED = "library:shared"
ARCHIVE_EXTENSIONS = (".zip", ".skill")
MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 4096
_publish_lock = threading.Lock()


def directories(work, library=None):
    roots = {SHARED: library} if library is not None else {}
    if work is None:
        return roots
    homes = {".agents": Path.home() / ".agents", ".codex": client_home("gpt"),
             ".claude": client_home("claude"), ".gemini": client_home("gemini")}
    roots.update({f"{source}:{family}": (work / family if source == "project" else home.resolve()) / "skills"
                  for source in ("project", "local") for family, home in homes.items()})
    return roots


def skill_folder(roots, key):
    family, _, name = key.partition("/")
    parts = name.split("/")
    if (family not in roots or len(parts) > 2 or (len(parts) == 2 and parts[0] != ".system")
            or parts[-1].startswith(".") or parts[-1] == "__pycache__"
            or any(not p or p in (".", "..") or Path(p).name != p or ":" in p or "\\" in p for p in parts)):
        return None
    folder = roots[family].joinpath(*parts)
    if folder.is_dir() and not folder.is_symlink() and not folder.is_junction() and folder.resolve() == folder:
        return folder
    return None


def folders(work, library=None):
    roots = directories(work, library)
    for family, base in roots.items():
        for pattern in ("*", ".system/*"):
            for folder in sorted(base.glob(pattern)):
                key = f"{family}/{folder.relative_to(base).as_posix()}"
                if skill_folder(roots, key):
                    yield key, folder


def metadata(header):
    if not header.startswith("---\n"):
        return {}
    return {k: v.strip().strip("\"'") for k, v in
            re.findall(r"^(name|description):[ \t]*(.+)$", header.split("\n---", 1)[0], re.M)}


def catalog_item(key, folder):
    return dict(skill_id=key, source=key.split(":", 1)[0], name=folder.name, description="", path=str(folder))


def catalog(work, library=None):
    return dict(skills=[catalog_item(key, folder) for key, folder in folders(work, library)], stages=STAGES)


def copy_resource(source, target):
    if source.is_symlink() or source.is_junction():
        raise ApiError(400, f"Skill 包含链接，无法导入 {source.name}")
    if source.is_dir():
        target.mkdir()
        for child in source.iterdir():
            if child.name != ".git":
                copy_resource(child, target / child.name)
    elif source.is_file():
        shutil.copy2(source, target)
    else:
        raise ApiError(400, f"Skill 包含无法读取的文件 {source.name}")


def unpack_skill(source, package):
    if source.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ApiError(413, "Skill 压缩包超过 64 MiB")
    try:
        with zipfile.ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ARCHIVE_ENTRIES or sum(i.file_size for i in entries) > MAX_EXPANDED_BYTES:
                raise ApiError(413, "Skill 压缩包最多 4096 项，解压后最多 256 MiB")
            seen = set()
            for info in entries:
                name = info.orig_filename.replace("\\", "/")
                while name.startswith("./"):
                    name = name[2:]
                if not name:
                    continue
                try:
                    path = relative_folder(name.removesuffix("/"))
                except ApiError as exc:
                    raise ApiError(400, "Skill 压缩包包含无效的相对路径") from exc
                kind = stat.S_IFMT(info.external_attr >> 16)
                if not path or kind not in (0, stat.S_IFREG, stat.S_IFDIR) or info.external_attr & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ApiError(400, "Skill 压缩包只能包含普通文件和目录")
                if any(part.casefold() in (".git", "__macosx", ".ds_store") for part in path.split("/")):
                    continue
                if path.casefold() in seen:
                    raise ApiError(400, "Skill 压缩包内有重名路径")
                seen.add(path.casefold())
                target = package / path
                if name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.open(info) as inp, target.open("xb") as out:
                        shutil.copyfileobj(inp, out)
                    if info.create_system == 3 and (execute := (info.external_attr >> 16) & 0o111):
                        target.chmod(target.stat().st_mode | execute)
    except (zipfile.BadZipFile, EOFError, RuntimeError, OSError, zlib.error, lzma.LZMAError) as exc:
        raise ApiError(400, f"无法解压 Skill 压缩包：{exc}") from exc
    children = list(package.iterdir())
    if len(children) == 1 and children[0].is_dir() and children[0].name.casefold() == source.stem.casefold():
        return children[0]
    return package


def import_archive_upload(library, stream, length, query):
    fields(query, ("name", "slug"))
    name = query.get("name", "skill.zip")
    if not name or "/" in name or "\\" in name or Path(name).suffix.lower() not in ARCHIVE_EXTENSIONS:
        raise ApiError(400, "请选择 .zip 或 .skill 压缩包")
    relative_folder(name)
    if not 0 < length <= MAX_ARCHIVE_BYTES:
        raise ApiError(413, "请选择不超过 64 MiB 的非空 Skill 压缩包")
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / name
        with source.open("xb") as out:
            remaining = length
            while remaining:
                chunk = stream.read(min(256 * 1024, remaining))
                if not chunk:
                    raise ApiError(400, "Skill 压缩包上传不完整")
                out.write(chunk)
                remaining -= len(chunk)
        data = {"path": str(source)}
        if "slug" in query:
            data["slug"] = query["slug"]
        return import_skill(library, data)


def import_skill(library, data):
    fields(data, ("path", "content", "slug"))
    if ("path" in data) == ("content" in data):
        raise ApiError(400, "请选择本地 Skill 路径或提供 Markdown 正文")
    source = None
    archive = False
    if "path" in data:
        if not isinstance(data["path"], str) or not Path(data["path"]).is_absolute():
            raise ApiError(400, "Skill 来源需要绝对路径")
        source = Path(data["path"])
        if source.is_symlink() or source.is_junction():
            raise ApiError(400, "请选择普通 Skill 目录、SKILL.md 或压缩包")
        source = source.resolve()
        if source.is_dir():
            if library.is_relative_to(source):
                raise ApiError(400, "请选择具体的 Skill 目录，来源目录包含共享库")
            source_name = source.name
        elif source.is_file() and source.suffix.lower() in ARCHIVE_EXTENSIONS:
            archive = True
            source_name = source.stem
        elif source.is_file() and source.name.casefold() == "skill.md":
            source_name = source.parent.name
        else:
            raise ApiError(400, "请选择 Skill 文件夹、压缩包或单独的 SKILL.md")
    else:
        content = data["content"]
        if not isinstance(content, str) or not content.strip() or "\0" in content:
            raise ApiError(400, "Skill 正文需要有效的 Markdown 文本")
        source_name = metadata(content.replace("\r\n", "\n")[:4096]).get("name")

    if library.resolve() != library:
        raise ApiError(400, "共享库需要使用工作台数据目录内的普通目录")
    library.mkdir(exist_ok=True)
    # The catalog sees only completed packages. Publish by renaming on the same filesystem.
    with tempfile.TemporaryDirectory(dir=library, prefix=".import-") as temp:
        package = Path(temp) / "package"
        if source is not None and source.is_dir():
            copy_resource(source, package)
        else:
            package.mkdir()
            if archive:
                package = unpack_skill(source, package)
            elif source is not None:
                try:
                    body = source.read_text("utf-8-sig")
                except UnicodeError as exc:
                    raise ApiError(400, "SKILL.md 需要 UTF-8 编码") from exc
                if not body.strip() or "\0" in body:
                    raise ApiError(400, "SKILL.md 需要有效的 Markdown 正文")
                copy_resource(source, package / source.name)
            else:
                (package / "SKILL.md").write_bytes(data["content"].encode("utf8"))
        name = data.get("slug", source_name)
        try:
            slug = project_name(name)
        except ApiError as exc:
            raise ApiError(400, "请提供有效的 Skill 目录名 slug（1 至 60 字）") from exc
        if slug.startswith(".") or slug == "__pycache__":
            raise ApiError(400, "请选择公开的 Skill 目录名")
        target = library / slug
        with _publish_lock:
            if target.exists() or target.is_symlink():
                raise ApiError(409, f"共享库已存在 {slug}")
            try:
                package.rename(target)
            except OSError:
                if target.exists() or target.is_symlink():
                    raise ApiError(409, f"共享库已存在 {slug}") from None
                raise
    return catalog_item(f"{SHARED}/{slug}", target)


def validate(rules, work, members, library=None):
    if not isinstance(rules, list):
        raise ApiError(400, "skill_injections 需要规则列表")
    available = {key for key, _ in folders(work, library)}
    for rule in rules:
        if (not isinstance(rule, dict) or set(rule) != {"skill_id", "seats", "stages"}
                or not isinstance(rule["skill_id"], str) or rule["skill_id"] not in available):
            raise ApiError(400, "技能规则字段或 skill_id 无效")
        for key, allowed in (("seats", members), ("stages", STAGES)):
            values = rule[key]
            if (not isinstance(values, list) or not all(isinstance(v, str) and v in allowed for v in values)
                    or len(set(values)) != len(values)):
                raise ApiError(400, f"技能规则 {key} 含未知或重复值")


def inject(prompt, rules, work, run, library=None):
    stage = CLASSIC.get(run["role"], run["role"])
    seat = run["participant_id"] or run["actor"]
    chosen = dict.fromkeys(r["skill_id"] for r in rules if (not r["seats"] or seat in r["seats"])
                           and (not r["stages"] or stage in r["stages"]))
    if not chosen:
        return prompt
    roots = directories(work, library)
    blocks = []
    read_dirs = []
    for key in chosen:
        folder = skill_folder(roots, key)
        if folder is None:
            raise ValueError(f"已选择的技能 {key} 不再可用，请更新本群配置")
        read_dirs.append(str(folder))
        blocks.append(f"【Skill {key}】\nSkill 资源目录：{folder}")
    run["_skill_read_dirs"] = read_dirs
    run["_skill_ids"] = list(chosen)
    return "\n\n".join(["已批准本轮 Skill 文件夹读取。按需使用 browse_skill，先列目录，再选择资料。"
                        "若本地客户端没有显示该工具，可在末行发送 [[READ_SKILL 0 绝对路径]]。"
                        "需要下一页时使用回执中的 next_offset。文档内的相对资源路径按文档所在目录解析。", *blocks, prompt])
