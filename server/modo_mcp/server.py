"""Modo MCP server -- tool surface exposed to the LLM.

Tool descriptions are load-bearing here, not decoration. Modo's API is thinly
represented in model training data compared with Blender's bpy, so the
descriptions actively route the model: verify before guessing, search examples
before improvising, look at the viewport before believing an edit worked.
"""

from __future__ import annotations

import asyncio
import contextvars
import functools
import inspect
import os
import sys
import typing
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.utilities.types import Image
from mcp.types import ToolAnnotations

from . import compat
from . import crashes
from . import formatting as fmt
from . import instances
from . import risky
from .bridge import BridgeError, ModoBridge
from .knowledge.index import KnowledgeIndex, snippet

HOST = os.environ.get("MODO_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("MODO_MCP_PORT", "15678"))
# A port set by the user pins the server to that one Modo, as before 0.5.0.
# Otherwise it picks among the running instances (see instances.py).
PINNED = "MODO_MCP_PORT" in os.environ
TOKEN = os.environ.get("MODO_MCP_TOKEN") or None
INDEX_PATH = Path(os.environ.get(
    "MODO_MCP_INDEX", Path.home() / ".modo_mcp" / "index.json"))
ALLOW_PYTHON = os.environ.get("MODO_MCP_ALLOW_PYTHON", "1") != "0"
# modo_capture_viewport can only return an image. A text-only model cannot use
# it and some clients error on image content, so it is switchable off.
ALLOW_CAPTURE = os.environ.get("MODO_MCP_ALLOW_CAPTURE", "1") != "0"

# --------------------------------------------------------------------------
# Toolsets
#
# Tools come in groups that can be switched on individually. Cinema 4D's
# built-in MCP server does the same with 15 groups, for a reason that applies
# here too: a shorter tool list helps the model choose and costs less context.
# It also gives a real read-only mode -- a model cannot call a tool it is not
# offered, which limits what a prompt-injected model can do.
# --------------------------------------------------------------------------

TOOL_GROUPS: dict[str, str] = {
    "modo_get_scene_summary": "scene",
    "modo_get_scene_graph": "scene",
    "modo_get_item": "scene",
    "modo_get_shader_tree": "scene",
    "modo_get_selection": "scene",
    "modo_get_command_info": "discovery",
    "modo_find_commands": "discovery",
    "modo_search_examples": "discovery",
    "modo_get_sdk_source": "discovery",
    "modo_run_command": "edit",
    "modo_set_channels": "edit",
    "modo_save_scene": "edit",
    "modo_run_python": "python",
    "modo_capture_viewport": "viewport",
    "modo_render": "render",
    "modo_get_job_status": "render",
    "modo_bridge_status": "diagnostics",
    "modo_get_bridge_log": "diagnostics",
    "modo_get_event_log": "diagnostics",
    "modo_get_crash_reports": "diagnostics",
    "modo_undo_last": "edit",
    "modo_begin_action": "edit",
    "modo_commit_action": "edit",
    "modo_rollback_action": "edit",
    "modo_capture_ui": "viewport",
    "modo_restart": "app",
    "modo_list_dialogs": "diagnostics",
    "modo_close_dialog": "app",
    "modo_list_instances": "diagnostics",
    "modo_use_instance": "diagnostics",
    "modo_launch_instance": "app",
}
ALL_GROUPS = sorted(set(TOOL_GROUPS.values()))
PRESETS = {
    "all": ALL_GROUPS,
    "readonly": ["scene", "discovery", "viewport", "diagnostics"],
}


def resolve_toolsets(spec: str | None) -> list[str]:
    """'all', 'readonly', or a comma list of groups and presets."""
    groups: set[str] = set()
    for part in (spec or "all").split(","):
        name = part.strip().lower()
        if not name:
            continue
        if name in PRESETS:
            groups.update(PRESETS[name])
        elif name in ALL_GROUPS:
            groups.add(name)
        else:
            print(f"modo-mcp: unknown toolset {name!r} ignored; known: "
                  f"{', '.join(sorted(PRESETS) + ALL_GROUPS)}", file=sys.stderr)
    # Diagnostics always stay available: without them a broken setup cannot
    # be told apart from a disabled tool.
    groups.add("diagnostics")
    if not ALLOW_PYTHON:
        groups.discard("python")
    if not ALLOW_CAPTURE:
        groups.discard("viewport")
    return sorted(groups)


ENABLED_GROUPS = resolve_toolsets(os.environ.get("MODO_MCP_TOOLSETS"))

mcp = MCPServer(
    name="modo",
    version="0.5.0",
    instructions=(
        "Controls Foundry Modo through a bridge kit running inside "
        "the application.\n\n"
        "Working rules that matter more here than with other 3D tools:\n"
        "1. Start with modo_get_scene_summary to see what is actually open.\n"
        "2. Modo commands are easy to misremember. Before running an unfamiliar "
        "one, confirm it with modo_get_command_info; find candidates with "
        "modo_find_commands. Do not guess argument names.\n"
        "3. modo_search_examples holds real working scripts and verified API "
        "notes from this user's own codebase. Consult it before improvising.\n"
        "4. Refer to items by their stable 'id', never by display name -- names "
        "are not unique in Modo.\n"
        "5. After a modelling change, call modo_capture_viewport to check the "
        "result instead of assuming it worked.\n"
        "6. Code sent to modo_run_python runs on Modo's own Python: 3.10 on "
        "Modo 17.1, 3.9 on Modo 16 (modo_bridge_status shows it). It also "
        "gets 'mcp', a module of workarounds for Modo bugs -- mcp.vmaps(item) "
        "lists vertex maps where geometry.vmaps fails on 17.1 -- and an "
        "open() that defaults to UTF-8 (Modo's locale is ASCII).\n"
        "6b. Modelling tools (poly.bevel, prim.cube, xfrm.transform ...) are "
        "not commands and do not appear in modo_find_commands. Use tool.set "
        "<tool> on, tool.reset <tool>, tool.setAttr <tool> <attr> <value>, "
        "tool.doApply, tool.set <tool> off -- tool.setAttr, not tool.attr: "
        "on 17.1 tool.attr reads back correctly but the tool can ignore it "
        "(distances on extrude and edge chamfer). Read the mesh only after "
        "the tool is switched off; while it is active reads are wrong. "
        "Check new geometry after an extrude. modo_get_command_info on a "
        "tool name lists its attributes and defaults.\n"
        "7. Some commands are known to crash Modo (e.g. deformer.freeze). "
        "The server refuses them until the scene is saved and the call is "
        "repeated with acknowledge_risk=true.\n"
        "8. Every changing call is one undo step. modo_undo_last undoes the "
        "newest one; wrap a multi-step build in modo_begin_action and finish "
        "with modo_commit_action, or undo it all with modo_rollback_action. "
        "A failed modo_run_python / modo_run_command / modo_set_channels call "
        "is undone automatically (rollback_on_error=false keeps its partial "
        "changes). None of these ever undoes the user's own work.\n"
        "9. For kit development: modo_capture_ui shows Modo's UI (menus, "
        "forms, panels); modo_restart restarts Modo so changed plug-ins and "
        "configs load, and reconnects.\n"
        "10. Several Modo instances can run at once, one per chat, but all "
        "chats share this server. When the user works in several chats, or "
        "modo_list_instances shows more than one instance, claim one with "
        "modo_use_instance (or start one with modo_launch_instance) and pass "
        "the token it returns as 'instance' on EVERY Modo call. Never take "
        "over an instance another chat uses without asking the user."
    ),
)

PurposeRequired = Annotated[str, Field(description=(
    "One short sentence, in the language of the conversation, saying what this "
    "does -- for example 'Creates three cubes joined by a bar'. Shown to the "
    "user before they approve the call, and in Modo's event log, so describe "
    "the effect, not the code."))]
PurposeOptional = Annotated[str, Field(description=(
    "For anything that changes the scene: one short sentence about the effect, "
    "shown to the user before approval and in Modo's event log."))]


InstanceArg = Annotated[str, Field(description=(
    "This chat's Modo instance token (modo-xxxxxx) from modo_use_instance or "
    "modo_launch_instance. Pass it on every call once you have one; leave "
    "empty only while a single chat works with Modo."))]

# Tools that manage instances themselves or never reach Modo.
_NO_INSTANCE_ARG = {"modo_list_instances", "modo_use_instance",
                    "modo_launch_instance", "modo_search_examples",
                    "modo_get_sdk_source", "modo_get_crash_reports"}

# The token of the call being handled. A context variable, so concurrent
# calls from different chats each see their own.
_claim: contextvars.ContextVar[str] = contextvars.ContextVar("modo_claim", default="")


def _with_instance(fn):
    """Add the 'instance' argument to a tool and make it current while the
    tool runs."""
    sig = inspect.signature(fn)
    extra = inspect.Parameter("instance", inspect.Parameter.KEYWORD_ONLY,
                              default="", annotation=InstanceArg)

    @functools.wraps(fn)
    async def wrapper(*args, instance: str = "", **kwargs):
        reset = _claim.set((instance or "").strip())
        try:
            return await fn(*args, **kwargs)
        finally:
            _claim.reset(reset)

    hints = typing.get_type_hints(fn, include_extras=True)
    params = [p.replace(annotation=hints.get(p.name, p.annotation))
              for p in sig.parameters.values()]
    wrapper.__signature__ = sig.replace(
        parameters=params + [extra],
        return_annotation=hints.get("return", sig.return_annotation))
    wrapper.__annotations__ = {**hints, "instance": InstanceArg}
    del wrapper.__wrapped__
    return wrapper


def tool(**kwargs):
    """mcp.tool, but only for tools whose group is enabled."""
    def decorator(fn):
        group = TOOL_GROUPS[fn.__name__]  # KeyError = unmapped tool, on purpose
        if fn.__name__ not in _NO_INSTANCE_ARG:
            fn = _with_instance(fn)
        if group in ENABLED_GROUPS:
            return mcp.tool(**kwargs)(fn)
        return fn
    return decorator


# One connection per Modo instance: calls from different chats to different
# instances must not share a socket. The bridge for the call being handled is
# a context variable too.
_default_bridge = ModoBridge(host=HOST, port=PORT, token=TOKEN)
_bridges: dict[tuple[str, int], ModoBridge] = {(HOST, PORT): _default_bridge}
_current: contextvars.ContextVar[ModoBridge | None] = contextvars.ContextVar(
    "modo_bridge", default=None)


def _b() -> ModoBridge:
    return _current.get() or _default_bridge


async def _bridge_for(inst: "instances.Instance") -> ModoBridge:
    key = (inst.host, inst.port)
    bridge = _bridges.get(key)
    if bridge is None:
        bridge = _bridges[key] = ModoBridge(host=inst.host, port=inst.port,
                                            token=TOKEN)
    await bridge.retarget(inst.host, inst.port, inst.pid)
    return bridge
_index: KnowledgeIndex | None = None


def index() -> KnowledgeIndex:
    """The user's index with the bundled facts merged in.

    Merging at load time means facts shipped in a new release reach users
    immediately, without asking them to rebuild their index.
    """
    global _index
    if _index is None:
        from .knowledge.build_index import bundled_facts
        loaded = KnowledgeIndex.load(INDEX_PATH)
        known = {doc.doc_id for doc in loaded.documents}
        extra = [doc for doc in bundled_facts() if doc.doc_id not in known]
        _index = KnowledgeIndex(list(loaded.documents) + extra)
    return _index


# Clients cut a tool call off after about 60 s while Modo keeps working
# (observed with Claude Desktop, 2026-10-18), so the result of a longer call is
# lost and a retry runs the work twice. Calls the model sizes itself are
# capped below that; long work belongs in several calls.
MAX_CALL_MS = 55000


def _cap(timeout_ms: int) -> int:
    return max(1000, min(int(timeout_ms), MAX_CALL_MS))


# -- which Modo instance --------------------------------------------------
#
# The Claude app runs one server process for all its chats, and its requests
# carry nothing that tells chats apart (checked 2026-11-19). So each chat
# carries its own token: modo_use_instance / modo_launch_instance hand it out,
# and the chat passes it as 'instance' on every call. Without a token, calls
# go to the instance this process chose (one chat alone, as before).

_selected: int | None = None   # Modo pid for calls without a token


def _holder() -> str:
    return _claim.get() or instances.server_holder()


def _others_text(insts: "list[instances.Instance]", holder: str = "") -> str:
    return "\n".join("  " + instances.describe(i, holder=holder) for i in insts)


async def _use(inst: "instances.Instance", holder: str) -> None:
    instances.take(inst.pid, holder)
    _current.set(await _bridge_for(inst))


async def _ensure_instance() -> str | None:
    """Choose the Modo instance for the call being handled and make its
    bridge current. None when ready, else why no instance can be used."""
    global _selected
    if PINNED:
        _current.set(_default_bridge)
        return None
    token = _claim.get()
    if token:
        pid = instances.holder_of_token(token)
        inst = instances.find(pid=pid) if pid else None
        if inst is None:
            return (f"No Modo instance is held by token {token} any more: its "
                    "Modo quit or restarted, or the claim lapsed after being "
                    "idle and another chat took the instance. Get a new token "
                    "with modo_use_instance (modo_list_instances shows what is "
                    "free) or modo_launch_instance.")
        other = instances.held_by_other(inst.pid, token)
        if other:
            return (f"Modo pid {inst.pid} was taken over by "
                    f"{other.get('holder')} while this chat was idle. Get a new "
                    "token with modo_use_instance or modo_launch_instance.")
        instances.touch(inst.pid, token)
        _current.set(await _bridge_for(inst))
        return None

    holder = instances.server_holder()
    if _selected is not None:
        inst = instances.find(pid=_selected) if instances.registered(_selected) else None
        if inst is not None and instances.held_by_other(inst.pid, holder) is None:
            instances.touch(inst.pid, holder)
            _current.set(await _bridge_for(inst))
            return None
        if inst is not None:
            old = _selected
            _selected = None
            return (f"The Modo instance used without a token (pid {old}) is "
                    "now held by another chat. Get a token with "
                    "modo_use_instance or modo_launch_instance and pass it as "
                    "'instance' on every call.")
        _selected = None
    insts = await asyncio.to_thread(instances.list_instances)
    if not insts:
        # Kit older than 0.5.0, or Modo not running: the default port, as
        # before; the bridge call says what is wrong.
        _current.set(_default_bridge)
        return None
    free = [i for i in insts if instances.held_by_other(i.pid, holder) is None]
    if not free:
        return (f"All {len(insts)} running Modo instances are in use by other "
                "chats:\n" + _others_text(insts) + "\nStart another one with "
                "modo_launch_instance, or -- only after asking the user -- take "
                "one over with modo_use_instance(pid=..., take_over=true).")
    _selected = free[0].pid
    await _use(free[0], holder)
    return None


async def _call(op: str, payload: dict[str, Any] | None = None,
                timeout_ms: int = 15000) -> tuple[bool, Any, str]:
    """Bridge call reduced to (ok, payload_or_error_text, stdout)."""
    problem = await _ensure_instance()
    if problem:
        return False, problem, ""
    try:
        response = await _b().call(op, payload, timeout_ms)
    except BridgeError as exc:
        return False, str(exc), ""
    if not response.ok:
        return False, response.error_text, response.stdout
    return True, response.result, response.stdout


READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
MUTATING = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                           open_world_hint=False)


