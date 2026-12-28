#!/usr/bin/env bash
set -euo pipefail

# Dedicated bridge network for rare HITL-approved network sandbox runs.
# Default sandbox execution ALWAYS uses `--network=none`.
NETWORK_NAME="monika-sandbox-net"
BRIDGE_IF="br-monika-sbx"
SUBNET_V4="10.200.99.0/24"

if ! docker network inspect "${NETWORK_NAME}" >/dev/null 2>&1; then
  docker network create \
    --driver bridge \
    --subnet "${SUBNET_V4}" \
    -o "com.docker.network.bridge.name=${BRIDGE_IF}" \
    "${NETWORK_NAME}"
  echo "[sandbox-net] Created Docker network ${NETWORK_NAME} (${BRIDGE_IF}, ${SUBNET_V4})"
else
  echo "[sandbox-net] Network ${NETWORK_NAME} already exists"
fi

ensure_rule_first() {
  local tool="$1"
  local chain="$2"
  shift 2
  while "${tool}" -C "${chain}" "$@" 2>/dev/null; do
    "${tool}" -D "${chain}" "$@"
  done
  "${tool}" -I "${chain}" 1 "$@"
}

# Insert at position 1 BEFORE ufw-docker (`-s 172.16.0.0/12 -j RETURN`) so sandbox
# containers can NEVER reach LAN (192.168.0.0/16), RFC1918, link-local IMDS, or loopback.
ensure_rule_first iptables DOCKER-USER \
  -i "${BRIDGE_IF}" \
  -d 192.168.0.0/16,10.0.0.0/8,172.16.0.0/12,169.254.0.0/16,127.0.0.0/8 \
  -j DROP

# Explicitly block all host ports (Home Assistant :8123, Monika :23333/23334, SSH, Docker) from sandbox bridge.
ensure_rule_first iptables INPUT \
  -i "${BRIDGE_IF}" \
  -j DROP

if command -v ip6tables >/dev/null 2>&1; then
  ensure_rule_first ip6tables DOCKER-USER \
    -i "${BRIDGE_IF}" \
    -d fc00::/7,fe80::/10,::1/128 \
    -j DROP
  ensure_rule_first ip6tables INPUT \
    -i "${BRIDGE_IF}" \
    -j DROP
fi

echo "[sandbox-net] Verified position-1 DOCKER-USER and INPUT DROP rules on ${BRIDGE_IF}"
