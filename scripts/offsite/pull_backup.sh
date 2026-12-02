#!/bin/bash
# Pull the newest production DB dump to the owner's Mac (the off-server copy).
#
# Runs from launchd (scripts/offsite/org.econnewsfeed.backup-pull.plist) several
# times a day; a run with nothing new to fetch only refreshes the confirmation.
# Written for macOS's /bin/bash 3.2.
#
# 1. Finds the newest econ_newsfeed_YYYYMMDD_HHMMSS.sql.gz in /backups on the
#    server. backup.sh only gives a dump that name after checking its trailer.
# 2. Downloads it into DEST/.incoming (rsync --partial, so a dropped connection
#    resumes on the next run), then checks it: the SHA-256 matches the server's
#    copy, `gunzip -t` passes, and the last line is "-- Dump completed".
# 3. Moves it into DEST with a NAME.sha256 file, keeps the newest KEEP_LOCAL.
# 4. Writes /backups/offsite-verified.txt on the server: one line per dump held
#    here, "<name> <sha256> <verified-at UTC>". backup.sh deletes a server dump
#    early (to make room for the next) only if it matches a line in that file.
#
# The drive must be mounted: if VOLUME is not, the run waits up to WAIT_SECONDS
# (launchd fires on wake, before USB drives and Wi-Fi are back), then logs SKIP
# and exits. It never writes anywhere else, so it can't fill the internal disk
# or the Dropbox folder.
#
# Install:
#   mkdir -p ~/Library/Application\ Support/econ-newsfeed-backup
#   cp scripts/offsite/pull_backup.sh ~/Library/Application\ Support/econ-newsfeed-backup/
#   cp scripts/offsite/org.econnewsfeed.backup-pull.plist ~/Library/LaunchAgents/
#   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/org.econnewsfeed.backup-pull.plist
# Run now:  launchctl kickstart gui/$(id -u)/org.econnewsfeed.backup-pull
# Log:      ~/Library/Logs/econ-newsfeed-backup-pull.log
set -u
umask 077

HOST="${BACKUP_HOST:-root@167.233.132.217}"
KEY="${BACKUP_SSH_KEY:-$HOME/.ssh/hetzner}"
VOLUME="${BACKUP_VOLUME:-/Volumes/Crucial X9}"
DEST="${BACKUP_DEST:-$VOLUME/econ-newsfeed-backups}"
KEEP_LOCAL="${KEEP_LOCAL:-3}"
WAIT_SECONDS="${WAIT_SECONDS:-900}"
REMOTE_DIR=/backups
MARKER=offsite-verified.txt
NAME_RE='^econ_newsfeed_[0-9]{8}_[0-9]{6}\.sql\.gz$'

SSH_OPTS=(-i "$KEY" -o BatchMode=yes -o ConnectTimeout=20 -o ServerAliveInterval=30 -o ServerAliveCountMax=4)

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }
die() { log "ERROR: $*"; exit 1; }
remote() { ssh "${SSH_OPTS[@]}" "$HOST" "$@"; }
mounted() { mount | grep -qF " on $VOLUME ("; }

case "$DEST" in "$VOLUME"/*) ;; *) die "DEST ($DEST) must be inside $VOLUME" ;; esac
[[ "$KEEP_LOCAL" =~ ^[1-9][0-9]?$ ]] || die "KEEP_LOCAL must be 1-99"

# Wait for the drive and the server after a wake from sleep.
waited=0
until mounted && remote true 2>/dev/null; do
    if [ "$waited" -ge "$WAIT_SECONDS" ]; then
        if mounted; then die "server unreachable for ${WAIT_SECONDS}s"; fi
        log "SKIP: $VOLUME is not mounted"
        exit 0
    fi
    sleep 30
    waited=$((waited + 30))
done

mkdir -p "$DEST/.incoming" || die "cannot create $DEST"

# One run at a time (a manual run may overlap the scheduled one).
LOCK="$DEST/.lock"
if ! mkdir "$LOCK" 2>/dev/null; then
    pid=$(cat "$LOCK/pid" 2>/dev/null || true)
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
        log "SKIP: another pull is running (pid $pid)"
        exit 0
    fi
    rm -rf "$LOCK"
    mkdir "$LOCK" || die "cannot take $LOCK"
fi
echo $$ > "$LOCK/pid"
trap 'rm -rf "$LOCK"' EXIT

newest=$(remote "ls -1 $REMOTE_DIR" | grep -E "$NAME_RE" | LC_ALL=C sort | tail -1)
[ -n "$newest" ] || die "no dump found in $HOST:$REMOTE_DIR"

if [ -f "$DEST/$newest" ] && [ -f "$DEST/$newest.sha256" ]; then
    log "Already have $newest"
else
    log "Pulling $newest"
    remote_sha=$(remote "sha256sum -- $REMOTE_DIR/$newest" | awk '{print $1}')
    [[ "$remote_sha" =~ ^[0-9a-f]{64}$ ]] || die "could not read the server's checksum of $newest"

    part="$DEST/.incoming/$newest"
    rsync -t --partial --timeout=300 -e "ssh ${SSH_OPTS[*]}" "$HOST:$REMOTE_DIR/$newest" "$DEST/.incoming/" \
        || die "download of $newest failed (partial kept for the next run)"

    local_sha=$(shasum -a 256 "$part" | awk '{print $1}')
    if [ "$local_sha" != "$remote_sha" ]; then
        rm -f -- "$part"
        die "checksum mismatch for $newest (server $remote_sha, here $local_sha); discarded"
    fi
    gunzip -t "$part" || { rm -f -- "$part"; die "gunzip -t failed for $newest; discarded"; }
    trailer=$(gunzip -c "$part" | tail -n 1)
    case "$trailer" in
        "-- Dump completed"*) ;;
        *) rm -f -- "$part"; die "$newest has no '-- Dump completed' trailer; discarded" ;;
    esac

    mv -f -- "$part" "$DEST/$newest" || die "cannot move $newest into $DEST"
    echo "$local_sha $(date -u +%Y-%m-%dT%H:%M:%SZ)" > "$DEST/$newest.sha256"
    log "Verified $newest ($(du -h "$DEST/$newest" | cut -f1), sha256 $local_sha, $trailer)"
fi

# Keep the newest KEEP_LOCAL verified dumps; drop older ones and stale partials.
ls -1 "$DEST" | grep -E "$NAME_RE" | LC_ALL=C sort -r | tail -n +$((KEEP_LOCAL + 1)) | while read -r old; do
    rm -f -- "$DEST/$old" "$DEST/$old.sha256"
    log "Deleted old local copy: $old"
done
ls -1 "$DEST/.incoming" 2>/dev/null | while read -r f; do
    [ "$f" = "$newest" ] || { rm -f -- "$DEST/.incoming/$f"; log "Removed stale partial: $f"; }
done

# Tell the server which dumps exist here, verified, with their checksums.
lines=""
for f in $(ls -1 "$DEST" | grep -E "$NAME_RE" | LC_ALL=C sort); do
    [ -f "$DEST/$f.sha256" ] || continue
    read -r sha at < "$DEST/$f.sha256"
    lines="$lines$f $sha $at"$'\n'
done
[ -n "$lines" ] || die "no verified local dumps to report"
printf '%s' "$lines" | remote "umask 077 && cat > $REMOTE_DIR/.$MARKER.tmp && mv -f $REMOTE_DIR/.$MARKER.tmp $REMOTE_DIR/$MARKER" \
    || die "could not write $REMOTE_DIR/$MARKER on the server"
log "Confirmed to server: $(printf '%s' "$lines" | awk '{print $1}' | tr '\n' ' ')"
