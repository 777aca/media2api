from __future__ import annotations

import base64
from io import BytesIO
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
from services.image_calibration import CalibratedImage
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
        backend = mock.Mock(base_url="https://chatgpt.example.test", access_token="synthetic", account={})
        self.enterContext(mock.patch.object(conversation, "OpenAIBackendAPI", return_value=backend))
        self.enterContext(mock.patch("services.codex_image_service.codex_headers", return_value={}))
        self.upstream = backend.session.post
        self.png, self.gif = fixtures()
        def generate(_url, *, json, **_kwargs):
            response = mock.Mock(status_code=200)
            data = {"gif": self.gif, "svg": SVG, "png": self.png}[json["output_format"]]
            response.json.return_value = {"data": [{"b64_json": base64.b64encode(data).decode()}]}
            return response

        self.upstream.side_effect = generate
        runtime = GenerationRuntime(path, account_pool=accounts)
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

    def test_gif_generation_survives_calibration_and_round_trips_by_url_and_base64(self):
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A looping illustration", "size": "64x32",
            "output_format": "gif", "frame_count": 2, "frame_duration_ms": 120,
        })
        self.assertEqual(response.status_code, 200, response.text)
        output = response.json()["data"][0]
        request = self.upstream.call_args.kwargs["json"]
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
        self.assertTrue(self.upstream.call_args.args[0].endswith("/codex/images/edits"))
        payload = self.upstream.call_args.kwargs["json"]
        self.assertEqual(payload["frame_count"], 2)
        self.assertEqual(payload["images"][0]["image_url"], "data:image/png;base64," + base64.b64encode(self.png).decode())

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
        self.calibrate.side_effect = None
        self.calibrate.return_value = CalibratedImage(self.png, {})
        response = self.client.post("/v1/images/generations", json={
            "model": MODEL, "prompt": "A cutout icon", "background": "transparent",
            "complexity": "medium", "output_format": "webp", "output_compression": 75,
        })
        self.assertEqual(response.status_code, 200, response.text)
        sent = self.upstream.call_args.kwargs["json"]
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
        sent = self.upstream.call_args.kwargs["json"]
        self.assertEqual(sent["markup"]["image_url"], "data:image/png;base64," + base64.b64encode(layer.getvalue()).decode())
        self.assertNotIn("mask", sent)

    def test_responses_uses_image_tool_model_and_gif_settings(self):
        response = self.client.post("/v1/responses", json={
            "model": "gpt-6.2-astra", "input": "Animate a paper boat",
            "tools": [{"type": "image_generation", "model": MODEL, "output_format": "gif", "frame_count": 2}],
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["output"][0]["output_format"], "gif")
        self.assertEqual(self.upstream.call_args.kwargs["json"]["model"], MODEL)
        self.assertEqual(self.upstream.call_args.kwargs["json"]["frame_count"], 2)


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
