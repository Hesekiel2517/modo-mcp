# python
"""Channel reading.

Ported from ShaderTreeToUSD by Sylvain Bergeon
(https://github.com/SylvainBergeon/ShaderTreeToUSD)'s _UTIL_format_channel / _UTIL_format_channel_value
/ _UTIL_get_gradient_keys. That code already solved the awkward parts of Modo's
channel model and those solutions are carried over verbatim in behaviour:

  * ChannelTriple detection, and the name.split(".")[0] trick -- without it a
    triple is mistakenly reported as three separate channels.
  * Gradient channels read through modo.Channel.envelope.keyframes rather than
    lx.object.ChannelRead: modo/channel.py reads gradstack channels with the
    SETUP action, working around a real Modo bug where keyframe edits are lost
    on reopen. Reimplementing this by hand would silently drop that fix.
  * Independent per-component key lists for RGB(A) gradients (no assumption
    that R/G/B/A share key positions), with alpha read as a 4th channel since
    channel.get() on a triple only ever returns R/G/B.
  * Sampled fallback when real keys cannot be resolved.

Two deliberate changes for MCP use:

  1. Failures return {"error": ..., "traceback": ...} instead of the opaque
     string "There was an error!". The model needs the real reason.
  2. Bug fix: the original sTYPE_COLOR1 branch referenced an undefined local
     'matrix' and built a bogus Matrix4 structure. It would raise NameError and
     get swallowed by the bare except. Colour storage now returns its value.
"""

import traceback


def _err(exc):
    return {
        "error": "%s: %s" % (type(exc).__name__, exc),
        "traceback": traceback.format_exc(),
    }


def _channel_type_map():
    """iCHANTYPE_* -> plain name (from ShaderFilters/channel_types.py)."""
    import lx
    return {
        lx.symbol.iCHANTYPE_EVAL: "eval",
        lx.symbol.iCHANTYPE_FLOAT: "float",
        lx.symbol.iCHANTYPE_INTEGER: "integer",
        lx.symbol.iCHANTYPE_GRADIENT: "gradient",
        lx.symbol.iCHANTYPE_STORAGE: "string",
        lx.symbol.iCHANTYPE_NONE: "none",
    }


GRADIENT_SAMPLE_COUNT = 16

_slope_type_names = None


def slope_type_name(slope_type):
    """Resolve a Keyframe.GetSlopeType() integer to its symbolic name.

    Built from the real lx.symbol.iSLOPE_* values rather than hardcoded
    numbers, so it stays correct whatever those actually are.
    """
    global _slope_type_names
    if _slope_type_names is None:
        import lx
        _slope_type_names = {}
        for name in ("AUTO", "AUTOFLAT", "DIRECT", "FLAT", "LINEAR_IN",
                     "LINEAR_OUT", "SMOOTHFLAT", "STEPPED"):
            try:
                _slope_type_names[getattr(lx.symbol, "iSLOPE_" + name)] = name
            except Exception:
                pass
    return _slope_type_names.get(slope_type, str(slope_type))


def get_gradient_keys(item, channel_name):
    """Real keys of a gradient channel as tuples, or None if unresolvable.

    Returns (position, value, slopeType, slope, weighted) per key, all read from
    the outgoing (side=1) tangent.
    """
    import modo
    try:
        keyframes = modo.Channel(channel_name, item).envelope.keyframes
        keys = []
        for pos, value in keyframes:
            # Slope read independently so a failure there does not discard
            # this key's position/value too.
            try:
                slope_type, weighted = keyframes.GetSlopeType(1)
            except Exception:
                slope_type, weighted = None, None
            try:
                slope = keyframes.GetSlope(1)
            except Exception:
                slope = None
            keys.append((pos, value, slope_type, slope, weighted))
        return tuple(keys)
    except Exception:
        return None


def gradient_keys_to_dicts(keys):
    return [
        {
            "pos": pos,
            "value": value,
            "slopeType": slope_type_name(st) if st is not None else None,
            "slope": slope,
            "weighted": bool(weighted) if weighted is not None else None,
        }
        for pos, value, st, slope, weighted in keys
    ]


def sample_gradient(raw_value, count=GRADIENT_SAMPLE_COUNT):
    """Evaluate a gradient at N even positions; None if it is not callable."""
    try:
        return [raw_value(i / float(count - 1)) for i in range(count)]
    except Exception:
        return None


def _key_pos_range(entries):
    positions = [e["pos"] for e in entries if e.get("pos") is not None]
    if not positions:
        return {}
    return {"minPos": min(positions), "maxPos": max(positions)}


