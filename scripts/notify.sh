#!/bin/sh
set -eu

result=${MONITOR_SERVICE_RESULT:-}
invocation=${MONITOR_INVOCATION_ID:-}
case "$invocation" in
    *[!0-9a-f]*|'') echo "Invalid MONITOR_INVOCATION_ID" >&2; exit 1 ;;
esac
if [ "${#invocation}" -ne 32 ] || [ -z "$result" ]; then
    echo "Missing or invalid service monitoring metadata" >&2
    exit 1
fi

if ! journal=$(journalctl --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$invocation"); then
    echo "Could not read the monitored NAS Inventory journal" >&2
    if [ "$result" = success ]; then
        exit 1
    fi
    journal='Journal unavailable'
fi
if [ "$result" != success ]; then
    subject='NAS Inventory: ERROR'
elif printf '%s\n' "$journal" | grep -q '^WARNING'; then
    subject='NAS Inventory: WARNING'
else
    exit 0
fi

recipient=${NAS_INVENTORY_MAIL_TO:-}
case "$recipient" in
    -*|*[!a-zA-Z0-9@._+%-]*) echo "Invalid NAS_INVENTORY_MAIL_TO" >&2; exit 1 ;;
    ?*@?*) ;;
    *) echo "Missing or invalid NAS_INVENTORY_MAIL_TO" >&2; exit 1 ;;
esac

if ! printf 'To: %s\nSubject: %s\nMIME-Version: 1.0\nContent-Type: text/plain; charset=UTF-8\nContent-Transfer-Encoding: 8bit\n\nHost: %s\nResult: %s\nInvocation ID: %s\n\n%s\n' \
    "$recipient" "$subject" "$(hostname)" "$result" "$invocation" "$journal" |
    /usr/bin/msmtp -C /root/.msmtprc -- "$recipient"; then
    echo "Failed to send NAS Inventory notification" >&2
    exit 1
fi
