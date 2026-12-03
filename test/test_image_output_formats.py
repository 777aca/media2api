from __future__ import annotations

import base64
from io import BytesIO
import os
from pathlib import Path
import tempfile
import time
import unittest
from urllib.parse import urlsplit
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from api import ai, image_tasks, system
from api.errors import install_exception_handlers
from services.account_service import AccountService
from services.codex_image_service import CodexImageError, parse_codex_image_response
from services.config import config
from services.generation_runtime import GenerationRuntime
from services.generation_context import checkpoint
from services.image_calibration import CalibratedImage
from services.image_call_logging import runtime_call_details
from services.image_output import encode_raster_output
from services.image_storage_service import S3ImageClient, WebDAVClient
from services.protocol import conversation
from services.storage.json_storage import JSONStorageBackend


MODEL = "gpt-image-2.6-flare"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10"><rect width="10" height="10"/></svg>'


def fixtures() -> tuple[bytes, bytes]:
    first = Image.new("RGB", (64, 32), "red")
    second = Image.new("RGB", first.size, "blue")
    png, gif = BytesIO(), BytesIO()
    first.save(png, format="PNG")
    first.save(gif, format="GIF", save_all=True, append_images=[second], duration=120, loop=0)
    return png.getvalue(), gif.getvalue()


def transparent_png(size=(64, 32)) -> bytes:
    output = BytesIO()
    with Image.new("RGBA", size) as image:
        image.putpixel((1, 1), (255, 0, 0, 255))
        image.save(output, format="PNG")
    return output.getvalue()


