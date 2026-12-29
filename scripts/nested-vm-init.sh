#!/bin/busybox sh
# PID 1 on the synthetic raw root. A failed check exits without a proof.
set -eu
/bin/busybox mount -t sysfs sysfs /sys
set -- "$1" /sys/class/net/*
[ "$#" -eq 2 ] && [ "$2" = /sys/class/net/lo ] || exit 1
/bin/busybox ip link set lo up
/bin/busybox ip addr add 127.0.0.1/8 dev lo
/bin/busybox ip route get 127.0.0.1
for address in 169.254.169.254 10.0.2.2 1.1.1.1; do
    if /bin/busybox ip route get "$address"; then exit 1; fi
done
echo "$1" > /trial
[ "$(/bin/busybox cat /trial)" = "$1" ]
echo "isolation.txt $1 loopback-only overlay-ok"
/bin/busybox poweroff -f
