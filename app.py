from __future__ import annotations
import ipaddress, io, os, re, shlex, shutil, threading, time, uuid, urllib.request, zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
import paramiko, yaml
from scp import SCPClient
from flask import Flask, abort, jsonify, render_template, request, send_file

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / "builds"
CONFIG_FILE = ROOT / "mac_connection.txt"
BUILDS.mkdir(exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
lock = threading.RLock()
job = {"id": None, "status": "idle", "logs": [], "artifacts": [], "error": None, "ssh": None, "channel": None, "started_at": None, "finished_at": None}
ALLOWED = {"swift": {"build", "test"}, "xcodebuild": {"build", "test", "archive", "-version", "-showsdks"}}
KNOWN_ACTIONS = ("actions/checkout@", "actions/setup-python@", "actions/setup-node@", "maxim-lobanov/setup-xcode@", "actions/upload-artifact@")

def log(message):
    with lock:
        job["logs"].append(str(message))
        job["logs"] = job["logs"][-4000:]

def _is_private_or_loopback_ip(value):
    address = ipaddress.ip_address(value)
    return address.is_loopback or (
        isinstance(address, ipaddress.IPv4Address)
        and any(address in network for network in (
            ipaddress.ip_network("10.0.0.0/8"),
            ipaddress.ip_network("172.16.0.0/12"),
            ipaddress.ip_network("192.168.0.0/16"),
        ))
    )


@app.before_request
def local_network_only():
    # Allow localhost and private IPv4 LAN clients (for example, an iPhone
    # connected to the same home router). Public internet addresses are denied.
    try:
        client_ip = ipaddress.ip_address(request.remote_addr or "")
        host = request.host.rsplit(":", 1)[0].strip("[]").lower()
        allowed_client = _is_private_or_loopback_ip(str(client_ip))
        allowed_host = host == "localhost" or _is_private_or_loopback_ip(host)
    except ValueError:
        abort(403)
    if not allowed_client or not allowed_host:
        abort(403)

def read_connection():
    if not CONFIG_FILE.is_file():
        raise ValueError("Brak mac_connection.txt. Utwórz go na podstawie mac_connection.example.txt.")
    values = {}
    for raw in CONFIG_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip().upper()] = value.strip()
    required = ("HOST", "PORT", "USER", "PASSWORD")
    missing = [key for key in required if not values.get(key)]
    if missing:
        raise ValueError("Brak ustawień w mac_connection.txt: " + ", ".join(missing))
    try:
        port = int(values["PORT"])
    except ValueError:
        raise ValueError("PORT musi być liczbą.")
    if not 1 <= port <= 65535:
        raise ValueError("PORT musi mieścić się w zakresie 1–65535.")
    remote_base = values.get("REMOTE_BASE", "~/LocalActions")
    if not remote_base.startswith("/") and not remote_base.startswith("~/"):
        raise ValueError("REMOTE_BASE musi być ścieżką absolutną albo zaczynać się od ~/")
    return {"host": values["HOST"], "port": port, "username": values["USER"], "password": values["PASSWORD"], "remote_base": remote_base}

