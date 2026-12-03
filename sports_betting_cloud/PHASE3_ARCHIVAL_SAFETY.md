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

## Authenticated transfers (Phase 3B)

The existing project has a verified private sea-history-archive bucket with a
6,000,000-byte file limit and RLS enabled. At initial inspection no Storage
policies or Auth users existed; no production history has been uploaded.

Use a dedicated Supabase Auth machine identity created in the Auth dashboard
with a unique strong password, not a service-role/secret API key. Before live
testing, verify the exact user UUID and grant that identity alone SELECT on
the named bucket and INSERT/SELECT on synthetic object paths under smoke/v1/
via bucket-specific RLS policies. Do not grant UPDATE, DELETE, broad public
policies or production v1/ access until separately validated. Review the
current public-schema policies for unintended account privileges.

Create a GitHub environment called sea-archive restricted to the exact
development branch phase3/archive-safety-plan-20261202 (required reviewer if
available). Set environment variables SEA_ARCHIVE_PROJECT_REF,
SEA_ARCHIVE_PUBLIC_KEY (publishable or legacy anon key only),
SEA_ARCHIVE_USER_ID (the exact Auth UUID). Set environment secrets
SEA_ARCHIVE_EMAIL and SEA_ARCHIVE_PASSWORD securely in GitHub, never in
source code, chat or logs. The workflow's storage_test mode requires this
environment; it runs all offline tests first, then uses a fresh user access
token and checks identity, private bucket visibility, immutable upload,
authenticated read-back/checksums, and anonymous denial via both download
routes. It uploads only a tiny synthetic bundle under smoke/v1/, with a
100,000-byte transfer budget. No DATABASE_URL is passed to this job.

The explicit approved-ID historical transfer helper uses the existing strict
eligibility query and bounded staging, followed by private authenticated
read-back. It has no automatic workflow invocation. Global quota reservation,
permanent shadow/other raw-reader protection, a durable independent receipt
and real restore rehearsal are still required before production activation.
The test does not prove database restore or authorize deletion. Failed uploads
may leave partial objects; no automatic delete or overwrite is attempted.

## Recovery pilot after workflow #6

Workflow #6 passed all 36 tests and live authenticated synthetic transfer. Independent Supabase metadata confirmed two private files totaling 463 bytes, matching digest 6e9b759653420f8ff5ee968179dddc3a67457f3231fce2f87fbbffc31db0d997. No source history was changed.

The pilot expands the eligibility predicate only for the separate pilot path, retaining age, core matching, freshness, and either an existing boxscore or exact compact queue season/date-key coverage. A fixed November 1, 2026 UTC boundary protects all later played dates, collection timestamps and raw date keys, including the shadow ledger. The pilot additionally fetches the current ledger from its existing GitHub branch and rejects overlap with the 18-hour grading tolerance plus a conservative two-day date-key margin. It does not authorize an automatic rolling boundary. Two selected 2021 MLB rows (IDs 3749,4795) passed the live eligibility query; neither has an existing boxscore. The source export uses repeatable-read read-only, exact IDs and a 250 KB uncompressed cap. The private upload uses pilot/v1/ and a 1 MB transfer payload budget. Scoped INSERT/SELECT policies for that namespace were applied and verified in Supabase; full historical namespace, overwrites and deletion remain denied.

The existing workflow's recovery_pilot mode runs all offline tests, fetches the current ledger and transfers only the two specified rows, restoring authenticated downloaded bytes into a disposable local PostgreSQL 17 service. The rehearsal checks count, primary key and uniqueness and JSONB equality across all eight source columns; it rolls back the local restore. No raw data is printed or saved as GitHub artifacts. Receipt metadata is logged, and must be recorded independently before any deletion can be contemplated. The pilot does not grant production reclamation authority, even if all preflight flags pass.

