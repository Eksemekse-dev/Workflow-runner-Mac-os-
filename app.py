from __future__ import annotations
import base64, hmac, ipaddress, io, itertools, json, os, re, secrets, shlex, shutil, subprocess, sys, threading, time, uuid, urllib.request, zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse
import paramiko, yaml
try:
    from flask_sock import Sock
except ImportError:  # po aktualizacji z poziomu aplikacji biblioteka może jeszcze nie być zainstalowana
    Sock = None
from scp import SCPClient
from flask import Flask, abort, jsonify, render_template, request, send_file
from expressions import EXPRESSION, condition, evaluate, interpolate, to_text

ROOT = Path(__file__).resolve().parent
BUILDS = ROOT / "builds"
CONFIG_FILE = ROOT / "mac_connection.txt"
BUILDS.mkdir(exist_ok=True)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1024 * 1024
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}
sock = Sock(app) if Sock else None
desktop_tickets = {}  # jednorazowe bilety do WebSocketu pulpitu
lock = threading.RLock()
job = {"id": None, "status": "idle", "logs": [], "artifacts": [], "error": None, "ssh": None, "channel": None, "started_at": None, "finished_at": None,
       "steps": [], "workflow_name": None, "repository": None}
history = []  # zakończone uruchomienia (w pamięci, do restartu aplikacji)
current_step = None
KNOWN_ACTIONS = ("actions/checkout@", "actions/setup-python@", "actions/setup-node@", "maxim-lobanov/setup-xcode@", "actions/upload-artifact@")

def log(message):
    with lock:
        job["logs"].append(str(message))
        job["logs"] = job["logs"][-4000:]
        if current_step is not None:
            current_step["logs"] = (current_step["logs"] + [str(message)])[-1500:]

def new_step(job_name, name, command=""):
    return {"job": job_name, "name": name, "command": command, "status": "queued",
            "logs": [], "started_at": None, "finished_at": None}

def begin_step(index):
    """Zamyka poprzedni krok jako udany i rozpoczyna wskazany."""
    global current_step
    with lock:
        end_step("success")
        current_step = job["steps"][index]
        current_step.update(status="running", started_at=time.time())

def end_step(result):
    global current_step
    with lock:
        if current_step is not None:
            if current_step["status"] == "running":
                current_step.update(status=result, finished_at=time.time())
            current_step = None

def snapshot():
    return {k: v for k, v in job.items() if k not in ("ssh", "channel")}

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
    # Panel wykonuje dowolne komendy na Macu, więc spoza tego komputera wymaga hasła.
    # Pulpit: przeglądarki (Safari) nie zawsze wysyłają hasło przy WebSocket, więc używa biletu.
    if request.path == "/ws/desktop":
        with lock:
            expires = desktop_tickets.pop(request.args.get("ticket", ""), 0)
        if expires < time.time():
            abort(403)
        return
    if not client_ip.is_loopback:
        auth = request.authorization
        given = (auth.password or "") if auth else ""
        if not hmac.compare_digest(given.encode(), panel_password().encode()):
            return "Wymagane hasło panelu.", 401, {"WWW-Authenticate": 'Basic realm="LocalActions"'}

def panel_password():
    path = ROOT / "panel_password.txt"
    if not path.is_file() or not path.read_text(encoding="utf-8").strip():
        path.write_text(secrets.token_urlsafe(6), encoding="utf-8")
    return path.read_text(encoding="utf-8").strip()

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

def check_branch(value):
    value = str(value or "").strip()
    if value and (not re.fullmatch(r"(?!-)[^\s~^:?*\[\\]{1,200}", value) or ".." in value):
        raise ValueError("Nieprawidłowa nazwa gałęzi.")
    return value

def ordered_jobs(jobs):
    done, result = set(), []
    def visit(jid, seen):
        if jid in done:
            return
        if jid in seen or jid not in jobs:
            raise ValueError(f"Błędne 'needs' przy jobie '{jid}'.")
        definition = jobs[jid] if isinstance(jobs[jid], dict) else {}
        needs = definition.get("needs") or []
        for other in ([needs] if isinstance(needs, str) else needs):
            visit(other, seen | {jid})
        done.add(jid)
        result.append((jid, definition))
    for jid in jobs:
        visit(jid, set())
    return result

