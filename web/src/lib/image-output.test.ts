import assert from "node:assert/strict";
import test from "node:test";

import { DEFAULT_GIF_DRAFT, gifFrameSize, imageFormatFromSource, imageOutputFormats, parseGifTiming } from "./image-output";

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

test("按模型能力展示格式，按实际图片 URL 识别文件类型", () => {
  assert.deepEqual(imageOutputFormats("gpt-image-2.6-flare"), ["png", "jpeg", "webp", "gif", "svg"]);
  assert.deepEqual(imageOutputFormats("gpt-image-2.5-sunburst"), ["png", "jpeg", "webp"]);
  assert.deepEqual(imageOutputFormats("gpt-image-2"), ["png", "jpeg", "webp"]);
  assert.deepEqual(imageOutputFormats("Web/grok-imagine-image-2.0"), ["png"]);
  assert.equal(imageFormatFromSource("data:image/SVG+XML;base64,test"), "svg");
  assert.equal(imageFormatFromSource("https://store.test/result.jpg?asset=png"), "jpeg");
  assert.equal(imageFormatFromSource("/images/result.webp"), "webp");
});
