#!/bin/sh
set -e
if [ "$(id -u)" = "0" ]; then
  chown -R app:app "${DATA_DIR:-/data}"
  exec setpriv --reuid=app --regid=app --init-groups "$@"
fi
exec "$@"
