"""Reading and closing Modo's dialogs from outside Modo.

The operating-system side (osascript / user32) cannot run here; these tests
check how answers, errors and the macOS permission refusal are turned into
text for the model, with subprocess replaced. The JavaScript itself is
exercised against a mock System Events in tests/dialogs_jxa_mock.js when node
is available.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "server"))

from modo_mcp import dialogs  # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("  PASS  " if condition else "  FAIL  ") + name
          + (f"   {detail}" if detail and not condition else ""))


class Done:
    def __init__(self, code=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = code, out, err


def with_osascript(answer):
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return answer
    real = subprocess.run
    subprocess.run = fake_run
    return calls, lambda: setattr(subprocess, "run", real)


print("\n== macOS answers ==")
windows = {"windows": [
    {"index": 0, "title": "Untitled* - Modo17.1v1", "subrole": "AXStandardWindow",
     "main": True, "texts": [], "buttons": []},
    {"index": 1, "title": "Octane", "subrole": "AXDialog", "main": False,
     "texts": ["Node type 33 is either unknown, a linker or incompatible"],
     "buttons": ["OK"]}]}
calls, undo = with_osascript(Done(out=json.dumps(windows)))
data = dialogs._run_jxa(4242, "list")
undo()
check("osascript runs JavaScript with the pid", calls and calls[0][:3] ==
      ["osascript", "-l", "JavaScript"] and "4242" in calls[0], str(calls))
text = dialogs.describe(data)
check("dialog text and buttons reach the model",
      "Node type 33" in text and "buttons: OK" in text, text)
check("the main window is not listed as a dialog", "Untitled" not in text, text)

calls, undo = with_osascript(Done(code=1, err="execution error: System Events "
                                  "got an error: osascript is not allowed "
                                  "assistive access. (-1719)"))
data = dialogs._run_jxa(4242, "list")
undo()
check("a missing Accessibility permission is explained",
      "Accessibility" in dialogs.describe(data), dialogs.describe(data))

calls, undo = with_osascript(Done(code=1, err="execution error: Not authorized "
                                  "to send Apple events to System Events. (-1743)"))
data = dialogs._run_jxa(4242, "list")
undo()
text = dialogs.describe(data)
check("a missing Automation permission is told apart", "Automation" in text
      and "-1743" in text, text)

check("no dialog", "No dialog" in dialogs.describe({"windows": [windows["windows"][0]]}))
check("closed", "Closed 'Octane' (Escape)" in dialogs.describe(
    {"closed": True, "window": windows["windows"][1], "how": "Escape"}))
check("unknown button lists the real ones", "Buttons: OK" in dialogs.describe(
    {"error": "no_button", "window": windows["windows"][1]}))

print("\n== the JavaScript against a mock System Events ==")
mock = ROOT / "tests" / "dialogs_jxa_mock.js"
if shutil.which("node") and mock.exists():
    script = Path(__file__).resolve().parent / "_jxa_under_test.js"
    script.write_text(dialogs._JXA, encoding="utf-8")
    try:
        out = subprocess.run(["node", str(mock), str(script)], capture_output=True,
                             text=True, timeout=30)
    finally:
        script.unlink()
    lines = out.stdout.split()
    check("JXA list, button, Escape and errors behave",
          out.returncode == 0 and "FAIL" not in out.stdout
          and out.stdout.count("ok") >= 6, out.stdout + out.stderr)
else:
    print("  (node not available, skipped)")

print(f"\n{len(PASSED)} passed, {len(FAILED)} failed")
sys.exit(1 if FAILED else 0)
