/**
 * 记账页语音录制与双模式入账（直接异步入收件箱 / 先预览确认再入账）
 * 纯原生 MediaRecorder，零外部依赖，兼容 iOS Safari / 主屏幕 PWA 与桌面浏览器。
 */
import { $, AuthError, api, closeModal, escapeHtml, guarded, isModalOpen, openModal, showToast, state, todayStr } from "./core.js";
import { ledgerChanged, offerUndo, yuan } from "./parts.js";

const MAX_VOICE_SECONDS = 60;
const MIN_VOICE_MS = 600;
const MIME_CANDIDATES = [
  "audio/mp4",
  "audio/webm;codecs=opus",
  "audio/webm",
  "audio/ogg;codecs=opus",
  "audio/ogg",
];

function pickMimeType() {
  if (typeof MediaRecorder === "undefined" || !MediaRecorder.isTypeSupported) return "";
  return MIME_CANDIDATES.find((m) => MediaRecorder.isTypeSupported(m)) || "";
}

function fileNameForMime(mime = "") {
  const m = mime.toLowerCase();
  if (m.includes("webm")) return "voice.webm";
  if (m.includes("ogg")) return "voice.ogg";
  if (m.includes("wav")) return "voice.wav";
  if (m.includes("mpeg") || m.includes("mp3")) return "voice.mp3";
  return "voice.m4a";
}