def connect_mac():
    cfg = read_connection()
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    client.connect(hostname=cfg["host"], port=cfg["port"], username=cfg["username"], password=cfg["password"],
                   timeout=12, banner_timeout=12, auth_timeout=12, look_for_keys=False, allow_agent=False)
    return client, cfg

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
                    plan.append({"job": str(jid), "name": step.get("name", action), "kind": "action", "note": "Akcja rozpoznana, ale nie jest wykonywana jako GitHub Action."})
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
                if (len(args) == 5 and args[:3] == ["git", "clone", "--recursive"]
                        and args[3] == "https://github.com/theos/theos.git" and args[4] == "$HOME/theos"):
                    plan.append({"job": str(jid), "name": step.get("name", f"Krok {number}"), "kind": "theos_clone", "display": command})
                    continue
                if re.fullmatch(r"""echo\s+["']?THEOS=\$HOME/theos["']?\s*>>\s*\$GITHUB_ENV""", command):
                    plan.append({"job": str(jid), "name": step.get("name", f"Krok {number}"), "kind": "theos_env", "display": command})
                    continue
                if args == ["make", "package", "FINALPACKAGE=1"]:
                    plan.append({"job": str(jid), "name": step.get("name", f"Krok {number}"), "kind": "theos_make", "display": command})
                    continue
                if any(op in command for op in (";", "&&", "||", "|", ">", "<", "$(", chr(96))):
                    unsupported.append(f"{jid}, krok {number}: operatory powłoki nie są obsługiwane.")
                    continue
                if binary not in ALLOWED or len(args) < 2 or args[1] not in ALLOWED[binary]:
                    unsupported.append(f"{jid}, krok {number}: komenda poza obsługiwanym zakresem: {command}")
                    continue
                plan.append({"job": str(jid), "name": step.get("name", f"Krok {number}"), "kind": "command", "args": args, "display": command})
    return {"name": str(data.get("name", "GitHub Actions workflow")), "plan": plan, "unsupported": unsupported}

def remote_run(client, command, timeout=3600):
    log("$ " + command)
    _, stdout, _ = client.exec_command(command, timeout=timeout, get_pty=False)
    channel = stdout.channel
    channel.set_combine_stderr(True)
    with lock:
        job["channel"] = channel
    last_data = time.time()
    while True:
        with lock:
            stopping = job["status"] == "stopping"
        if stopping:
            channel.close()
            raise InterruptedError("Build zatrzymany przez użytkownika.")
        if channel.recv_ready():
            chunk = channel.recv(65536)
            if chunk:
                last_data = time.time()
                for line in chunk.decode("utf-8", errors="replace").splitlines():
                    log(line)
        if channel.exit_status_ready() and not channel.recv_ready():
            break
        if time.time() - last_data > timeout:
            channel.close()
            raise TimeoutError("Przekroczono limit czasu komendy SSH.")
        time.sleep(0.08)
    code = channel.recv_exit_status()
    with lock:
        job["channel"] = None
    if code != 0:
        raise RuntimeError(f"Zdalna komenda zakończyła się kodem {code}.")
    return

def remote_artifacts(client, remote_repo, jid):
    _, home_stream, _ = client.exec_command("printf %s \"$HOME\"")
    home = home_stream.read().decode("utf-8", errors="replace").strip()
    remote_out = home.rstrip("/") + f"/LocalActions-artifacts/{jid}"
    remote_run(client, "mkdir -p " + shlex.quote(remote_out))
    command = (
        "find " + shlex.quote(remote_repo) + " -path '*/.git' -prune -o -path '*/.build' -prune -o "
        "-type f \\( -iname '*.dmg' -o -iname '*.pkg' -o -iname '*.ipa' -o -iname '*.zip' -o -iname '*.deb' \\) -print; "
        "find " + shlex.quote(remote_repo) + " -path '*/.git' -prune -o -path '*/.build' -prune -o "
        "-type d \\( -name '*.app' -o -name '*.xcarchive' \\) -print"
    )
    _, stdout, _ = client.exec_command(command, timeout=120)
    found = stdout.read().decode("utf-8", errors="replace").splitlines()
    scp_client = SCPClient(client.get_transport())
    results = []
    try:
        for index, remote_path in enumerate(found[:100]):
            remote_path = remote_path.strip()
            if not remote_path:
                continue
            base = remote_path.rstrip("/").split("/")[-1]
            is_bundle = base.endswith(".app") or base.endswith(".xcarchive")
            if is_bundle:
                local_name = base + ".zip"
                remote_file = remote_out + "/" + str(index) + "_" + local_name
                remote_run(client, "ditto -c -k --sequesterRsrc --keepParent " + shlex.quote(remote_path) + " " + shlex.quote(remote_file), timeout=600)
                download_path = remote_file
            else:
                local_name = base
                download_path = remote_path
            local_path = BUILDS / f"{jid}_{index}_{Path(local_name).name}"
            scp_client.get(download_path, str(local_path))
            results.append({"name": local_name, "path": str(local_path), "size": local_path.stat().st_size})
    finally:
        scp_client.close()
    return results