Remaining blockers: manual CANONICAL_HISTORY=0 trainer/prediction and raw-versus-compact comparison paths require a restore-aware guard before deletion, as do any remaining raw audit readers. Recent compact updater and daily odds cache are preserved by category/date filters. Do not rerun full raw comparison against an incomplete archive. Do not execute VACUUM FULL on a nearly full project without verified temporary disk headroom and a separately approved maintenance window; ordinary VACUUM only reuses free pages and is not guaranteed to shrink physical storage. Bulk selection, persistent receipt/restore tooling, global egress/space reservation, concurrency protection and physical reclamation remain unimplemented. No production schedule or source deletion is enabled.

## Bulk safety implementation following workflow #7 (supersedes previous pending-code descriptions)

Workflow #7 at e6c9e5b passed 42 archival tests and the two-row actual historical recovery pilot. Supabase independently confirmed 4,425 bytes in the pilot namespace, both source rows still present and 4,888 bytes of total bucket objects. The independent receipt is archive_pilot_receipt.json, containing only IDs, metadata and the manifest digest, not historical JSON or secrets. Its source checksum check is still pending.

New implementation:
- archive_registry.sql stages a private, RLS-protected receipt and quota reservation schema. It has not been installed on production. Normal Auth/anon roles have no schema or table access. The registry stores only manifest hashes, per-row SHA-256 hashes, object locations and quota reservations.
- archive_bulk_safety.py proposes bounded candidate IDs, reserves resources before raw export, checks each exact ID against expanded eligibility, stages and transfers immutable bundles with authenticated readback and isolated PostgreSQL restore, recomputes original source SHA-256 inside PostgreSQL, and commits a metadata receipt only after successful verification. There is no production workflow invocation. Up to 100 rows and 1 MB raw JSONL per batch; up to five batches/run. Reserve 5 MB egress and 1.2 MB storage per batch, account-wide 4 GB egress and 800 MB file-storage design targets. Require a fresh external account-wide usage snapshot with a valid billing period; the connector does not expose an authoritative live billing meter. Counts deliberately over-reserve, including failed reservations, and may double-count already billed usage. This limits our own archive workload, not unrelated traffic; actual provider egress can differ. No automatic quota reset/refund, no auto-upload retries. A verified direct or session-pooler connection is required for the session lock; transaction pooling is not supported. Registry and source connections must be distinct. Production v1/ object policies remain denied.
- Legacy explicit raw mode in training/prediction and therefore raw-versus-compact comparison now fails closed on the development branch. The compact default and odds paths are unchanged. Raw audit recovery against a separate restored dataset remains a future supported workflow; no silent partial raw analysis. Existing ledger fallback and fixed November 1 boundary remain protected.
- archive_reclamation_plan.py only measures physical relation/TOAST/index sizes and assesses headroom. Live read-only measurement: 588,928,691 database bytes; 563,060,736 raw history bytes including 534,118,400 TOAST bytes; 0 inbound foreign keys (not proof of no application dependencies). Conservative full-rewrite screening floor = twice the existing table total, 1,126,121,472 bytes. Actual provider disk/WAL headroom unknown. Free plan database quota differs from disk allocation. Do not run VACUUM FULL, pg_repack, table swap, or deletion until independently verified recovery, current source equality under locks, full dependency review, current provider quota/disk headroom, writer exclusion, and separate maintenance authorization. No destructive implementation is installed. Normal VACUUM cannot guarantee quota reduction.
- Existing workflow mode safety_validation runs all archival offline tests, compact-reader regression tests, rehearses registry schema and reservations on a disposable local PostgreSQL service, downloads the prior pilot (no new archive upload), repeats restore and compares server-side source hashes, then returns aggregate expanded eligibility and physical plan. This is read-only against production; no new schedule, no changes to main. No credentials should be added. The current GitHub environment is reused.

Outstanding: execute consolidated validation; record successful checksum result; approve registry installation and separately scoped bulk storage policy; validate bounded bulk path and real quota reservation with an authoritative usage snapshot; determine physical maintenance feasibility; protect source revalidation and deletion in the same transaction when deletion is separately approved; design recovery/maintenance with no interruption to 6 AM publication. Do not merge or delete production records. No bulk archive or production registry changes have been made.

## Production registry and one-shot bulk test preparation (after workflow #8)

