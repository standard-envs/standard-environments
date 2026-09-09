#!/bin/bash
# Linux integration check. All interfaces, NAT and firewall rules are confined
# to a fresh network namespace; the build host's Docker network is untouched.
set -euo pipefail
if [ "${GE_REGISTRY_TEST_NS:-}" != 1 ]; then
  exec sudo -n unshare --net env GE_REGISTRY_TEST_NS=1 bash "$0" "$@"
fi
[ "$(readlink /proc/self/ns/net)" != "$(readlink /proc/1/ns/net)" ]
bootstrap=${1:?pass the bootstrap.sh.tftpl to test}
pids=()
cleanup() { for pid in "${pids[@]}"; do kill "$pid" 2>/dev/null || true; done; wait || true; }
trap cleanup EXIT
ip link set lo up
iptables -N DOCKER-USER
iptables -A FORWARD -j DOCKER-USER
for pair in br-probe:0 docker0:1; do
  interface=${pair%:*}; subnet=${pair#*:}
  unshare --net sleep 60 &
  pid=$!; pids+=("$pid")
  for attempt in $(seq 1 100); do
    if [ "$(readlink /proc/$pid/ns/net)" != "$(readlink /proc/self/ns/net)" ]; then break; fi
    sleep 0.01
  done
  ip link add "$interface" type veth peer name peer0
  ip link set peer0 netns "$pid"
  ip addr add "10.232.$subnet.1/24" dev "$interface"
  ip link set "$interface" up
  nsenter -t "$pid" -n ip link set lo up
  nsenter -t "$pid" -n ip addr add "10.232.$subnet.2/24" dev peer0
  nsenter -t "$pid" -n ip link set peer0 up
  nsenter -t "$pid" -n ip route add default via "10.232.$subnet.1"
done
# ECS redirects the link-local credential endpoint to a local listener before
# the filter table's DOCKER-USER hook. Reproduce that packet path here.
iptables -t nat -A PREROUTING -d 169.254.170.2 -p tcp --dport 80 -j DNAT --to-destination 10.232.0.1:51679
python3 -m http.server 51679 --bind 0.0.0.0 >/dev/null 2>&1 &
pids+=("$!")
probe() { nsenter -t "$1" -n python3 -c 'import socket,sys; socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=1).close()' "$2" "$3" >/dev/null 2>&1; }
for attempt in $(seq 1 100); do probe "${pids[0]}" 10.232.0.1 51679 && break; sleep 0.01; done
probe "${pids[0]}" 169.254.170.2 80
# Execute the production rule verbatim, excluding non-firewall host setup.
eval "$(sed -n '/^iptables /,/^# Retirement/p' "$bootstrap" | sed '$d')"
if probe "${pids[0]}" 169.254.170.2 80; then
  echo 'FAIL: task bridge can reach the redirected ECS credential endpoint' >&2
  exit 1
fi
probe "${pids[1]}" 169.254.170.2 80
printf '%s\n' 'PASS: task bridge blocked before DNAT; trusted runner bridge still reaches ECS credentials'
