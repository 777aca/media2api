import assert from "node:assert/strict";
import { test } from "node:test";
import { renderToStaticMarkup } from "react-dom/server";
import { AccountQuotaMeter } from "./account-pool-display";

test("account quota bar fills by used percentage and labels the remaining count", () => {
  const html = renderToStaticMarkup(<AccountQuotaMeter label="图片额度" remaining={13} total={20} unit=" 次" />);
  assert.match(html, /aria-label="图片额度已用比例"/);
  assert.match(html, /aria-valuenow="35"/);
  assert.match(html, /style="width:35%"/);
  assert.match(html, />已用 35%<\/span>/);
  assert.match(html, />剩余 13 次<\/span>/);
});

test("full and exhausted quotas show 0% and 100% used", () => {
  for (const [remaining, usedPercent] of [[20, 0], [0, 100]]) {
    const html = renderToStaticMarkup(<AccountQuotaMeter label="weekly 额度" remaining={remaining} total={20} showRemaining={false} />);
    assert.match(html, new RegExp(`aria-valuenow="${usedPercent}"`));
    assert.doesNotMatch(html, />剩余/);
  }
});

test("usage identifies the sync baseline and omits percentages for unknown or inconsistent quotas", () => {
  const synced = renderToStaticMarkup(<AccountQuotaMeter label="图片额度" remaining={12} total={16} baselineLabel="上次同步剩余额度" />);
  assert.match(synced, /已用 25%（4 \/ 16，以上次同步剩余额度计算）/);

  for (const [remaining, total] of [[0, null], [4, 0], [6, 5], [null, 20]]) {
    const html = renderToStaticMarkup(<AccountQuotaMeter label="图片额度" remaining={remaining} total={total} />);
    assert.match(html, />已用 —<\/span>/);
    assert.doesNotMatch(html, /aria-valuenow|role="meter"/);
  }
});
