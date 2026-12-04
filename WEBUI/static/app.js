"use strict";

const get = (id) => document.getElementById(id);
const terminal = new Set(["completed", "partial", "failed", "cancelled"]);
const statuses = {
  queued: "待機中", checking: "動作環境を確認中", ocr: "CUDA OCR",
  waiting_for_llm: "LM Studioの準備待ち", checking_llm: "LM Studioを確認中",
  correcting: "校正を開始", stage0: "OCRデータ整理", stage1: "校正候補の抽出",
  stage2: "画像による照合", stage3: "検索可能PDFの生成・検証",
  validating: "検証結果と成果物を保存中", completed: "完了",
  partial: "一部に未判定または失敗あり", failed: "失敗", cancelled: "中断",
};
const artifactNames = {
  corrected_pdf: "検索可能PDF", corrected_txt: "校正済みTXT", corrected_json: "校正済みJSON",
  raw_txt: "初期OCRのTXT", validation_report: "検証レポート", pipeline_report: "実行レポート",
};

let files = [];
let selected = window.location.hash.slice(1);
let recentJobs = [];
let sending = false;
let generation = 0;
let lastResults = "";
let lastProgress = "";
const defaultLocalURL = "http://127.0.0.1:1234/v1";
const settingsKey = "ndlocr-gui-api";
const themeKey = "ndlocr-gui-theme";
const workflowNames = ["初期OCR", "誤認識候補の抽出", "AI画像校正", "PDF生成・検証"];

function applyTheme(theme) {
  const root = document.documentElement;
  root.dataset.theme = theme;
  document.querySelector('meta[name="color-scheme"]').content = theme;
  document.querySelector('meta[name="theme-color"]').content = getComputedStyle(root).getPropertyValue("--canvas").trim();
  for (const mode of ["light", "dark"]) {
    get(`theme-${mode}`).setAttribute("aria-pressed", String(theme === mode));
  }
}

function setupTheme() {
  let theme = document.documentElement.dataset.theme;
  try {
    const savedTheme = localStorage.getItem(themeKey);
    if (savedTheme === "light" || savedTheme === "dark") theme = savedTheme;
  } catch {
    // The browser may disable local storage.
  }
  applyTheme(theme);
  for (const mode of ["light", "dark"]) {
    get(`theme-${mode}`).addEventListener("click", () => {
      applyTheme(mode);
      try {
        localStorage.setItem(themeKey, mode);
      } catch {
        // Switching still works for this page.
      }
    });
  }
}

async function request(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

function post(url, body) {
  return request(url, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-NDLOCR": "1"},
    body: JSON.stringify(body),
  });
}

function message(text) {
  get("action-message").textContent = text;
  get("action-message").hidden = !text;
}

function settings() {
  return {
    api_mode: get("api-mode").value,
    base_url: get("base-url").value, model: get("model").value.trim(),
    api_key: get("api-key").value, allow_external: get("allow-external").checked,
    dpi: Number(get("dpi").value), output: get("output").value,
  };
}

function showAPIMode() {
  const external = get("api-mode").value === "external";
  get("external-consent").hidden = !external;
  get("local-ocr-hint").hidden = external;
  get("model-hint").textContent = external ? "画像入力に対応するモデルIDを指定してください。" :
    "auto はロード済みの画像入力対応モデルを1つ選びます。";
  get("base-url").placeholder = external ? "https://api.example.com/v1" : defaultLocalURL;
  get("allow-external").checked = false;
  get("lm-status").hidden = true;
}

function loadAPISettings() {
  try {
    const saved = JSON.parse(localStorage.getItem(settingsKey));
    if (!saved || !["local", "external"].includes(saved.api_mode)) return;
    get("api-mode").value = saved.api_mode;
    get("base-url").value = saved.base_url;
    get("model").value = saved.model;
    get("api-settings").open = true;
    showAPIMode();
  } catch {
    // The browser may disable local storage.
  }
}

function rememberAPISettings(config) {
  const {api_mode, base_url, model} = config;
  try {
    localStorage.setItem(settingsKey, JSON.stringify({api_mode, base_url, model}));
  } catch {
    // The browser may disable local storage.
  }
}

async function checkLM() {
  const button = get("check-lm");
  const status = get("lm-status");
  button.disabled = true;
  status.hidden = false;
  status.textContent = "モデルを確認しています…";
  try {
    const config = settings();
    const result = await post("/api/lm", config);
    if (config.base_url !== get("base-url").value || config.api_mode !== get("api-mode").value
        || config.model !== get("model").value.trim() || config.api_key !== get("api-key").value) return;
    rememberAPISettings(config);
    status.textContent = `利用可能なモデル：${result.model}`;
  } catch (error) {
    status.textContent = error.message;
  } finally {
    button.disabled = false;
  }
}

