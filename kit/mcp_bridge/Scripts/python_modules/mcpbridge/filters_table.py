# python
"""Curated "channels worth showing" table, keyed by item type.

Revived from ShaderTreeToUSD by Sylvain Bergeon
(https://github.com/SylvainBergeon/ShaderTreeToUSD)'s ShaderFilters/filters.py, which had gone unused:
its docstring described a preFilterChannels flag that no longer existed, so the
exporter dumped every channel unconditionally. That is fine for a file export
and fatal for LLM context -- an advancedMaterial alone carries well over a
hundred channels.

Here it becomes the default view: detail="filtered" returns these, "all"
returns everything, and an explicit name list returns exactly what was asked
for. Item types not listed fall back to "all" (with truncation still applying).

Types are resolved lazily from lx.symbol so the table stays correct across Modo
versions instead of hardcoding type strings.
"""

_SYMBOL_TABLE = {

    "sITYPE_ADVANCEDMATERIAL": [
        "useRefIdx", "brdfType", "specRefIdx", "diffAmt", "diffCol", "specAmt",
        "specCol", "refIndex", "aniso", "rough", "specFres", "specTint",
        "coatAmt", "coatRough", "radiance", "luminousAmt", "luminousCol", "metallic",
        "scatterAmt", "disperse", "tranRough", "subsAmt", "subsCol", "subsDepth",
        "subsDist", "sheen", "sheenTint", "flatness", "opacity", "tranAmt",
        "tranCol", "tranDist", "normal",
    ],
    "sITYPE_MASK": [
        "blend", "effect", "enable", "filter", "invert", "opacity",
        "ptag", "ptyp", "render", "submask",
    ],
    "sITYPE_IMAGEMAP": [
        "aa", "aaVal", "alpha", "blend", "blueInv", "brightness",
        "clamp", "contrast", "effect", "enable", "filter", "gamma",
        "greenInv", "ignSclGrp", "invert", "max", "min", "minSpot",
        "opacity", "pixBlend", "rawTextureAlpha", "rawTextureColor", "rawTextureValue", "redInv",
        "render", "rgba", "sourceHigh", "sourceLow", "swizzling", "textureAlpha",
        "textureColor", "textureValue",
    ],
    "sITYPE_VIDEOSTILL": [
        "enable", "blend", "opacity", "filename", "format", "udim",
        "alphaMode", "colorRange", "colorspace", "fps", "imageStack", "interlace",
        "playback",
    ],
    "sITYPE_TEXTURELOC": [
        "projType", "uvMap", "useUDIM", "uvRotation", "wrapU", "wrapV",
        "tileU", "tileV", "world", "worldMatrix", "worldXfrm", "wposMatrix",
        "wrotMatrix", "wsclMatrix", "triplanarBlending",
    ],
    "sITYPE_DEFAULTSHADER": [
    ],
    "sITYPE_RENDEROUTPUT": [
    ],
    "sITYPE_CONSTANT": [
    ],
}

# Extra entries for item types the shader-tree exporter never needed but a
# general scene walker does. Kept separate so the ported table above stays
# recognisable against its source.
_EXTRA_BY_TYPE_NAME = {
    "mesh": ["visible", "wireframe", "renderable"],
    "meshInst": ["visible", "source"],
    "locator": ["visible", "drawShape", "size"],
    "camera": ["focalLen", "apertureX", "apertureY", "focusDist", "fStop",
               "filmFit", "clipDist", "clipNear", "clipFar", "projType"],
    "light": ["radiance", "lightCol", "diffuse", "specular", "shadType"],
    "lightMaterial": ["radiance", "lightCol", "lightPower"],
    "pointLight": ["radius", "radiance"],
    "areaLight": ["width", "height", "shape", "radiance"],
    "sunLight": ["radiance", "spread"],
    "spotLight": ["coneAngle", "coneFuzz", "radiance"],
    "groupLocator": ["visible"],
    "polyRender": ["res", "resX", "resY", "aa", "aaFilter", "globIllum"],
    "renderOutput": ["effect", "format", "filename", "colorspace"],
    "defaultShader": ["visible", "shadingRate", "clipping"],
    "constant": ["value", "effect", "blend", "opacity"],
    "gradient": ["value", "effect", "blend", "opacity", "inputRange", "inMap"],
    "noise": ["effect", "blend", "opacity", "type", "frequencies", "gain",
              "bias", "value1", "value2"],
    "cellular": ["effect", "blend", "opacity", "value1", "value2", "cellWidth"],
    "falloff": ["effect", "blend", "opacity", "type", "range"],
    "transform": ["position", "rotation", "scale"],
}

_cache = None


def _build():
    """Resolve lx.symbol names once, merging both tables by resolved type."""
    import lx
    table = {}
    for symbol_name, channels in _SYMBOL_TABLE.items():
        try:
            type_name = getattr(lx.symbol, symbol_name)
        except AttributeError:
            continue
        if channels:
            table.setdefault(type_name, [])
            for name in channels:
                if name not in table[type_name]:
                    table[type_name].append(name)
    for type_name, channels in _EXTRA_BY_TYPE_NAME.items():
        table.setdefault(type_name, [])
        for name in channels:
            if name not in table[type_name]:
                table[type_name].append(name)
    return table


def filtered_channels(item_type):
    """Channel names worth showing for an item type, or None for 'no opinion'."""
    global _cache
    if _cache is None:
        _cache = _build()
    return _cache.get(item_type)


def known_types():
    global _cache
    if _cache is None:
        _cache = _build()
    return sorted(_cache.keys())