# ==========================================================================
# Introspection
# ==========================================================================

@tool(
    description=(
        "Overview of the currently open Modo scene: file, item counts by type, "
        "render camera, current selection and selection mode. Call this first "
        "in any session -- it is cheap and prevents acting on assumptions about "
        "what is open."
    ),
    annotations=READ_ONLY,
)
async def modo_get_scene_summary(
    response_format: Literal["markdown", "json"] = "markdown",
) -> str:
    ok, data, stdout = await _call("scene_summary")
    if not ok:
        return data
    return fmt.with_stdout(
        fmt.render(data, response_format, fmt.scene_summary_md), stdout)


@tool(
    description=(
        "Item hierarchy of the scene as a tree. Returns names, stable ids and "
        "types; channels are omitted by default because a single material can "
        "carry hundreds of them -- fetch those per item with modo_get_item. "
        "Narrow large scenes with root, max_depth or item_types rather than "
        "pulling everything."
    ),
    annotations=READ_ONLY,
)
async def modo_get_scene_graph(
    root: str | None = None,
    max_depth: int = 4,
    item_types: list[str] | None = None,
    include: list[Literal["transforms", "polycount", "visibility"]] | None = None,
    include_channels: Literal["none", "filtered", "all"] = "none",
    limit: int = 200,
    response_format: Literal["markdown", "json"] = "markdown",
) -> str:
    ok, data, stdout = await _call("scene_graph", {
        "root": root, "max_depth": max_depth, "item_types": item_types,
        "include": include or [], "include_channels": include_channels,
        "limit": limit,
    })
    if not ok:
        return data
    return fmt.with_stdout(
        fmt.render(data, response_format, fmt.scene_graph_md), stdout)


