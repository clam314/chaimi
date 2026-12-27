// 流水页的批量整理：多选改分类或删除、回收站、合并分类。

import { $, api, closeModal, escapeHtml, guarded, openModal, showToast, state } from "./core.js";
import { getCategoryVisual } from "./icons.js";
import { billName, ledgerChanged, offerUndo, onEach, post, when, yuan } from "./parts.js";

/* ================= 多选 ================= */

let listed = []; // 流水页现在列着的账单
let picked = null; // 选中的账单编号；null 是没在多选

export const isPicking = () => picked !== null;
export const cancelPicking = () => setPicking(false);

/** 流水重画之后调用：已经不在列表里的不再算选中，免得改到看不见的账 */
export function syncPicks(expenses) {
  listed = expenses;
  if (picked) picked = new Set(listed.map((e) => e.id).filter((id) => picked.has(id)));
  paint();
}

export function togglePick(id) {
  if (!picked.delete(id)) picked.add(id);
  paint();
}

function setPicking(on) {
  picked = on ? new Set() : null;
  paint();
}

const pickedBills = () => listed.filter((e) => picked.has(e.id));
const sumText = (bills) => yuan(bills.reduce((sum, e) => sum + e.amount_cents, 0) / 100);

function paint() {
  const active = isPicking();
  $("expenses-timeline").classList.toggle("is-picking", active);
  $("pick-bar").classList.toggle("hidden", !active);
  $("pick-btn").classList.toggle("is-active", active);
  $("pick-btn-label").textContent = active ? "完成多选" : "多选";
  if (!active) return;
  document.querySelectorAll("#expenses-timeline .exp-row").forEach((row) => {
    row.classList.toggle("is-picked", picked.has(Number(row.dataset.expId)));
  });
  $("pick-summary").textContent = picked.size ? `已选 ${picked.size} 笔 · ${sumText(pickedBills())}` : "轻点下方流水即可批量勾选";
  $("pick-all-btn").textContent = picked.size && picked.size === listed.length ? "全不选" : `全选 (${listed.length})`;
  $("pick-move-btn").disabled = $("pick-del-btn").disabled = !picked.size;
}

$("pick-btn").onclick = $("pick-exit-btn").onclick = () => setPicking(!isPicking());
$("pick-all-btn").onclick = () => {
  picked = new Set(picked.size === listed.length ? [] : listed.map((e) => e.id));
  paint();
};
$("pick-move-btn").onclick = () => {
  const ids = [...picked];
  chooseCategory(`把 ${ids.length} 笔改到哪个分类？`, "", async (category) => {
    const { changed, batch } = await post("/expenses/batch", { ids, category_id: category.id });
    finish(changed ? `${changed} 笔已改到「${category.name}」` : `本来就在「${category.name}」里`, batch);
  });
};
$("pick-del-btn").onclick = guarded(async () => {
  const bills = pickedBills();
  if (!window.confirm(`删除这 ${bills.length} 笔，共 ${sumText(bills)}？删掉的在回收站里还能找回来。`)) return;
  const { changed, batch } = await post("/expenses/batch", { ids: bills.map((e) => e.id), action: "delete" });
  finish(`已删除 ${changed} 笔`, batch);
});

function finish(text, batch) {
  closeModal();
  setPicking(false);
  offerUndo(text, batch);
  ledgerChanged();
}

function chooseCategory(title, hint, onChoose, except = null) {
  const choices = state.categories.filter((c) => c.is_active && c.id !== except);
  openModal(`
    <h3>${escapeHtml(title)}</h3>
    ${hint ? `<p class="sheet-text">${escapeHtml(hint)}</p>` : ""}
    <div class="cat-grid">
      ${choices
        .map(
          (c) => `
          <button type="button" class="cat-cell" data-do="choose" data-id="${c.id}">
            <span class="cat-squircle">${getCategoryVisual(c.name, c.icon).html}</span>
            <span class="cat-cell-name">${escapeHtml(c.name)}</span>
          </button>`
        )
        .join("")}
    </div>
    <button type="button" id="choose-cancel-btn" class="btn-outline full-width mt-14">取消</button>
  `);
  $("choose-cancel-btn").onclick = closeModal;
  onEach("choose", (id) => onChoose(choices.find((c) => c.id === Number(id))));
}

/* ================= 合并分类 ================= */

export function openMergeCategory(cat) {
  const hint = `「${cat.name}」里的账单和商户记忆都会搬过去，它自己随后停用。合错了可以撤销。`;
  chooseCategory(`把「${cat.name}」并到哪个分类？`, hint, async (target) => {
    if (!window.confirm(`把「${cat.name}」全部并入「${target.name}」？`)) return;
    const { changed, batch } = await post(`/categories/${cat.id}/merge`, { into_category_id: target.id });
    closeModal();
    offerUndo(`「${cat.name}」已并入「${target.name}」，搬了 ${changed} 笔账单`, batch);
    ledgerChanged();
  }, cat.id);
}

/* ================= 回收站 ================= */

const TRASH_PAGE = 50;

function whyDeleted(e) {
  if (e.review_kind === "refund") return "已全额退款";
  return e.duplicate_of_id ? "和另一笔重复" : "";
}

export async function openTrash() {
  let bills = [];
  const loadMore = async () => {
    const page = await api(`/api/v1/expenses?status=deleted&sort=updated&limit=${TRASH_PAGE}&offset=${bills.length}`);
    bills = bills.concat(page.expenses);
    render(page.total_count);
  };
  const render = (total) => {
    const html = `
      <h3>回收站</h3>
      <p class="sheet-text">删除、合并掉和已全额退款的账单都在这里，不计入总支出，也不会自动清空。</p>
      ${
        bills
          .map((e) => {
            const vis = getCategoryVisual(e.category_name, e.category_icon);
            return `
            <div class="rule-row trash-row">
              <div class="set-cat-left">
                <div class="stat-cat-icon" style="background:${vis.bg};color:${vis.color}">${vis.html}</div>
                <div style="min-width:0;">
                  <div>
                    <strong>${escapeHtml(billName(e))} · ${yuan(e.amount_yuan)}</strong>
                    ${whyDeleted(e) ? ` <span class="mini-tag">${whyDeleted(e)}</span>` : ""}
                  </div>
                  <div class="hint-text">${escapeHtml(`${e.occurred_at.slice(0, 10)} · ${e.user_name} · ${e.category_name}`)}</div>
                  <div class="hint-text">${when(e.updated_at)} 移除</div>
                </div>
              </div>
              <button type="button" class="btn-mini" data-do="restore" data-id="${e.id}">恢复</button>
            </div>`;
          })
          .join("") || `<p class="sheet-text">回收站是空的。</p>`
      }
      ${bills.length < total ? `<button type="button" id="trash-more-btn" class="btn-outline full-width mt-12">加载更早的</button>` : ""}`;
    openModal(html, { name: "trash" });
    if (bills.length < total) $("trash-more-btn").onclick = guarded(loadMore);
    onEach("restore", async (id) => {
      const { expense } = await post(`/expenses/${id}/restore`);
      showToast(expense.status === "active" ? "已恢复，重新计入总支出" : "已恢复到待核对，确认后才计入总支出");
      ledgerChanged();
      bills = bills.filter((e) => e.id !== expense.id);
      render(total - 1);
    });
  };
  await loadMore();
}

$("trash-btn").onclick = guarded(openTrash);
