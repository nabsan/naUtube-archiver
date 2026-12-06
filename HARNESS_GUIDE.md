# Project Harness guide

The mandatory execution/progress rules in the common guide section 13 apply to every task. Inspect actual state and resume authorized work without repeated approval. Persist start, intermediate milestones (including each API polling interval), and end to `S:/tools/codex/harness/progress.html` through `harness/scripts/progress.py`. Supervisor is responsible for ensuring these writes succeed. Do not finish with a plan-only response while implementation or approved execution remains actionable. Never log secrets or resumable session URIs. Missing historical events must be marked retrospective.

The chat acts as Supervisor. It prepares complete TaskContracts and assigns one owner per file. Use the JSON value worker for the Worker implementing the task or reviewer for the Reviewer conducting independent read-only review. Both roles receive the task ID, attempt, objective, scope, constraints, current state, relevant files, exact acceptance criteria, verification commands and result schema. Preserve dirty user files and stay within assigned paths. Workers and Reviewers do not launch the helper, other sessions or agents.

Before work, consult S:/tools/codex/AGENTS.md, S:/tools/codex/harness/HARNESS_GUIDE.md, S:/tools/codex/harness/USAGE.md, the [design](docs/design.md), [decisions](docs/decisions.md) and [phase plan](docs/implementation-plan.md). Consult S:/tools/codex/readme-localization-rule.md before work and apply it to README edits. Only Supervisor invokes S:/tools/codex/harness/scripts/Invoke-Worker.ps1 according to common usage. Limit each TaskID to three attempts including failed and blocked attempts. Retry decisions belong to Supervisor after diagnosis and within the same TaskID. No automatic retries.

A fatal helper event, nonzero exit, FAILED or BLOCKED stops automatic integration. VERIFYING means a report is ready for verification. RETRY_REQUIRED requires diagnosis, not automatic promotion or another task ID to evade the attempt budget. Preserve the original run status and failures. Keep recovered editing-command failures and red-before-green test failures in the original run and evidence. They never pass automatically. Supervisor may explicitly accept the artifacts only after recording the diagnosis and resolution, independently passing all final checks and obtaining positive review. Unresolved fatal execution errors, failed final checks and unmet criteria prohibit promotion. Supervisor checks the diff and records evidence against every criterion before acceptance. Only Supervisor promotes reviewed staging artifacts. Each P0-P4 gate requires acceptance before the next phase. Live approval is separate and required for Google auth, live API operations, production writes and task registration.

The development sandbox failed while setting a deny ACE on .git. This attempt uses isolated staging without project Git metadata. Keep existing ACLs, trust settings, the development environment and the common Harness intact. Tests use synthetic roots inside staging. Keep operational roots outside Git.

From P1 onward, use `-SessionName 'nautube-p1-worker'` for related Worker tasks in the same sanitized staging directory. Keep each contract short and specific; point to relevant design sections instead of copying the entire guide. The current contract remains authoritative on resumed turns. Supervisor checks focused diffs, batches coherent dependent edits, and runs the full suite at the phase gate. Use an independent Reviewer at high-risk or phase boundaries. Record token usage and duration when available and adjust task size if overhead dominates. Do not automatically retry or relax approval boundaries. A fatal or invalidated session requires diagnosis and a new session name.

From the staging project directory use the approved development venv interpreter:

```powershell
$python = 'S:/tools/codex/naUtube-archiver/.venv/Scripts/python.exe'
$env:PYTHONPATH = Join-Path (Get-Location) 'src'
$env:PYTHONDONTWRITEBYTECODE = '1'
& $python -m pytest -q --basetemp .harness/tmp/pytest-final
& $python -m hatchling build -d .harness/tmp/dist
```

After promotion, use .venv/Scripts/python.exe from the development project for local tests. The [README](README.md) documents the source launcher.
