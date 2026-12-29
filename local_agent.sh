#!/bin/sh
# Writable OTA-updatable Home Assistant / Frigate agent (/config/local_agent.sh)
# Supervised by immutable /system/bin/ajcloud (which enforces 600s hard deadline & final poweroff).
export PATH=/common/bin:/system/bin:/bin:/sbin:/usr/bin:/usr/sbin
export LD_LIBRARY_PATH=/common/lib:/system/lib:/usr/lib

AGENT_VER="2.0.4"
CONF="/config/local.conf"
WIFI_CONF="/config/wifi.conf"
FALLBACK_WIFI="/system/etc/wifi.conf"
AGENT="/config/local_agent.sh"
GOOD="/config/local_agent.good.sh"
HEALTHY="/tmp/s2_agent_ok"
PWM="/sys/class/pwm/pwmchip0/pwm3"
SLOCK="/tmp/s2_siren.lock"
SFAIL="/tmp/s2_siren_fail"

log() { echo "[s2-agent] $*" > /dev/console 2>&1; }
is_uint() { case "$1" in ''|*[!0-9]*) return 1 ;; esac; }

now_sec() {
    read -r _up _rest < /proc/uptime || { echo 0; return; }
    printf '%s\n' "${_up%%.*}"
}

read_kv() {
    _file="$1"; _key="$2"
    [ -f "$_file" ] || return 1
    while IFS='=' read -r _k _v; do
        [ "$_k" = "$_key" ] && { printf '%s\n' "$_v"; return 0; }
    done < "$_file"
    return 1
}

get_mac() { cat /sys/class/net/wlan0/address 2>/dev/null; }
sum() { md5sum "$1" 2>/dev/null | cut -d' ' -f1; }

LIGHT_CUR=""
SIREN_LAST=""
CLOCK_SET=0
KEEPALIVE_ARMED=0
APPLIED_REV=0
APPLIED_PIR_RANGE=""
APPLIED_KBPS=""
APPLIED_MINQP=""
APPLIED_TZ=""

ensure_bin() {
    _dst="$1"; _name="$2"
    [ -x "$_dst" ] && return 0
    _want="$(curl -fsS --connect-timeout 3 --max-time 6 "${BRIDGE_URL}/s2/${_name}.md5" 2>/dev/null | cut -d' ' -f1)"
    if [ -n "$_want" ] && curl -fsS --connect-timeout 3 --max-time 10 "${BRIDGE_URL}/s2/${_name}" -o "/tmp/${_name}.new" 2>/dev/null; then
        if [ "$(sum "/tmp/${_name}.new")" = "$_want" ]; then
            cp "/tmp/${_name}.new" "${_dst}.new" && chmod 755 "${_dst}.new" && sync && mv -f "${_dst}.new" "$_dst" && sync
        fi
    fi
    rm -f "/tmp/${_name}.new" "${_dst}.new"
    [ -x "$_dst" ]
}

arm_keepalive() {
    [ "$KEEPALIVE_ARMED" = "1" ] && return 0
    if ensure_bin /config/s2_keepalive s2_keepalive; then
        /config/s2_keepalive 192.168.1.100 12911 s2 >/dev/null 2>&1 && KEEPALIVE_ARMED=1
    fi
}

apply_video_tune() {
    _kbps="$1"; _minqp="$2"
    [ -z "$_kbps" ] && [ -z "$_minqp" ] && return 0
    [ "$_kbps" = "$APPLIED_KBPS" ] && [ "$_minqp" = "$APPLIED_MINQP" ] && return 0
    ensure_bin /config/s2_tune s2_tune || return 1
    _ok=0
    if is_uint "$_kbps" && [ "$_kbps" != "$APPLIED_KBPS" ]; then
        if /config/s2_tune kbps "$_kbps" >/dev/null 2>&1; then APPLIED_KBPS="$_kbps"; else _ok=1; fi
    fi
    if is_uint "$_minqp" && [ "$_minqp" != "$APPLIED_MINQP" ]; then
        if /config/s2_tune minqp "$_minqp" >/dev/null 2>&1; then APPLIED_MINQP="$_minqp"; else _ok=1; fi
    fi
    return "$_ok"
}

set_clock() {
    _utc="$1"; _ep="$2"; _tz="${3:-MST7}"
    if [ -n "$_tz" ] && [ "$_tz" != "$APPLIED_TZ" ]; then
        printf '%s\n' "$_tz" > /tmp/TZ 2>/dev/null && APPLIED_TZ="$_tz"
    fi
    [ "$CLOCK_SET" = "1" ] && return 0
    if [ -n "$_utc" ] && date -u -s "$_utc" >/dev/null 2>&1; then
        CLOCK_SET=1; return 0
    fi
    if is_uint "$_ep" && date -u -s "@$_ep" >/dev/null 2>&1; then
        CLOCK_SET=1; return 0
    fi
}

