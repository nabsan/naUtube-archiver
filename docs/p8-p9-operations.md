# P8 audit and P9 recovery rehearsal

Use synthetic roots and the project interpreter. The launcher forwards both commands to the CLI.

~~~powershell
.\scripts\run.ps1 --root 'C:\Synthetic Archive' audit
.\scripts\run.ps1 --root 'C:\Empty Synthetic Scratch' recovery-rehearsal
~~~

## Audit

The audit reports configuration validity, private video and playlist settings, configured channel comparison when an expected channel is supplied, and live approval and capability. The credential indicator reports whether names matching common credential conventions appear in the config directory. The command reads the two validated YAML configuration inputs, never opens credential entries, and never scans income for media.

In a source checkout the audit also inspects the declared Git ignore rules and Hatch build allowlists. Run the separate release diagnostics to exercise Git's ignore behavior and distribution archive membership. Audit declarations are not proof that private data is absent from Git history or a distribution. The audit rejects production-drive paths without probing them.

## Recovery rehearsal

Create an empty local scratch directory before running the command. The rehearsal refuses a nonempty or excluded root and creates all SQLite files inside a disposable child directory. It seeds a synthetic repository, backs it up, captures a SHA-256 checksum, and restores into a fresh sibling database. It verifies SQLite integrity, schema and foreign keys, checksum equality, restored state, existing-database refusal, and SQLite sidecar refusal. The report contains verification outcomes rather than checksums or filesystem paths.

Restore publication requires a controlled local directory that supports hard links and uses the cooperating repository lock. The rehearsal does not restore a real database, prove crash durability on the target filesystem, or reconcile a backup with later remote changes. For an approved real recovery, stop the workflow, retain the original database and its sidecars, verify the snapshot independently, and reconcile any possibly newer remote uploads before resuming. Actual production-root writes, OAuth, YouTube calls and uploads, and task registration require separate explicit approval.
