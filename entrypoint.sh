#!/bin/sh
# Pastikan folder download bisa ditulis, lalu jalankan app sebagai user non-root.
set -e
if [ "$(id -u)" = "0" ]; then
    mkdir -p "${DOWNLOAD_DIR:-/data}"
    chown fetchbox:fetchbox "${DOWNLOAD_DIR:-/data}"
    export HOME=/home/fetchbox
    exec setpriv --reuid=fetchbox --regid=fetchbox --init-groups "$@"
fi
exec "$@"
