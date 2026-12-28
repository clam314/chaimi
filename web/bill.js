// 一笔账单的详情弹窗：看原图，改金额、退款、分类、时间，删除。流水、待核对、识别记录里都会打开它。

import { $, api, closeModal, escapeHtml, guarded, openModal, showToast, state } from "./core.js";
import { ledgerChanged, orderNote, yuan } from "./parts.js";

export function openImage(url) {
  openModal(`
    <h3>原始账单凭证</h3>
    <img src="${escapeHtml(url)}" class="receipt-preview-img is-full" alt="凭证原图" />
    <button type="button" class="btn-outline full-width" id="close-img-modal">关闭预览</button>
  `);
  $("close-img-modal").onclick = closeModal;
}

const centsIn = (id) => {
  const el = $(id);
  if (el.validity?.badInput) return NaN;
  const raw = el.value.trim();
  return raw === "" ? 0 : Math.round(Number(raw) * 100);
};

/** isResolving：从待核对里打开的，保存就算核对过了。leave：看完去哪，默认是关掉弹窗 */
export function openBill(exp, isResolving = false, leave = closeModal) {
  const catOpts = state.categories
    .filter((c) => c.is_active || c.id === exp.category_id)
    .map((c) => `<option value="${c.id}" ${c.id === exp.category_id ? "selected" : ""}>${escapeHtml(c.name)}</option>`)
    .join("");
  // 只有核对“陌生商户/收款人”时才默认勾选记住；平时改个金额不应顺带教会一条规则
  const suggestRemember = isResolving && ["category", "transfer"].includes(exp.review_kind) && !exp.split_of_id;
  const userOpts = state.users
    .filter((u) => u.is_active || u.id === exp.user_id)
    .map((u) => `<option value="${u.id}" ${u.id === exp.user_id ? "selected" : ""}>${escapeHtml(u.name)}</option>`)
    .join("");

  openModal(`
    <h3>${isResolving ? "核对并入账" : "账单详情"}</h3>
    ${exp.status === "pending_confirm" && !isResolving ? `<p class="sheet-text">这笔还没计入总额，等你在「待核对」里确认。</p>` : ""}
    ${orderNote(exp) ? `<p class="sheet-text">这笔${escapeHtml(orderNote(exp))} 的一单：里面有几类商品，分开记了。在这里只改这一部分。</p>` : ""}
    ${
      exp.image_url
        ? `<div class="receipt-preview-box">
             <img src="${escapeHtml(exp.image_url)}" id="edit-image" class="receipt-preview-img" alt="凭证原图，点一下放大" />
             <span class="receipt-zoom-hint">轻点原图切换完整尺寸</span>
           </div>`
        : ""
    }
    ${
      exp.audio_url
        ? `<div class="voice-preview-box">
             <div class="voice-preview-head">原始语音${exp.raw_excerpt ? `：「${escapeHtml(exp.raw_excerpt)}」` : ""}</div>
             <audio controls preload="metadata" src="${escapeHtml(exp.audio_url)}" class="voice-audio-player"></audio>
           </div>`
        : ""
    }
    <div class="field-pair">
      <div class="field-group">
        <label for="edit-paid">付款金额（元）</label>
        <input id="edit-paid" type="number" inputmode="decimal" step="0.01" value="${exp.paid_yuan}" />
      </div>
      <div class="field-group">
        <label for="edit-refunded">退款（没有就空着）</label>
        <input id="edit-refunded" type="number" inputmode="decimal" step="0.01" value="${exp.refunded_yuan || ""}" placeholder="0" />
      </div>
    </div>
    <div id="edit-net" class="field-note hidden"></div>
    <div class="field-group">
      <label for="edit-cat">所属分类</label>
      <select id="edit-cat">${catOpts}</select>
    </div>
    <div class="field-group">
      <label for="edit-note">物品或用途备注</label>
      <input id="edit-note" type="text" value="${escapeHtml(exp.note)}" placeholder="如：插排、停车费、托育餐费" />
    </div>
    <div class="field-group">
      <label for="edit-merchant">商户或收款方</label>
      <input id="edit-merchant" type="text" value="${escapeHtml(exp.merchant)}" placeholder="选填" />
    </div>
    <div class="field-group">
      <label for="edit-date">消费时间</label>
      <input id="edit-date" type="datetime-local" value="${escapeHtml(exp.occurred_at.slice(0, 16).replace(" ", "T"))}" />
    </div>
    <div class="field-group">
      <label for="edit-user">记账成员</label>
      <select id="edit-user">${userOpts}</select>
    </div>
    ${
      exp.merchant
        ? `<label class="check-line">
             <input id="edit-save-rule" type="checkbox" ${suggestRemember ? "checked" : ""} />
             <span>记住「${escapeHtml(exp.merchant)}」，今后自动归入所选分类</span>
           </label>`
        : ""
    }
    <div class="btn-row">
      <button type="button" id="edit-save-btn" class="btn-primary" style="flex:1;">保存修改</button>
      <button type="button" id="edit-del-btn" class="btn-outline" style="color:var(--danger);">删除</button>
      <button type="button" id="edit-cancel-btn" class="btn-outline">取消</button>
    </div>
  `);

  const image = $("edit-image");
  if (image) image.onclick = () => image.classList.toggle("is-full");

  const showNet = () => {
    const paid = centsIn("edit-paid");
    const refunded = centsIn("edit-refunded");
    const netEl = $("edit-net");
    if (Number.isNaN(refunded) || !refunded) {
      netEl.classList.add("hidden");
      netEl.classList.remove("is-alert");
      return;
    }
    netEl.classList.remove("hidden");
    if (refunded < 0) {
      netEl.classList.add("is-alert");
      netEl.textContent = "退款请直接填退回的正数金额，不用加负号";
    } else if (!Number.isNaN(paid) && paid > 0 && refunded < paid) {
      netEl.classList.remove("is-alert");
      netEl.textContent = `实付 ${yuan(paid / 100)} − 退款 ${yuan(refunded / 100)} = 实际计入 ${yuan((paid - refunded) / 100)}`;
    } else {
      netEl.classList.add("is-alert");
      netEl.textContent = "整笔全额退款无需留账，直接点下方「删除」移入回收站即可";
    }
  };
  $("edit-paid").oninput = $("edit-refunded").oninput = showNet;
  showNet();

  $("edit-cancel-btn").onclick = () => leave();

  $("edit-save-btn").onclick = guarded(async () => {
    const paid = centsIn("edit-paid");
    const refunded = centsIn("edit-refunded");
    if (!(paid > 0)) return showToast("请填写大于 0 的付款金额");
    if (Number.isNaN(refunded)) return showToast("请填写有效的退款金额");
    if (refunded < 0) return showToast("退款直接填退了多少，不用写负号");
    const dateInput = $("edit-date").value;
    const wantRule = Boolean($("edit-save-rule")?.checked);
    const payload = {
      paid_cents: paid,
      refunded_cents: refunded,
      category_id: Number($("edit-cat").value),
      note: $("edit-note").value.trim(),
      merchant: $("edit-merchant").value.trim(),
      // 控件只精确到分钟，没改动时保留原来的秒
      occurred_at: dateInput === exp.occurred_at.slice(0, 16).replace(" ", "T") ? exp.occurred_at : dateInput,
      user_id: Number($("edit-user").value),
      needs_review: false, // 看过、改过了，问号就不用再留着。还没计入的不归这里管，仍旧等着核对
      save_merchant_rule: wantRule,
    };
    const res = isResolving
      ? await api(`/api/v1/expenses/${exp.id}/resolve`, { method: "POST", json: { action: "update", ...payload } })
      : await api(`/api/v1/expenses/${exp.id}`, { method: "PATCH", json: payload });
    leave();
    showToast(
      wantRule && !res.saved_merchant_rule_id
        ? "已保存（综合电商平台品类不固定，未写入固定规则）"
        : "已保存修改"
    );
    ledgerChanged();
  });

  $("edit-del-btn").onclick = guarded(async () => {
    await api(`/api/v1/expenses/${exp.id}`, { method: "DELETE" });
    leave();
    const restore = guarded(async () => {
      await api(`/api/v1/expenses/${exp.id}/restore`, { method: "POST" });
      ledgerChanged();
    });
    showToast("已删除，在回收站里还能找回来", "撤销", restore, 6000);
    ledgerChanged();
  });
}
