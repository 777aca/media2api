import { describe, it } from "node:test";
import assert from "node:assert/strict";
import { createImageTaskBatch, parseImageQuota } from "./generation-runtime";
import { request } from "./request";

describe("生图运行数据", () => {
  it("拒绝批量任务，不拆分成多个请求", async () => {
    for (const ids of [[], ["one", "two"]]) {
      await assert.rejects(createImageTaskBatch(ids, [], "draw", "gpt-image-2", "auto", "auto"), /仅支持生成 1 张图片/);
    }
  });
  it("明确区分不限额和剩余零张", () => {
    const unlimited = parseImageQuota({ image_quota_used: 7, image_quota_reserved: 2, image_quota_limit: null, image_quota_remaining: null });
    const exhausted = parseImageQuota({ image_quota_used: 7, image_quota_reserved: 2, image_quota_limit: 9, image_quota_remaining: 0 });
    assert.equal(unlimited.image_quota_remaining, null);
    assert.equal(exhausted.image_quota_remaining, 0);
    assert.throws(() => parseImageQuota({}));
    assert.throws(() => parseImageQuota({ image_quota_used: "7", image_quota_reserved: 0, image_quota_limit: null, image_quota_remaining: null }));
  });
  it("在 GIF 文生图和图生图中都传递单帧尺寸、帧数和时长", async () => {
    const originalAdapter = request.defaults.adapter;
    const received: unknown[] = [];
    request.defaults.adapter = async (config) => {
      received.push(config.data);
      return { data: { items: [] }, status: 200, statusText: "OK", headers: {}, config };
    };
    try {
      const options = { outputFormat: "gif", gifTiming: { frameCount: 8, frameDurationMs: 120 } } as const;
      await createImageTaskBatch(["generate"], [], "draw", "gpt-image-2.6-flare", "640x480", "auto", options);
      await createImageTaskBatch(["edit"], [new File(["sample"], "reference.png", { type: "image/png" })],
        "edit", "gpt-image-2.6-flare", "640x480", "auto", options);
      await createImageTaskBatch(["webp"], [], "draw", "gpt-image-2.6-flare", "auto", "auto", {
        ...options, outputFormat: "webp", outputCompression: 0, background: "transparent", complexity: "low",
      });
      const [json, form, raster] = received;
      assert.ok(typeof json === "string");
      assert.deepEqual(JSON.parse(json), {
        client_task_id: "batch:generate", client_task_ids: ["generate"], prompt: "draw",
        model: "gpt-image-2.6-flare", size: "640x480", quality: "auto",
        output_format: "gif", frame_count: 8, frame_duration_ms: 120,
      });
      assert.ok(form instanceof FormData);
      assert.deepEqual(["size", "output_format", "frame_count", "frame_duration_ms"].map((key) => form.get(key)), ["640x480", "gif", "8", "120"]);
      assert.ok(typeof raster === "string");
      const rasterFields = JSON.parse(raster);
      assert.equal(rasterFields.output_compression, 0);
      assert.equal(rasterFields.background, "transparent");
      assert.equal(rasterFields.complexity, "low");
      assert.equal(rasterFields.frame_count, undefined);
    } finally {
      request.defaults.adapter = originalAdapter;
    }
  });
});