@tool(
    description=(
        "Everything about one item: parent, child count and channel values. "
        "By default returns a curated set of channels that matter for the "
        "item's type; pass channels='all' for the complete list, or a list of "
        "names for specific ones. Set include_graphs=true to see item-graph "
        "links -- Modo connects things (texture locators, deformers, "
        "instances) through graphs, not only through parenting."
    ),
    annotations=READ_ONLY,
)
async def modo_get_item(
    item: str,
    channels: str | list[str] = "filtered",
    include_graphs: bool = False,
    response_format: Literal["markdown", "json"] = "markdown",
) -> str:
    ok, data, stdout = await _call("get_item", {
        "item": item, "channels": channels, "include_graphs": include_graphs,
    })
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, response_format, fmt.item_md), stdout)


@tool(
    description=(
        "The scene's shader tree: materials, masks, texture layers and their "
        "settings, in layer order (which is semantically significant in Modo). "
        "Also resolves texture locators and image stills that hang off layers "
        "via the shadeLoc item graph and would be invisible to a plain "
        "hierarchy walk. Use detail='structure' for a big tree, or pass a mask "
        "id as root to inspect one material."
    ),
    annotations=READ_ONLY,
)
async def modo_get_shader_tree(
    root: str | None = None,
    detail: Literal["structure", "filtered", "full"] = "filtered",
    resolve_locators: bool = True,
    limit: int = 300,
    response_format: Literal["markdown", "json"] = "markdown",
) -> str:
    ok, data, stdout = await _call("shader_tree", {
        "root": root, "detail": detail, "resolve_locators": resolve_locators,
        "limit": limit,
    }, timeout_ms=30000)
    if not ok:
        return data
    return fmt.with_stdout(
        fmt.render(data, response_format, fmt.shader_tree_md), stdout)