function updateButtons() {
  const busy = sending || recentJobs.some((job) => !terminal.has(job.status));
  get("start").disabled = busy || !files.length;
  get("check").disabled = busy;
}

function showFiles(incoming) {
  const pdfs = [...incoming].filter((file) => /\.pdf$/i.test(file.name));
  files = pdfs;
  get("file-list").replaceChildren(...pdfs.map((file) => {
    const item = document.createElement("li");
    item.textContent = file.name;
    return item;
  }));
  get("file-list").hidden = !pdfs.length;
  message(pdfs.length === incoming.length ? "" : "PDFファイルを選択してください。");
  updateButtons();
}

function selectJob(id) {
  if (id !== selected) {
    generation += 1;
    selected = id;
    lastResults = "";
    lastProgress = "";
    get("retry-key").value = "";
  }
  history.replaceState(null, "", id ? `#${id}` : "/");
  get("job-select").value = id;
}

function renderResults(results) {
  const serialized = JSON.stringify(results);
  if (serialized === lastResults) return;
  lastResults = serialized;
  get("results").hidden = !results.length;
  get("results").replaceChildren(...results.map((result) => {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    title.textContent = result.file;
    const detail = document.createElement("p");
    const status = {completed: "検証済み", partial: "検証済み・未判定行あり", failed: "失敗"}[result.status];
    const unresolved = result.unresolved ? `（未判定 ${result.unresolved} 行）` : "";
    detail.textContent = status + unresolved + (result.message ? ` — ${result.message}` : "");
    item.append(title, detail);
    for (const [type, url] of Object.entries(result.outputs)) {
      const link = document.createElement("a");
      link.href = url;
      link.textContent = artifactNames[type] || type;
      item.append(link);
    }
    return item;
  }));
}

function renderProgress(progress) {
  get("workflow").hidden = !progress;
  if (!progress) return;
  const serialized = JSON.stringify(progress);
  if (lastProgress === serialized) return;
  lastProgress = serialized;
  get("overall-percent").textContent = `${progress.percent}%`;
  get("overall-progress").value = progress.percent;
  get("workflow-steps").replaceChildren(...workflowNames.map((name, index) => {
    const active = index === progress.step;
    const done = progress.done[index];
    const complete = done === progress.total;
    const counter = active && progress.counter;
    const row = document.createElement("li");
    row.className = "workflow-step";
    row.dataset.state = complete ? "complete" : active ? "active" : "pending";
    if (active) row.setAttribute("aria-current", "step");
    const title = document.createElement("span");
    title.className = "workflow-step-title";
    title.textContent = name;
    const detail = document.createElement("span");
    detail.className = "workflow-step-detail";
    const label = complete ? "完了" : active ? "処理中" : done ? "一部完了" : "未完了";
    const documents = progress.total > 1 ? ` · ${done}/${progress.total} PDF` : "";
    detail.textContent = label + documents;
    row.append(title, detail);
    if (active) {
      const bar = document.createElement("progress");
      bar.setAttribute("aria-label", name);
      if (counter) {
        const percent = Math.floor(100 * counter.done / counter.total);
        bar.max = counter.total;
        bar.value = counter.done;
        detail.textContent = `${counter.done}/${counter.total} ${counter.unit} · ${percent}%`;
      }
      row.append(bar);
    }
    return row;
  }));
}

function statusLabel(job) {
  const external = {waiting_for_llm: "外部APIの確認待ち", checking_llm: "外部APIを確認中"};
  return (job.api_mode === "external" && external[job.status]) || statuses[job.status] || job.status;
}

function renderJob(job) {
  const active = !terminal.has(job.status);
  const deferred = ["stage3", "validating"].includes(job.status);
  const cancelLabel = deferred ? "検証・保存の完了後に中断します。" : "中断処理中";
  const status = statusLabel(job) + (job.cancel_requested ? "・中断を要求済み" : "");
  if (get("status").textContent !== status) get("status").textContent = status;
  get("status").dataset.status = job.status;
  const documentNumber = job.total > 1 && job.current ? `PDF ${job.current} / ${job.total}　` : "";
  get("progress-label").textContent = active && job.file ? documentNumber + job.file : "";
  get("check-progress").hidden = !job.check || !active;
  renderProgress(job.progress);
  const checked = job.check && job.status === "completed" ? "依存関係、日本語フォント、4つのCUDAモデルを確認しました。" : "";
  get("job-message").textContent = job.cancel_requested ? cancelLabel : job.message || checked;
  get("resume").hidden = job.status !== "waiting_for_llm" || job.cancel_requested;
  get("cancel").hidden = !active || job.cancel_requested;
  get("cancel").textContent = deferred ? "検証・保存後に中断" : "中断";
  get("retry").hidden = active || job.check;
  get("retry-auth").hidden = active || job.check || !job.requires_api_key;
  get("retry-endpoint").textContent = job.requires_api_key ? job.settings.LLM_BASE_URL : "";
  const log = get("log");
  if (log.textContent !== (job.log || "")) {
    const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 20;
    log.textContent = job.log || "";
    if (follow) log.scrollTop = log.scrollHeight;
  }
  renderResults(job.results);
}

