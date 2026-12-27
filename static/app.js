const $ = (id) => document.getElementById(id);
const repo = $("repository"), yamlBox = $("workflow-yaml");
const startButton = $("start"), stopButton = $("stop");
const localProjects = $("local-projects"), fileTree = $("file-tree"), editor = $("file-editor");
let selectedProject = "", selectedFile = "", selectedWorkflow = "";
let openRun = "", poller = null, analysisNo = 0, selectedScript = "";

async function api(path, body) {
  const response = await fetch(path, {
    method: body ? "POST" : "GET",
    headers: body ? {"Content-Type": "application/json"} : {},
    body: body ? JSON.stringify(body) : undefined
  });
  const data = await response.json();
  if (!response.ok || data.ok === false) throw new Error(data.error || "Operacja nie powiodła się.");
  return data;
}
const projectUrl = (suffix) => "/api/projects/" + encodeURIComponent(selectedProject) + suffix;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}
function flash(message, bad) {
  const box = $("flash");
  box.textContent = message;
  box.className = "flash" + (bad ? " bad" : "");
  clearTimeout(box.timer);
  if (!bad) box.timer = setTimeout(() => box.classList.add("hidden"), 6000);
}
const fail = (error) => flash(error.message, true);
const on = (id, handler) => $(id).addEventListener("click", () => Promise.resolve(handler()).catch(fail));

/* zakładki */
function showTab(name) {
  document.querySelectorAll(".tab").forEach(t => t.classList.toggle("active", t.dataset.tab === name));
  ["actions", "code", "terminal", "desktop", "settings"].forEach(v => $("view-" + v).classList.toggle("hidden", v !== name));
}
document.querySelectorAll(".tab").forEach(t => t.addEventListener("click", () => showTab(t.dataset.tab)));

/* workflow */
function markActive(button) {
  document.querySelectorAll("#view-actions .side-item").forEach(b => b.classList.toggle("active", b === button));
}
function showWorkflowView() {
  openRun = "";
  $("run-view").classList.add("hidden");
  $("workflow-view").classList.remove("hidden");
  loadRuns().catch(fail);
}
function invalidate() {
  analysisNo++;
  startButton.disabled = true;
  $("analysis").replaceChildren();
}
repo.addEventListener("input", invalidate);
yamlBox.addEventListener("input", invalidate);

async function analyze() {
  invalidate();
  const current = analysisNo, box = $("analysis");
  try {
    const data = await api("/api/analyze", {repository: repo.value.trim(), workflow: yamlBox.value});
    if (current !== analysisNo) return;
    if (data.unsupported.length) {
      const list = el("ul", "bad");
      data.unsupported.forEach(item => list.append(el("li", "", item)));
      box.append(el("p", "bad", "Nie można uruchomić, nieobsługiwane kroki:"), list);
    } else {
      box.append(el("p", "ok", "✓ Gotowy do uruchomienia: " + data.plan.length + " kroków."));
      startButton.disabled = false;
    }
    (data.warnings || []).forEach(w => box.append(el("p", "muted", "⚠ " + w)));
  } catch (error) {
    if (current === analysisNo) box.append(el("p", "bad", error.message));
  }
}
on("analyze", analyze);

