"""`modo-mcp setup`: register this server with an MCP client.

Writing the client configuration by hand is where setup failed in practice:
a relative command that the client could not resolve (it does not inherit
the shell's PATH, which matters with conda), and an `mcpServers` block pasted
into a nested object where it was silently ignored. This command runs in the
environment the server is installed in, so it knows the exact interpreter
path, and it edits the file structurally:

* the entry uses the absolute path of this Python and `-m modo_mcp`;
* a backup is written before every change;
* only the entry named "modo" is added, replaced or removed -- every other
  entry is left exactly as it was;
* an `mcpServers` block found nested inside another object is moved to the
  top level, where clients actually read it;
* a file that is not valid JSON is never overwritten.

Modelled on how Cinema 4D's built-in MCP server updates client settings.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any

ENTRY_NAME = "modo"


def client_config_path(client: str) -> Path:
    home = Path.home()
    if client == "lmstudio":
        return home / ".lmstudio" / "mcp.json"
    if sys.platform == "darwin":
        return home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    if sys.platform.startswith("win"):
        appdata = os.environ.get("APPDATA") or str(home / "AppData" / "Roaming")
        return Path(appdata) / "Claude" / "claude_desktop_config.json"
    return home / ".config" / "Claude" / "claude_desktop_config.json"


def server_entry(index_path: str | None = None) -> dict[str, Any]:
    index = index_path or str(Path.home() / ".modo_mcp" / "index.json")
    return {
        "command": sys.executable,
        "args": ["-m", "modo_mcp"],
        "env": {"MODO_MCP_INDEX": index},
    }


def _find_nested(node: Any, path: tuple = ()) -> list[tuple[tuple, Any]]:
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = path + (key,)
            if key == "mcpServers" and path:
                found.append((here, value))
            elif isinstance(value, dict):
                found.extend(_find_nested(value, here))
    return found


def _pop_at(root: dict, path: tuple) -> None:
    node = root
    for key in path[:-1]:
        node = node[key]
    node.pop(path[-1], None)


def update(config: dict[str, Any], entry: dict[str, Any] | None,
           name: str = ENTRY_NAME) -> tuple[dict[str, Any], list[str]]:
    """Return (new config, human-readable changes). entry=None removes."""
    config = json.loads(json.dumps(config))  # work on a copy
    changes: list[str] = []

    top = config.get("mcpServers")
    if top is not None and not isinstance(top, dict):
        raise ValueError("'mcpServers' exists but is not an object; fix it by hand")
    top = dict(top or {})

    for path, value in _find_nested(config):
        if isinstance(value, dict):
            for key, server in value.items():
                if key not in top:
                    top[key] = server
            changes.append("moved a nested mcpServers block from "
                           + " > ".join(path[:-1]) + " to the top level")
        _pop_at(config, path)

    if entry is None:
        if name in top:
            del top[name]
            changes.append(f"removed the '{name}' entry")
    elif top.get(name) != entry:
        changes.append(f"{'updated' if name in top else 'added'} the '{name}' entry")
        top[name] = entry

    config["mcpServers"] = top
    return config, changes


def apply(path: Path, entry: dict[str, Any] | None, dry_run: bool = False,
          name: str = ENTRY_NAME) -> tuple[list[str], Path | None]:
    if path.exists():
        text = path.read_text(encoding="utf-8")
        try:
            config = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"{path} is not valid JSON ({exc}). It was not changed; the "
                "client ignores the whole file in this state, so fix it first.")
        if not isinstance(config, dict):
            raise ValueError(f"{path} does not contain a JSON object")
    else:
        config = {}

    new_config, changes = update(config, entry, name)
    if not changes or dry_run:
        return changes, None

    backup = None
    if path.exists():
        backup = path.with_name(path.name + f".backup-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(path, backup)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(new_config, indent=2) + "\n", encoding="utf-8")
    return changes, backup


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="modo-mcp setup",
        description="Register the Modo MCP server with an MCP client.")
    parser.add_argument("--client", choices=("claude", "lmstudio"), default="claude")
    parser.add_argument("--index", help="knowledge index path "
                        "(default ~/.modo_mcp/index.json)")
    parser.add_argument("--print", action="store_true", dest="print_only",
                        help="print the entry for another client instead of writing")
    parser.add_argument("--dry-run", action="store_true",
                        help="show what would change without writing")
    parser.add_argument("--remove", action="store_true",
                        help="remove the entry again")
    args = parser.parse_args(argv)

    entry = server_entry(args.index)
    if args.print_only:
        print(json.dumps({"mcpServers": {ENTRY_NAME: entry}}, indent=2))
        return 0

    path = client_config_path(args.client)
    try:
        changes, backup = apply(path, None if args.remove else entry,
                                dry_run=args.dry_run)
    except ValueError as exc:
        print(f"Not changed: {exc}")
        return 1

    if not changes:
        print(f"{path} already up to date.")
        return 0
    verb = "Would change" if args.dry_run else "Changed"
    print(f"{verb} {path}:")
    for change in changes:
        print(f"  - {change}")
    if backup:
        print(f"Backup: {backup.name}")
    if not args.dry_run:
        print("\nQuit the client completely (Cmd+Q on macOS) and reopen it. "
              "Then start the bridge in Modo with mcpBridge.start.")
    return 0
