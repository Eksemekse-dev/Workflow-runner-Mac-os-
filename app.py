from __future__ import annotations
import ipaddress, io, json, os, re, shlex, shutil, subprocess, sys, threading, time, uuid, urllib.request, zipfile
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
                if not command or command.startswith('#'):
                    continue
                if command in ('set -e', 'set -eu', 'set -o pipefail', 'set -euo pipefail', 'then', 'fi'):
                    continue
                if re.fullmatch(r'if\\s+!?\\s*command\\s+-v\\s+ldid(?:\\s+[^;]+)?;?\\s*then', command):
                    continue
                try:
                    args = shlex.split(command, comments=True, posix=True)
                except ValueError as exc:
                    unsupported.append(f'{jid}, krok {number}, linia {line_no}: błędna składnia powłoki ({exc}).')
                    continue
                if not args:
                    continue
                binary = Path(args[0]).name
                item = {'job': str(jid), 'name': step.get('name', f'Krok {number}'), 'display': command}

                # Support the common shebang/chmod fallback used by IPA workflows.
                script_check = re.fullmatch(
                    r"""if\s+head\s+-c\s+2\s+(?P<path>(?:\./)?[A-Za-z0-9_./-]+\.sh)\s*\|\s*grep\s+-q\s+['"]#!['"]\s*;\s*then\s+chmod\s+\+x\s+(?P=path)\s*;\s*(?P=path)\s*;?\s*else\s+bash\s+(?P=path)\s*;?\s*fi""",
                    command,
                )
                if script_check:
                    script_path = script_check.group("path")
                    normalized = PurePosixPath(script_path.removeprefix("./"))
                    if normalized.is_absolute() or ".." in normalized.parts:
                        unsupported.append(f'{jid}, krok {number}, linia {line_no}: niebezpieczna ścieżka skryptu.')
                    else:
                        plan.append({**item, 'kind': 'script', 'path': normalized.as_posix()})
                    continue

                # A workflow may invoke a shell script directly or through sh/bash.
                script_candidate = None
                if len(args) == 1 and args[0].endswith(".sh"):
                    script_candidate = args[0]
                elif len(args) == 2 and args[0] in ("sh", "bash") and args[1].endswith(".sh"):
                    script_candidate = args[1]
                if script_candidate:
                    normalized = PurePosixPath(script_candidate.removeprefix("./"))
                    if normalized.is_absolute() or ".." in normalized.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+\.sh", normalized.as_posix()):
                        unsupported.append(f'{jid}, krok {number}, linia {line_no}: niebezpieczna ścieżka skryptu.')
                    else:
                        plan.append({**item, 'kind': 'script', 'path': normalized.as_posix()})
                    continue

                # Allow explicit executable-bit fixes for a single .sh file.
                if len(args) == 3 and args[0] == "chmod" and args[1] in ("+x", "u+x") and args[2].endswith(".sh"):
                    normalized = PurePosixPath(args[2].removeprefix("./"))
                    if normalized.is_absolute() or ".." in normalized.parts or not re.fullmatch(r"[A-Za-z0-9_./-]+\.sh", normalized.as_posix()):
                        unsupported.append(f'{jid}, krok {number}, linia {line_no}: niebezpieczna ścieżka chmod.')
                    else:
                        plan.append({**item, 'kind': 'chmod_script', 'path': normalized.as_posix()})
                    continue
                if len(args) == 5 and args[:3] == ['git', 'clone', '--recursive'] and args[3] == 'https://github.com/theos/theos.git' and args[4] == '$HOME/theos':
                    plan.append({**item, 'kind': 'theos_clone'})
                    continue
                if command.startswith('echo ') and 'THEOS=$HOME/theos' in command and '$GITHUB_ENV' in command:
                    plan.append({**item, 'kind': 'theos_env'})
                    continue
                if args in (['export', 'THEOS=$HOME/theos'], ['export', 'THEOS=${HOME}/theos']):
                    plan.append({**item, 'kind': 'theos_env'})
                    continue
                if args == ['make', 'package', 'FINALPACKAGE=1']:
                    plan.append({**item, 'kind': 'theos_make'})
                    continue
                if args == ['brew', 'install', 'ldid']:
                    plan.append({**item, 'kind': 'brew_install_ldid'})
                    continue
                if len(args) >= 2 and args[0] == 'ldid' and args[1] == '-S' and len(args) <= 3:
                    target = args[-1] if len(args) == 3 else ''
                    if target and not target.startswith('-') and re.fullmatch(r'[A-Za-z0-9_./-]+', target):
                        plan.append({**item, 'kind': 'ldid_sign', 'target': target})
                    else:
                        unsupported.append(f'{jid}, krok {number}, linia {line_no}: ldid -S wymaga ścieżki pliku.')
                    continue
                if any(op in command for op in (';', '&&', '||', '|', '>', '<', '$(', chr(96))):
                    unsupported.append(f'{jid}, krok {number}, linia {line_no}: złożone operatory powłoki nie są obsługiwane.')
                    continue
                if binary not in ALLOWED or len(args) < 2 or args[1] not in ALLOWED[binary]:
                    unsupported.append(f'{jid}, krok {number}, linia {line_no}: nieobsługiwana komenda: {command}')
                    continue
                plan.append({**item, 'kind': 'command', 'args': args})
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
        if not any(x["kind"] in ("command", "script", "chmod_script", "theos_clone", "theos_make", "brew_install_ldid", "ldid_sign") for x in parsed["plan"]):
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
            if step["kind"] in ("script", "chmod_script"):
                script_path = step["path"]
                remote_script = remote_repo + "/" + script_path
                if step["kind"] == "chmod_script":
                    remote_run(client, "chmod u+x " + shlex.quote(remote_script), timeout=60)
                else:
                    script_dir = str(PurePosixPath(script_path).parent)
                    remote_dir = remote_repo if script_dir == "." else remote_repo + "/" + script_dir
                    # Fix executable bits only for shell helpers beside/in the invoked script.
                    chmod_helpers = "find " + shlex.quote(remote_dir) + " -type f -name '*.sh' -exec chmod u+x {} +"
                    remote_run(
                        client,
                        "cd " + shlex.quote(remote_repo) + " && " + chmod_helpers + " && " + shlex.quote("./" + script_path),
                        timeout=3600,
                    )
                continue
            if step["kind"] == "theos_clone":
                remote_run(client, 'if [ ! -d "$HOME/theos/.git" ]; then git clone --recursive https://github.com/theos/theos.git "$HOME/theos"; else echo "Theos already exists"; fi', timeout=900)
                continue
            if step["kind"] == "theos_env":
                log("[ENV] THEOS ustawiono dla kroku make na $HOME/theos.")
                continue
            if step["kind"] == "theos_make":
                remote_run(client, 'cd ' + shlex.quote(remote_repo) + ' && export THEOS="$HOME/theos" && make package FINALPACKAGE=1', timeout=3600)
                continue
            if step["kind"] == "brew_install_ldid":
                remote_run(client, "brew list ldid >/dev/null 2>&1 || brew install ldid", timeout=900)
                continue
            if step["kind"] == "ldid_sign":
                remote_run(client, "cd " + shlex.quote(remote_repo) + " && ldid -S " + shlex.quote(step["target"]), timeout=120)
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

