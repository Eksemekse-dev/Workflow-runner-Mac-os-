from __future__ import annotations
import os, re, shlex, subprocess, threading, time, uuid, zipfile
from pathlib import Path
from urllib.parse import urlparse
import yaml
from flask import Flask, abort, jsonify, render_template, request, send_file

ROOT = Path(__file__).resolve().parent
REPOS = ROOT / "repositories"
BUILDS = ROOT / "builds"
REPOS.mkdir(exist_ok=True)
BUILDS.mkdir(exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
lock = threading.RLock()
job = {"id": None, "status": "idle", "logs": [], "artifacts": [], "error": None,
       "process": None, "started_at": None, "finished_at": None}
ALLOWED = {"swift": {"build", "test"}, "xcodebuild": {"build", "test", "archive", "-version", "-showsdks"}}
KNOWN_ACTIONS = ("actions/checkout@", "actions/setup-python@", "actions/setup-node@", "maxim-lobanov/setup-xcode@")

def log(message):
    with lock:
        job["logs"].append(str(message))
        job["logs"] = job["logs"][-4000:]

@app.before_request
def local_only():
    if request.remote_addr not in ("127.0.0.1", "::1"):
        abort(403)
    host = request.host.split(":")[0].strip("[]").lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        abort(403)

def github_repo(value):
    parsed = urlparse((value or "").strip())
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if parsed.scheme != "https" or parsed.hostname not in ("github.com", "www.github.com") or len(parts) != 2:
        raise ValueError("Podaj URL w formacie https://github.com/wlasciciel/repozytorium.")
    owner, name = parts
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise ValueError("Niepoprawna nazwa repozytorium.")
    name = name.removesuffix(".git")
    return owner, name, f"https://github.com/{owner}/{name}.git"

def inspect_workflow(raw):
    if not raw or len(raw) > 250000:
        raise ValueError("Workflow jest pusty albo przekracza limit 250 KB.")
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"Niepoprawny YAML: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict) or not data["jobs"]:
        raise ValueError("Workflow musi zawierać sekcję jobs.")
    plan, unsupported = [], []
    for jid, definition in data["jobs"].items():
        if not isinstance(definition, dict):
            unsupported.append(f"Job {jid}: nieprawidłowa definicja.")
            continue
        runner = definition.get("runs-on")
        runners = runner if isinstance(runner, list) else [runner]
        if not any(isinstance(x, str) and x.lower().startswith("macos") for x in runners):
            raise ValueError(f"Job '{jid}' nie używa runnera macOS.")
        for number, step in enumerate(definition.get("steps", []), 1):
            if not isinstance(step, dict):
                unsupported.append(f"{jid}, krok {number}: nieprawidłowy krok.")
                continue
            if "uses" in step:
                action = str(step["uses"])
                if action.startswith(KNOWN_ACTIONS):
                    plan.append({"job": str(jid), "name": step.get("name", action), "kind": "action", "note": "Akcja rozpoznana, ale pomijana przez lokalny prototyp."})
                else:
                    unsupported.append(f"{jid}, krok {number}: nieobsługiwana akcja {action}.")
                continue
            script = step.get("run")
            if not isinstance(script, str):
                unsupported.append(f"{jid}, krok {number}: wymagane run lub uses.")
                continue
            for line_no, line in enumerate(script.splitlines(), 1):
                command = line.strip()
                if not command or command.startswith("#"):
                    continue
                try:
                    args = shlex.split(command)
                except ValueError:
                    unsupported.append(f"{jid}, krok {number}, linia {line_no}: nie można odczytać komendy.")
                    continue
                if not args:
                    continue
                binary = Path(args[0]).name
                if binary not in ALLOWED or len(args) < 2 or args[1] not in ALLOWED[binary]:
                    unsupported.append(f"{jid}, krok {number}: komenda poza obsługiwanym zakresem: {command}")
                    continue
                if any(op in command for op in (";", "&&", "||", "|", ">", "<", "$(")):
                    unsupported.append(f"{jid}, krok {number}: operatory powłoki nie są obsługiwane.")
                    continue
                plan.append({"job": str(jid), "name": step.get("name", f"Krok {number}"), "kind": "command", "args": args, "display": command})
    return {"name": str(data.get("name", "GitHub Actions workflow")), "plan": plan, "unsupported": unsupported}

def collect_artifacts(folder, jid):
    results = []
    suffixes = {".dmg", ".pkg", ".ipa", ".zip"}
    ignored = {".git", "node_modules", ".venv", "__pycache__"}
    for current, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if d not in ignored]
        for filename in files:
            path = Path(current) / filename
            if path.suffix.lower() in suffixes:
                results.append({"name": path.name, "path": str(path), "size": path.stat().st_size})
        for dirname in list(dirs):
            path = Path(current) / dirname
            if path.suffix.lower() in (".app", ".xcarchive"):
                dirs.remove(dirname)
                archive = BUILDS / f"{jid}_{dirname}.zip"
                with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                    for item in path.rglob("*"):
                        if item.is_file():
                            zf.write(item, item.relative_to(path.parent))
                results.append({"name": archive.name, "path": str(archive), "size": archive.stat().st_size})
    return results[:100]

