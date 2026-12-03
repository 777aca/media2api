from __future__ import annotations

import re
from xml.etree import ElementTree

from services.generation_errors import GenerationRuntimeError
from services.image_resolution import ImageSizeError, parse_dimensions


FORMAT_MODELS = {"gpt-image-2.6-flare", "gpt-image-2.6-sunburst"}
OUTPUT_FIELDS = ("output_format", "frame_count", "frame_duration_ms")
NATIVE_OUTPUT_FORMATS = {"gif": "image/gif", "svg": "image/svg+xml"}


def parse_output_options(body: dict, *, edit: bool = False) -> dict:
    output_format = body.get("output_format")
    options = {key: body[key] for key in OUTPUT_FIELDS[1:] if body.get(key) is not None}
    if output_format not in (None, "png", "gif", "svg"):
        raise GenerationRuntimeError("output_format 必须为 png、gif 或 svg", "invalid_output_format", 400)
    if options and output_format != "gif":
        raise GenerationRuntimeError("帧数和帧时长仅适用于 GIF", "invalid_image_frames", 400)
    if output_format in (None, "png"):
        return {}
    if str(body.get("model") or "").strip().lower() not in FORMAT_MODELS:
        raise GenerationRuntimeError("GIF 和 SVG 需使用 GPT Image 2.6 Flare 或 Sunburst", "unsupported_output_format", 400)
    if body.get("stream"):
        raise GenerationRuntimeError("GIF 和 SVG 需要关闭 stream", "unsupported_image_stream", 400)
    if edit and output_format == "svg":
        raise GenerationRuntimeError("SVG 仅支持文生图", "unsupported_output_format", 400)
    if output_format == "gif" and body.get("mask"):
        raise GenerationRuntimeError("GIF 编辑不支持 mask", "invalid_mask", 400)
    for name, minimum, maximum in (("frame_count", 2, 16), ("frame_duration_ms", 20, 2000)):
        if name in options and (type(options[name]) is not int or not minimum <= options[name] <= maximum):
            raise GenerationRuntimeError(f"{name} 必须为 {minimum}–{maximum} 之间的整数", "invalid_image_frames", 400)
    return {"output_format": output_format, **options}


def validate_gif_size(value: str | None) -> str | None:
    if isinstance(value, str):
        value = value.strip().lower()
    if value in (None, "", "auto"):
        return value or None
    dimensions = parse_dimensions(value)
    if not dimensions or any(edge <= 0 or edge % 16 for edge in dimensions):
        raise ImageSizeError("GIF 帧的宽高必须为 16 的正整数倍")
    return f"{dimensions[0]}x{dimensions[1]}"


_SVG_NS = "{http://www.w3.org/2000/svg}"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_SVG_TAGS = frozenset("""
    svg g defs symbol use switch title desc style path rect circle ellipse line polyline polygon
    text tspan textPath linearGradient radialGradient stop pattern clipPath mask marker filter
    feBlend feColorMatrix feComponentTransfer feComposite feConvolveMatrix feDiffuseLighting
    feDisplacementMap feDistantLight feDropShadow feFlood feFuncA feFuncB feFuncG feFuncR
    feGaussianBlur feMerge feMergeNode feMorphology feOffset fePointLight feSpecularLighting
    feSpotLight feTile feTurbulence
""".split())
_LOCAL_FRAGMENT = r"#[A-Za-z0-9_.:-]+"
_CSS_LOCAL_URL = re.compile(r"""url\(\s*(['"]?)""" + _LOCAL_FRAGMENT + r"""\1\s*\)""", re.I)
_CSS_FUNCTION = re.compile(r"(?<![a-z0-9_-])([a-z_-][a-z0-9_-]*)\s*\(", re.I)
_STATIC_CSS_FUNCTIONS = {
    "rgb", "rgba", "hsl", "hsla", "calc", "min", "max", "clamp", "var",
    "matrix", "translate", "scale", "rotate", "skew", "skewx", "skewy", "blur",
    "drop-shadow", "grayscale", "brightness", "contrast", "hue-rotate", "invert",
    "opacity", "saturate", "sepia", "is", "not", "nth-child",
}


def _validate_svg_style(value: str) -> None:
    value = _CSS_LOCAL_URL.sub("", value)
    if any(token in value for token in ("@", "\\", "/*")) or any(
        match.group(1).lower() not in _STATIC_CSS_FUNCTIONS for match in _CSS_FUNCTION.finditer(value)
    ):
        raise ValueError("unsafe SVG style")


def validate_static_svg(data: bytes) -> None:
    """Require static SVG; generated files may also be served directly by object storage."""
    document = data.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b|<\?(?!xml(?:\s|\?>))", document, re.I):
        raise ValueError("unsafe SVG declaration")
    root = ElementTree.fromstring(document)
    if root.tag != f"{_SVG_NS}svg":
        raise ValueError("invalid SVG root")
    for element in root.iter():
        if not element.tag.startswith(_SVG_NS) or element.tag.removeprefix(_SVG_NS) not in _SVG_TAGS:
            raise ValueError("unsupported SVG element")
        if element.tag == f"{_SVG_NS}style":
            _validate_svg_style("".join(element.itertext()))
        for name, value in element.attrib.items():
            if name in ("href", _XLINK_HREF):
                if not re.fullmatch(_LOCAL_FRAGMENT, value):
                    raise ValueError("external SVG resource")
            elif name.startswith("{") or name.lower().startswith("on"):
                if name not in ("{http://www.w3.org/XML/1998/namespace}space", "{http://www.w3.org/XML/1998/namespace}lang"):
                    raise ValueError("unsupported SVG attribute")
            elif name == "style" or "\\" in value or re.search(r"url\s*\(", value, re.I):
                _validate_svg_style(value)
