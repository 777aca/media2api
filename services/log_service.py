from __future__ import annotations

import hashlib
import json
import itertools
import os
import re
import shutil
import tempfile
import time
from array import array
from collections.abc import Iterator
from contextlib import contextmanager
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


@dataclass
class _LogPositions:
    offsets: array = field(default_factory=lambda: array("Q"))
    lines: array = field(default_factory=lambda: array("Q"))
    days: list[str] = field(default_factory=list)

    def add(self, offset: int, line: int, day: str) -> None:
        self.offsets.append(offset)
        self.lines.append(line)
        self.days.append(day)

    def __len__(self) -> int:
        return len(self.offsets)

    def newest(self, start: int = 0, end: int | None = None) -> Iterator[tuple[int, int, str]]:
        stop = max(0, len(self) - end) if end is not None else 0
        for index in range(len(self) - 1 - start, stop - 1, -1):
            yield self.offsets[index], self.lines[index], self.days[index]

    def discard(self, hidden: set[int]) -> None:
        kept = 0
        for index, offset in enumerate(self.offsets):
            if offset in hidden:
                continue
            if kept != index:
                self.offsets[kept] = offset
                self.lines[kept] = self.lines[index]
                self.days[kept] = self.days[index]
            kept += 1
        del self.offsets[kept:]
        del self.lines[kept:]
        del self.days[kept:]


@dataclass
class _LogIndex:
    stat: os.stat_result
    tail: bytes
    line_count: int = 0
    all_rows: _LogPositions = field(default_factory=_LogPositions)
    by_type: dict[str, _LogPositions] = field(default_factory=dict)
    days: dict[str, str] = field(default_factory=dict)
    legacy_keys: set[tuple[str, str, str]] = field(default_factory=set)
    companions: dict[tuple[str, str, str], dict[str, dict]] = field(default_factory=dict)

    def positions(self, type: str) -> _LogPositions:
        if not type:
            return self.all_rows
        return self.by_type.get(type) or _LogPositions()

    def add(self, offset: int, line: int, item: dict) -> None:
        day = str(_display_log_time(item.get("time")) or "")[:10]
        day = self.days.setdefault(day, day)
        self.all_rows.add(offset, line, day)
        log_type = item.get("type")
        if isinstance(log_type, str):
            if log_type not in self.by_type:
                self.by_type[log_type] = _LogPositions()
            self.by_type[log_type].add(offset, line, day)


