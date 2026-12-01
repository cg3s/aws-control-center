#!/bin/bash
set -eu
umask 077
cd /var/lib/awscc
exec 9>boot.lock
flock -x 9
boot=$(cat /proc/sys/kernel/random/boot_id)
version=$(sha256sum every-boot.sh | cut -d ' ' -f1)
instance=$(cat /var/lib/cloud/data/instance-id)
dir="boots/$boot/$version"
if [[ $# -gt 0 ]]; then
    [[ $# == 3 && $1 == "$boot" && $2 == "$version" && $3 =~ ^[0-9a-f-]{36}$ ]]
    case "$(cat "$dir/status")" in failed|timeout) ;; *) exit 2 ;; esac
    dir="$dir/retries/$3"
fi
mkdir -p "$dir"
if [[ -e "$dir/status" ]]; then
    exit "$(cat "$dir/exit_code" 2>/dev/null || echo 1)"
fi
printf '%s\n' "$instance" > "$dir/instance_id"
date -u +%FT%TZ > "$dir/started_at"
echo running > "$dir/status"
if [[ -f instance-name ]]; then
    AWSCC_INSTANCE_NAME=$(cat instance-name)
    export AWSCC_INSTANCE_NAME
fi
set +e
timeout --kill-after=10s 600s bash every-boot.sh 9>&- 2>&1 | tail -c 8192 > "$dir/output"
code=${PIPESTATUS[0]}
set -e
printf '%s\n' "$code" > "$dir/exit_code"
date -u +%FT%TZ > "$dir/ended_at"
case "$code" in
    0) state=succeeded ;;
    124|137) state=timeout ;;
    *) state=failed ;;
esac
echo "$state" > "$dir/status.tmp"
mv "$dir/status.tmp" "$dir/status"
find boots -mindepth 1 -maxdepth 1 -type d -mtime +30 -exec rm -rf -- {} +
exit "$code"
