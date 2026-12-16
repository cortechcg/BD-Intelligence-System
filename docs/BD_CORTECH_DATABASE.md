# BD.Cortech canonical document library

## Decision (16 Dec 2026)

**Keep the database on Supabase for now, but use it only as plain PostgreSQL.
Keep raw file bytes in a private Cloudflare R2 bucket. Do not self-host
Postgres yet.** The schema and code are engine-agnostic, so moving to
self-hosted PostgreSQL 17 later means changing BD_DATABASE_URL and running the
runbook below. Nothing in the code has to change.

Why:

1. Reliability. There is no always-on machine to self-host on today. The
   EliteBook suspends after an hour or when the lid closes; that took the public
   site down on 5 Dec. The two Oracle VMs have 1 GB RAM, which is too small for
   Postgres with an HNSW index plus the workers that already run there. Supabase
   runs the database as a managed service with daily backups on Pro.
2. Operational burden. Self-hosting makes one person the DBA for the company's
   only copy of its documents: WAL archiving, restore drills, minor and major
   upgrades, disk alerts, TLS and firewalling. That is worth taking on only once
   a proper host exists and the restore drill has passed.
3. Fit. The dashboard and workers still make 191 supabase-py calls across 22
   files. The new library code uses psycopg and BD_DATABASE_URL (plain
   Postgres), but moving the whole app is a separate port.
4. Cost. Self-hosting is cheaper (about $7 a month against $0 on Free or
   $25 a month on Pro), but the saving is small next to the risk of losing
   the canonical record.
5. Preference honoured. The core uses no Supabase-only features: no auth.*, no
   storage.*, roles and RLS are plain Postgres, bytes sit behind an
   object-store interface, and connections use a DATABASE_URL.

Move to self-hosted PostgreSQL when all three of these hold: (a) the remaining
supabase-py call sites are ported to BD_DATABASE_URL; (b) an always-on host
with 4 GB+ RAM exists; and (c) a full restore drill on that host has passed.

## Comparison

| | Supabase (portable schema) | Self-hosted PostgreSQL 17 + pgvector |
|---|---|---|
| Reliability | Managed; daily backups (Pro, 7 days); Free has none and pauses after 7 idle days | As good as the host and your backups; laptop and 1 GB VMs are not acceptable hosts |
| Operations | Upgrades, TLS, disk done for you | You run wal-g/pgBackRest, restore drills, upgrades, monitoring |
| File bytes | Storage bucket (1 GB Free, 100 GB Pro) or R2 | R2 or filesystem (no built-in storage) |
| Vector search | pgvector with HNSW | Same extension and indexes |
| Learning loop fit | Same SQL and functions; laptop service connects over TLS | Same; 5432 must be exposed safely (Tailscale or Cloudflare Tunnel) |
| Cost per month | $0 (Free) or $25 (Pro) | About $7 (Hetzner CX23 at EUR 5.49 or CAX11 at EUR 5.99, plus R2), or $0 on Oracle A1 if capacity is available |
| Lock-in | None in the core (this design) | None |

## Sizing (500 to 2,000 documents)

- Text: about 60 KB of extracted text per document, so 30 to 150 MB.
- Chunks: about 30 per document, so 15,000 to 60,000 rows. At vector(1536),
  each row is about 6 KB plus its text, so 120 to 480 MB. The HNSW index adds
  roughly the same again.
- Database total: about 0.3 GB at 500 documents and 1.0 to 1.2 GB at 2,000.
  Supabase Free's 500 MB limit is reached at roughly 700 to 900 documents;
  move to Pro before then (or index halfvec to halve it).
- Raw bytes: 478 Drive files at 1 to 3 MB each come to about 1 GB; 2,000
  documents to about 4 GB. That fits R2's free 10 GB, with free egress.
- Self-host target: 2 vCPU and 4 GB RAM (shared_buffers 1 GB,
  effective_cache_size 3 GB, maintenance_work_mem 512 MB), with a 40 GB disk.

## Rules the schema enforces (sql/bd_cortech/001_bd_cortech_library.sql)

