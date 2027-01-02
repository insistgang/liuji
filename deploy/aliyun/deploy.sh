#!/bin/bash
# Deploy CET-6 cloud scripts and systemd units to Aliyun without secrets or history.
set -euo pipefail
cd "$(dirname "$0")/../.."
if ! [[ $# == 1 && $1 =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]]; then
  echo 'usage: deploy/aliyun/deploy.sh SSH_HOST' >&2
  exit 2
fi
export COPYFILE_DISABLE=1
tar --no-xattrs -czf - \
  backend/scripts/cet6_acceptance.py \
  backend/scripts/cet6_cloud.py \
  backend/scripts/cet6_daily_run.py \
  backend/scripts/cet6_github.py \
  backend/scripts/cet6_indices.py \
  backend/scripts/cet6_lesson.py \
  backend/scripts/cet6_providers.py \
  backend/scripts/export_frontend_daily_words.py \
  backend/scripts/generate_daily_images.py \
  deploy/aliyun/cet6-daily.service \
  deploy/aliyun/cet6-daily.timer |
ssh -T -o StrictHostKeyChecking=yes -o BatchMode=yes -o ConnectTimeout=12 "$1" '
  set -euo pipefail
  base=/opt/cet6-cloud
  install -d -m 0755 "$base/releases"
  release=$(mktemp -d "$base/releases/$(date +%Y%m%d-%H%M%S)-XXXXXX")
  cd "$release"
  tar --no-same-owner -xzf -
  chmod -R a+rX "$release"
  ln -s "$release" "$base/.current.$$"
  mv -Tf "$base/.current.$$" "$base/current"
  install -m 0644 "$release/deploy/aliyun/cet6-daily.service" /etc/systemd/system/cet6-daily.service
  install -m 0644 "$release/deploy/aliyun/cet6-daily.timer" /etc/systemd/system/cet6-daily.timer
  systemctl daemon-reload
  systemctl enable --now cet6-daily.timer
  printf "Deployed %s\n" "$release"
'
