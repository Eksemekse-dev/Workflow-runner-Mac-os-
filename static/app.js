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
    if (result.restart_required) {
      updateButton.textContent = "Uruchamiam ponownie…";
      // Give Flask time to replace itself, then wait until the new process answers.
      await new Promise(resolve => setTimeout(resolve, 3000));
      const deadline = Date.now() + 60000;
      while (Date.now() < deadline) {
        try {
          const response = await fetch("/api/connection", {cache: "no-store"});
          if (response.ok) {
            location.reload();
            return;
          }
        } catch (_) {}
        await new Promise(resolve => setTimeout(resolve, 1000));
      }
      throw new Error("Aplikacja została zaktualizowana, ale serwer nie uruchomił się ponownie. Sprawdź okno Terminala.");
    }
    alert("Zaktualizowano " + result.updated.length + " plików. Odświeżam stronę.");
    location.reload();
  } catch (error) {
    alert(error.message);
  } finally {
    updateButton.disabled = false;
    updateButton.textContent = "↻ Aktualizuj aplikację";
  }
});


// GitHub-backed local workspace. Authentication is delegated to GitHub CLI;
// no GitHub password or access token is exposed to browser JavaScript.
const ghAccount = $("gh-account"), ghRepos = $("gh-repositories"), localProjects = $("local-projects");
const ghError = $("gh-error"), fileTree = $("file-tree"), editor = $("file-editor");
let selectedProject = "", selectedFile = "";
async function workspaceApi(path, body) {
  const response = await fetch(path, {method: body ? "POST" : "GET",
    headers: body ? {"Content-Type":"application/json"} : {},
    body: body ? JSON.stringify(body) : undefined});
  const data = await response.json();
  if (!response.ok || data.ok === false) throw new Error(data.error || "Operacja nie powiodła się.");
  return data;
}
function workspaceError(message) { ghError.textContent = message; ghError.className = "workspace-message bad"; }
async function checkGithub() {
  try {
    const data = await workspaceApi("/api/github/status");
    ghAccount.textContent = data.authenticated ? "@" + data.login : "NIEZALOGOWANO";
    ghAccount.className = "status " + (data.authenticated ? "success" : "failed");
    ghError.textContent = data.authenticated ? "Połączono z GitHubem jako " + data.login : (data.error + " Uruchom: gh auth login --web");
    ghError.className = "workspace-message";
  } catch (e) { workspaceError(e.message); }
}
async function loadGithubRepos() {
  try {
    await checkGithub();
    const data = await workspaceApi("/api/github/repos");
    ghRepos.replaceChildren();
    data.repositories.forEach(r => {
      const option = document.createElement("option");
      option.value = r.full_name; option.textContent = r.full_name + (r.private ? " · private" : " · public");
      ghRepos.append(option);
    });
    $("gh-clone").disabled = !data.repositories.length;
    ghError.textContent = "Pobrano " + data.repositories.length + " repozytoriów.";
  } catch (e) { workspaceError(e.message); }
}
async function loadProjects(selectName) {
  try {
    const data = await workspaceApi("/api/projects");
    localProjects.replaceChildren();
    data.projects.forEach(p => {
      const o = document.createElement("option"); o.value = p.name;
      o.textContent = p.name.replace("__", "/") + " · " + p.branch + (p.dirty ? " · zmiany" : "");
      localProjects.append(o);
    });
    if (selectName && data.projects.some(p => p.name === selectName)) localProjects.value = selectName;
    selectedProject = localProjects.value;
    $("project-pull").disabled = $("project-push").disabled = !selectedProject;
    $("new-file").disabled = !selectedProject;
    if (selectedProject) await loadProjectDetails();
    else { fileTree.textContent = "Brak sklonowanych projektów."; $("project-workflows").textContent = "—"; }
  } catch (e) { workspaceError(e.message); }
}
async function loadProjectDetails() {
  if (!selectedProject) return;
  const data = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/git");
  const wf = $("project-workflows"); wf.replaceChildren();
  if (!data.workflows.length) wf.textContent = "Nie znaleziono .github/workflows/*.yml lub *.yaml.";
  data.workflows.forEach(w => {
    const b = document.createElement("button"); b.className = "workflow-entry";
    b.textContent = w.name + " · " + w.path;
    b.addEventListener("click", async () => {
      repo.value = "https://github.com/" + selectedProject.replace("__", "/");
      const f = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/file?path=" + encodeURIComponent(w.path));
      workflow.value = f.content; invalidate(); window.scrollTo({top: $("workflow").getBoundingClientRect().top + window.scrollY - 30, behavior:"smooth"});
    });
    wf.append(b);
  });
  await loadTree("");
}
async function loadTree(path) {
  const data = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/tree?path=" + encodeURIComponent(path));
  fileTree.replaceChildren();
  if (!data.entries.length) fileTree.textContent = "(pusty katalog)";
  data.entries.forEach(entry => {
    const b = document.createElement("button"); b.className = "tree-entry" + (entry.directory ? " folder" : "");
    b.textContent = (entry.directory ? "▸ " : "· ") + entry.name;
    b.addEventListener("click", async () => {
      if (entry.directory) await loadTree(entry.path);
      else await openProjectFile(entry.path);
    });
    fileTree.append(b);
  });
  if (path) {
    const back = document.createElement("button"); back.className = "tree-entry"; back.textContent = "← ..";
    back.addEventListener("click", () => loadTree(path.split("/").slice(0,-1).join("/")));
    fileTree.prepend(back);
  }
}
async function openProjectFile(path) {
  const data = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/file?path=" + encodeURIComponent(path));
  selectedFile = path; $("editor-path").textContent = path; editor.value = data.content;
  editor.disabled = false; $("save-file").disabled = false;
}
$("gh-login-help").addEventListener("click", () => alert("1. Otwórz PowerShell w folderze projektu.\n2. Jeśli nie masz GitHub CLI: winget install --id GitHub.cli\n3. Zamknij i otwórz PowerShell ponownie.\n4. Uruchom: gh auth login --web\n5. Po zalogowaniu uruchom: gh auth setup-git\n6. Wróć do panelu i kliknij Pobierz repozytoria."));
$("gh-status").addEventListener("click", checkGithub);
$("gh-refresh").addEventListener("click", loadGithubRepos);
$("gh-clone").addEventListener("click", async () => {
  const fullName = ghRepos.value; if (!fullName) return;
  $("gh-clone").disabled = true;
  try { const data = await workspaceApi("/api/projects/clone", {full_name:fullName}); await loadProjects(data.name); }
  catch(e) { workspaceError(e.message); }
  finally { $("gh-clone").disabled = false; }
});
localProjects.addEventListener("change", async () => {
  selectedProject = localProjects.value; selectedFile = "";
  $("project-pull").disabled = $("project-push").disabled = !selectedProject;
  await loadProjectDetails();
});
$("save-file").addEventListener("click", async () => {
  try {
    await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/file", {path:selectedFile, content:editor.value});
    ghError.textContent = "Zapisano lokalnie: " + selectedFile;
    await loadProjects(selectedProject);
    await openProjectFile(selectedFile);
  } catch(e) { workspaceError(e.message); }
});
$("new-file").addEventListener("click", async () => {
  const path = prompt("Ścieżka nowego pliku, np. Sources/NewFile.swift:");
  if (!path) return;
  try {
    await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/file/new", {path});
    await loadTree(path.split("/").slice(0,-1).join("/"));
    await openProjectFile(path);
  } catch(e) { workspaceError(e.message); }
});
$("project-pull").addEventListener("click", async () => {
  try {
    const data = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/pull", {});
    workspaceError(data.output || "Pull zakończony."); await loadProjects(selectedProject);
  } catch(e) { workspaceError(e.message); }
});
$("project-push").addEventListener("click", async () => {
  const message = prompt("Opis commita (np. Update app interface):");
  if (!message) return;
  try {
    const data = await workspaceApi("/api/projects/" + encodeURIComponent(selectedProject) + "/push", {message});
    workspaceError(data.output || "Push zakończony."); await loadProjects(selectedProject);
  } catch(e) { workspaceError(e.message); }
});
$("new-file").disabled = true;
localProjects.addEventListener("change", () => { $("new-file").disabled = !selectedProject; });
checkGithub(); loadProjects();
