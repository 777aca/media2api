"""Flare / Sunburst 的独立 Codex Images 协议，不降级或借用网页图片入口。"""
from __future__ import annotations

import base64
import binascii
from contextlib import closing
from io import BytesIO
import warnings

from curl_cffi import CurlMime, requests
from PIL import Image, ImageOps

from services.codex_client import codex_headers
from services.config import config
from services.diagnostic_context import emit, upstream_request
from services.generation_context import checkpoint
from services.image_output import NATIVE_OUTPUT_FORMATS, OPENAI_IMAGE_API_CHANNEL, validate_static_svg
from services.openai_backend_api import OpenAIBackendAPI
from utils.helper import all_web_image_models


_MAX_IMAGE_BYTES = 50 * 1024 * 1024
_INPUT_IMAGE_MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp", "GIF": "image/gif"}


class CodexImageError(RuntimeError):
    """只保存固定公开错误；原始响应和请求凭据不进入异常或日志。"""

    def __init__(self, message: str, *, status_code: int = 502, code: str = "upstream_error",
                 error_type: str = "server_error", retryable_connection: bool = False,
                 upstream_status: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.error_type = error_type
        self.retryable_connection = retryable_connection
        self.upstream_status = upstream_status


def _invalid_input() -> CodexImageError:
    return CodexImageError("Image and mask inputs must contain valid image data.", status_code=400,
                           code="invalid_image_input", error_type="invalid_request_error")


def _invalid_output(output_format: str = "png") -> CodexImageError:
    return CodexImageError(f"The selected image model returned invalid {output_format.upper()} image data.",
                           code="invalid_upstream_image")


def _validated_image(value: object, *, output_format: str | None = None) -> tuple[bytes, str]:
    error = _invalid_output(output_format) if output_format else _invalid_input()
    if not isinstance(value, str) or not value.strip():
        raise error
    encoded = value.strip()
    if encoded.startswith("data:"):
        header, separator, encoded = encoded.partition(",")
        if not separator or not header.startswith("data:image/") or not header.endswith(";base64"):
            raise error
    if len(encoded) > ((_MAX_IMAGE_BYTES + 2) // 3) * 4:
        raise error
    try:
        data = base64.b64decode(encoded, validate=True)
        if not data or len(data) > _MAX_IMAGE_BYTES:
            raise ValueError("invalid image length")
        if output_format == "svg":
            validate_static_svg(data)
            return data, NATIVE_OUTPUT_FORMATS[output_format]
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data)) as image:
                image_format = image.format
                image.verify()
            with Image.open(BytesIO(data)) as image:
                if output_format == "gif":
                    if image_format != "GIF" or not 2 <= image.n_frames <= 16:
                        raise ValueError("invalid GIF frame count")
                    for frame in range(image.n_frames):
                        image.seek(frame)
                        image.load()
                else:
                    image.load()
        mime = _INPUT_IMAGE_MIME_TYPES.get(str(image_format))
        if mime is None or (output_format and image_format != output_format.upper()):
            raise ValueError("unsupported image encoding")
    except (binascii.Error, ValueError, OSError, SyntaxError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise error from None
    return data, mime


def _image_data_uri(value: str) -> str:
    data, mime = _validated_image(value)
    # encode_images 的 bare Base64 会丢失 MIME，以真实字节恢复 JPEG / WebP / PNG 类型。
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _mask_data_uri(value: str, first_image: str) -> str:
    try:
        data, mime = _validated_image(value)
        original, _ = _validated_image(first_image)
        with Image.open(BytesIO(data)) as mask, Image.open(BytesIO(original)) as reference:
            if mime != "image/png" or mask.size != reference.size or ("A" not in mask.getbands() and "transparency" not in mask.info):
                raise ValueError("invalid mask")
    except (CodexImageError, OSError, ValueError):
        raise CodexImageError("mask must be a PNG with transparency and match the first image dimensions.",
                              status_code=400, code="invalid_mask", error_type="invalid_request_error") from None
    return f"data:image/png;base64,{base64.b64encode(data).decode('ascii')}"


def _markup_data_uri(value: str, first_image: str) -> str:
    try:
        data, mime = _validated_image(value)
        original, _ = _validated_image(first_image)
        with Image.open(BytesIO(data)) as overlay, Image.open(BytesIO(original)) as reference:
            if mime != "image/png" or any(image.width * image.height > 16_777_216 for image in (overlay, reference)):
                raise ValueError("invalid markup")
            with ImageOps.exif_transpose(overlay) as oriented_overlay, ImageOps.exif_transpose(reference) as oriented_reference:
                if oriented_overlay.size != oriented_reference.size:
                    raise ValueError("invalid markup dimensions")
                with oriented_overlay.convert("RGBA") as pixels, pixels.getchannel("A") as alpha:
                    if alpha.getextrema()[0] == 255:
                        raise ValueError("markup has no transparent pixels")
    except (CodexImageError, OSError, ValueError):
        raise CodexImageError("markup 必须为含透明像素、与首张参考图尺寸相同的 PNG，单张最多 16777216 像素",
                              status_code=400, code="invalid_markup", error_type="invalid_request_error") from None
    return f"data:image/png;base64,{base64.b64encode(data).decode('ascii')}"


def build_codex_image_request(*, model: str, prompt: str, images: list[str] | None = None,
                             mask: str | None = None, size: str | None = None,
                             quality: str = "auto", output_format: str = "png",
                             frame_count: int | None = None, frame_duration_ms: int | None = None,
                             background: str | None = None, complexity: str | None = None,
                             markup: str | None = None) -> tuple[str, dict[str, object]]:
    model = model.strip()
    if model not in all_web_image_models():
        raise CodexImageError("Unsupported image model. Use a model listed in the image model catalog.",
                              status_code=400, code="unsupported_image_model", error_type="invalid_request_error")
    if not prompt.strip():
        raise CodexImageError("prompt is required", status_code=400, code="invalid_prompt", error_type="invalid_request_error")
    payload: dict[str, object] = {"model": model, "prompt": prompt, "output_format": output_format, "n": 1}
    if frame_count is not None:
        payload["frame_count"] = frame_count
    if frame_duration_ms is not None:
        payload["frame_duration_ms"] = frame_duration_ms
    if background:
        payload["background"] = background
    if complexity:
        payload["complexity"] = complexity
    if size:
        payload["size"] = size
    if quality:
        payload["quality"] = quality
    path = "/backend-api/codex/images/generations"
    if images:
        path = "/backend-api/codex/images/edits"
        payload["images"] = [{"image_url": _image_data_uri(image)} for image in images]
        if mask:
            payload["mask"] = {"image_url": _mask_data_uri(mask, images[0])}
        if markup:
            payload["markup"] = {"image_url": _markup_data_uri(markup, images[0])}
    elif mask:
        raise CodexImageError("A mask requires an image input.", status_code=400, code="invalid_mask", error_type="invalid_request_error")
    return path, payload


def _classify_upstream_error(status: int, payload: object, *, platform: bool = False) -> CodexImageError:
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    if status == 401 or (isinstance(code, str) and code in {"token_invalidated", "token_revoked", "invalid_token", "invalid_api_key"}):
        if platform:
            return CodexImageError("OpenAI 图片 API 密钥无效或已失效，请检查服务端配置。", status_code=401,
                                   code="invalid_api_key", error_type="authentication_error")
        return CodexImageError("The upstream authentication token has been invalidated.", code="token_invalidated")
    if status == 429 or (isinstance(code, str) and code in {"rate_limit_exceeded", "usage_limit_reached", "quota_exceeded", "insufficient_quota"}):
        return CodexImageError("The selected account has reached the image model usage limit.", status_code=429,
                               code="upstream_rate_limit", error_type="rate_limit_error")
    if isinstance(code, str) and code in {"content_policy_violation", "moderation_blocked", "content_filter"}:
        return CodexImageError("The image request was rejected by upstream content policy.", status_code=400,
                               code="content_policy_violation", error_type="invalid_request_error")
    if isinstance(code, str) and code in {"model_not_found", "model_not_available"}:
        return CodexImageError("上游明确拒绝了所选图片型号，当前账号无法使用该型号。", status_code=403,
                               code="model_permission_denied", error_type="permission_error")
    if status == 403 or code == "permission_denied":
        channel = "OpenAI 图片 API" if platform else "Codex 独立图片接口"
        status_hint = f"（HTTP {status}）" if status >= 400 else ""
        remedy = ("请检查 OpenAI API 项目的模型权限和组织验证。"
                  if platform else "此任务使用提交时的 Codex 通道。新任务使用此格式需配置 MEDIA2API_OPENAI_IMAGE_API_KEY。"
                  "静态图也可使用 gpt-image-2 网页入口。")
        return CodexImageError(f"上游拒绝访问{channel}{status_hint}。{remedy}",
                               status_code=403, code="upstream_access_denied", error_type="permission_error")
    if status == 404:
        return CodexImageError("上游图片接口不存在或未开放（HTTP 404），请检查图片通道。",
                               code="upstream_endpoint_not_found")
    if status in {400, 422}:
        return CodexImageError("上游拒绝了图片请求参数，请检查尺寸、质量和参考图。", status_code=400,
                               code="invalid_image_request", error_type="invalid_request_error")
    return CodexImageError("The image model request failed upstream.", code=f"upstream_http_{status}" if status != 200 else "upstream_error")


def _upstream_error(status: int, payload: object, *, platform: bool = False) -> CodexImageError:
    error = _classify_upstream_error(status, payload, platform=platform)
    error.upstream_status = status
    return error


def parse_codex_image_response(payload: object, *, output_format: str = "png", platform: bool = False) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        raise _invalid_output(output_format)
    if payload.get("error"):
        raise _upstream_error(200, payload, platform=platform)
    items = payload.get("data")
    if not isinstance(items, list):
        raise _invalid_output(output_format)
    if not items:
        raise CodexImageError("The selected image model returned no image output.", code="empty_upstream_image")
    result: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            raise _invalid_output(output_format)
        data, _mime = _validated_image(item.get("b64_json"), output_format=output_format)
        revised_prompt = item.get("revised_prompt")
        if revised_prompt is not None and not isinstance(revised_prompt, str):
            raise _invalid_output(output_format)
        result.append({"b64_json": base64.b64encode(data).decode("ascii"), "revised_prompt": revised_prompt or ""})
    return result


def generate_codex_image(backend: OpenAIBackendAPI, *, model: str, prompt: str,
                         images: list[str] | None = None, mask: str | None = None,
                         size: str | None = None, quality: str = "auto", output_format: str = "png",
                         frame_count: int | None = None, frame_duration_ms: int | None = None,
                         background: str | None = None, complexity: str | None = None,
                         markup: str | None = None) -> list[dict[str, str]]:
    """每次只生成一张；n / 账号并发 / 结算由既有图片池负责。"""
    path, payload = build_codex_image_request(
        model=model, prompt=prompt, images=images, mask=mask, size=size, quality=quality,
        output_format=output_format, frame_count=frame_count, frame_duration_ms=frame_duration_ms,
        background=background, complexity=complexity, markup=markup,
    )
    if not backend.access_token:
        raise CodexImageError("An authenticated account is required for this image model.", code="model_unavailable")
    upstream_request(payload["model"], "codex_images", backend.account, input_count=len(payload.get("images") or []))
    return _request_image(backend.session.post, backend.base_url + path, output_format=output_format, json=payload,
                          headers=codex_headers(backend.access_token, backend.account), timeout=(30, 1200))


def _add_image_part(form: CurlMime, name: str, data_uri: str) -> None:
    media_type, encoded = data_uri.removeprefix("data:").split(";base64,", 1)
    form.addpart(name=name, filename=f"image.{media_type.removeprefix('image/')}",
                 content_type=media_type, data=base64.b64decode(encoded))


def generate_openai_image(*, output_format: str = "png", **options) -> list[dict[str, str]]:
    key = config.openai_image_api_key
    if not key:
        raise CodexImageError("OpenAI 图片 API 密钥未配置，请设置 MEDIA2API_OPENAI_IMAGE_API_KEY。",
                              status_code=503, code="openai_image_api_not_configured")
    path, payload = build_codex_image_request(output_format=output_format, **options)
    images = payload.pop("images", [])
    from services.proxy_service import proxy_settings
    kwargs = proxy_settings.build_session_kwargs(upstream=True)
    kwargs.update(headers={"Authorization": f"Bearer {key}"}, allow_redirects=False, verify=True, timeout=(30, 1200))
    url = "https://api.openai.com/v1" + path.removeprefix("/backend-api/codex")
    upstream_request(payload["model"], OPENAI_IMAGE_API_CHANNEL, input_count=len(images))
    if not images:
        return _request_image(requests.post, url, output_format=output_format, platform=True, json=payload, **kwargs)
    with closing(CurlMime()) as form:
        for image in images:
            _add_image_part(form, "image[]", image["image_url"])
        for name, value in payload.items():
            if name in {"mask", "markup"}:
                _add_image_part(form, name, value["image_url"])
            else:
                form.addpart(name=name, data=str(value).encode("utf-8"))
        return _request_image(requests.post, url, output_format=output_format, platform=True, multipart=form, **kwargs)


def _request_image(post, url: str, *, output_format: str, platform: bool = False, **kwargs) -> list[dict[str, str]]:
    response = None
    checkpoint("submitting")
    try:
        response = post(url, **kwargs)
        try:
            response_payload = response.json()
        except Exception:
            response_payload = None
        if not 200 <= response.status_code < 300:
            raise _upstream_error(response.status_code, response_payload, platform=platform)
        images_result = parse_codex_image_response(response_payload, output_format=output_format, platform=platform)
        if len(images_result) != 1:
            raise CodexImageError("The image model returned an unexpected image count.", code="invalid_upstream_image_count")
        return images_result
    except CodexImageError as exc:
        if exc.upstream_status is not None:
            emit(upstream_status=exc.upstream_status)
        raise
    except Exception as exc:
        # 仅 DNS、TCP 连接及 TLS 握手失败确认尚未提交请求；读取超时不能自动重发。
        retryable = getattr(exc, "code", None) in {5, 6, 7, 35, 60}
        if retryable:
            checkpoint("rejected")
        raise CodexImageError("The image model connection failed. Please retry later.",
                              code="upstream_connection_failed", retryable_connection=retryable) from None
    finally:
        if response is not None:
            try:
                response.close()
            except Exception:
                pass
