from __future__ import annotations

import hashlib
import json
import itertools
import os
import re
import shutil
import tempfile
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from typing import Any, BinaryIO
from uuid import uuid4

from fastapi import HTTPException
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, StreamingResponse

from services.config import DATA_DIR
from services.image_call_logging import collapse_legacy_task_log, index_legacy_tasks, is_legacy_task_log, legacy_call_key
from services.request_log import sanitize_request_parameters
from services.protocol.error_response import anthropic_error_response, openai_error_response
from utils.helper import anthropic_sse_stream, sse_json_stream

LOG_TYPE_CALL = "call"
LOG_TYPE_ACCOUNT = "account"
INTERNAL_RESPONSE_KEYS = {"_account_email", "_conversation_id"}
LOG_TIMEZONE = timezone(timedelta(hours=8))
LOG_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"


def log_timestamp(timestamp: float | None = None) -> str:
    """Persist log timestamps with an explicit offset, independent of the host timezone."""
    instant = time.time() if timestamp is None else timestamp
    return datetime.fromtimestamp(instant, LOG_TIMEZONE).isoformat(sep=" ", timespec="seconds")


def _localize_legacy_time(value: datetime) -> datetime:
    # Older logs recorded the server's local time without an offset.
    return value.astimezone()


def _display_log_time(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None:
            instant = _localize_legacy_time(instant)
        return instant.astimezone(LOG_TIMEZONE).strftime(LOG_TIME_FORMAT)
    except (ValueError, OverflowError, OSError):
        return value


def _reverse_log_lines(file: BinaryIO, end: int) -> Iterator[bytes]:
    if not end:
        return
    file.seek(end - 1)
    if file.read(1) == b"\n":
        end -= 1

    # Keep split records as fragments so a large row spanning many blocks is
    # joined once. Splitting before decoding also handles UTF-8 across blocks.
    fragments: list[bytes] = []
    while end:
        start = max(0, end - 128 * 1024)
        file.seek(start)
        lines = file.read(end - start).split(b"\n")
        if len(lines) == 1:
            fragments.append(lines[0])
        else:
            fragments.append(lines[-1])
            yield b"".join(reversed(fragments))
            yield from reversed(lines[1:-1])
            fragments = [lines[0]]
        end = start
    yield b"".join(reversed(fragments))


class LogService:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._read_lock = Lock()
        self._write_lock = Lock()

    @staticmethod
    def _legacy_id(raw_line: str, line_number: int) -> str:
        payload = f"{line_number}:{raw_line}".encode("utf-8", errors="ignore")
        return hashlib.sha1(payload).hexdigest()[:24]

    def _parse_line(self, raw_line: bytes, line_number: int) -> dict[str, Any] | None:
        try:
            text = raw_line.removesuffix(b"\n").removesuffix(b"\r").decode("utf-8")
            item = json.loads(text)
        except Exception:
            return None
        if not isinstance(item, dict):
            return None
        parsed = dict(item)
        parsed["id"] = str(parsed.get("id") or self._legacy_id(text, line_number))
        return parsed

    def _iter_items(self) -> Iterator[dict[str, Any]]:
        try:
            source = self.path.open("rb")
        except FileNotFoundError:
            return
        with source:
            # Use one file size for both passes while new requests append logs.
            end = os.fstat(source.fileno()).st_size
            line_count = 0

            def forward_items() -> Iterator[dict[str, Any]]:
                nonlocal line_count
                while line := source.readline(end - source.tell()):
                    item = self._parse_line(line, line_count)
                    line_count += 1
                    if item is not None:
                        yield item

            companions = index_legacy_tasks(forward_items())
            for line_number, line in enumerate(_reverse_log_lines(source, end)):
                item = self._parse_line(line, line_count - line_number - 1)
                if item is not None:
                    item = collapse_legacy_task_log(item, companions)
                    if item is not None:
                        yield item

    @staticmethod
    def _serialize_item(item: dict[str, Any]) -> str:
        return json.dumps(item, ensure_ascii=False, separators=(",", ":"))

    @staticmethod
    def _display_item(item: dict[str, Any]) -> dict[str, Any]:
        displayed = dict(item)
        if "time" in displayed:
            displayed["time"] = _display_log_time(displayed["time"])
        detail = displayed.get("detail")
        if isinstance(detail, dict):
            displayed["detail"] = {
                key: _display_log_time(value) if key in {"started_at", "ended_at"} else value
                for key, value in detail.items()
            }
            quota = displayed["detail"].get("quota_snapshot")
            if isinstance(quota, dict) and quota.get("scope") == "api_key_image":
                displayed["detail"]["quota_snapshot"] = None
        return displayed

    @staticmethod
    def _matches_filters(item: dict[str, Any], *, type: str = "", start_date: str = "", end_date: str = "") -> bool:
        if type and item.get("type") != type:
            return False
        if not (start_date or end_date):
            return True
        day = str(_display_log_time(item.get("time")) or "")[:10]
        if start_date and day < start_date:
            return False
        if end_date and day > end_date:
            return False
        return True

    def add(self, type: str, summary: str = "", detail: dict[str, Any] | None = None, **data: Any) -> None:
        if type == LOG_TYPE_CALL:
            from services.log_diagnostics import normalize_call_detail
            detail = normalize_call_detail(detail or data)
        item = {
            "id": uuid4().hex,
            "time": log_timestamp(),
            "type": type,
            "summary": summary,
            "detail": detail or data,
        }
        with self._write_lock, self.path.open("a", encoding="utf-8") as file:
            file.write(self._serialize_item(item) + "\n")

    def list(self, type: str = "", start_date: str = "", end_date: str = "", limit: int = 200) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        with self._read_lock, closing(self._iter_items()) as entries:
            for item in entries:
                if self._matches_filters(item, type=type, start_date=start_date, end_date=end_date):
                    items.append(self._display_item(item))
                    if len(items) >= limit:
                        break
        return items

    def query(self, *, type: str = "", start_date: str = "", end_date: str = "",
              status: str = "", channel: str = "", model: str = "", account: str = "",
              task_type: str = "", q: str = "", page: int = 1, page_size: int = 20) -> dict:
        """Collapse historical rows and filter the entire log before pagination."""
        from services.log_diagnostics import matches_diagnostics
        if page < 1 or not 1 <= page_size <= 100:
            raise ValueError("page must be >= 1 and page_size must be 1..100")
        offset = (page - 1) * page_size
        page_end = offset + page_size
        filter_diagnostics = bool(status or channel or model or account or task_type or q)
        items: list[dict[str, Any]] = []
        total = 0
        with self._read_lock:
            for item in self._iter_items():
                if not self._matches_filters(item, type=type, start_date=start_date, end_date=end_date):
                    continue
                if filter_diagnostics and not matches_diagnostics(
                    item, status=status, channel=channel, model=model, account=account, task_type=task_type, q=q,
                ):
                    continue
                if offset <= total < page_end:
                    items.append(self._display_item(item))
                total += 1
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    def delete(self, ids: list[str]) -> dict[str, int]:
        target_ids = {str(item or "").strip() for item in ids if str(item or "").strip()}
        if not target_ids:
            return {"removed": 0}
        with self._read_lock, self._write_lock:
            if not self.path.exists():
                return {"removed": 0}
            removed = 0
            temporary_path = None
            try:
                with self.path.open("rb") as source:
                    # Removing a call also removes the legacy diagnostics attached to it.
                    companion_keys = {
                        legacy_call_key(item) for index, line in enumerate(source)
                        if (item := self._parse_line(line, index)) is not None
                        and item["id"] in target_ids and not is_legacy_task_log(item)
                    } - {None}
                    source.seek(0)
                    with tempfile.NamedTemporaryFile(dir=self.path.parent, delete=False) as output:
                        temporary_path = Path(output.name)
                        for index, line in enumerate(source):
                            item = self._parse_line(line, index)
                            if item is None:
                                output.write(line)
                            elif item["id"] in target_ids or (
                                is_legacy_task_log(item) and legacy_call_key(item) in companion_keys
                            ):
                                removed += 1
                            else:
                                output.write((self._serialize_item(item) + "\n").encode("utf-8"))
                if removed:
                    shutil.copymode(self.path, temporary_path)
                    temporary_path.replace(self.path)
                return {"removed": removed}
            finally:
                if temporary_path is not None:
                    temporary_path.unlink(missing_ok=True)


log_service = LogService(DATA_DIR / "logs.jsonl")


def _collect_urls(value: object) -> list[str]:
    urls: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "url" and isinstance(item, str):
                urls.append(item)
            elif key == "urls" and isinstance(item, list):
                urls.extend(str(url) for url in item if isinstance(url, str))
            else:
                urls.extend(_collect_urls(item))
    elif isinstance(value, list):
        for item in value:
            urls.extend(_collect_urls(item))
    return urls


def _collect_account_emails(value: object) -> list[str]:
    emails: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in {"_account_email", "account_email"} and isinstance(item, str) and item.strip():
                emails.append(item.strip())
            else:
                emails.extend(_collect_account_emails(item))
    elif isinstance(value, list):
        for item in value:
            emails.extend(_collect_account_emails(item))
    return emails


def _collect_conversation_ids(value: object) -> list[str]:
    ids: list[str] = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "_conversation_id" and isinstance(item, str) and item.strip():
                ids.append(item.strip())
            else:
                ids.extend(_collect_conversation_ids(item))
    elif isinstance(value, list):
        for item in value:
            ids.extend(_collect_conversation_ids(item))
    return ids


def _strip_internal_response_fields(value: object) -> object:
    if isinstance(value, dict):
        return {
            key: _strip_internal_response_fields(item)
            for key, item in value.items()
            if key not in INTERNAL_RESPONSE_KEYS
        }
    if isinstance(value, list):
        return [_strip_internal_response_fields(item) for item in value]
    return value


def _request_excerpt(text: object, limit: int = 1000) -> str:
    value = str(sanitize_request_parameters({"text": str(text or "")})["text"]).strip()
    if not value:
        return ""
    normalized = " ".join(value.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 1].rstrip() + "…"


def _image_error_response(exc: Exception) -> JSONResponse:
    from services.protocol.conversation import public_image_error_message

    message = public_image_error_message(str(exc))
    if "no available image quota" in message.lower():
        return openai_error_response(
            {
                "error": {
                    "message": "no available image quota",
                    "type": "insufficient_quota",
                    "param": None,
                    "code": "insufficient_quota",
                }
            },
            429,
        )
    if hasattr(exc, "to_openai_error") and hasattr(exc, "status_code"):
        return JSONResponse(status_code=int(exc.status_code), content=exc.to_openai_error())
    return openai_error_response(message, 502)


def _protocol_error_response(exc: Exception, status_code: int, sse: str) -> JSONResponse:
    from services.codex_text_service import CodexTextError
    from services.image_resolution import ImageSizeError

    from services.generation_errors import GenerationRuntimeError
    if isinstance(exc, (CodexTextError, ImageSizeError, GenerationRuntimeError)):
        status_code = exc.status_code
        if sse != "anthropic":
            return JSONResponse(status_code=status_code, content=exc.to_openai_error())
    message = str(exc)
    if sse == "anthropic":
        return anthropic_error_response(message, status_code)
    return openai_error_response(message, status_code)


def _next_item(items):
    try:
        return True, next(items)
    except StopIteration:
        return False, None


@dataclass
class LoggedCall:
    identity: dict[str, object]
    endpoint: str
    model: str
    summary: str
    started: float = field(default_factory=time.time)
    request_text: str = ""
    request_shape: dict[str, int] | None = None
    request_params: dict[str, object] | None = None
    idempotency_key: str = ""
    image_task_id: str = ""

    _diagnostics: dict = field(default_factory=dict, init=False)
    request_id: str = field(default_factory=lambda: uuid4().hex)
    first_token_ms: int | None = field(default=None, init=False)
    _clock_started: float = field(default_factory=time.monotonic, init=False)

    def __post_init__(self) -> None:
        if self.request_params is not None:
            self.request_params = sanitize_request_parameters(self.request_params)

    def _task_response(self, response):
        if self.image_task_id:
            response.headers["X-Image-Task-Id"] = self.image_task_id
        return response

    async def run(self, handler, *args, sse: str = "openai"):
        from services.protocol.conversation import ImageGenerationError

        from services.generation_context import GenerationContext
        from services.generation_protocol import is_governed_image_call, prepare_image_call
        context = None
        try:
            if args and isinstance(args[0], dict) and is_governed_image_call(self.endpoint, args[0]):
                context = GenerationContext(self.identity, self.endpoint, self.idempotency_key)
                await run_in_threadpool(prepare_image_call, handler, args[0], context)
                self.image_task_id = context.task_id
                args = ({**args[0], "_image_context": context}, *args[1:])
            from services.diagnostic_context import invoke
            result = await run_in_threadpool(invoke, self._diagnostics, handler, *args)
        except ImageGenerationError as exc:
            self.log("调用失败", status="failed", error=str(exc), account_email=getattr(exc, "account_email", ""),
                     conversation_id=getattr(exc, "conversation_id", ""), error_code=exc.code,
                     upstream_status=exc.upstream_status)
            return self._task_response(_image_error_response(exc))
        except HTTPException as exc:
            self.log("调用失败", status="failed", error=str(exc.detail))
            raise
        except Exception as exc:
            self.log("调用失败", status="failed", error=str(exc), account_email=getattr(exc, "account_email", ""))
            if self.endpoint.startswith("/v1/images"):
                return self._task_response(_image_error_response(exc))
            return self._task_response(_protocol_error_response(exc, 502, sse))

        if isinstance(result, dict):
            self.log("调用完成", result)
            response = _strip_internal_response_fields(result)
            return JSONResponse(content=response, headers={"X-Image-Task-Id": context.task_id}) if context else response

        sender = anthropic_sse_stream if sse == "anthropic" else sse_json_stream
        try:
            has_first, first = await run_in_threadpool(invoke, self._diagnostics, _next_item, result)
        except ImageGenerationError as exc:
            self.log("调用失败", status="failed", error=str(exc), account_email=getattr(exc, "account_email", ""),
                     conversation_id=getattr(exc, "conversation_id", ""), error_code=exc.code,
                     upstream_status=exc.upstream_status)
            return self._task_response(_image_error_response(exc))
        except HTTPException as exc:
            self.log("调用失败", status="failed", error=str(exc.detail))
            raise
        except Exception as exc:
            self.log("调用失败", status="failed", error=str(exc), account_email=getattr(exc, "account_email", ""))
            if self.endpoint.startswith("/v1/images"):
                return self._task_response(_image_error_response(exc))
            return self._task_response(_protocol_error_response(exc, 502, sse))
        if not has_first:
            self.log("流式调用结束")
            return StreamingResponse(sender(()), media_type="text/event-stream", headers={"X-Image-Task-Id": context.task_id} if context else None)
        encoded = sender(self.stream(itertools.chain([first], result)))
        from services.providers.grok_catalog import is_grok
        if is_grok(self.model) and context is None:
            async def managed_stream():
                import anyio
                try:
                    while True:
                        present, chunk = await run_in_threadpool(_next_item, encoded)
                        if not present:
                            break
                        yield chunk
                finally:
                    with anyio.CancelScope(shield=True):
                        for iterator in (encoded, result):
                            close = getattr(iterator, "close", None)
                            if close:
                                await run_in_threadpool(close)
            return StreamingResponse(managed_stream(), media_type="text/event-stream")
        return StreamingResponse(encoded, media_type="text/event-stream", headers={"X-Image-Task-Id": context.task_id} if context else None)

    def stream(self, items):
        from services.diagnostic_context import iterate
        from services.log_diagnostics import has_text_delta

        urls: list[str] = []
        account_emails: list[str] = []
        conversation_ids: list[str] = []
        failed = False
        response_id = ""
        usage = None
        try:
            for item in iterate(self._diagnostics, items):
                if self.first_token_ms is None and has_text_delta(item):
                    self.first_token_ms = max(0, int((time.monotonic() - self._clock_started) * 1000))
                if isinstance(item, dict):
                    current_usage = item.get("usage") or (item.get("response", {}).get("usage") if isinstance(item.get("response"), dict) else None)
                    if isinstance(current_usage, dict):
                        usage = current_usage
                if isinstance(item, dict) and isinstance(item.get("response"), dict):
                    response_id = str(item["response"].get("id") or response_id)
                urls.extend(_collect_urls(item))
                account_emails.extend(_collect_account_emails(item))
                conversation_ids.extend(_collect_conversation_ids(item))
                yield _strip_internal_response_fields(item)
        except Exception as exc:
            failed = True
            self.log(
                "流式调用失败",
                status="failed",
                error=str(exc),
                result={"usage": usage},
                urls=urls,
                account_email=(account_emails[0] if account_emails else getattr(exc, "account_email", "")),
                conversation_id=(conversation_ids[0] if conversation_ids else getattr(exc, "conversation_id", "")),
                error_code=getattr(exc, "code", None),
                upstream_status=getattr(exc, "upstream_status", None),
            )
            if self.endpoint.startswith("/v1/images") and not hasattr(exc, "to_openai_error"):
                from services.protocol.conversation import ImageGenerationError, public_image_error_message

                raise ImageGenerationError(public_image_error_message(str(exc))) from exc
            if self.endpoint == "/v1/responses" and self.image_task_id:
                detail = exc.to_openai_error()["error"] if hasattr(exc, "to_openai_error") else {"code": "image_generation_failed", "message": "生图失败"}
                yield {"type": "response.failed", "response": {"id": response_id, "object": "response", "status": "failed", "model": self.model, "error": detail, "output": []}}
                return
            raise
        finally:
            if not failed:
                self.log("流式调用结束", result={"usage": usage}, urls=urls, account_email=account_emails[0] if account_emails else "",
                         conversation_id=conversation_ids[0] if conversation_ids else "")

    def log(self, suffix: str, result: object = None, status: str = "success", error: str = "",
            urls: list[str] | None = None, account_email: str = "", conversation_id: str = "",
            error_code: str | None = None, upstream_status: int | None = None) -> None:
        detail = {
            "key_id": self.identity.get("id"),
            "key_name": self.identity.get("name"),
            "role": self.identity.get("role"),
            "endpoint": self.endpoint,
            "model": self.model,
            "started_at": log_timestamp(self.started),
            "ended_at": log_timestamp(),
            "duration_ms": int((time.time() - self.started) * 1000),
            "status": status,
        }
        from services.log_diagnostics import call_diagnostics
        detail.update(call_diagnostics(self, result))
        detail.update(self._diagnostics)
        from services.providers.grok_catalog import is_grok
        if is_grok(self.model):
            detail["channel"] = "grok_web"
            if isinstance(result, dict) and isinstance(result.get("usage"), dict):
                detail["usage"] = result["usage"]
            if isinstance(result, dict) and result.get("video_id"):
                detail["video_id"] = result["video_id"]
                detail["video_duration"] = result.get("duration")
        if self.image_task_id:
            detail["image_task_id"] = self.image_task_id
            try:
                from services.image_call_logging import runtime_call_details
                detail.update(runtime_call_details(self.image_task_id, str(self.identity.get("id") or "")))
            except Exception:
                # Diagnostic lookup must not suppress the actual HTTP call log.
                pass
        request_excerpt = _request_excerpt(self.request_text)
        if request_excerpt:
            detail["request_text"] = request_excerpt
        if self.request_shape:
            detail["request_shape"] = self.request_shape
        if self.request_params is not None:
            detail["request_params"] = self.request_params
        if error:
            detail["error"] = error
            if isinstance(error_code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error_code):
                detail["error_code"] = error_code
            if type(upstream_status) is int and 100 <= upstream_status <= 599:
                detail["upstream_status"] = upstream_status
        email = str(account_email or "").strip()
        if not email:
            emails = _collect_account_emails(result)
            email = emails[0] if emails else ""
        if email:
            detail["account_email"] = email
        conv_id = str(conversation_id or "").strip()
        if not conv_id:
            conv_ids = _collect_conversation_ids(result)
            conv_id = conv_ids[0] if conv_ids else ""
        if conv_id:
            detail["conversation_id"] = conv_id
        collected_urls = [*(urls or []), *_collect_urls(result)]
        if collected_urls and not self.endpoint.startswith("/v1/search"):
            detail["urls"] = list(dict.fromkeys(collected_urls))
        log_service.add(LOG_TYPE_CALL, f"{self.summary}{suffix}", detail)
