# naUtube-archiver

Japanese: [README_JP.md](README_JP.md)

P0 provides explicit local setup, configuration validation and an offline preview for a future private YouTube archive.

## Layout

Application code is under src/nautube_archiver, examples under config_examples, and tests under tests. Read the [design](docs/design.md) and [phased plan](docs/implementation-plan.md).

## Local use

### Desktop tabs

Double-click `run_app.bat` (or run `.\run_app.ps1`) to open the shared desktop UI with the sibling [naUtube-Linka](../naUtube-Linka). Switch between joining videos and private YouTube uploads. The existing project venv and both sibling folders are required. Startup only reads the local income inventory and configuration; no uploads begin automatically.

Select videos in the upload tab and confirm the displayed files, configured channel, private upload and verified source move to done. The GUI uses the existing serial batch and retains its checkpoint/history/privacy checks. Stop-after-current completes verification and archival for the active video before stopping. Do not run a CLI uploader concurrently. See [desktop instructions](../naUtube-Linka/README.md#private-uploads).

### Command line

Run after Supervisor promotion with the project’s Python 3.12 virtual environment. PyYAML 6.0.3 is required. Hatchling 1.33.0 and pytest 9.2.0 are pinned for packaging and tests. These commands initialize a fresh synthetic root.

```powershell
Set-Location 'S:/tools/codex/naUtube-archiver'
$python = Join-Path (Get-Location) '.venv/Scripts/python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$root = Join-Path ([IO.Path]::GetTempPath()) ('nautube-p0-' + [guid]::NewGuid())
& $python -B -m nautube_archiver --root $root init
& $python -B -m nautube_archiver --root $root doctor
& $python -B -m nautube_archiver --root $root status
& $python -B -m nautube_archiver --root $root run --dry-run
```

After promotion, the source launcher uses the project venv, which must have PyYAML installed. It can run from any working directory with PYTHONPATH unset. The launcher restores the caller’s PYTHONPATH and forwards arguments and the Python exit code. For example, from the project directory with the synthetic root above, run `& .\scripts\run.ps1 --root $root run --dry-run`. Keep real operational roots outside Git.

Use --income before the subcommand to select a custom input directory. Its parent is the operational root. When supplied together, --root must match that parent. Existing configuration files are preserved.

## Operations

A dry-run samples eligible files twice using a shared interval and outputs a deterministic private basename/category preview. A nonempty tree waits 120 seconds by default. P3 will add sidecar inheritance, dates, FFprobe and playlist expansion. Doctor and status label OAuth, channel and DB checks as deferred. See [operations](docs/operations.md).

Google auth, live API calls or uploads, production writes and scheduler registration require separate user approval. P0 blocks live commands. P1–P4 are planned. See the [Harness guide](HARNESS_GUIDE.md) for the staging and promotion boundary.
