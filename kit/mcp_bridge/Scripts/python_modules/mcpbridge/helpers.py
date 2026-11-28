# python
"""Workarounds for Modo bugs, available to modo_run_python code as `mcp`.

Each helper exists because the obvious API is broken or misleading on Modo
17.1, verified live on 2026-10-08:

* modo.MeshGeometry.vmaps fails with "RuntimeError: bad result: FAILED" on
  every access -- iteration, len(), slicing, .uvMaps, .weightMaps,
  .getMapsByType(...) -- even on meshes that have maps. The cause is the
  enumeration over "any type": MeshMap.FilterByType(0) + Enumerate fails,
  while filtering by one concrete type works. mcp.vmaps() enumerates type by
  type.

* Modo starts Python without a locale (LANG unset), so the preferred encoding
  is US-ASCII and open() without encoding= fails on the first non-ASCII byte
  of a UTF-8 file. Inside modo_run_python, `open` is replaced by mcp.open,
  which defaults text mode to UTF-8. Code in other modules still gets the
  builtin and should pass encoding="utf-8" itself.
"""

import builtins

__all__ = ["open", "vmaps", "VMAP_TYPES"]


def open(file, mode="r", buffering=-1, encoding=None, *args, **kwargs):
    """builtins.open, but text mode defaults to UTF-8 instead of ASCII."""
    if "b" not in mode and encoding is None:
        encoding = "utf-8"
    return builtins.open(file, mode, buffering, encoding, *args, **kwargs)


def _vmap_types():
    import lx
    types = []
    for name in sorted(dir(lx.symbol)):
        if name.startswith("i_VMAP_"):
            value = getattr(lx.symbol, name)
            if isinstance(value, int) and value:
                types.append((name[len("i_VMAP_"):].lower(), value))
    return types


VMAP_TYPES = None


def _resolve_item(item):
    import lx
    import modo
    if isinstance(item, str):
        item = modo.Scene().item(item)
    internal = getattr(item, "internalItem", None)
    return lx.object.Item(internal if internal is not None else item)


def vmaps(item, types=None):
    """Vertex maps of a mesh item as [{'name', 'type', 'dimension'}].

    item: a modo.Item, an item id/name, or an lx.object.Item.
    types: optional list of short type names ('texture'+'uv' is 'textureuv',
    'weight', 'morph', 'rgb', ...) to restrict the search.

    Reads the evaluated mesh (what the viewport shows, after mesh ops) at the
    current time. Works where modo.Mesh(...).geometry.vmaps fails on 17.1.
    """
    global VMAP_TYPES
    import lx
    import lxifc

    if VMAP_TYPES is None:
        VMAP_TYPES = _vmap_types()

    lx_item = _resolve_item(item)
    scene = lx.object.Scene(lx_item.Context())
    try:
        time = lx.service.Selection().GetTime()
    except Exception:
        time = 0.0
    read = lx.object.ChannelRead(scene.Channels(None, time))
    mesh_filter = lx.object.MeshFilter(
        read.ValueObj(lx_item, lx_item.ChannelLookup(lx.symbol.sICHAN_MESH_MESH)))
    mesh = lx.object.Mesh(mesh_filter.Generate())
    accessor = lx.object.MeshMap(mesh.MeshMapAccessor())

    found = []

    class _Collect(lxifc.Visitor):
        def __init__(self, type_name):
            self.type_name = type_name

        def vis_Evaluate(self):
            found.append({"name": accessor.Name(), "type": self.type_name,
                          "dimension": accessor.Dimension()})

    wanted = set(types) if types else None
    for type_name, type_code in VMAP_TYPES:
        if wanted is not None and type_name not in wanted:
            continue
        try:
            accessor.FilterByType(type_code)
            accessor.Enumerate(lx.symbol.iMARK_ANY, _Collect(type_name), 0)
        except Exception:
            # A type with no maps can fail the same way 'any type' does;
            # that only means there is nothing of this type.
            continue
    return found
