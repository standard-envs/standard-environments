#!/bin/sh
# Exits 1 when a push to remote URL $1 runs over SSH with no keepalive, else 0 (#2496).
# The pre-push hook refuses on 1, and `make install-hooks` sets a keepalive only then.
set -eu

# GitHub closed an idle SSH push after 361 s, measured 2026-11-21 (#2496).
cutoff=361
host=
port=
case ${1-} in
  ssh://* | git+ssh://* | ssh+git://*)
    host=${1#*://}
    host=${host%%/*}
    case $host in
      *\]:* | [!\[]*:*)
        port=${host##*:}
        host=${host%:*}
        case $port in *[!0-9]*) host=$host:$port port= ;; esac
        ;;
    esac
    ;;
  *://*) ;;
  *\]:*) case ${1%%\]:*} in */*) ;; *) host=${1%%\]:*}\] ;; esac ;;
  *:*) case ${1%%:*} in */*) ;; *) host=${1%%:*} ;; esac ;;
esac
[ -n "$host" ] || exit 0
host=$(printf '%s' "$host" | tr -d '[]')

configured=$(git config --get core.sshCommand || true)
command=${GIT_SSH_COMMAND-$configured}
# git runs $GIT_SSH only when neither command is set, and that program keeps its own.
[ -n "$command" ] || [ -z "${GIT_SSH-}" ] || exit 0
# OpenSSH keeps the first ServerAliveInterval it is given, so the interval is what `-G`
# reports for git's port; one named in a command's text is converted by `ssh -F /dev/null`.
# Review (pre-push), shown invalid: no pipefail. An ssh that fails prints no interval,
# which already refuses, and `sed` reads to the end, so no writer stops on SIGPIPE.
ask() {
  sh -c "$1 \"\$@\"" ssh ${2:+-F /dev/null -o "ServerAliveInterval=$2"} -G \
    ${port:+-p "$port"} -- "$host" </dev/null 2>/dev/null | sed -n 's/^serveraliveinterval //p'
}
first=${command%% *}
# git asks a command it does not know for `-G` and passes it OpenSSH options when that
# works (ssh.variant in git-config), so that answer decides; git never asks plink or putty.
case ${first##*/} in
  plink | putty | tortoiseplink) interval= ;;
  *) interval=$(ask "${command:-ssh}") ;;
esac
case ${first##*/} in
  '' | ssh) ;;
  *)
    # Review (#2506), shown invalid: plink, putty and a wrapper failing `-G` are judged by
    # their text and OpenSSH's config, so plink is refused when neither names an interval
    # and passed when one does, whatever its own keepalive. No dev host runs plink or putty
    # (mise.lock serves only linux-x64 and macos-arm64).
    [ -n "$interval" ] || interval=$(ask ssh "$(printf '%s\n' "$command" |
      grep -Eio "serveraliveinterval[[:space:]=]+[^[:space:]\"']+" |
      sed -n '1s/^[A-Za-z]*[[:space:]=]*//p')")
    ;;
esac
[ "${interval:-0}" -gt 0 ] && [ "$interval" -lt "$cutoff" ]