async function refresh() {
  const currentGeneration = generation;
  const jobs = await request("/api/jobs");
  if (generation !== currentGeneration) return;
  if (JSON.stringify(jobs) !== JSON.stringify(recentJobs)) {
    get("job-select").replaceChildren(...jobs.map((job) => {
      const option = document.createElement("option");
      option.value = job.id;
      const label = job.check ? "動作環境の確認" : job.files.join("、");
      option.textContent = `${job.created.replace("T", " ").slice(0, 19)} · ${label} · ${statusLabel(job)}`;
      return option;
    }));
  }
  recentJobs = jobs;
  updateButtons();
  get("empty").hidden = jobs.length > 0;
  get("job-view").hidden = !jobs.length;
  if (!jobs.length) return;
  const active = jobs.find((job) => !terminal.has(job.status));
  const current = jobs.some((job) => job.id === selected) ? selected : (active || jobs[0]).id;
  selectJob(current);
  const job = await request(`/api/jobs/${current}`);
  if (current === selected) {
    get("connection").textContent = "";
    renderJob(job);
  }
}

async function poll() {
  try {
    await refresh();
    get("connection").textContent = "";
  } catch (error) {
    get("connection").textContent = "接続を再確認しています";
  } finally {
    setTimeout(poll, 1200);
  }
}

async function submitJob(check) {
  if (sending) return;
  sending = true;
  updateButtons();
  message("");
  try {
    const config = settings();
    if (!check) {
      if (config.api_mode === "external" && !config.allow_external) {
        get("api-settings").open = true;
        get("allow-external").focus();
        throw new Error("外部APIへ送るデータを確認してください。");
      }
      const selection = [...files];
      if (selection.length > 100) throw new Error("PDFを100件以内にしてください。");
      config.uploads = [];
      get("upload-progress").hidden = false;
      for (const [index, file] of selection.entries()) {
        message(`PDFを保存中（${index + 1} / ${selection.length}）`);
        const saved = await request(`/api/uploads?name=${encodeURIComponent(file.name)}`, {
          method: "POST", headers: {"X-NDLOCR": "1"}, body: file,
        });
        config.uploads.push(saved.id);
      }
    }
    const job = await post(check ? "/api/check" : "/api/jobs", check ? {} : config);
    if (!check) {
      rememberAPISettings(config);
      get("api-key").value = "";
      get("allow-external").checked = false;
    }
    selectJob(job.id);
    message("");
    await refresh();
  } catch (error) {
    message(error.message);
  } finally {
    get("upload-progress").hidden = true;
    sending = false;
    updateButtons();
  }
}

async function command(action) {
  const button = get(action);
  button.disabled = true;
  message("");
  try {
    const body = action === "retry" && !get("retry-auth").hidden ? {api_key: get("retry-key").value} : {};
    const result = await post(`/api/jobs/${selected}/${action}`, body);
    if (result.id) selectJob(result.id);
    await refresh();
  } catch (error) {
    message(error.message);
  } finally {
    button.disabled = false;
  }
}

get("pdf-files").addEventListener("change", (event) => showFiles(event.target.files));
const drop = get("drop-area");
drop.addEventListener("dragover", (event) => {
  event.preventDefault();
  drop.classList.add("dragging");
});
drop.addEventListener("dragleave", () => drop.classList.remove("dragging"));
drop.addEventListener("drop", (event) => {
  event.preventDefault();
  drop.classList.remove("dragging");
  showFiles(event.dataTransfer.files);
});
get("submit-job").addEventListener("submit", (event) => {
  event.preventDefault();
  submitJob(false);
});
get("api-mode").addEventListener("change", () => {
  const external = get("api-mode").value === "external";
  get("base-url").value = external ? "" : defaultLocalURL;
  get("model").value = external ? "" : "auto";
  get("api-key").value = "";
  showAPIMode();
});
for (const field of ["base-url", "model", "api-key"]) {
  get(field).addEventListener("input", () => {
    get("lm-status").hidden = true;
    if (field !== "api-key") get("allow-external").checked = false;
  });
}
get("check-lm").addEventListener("click", checkLM);
get("check").addEventListener("click", () => submitJob(true));
get("job-select").addEventListener("change", (event) => {
  selectJob(event.target.value);
  refresh().catch((error) => message(error.message));
});
for (const action of ["resume", "cancel", "retry"]) {
  get(action).addEventListener("click", () => command(action));
}
setupTheme();
loadAPISettings();
poll();