def execute(repository, raw_workflow, jid):
    client = None
    try:
        owner, name, clone_url = github_repo(repository)
        parsed = inspect_workflow(raw_workflow)
        if parsed["unsupported"]:
            raise ValueError("Workflow ma nieobsługiwane kroki: " + " | ".join(parsed["unsupported"]))
        if not any(x["kind"] in ("command", "theos_clone", "theos_make") for x in parsed["plan"]):
            raise ValueError("Nie znaleziono obsługiwanej komendy Swift/Xcode/Theos.")
        client, cfg = connect_mac()
        with lock:
            job["ssh"] = client
        log(f"Połączono z Maciem: {cfg['username']}@{cfg['host']}:{cfg['port']}")
        home = client.open_sftp().normalize(".")
        remote_base = cfg["remote_base"]
        if remote_base.startswith("~/"):
            remote_base = home.rstrip("/") + remote_base[1:]
        remote_base = remote_base.rstrip("/")
        remote_repo = remote_base + "/repositories/" + owner + "__" + name
        remote_run(client, "mkdir -p " + shlex.quote(remote_base + "/repositories"))
        _, check_out, _ = client.exec_command("test -d " + shlex.quote(remote_repo + "/.git") + " && echo EXISTS || echo MISSING")
        check = check_out.read().decode("utf-8", errors="replace").strip()
        if check == "MISSING":
            remote_run(client, "git clone --depth 1 " + shlex.quote(clone_url) + " " + shlex.quote(remote_repo), timeout=600)
        else:
            log("Repozytorium istnieje na Macu — używam istniejącej kopii.")
        log(f"Workflow: {parsed['name']}")
        log("Wszystkie komendy builda są wykonywane na zdalnym Macu przez SSH.")
        for step in parsed["plan"]:
            if step["kind"] == "theos_clone":
                remote_run(client, 'if [ ! -d "$HOME/theos/.git" ]; then git clone --recursive https://github.com/theos/theos.git "$HOME/theos"; else echo "Theos already exists"; fi', timeout=900)
                continue
            if step["kind"] == "theos_env":
                log("[ENV] THEOS ustawiono dla kroku make na $HOME/theos.")
                continue
            if step["kind"] == "theos_make":
                remote_run(client, 'cd ' + shlex.quote(remote_repo) + ' && export THEOS="$HOME/theos" && make package FINALPACKAGE=1', timeout=3600)
                continue
            if step["kind"] == "action":
                log(f"[POMINIĘTO] {step['name']}: {step['note']}")
                continue
            with lock:
                if job["status"] == "stopping":
                    raise InterruptedError("Build zatrzymany przez użytkownika.")
            command = "cd " + shlex.quote(remote_repo) + " && " + " ".join(shlex.quote(x) for x in step["args"])
            remote_run(client, command, timeout=3600)
        artifacts = remote_artifacts(client, remote_repo, jid)
        with lock:
            job["artifacts"] = artifacts
            if job["status"] != "stopping":
                job["status"] = "success"
        log(f"Pobrano artefakty na Windows: {len(artifacts)}")
    except InterruptedError as exc:
        log(str(exc))
        with lock:
            job["status"] = "stopped"
    except Exception as exc:
        log("ERROR: " + str(exc))
        with lock:
            job["error"] = str(exc)
            job["status"] = "failed"
    finally:
        if client:
            client.close()
        with lock:
            job["ssh"] = None
            job["channel"] = None
            job["finished_at"] = time.time()

