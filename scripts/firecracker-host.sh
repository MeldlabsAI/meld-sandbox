#!/usr/bin/env bash
set -euo pipefail
# Run inside the privileged runner container/host network namespace.
[[ -c /dev/kvm ]] || { echo '/dev/kvm is unavailable' >&2; exit 1; }
[[ -c /dev/net/tun ]] || { echo '/dev/net/tun is unavailable' >&2; exit 1; }
root=${MELD_SANDBOX_CGROUP_ROOT:-/sys/fs/cgroup/meld-sandbox}
mkdir -p "$root"
# Enable controllers both for the runner root and its per-sandbox children.
parent=$(dirname "$root")
echo '+cpu +memory +pids' > "$parent/cgroup.subtree_control" 2>/dev/null || true
echo '+cpu +memory +pids' > "$root/cgroup.subtree_control" 2>/dev/null || true
sysctl -w net.ipv4.ip_forward=1 >/dev/null
if command -v iptables >/dev/null; then
  iptables -t nat -C POSTROUTING -s 172.30.0.0/16 -j MASQUERADE 2>/dev/null || \
    iptables -t nat -A POSTROUTING -s 172.30.0.0/16 -j MASQUERADE
  iptables -C FORWARD -s 172.30.0.0/16 -j ACCEPT 2>/dev/null || iptables -A FORWARD -s 172.30.0.0/16 -j ACCEPT
  iptables -C FORWARD -d 172.30.0.0/16 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT 2>/dev/null || \
    iptables -A FORWARD -d 172.30.0.0/16 -m conntrack --ctstate ESTABLISHED,RELATED -j ACCEPT
fi
exec "$@"
