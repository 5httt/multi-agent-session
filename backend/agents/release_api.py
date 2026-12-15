"""Read-only inventory and explicit, per-client checks against fixed official sources."""

import re
from concurrent.futures import ThreadPoolExecutor

from backend.agents import client_releases, client_versions
from backend.workbench import ApiError, fields


def _version(text):
    match = re.fullmatch(r"[vV]?(\d+\.\d+\.\d+(?:\.\d+)?)(?:-([\w.-]+))?(?:\+[\w.-]+)?", text or "")
    if not match:
        return None
    parts = tuple(map(int, match[1].split(".")))
    pre = tuple((0, int(x)) if x.isdecimal() else (1, x) for x in (match[2] or "").split("."))
    return parts + (0,) * (4 - len(parts)), not match[2], pre


def compare(version, latest):
    local, remote = _version(version), _version(latest)
    if local is None or remote is None:
        return "unknown"
    return "update" if local < remote else "current" if local == remote else "newer"


def _item(key, check):
    name, site, command = client_releases.CLIENTS[key]
    row = dict(id=key, name=name, official_url=site, install_command=command, latest=None,
               download_url=None, download_label=None, status="unchecked", detail=None)
    try:
        row.update(client_versions.local_client(key, probe=check))
    except (OSError, ValueError):
        row.update(installed=False, version=None, path=None, status="unknown", detail="暂时无法读取本机安装信息")
    if not check:
        return row
    try:
        row.update(client_releases.release(key))
    except (OSError, ValueError):
        row.update(status="unavailable", detail="未能读取官方版本，请重试或查看官网。")
        return row
    if not row["latest"]:
        row["status"] = "manual"
    elif row["installed"]:
        current, latest = row["version"], row["latest"]
        # WorkBuddy records release directories using three fields, with a fourth build in the feed.
        if key in ("workbuddy", "workbuddy-cn") and current and current.count(".") == 2:
            latest = ".".join(latest.split(".")[:3])
        row["status"] = compare(current, latest)
    elif not row["detail"]:
        row["status"] = "not_installed"
    return row


def catalog(data=None):
    if data is None:
        return {"clients": [_item(key, False) for key in client_releases.CLIENTS]}
    fields(data, ("ids",))
    ids = data.get("ids")
    if (not isinstance(ids, list) or not ids or len(ids) > len(client_releases.CLIENTS)
            or not all(isinstance(key, str) and key in client_releases.CLIENTS for key in ids)):
        raise ApiError(400, "请选择要检查的客户端")
    with ThreadPoolExecutor(max_workers=7) as pool:
        return {"clients": list(pool.map(lambda key: _item(key, True), dict.fromkeys(ids)))}
