#!/usr/bin/env bash
# B.R.O. Nightly DB backup + health check
# - sqlite3 .backup (WAL-safe) of bro_state.db / pi_state.db
# - integrity_check, WAL size, disk free, service state
# - prunes backups older than KEEP_DAYS
set -uo pipefail

BASE=/home/tony/bro-pi
BK=$BASE/backups
LOG=$BASE/logs/nightly_health.log
KEEP_DAYS=14
STAMP=$(date +%Y%m%d_%H%M%S)
mkdir -p "$BK" "$BASE/logs"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

STATUS="OK"
WARN=()

log "=== nightly_health start ($STAMP) ==="

# 1) WAL-safe backups
for db in bro_state.db pi_state.db; do
  src="$BASE/$db"
  [ -f "$src" ] || continue
  dst="$BK/${db%.db}.nightly_${STAMP}.db"
  if sqlite3 "$src" ".backup '$dst'" 2>>"$LOG"; then
    sz=$(stat -c%s "$dst")
    log "backup OK: $dst (${sz} bytes)"
  else
    log "backup FAILED: $src"
    STATUS="ERROR"
  fi
done

# 2) integrity + WAL size
for db in bro_state.db pi_state.db; do
  src="$BASE/$db"
  [ -f "$src" ] || continue
  ic=$(sqlite3 "$src" "PRAGMA integrity_check;" 2>&1 | head -1)
  if [ "$ic" != "ok" ]; then
    log "integrity FAIL: $db -> $ic"
    STATUS="ERROR"
  else
    log "integrity OK: $db"
  fi
  wal="$src-wal"
  if [ -f "$wal" ]; then
    wsz=$(stat -c%s "$wal")
    mb=$(( wsz / 1048576 ))
    log "wal size: $db-wal = ${wsz} bytes (${mb} MB)"
    if [ "$wsz" -gt 20971520 ]; then
      WARN+=("${db}-wal ${mb}MB > 20MB")
    fi
  fi
done

# 3) disk free
avail_kb=$(df -Pk /home/tony | awk 'NR==2{print $4}')
avail_gb=$(( avail_kb / 1048576 ))
log "disk free: ${avail_gb} GB"
if [ "$avail_gb" -lt 5 ]; then
  WARN+=("disk free ${avail_gb}GB < 5GB")
  STATUS="WARN"
fi

# 4) services
for svc in bro-agenda-listener.service; do
  st=$(systemctl is-active "$svc" 2>/dev/null | head -1); [ -z "$st" ] && st=unknown
  log "service $svc: $st"
  if [ "$st" != "active" ]; then
    WARN+=("$svc=$st")
    [ "$STATUS" = "OK" ] && STATUS="WARN"
  fi
done

# 5) prune old nightly backups
pruned=$(find "$BK" -name "*.nightly_*.db" -type f -mtime +$KEEP_DAYS -print -delete 2>/dev/null | wc -l)
log "pruned old backups (>${KEEP_DAYS}d): $pruned"

if [ ${#WARN[@]} -gt 0 ]; then
  log "WARNINGS: ${WARN[*]}"
fi
log "=== nightly_health done: STATUS=$STATUS ==="
echo "$STATUS"
exit 0
