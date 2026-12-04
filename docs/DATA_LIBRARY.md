# Drive Data Library

The signed-in dashboard's **Data** page searches metadata and bounded text
extracts from `Cortech Documents by Project`. Source bytes stay in Google Drive.
The importer holds one file at a time in memory; it does not create temporary
files, copy documents into the repository, or add a storage bucket or volume.
Only Drive metadata, `drive_file_id`, and up to
`MAX_EXTRACTED_TEXT_CHARS` characters of extracted text go into Supabase.

## One-time setup

1. Enable the Google Drive API in the Google Cloud project used for this
   integration.
2. Configure one of the read-only credential methods below. The reader needs
   access to folder `Cortech Documents by Project`
   (`1-goVJUsYgYgYClF8zbiKfoSP6HBbrmBp`), owned by
   `cortechconsultinggroup@gmail.com`.
3. Apply `supabase_migration_data_library.sql` to the same Supabase database as
   the dashboard. It creates the metadata table, full-text index, and private
   search RPCs. Only the server-side Supabase service role may call them.
4. Set the variables below in the `cortech-bd-dashboard` container environment
   and run:

   ```bash
   python -m dashboard.import_drive_library
   ```

   The importer also uses the dashboard's existing `SUPABASE_URL` and
   `SUPABASE_SERVICE_KEY`. Use either `GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON`, or
   all three `GOOGLE_DRIVE_OAUTH_CLIENT_ID`,
   `GOOGLE_DRIVE_OAUTH_CLIENT_SECRET`, and `GOOGLE_DRIVE_REFRESH_TOKEN`.
   `GOOGLE_DRIVE_FOLDER_ID` is optional and defaults to the Cortech folder;
   `DATA_LIBRARY_RESTRICTED_ADMIN_EMAILS` is optional and defaults to no
   restricted-file access.

   The command is idempotent on Drive file ID and can be rerun after a failed file
   is repaired or a credential is corrected. It prints `Found`, `Imported`,
   and `Failed` counts. A nonzero exit means there are file errors or a mismatch
   between Drive and the manifest; the output names every unmatched path and
   every file that failed.

### Service account (recommended for a server)

1. Create a Google Cloud service account, enable the Drive API, and create a
   JSON key for it.
2. Share the top-level Drive folder with that service account's generated
   email address as a Viewer. The reader follows the folders below it.
3. Put the complete service-account JSON in the secret environment variable
   `GOOGLE_DRIVE_SERVICE_ACCOUNT_JSON`. The program requests only
   `https://www.googleapis.com/auth/drive.readonly`; no credential file is
   written to disk. The variable also accepts a value prefixed with `base64:`
   when the deployment secret manager stores base64 values.

The Google Workspace administrator may need to permit sharing to the service
account address. If external sharing is blocked, use an OAuth refresh token
instead.

### OAuth refresh token

Use a separate Google OAuth client for Drive access. Do not change the
dashboard's existing sign-in scopes or reuse its session cookie.

1. In Google Cloud Console, configure the OAuth consent screen and create an
   OAuth client. Use a client allowed to receive a refresh token and authorize
   with the account `cortechconsultinggroup@gmail.com` that can read the folder.
2. In [OAuth 2.0 Playground](https://developers.google.com/oauthplayground),
   open its settings and select **Use your own OAuth credentials**. Enter that
   OAuth client's ID and secret.
3. Authorize the scope
   `https://www.googleapis.com/auth/drive.readonly`, exchange the authorization
   code, and copy the refresh token into the deployment secret store.
4. Set all three variables: `GOOGLE_DRIVE_OAUTH_CLIENT_ID`,
   `GOOGLE_DRIVE_OAUTH_CLIENT_SECRET`, and `GOOGLE_DRIVE_REFRESH_TOKEN`.

The `drive.readonly` scope is restricted by Google's Drive API scope policy and
may require the consent-screen project to complete Google's verification
requirements. The token is used only server-side to refresh short-lived API
access tokens. Never put any of these values in source control or an issue.

## Import and reconciliation

The importer lists the entire folder tree through Drive API pagination, then
compares every non-folder file (except the root manifest itself) with the rows
in `manifest_by_project.csv`, using project folder and filename. It still
processes every Drive file if there is a mismatch, then checks that every Drive
file ID exists in the database. It exits nonzero and lists manifest entries
missing from Drive, Drive files missing from the manifest, and Drive files
missing from the database. This ensures the comparison cannot silently skip a
file. A complete import requires `Found`, manifest rows, listed file count
excluding the manifest, and verified database IDs to agree, with zero failures
and zero missing paths.

Supported text extraction includes PDF, DOCX, XLSX, PPTX, and text-like files.
Text is capped at `MAX_EXTRACTED_TEXT_CHARS`. Other formats, damaged files,
oversized files, inaccessible files, and native exports that fail are recorded
as failed and named in the command output; fix access or format issues and
rerun until `Failed: 0` and both reconciliation lists are empty. Google Docs,
Sheets, and Slides export to DOCX, XLSX, and PPTX, respectively, with the
manifest filename extension selecting the Office format. Ordinary Drive files
are streamed byte-for-byte on download. Google Workspace exports are subject
to Drive's export size limit, so an oversized native document will be reported
as failed rather than skipped.

The importer only stores a capped text extract and metadata. It never stores
the original file content. Restricted corporate records are inserted as
metadata-only rows; the importer does not fetch their bytes or store text.

Outcome/status is assigned only from clear text or filename evidence:
`won`, `lost`, `submitted`, `awarded`, `completed`, or `unknown`. Ambiguous
records remain `unknown`. `Third-party` flags are assigned by the known tender
filename patterns (`031 ECS Aden Diis`, `015 CHIP`, and `008 SOMLITS`); these
documents remain searchable and downloadable as normal records.

## Restricted corporate files

Any file beneath `00 corporate/04 …` is marked restricted, excluded from
search/filter totals, and unavailable for download to ordinary signed-in
users. To give an administrator access, set
`DATA_LIBRARY_RESTRICTED_ADMIN_EMAILS` to comma-separated full email addresses.
The default is empty. The list is checked on each request, so removing an
address takes effect immediately. Restricted files' extracted text is never
stored, including for allow-listed administrators.

## Dashboard search and downloads

The `/data` page uses PostgreSQL full-text search with a `simple` dictionary,
covering title, filename, extracted text, client, and project. It supports
phrases, pagination, and filters for year, client, document type, outcome, and
third-party status. Every result shows its project metadata and a download
link. New page and API paths use the dashboard's existing Google sign-in gate;
the existing `PUBLIC_BASE_URL`, `DASHBOARD_COOKIE_SECURE`, session secret, and
OAuth callback behavior are unchanged.

Downloads are streamed from Drive when requested and are not cached by the
dashboard. PDF, DOCX, XLSX, PPTX, and other uploaded files retain their stored
format. Google-native files export to the Office extension recorded in the
manifest. If Drive credentials are absent, search still works from Supabase,
but a download returns an error until credentials are configured.
