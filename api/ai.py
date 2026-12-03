from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from api.image_inputs import ImageOutputRequest, json_image_sources, parse_image_edit_request, read_image_sources
from api.request_logging import read_request_parameters
from api.support import require_admin, require_identity, resolve_image_base_url
from services.content_filter import check_request, request_shape, request_text
from services.content_rules import RuleContext
from services.editable_file_task_service import editable_file_task_service
from services.log_service import LoggedCall
from services.providers.registry import conversation_handler
from services.protocol import (
    anthropic_v1_messages,
    openai_v1_chat_complete,
    openai_v1_image_edit,
    openai_v1_image_generations,
    openai_v1_models,
    openai_v1_response,
    openai_search,
)
from utils.helper import extract_chat_prompt, extract_response_prompt, is_image_chat_request


class ImageGenerationRequest(ImageOutputRequest):
    prompt: str = Field(..., min_length=1)
    model: str = "gpt-image-2"
    n: int = Field(default=1, strict=True, json_schema_extra={"minimum": 1, "maximum": 1})
    size: str | None = None
    quality: str = "auto"
    response_format: str = "b64_json"
    history_disabled: bool = True
    stream: bool | None = None
    image: object | None = None
    images: object | None = None
    image_url: object | None = None


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str | None = None
    prompt: str | None = None
    n: int | None = None
    stream: bool | None = None
    modalities: list[str] | None = None
    messages: list[dict[str, object]] | None = None


class ResponseCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str | None = None
    input: object | None = None
    tools: list[dict[str, object]] | None = None
    tool_choice: object | None = None
    stream: bool | None = None


class AnthropicMessageRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str | None = None
    messages: list[dict[str, object]] | None = None
    system: object | None = None
    stream: bool | None = None


class SearchRequest(BaseModel):
    prompt: str = Field(..., min_length=1)


class EditableFileTaskRequest(BaseModel):
    prompt: str = ""
    base64_images: list[str] = Field(default_factory=list)
    client_task_id: str | None = None


async def filter_or_log(call: LoggedCall, text: str, *, context: RuleContext | None = None) -> None:
    try:
        if context is None:
            await run_in_threadpool(check_request, text)
        else:
            await run_in_threadpool(check_request, text, context=context)
    except HTTPException as exc:
        call.log("调用失败", status="failed", error=str(exc.detail))
        raise


