const $ = (id) => document.getElementById(id);
const repo = $("repository"), workflow = $("workflow");
const analyzeButton = $("analyze"), startButton = $("start"), stopButton = $("stop");
let analyzed = false, poller = null, lastLogCount = 0;

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? {"Content-Type": "application/json"} : {},
    body: body ? JSON.stringify(body) : undefined
  });
  const data = await response.json();
  if (!response.ok || data.ok === false) throw new Error(data.error || "Wystąpił błąd.");
  return data;
}
function currentInput() { return {repository: repo.value.trim(), workflow: workflow.value}; }
function invalidate() { analyzed = false; startButton.disabled = true; $("analysis").classList.add("hidden"); }
repo.addEventListener("input", invalidate);
workflow.addEventListener("input", invalidate);

analyzeButton.addEventListener("click", async () => {
  analyzeButton.disabled = true;
  analyzeButton.textContent = "Analizuję…";
  try {
    const data = await api("/api/analyze", currentInput());
    const box = $("analysis");
    box.replaceChildren();
    const title = document.createElement("strong");
    title.className = "ok";
    title.textContent = "✓ " + data.name + " — " + data.repository;
    box.append(title);
    const count = document.createElement("p");
    count.textContent = "Plan: " + data.plan.length + " kroków, w tym " + data.plan.filter(x => x.kind === "command").length + " komend do wykonania.";
    box.append(count);
    if (data.unsupported.length) {
      const warning = document.createElement("p");
      warning.className = "bad";
      warning.textContent = "Wykryto nieobsługiwane kroki:";
      box.append(warning);
      const list = document.createElement("ul");
      data.unsupported.forEach(item => { const li = document.createElement("li"); li.textContent = item; list.append(li); });
      box.append(list);
      analyzed = false;
    } else {
      const ok = document.createElement("p");
      ok.className = "ok";
      ok.textContent = "Workflow mieści się w obsługiwanym zakresie. Przed uruchomieniem upewnij się, że ufasz kodowi repozytorium.";
      box.append(ok);
      analyzed = true;
    }
    box.classList.remove("hidden");
    startButton.disabled = !analyzed;
  } catch (error) { showError(error.message); }
  finally { analyzeButton.disabled = false; analyzeButton.textContent = "⌕ Analizuj workflow"; }
});

startButton.addEventListener("click", async () => {
  startButton.disabled = true;
  try {
    const data = await api("/api/start", currentInput());
    $("job-id").textContent = "JOB " + data.job_id;
    $("logs").textContent = "Uruchamiam…";
    lastLogCount = 0;
    stopButton.disabled = false;
    setStatus("RUNNING");
    beginPolling();
  } catch (error) { showError(error.message); startButton.disabled = false; }
});
stopButton.addEventListener("click", async () => {
  stopButton.disabled = true;
  try { await api("/api/stop", {}); }
  catch (error) { showError(error.message); }
});

function showError(message) {
  const box = $("analysis");
  box.replaceChildren();
  const p = document.createElement("p");
  p.className = "bad"; p.textContent = message;
  box.append(p); box.classList.remove("hidden");
}
function setStatus(status) {
  const el = $("status"); el.textContent = status;
  el.className = "status " + status.toLowerCase();
}
function beginPolling() {
  if (poller) clearInterval(poller);
  poller = setInterval(refreshStatus, 1000); refreshStatus();
}
async function refreshStatus() {
  try {
    const data = await api("/api/status");
    const logs = data.logs || [];
    if (logs.length !== lastLogCount) {
      $("logs").textContent = logs.join("\n") || "Brak logów.";
      $("logs").scrollTop = $("logs").scrollHeight;
      lastLogCount = logs.length;
      $("log-count").textContent = logs.length + " linii";
    }
    setStatus((data.status || "idle").toUpperCase());
    stopButton.disabled = !["running", "stopping"].includes(data.status);
    if (["success", "failed", "stopped"].includes(data.status)) {
      clearInterval(poller); poller = null;
      startButton.disabled = false; renderArtifacts(data);
    }
  } catch (error) { $("logs").textContent += "\nBłąd odczytu statusu: " + error.message; }
}
function renderArtifacts(data) {
  const root = $("artifacts"); root.replaceChildren();
  const items = data.artifacts || [];
  if (!items.length) {
    root.className = "empty-state";
    root.textContent = data.status === "success" ? "Build zakończony. Nie znaleziono plików .dmg, .pkg, .ipa, .zip, .app ani .xcarchive." : "Nie ma artefaktów do pobrania.";
    return;
  }
  root.className = "";
  items.forEach((item, index) => {
    const row = document.createElement("div"); row.className = "artifact";
    const info = document.createElement("div");
    const name = document.createElement("div"); name.className = "artifact-name"; name.textContent = item.name;
    const size = document.createElement("div"); size.className = "artifact-size"; size.textContent = formatSize(item.size);
    info.append(name, size);
    const link = document.createElement("a"); link.className = "download";
    link.href = "/download/" + data.id + "/" + index; link.textContent = "Pobierz ↓";
    row.append(info, link); root.append(row);
  });
}
function formatSize(bytes) {
  if (!Number.isFinite(bytes)) return "";
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1024 / 1024).toFixed(1) + " MB";
}

const connectionButton = $("test-connection");
async function loadConnection() {
  const status = $("connection-status");
  const meta = $("connection-meta");
  try {
    const response = await fetch("/api/connection");
    const data = await response.json();
    if (data.configured) {
      status.textContent = "CONFIGURED";
      status.className = "status success";
      meta.textContent = data.username + "@" + data.host + ":" + data.port;
      connectionButton.disabled = false;
    } else {
      status.textContent = "NOT CONFIGURED";
      status.className = "status failed";
      meta.textContent = data.error;
      connectionButton.disabled = true;
    }
  } catch (error) {
    status.textContent = "ERROR";
    status.className = "status failed";
    meta.textContent = error.message;
    connectionButton.disabled = true;
  }
}
connectionButton.addEventListener("click", async () => {
  connectionButton.disabled = true;
  connectionButton.textContent = "Łączenie…";
  const status = $("connection-status"), meta = $("connection-meta");
  try {
    const data = await api("/api/test-connection", {});
    status.textContent = "CONNECTED";
    status.className = "status success";
    meta.textContent = data.username || (data.host + ":" + data.port);
    $("logs").textContent = data.output || "SSH connection OK";
  } catch (error) {
    status.textContent = "CONNECTION FAILED";
    status.className = "status failed";
    meta.textContent = error.message;
  } finally {
    connectionButton.disabled = false;
    connectionButton.textContent = "↔ Testuj połączenie SSH";
  }
});
loadConnection();

const updateButton = $("update-app");
updateButton.addEventListener("click", async () => {
  if (!confirm("Pobrać najnowsze pliki aplikacji z GitHuba? mac_connection.txt oraz lokalne buildy i repozytoria pozostaną bez zmian.")) return;
  updateButton.disabled = true;
  updateButton.textContent = "Aktualizuję…";
  try {
    const result = await api("/api/update", {});
    alert("Zaktualizowano " + result.updated.length + " plików.\n" +
      (result.restart_required ? "Wymagany restart: zatrzymaj Flask przez Ctrl+C i uruchom ponownie python app.py." : "Odświeżam stronę."));
    if (!result.restart_required) location.reload();
  } catch (error) {
    alert(error.message);
  } finally {
    updateButton.disabled = false;
    updateButton.textContent = "↻ Aktualizuj aplikację";
  }
});