@tool(
    description=(
        "Current selection. kind='items' returns selected items; 'vertices', "
        "'edges' or 'polygons' return component indices for the active mesh. "
        "Many Modo commands depend on both the selection and the selection "
        "mode, so check this when a command fails for no obvious reason."
    ),
    annotations=READ_ONLY,
)
async def modo_get_selection(
    kind: Literal["items", "vertices", "edges", "polygons"] = "items",
    limit: int = 500,
    offset: int = 0,
) -> str:
    ok, data, stdout = await _call("get_selection",
                                   {"kind": kind, "limit": limit, "offset": offset})
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, "json"), stdout)


@tool(
    description=(
        "Exact signature of a Modo command: description plus every argument "
        "with its type, whether it is optional, and its permitted values. "
        "Also works for modelling tools (poly.bevel, prim.cube ...): for those "
        "it returns the tool's attributes with defaults and how to drive it "
        "with tool.set / tool.setAttr / tool.doApply. "
        "Query this before running any command you are not certain about -- it "
        "reads Modo's live command service, so it is authoritative in a way "
        "that recalled syntax is not."
    ),
    annotations=READ_ONLY,
)
async def modo_get_command_info(
    command: str,
    response_format: Literal["markdown", "json"] = "markdown",
) -> str:
    ok, data, stdout = await _call("command_info", {"command": command})
    if not ok:
        return data
    return fmt.with_stdout(
        fmt.render(data, response_format, fmt.command_info_md), stdout)


@tool(
    description=(
        "Search Modo's command names by keyword, e.g. 'bevel', 'select.', "
        "'uv'. Matching modelling tools are listed separately under 'tools'. "
        "Use this when you do not know what something is called, then "
        "confirm the match with modo_get_command_info."
    ),
    annotations=READ_ONLY,
)
async def modo_find_commands(query: str, limit: int = 25) -> str:
    ok, data, stdout = await _call("find_commands",
                                   {"query": query, "limit": limit})
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, "json"), stdout)


if ALLOW_CAPTURE:
    @tool(
        description=(
            "Screenshot of Modo's active 3D viewport. Modelling is a visual "
            "task: call this after making changes to verify the result rather "
            "than assuming a command did what you intended."
        ),
        annotations=READ_ONLY,
    )
    async def modo_capture_viewport(width: int = 960, height: int = 720) -> Image:
        ok, data, _ = await _call("capture_viewport",
                                  {"width": width, "height": height},
                                  timeout_ms=30000)
        if not ok:
            raise RuntimeError(data)
        path = Path(data["image_path"])
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise RuntimeError(
                f"Modo wrote a screenshot to {path} but it could not be read "
                f"({exc}). Kit and MCP server must share a filesystem."
            ) from exc
        finally:
            try:
                path.unlink()
            except OSError:
                pass
        return Image(data=raw, format="png")


# ==========================================================================
# Undo of the assistant's own work
# ==========================================================================

@tool(
    description=(
        "Undo the newest change the assistant made in Modo (one call of "
        "modo_run_python, modo_run_command, modo_set_channels ... is one undo "
        "step). Safe against the user's own work: if the newest undo step is "
        "not the bridge's because something was changed in Modo since, "
        "nothing is undone and the answer says so. A call that fails is "
        "already undone automatically."
    ),
    annotations=MUTATING,
)
async def modo_undo_last() -> str:
    ok, data, _ = await _call("undo_last", {}, timeout_ms=30000)
    if not ok:
        return data
    if data.get("undone"):
        call = data.get("call") or {}
        what = call.get("purpose") or call.get("op") or "the last call"
        return f"Undone: {what} (step {data.get('step')})."
    return "Nothing undone: " + str(data.get("reason", ""))


@tool(
    description=(
        "Start an action: the following calls can be rolled back together "
        "with modo_rollback_action, or kept with modo_commit_action. Use it "
        "around a multi-step build that should be all or nothing."
    ),
    annotations=READ_ONLY,
)
async def modo_begin_action(label: str) -> str:
    ok, data, _ = await _call("begin", {"label": label})
    if not ok:
        return data
    if not data.get("ok"):
        return "Not started: " + str(data.get("reason", ""))
    return f"Action '{data.get('label')}' started."


@tool(
    description="Keep the changes of the open action and close it.",
    annotations=READ_ONLY,
)
async def modo_commit_action() -> str:
    ok, data, _ = await _call("commit", {})
    if not ok:
        return data
    if not data.get("ok"):
        return "Nothing to commit: " + str(data.get("reason", ""))
    return f"Action '{data.get('label')}' kept ({data.get('steps')} steps)."


@tool(
    description=(
        "Undo every change made since modo_begin_action and close the "
        "action. Stops, and says so, when it reaches an undo step that is "
        "not the bridge's (the user changed something meanwhile), so the "
        "user's work is never undone."
    ),
    annotations=MUTATING,
)
async def modo_rollback_action() -> str:
    ok, data, _ = await _call("rollback", {}, timeout_ms=50000)
    if not ok:
        return data
    text = (f"Action '{data.get('label')}': {data.get('undone')} of "
            f"{data.get('steps')} steps undone.")
    if data.get("reason"):
        text += " " + str(data["reason"])
    return text


# ==========================================================================
# Modo's UI and restart
# ==========================================================================

if ALLOW_CAPTURE:
    @tool(
        description=(
            "Screenshot of Modo's user interface -- menus, toolbars, panels, "
            "forms, viewports -- as Modo draws it. Use it when building or "
            "debugging a kit's UI (did the button appear, is the form laid "
            "out right). target='main' captures the main window; 'windows' "
            "also floating panels, popovers and non-modal dialogs. region "
            "[x, y, width, height] crops the main window (logical pixels). "
            "Modal dialogs cannot be captured: while one is open Modo, and "
            "with it the bridge, waits for it."
        ),
        annotations=READ_ONLY,
    )
    async def modo_capture_ui(target: str = "main",
                              region: list[int] | None = None,
                              max_size: int = 1600) -> list[Image | str]:
        payload: dict[str, Any] = {"target": target, "max_size": max_size}
        if region:
            payload["region"] = region
        ok, data, _ = await _call("capture_ui", payload, timeout_ms=30000)
        if not ok:
            raise RuntimeError(data)
        out: list[Image | str] = []
        for shot in data.get("shots", []):
            path = Path(shot["image_path"])
            try:
                raw = path.read_bytes()
            except OSError as exc:
                raise RuntimeError(f"could not read {path}: {exc}") from exc
            finally:
                try:
                    path.unlink()
                except OSError:
                    pass
            out.append(f"{shot.get('title')} ({shot.get('kind')}, "
                       f"{shot['pixels'][0]}x{shot['pixels'][1]} px, window "
                       f"{shot['logical_size'][0]}x{shot['logical_size'][1]})")
            out.append(Image(data=raw, format="png"))
        return out


