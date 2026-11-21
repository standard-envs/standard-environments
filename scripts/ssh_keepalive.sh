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
# OpenSSH keeps the first ServerAliveInterval it is given, so an ssh command is judged by
# its `-G` answer for git's port alone; a wrapper by the first it names, else plain ssh.
case ${command:-ssh} in
  ssh | ssh\ * | */ssh | */ssh\ *) ask=${command:-ssh} text= ;;
  *) ask=ssh text=$command ;;
esac
interval=
if [ -n "$text" ]; then
  interval=$(printf '%s\n' "$text" | grep -Eio 'serveraliveinterval[[:space:]=]+[0-9]+' |
    sed -n '1s/^[^0-9]*//p')
fi
# Review (pre-push), shown invalid: no pipefail. An ssh that fails prints no interval,
# which already refuses, and `sed` reads to the end, so no writer stops on SIGPIPE.
if [ -z "$interval" ]; then
  interval=$(sh -c "$ask \"\$@\"" ssh -G ${port:+-p "$port"} -- "$host" 2>/dev/null |
    sed -n 's/^serveraliveinterval //p')
fi
[ "${interval:-0}" -gt 0 ] && [ "$interval" -lt "$cutoff" ]
