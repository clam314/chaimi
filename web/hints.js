// 漏记提示：断档的日子，还有这个月没出现的固定账单。只安静地放在流水页，不推送，也不算进红点。

import { $, api, escapeHtml, guarded, showToast } from "./core.js";
import { post } from "./parts.js";

/** onRecord({ date, category_id, note })：去记一笔，日期、分类、备注先填好 */
export async function loadHints(onRecord) {
  const { gaps, bills } = await api("/api/v1/hints");
  const refresh = () => loadHints(onRecord);
  const hints = [...gaps.map((g) => gapHint(g, refresh)), ...bills.map((b) => billHint(b, refresh))];
  $("hints-wrap").classList.toggle("hidden", !hints.length);
  $("hints-title").textContent = hints.length === 1 ? hints[0].text : `可能漏记了 ${hints.length} 处`;
  $("hints-list").innerHTML = hints
    .map(
      (hint, i) => `
      <div class="hint-card">
        <strong>${escapeHtml(hint.text)}</strong>
        <div class="hint-text">${escapeHtml(hint.usual)}</div>
        <div class="btn-row mt-8">
          <button type="button" class="btn-mini primary" data-hint="${i}">去补记</button>
          ${hint.others.map((o, j) => `<button type="button" class="btn-mini" data-hint="${i}" data-other="${j}">${o.label}</button>`).join("")}
        </div>
      </div>`
    )
    .join("");
  $("hints-list").querySelectorAll("[data-hint]").forEach((btn) => {
    const hint = hints[Number(btn.dataset.hint)];
    btn.onclick = guarded(() => (btn.dataset.other ? hint.others[Number(btn.dataset.other)].run() : onRecord(hint.record)));
  });
}

/** 记下这个回答并收起提示，点错了可以撤销 */
async function answer(path, body, field, said, refresh) {
  await post(path, { ...body, [field]: true });
  await refresh();
  const undo = guarded(async () => {
    await post(path, { ...body, [field]: false });
    await refresh();
  });
  showToast(said, "撤销", undo, 6000);
}

function gapHint({ from, to, text, usual }, refresh) {
  const run = () => answer("/hints/days", { from, to }, "quiet", "好，这几天就当没花钱", refresh);
  return { text, usual, record: { date: from }, others: [{ label: "这几天没花钱", run }] };
}

function billHint({ label, month, category_id, date, text, usual }, refresh) {
  const skip = (body, said) => () => answer("/hints/bills", { label, ...body }, "skip", said, refresh);
  return {
    text,
    usual,
    record: { date, category_id, note: label },
    others: [
      { label: "这次没有", run: skip({ month }, `好，这次没有「${label}」`) },
      { label: "不再提醒", run: skip({}, `不再提醒「${label}」，在设置里可以改回来`) },
    ],
  };
}

/** 设置页：点过“不再提醒”的固定账单，没有就不显示这一块 */
export async function renderMutedHints() {
  const { muted } = await api("/api/v1/hints");
  $("muted-card").classList.toggle("hidden", !muted.length);
  $("muted-list").innerHTML = muted
    .map(
      (label, i) => `
      <div class="rule-row">
        <strong>${escapeHtml(label)}</strong>
        <button type="button" class="btn-mini" data-muted="${i}">恢复提醒</button>
      </div>`
    )
    .join("");
  $("muted-list").querySelectorAll("[data-muted]").forEach((btn) => {
    btn.onclick = guarded(async () => {
      await post("/hints/bills", { label: muted[Number(btn.dataset.muted)], skip: false });
      await renderMutedHints();
    });
  });
}
