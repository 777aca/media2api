import assert from "node:assert/strict";
import test from "node:test";

import { DEFAULT_GIF_DRAFT, gifFrameSize, imageCapabilities, imageFormatFromSource, parseGifTiming } from "./image-output";

test("读取 GIF 默认值和自定义尺寸，拒绝超范围或非整数帧参数", () => {
  assert.equal(gifFrameSize(DEFAULT_GIF_DRAFT), "auto");
  assert.deepEqual(parseGifTiming(DEFAULT_GIF_DRAFT), { frameCount: 9, frameDurationMs: 200 });
  const custom = { ...DEFAULT_GIF_DRAFT, sizeMode: "custom", width: "640", height: "480", frameCount: "16", frameDurationMs: "20" } as const;
  assert.equal(gifFrameSize(custom), "640x480");
  assert.deepEqual(parseGifTiming(custom), { frameCount: 16, frameDurationMs: 20 });
  assert.deepEqual(parseGifTiming({ frameCount: 2, frameDurationMs: 2000 }), { frameCount: 2, frameDurationMs: 2000 });
  for (const draft of [{ ...custom, frameCount: "17" }, { ...custom, frameDurationMs: "19" }, { ...custom, frameCount: "2.5" }]) {
    assert.equal(parseGifTiming(draft), undefined);
  }
});

test("同一模型按当前通道使用设置，缺少通道能力时保留网页选项", () => {
  const official = { channel: "openai_images", output_formats: ["png", "jpeg", "webp", "gif", "svg"], background: "parameter", complexity: true };
  const web = { channel: "web", output_formats: ["png", "jpeg", "webp"], background: "prompt", complexity: false };
  assert.deepEqual(imageCapabilities("gpt-image-2.6-flare", official), official);
  assert.deepEqual(imageCapabilities("gpt-image-2.6-flare", web), web);
  assert.deepEqual(imageCapabilities("gpt-image-2.6-flare"), web);
  assert.deepEqual(imageCapabilities("gpt-image-2.6-flare", { channel: "unknown" }), web);
  assert.deepEqual(imageCapabilities("gpt-image-2").output_formats, ["png", "jpeg", "webp"]);
  assert.deepEqual(imageCapabilities("Web/grok-imagine-image-2.0").output_formats, []);
});

test("按实际图片 URL 识别文件类型", () => {
  assert.equal(imageFormatFromSource("data:image/SVG+XML;base64,test"), "svg");
  assert.equal(imageFormatFromSource("https://store.test/result.jpg?asset=png"), "jpeg");
  assert.equal(imageFormatFromSource("/images/result.webp"), "webp");
});
