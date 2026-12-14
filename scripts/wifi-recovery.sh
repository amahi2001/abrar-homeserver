interface=wlp6s0
failures_file="$RUNTIME_DIRECTORY/failures"

radio=$(nmcli --wait 5 radio wifi)
if [[ "$radio" != enabled ]]; then
    echo 0 > "$failures_file"
    exit 0
fi

state=$(nmcli --wait 5 -g GENERAL.STATE device show "$interface")
if [[ "$state" == '100 '* ]]; then
    gateway=$(nmcli --wait 5 -g IP4.GATEWAY device show "$interface")
    if [[ -n "$gateway" ]] && arping -q -f -w 3 -I "$interface" "$gateway"; then
        echo 0 > "$failures_file"
        exit 0
    fi
fi

failures=0
if [[ -r "$failures_file" ]]; then
    read -r failures < "$failures_file"
fi
failures=$((failures + 1))
echo "$failures" > "$failures_file"
if (( failures < 3 )); then
    exit 0
fi

# Allow roughly ten minutes before the next attempt if the gateway stays down.
echo -4 > "$failures_file"
echo "Wi-Fi gateway unreachable for three consecutive checks. Reconnecting $interface."
profile=$(nmcli --wait 5 -g GENERAL.CON-UUID device show "$interface")
# device down suppresses autoconnect until it is enabled again.
trap 'nmcli --wait 5 device set "$interface" autoconnect yes' EXIT
if [[ -n "$profile" && "$profile" != -- ]]; then
    nmcli --wait 8 device down "$interface"
    nmcli --wait 30 connection up uuid "$profile" ifname "$interface"
else
    nmcli --wait 30 device up "$interface"
fi
