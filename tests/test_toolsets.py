"""Toolsets: which tools the model is offered.

Each configuration is imported in a fresh process, because tools are
registered when the server module loads.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

SERVER = str(Path(__file__).resolve().parent.parent / "server")
PASSED, FAILED = [], []

MUTATING = {"modo_run_command", "modo_run_python", "modo_set_channels",
            "modo_save_scene", "modo_render"}


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


def tools(**env_overrides):
    env = {k: v for k, v in os.environ.items() if not k.startswith("MODO_MCP_")}
    env.update(env_overrides)
    code = ("import asyncio, json, modo_mcp.server as s; "
            "print(json.dumps(sorted(t.name for t in asyncio.run(s.mcp.list_tools()))))")
    result = subprocess.run([sys.executable, "-c", code], capture_output=True,
                            text=True, env=env, cwd=SERVER)
    if result.returncode != 0:
        return None, result.stderr
    return set(json.loads(result.stdout.strip().splitlines()[-1])), result.stderr


print("\n== presets ==")
everything, _ = tools()
check("default offers every tool", everything is not None and len(everything) == 31,
      str(len(everything or [])))

readonly, _ = tools(MODO_MCP_TOOLSETS="readonly")
check("readonly offers no mutating tool", readonly is not None
      and not (readonly & MUTATING), str(readonly & MUTATING if readonly else None))
check("readonly can still inspect", {"modo_get_scene_graph", "modo_get_shader_tree",
                                     "modo_get_command_info"} <= (readonly or set()))

print("\n== groups ==")
some, _ = tools(MODO_MCP_TOOLSETS="scene")
check("a single group plus diagnostics",
      some == {"modo_get_scene_summary", "modo_get_scene_graph", "modo_get_item",
               "modo_get_shader_tree", "modo_get_selection", "modo_bridge_status",
               "modo_get_bridge_log", "modo_get_event_log",
               "modo_get_crash_reports", "modo_list_dialogs",
               "modo_list_instances", "modo_use_instance"}, str(some))
check("diagnostics can never be switched off",
      "modo_bridge_status" in (some or set()))

combo, _ = tools(MODO_MCP_TOOLSETS="readonly, edit")
check("presets and groups combine",
      "modo_run_command" in (combo or set()) and "modo_run_python" not in (combo or set()))

print("\n== compatibility switches ==")
no_python, _ = tools(MODO_MCP_ALLOW_PYTHON="0")
check("ALLOW_PYTHON=0 still removes python",
      "modo_run_python" not in (no_python or {"modo_run_python"}))
no_capture, _ = tools(MODO_MCP_ALLOW_CAPTURE="0", MODO_MCP_TOOLSETS="all")
check("ALLOW_CAPTURE=0 still removes the screenshot",
      "modo_capture_viewport" not in (no_capture or {"modo_capture_viewport"}))

print("\n== robustness ==")
odd, stderr = tools(MODO_MCP_TOOLSETS="scene,typo")
check("unknown group is reported", "typo" in stderr, stderr)
check("unknown group does not break startup", odd is not None)

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
