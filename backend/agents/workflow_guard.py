"""Legacy workflow draft paths and native runner identity."""

from pathlib import Path


EMPTY = {"read": [], "write": [], "terminal": False}
PROJECT = {"read": ["."], "write": ["."], "terminal": False}


def local_path(root, value):
    if not isinstance(value, str) or not value or any(c in value for c in ("\x00", "*", "?")):
        raise ValueError("目录必须是显式项目路径，不能使用通配符")
    if value.startswith(("\\\\", "//")):
        raise ValueError("不能授权网络路径")
    raw = Path(value)
    # Reject NTFS alternate streams and Win32 path aliases before canonicalization.
    if any(":" in part or part.endswith((" ", ".")) for part in raw.parts if part not in (".", "..", raw.anchor)):
        raise ValueError("路径含有不支持的别名或数据流")
    path = (root / raw).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("路径越出项目目录")
    return path


def policy(value, root, aliases=None):
    if not isinstance(value, dict) or set(value) - {"read", "write", "terminal"}:
        raise ValueError("权限仅接受 read、write、terminal")
    result = {}
    for key in ("read", "write"):
        items = value.get(key, [])
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError("权限目录必须是列表")
        result[key] = []
        for item in items:
            expanded = (aliases or {}).get(item) if isinstance(item, str) and item.startswith("@") else item
            if expanded is None:
                raise ValueError("未配置目录别名 " + str(item))
            name = local_path(root, expanded).relative_to(root.resolve()).as_posix()
            if name not in result[key]:
                result[key].append(name)
    if type(value.get("terminal", False)) is not bool:
        raise ValueError("terminal 必须是布尔值")
    result["terminal"] = value.get("terminal", False)
    return result


def client(source):
    if source.get("connection") == "account":
        return "antigravity"
    return source["runner"] if source["kind"] in ("cli", "local_profile") or source.get("borrow_runner") else source["kind"]
