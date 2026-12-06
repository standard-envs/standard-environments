#!/bin/sh
# Exits 1 when a push to remote URL $1 runs over SSH with no keepalive, else 0 (#2496, #2516).
# The pre-push hook refuses on 1, and `make install-hooks` sets a keepalive or warns.
set -eu

# GitHub closed an idle SSH push after 361 s, measured 2026-11-21 (#2496).
cutoff=361
# Locking-wrapper stall (#2516, 2026-11-21): ssh -G took 0.008-0.010s, and a
# wrapper's lock held the probe; TERM at this deadline, then KILL 1s later.
# Tests scale the clock; production keeps 5 s to TERM and 1 s to KILL.
probe_deadline=${GE_SSH_PROBE_DEADLINE:-5}
probe_grace=${GE_SSH_PROBE_GRACE:-1}
# A bad override must not remove the deadline: only positive numbers are read.
positive() { awk -v v="$1" 'BEGIN { exit !(v ~ /^[0-9]+(\.[0-9]+)?$/ && v + 0 > 0) }'; }
positive "$probe_deadline" || probe_deadline=5
positive "$probe_grace" || probe_grace=1
host=
port=
warn_only=0
case ${1-} in
  --control) warn_only=1; shift ;;
esac

# Decode %HH the way git decodes a URL host. A % without two hex digits stays,
# and so does %00, which git leaves in the host.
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
            if [ "$pair" = 00 ]; then
              decoded=$decoded%$pair
            else
              # A trailing x keeps a decoded newline, which $(...) would strip.
              byte=$(printf '%b' "$(printf '\\%03o' "$((0x$pair))")x")
              decoded=$decoded${byte%x}
            fi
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
    # Decode before the path split: git treats %2F as the slash that ends the host.
    # A trailing x keeps a newline at the end of the decode, which $(...) strips.
    host=$(percent_decode "$host"; printf x)
    host=${host%x}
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
# The same sentinel keeps a newline the path split left at the end of the host.
host=$(printf '%s' "$host" | tr -d '[]'; printf x)
host=${host%x}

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
# Review (pre-push), shown invalid: git matches these names only in lowercase.
# GIT_SSH_VARIANT=Simple is not simple: git sends OpenSSH's -o SendEnv and no
# -G (measured 2026-11-21). Lowercasing it would skip a probe that ssh still
# answers. PLINK and Auto are unknown values of that same kind, not plink or auto.
if [ -n "${GIT_SSH_VARIANT+set}" ]; then
  variant=${GIT_SSH_VARIANT:-ssh}
else
  variant=$(git config --get ssh.variant || true)
fi

# The deadline is a perl process. A missing perl is its own error, not "no keepalive".
require_perl() {
  command -v perl >/dev/null 2>&1 || {
    echo "ssh_keepalive: perl is not on PATH, so the probe cannot be bounded" >&2
    exit 2
  }
}

# Print the remote host's ssh -G output. --exec runs the next argument as one
# program path; an interval argument is read with -F /dev/null.
run_g() {
  program=$1
  if [ "$program" = --exec ]; then
    named=${3-}
    set -- "$2"
  else
    named=${2-}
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
  # The probe is its own process group. TERM at the deadline, then KILL, so a
  # program that ignores TERM cannot hold the push (#2516).
  perl -MPOSIX -MTime::HiRes=alarm -e '
use POSIX qw(setpgid sigprocmask SIG_BLOCK SIG_UNBLOCK);
use Errno qw(EINTR);
my $deadline = shift @ARGV;
my $grace = shift @ARGV;
my $pid;
# Ctrl-C signals this group, not the probe group. Kill that group before exiting.
my $stop = sub {
    my ($sig) = @_;
    # An empty group is not signalled: its id can be reused.
    if ($pid && kill(0, -$pid)) {
        kill "TERM", -$pid;
        kill "KILL", -$pid;
        waitpid($pid, 0);
    }
    exit($sig eq "INT" ? 130 : 143);
};
local $SIG{INT} = $stop;
local $SIG{TERM} = $stop;
local $SIG{HUP} = $stop;
my $blocked = POSIX::SigSet->new(&POSIX::SIGINT, &POSIX::SIGTERM, &POSIX::SIGHUP);
sigprocmask(SIG_BLOCK, $blocked) or die "sigprocmask: $!\n";
$pid = fork();
die "fork: $!\n" unless defined $pid;
if ($pid == 0) {
    $SIG{INT} = "DEFAULT";
    $SIG{TERM} = "DEFAULT";
    $SIG{HUP} = "DEFAULT";
    sigprocmask(SIG_UNBLOCK, $blocked) or die "sigprocmask: $!\n";
    setpgid(0, 0);
    open STDIN, "<", "/dev/null";
    open STDERR, ">", "/dev/null";
    exec @ARGV or die "exec: $!\n";
}
setpgid($pid, $pid);
# Review (PR 2615), shown invalid: these stay blocked until the pid is stored
# and the group is set, so this handler cannot run with an empty pid.
sigprocmask(SIG_UNBLOCK, $blocked) or die "sigprocmask: $!\n";
my $phase = 0;
local $SIG{ALRM} = sub {
    if ($phase == 0) {
        $phase = 1;
        kill "TERM", -$pid;
        alarm $grace;
    } else {
        $phase = 2;
        kill "KILL", -$pid;
    }
};
alarm $deadline;
while (waitpid($pid, 0) < 0) {
    last unless $! == EINTR;
}
# The leader can exit before TERM, or on it, while a grandchild holds the
# pipe. An empty group is not signalled: its id can be reused.
if ($phase > 0 || kill(0, -$pid)) {
    while ($phase < 2) {
        sleep 2;
    }
}
alarm 0;
' "$probe_deadline" "$probe_grace" "$@"
}

