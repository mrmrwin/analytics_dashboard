/* Общие помощники веб-интерфейса: API-вызовы, фоновые задачи (SSE), рендер. */
"use strict";

const USER_ID = window.B24_USER_ID || "";

function withUser(url) {
  if (!USER_ID) return url;
  return url + (url.includes("?") ? "&" : "?") + "user_id=" + encodeURIComponent(USER_ID);
}

async function api(url, opts) {
  const r = await fetch(withUser(url), opts);
  if (!r.ok) {
    let detail = r.statusText;
    try { const j = await r.json(); detail = j.detail || detail; } catch (e) { /* не-JSON */ }
    throw new Error(detail);
  }
  return r.json();
}

function postJson(url, body) {
  return api(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
}

async function uploadFile(url, file) {
  const fd = new FormData();
  fd.append("file", file);
  const r = await fetch(withUser(url), { method: "POST", body: fd });
  if (!r.ok) {
    let detail = r.statusText;
    try { const j = await r.json(); detail = j.detail || detail; } catch (e) { /* не-JSON */ }
    throw new Error(detail);
  }
  return r.json();
}

/* Скачивание файла (blob) — работает и внутри iframe Битрикс24 */
async function downloadFile(url, fallbackName) {
  const r = await fetch(withUser(url));
  if (!r.ok) {
    let detail = r.statusText;
    try { const j = await r.json(); detail = j.detail || detail; } catch (e) { /* не-JSON */ }
    throw new Error(detail);
  }
  const blob = await r.blob();
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = fallbackName || "file.xlsx";
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 5000);
}

/* Фоновая задача: stages → onStage, результат → onDone, ошибка → onError.
   При обрыве SSE допрашивает статус задачи опросом. */
function runJob(jobId, handlers) {
  const es = new EventSource(withUser("/api/jobs/" + jobId + "/stream"));
  let finished = false;
  const finish = (fn, arg) => { if (!finished) { finished = true; es.close(); fn && fn(arg); } };
  es.onmessage = (ev) => {
    let e;
    try { e = JSON.parse(ev.data); } catch (err) { return; }
    if (e.type === "stage") {
      if (handlers.onStage) handlers.onStage(e.text);
    } else if (e.type === "done") {
      finish(handlers.onDone, e.payload);
    } else if (e.type === "error") {
      finish(handlers.onError, new Error(e.message || "Ошибка задачи"));
    }
  };
  es.onerror = () => {
    if (finished) return;
    api("/api/jobs/" + jobId).then((snap) => {
      if (snap.status === "done") finish(handlers.onDone, snap.payload);
      else if (snap.status === "error") finish(handlers.onError, new Error(snap.error || "Ошибка задачи"));
    }).catch(() => finish(handlers.onError, new Error("Потеряна связь с сервером")));
  };
}

function esc(s) {
  const d = document.createElement("div");
  d.textContent = s == null ? "" : String(s);
  return d.innerHTML;
}

function showError(box, err) {
  box.innerHTML = '<div class="error">⚠ ' + esc(err && err.message ? err.message : err) + "</div>";
}

function showText(box, text) {
  box.innerHTML = '<pre class="result-text">' + esc(text) + "</pre>";
}

function showSuccess(box, text) {
  box.innerHTML = '<div class="success">' + esc(text) + "</div>" + box.innerHTML;
}

function setBusy(btn, busy, labelBusy) {
  if (!btn) return;
  if (busy) {
    btn.dataset.label = btn.textContent;
    btn.textContent = labelBusy || "…выполняется";
    btn.disabled = true;
  } else {
    btn.textContent = btn.dataset.label || btn.textContent;
    btn.disabled = false;
  }
}

function fmtNum(v, digits) {
  if (v == null || v === "" || Number.isNaN(Number(v))) return "—";
  return Number(v).toFixed(digits == null ? 1 : digits);
}

function fmtPct(v) {
  if (v == null) return "—";
  return (v >= 0 ? "+" : "") + Number(v).toFixed(1) + "%";
}