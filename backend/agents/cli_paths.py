"""Common command lookup for inventory, model probes and native turns."""

import os
from pathlib import Path
import re
import shutil
import sys


def search_path(path=None):
    # A user-selected scan directory is a boundary, not a hint.
    if path is not None:
        return path
    dirs = os.get_exec_path()
    home = Path.home()
    if os.name == "nt":
        return os.pathsep.join([*dirs, str(home / ".local/bin")])

    # Windows npm shims on the inherited WSL path can have no extension and +x.
    wsl = sys.platform == "linux" and "WSL_DISTRO_NAME" in os.environ
    dirs = [p for p in dirs if os.path.isabs(p) and not (wsl and re.match(r"^/mnt/[a-zA-Z]/", p))]
    for key in ("npm_config_prefix", "NPM_CONFIG_PREFIX", "VOLTA_HOME", "NVM_BIN", "PNPM_HOME"):
        if (value := os.getenv(key)) and os.path.isabs(value):
            dirs.append(value if key in ("NVM_BIN", "PNPM_HOME") else os.path.join(value, "bin"))
    dirs.extend(str(home / suffix) for suffix in (
        ".local/bin", ".npm-global/bin", ".npm/bin", ".volta/bin", ".bun/bin", ".local/share/pnpm",
    ))
    if sys.platform == "darwin":
        dirs.extend(("/opt/homebrew/bin", str(home / "Library/pnpm")))
    dirs.extend(("/usr/local/bin", "/usr/bin", "/bin"))
    return os.pathsep.join(dict.fromkeys(dirs))


def which(name, path=None):
    if path is not None:
        return shutil.which(name, path=path)
    dirs = [search_path()]
    home = Path.home()
    if name == "pi":
        root = os.getenv("PI_CODING_AGENT_DIR")
        if root and os.path.isabs(root):
            dirs.append(str(Path(root) / "bin"))
        dirs.append(str(home / ".pi/agent/bin"))
    elif name in ("opencode", "kimi"):
        dirs.append(str(home / f".{name}/bin"))
        if name == "opencode" and os.name == "nt":
            dirs.append(str(home / ".bun/bin"))
            if appdata := os.getenv("APPDATA"):
                dirs.append(str(Path(appdata) / "npm"))
    return shutil.which(name, path=os.pathsep.join(dirs))
