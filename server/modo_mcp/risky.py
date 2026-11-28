"""Commands known to fail or crash Modo when driven through the bridge.

A hard crash loses every unsaved change in the open scene, so for these the
server refuses the first attempt and asks the model to save and confirm. The
cost is one extra round trip; the benefit is that a crash no longer takes the
user's work with it.

Entries are observations from real sessions, not guesses. Keep the notes
honest about what is and is not known -- the model reads them verbatim.
Add new entries as they are found; the same text is indexed as a 'facts'
document (see knowledge/facts/) so modo_search_examples surfaces it too.
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class KnownIssue:
    command: str
    note: str
    advice: str
    # "crash": refused until acknowledged. "deadlock": runs, with a note --
    # the risk depends on the scene, and blocking common commands such as
    # scene.open on every call would make the tool unusable.
    kind: str = "crash"


_DEADLOCK_NOTE = (
    "Waits synchronously for Modo's scene evaluation. If the scene contains "
    "Python-based mesh operations (for example the qkCableKit), this can "
    "deadlock Modo: the bridge holds Python's GIL while waiting, and the "
    "evaluation thread needs the GIL to finish. Observed three times on "
    "Modo 17.1; it is a race and usually succeeds. One script that ran "
    "scene.new and then select.time in a loop crashed Modo outright "
    "(2026-10-07)."
)
_DEADLOCK_ADVICE = (
    "Save first. Run it as its own modo_run_command call rather than inside "
    "modo_run_python, ideally as the last step of a task, so a hang is "
    "isolated and clearly identified. If Modo stops responding, the server's "
    "watchdog reports it; Modo then has to be force-quit."
)

KNOWN_ISSUES: tuple[KnownIssue, ...] = (
    KnownIssue(
        command="mesh.psubSubdiv",
        note=(
            "Crashed Modo 17.1 twice when issued from a script that was "
            "building a scene (right after mesh LayerScans, once in a scene "
            "with pasted Octane materials). Works in a quiet scene."
        ),
        advice=(
            "Set the level through the API inside the edit scan instead: "
            "lx.object.Mesh(scan.MeshEdit(0)).PSUBSetLevel(n) (also sets the "
            "render level). Reading is safe: Mesh.PSUBGetLevel() in any scan. "
            "If the command is really needed, save first and run it on its "
            "own."
        ),
    ),
    KnownIssue(
        command="mesh.psubRenderSubdiv",
        note=(
            "Crashed Modo 17.1 during scripted scene builds, like "
            "mesh.psubSubdiv. Querying it ('mesh.psubRenderSubdiv ?' on the "
            "selected mesh) is fine."
        ),
        advice=(
            "Mesh.PSUBSetLevel(n) in the edit scan sets display and render "
            "level together; there is no API for a different render level. "
            "Save first and run the command on its own if you need that."
        ),
    ),
    KnownIssue(
        command="scene.open",
        note=(
            "Froze Modo 17.1 when sent from a script (modo-tools, 2026-11-08: "
            "not responding, force-quit). With a wrong path it opens a file "
            "dialog that '!!' does not stop. In scenes with Python mesh ops "
            "it can also deadlock."
        ),
        advice=(
            "Ask the user to open the scene from File > Open. If it must be "
            "scripted, save first and send it alone with a path that exists."
        ),
    ),
    KnownIssue(
        command="deformer.freeze",
        note=(
            "Observed to fail intermittently and to crash Modo when run "
            "through the bridge. The exact trigger has not been isolated yet; "
            "it does not fail every time."
        ),
        advice=(
            "Save the scene first (modo_save_scene). Run it on its own rather "
            "than inside a longer script, so a crash cannot take other work "
            "with it. If Modo dies, modo_get_bridge_log shows whether it went "
            "down inside this command. Where the result does not need to be "
            "baked, leaving the deformer live is the safer choice."
        ),
    ),
) + tuple(
    KnownIssue(command=name, note=_DEADLOCK_NOTE, advice=_DEADLOCK_ADVICE,
               kind="deadlock")
    for name in ("scene.new", "scene.close", "select.time",
                 "viewport.fitSelected", "viewport.fit", "item.delete")
)

_PATTERNS = tuple(
    (issue, re.compile(r"(?<![\w.])" + re.escape(issue.command) + r"(?![\w.])"
                       # A query ('mesh.psubRenderSubdiv ?') only reads a
                       # value; the crashes were all from setting one.
                       + r"(?!\s*\?)"))
    for issue in KNOWN_ISSUES
)


# Combinations that crash only together, within one script run. Verified
# 2026-10-18 without any bridge code: a script that deletes an item and then
# closes the scene crashes Modo 17.1 (use after free inside Modo, found with
# MallocScribble). Deleting in one run and closing in the next is fine, and
# so is doing it by hand; QApplication.processEvents() in between does not
# help. Everything in one modo_run_python call is one script run -- it runs
# inside the bridge's own command. That this enclosing command is what keeps
# the deleted item alive until the close is a guess, not established.
DELETE_THEN_CLOSE = KnownIssue(
    command="item.delete + scene.close",
    note=(
        "Deleting items and then closing the scene in the same script run "
        "crashes Modo 17.1 (use after free inside Modo; reproduced without "
        "the bridge). Deleting in one run and closing in a later one is fine."
    ),
    advice=(
        "Split it: delete (item.delete / scene.removeItems) in this call, "
        "then close the scene in a separate modo_run_python or "
        "modo_run_command call."
    ),
)
_COMBINATIONS = (
    (DELETE_THEN_CLOSE,
     (re.compile(r"\bitem\.delete\b|\bremoveItems\s*\(|\bdelete\.item\b"),
      re.compile(r"\bscene\.close\b"))),
)


def scan(text: str) -> list[KnownIssue]:
    """Known issues whose command appears in a command line or Python source."""
    if not text:
        return []
    found = [issue for issue, pattern in _PATTERNS if pattern.search(text)]
    for issue, patterns in _COMBINATIONS:
        if all(p.search(text) for p in patterns):
            found.append(issue)
    return found


# Observed on Modo 17.1 (2026-10-07, reproduced twice): a per-command
# commandservice query for a name Modo does not know crashes Modo outright.
# The kit refuses such queries itself (ops_command.check_crash_query); this
# note tells the model why its query came back refused and what to use instead.
COMMANDSERVICE_NOTE = (
    "Per-command commandservice queries ('query commandservice command.<attr> "
    "? {name}') crash Modo 17.1 when the name is not an existing command. The "
    "bridge refuses them for unverified names. Use modo_get_command_info / "
    "modo_find_commands instead, or check the name against 'query "
    "commandservice commands ?' (that list query is safe) before querying it."
)
_COMMANDSERVICE_RE = re.compile(r"commandservice\s+command\.\w+", re.IGNORECASE)


def commandservice_notes(text: str) -> list[str]:
    """The crash note if `text` contains a per-command commandservice query."""
    if text and _COMMANDSERVICE_RE.search(text):
        return [COMMANDSERVICE_NOTE]
    return []


@dataclass(frozen=True)
class Pitfall:
    """A Modo bug or trap that code can walk into, with the way around it.

    Advisory only: the code still runs, the note is appended to the result.
    'source' says how solid the entry is -- "verified" means reproduced live
    on Modo 17.1 through the bridge, "community" means reported by others and
    not reproduced here.
    """
    key: str
    pattern: re.Pattern
    note: str
    source: str = "verified"
    # "always": appended to every result. "error": only when the call
    # failed -- for pitfalls that are common to write but rarely bite.
    when: str = "always"


PITFALLS: tuple[Pitfall, ...] = (
    Pitfall(
        "process_events",
        re.compile(r"processEvents\s*\("),
        "QApplication.processEvents() inside bridge code crashed Modo 17.1 at "
        "once (modo-tools). Do not pump Qt events from modo_run_python.",
        source="other project",
    ),
    Pitfall(
        "select_element_index",
        re.compile(r"select\.element\s+\S+\s+(polygon|vertex|edge)\s+\w+\s+\d"),
        "A scripted 'select.element <layer> polygon set <n>' can silently "
        "select nothing (it wants a layer index), and a following delete then "
        "empties the whole mesh (modo-tools). Select through "
        "modo.Mesh(item).geometry.polygons[i].select() and check the "
        "selection before deleting.",
        source="other project",
    ),
    Pitfall(
        "tool_attr",
        re.compile(r"\btool\.attr\b"),
        "On 17.1 a value set with tool.attr can read back correctly while the "
        "tool ignores it (distances on Extrude and Edge Chamfer). Use "
        "tool.setAttr <tool> <attr> <value> with the same arguments. Read "
        "the mesh only after 'tool.set <tool> off', and check new points "
        "after an extrude -- they can be left at the origin.",
        source="user report",
    ),
    Pitfall(
        "edge_maps",
        re.compile(r"[Ee]dge\w*\)?\.SetMapValue\(|edge\w*\.SetMapValue\("),
        "Edge.SetMapValue (subdivision weight, hard edge, edge selection) "
        "crashes Modo 17.1. After scan.Apply(), use commands instead: "
        "'vertMap.setEdgeWeight <p1> <p2> <value>' (raw weight, no selection "
        "needed; crease = sqrt(weight)), 'hardedge.set hard selected', "
        "'select.editSet {Name} add'. Reading with Edge.MapEvaluate is safe.",
    ),
    Pitfall(
        "subdiv_channel",
        re.compile(r"psubLevel|psubRenderLevel"),
        "The subdivision level is not an item channel (psubLevel / "
        "psubRenderLevel do not exist; reads and writes fail silently in "
        "wrappers). Read it with lx.object.Mesh(scan.MeshBase(0))."
        "PSUBGetLevel(), set it with Mesh(scan.MeshEdit(0)).PSUBSetLevel(n).",
    ),
    Pitfall(
        "light_material",
        re.compile(r"lightCol"),
        "A light's lightMaterial child can be missing during long scripted "
        "builds, and then setting lightCol silently does nothing. Look for "
        "the child (type 'lightMaterial') and create it if absent: "
        "lm = scene.addItem('lightMaterial'); lm.setParent(light).",
    ),
    Pitfall(
        "vmaps",
        re.compile(r"(?<!mcp)\.vmaps\b|getMapsByType|\.uvMaps\b|\.weightMaps\b|"
                   r"\.morphMaps\b"),
        "On Modo 17.1 modo.MeshGeometry.vmaps fails with 'bad result: FAILED' "
        "on every access (iteration, len, slicing, uvMaps, weightMaps, "
        "getMapsByType). Use mcp.vmaps(item) to list maps; for values use "
        "lx.object.MeshMap with FilterByType(<one concrete i_VMAP_ type>) -- "
        "FilterByType(0), i.e. 'any type', is what fails.",
    ),
    Pitfall(
        "undo",
        re.compile(r"\bapp\.(undo|redo)\b"),
        "app.undo / app.redo refuse to run inside a script or command ('This "
        "command cannot be used inside a script or another command'), which is "
        "where modo_run_python code runs. Use modo_undo_last, or "
        "modo_begin_action / modo_rollback_action for several calls.",
    ),
    Pitfall(
        "lzma",
        re.compile(r"\bimport\s+lzma\b|\bfrom\s+lzma\b|['\"]w?[:|]xz['\"]|"
                   r"['\"]r:xz['\"]"),
        "Modo's Python is built without lzma (.xz). Use zipfile with "
        "ZIP_DEFLATED, gzip or bz2 instead.",
    ),
    Pitfall(
        "encoding",
        re.compile(r"\.read_text\(\s*\)|\.write_text\((?![^)]*encoding)[^)]*\)"),
        "Modo's Python runs with an ASCII locale. Path.read_text() and "
        "write_text() without encoding='utf-8' fail on non-ASCII text (plain "
        "open() inside modo_run_python already defaults to UTF-8).",
    ),
    Pitfall(
        "scan_allocate",
        re.compile(r"\.ScanAllocate\("),
        "ScanAllocate(f_LAYERSCAN_ALL) has been reported by other users to "
        "raise RuntimeError on 14.2-17.1. What works (verified 2026-10-18): "
        "select the meshes, then ScanAllocate(f_LAYERSCAN_EDIT | "
        "f_LAYERSCAN_ACTIVE) inside modo_run_python and loop over "
        "scan.Count() -- for many meshes far faster than one ScanAllocateItem "
        "per mesh. Always finish with scan.Apply().",
        source="community", when="error",
    ),
)


def pitfall_notes(text: str, failed: bool = False) -> list[str]:
    """Advisory notes for every known pitfall that `text` walks into."""
    if not text:
        return []
    notes = commandservice_notes(text)
    for pitfall in PITFALLS:
        if pitfall.when == "error" and not failed:
            continue
        if pitfall.pattern.search(text):
            label = {"verified": "",
                     "user report": " (reported by a bridge user)",
                     "other project": " (found by modo-tools, not "
                                      "reproduced here)"}.get(
                pitfall.source,
                " (reported by other users, not reproduced here)")
            notes.append(pitfall.note + label)
    return notes


def gated(issues: list[KnownIssue]) -> list[KnownIssue]:
    """Issues that block execution until acknowledged."""
    return [issue for issue in issues if issue.kind == "crash"]


def advisory(issues: list[KnownIssue]) -> list[KnownIssue]:
    return [issue for issue in issues if issue.kind == "deadlock"]


def deadlock_note(issues: list[KnownIssue], inside_python: bool) -> str:
    """Note appended to a result that used an evaluation-waiting command."""
    names = ", ".join(sorted({issue.command for issue in issues}))
    text = (f"Note: {names} can deadlock Modo when the scene has Python-based "
            "mesh operations.")
    if inside_python:
        text += (" Next time, issue it as a separate modo_run_command call "
                 "instead of inside modo_run_python -- one risky command per "
                 "call keeps a hang isolated and identifiable.")
    return text


def warning(issues: list[KnownIssue]) -> str:
    lines = ["Not executed: this uses a command known to be unstable in Modo.", ""]
    for issue in issues:
        lines.append(f"- {issue.command}: {issue.note}")
        lines.append(f"  What to do: {issue.advice}")
    lines.append("")
    if all(issue is DELETE_THEN_CLOSE for issue in issues):
        lines.append(
            "Split the call as described. acknowledge_risk=true would run it "
            "unchanged, which is very likely to crash Modo; the kit refuses "
            "the close after a delete in the same call anyway.")
    else:
        lines.append(
            "To proceed, save the scene, then repeat the same call with "
            "acknowledge_risk=true."
        )
    return "\n".join(lines)


def as_markdown() -> str:
    """The registry as a facts document for the knowledge index."""
    parts = ["# Known unstable Modo commands (observed via the bridge)", ""]
    for issue in gated(list(KNOWN_ISSUES)):
        parts += [f"## {issue.command}", issue.note, "", issue.advice, ""]
    deadlock = advisory(list(KNOWN_ISSUES))
    if deadlock:
        parts.append("## Deadlock risk: " + ", ".join(i.command for i in deadlock))
        parts += [_DEADLOCK_NOTE, "", _DEADLOCK_ADVICE, ""]
    parts += [f"## {DELETE_THEN_CLOSE.command} in one script",
              DELETE_THEN_CLOSE.note, "", DELETE_THEN_CLOSE.advice, ""]
    parts += ["## Crash: commandservice query for an unknown command name",
              COMMANDSERVICE_NOTE, ""]
    parts += ["# Known Modo pitfalls and their workarounds", ""]
    for pitfall in PITFALLS:
        parts += [f"## {pitfall.key} ({pitfall.source})", pitfall.note, ""]
    return "\n".join(parts)
