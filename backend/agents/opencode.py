"""OpenCode's V1 and V2 command lines and permission schemas are incompatible."""

import json
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

from backend.agents import cli_paths


MODES = {"read-only": "只读（禁编辑和终端）", "edit": "可编辑（禁终端）", "edit-shell": "可编辑并运行终端"}
AGENTS = {"build": "Build · 实现", "plan": "Plan · 规划"}


@lru_cache(maxsize=32)
def _probe(path, modified):
    # The Windows PE metadata can report the bundled Bun version for both releases.
    from backend.agents import client_versions

    version = client_versions._probe("opencode", [path])
    if version:
        return int(version.split(".", 1)[0])


def major(argv):
    if len(argv) != 1 or Path(argv[0]).stem.lower() != "opencode":
        return None
    path = cli_paths.which(argv[0])
    if path:
        try:
            return _probe(path, os.stat(path).st_mtime_ns)
        except (OSError, subprocess.SubprocessError):
            return None


def _permissions(env, version, agent, mode):
    if version not in (1, 2):
        raise ValueError("无法确认 OpenCode 权限协议，请检查 CLI 版本或选择继承原生设置")
    # Agent-specific permissions take precedence over the top-level policy.
    # Suppress child delegation in restricted modes. Do not grant unrelated tools.
    rules = {"edit": "deny" if mode == "read-only" or agent == "plan" else "allow",
             "bash" if version == 1 else "shell": "allow" if mode == "edit-shell" else "deny"}
    if mode != "edit-shell":
        rules["task" if version == 1 else "subagent"] = "deny"
    try:
        config = json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")
        section = config.setdefault("agent" if version == 1 else "agents", {}).setdefault(agent, {})
        if version == 1:
            section.setdefault("permission", {}).update(rules)
        else:
            section.setdefault("permissions", []).extend(
                dict(action=name, resource="*", effect=effect) for name, effect in rules.items())
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError("OpenCode 的 OPENCODE_CONFIG_CONTENT 无法合并权限，请检查现有 JSON 设置") from exc
    env["OPENCODE_CONFIG_CONTENT"] = json.dumps(config, ensure_ascii=False)


def command(argv, env, options, native):
    """Build run arguments. Only the child environment is changed. Prompt goes on stdin."""
    version = major(argv)
    permissions = options.get("native_permissions") or {}
    mode, agent = permissions.get("mode"), permissions.get("agent")
    if mode and mode not in MODES or agent and agent not in AGENTS:
        raise ValueError("OpenCode 不支持所选权限或 Agent")
    if mode:
        agent = agent or "build"
        _permissions(env, version, agent, mode)
    args = ["run", "--format", "json"]
    if version == 2:
        # A shared server might be running with another seat's configuration.
        args.append("--standalone")
    if native:
        args += ["--session", native]
    if agent:
        args += ["--agent", agent]
    model, variant = options.get("model"), options.get("effort")
    if variant and variant != "auto" and version == 2:
        if not model:
            raise ValueError("请先选择 OpenCode 模型再设置推理档位")
        model = model.partition("#")[0] + "#" + variant
    if model:
        args += ["--model", model]
    if variant and variant != "auto" and version != 2:
        args += ["--variant", variant]
    if str(argv[0]).lower().endswith((".cmd", ".bat")) and any(not re.fullmatch(r"[\w./:@+#~-]+", a) for a in args):
        raise ValueError("OpenCode 批处理启动器无法安全传递此模型、档位或会话 ID")
    return [*argv, *args]


def v2_catalog(argv):
    from backend.agents import runner_catalog
    from backend.workbench import ApiError

    probe = runner_catalog._command(argv, "models", "--standalone")
    if probe.returncode:
        raise ApiError(502, "OpenCode 读取模型失败，请检查原生提供方配置。")
    models = {s: {} for s in probe.stdout.splitlines() if re.fullmatch(r"[\w.:@+-]+/[\w./:@+~-]+", s)}
    labels = {}
    # V2 dropped 'models --verbose'. Retain only model labels and selectable
    # variants from config. Provider settings and headers must never be cached.
    if models:
        try:
            meta = runner_catalog._command(argv, "debug", "config", "--standalone")
            docs = json.loads(meta.stdout) if not meta.returncode else []
            for doc in docs:
                providers = doc.get("info", {}).get("providers", {})
                for pid, provider in providers.items():
                    for mid, item in provider.get("models", {}).items():
                        key = pid + "/" + mid
                        if key not in models:
                            continue
                        if isinstance(item.get("name"), str):
                            labels[key] = item["name"]
                        for v in item.get("variants", []):
                            if isinstance(v, dict) and isinstance(v.get("id"), str) and v["id"] and not v.get("disabled"):
                                models[key][v["id"]] = v["id"]
        except (OSError, ValueError, AttributeError, TypeError, subprocess.SubprocessError):
            pass  # Plain IDs remain usable when optional metadata is unavailable.
    return dict(models=models, model_labels=labels, login_status="available" if models else "unknown")