- One row per file in document_objects (sha256 primary key). Each document
  row references exactly one object (UNIQUE FK).
- New versions supersede old rows (supersedes_id, version_no); no duplicate
  catalogue rows.
- CHECK constraints cover doc_type, lifecycle, origin, outcome and the
  per-type enums. Restricted types are always restricted. training_eligible is
  a generated column.
- Writes go only through bd_* SECURITY DEFINER functions. App roles have
  SELECT plus EXECUTE only.
- RLS: bd_reader never sees restricted rows or chunks; bd_restricted_reader
  (admin) does.
- bd_integrity_issues lists every contradiction. scripts/bd_reconcile.py
  checks it nightly, together with the object store.

## Roles and login users (owner runs once; passwords from a password manager)

    CREATE ROLE bd_worker LOGIN PASSWORD '<from vault>' IN ROLE bd_writer;        -- Oracle workers, dashboard
    CREATE ROLE bd_migrator LOGIN PASSWORD '<from vault>' IN ROLE bd_admin;       -- migration, outcomes, rollback
    CREATE ROLE bd_model_laptop LOGIN PASSWORD '<from vault>' IN ROLE bd_model;   -- laptop service: read + drafts
    CREATE ROLE bd_readonly LOGIN PASSWORD '<from vault>' IN ROLE bd_reader;      -- analysis, assistants

On Supabase, use the direct or session-pooler connection string with
sslmode=require. Also apply 002_supabase_compat.sql there.

## Cutover: Drive and the repo stop being stores