function voiceRequestId(prefix) {
  return `${prefix}_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
}

function formatSec(sec) {
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

export function initVoiceRecorder({ onDirectQueued = () => {}, onConfirmed = () => {}, onOpenRecord = () => {} } = {}) {
  const startBtn = $("voice-start-btn");
  const cancelBtn = $("voice-cancel-btn");
  const sendBtn = $("voice-send-btn");
  if (!startBtn || !cancelBtn || !sendBtn) return;

  let stream = null;
  let recorder = null;
  let chunks = [];
  let startedAt = 0;
  let timerId = null;
  let finishAction = "cancel";
  let starting = false;

  const stopTracks = () => {
    if (stream) {
      stream.getTracks().forEach((t) => t.stop());
      stream = null;
    }
  };

  const setRecordingUi = (on) => {
    $("inbox-drop-bar")?.classList.toggle("is-recording", on);
    $("keypad")?.classList.toggle("hidden", on);
    $("voice-rec-bar")?.classList.toggle("hidden", !on);
  };

  const clearTimer = () => {
    if (timerId) {
      clearInterval(timerId);
      timerId = null;
    }
  };

  const isRecording = () => Boolean(recorder && recorder.state !== "inactive");

  const finishRecording = (action) => {
    finishAction = action;
    clearTimer();
    if (isRecording()) {
      try {
        recorder.stop();
      } catch {
        recorder = null;
        stopTracks();
        setRecordingUi(false);
      }
    } else {
      recorder = null;
      stopTracks();
      setRecordingUi(false);
    }
  };

  startBtn.addEventListener("click", async () => {
    if (starting || isRecording()) return;
    if (!window.isSecureContext) {
      showToast("浏览器要求在 HTTPS 网址（或本机 localhost）下才能使用麦克风");
      return;
    }
    if (!navigator.mediaDevices?.getUserMedia || typeof MediaRecorder === "undefined") {
      showToast("当前浏览器不支持网页语音录制");
      return;
    }

    starting = true;
    try {
      const mediaStream = await navigator.mediaDevices.getUserMedia({ audio: true });
      // 等用户点完系统授权框时，如果已经切走页面或退到后台，立刻关掉麦克风不开始录
      if (document.visibilityState !== "visible" || !document.querySelector("#tab-record.active")) {
        mediaStream.getTracks().forEach((t) => t.stop());
        return;
      }
      stream = mediaStream;
      const preferredMime = pickMimeType();
      chunks = [];
      const rec = preferredMime ? new MediaRecorder(stream, { mimeType: preferredMime }) : new MediaRecorder(stream);
      recorder = rec;

      rec.ondataavailable = (ev) => {
        if (ev.data && ev.data.size > 0) chunks.push(ev.data);
      };

      rec.onerror = () => {
        finishRecording("cancel");
        showToast("录音被系统中断，请重试");
      };

      stream.getAudioTracks().forEach((track) => {
        track.addEventListener("ended", () => {
          if (recorder === rec && rec.state !== "inactive") {
            finishRecording("cancel");
          }
        });
      });

      rec.onstop = () => {
        const elapsedMs = Date.now() - startedAt;
        const actualType = rec.mimeType || preferredMime || "audio/mp4";
        if (recorder === rec) recorder = null;
        stopTracks();
        setRecordingUi(false);
        if (finishAction !== "send") {
          chunks = [];
          return;
        }
        if (elapsedMs < MIN_VOICE_MS || !chunks.length) {
          chunks = [];
          showToast("说话时间太短，未发送");
          return;
        }
        const blob = new Blob(chunks, { type: actualType });
        chunks = [];
        if (!blob.size) {
          showToast("没有录到声音，请重试");
          return;
        }
        handleRecordedVoice(blob, fileNameForMime(actualType));
      };

      startedAt = Date.now();
      finishAction = "cancel";
      const isConfirm = state.actor?.voice_mode === "confirm" && state.ai?.recognizer === "model";
      const baseHint = isConfirm ? "正在听，说完先核对" : "正在听，说完点右侧入账";
      $("voice-rec-timer").textContent = "0:00";
      $("voice-rec-hint").textContent = baseHint;
      sendBtn.textContent = isConfirm ? "说完了 · 去核对" : "说完了 · 入账";
      setRecordingUi(true);
      rec.start();

      timerId = setInterval(() => {
        if (document.visibilityState !== "visible" || !document.querySelector("#tab-record.active")) {
          finishRecording("cancel");
          return;
        }
        const sec = Math.floor((Date.now() - startedAt) / 1000);
        $("voice-rec-timer").textContent = formatSec(sec);
        const left = MAX_VOICE_SECONDS - sec;
        if (left <= 0) {
          finishRecording("send");
        } else if (left <= 10) {
          $("voice-rec-hint").textContent = `还剩 ${left} 秒自动发送`;
        } else {
          $("voice-rec-hint").textContent = baseHint;
        }
      }, 250);
    } catch (err) {
      stopTracks();
      setRecordingUi(false);
      if (err?.name === "NotAllowedError" || err?.name === "PermissionDeniedError") {
        showToast("未获得麦克风权限，请在浏览器或系统设置中允许访问麦克风");
      } else if (err?.name === "NotFoundError") {
        showToast("未检测到可用的麦克风");
      } else {
        showToast(err?.message || "无法启动录音，请检查麦克风权限");
      }
    } finally {
      starting = false;
    }
  });

  cancelBtn.addEventListener("click", () => finishRecording("cancel"));
  sendBtn.addEventListener("click", () => finishRecording("send"));

  // 切后台/锁屏、切走记账 Tab、退出登录、关闭网页或按 Esc 时立即终止并释放麦克风，绝不在后台偷录自动发
  window.addEventListener("pagehide", () => finishRecording("cancel"));
  document.addEventListener("signed-out", () => finishRecording("cancel"));
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState !== "visible" && isRecording()) finishRecording("cancel");
  });
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (btn.dataset.tab !== "tab-record" && isRecording()) finishRecording("cancel");
    });
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && isRecording()) {
      e.preventDefault();
      finishRecording("cancel");
    }
  });

  async function submitDirectVoice(blob, fileName, reqId = voiceRequestId("voc")) {
    const fd = new FormData();
    fd.append("audio", blob, fileName);
    fd.append("request_id", reqId);
    const res = await api("/api/v1/inbox", { method: "POST", body: fd });
    showToast(res.message || "语音已收进收件箱，后台识别中");
    onDirectQueued(res.job_id);
  }

  async function sendDirectWithRetry(blob, fileName, reqId = voiceRequestId("voc")) {
    try {
      await submitDirectVoice(blob, fileName, reqId);
    } catch (err) {
      if (err instanceof AuthError) return;
      showToast(
        err?.message || "语音上传失败，请稍后重试",
        "重试上传",
        () => sendDirectWithRetry(blob, fileName, reqId),
        15000
      );
    }
  }

  function handleRecordedVoice(blob, fileName) {
    const wantConfirm = state.actor?.voice_mode === "confirm";
    if (!wantConfirm || state.ai?.recognizer !== "model") {
      sendDirectWithRetry(blob, fileName);
      return;
    }
    openVoiceConfirmFlow(blob, fileName);
  }

  function openVoiceConfirmFlow(blob, fileName) {
    const audioUrl = URL.createObjectURL(blob);
    let cancelled = false;
    let revoked = false;
    let lastFailedConfirm = null; // { fingerprint, requestId }

    const revokeAudio = () => {
      if (!revoked) {
        revoked = true;
        URL.revokeObjectURL(audioUrl);
        document.removeEventListener("signed-out", revokeAudio);
      }
    };
    document.addEventListener("signed-out", revokeAudio);

    const cleanupAndClose = () => {
      cancelled = true;
      revokeAudio();
      closeModal();
    };

    const attachAudioSrc = () => {
      const player = $("voice-preview-audio");
      if (player) player.src = audioUrl;
    };

    const runPreview = async () => {
      cancelled = false;
      openModal(
        `
        <h3>正在识别语音…</h3>
        <div class="voice-preview-box">
          <div class="voice-preview-head">原始录音（等待 AI 听写与归类）</div>
          <audio id="voice-preview-audio" controls preload="metadata" class="voice-audio-player"></audio>
        </div>
        <div class="btn-row mt-14">
          <button type="button" id="voice-confirm-cancel-btn" class="btn-outline full-width">取消，不记了</button>
        </div>
        `,
        { name: "voice-confirm", sticky: true }
      );
      attachAudioSrc();
      $("voice-confirm-cancel-btn").onclick = cleanupAndClose;

      try {
        const fd = new FormData();
        fd.append("audio", blob, fileName);
        const preview = await api("/api/v1/inbox/voice-preview", { method: "POST", body: fd });
        if (cancelled || !isModalOpen("voice-confirm")) {
          revokeAudio();
          return;
        }
        renderEditableConfirm(preview);
      } catch (err) {
        if (cancelled || !isModalOpen("voice-confirm")) {
          revokeAudio();
          return;
        }
        renderPreviewError(err?.message || "语音识别暂时失败");
      }
    };

    const renderPreviewError = (errMsg) => {
      openModal(
        `
        <h3>语音识别暂未成功</h3>
        <div class="voice-preview-box">
          <div class="voice-preview-head">刚才录下的语音仍在，可重试或先存入收件箱后台自动识别</div>
          <audio id="voice-preview-audio" controls preload="metadata" class="voice-audio-player"></audio>
        </div>
        <p class="form-error">${escapeHtml(errMsg)}</p>
        <div class="btn-row mt-14">
          <button type="button" id="voice-retry-preview-btn" class="btn-primary" style="flex:1;">重试识别</button>
          <button type="button" id="voice-fallback-queue-btn" class="btn-outline" style="flex:1;">先存收件箱</button>
          <button type="button" id="voice-confirm-cancel-btn" class="btn-outline">放弃</button>
        </div>
        `,
        { name: "voice-confirm", sticky: true }
      );
      attachAudioSrc();
      $("voice-retry-preview-btn").onclick = () => runPreview();
      $("voice-fallback-queue-btn").onclick = guarded(async () => {
        await submitDirectVoice(blob, fileName);
        cleanupAndClose();
      });
      $("voice-confirm-cancel-btn").onclick = cleanupAndClose;
    };

    const renderEditableConfirm = (preview) => {
      const activeCats = state.categories.filter((c) => c.is_active);
      const defCat = activeCats.find((c) => c.id === state.selectedCatId) || activeCats[0];
      const today = todayStr();
      const transcript = preview.transcript || "";

      const toRow = (it) => {
        const initDate = (it.occurred_at || today).slice(0, 10);
        const rawNote = (it.note || "").trim();
        const rawMerchant = (it.merchant || "").trim();
        const combined =
          rawMerchant && rawNote && !rawNote.includes(rawMerchant) && !rawMerchant.includes(rawNote)
            ? `${rawMerchant} ${rawNote}`
            : rawNote || rawMerchant;
        return {
          amount: it.amount_yuan ? String(it.amount_yuan) : "",
          category_id: it.category_id || defCat?.id || 0,
          note: combined,
          origDisplayNote: combined,
          origRawNote: rawNote,
          merchant: rawMerchant,
          date: initDate,
          origDate: initDate,
          time: it.has_clock ? (it.occurred_at || "").slice(11, 19) : "",
        };
      };
      const rows = (preview.items || []).map(toRow);
      // 听到了但不算支出的：退款确认后去扣，转账、收入不记。都要列出来，不能悄悄略过
      const skipped = [...(preview.skipped || [])];
      const hasRefund = () => skipped.some((it) => it.tx_type === "refund");
      if (!rows.length && !skipped.length) {
        rows.push({
          amount: "",
          category_id: defCat?.id || 0,
          note: transcript.slice(0, 20),
          origDisplayNote: transcript.slice(0, 20),
          origRawNote: transcript.slice(0, 20),
          merchant: "",
          date: today,
          origDate: today,
          time: "",
        });
      }

      const syncRowsFromDom = () => {
        const container = $("voice-confirm-rows");
        if (!container) return;
        container.querySelectorAll(".voice-confirm-item").forEach((el, idx) => {
          if (!rows[idx]) return;
          rows[idx].amount = el.querySelector('[data-field="amount"]').value.trim();
          rows[idx].category_id = Number(el.querySelector('[data-field="category"]').value);
          rows[idx].note = el.querySelector('[data-field="note"]').value.trim();
          const newDate = el.querySelector('[data-field="date"]').value || today;
          if (newDate !== rows[idx].origDate) rows[idx].time = "";
          rows[idx].date = newDate;
        });
      };

      const drawRows = () => {
        const container = $("voice-confirm-rows");
        if (!container) return;
        container.innerHTML = rows
          .map((r, idx) => {
            const catOpts = activeCats
              .map((c) => `<option value="${c.id}" ${c.id === r.category_id ? "selected" : ""}>${escapeHtml(c.name)}</option>`)
              .join("");
            return `
              <div class="voice-confirm-item" data-idx="${idx}">
                <div class="voice-confirm-top">
                  <input type="number" inputmode="decimal" step="0.01" data-field="amount" value="${escapeHtml(r.amount)}" placeholder="金额 (元)" aria-label="金额" />
                  <select data-field="category" aria-label="分类">${catOpts}</select>
                  <button type="button" class="voice-remove-btn" data-remove-idx="${idx}" title="移除这一笔" ${rows.length <= 1 && !hasRefund() ? "disabled" : ""}>×</button>
                </div>
                <div class="voice-confirm-bottom">
                  <input type="text" data-field="note" value="${escapeHtml(r.note)}" placeholder="物品或用途备注" aria-label="备注" />
                  <input type="date" data-field="date" value="${escapeHtml(r.date)}" max="${today}" aria-label="日期" />
                </div>
              </div>`;
          })
          .join("");

        container.querySelectorAll("[data-remove-idx]").forEach((btn) => {
          btn.onclick = () => {
            if (rows.length <= 1 && !hasRefund()) return;
            syncRowsFromDom();
            rows.splice(Number(btn.dataset.removeIdx), 1);
            drawRows();
          };
        });
        $("voice-confirm-submit-btn").disabled = !rows.length && !hasRefund();
      };

      const drawSkipped = () => {
        const container = $("voice-confirm-skipped");
        container.innerHTML = skipped
          .map((it, idx) => {
            const isRefund = it.tx_type === "refund";
            const isPlus = isRefund || it.tx_type === "income";
            return `
              <div class="record-row">
                <button type="button" class="record-main" disabled>
                  <strong>${escapeHtml(it.note || it.merchant || "没说是什么")}</strong>
                  <span class="hint-text">${escapeHtml(it.reason)}</span>
                </button>
                <div class="record-side">
                  <span class="record-amt ${isPlus ? "is-plus" : ""}">${isPlus ? "+" : ""}${yuan(it.amount_yuan)}</span>
                  <button type="button" class="btn-mini" data-skipped-idx="${idx}">${isRefund ? "不用扣" : "还是记上"}</button>
                </div>
              </div>`;
          })
          .join("");
        container.querySelectorAll("[data-skipped-idx]").forEach((btn) => {
          btn.onclick = () => {
            syncRowsFromDom();
            const [it] = skipped.splice(Number(btn.dataset.skippedIdx), 1);
            if (it.tx_type !== "refund") rows.push(toRow(it));
            drawSkipped();
            drawRows();
          };
        });
      };

      const heardLine = transcript
        ? `听写：「${escapeHtml(transcript)}」`
        : "没听出清晰原话，可直接在下方填写金额入账";
      const emptyHint = rows.length && !preview.items?.length
        ? `<p class="sheet-text">语音里没听出具体金额，你可以直接补上金额入账，或点取消重说。</p>`
        : "";

      openModal(
        `
        <h3>核对语音账单</h3>
        <div class="voice-preview-box">
          <div class="voice-preview-head">${heardLine}</div>
          <audio id="voice-preview-audio" controls preload="metadata" class="voice-audio-player"></audio>
        </div>
        ${emptyHint}
        <div id="voice-confirm-rows" class="voice-confirm-list"></div>
        <button type="button" id="voice-add-row-btn" class="btn-ghost full-width">+ 再加一笔</button>
        <div id="voice-confirm-skipped"></div>
        <div class="btn-row mt-12">
          <button type="button" id="voice-confirm-submit-btn" class="btn-primary" style="flex:1;">确认入账</button>
          <button type="button" id="voice-confirm-cancel-btn" class="btn-outline">取消</button>
        </div>
        `,
        { name: "voice-confirm", sticky: true }
      );
      attachAudioSrc();
      drawSkipped();
      drawRows();

      $("voice-add-row-btn").onclick = () => {
        syncRowsFromDom();
        rows.push({
          amount: "",
          category_id: defCat?.id || 0,
          note: "",
          origDisplayNote: "",
          origRawNote: "",
          merchant: "",
          date: today,
          origDate: today,
          time: "",
        });
        drawRows();
      };

      $("voice-confirm-cancel-btn").onclick = cleanupAndClose;

      $("voice-confirm-submit-btn").onclick = guarded(async () => {
        syncRowsFromDom();
        const items = [];
        for (let i = 0; i < rows.length; i++) {
          const r = rows[i];
          const amt = Number(r.amount);
          if (!r.amount || Number.isNaN(amt) || amt <= 0) {
            showToast(`请填写第 ${i + 1} 笔的金额（需大于 0）`);
            return;
          }
          const hasClock = Boolean(r.time);
          const occurredAt =
            r.date === today && !hasClock ? undefined : `${r.date} ${r.time || "12:00:00"}`;
          let finalNote = r.note;
          let finalMerchant = "";
          if (r.merchant) {
            if (r.note === r.origDisplayNote) {
              finalMerchant = r.merchant;
              finalNote = r.origRawNote;
            } else if (r.note.startsWith(`${r.merchant} `)) {
              finalMerchant = r.merchant;
              finalNote = r.note.slice(r.merchant.length).trim();
            } else if (r.note === r.merchant) {
              finalMerchant = r.merchant;
              finalNote = "";
            }
          }
          items.push({
            amount_yuan: amt,
            category_id: r.category_id,
            note: finalNote,
            merchant: finalMerchant,
            occurred_at: occurredAt,
            has_clock: hasClock,
          });
        }

        const fingerprint = JSON.stringify([transcript, items, skipped]);
        const reqId =
          lastFailedConfirm?.fingerprint === fingerprint ? lastFailedConfirm.requestId : voiceRequestId("vcfm");

        const btn = $("voice-confirm-submit-btn");
        btn.disabled = true;
        btn.textContent = "入账中…";
        try {
          const fd = new FormData();
          fd.append("audio", blob, fileName);
          fd.append("transcript", transcript);
          fd.append("items", JSON.stringify(items));
          fd.append("skipped", JSON.stringify(skipped));
          fd.append("request_id", reqId);
          const res = await api("/api/v1/inbox/voice-confirm", { method: "POST", body: fd });
          lastFailedConfirm = null;
          cleanupAndClose();
          const exps = res.expenses || [];
          const sumYuan = exps.reduce((s, x) => s + Number(x.amount_yuan || 0), 0);
          let msg = [
            exps.length === 1 && `语音已记 · ${exps[0].note || exps[0].category_name} ${yuan(exps[0].amount_yuan)}`,
            exps.length > 1 && `语音已记 ${exps.length} 笔 · 共 ${yuan(sumYuan)}`,
            res.refunds_matched && `${res.refunds_matched} 笔有退款`,
            res.refunds_unmatched && `${res.refunds_unmatched} 笔退款没找到原来那笔`,
          ]
            .filter(Boolean)
            .join("，");
          const dup = exps.find((x) => x.possible_duplicates?.length)?.possible_duplicates?.[0];
          if (dup) {
            const what = dup.note || dup.merchant || dup.category_name;
            msg += `\n当天已有一笔同额「${what}」，${res.refunds_unmatched ? "看看是不是记重了" : "重复可撤销"}`;
          }
          // 退款没对上的，要去识别记录里指明是哪一笔
          if (res.refunds_unmatched) showToast(msg, "查看", () => onOpenRecord(res.job_id), 8000);
          else offerUndo(msg || "退款之前已经处理过了，没有重复扣", res.batch);
          onConfirmed(res);
          ledgerChanged();
        } catch (err) {
          lastFailedConfirm = { fingerprint, requestId: reqId };
          btn.disabled = false;
          btn.textContent = "确认入账";
          throw err;
        }
      });
    };

    runPreview();
  }
}