def matrix_combinations(matrix):
    if not isinstance(matrix, dict):
        raise ValueError("matrix musi być mapą.")
    axes = {k: v for k, v in matrix.items() if k not in ("include", "exclude")}
    include, exclude = matrix.get("include") or [], matrix.get("exclude") or []
    if any(not isinstance(v, list) for v in axes.values()):
        raise ValueError("Każda oś matrix musi być listą.")
    if any(not isinstance(rules, list) or any(not isinstance(x, dict) for x in rules) for rules in (include, exclude)):
        raise ValueError("matrix.include i matrix.exclude muszą być listami map.")
    combos = [dict(zip(axes, values)) for values in itertools.product(*axes.values())] if axes else []
    combos = [c for c in combos if not any(all(c.get(k) == v for k, v in rule.items()) for rule in exclude)]
    extra = []
    for item in include:
        matching = [c for c in combos if all(c[k] == v for k, v in item.items() if k in axes)]
        for combo in matching:
            combo.update(item)
        if not matching:
            extra.append(dict(item))
    combos += extra
    if len(combos) > 30:
        raise ValueError("matrix ma więcej niż 30 wariantów.")
    return combos

def evaluate_tree(node, context):
    """Rozwija wyrażenia w definicji matrix; samo ${{ }} może dać listę lub mapę."""
    if isinstance(node, dict):
        return {k: evaluate_tree(v, context) for k, v in node.items()}
    if isinstance(node, list):
        return [evaluate_tree(v, context) for v in node]
    if isinstance(node, str):
        whole = EXPRESSION.fullmatch(node.strip())
        return evaluate(whole[1], context) if whole else interpolate(node, context)
    return node

def dispatch_inputs(data):
    triggers = data.get("on", data.get(True))  # YAML 1.1 czyta "on" jako true
    dispatch = triggers.get("workflow_dispatch") if isinstance(triggers, dict) else None
    result = {}
    for key, spec in ((dispatch or {}).get("inputs") or {}).items():
        spec = spec or {}
        result[key] = spec.get("default", False if spec.get("type") == "boolean" else "")
    return result

def expand_jobs(data):
    context = {"inputs": dispatch_inputs(data), "github": {"event_name": "workflow_dispatch"}}
    for jid, definition in ordered_jobs(data["jobs"]):
        needs = definition.get("needs") or []
        needs = [needs] if isinstance(needs, str) else list(needs)
        matrix = (definition.get("strategy") or {}).get("matrix")
        if matrix is None:
            yield str(jid), str(jid), needs, {}, definition
            continue
        for values in matrix_combinations(evaluate_tree(matrix, context)):
            label = f"{jid} ({', '.join(to_text(v) for v in values.values())})"
            yield label, str(jid), needs, values, definition