@app.post("/api/update")
def update_app():
    """Update app files, preserving local credentials and generated data."""
    archive_url = "https://codeload.github.com/Eksemekse-dev/Workflow-runner-Mac-os-/zip/refs/heads/main"
    try:
        req = urllib.request.Request(archive_url, headers={"User-Agent": "LocalActions-Updater"})
        with urllib.request.urlopen(req, timeout=45) as response:
            payload = response.read(50 * 1024 * 1024 + 1)
        if len(payload) > 50 * 1024 * 1024:
            raise ValueError("Archiwum aktualizacji przekracza 50 MB.")
        updated, skipped = [], []
        protected = {"mac_connection.txt", ".git", ".venv", "builds", "repositories", "__pycache__"}
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            members = archive.infolist()
            if not members:
                raise ValueError("Pobrane archiwum jest puste.")
            prefix = members[0].filename.split("/", 1)[0] + "/"
            for member in members:
                if member.is_dir() or not member.filename.startswith(prefix):
                    continue
                relative = member.filename[len(prefix):]
                parts = PurePosixPath(relative).parts
                if not parts or any(part in ("", ".", "..") for part in parts):
                    skipped.append(relative)
                    continue
                if any(part.lower() in protected for part in parts):
                    skipped.append(relative)
                    continue
                destination = (ROOT / Path(*parts)).resolve()
                if ROOT.resolve() not in destination.parents:
                    skipped.append(relative)
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, destination.open("wb") as target:
                    shutil.copyfileobj(source, target)
                updated.append(relative)
        if not updated:
            raise ValueError("Nie znaleziono plików do aktualizacji.")
        return jsonify({"ok": True, "updated": updated, "skipped": skipped, "restart_required": "app.py" in updated})
    except Exception as exc:
        return jsonify({"ok": False, "error": "Aktualizacja nie powiódł się: " + str(exc)}), 400


@app.get("/")
def index():
    return render_template("index.html")

@app.get("/api/connection")
def connection_status():
    try:
        cfg = read_connection()
        return jsonify({"configured": True, "host": cfg["host"], "port": cfg["port"], "username": cfg["username"]})
    except Exception as exc:
        return jsonify({"configured": False, "error": str(exc)})

@app.post("/api/test-connection")
def test_connection():
    client = None
    try:
        client, cfg = connect_mac()
        _, stdout, _ = client.exec_command("printf 'SSH connection OK\\n'; whoami; sw_vers -productVersion", timeout=30)
        output = stdout.read().decode("utf-8", errors="replace")
        return jsonify({"ok": True, "host": cfg["host"], "port": cfg["port"], "output": output})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        if client:
            client.close()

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
        read_connection()
        github_repo(body.get("repository", ""))
        parsed = inspect_workflow(body.get("workflow", ""))
        if parsed["unsupported"]:
            return jsonify({"ok": False, "error": "Workflow zawiera nieobsługiwane kroki.", "unsupported": parsed["unsupported"]}), 400
        if not any(x["kind"] in ("command", "theos_clone", "theos_make") for x in parsed["plan"]):
            raise ValueError("Brak obsługiwanych komend Swift/Xcode/Theos.")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    jid = uuid.uuid4().hex[:12]
    with lock:
        job.update({"id": jid, "status": "running", "logs": [], "artifacts": [], "error": None,
                    "ssh": None, "channel": None, "started_at": time.time(), "finished_at": None})
    threading.Thread(target=execute, args=(body["repository"], body["workflow"], jid), daemon=True).start()
    return jsonify({"ok": True, "job_id": jid})

@app.get("/api/status")
def status():
    with lock:
        return jsonify({k: v for k, v in job.items() if k not in ("ssh", "channel")})

@app.post("/api/stop")
def stop():
    with lock:
        if job["status"] != "running":
            return jsonify({"ok": False, "error": "Nie ma aktywnego buildu."}), 409
        job["status"] = "stopping"
        channel = job["channel"]
    if channel:
        channel.close()
    return jsonify({"ok": True})

@app.get("/download/<jid>/<int:index>")
def download(jid, index):
    with lock:
        if job["id"] != jid or index < 0 or index >= len(job["artifacts"]):
            abort(404)
        artifact = job["artifacts"][index]
    path = Path(artifact["path"]).resolve()
    if not path.is_file() or BUILDS.resolve() not in path.parents:
        abort(404)
    return send_file(path, as_attachment=True, download_name=artifact["name"])

if __name__ == "__main__":
    print("LocalActions: http://127.0.0.1:5000 (LAN: http://<IP-WINDOWS>:5000)")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