def restart_after_update():
    # Replace the running Flask process in the same terminal/console.
    time.sleep(1.25)
    os.execv(sys.executable, [sys.executable, *sys.argv])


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
        restart_required = "app.py" in updated
        if restart_required:
            threading.Thread(target=restart_after_update, daemon=True).start()
        return jsonify({"ok": True, "updated": updated, "skipped": skipped, "restart_required": restart_required})
    except Exception as exc:
        return jsonify({"ok": False, "error": "Aktualizacja nie powiodła się: " + str(exc)}), 400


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
        if not any(x["kind"] in ("command", "script", "theos_clone", "theos_make") for x in parsed["plan"]):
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



# --- Local GitHub workspace -------------------------------------------------
LOCAL_REPOS = ROOT / "repositories"
LOCAL_REPOS.mkdir(exist_ok=True)
MAX_EDITOR_FILE = 1024 * 1024

def run_local(args, cwd=None, timeout=60):
    """Run a local executable without a shell; never return credential-bearing env."""
    try:
        result = subprocess.run(args, cwd=str(cwd) if cwd else None, capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError:
        raise ValueError(f"Nie znaleziono programu: {args[0]}. Zainstaluj go i uruchom ponownie aplikację.")
    except subprocess.TimeoutExpired:
        raise ValueError("Przekroczono limit czasu operacji.")
    if result.returncode:
        message = (result.stderr or result.stdout or "Nieznany błąd").strip()
        raise ValueError(message[-2500:])
    return result.stdout.strip()

def github_cli_ready():
    if not shutil.which("gh"):
        raise ValueError("Nie znaleziono GitHub CLI (gh). Zainstaluj GitHub CLI, a następnie uruchom ponownie aplikację.")
    run_local(["gh", "auth", "status"], timeout=20)
    return run_local(["gh", "api", "user", "--jq", ".login"], timeout=20)

def safe_repo_name(value):
    value = (value or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+__[A-Za-z0-9_.-]+", value):
        raise ValueError("Nieprawidłowa nazwa lokalnego repozytorium.")
    return value

def local_repo_path(name):
    name = safe_repo_name(name)
    path = (LOCAL_REPOS / name).resolve()
    if LOCAL_REPOS.resolve() not in path.parents or not (path / ".git").exists():
        raise ValueError("Repozytorium nie istnieje w lokalnym workspace.")
    return path

def safe_project_file(repo_path, relative):
    relative = (relative or "").replace("\\", "/")
    pure = PurePosixPath(relative)
    if not relative or pure.is_absolute() or any(p in ("", ".", "..") for p in pure.parts):
        raise ValueError("Nieprawidłowa ścieżka pliku.")
    target = repo_path.joinpath(*pure.parts)
    resolved = target.resolve()
    if repo_path.resolve() not in resolved.parents:
        raise ValueError("Ścieżka wychodzi poza repozytorium.")
    if target.is_symlink():
        raise ValueError("Edytowanie dowiązań symbolicznych jest zablokowane.")
    return target

def project_workflows(repo_path):
    found = []
    workflow_dir = repo_path / ".github" / "workflows"
    if workflow_dir.is_dir():
        for path in sorted(workflow_dir.iterdir()):
            if path.is_file() and path.suffix.lower() in (".yml", ".yaml") and not path.is_symlink():
                try:
                    data = yaml.safe_load(path.read_text(encoding="utf-8"))
                    found.append({"name": str((data or {}).get("name") or path.name),
                                  "path": path.relative_to(repo_path).as_posix()})
                except Exception:
                    found.append({"name": path.name + " (nie można odczytać YAML)", "path": path.relative_to(repo_path).as_posix()})
    return found

@app.get("/api/github/status")
def github_status():
    try:
        login = github_cli_ready()
        return jsonify({"ok": True, "authenticated": True, "login": login})
    except Exception as exc:
        return jsonify({"ok": True, "authenticated": False, "error": str(exc),
                        "login_command": "gh auth login --web"})

@app.get("/api/github/repos")
def github_repositories():
    try:
        github_cli_ready()
        items = []
        for page in range(1, 6):
            raw = run_local(["gh", "api", f"/user/repos?per_page=100&page={page}&sort=updated"], timeout=45)
            batch = json.loads(raw)
            if not batch:
                break
            for item in batch:
                items.append({"full_name": item["full_name"], "private": item["private"],
                              "description": item.get("description") or "",
                              "default_branch": item.get("default_branch") or "main",
                              "clone_url": item["clone_url"]})
            if len(batch) < 100:
                break
        return jsonify({"ok": True, "repositories": items})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/clone")
def clone_project():
    body = request.get_json(silent=True) or {}
    full_name = (body.get("full_name") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name):
        return jsonify({"ok": False, "error": "Nieprawidłowa nazwa owner/repo."}), 400
    owner, name = full_name.split("/", 1)
    target = LOCAL_REPOS / f"{owner}__{name.removesuffix('.git')}"
    try:
        github_cli_ready()
        if target.exists():
            return jsonify({"ok": False, "error": "To repozytorium jest już sklonowane."}), 409
        run_local(["gh", "repo", "clone", full_name, str(target)], timeout=600)
        return jsonify({"ok": True, "name": target.name, "workflows": project_workflows(target)})
    except Exception as exc:
        shutil.rmtree(target, ignore_errors=True)
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.get("/api/projects")
def list_local_projects():
    items = []
    for path in sorted(LOCAL_REPOS.iterdir()):
        if path.is_dir() and (path / ".git").exists() and not path.is_symlink():
            try:
                branch = run_local(["git", "branch", "--show-current"], cwd=path, timeout=10)
                status = run_local(["git", "status", "--short"], cwd=path, timeout=10)
                items.append({"name": path.name, "branch": branch, "dirty": bool(status),
                              "workflows": project_workflows(path)})
            except Exception:
                continue
    return jsonify({"ok": True, "projects": items})

@app.get("/api/projects/<name>/tree")
def project_tree(name):
    try:
        root = local_repo_path(name)
        relative = request.args.get("path", "")
        folder = root if not relative else safe_project_file(root, relative)
        if not folder.is_dir():
            raise ValueError("To nie jest katalog.")
        entries = []
        for item in sorted(folder.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))[:500]:
            if item.name == ".git" or item.is_symlink():
                continue
            entries.append({"name": item.name, "path": item.relative_to(root).as_posix(),
                            "directory": item.is_dir()})
        return jsonify({"ok": True, "entries": entries, "path": relative})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.get("/api/projects/<name>/file")
def read_project_file(name):
    try:
        root = local_repo_path(name)
        target = safe_project_file(root, request.args.get("path", ""))
        if not target.is_file() or target.stat().st_size > MAX_EDITOR_FILE:
            raise ValueError("Plik nie istnieje, nie jest zwykłym plikiem albo przekracza limit 1 MB.")
        content = target.read_text(encoding="utf-8")
        return jsonify({"ok": True, "path": request.args["path"], "content": content})
    except UnicodeDecodeError:
        return jsonify({"ok": False, "error": "Edytor obsługuje pliki tekstowe UTF-8."}), 400
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/<name>/file")
def save_project_file(name):
    body = request.get_json(silent=True) or {}
    try:
        root = local_repo_path(name)
        relative = body.get("path", "")
        target = safe_project_file(root, relative)
        content = body.get("content")
        if not isinstance(content, str) or len(content.encode("utf-8")) > MAX_EDITOR_FILE:
            raise ValueError("Treść musi być tekstem UTF-8 o rozmiarze do 1 MB.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="")
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/<name>/file/new")
def create_project_file(name):
    body = request.get_json(silent=True) or {}
    try:
        root = local_repo_path(name)
        target = safe_project_file(root, body.get("path", ""))
        if target.exists():
            raise ValueError("Plik już istnieje.")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("", encoding="utf-8")
        return jsonify({"ok": True})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.get("/api/projects/<name>/git")
def project_git_status(name):
    try:
        root = local_repo_path(name)
        branch = run_local(["git", "branch", "--show-current"], cwd=root)
        status = run_local(["git", "status", "--short"], cwd=root)
        return jsonify({"ok": True, "branch": branch, "status": status,
                        "workflows": project_workflows(root)})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/<name>/pull")
def pull_project(name):
    try:
        root = local_repo_path(name)
        dirty = run_local(["git", "status", "--porcelain"], cwd=root)
        if dirty:
            raise ValueError("Masz lokalne zmiany. Zapisz je i wykonaj push albo commit przed Pull.")
        output = run_local(["git", "pull", "--ff-only"], cwd=root, timeout=180)
        return jsonify({"ok": True, "output": output or "Repozytorium jest aktualne."})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/<name>/push")
def push_project(name):
    body = request.get_json(silent=True) or {}
    message = (body.get("message") or "").strip()
    if not message or len(message) > 200:
        return jsonify({"ok": False, "error": "Podaj opis commita (1–200 znaków)."}), 400
    try:
        root = local_repo_path(name)
        run_local(["git", "add", "-A"], cwd=root, timeout=60)
        changed = run_local(["git", "status", "--porcelain"], cwd=root)
        if not changed:
            raise ValueError("Brak zmian do wysłania.")
        run_local(["git", "commit", "-m", message], cwd=root, timeout=60)
        output = run_local(["git", "push"], cwd=root, timeout=180)
        return jsonify({"ok": True, "output": output or "Push zakończony."})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400


if __name__ == "__main__":
    print("LocalActions: http://127.0.0.1:5000 (LAN: http://<IP-WINDOWS>:5000)")
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