Workflow #8 passed 51 archival and 8 compact-reader tests, repeated private recovery of the two pilot rows, matched both exact source checksums, and confirmed 35,861 expanded candidates / 215,879,239 payload bytes. Production metadata registry installed using migration sea_archive_internal_metadata_registry; all three tables have RLS enabled and neither anon nor authenticated has schema or CRUD privileges. Initial row counts zero, both pilot source rows present. Tables occupy 49,152 bytes; database size after installation 589,018,803 bytes. Security advisor returned unrelated warnings for public.rls_auto_enable() execution and disabled leaked-password protection; no changes made to those settings.

The new bulk_test workflow mode permits exactly one explicitly reviewed batch of 12 rows, two per sport (IDs 1171,1172,1446,1447,1553,1554,2056,2057,2551,2678,4167,4323), all verified against expanded age/freshness/core/queue rules by a metadata-only production query. The previous pilot IDs are excluded. Before any raw export, the test requires fresh confirmed account-wide egress and storage usage and billing-cycle end, a valid session-mode registry connection, exclusive archive coordinator lock, no prior reservation, and a durable reservation of 5 MB egress and 1.2 MB file storage. A failed attempt after reservation blocks automatic retry. Existing DATABASE_URL credentials are reused only for the verified project, with port 5432 for registry session locking (no new secret). All source reads remain read-only. Existing local PostgreSQL recovery service and private storage verification are reused. Test receipts use bulk-test/v1/ rather than unrestricted v1/. Production bulk coordinator is hard-disabled unless test_only=True. Four additional offline tests are staged but not executed. Do not dispatch bulk_test until current dashboard quotas are checked and restricted test namespace access is applied. No additional live storage policy or bulk transfer has been authorized in this step.

Physical plan: Supabase documentation confirms fixed 2 GB Free-plan disk, read-only threshold at 95% disk usage, possible shutdown if disk fills, separate averaged billing quota for database size. WAL and system usage are additional to pg_database_size. Source table has PK, no inbound FKs, pg_repack 1.5.2 is available but not installed; its documentation requires approximately twice the table plus indexes in free disk. The 563,060,736-byte raw relation therefore needs about 1,126,121,472 bytes of free disk for conservative full-repack screening; a 100 MB further operating buffer below the 95% threshold gives a maximum current disk usage of about 674 MB (decimal 2 GB assumption; use actual dashboard units for final evaluation). This is a screening estimate, not a guarantee of feasibility. Stats report zero estimated dead tuples; routine vacuum alone is not expected to solve live payload volume. Actual disk usage/available space, WAL, project usage restrictions, egress and file storage dashboard remain unverified. No VACUUM FULL, pg_repack extension activation, deletion, upgrade, plan changes, or publisher modifications. For no-cost operation, verify actual dashboard headroom before bulk test, retain all originals until all production safeguards and independent recovery proof are complete, and evaluate a staged maintenance window with a post-removal remeasurement; do not authorize a full rewrite on current proxy alone. Full physical cleanup and automatic archive/deletion remain disabled pending separate approval.

## Successful cross-sport bulk test (workflow #10)

Run 47062863886 at b45d235e38ede9c8f7dc78e48ae4d46fa3483dd8 completed successfully on 2026-12-03 UTC: 55/55 archival tests passed; all 12 reviewed rows across six sports transferred, restored in isolated PostgreSQL, source checksums matched and receipt committed. Independent production SQL verification confirmed manifest 59c42ad937b7b8077b6b65051cf70e011a34a463051a73b2e7b5c4b501668ff9, 12 registered row hashes, 12/12 intact source rows and 12/12 exact matching hashes in UTC, object bytes 18,307 (manifest 1,230; gzip 17,077), one reservation of 5,000,000 egress bytes and 1,200,000 storage bytes. No source deletions or Odds API calls. The test-only insertion policy expires 2026-12-04 07:54 UTC; read remains permitted. Unrestricted production v1/ uploads and activation remain disabled. Do not repeat the one-shot test. Physical disk screenshot showed 44% utilization, database 576.3 MB, WAL 128 MB, system 167.7 MB, account usage 0.604/0.5 GB database, 0.734/5 GB egress, rounded zero file storage. Full repack fails conservative current headroom screen; no destructive maintenance approved. Next: design and validate scalable bounded batching and safe physical reclamation with independent recovery proof, explicit approvals and no paid upgrade or publisher changes. No claim of actual physical savings until measured.

