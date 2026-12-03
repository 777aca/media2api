# GIF 和 SVG 图片输出

在绘图工作台选择 `gpt-image-2.6-flare` 或 `gpt-image-2.6-sunburst`，打开图像设置即可切换 PNG、GIF、SVG。

| `output_format` | 请求方式 | 说明 |
| --- | --- | --- |
| `png` | 文生图、图生图 | 省略时使用此默认值。 |
| `gif` | 文生图、图生图 | 可选 `frame_count`（2–16）和 `frame_duration_ms`（20–2000 毫秒）。省略时采用上游默认值。参考图可使用静态图片。 |
| `svg` | 文生图 | 返回静态矢量文件。 |

`POST /v1/images/generations` 接收 JSON，`POST /v1/images/edits` 接收 JSON 或 multipart。GIF 和 SVG 每次生成一个文件，请关闭 `stream`。GIF 编辑请求只需提供参考图和描述，`mask` 仅适用于 PNG 编辑。

GIF 请求建议使用 `size: "auto"`。指定时，`size` 表示单帧宽高，须为 16 的正整数倍。上游另外限制单帧尺寸和所有帧的总像素数。下例请求生成一段 8 帧动图。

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

请求 GIF 或 SVG 时，项目使用账号池中具备相应权限的账号调用 Codex 独立图片接口。权限由上游判定。结果保留原文件字节，并通过 `data[].output_format` 标识格式。使用 URL 下载时会返回对应文件扩展名和 MIME 类型。开启分辨率校准时，GIF 和 SVG 仍会保留动画帧和矢量内容。

[OpenAI 图片输出文档](https://developers.openai.com/api/docs/guides/image-generation#output-format)
