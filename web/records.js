// 识别记录：交过的每一批截图和文字认出了哪些行、各是怎么处理的。跳过错了的可以记上，没认全的可以重新识别。

import { openBill } from "./bill.js";
import { $, api, closeModal, escapeHtml, guarded, isModalOpen, openModal, showToast, state } from "./core.js";
import { UI_ICONS } from "./icons.js";
import { billName, ledgerChanged, offerUndo, onEach, post, when, yuan } from "./parts.js";

let jobs = []; // 列表里已经翻出来的
let hasMore = false;

/* ================= 列表 ================= */

export async function openRecords() {
  jobs = [];
  await loadMore();
}

async function loadMore() {
  const page = await api(`/api/v1/inbox?before=${jobs.at(-1)?.id || 0}`);
  jobs = jobs.concat(page.jobs);
  hasMore = page.has_more;
  renderList();
}

/** 跳过的行数。退款不单独记账，也算跳过 */
const skippedCount = ({ summary: s }) => s.skipped_overlap + s.skipped_non_expense + s.refunds_matched;

function describeJob(job) {
  const reason = job.error_msg ? `：${job.error_msg}` : "";
  if (job.status === "discarded") return "已放弃识别";
  if (job.status === "failed") return `没识别成功${reason}`;
  if (job.status !== "done") {
    if (state.ai.recognizer === "assistant") return `等待 ${state.ai.assistant.name} 识别`;
    if (state.ai.recognizer === "none") return "还没接 AI，没有识别";
    return job.status === "waiting_retry" ? `没识别成功，稍后自动重试${reason}` : "正在识别…";
  }
  const skipped = skippedCount(job);
  if (!job.parsed_count && !skipped) return "没认出账单";
  return `记了 ${job.parsed_count} 笔${skipped ? `，跳过 ${skipped} 行` : ""}`;
}

function jobStatusBadge(job) {
  if (job.status === "discarded") return `<span class="mini-tag">已放弃</span>`;
  if (job.status === "failed") return `<span class="mini-tag tag-danger">失败</span>`;
  if (job.status !== "done") return `<span class="mini-tag tag-warn">待识别</span>`;
  return "";
}

function jobThumb(job) {
  if (job.input_type === "images" && job.files.length) {
    return `<img src="${escapeHtml(job.files[0].url)}" class="record-thumb" loading="lazy" alt="" />`;
  }
  const icon = job.input_type === "voice" ? UI_ICONS.mic : UI_ICONS.sparkle;
  return `<span class="record-thumb record-thumb-text">${icon}</span>`;
}

function jobTitle(job) {
  if (job.input_type === "images") return `${job.files.length} 张截图`;
  if (job.input_type === "voice") return job.raw_text_input ? `语音「${escapeHtml(job.raw_text_input)}」` : "1 条语音";
  return `「${escapeHtml(job.raw_text_input)}」`;
}

function renderList() {
  const html = `
    <h3>识别记录</h3>
    <p class="sheet-text">交过的截图、语音和文字都在这里，点开能看到每一行是怎么处理的。</p>
    ${
      jobs
        .map(
          (job) => `
          <button type="button" class="nav-row record-job-row" data-do="open" data-id="${job.id}">
            ${jobThumb(job)}
            <span class="nav-row-main">
              <span class="record-job-title">
                <strong>${jobTitle(job)}</strong>
                ${jobStatusBadge(job)}
              </span>
              <span class="hint-text">${escapeHtml(describeJob(job))}</span>
              <span class="hint-text">${escapeHtml(job.user_name)} · ${when(job.created_at)}</span>
            </span>
            <span class="nav-row-chevron">${UI_ICONS.chevronRight}</span>
          </button>`
        )
        .join("") || `<p class="sheet-text">还没有识别过截图、语音或文字。</p>`
    }
    ${hasMore ? `<button type="button" id="records-more-btn" class="btn-outline full-width mt-12">加载更早的</button>` : ""}`;
  openModal(html, { name: "records" });
  onEach("open", (id) => openRecord(Number(id)));
  if (hasMore) $("records-more-btn").onclick = guarded(loadMore);
}

