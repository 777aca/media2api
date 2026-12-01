"""Calibrate final image bytes once, before storage and API serialization."""
from __future__ import annotations

import io
import time
from contextlib import ExitStack
from dataclasses import dataclass

from PIL import Image, ImageOps

from services import fal_esrgan
from services.image_resolution import contained_dimensions, parse_dimensions
from utils.log import logger

MAX_BODY_BYTES = 64 * 1024 * 1024
MAX_DECODE_PIXELS = 40_000_000


@dataclass(frozen=True)
class CalibratedImage:
    data: bytes
    metadata: dict[str, object]


def calibration_mode(actual: tuple[int, int], target: tuple[int, int] | None) -> str:
    if not target or max(actual) >= max(target):
        return "none"
    return "super_resolution" if max(actual) * 3 < max(target) * 2 else "resize"


def super_resolve(data: bytes, settings: dict[str, object], *, target_size: tuple[int, int]) -> bytes:
    if len(data) > MAX_BODY_BYTES:
        raise ValueError("image_too_large")
    result = fal_esrgan.upscale(
        data, target_size, int(settings["timeout_secs"]), MAX_BODY_BYTES,
        api_key=str(settings.get("fal_api_key") or ""),
    )
    logger.info({"event": "fal_esrgan_completed", "request_id": result.request_id, "inference_time": result.inference_seconds})
    return result.image


def calibrate_image(data: bytes, requested_size: str | None, settings: dict[str, object]) -> CalibratedImage:
    metadata: dict[str, object] = {"requested_size": requested_size or "auto", "processing": "none", "processing_status": "unchanged"}
    started = time.monotonic()
    mode = "none"
    try:
        with ExitStack() as images:
            with Image.open(io.BytesIO(data)) as opened:
                # Metadata only until fal returns; waiting requests must
                # not keep decoded source images resident in the API process.
                actual = opened.size
                metadata.update(source_size=f"{actual[0]}x{actual[1]}", actual_size=f"{actual[0]}x{actual[1]}")
                target = parse_dimensions(requested_size)
                mode = calibration_mode(actual, target) if settings["enabled"] else "none"
                if mode == "none" or target is None:
                    return CalibratedImage(data, metadata)
                if len(data) > MAX_BODY_BYTES or actual[0] * actual[1] > MAX_DECODE_PIXELS:
                    raise ValueError("image_too_large")
                has_alpha = "A" in opened.getbands() or "transparency" in opened.info
                if mode == "resize":
                    transposed = images.enter_context(ImageOps.exif_transpose(opened))
                    source = images.enter_context(transposed.convert("RGBA" if has_alpha else "RGB"))
                    output_size = contained_dimensions(source.size, target)
            if mode == "super_resolution":
                upscaled = super_resolve(data, settings, target_size=target)
                # PNG getexif() can itself load all pixels. Read orientation and
                # restore transparency only after fal has returned the result.
                with Image.open(io.BytesIO(data)) as original:
                    oriented_size = actual[::-1] if original.getexif().get(274) in {5, 6, 7, 8} else actual
                full_size = (oriented_size[0] * 4, oriented_size[1] * 4)
                output_size = contained_dimensions(full_size, target)
                with Image.open(io.BytesIO(upscaled)) as output:
                    # Fractional scales may round one edge down by one pixel.
                    fal_size = output_size if max(output_size) <= max(full_size) else full_size
                    if any(abs(a - b) > 1 for a, b in zip(output.size, fal_size)):
                        raise ValueError("invalid_fal_dimensions")
                    if output.width * output.height > MAX_DECODE_PIXELS:
                        raise ValueError("fal_output_too_large")
                    source = images.enter_context(output.convert("RGB"))
                if has_alpha:
                    with Image.open(io.BytesIO(data)) as original, ExitStack() as originals:
                        transposed = originals.enter_context(ImageOps.exif_transpose(original))
                        rgba = transposed if transposed.mode == "RGBA" else originals.enter_context(transposed.convert("RGBA"))
                        with rgba.getchannel("A") as alpha, alpha.resize(source.size, Image.Resampling.LANCZOS) as resized_alpha:
                            source.putalpha(resized_alpha)
            output = source if source.size == output_size else images.enter_context(source.resize(output_size, Image.Resampling.LANCZOS))
            with io.BytesIO() as buffer:
                output.save(buffer, format="PNG")
                metadata.update(actual_size=f"{output.width}x{output.height}", processing=mode, processing_status="applied")
                logger.info({"event": "image_calibration", **metadata, "duration_ms": round((time.monotonic() - started) * 1000)})
                return CalibratedImage(buffer.getvalue(), metadata)
    except Exception as exc:
        # A post-processing error must never enter the account retry/settlement path.
        if mode != "none":
            metadata.update(processing_status="fallback", processing_error="calibration_failed")
            logger.warning({"event": "image_calibration_failed", "mode": mode, "reason": type(exc).__name__, "duration_ms": round((time.monotonic() - started) * 1000)})
        return CalibratedImage(data, metadata)
