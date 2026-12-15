#!/bin/sh
# A busy weekly job must not be lost until the next calendar event.
trap 'exit 143' TERM
trap 'exit 130' INT
while :; do
    "$1" --config "$2" reindex
    status=$?
    [ "$status" -eq 3 ] || exit "$status"
    sleep 300 || exit 1
done
