# Implementation and acceptance plan

The [design](design.md) governs phase order. Agree on the contracts below in writing before later-phase implementation and record changes in [decisions](decisions.md). Supervisor assigns file ownership, integrates only approved artifacts and reruns checks independently. Worker tests plus Supervisor acceptance are required before P0 is complete. Later phases are pending. Approval for any live action is separate from technical acceptance.

## Worker contracts and dependencies

| Worker | Owns | Consumes and delivers |
|---|---|---|
| Scanner / metadata | scanner.py, metadata.py, their unit tests | Validated layout and config → ordered relative candidates with stat identity and warnings. P1 adds verified streaming hash. P3 produces a validated metadata plan, date provenance, audience and requested playlist names. No network or durable state. |
| Repository / fileops | repository.py, fileops.py, their unit tests | Candidate identity and transition intents → durable content and occurrence records, migrations/backup, cooldown, playlist jobs and move journal. Exposes transaction boundaries and no-overwrite move/recovery results. Consumes confirmed API facts through workflow. |
| OAuth / API / resumable | auth.py, youtube.py, resumable.py, their unit tests | P1 fake adapter implements typed operations and fault injection. P2 real adapter supplies authenticated channel, session progress, verified video/processing state and sanitized retry/permanent/ambiguous failures. P3 extends adapter with private playlist lookup and idempotent membership checks. No local moves. |
| CLI / ops / tests | config.py, cli.py, workflow.py, logging_setup.py, scripts and integration tests | Owns orchestration and the approval boundary. Wire previous contracts serially. Enforce durable transitions before and after external side effects, startup recovery before new items, exit codes and diagnostics. Test against fake adapter and synthetic files. |

Content key is (channel ID, SHA-256). Occurrence includes relative path, observed file identity, metadata plan and destination. Upload reference contains archive UUID, redacted session handle, committed offset and optional known video ID. Keep sensitive URI separate from logs. Persist retry cause and resume state. States follow design: PENDING, UPLOADING, UNKNOWN, UPLOADED, VERIFYING, PLAYLIST_PENDING, MOVE_PENDING, DONE, ERROR_PENDING, ERROR and RETRY_WAIT. Record intent before transfer, playlist creation/insertion or archival. Use an OS-held single-process lock for mutating workflows. UNKNOWN is a terminal automation stop until explicit reconciliation. A known video ID always forbids video resend.

## Sequential gates

| Gate | Depends on | Deliverables | Acceptance |
|---|---|---|---|
| P0 scaffold | Design and project rules | Paired docs, pinned scaffold, config examples, init, scanner, offline diagnostics and stable preview | Synthetic CLI tests cover strict config, explicit layout, no overwrite, no writes/network/moves, Japanese paths, empty, copy-in-progress and junctions. Supervisor verifies design bytes and file scope before promotion. |
| P1 local durability + fake API | Accepted P0 and agreed repository/adapter contracts | SQLite schema/migrations/backup, OS lock, streaming hash, fake workflow, move intents/result sidecars and replay | Normal one/multiple/empty, same hash and name collisions, deep paths, linked paths, disk loss, backup/restore, stale lock and concurrent invocation. Assert common metadata.yaml stays in income, per-video sidecars follow the correct video through collisions and crash recovery, and replay preserves preexisting destinations. Exercise applicable crash matrix rows with fake responses. |
| P2 OAuth + API | Accepted P1, verified policy/scope/quota, approved classification of local-origin vs API-retained data, and Windows tzdata for America/Los_Angeles quota reset calculations | Desktop OAuth, exact channel gate, private request/response checks, resumable session recovery, quota and retry policies, retention/revoke controls | Mock wrong channel/unknown audience produces zero writes. Test token expiry, channel/privacy mismatch, processing timeout/failure, server limits, next Pacific midnight including DST, persistent cooldown, Retry-After, 429/5xx, chunk size, 308 Range/missing Range and fault matrix. Live OAuth and one-video smoke require user approval. |
| P3 metadata + playlists | Accepted P2 and approved metadata rules | Sidecar inheritance, merge/replace, date provenance and optional FFprobe, API lengths, private playlist reconciliation | Test precedence, unknown dates, seasons, stable truncation, tag dedup, playlist limits, explicit priorities, duplicate/public/foreign playlists and playlist fault rows. FFprobe uses synthetic fixtures. |
| P4 scheduling + fault acceptance | Accepted P3 and confirmed task-principal/path prerequisites | Scheduler plan and registration only with approval, log rotation, operator runbook, integrated recovery tests | Verify eligible task schedule, missed run, no overlapping runs, cooldown and drive loss under intended identity in approved environment. Run entire failure matrix. Approved non-sensitive one-video acceptance checks YouTube Studio private/processing/playlist, local done and sidecar. |

## Recovery acceptance matrix

| Interruption | Expected behavior | Gate |
|---|---|---|
| Before session persistence | No media transfer. Restart from PENDING if no transfer was possible. | P1 fake, P2 adapter |
| Transfer interrupted after session persistence | Query server offset, resume same session, verify local file unchanged. | P1 fake, P2 adapter |
| Final response lost or session expired with uncertain completion | Persist UNKNOWN, reconcile by archive ID. No automatic new session following ambiguity. | P1 fake, P2 adapter |
| Success received before video ID commit, or DB commit fails | Stop workflow. Recover session or reconcile, with UNKNOWN on ambiguity. | P1 fake, P2 adapter |
| Immediately after video ID commit | Verify only. Poll processing and leave source in income while pending. | P1 fake, P2 adapter |
| Playlist create or add response lost, or crash immediately after add | Re-list and verify owner/privacy/membership. Resolve ambiguous matches manually. No duplicate creation or insertion. | P3 |
| Move intent committed before result JSON finalization | Rebuild temporary sidecar from durable intent; finalization is no-overwrite and replayable. | P1 |
| Move before or after rename, including sidecar moved independently | If source only, validate and replay. If destination only and identity matches, finish sidecars and commit DONE. Both or neither requires review. Preserve existing files. | P1 |
| DB failure during any later step or disk unavailable | Stop globally with pending state intact. Recover before taking new work. Never invent a fallback path. | P1–P4 |
| Permanent video error or confirmed processing failure | Persist ERROR_PENDING before no-overwrite archival to error. Retry requires explicit selection and preserves known video ID. | P1 fake, P2 adapter |
| Upload/channel limit, quota reset, transient outage | Leave source untouched. Persist retry deadline/resume state and avoid duplicate transfer as above. | P2, P4 |

Inject faults on both sides of each durable boundary. Assert adapter call counts, disk inventories, state transitions and private channel gates after restart. Fake tests use synthetic fixtures only.
