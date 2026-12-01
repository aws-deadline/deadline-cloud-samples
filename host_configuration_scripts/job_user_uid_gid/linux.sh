#!/bin/bash
# Renumber job-user on Deadline Cloud Linux service-managed fleet workers.
# Run this as a host configuration script (runs as root at worker boot, before the worker agent starts).
#
# Changes job-user to NEW_UID and its primary group to NEW_GID, re-owns local files that still carry
# the old IDs, and logs the state before and after. Always exits 0 so a failed change doesn't stop
# the worker starting; search the fleet's CloudWatch log group for the RESULT: line.

# Set these to the UID and GID your shared storage expects.
NEW_UID=5000
NEW_GID=5000

USER_NAME=job-user
GROUP_NAME=job-user

log() { echo "[uidgid] $*"; }

show_state() {
    log "---- $1 ----"
    log "id $USER_NAME: $(id "$USER_NAME" 2>&1)"
    log "getent passwd: $(getent passwd "$USER_NAME")"
    log "getent group: $(getent group "$GROUP_NAME")"
    log "id deadline-worker: $(id deadline-worker 2>&1)"
    log "processes as $USER_NAME: $(pgrep -u "$USER_NAME" -l 2>/dev/null | tr '\n' ' ')"
    log "home: $(ls -ldn "$(getent passwd "$USER_NAME" | cut -d: -f6)" 2>&1)"
}

show_state BEFORE

OLD_UID=$(id -u "$USER_NAME" 2>/dev/null)
OLD_GID=$(getent group "$GROUP_NAME" | cut -d: -f3)

if [ -z "$OLD_UID" ] || [ -z "$OLD_GID" ]; then
    log "RESULT: FAILED - $USER_NAME or group $GROUP_NAME not found"
    exit 0
fi

if [ "$OLD_UID" = "$NEW_UID" ] && [ "$OLD_GID" = "$NEW_GID" ]; then
    log "RESULT: NO-OP - already $NEW_UID:$NEW_GID"
    exit 0
fi

# Refuse to collide with an existing user or group.
if getent passwd "$NEW_UID" >/dev/null && [ "$OLD_UID" != "$NEW_UID" ]; then
    log "RESULT: FAILED - UID $NEW_UID already used by $(getent passwd "$NEW_UID" | cut -d: -f1)"
    exit 0
fi
if getent group "$NEW_GID" >/dev/null && [ "$OLD_GID" != "$NEW_GID" ]; then
    log "RESULT: FAILED - GID $NEW_GID already used by $(getent group "$NEW_GID" | cut -d: -f1)"
    exit 0
fi

rc=0
groupmod -g "$NEW_GID" "$GROUP_NAME" || rc=1
usermod -u "$NEW_UID" -g "$NEW_GID" "$USER_NAME" || rc=1

# usermod only re-owns the home directory. Re-own anything else on the root filesystem.
log "re-owning files with old UID $OLD_UID / GID $OLD_GID"
find / -xdev -uid "$OLD_UID" -exec chown -h "$NEW_UID" {} + 2>/dev/null
find / -xdev -gid "$OLD_GID" -exec chgrp -h "$NEW_GID" {} + 2>/dev/null
log "leftover files with old UID: $(find / -xdev -uid "$OLD_UID" 2>/dev/null | wc -l), old GID: $(find / -xdev -gid "$OLD_GID" 2>/dev/null | wc -l)"

show_state AFTER

if [ $rc -eq 0 ] && [ "$(id -u "$USER_NAME")" = "$NEW_UID" ] && [ "$(id -g "$USER_NAME")" = "$NEW_GID" ]; then
    log "RESULT: SUCCESS - $USER_NAME changed from $OLD_UID:$OLD_GID to $NEW_UID:$NEW_GID"
else
    log "RESULT: FAILED - groupmod/usermod rc=$rc, now $(id "$USER_NAME")"
fi

exit 0
