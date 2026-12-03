from __future__ import annotations

from io import BytesIO
from typing import Any, Iterator

from PIL import Image

from services.image_output import BACKGROUND_MODELS, parse_output_options
from services.protocol.conversation import (
    ConversationRequest,
    ImageGenerationError,
    collect_image_outputs,
    count_text_tokens,
    encode_images,
    stream_image_chunks,
    stream_image_outputs_with_pool,
)
from utils.image_tokens import count_image_inputs_tokens, count_image_output_items_tokens, image_usage
from utils.helper import is_web_image_model_25


def _composite_mask(
    images: list[tuple[bytes, str, str]],
    masks: list[tuple[bytes, str, str]],
    *, validate_masks: bool = False,
) -> list[tuple[bytes, str, str]]:
    """将 mask 的 alpha 通道合成到图片中，标识需要编辑的区域。
    
    mask 的透明区域（低 alpha）= 需要编辑的区域，
    mask 的不透明区域（高 alpha）= 保留的区域。
    如果无 mask 则返回原图。
    """
    if not masks:
        return images
    result: list[tuple[bytes, str, str]] = []
    for i, (data, filename, mime_type) in enumerate(images):
        mask_data = masks[i][0] if i < len(masks) else masks[-1][0]
        img = Image.open(BytesIO(data)).convert("RGBA")
        mask_img = Image.open(BytesIO(mask_data))
        if validate_masks and (mask_img.format != "PNG" or "A" not in mask_img.getbands() or mask_img.size != img.size):
            raise ImageGenerationError("The image mask must be PNG with an alpha channel and match the first image size.",
                                       status_code=400, error_type="invalid_request_error", code="invalid_mask", param="mask")
        if validate_masks:
            alpha = mask_img.getchannel("A")
        elif mask_img.mode == "RGBA":
            alpha = mask_img.split()[3]
        elif mask_img.mode == "L":
            alpha = mask_img
        else:
            alpha = mask_img.convert("L")
        alpha = alpha.resize(img.size, Image.LANCZOS)
        img.putalpha(alpha)
        buf = BytesIO()
        img.save(buf, format="PNG")
        result.append((buf.getvalue(), filename, "image/png"))
    return result


def handle(body: dict[str, Any]) -> dict[str, Any] | Iterator[dict[str, Any]]:
    output_options = parse_output_options(body, edit=True)
    prompt = str(body.get("prompt") or "")
    images = body.get("images") or []
    masks = body.get("mask") or []
    markup_images = body.get("markup") or []
    model = str(body.get("model") or "gpt-image-2")
    markup = None
    if markup_images:
        encoded_markup = encode_images(markup_images)
        if len(markup_images) != 1 or not encoded_markup or masks or model.strip().lower() not in BACKGROUND_MODELS:
            raise ImageGenerationError("markup 需使用 GPT Image 2.5 或 2.6，且只接受一张标注图，不能与 mask 共用",
                                       status_code=400, error_type="invalid_request_error", code="invalid_markup", param="markup")
        markup = encoded_markup[0]
    from services.providers.grok_catalog import is_grok
    if is_grok(model):
        if masks:
            raise ImageGenerationError("Grok Web 不支持 mask", status_code=400)
        if model != "grok-imagine-image-edit":
            model = "grok-imagine-image-edit"
    web_model_25 = is_web_image_model_25(model)
    if web_model_25 and len(masks) > 1:
        raise ImageGenerationError("The image 2.5 editing endpoint accepts one mask.", status_code=400,
                                   error_type="invalid_request_error", code="invalid_mask", param="mask")
    if web_model_25 and masks and not encode_images(masks):
        raise ImageGenerationError("The image mask is empty.", status_code=400,
                                   error_type="invalid_request_error", code="invalid_mask", param="mask")
    native_mask = None
    if masks and (output_options.get("background") or output_options.get("complexity")):
        native_mask = encode_images(masks)[0]
    elif web_model_25 and masks:
        # 单个 mask 只作用于第一张参考图，网页通道通过透明度传递编辑区域。
        images = _composite_mask(images[:1], masks, validate_masks=True) + images[1:]
    else:
        images = _composite_mask(images, masks)
    n = int(body.get("n") or 1)
    size = body.get("size")
    quality = str(body.get("quality") or "auto")
    response_format = str(body.get("response_format") or "b64_json")
    base_url = str(body.get("base_url") or "") or None
    progress_callback = body.get("progress_callback")
    encoded_images = encode_images(images)
    if not encoded_images:
        raise ImageGenerationError("image is required")
    outputs = stream_image_outputs_with_pool(ConversationRequest(
        generation_context=body.get("_image_context"),
        prompt=prompt,
        model=model,
        n=n,
        size=size,
        quality=quality,
        response_format=response_format,
        base_url=base_url,
        images=encoded_images,
        mask=native_mask,
        markup=markup,
        message_as_error=True,
        progress_callback=progress_callback,
        **output_options,
    ))
    if body.get("stream"):
        return stream_image_chunks(outputs)
    result = collect_image_outputs(outputs)
    result["usage"] = image_usage(
        input_text_tokens=count_text_tokens(prompt, model),
        input_image_tokens=count_image_inputs_tokens(images, model),
        output_tokens=count_image_output_items_tokens(result.get("data"), size, quality),
    )
    return result