function backToList(job) {
  if (!jobs.some((j) => j.id === job.id)) return openRecords(); // 从提示里直接点进来的
  jobs = jobs.map((j) => (j.id === job.id ? job : j));
  renderList();
  $("modal-sheet").querySelector(`[data-id="${job.id}"]`).scrollIntoView({ block: "center" });
}

/* ================= 一次提交的每一行 ================= */

let shownId = 0; // 最近打开的是哪一批
const isShowing = (jobId) => isModalOpen(`record-${jobId}`);

export async function openRecord(jobId, place = 0) {
  renderRecord((await api(`/api/v1/inbox/${jobId}`)).job);
  if (place) $("modal-sheet").scrollTop = place;
}

/** 从这一批点进别的弹窗时用：看完再回来，还停在原来那一行 */
function wayBack(job) {
  const place = $("modal-sheet").scrollTop;
  return guarded(() => openRecord(job.id, place));
}

// 账单变了，包括点了提示里的“撤销”：正开着的这一批跟着变
document.addEventListener(
  "ledger-changed",
  guarded(async () => {
    const jobId = shownId;
    if (!isShowing(jobId)) return;
    const { job } = await api(`/api/v1/inbox/${jobId}`);
    if (isShowing(jobId)) renderRecord(job); // 等的时候可能已经关掉了
  })
);

function describeRow(row) {
  const bill = row.expense;
  const back = (n) => (n ? `，已退 ${yuan(n)}` : "");
  if (!bill) return row.outcome_text + back(row.refunded_yuan < row.amount_yuan && row.refunded_yuan);
  if (bill.status === "deleted") return `${row.outcome_text}，后来删掉了`;
  if (row.split_into.length) return `${row.outcome === "recorded" ? "按商品拆开记的" : row.outcome_text}：`;
  if (row.outcome === "recorded") return `记到「${bill.category_name}」${back(bill.refunded_yuan)}${bill.needs_review ? "，待核对" : ""}`;
  return `${row.outcome_text}：${bill.occurred_at.slice(5, 10)} ${billName(bill)} ${yuan(bill.amount_yuan)}`;
}

// 没记账也不用管的行，颜色淡一点
const QUIET = ["overlap", "income", "repayment", "family", "refund_seen", "refunded"];
const isRefundArrival = (row) => row.tx_type === "refund" && row.refunded_yuan < row.amount_yuan;

function actionLabel(row) {
  if (row.action === "split") return `按商品拆成 ${row.goods.length} 类`;
  if (row.action !== "correct") return { record: "还是记上", refund: "指明是哪笔", restore: "恢复这笔" }[row.action];
  const day = row.occurred_at.slice(0, 10);
  const was = row.expense.occurred_at.slice(0, 10);
  const parts = [
    was !== day && (was.slice(0, 4) === day.slice(0, 4) ? day.slice(5) : day), // 差在年份上的，要把年份写出来
    row.expense.paid_yuan !== row.amount_yuan && yuan(row.amount_yuan),
  ];
  return `改成 ${parts.filter(Boolean).join(" ")}`;
}

function rowHtml(row) {
  const live = row.expense && row.expense.status !== "deleted" && !row.split_into.length;
  const time = row.occurred_at.slice(5, row.has_clock ? 16 : 10);
  const isPlus = row.tx_type === "income" || isRefundArrival(row);
  return `
    <div class="record-row ${QUIET.includes(row.outcome) ? "is-quiet" : ""}">
      <button type="button" class="record-main" data-do="bill" data-id="${row.id}" ${live ? "" : "disabled"}>
        <strong>${escapeHtml(row.merchant || row.note || row.raw_excerpt || "没写商户")}</strong>
        <span class="hint-text">${time} · ${escapeHtml(describeRow(row))}</span>
      </button>
      <div class="record-side">
        <span class="record-amt ${isPlus ? "is-plus" : ""}">${isPlus ? "+" : ""}${yuan(row.amount_yuan)}</span>
        ${row.action ? `<button type="button" class="btn-mini" data-do="${row.action}" data-id="${row.id}">${escapeHtml(actionLabel(row))}</button>` : ""}
      </div>
    </div>
    ${row.split_into.map(partHtml).join("")}`;
}