## Resumable scaling and transactional reclamation safeguards (staged after workflow #10)

Fresh aggregate-only production assessment: 35,847 remaining eligible rows, 215,801,384 stored payload bytes, 646,996,285 serialized source bytes; no row larger than 1 MB (maximum 34,026 bytes). Excludes both earlier pilot IDs and all 12 registered cross-sport test IDs. Database size 589,141,683 bytes; historical table total 563,060,736 bytes, 66,116 rows, sum of stored payload sizes 475,592,584 bytes. No raw historical payload was downloaded for this assessment.

New staged scale journal (archive_scale_registry.sql) is NOT installed in production. It persists approved batch IDs, raw byte count, reservation reference, state and immutable manifest digest/object sizes. The engine selects ordered metadata, packs up to 100 rows and 1 MB serialized bytes, skips verified receipt IDs, reserves separately before each export and commits journal/receipt/row hashes together after authenticated retrieval, recovery and source checks. No automatic retry or overwrite. A failed batch blocks additional work. A fully uploaded prepared checkpoint can be re-read and registered after a separate resource reservation; a reserved-only or partially uploaded checkpoint needs explicit review. Deterministic gzip generation for new bundles helps compare repeated staging; existing bundles remain readable. Scale execution is hard-restricted to local disposable PostgreSQL, with no active production runner. Unrestricted v1/ policy remains disabled.

Resource planning per batch changes fixed 5 MB egress / 1.2 MB storage to 3x exact serialized bytes + 500 KB egress, and exact serialized bytes + 100 KB storage. Source query enforces the planned byte ceiling before returning any raw data. Keep all prior reservations, even successful or failed, with no automatic credit/refund. The estimate is a conservative application envelope, not a provider billing guarantee. For 646,996,285 bytes and at least 647 batches (at least 130 runs at five batches), minimum-count illustrative reservation is 2,264,488,855 egress bytes and 711,696,285 storage bytes. Actual packing, retry reservations, other workloads and refreshed usage can raise totals and stop a run; do not presume all candidates fit the monthly targets. A fresh dashboard snapshot is mandatory before future activation. The production-scale plan computes exact current packing from bounded ID/size metadata only and emits aggregate counts and reserves.

The locked preflight is deliberately not a deletion implementation. Within a caller-owned transaction it takes a coordinator advisory lock, nonblocking table locks excluding raw/canonical/registry writers, short statement and lock timeouts, and compares every row of a complete production receipt to the current eligibility predicate and exact source hash. Test-only namespaces cannot establish production removal proof. Local rehearsal always rolls back. No DELETE statement or production lock execution added. Before any actual removal, review/archive and restore current private bytes, confirm protected readers deployed, and repeat checks inside the SAME future deletion transaction; a past successful report does not authorize deletion. No merge or production writer changes now.

Reclamation: latest dashboard reported 44% of 2 GB physical disk used. Using 880 MB used and a 100 MB margin beneath 95% threshold leaves 920 MB for maintenance; documented full-repack screen at current raw table size is 1,126 MB, so fails. An illustrative retained relation estimate holds all non-payload overhead constant (563,060,736 - 475,592,584 bytes) and subtracts 215,879,239 eligible payload bytes from total payload, producing 347,181,497 bytes retained relation, with a two-copy screening envelope ~694 MB. This is not a bound or an authorization: actual relation size, WAL, remaining live payload and disk usage must be remeasured after separately approved verified removal and routine vacuum; full-table repack still uses physical relation size, not the estimate. Preferred evaluation is a controlled retained-data VACUUM FULL maintenance window if actual copy+WAL headroom and locks permit, otherwise stop and consider a provider-supported no-cost alternative. No paid upgrade, table rebuild, extension activation, production vacuum, or deletion executed. Cannot guarantee 325 MB target from current candidate pool.

