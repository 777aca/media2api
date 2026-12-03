# 生图模型参数与输出格式

在绘图工作台打开「图像设置」，按所选模型配置质量、尺寸与输出格式。

| 模型 | 质量 `quality` | 格式 `output_format` | 其他设置 |
| --- | --- | --- | --- |
| GPT Image 2、Codex GPT Image 2 | `auto`、`low`、`medium`、`high` | PNG、JPEG、WebP | 网页生图的尺寸和质量用提示词表达。 |
| GPT Image 2.5 Flare、Sunburst | 另支持 `xhigh`、`max` | PNG、JPEG、WebP | 显式背景、编辑标注层。 |
| GPT Image 2.6 Flare、Sunburst | 另支持 `xhigh`、`max` | PNG、JPEG、WebP、GIF、SVG | 显式背景、复杂度、编辑标注层、GIF 帧参数。 |
| Grok Web Imagine | `auto` | 上游原图 | 工作台提供实际透传的宽高比。Lite 由上游决定比例。 |

`POST /v1/images/generations` 接收 JSON，`POST /v1/images/edits` 接收 JSON 或 multipart。本项目每次生成一个文件。`POST /v1/responses` 的 `image_generation` 工具也可以通过工具内的 `model`、`size`、`quality` 和输出参数选择生图配置。

## 静态图

- PNG 是默认格式。JPEG 和 WebP 的 `output_compression` 为 0–100 的整数，默认 100。项目在生成和可选的分辨率校准完成后编码 JPEG 或 WebP。WebP 保留透明通道，JPEG 使用白底。
- GPT Image 2.5 和 2.6 的 `background` 支持 `auto`、`opaque`、`transparent`。显式透明背景使用 PNG 或 WebP。GPT Image 2 的官方透明背景属于预览能力，项目现有网页通道的工作台不提供该选项。
- GPT Image 2.6 的 `complexity` 支持 `low`、`medium`、`high`，上游默认高。它控制生成前的规划程度，图片细节仍由 `quality` 控制。
- GPT Image 2.5 和 2.6 在 `/v1/images/edits` 支持 `markup`。它是一张与首张参考图方向校正后同尺寸、含透明像素的 PNG。可以用 multipart 文件或 JSON `image_url` 引用提交。首张参考图和标注层分别最多 16,777,216 像素，不能同时使用 `mask`。
- 选用显式背景、复杂度或标注层时，项目使用 Codex 独立图片接口。现代 GPT Image 模型的参考图处理沿用模型默认设置。

## 动图和矢量图

工作台切换到 GIF 后可使用自动帧尺寸或输入单帧宽高，同时设置帧数和每帧时长。复用配置和重新生成会带上原来的参数。

| GIF 参数 | 可选值 | 默认 |
| --- | --- | --- |
| `size` | `auto` 或 `WIDTHxHEIGHT`，宽高须为 16 的正整数倍。模型限制单帧像素和总像素。 | `auto` |
| `frame_count` | 2–16 帧 | 9 帧 |
| `frame_duration_ms` | 20–2000 毫秒，上游按 10 毫秒取整 | 200 毫秒 |

GIF 支持文生图或用静态参考图生成，图生图时不能使用 `mask`。SVG 支持文生图。在 Images API 请求 GIF 或 SVG 时请关闭 `stream`。以下请求生成一段 8 帧动图。

```json
{
  "model": "gpt-image-2.6-flare",
  "prompt": "一只纸船在水面轻轻摇晃，首尾衔接成循环",
  "output_format": "gif",
  "frame_count": 8,
  "frame_duration_ms": 120,
  "size": "auto"
}
```

GIF、SVG 使用 Codex 独立图片接口，权限由上游判定。原始动画帧和矢量内容会保存在结果中。JPEG、WebP、GIF 和 SVG 在 Images API 中通过 `data[].output_format` 标识，URL 返回相应扩展名和 MIME 类型。

[OpenAI 图片生成指南](https://developers.openai.com/api/docs/guides/image-generation) · [OpenAI 模型参数说明](https://developers.openai.com/api/docs/guides/image-prompting) · [xAI 官方模型与参数更新](https://docs.x.ai/developers/release-notes)
