# 生图模型参数与输出格式

绘图工作台的「图像设置」显示所选模型的实际请求通道，并按通道提供参数。`GET /api/image-models` 在每个模型的 `image_options` 中返回通道、可选格式，以及尺寸、质量、背景、复杂度和标注层的支持情况。

## ChatGPT 网页和官方 API 的能力

| 能力 | ChatGPT 网页产品 | 本项目的 ChatGPT 网页对话 | 本项目的官方 Images API 通道 |
| --- | --- | --- | --- |
| 静态图与输出格式 | 提示词生图、下载结果 | PNG、JPEG、WebP。项目编码 JPEG 和 WebP | PNG、JPEG、WebP。项目编码 JPEG 和 WebP |
| 尺寸和宽高比 | 可选宽高比，也可在提示词中描述。编辑时可调整比例 | `size` 作为目标尺寸写入提示词，可搭配项目的分辨率校准 | `size` 原样传给上游，可以使用自定义像素尺寸 |
| 质量 | 通过提示词描述细节，部分套餐可选带思考的生图 | `quality` 档位写入提示词 | 2.5、2.6 的 Flare 和 Sunburst 原样传递 `auto`、`low`、`medium`、`high`、`xhigh`、`max` |
| 透明背景 | 可以在提示词中提出 | 2.5、2.6 写入提示词。结果须含透明像素 | 2.5、2.6 使用 `background` 参数，透明背景需 PNG 或 WebP |
| GIF | 可在对话中生成，也可将静态图做成动图。播放器可调速 | 暂未接入 GIF | 2.6 支持文生图和静态参考图，提供帧尺寸、帧数和每帧时长 |
| SVG | OpenAI 将原生 SVG 导出列为 API 能力 | 不支持 | 2.6 仅支持文生图 |
| 复杂度 | 官方网页帮助未列出 `complexity` 档位 | 不支持 | 2.6 支持 `low`、`medium`、`high` |
| 局部编辑与标注 | 在图片编辑器中添加局部评论 | 支持参考图和静态 `mask`，通过参考图透明度传达区域 | 2.5、2.6 支持 `mask` 或 `markup`。通过 `/v1/images/edits` 提交 |

网页 GIF 调速是对作品的交互操作。OpenAI 公开的 `size`、`frame_count`、`frame_duration_ms` 是 Images API 的请求字段。 [ChatGPT 图片帮助](https://help.openai.com/en/articles/11084440-images-in-chatgpt) · [Images 2.6 发布说明](https://openai.com/index/introducing-images-2-6/) · [OpenAI 图片生成指南](https://developers.openai.com/api/docs/guides/image-generation)

GPT Image 2 和 Codex GPT Image 2 的兼容入口提供 `auto`、`low`、`medium`、`high` 及静态输出。Codex GPT Image 2 的尺寸和质量随 Codex 生图工具参数提交。Grok Web Imagine 保留上游原图，工作台只提供实际透传的宽高比。Grok Lite 由上游决定比例。

`POST /v1/images/generations` 接收 JSON，`POST /v1/images/edits` 接收 JSON 或 multipart。本项目每次生成一个文件。`POST /v1/responses` 的 `image_generation` 工具也可以通过工具内的 `model`、`size`、`quality` 和输出参数选择生图配置。

## 静态图

- PNG 是默认格式。JPEG 和 WebP 的 `output_compression` 为 0–100 的整数，默认 100。项目在生成和可选的分辨率校准完成后编码 JPEG 或 WebP。WebP 保留透明通道，JPEG 使用白底。
- GPT Image 2.5 和 2.6 的 `background` 支持 `auto`、`opaque`、`transparent`。显式透明背景使用 PNG 或 WebP。GPT Image 2 的官方透明背景属于预览能力，项目现有网页通道的工作台不提供该选项。
- GPT Image 2.6 的 `complexity` 支持 `low`、`medium`、`high`，上游默认高。它控制生成前的规划程度，图片细节仍由 `quality` 控制。
- GPT Image 2.5 和 2.6 在 `/v1/images/edits` 支持 `markup`。它是一张与首张参考图方向校正后同尺寸、含透明像素的 PNG。可以用 multipart 文件或 JSON `image_url` 引用提交。首张参考图和标注层分别最多 16,777,216 像素，不能同时使用 `mask`。
- 官方 API 的静态尺寸支持 `auto` 或 `WIDTHxHEIGHT`。宽高须是 16 的正整数倍，长边最多 3840 像素，长短边之比最多 3:1，总像素须在 655,360 至 8,294,400 之间。GPT Image 2.5 超过 2560×1440 的尺寸属于实验性范围。 [OpenAI 尺寸和质量说明](https://developers.openai.com/api/docs/guides/image-generation#size-and-quality-options)

## 动图和矢量图

官方 Images API 通道下，选用 2.6 Flare 或 Sunburst 后可切换到 GIF，并设置自动帧尺寸或单帧宽高、帧数和每帧时长。同一通道下复用配置和重新生成时保留这些参数。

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

动图和矢量图按上游原样保存。JPEG、WebP、GIF 和 SVG 在本项目的 Images API 中通过 `data[].output_format` 标识，URL 返回相应扩展名和 MIME 类型。

## 官方 OpenAI Images API

设置服务端环境变量 `MEDIA2API_OPENAI_IMAGE_API_KEY` 后，GPT Image 2.5 和 2.6 的 Flare、Sunburst 请求会使用官方 `api.openai.com/v1/images` 接口，并由 API 项目计费。工作台可以直接选择这四个型号，即使账号池为空。

未配置官方 API 时，新请求传入 GIF、SVG、`complexity` 或 `markup` 会在入队前返回 HTTP 400 和 `image_option_requires_openai_api`。存量任务沿用提交时记录的通道。官方入口需要 API 项目的型号和格式权限，部分项目需要完成组织验证。 [OpenAI 组织验证说明](https://developers.openai.com/api/docs/guides/image-generation#choosing-the-right-api)

[OpenAI 图片生成指南](https://developers.openai.com/api/docs/guides/image-generation) · [OpenAI 模型参数说明](https://developers.openai.com/api/docs/guides/image-prompting) · [xAI 官方模型与参数更新](https://docs.x.ai/developers/release-notes)
