#!/bin/sh
# Exits 1 when a push to remote URL $1 runs over SSH with no keepalive, else 0 (#2496, #2516).
# The pre-push hook refuses on 1, and `make install-hooks` sets a keepalive or warns.
set -eu

# GitHub closed an idle SSH push after 361 s, measured 2026-11-21 (#2496).
cutoff=361
# Locking-wrapper stall (#2516, 2026-11-21): ssh -G took 0.008-0.010s, and the
# wrapper's lock held the probe for the whole connection.
probe_deadline=5
host=
port=
warn_only=0
case ${1-} in
  --control) warn_only=1; shift ;;
esac

# Decode %HH the way git decodes a URL host. A % without two hex digits stays.
percent_decode() {
  rest=$1
  decoded=
  while [ -n "$rest" ]; do
    case $rest in
      *%*)
        decoded=$decoded${rest%%\%*}
        rest=${rest#*%}
        pair=$(printf '%.2s' "$rest")
        case $pair in
          [0-9A-Fa-f][0-9A-Fa-f])
            decoded=$decoded$(printf '%b' "$(printf '\\%03o' "$((0x$pair))")")
            rest=${rest#??}
            ;;
          *) decoded=$decoded% ;;
        esac
        ;;
      *)
        decoded=$decoded$rest
        rest=
        ;;
    esac
  done
  printf '%s' "$decoded"
}

case ${1-} in
  ssh://* | git+ssh://* | ssh+git://*)
    host=${1#*://}
    host=${host%%/*}
    host=$(percent_decode "$host")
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
exec_one=
# git runs $GIT_SSH, one path and no shell words, only when neither command is set.
if [ -z "$command" ] && [ -n "${GIT_SSH-}" ]; then
  command=$GIT_SSH
  exec_one=1
fi
if [ -n "$exec_one" ]; then
  first=$command
else
  first=${command%% *}
fi
base=${first##*/}
# GIT_SSH_VARIANT overrides ssh.variant. An empty value is set, and git treats it as ssh.
if [ -n "${GIT_SSH_VARIANT+set}" ]; then
  variant=${GIT_SSH_VARIANT:-ssh}
else
  variant=$(git config --get ssh.variant || true)
fi

# Print the remote host's ssh -G output. --exec runs the next argument as one
# program path; an interval argument is read with -F /dev/null.
run_g() {
  program=$1
  named=${2-}
  if [ "$program" = --exec ]; then
    set -- "$2"
    named=${3-}
  else
    set -- sh -c "$program \"\$@\"" ssh
  fi
  if [ -n "$named" ]; then
    set -- "$@" -F /dev/null -o "ServerAliveInterval=$named"
  fi
  set -- "$@" -G
  if [ -n "$port" ]; then
    set -- "$@" -p "$port"
  fi
  set -- "$@" -- "$host"
  # The probe is its own process group so the deadline can kill and reap it.
  perl -MPOSIX -e '
use POSIX qw(setpgid);
my $deadline = shift @ARGV;
my $pid = fork();
die "fork: $!\n" unless defined $pid;
if ($pid == 0) {
    setpgid(0, 0);
    open STDIN, "<", "/dev/null";
    open STDERR, ">", "/dev/null";
    exec @ARGV or die "exec: $!\n";
}
setpgid($pid, $pid);
local $SIG{ALRM} = sub { kill "TERM", -$pid };
alarm $deadline;
waitpid($pid, 0);
alarm 0;
kill "KILL", -$pid;
waitpid($pid, 0);
' "$probe_deadline" "$@"
}

# Print ServerAliveInterval from that ssh -G output. Arguments are run_g's,
# including the optional interval and --exec for one program path.
# Review (pre-push), shown invalid: no pipefail. An ssh that fails prints no interval,
# which already refuses, and `sed` reads to the end, so no writer stops on SIGPIPE.
ask() {
  run_g "$@" | sed -n 's/^serveraliveinterval //p'
}

# Warn when ControlMaster is on and a ControlPath is set. A running master
# keeps the ServerAliveInterval it was started with (#2516).
warn_control() {
  case $variant in
    plink | putty | tortoiseplink) return 0 ;;
  esac
  case $base in
    plink | putty | tortoiseplink) return 0 ;;
  esac
  if [ -n "$exec_one" ]; then
    raw=$(run_g --exec "$command") || true
  else
    raw=$(run_g "${command:-ssh}") || true
  fi
  # sed reads the saved ssh -G text to the end. A here-doc would expand `$` in it.
  master=$(printf '%s\n' "$raw" | sed -n 's/^controlmaster //p' | sed -n '1p')
  cpath=$(printf '%s\n' "$raw" | sed -n 's/^controlpath //p' | sed -n '1p')
  case $master in
    "" | false | no) return 0 ;;
  esac
  case $cpath in
    "" | none) return 0 ;;
  esac
  echo "a running ControlMaster for $host keeps its own ServerAliveInterval; restart that master with ServerAliveInterval set" >&2
}

if [ "$warn_only" = 1 ]; then
  warn_control
  exit 0
fi

probe=1
case $variant in
  "" | auto)
    case $base in
      plink | putty | tortoiseplink) probe= ;;
    esac
    ;;
  simple | plink | putty | tortoiseplink) probe= ;;
esac
interval=
if [ -n "$probe" ]; then
  if [ -n "$exec_one" ]; then
    interval=$(ask --exec "$command") || true
  else
    interval=$(ask "${command:-ssh}") || true
  fi
fi
# Review (#2506), shown invalid: plink, putty and a wrapper failing `-G` are judged by
# their text and OpenSSH's config, so plink is refused when neither names an interval
# and passed when one does, whatever its own keepalive. No dev host runs plink or putty
# (mise.lock serves only linux-x64 and macos-arm64).
case ${probe:-0}:$base in
  1: | 1:ssh) ;;
  *)
    [ -n "$interval" ] || interval=$(ask ssh "$(printf '%s\n' "$command" |
      grep -Eio "serveraliveinterval[[:space:]=]+[^[:space:]\"']+" |
      sed -n '1s/^[A-Za-z]*[[:space:]=]*//p')") || true
    ;;
esac
[ "${interval:-0}" -gt 0 ] && [ "$interval" -lt "$cutoff" ]
