# Phase 3 archival safety gate

This first change is intentionally non-destructive. It reuses the manual
`archive-completed-game-snapshots.yml` workflow; it does not add a schedule,
change daily publication, change collection limits, or call external sports APIs.

## Validation

Select this branch in the existing workflow. Run mode `tests` (no database
access), then mode `plan` (aggregate-only read-only database queries).
The latter reports PostgreSQL database size in decimal bytes; reconcile it
with Supabase's actual quota meter before relying on thresholds.

Default thresholds: 400 MB starts planning, 325 MB is the recovery target,
475 MB recommends restricting nonessential collection, and 500 MB is the
current design limit. These flags do not activate archival or restrict production.
The SQL scans only if the measured database size reaches the trigger. It has
a 120-second statement timeout; a timeout is a failure, not permission to proceed.

The initial 90-day minimum on both collected and played timestamps is a
conservative proposal, not a claim that all older rows are removable.
Candidates require a matching compact record at least as fresh as the raw
record, matching event date, season, home/away team IDs/names and score text.
Regular-season games without a nonempty stored ESPN boxscore are excluded,
including previous failed boxscore lookups. Odds, boxscores, injuries, picks,
predictions and other non-game categories are outside this scope.

The query returns only grouped counts and payload sizes. It does not return
row IDs or raw payloads. It may exclude valid equivalent scores or timestamps
with different formatting; exclusions are preferable to false eligibility.
The reported payload size is not a prediction of actual disk reclamation.

## Mandatory gates before any removal

- Verify private, durable archive destination, available capacity, access
  controls and budget. GitHub artifacts expire; public repository artifacts
  must not be treated as private backup. The workflow no longer invokes the
  legacy raw export script in this branch.
- Verify the remaining raw comparison and Phase 6B shadow ledger dependencies,
  including ambiguous matches and locked grades; protect affected records.
- Implement bounded exports with exact immutable manifests, independent
  checksum verification, recovery tests, and persistent checkpointing.
- Revalidate the exact eligible row set before any approved deletion.
- Plan PostgreSQL space reclamation with appropriate headroom and downtime
  constraints; DELETE alone does not necessarily reduce the quota meter.
- Enforce the collection safeguard and automatic schedule only after separate
  approval and end-to-end validation. Keep archival failure isolated from the
  6 AM publisher. Stop rather than delete if insufficient safely eligible data.
- Verify egress budgets and avoid full history re-exports.

No production deletion, archive upload, automatic schedule or restriction is
implemented or authorized by this PR.

## Phase 3A bounded archive primitives (offline only)

`archive_candidate_batch.py` requires an exact approved row ID set, reuses
the planning predicate, and returns no rows unless the entire batch matches
and the SQL-side UTF-8 JSON byte total fits the cap. Limits: 500 rows and
10,000,000 uncompressed JSONL bytes per batch; protocol overhead is additional.
The caller must arrange read-only connection cleanup. No workflow invokes this
function yet. Its SQL needs real database validation before activation.

`archive_bundle.py` stages original PostgreSQL JSON text in a new local
directory and produces a compressed bundle, exact row IDs and per-row hashes,
and a manifest SHA-256 to retain independently. The verifier checks compressed
and decompressed size, archive and row hashes, order, category, and row count.
The original JSON bytes are preserved (including decimal precision).
Synthetic round-trip tests are not a real database restore.

Do not run raw exports or upload raw data to this repository or its artifacts.
A possible durable destination is a private Supabase Storage bucket, with
separate file-storage quota; verify privacy, retention, capacity, egress,
permissions and cost before selecting it. An authenticated read-back from
that private destination and a restore rehearsal must precede any deletion.

The existing workflow's `plan` mode runs the full offline test suite first
and only then reads aggregate database metadata. No deployment, scheduling,
collection restriction or deletion is enabled.

## Eligibility diagnostics after workflow #3

The next plan reports cumulative covered, age, freshness, core-match and boxscore-safe counts by sport, plus additional candidates whose canonical event date and exact Eastern item key fit the historical queue windows. These additional rows are diagnostic only. The actual export predicate stays unchanged; a positive diagnostic does not authorize deletion or prove shadow-ledger compatibility. Review the resulting counts before proposing any eligibility relaxation. The query returns aggregate metadata only; its 120-second timeout remains in place.

A Supabase private bucket remains a proposed destination. Before any archive transfer, confirm account quota, bucket privacy and access policies, immutable object paths, independent authenticated read-back, and restore rehearsal. Do not put credentials or raw data into GitHub source or artifacts. The existing 6 AM workflow is unchanged.

## Private-storage adapter and historical collection guard

The branch now includes an unwired private Supabase Storage adapter. It expects a dedicated private bucket named sea-history-archive, an explicitly approved project reference and credentials supplied securely at runtime. It verifies bucket visibility before and after upload, refuses overwrites, bounds individual objects to 6 MB, checks the upload/readback transfer budget, verifies downloaded contents against the independently retained manifest digest, and checks that unauthenticated public URLs are denied. These checks do not replace a full RLS audit, persistent receipt storage, database restore rehearsal or global quota enforcement. The adapter has no workflow invocation; tests use a simulated transport, never real credentials or network requests.

The historical backfill entry point on this branch now checks PostgreSQL database size before any schema writes or ESPN requests. At or above 475 MB it exits without historical collection, preserving its progress cursor. An unavailable size measurement fails the historical job rather than allowing extra collection. This is limited to the historical backfill; daily publication, settlement and training are unchanged. The guard is not active in production until the PR is approved and merged.

The next validation uses the existing archival workflow in plan mode: run the expanded offline tests and the aggregate-only exclusion diagnostic in one dispatch. Do not enable raw exports or deletion. Verify the precise project quota and private bucket configuration before further integration.