def format_channel_value(item, chan_name, channel):
    """Value of a non-triple channel, typed by its channel type."""
    import lx
    import modo

    ctype = channel.type
    if ctype == lx.symbol.iCHANTYPE_INTEGER:
        return channel.get()
    if ctype == lx.symbol.iCHANTYPE_FLOAT:
        return channel.get()

    if ctype == lx.symbol.iCHANTYPE_GRADIENT:
        keys = get_gradient_keys(item, chan_name)
        if keys is not None:
            entries = gradient_keys_to_dicts(keys)
            out = {"keys": entries}
            out.update(_key_pos_range(entries))
            return out
        samples = sample_gradient(channel.get())
        if samples is not None:
            entries = [{"pos": i / float(len(samples) - 1), "value": v}
                       for i, v in enumerate(samples)]
            out = {"keys": entries, "sampled": True}
            out.update(_key_pos_range(entries))
            return out
        return "gradient"

    if ctype == lx.symbol.iCHANTYPE_STORAGE:
        if channel.storageType == lx.symbol.sTYPE_MATRIX4:
            matrix = modo.Matrix4(channel.get())
            rotation = matrix.asEuler()
            scale = matrix.scale()
            return {"Matrix4": {
                "position": list(matrix.position),
                "rotation": [rotation[0], rotation[1], rotation[2]],
                "scale": [scale.x, scale.y, scale.z],
            }}
        # NOTE: upstream built a bogus Matrix4 from an undefined name here.
        return channel.get()

    if ctype == lx.symbol.iCHANTYPE_EVAL:
        return "eval"
    if ctype == lx.symbol.iCHANTYPE_NONE:
        return None
    return channel.get()


def format_channel(item, chan_name, channel, ctype, eval_type, storage_type):
    """Full description of one channel: value + type metadata."""
    import lx
    import modo

    if eval_type == "color1":
        eval_type = "color3"
    if storage_type == "color1":
        storage_type = "color3"

    out = {}
    if isinstance(channel, modo.ChannelTriple):
        if ctype == lx.symbol.iCHANTYPE_GRADIENT:
            out["value"] = _triple_gradient(item, chan_name, channel)
        else:
            try:
                out["value"] = list(channel.get())
            except Exception as exc:
                out["value"] = _err(exc)
    else:
        try:
            out["value"] = format_channel_value(item, chan_name, channel)
        except Exception as exc:
            out["value"] = _err(exc)

    out["type"] = _channel_type_map().get(ctype, str(ctype))
    out["evaltype"] = eval_type
    out["storageType"] = storage_type
    return out


def _triple_gradient(item, chan_name, channel):
    """RGB(A) gradient: each component keeps its own independent key list."""
    try:
        components = {}
        for label, suffix in (("red", ".R"), ("green", ".G"),
                              ("blue", ".B"), ("alpha", ".A")):
            keys = get_gradient_keys(item, chan_name + suffix)
            if keys is not None:
                components[label] = gradient_keys_to_dicts(keys)
        if components:
            out = {"components": components}
            all_positions = []
            for entries in components.values():
                all_positions.extend(e["pos"] for e in entries
                                     if e.get("pos") is not None)
            if all_positions:
                out["minPos"] = min(all_positions)
                out["maxPos"] = max(all_positions)
            return out

        # Sampled fallback: RGB only (get() does not expose alpha), no slopes.
        per_component = [sample_gradient(c) for c in channel.get()]
        if None not in per_component:
            return {"components": {
                label: [{"pos": i / float(len(samples) - 1), "value": v}
                        for i, v in enumerate(samples)]
                for label, samples in zip(("red", "green", "blue"), per_component)
            }, "sampled": True}
        return "gradient"
    except Exception as exc:
        return _err(exc)


def read_channels(item, wanted=None):
    """All (or selected) channels of an item as {name: {value, type, ...}}.

    'wanted' is an iterable of channel names, or None for every channel.
    """
    result = {}
    wanted_set = set(wanted) if wanted is not None else None
    for mchan in item.channels():
        # Critical: without taking the first name part, a ChannelTriple is
        # treated as three separate channels.
        name = str(mchan.name).split(".")[0]
        if name in result:
            continue
        if wanted_set is not None and name not in wanted_set:
            continue
        try:
            chan = item.channel(name)
            result[name] = format_channel(item, name, chan, mchan.type,
                                          mchan.evalType, mchan.storageType)
        except Exception as exc:
            result[name] = _err(exc)
    return dict(sorted(result.items()))
