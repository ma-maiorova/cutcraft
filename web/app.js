"use strict";
// Форма CutCraft: выбор источника, создание запуска, ожидание в очереди, ссылка на отчёт или причина сбоя.
// Все тексты из API вставляются через textContent.

const API = "/api/v1";
const STAGES = {
  input: "проверка входа", plan: "монтажёр составляет план", plan_check: "проверка плана кодом",
  review: "проверяющий оценивает план", revise: "монтажёр исправляет замечания",
  revision_check: "проверка исправления кодом", finish: "сборка отчёта",
};
const RESULTS = {
  accepted: "план принят проверяющим", demo_accepted: "план принят (демо)",
  needs_human_review: "нужна проверка человеком", failed: "запуск завершился ошибкой",
};
const MODES = {demo: "демо", scripted: "сценарные ответы", live: "live"};
const VERIFICATION = {
  verified: "текст сверен на слух", partial: "текст сверен частично", unverified: "текст не сверен на слух",
};

const $ = (id) => document.getElementById(id);
let sources = [];
let polling = null;

async function api(path, options = {}) {
  const response = await fetch(API + path, {
    credentials: "same-origin",
    headers: {"Content-Type": "application/json"},
    ...options,
  });
  if (response.status === 204) return null;
  const data = await response.json().catch(() => null);
  if (!response.ok) {
    const error = new Error(data?.error?.message || `HTTP ${response.status}`);
    error.status = response.status;
    error.code = data?.error?.code;
    throw error;
  }
  return data;
}

function show(id, visible) { $(id).hidden = !visible; }

function setText(id, text) {
  $(id).textContent = text || "";
  show(id, Boolean(text));
}

function stateText(run) {
  if (run.state === "queued") {
    return run.queue_position ? `В очереди, позиция ${run.queue_position}` : "В очереди";
  }
  if (run.state === "running") {
    return "Выполняется: " + (STAGES[run.stage] || "подготовка");
  }
  const result = RESULTS[run.result_status] || run.result_status || "нет данных";
  const seconds = run.duration_seconds != null ? `, ${Math.round(run.duration_seconds)} с` : "";
  return `Готово: ${result}${seconds}`;
}

function errorText(run) {
  if (!run.error) return "";
  return `Причина: ${run.error.message} (код ${run.error.code}${run.error.stage ? ", этап " + run.error.stage : ""})`;
}

function renderSourceInfo() {
  const source = sources.find((s) => s.source_id === $("source").value);
  const box = $("source-info");
  box.replaceChildren();
  if (!source) return;
  const line = (text) => {
    const p = document.createElement("p");
    p.textContent = text;
    box.append(p);
    return p;
  };
  const head = line(`${source.title}: ${source.segments} фрагментов, ${VERIFICATION[source.verification] || source.verification}.`);
  if (source.source_url) {
    head.append(" ");
    const a = document.createElement("a");
    a.href = source.source_url;
    a.textContent = "Источник";
    a.target = "_blank";
    a.rel = "noopener noreferrer";
    head.append(a);
  }
  line("Лицензия и авторство: " + source.usage_note);
  if (source.notes) line("Ограничения: " + source.notes);
  if (!$("task").value.trim() || $("task").dataset.example === "1") {
    $("task").value = source.example_task || "";
    $("task").dataset.example = "1";
  }
}

function reportLink(url) {
  const a = document.createElement("a");
  a.href = url;
  a.textContent = "открыть";
  a.target = "_blank";
  a.rel = "noopener";
  return a;
}

async function loadRuns() {
  const data = await api("/runs");
  const body = $("runs").querySelector("tbody");
  body.replaceChildren();
  for (const run of data.runs) {
    const row = document.createElement("tr");
    const cells = [
      run.created_at ? new Date(run.created_at).toLocaleString("ru-RU") : "",
      run.source_id || "",
      run.task || "",
      stateText(run) + (run.error ? ". " + run.error.message : ""),
    ];
    cells.forEach((text, i) => {
      const td = document.createElement("td");
      td.textContent = text;
      if (i === 2) td.className = "task";
      row.append(td);
    });
    const report = document.createElement("td");
    if (run.report_url) report.append(reportLink(run.report_url));
    row.append(report);
    body.append(row);
  }
}

function showRun(run) {
  show("current", true);
  $("run-id").textContent = run.run_id;
  $("run-state").textContent = stateText(run);
  setText("run-error", errorText(run));
  const link = $("report-link");
  if (run.report_url) {
    link.href = run.report_url;
    show("report-link", true);
  } else {
    show("report-link", false);
  }
}

function follow(runId) {
  clearTimeout(polling);
  const tick = async () => {
    try {
      const {run} = await api(`/runs/${encodeURIComponent(runId)}`);
      showRun(run);
      if (run.state === "finished") {
        $("submit").disabled = false;
        sessionStorage.removeItem("cutcraft-run");
        await loadRuns();
        return;
      }
    } catch (error) {
      setText("run-error", error.message);
    }
    polling = setTimeout(tick, 2000);
  };
  sessionStorage.setItem("cutcraft-run", runId);
  tick();
}

async function openApp() {
  const data = await api("/sources");
  sources = data.sources;
  const select = $("source");
  select.replaceChildren();
  for (const source of sources) {
    const option = document.createElement("option");
    option.value = source.source_id;
    option.textContent = source.title;
    select.append(option);
  }
  show("login", false);
  show("app", true);
  renderSourceInfo();
  await loadRuns();
  const pending = sessionStorage.getItem("cutcraft-run");
  if (pending) follow(pending);
}

async function start() {
  try {
    const health = await api("/health");
    $("mode").textContent = MODES[health.mode] || health.mode;
    $("mode").classList.add(health.mode);
    show("demo-note", health.mode === "demo");
    show("scripted-note", health.mode === "scripted");
    show("live-hint", health.mode === "live");
    setText("quota", `Сегодня ${health.live_runs_today} из ${health.daily_live_runs} живых запусков (сутки по UTC), ` +
      `одновременно идёт один, в очереди до ${health.queue_limit}.`);
    setText("problem", health.problem ? "Запуски сейчас недоступны: " + health.problem : "");
  } catch (error) {
    setText("problem", "Сервис не отвечает: " + error.message);
    return;
  }
  try {
    await openApp();
  } catch (error) {
    if (error.status === 401) {
      show("login", true);
    } else {
      setText("problem", error.message);
    }
  }
}

$("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setText("login-error", "");
  try {
    await api("/session", {method: "POST", body: JSON.stringify({access_code: $("code").value})});
    $("code").value = "";
    await openApp();
  } catch (error) {
    setText("login-error", error.message);
  }
});

$("source").addEventListener("change", renderSourceInfo);
$("task").addEventListener("input", () => { $("task").dataset.example = "0"; });

$("run-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  setText("form-error", "");
  $("submit").disabled = true;
  try {
    const {run} = await api("/runs", {
      method: "POST",
      body: JSON.stringify({source_id: $("source").value, task: $("task").value}),
    });
    showRun(run);
    follow(run.run_id);
    await loadRuns();
  } catch (error) {
    $("submit").disabled = false;
    if (error.status === 401) {
      show("app", false);
      show("login", true);
    }
    setText("form-error", error.message);
  }
});

start();
