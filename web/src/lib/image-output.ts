export type ImageOutputFormat = "png" | "gif" | "svg";

export function supportsImageOutputFormats(model: string): boolean {
  return /^gpt-image-2\.6-(flare|sunburst)$/i.test(model);
}

export function parseImageOutputFormat(value: unknown): ImageOutputFormat | undefined {
  return value === "png" || value === "gif" || value === "svg" ? value : undefined;
}

export function imageFormatFromSource(src = ""): ImageOutputFormat {
  const path = src.split(/[?#]/, 1)[0].toLowerCase();
  if (/^data:image\/gif[;,]/i.test(src) || path.endsWith(".gif")) return "gif";
  if (/^data:image\/svg\+xml[;,]/i.test(src) || path.endsWith(".svg")) return "svg";
  return "png";
}

export const imageOutputMime: Record<ImageOutputFormat, string> = {
  png: "image/png",
  gif: "image/gif",
  svg: "image/svg+xml",
};