function leaveScript() {
  selectedScript = "";
  $("script-card").classList.add("hidden");
}
async function selectScript(path, button) {
  const file = await api(projectUrl("/file?path=" + encodeURIComponent(path)));
  invalidate();
  selectedWorkflow = ""; selectedScript = path;
  markActive(button);
  $("wf-title").textContent = path.split("/").pop();
  $("wf-path").textContent = path;
  $("script-content").textContent = file.content;
  $("script-args").value = "";
  $("editor-card").classList.add("hidden");
  $("script-card").classList.remove("hidden");
  startButton.textContent = "▶ Uruchom skrypt";
  startButton.disabled = false;
  showWorkflowView();
}
async function loadScripts() {
  const project = selectedProject, list = $("project-scripts");
  const data = await api(projectUrl("/scripts"));
  if (project !== selectedProject) return;
  list.replaceChildren();
  if (!data.scripts.length) list.append(el("div", "muted", "Brak plików .sh w projekcie."));
  data.scripts.forEach(path => {
    const button = el("button", "side-item" + (path === selectedScript ? " active" : ""), "📜 " + path);
    button.addEventListener("click", () => selectScript(path, button).catch(fail));
    list.append(button);
  });
}
async function selectWorkflow(item, button) {
  leaveScript();
  startButton.textContent = "▶ Run workflow";
  const file = await api(projectUrl("/file?path=" + encodeURIComponent(item.path)));
  selectedWorkflow = item.path;
  markActive(button);
  $("wf-title").textContent = item.name;
  $("wf-path").textContent = item.path;
  repo.value = "https://github.com/" + selectedProject.replace("__", "/");
  yamlBox.value = file.content;
  $("yaml-box").open = false;
  $("editor-card").classList.remove("hidden");
  showWorkflowView();
  await analyze();
}
on("custom-workflow", () => {
  leaveScript();
  startButton.textContent = "▶ Run workflow";
  selectedWorkflow = "";
  markActive($("custom-workflow"));
  $("wf-title").textContent = "Własny workflow";
  $("wf-path").textContent = "Wklej YAML i kliknij Analizuj.";
  yamlBox.value = "";
  invalidate();
  $("editor-card").classList.remove("hidden");
  $("yaml-box").open = true;
  showWorkflowView();
});

on("start", async () => {
  startButton.disabled = true;
  try {
    if (selectedScript) {
      const data = await api("/api/start-script", {project: selectedProject, path: selectedScript,
                                                   args: $("script-args").value, branch: $("branches").value});
      await showRun(data.job_id);
      return;
    }
    const url = repo.value.trim();
    // gałąź dotyczy tylko projektu wybranego u góry, nie ręcznie wpisanego adresu
    const own = url === "https://github.com/" + selectedProject.replace("__", "/");
    const data = await api("/api/start", {repository: url, workflow: yamlBox.value, branch: own ? $("branches").value : ""});
    await showRun(data.job_id);
  } finally { startButton.disabled = false; }
});
on("stop", () => api("/api/stop", {}));
on("back", showWorkflowView);

