#!/bin/bash
export LC_ALL=C

report() {
    printf 'AWSCC_FIREWALL %s %s\n' "$1" "$2"
}

check() {
    local name=$1 command=$2 output state=unknown
    shift 2
    if ! command -v "$command" >/dev/null; then
        report "$name" missing
        return
    fi
    if output=$(timeout 2 "$command" "$@" 2>/dev/null); then
        case "$name" in
            ufw) case "$output" in
                'Status: active'*) state=active ;;
                'Status: inactive'*) state=inactive ;;
            esac ;;
            firewalld) [[ "$output" != running ]] || state=active ;;
            nftables)
                state=empty
                if [[ "$output" == *'table '* ]]; then state=configured; fi ;;
            iptables|ip6tables)
                state=empty
                if grep -Eq '^(-A |\-P [^ ]+ (DROP|REJECT)$)' <<< "$output"; then state=configured; fi ;;
        esac
    elif [[ "$name" == firewalld && "$output" == 'not running' ]]; then
        state=inactive
    fi
    report "$name" "$state"
}

check ufw ufw status
check firewalld firewall-cmd --state
check nftables nft list tables
check iptables iptables -S
check ip6tables ip6tables -S
