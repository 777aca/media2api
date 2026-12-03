# 图片尺寸与分辨率校准

网页生图、编辑、Images API、图片流式最终结果和任务续轮询共用结果校准。默认关闭，管理员在「系统设置 → 高级设置 → 图片生成与调度」启用「图片分辨率校准」并保存后生效。校准仅处理新生成的结果，AI 超分由 fal.ai Real-ESRGAN 提供。

「图片生成与调度 → 生图调度」中的「等待上游出图」对应 `image_poll_timeout_secs`，默认 120 秒，用于 ChatGPT 生图响应和常规结果轮询。「图片存储」中的「图片访问地址」对应 `base_url`，留空时默认使用请求地址生成图片链接。

`gpt-image-2` 的网页通道使用固定上游模型 `gpt-5-5`。生图任务拿到图片标识后直接尝试读取结果，生成的 ChatGPT 会话由上游正常保留。旧版的上游模型、默认思考强度、图片二次确认和会话隐藏字段在读取时忽略，下次保存设置时从配置文件清理。

## 尺寸规则

GPT Image 静态图的宽高为 16 的正整数倍，单边不超过 3840，长短边比不超过 3，总像素在 655,360～8,294,400。GPT Image 2 和 2.5 中，总像素超过 3,686,400 属于实验性尺寸。已发布的 2.6 Flare 和 Sunburst 采用相同像素范围。网页会话将尺寸作为提示，上游实际像素或比例可能不同。 [OpenAI 图片指南](https://developers.openai.com/api/docs/guides/image-generation#size-and-quality-options)

GIF 尺寸表示单帧宽高，使用自动尺寸，或填写 16 的正整数倍。帧数和帧尺寸共同受上游像素预算限制。Grok Web 工作台为 Imagine、Imagine 2.0 和编辑入口显示实际传递的 1:1、2:3、3:2、9:16、16:9 与自动模式。Lite 由上游决定尺寸。

常用预设：1024×1024、1536×1024、1024×1536、2048×2048、2048×1152、1152×2048、2560×1440（QHD）、1440×2560（QHD）、3840×2160、2160×3840。官方指南中的 2K 横图为 2048×1152；旧版 2560×1440 仍可通过 QHD 或自定义输入选择。`auto` 真正交由上游决定，不校准。省略 size 保持原接口行为，也不校准。

不合法的显式尺寸在调用生图上游前拒绝。已有历史记录保持不变；复用旧的不合法尺寸时须先调整。页面自定义输入显示校验原因，不自动更改用户输入。

## 校准行为与接口

- 总开关关闭、没有明确目标或上游长边已达到目标时，保持原始字节。
- 上游长边小于目标长边的 2/3 时，通过 fal.ai Real-ESRGAN 超分，倍率最高为 4；其他不足目标的情况使用 Pillow Lanczos 缩放。
- 按目标边界等比缩放，不裁剪、不拉伸，不补边。比例不同会使最终宽高小于目标框；4 倍超分后仍偏小时允许继续普通缩放。放大后的文件不是原生高分辨率生成的证明。
- 保留透明通道；处理结果编码为 PNG。缺少 fal API 密钥、推理失败、超时或输出无效时返回上游原图，不重新发起生成、不重复扣减账号额度。
- 同一次结果中的 URL 与 Base64 使用相同字节；用量估算依据上游图片尺寸，不按后处理增加的像素估算上游消耗。

Images API 的 `data[]` 与任务 `data[]` 增加以下可选字段；Responses 图片输出项携带同名字段：

| 字段 | 含义 |
| --- | --- |
| `requested_size` | 请求尺寸，未指定时为 `auto` |
| `source_size` | 上游图片实际宽高 |
| `actual_size` | 最终文件实际宽高 |
| `processing` | `none`、`resize`、`super_resolution` |
| `processing_status` | `unchanged`、`applied`、`fallback` |
| `processing_error` | 回退时为 `calibration_failed`，不返回内部地址或密钥 |

无法读取尺寸的原始数据不伪造尺寸。历史数据没有处理标记时，页面不推断它是否属于原图。

新失败任务内部保存原账号的稳定标识，续轮询使用该账号当前令牌读取会话，并沿用原请求尺寸。账号标识不加入公开任务响应；旧任务缺少该标识或原账号被删除时明确报错，不猜测账号或自动重新生图。上游会话也必须仍然存在。

管理员配置使用现有 `/api/settings`：

```json
{
  "image_calibration": {
    "enabled": false,
    "timeout_secs": 300
  }
}
```

`timeout_secs` 为 1～600 的整数。管理员可调用 `POST /api/image-calibration/test` 检查 fal API 密钥是否已保存，请求无需正文。检查不提交推理任务，密钥有效性在实际推理时验证。

## 使用 fal.ai

填写「fal.ai API 密钥」，启用校准并保存。密钥保存在主 API 的 `config.json` 中，保存后立即生效。留空会保留现有密钥，勾选「清除已保存的密钥」并保存后，fal 超分需重新配置密钥才能使用。只有达到 AI 放大阈值的原图才发送给 fal。

管理员也可通过 `POST /api/settings` 提交 `image_calibration.fal_api_key`。省略或提交空白文本会保留现有密钥，提交 `null` 会清除。设置接口通过 `fal_key_source` 返回 `settings`（已保存）或 `null`（待配置）。fal 检查按钮读取已保存的配置。此前只通过环境变量配置的部署，需在设置页保存密钥。

每张图提交一个队列任务。主 API 按目标框计算倍率，上限为 4，下载结果后在本地恢复透明通道。超时会尝试取消已知任务并返回原图，已开始的推理可能仍然计费。成功下载后，应用的 info 日志事件 `fal_esrgan_completed` 包含请求 ID 和平台返回的推理秒数 `inference_time`。可用请求 ID 核对 fal 用量。[模型接口](https://fal.ai/models/fal-ai/esrgan/api) · [队列状态](https://fal.ai/docs/api-reference/inference-api/queue/status)

保存密钥后，从仓库根目录执行以下命令。脚本读取本地 `config.json`，向 fal 付费提交一张合成测试图，校验 576×1024 → 2160×3840，并分别输出整次耗时和平台推理秒数。可选参数 `--output result.png` 保存结果。

```powershell
.venv\Scripts\python.exe -m scripts.check_fal_esrgan
```

## 从自托管 Worker 迁移

升级后，已有 fal.ai 配置的开关、超时和密钥会保留。旧 Worker 配置会关闭校准并保留超时及已保存的 fal 密钥。要切换到 fal.ai，请在设置页确认密钥，重新启用校准并保存。再次保存校准设置时会清除旧的提供方和 Worker 地址字段。

如果旧部署使用了超分 Compose 文件，请在更新代码前用原部署所用的 Compose 文件和项目名停止并移除 `super-resolution` 服务。例如：

```bash
docker compose -f docker-compose.yml -f docker-compose.super-resolution.yml stop super-resolution
docker compose -f docker-compose.yml -f docker-compose.super-resolution.yml rm -f super-resolution
```

如果已经更新代码，可用 `docker ps -a --filter label=com.docker.compose.service=super-resolution` 列出旧容器，核对所属项目后按容器 ID 停止并移除。后续启动时移除超分 Compose 文件参数，保留原部署需要的其他文件参数。

## 验证

在仓库根目录运行隔离回归测试：

```powershell
.venv\Scripts\python.exe scripts\run_model_catalog_tests.py test.test_image_calibration test.test_fal_esrgan
```