class ImageOutputAPITests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        self.enterContext(mock.patch.object(AccountService, "_get_cumulative_file", return_value=path / ".total"))
        self.enterContext(mock.patch.object(type(config), "images_dir", new_callable=mock.PropertyMock, return_value=path / "images"))
        self.enterContext(mock.patch.object(type(config), "image_thumbnails_dir", new_callable=mock.PropertyMock, return_value=path / "thumbs"))
        self.enterContext(mock.patch.object(config, "get_image_calibration_settings", return_value={"enabled": True}))
        self.calibrate = self.enterContext(mock.patch.object(conversation, "calibrate_image", side_effect=AssertionError("must preserve original bytes")))
        accounts = AccountService(JSONStorageBackend(path / "accounts.json"))
        accounts.add_account_items([{"access_token": "synthetic", "type": "plus", "source_type": "codex", "status": "正常", "quota": 8}])
        self.accounts = accounts
        backend = mock.Mock(base_url="https://chatgpt.example.test", access_token="synthetic", account={})
        self.backend = backend
        self.enterContext(mock.patch.object(conversation, "OpenAIBackendAPI", return_value=backend))
        self.enterContext(mock.patch("services.codex_image_service.codex_headers", return_value={}))
        self.upstream = backend.session.post
        self.png, self.gif = fixtures()
        runtime = GenerationRuntime(path, account_pool=accounts)
        self.runtime = runtime
        self.enterContext(mock.patch("services.generation_runtime._runtime", runtime))
        self.addCleanup(runtime.store.close)
        self.addCleanup(runtime.stop)
        app = FastAPI()
        install_exception_handlers(app)
        app.include_router(ai.create_router())
        app.include_router(image_tasks.create_router())
        app.include_router(system.create_router("test"))
        self.client = TestClient(app, headers={"Authorization": f"Bearer {config.auth_key}"})
        self.addCleanup(self.client.close)

    def _mock_official_image(self, data: bytes):
        self.enterContext(mock.patch.dict(os.environ, {"MEDIA2API_OPENAI_IMAGE_API_KEY": "synthetic-platform-key"}))
        accepted = mock.Mock(status_code=200)
        accepted.json.return_value = {"data": [{"b64_json": base64.b64encode(data).decode()}]}
        return self.enterContext(mock.patch("services.codex_image_service.requests.post", return_value=accepted))

    def _mock_web_result(self, data: bytes) -> None:
        self.backend.resolve_conversation_image_urls.return_value = ["https://chatgpt.example.test/result"]
        self.backend.download_image_bytes.return_value = [data]
        self.backend._last_image_input_file_ids = []
        self.backend.stream_conversation.side_effect = lambda **_options: checkpoint("submitting") or []
        self.enterContext(mock.patch.object(conversation, "iter_conversation_payloads", return_value=[
            {"type": "conversation.done", "conversation_id": "synthetic-web", "file_ids": ["file-first"], "turn_use_case": "image gen"},
        ]))

    def test_transparent_webp_uses_web_prompt_and_preserves_real_alpha(self):
        data = transparent_png((1024, 1024))
        self._mock_web_result(data)
        self.calibrate.side_effect = lambda raw, *_args: CalibratedImage(raw, {})
        response = self.client.post("/v1/images/generations", json={
            "model": "gpt-image-2.6-sunburst", "prompt": "一只猫", "background": "transparent",
            "output_format": "webp", "output_compression": 100, "quality": "max",
            "size": "1024x1024", "response_format": "url",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.upstream.assert_not_called()
        request = self.backend.stream_conversation.call_args.kwargs
        self.assertEqual(request["model"], "gpt-image-2.6-sunburst")
        self.assertIn("Alpha 透明通道", request["prompt"])
        self.assertIn("max", request["prompt"])
        item = response.json()["data"][0]
        asset = self.client.get(urlsplit(item["url"]).path)
        self.assertEqual(asset.headers["content-type"], "image/webp")
        with Image.open(BytesIO(asset.content)) as image:
            self.assertEqual((image.format, image.size), ("WEBP", (1024, 1024)))
            self.assertEqual(image.getchannel("A").getextrema(), (0, 255))
        details = runtime_call_details(response.headers["x-image-task-id"], "admin", store=self.runtime.store)
        self.assertEqual(details["channel"], "web")

    def test_opaque_web_result_fails_transparent_request_without_resubmission(self):
        self._mock_web_result(self.png)
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A cutout icon", "background": "transparent", "output_format": "webp",
        })
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(response.json()["error"]["code"], "transparent_background_missing")
        self.backend.stream_conversation.assert_called_once()
        self.calibrate.assert_not_called()
        self.upstream.assert_not_called()
        details = runtime_call_details(response.headers["x-image-task-id"], "admin", store=self.runtime.store)
        self.assertEqual(details["outcome"], "error")
        self.assertEqual(details["error_category"], "invalid_result")

    def test_transparent_web_result_is_encoded_as_png_when_no_output_format_is_given(self):
        source, _ = encode_raster_output(transparent_png(), "webp", 100)
        self._mock_web_result(source)
        self.calibrate.side_effect = lambda raw, *_args: CalibratedImage(raw, {})
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A cutout icon", "background": "transparent",
        })
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["data"][0]
        self.assertTrue(urlsplit(item["url"]).path.endswith(".png"))
        with Image.open(BytesIO(base64.b64decode(item["b64_json"]))) as image:
            self.assertEqual(image.format, "PNG")
            self.assertEqual(image.getchannel("A").getextrema(), (0, 255))

    def test_codex_svg_rejections_record_each_upstream_status(self):
        # Emulate a job stored with the legacy channel before the routing change.
        self.enterContext(mock.patch.object(conversation.ConversationRequest, "image_channel", return_value="codex_images"))
        self.accounts.add_account_items([
            {"access_token": f"synthetic-{index}", "type": "plus", "source_type": "codex", "status": "正常", "quota": 8}
            for index in (2, 3)
        ])
        rejected = mock.Mock(status_code=403)
        rejected.json.return_value = {"detail": "private upstream rejection body"}
        self.upstream.return_value = rejected
        response = self.client.post("/v1/images/generations", json={
            "model": "gpt-image-2.6-sunburst", "prompt": "一只猫", "output_format": "svg",
            "complexity": "high", "quality": "max", "size": "1024x1024", "response_format": "url",
        })
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn("HTTP 403", response.json()["error"]["message"])
        self.assertNotIn("private upstream", response.text)
        details = runtime_call_details(response.headers["x-image-task-id"], "admin", store=self.runtime.store)
        self.assertEqual(details["channel"], "codex_images")
        self.assertEqual(details["phase"], "rejected")
        self.assertEqual(details["upstream_status"], 403)
        self.assertEqual([attempt["upstream_status"] for attempt in details["attempts"]], [403, 403, 403])
        self.assertEqual(self.upstream.call_count, 3)

    def test_official_image_key_uses_openai_svg_without_acquiring_codex_account(self):
        self.enterContext(mock.patch.object(self.accounts, "try_acquire_image_token", side_effect=AssertionError("Codex account was used")))
        post = self._mock_official_image(SVG)
        response = self.client.post("/v1/images/generations", json={
            "model": "gpt-image-2.6-sunburst", "prompt": "一只猫", "output_format": "svg",
            "complexity": "high", "quality": "max", "size": "1024x1024", "response_format": "url",
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"][0]["output_format"], "svg")
        self.assertEqual(post.call_args.args, ("https://api.openai.com/v1/images/generations",))
        self.assertEqual(post.call_args.kwargs["headers"], {"Authorization": "Bearer synthetic-platform-key"})
        self.assertTrue(post.call_args.kwargs["verify"])
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(post.call_args.kwargs["json"]["quality"], "max")
        self.assertEqual(post.call_args.kwargs["json"]["complexity"], "high")
        self.assertEqual(post.call_args.kwargs["json"]["output_format"], "svg")
        details = runtime_call_details(response.headers["x-image-task-id"], "admin", store=self.runtime.store)
        self.assertEqual(details["channel"], "openai_images")
        self.assertNotIn("synthetic-platform-key", str(details))
        with mock.patch("services.protocol.openai_v1_models.account_service.list_accounts", return_value=[]):
            models = {model["id"]: model["image_options"] for model in self.client.get("/api/image-models").json()["data"]}
        self.assertEqual(models["gpt-image-2.6-sunburst"], {
            "channel": "openai_images", "output_formats": ["png", "jpeg", "webp", "gif", "svg"],
            "size": "parameter", "quality": "parameter", "background": "parameter", "complexity": True, "markup": True,
        })
        self.assertEqual(models["gpt-image-2.5-flare"]["output_formats"], ["png", "jpeg", "webp"])
        self.assertFalse(models["gpt-image-2.5-flare"]["complexity"])
        self.upstream.assert_not_called()

    def test_web_catalog_and_requests_distinguish_unavailable_image_options(self):
        with mock.patch("services.protocol.openai_v1_models.account_service.list_accounts", return_value=self.accounts.list_accounts()):
            models = {model["id"]: model["image_options"] for model in self.client.get("/api/image-models").json()["data"]}
        self.assertEqual(models[MODEL], {
            "channel": "web", "output_formats": ["png", "jpeg", "webp"], "size": "prompt", "quality": "prompt",
            "background": "prompt", "complexity": False, "markup": False,
        })
        self.assertEqual(models["codex-gpt-image-2"]["size"], "parameter")
        self.assertEqual(models["codex-gpt-image-2"]["quality"], "parameter")
        base = {"model": MODEL, "prompt": "Draw a cat"}
        for options in ({"output_format": "svg"}, {"output_format": "gif", "frame_count": 2}, {"complexity": "medium"}):
            with self.subTest(options=options):
                response = self.client.post("/v1/images/generations", json={**base, **options})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["error"]["code"], "image_option_requires_openai_api")
                self.assertNotIn("x-image-task-id", response.headers)
        response = self.client.post("/api/image-tasks/edits", data={**base, "client_task_id": "web-markup"}, files={
            "image": ("reference.png", self.png, "image/png"),
            "markup": ("markup.png", transparent_png(), "image/png"),
        })
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("markup", response.text)
        self.upstream.assert_not_called()
        self.backend.stream_conversation.assert_not_called()

    def test_official_image_denial_is_terminal_and_does_not_switch_provider(self):
        self.enterContext(mock.patch.dict(os.environ, {"MEDIA2API_OPENAI_IMAGE_API_KEY": "synthetic-platform-key"}))
        rejected = mock.Mock(status_code=403)
        rejected.json.return_value = {"error": {"code": "permission_denied", "message": "private upstream body"}}
        post = self.enterContext(mock.patch("services.codex_image_service.requests.post", return_value=rejected))
        response = self.client.post("/v1/images/generations", json={"model": MODEL, "prompt": "Draw an icon", "output_format": "svg"})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn("组织验证", response.text)
        self.assertNotIn("private upstream body", response.text)
        details = runtime_call_details(response.headers["x-image-task-id"], "admin", store=self.runtime.store)
        self.assertEqual((details["channel"], details["phase"], details["upstream_status"]), ("openai_images", "rejected", 403))
        post.assert_called_once()
        self.upstream.assert_not_called()

    def test_official_image_edits_send_gif_options_and_reference_in_multipart(self):
        post = self._mock_official_image(self.gif)
        form = self.enterContext(mock.patch("services.codex_image_service.CurlMime")).return_value
        response = self.client.post("/v1/images/edits", data={
            "model": MODEL, "prompt": "Make it move", "output_format": "gif", "frame_count": "2",
        }, files={"image": ("reference.png", self.png, "image/png")})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(post.call_args.args, ("https://api.openai.com/v1/images/edits",))
        self.assertIs(post.call_args.kwargs["multipart"], form)
        form.addpart.assert_any_call(name="image[]", filename="image.png", content_type="image/png", data=self.png)
        form.addpart.assert_any_call(name="frame_count", data=b"2")
        self.upstream.assert_not_called()

    def test_gif_generation_survives_calibration_and_round_trips_by_url_and_base64(self):
        post = self._mock_official_image(self.gif)
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A looping illustration", "size": "64x32",
            "output_format": "gif", "frame_count": 2, "frame_duration_ms": 120,
        })
        self.assertEqual(response.status_code, 200, response.text)
        output = response.json()["data"][0]
        request = post.call_args.kwargs["json"]
        self.assertEqual((request["output_format"], request["size"], request["frame_count"], request["frame_duration_ms"]),
                         ("gif", "64x32", 2, 120))
        self.assertEqual(output["output_format"], "gif")
        self.assertEqual(base64.b64decode(output["b64_json"]), self.gif)
        path = urlsplit(output["url"]).path
        self.assertTrue(path.endswith(".gif"))
        served = self.client.get(path)
        self.assertEqual(served.headers["content-type"], "image/gif")
        with Image.open(BytesIO(served.content)) as image:
            self.assertEqual(image.n_frames, 2)
        self.calibrate.assert_not_called()

    def test_svg_only_generation_and_original_mime_for_preview_and_download(self):
        self._mock_official_image(SVG)
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "An icon", "output_format": "svg", "response_format": "url",
        })
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()["data"][0]
        self.assertNotIn("b64_json", item)
        path = urlsplit(item["url"]).path
        self.assertTrue(path.endswith(".svg"))
        for asset_path in (path, path.replace("/images/", "/api/images/download/", 1),
                           path.replace("/images/", "/image-thumbnails/", 1)):
            asset = self.client.get(asset_path)
            self.assertEqual(asset.status_code, 200, asset.text)
            self.assertEqual(asset.content, SVG)
            self.assertEqual(asset.headers["content-type"], "image/svg+xml")
            self.assertIn("sandbox", asset.headers["content-security-policy"])
        self.calibrate.assert_not_called()

    def test_multipart_gif_reference_is_sent_by_the_durable_image_task(self):
        post = self._mock_official_image(self.gif)
        form = self.enterContext(mock.patch("services.codex_image_service.CurlMime")).return_value
        response = self.client.post("/api/image-tasks/edits", data={
            "client_task_id": "gif-task", "model": MODEL, "prompt": "Make it move",
            "output_format": "gif", "frame_count": "2",
        }, files={"image": ("reference.png", self.png, "image/png")})
        self.assertEqual(response.status_code, 200, response.text)
        deadline = time.monotonic() + 5
        while True:
            tasks = self.client.get("/api/image-tasks", params={"ids": "gif-task"}).json()
            item = tasks["items"][0]
            if item["status"] not in {"queued", "running"} or time.monotonic() > deadline:
                break
            time.sleep(.02)
        self.assertEqual(item["status"], "success", item)
        self.assertEqual(item["data"][0]["output_format"], "gif")
        self.assertEqual(post.call_args.args[0], "https://api.openai.com/v1/images/edits")
        form.addpart.assert_any_call(name="frame_count", data=b"2")
        form.addpart.assert_any_call(name="image[]", filename="image.png", content_type="image/png", data=self.png)

    def test_invalid_combinations_are_rejected_before_upstream_submission(self):
        base = {"model": MODEL, "prompt": "draw", "output_format": "gif"}
        for fields in ({"stream": True}, {"frame_count": 17}, {"frame_duration_ms": 19}, {"size": "63x32"},
                       {"model": "gpt-image-2"}, {"output_format": "svg", "frame_count": 2}, {"output_format": "mp4"}):
            with self.subTest(fields=fields):
                response = self.client.post("/v1/images/generations", json={**base, **fields})
                self.assertEqual(response.status_code, 400, response.text)
        file = ("reference.png", self.png, "image/png")
        for image_format, files in (("svg", {"image": file}), ("gif", {"image": file, "mask": file})):
            response = self.client.post("/v1/images/edits", data={**base, "output_format": image_format}, files=files)
            self.assertEqual(response.status_code, 400, response.text)
        self.upstream.assert_not_called()

    def test_raster_settings_reach_the_image_api_and_keep_the_requested_download_format(self):
        self.png = transparent_png()
        post = self._mock_official_image(self.png)
        self.calibrate.side_effect = lambda raw, *_args: CalibratedImage(raw, {})
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A cutout icon", "background": "transparent",
            "complexity": "medium", "output_format": "webp", "output_compression": 75,
        })
        self.assertEqual(response.status_code, 200, response.text)
        sent = post.call_args.kwargs["json"]
        self.assertEqual((sent["background"], sent["complexity"], sent["output_format"]), ("transparent", "medium", "png"))
        item = response.json()["data"][0]
        asset = self.client.get(urlsplit(item["url"]).path)
        self.assertEqual((item["output_format"], asset.headers["content-type"]), ("webp", "image/webp"))
        self.assertEqual(asset.content, base64.b64decode(item["b64_json"]))
        with Image.open(BytesIO(asset.content)) as image:
            self.assertEqual(image.format, "WEBP")

    def test_invalid_advanced_settings_do_not_submit_upstream(self):
        for options in ({"model": "gpt-image-2", "quality": "max"},
                        {"model": "gpt-image-2.5-flare", "complexity": "low"},
                        {"background": "transparent", "output_format": "jpeg"},
                        {"output_format": "webp", "output_compression": 101},
                        {"output_format": "png", "output_compression": 0}):
            with self.subTest(options=options):
                result = self.client.post("/v1/images/generations", json={"model": MODEL, "prompt": "draw", **options})
                self.assertEqual(result.status_code, 400, result.text)
        self.upstream.assert_not_called()

    def test_multipart_markup_is_sent_as_a_separate_png_overlay(self):
        self._mock_official_image(self.png)
        form = self.enterContext(mock.patch("services.codex_image_service.CurlMime")).return_value
        self.calibrate.side_effect = None
        self.calibrate.return_value = CalibratedImage(self.png, {})
        layer = BytesIO()
        with Image.new("RGBA", (64, 32)) as overlay:
            overlay.putpixel((1, 1), (255, 0, 0, 255))
            overlay.save(layer, format="PNG")
        response = self.client.post("/v1/images/edits", data={
            "model": "gpt-image-2.5-flare", "prompt": "Change the highlighted part",
        }, files={
            "image": ("reference.png", self.png, "image/png"),
            "markup": ("overlay.png", layer.getvalue(), "image/png"),
        })
        self.assertEqual(response.status_code, 200, response.text)
        form.addpart.assert_any_call(name="markup", filename="image.png", content_type="image/png", data=layer.getvalue())
        self.assertNotIn("mask", [call.kwargs["name"] for call in form.addpart.call_args_list])

    def test_responses_uses_image_tool_model_and_gif_settings(self):
        post = self._mock_official_image(self.gif)
        response = self.client.post("/v1/responses", json={
            "model": "gpt-6.2-astra", "input": "Animate a paper boat",
            "tools": [{"type": "image_generation", "model": MODEL, "output_format": "gif", "frame_count": 2}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["output"][0]["output_format"], "gif")
        self.assertEqual(post.call_args.kwargs["json"]["model"], MODEL)
        self.assertEqual(post.call_args.kwargs["json"]["frame_count"], 2)


class ImageOutputParsingTests(unittest.TestCase):
    def test_raster_encoding_preserves_webp_alpha_and_flattens_jpeg_on_white(self):
        output = BytesIO()
        with Image.new("RGBA", (16, 16), (0, 0, 0, 0)) as image:
            image.save(output, format="PNG")
        for image_format in ("jpeg", "webp"):
            with self.subTest(image_format=image_format):
                data, dimensions = encode_raster_output(output.getvalue(), image_format, 90)
                self.assertEqual(dimensions, (16, 16))
                with Image.open(BytesIO(data)) as image:
                    self.assertEqual(image.format, image_format.upper())
                    if image_format == "jpeg":
                        self.assertEqual(image.getpixel((0, 0)), (255, 255, 255))
                    else:
                        self.assertEqual(image.getchannel("A").getextrema(), (0, 0))

    def test_active_svg_and_mismatched_gif_bytes_are_rejected(self):
        images = (
            ("svg", SVG.replace(b"<rect", b"<script /><rect")),
            ("svg", SVG.replace(b"<rect", b'<use href="https://example.test/a.svg#x"/><rect')),
            ("svg", SVG.replace(b"<rect", b'<style>rect { fill: url(https://example.test/x); }</style><rect')),
            ("svg", b'<?xml-stylesheet href="https://example.test/a.css"?>' + SVG),
            ("gif", fixtures()[0]),
        )
        for output_format, data in images:
            with self.subTest(output_format=output_format, data=data):
                with self.assertRaises(CodexImageError) as error:
                    parse_codex_image_response({"data": [{"b64_json": base64.b64encode(data).decode()}]},
                                               output_format=output_format)
                self.assertEqual(error.exception.code, "invalid_upstream_image")

    def test_remote_upload_infers_the_original_mime_type(self):
        for client_type, suffix, mime in ((S3ImageClient, "svg", "image/svg+xml"), (WebDAVClient, "gif", "image/gif")):
            with self.subTest(client_type=client_type):
                client = object.__new__(client_type)
                client._request = mock.Mock(return_value=mock.Mock(status_code=200))
                client.remote_url = mock.Mock(return_value="https://storage.example.test/image")
                if client_type is WebDAVClient:
                    client.ensure_dirs = mock.Mock()
                client.put(f"picture.{suffix}", b"bytes")
                headers = client._request.call_args.kwargs
                self.assertEqual((headers.get("headers") or headers["extra_headers"])["Content-Type"], mime)
