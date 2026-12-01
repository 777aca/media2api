from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from services.config import config
from services.image_calibration import calibrate_image, calibration_mode
from services.image_resolution import DEFAULT_CALIBRATION, ImageSizeError, calibration_settings, validate_image_size
from test.legacy_image_task_fixture import ImageTaskService
from services.protocol import conversation
from utils.image_tokens import count_image_output_items_tokens


def png(size=(512, 512), mode="RGBA") -> bytes:
    stream = io.BytesIO()
    Image.new(mode, size, (45, 90, 150, 127) if mode == "RGBA" else (45, 90, 150)).save(stream, format="PNG")
    return stream.getvalue()


class ImageResolutionTests(unittest.TestCase):
    def test_official_sizes_and_boundaries(self):
        for size in [None, "auto", "1024x640", "2560x1440", "2048x1152", "3840x2160", "2160x3840", "2880x2880", "1536x512"]:
            with self.subTest(size=size):
                self.assertEqual(validate_image_size(size), size)
        self.assertEqual(validate_image_size(" 2048X2048 "), "2048x2048")

    def test_invalid_sizes_fail_before_any_account_selection(self):
        for size in [True, 2048, "NaNx1024", "1365x1024", "3840x3840", "3856x1024", "1024x512", "3072x768", "0x1024", "1024x1024 trailing"]:
            with self.subTest(size=size), mock.patch.object(conversation.account_service, "get_available_access_token") as account:
                with self.assertRaises(ImageSizeError):
                    conversation.ConversationRequest(size=size)
                account.assert_not_called()

    def test_threshold_and_rotated_sizes(self):
        self.assertEqual(calibration_mode((2559, 1440), (3840, 2160)), "super_resolution")
        self.assertEqual(calibration_mode((2560, 1440), (3840, 2160)), "resize")
        self.assertEqual(calibration_mode((2160, 3840), (3840, 2160)), "none")
        self.assertEqual(calibration_mode((512, 512), None), "none")

    def test_settings_are_validated(self):
        self.assertEqual(calibration_settings(None), DEFAULT_CALIBRATION)
        for fields in [{"enabled": "yes"}, {"timeout_secs": 0}, {"timeout_secs": True}, {"timeout_secs": 601}]:
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                calibration_settings(fields)


