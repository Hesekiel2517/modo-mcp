# python
"""Scene traversal.

Generalised from ShaderTreeToUSD by Sylvain Bergeon
(https://github.com/SylvainBergeon/ShaderTreeToUSD)'s _JSON_export_item. That walker was only ever
entered at the polyRender item, but the traversal itself was never shader-tree
specific: it recurses childCount()/childAtIndex() over any item hierarchy.

Two things are added for MCP use:

  * depth/type/count limits, because an LLM context budget is finite in a way a
    file export's is not;
  * the itemGraph dependency hop stays optional and configurable rather than
    hardcoded to shadeLoc.

The graph hop matters: Modo links relevant items through item graphs, not only
through parent/child. A texture locator or videoStill hangs off an imageMap via
sGRAPH_SHADELOC and is invisible to a naive childAtIndex() walk.
"""

from . import channels as channels_mod
from . import filters_table


class WalkLimits(object):
    def __init__(self, max_depth=4, max_items=200):
        self.max_depth = max_depth
        self.max_items = max_items
        self.count = 0
        self.truncated = False

    def take(self):
        """Consume one item slot; False once the budget is exhausted."""
        if self.count >= self.max_items:
            self.truncated = True
            return False
        self.count += 1
        return True


# Item types whose shader-tree dependencies live on the shadeLoc graph rather
# than in the child list (ported from _XML_export_item).
def _shadeloc_source_types():
    import lx
    types = []
    for name in ("sITYPE_IMAGEMAP", "sITYPE_NOISE", "sITYPE_CELLULAR",
                 "sITYPE_FALLOFF", "sITYPE_GRADIENT"):
        try:
            types.append(getattr(lx.symbol, name))
        except AttributeError:
            continue
    return types


def _shadeloc_target_types():
    import lx
    types = []
    for name in ("sITYPE_VIDEOSTILL", "sITYPE_TEXTURELOC"):
        try:
            types.append(getattr(lx.symbol, name))
        except AttributeError:
            continue
    return types


def item_ref(item):
    """Minimal identity block. The 'id' is stable; names are not unique."""
    return {"name": item.name, "id": item.id, "type": item.type}


def _transforms(item):
    out = {}
    for attr, key in (("position", "position"), ("rotation", "rotation"),
                      ("scale", "scale")):
        try:
            value = getattr(item, attr)
            out[key] = list(value.get()) if hasattr(value, "get") else list(value)
        except Exception:
            continue
    return out


def _polycount(item):
    try:
        geo = item.geometry
        return {"polygons": len(geo.polygons), "vertices": len(geo.vertices),
                "edges": len(geo.edges)}
    except Exception:
        return None


def _visibility(item):
    try:
        chan = item.channel("visible")
        return chan.get() if chan is not None else None
    except Exception:
        return None


def resolve_channels(item, include_channels):
    """include_channels: "none" | "filtered" | "all" | [names]."""
    if include_channels in (None, "none"):
        return None
    if include_channels == "all":
        return channels_mod.read_channels(item, None)
    if include_channels == "filtered":
        wanted = filters_table.filtered_channels(item.type)
        return channels_mod.read_channels(item, wanted)
    return channels_mod.read_channels(item, list(include_channels))


def walk_item(item, limits, depth=0, include_channels="none", include=(),
              item_types=None, follow_shadeloc=False,
              _shadeloc_sources=None, _shadeloc_targets=None):
    """Recursive item -> dict. Returns None if the item is filtered out."""
    if item_types and item.type not in item_types:
        # Filtered items still get traversed through, so a matching child of a
        # non-matching parent is not lost.
        node = None
    else:
        if not limits.take():
            return None
        node = item_ref(item)
        if "transforms" in include:
            node["transforms"] = _transforms(item)
        if "polycount" in include:
            count = _polycount(item)
            if count is not None:
                node["polycount"] = count
        if "visibility" in include:
            node["visible"] = _visibility(item)
        channel_data = resolve_channels(item, include_channels)
        if channel_data is not None:
            node["channels"] = channel_data

    children = []

    if follow_shadeloc:
        if _shadeloc_sources is None:
            _shadeloc_sources = _shadeloc_source_types()
            _shadeloc_targets = _shadeloc_target_types()
        if item.type in _shadeloc_sources:
            children.extend(_walk_shadeloc(
                item, limits, depth, include_channels, include, item_types,
                _shadeloc_sources, _shadeloc_targets))

    if limits.max_depth < 0 or depth < limits.max_depth:
        try:
            child_count = item.childCount()
        except Exception:
            child_count = 0
        for index in range(child_count):
            try:
                child = item.childAtIndex(index)
            except Exception:
                continue
            sub = walk_item(child, limits, depth + 1, include_channels,
                            include, item_types, follow_shadeloc,
                            _shadeloc_sources, _shadeloc_targets)
            if sub is not None:
                children.append(sub)
    elif node is not None:
        try:
            remaining = item.childCount()
        except Exception:
            remaining = 0
        if remaining:
            node["children_truncated"] = remaining
            limits.truncated = True

    if node is None:
        # Non-matching item: splice matching descendants into the parent.
        return {"_splice": children} if children else None
    if children:
        node["children"] = children
    return node


def _walk_shadeloc(item, limits, depth, include_channels, include, item_types,
                   sources, targets):
    """Pull in shadeLoc-linked dependencies that are not real children."""
    import lx
    found = []
    try:
        graph = item.itemGraph(lx.symbol.sGRAPH_SHADELOC)
        for fwd in graph.forward(item.name):
            if fwd.type not in targets:
                continue
            sub = walk_item(fwd, limits, depth + 1, include_channels, include,
                            item_types, True, sources, targets)
            if sub is not None:
                sub["_via"] = "shadeLoc"
                found.append(sub)
    except Exception:
        pass
    return found


def flatten_splices(nodes):
    """Remove the _splice placeholders produced by type filtering."""
    out = []
    for node in nodes:
        if node is None:
            continue
        if "_splice" in node:
            out.extend(flatten_splices(node["_splice"]))
            continue
        if "children" in node:
            node["children"] = flatten_splices(node["children"])
            if not node["children"]:
                del node["children"]
        out.append(node)
    return out
