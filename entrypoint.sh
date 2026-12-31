#!/bin/sh
# Ensure mounted volumes are writable by appuser.
# Needed when host directories are mounted with root ownership (e.g. Unraid, NAS).
if [ "$(id -u)" -eq 0 ]; then
    chown -R appuser:appuser /app/db 2>/dev/null || true
    exec setpriv --reuid=appuser --regid=appuser --init-groups "$@"
fi

exec "$@"
