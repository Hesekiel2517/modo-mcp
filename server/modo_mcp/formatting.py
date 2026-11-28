"""Response shaping for LLM consumption.

Two jobs: keep responses inside a context budget, and render them either as
compact JSON or as scannable Markdown. Truncation is never silent -- a trimmed
response always says so and says how to ask more narrowly, because a model that
cannot tell a small scene from a trimmed one will draw wrong conclusions.
"""

from __future__ import annotations

import json
import os
from typing import Any

# Roughly 10k tokens at the default. That is fine for a frontier model with a
# large context window and far too much for a locally hosted one, so it is
# tunable without editing code: MODO_MCP_MAX_CHARS=10000 is a sensible starting
# point for a 27B-class model, lower still for anything smaller.
MAX_RESPONSE_CHARS = int(os.environ.get("MODO_MCP_MAX_CHARS", "40000"))


def render(data: Any, response_format: str = "json",
           markdown_fn=None, budget: int | None = None) -> str:
    if response_format == "markdown" and markdown_fn is not None:
        text = markdown_fn(data)
    else:
        text = json.dumps(data, indent=2, ensure_ascii=False, default=str)
    return clamp(text, budget)


def clamp(text: str, budget: int | None = None) -> str:
    budget = MAX_RESPONSE_CHARS if budget is None else budget
    if len(text) <= budget:
        return text
    kept = text[:budget]
    return (
        f"{kept}\n\n...[response truncated at {budget:,} characters. "
        "Narrow the request: pass a specific item id as root, lower max_depth, "
        "filter with item_types, or ask for fewer channels.]"
    )


def with_stdout(text: str, stdout: str) -> str:
    """Append captured Modo output; often the only trace of what happened."""
    if not stdout.strip():
        return text
    return f"{text}\n\n--- Modo output ---\n{stdout.rstrip()}"


# --------------------------------------------------------------------------
# Markdown renderers
# --------------------------------------------------------------------------

def scene_summary_md(data: dict[str, Any]) -> str:
    lines = ["# Scene"]
    lines.append(f"- File: {data.get('filename') or '(unsaved)'}")
    if data.get("fps"):
        lines.append(f"- FPS: {data['fps']}  Range: {data.get('scene_range')}")
    lines.append(f"- Items: {data.get('total_items')}")

    counts = data.get("item_counts") or {}
    if counts:
        listing = ", ".join(f"{name} ×{count}"
                            for name, count in sorted(counts.items()))
        lines.append(f"- By type: {listing}")

    camera = data.get("render_camera")
    if camera:
        lines.append(f"- Render camera: {camera.get('name')} ({camera.get('id')})")

    selection = data.get("selection") or {}
    lines.append(f"- Selection mode: {data.get('select_mode')}")
    if selection.get("items"):
        listing = ", ".join(f"{i['name']} [{i['id']}]" for i in selection["items"])
        lines.append(f"- Selected ({selection.get('count')}): {listing}")
    else:
        lines.append("- Selected: nothing")
    return "\n".join(lines)


def scene_graph_md(data: dict[str, Any]) -> str:
    lines = ["# Scene graph"]

    def walk(nodes: list[dict[str, Any]], depth: int = 0) -> None:
        for node in nodes:
            indent = "  " * depth
            extra = []
            if "polycount" in node:
                extra.append(f"{node['polycount'].get('polygons')} polys")
            if node.get("visible") is not None:
                extra.append("visible" if node["visible"] else "hidden")
            suffix = f"  ({', '.join(extra)})" if extra else ""
            via = " <- shadeLoc" if node.get("_via") else ""
            lines.append(
                f"{indent}- {node.get('name')} [{node.get('type')}] "
                f"`{node.get('id')}`{suffix}{via}")
            if node.get("channels"):
                for name, chan in list(node["channels"].items())[:12]:
                    lines.append(f"{indent}    {name} = {_short_value(chan)}")
            if node.get("children_truncated"):
                lines.append(f"{indent}    ...{node['children_truncated']} "
                             "more children (raise max_depth)")
            walk(node.get("children") or [], depth + 1)

    walk(data.get("items") or [])
    lines.append(f"\n{data.get('returned_items', 0)} items returned"
                 + (" (truncated)" if data.get("truncated") else ""))
    if data.get("hint"):
        lines.append(f"\n{data['hint']}")
    return "\n".join(lines)


