#!/bin/sh
# Resolve the same Debian package plan before reuse and before a fresh install.
set -eu
export LC_ALL=C
mode="$1"
shift
if [ "$mode" = install ]; then
    expected="$1"
    shift
fi
test "$#" -gt 0

apt-get clean
apt-get -qq -o APT::Update::Error-Mode=any update >&2
if [ "$mode" = fingerprint ] || [ -n "$expected" ]; then
    uris="$(apt-get -qq -o Acquire::ForceHash=SHA256 --print-uris \
        --download-only --no-install-recommends -y install "$@")"
    rows="$(printf '%s\n' "$uris" | awk '
        NF == 0 { next }
        $1 ~ /^\047/ && length($NF) == 71 && $NF ~ /^SHA256:[0-9a-f]+$/ {
            print $(NF-2), $(NF-1), $NF
            next
        }
        { exit 1 }
    ')"
    fingerprint="$(printf '%s' "$rows" | sort | sha256sum)"
    fingerprint="${fingerprint%% *}"
    if [ "$mode" = fingerprint ]; then
        printf '%s\n' "$fingerprint"
        exit 0
    fi
    if [ "$fingerprint" != "$expected" ]; then
        echo "Debian package plan changed before install" >&2
        exit 1
    fi
fi

apt-get -o Acquire::ForceHash=SHA256 install --no-install-recommends -y "$@"
rm -rf /var/lib/apt/lists/*