# Print ServerAliveInterval from ssh -G. A signal exit is above 128.
# take leaves this script; any other failure is an empty interval and refuses.
ask() {
  code=0
  raw=$(run_g "$@") || code=$?
  if [ "$code" -gt 128 ]; then
    exit "$code"
  fi
  printf '%s\n' "$raw" | sed -n 's/^serveraliveinterval //p'
}

take() {
  code=0
  interval=$(ask "$@") || code=$?
  [ "$code" -le 128 ] || exit "$code"
}

# Warn when ControlMaster is on and a ControlPath is set. A running master
# keeps the ServerAliveInterval it was started with (#2516).
warn_control() {
  # The warning reads ssh -G, so a variant the keepalive check does not probe is not asked.
  [ -n "$probe" ] || return 0
  require_perl
  code=0
  if [ -n "$exec_one" ]; then
    raw=$(run_g --exec "$command") || code=$?
  else
    raw=$(run_g "${command:-ssh}") || code=$?
  fi
  [ "$code" -le 128 ] || exit "$code"
  # sed reads the saved ssh -G text to the end. A here-doc would expand `$` in it.
  master=$(printf '%s\n' "$raw" | sed -n 's/^controlmaster //p' | sed -n '1p')
  cpath=$(printf '%s\n' "$raw" | sed -n 's/^controlpath //p' | sed -n '1p')
  case $master in
    "" | false | no) return 0 ;;
  esac
  case $cpath in
    "" | none) return 0 ;;
  esac
  # Review (pre-push), shown invalid: "running" is the master this config would
  # keep, which is what ssh -G can show. `ssh -O check` would talk to a master
  # and can stall the way the deadline exists to stop, and the warning stays the
  # controlmaster and controlpath tokens.
  echo "a running ControlMaster for $host keeps its own ServerAliveInterval; restart that master with ServerAliveInterval set" >&2
}

probe=1
case $variant in
  "" | auto)
    case $base in
      plink | putty | tortoiseplink) probe= ;;
    esac
    ;;
  # Review (PR 2580), shown invalid: simple is not probed. git's simple variant
  # does not use -G, and a simple ssh may not answer it. The ControlMaster
  # warning asks only when the probe would run. A keepalive that lives only in
  # a -F file is not seen; an interval written in the command still is.
  simple | plink | putty | tortoiseplink) probe= ;;
esac
if [ "$warn_only" = 1 ]; then
  warn_control
  exit 0
fi

interval=
if [ -n "$probe" ]; then
  require_perl
  if [ -n "$exec_one" ]; then
    take --exec "$command"
  else
    take "${command:-ssh}"
  fi
fi
# Review (#2506), shown invalid: plink, putty and a wrapper failing `-G` are judged by
# their text and OpenSSH's config, so plink is refused when neither names an interval
# and passed when one does, whatever its own keepalive. No dev host runs plink or putty
# (mise.lock serves only linux-x64 and macos-arm64).
# Review (pre-push), shown invalid: a deadline kill of probed ssh stays empty.
# The runbook keeps that answer so a slow ssh -G is not replaced by -F /dev/null,
# which would drop the config the probe was reading. A named interval reaches the
# gate when the command is not judged as ssh.
# The first ServerAliveInterval written in the command, or empty.
command_interval() {
  printf '%s\n' "$command" |
    grep -Eio "serveraliveinterval[[:space:]=]+[^[:space:]\"']+" |
    sed -n '1s/^[A-Za-z]*[[:space:]=]*//p'
}

# An explicit simple command is not probed. Only an interval written in it
# counts. No command set is the default ssh, and that config still counts.
take_named() {
  named=$(command_interval)
  if [ -n "$named" ]; then
    require_perl
    take ssh "$named"
  fi
}

case ${probe:-0}:$base in
  1: | 1:ssh) ;;
  0:ssh) take_named ;;
  *)
    if [ "$variant" = simple ] && [ -n "$command" ]; then
      take_named
    else
      [ -n "$interval" ] || {
        require_perl
        take ssh "$(command_interval)"
      }
    fi
    ;;
esac
[ "${interval:-0}" -gt 0 ] && [ "$interval" -lt "$cutoff" ]