/** 一单里有几类商品的，每类记成了一笔，点开能单独改 */
function partHtml(bill) {
  const gone = bill.status === "deleted";
  const about = [bill.note, bill.refunded_yuan && `已退 ${yuan(bill.refunded_yuan)}`, gone ? "后来删掉了" : bill.needs_review && "待核对"];
  return `
    <div class="record-row record-part ${gone ? "is-quiet" : ""}">
      <button type="button" class="record-main" ${gone ? "disabled" : `data-do="part" data-id="${bill.id}"`}>
        <strong>${escapeHtml(bill.category_name)}</strong>
        <span class="hint-text">${escapeHtml(about.filter(Boolean).join(" · "))}</span>
      </button>
      <div class="record-side"><span class="record-amt">${yuan(bill.amount_yuan)}</span></div>
    </div>`;
}

function shotHtml(job, file) {
  const rows = job.rows.filter((r) => r.file_index === file.file_index);
  const canRecheck = state.ai.recognizer !== "none" && !["pending", "processing", "waiting_retry"].includes(job.status);
  if (job.input_type === "voice") {
    return `
      <div class="record-shot record-shot-voice">
        <div class="record-shot-head">
          <strong>原始录音</strong>
          <audio controls preload="metadata" src="${escapeHtml(file.url)}" class="voice-audio-player"></audio>
        </div>
        ${canRecheck ? `<button type="button" class="btn-mini" data-do="recheck" data-id="${file.file_index}">重新识别</button>` : ""}
      </div>
      ${rows.map(rowHtml).join("")}`;
  }
  const title = job.files.length > 1 ? `第 ${file.file_index + 1} 张` : "截图";
  return `
    <div class="record-shot">
      <button type="button" class="record-pic" data-do="zoom" aria-label="${title}，点一下放大">
        <img src="${escapeHtml(file.url)}" loading="lazy" alt="" />
      </button>
      <div class="record-shot-head">
        <strong>${title}</strong>
        <span class="hint-text">${rows.length ? `${rows.length} 行，点图可放大` : "点图可放大"}</span>
      </div>
      ${canRecheck ? `<button type="button" class="btn-mini" data-do="recheck" data-id="${file.file_index}">重新识别</button>` : ""}
    </div>
    ${rows.map(rowHtml).join("")}`;
}

function renderRecord(job) {
  shownId = job.id;
  const loose = job.rows.filter((r) => r.file_index === null);
  // 旧版只留下了跳过的行数，没有明细
  const known = job.rows.filter((r) => !["recorded", "differs", "missing"].includes(r.outcome)).length;
  const lost = job.status === "done" ? skippedCount(job) - known : 0;
  const html = `
    <h3>${escapeHtml(job.user_name)} · ${when(job.created_at)}</h3>
    ${job.raw_text_input ? `<p class="copy-box">${escapeHtml(job.raw_text_input)}</p>` : ""}
    <p class="sheet-text">${escapeHtml(describeJob(job))}。${
      lost > 0 ? `这批是旧版识别的，其中 ${lost} 行当时没留下明细，点「重新识别」就能看到。` : ""
    }</p>
    ${job.files.map((f) => shotHtml(job, f)).join("")}
    ${job.files.length > 1 && loose.length ? `<div class="record-shot"><strong>没标明出自哪张图的</strong></div>` : ""}
    ${loose.map(rowHtml).join("")}
    <div class="btn-row mt-14">
      <button type="button" id="record-back-btn" class="btn-outline" style="flex:1;">返回列表</button>
      <button type="button" id="record-close-btn" class="btn-outline" style="flex:1;">关闭</button>
    </div>`;
  openModal(html, { name: `record-${job.id}` });
  $("record-back-btn").onclick = guarded(() => backToList(job));
  $("record-close-btn").onclick = closeModal;

  const rowOf = (id) => job.rows.find((r) => r.id === Number(id));
  onEach("zoom", (_, btn) => btn.classList.toggle("is-full"));
  onEach("bill", (id) => openBill(rowOf(id).expense, false, wayBack(job)));
  onEach("part", (id) => openBill(job.rows.flatMap((r) => r.split_into).find((b) => b.id === Number(id)), false, wayBack(job)));
  onEach("record", (id) => settle(rowOf(id), "record", "记上了"));
  onEach("split", (id) => settle(rowOf(id), "split", "拆开了"));
  onEach("correct", (id) => settle(rowOf(id), "correct", "改好了"));
  onEach("refund", (id) => pickRefunded(rowOf(id), wayBack(job)));
  onEach("restore", async (id) => {
    const { expense, split_into: parts } = rowOf(id);
    for (const bill of parts.length ? parts : [expense]) await post(`/expenses/${bill.id}/restore`);
    showToast("已恢复");
    ledgerChanged();
  });
  onEach("recheck", (index, btn) => recheck(job, Number(index), btn));
}