set_light() {
    is_uint "$1" || return 0
    _p="$1"; [ "$_p" -gt 100 ] && _p=100
    [ "$_p" = "$LIGHT_CUR" ] && return 0
    if [ "$_p" -eq 0 ]; then
        echo 0 > "$PWM/duty_cycle" 2>/dev/null && echo 0 > "$PWM/enable" 2>/dev/null && LIGHT_CUR=0
    else
        echo 100000 > "$PWM/period" 2>/dev/null
        echo $((_p * 1000)) > "$PWM/duty_cycle" 2>/dev/null && echo 1 > "$PWM/enable" 2>/dev/null && LIGHT_CUR="$_p"
    fi
}

siren_off() {
    _n=0
    while [ "$_n" -lt 20 ]; do
        /system/bin/s2_ipc siren_control '{"toggle":"off"}' >/dev/null 2>&1 && return 0
        usleep 250000
        _n=$((_n + 1))
    done
    return 1
}

siren_on() {
    [ -n "$1" ] && [ "$1" != "$SIREN_LAST" ] || return 0
    case "$2" in [1-9]|10) _s="$2" ;; *) return 0 ;; esac
    mkdir "$SLOCK" 2>/dev/null || return 0
    (
        trap - EXIT; trap '' TERM INT HUP
        sleep "$_s"
        siren_off || : > "$SFAIL"
        sleep 1
        siren_off || : > "$SFAIL"
        rmdir "$SLOCK" 2>/dev/null
    ) &
    if /system/bin/s2_ipc siren_control '{"toggle":"on"}' >/dev/null 2>&1; then
        SIREN_LAST="$1"
    fi
}

cleanup() {
    siren_off
    set_light 0
}
trap cleanup EXIT
trap 'exit 0' TERM INT
siren_off

START_SEC="$(now_sec)"
WAKE_ID="$(cat /proc/sys/kernel/random/uuid 2>/dev/null | cut -d- -f1)"
[ -n "$WAKE_ID" ] || WAKE_ID="w${START_SEC}_$$"
BRIDGE_URL="$(read_kv "$CONF" BRIDGE_URL || echo "http://192.168.1.100:8765")"
SELF_MD5="$(sum "$AGENT")"
MAC="$(get_mac)"

read_battery() {
    BAT_RAW="$(/system/bin/mcu_test --get_battery_status 2>/dev/null | grep 'battery:')"
    for tok in $BAT_RAW; do
        case "$tok" in
            voltage=*)       BAT_MV="${tok#voltage=}" ;;
            capacity=*)      BAT_PCT="${tok#capacity=}" ;;
            charge_status=*) BAT_CHG="${tok#charge_status=}" ;;
        esac
    done
}

BAT_MV=""; BAT_PCT=""; BAT_CHG=""
read_battery
LAST_BAT_SEC="$START_SEC"

AWAKE_SEC=30
MAX_AGENT_SEC=540
STAY_AWAKE=0
SLEEP_NOW=0
OTA_DONE=0
FAIL_STREAK=0

