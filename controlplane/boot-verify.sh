#!/bin/bash
set -eu
cloud-init status --wait --long
if [[ ! -f /etc/systemd/system/awscc-boot.service ]]; then
    echo '仅首次初始化：cloud-init 已完成'
    exit 0
fi
cd /var/lib/awscc || { echo '读取开机记录需要 root 或 sudo 权限' >&2; exit 1; }
boot=$(cat /proc/sys/kernel/random/boot_id)
version=$(sha256sum every-boot.sh | cut -d ' ' -f1)
dir="boots/$boot/$version"
if [[ -n ${AWSCC_BOOT_ATTEMPT:-} ]]; then
    dir="$dir/retries/$AWSCC_BOOT_ATTEMPT"
fi
for old in boots/*/*; do
    [[ -f "$old/instance_id" && -f "$old/started_at" && -f "$old/status" ]] || continue
    old_boot=${old#boots/}
    old_boot=${old_boot%%/*}
    old_state=$(cat "$old/status")
    if [[ "$old_state" == running && "$old_boot" != "$boot" ]]; then old_state=interrupted; fi
    printf 'AWSCC_HISTORY %s %s %s %s %s %s %s\n' "$old_boot" "${old##*/}" "$(cat "$old/instance_id")" \
        "$(cat "$old/started_at")" "$(cat "$old/ended_at" 2>/dev/null || echo unknown)" "$old_state" "$(cat "$old/exit_code" 2>/dev/null || echo -1)"
done
echo "boot_id=$boot version=$version boot_time=$(awk '$1=="btime" {print $2}' /proc/stat)"
for ((i=0; i<130; i++)); do
    state=$(cat "$dir/status" 2>/dev/null || true)
    case "$state" in
        succeeded|failed|timeout)
            echo "status=$state instance_id=$(cat "$dir/instance_id")"
            echo "started_at=$(cat "$dir/started_at") ended_at=$(cat "$dir/ended_at") exit_code=$(cat "$dir/exit_code")"
            cat "$dir/output"
            exit "$(cat "$dir/exit_code")" ;;
    esac
    if systemctl is-failed --quiet awscc-boot.service; then
        echo 'systemd 服务失败，未获取完整执行记录' >&2
        exit 1
    fi
    sleep 5
done
echo '本次开机尚无完整记录' >&2
exit 124