Existing workflow gains scale_validation, running all archival offline tests (expected 63) plus disposable local PostgreSQL/in-memory Storage rehearsal (journal, one successful batch, second interrupted after upload, recovery without reupload, locked checks and rollback) and metadata-only production scale plan. No new storage objects or production schema writes, no production lock rehearsal, no Odds API, no new workflow or daily publisher changes. Validate before considering staged journal deployment, scoped production upload authorization, and activation. The current 12-row one-shot test must not be repeated. All new code remains unvalidated by CI until next dispatch.

## Successful scale validation (workflow #11)

Run 47065409032 at c675100f004af6f99286ff758cc127175f803282 completed on 2026-12-03 UTC. All 63 archival regression tests passed. Local journal installation, interrupted transfer recovery without reupload, and locked-source rollback rehearsal passed with zero source deletions, no production database access and no real storage access in that rehearsal. The separate read-only production metadata estimate returned 35,847 remaining candidates, zero oversized rows, 646,996,285 serialized bytes, 653 batches, 131 executions at five batches, 2,267,488,855 reserved egress bytes and 712,296,285 reserved storage bytes. No raw payloads exported; no deletion or reclamation authorization. Compared to previous fixed per-batch reservations, the staged plan saves 997,511,145 egress reservation bytes and 71,303,715 storage reservation bytes across 653 batches. These estimates are not actual provider billing and exclude retries and other workloads. Production scaling remains disabled; journal schema remains staged only. Require fresh quota/disk measurements, bounded live scale validation and separate activation/maintenance approvals before changes to production. No physical space has been reclaimed. No merge or publisher modifications.

## Scoped live rollout preparation (after workflow #11)

Production journal installed via sea_archive_batch_journal; verified RLS true, no anon/authenticated schema or table CRUD privileges, empty journal, 24,576 bytes allocated. Existing one bulk-test receipt and six archive objects intact. Database size after changes 589,190,835 bytes. The scoped rollout migration sea_archive_journal_scoped_rollout adds INSERT/SELECT policies for exact v1/ object names only, tied to a prepared journal row and matching reservation for one of two approved groups (archive_rollout_limits.py). The helper is SECURITY DEFINER solely to inspect the restricted journal, in the private non-exposed schema, explicit auth.uid identity check, empty search_path, no dynamic SQL, boolean return, EXECUTE revoked from PUBLIC and anon and granted to authenticated for policy evaluation; schema access remains denied. Independent live inspection confirmed policy definitions, helper configuration, arbitrary-path rejection with no journal, private bucket, no UPDATE/DELETE/ALL policies, zero v1/ objects, zero journal entries. Positive identity/path RLS test is still pending and is rehearsed locally before the live transfer. Security advisor returned the same preexisting warnings for public.rls_auto_enable() and leaked password protection, not the new private helper.

Two independently reviewed batches of 30 historical records each, five per sport per batch; serialized bytes 534,897 and 513,129 (1,048,026 total). Exact ID lists and byte counts checked at runtime and in storage policy. Egress allowance 4,144,078 bytes, file storage allowance 1,248,026 bytes, excluding any recovery reservation. Fresh confirmed usage snapshot required; reservations count against targets, no refund. Uploads allowed only for prepared matching journal digest, valid reservation, correct identity, exact approved IDs and before 2026-12-04 07:54 UTC (Dec 3 11:54 PM Pacific); verified journal rows cannot authorize further uploads. Readback remains permitted for exact prepared/verified digests. No broad production upload grant. A fresh transfer rechecks exact eligibility and source byte limit; each batch independently restores and checks source hashes, then atomically commits receipt and journal. Scoped runner skips previously verified journal entries only if matching receipt IDs exist; prepared complete checkpoint can resume with additional reservation, partial or reserved-only checkpoint stops for review. No automatic retries or overwrites. Generic production scale activation remains hard-disabled.