async def _modo_pid() -> int | None:
    """Modo's process id: from the last handshake, else from the port --
    the bridge cannot be asked while a dialog blocks it."""
    await _ensure_instance()
    bridge = _b()
    pid = bridge.expected_pid or bridge.server_info.get("pid")
    if pid:
        return int(pid)
    from . import watchdog
    return await watchdog.find_pid(bridge.port)


@tool(
    description=(
        "List the dialogs open in Modo -- title, text and buttons -- read "
        "from outside Modo, so it works while a dialog blocks Modo and the "
        "bridge (calls time out, or the watchdog reports a modal dialog). "
        "Octane's error windows, file pickers, 'save changes?' and other "
        "kits' dialogs cannot be suppressed and show up here. macOS needs "
        "Accessibility permission once for the server's Python and osascript."
    ),
    annotations=READ_ONLY,
)
async def modo_list_dialogs() -> str:
    from . import dialogs
    if not dialogs.supported():
        return dialogs.describe({"error": "unsupported"})
    pid = await _modo_pid()
    if not pid:
        return "Modo's process was not found -- is Modo running?"
    data = await asyncio.to_thread(dialogs.list_windows, pid)
    return dialogs.describe(data)


@tool(
    description=(
        "Close a dialog in Modo from outside Modo. Without button it cancels "
        "(Escape on macOS, Close on Windows) -- the safe answer in nearly "
        "every dialog. With button (its exact label from modo_list_dialogs) "
        "it presses that button. Never press a button that discards work "
        "(Don't Save, Discard, Delete ...) without asking the user. window: "
        "the index from modo_list_dialogs; default the frontmost dialog."
    ),
    annotations=MUTATING,
)
async def modo_close_dialog(window: int | None = None, button: str = "") -> str:
    from . import dialogs
    if not dialogs.supported():
        return dialogs.describe({"error": "unsupported"})
    pid = await _modo_pid()
    if not pid:
        return "Modo's process was not found -- is Modo running?"
    data = await asyncio.to_thread(dialogs.close, pid, window, button)
    return dialogs.describe(data)


@tool(
    description=(
        "Restart Modo, for example after changing a kit's lxserv plug-ins or "
        "configs, which Modo only loads at start. Refuses while a scene has "
        "unsaved changes unless discard_changes=true -- ask the user before "
        "discarding. Needs the bridge to start with Modo (MCP menu > Start "
        "with Modo, or 'mcpBridge.autostart true'), otherwise it could not "
        "reconnect. Waits up to wait_s seconds (at most 40) for the new Modo's "
        "bridge and reports its state."
    ),
    annotations=MUTATING,
)
async def modo_restart(discard_changes: bool = False, wait_s: int = 40) -> str:
    global _selected
    from . import restart
    problem = await _ensure_instance()
    if problem:
        return problem
    bridge = _b()
    holder = _holder()
    old = bridge.expected_pid
    old_inst = instances.find(pid=old) if old else None
    apart = instances.keeps_settings_apart(old_inst) if old_inst else None
    # The new Modo has a new process id: accept whoever answers on the port.
    bridge.expected_pid = None
    text = await restart.restart(
        bridge, _call, discard_changes, max(5, min(int(wait_s), 40)),
        extra_args=[instances.NOCONFIG] if apart else None)
    new_pid = bridge.server_info.get("pid")
    if not PINNED and new_pid and int(new_pid) != old:
        new_pid = int(new_pid)
        if old:
            instances.release(old, holder)
        # The chat keeps its token: the claim moves to the new process.
        instances.take(new_pid, holder)
        if not _claim.get():
            _selected = new_pid
        bridge.expected_pid = new_pid
        new_inst = instances.find(pid=new_pid)
        if apart and new_inst and instances.keeps_settings_apart(new_inst) is False:
            text += ("\nNote: Modo restarted without -dbon:noconfig, so this "
                     "instance will now save Modo's settings when it quits.")
    elif old:
        bridge.expected_pid = old
    return text


@tool(
    description=(
        "Recent entries from Modo's event log. Modo often fails quietly: a "
        "command returns without error while the real reason sits in the log. "
        "Check here when something appears to have done nothing."
    ),
    annotations=READ_ONLY,
)
async def modo_get_event_log(count: int = 30) -> str:
    ok, data, stdout = await _call("event_log", {"count": count})
    if not ok:
        return data
    entries = data.get("entries") or []
    if not entries:
        return "Event log is empty (or unavailable on this Modo build)."
    return fmt.with_stdout("\n".join(entries), stdout)


# ==========================================================================
# Knowledge base
# ==========================================================================

@tool(
    description=(
        "Search working Modo code and verified API notes from this user's own "
        "codebase. Categories: 'script' (standalone lx.eval idioms), 'plugin' "
        "(lxserv command/listener patterns), 'sdk' (functions and classes from "
        "the bundled modo/ and lxu/ packages, with real signatures), 'facts' "
        "(hard-won notes on what actually works in Modo). Consult this before "
        "writing non-trivial Modo code -- it is far more reliable than recall."
    ),
    annotations=READ_ONLY,
)
async def modo_search_examples(
    query: str,
    category: Literal["script", "plugin", "sdk", "facts"] | None = None,
    limit: int = 5,
) -> str:
    knowledge = index()
    if not any(d.category != "facts" for d in knowledge.documents) \
            and category not in (None, "facts"):
        return (f"No knowledge index at {INDEX_PATH}. Build one with:\n"
                "  python -m modo_mcp.knowledge.build_index "
                "--scripts <Modo Scripts dir> --repo <kit repo> "
                f"--out {INDEX_PATH}")
    hits = knowledge.search(query, category=category, limit=limit)
    if not hits:
        return (f"No matches for {query!r}"
                + (f" in category {category!r}" if category else "")
                + ". Try different keywords, or drop the category filter.")

    blocks = []
    for doc, score in hits:
        header = f"## {doc.title}  [{doc.category}, score {score:.1f}]"
        meta = []
        if doc.qualified_name:
            meta.append(f"name: {doc.qualified_name}")
        if doc.meta.get("summary"):
            meta.append(doc.meta["summary"])
        if doc.meta.get("docstring"):
            meta.append(doc.meta["docstring"].strip().splitlines()[0])
        meta.append(f"source: {doc.source}")
        blocks.append(f"{header}\n" + "\n".join(meta)
                      + f"\n\n```python\n{snippet(doc)}\n```")
    return fmt.clamp("\n\n".join(blocks))