def inspect_workflow(raw):
    if not raw or len(raw) > 250000:
        raise ValueError("Workflow jest pusty albo przekracza limit 250 KB.")
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ValueError(f"Niepoprawny YAML: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), dict) or not data["jobs"]:
        raise ValueError("Workflow musi zawierać sekcję jobs.")
    plan, unsupported, warnings = [], [], []
    inputs = dispatch_inputs(data)
    uploads = False

    def defaults(node):
        return ((node.get("defaults") or {}).get("run") or {})

    def check(text, where):
        probe = {"inputs": inputs}
        for match in EXPRESSION.finditer(str(text)):
            if re.search(r"\bhashFiles\s*\(", match[1]):
                unsupported.append(f"{where}: hashFiles() nie jest obsługiwane.")
            elif not re.search(r"\bfromJSON\b", match[1]):
                try:
                    evaluate(match[1], probe)
                except (ValueError, IndexError) as exc:
                    unsupported.append(f"{where}: {exc}")
            if re.search(r"\bsecrets\.", match[1]):
                warnings.append(f"{where}: sekrety nie są dostępne (będą puste).")

    for label, base, needs, matrix, definition in expand_jobs(data):
        context = {"matrix": matrix, "inputs": inputs, "github": {"event_name": "workflow_dispatch"}}
        runner = definition.get("runs-on")
        runners = [interpolate(x, context) for x in (runner if isinstance(runner, list) else [runner])]
        if not any(x.lower().startswith("macos") for x in runners):
            raise ValueError(f"Job '{label}' nie używa runnera macOS.")
        job_if = definition.get("if")
        for number, step in enumerate(definition.get("steps") or [], 1):
            where = f"{label}, krok {number}"
            if not isinstance(step, dict):
                unsupported.append(f"{where}: nieprawidłowy krok.")
                continue
            item = {"job": label, "base": base, "needs": needs, "matrix": matrix, "job_if": job_if,
                    "id": step.get("id"), "if": step.get("if"),
                    "continue_on_error": step.get("continue-on-error", False)}
            if "uses" in step:
                action = str(step["uses"])
                with_ = step.get("with") or {}
                item.update(kind="action", action=action, note="Akcje GitHuba nie są wykonywane.",
                            name=interpolate(step.get("name", action), context))
                if action.startswith("actions/upload-artifact@"):
                    uploads = True
                    item["paths"] = str(with_.get("path", ""))
                elif action.startswith("actions/checkout@"):
                    item["full_history"] = str(with_.get("fetch-depth", "")) == "0"
                elif not action.startswith("actions/cache@"):
                    warnings.append(f"{where}: akcja {action} zostanie pominięta. Potrzebne narzędzia muszą być już na Macu.")
                plan.append(item)
                continue
            script = step.get("run")
            if not isinstance(script, str):
                unsupported.append(f"{where}: wymagane run lub uses.")
                continue
            explicit = step.get("shell") or defaults(definition).get("shell") or defaults(data).get("shell")
            shell = str(explicit or "bash")
            if shell not in ("bash", "sh", "zsh"):
                unsupported.append(f"{where}: powłoka '{shell}' nie jest obsługiwana.")
                shell = "bash"
            cwd = str(step.get("working-directory") or defaults(definition).get("working-directory")
                      or defaults(data).get("working-directory") or "")
            layers = [node.get("env") or {} for node in (data, definition, step)]
            for layer in layers:
                for key, value in layer.items():
                    if not re.fullmatch(r"[A-Za-z_]\w*", str(key)):
                        unsupported.append(f"{where}: błędna nazwa zmiennej {key}.")
                    check(value, where)
            check(script + "\n" + cwd, where)
            first = next((x.strip() for x in script.splitlines() if x.strip()), "run")
            item.update(kind="script", script=script, shell=shell, pipefail=explicit == "bash",
                        cwd=cwd, env=layers, name=interpolate(step.get("name") or first, context))
            plan.append(item)
    return {"name": str(data.get("name", "GitHub Actions workflow")), "plan": plan, "inputs": inputs,
            "unsupported": unsupported, "warnings": list(dict.fromkeys(warnings)), "uploads": uploads}

# Bez Homebrew "brew install x" przechodzi, jeśli program x już jest.
BREW_SHIM = r"""
if ! command -v brew >/dev/null 2>&1; then
  brew() {
    [ "$1" = "update" ] && return 0
    if [ "$1" = "list" ] || [ "$1" = "install" ]; then
      shift; _missing=0
      for _f in "$@"; do
        case "$_f" in -*) continue;; esac
        command -v "$_f" >/dev/null 2>&1 || { echo "Brak Homebrew, zainstaluj ręcznie na Macu: $_f" >&2; _missing=1; }
      done
      return $_missing
    fi
    echo "Brak Homebrew na Macu (brew $*)" >&2; return 1
  }
fi
"""

def parse_kv(text):
    """Format plików GITHUB_ENV i GITHUB_OUTPUT: K=V albo K<<KONIEC ... KONIEC."""
    result, lines = {}, iter(text.split("\n"))
    for line in lines:
        heredoc = re.fullmatch(r"([^=<]+)<<(.+)", line)
        if heredoc:
            value = []
            for extra in lines:
                if extra == heredoc[2]:
                    break
                value.append(extra)
            result[heredoc[1]] = "\n".join(value)
        elif "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result

def resolve_step(step, context):
    """Zwraca (skrypt, katalog, env) z rozwiniętymi wyrażeniami."""
    env = {}
    context["env"] = dict(context["job_env"])
    for layer in step["env"]:
        for key, value in layer.items():
            resolved = interpolate(to_text(value), context)
            # pusty token nie może przesłonić logowania gh na Macu
            if not (str(key) in ("GH_TOKEN", "GITHUB_TOKEN") and not resolved):
                env[str(key)] = context["env"][str(key)] = resolved
    env.update(context["job_env"])  # GITHUB_ENV z wcześniejszych kroków
    context["env"].update(context["job_env"])
    return interpolate(step["script"], context), interpolate(step["cwd"], context), env

def build_step_script(step, script, cwd, env, context, files, paths):
    github = context["github"]
    exports = {"CI": "true", "GITHUB_ACTIONS": "true", "RUNNER_OS": "macOS",
               "GITHUB_WORKSPACE": github["workspace"], "GITHUB_REPOSITORY": github["repository"],
               "GITHUB_REF": github["ref"], "GITHUB_REF_NAME": github["ref_name"], "GITHUB_SHA": github["sha"],
               "GITHUB_EVENT_NAME": github["event_name"], "GITHUB_RUN_NUMBER": github["run_number"],
               "RUNNER_TEMP": context["runner"]["temp"], **files, **env}
    lines = ["set -e"] + [f"export {k}={shlex.quote(to_text(v))}" for k, v in exports.items()]
    lines += [f"export PATH={shlex.quote(p)}:\"$PATH\"" for p in paths]
    lines.append(BREW_SHIM)
    lines.append('cd "$GITHUB_WORKSPACE"')
    if cwd:
        lines.append("cd " + shlex.quote(cwd))
    if step["pipefail"]:
        lines.append("set -o pipefail")
    # Świeży runner GitHuba nie ma Theos; na stałym Macu nie klonujemy go drugi raz.
    script = re.sub(r"(?m)^(\s*)(git clone [^\n]*github\.com/theos/theos(?:\.git)? +\"?\$\{?HOME\}?/theos\"?\s*)$",
                    r'\1[ -d "$HOME/theos/.git" ] || \2', script)
    return "\n".join(lines + [script, ""])

def remote_read(client, command):
    _, stdout, _ = client.exec_command(command, timeout=60)
    return stdout.read().decode("utf-8", errors="replace")

def run_step(client, step, context, state, index, state_dir):
    """Wykonuje jeden krok 'run' i zbiera jego GITHUB_ENV / PATH / OUTPUT."""
    script, cwd, env = resolve_step(step, context)
    base = f"{state_dir}/step{index}"
    files = {"GITHUB_ENV": base + ".env", "GITHUB_PATH": base + ".path",
             "GITHUB_OUTPUT": base + ".output", "GITHUB_STEP_SUMMARY": base + ".summary"}
    content = build_step_script(step, script, cwd, env, context, files, state["path"])
    encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
    target = shlex.quote(base + ".sh")
    touch = "touch " + " ".join(shlex.quote(x) for x in files.values())
    command = f"{touch} && echo {encoded} | base64 --decode > {target} && {step['shell']} {target} </dev/null"
    try:
        remote_run(client, command, label=script.strip())
    finally:
        read = lambda key: remote_read(client, "cat " + shlex.quote(files[key]) + " 2>/dev/null")
        state["env"].update(parse_kv(read("GITHUB_ENV")))
        state["path"] += [x for x in read("GITHUB_PATH").split("\n") if x]
        state["outputs"] = parse_kv(read("GITHUB_OUTPUT"))

def run_plan(client, parsed, remote_repo, state_dir, repository):
    """Wykonuje kroki jak GitHub: if, continue-on-error, needs. Zwraca (błędy, ścieżki artefaktów)."""
    git = "git -C " + shlex.quote(remote_repo) + " "
    sha = remote_read(client, git + "rev-parse HEAD").strip()
    ref_name = remote_read(client, git + "rev-parse --abbrev-ref HEAD").strip()
    github = {"workspace": remote_repo, "repository": repository, "repository_owner": repository.split("/")[0],
              "sha": sha, "ref_name": ref_name, "ref": "refs/heads/" + ref_name,
              "event_name": "workflow_dispatch", "run_number": str(int(time.time() // 60)), "token": ""}
    states, failed_jobs, errors, artifacts = {}, set(), [], []
    for index, step in enumerate(parsed["plan"], 1):
        with lock:
            if job["status"] == "stopping":
                raise InterruptedError("Build zatrzymany przez użytkownika.")
        begin_step(index)
        state = states.setdefault(step["job"], {"env": {}, "path": [], "steps": {}, "failed": False, "outputs": {}})
        context = {"github": github, "matrix": step["matrix"], "inputs": parsed["inputs"],
                   "runner": {"os": "macOS", "temp": state_dir + "/tmp"}, "steps": state["steps"],
                   "job_env": state["env"], "env": dict(state["env"]), "secrets": {}}
        state["outputs"] = {}
        outcome = "skipped"
        try:
            blocked = any(x in failed_jobs for x in step["needs"])
            run = (condition(step["job_if"], context, blocked)
                   and condition(step["if"], context, state["failed"]))
            if not run:
                log("Pominięto: warunek if nie jest spełniony.")
            elif step["kind"] == "action":
                if step.get("full_history") and remote_read(client, git + "rev-parse --is-shallow-repository").strip() == "true":
                    remote_run(client, git + "fetch --unshallow --tags origin", timeout=900)
                    outcome = "success"
                elif step.get("paths"):
                    artifacts += interpolate(step["paths"], context).split()
                    outcome = "success"
                else:
                    log(f"[POMINIĘTO] {step['name']}: {step['note']}")
            else:
                run_step(client, step, context, state, index, state_dir)
                outcome = "success"
        except InterruptedError:
            raise
        except (RuntimeError, ValueError, IndexError, TimeoutError) as exc:
            log("ERROR: " + str(exc))
            outcome = "failure"
        conclusion = outcome
        if outcome == "failure":
            if step["continue_on_error"] in (True, "true"):
                conclusion = "success"
                log("continue-on-error: build idzie dalej.")
            else:
                state["failed"] = True
                failed_jobs.add(step["base"])
                errors.append(f"{step['job']}: {step['name']}")
        if step["id"]:
            state["steps"][step["id"]] = {"outputs": state["outputs"], "outcome": outcome, "conclusion": conclusion}
        end_step(outcome)
    return errors, artifacts

def remote_run(client, command, timeout=3600, label=None):
    log("$ " + (label or command))
    # Sesja SSH bez logowania nie widzi katalogów Homebrew (brew, ldid).
    command = 'export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/opt/local/bin:$HOME/.cargo/bin"; ' + command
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

def remote_artifacts(client, remote_repo, jid, extra_paths=(), scan=True, newer=None):
    _, home_stream, _ = client.exec_command("printf %s \"$HOME\"")
    home = home_stream.read().decode("utf-8", errors="replace").strip()
    remote_out = home.rstrip("/") + f"/LocalActions-artifacts/{jid}"
    remote_run(client, "mkdir -p " + shlex.quote(remote_out))
    command = (
        "find " + shlex.quote(remote_repo) + " -path '*/.git' -prune -o -path '*/.build' -prune -o "
        "-type f \\( -iname '*.dmg' -o -iname '*.pkg' -o -iname '*.ipa' -o -iname '*.zip' -o -iname '*.deb' -o -iname '*.dylib' \\) -print; "
        "find " + shlex.quote(remote_repo) + " -path '*/.git' -prune -o -path '*/.build' -prune -o "
        "-type d \\( -name '*.app' -o -name '*.xcarchive' \\) -print"
    )
    if not scan:  # workflow sam wskazuje artefakty
        command = "true"
    for pattern in extra_paths:  # ścieżki z actions/upload-artifact
        pattern = pattern.removeprefix("./").rstrip("/")
        if not pattern or pattern.startswith(("/", "!", "~")) or ".." in pattern or "${{" in pattern:
            continue
        full = remote_repo + "/" + pattern
        command += ("; find " + shlex.quote(remote_repo) + " -type f \\( -path " + shlex.quote(full)
                    + " -o -path " + shlex.quote(full + "/*") + " \\) -print")
    if newer:  # skrypt .sh: tylko to, co powstało lub zmieniło się w trakcie uruchomienia
        command = new_files_command(remote_repo, newer)
    _, stdout, _ = client.exec_command(command, timeout=120)
    found = list(dict.fromkeys(stdout.read().decode("utf-8", errors="replace").splitlines()))
    scp_client = SCPClient(client.get_transport())
    results = []
    try:
        for index, remote_path in enumerate(found[:100]):
            remote_path = remote_path.strip()
            if not remote_path:
                continue
            base = remote_path.rstrip("/").split("/")[-1]
            is_bundle = base.endswith((".app", ".xcarchive", ".framework"))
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

def new_files_command(remote_repo, marker):
    """Gotowe paczki nowsze niż znacznik; gdy ich brak, wszystkie nowe pliki (do 50)."""
    repo, mark = shlex.quote(remote_repo), shlex.quote(marker)
    packages = " -o ".join(f"-iname '*.{x}'" for x in ("ipa", "tipa", "deb", "dylib", "a", "pkg", "dmg", "zip"))
    bundles = "-name '*.app' -o -name '*.xcarchive' -o -name '*.framework'"
    skip = f"find {repo} \\( -name .git -o -name .build -o -name DerivedData -o -name node_modules \\) -prune -o"
    return (f"found=$({skip} \\( -type d \\( {bundles} \\) -newer {mark} -print -prune \\) "
            f"-o \\( -type f -newer {mark} \\( {packages} \\) -print \\)); "
            f'if [ -n "$found" ]; then printf \'%s\\n\' "$found"; '
            f"else {skip} -type f -newer {mark} -print | head -50; fi")

def execute(repository, raw_workflow, jid, branch="", new_files=False):
    client = None
    try:
        owner, name, clone_url = github_repo(repository)
        parsed = inspect_workflow(raw_workflow)
        if parsed["unsupported"]:
            raise ValueError("Workflow ma nieobsługiwane kroki: " + " | ".join(parsed["unsupported"]))
        with lock:
            job["workflow_name"] = parsed["name"]
            job["steps"] = ([new_step(parsed["plan"][0]["job"], "Przygotowanie (SSH i repozytorium)")]
                            + [new_step(x["job"], x["name"]) for x in parsed["plan"]]
                            + [new_step(parsed["plan"][-1]["job"], "Pobieranie artefaktów")])
        begin_step(0)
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
        if branch:
            # Kopia na Macu należy do aplikacji: ustawiamy ją dokładnie na stan gałęzi z GitHuba.
            git = "git -C " + shlex.quote(remote_repo) + " "
            remote_run(client, git + "fetch --depth 1 origin " + shlex.quote("refs/heads/" + branch), timeout=600)
            remote_run(client, git + "checkout -f -B " + shlex.quote(branch) + " FETCH_HEAD")
            remote_run(client, git + "clean -fdx -e .build -e target")
        log(f"Workflow: {parsed['name']}")
        log("Wszystkie komendy builda są wykonywane na zdalnym Macu przez SSH.")
        # Skrypty z repozytoriów tworzonych na Windowsie często nie mają prawa uruchamiania.
        remote_run(client, "find " + shlex.quote(remote_repo) + " -name '*.sh' -type f -exec chmod u+x {} +",
                   label="chmod u+x dla plików .sh")
        state_dir = home.rstrip("/") + "/LocalActions-run/" + jid
        remote_run(client, "mkdir -p " + shlex.quote(state_dir + "/tmp"), label="przygotowanie katalogu roboczego")
        marker = state_dir + "/start"
        remote_run(client, "touch " + shlex.quote(marker), label="znacznik czasu startu")
        errors, upload_paths = run_plan(client, parsed, remote_repo, state_dir, f"{owner}/{name}")
        begin_step(len(job["steps"]) - 1)
        artifacts = remote_artifacts(client, remote_repo, jid, upload_paths, scan=not parsed["uploads"],
                                     newer=marker if new_files else None)
        with lock:
            job["artifacts"] = artifacts
            if job["status"] != "stopping":
                job["status"] = "failed" if errors else "success"
                job["error"] = "; ".join(errors) or None
        log(f"Pobrano artefakty na Windows: {len(artifacts)}")
        end_step("success")
    except InterruptedError as exc:
        log(str(exc))
        end_step("cancelled")
        with lock:
            job["status"] = "stopped"
    except Exception as exc:
        log("ERROR: " + str(exc))
        with lock:
            stopped = job["status"] == "stopping"
        end_step("cancelled" if stopped else "failure")
        with lock:
            job["error"] = str(exc)
            job["status"] = "stopped" if stopped else "failed"
    finally:
        if client:
            client.close()
        with lock:
            job["ssh"] = None
            job["channel"] = None
            job["finished_at"] = time.time()
            for step in job["steps"]:
                if step["status"] == "queued":
                    step["status"] = "skipped"
            history.insert(0, snapshot())
            del history[20:]

RESTART_CODE = 3

def restart_after_update():
    # Proces nadrzędny (patrz koniec pliku) po tym kodzie uruchomi serwer od nowa.
    time.sleep(1.25)
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-r", str(ROOT / "requirements.txt")], timeout=180)
    except (OSError, subprocess.SubprocessError):
        pass
    os._exit(RESTART_CODE)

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
        protected = {"mac_connection.txt", "panel_password.txt", ".git", ".venv", "builds", "repositories", "__pycache__"}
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
        restart = any(x in updated for x in ("app.py", "expressions.py", "requirements.txt"))
        if restart:
            threading.Thread(target=restart_after_update, daemon=True).start()
        return jsonify({"ok": True, "updated": updated, "skipped": skipped, "restart_required": restart})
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
    return launch(request.get_json(silent=True) or {})

def launch(body, new_files=False):
    with lock:
        if job["status"] in ("running", "stopping"):
            return jsonify({"ok": False, "error": "Build już trwa."}), 409
    try:
        read_connection()
        github_repo(body.get("repository", ""))
        branch = check_branch(body.get("branch"))
        parsed = inspect_workflow(body.get("workflow", ""))
        if parsed["unsupported"]:
            return jsonify({"ok": False, "error": "Workflow zawiera nieobsługiwane kroki.", "unsupported": parsed["unsupported"]}), 400
        if not any(x["kind"] == "script" for x in parsed["plan"]):
            raise ValueError("Workflow nie ma żadnego kroku 'run'.")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    jid = uuid.uuid4().hex[:12]
    with lock:
        job.update({"id": jid, "status": "running", "logs": [], "artifacts": [], "error": None,
                    "ssh": None, "channel": None, "started_at": time.time(), "finished_at": None,
                    "steps": [], "workflow_name": parsed["name"], "branch": branch,
                    "repository": "/".join(github_repo(body["repository"])[:2])})
    threading.Thread(target=execute, args=(body["repository"], body["workflow"], jid, branch, new_files), daemon=True).start()
    return jsonify({"ok": True, "job_id": jid})

@app.get("/api/projects/<name>/scripts")
def project_scripts(name):
    try:
        root = local_repo_path(name)
        found = []
        for folder, dirs, files in os.walk(root):
            dirs[:] = [d for d in dirs if d not in (".git", ".build", "node_modules", "target")]
            found += [(Path(folder) / f).relative_to(root).as_posix() for f in files
                      if f.endswith(".sh") and not (Path(folder) / f).is_symlink()]
        return jsonify({"ok": True, "scripts": sorted(found)[:200]})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/start-script")
def start_script():
    """Uruchamia plik .sh z projektu tak jak workflow z jednym krokiem."""
    body = request.get_json(silent=True) or {}
    try:
        root = local_repo_path(body.get("project", ""))
        path = str(body.get("path", ""))
        target = safe_project_file(root, path)
        if not path.endswith(".sh") or not target.is_file():
            raise ValueError("Wybierz istniejący plik .sh.")
        arguments = shlex.split(str(body.get("args", "")))
        if "${{" in path + " ".join(arguments):
            raise ValueError("Niedozwolone znaki w argumentach.")
        file = shlex.quote("./" + path)
        args = " ".join(shlex.quote(x) for x in arguments)
        run = (f"if head -c 2 {file} | grep -q '#!'; then chmod +x {file}; {file} {args}; "
               f"else bash {file} {args}; fi")
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    workflow = yaml.safe_dump({"name": path, "jobs": {"script": {"runs-on": "macos", "steps": [{"name": path, "run": run}]}}})
    repository = "https://github.com/" + root.name.replace("__", "/", 1)
    return launch({"repository": repository, "workflow": workflow, "branch": body.get("branch")}, new_files=True)

@app.post("/api/terminal")
def terminal():
    """Pojedyncza komenda na Macu; katalog roboczy jest pamiętany po stronie przeglądarki."""
    body = request.get_json(silent=True) or {}
    command, cwd = str(body.get("command", "")).strip(), str(body.get("cwd", ""))
    if not command:
        return jsonify({"ok": False, "error": "Wpisz komendę."}), 400
    wrapper = ('export PATH="$PATH:/opt/homebrew/bin:/usr/local/bin:/opt/local/bin:$HOME/.cargo/bin"\n'
               "trap 'printf \"\\n\\001%s\" \"$PWD\"' EXIT\n"
               + ("cd " + shlex.quote(cwd) + " || exit 1\n" if cwd else "cd\n") + command + "\n")
    client = None
    try:
        client, _ = connect_mac()
        _, stdout, _ = client.exec_command("bash -c " + shlex.quote(wrapper) + " </dev/null", timeout=120)
        channel = stdout.channel
        channel.set_combine_stderr(True)
        output, deadline, note = b"", time.time() + 120, ""
        while not (channel.exit_status_ready() and not channel.recv_ready()):
            if channel.recv_ready():
                output = (output + channel.recv(65536))[-200000:]
            elif time.time() > deadline:
                note = "\n[przerwano po 120 s; dłuższe zadania uruchamiaj jako skrypt .sh]"
                break
            else:
                time.sleep(0.05)
        code = None if note else channel.recv_exit_status()
        text, _, new_cwd = output.decode("utf-8", errors="replace").partition("\x01")
        return jsonify({"ok": True, "output": text.rstrip("\n") + note, "code": code, "cwd": new_cwd or cwd})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    finally:
        if client:
            client.close()

@app.post("/api/desktop/ticket")
def desktop_ticket():
    if not request.is_json:
        abort(400)
    if not sock:
        return jsonify({"ok": False, "error": "Brak biblioteki: python -m pip install -r requirements.txt i uruchom aplikację ponownie."}), 400
    ticket = secrets.token_urlsafe(24)
    with lock:
        for old in [k for k, expires in desktop_tickets.items() if expires < time.time()]:
            del desktop_tickets[old]
        desktop_tickets[ticket] = time.time() + 30
    return jsonify({"ok": True, "ticket": ticket})

def desktop_socket(ws):
    """Tunel WebSocket -> SSH -> Udostępnianie ekranu (VNC) na Macu."""
    client = None
    try:
        client, _ = connect_mac()
        channel = client.get_transport().open_channel("direct-tcpip", ("127.0.0.1", 5900), ("127.0.0.1", 0), timeout=10)
    except Exception as exc:
        if client:
            client.close()
        ws.close(1011, ("Brak połączenia z ekranem Maca: " + str(exc))[:100])
        return

    def from_mac():
        try:
            while True:
                data = channel.recv(65536)
                if not data:
                    break
                ws.send(data)
        except Exception:
            pass
        finally:
            try:
                ws.close()
            except Exception:
                pass

    threading.Thread(target=from_mac, daemon=True).start()
    try:
        while True:
            data = ws.receive()
            if data is None:
                break
            channel.sendall(data.encode() if isinstance(data, str) else data)
    finally:
        channel.close()
        client.close()

if sock:
    sock.route("/ws/desktop")(desktop_socket)

@app.get("/api/status")
def status():
    with lock:
        return jsonify(snapshot())

@app.get("/api/runs")
def runs():
    with lock:
        items = list(history)
        if job["status"] in ("running", "stopping"):
            items.insert(0, snapshot())
        keys = ("id", "status", "workflow_name", "repository", "branch", "started_at", "finished_at")
        return jsonify({"ok": True, "runs": [{k: r.get(k) for k in keys} for r in items]})

@app.get("/api/runs/<jid>")
def run_detail(jid):
    with lock:
        run = find_run(jid)
        if not run:
            abort(404)
        return jsonify(run)

def find_run(jid):
    if job["id"] == jid:
        return snapshot()
    return next((r for r in history if r["id"] == jid), None)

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
        run = find_run(jid)
        if not run or index < 0 or index >= len(run["artifacts"]):
            abort(404)
        artifact = run["artifacts"][index]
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

@app.get("/api/projects/<name>/branches")
def project_branches(name):
    try:
        root = local_repo_path(name)
        warning = None
        try:
            run_local(["git", "fetch", "--prune", "origin"], cwd=root, timeout=30)
        except ValueError:
            warning = "Nie udało się odświeżyć listy gałęzi z GitHuba."
        refs = run_local(["git", "for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin"], cwd=root)
        names = set()
        for ref in refs.splitlines():
            short = ref.removeprefix("refs/heads/").removeprefix("refs/remotes/origin/")
            if short != "HEAD":
                names.add(short)
        current = run_local(["git", "branch", "--show-current"], cwd=root)
        return jsonify({"ok": True, "branches": sorted(names), "current": current, "warning": warning})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

@app.post("/api/projects/<name>/checkout")
def checkout_branch(name):
    body = request.get_json(silent=True) or {}
    try:
        root = local_repo_path(name)
        branch = check_branch(body.get("branch"))
        if not branch:
            raise ValueError("Wybierz gałąź.")
        if run_local(["git", "status", "--porcelain"], cwd=root):
            raise ValueError("Masz niewypchnięte zmiany w plikach. Zrób Push przed zmianą gałęzi.")
        run_local(["git", "switch", branch], cwd=root, timeout=60)
        return jsonify({"ok": True})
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
    # Nadzorca: uruchamia serwer jako osobny proces i wznawia go po aktualizacji, w tym samym oknie.
    if os.environ.get("LOCALACTIONS_SERVER") != "1":
        environment = {**os.environ, "LOCALACTIONS_SERVER": "1"}
        try:
            while True:
                code = subprocess.call([sys.executable, *sys.argv], env=environment)
                if code != RESTART_CODE:
                    sys.exit(code)
        except KeyboardInterrupt:
            sys.exit(0)
    print("LocalActions: http://127.0.0.1:5000 (LAN: http://<IP-WINDOWS>:5000)")
    print("Hasło dla innych urządzeń (login dowolny): " + panel_password())
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
