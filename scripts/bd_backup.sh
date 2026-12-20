#!/usr/bin/env bash
# Portable backups of the BD.Cortech database to an S3-compatible bucket (R2).
#   bash scripts/bd_backup.sh dump            # nightly: pg_dump -Fc public schema -> R2, keep 14 days
#   bash scripts/bd_backup.sh restore-drill   # monthly: restore latest dump into a scratch DB, compare counts
# Needs pg_dump/pg_restore 17, aws CLI, BD_DATABASE_URL, BACKUP_BUCKET, BACKUP_ENDPOINT,
# AWS_ACCESS_KEY_ID/AWS_SECRET_ACCESS_KEY (R2 token), and DRILL_DATABASE_URL (scratch DB) for drills.
set -euo pipefail
: "${BD_DATABASE_URL:?}" "${BACKUP_BUCKET:?}" "${BACKUP_ENDPOINT:?}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
S3="aws s3 --endpoint-url ${BACKUP_ENDPOINT}"
TABLES="cortech_documents document_objects document_chunks training_pairs cortech_projects"

case "${1:-}" in
  dump)
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    pg_dump "$BD_DATABASE_URL" -Fc --no-owner --no-privileges -n public -f "$tmp/bd-$STAMP.dump"
    (cd "$tmp" && sha256sum "bd-$STAMP.dump" > "bd-$STAMP.dump.sha256")
    $S3 cp "$tmp/bd-$STAMP.dump" "s3://$BACKUP_BUCKET/db/bd-$STAMP.dump"
    $S3 cp "$tmp/bd-$STAMP.dump.sha256" "s3://$BACKUP_BUCKET/db/bd-$STAMP.dump.sha256"
    cutoff="$(date -u -d '14 days ago' +%Y%m%d)"
    $S3 ls "s3://$BACKUP_BUCKET/db/" | awk '{print $4}' | while read -r f; do
      d="$(printf '%s' "$f" | sed -n 's/^bd-\([0-9]\{8\}\).*/\1/p')"
      if [ -n "$d" ] && [ "$d" -lt "$cutoff" ]; then $S3 rm "s3://$BACKUP_BUCKET/db/$f"; fi
    done
    echo "backup bd-$STAMP.dump uploaded"
    ;;
  restore-drill)
    : "${DRILL_DATABASE_URL:?scratch database required}"
    if [ "$DRILL_DATABASE_URL" = "$BD_DATABASE_URL" ]; then echo "refusing: drill target is production" >&2; exit 2; fi
    tmp="$(mktemp -d)"; trap 'rm -rf "$tmp"' EXIT
    latest="$($S3 ls "s3://$BACKUP_BUCKET/db/" | awk '{print $4}' | grep '\.dump$' | sort | tail -1)"
    $S3 cp "s3://$BACKUP_BUCKET/db/$latest" "$tmp/$latest"
    $S3 cp "s3://$BACKUP_BUCKET/db/$latest.sha256" "$tmp/$latest.sha256"
    (cd "$tmp" && sha256sum -c "$latest.sha256")
    psql "$DRILL_DATABASE_URL" -v ON_ERROR_STOP=1 -c "CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pgcrypto;"
    pg_restore -d "$DRILL_DATABASE_URL" --no-owner --no-privileges --clean --if-exists "$tmp/$latest" || true
    for t in $TABLES; do
      a="$(psql "$BD_DATABASE_URL" -Atc "SELECT count(*) FROM $t")"
      b="$(psql "$DRILL_DATABASE_URL" -Atc "SELECT count(*) FROM $t")"
      echo "$t prod=$a restored=$b"
      [ "$a" = "$b" ] || { echo "MISMATCH in $t" >&2; exit 1; }
    done
    echo "restore drill passed"
    ;;
  *) sed -n '2,6p' "$0"; exit 2 ;;
esac
