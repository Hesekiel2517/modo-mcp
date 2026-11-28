# python
"""Read-only introspection ops."""

from . import channels as channels_mod
from . import filters_table
from . import walker
from .errors import OpError

_SUMMARY_TYPES = ("mesh", "meshInst", "camera", "light", "locator",
                  "groupLocator", "replicator", "deform", "advancedMaterial",
                  "mask", "imageMap", "videoStill", "textureLoc")


def _scene():
    import modo
    return modo.scene.current()


def resolve_item(scene, ref):
    """Find an item by id first, then by name.

    Ids are preferred everywhere in this bridge because Modo item names are not
    unique. An ambiguous name is an error carrying the candidate list, not a
    silent pick of the first match.
    """
    if not ref:
        raise OpError("ValueError", "no item reference given",
                      hint="Pass an item id from modo_get_scene_graph.")
    try:
        item = scene.item(ref)
        if item is not None:
            return item
    except Exception:
        pass

    matches = [i for i in scene.iterItems() if i.name == ref]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise OpError(
            "AmbiguousItem",
            "%d items are named %r" % (len(matches), ref),
            hint="Use one of these ids instead: %s" % ", ".join(
                "%s (%s)" % (m.id, m.type) for m in matches[:10]),
        )
    raise OpError("ItemNotFound", "no item with id or name %r" % ref,
                  hint="List items with modo_get_scene_graph; ids are stable, "
                       "names are not.")


def op_scene_summary(payload):
    import lx
    scene = _scene()
    counts = {}
    for type_name in _SUMMARY_TYPES:
        try:
            count = scene.itemCount(type_name)
        except Exception:
            continue
        if count:
            counts[type_name] = count

    selected = []
    try:
        for item in scene.selected[:10]:
            selected.append(walker.item_ref(item))
    except Exception:
        pass

    out = {
        "filename": scene.filename,
        "name": scene.name,
        "fps": _safe(lambda: scene.fps),
        "scene_range": _safe(lambda: list(scene.sceneRange)),
        "current_range": _safe(lambda: list(scene.currentRange)),
        "item_counts": counts,
        "total_items": _safe(lambda: len(list(scene.iterItems()))),
        "render_camera": _safe(
            lambda: walker.item_ref(scene.renderCamera)
            if scene.renderCamera else None),
        "selection": {"count": _safe(lambda: len(scene.selected)),
                      "items": selected},
        "select_mode": _safe(lambda: lx.eval("select.type ?")),
    }
    return out


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def op_scene_graph(payload):
    scene = _scene()
    root_ref = payload.get("root")
    max_depth = payload.get("max_depth", 4)
    limit = payload.get("limit", 200)
    include = tuple(payload.get("include") or ())
    include_channels = payload.get("include_channels", "none")
    item_types = payload.get("item_types") or None

    limits = walker.WalkLimits(max_depth=max_depth, max_items=limit)

    if root_ref:
        roots = [resolve_item(scene, root_ref)]
    else:
        roots = [i for i in scene.iterItems() if _is_top_level(i)]

    nodes = []
    for item in roots:
        node = walker.walk_item(
            item, limits, 0, include_channels, include, item_types,
            follow_shadeloc=False)
        if node is not None:
            nodes.append(node)

    nodes = walker.flatten_splices(nodes)
    out = {"items": nodes, "returned_items": limits.count,
           "truncated": limits.truncated}
    if limits.truncated:
        out["hint"] = (
            "Result was capped at %d items. Narrow it with root=<item id>, a "
            "smaller max_depth, or item_types=[...]." % limit)
    return out


def _is_top_level(item):
    try:
        return item.parent is None
    except Exception:
        return False


def op_get_item(payload):
    scene = _scene()
    item = resolve_item(scene, payload.get("item"))
    detail = payload.get("channels", "filtered")

    if detail == "all":
        chan_data = channels_mod.read_channels(item, None)
    elif detail == "filtered":
        chan_data = channels_mod.read_channels(
            item, filters_table.filtered_channels(item.type))
    else:
        chan_data = channels_mod.read_channels(item, list(detail))

    out = walker.item_ref(item)
    out["parent"] = _safe(
        lambda: walker.item_ref(item.parent) if item.parent else None)
    out["child_count"] = _safe(lambda: item.childCount(), 0)
    out["channels"] = chan_data
    if detail == "filtered":
        total = _safe(lambda: len({str(c.name).split(".")[0]
                                   for c in item.channels()}), None)
        if total is not None and total > len(chan_data):
            out["channels_omitted"] = total - len(chan_data)
            out["hint"] = ("Showing curated channels only. Use channels='all' "
                           "or an explicit name list for the rest.")

    if payload.get("include_graphs"):
        out["graphs"] = _item_graphs(item)
    return out


