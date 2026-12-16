#!/system/bin/sh

# Box 订阅管理面板 - 轻量网络变化守卫
# 解决部分 Android ROM 切换 WiFi 时不触发 /data/misc/net inotify 事件的问题
# 每 5 秒读取一次当前网络指纹，仅在网络变化时触发 sub_manager.sh auto_switch

export PATH="/data/adb/ksu/bin:/data/adb/ap/bin:/data/adb/magisk:/data/adb/box_pro/bin:$PATH:/system/bin"

SCRIPTS_DIR="${0%/*}"
RUN_DIR="/data/adb/box_pro/run"
PID_FILE="${RUN_DIR}/net_watcher.pid"
mkdir -p "${RUN_DIR}" >/dev/null 2>&1 || true

printf '%s\n' "$$" > "${PID_FILE}"

get_net_fingerprint() {
  local out=""
  if command -v cmd >/dev/null 2>&1; then
    out="$(cmd wifi status 2>/dev/null | busybox grep -iE 'Wifi is connected|Wifi is not connected|SSID:' | busybox head -n 2 | busybox tr '\n' '|')"
  fi
  if [ -z "${out}" ]; then
    out="$(ip -o -4 addr show up 2>/dev/null | busybox awk '$2 ~ /^(wlan|swlan)[0-9]+$/ {print $2,$4; exit}')"
  fi
  printf '%s' "${out:-mobile}"
}

last_fp=""
tick=0
while true; do
  if [ -f "/data/adb/modules/box_sub_pro/disable" ]; then
    sleep 10
    continue
  fi

  if [ -f "/data/adb/box_pro/subscriptions/net_rules.cfg" ] && busybox grep -q 'auto_switch_enabled="true"' "/data/adb/box_pro/subscriptions/net_rules.cfg" 2>/dev/null; then
    cur_fp="$(get_net_fingerprint)"
    if [ -n "${last_fp}" ] && [ "${cur_fp}" != "${last_fp}" ]; then
      sleep 1
      /system/bin/sh "${SCRIPTS_DIR}/sub_manager.sh" auto_switch </dev/null >/dev/null 2>&1 || true
      /system/bin/sh "${SCRIPTS_DIR}/sub_manager.sh" night_check </dev/null >/dev/null 2>&1 || true
    fi
    last_fp="${cur_fp}"
  else
    last_fp=""
  fi

  # 每 30 秒 (6 * 5s) 检查一次北京时间夜间免费直连时段 (00:00 - 06:00)
  tick=$((tick + 1))
  if [ "${tick}" -ge 6 ]; then
    tick=0
    /system/bin/sh "${SCRIPTS_DIR}/sub_manager.sh" night_check </dev/null >/dev/null 2>&1 || true
  fi

  sleep 5
done
