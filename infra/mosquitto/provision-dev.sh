#!/usr/bin/env bash
# Provision the development-only Mosquitto password file (C-W02-01).
#
# The output file infra/mosquitto/passwd is git-ignored and never
# committed. This script is the single reproducible provisioning step:
# it uses the repository-pinned Mosquitto image's own `mosquitto_passwd`
# utility, so hashes are always compatible with the deployed broker.
#
# Usage:
#   MOSQUITTO_DEVICE_PASSWORD=... MOSQUITTO_BACKEND_PASSWORD=... \
#     infra/mosquitto/provision-dev.sh
#
# Read unique per-checkout passwords from the process environment.
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE="${MOSQUITTO_IMAGE:-eclipse-mosquitto:2.1.2-alpine}"
DEVICE_USER="${MOSQUITTO_DEVICE_USER:-device-coldguard-001}"
BACKEND_USER="${MOSQUITTO_BACKEND_USER:-backend-ingest}"
COMMAND_USER=backend-command
export MOSQUITTO_DEVICE_PASSWORD="${MOSQUITTO_DEVICE_PASSWORD:?Set MOSQUITTO_DEVICE_PASSWORD}"
export MOSQUITTO_BACKEND_PASSWORD="${MOSQUITTO_BACKEND_PASSWORD:?Set MOSQUITTO_BACKEND_PASSWORD}"
export MOSQUITTO_COMMAND_PASSWORD="${MOSQUITTO_COMMAND_PASSWORD:?Set MOSQUITTO_COMMAND_PASSWORD}"
OUT="${DIR}/passwd"
MOUNT_DIR="${DIR}"
if command -v cygpath >/dev/null 2>&1; then
  MOUNT_DIR="$(cygpath -m "${DIR}")"
  export MSYS_NO_PATHCONV=1
fi

if [[ "${DEVICE_USER}" != device-coldguard-001 || "${BACKEND_USER}" != backend-ingest ]]; then
  echo "MQTT usernames must match the principals in acl.conf" >&2
  exit 1
fi
if [[ "${MOSQUITTO_DEVICE_PASSWORD}" == "${MOSQUITTO_BACKEND_PASSWORD}" ||
      "${MOSQUITTO_DEVICE_PASSWORD}" == "${MOSQUITTO_COMMAND_PASSWORD}" ||
      "${MOSQUITTO_BACKEND_PASSWORD}" == "${MOSQUITTO_COMMAND_PASSWORD}" ]]; then
  echo "MQTT principals require distinct passwords" >&2
  exit 1
fi

rm -f "${OUT}.tmp"
# Run as the invoking user so the output stays user-owned
# (re-provisionable and removable without root).
docker run --rm --user "$(id -u):$(id -g)" \
  -e MOSQUITTO_DEVICE_USER="${DEVICE_USER}" \
  -e MOSQUITTO_BACKEND_USER="${BACKEND_USER}" \
  -e MOSQUITTO_COMMAND_USER="${COMMAND_USER}" \
  -e MOSQUITTO_DEVICE_PASSWORD -e MOSQUITTO_BACKEND_PASSWORD -e MOSQUITTO_COMMAND_PASSWORD \
  -v "${MOUNT_DIR}:/out:z" \
  "${IMAGE}" sh -c \
  'mosquitto_passwd -c -b /out/passwd.tmp "$MOSQUITTO_DEVICE_USER" "$MOSQUITTO_DEVICE_PASSWORD" \
   && mosquitto_passwd -b /out/passwd.tmp "$MOSQUITTO_BACKEND_USER" "$MOSQUITTO_BACKEND_PASSWORD" \
   && mosquitto_passwd -b /out/passwd.tmp "$MOSQUITTO_COMMAND_USER" "$MOSQUITTO_COMMAND_PASSWORD"'
mv "${OUT}.tmp" "${OUT}"
# Protect the host copy. The broker entrypoint installs its own private copy.
chmod 600 "${OUT}"
echo "provision-dev.sh: wrote ${OUT} (salted hashes, git-ignored)"