def _item_graphs(item):
    """Item-graph connections -- how Modo links things outside the hierarchy."""
    graphs = {}
    try:
        names = item.itemGraphNames()
    except Exception:
        return graphs
    for name in names:
        entry = {}
        try:
            graph = item.itemGraph(name)
            entry["forward"] = [walker.item_ref(i) for i in graph.forward()][:25]
            entry["reverse"] = [walker.item_ref(i) for i in graph.reverse()][:25]
        except Exception:
            continue
        if entry.get("forward") or entry.get("reverse"):
            graphs[name] = entry
    return graphs


def op_get_selection(payload):
    import lx
    kind = payload.get("kind", "items")
    limit = payload.get("limit", 500)
    offset = payload.get("offset", 0)
    scene = _scene()

    if kind == "items":
        items = [walker.item_ref(i) for i in scene.selected]
        window = items[offset:offset + limit]
        return {"kind": kind, "total_count": len(items), "items": window,
                "has_more": offset + len(window) < len(items)}

    mode = {"vertices": "vertex", "edges": "edge",
            "polygons": "polygon"}.get(kind)
    if mode is None:
        raise OpError("ValueError", "unknown selection kind %r" % kind,
                      hint="Use items, vertices, edges, polygons or channels.")

    # layerservice queries are the idiom used throughout the existing script
    # collection for component access.
    try:
        from .ops_command import suppress_dialogs
        lx.eval(suppress_dialogs("select.type %s" % mode))
        plural = {"vertex": "verts", "edge": "edges", "polygon": "polys"}[mode]
        indices = lx.eval("query layerservice %s ? selected" % plural)
        if indices is None:
            indices = []
        elif not isinstance(indices, (list, tuple)):
            indices = [indices]
        layer = lx.eval("query layerservice layer.name ? main")
    except Exception as exc:
        raise OpError("SelectionQueryFailed", str(exc),
                      hint="Make sure a mesh layer is active.")

    window = list(indices)[offset:offset + limit]
    return {"kind": kind, "mesh_layer": layer, "total_count": len(indices),
            "indices": window,
            "has_more": offset + len(window) < len(indices)}


def op_shader_tree(payload):
    import lx
    scene = _scene()
    detail = payload.get("detail", "filtered")
    resolve_locators = payload.get("resolve_locators", True)
    limit = payload.get("limit", 300)

    root_ref = payload.get("root")
    if root_ref:
        root = resolve_item(scene, root_ref)
    else:
        renderers = scene.items(lx.symbol.sITYPE_POLYRENDER)
        if not renderers:
            raise OpError("NoRenderItem", "scene has no polyRender item",
                          hint="An empty or unusual scene may have no shader "
                               "tree yet.")
        root = renderers[0]

    if detail == "structure":
        include_channels = ["effect", "enable", "blend", "opacity", "ptag",
                            "ptyp", "invert"]
    elif detail == "full":
        include_channels = "all"
    else:
        include_channels = "filtered"

    limits = walker.WalkLimits(max_depth=-1, max_items=limit)
    node = walker.walk_item(root, limits, 0, include_channels, (), None,
                            follow_shadeloc=resolve_locators)
    out = {"shader_tree": node, "returned_items": limits.count,
           "truncated": limits.truncated}
    if limits.truncated:
        out["hint"] = ("Shader tree was capped at %d items. Pass root=<mask id> "
                       "to inspect one branch, or detail='structure'." % limit)
    return out


def op_event_log(payload):
    from .errors import EventLogTail
    tail = EventLogTail(limit=payload.get("count", 30))
    tail._baseline = 0
    return {"entries": tail.collect()}


def op_bridge_log(payload):
    """Recent forensic log lines.

    After a hard crash this is the only surviving trace of what ran, so it is
    exposed as an op rather than left as a file to hunt for.
    """
    from . import forensics
    return {"path": forensics.path(),
            "entries": forensics.tail(payload.get("count", 40))}