/* uruchomienia */
function duration(start, end) {
  if (!start) return "";
  const s = Math.max(0, Math.round((end || Date.now() / 1000) - start));
  return s < 60 ? s + "s" : Math.floor(s / 60) + "m " + (s % 60) + "s";
}
async function loadRuns() {
  const {runs} = await api("/api/runs");
  const root = $("runs"); root.replaceChildren();
  $("run-count").textContent = runs.length + " uruchomień";
  if (!runs.length) root.append(el("div", "empty", "Brak uruchomień. Wybierz workflow i kliknij „Run workflow”."));
  runs.forEach(run => {
    const row = el("button", "row"), info = el("span", "grow");
    info.append(el("b", "", run.workflow_name), el("span", "muted", run.repository + (run.branch ? " @ " + run.branch : "") + " · " + new Date(run.started_at * 1000).toLocaleString("pl-PL")));
    row.append(el("span", "icon " + run.status), info, el("span", "muted", duration(run.started_at, run.finished_at)));
    row.addEventListener("click", () => showRun(run.id).catch(fail));
    root.append(row);
  });
}
async function showRun(id) {
  openRun = id;
  $("workflow-view").classList.add("hidden");
  $("run-view").classList.remove("hidden");
  ["steps", "graph", "artifacts"].forEach(x => $(x).replaceChildren());
  await refreshRun();
}
const isActive = (run) => ["running", "stopping"].includes(run.status);
async function refreshRun() {
  clearTimeout(poller);
  const id = openRun;
  if (!id) return;
  try {
    const run = await api("/api/runs/" + encodeURIComponent(id));
    if (id !== openRun) return;
    renderRun(run);
    if (isActive(run)) poller = setTimeout(refreshRun, 1000);
  } catch (error) {
    fail(error);
    if (id === openRun) poller = setTimeout(refreshRun, 3000);
  }
}
function combined(statuses) {
  return ["running", "failure", "cancelled", "queued"].find(s => statuses.includes(s)) || "success";
}
function renderRun(run) {
  $("run-icon").className = "icon " + run.status;
  $("run-title").textContent = run.workflow_name;
  $("job-id").textContent = run.repository + (run.branch ? " @ " + run.branch : "") + " · #" + run.id + " · " + run.status + " · " + duration(run.started_at, run.finished_at);
  stopButton.classList.toggle("hidden", !isActive(run));
  stopButton.disabled = run.status !== "running";
  const graph = $("graph"); graph.replaceChildren();
  [...new Set(run.steps.map(s => s.job))].forEach(name => {
    const node = el("div", "node");
    node.append(el("span", "icon " + combined(run.steps.filter(s => s.job === name).map(s => s.status))), el("b", "", name));
    graph.append(node);
  });
  const root = $("steps");
  run.steps.forEach((step, i) => {
    let box = root.children[i];
    if (!box) {
      box = el("details", "step");
      const head = el("summary");
      head.append(el("span"), el("span", "grow"), el("span", "muted"));
      box.append(head, el("pre"));
      root.append(box);
    }
    const [icon, name, time] = box.firstChild.children;
    icon.className = "icon " + step.status;
    name.textContent = step.name + (step.command && step.command !== step.name ? "  —  " + step.command : "");
    time.textContent = duration(step.started_at, step.finished_at);
    // rozwijaj tylko przy zmianie stanu, żeby nie nadpisywać wyboru użytkownika
    if (box.dataset.status !== step.status) {
      box.open = ["running", "failure"].includes(step.status);
      box.dataset.status = step.status;
    }
    const pre = box.lastChild, text = step.logs.join("\n") || "Brak logów.";
    if (pre.textContent !== text) {
      const bottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 30;
      pre.textContent = text;
      if (bottom) pre.scrollTop = pre.scrollHeight;
    }
  });
  $("log-count").textContent = run.logs.length + " linii logów";
  renderArtifacts(run);
}
function renderArtifacts(run) {
  const root = $("artifacts"); root.replaceChildren();
  if (!run.artifacts.length) {
    root.append(el("div", "empty", isActive(run) ? "Pojawią się po zakończeniu buildu." : "Brak artefaktów."));
    return;
  }
  run.artifacts.forEach((item, index) => {
    const row = el("div", "row");
    const link = el("a", "artifact-link", "Pobierz");
    link.href = "/download/" + run.id + "/" + index;
    row.append(el("span", "grow", "📦 " + item.name), el("span", "muted", formatSize(item.size)), link);
    root.append(row);
  });
}
function formatSize(bytes) {
  if (bytes < 1024) return bytes + " B";
  if (bytes < 1024 * 1024) return (bytes / 1024).toFixed(1) + " KB";
  return (bytes / 1024 / 1024).toFixed(1) + " MB";
}