class LogService:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._read_lock = Lock()
        self._write_lock = Lock()
        self._index: _LogIndex | None = None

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

    def _scan_rows(self, source: BinaryIO, end: int, start: int = 0, line: int = 0) -> Iterator[tuple[int, int, dict | None]]:
        source.seek(start)
        offset = start
        while offset < end and (raw := source.readline(end - offset)):
            yield offset, line, self._parse_line(raw, line)
            offset += len(raw)
            line += 1

    def _build_index(self, source: BinaryIO, stat: os.stat_result, tail: bytes) -> _LogIndex:
        index = _LogIndex(stat, tail)
        legacy_offsets = {}
        for offset, line, item in self._scan_rows(source, stat.st_size):
            index.line_count = line + 1
            if item is None:
                continue
            index.add(offset, line, item)
            if is_legacy_task_log(item):
                legacy_offsets[offset] = legacy_call_key(item)

        if legacy_offsets:
            index.legacy_keys = set(legacy_offsets.values())
            # Only calls that have old status rows can affect the merge.
            index.companions = index_legacy_tasks(
                item for _, _, item in self._scan_rows(source, stat.st_size)
                if item is not None and legacy_call_key(item) in index.legacy_keys
            )
            hidden = {offset for offset, key in legacy_offsets.items() if key in index.companions}
            if hidden:
                index.all_rows.discard(hidden)
                index.by_type[LOG_TYPE_CALL].discard(hidden)
        return index

    def _extend_index(self, source: BinaryIO, index: _LogIndex, end: int) -> bool:
        for offset, line, item in self._scan_rows(source, end, index.stat.st_size, index.line_count):
            index.line_count = line + 1
            if item is None:
                continue
            if is_legacy_task_log(item) or (index.legacy_keys and legacy_call_key(item) in index.legacy_keys):
                # A late legacy row or parent can change visibility of older rows.
                return False
            index.add(offset, line, item)
        return True

    def _load_index(self, source: BinaryIO) -> _LogIndex:
        stat = os.fstat(source.fileno())
        previous = self._index
        same_file = previous is not None and os.path.samestat(stat, previous.stat)
        if same_file and stat.st_size == previous.stat.st_size and stat.st_mtime_ns == previous.stat.st_mtime_ns:
            return previous

        self._index = None  # A failed scan must not leave a partly extended index in use.
        tail_start = max(0, stat.st_size - 4096)
        source.seek(tail_start)
        tail = source.read(stat.st_size - tail_start)
        if same_file and stat.st_size > previous.stat.st_size and previous.tail.endswith(b"\n"):
            source.seek(previous.stat.st_size - len(previous.tail))
            if source.read(len(previous.tail)) == previous.tail and self._extend_index(source, previous, stat.st_size):
                previous.stat = stat
                previous.tail = tail
                self._index = previous
                return previous
        self._index = self._build_index(source, stat, tail)
        return self._index

    @contextmanager
    def _indexed_source(self):
        with self._read_lock:
            try:
                source = self.path.open("rb")
            except FileNotFoundError:
                self._index = None
                yield None
                return
            with source:
                yield source, self._load_index(source)

    def _read_indexed_item(self, source: BinaryIO, index: _LogIndex, offset: int, line: int) -> dict | None:
        source.seek(offset)
        item = self._parse_line(source.readline(index.stat.st_size - offset), line)
        if item is not None and index.companions:
            return collapse_legacy_task_log(item, index.companions)
        return item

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
    def _within_dates(day: str, start_date: str, end_date: str) -> bool:
        return (not start_date or start_date <= day) and (not end_date or day <= end_date)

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
        with self._indexed_source() as indexed:
            if indexed is None:
                return items
            source, index = indexed
            for offset, line, _ in index.positions(type).newest():
                item = self._read_indexed_item(source, index, offset, line)
                if item is None:
                    continue
                if start_date or end_date:
                    day = str(_display_log_time(item.get("time")) or "")[:10]
                    if not self._within_dates(day, start_date, end_date):
                        continue
                items.append(self._display_item(item))
                if len(items) >= limit:
                    break
        return items

    def query(self, *, type: str = "", start_date: str = "", end_date: str = "",
              status: str = "", channel: str = "", model: str = "", account: str = "",
              task_type: str = "", q: str = "", page: int = 1, page_size: int = 20) -> dict:
        """Return an exact count and the requested page of visible records."""
        from services.log_diagnostics import matches_diagnostics
        if page < 1 or not 1 <= page_size <= 100:
            raise ValueError("page must be >= 1 and page_size must be 1..100")
        offset = (page - 1) * page_size
        page_end = offset + page_size
        filter_diagnostics = bool(status or channel or model or account or task_type or q)
        has_filters = bool(start_date or end_date or filter_diagnostics)
        items: list[dict[str, Any]] = []
        total = 0
        with self._indexed_source() as indexed:
            if indexed is None:
                return {"items": items, "total": total, "page": page, "page_size": page_size}
            source, index = indexed
            rows = index.positions(type)
            if not has_filters:
                total = len(rows)
                for position, line, _ in rows.newest(offset, page_end):
                    item = self._read_indexed_item(source, index, position, line)
                    if item is not None:
                        items.append(self._display_item(item))
            else:
                for position, line, day in rows.newest():
                    if not self._within_dates(day, start_date, end_date):
                        continue
                    on_page = offset <= total < page_end
                    item = None
                    if filter_diagnostics or on_page:
                        item = self._read_indexed_item(source, index, position, line)
                        if item is None:
                            continue
                    if filter_diagnostics and not matches_diagnostics(
                        item, status=status, channel=channel, model=model, account=account, task_type=task_type, q=q,
                    ):
                        continue
                    if on_page and item is not None:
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
                    self._index = None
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
