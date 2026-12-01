"use client";

import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { testImageCalibration, type ImageCalibrationSettings } from "@/lib/api";
import { useSettingsStore } from "../store";

const DEFAULT_IMAGE_CALIBRATION: ImageCalibrationSettings = {
  enabled: false, timeout_secs: 300,
};

export function ImageCalibrationSettingsCard() {
  const settings = useSettingsStore((state) => state.config?.image_calibration) ?? DEFAULT_IMAGE_CALIBRATION;
  const update = useSettingsStore((state) => state.setImageCalibrationField);
  const saving = useSettingsStore((state) => state.isSavingConfig);
  const [testing, setTesting] = useState(false);
  const keySource = settings.fal_key_source ?? null;
  const clearKey = settings.fal_api_key === null;
  const keyChanged = clearKey || Boolean(settings.fal_api_key?.trim());
  const keyPlaceholder = keySource === "settings" ? "已保存，留空保留" : "粘贴 fal API 密钥";
  const [result, setResult] = useState<{ keySource: typeof keySource; message: string } | null>(null);

  function changeKey(value: string | null | undefined) {
    setResult(null);
    update("fal_api_key", value);
  }

  async function checkSavedKey() {
    setTesting(true);
    setResult(null);
    try {
      const response = await testImageCalibration();
      setResult({ keySource, message: response.message });
    } catch (error) {
      const message = error instanceof Error ? error.message : "密钥配置检查失败";
      setResult({ keySource, message });
    } finally {
      setTesting(false);
    }
  }

  return (
    <section className="space-y-3 rounded-xl border border-stone-200 p-4 md:col-span-2" aria-label="图片分辨率校准">
      <div className="flex flex-col items-start gap-3 sm:flex-row sm:justify-between">
        <div className="space-y-1">
          <label className="flex items-center gap-2 text-sm font-medium">
            <Checkbox checked={settings.enabled} onCheckedChange={(value) => update("enabled", value === true)} />
            图片分辨率校准
          </label>
          <p className="text-xs leading-5 text-stone-500">图片偏小时自动放大，处理失败时保留原图。</p>
        </div>
        <Button type="button" variant="outline" disabled={testing || saving || keyChanged} onClick={() => void checkSavedKey()}>
          {testing ? "检查中…" : "检查 fal 密钥配置"}
        </Button>
      </div>
      <div role="status" className="text-sm text-stone-700 empty:sr-only">
        {result?.keySource === keySource ? result.message : null}
      </div>
      <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_160px]">
        <label className="block space-y-1 text-sm">
          <span>fal.ai API 密钥</span>
          <Input type="password" autoComplete="new-password" spellCheck={false} maxLength={512}
            aria-describedby="fal-api-key-hint" placeholder={keyPlaceholder} value={settings.fal_api_key ?? ""}
            disabled={saving || testing || clearKey} onChange={(event) => changeKey(event.target.value)} />
        </label>
        <label className="block space-y-1 text-sm">
          <span>超分总超时（秒）</span>
          <Input type="number" min={1} max={600} step={1} value={settings.timeout_secs} onChange={(event) => update("timeout_secs", Number(event.target.value))} />
        </label>
        {keySource === "settings" && (
          <label className="flex items-center gap-2 text-sm sm:col-span-2">
            <Checkbox checked={clearKey} disabled={saving || testing}
              onCheckedChange={(value) => changeKey(value === true ? null : undefined)} />
            清除已保存的密钥
          </label>
        )}
        <p id="fal-api-key-hint" className="text-xs leading-5 text-stone-500 sm:col-span-2">
          密钥更改在保存后生效。需要 AI 放大时，图片会发送给 fal.ai 并按推理时间计费。
        </p>
      </div>
    </section>
  );
}