Existing workflow mode rollout runs all archival tests (expected 68), local PostgreSQL RLS rehearsal with dedicated/other/anonymous identity and prepared/verified state, then both live approved batches using existing environment and credentials. No new workflow or schedule. Staged archive_automatic.py implements threshold-based batch selection, current quota check, bounded cycles, receipt skipping via metadata planner and prepared checkpoint resume, but execution is restricted to local database until live rollout validation, general production permissions, fresh usage source and scheduling approval. GitHub schedules run from the default branch; no merge means no live schedule now. Do not dispatch after expiry or stale usage; do not repeat a failed run without inspecting journal. No production upload, deletion, maintenance, upgrade, paid features, main merge or publisher modification during this preparation. Full dataset and physical reclamation remain blocked until further validation and explicit approvals.

## Successful live scoped rollout (workflow #12)

Run 47166717481 at e6ee5a2d5d4b1717630d0e0a59ad5dbbbc5cdb55 succeeded on 2026-12-03 UTC. All 68 archival tests passed, local RLS rehearsal denied arbitrary paths, other identities, anonymous access and further writes to verified entries. Two live 30-row batches succeeded, including authenticated retrieval, isolated restore, source revalidation and receipt/journal registration. Independent Supabase metadata and SQL confirmed both journals verified, 60/60 registered rows, 60/60 intact original source rows, 60/60 exact SHA-256 source matches. First digest a1dc5978438d8b656c0c351f2c198d9ca3cd252ef00ca0128a356848282d2e9c: 534,897 raw bytes, 46,220 stored bytes, 2,104,691 egress reservation, 634,897 storage reservation. Second digest 5bf77c9455184376b9b23ad8fbb0909bd24d44ae8bc7f17e11ff615791e2127b: 513,129 raw bytes, 41,619 stored bytes, 2,039,387 egress reservation, 613,129 storage reservation. Each digest has two private objects. Total 87,839 stored bytes, 1,048,026 serialized bytes, 4,144,078 egress reservation and 1,248,026 storage reservation. No source deletions or Odds API calls. Live uninterrupted transfers proven; interruption/resume proven only in isolated rehearsal. General production upload scope and scheduled execution remain disabled; quota automation and physical reclamation feasibility still unresolved. Do not repeat scoped rollout unnecessarily. No merge, deletion, paid feature, or publisher modification.

## Full historical campaign preparation (after workflow #12)

Live read-only check: organization plan Free; database 593,499,827 bytes; 2 verified journals, zero pending; 72 registry row hashes (plus 2 separately verified pilot rows); 9,144,078 egress reservation bytes, 2,448,026 storage reservation bytes, 111,034 total project file bytes. Campaign tables absent. No production DDL or data changes in this session. Previous exact inventory 35,847 less the 60 verified rollout rows gives 35,787 estimated remaining candidates and 645,948,259 serialized bytes; current exact inventory, fingerprint and packing will be calculated by campaign_validation. Old estimate of 653 batches implies approximately 33 runs at twenty batches versus 131 at five; exact post-rollout count pending.

archive_campaign.sql stages a disabled-by-default campaign approval table and immutable reviewed plan table, each private with RLS and no anon/authenticated direct access. Each batch is linked atomically to its journal/reservation before source export. General storage policy checks dedicated auth.uid, exact reviewed plan row/size, journal digest/object path, reservation, prepared state, current approved campaign/snapshot/period, aggregate reservation ceilings, expiry and private bucket. Verified archive readback remains permitted; no UPDATE/DELETE grants. The restricted SECURITY DEFINER helper has empty search_path, explicit identity and revoked PUBLIC/anon EXECUTE. This migration is staged only, not deployed, pending local validation. Previous rollout policies unchanged.

