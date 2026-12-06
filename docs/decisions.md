# Design review and pending decisions

This review interprets [design v0.3](design.md). The staged design SHA-256 is 1DEF3AAC49572C3DB5B6EF09D164F464D1631959765FD5AA5416404464E35D0F.

| Topic | Conservative resolution | Pending decision or check |
|---|---|---|
| Upload and DB atomicity | Exactly-once is impossible across the API and SQLite. UNKNOWN blocks automatic resend. Persist the session before sending data and persist video ID immediately after a known successful response. Match archive ID against the confirmed channel. No match is inconclusive. | Approve a documented operator reconciliation and explicit retry procedure in P2. |
| Content vs. occurrences | Use a unique content identity keyed on channel and SHA-256 plus occurrence rows for each source path, metadata plan and destination. Retain upload identity across retry. Duplicate files have independent local disposition and playlist needs. | Decide how a deliberately replaced or deleted remote video is handled. Default to review. |
| Private and identity | Require explicit private for both resources in config and request bodies. Verify exact user-approved channel before mutations and verify remote channel, privacy and successful processing before archival. An OAuth account label is local display text. Treat a mismatch as a global stop. | User supplies the channel ID, verifies channel name, sets audience, and approves OAuth settings. [Privacy revision](https://developers.google.com/youtube/data/revision_history#november_2_2026) |
| Metadata | P0 previews basename and category only. P3 defines array replacement syntax and validates it before use. Ambiguous dates or time zones remain unknown. Date-only input stays date-only in local planning until API encoding has an approved rule. Derive seasonal tags only from a confirmed date. | Confirm default category, playlist names and limits, FFprobe availability and timezone/date conventions. |
| API retention | Inventory API data across DB, sidecars, backups and logs, with refresh/deletion rules and revocation handling. Keep local-origin dedupe tombstones separate from API IDs, URLs and responses. If API data is deleted or cannot be verified, tombstones block automatic resend and require review. | P2 requires approved data classification, compliant retention/refresh/deletion and tested revoke/delete controls. Review the policy applicability to each retained field. [Developer Policies](https://developers.google.com/youtube/terms/developer-policies) |
| Windows tree safety | Reject drive roots, linked ancestors and reparse entries. Never silently switch drives. P0 uses path-based lstat checks with residual races if another process swaps an entry between check and use. Two stable observations are evidence of unchanged size and timestamps at those instants. P1 must add no-overwrite same-volume moves, handle-based identity checks where feasible and conservative recovery on ambiguity. | Confirm volume and access model under the task user. Untrusted concurrent tree edits are outside P0 guarantees. |
| Source provenance and quota | Design figures are estimates from public documentation cited by the design and supplied research. Model upload/search counts and other units as distinct configurable estimates. Record source URLs and verification dates with P2 values, compare against project Console data, and keep channel limits distinct. Reserve headroom and stop on server limits. | Recheck at P2 and confirm actual project allocation, channel cap, quota thresholds and quota reset rules. [Quota costs](https://developers.google.com/youtube/data/determine_quota_cost) |
| Auth and resumable protocol | Prepare desktop auth and validate least sufficient scope. Persist session URI as sensitive, query authoritative offset, use aligned chunks, and reconcile expired or ambiguous sessions. | Confirm consent status, Testing refresh expiry, credentials and token permissions. [OAuth](https://developers.google.com/identity/protocols/oauth2) [Resumable upload](https://developers.google.com/youtube/data/guides/using_resumable_upload_protocol) |

P0 uses the sanitized staging directory because of the development .git ACL setup failure. Supervisor promotes the approved files with the original ACLs intact. Production path access, schedule, remote URL and live authorization remain pending.

## Collision and archival rules (2026-12-04)

The operational tree preserves the source relative path under `done/`. A move
is no-replace and never overwrites an existing destination.

* Same relative path and the same SHA-256: treat the incoming file as a local
  duplicate of the already archived file. Move it to `pending/<same path>` and
  record `duplicate_of_done`; do not delete automatically.
* Same relative path but a different SHA-256: keep the incoming file in
  `income/` and assign a deterministic suffix such as `__duplicate-1` to the
  filename. It remains eligible for the next retry.
* Different relative paths with the same SHA-256: preserve both relative paths
  under `done/`; record the content relationship, since the destinations do not
  collide.

Deletion is never an automatic collision response. Conflicts remain auditable.