def item_md(data: dict[str, Any]) -> str:
    lines = [f"# {data.get('name')} [{data.get('type')}]",
             f"id: `{data.get('id')}`"]
    parent = data.get("parent")
    if parent:
        lines.append(f"parent: {parent.get('name')} `{parent.get('id')}`")
    lines.append(f"children: {data.get('child_count', 0)}")

    channels = data.get("channels") or {}
    if channels:
        lines.append("\n## Channels")
        for name, chan in channels.items():
            lines.append(f"- **{name}** = {_short_value(chan)}  "
                         f"_({chan.get('type')}/{chan.get('storageType')})_"
                         if isinstance(chan, dict) else f"- **{name}** = {chan}")
    if data.get("channels_omitted"):
        lines.append(f"\n_{data['channels_omitted']} further channels omitted; "
                     "use channels='all' to see them._")

    graphs = data.get("graphs") or {}
    if graphs:
        lines.append("\n## Item graphs")
        for name, entry in graphs.items():
            for direction in ("forward", "reverse"):
                targets = entry.get(direction) or []
                if targets:
                    listing = ", ".join(f"{t['name']} [{t['type']}]"
                                        for t in targets[:8])
                    lines.append(f"- {name} ({direction}): {listing}")
    return "\n".join(lines)


def shader_tree_md(data: dict[str, Any]) -> str:
    lines = ["# Shader tree"]

    def walk(node: dict[str, Any] | None, depth: int = 0) -> None:
        if not node:
            return
        indent = "  " * depth
        channels = node.get("channels") or {}
        bits = []
        for key in ("effect", "enable", "blend", "opacity", "ptag"):
            if key in channels:
                bits.append(f"{key}={_short_value(channels[key])}")
        suffix = f"  ({', '.join(bits)})" if bits else ""
        via = " <- shadeLoc" if node.get("_via") else ""
        lines.append(f"{indent}- {node.get('name')} [{node.get('type')}] "
                     f"`{node.get('id')}`{suffix}{via}")
        for child in node.get("children") or []:
            walk(child, depth + 1)

    walk(data.get("shader_tree"))
    if data.get("truncated"):
        lines.append(f"\n{data.get('hint', 'Result truncated.')}")
    lines.append("\n_Layer order is significant and preserved above._")
    return "\n".join(lines)


def tool_info_md(data: dict[str, Any]) -> str:
    lines = [f"# {data.get('name')} (modelling tool, not a command)"]
    if data.get("note"):
        lines.append(f"\n{data['note']}")
    lines.append("\n## Usage")
    lines.append("```")
    lines.extend(data.get("usage") or [])
    lines.append("```")
    attrs = data.get("attributes") or []
    if attrs:
        lines.append("\n## Attributes (name : type = default)")
        for attr in attrs:
            default = attr.get("default")
            shown = f" = {default}" if default not in (None, "") else ""
            lines.append(f"- `{attr.get('name')}` : {attr.get('type_name', '?')}{shown}")
    elif data.get("attributes_error"):
        lines.append(f"\nAttributes could not be read: {data['attributes_error']}")
    return "\n".join(lines)


def command_info_md(data: dict[str, Any]) -> str:
    if data.get("kind") == "tool":
        return tool_info_md(data)
    lines = [f"# {data.get('name')}"]
    if data.get("username"):
        lines.append(f"_{data['username']}_")
    if data.get("description"):
        lines.append(f"\n{data['description']}")

    args = data.get("arguments") or []
    if not args:
        lines.append("\nNo arguments.")
        return "\n".join(lines)

    lines.append("\n## Arguments")
    for arg in args:
        flags = []
        # Required-ness is shown whenever it is known, not only when no other
        # flag applies -- a queryable argument can still be mandatory.
        if arg.get("optional") is False:
            flags.append("**required**")
        elif arg.get("optional"):
            flags.append("optional")
        if arg.get("query"):
            flags.append("queryable")
        if arg.get("variable"):
            flags.append("variable")
        flag_text = f" ({', '.join(flags)})" if flags else ""
        type_name = arg.get("type_name") or arg.get("type")
        lines.append(f"- `{arg.get('name')}` : {type_name}{flag_text}")
        if arg.get("default") not in (None, ""):
            lines.append(f"    default: {arg['default']}")
        if arg.get("value_hints"):
            lines.append(f"    values: {', '.join(map(str, arg['value_hints']))}")
        if arg.get("description"):
            lines.append(f"    {arg['description']}")
    return "\n".join(lines)


def _short_value(chan: Any, limit: int = 80) -> str:
    """Compact one channel value; gradients get summarised, never dumped."""
    if isinstance(chan, dict) and "value" in chan:
        value = chan["value"]
    else:
        value = chan
    if isinstance(value, dict):
        if "keys" in value:
            return f"<gradient, {len(value['keys'])} keys>"
        if "components" in value:
            parts = ", ".join(f"{k}:{len(v)}"
                              for k, v in value["components"].items())
            return f"<gradient keys per component: {parts}>"
        if "error" in value:
            return f"<error: {value['error']}>"
    text = json.dumps(value, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"