/* projekty i pliki */
async function loadProjects(selectName) {
  const data = await api("/api/projects");
  const keep = selectName || selectedProject;
  localProjects.replaceChildren();
  data.projects.forEach(p => {
    const option = el("option", "", p.name.replace("__", "/") + (p.dirty ? " · zmiany" : ""));
    option.value = p.name;
    localProjects.append(option);
  });
  if (!data.projects.length) {
    const option = el("option", "", "Brak projektów — sklonuj w Settings");
    option.value = ""; localProjects.append(option);
  }
  if (data.projects.some(p => p.name === keep)) localProjects.value = keep;
  selectedProject = localProjects.value;
  ["project-pull", "project-push", "new-file"].forEach(id => $(id).disabled = !selectedProject);
  const list = $("project-workflows"); list.replaceChildren();
  const project = data.projects.find(p => p.name === selectedProject);
  if (!project) $("project-scripts").replaceChildren();
  if (!project) { fileTree.textContent = "Brak sklonowanych projektów."; return; }
  if (!project.workflows.length) list.append(el("div", "muted", "Nie znaleziono workflow w .github/workflows."));
  project.workflows.forEach(w => {
    const button = el("button", "side-item" + (w.path === selectedWorkflow ? " active" : ""), "⚡ " + w.name);
    button.title = w.path;
    button.addEventListener("click", () => selectWorkflow(w, button).catch(fail));
    list.append(button);
  });
  await loadTree("");
  await loadScripts();
  await loadBranches();
}
async function loadBranches() {
  const project = selectedProject, select = $("branches");
  select.disabled = true;
  const data = await api(projectUrl("/branches"));
  if (project !== selectedProject) return;
  select.replaceChildren();
  data.branches.forEach(name => {
    const option = el("option", "", "⎇ " + name);
    option.value = name; select.append(option);
  });
  select.value = data.current;
  select.disabled = false;
  if (data.warning) flash(data.warning, true);
}
$("branches").addEventListener("change", async () => {
  const select = $("branches"), branch = select.value;
  select.disabled = true;
  try {
    await api(projectUrl("/checkout"), {branch});
    resetProjectView();
    await loadProjects();
    flash("Przełączono na gałąź " + branch);
  } catch (error) {
    fail(error);
    await loadBranches().catch(fail);
  }
});
function resetEditor() {
  selectedFile = ""; editor.value = ""; editor.disabled = true;
  $("save-file").disabled = true; $("editor-path").textContent = "Nie wybrano pliku";
}
function resetProjectView() {
  leaveScript();
  startButton.textContent = "▶ Run workflow";
  selectedWorkflow = "";
  resetEditor(); invalidate(); yamlBox.value = ""; repo.value = "";
  $("editor-card").classList.add("hidden");
  $("wf-title").textContent = "Wszystkie workflow";
  $("wf-path").textContent = "Wybierz workflow z listy po lewej.";
  markActive(null);
  showWorkflowView();
}
localProjects.addEventListener("change", () => {
  selectedProject = localProjects.value;
  $("branches").replaceChildren(); $("branches").disabled = true;
  resetProjectView();
  loadProjects().catch(fail);
});
async function loadTree(path) {
  const data = await api(projectUrl("/tree?path=" + encodeURIComponent(path)));
  fileTree.replaceChildren();
  const add = (label, action) => {
    const button = el("button", "side-item", label);
    button.addEventListener("click", () => action().catch(fail));
    fileTree.append(button);
  };
  if (path) add("↩ ..", () => loadTree(path.split("/").slice(0, -1).join("/")));
  data.entries.forEach(e => add((e.directory ? "📁 " : "📄 ") + e.name, () => e.directory ? loadTree(e.path) : openFile(e.path)));
  if (!data.entries.length) fileTree.append(el("div", "muted", "(pusty katalog)"));
}
async function openFile(path) {
  const data = await api(projectUrl("/file?path=" + encodeURIComponent(path)));
  selectedFile = path; $("editor-path").textContent = path; editor.value = data.content;
  editor.disabled = false; $("save-file").disabled = false;
}
on("save-file", async () => {
  await api(projectUrl("/file"), {path: selectedFile, content: editor.value});
  flash("Zapisano lokalnie: " + selectedFile);
  await loadProjects();
});
on("new-file", async () => {
  const path = prompt("Ścieżka nowego pliku, np. Sources/NewFile.swift:");
  if (!path) return;
  await api(projectUrl("/file/new"), {path});
  await loadTree(path.split("/").slice(0, -1).join("/"));
  await openFile(path);
});
on("project-pull", async () => {
  const data = await api(projectUrl("/pull"), {});
  flash(data.output); resetEditor(); await loadProjects();
});
on("project-push", async () => {
  const message = prompt("Opis commita:");
  if (!message) return;
  const data = await api(projectUrl("/push"), {message});
  flash(data.output); await loadProjects();
});

