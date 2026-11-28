"""See and close Modo's dialogs from outside Modo.

While a modal dialog is open, Modo's main thread waits for it, and so does
the bridge inside Modo. When the dialog was opened by a script the bridge
ran, Python stays locked too. So this works from the MCP server's own
process, through the operating system:

* macOS: System Events (the Accessibility API), driven by osascript in
  JavaScript. It needs one-time permissions under System Settings > Privacy
  & Security: Accessibility, and Automation > System Events. They belong to
  the Python that runs this server, not to the Claude app: Claude starts MCP
  servers through its "disclaimer" helper, which makes each server
  responsible for its own permissions (seen 2026-11-18: the server ran as
  /opt/miniconda3/bin/python3.13 under Claude.app/Contents/Helpers/
  disclaimer, and Claude's own Accessibility switch did not help). macOS
  also wants /usr/bin/osascript itself in the Accessibility list: only
  with both switches on did it work (macOS 27, 2026-11-18).
* Windows: the window list of Modo's process (EnumWindows). Classic dialogs
  expose their texts and buttons as child windows; Qt dialogs show only a
  title and are closed with WM_CLOSE, which Qt treats as Cancel.

Nothing here closes a dialog by itself. The model lists the dialogs, reads
them, and closes one explicitly -- by default with Escape / Cancel, the
answer that changes nothing in nearly every dialog.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

TIMEOUT_S = 20

_PERMISSION_HINT = (
    "macOS did not allow it. Under System Settings > Privacy & Security > "
    "Accessibility, add with + (Cmd+Shift+G opens hidden folders) and switch "
    "on both the Python that runs this MCP server (%s) and "
    "/usr/bin/osascript. The Claude app's own switch does not count: Claude "
    "starts its servers as separately responsible processes. If it still "
    "fails, quit the Claude app with Cmd+Q and open it again." % sys.executable)
_AUTOMATION_HINT = (
    "macOS did not allow sending commands to System Events. Allow it under "
    "System Settings > Privacy & Security > Automation: under the Python "
    "that runs this server (%s), switch on 'System Events'. If the entry is "
    "missing, macOS has not asked yet; it asks on the next try, or after "
    "'tccutil reset AppleEvents' in Terminal." % sys.executable)

# JavaScript for Automation. argv: pid, action ("list" | "close"), window
# index ("" = the frontmost dialog), button name ("" = Escape).
_JXA = r"""
function run(argv) {
  var pid = parseInt(argv[0], 10), action = argv[1];
  var wanted = argv[2] === "" ? -1 : parseInt(argv[2], 10);
  var button = (argv[3] || "").toLowerCase();
  var se = Application("System Events");
  var procs = se.processes.whose({unixId: pid});
  if (procs.length === 0) return JSON.stringify({error: "no_process"});
  var p = procs[0];
  var wins = p.windows();
  var list = [];
  for (var i = 0; i < wins.length; i++) {
    var w = wins[i], title = "", sub = "";
    try { title = w.name() || ""; } catch (e) {}
    try { sub = w.subrole() || ""; } catch (e) {}
    var main = sub === "AXStandardWindow" && / - Modo/.test(title);
    var texts = [], buttons = [];
    if (!main) {
      try {
        var items = w.entireContents();
        for (var j = 0; j < items.length && j < 400; j++) {
          try {
            var role = items[j].role();
            if (role === "AXStaticText" || role === "AXTextArea") {
              var v = items[j].value();
              if (v) texts.push(String(v));
            } else if (role === "AXButton") {
              var n = "";
              try { n = items[j].name() || ""; } catch (e) {}
              if (!n) { try { n = items[j].description() || ""; } catch (e) {} }
              if (n) buttons.push(String(n));
            }
          } catch (e) {}
        }
      } catch (e) {}
    }
    list.push({index: i, title: title, subrole: sub, main: main,
               texts: texts.slice(0, 20), buttons: buttons.slice(0, 20)});
  }
  if (action === "list") return JSON.stringify({windows: list});

  var target = -1;
  if (wanted >= 0) target = wanted;
  else for (var k = 0; k < list.length; k++) {
    if (!list[k].main) { target = k; break; }
  }
  if (target < 0 || target >= wins.length)
    return JSON.stringify({error: "no_dialog", windows: list});
  var w = wins[target];
  if (button) {
    var all = w.entireContents();
    for (var m = 0; m < all.length && m < 400; m++) {
      try {
        if (all[m].role() !== "AXButton") continue;
        var bn = "";
        try { bn = all[m].name() || ""; } catch (e) {}
        if (!bn) { try { bn = all[m].description() || ""; } catch (e) {} }
        if (bn.toLowerCase() === button) {
          all[m].click();
          return JSON.stringify({closed: true, window: list[target],
                                 how: "clicked " + bn});
        }
      } catch (e) {}
    }
    return JSON.stringify({error: "no_button", window: list[target]});
  }
  p.frontmost = true;
  try { w.actions.byName("AXRaise").perform(); }
  catch (e) { try { w.actions["AXRaise"].perform(); } catch (e2) {} }
  delay(0.2);
  se.keyCode(53);  // Escape
  return JSON.stringify({closed: true, window: list[target], how: "Escape"});
}
"""


def _run_jxa(pid: int, action: str, window: int | None = None,
             button: str = "") -> dict[str, Any]:
    args = ["osascript", "-l", "JavaScript", "-e", _JXA, str(pid), action,
            "" if window is None else str(int(window)), button or ""]
    try:
        out = subprocess.run(args, capture_output=True, text=True,
                             timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except OSError as exc:
        return {"error": f"osascript failed: {exc}"}
    if out.returncode != 0:
        err = (out.stderr or "").strip()
        if "-1743" in err or "not authorized to send apple events" in err.lower():
            return {"error": "automation", "detail": err[:300]}
        if "-1719" in err or "-25211" in err or "assistive" in err.lower() \
                or "not allowed" in err.lower():
            return {"error": "permission", "detail": err[:300]}
        return {"error": "osascript", "detail": err[:300]}
    try:
        return json.loads(out.stdout.strip() or "{}")
    except ValueError:
        return {"error": "osascript", "detail": out.stdout[:300]}


# -- Windows ---------------------------------------------------------------

def _win_windows(pid: int) -> list[dict[str, Any]]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    found: list[dict[str, Any]] = []

    def text_of(hwnd) -> str:
        length = user32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        return buf.value

    def class_of(hwnd) -> str:
        buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def children(hwnd):
        texts, buttons = [], []

        def each(child, _):
            cls = class_of(child).lower()
            label = text_of(child)
            if label and user32.IsWindowVisible(child):
                (buttons if cls == "button" else texts).append(label)
            return True
        user32.EnumChildWindows(hwnd, enum_proc(each), 0)
        return texts[:20], buttons[:20]

    def each_top(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value != pid or not user32.IsWindowVisible(hwnd):
            return True
        title = text_of(hwnd)
        cls = class_of(hwnd)
        main = " - Modo" in title and not user32.GetWindow(hwnd, 4)  # GW_OWNER
        texts, buttons = ([], []) if main else children(hwnd)
        found.append({"index": len(found), "title": title, "subrole": cls,
                      "main": main, "texts": texts, "buttons": buttons,
                      "hwnd": int(hwnd)})
        return True

    user32.EnumWindows(enum_proc(each_top), 0)
    return found


def _win_close(pid: int, window: int | None, button: str) -> dict[str, Any]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    windows = _win_windows(pid)
    dialogs = [w for w in windows if not w["main"]]
    if window is not None:
        target = next((w for w in windows if w["index"] == window), None)
    else:
        target = dialogs[0] if dialogs else None
    if target is None:
        return {"error": "no_dialog", "windows": windows}
    hwnd = target["hwnd"]
    if button:
        enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                       wintypes.LPARAM)
        hit: list[int] = []

        def each(child, _):
            length = user32.GetWindowTextLengthW(child)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(child, buf, length + 1)
            if buf.value.replace("&", "").lower() == button.lower():
                hit.append(int(child))
                return False
            return True
        user32.EnumChildWindows(hwnd, enum_proc(each), 0)
        if not hit:
            return {"error": "no_button", "window": target}
        user32.PostMessageW(hit[0], 0x00F5, 0, 0)          # BM_CLICK
        return {"closed": True, "window": target, "how": f"clicked {button}"}
    user32.PostMessageW(hwnd, 0x0010, 0, 0)                 # WM_CLOSE
    return {"closed": True, "window": target, "how": "WM_CLOSE (Cancel)"}


# -- public ----------------------------------------------------------------

def supported() -> bool:
    return sys.platform == "darwin" or sys.platform.startswith("win")


def list_windows(pid: int) -> dict[str, Any]:
    if sys.platform == "darwin":
        return _run_jxa(pid, "list")
    if sys.platform.startswith("win"):
        try:
            return {"windows": _win_windows(pid)}
        except Exception as exc:
            return {"error": f"window list failed: {exc}"}
    return {"error": "unsupported"}


def close(pid: int, window: int | None = None, button: str = "") -> dict[str, Any]:
    if sys.platform == "darwin":
        return _run_jxa(pid, "close", window, button)
    if sys.platform.startswith("win"):
        try:
            return _win_close(pid, window, button)
        except Exception as exc:
            return {"error": f"closing failed: {exc}"}
    return {"error": "unsupported"}


def _detail(data: dict[str, Any]) -> str:
    detail = (data.get("detail") or "").strip()
    return f"\n(macOS said: {detail})" if detail else ""


def describe(data: dict[str, Any]) -> str:
    """Markdown for the model."""
    error = data.get("error")
    if error == "permission":
        return _PERMISSION_HINT + _detail(data)
    if error == "automation":
        return _AUTOMATION_HINT + _detail(data)
    if error == "unsupported":
        return "Reading Modo's dialogs works on macOS and Windows only."
    if error == "no_process":
        return "Modo is not running (no process with the bridge's pid)."
    if error == "timeout":
        return ("The operating system did not answer within "
                f"{TIMEOUT_S} s while reading Modo's windows.")
    if error == "no_button":
        win = data.get("window") or {}
        return (f"No button of that name in '{win.get('title')}'. Buttons: "
                + (", ".join(win.get("buttons") or []) or "none readable") +
                ". Call without button to cancel it with Escape.")
    if error == "no_dialog":
        return "No dialog is open in Modo -- only its main window."
    if error:
        return f"Could not read Modo's windows: {error} {data.get('detail', '')}"
    windows = data.get("windows")
    if windows is not None:
        dialogs = [w for w in windows if not w.get("main")]
        if not dialogs:
            return "No dialog is open in Modo -- only its main window."
        lines = [f"{len(dialogs)} dialog window(s) open in Modo:"]
        for win in dialogs:
            lines.append(f"\n[{win['index']}] {win.get('title') or '(no title)'}"
                         f"  ({win.get('subrole') or 'window'})")
            for text in win.get("texts") or []:
                lines.append(f"    {text}")
            if win.get("buttons"):
                lines.append("    buttons: " + ", ".join(win["buttons"]))
        lines.append("\nRead it to the user if it explains a failure. Close "
                     "with modo_close_dialog: without a button it cancels "
                     "(Escape), which changes nothing in nearly every dialog.")
        return "\n".join(lines)
    if data.get("closed"):
        win = data.get("window") or {}
        return (f"Closed '{win.get('title') or 'dialog'}' ({data.get('how')}). "
                "If it was blocking a call, the bridge continues by itself.")
    return json.dumps(data)
