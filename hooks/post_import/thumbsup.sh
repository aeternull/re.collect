#!/bin/sh
# Rebuild a Thumbsup gallery using an existing, trusted JSON configuration.
set -eu

if [ "$#" -ne 1 ] || [ ! -f "$1" ] || [ ! -r "$1" ]; then
    echo "Usage: $0 /absolute/path/to/thumbsup.json" >&2
    exit 2
fi

case "$1" in
    /*) ;;
    *) echo "Use an absolute configuration path" >&2; exit 2 ;;
esac

exec thumbsup --config "$1"