1. Apply 001, 002 and 003 on a Supabase branch or staging project first, then
   production (owner's go-ahead, on a Tuesday).
2. Plan: python scripts/migrate_documents_to_library.py --live --plan-out plan.csv
   (offline manifest: 478 files, 33 duplicate names, 445 canonical rows, 168 restricted).
3. Import in batches: BD_CORTECH_MIGRATION_CONFIRM=yes ... --live --apply --limit 50.
   Each file goes Drive → sha256 → R2 → read-back check → bd_register_object
   → bd_register_document → Drive index row linked.
4. Verify: --live --verify --rehash must report ok.
5. Mark Drive read-only: move the folder under "ARCHIVE (imported, read-only)"
   and set sharers to Viewer. Nothing is deleted; the owner decides that later.
6. Switch intake: the dashboard upload writes through bd_register_document,
   and the Drive import button is removed.
7. data_library_documents stays only as the Drive import index; its
   extracted_text is cleared after step 4. library_documents stays as an
   upload log linked by canonical_document_id.
8. Old Supabase bucket: copy it to R2 with hash checks, then make it
   no-new-writes and keep it until the owner decides.
9. Style material: import_style_artifacts_from_git.py --ref 30da99c --publish,
   then regenerate from the library with extract_voice_exemplars.py --publish
   and extract_style_guide.py --publish.
10. Rollback: --rollback <batch_id> [--delete-objects]. Drive and the old
    bucket stay untouched as the fallback.

## Runbook: Supabase → self-hosted PostgreSQL (when the triggers hold)

1. Host: Ubuntu 24.04, 4 GB RAM, 40 GB disk. Install PostgreSQL 17 from PGDG,
   postgresql-17-pgvector and wal-g. Port 5432 is reachable only over
   Tailscale or a Cloudflare Tunnel, with TLS enforced.
2. Create the bd_* group roles (role section of 001) and the login users.
3. Dump the application schema from Supabase:
   pg_dump "$SUPABASE_DB_URL" -Fc --no-owner --no-privileges -n public -f bd.dump
4. Restore: createdb bd; CREATE EXTENSION vector; CREATE EXTENSION pgcrypto;
   pg_restore -d bd --no-owner --no-privileges bd.dump. Re-run 001 and 003
   (idempotent: grants, policies, functions) and skip 002. pg_restore rebuilds
   the HNSW indexes in a few minutes at 60,000 chunks. Run ANALYZE afterwards.
5. Legacy-table policies that name anon, authenticated or service_role: drop
   them and grant bd_* roles instead (check pg_policies).
6. Bytes are already in R2, so nothing moves. Rows still pointing at the
   Supabase bucket get copied, re-hashed and repointed by an admin migration.
7. Verify: compare row counts per table, run bd_reconcile.py --rehash,
   compare md5(string_agg(content_hash, ',' ORDER BY content_hash)) on
   document_objects in both databases, and confirm that one
   match_document_chunks query returns the same results.
8. Cutover: freeze writes, take a final dump and restore, switch
   BD_DATABASE_URL on the Oracle workers, the dashboard env and the laptop
   service, then run smoke tests.
9. Rollback: point BD_DATABASE_URL back at Supabase, which stays read-only for
   30 days.
10. Backups: wal-g base backup nightly to a separate R2 bucket, plus WAL
    archiving for point-in-time recovery. Keep 7 daily and 4 weekly backups.
    Run a monthly restore drill (scripts/bd_backup.sh restore-drill).
11. Upgrades: minor releases monthly via apt. Major versions with
    pg_upgrade --link after a fresh base backup, tested on the drill instance.
12. Monitoring: disk under 70%, archiver lag (pg_stat_archiver), backup age
    under 26 hours, the nightly bd_reconcile exit code, and failed logins.

## Backups while on Supabase Free

Free has no downloadable backups. Until the project is on Pro, run
scripts/bd_backup.sh dump nightly from an Oracle VM. It sends a pg_dump of the
public schema to R2 and keeps 14 days.

## Where each piece runs

| Piece | Runs on |
|---|---|
| Canonical database | Supabase Postgres now; self-hosted PG17 later |
| Raw file bytes | Cloudflare R2 private bucket |
| Migration, reconcile, learning-loop jobs, backups | Oracle VM cron with BD_DATABASE_URL |
| Fine-tuning | Rented GPU, deleted after each run |
| bd.cortech model + local service | Laptop (Ollama + scripts/bd_cortech_local_service.py, role bd_model) |
| Dashboard | Netlify/Cloudflare with BD_DATABASE_URL (bd_worker) |


## Email ingestion (sql/bd_cortech/004_ingestion_and_access.sql, scripts/bd_email_ingest.py)

Source: the Gmail mailbox cortechconsultinggroup@gmail.com (mail to info@cortechcgl.com lands there too).

- **Accepted:** technical proposals, financial proposals, EOIs, contracts and certificates. Nothing else.
- **Skipped:** ToRs, RFPs, RFQs, ITBs and other solicitation documents. They stay in the existing opportunity pipeline and are never downloaded into this library. Inline images, signatures and invites are skipped too, and so is anything the filter cannot place in an accepted type.
- **How it runs:** a cron job every 10 minutes on an Oracle VM polls Gmail with a read-only token (gmail.readonly). The query is limited to messages with document attachments. A cursor row in ingestion_cursors records the last poll. Gmail push through Pub/Sub can replace the poll later; nothing else changes.
- **For each accepted attachment:** download it, hash it with sha256, write it to the object store under the same content-addressed key a canonical file would use, and read it back to check the bytes. Then call bd_stage_ingestion(). That call skips any type outside the five, marks exact duplicates of canonical or already-staged files as duplicate, and stores provenance: mailbox, message id, thread id, attachment part, sender, recipients, subject and received time. Text is extracted only for non-restricted types.
- **Nothing is canonical yet.** A staged row has status pending_review and no document_objects or cortech_documents row, so it cannot reach RAG or training. bd_reconcile.py counts its bytes as staged, not orphaned.
- **Approval:** an editor or admin approves in the dashboard (bd_approve_ingestion). Financial proposals and contracts need an admin who can view restricted files. Approval registers the object and the canonical document with origin email_import, and copies the email provenance into its metadata. From that point the normal rules decide training eligibility. A rejection keeps the row and its note for the record.
- **Dry run by default.** Without --apply the script only lists what it would stage.

Rules added from the inbox review (383 messages with attachments, June to 16 Dec 2026, metadata only):

- **Allow-listed senders only:** Cortech's own mail (cortechconsultinggroup@gmail.com, info@cortechcgl.com and any @cortechcgl.com address) and known consultants (ianluke4@gmail.com, aden.diis@cortechcgl.com, asharahbiil@gmail.com; add more with GMAIL_INGEST_ALLOWED_SENDERS). In the review this kept 165 messages and dropped 207 from other senders, mostly tender alerts, telecom and KRA notices, and client mail. A signed contract that a client sends has to be forwarded by a Cortech address or uploaded by hand.
- **Noise filter:** alerts, bills and invoices, vendor pitches and job applications are dropped on sender and subject (11 more messages in the review).
- **Zip bundles** up to 25 MB are expanded. Each member is judged and staged on its own, with zip-bomb limits of 200 members and 200 MB uncompressed.
- **Drafts are versions:** a Gmail draft is skipped when the same thread has a sent version of the same type. Otherwise it is staged as a draft and, if approved, stored with lifecycle draft and origin email_draft. Drafts never train. When the sent version arrives it marks the pending draft as a duplicate, or, if the draft was already approved, supersedes it (version_no + 1).
- **Re-sends:** duplicates are found by sha256, so "(1)" re-sends and forwards collapse to one row. Titles drop the "(1)" or "- Copy" suffix.
- **Portal submissions:** bids sent through in-tend, Coupa, Jaggaer and similar portals never reach the mailbox as attachments. Upload them by hand in the dashboard; they go into the same review queue with source dashboard_upload.

Restricted classes: financial proposals, budgets, invoices, bank documents, tax/KRA documents (including tax compliance certificates), contracts and CVs (personal data). Restricted rows are visible only to admins with can_view_restricted, every access is audited, and they never train. Text is not stored for restricted financial types. CV text is kept so that authorized admins can still match teams, but CVs no longer produce training pairs.

## Authorization and audit (004)

| Role | Who | Can do |
|---|---|---|
| viewer | Cortech staff | Search and download non-restricted documents |
| editor | BD team | Viewer rights, plus approve or reject non-restricted staged files |
| admin | Named people only | Editor rights. Only admins with can_view_restricted see, download or approve financial proposals, financial records and contracts |

- **User list:** app users live in bd_app_users. A CHECK allows can_view_restricted only for admins.
- **Every action is audited:** each search, download grant, approval, rejection, staging and denial writes a row to bd_audit_log. A trigger makes that table append-only, with no updates or deletes, even for the owner role.
- **Denials still get logged:** a refused request returns no rows, NULL or FALSE instead of raising an error, so its audit row is saved. database/bd_db.py turns these results into PermissionError.
- **Downloads:** bd_authorize_download records a grant that lasts 30 to 300 seconds (a CHECK caps it at 5 minutes). The app then asks the object store for a signed URL with the same lifetime (ObjectStore.signed_url: an S3/R2 presigned GET or a Supabase signed URL). Raw bucket access is never given to users.
- **Service roles, each with its own login:**
  - bd_ingester can only call bd_stage_ingestion and use its cursor table. It cannot read documents.
  - bd_model, the local model, reads non-restricted chunks for RAG and writes drafts. It cannot download or approve.
  - bd_dashboard can call approve, reject, search and download on behalf of the signed-in user.
- **Portability:** the same SQL runs on plain Postgres and on Supabase. On Supabase, 002_supabase_compat.sql revokes everything from anon and authenticated. Until the dashboard has its own login, it also lets the service key act as bd_dashboard.

Owner actions for this part:
1. Create a Google OAuth client and a gmail.readonly refresh token for cortechconsultinggroup@gmail.com. Store them only on the ingest VM as GMAIL_INGEST_CLIENT_ID, GMAIL_INGEST_CLIENT_SECRET and GMAIL_INGEST_REFRESH_TOKEN.
2. Create the bd_ingest login (member of bd_ingester) and set BD_INGEST_DATABASE_URL on that VM.
3. Give the list of app users, with each person's role, and name who may see restricted financial files.
