export type ImageOutputFormat = "png" | "jpeg" | "webp" | "gif" | "svg";
export type ImageComplexity = "low" | "medium" | "high";
export type ImageBackground = "opaque" | "transparent";
export type ImageCapabilities = {
  channel: "web" | "openai_images" | "codex" | "grok_web";
  output_formats: ImageOutputFormat[];
  background: "prompt" | "parameter" | null;
  complexity: boolean;
};

export const GIF_FRAME_COUNT = { min: 2, max: 16, defaultValue: 9 };
export const GIF_FRAME_DURATION_MS = { min: 20, max: 2000, defaultValue: 200 };

export type GifTiming = { frameCount: number; frameDurationMs: number };
export type ImageOutputSettings = {
  outputFormat?: ImageOutputFormat;
  gifTiming?: GifTiming;
  outputCompression?: number;
  complexity?: ImageComplexity;
  background?: ImageBackground;
};

export type GifDraft = {
  sizeMode: "auto" | "custom";
  width: string;
  height: string;
  frameCount: string;
  frameDurationMs: string;
};

export const DEFAULT_GIF_DRAFT: GifDraft = {
  sizeMode: "auto",
  width: "",
  height: "",
  frameCount: String(GIF_FRAME_COUNT.defaultValue),
  frameDurationMs: String(GIF_FRAME_DURATION_MS.defaultValue),
};

export function gifFrameSize(draft: GifDraft): string {
  return draft.sizeMode === "auto" ? "auto" : `${draft.width}x${draft.height}`;
}

function boundedInteger(value: unknown, { min, max }: { min: number; max: number }): number | undefined {
  const number = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
  return typeof number === "number" && Number.isInteger(number) && number >= min && number <= max
    ? number : undefined;
}

export function parseGifTiming(value: unknown): GifTiming | undefined {
  if (!value || typeof value !== "object" || !("frameCount" in value) || !("frameDurationMs" in value)) return;
  const frameCount = boundedInteger(value.frameCount, GIF_FRAME_COUNT);
  const frameDurationMs = boundedInteger(value.frameDurationMs, GIF_FRAME_DURATION_MS);
  if (frameCount !== undefined && frameDurationMs !== undefined) return { frameCount, frameDurationMs };
}

export const GIF_TIMING_ERROR = `帧数须为 ${GIF_FRAME_COUNT.min}–${GIF_FRAME_COUNT.max} 的整数，每帧时长须为 ${GIF_FRAME_DURATION_MS.min}–${GIF_FRAME_DURATION_MS.max} 毫秒的整数`;

export function isImageModel26(model: string): boolean {
  return /^gpt-image-2\.6-(flare|sunburst)$/i.test(model.trim());
}

export function isGrokImageModel(model: string): boolean {
  return /^(?:Web\/)?grok-imagine-image/.test(model);
}

export function supportsOutputCompression(format: ImageOutputFormat): boolean {
  return format === "jpeg" || format === "webp";
}

export function parseOutputCompression(value: unknown): number | undefined {
  return boundedInteger(value, { min: 0, max: 100 });
}

export function parseImageComplexity(value: unknown): ImageComplexity | undefined {
  return value === "low" || value === "medium" || value === "high" ? value : undefined;
}

export function parseImageBackground(value: unknown): ImageBackground | undefined {
  return value === "opaque" || value === "transparent" ? value : undefined;
}

export function parseImageOutputFormat(value: unknown): ImageOutputFormat | undefined {
  return value === "png" || value === "jpeg" || value === "webp" || value === "gif" || value === "svg" ? value : undefined;
}

export function imageCapabilities(model: string, value?: unknown): ImageCapabilities {
  if (typeof value === "object" && value !== null && "channel" in value && "output_formats" in value &&
      "background" in value && "complexity" in value && typeof value.complexity === "boolean" &&
      (value.channel === "web" || value.channel === "codex" || value.channel === "grok_web" || value.channel === "openai_images") &&
      (value.background === null || value.background === "prompt" || value.background === "parameter") && Array.isArray(value.output_formats)) {
    return {
      channel: value.channel,
      output_formats: value.output_formats.map(parseImageOutputFormat).filter((format) => format !== undefined),
      background: value.background,
      complexity: value.complexity,
    };
  }
  const grok = isGrokImageModel(model);
  return {
    channel: grok ? "grok_web" : model.endsWith("codex-gpt-image-2") ? "codex" : "web",
    output_formats: grok ? [] : ["png", "jpeg", "webp"],
    background: /^gpt-image-2\.[56]-(flare|sunburst)$/i.test(model.trim()) ? "prompt" : null,
    complexity: false,
  };
}

export function isEditableOutputFormat(format: ImageOutputFormat): boolean {
  return format !== "gif" && format !== "svg";
}

export function imageFormatFromSource(src = ""): ImageOutputFormat {
  const inline = /^data:image\/(gif|svg\+xml|jpeg|webp)[;,]/i.exec(src)?.[1].toLowerCase();
  if (inline) return inline === "svg+xml" ? "svg" : parseImageOutputFormat(inline) || "png";
  if (src.startsWith("data:")) return "png";
  const extension = /\.([a-z]+)$/i.exec(src.split(/[?#]/, 1)[0])?.[1].toLowerCase();
  return extension === "jpg" ? "jpeg" : parseImageOutputFormat(extension) || "png";
}

export const imageOutputMime: Record<ImageOutputFormat, string> = {
  png: "image/png",
  jpeg: "image/jpeg",
  webp: "image/webp",
  gif: "image/gif",
  svg: "image/svg+xml",
};