/* ustawienia */
function pill(id, text, ok) { $(id).textContent = text; $(id).className = "pill " + (ok ? "ok" : "bad"); }
async function loadConnection() {
  const data = await (await fetch("/api/connection")).json();
  pill("connection-status", data.configured ? "Mac: skonfigurowany" : "Mac: brak konfiguracji", data.configured);
  $("connection-meta").textContent = data.configured ? data.username + "@" + data.host + ":" + data.port : data.error;
  $("test-connection").disabled = !data.configured;
}
on("test-connection", async () => {
  const button = $("test-connection");
  button.disabled = true; button.textContent = "Łączenie…";
  try {
    const data = await api("/api/test-connection", {});
    pill("connection-status", "Mac: połączony", true);
    $("connection-output").textContent = data.output;
  } catch (error) {
    pill("connection-status", "Mac: błąd", false);
    throw error;
  } finally { button.disabled = false; button.textContent = "Testuj połączenie SSH"; }
});
async function checkGithub() {
  const data = await api("/api/github/status");
  pill("gh-account", data.authenticated ? "@" + data.login : "GitHub: niezalogowany", data.authenticated);
  if (!data.authenticated) $("gh-account").title = data.error;
}
on("gh-status", checkGithub);
on("gh-refresh", async () => {
  const data = await api("/api/github/repos");
  const select = $("gh-repositories"); select.replaceChildren();
  data.repositories.forEach(r => {
    const option = el("option", "", r.full_name + (r.private ? " · private" : " · public"));
    option.value = r.full_name; select.append(option);
  });
  $("gh-clone").disabled = !data.repositories.length;
  flash("Pobrano repozytoria: " + data.repositories.length);
});
on("gh-clone", async () => {
  const fullName = $("gh-repositories").value;
  if (!fullName) return;
  $("gh-clone").disabled = true;
  try {
    const data = await api("/api/projects/clone", {full_name: fullName});
    await loadProjects(data.name);
    localProjects.dispatchEvent(new Event("change"));
    showTab("actions");
  } finally { $("gh-clone").disabled = false; }
});
on("update-app", async () => {
  if (!confirm("Pobrać najnowsze pliki aplikacji z GitHuba? Konfiguracja, buildy i repozytoria pozostaną bez zmian.")) return;
  const result = await api("/api/update", {});
  if (result.restart_required) alert("Zaktualizowano. Zatrzymaj Flask (Ctrl+C) i uruchom ponownie python app.py.");
  else location.reload();
});

/* terminal */
let termCwd = "", termHistory = [], termIndex = 0;
const termInput = $("term-input"), termOutput = $("term-output");
function termPrint(text) {
  termOutput.textContent = (termOutput.textContent + text + "\n").slice(-200000);
  termOutput.scrollTop = termOutput.scrollHeight;
}
$("term-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const command = termInput.value.trim();
  if (!command || termInput.readOnly) return;
  termHistory.push(command); termIndex = termHistory.length;
  termInput.value = ""; termInput.readOnly = true;
  termPrint("$ " + command);
  try {
    const data = await api("/api/terminal", {command, cwd: termCwd});
    termCwd = data.cwd; $("term-cwd").textContent = termCwd || "~";
    if (data.output) termPrint(data.output);
    if (data.code) termPrint("[kod wyjścia " + data.code + "]");
  } catch (error) { termPrint("Błąd: " + error.message); }
  finally { termInput.readOnly = false; }
});
termInput.addEventListener("keydown", (event) => {
  if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
  event.preventDefault();
  termIndex = Math.max(0, Math.min(termHistory.length, termIndex + (event.key === "ArrowUp" ? -1 : 1)));
  termInput.value = termHistory[termIndex] || "";
});
on("term-clear", () => { termOutput.textContent = ""; });

loadConnection().catch(fail);
checkGithub().catch(fail);
loadProjects().catch(fail);
loadRuns().then(async () => {
  const {runs} = await api("/api/runs");
  const active = runs.find(isActive);
  if (active) await showRun(active.id);
}).catch(fail);
