#!/bin/bash
set -eu
boot=$(cat /proc/sys/kernel/random/boot_id)
boot_time=$(awk '$1=="btime" {print $2}' /proc/stat)
printf 'AWSCC_GUEST_BOOT %s %s\n' "$boot" "$boot_time"
cloud-init status --wait --long || { echo AWSCC_INIT_FAILED; exit 1; }
if [[ ! -f /etc/systemd/system/awscc-boot.service ]]; then
    echo '仅首次初始化：cloud-init 已完成'
    exit 0
fi
cd /var/lib/awscc || { echo '读取开机记录需要 root 或 sudo 权限' >&2; exit 1; }
version=$(sha256sum every-boot.sh | cut -d ' ' -f1)
dir="boots/$boot/$version"
if [[ -n ${AWSCC_BOOT_ATTEMPT:-} ]]; then
    dir="$dir/retries/$AWSCC_BOOT_ATTEMPT"
fi
while IFS= read -r old; do
    [[ -f "$old/instance_id" && -f "$old/started_at" && -f "$old/status" ]] || continue
    old_boot=${old#boots/}
    old_boot=${old_boot%%/*}
    old_state=$(cat "$old/status")
    if [[ "$old_state" == running && "$old_boot" != "$boot" ]]; then old_state=interrupted; fi
    printf 'AWSCC_HISTORY %s %s %s %s %s %s %s\n' "$old_boot" "${old##*/}" "$(cat "$old/instance_id")" \
        "$(cat "$old/started_at")" "$(cat "$old/ended_at" 2>/dev/null || echo unknown)" "$old_state" "$(cat "$old/exit_code" 2>/dev/null || echo -1)"
done < <(find boots -mindepth 2 -maxdepth 2 -type d -printf '%T@ %p\n' 2>/dev/null |
    sort -nr | head -n 50 | cut -d ' ' -f2-)
echo "boot_id=$boot version=$version boot_time=$boot_time"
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