sync_once() {
    _now="$(now_sec)"
    if [ $((_now - LAST_BAT_SEC)) -ge 30 ]; then
        read_battery
        LAST_BAT_SEC="$_now"
    fi

    RESP="/tmp/s2_sync_$$.env"
    rm -f "$RESP"
    _url="${BRIDGE_URL}/s2/sync?mac=${MAC}&wake=${WAKE_ID}&ver=${AGENT_VER}&md5=${SELF_MD5}&mv=${BAT_MV}&pct=${BAT_PCT}&chg=${BAT_CHG}&rev=${APPLIED_REV}&light=${LIGHT_CUR:-0}&siren_ack=${SIREN_LAST:-0}"
    if ! curl -fsS --connect-timeout 3 --max-time 6 "$_url" -o "$RESP" 2>/dev/null; then
        rm -f "$RESP"
        FAIL_STREAK=$((FAIL_STREAK + 1))
        [ "$FAIL_STREAK" -ge 3 ] && STAY_AWAKE=0
        return 1
    fi

    if ! grep -q '^PROTO=2$' "$RESP" || ! grep -q '^END=1$' "$RESP"; then
        rm -f "$RESP"
        FAIL_STREAK=$((FAIL_STREAK + 1))
        return 1
    fi

    FAIL_STREAK=0
    _utc=""; _ep=""; _rev=""; _light=""; _siren_id=""; _siren_sec=""
    _pir_range=""; _v_kbps=""; _v_minqp=""; _tz_str=""; _ota_url=""; _ota_md5=""

    while IFS='=' read -r k v; do
        case "$k" in
            UTC)            _utc="$v" ;;
            EPOCH)          _ep="$v" ;;
            TZ_STR)         _tz_str="$v" ;;
            CONFIG_REV)     _rev="$v" ;;
            AWAKE_SEC)      is_uint "$v" && AWAKE_SEC="$v" ;;
            STAY_AWAKE)     STAY_AWAKE="$v" ;;
            SLEEP_NOW)      SLEEP_NOW="$v" ;;
            FLOODLIGHT_PCT) _light="$v" ;;
            PIR_RANGE)      _pir_range="$v" ;;
            VIDEO_KBPS)     _v_kbps="$v" ;;
            VIDEO_MINQP)    _v_minqp="$v" ;;
            SIREN_ID)       _siren_id="$v" ;;
            SIREN_SEC)      _siren_sec="$v" ;;
            OTA_URL)        _ota_url="$v" ;;
            OTA_MD5)        _ota_md5="$v" ;;
        esac
    done < "$RESP"
    rm -f "$RESP"

    set_clock "$_utc" "$_ep" "$_tz_str"
    arm_keepalive
    [ -n "$_light" ] && set_light "$_light"
    _cfg_ok=1
    if [ -n "$_pir_range" ] && [ "$_pir_range" != "$APPLIED_PIR_RANGE" ]; then
        case "$_pir_range" in
            1|2|3)
                if /system/bin/mcu_test --set_detect_range="$_pir_range" >/dev/null 2>&1; then
                    APPLIED_PIR_RANGE="$_pir_range"
                else
                    _cfg_ok=0
                fi
                ;;
        esac
    fi
    if ! apply_video_tune "$_v_kbps" "$_v_minqp"; then _cfg_ok=0; fi
    [ "$_cfg_ok" = "1" ] && is_uint "$_rev" && APPLIED_REV="$_rev"
    [ -n "$_siren_id" ] && siren_on "$_siren_id" "$_siren_sec"

    # Mark healthy only after a complete, valid PROTO=2/END=1 sync is applied
    : > "$HEALTHY"

    # Single-shot atomic OTA staged for next wake (only when running a proven or bootstrap agent)
    if [ "$OTA_DONE" = "0" ] && [ -n "$_ota_url" ] && [ -n "$_ota_md5" ] && [ "$_ota_md5" != "$SELF_MD5" ]; then
        _good_md5="$(sum "$GOOD")"
        if [ -z "$_good_md5" ] || [ "$SELF_MD5" = "$_good_md5" ]; then
            OTA_DONE=1
            TMP_AG="/tmp/s2_ota_$$.sh"
            STAGE="/config/.local_agent.sh.new"
            if curl -fsS --connect-timeout 3 --max-time 10 "$_ota_url" -o "$TMP_AG" 2>/dev/null; then
                GOT_MD5="$(sum "$TMP_AG")"
                if [ "$GOT_MD5" = "$_ota_md5" ] && cp "$TMP_AG" "$STAGE" && /bin/ash -n "$STAGE" 2>/dev/null && chmod 700 "$STAGE" && sync && mv -f "$STAGE" "$AGENT" && sync; then
                    log "Staged OTA md5=$GOT_MD5 for next wake"
                else
                    rm -f "$STAGE"
                fi
            fi
            rm -f "$TMP_AG"
        fi
    fi
    return 0
}

# Initial bounded connection wait (retry MCU Wi-Fi join if first 6s fail)
SYNCED=0
i=0
while [ "$i" -lt 4 ]; do
    sync_once && { SYNCED=1; break; }
    sleep 2
    i=$((i + 1))
done

if [ "$SYNCED" = "0" ]; then
    W_FILE="$WIFI_CONF"; [ -s "$W_FILE" ] || W_FILE="$FALLBACK_WIFI"
    W_SSID="$(read_kv "$W_FILE" WIFI_SSID)"
    W_PASS="$(read_kv "$W_FILE" WIFI_PASS)"
    if [ -n "$W_SSID" ] && [ -n "$W_PASS" ]; then
        /system/bin/mcu_test --wifi_connect="${W_SSID}:${W_PASS}" >/dev/null 2>&1
        i=0
        while [ "$i" -lt 6 ]; do
            sleep 2
            sync_once && { SYNCED=1; break; }
            i=$((i + 1))
        done
    fi
fi

# Main 2-second poll loop (bridge owns awake window; RTSP does NOT inhibit sleep)
if [ "$SYNCED" = "1" ]; then
    while true; do
        [ -f "$SFAIL" ] && break
        ELAPSED=$(( $(now_sec) - START_SEC ))
        [ "$ELAPSED" -ge "$MAX_AGENT_SEC" ] && break
        [ "$SLEEP_NOW" = "1" ] && break
        if [ "$ELAPSED" -ge "$AWAKE_SEC" ] && [ "$STAY_AWAKE" != "1" ]; then
            break
        fi
        sleep 2
        sync_once
    done
    curl -fsS --connect-timeout 2 --max-time 3 "${BRIDGE_URL}/s2/bye?mac=${MAC}" >/dev/null 2>&1
    sleep 3
fi

# If unproven candidate never synced cleanly, exit 1 so ajcloud rolls back to GOOD
if [ ! -f "$HEALTHY" ] && [ -s "$GOOD" ] && [ "$SELF_MD5" != "$(sum "$GOOD")" ]; then
    log "Unproven agent never synced — exiting 1 for rollback"
    exit 1
fi

log "Agent finished cleanly (elapsed=$(( $(now_sec) - START_SEC ))s)"
exit 0