@tool(
    description=(
        "Full source of one SDK function or class by qualified name, e.g. "
        "'modo.scene.Scene.items' or 'modo.item.Item.childAtIndex'. Use after "
        "modo_search_examples when the exact signature or behaviour matters."
    ),
    annotations=READ_ONLY,
)
async def modo_get_sdk_source(qualified_name: str) -> str:
    knowledge = index()
    doc = knowledge.get(qualified_name)
    if doc is None:
        hits = knowledge.search(qualified_name, category="sdk", limit=5)
        if not hits:
            return f"No SDK entry named {qualified_name!r}."
        names = ", ".join(d.qualified_name for d, _ in hits)
        return f"No exact match for {qualified_name!r}. Closest: {names}"
    return fmt.clamp(f"# {doc.qualified_name}\nsource: {doc.source}\n\n"
                     f"```python\n{doc.text}\n```")


# ==========================================================================
# Execution
# ==========================================================================

@tool(
    description=(
        "Run one Modo command, e.g. 'item.create mesh' or 'select.type "
        "polygon'. Append ' ?' to query a value instead of setting it. "
        "Modelling tools such as bevel, extrude or primitives are not "
        "commands: drive them with 'tool.set <tool> on', 'tool.setAttr <tool> "
        "<attr> <value>', 'tool.doApply', 'tool.set <tool> off'. "
        "Verify unfamiliar commands with modo_get_command_info first: a wrong "
        "argument name fails rather than being ignored. Never query "
        "'commandservice command.<attr> ? {name}' for an unverified name -- "
        "it crashes Modo 17.1, so the bridge refuses it. Commands known to "
        "crash Modo are refused until repeated with acknowledge_risk=true -- "
        "save the scene before doing so. For anything that changes the scene, "
        "fill 'purpose' with one plain sentence about the effect."
    ),
    annotations=MUTATING,
)
async def modo_run_command(command: str, purpose: PurposeOptional = "",
                           timeout_ms: int = 15000,
                           acknowledge_risk: bool = False,
                           rollback_on_error: bool = True) -> str:
    issues = risky.scan(command)
    if risky.gated(issues) and not acknowledge_risk:
        return risky.warning(risky.gated(issues))
    payload: dict[str, Any] = {"command": command,
                               "rollback_on_error": rollback_on_error}
    if purpose:
        payload["purpose"] = purpose
    ok, data, stdout = await _call("run_command", payload, timeout_ms=_cap(timeout_ms))
    if not ok:
        return "\n\n".join([data] + risky.pitfall_notes(command, failed=True))
    text = fmt.with_stdout(fmt.render(data, "json"), stdout)
    for note in risky.pitfall_notes(command):
        text += "\n\nNote: " + note
    if risky.advisory(issues):
        text += "\n\n" + risky.deadlock_note(risky.advisory(issues), False)
    return text


if ALLOW_PYTHON:
    @tool(
        description=(
            "Run Python inside Modo. 'lx', 'lxu', 'modo' and 'scene' (the "
            "current scene) are preloaded. The value of a trailing expression, "
            "or of a variable named RESULT, is returned. Runs on Modo's own "
            "Python (3.10 on Modo 17.1, 3.9 on Modo 16); code is checked "
            "against that version first. 'mcp' holds workarounds for Modo "
            "bugs: mcp.vmaps(item) lists vertex maps where geometry.vmaps "
            "fails on 17.1. Keep each call under about 50 s (timeout_ms is "
            "capped at 55000): the client gives up after about 60 s while "
            "Modo keeps working, so split long builds into steps and never "
            "re-run a call that timed out without checking the scene first. "
            "Prefer this over long chains of single "
            "commands. Code using a command known to crash Modo is refused "
            "until repeated with acknowledge_risk=true. Always fill 'purpose' "
            "with one plain sentence about the effect: the user reads it, not "
            "the code, when deciding whether to approve."
        ),
        annotations=MUTATING,
    )
    async def modo_run_python(purpose: PurposeRequired, code: str, timeout_ms: int = 30000,
                              acknowledge_risk: bool = False,
                              rollback_on_error: bool = True) -> str:
        issues = risky.scan(code)
        if risky.gated(issues) and not acknowledge_risk:
            return risky.warning(risky.gated(issues))
        problem = await _ensure_instance()
        if problem:
            return problem
        target = await _b().python_target()
        problems = compat.check(code, target)
        if problems:
            # Caught before the round trip so the model gets an exact reason
            # instead of a runtime TypeError from deep inside Modo.
            return compat.format_problems(problems, target)
        ok, data, stdout = await _call("run_python",
                                       {"code": code, "purpose": purpose,
                                        "rollback_on_error": rollback_on_error},
                                       timeout_ms=_cap(timeout_ms))
        if not ok:
            return "\n\n".join([data] + risky.pitfall_notes(code, failed=True))
        notes = risky.pitfall_notes(code)
        text = fmt.with_stdout(fmt.render(data, "json"), stdout)
        for note in notes:
            text += "\n\nNote: " + note
        if risky.advisory(issues):
            text += "\n\n" + risky.deadlock_note(risky.advisory(issues), True)
        return text


@tool(
    description=(
        "Set channel values on items in one batch, e.g. position, material "
        "colour or a light's radiance. Returns the old and new value of each "
        "write. Safer than hand-writing item.channel commands, and applied as "
        "a single undo step. Use atomic=true to abort the whole batch on the "
        "first failure. Writes that would not change the value are skipped "
        "(every write fires all scene listeners), and NaN or infinite values "
        "are refused."
    ),
    annotations=MUTATING,
)
async def modo_set_channels(
    writes: list[dict[str, Any]],
    atomic: bool = False,
) -> str:
    ok, data, stdout = await _call("set_channels",
                                   {"writes": writes, "atomic": atomic})
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, "json"), stdout)


