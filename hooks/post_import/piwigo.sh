#!/bin/sh
# Trigger a site-provided Piwigo synchronizer through a restricted SSH account.
set -eu

if [ "$#" -ne 2 ] || [ ! -f "$1" ] || [ ! -r "$1" ]; then
    echo "Usage: $0 /absolute/path/to/ssh_config host-alias" >&2
    exit 2
fi

case "$1" in
    /*) ;;
    *) echo "Use an absolute configuration path" >&2; exit 2 ;;
esac

case "$2" in
    ''|-*|*[!a-zA-Z0-9._-]*) echo "Invalid SSH host alias" >&2; exit 2 ;;
esac

exec ssh -F "$1" -T -o BatchMode=yes -o StrictHostKeyChecking=yes \
    -o ClearAllForwardings=yes -- "$2" piwigo-sync