class ImageCalibrationTests(unittest.TestCase):
    def setUp(self):
        self.settings = {**DEFAULT_CALIBRATION, "enabled": True}

    def test_disabled_auto_and_already_large_preserve_bytes(self):
        source = png()
        with mock.patch("services.image_calibration.super_resolve") as upscale:
            for size, enabled in [("2048x2048", False), ("auto", True), (None, True), ("256x256", True)]:
                result = calibrate_image(source, size, {**self.settings, "enabled": enabled})
                self.assertEqual(result.data, source)
                self.assertEqual(result.metadata["processing"], "none")
            upscale.assert_not_called()

    def test_resize_preserves_aspect_and_alpha(self):
        result = calibrate_image(png((1024, 768)), "1536x864", self.settings)
        with Image.open(io.BytesIO(result.data)) as image:
            self.assertEqual(image.size, (1152, 864))
            self.assertEqual(image.getchannel("A").getextrema(), (127, 127))
        self.assertEqual(result.metadata["processing"], "resize")
        self.assertEqual(result.metadata["source_size"], "1024x768")

    def test_super_resolution_uses_target_size_and_keeps_alpha(self):
        with mock.patch("services.image_calibration.super_resolve", return_value=png((1152, 1152), "RGB")) as upscale:
            result = calibrate_image(png(), "2048x1152", self.settings)
        self.assertEqual(upscale.call_args.kwargs["target_size"], (2048, 1152))
        self.assertEqual(result.metadata["actual_size"], "1152x1152")
        self.assertEqual(result.metadata["processing"], "super_resolution")
        with Image.open(io.BytesIO(result.data)) as image:
            self.assertEqual(image.getchannel("A").getextrema(), (127, 127))

    def test_fal_errors_and_invalid_outputs_fall_back(self):
        source = png()
        for exception in [TimeoutError(), ConnectionError(), ValueError()]:
            with self.subTest(error=type(exception)), mock.patch("services.image_calibration.super_resolve", side_effect=exception):
                result = calibrate_image(source, "2048x2048", self.settings)
                self.assertEqual(result.data, source)
                self.assertEqual(result.metadata["processing_status"], "fallback")
        for invalid in [b"not an image", png((32, 32))]:
            with mock.patch("services.image_calibration.super_resolve", return_value=invalid):
                self.assertEqual(calibrate_image(source, "2048x2048", self.settings).data, source)

    def test_format_multi_image_url_base64_and_usage_are_consistent(self):
        source = png((1024, 768))
        raw_items = [{"b64_json": base64.b64encode(source).decode()}] * 2
        stored = []
        def save(data, _base):
            stored.append(data)
            return f"http://test/images/{len(stored)}.png"
        with mock.patch.object(config, "get_image_calibration_settings", return_value=self.settings), mock.patch.object(conversation, "save_image_bytes", side_effect=save):
            outputs = conversation.format_image_result(raw_items, "synthetic", "b64_json", requested_size="1536x864")["data"]
            url_outputs = conversation.format_image_result(raw_items, "synthetic", "url", requested_size="1536x864")["data"]
        self.assertEqual(len(outputs), 2)
        for index, item in enumerate(outputs):
            self.assertEqual(base64.b64decode(item["b64_json"]), stored[index])
            self.assertEqual(item["actual_size"], "1152x864")
        self.assertNotIn("b64_json", url_outputs[0])
        expected = count_image_output_items_tokens(raw_items, "1536x864")
        self.assertEqual(count_image_output_items_tokens(outputs, "1536x864"), expected)
        self.assertEqual(count_image_output_items_tokens(url_outputs, "1536x864"), expected)
        from services.protocol.openai_v1_response import image_output_items
        self.assertEqual(image_output_items("synthetic", outputs)[0]["processing"], "resize")

    def test_task_rejects_invalid_size_before_start(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ImageTaskService(path=Path(directory) / "tasks.json")
            with mock.patch.object(service, "_run_task") as run:
                with self.assertRaises(ImageSizeError):
                    service.submit_generation({"id": "test", "role": "admin"}, client_task_id="invalid", prompt="synthetic", model="gpt-image-2", size="1365x1024", base_url="http://test")
                run.assert_not_called()

    def test_recovered_task_uses_original_target_and_persists_metadata(self):
        with tempfile.TemporaryDirectory() as directory:
            service = ImageTaskService(Path(directory) / "tasks.json")
            key = "test:recovered"
            service._tasks[key] = {"id": "recovered", "owner_id": "test", "pool_account_id": "pool-original", "size": "1536x864", "quality": "auto", "status": "running"}
            backend = mock.Mock()
            backend._poll_image_results.return_value = (["synthetic-file"], [])
            backend.resolve_conversation_image_urls.return_value = ["http://test/image"]
            backend.download_image_bytes.return_value = [png((1024, 768))]
            with mock.patch("services.openai_backend_api.OpenAIBackendAPI", return_value=backend) as create_backend, mock.patch("test.legacy_image_task_fixture.account_service.list_accounts", return_value=[{"pool_account_id": "pool-original", "access_token": "test-token"}]), mock.patch.object(config, "get_image_calibration_settings", return_value=self.settings), mock.patch.object(conversation, "save_image_bytes", return_value="http://test/saved"), mock.patch.object(service, "_log_call"):
                service._run_resume_poll(key, "synthetic-conversation", 30, {"id": "test", "role": "admin"}, "generate", "gpt-image-2")
            create_backend.assert_called_once_with(access_token="test-token")
            output = service._tasks[key]
            self.assertEqual(output["status"], "success", output.get("error"))
            self.assertEqual(output["data"][0]["actual_size"], "1152x864")
            self.assertEqual(output["data"][0]["requested_size"], "1536x864")
            reloaded = ImageTaskService(service.path)
            self.assertEqual(reloaded._tasks[key]["data"][0]["processing"], "resize")
            backend.stream_conversation.assert_not_called()

    def test_config_save_and_failed_save_preserve_existing_settings(self):
        previous = config.data
        self.addCleanup(setattr, config, "data", previous)
        config.data = dict(previous)
        with mock.patch.object(config, "_save"):
            result = config.update({"image_calibration": self.settings})
        self.assertEqual(calibration_settings(result["image_calibration"]), self.settings)
        with mock.patch.object(config, "_save", side_effect=OSError("test")):
            with self.assertRaises(OSError):
                config.update({"image_calibration": DEFAULT_CALIBRATION})
        self.assertEqual(config.get_image_calibration_settings(), self.settings)


class ImageCalibrationAPITests(unittest.TestCase):
    def test_legacy_worker_requires_reenabling_while_fal_settings_are_preserved(self):
        from api.system import create_router

        app = FastAPI()
        app.include_router(create_router("test"))
        client = TestClient(app, headers={"Authorization": f"Bearer {config.auth_key}"})
        legacy = {"enabled": True, "timeout_secs": 180, "worker_url": "http://worker:3310", "fal_api_key": "test-saved-key"}
        for provider, enabled in (({}, False), ({"provider": "worker"}, False), ({"provider": "fal"}, True)):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as directory,
                mock.patch.object(config, "path", Path(directory) / "config.json"),
                mock.patch.object(config, "data", {**config.data, "image_calibration": {**legacy, **provider}}),
            ):
                public = client.get("/api/settings").json()["config"]["image_calibration"]
                self.assertEqual(public, {"enabled": enabled, "timeout_secs": 180, "fal_key_source": "settings"})
                source = png()
                if not enabled:
                    with mock.patch("services.fal_esrgan.upscale") as upscale:
                        result = calibrate_image(source, "2048x2048", config.get_image_calibration_settings())
                        self.assertEqual(result.data, source)
                        upscale.assert_not_called()
                saved = client.post("/api/settings", json={"image_calibration": {"enabled": True}})
                self.assertEqual(saved.status_code, 200)
                self.assertEqual(config._load()["image_calibration"], {
                    "enabled": True, "timeout_secs": 180, "fal_api_key": "test-saved-key",
                })

    def test_fal_key_is_write_only_and_can_be_rotated_or_cleared(self):
        from api.system import create_router

        app = FastAPI()
        app.include_router(create_router("test"))
        client = TestClient(app)
        settings = DEFAULT_CALIBRATION
        save_url = "/api/settings"
        check_url = "/api/image-calibration/test"
        submitted = {"image_calibration": {**settings, "fal_api_key": "test-id:test-secret"}}
        self.assertEqual(client.post(save_url, json=submitted).status_code, 401)
        self.assertEqual(client.post(check_url).status_code, 401)

        headers = {"Authorization": f"Bearer {config.auth_key}"}
        with (
            tempfile.TemporaryDirectory() as directory,
            mock.patch.object(config, "path", Path(directory) / "config.json"),
            mock.patch.object(config, "data", {**config.data, "image_calibration": settings}),
            mock.patch.dict(os.environ, {"FAL_KEY": "test-id:environment"}),
        ):
            unsaved = client.post(check_url, json=submitted["image_calibration"], headers=headers)
            self.assertFalse(unsaved.json()["ok"])
            saved = client.post(save_url, json=submitted, headers=headers)
            self.assertEqual(saved.status_code, 200)
            public = client.get(save_url, headers=headers)
            for response in (saved, public):
                calibration = response.json()["config"]["image_calibration"]
                self.assertEqual(calibration["fal_key_source"], "settings")
                self.assertNotIn("fal_api_key", calibration)
                self.assertNotIn("test-id:test-secret", response.text)
            checked = client.post(check_url, headers=headers)
            self.assertTrue(checked.json()["ok"])
            self.assertNotIn("test-id:test-secret", checked.text)

            for field in ({"timeout_secs": 180}, {"fal_api_key": "  "}):
                self.assertEqual(client.post(save_url, json={"image_calibration": field}, headers=headers).status_code, 200)
                self.assertEqual(config.get_image_calibration_settings()["fal_api_key"], "test-id:test-secret")
            malformed = client.post(save_url, json={"image_calibration": {"fal_api_key": "bad\nsecond"}}, headers=headers)
            self.assertEqual(malformed.status_code, 400)
            self.assertNotIn("second", malformed.text)
            self.assertEqual(config.get_image_calibration_settings()["fal_api_key"], "test-id:test-secret")

            rotated = client.post(save_url, json={"image_calibration": {"fal_api_key": "test-id:rotated"}}, headers=headers)
            self.assertEqual(rotated.status_code, 200)
            self.assertEqual(config._load()["image_calibration"]["fal_api_key"], "test-id:rotated")
            cleared = client.post(save_url, json={"image_calibration": {"fal_api_key": None}}, headers=headers)
            self.assertEqual(cleared.status_code, 200)
            self.assertIsNone(cleared.json()["config"]["image_calibration"]["fal_key_source"])
            self.assertNotIn("fal_api_key", config._load()["image_calibration"])
            self.assertFalse(client.post(check_url, json=settings, headers=headers).json()["ok"])

    def test_invalid_generation_size_returns_400_without_upstream(self):
        from api.ai import create_router
        app = FastAPI()
        app.include_router(create_router())
        with mock.patch("api.ai.require_identity", return_value={"id": "test", "role": "admin"}), mock.patch("api.ai.check_request"), mock.patch.object(conversation.account_service, "get_available_access_token") as account:
            client = TestClient(app)
            for streaming in [False, True]:
                response = client.post("/v1/images/generations", json={"prompt": "test", "size": "1365x1024", "stream": streaming})
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(response.json()["error"]["param"], "size")
            account.assert_not_called()