def create_router() -> APIRouter:
    router = APIRouter()

    async def model_catalog(authorization: str | None, *, force_refresh: bool = False):
        require_admin(authorization)
        try:
            if force_refresh:
                # 管理员点击刷新目录时才读取上游官方目录，发现新发布的图片型号。
                await run_in_threadpool(openai_v1_models.discover_upstream_image_models, force_refresh=True)
            return await run_in_threadpool(
                openai_v1_models.get_catalog,
                force_refresh=force_refresh,
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail={"error": "图片目录刷新失败，请稍后重试"}) from exc

    @router.get("/api/models")
    async def get_model_catalog(authorization: str | None = Header(default=None)):
        return await model_catalog(authorization)

    @router.post("/api/models/sync")
    async def sync_model_catalog(authorization: str | None = Header(default=None)):
        return await model_catalog(authorization, force_refresh=True)

    @router.get("/v1/models")
    async def list_models(authorization: str | None = Header(default=None)):
        require_identity(authorization)
        try:
            return await run_in_threadpool(openai_v1_models.list_all_models)
        except Exception as exc:
            raise HTTPException(status_code=502, detail={"error": "模型目录读取失败，请稍后重试"}) from exc

    async def text_model_catalog(authorization: str | None, *, force_refresh: bool = False):
        require_admin(authorization)
        try:
            return await run_in_threadpool(openai_v1_models.get_text_catalog, force_refresh=force_refresh)
        except Exception as exc:
            raise HTTPException(status_code=502, detail={"error": "文本模型目录读取失败，请稍后重试"}) from exc

    @router.get("/api/text-models")
    async def get_text_model_catalog(authorization: str | None = Header(default=None)):
        return await text_model_catalog(authorization)

    @router.post("/api/text-models/sync")
    async def sync_text_model_catalog(authorization: str | None = Header(default=None)):
        return await text_model_catalog(authorization, force_refresh=True)

    @router.get("/api/image-models")
    async def list_image_models(authorization: str | None = Header(default=None)):
        require_identity(authorization)
        try:
            return await run_in_threadpool(openai_v1_models.list_models, include_image_options=True)
        except Exception as exc:
            raise HTTPException(status_code=502, detail={"error": "图片目录读取失败，请稍后重试"}) from exc

    @router.post("/v1/images/generations")
    async def generate_images(
            body: ImageGenerationRequest,
            request: Request,
            authorization: str | None = Header(default=None),
    ):
        identity = require_identity(authorization)
        payload = body.model_dump(mode="python")
        payload["base_url"] = resolve_image_base_url(request)
        has_images = any(payload.get(key) is not None for key in ("images", "image", "image_url"))
        call = LoggedCall(identity, "/v1/images/generations", body.model, "图生图" if has_images else "文生图", request_text=body.prompt,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, body.prompt)
        if has_images:
            try:
                payload["images"] = await read_image_sources(json_image_sources(payload))
            except HTTPException as exc:
                call.log("调用失败", status="failed", error=str(exc.detail))
                raise
            return await call.run(openai_v1_image_edit.handle, payload)
        return await call.run(openai_v1_image_generations.handle, payload)

    @router.post("/v1/images/edits")
    async def edit_images(
            request: Request,
            authorization: str | None = Header(default=None),
    ):
        identity = require_identity(authorization)
        payload, image_sources, mask_sources, markup_sources = await parse_image_edit_request(request)
        prompt = str(payload["prompt"])
        model = str(payload["model"])
        call = LoggedCall(identity, "/v1/images/edits", model, "图生图", request_text=prompt,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, prompt)
        try:
            payload["images"] = await read_image_sources(image_sources)
            if mask_sources:
                payload["mask"] = await read_image_sources(mask_sources)
            if markup_sources:
                payload["markup"] = await read_image_sources(markup_sources)
        except HTTPException as exc:
            call.log("调用失败", status="failed", error=str(exc.detail))
            raise
        payload["base_url"] = resolve_image_base_url(request)
        return await call.run(openai_v1_image_edit.handle, payload)

    @router.post("/v1/chat/completions")
    async def create_chat_completion(body: ChatCompletionRequest, request: Request, authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        payload = body.model_dump(mode="python")
        model = str(payload.get("model") or "auto")
        request_preview = request_text(payload.get("prompt"), payload.get("messages"))
        call = LoggedCall(
            identity,
            "/v1/chat/completions",
            model,
            "文本生成",
            request_text=request_preview,
            request_shape=request_shape(payload.get("messages")),
            idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request),
        )
        if is_image_chat_request(payload):
            context: RuleContext = {"prompt": extract_chat_prompt(payload)}
        else:
            context = {"messages": payload.get("messages") or payload.get("prompt"), "tools": payload.get("tools")}
        await filter_or_log(call, request_preview, context=context)
        payload["_identity"] = identity
        return await call.run(conversation_handler("chat", openai_v1_chat_complete.handle), payload)

    @router.post("/v1/responses")
    async def create_response(body: ResponseCreateRequest, request: Request, authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        payload = body.model_dump(mode="python")
        model = str(payload.get("model") or "auto")
        request_preview = request_text(payload.get("input"), payload.get("instructions"))
        call = LoggedCall(
            identity,
            "/v1/responses",
            model,
            "Responses",
            request_text=request_preview,
            request_shape=request_shape(payload.get("input")),
            idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request),
        )
        if openai_v1_response.is_text_response_request(payload):
            context: RuleContext = {
                "messages": openai_v1_response.messages_from_input(payload.get("input"), payload.get("instructions")),
                "tools": payload.get("tools"),
            }
        else:
            context = {"prompt": extract_response_prompt(payload.get("input"))}
        await filter_or_log(call, request_preview, context=context)
        payload["_identity"] = identity
        return await call.run(conversation_handler("responses", openai_v1_response.handle), payload)

    @router.post("/v1/messages")
    async def create_message(
            body: AnthropicMessageRequest,
            request: Request,
            authorization: str | None = Header(default=None),
            x_api_key: str | None = Header(default=None, alias="x-api-key"),
            anthropic_version: str | None = Header(default=None, alias="anthropic-version"),
    ):
        identity = require_identity(authorization or (f"Bearer {x_api_key}" if x_api_key else None))
        payload = body.model_dump(mode="python")
        model = str(payload.get("model") or "auto")
        request_preview = request_text(payload.get("system"), payload.get("messages"), payload.get("tools"))
        call = LoggedCall(identity, "/v1/messages", model, "Messages", request_text=request_preview,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, request_preview, context={
            "system": payload.get("system"), "messages": payload.get("messages"), "tools": payload.get("tools"),
        })
        payload["_identity"] = identity
        return await call.run(conversation_handler("messages", anthropic_v1_messages.handle), payload, sse="anthropic")

    @router.post("/v1/search")
    async def search(body: SearchRequest, request: Request, authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        call = LoggedCall(identity, "/v1/search", openai_search.MODEL, "搜索", request_text=body.prompt,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, body.prompt)
        return await call.run(openai_search.handle, body.model_dump(mode="python"))

    @router.get("/v1/editable-file-tasks")
    async def list_editable_file_tasks(ids: str = "", authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        task_ids = [item.strip() for item in ids.split(",") if item.strip()]
        return await run_in_threadpool(editable_file_task_service.list_tasks, identity, task_ids)

    @router.get("/files/{file_path:path}")
    async def download_editable_file(file_path: str):
        try:
            path = await run_in_threadpool(editable_file_task_service.public_file_path, file_path)
        except Exception as exc:
            raise HTTPException(status_code=404, detail={"error": "file not found"}) from exc
        return FileResponse(path, filename=path.name)

    @router.post("/v1/ppt/generations")
    async def create_ppt_task(body: EditableFileTaskRequest, request: Request, authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        call = LoggedCall(identity, "/v1/ppt/generations", "gpt-5-5-thinking", "PPT生成任务", request_text=body.prompt,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, body.prompt)
        return await run_in_threadpool(
            editable_file_task_service.submit_ppt,
            identity,
            request_params=call.request_params,
            client_task_id=body.client_task_id or "",
            prompt=body.prompt,
            base64_images=body.base64_images,
            base_url=resolve_image_base_url(request),
        )

    @router.post("/v1/psd/generations")
    async def create_psd_task(body: EditableFileTaskRequest, request: Request, authorization: str | None = Header(default=None)):
        identity = require_identity(authorization)
        call = LoggedCall(identity, "/v1/psd/generations", "gpt-5-5-thinking", "PSD生成任务", request_text=body.prompt,
                          idempotency_key=request.headers.get("Idempotency-Key", ""), request_params=await read_request_parameters(request))
        await filter_or_log(call, body.prompt)
        return await run_in_threadpool(
            editable_file_task_service.submit_psd,
            identity,
            request_params=call.request_params,
            client_task_id=body.client_task_id or "",
            prompt=body.prompt,
            base64_images=body.base64_images,
            base_url=resolve_image_base_url(request),
        )

    return router
