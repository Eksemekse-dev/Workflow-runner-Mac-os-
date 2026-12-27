# LocalActions — Windows controller + remote Mac builder

LocalActions runs the Flask web panel on Windows. The Mac is the build machine: repository operations and Swift/Xcode build commands run remotely over SSH, and generated artifacts are copied back to Windows using SCP.

## Requirements

### Windows
- Python 3.10+
- Git for Windows and GitHub CLI (`gh`).
- Network access to the Mac SSH server.

### Mac
- Remote Login (SSH) enabled.
- SSH reachable at the configured host and port (example: port 2222).
- Git, Xcode Command Line Tools and any project-specific build tools.

## Windows setup

```powershell
git clone https://github.com/Eksemekse-dev/Workflow-runner-Mac-os-.git
cd Workflow-runner-Mac-os-
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
winget install --id GitHub.cli
Copy-Item mac_connection.example.txt mac_connection.txt
```

Edit `mac_connection.txt`:

```ini
HOST=127.0.0.1
PORT=2222
USER=wsm
PASSWORD=your-mac-password
REMOTE_BASE=~/LocalActions
```

Authenticate GitHub CLI once (browser-based device authorization), then configure Git to use that login:

```powershell
gh auth login --web
gh auth setup-git
gh auth status
```

Then start the panel:

```powershell
python app.py
```

Open http://127.0.0.1:5000

## SSH host key

Paramiko verifies the Mac's SSH host key and rejects unknown hosts. Before connecting from the app, connect once from Windows Terminal using the same host and port:

```powershell
ssh -p 2222 wsm@127.0.0.1
```

Check the host-key fingerprint against the fingerprint shown directly on the Mac. Accept only if it matches. This stores the host key in your Windows SSH known-hosts file, which Paramiko reads.

## What happens during a build

1. The Windows panel reads connection settings from the local, ignored `mac_connection.txt`.
2. The workflow YAML is inspected on Windows.
3. LocalActions connects to the Mac over SSH.
4. The repository is cloned into `REMOTE_BASE/repositories/owner__repo` if it is not already there.
5. Supported Swift/Xcode commands execute on the Mac.
6. Artifact files are copied back into the Windows `builds/` directory using SCP.
7. The browser downloads those local copies from Flask.

## GitHub workspace

The GitHub workspace uses the official GitHub CLI authentication on Windows. The app does not collect or display your GitHub password or token. After installing `gh`, run `gh auth login --web` in PowerShell and `gh auth setup-git`. The panel can then list repositories visible to the authenticated account (including private repositories), clone selected repositories into `repositories/`, browse and edit UTF-8 text files, create new files, detect `.github/workflows/*.yml` and `.yaml`, and run Git Pull/Push. Push creates a local commit using the message you enter. Configure your Git author identity with `git config --global user.name` and `git config --global user.email` if Git requests it. Local repositories and credentials are excluded from the updater.

The editor limits text files to 1 MB and blocks path traversal and symlink edits. Pull is fast-forward-only and refuses to overwrite uncommitted changes. Review changes before pushing.

## Workflow support

Every `run` block is executed on the Mac as a shell script. Supported: `env`, `defaults`, `working-directory`, `needs`, `strategy.matrix`, `if`, `continue-on-error`, `GITHUB_ENV`, `GITHUB_PATH`, step outputs, `workflow_dispatch` input defaults and common `${{ }}` expressions (including `fromJSON`). `uses` actions are not executed (tools must already be installed on the Mac); `upload-artifact` paths select the downloaded files. Secrets, `github.token` and `hashFiles()` are not available.

Because commands are unrestricted, devices other than the computer running the panel must log in (any username; the password is printed at startup and stored in `panel_password.txt`). The connection is plain HTTP, so use it only on a trusted network.

## Scripts, terminal and remote desktop

- **.sh scripts** of the selected project run like a one-step workflow; files they build inside the project can be downloaded.
- **Terminal** runs single non-interactive commands on the Mac (120 s limit).
- **Pulpit** shows the Mac screen in the browser (noVNC, MPL-2.0, in `static/novnc/`), tunnelled over SSH to port 5900. Enable Screen Sharing on the Mac. After updating, run `python -m pip install -r requirements.txt`.

## In-app updater

The “Aktualizuj aplikację” button downloads the latest `main` branch archive and replaces application files. It skips `mac_connection.txt`, `.venv`, `.git`, `builds`, `repositories`, `gh` credentials, and Python cache folders. If `app.py` changes, stop Flask with Ctrl+C and start it again with `python app.py`.

## Password file

`mac_connection.txt` contains a plaintext password. It is excluded by `.gitignore` and must never be committed or shared. Prefer SSH key authentication for regular use; the password field is provided for this initial prototype.

## Project structure

- `app.py` — Flask API, SSH connection, remote command execution and SCP downloads
- `templates/index.html` — web interface
- `static/style.css` — styles
- `static/app.js` — UI behavior and live logs
- `mac_connection.example.txt` — sample connection configuration
- `mac_connection.txt` — your private local connection settings (not tracked by Git)
- `builds/` — artifacts downloaded from the Mac
