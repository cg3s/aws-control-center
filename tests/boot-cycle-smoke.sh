#!/bin/bash
# Run the deployed Linux runner with isolated state and synthetic kernel boot IDs.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
cd "$work"
mkdir state
printf 'i-0123456789abcdef0\n' > instance
printf 'web-01\n' > state/instance-name
printf '%s\n' 'test "$AWSCC_INSTANCE_NAME" = web-01' 'cat ../boot >> launches' 'test ! -e fail || exit 42' > state/every-boot.sh
sed -e "s@/var/lib/awscc@$work/state@g" -e "s@/proc/sys/kernel/random/boot_id@$work/boot@g" \
    -e "s@/var/lib/cloud/data/instance-id@$work/instance@g" "$root/controlplane/boot-runner.sh" > runner
mkdir bin
printf '%s\n' '#!/bin/bash' 'test ! -e ../init-failed' > bin/cloud-init
chmod +x bin/cloud-init
touch unit
sed -e "s@/var/lib/awscc@$work/state@g" -e "s@/proc/sys/kernel/random/boot_id@$work/boot@g" \
    -e "s@/etc/systemd/system/awscc-boot.service@$work/unit@g" "$root/controlplane/boot-verify.sh" > verify
export PATH="$work/bin:$PATH"
verify_boot() {
    (cd "$work/state" && bash ../verify)
}
for i in 1 2 3; do
    printf '11111111-2222-3333-4444-%012d\n' "$i" > boot
    bash runner &
    first=$!
    bash runner
    wait "$first"
done
test "$(wc -l < state/launches)" -eq 3
test "$(sort -u state/launches | wc -l)" -eq 3
output=$(verify_boot)
[[ "$output" == *"AWSCC_GUEST_BOOT $(cat boot) "* ]]
test "$(printf '%s\n' "$output" | sed -n '/^AWSCC_HISTORY /p' | wc -l)" -eq 3
[[ "$output" == *'status=succeeded instance_id=i-0123456789abcdef0'* ]]
touch init-failed
code=0
output=$(verify_boot) || code=$?
test "$code" -eq 1
[[ "$output" == *AWSCC_INIT_FAILED ]]
rm init-failed
printf '11111111-2222-3333-4444-000000000004\n' > boot
touch state/fail
code=0
bash runner || code=$?
test "$code" -eq 42
version=$(sha256sum state/every-boot.sh | cut -d ' ' -f1)
dir=state/boots/$(cat boot)/$version
test "$(cat "$dir/status")" = failed
code=0
output=$(verify_boot) || code=$?
test "$code" -eq 42
[[ "$output" == *'status=failed instance_id=i-0123456789abcdef0'* ]]
rm state/fail
attempt=44444444-2222-3333-4444-000000000001
bash runner "$(cat boot)" "$version" "$attempt"
bash runner "$(cat boot)" "$version" "$attempt"
test "$(cat "$dir/retries/$attempt/status")" = succeeded
test "$(wc -l < state/launches)" -eq 5
printf 'sleep 15\n' > state/every-boot.sh
sed 's/600s bash/1s bash/' runner > short-runner
code=0
bash short-runner || code=$?
test "$code" -eq 124
version=$(sha256sum state/every-boot.sh | cut -d ' ' -f1)
test "$(cat "state/boots/$(cat boot)/$version/status")" = timeout
echo 'Passed: three boots, verified history, cloud-init failure, concurrent triggers, exit 42, explicit retry, replay and timeout.'
