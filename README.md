# LocalActions — Windows controller + remote Mac builder

LocalActions runs the Flask web panel on Windows. The Mac is the build machine: repository operations and Swift/Xcode build commands run remotely over SSH, and generated artifacts are copied back to Windows over SFTP (the file-transfer subsystem of SSH).

## Requirements

### Windows
- Python 3.10+
- Git is not required on Windows; Git runs on the Mac.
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
6. Artifact files are copied back into the Windows `builds/` directory using SFTP.
7. The browser downloads those local copies from Flask.

## Current limitations

This is not a full GitHub Actions implementation. The prototype only accepts macOS jobs and a limited set of `swift build`, `swift test`, and `xcodebuild` commands. Recognized `uses` actions are currently skipped; unsupported actions, shell operators, environment expressions, matrices, secrets, caches, and job dependencies are not implemented. Existing remote repository folders are reused without automatically pulling changes.

Run builds only for repositories whose code you trust. Build tools can execute project-provided scripts and plugins on the Mac. Keep the Flask server bound to localhost and do not expose it to your network.

## Password file

`mac_connection.txt` contains a plaintext password. It is excluded by `.gitignore` and must never be committed or shared. Prefer SSH key authentication for regular use; the password field is provided for this initial prototype.

## Project structure

- `app.py` — Flask API, SSH connection, remote command execution and SFTP downloads
- `templates/index.html` — web interface
- `static/style.css` — styles
- `static/app.js` — UI behavior and live logs
- `mac_connection.example.txt` — sample connection configuration
- `mac_connection.txt` — your private local connection settings (not tracked by Git)
- `builds/` — artifacts downloaded from the Mac