archive_campaign.py implements deterministic full-plan fingerprint, explicit approved digest/expiry, disabled plan persistence, monotonic manual dashboard snapshot refresh and reuse for up to 24h, coordinator lock, verified receipt exclusion, metadata-only source planning, per-batch exact eligibility/export bounds, authenticated restore and source hash checks, atomic receipt/journal verification and safe prepared checkpoint resume with a separate resource reservation. A reserved-only or partial checkpoint stops. Limits: 20 batches/run, 20 MB raw bytes, 20-minute start-new-batch time budget, 30-minute workflow timeout; per-batch limits unchanged at 100 rows/1 MB. No parallel source transfers. Aggregate verified receipt lookup avoids per-receipt round trips. No automatic refund. A live project object-size lower bound and database read-only check are additional guards, not org-level billing measurements. Future runner hard-disabled with LIVE_ENABLED=False; no production campaign or general policy installation.

Automatic quota verification limitation: documented Supabase Management API lists request counts/project metrics but no verified authoritative organization-wide egress and file-storage billing meter endpoint, and MCP offers none. Checked current Supabase official API reference https://supabase.com/docs/reference/api/introduction and egress guide https://supabase.com/docs/guides/platform/manage-your-usage/egress. Do not use undocumented dashboard APIs or grant broad PAT. Reuse a manually confirmed dashboard snapshot for multiple bounded executions, automatically expire at 24h or billing end; refresh only with actual new measurement and nondecreasing same-period egress. This is automation of checks/reservations, not automated measurement. Actual provider consumption and unrelated traffic can exceed estimates; project already over database quota. No promise of fee-free unrestricted consumption. Retain Free plan, no paid changes.

Existing archival workflow gets campaign_validation (73 expected offline tests, 21-batch disposable PostgreSQL/in-memory Storage rehearsal with real local RLS, 20 batch cap, prepared interruption/resume without reupload, stale snapshot rejection, and read-only production metadata digest/aggregate). campaign_prepare and campaign_run modes are staged behind hard gate; do not run them yet. Future prepare persists exact plan disabled; separate approved activation and fresh snapshot required. GitHub scheduled execution requires default branch and authorized environment; no schedule enabled or merge made. No deletion or reclamation SQL added, no daily publisher changes, no new workflow. Physical headroom and 325 MB target remain unresolved; full archival is not physical reclamation. Next run campaign_validation, then review exact plan and activate only with explicit approval and fresh resource dashboard. 

## Full campaign activation preparation (after successful workflow #13)

Workflow 47171484206 at c141ffe999eeb8ab79bcff359251064b4dc2279b passed 73/73 archival tests and isolated generalized RLS, twenty-batch cap, interruption recovery and stale-usage rehearsal. Production read-only plan: exact digest 4c22ed1f62ba2616f24f82af64bba711baeadedc054a3e6c1d0ff8e0c17952ec, 35,787 rows, 653 batches, 645,948,259 serialized bytes, 2,264,344,777 reserved egress bytes, 711,248,259 reserved storage bytes. No new production upload in that run.

Installed validated archive_campaign.sql on production via migration sea_archive_generalized_campaign. Independently verified both campaign tables RLS enabled, anon/authenticated CRUD and schema access denied, 40,960 total allocated bytes; helper SECURITY DEFINER with empty search_path and explicit identity, anon EXECUTE denied, authenticated EXECUTE for RLS only; two scoped policies, no UPDATE/DELETE/ALL storage policies, arbitrary write denied, private bucket. Campaign and plan tables empty; no live authorization. Production check 2026-12-03 18:24 UTC: 593,630,899 database bytes; 72 registry rows and 2 separately archived pilot rows all intact; zero pending journals, 9,144,078 egress reservation bytes and 2,448,026 storage reservation bytes. Organization remains Free. Security advisor returned existing public.rls_auto_enable permissions and leaked-password protection warnings; no new campaign-related warning; no unrelated settings changed.