/* ================= 处理一行 ================= */

async function settle(row, action, done, expenseId) {
  const { expense, batch } = await post(`/inbox/rows/${row.id}/resolve`, { action, expense_id: expenseId });
  const what = action === "split" ? `${row.goods.length} 笔，一共还是 ${yuan(row.amount_yuan)}` : `${billName(expense)} ${yuan(expense.amount_yuan)}`;
  offerUndo(`${done} · ${what}`, batch);
  ledgerChanged();
}

/** 没配上的退款：从最近的账单里点一下退的是哪笔 */
function pickRefunded(row, back) {
  openModal(`
    <h3>退的是哪一笔？</h3>
    <p class="sheet-text">${row.occurred_at.slice(5, 10)} ${escapeHtml(row.merchant)} 退了 ${yuan(row.amount_yuan)}。选当初付钱的那笔，会从里面扣掉；整笔都退了的就直接移除。</p>
    ${
      row.candidates
        .map(
          (c) => `
          <button type="button" class="nav-row" data-do="pick" data-id="${c.id}">
            <span class="nav-row-main">
              <strong>${escapeHtml(billName(c))}</strong>
              <span class="hint-text">${escapeHtml([c.occurred_at.slice(0, 10), c.user_name, c.note && c.merchant].filter(Boolean).join(" · "))}</span>
            </span>
            <strong>${yuan(c.amount_yuan)}</strong>
          </button>`
        )
        .join("") || `<p class="sheet-text">退款前的三个月里，没有哪笔账付过这么多。可能当初没有记，那就不用管它。</p>`
    }
    <button type="button" id="refund-back-btn" class="btn-outline full-width mt-14">返回</button>
  `);
  $("refund-back-btn").onclick = back;
  onEach("pick", async (id) => {
    await settle(row, "refund", "已从这笔里扣掉", Number(id));
    await back();
  });
}

async function recheck(job, index, btn) {
  btn.disabled = true;
  btn.textContent = "识别中…";
  let text;
  try {
    const res = await post(`/inbox/${job.id}/recheck`, { file_index: index });
    const { rows } = (await api(`/api/v1/inbox/${job.id}`)).job;
    text = recheckResult(res, rows.filter((r) => r.file_index === index));
  } finally {
    ledgerChanged();
  }
  if (isShowing(job.id)) showToast(text);
  else showToast(text, "查看", guarded(() => openRecord(job.id)), 8000);
}

function recheckResult(res, rows) {
  if (res.status === "queued") return res.message;
  if (res.status !== "done") return `这次没识别成功，稍后会自动再试：${res.error || "原因不明"}`;
  const count = (outcome) => rows.filter((r) => r.outcome === outcome).length;
  const mixed = rows.filter((r) => r.action === "split").length;
  const found = [
    res.inserted_count && `补记了 ${res.inserted_count} 笔`,
    count("differs") && `${count("differs")} 行和记下的不一样，看看要不要改`,
    count("missing") && `${count("missing")} 笔这次没认出来，仍然留着`,
    count("unconfirmed") && `${count("unconfirmed")} 笔当初确认时没有，没有自动记`,
    mixed && `${mixed} 单里有好几类商品，可以拆开`,
  ];
  return found.filter(Boolean).join("，") || "重新识别完了，记下的账没有变化";
}
