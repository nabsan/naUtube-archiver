# P0 operations

Use the paired [README](../README.md) examples with a synthetic root. Keep real operational roots outside Git. The [design](design.md) describes the intended production layout. Authentication, production initialization or writes, uploads and scheduler registration require explicit user approval.

Place both YAML files under the operational config directory using explicit init. Init writes each missing example to a same-directory temporary file, flushes and syncs it, and publishes it with a no-overwrite hard link on a filesystem that supports hard links. Existing regular files are preserved, including destinations created during publication. Publication failure leaves no partial final file. Run init explicitly again to fill missing files. A process interruption can leave an unpublished temporary file. P0 assumes trusted local control of the tree between path checks and filesystem operations. A malformed preexisting layout fails preflight. Init requires an existing parent directory and never creates another drive or intermediate ancestors. Use --income before the subcommand to supply a custom incoming directory. Its parent is the root. When both options are present, identical normalized spellings work for new paths. Different spellings require two existing ordinary directories with the same filesystem identity. Init rejects differing spellings when identity cannot be verified.

Doctor and status validate local directories and YAML and label OAuth, authenticated channel, SQLite, filesystem write permissions and FFprobe checks as deferred. A missing directory or invalid setting yields exit 2, a local access failure may yield exit 1, and unavailable live commands yield exit 3. Set PYTHONDONTWRITEBYTECODE=1 or use Python -B to suppress interpreter bytecode writes outside the operational tree. The launcher uses -B.

Dry-run reports only relative paths, baseline private plans and diagnostic information. Each scan samples candidates twice around a shared stability interval. The default wait is 120 seconds for a nonempty candidate set. A zero interval still takes two observations and is useful for fixtures. Scans skip unavailable or linked entries and report skipped paths. Directory/file replacement between path checks remains a TOCTOU risk. Keep trees under trusted local control. No hashing is done in P0, and unchanged stat observations cannot prove a writer has finished. Sidecar presence generates a warning. Inheritance, date/FFprobe and playlist expansion are P3.

The scheduler script reports the P4 placeholder and exits 3. See the [implementation plan](implementation-plan.md) for recovery and scheduling gates.

## Archival collision handling

### Manual production batch command

```powershell
cd S:\tools\codex\naUtube-archiver
powershell.exe -ExecutionPolicy Bypass -File scripts/batch_pilot.ps1 -Root F:\youtube_archiver_root
```

This discovers incoming video candidates and processes them serially. Start/end
and candidate milestones are written to the shared progress HTML. Keep the
terminal open. On failure preserve journals and both history databases; retry
the same candidate to resume its existing session/video. Do not rename or
delete journals to force a new upload. A filename collision can stop the batch
after retaining a renamed source; reconcile its recorded video before retry.

### Serial live batch

Run `scripts/batch_pilot.ps1 -Root <operational-root> -Candidate <relative-path-array>`
from PowerShell. Candidates are processed in order. Each upload polls the API
every 60 seconds for at most 30 minutes, verifies private/channel/processing
state, and moves the source to the same relative path under done. The batch
continues only after verified=true and confirmation that the source disappeared
and destination exists. A pending or failed result stops the batch. A previous
checkpoint is retained under a unique completed name only when its video ID
exists, its source is absent, and its done destination exists. Otherwise the
batch stops for reconciliation. Never manually discard a checkpoint to retry.

Recovery update (2026-12-04): the uploader can recheck an existing video ID or
probe a persisted resumable session without creating a replacement session.
The batch permits this recovery for the same candidate. A checkpoint without
either identifier requires manual reconciliation. Never discard it to retry.
Collision disposition is connected to the final move; different-content
renaming stops the batch for reconciliation. The ordinary run command remains
disabled. Live SHA-256 history is stored separately in
`config/live_content_history.db`, keyed by channel and content hash. Video IDs
are persisted immediately on receipt. Known content is verified using the API
and archived locally without another upload. Resumed video checkpoints are
imported too. Preserve this DB and all pilot journals. Historical completed
journals are not automatically backfilled yet.

Verification: the full offline suite passed 336 tests on 2026-12-04. These tests
do not certify unattended production operation or live recovery behavior.

After a private YouTube upload is verified, the source is moved to
`done/<income-relative-path>` with a no-overwrite rename. If that destination
already exists, compare SHA-256 before moving: identical content is quarantined
under `pending/<income-relative-path>` and marked `duplicate_of_done`; different
content stays in `income/` under a deterministic suffixed filename for a later
retry. A different source path is allowed to produce a different `done/` path
even when its SHA-256 matches another file. No collision path deletes data.

### Automatic upload titles (2026-12-05)

New uploads use `YYYY-MM-DD: income-relative folders: filename without extension`,
for example `2020-01-03: dance / 2019 / festival: DSC_0123`.
The displayed date is the source file's filesystem creation (birth) date in
Asia/Tokyo. Copying a file may change this date; it is not asserted to be the
recording date. Recording-date inference and year/season tags retain their
existing rules and never use filesystem creation time. If birth time is
unavailable, the title starts with `date-unknown`; modification/change time is
not substituted. Files directly under income use `income` for the folder label.

An inherited `title_prefix` keeps the existing explicit format `prefix filename`.
Titles are limited to 100 characters; long folder paths are shortened first to
retain a useful filename. `run --dry-run` and `pilot-plan` expose the title and
creation-date provenance. A new upload intent persists this plan and title;
session recovery reuses that saved title. A resumable session already created
before this change keeps the title already sent to YouTube. Existing uploaded
videos are not renamed automatically, and privacy remains private.
