from __future__ import annotations

from io import BytesIO
import re
from xml.etree import ElementTree

from PIL import Image, ImageOps

from services.generation_errors import GenerationRuntimeError
from services.image_resolution import ImageSizeError, parse_dimensions


FORMAT_MODELS = {"gpt-image-2.6-flare", "gpt-image-2.6-sunburst"}
BACKGROUND_MODELS = FORMAT_MODELS | {"gpt-image-2.5-flare", "gpt-image-2.5-sunburst"}
OPENAI_IMAGE_API_CHANNEL = "openai_images"
INTEGER_OUTPUT_FIELDS = ("frame_count", "frame_duration_ms", "output_compression")
OUTPUT_FIELDS = (*INTEGER_OUTPUT_FIELDS, "output_format", "background", "complexity")
NATIVE_OUTPUT_FORMATS = {"gif": "image/gif", "svg": "image/svg+xml"}
CONVERTED_OUTPUT_FORMATS = {"jpeg": "image/jpeg", "webp": "image/webp"}


def uses_openai_image_api(model: str) -> bool:
    from services.config import config

    return model.strip().lower() in BACKGROUND_MODELS and bool(config.openai_image_api_key)


def image_channel_for_model(model: str) -> str:
    from services.providers.grok_catalog import is_grok
    from utils.helper import is_codex_image_model

    if uses_openai_image_api(model):
        return OPENAI_IMAGE_API_CHANNEL
    if is_grok(model):
        return "grok_web"
    return "codex" if is_codex_image_model(model) else "web"


def image_capabilities(model: str) -> dict:
    channel = image_channel_for_model(model)
    official = channel == OPENAI_IMAGE_API_CHANNEL
    grok = channel == "grok_web"
    native_settings = official or channel == "codex"
    model = model.strip().lower()
    advanced = official and model in FORMAT_MODELS
    return {
        "channel": channel,
        "output_formats": [] if grok else ["png", *CONVERTED_OUTPUT_FORMATS, *(NATIVE_OUTPUT_FORMATS if advanced else ())],
        "size": "parameter" if native_settings else "ratio" if grok else "prompt",
        "quality": "parameter" if native_settings else None if grok else "prompt",
        "background": ("parameter" if official else "prompt") if model in BACKGROUND_MODELS else None,
        "complexity": advanced,
        "markup": official,
    }


def validate_image_channel_options(channel: str, *, output_format: str | None, complexity: str | None,
                                   markup: str | None) -> None:
    if channel in (OPENAI_IMAGE_API_CHANNEL, "codex_images"):
        return
    unsupported = []
    if output_format in NATIVE_OUTPUT_FORMATS:
        unsupported.append(f"output_format={output_format}")
    if complexity:
        unsupported.append("complexity")
    if markup:
        unsupported.append("markup")
    if unsupported:
        raise GenerationRuntimeError(
            f"当前通道不支持 {'、'.join(unsupported)}。此设置需启用官方 Images API。",
            "image_option_requires_openai_api", 400,
        )


def parse_output_options(body: dict, *, edit: bool = False) -> dict:
    output_format = body.get("output_format")
    model = str(body.get("model") or "gpt-image-2").strip().lower()
    options = {key: body[key] for key in OUTPUT_FIELDS if body.get(key) is not None}
    if output_format not in (None, "png", *NATIVE_OUTPUT_FORMATS, *CONVERTED_OUTPUT_FORMATS):
        raise GenerationRuntimeError("output_format 必须为 png、jpeg、webp、gif 或 svg", "invalid_output_format", 400)
    if output_format in (None, "png"):
        options.pop("output_format", None)
    if options.get("background") == "auto":
        options.pop("background")
    if model.removeprefix("web/").startswith("grok-") and options:
        raise GenerationRuntimeError("Grok Web 使用上游原图，不能设置 GPT Image 输出参数", "unsupported_output_format", 400)
    if any(name in options for name in ("frame_count", "frame_duration_ms")) and output_format != "gif":
        raise GenerationRuntimeError("帧数和帧时长仅适用于 GIF", "invalid_image_frames", 400)
    if output_format in NATIVE_OUTPUT_FORMATS:
        if model not in FORMAT_MODELS:
            raise GenerationRuntimeError("GIF 和 SVG 需使用 GPT Image 2.6 Flare 或 Sunburst", "unsupported_output_format", 400)
        if body.get("stream"):
            raise GenerationRuntimeError("GIF 和 SVG 需要关闭 stream", "unsupported_image_stream", 400)
    if edit and output_format == "svg":
        raise GenerationRuntimeError("SVG 仅支持文生图", "unsupported_output_format", 400)
    if output_format == "gif" and body.get("mask"):
        raise GenerationRuntimeError("GIF 编辑不支持 mask", "invalid_mask", 400)
    compression = options.get("output_compression")
    if compression is not None and (output_format not in CONVERTED_OUTPUT_FORMATS or type(compression) is not int or not 0 <= compression <= 100):
        raise GenerationRuntimeError("output_compression 仅用于 JPEG 或 WebP，须为 0–100 的整数", "invalid_output_compression", 400)
    background = options.get("background")
    if background is not None:
        if background not in ("opaque", "transparent") or model not in BACKGROUND_MODELS:
            raise GenerationRuntimeError("背景需使用 GPT Image 2.5 或 2.6，取值为 auto、opaque 或 transparent", "invalid_background", 400)
        if background == "transparent" and output_format not in (None, "png", "webp"):
            raise GenerationRuntimeError("透明背景请选择 PNG 或 WebP", "invalid_background", 400)
    complexity = options.get("complexity")
    if complexity is not None and (model not in FORMAT_MODELS or complexity not in ("low", "medium", "high")):
        raise GenerationRuntimeError("复杂度需使用 GPT Image 2.6，取值为 low、medium 或 high", "invalid_complexity", 400)
    for name, minimum, maximum in (("frame_count", 2, 16), ("frame_duration_ms", 20, 2000)):
        if name in options and (type(options[name]) is not int or not minimum <= options[name] <= maximum):
            raise GenerationRuntimeError(f"{name} 必须为 {minimum}–{maximum} 之间的整数", "invalid_image_frames", 400)
    return options


def encode_raster_output(data: bytes, output_format: str, compression: int | None) -> tuple[bytes, tuple[int, int]]:
    quality = 100 if compression is None else compression
    with Image.open(BytesIO(data)) as source, ImageOps.exif_transpose(source) as image, BytesIO() as result:
        has_alpha = "A" in image.getbands() or "transparency" in image.info
        save_options = {"quality": quality} if output_format in CONVERTED_OUTPUT_FORMATS else {}
        if image.mode in {"RGB", "RGBA"} and image.info.get("icc_profile"):
            save_options["icc_profile"] = image.info["icc_profile"]
        with image.convert("RGBA" if has_alpha else "RGB") as pixels:
            if output_format == "jpeg" and has_alpha:
                with Image.new("RGB", pixels.size, "white") as opaque, pixels.getchannel("A") as alpha:
                    opaque.paste(pixels, mask=alpha)
                    opaque.save(result, format="JPEG", **save_options)
            else:
                pixels.save(result, format=output_format.upper(), **save_options)
        return result.getvalue(), image.size


def has_transparent_pixels(data: bytes) -> bool:
    with Image.open(BytesIO(data)) as image:
        if not image.has_transparency_data:
            return False
        with image.convert("RGBA") as rgba, rgba.getchannel("A") as alpha:
            return alpha.getextrema()[0] < 255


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