@tool(
    description=(
        "Save the scene. With no path, saves over the current file; with a "
        "path, saves as that file (set overwrite=true to replace an existing "
        "one). incremental=true writes a numbered version alongside."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                idempotent_hint=True, open_world_hint=False),
)
async def modo_save_scene(
    path: str | None = None,
    overwrite: bool = False,
    incremental: bool = False,
) -> str:
    ok, data, stdout = await _call("save_scene", {
        "path": path, "overwrite": overwrite, "incremental": incremental,
    }, timeout_ms=60000)
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, "json"), stdout)


@tool(
    description=(
        "Start a render. Returns a job_id immediately because rendering takes "
        "far longer than a tool call should block -- poll modo_get_job_status "
        "for the image."
    ),
    annotations=MUTATING,
)
async def modo_render(frame: int | None = None) -> str:
    ok, data, stdout = await _call("render", {"frame": frame}, timeout_ms=120000)
    if not ok:
        return data
    return fmt.with_stdout(fmt.render(data, "json"), stdout)


@tool(
    description=(
        "Check a render job started with modo_render. When finished, returns "
        "the rendered image."
    ),
    annotations=READ_ONLY,
)
async def modo_get_job_status(job_id: str) -> Any:
    ok, data, _ = await _call("job_status", {"job_id": job_id})
    if not ok:
        return data
    if data.get("state") == "done" and data.get("image_path"):
        path = Path(data["image_path"])
        try:
            return Image(data=path.read_bytes(), format="png")
        except OSError:
            return (f"Job {job_id} finished but its image at {path} could not "
                    "be read.")
    return fmt.render(data, "json")


@tool(
    description=(
        "Recent entries from the kit's forensic log, which is written to disk "
        "and flushed before every operation. If Modo crashed or the bridge "
        "went unreachable, the last entry names exactly what was running when "
        "it died -- check this first after any hard failure."
    ),
    annotations=READ_ONLY,
)
async def modo_get_bridge_log(count: int = 40) -> str:
    ok, data, _ = await _call("bridge_log", {"count": count}, timeout_ms=10000)
    if not ok:
        return data
    entries = data.get("entries") or []
    header = f"Log: {data.get('path')}\n\n"
    if not entries:
        return header + "No entries yet."
    return fmt.clamp(header + "\n".join(entries))


@tool(
    description=(
        "Modo's recent crash and hang reports (macOS), each classified -- "
        "crash while quitting, crash during a Python call, crash inside Modo, "
        "hang or GIL deadlock -- and matched against the bridge's forensic "
        "log: when a bridge operation was running and never finished, it is "
        "named with its purpose and code. Works while Modo is down. Use after "
        "Modo crashed or the bridge became unreachable, and before retrying "
        "the same operation."
    ),
    annotations=READ_ONLY,
)
async def modo_get_crash_reports(days: int = 7, limit: int = 10) -> str:
    days = max(1, min(int(days), 90))
    limit = max(1, min(int(limit), 50))
    reports = await asyncio.to_thread(crashes.collect, days, limit)
    return fmt.clamp(crashes.as_markdown(reports, days))


_TOKEN_NOTE = (
    "Pass instance='{token}' on every Modo tool call from now on in this "
    "chat. Several chats share one MCP server, and the token is the only way "
    "it can tell them apart.")


@tool(
    description=(
        "List the Modo instances that run a bridge -- several can run side by "
        "side so that several chats can work at once -- with process id, "
        "port, whether it is Modo's main instance, and which chat uses it. "
        "Pass this chat's token as instance to see which one is yours."
    ),
    annotations=READ_ONLY,
)
async def modo_list_instances(instance: InstanceArg = "") -> str:
    token = (instance or "").strip()
    holder = token or instances.server_holder()
    lines = []
    if PINNED:
        lines.append(f"Pinned to port {PORT} by MODO_MCP_PORT; other "
                     "instances are not used.")
    insts = await asyncio.to_thread(instances.list_instances)
    if not insts:
        lines.append("No Modo instance has announced a bridge (Modo not "
                     "running, bridge stopped, or a kit older than 0.5.0 -- "
                     f"then only port {PORT} is used).")
        return "\n".join(lines)
    for inst in insts:
        lease = instances.read_lease(inst.pid)
        mine = bool(lease) and lease.get("holder") == holder
        lines.append(("* " if mine else "- ")
                     + instances.describe(inst, holder=holder))
    if not token:
        lines.append("This chat has no token. With several chats working at "
                     "once, get one with modo_use_instance.")
    return "\n".join(lines)


@tool(
    description=(
        "Claim a Modo instance for this chat and get the token to pass as "
        "'instance' on every further Modo call. Without pid/port it takes a "
        "free instance (Modo's main one first). An instance another chat "
        "uses is refused unless take_over=true -- ask the user before taking "
        "it over, the other chat may be in the middle of work. Give your "
        "current token as instance to switch: its claim is released."
    ),
    annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False,
                                open_world_hint=False),
)
async def modo_use_instance(pid: int | None = None, port: int | None = None,
                            take_over: bool = False,
                            instance: InstanceArg = "") -> str:
    if PINNED:
        return (f"This server is pinned to port {PORT} by MODO_MCP_PORT; "
                "remove that setting to choose among instances.")
    insts = await asyncio.to_thread(instances.list_instances)
    if not insts:
        return ("No Modo instance has announced a bridge. Start Modo with the "
                "bridge (kit 0.5.0 or later).")
    old_token = (instance or "").strip()

    def blocking(inst_pid: int) -> dict[str, Any] | None:
        # A claim without token made through this server is not a reason to
        # refuse: chats with a token take precedence over those without.
        lease = instances.held_by_other(inst_pid, old_token or "-")
        if lease and lease.get("holder") == instances.server_holder():
            return None
        return lease

    if pid is None and port is None:
        free = [i for i in insts if blocking(i.pid) is None]
        if not free:
            return ("All running Modo instances are in use by other chats:\n"
                    + _others_text(insts) + "\nStart another with "
                    "modo_launch_instance, or ask the user before taking one "
                    "over (pid=..., take_over=true).")
        inst = free[0]
    else:
        inst = next((i for i in insts if i.pid == pid or i.port == port), None)
        if inst is None:
            return "No such running instance.\n" + _others_text(insts)
    holder = blocking(inst.pid)
    if holder and not take_over:
        return (f"Modo pid {inst.pid} is in use by another chat "
                f"({holder.get('holder')}). Ask the user; take_over=true takes "
                "it anyway.")
    if old_token:
        old_pid = instances.holder_of_token(old_token)
        if old_pid and old_pid != inst.pid:
            instances.release(old_pid, old_token)
    token = old_token if old_token and instances.holder_of_token(old_token) == inst.pid \
        else instances.new_token()
    await _use(inst, token)
    reset = _claim.set(token)
    try:
        ok, data, _ = await _call("scene_summary", timeout_ms=5000)
    finally:
        _claim.reset(reset)
    state = "connected" if ok else f"not answering yet: {data}"
    return (f"This chat now works with Modo {instances.describe(inst, holder=token)}"
            f" -- {state}.\nToken: {token}\n" + _TOKEN_NOTE.format(token=token))