def execute(repository, raw_workflow, jid):
    process = None
    try:
        owner, name, clone_url = github_repo(repository)
        parsed = inspect_workflow(raw_workflow)
        if parsed["unsupported"]:
            raise ValueError("Workflow ma nieobsługiwane kroki: " + " | ".join(parsed["unsupported"]))
        commands = [x for x in parsed["plan"] if x["kind"] == "command"]
        if not commands:
            raise ValueError("Nie znaleziono obsługiwanej komendy Swift/Xcode.")
        folder = REPOS / f"{owner}__{name}"
        if folder.exists() and not (folder / ".git").exists():
            raise ValueError("Folder repozytorium istnieje, ale nie jest repozytorium Git.")
        if not folder.exists():
            log(f"$ git clone --depth 1 {clone_url}")
            result = subprocess.run(["git", "clone", "--depth", "1", clone_url, str(folder)], capture_output=True, text=True, timeout=300)
            if result.stdout: log(result.stdout.rstrip())
            if result.stderr: log(result.stderr.rstrip())
            if result.returncode: raise RuntimeError(f"git clone zakończył się kodem {result.returncode}.")
        else:
            log(f"Używam istniejącej kopii repozytorium: {folder}")
        log(f"Workflow: {parsed['name']}")
        log("Wykonywane są wyłącznie zatwierdzone komendy Swift/Xcode; akcje uses są pomijane.")
        for step in parsed["plan"]:
            if step["kind"] == "action":
                log(f"[POMINIĘTO] {step['name']}: {step['note']}")
                continue
            with lock:
                if job["status"] == "stopping": raise InterruptedError("Build zatrzymany.")
            args = step["args"]
            log("$ " + " ".join(shlex.quote(x) for x in args))
            process = subprocess.Popen(args, cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            with lock: job["process"] = process
            for line in process.stdout:
                log(line.rstrip())
                with lock:
                    if job["status"] == "stopping":
                        process.terminate()
                        break
            code = process.wait()
            with lock: job["process"] = None
            if code != 0: raise RuntimeError(f"Komenda zakończyła się kodem {code}.")
        with lock:
            if job["status"] == "stopping":
                job["status"] = "stopped"
                return
            job["artifacts"] = collect_artifacts(folder, jid)
        log(f"Znalezione artefakty: {len(job['artifacts'])}")
        with lock:
            if job["status"] != "stopping": job["status"] = "success"
    except InterruptedError as exc:
        log(str(exc))
        with lock: job["status"] = "stopped"
    except Exception as exc:
        log("ERROR: " + str(exc))
        with lock:
            job["error"] = str(exc)
            job["status"] = "failed"
    finally:
        with lock:
            job["process"] = None
            job["finished_at"] = time.time()

@app.get("/")
def index():
    return render_template("index.html")

@app.post("/api/analyze")
def analyze():
    body = request.get_json(silent=True) or {}
    try:
        owner, name, _ = github_repo(body.get("repository", ""))
        return jsonify({"ok": True, "repository": f"{owner}/{name}", **inspect_workflow(body.get("workflow", ""))})
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/start")
def start():
    body = request.get_json(silent=True) or {}
    with lock:
        if job["status"] in ("running", "stopping"):
            return jsonify({"ok": False, "error": "Build już trwa."}), 409
    try:
        github_repo(body.get("repository", ""))
        parsed = inspect_workflow(body.get("workflow", ""))
        if parsed["unsupported"]:
            return jsonify({"ok": False, "error": "Workflow zawiera nieobsługiwane kroki.", "unsupported": parsed["unsupported"]}), 400
        if not any(x["kind"] == "command" for x in parsed["plan"]):
            raise ValueError("Brak obsługiwanych komend Swift/Xcode.")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    jid = uuid.uuid4().hex[:12]
    with lock:
        job.update({"id": jid, "status": "running", "logs": [], "artifacts": [], "error": None, "process": None, "started_at": time.time(), "finished_at": None})
    threading.Thread(target=execute, args=(body["repository"], body["workflow"], jid), daemon=True).start()
    return jsonify({"ok": True, "job_id": jid})

@app.get("/api/status")
def status():
    with lock:
        return jsonify({k: v for k, v in job.items() if k != "process"})

@app.post("/api/stop")
def stop():
    with lock:
        if job["status"] != "running":
            return jsonify({"ok": False, "error": "Nie ma aktywnego buildu."}), 409
        job["status"] = "stopping"
        process = job["process"]
    if process and process.poll() is None: process.terminate()
    return jsonify({"ok": True})

@app.get("/download/<jid>/<int:index>")
def download(jid, index):
    with lock:
        if job["id"] != jid or index < 0 or index >= len(job["artifacts"]): abort(404)
        artifact = job["artifacts"][index]
    path = Path(artifact["path"]).resolve()
    if not path.is_file() or (REPOS not in path.parents and BUILDS not in path.parents): abort(404)
    return send_file(path, as_attachment=True, download_name=artifact["name"])

if __name__ == "__main__":
    print("LocalActions: http://127.0.0.1:5000")
    app.run(host="127.0.0.1", port=5000, debug=False, threaded=True)