The existing workflow's campaign_run mode now runs all offline regressions (76 expected, 73 previously passed), the isolated RLS/activation/resume rehearsal, then the single explicit digest-approved live execution. No separate campaign_prepare dispatch needed. The new archive_campaign_execute.py accepts only the exact validated digest and totals, exact project and manual dispatch on the approved branch. First dispatch requires genuinely confirmed current organization usage; recomputes the candidate digest and refuses changed inventory, persists plan disabled, validates total remaining allowances with all existing reservations, checks shadow ledger, then activates in a transaction. Subsequent dispatches reuse the same immutable plan and verified receipts; can reuse the stored usage only until it expires, or supply a genuinely refreshed monotonic snapshot. Lease ends at the earliest of six hours from activation, 24 hours after usage measurement, billing period end, or optional explicit earlier expiration. Normal exit/failure disables upload authorization; hard cancellation may leave a lease active only until expiry. Storage writes remain scoped to prepared authorized paths; no overwrites/deletion. No new scheduler or merge.

One dispatch repeats existing sequential twenty-batch / 20 MB / twenty-minute cycles; five-hour hard job timeout and 270-minute soft start-new-work deadline, with at least ten minutes before lease expiry. Refresh Auth and current shadow ledger each cycle, no automatic retry, no raw artifacts, no paid runner or new credentials. Stop on unresolved partial/reserved-only journal, hash/eligibility change, resource or time limits, or other material error. Log aggregate progress; remaining batch count may require another explicit dispatch. Do not promise one run will finish. Standard GitHub-hosted runners are free for the verified public repository (GitHub docs https://docs.github.com/en/actions/concepts/billing-and-usage); standard hosted job limit 6 hours. No paid plan upgrade, source deletion, maintenance or daily publisher changes. Authoritative org billing API still unavailable, so fresh manual usage confirmation remains required before activation. Illustrative conservative confirmed baseline ceilings 1.2 GB aggregate egress and 20 MB file storage imply total reservation envelope 3,473,488,855 egress bytes and 733,696,285 storage bytes including prior reserves; both below 4 GB/800 MB operating targets, but only use if dashboard confirms and measurement is fresh. Actual provider usage can differ; current database quota is exceeded. Physical reclamation remains separately gated, and archival by itself does not reduce allocated database size.

No campaign execution or historical upload initiated during preparation. Next action is one campaign_run dispatch with exact digest and current verified dashboard usage; routine validation gates run automatically. Do not merge PR #27 or execute deletion. Reconcile any partial progress and recheck disk/headroom before removal is considered.

## Campaign run #14 interruption and exact resume

Run 47174094016 at 05887265200a699fbda4e5711e3b6d3f500ac527 passed 76 regression tests and integrated rehearsal. Live execution verified 144/653 batches and 8,099/35,787 campaign records before stopping at ordinal 145. Supabase edge logs at 18:42:12.672 UTC show HTTP 520 on first object POST. Production journal 145 is prepared, 61 intact originals, 995,796 raw bytes, manifest digest b591514563ef8dd29ad9adc967e487f1d5b8befc9517e99c628a960e3d14094c, manifest 5,552 bytes and gzip 73,630 bytes; zero remote objects in prefix. Campaign disabled on exit. 147/147 existing receipt metadata checks match both storage objects, bytes, record counts and verified flags; 8,171 registered originals plus two pilot originals intact. Actual file storage 10,941,251 bytes, cumulative reservations 512,354,654 egress and 160,518,218 storage bytes; DB 596,825,779 bytes. No deletion. Root upstream cause of HTTP 520 unknown.

Resume correction reconstructs a prepared zero-object checkpoint only on the first cycle of a new explicit manual dispatch, verifies exact original manifest digest, raw bytes and both object sizes, checks zero remote objects before and after reconstruction, checks the original reservation against the stored fresh usage snapshot, reserves additional full egress allowance before source reread, uses immutable upload and authenticated restoration, then atomically registers receipt. Partial checkpoints remain blocked; complete checkpoints use readback without reupload. No automatic retry. Safe HTTP status diagnostic only. Three new regression tests staged; run integrated tests before live continuation (79 expected). No schema, permission, source or publisher change. Use campaign_run on same branch and exact approved plan digest, leave usage_confirmed unchecked and all usage/expiry fields blank to reuse original stored 2026-12-03 18:24 UTC snapshot while fresh; never replace it for this pending checkpoint without explicit reservation reconciliation. No previous receipts reset. If snapshot expires, stop for review. Do not rerun old jobs or merge.
