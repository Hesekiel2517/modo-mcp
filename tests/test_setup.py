"""`modo-mcp setup`: safe, structural edits of the client configuration.

The first case reproduces the real config from the first setup attempt: app
state from Claude Desktop, and an mcpServers block pasted inside
preferences > epitaxyPrefs, pointing at a conda path that did not exist.
"""

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "server"))

from modo_mcp import setup_client  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


REAL_WORLD = {
    "coworkUserFilesPath": "/Users/alex/Claude",
    "preferences": {
        "coworkBrowserToolsEnabled": True,
        "remoteToolsDeviceName": "example-laptop-local",
        "epitaxyPrefs": {
            "desktop-frame.paneStore.v1": {"state": {"rowSplit": 0.5}},
            "mcpServers": {"modo": {"command": "/opt/anaconda3/bin/modo-mcp"}},
            "starred-cowork-spaces": [],
        },
        "sidebarMode": "chat",
    },
}

entry = setup_client.server_entry("/tmp/index.json")

with tempfile.TemporaryDirectory() as tmp:
    path = Path(tmp) / "claude_desktop_config.json"
    path.write_text(json.dumps(REAL_WORLD, indent=2))

    print("\n== dry run changes nothing ==")
    changes, backup = setup_client.apply(path, entry, dry_run=True)
    check("dry run reports changes", bool(changes), str(changes))
    check("dry run writes nothing", json.loads(path.read_text()) == REAL_WORLD)
    check("dry run makes no backup", backup is None)

    print("\n== the real-world config is repaired ==")
    changes, backup = setup_client.apply(path, entry)
    result = json.loads(path.read_text())
    check("mcpServers is at the top level", "mcpServers" in result)
    check("nested block removed",
          "mcpServers" not in result["preferences"]["epitaxyPrefs"])
    check("entry uses the absolute interpreter path",
          result["mcpServers"]["modo"]["command"] == sys.executable)
    check("entry runs the module", result["mcpServers"]["modo"]["args"] == ["-m", "modo_mcp"])
    check("stale conda path replaced",
          "/opt/anaconda3" not in json.dumps(result["mcpServers"]))
    check("app state untouched",
          result["preferences"]["remoteToolsDeviceName"] == "example-laptop-local"
          and result["coworkUserFilesPath"] == "/Users/alex/Claude")
    check("backup written", backup is not None and backup.exists())
    check("backup holds the original", json.loads(backup.read_text()) == REAL_WORLD)
    check("change log mentions the move", any("moved" in c for c in changes), str(changes))

    print("\n== idempotent ==")
    changes, backup = setup_client.apply(path, entry)
    check("second run changes nothing", changes == [], str(changes))
    check("second run makes no backup", backup is None)

    print("\n== other servers are never touched ==")
    data = json.loads(path.read_text())
    data["mcpServers"]["github"] = {"command": "gh-mcp", "env": {"X": "1"}}
    path.write_text(json.dumps(data))
    setup_client.apply(path, setup_client.server_entry("/elsewhere/index.json"))
    data = json.loads(path.read_text())
    check("foreign entry preserved",
          data["mcpServers"]["github"] == {"command": "gh-mcp", "env": {"X": "1"}})
    check("own entry updated",
          data["mcpServers"]["modo"]["env"]["MODO_MCP_INDEX"] == "/elsewhere/index.json")

    print("\n== remove ==")
    changes, _ = setup_client.apply(path, None)
    data = json.loads(path.read_text())
    check("own entry removed", "modo" not in data["mcpServers"], str(changes))
    check("foreign entry still there", "github" in data["mcpServers"])

    print("\n== broken files are never overwritten ==")
    broken = Path(tmp) / "broken.json"
    broken.write_text('{"mcpServers": {"x": 1},}')
    try:
        setup_client.apply(broken, entry)
        check("invalid JSON refused", False, "no error")
    except ValueError as exc:
        check("invalid JSON refused", "not valid JSON" in str(exc), str(exc))
    check("invalid file left as it was",
          broken.read_text() == '{"mcpServers": {"x": 1},}')

    print("\n== missing file is created ==")
    fresh = Path(tmp) / "new" / "claude_desktop_config.json"
    setup_client.apply(fresh, entry)
    check("new config created with the entry",
          json.loads(fresh.read_text())["mcpServers"]["modo"] == entry)

print("\n== client paths ==")
check("LM Studio path", str(setup_client.client_config_path("lmstudio")).endswith(
    ".lmstudio/mcp.json"))
check("Claude path ends correctly", str(setup_client.client_config_path(
    "claude")).endswith("claude_desktop_config.json"))

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