@tool(
    description=(
        "Start an additional Modo instance for this chat, for example when "
        "all running instances are used by other chats, and get the token to "
        "pass as 'instance' on every further call. It starts with "
        "-dbon:noconfig, so it never overwrites Modo's settings when it "
        "quits. Needs the bridge to start with Modo (autostart). Waits up to "
        "wait_s seconds (at most 40) for its bridge. Each instance takes "
        "memory and may need its own licence seat (Octane often allows one "
        "session). Give your current token as instance to release its claim."
    ),
    annotations=MUTATING,
)
async def modo_launch_instance(wait_s: int = 40, instance: InstanceArg = "") -> str:
    import time
    if PINNED:
        return (f"This server is pinned to port {PORT} by MODO_MCP_PORT; "
                "remove that setting to use several instances.")
    if not instances.autostart_on():
        return ("Not started: the bridge does not start with Modo, so the new "
                "instance could not be reached. Turn it on with "
                "modo_run_command('mcpBridge.autostart true') or MCP menu > "
                "Start with Modo, then try again.")
    before = await asyncio.to_thread(instances.list_instances)
    executable = next((i.executable for i in before if i.executable), "")
    if not executable:
        return ("Not started: no running Modo has reported where Modo is "
                "installed (Modo not running, or a kit older than 0.5.0). "
                "Start Modo yourself first.")
    if len(before) >= 10:
        return "Not started: 10 instances already run a bridge (ports 15678-15687)."
    known = {i.pid for i in before}
    started = time.time()
    await asyncio.to_thread(instances.launch, executable, True)
    deadline = started + max(5, min(int(wait_s), 40))
    new = None
    while time.time() < deadline:
        await asyncio.sleep(1.0)
        fresh = [i for i in await asyncio.to_thread(instances.list_instances)
                 if i.pid not in known]
        if fresh:
            new = fresh[0]
            break
    took = int(time.time() - started)
    if new is None:
        return (f"Started Modo, but its bridge has not announced itself after "
                f"{took} s -- it may still be loading, or a licence or other "
                "dialog is waiting. Check modo_list_instances in a moment, "
                "then claim it with modo_use_instance.")
    old_token = (instance or "").strip()
    if old_token:
        old_pid = instances.holder_of_token(old_token)
        if old_pid:
            instances.release(old_pid, old_token)
    token = instances.new_token()
    await _use(new, token)
    return (f"Started a new Modo instance after {took} s: "
            f"{instances.describe(new, holder=token)}. Its scene is empty.\n"
            f"Token: {token}\n" + _TOKEN_NOTE.format(token=token))


@tool(
    description=(
        "Bridge diagnostics: whether the kit is reachable, which main-thread "
        "pump strategy is active, and how many documents the knowledge index "
        "holds. Use when tools start failing to tell a Modo-side problem from "
        "a connection one."
    ),
    annotations=READ_ONLY,
)
async def modo_bridge_status() -> str:
    problem = await _ensure_instance()
    bridge = _b()
    target = (f"Modo pid {bridge.expected_pid} on {bridge.host}:{bridge.port}"
              if bridge.expected_pid else f"{bridge.host}:{bridge.port}")
    lines = [f"MCP server (pid {instances.me()}) -> {target}",
             f"toolsets: {', '.join(ENABLED_GROUPS)}"]
    if problem:
        lines.append("instance: " + problem)
    try:
        ok, data, _ = await _call("scene_summary", timeout_ms=5000)
        lines.append("bridge: reachable" if ok else f"bridge: error -- {data}")
        if bridge.server_info:
            lines.append(f"kit pump strategy: "
                         f"{bridge.server_info.get('pump', 'unknown')}")
            python = bridge.server_info.get("python")
            if python:
                lines.append("Modo's Python: " + ".".join(str(p) for p in python))
            modo_info = bridge.server_info.get("modo") or {}
            if modo_info.get("version"):
                lines.append(f"Modo version: {modo_info['version']}"
                             + (f" build {modo_info['build']}"
                                if modo_info.get("build") else ""))
        if not ok:
            lines.append(
                "If the kit was reachable earlier, Modo may have crashed. "
                "modo_get_bridge_log shows what ran last; restart Modo and "
                "run mcpBridge.start again.")
    except Exception as exc:
        lines.append(f"bridge: unreachable -- {exc}")

    try:
        recent = await asyncio.to_thread(crashes.collect, 1, 20)
        live = [r for r in recent if r.kind != "quit"]
        if live:
            lines.append(f"Modo crash/hang reports in the last 24 h: {len(live)} "
                         "(details: modo_get_crash_reports)")
    except Exception:
        pass

    stats = index().stats()
    lines.append(f"knowledge index: {INDEX_PATH}")
    lines.append(f"  {stats['documents']} documents {stats['by_category']}")
    return "\n".join(lines)


def _release_leases() -> None:
    try:
        instances.release_all()
    except Exception:
        pass


def main() -> None:
    # `modo-mcp setup ...` configures a client; anything else runs the server.
    # MCP clients start the server with no arguments.
    if len(sys.argv) > 1 and sys.argv[1] == "setup":
        from .setup_client import main as setup_main
        raise SystemExit(setup_main(sys.argv[2:]))
    import atexit
    atexit.register(_release_leases)
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
