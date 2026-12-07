#!/bin/bash
# glo-people database backups, on the production host, as root (`sudo bash backup.sh …`; the
# Makefile's prod-backup* targets copy this file over and run it over SSH). Nothing here is
# reachable from the application or the MCP.
#
#   backup           dump both databases into $BACKUP_ROOT/<UTC stamp>/ — Mongo (`glo`: the
#                    people documents and the property registry) as a gzipped mongodump
#                    archive, Postgres (`glo`: boards, runs, users, API keys, searches, the
#                    activity and agent ledgers, the passage vectors, the telemetry) as a
#                    pg_dump custom-format file —, write a MANIFEST with checksums and the
#                    release deployed, point `latest` at it and keep the newest $KEEP (14)
#   list             the backups kept, newest last, with their sizes
#   restore <stamp>  stop the API, replace BOTH databases with that backup, start it again;
#                    asks for the stamp to be typed back first
#   install-timer    install this script as /usr/local/sbin/glo-backup and a nightly systemd
#                    timer (03:15 UTC, persistent) that runs `backup`
#
# The backup directory is owned by the invoking user ($SUDO_USER) so `scp` can fetch it
# without root. Restoring a backup from before a release is fine: the deploy runs
# `alembic upgrade head`, and `make prod-migrate` brings the documents up to date.
set -euo pipefail

ROOT=${BACKUP_ROOT:-/var/backups/glo-people}
KEEP=${KEEP:-14}
APP=${APP_DIR:-/opt/glo-people}
COMPOSE=(docker compose -f "$APP/compose.yaml" -f "$APP/compose.prod.yaml")
MONGO=glo-people-mongo-1
PG=glo-people-postgres-1
OWNER=${BACKUP_OWNER:-${SUDO_USER:-root}}

die() { echo "backup.sh: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root (sudo)"

running() { docker inspect -f '{{.State.Running}}' "$1" 2>/dev/null | grep -q true; }

cmd_backup() {
  running "$MONGO" || die "$MONGO is not running"
  running "$PG" || die "$PG is not running"
  stamp=$(date -u +%Y%m%dT%H%M%SZ)
  dir="$ROOT/$stamp"
  install -d -m 750 -o "$OWNER" -g "$OWNER" "$ROOT" "$dir"
  # the archive to stdout: no scratch file inside the containers, nothing to clean up
  docker exec "$MONGO" mongodump --quiet -d glo --gzip --archive > "$dir/mongo-glo.archive.gz"
  docker exec "$PG" pg_dump -U glo -d glo --format=custom --compress=6 > "$dir/postgres-glo.dump"
  {
    echo "stamp=$stamp"
    echo "release=$(grep -E '^IMAGE_TAG=' "$APP/.env" 2>/dev/null | cut -d= -f2)"
    echo "people=$(docker exec "$MONGO" mongosh --quiet glo --eval 'db.people.countDocuments()')"
    echo "mongo=$(docker exec "$MONGO" mongod --version | head -1)"
    echo "postgres=$(docker exec "$PG" postgres --version)"
    (cd "$dir" && sha256sum mongo-glo.archive.gz postgres-glo.dump)
  } > "$dir/MANIFEST"
  chown -R "$OWNER:$OWNER" "$dir"
  chmod 640 "$dir"/*
  ln -sfn "$stamp" "$ROOT/latest"
  # keep the newest $KEEP; `latest` is a link, not a backup
  find "$ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' | sort | head -n -"$KEEP" |
    while read -r old; do rm -rf "$old"; echo "pruned $(basename "$old")"; done
  echo "backup $stamp:"
  du -h "$dir"/* | sed 's/^/  /'
}

cmd_list() {
  [ -d "$ROOT" ] || die "no backups under $ROOT yet"
  for d in $(find "$ROOT" -mindepth 1 -maxdepth 1 -type d -name '20*' | sort); do
    printf '%s  %6s  people=%s  release=%s\n' "$(basename "$d")" "$(du -sh "$d" | cut -f1)" \
      "$(grep -E '^people=' "$d/MANIFEST" | cut -d= -f2)" \
      "$(grep -E '^release=' "$d/MANIFEST" | cut -d= -f2 | cut -c1-12)"
  done
  echo "latest -> $(readlink "$ROOT/latest" 2>/dev/null || echo none)"
}

cmd_restore() {
  stamp=${1:-}
  [ -n "$stamp" ] || die "usage: restore <stamp>  (see list)"
  dir="$ROOT/$stamp"
  [ -f "$dir/mongo-glo.archive.gz" ] && [ -f "$dir/postgres-glo.dump" ] || die "no backup $stamp under $ROOT"
  (cd "$dir" && sha256sum --check --quiet <(grep -E '^[0-9a-f]{64} ' MANIFEST)) || die "checksums of $stamp do not match its MANIFEST"
  echo "This replaces BOTH production databases (people, properties, boards, runs, users, keys,"
  echo "history) with the backup $stamp. The API stops for the duration."
  read -r -p "Type the stamp to confirm: " typed
  [ "$typed" = "$stamp" ] || die "aborted"
  "${COMPOSE[@]}" stop api
  echo "restoring Mongo…"
  docker exec -i "$MONGO" mongorestore --quiet --drop --gzip --archive < "$dir/mongo-glo.archive.gz"
  echo "restoring Postgres…"
  # --clean drops each object before recreating it; the dump holds the whole `glo` database
  docker exec -i "$PG" pg_restore -U glo -d glo --clean --if-exists --no-owner --exit-on-error \
    < "$dir/postgres-glo.dump"
  "${COMPOSE[@]}" up -d --wait api
  echo "restored $stamp; run \`make prod-migrate\` if the backup predates the current release"
}

cmd_install_timer() {
  install -m 755 "$0" /usr/local/sbin/glo-backup
  cat > /etc/systemd/system/glo-backup.service <<UNIT
[Unit]
Description=glo-people database backup
After=docker.service
Requires=docker.service
[Service]
Type=oneshot
Environment=BACKUP_ROOT=$ROOT KEEP=$KEEP BACKUP_OWNER=$OWNER
ExecStart=/usr/local/sbin/glo-backup backup
UNIT
  cat > /etc/systemd/system/glo-backup.timer <<UNIT
[Unit]
Description=Nightly glo-people database backup
[Timer]
OnCalendar=*-*-* 03:15:00 UTC
RandomizedDelaySec=20m
Persistent=true
[Install]
WantedBy=timers.target
UNIT
  systemctl daemon-reload
  systemctl enable --now glo-backup.timer >/dev/null
  echo "installed: nightly at 03:15 UTC into $ROOT, keeping $KEEP; next run:"
  systemctl list-timers glo-backup.timer --no-pager | sed -n 2p
}

case "${1:-}" in
  backup) cmd_backup ;;
  list) cmd_list ;;
  restore) cmd_restore "${2:-}" ;;
  install-timer) cmd_install_timer ;;
  *) sed -n '2,20p' "$0" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
