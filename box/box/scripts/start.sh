#!/system/bin/sh

scripts_dir="${0%/*}"
file_settings="/data/adb/box_pro/settings.ini"
moddir="/data/adb/modules/box_sub_pro"

if [ -f "$file_settings" ]; then
    . "$file_settings"
fi

# busybox Magisk/KSU/Apatch
busybox="/data/adb/magisk/busybox"
[ -f "/data/adb/ksu/bin/busybox" ] && busybox="/data/adb/ksu/bin/busybox"
[ -f "/data/adb/ap/bin/busybox" ] && busybox="/data/adb/ap/bin/busybox"

wait_for_data_ready() {
  while [ ! -f "/data/system/packages.xml" ] ; do
    sleep 1
  done
}

refresh_box() {
  if [ -f "/data/adb/box_pro/run/box.pid" ]; then
    "${scripts_dir}/box.service" stop > "/dev/null" 2>&1
    "${scripts_dir}/box.iptables" disable > "/dev/null" 2>&1
  fi
}

start_service() {
  if [ -f "$file_settings" ]; then
    . "$file_settings"
  fi
  
  if [ "$boot_auto_start" = "false" ]; then
    log Info "开机自启已禁用，跳过启动核心服务。"
    return 0
  fi
  
  if [ ! -f "${moddir}/disable" ]; then
    "${scripts_dir}/box.service" start > "/dev/null" 2>&1
  fi
}

enable_iptables() {
  PIDS=("mihomo" "xray" "sing-box" "v2fly")
  PID=""
  i=0
  while [ -z "$PID" ] && [ "$i" -lt "${#PIDS[@]}" ]; do
    PID=$($busybox pidof "${PIDS[$i]}")
    i=$((i+1))
  done

  if [ -n "$PID" ]; then
    "${scripts_dir}/box.iptables" enable > "/dev/null" 2>&1
  fi
}

net_inotifyd() {
  while [ ! -f /data/misc/net/rt_tables ] ; do
    sleep 1
  done

  net_dir="/data/misc/net"
  # Use inotifyd to monitor write events in the /data/misc/net directory for network changes, perhaps we have a better choice of files to monitor (the /proc filesystem is unsupported) and cyclic polling is a bad solution
  inotifyd "${scripts_dir}/net.inotify" "${net_dir}" > "/dev/null" 2>&1 &
}

start_inotifyd() {
  PIDs=($($busybox pidof inotifyd))
  for PID in "${PIDs[@]}"; do
    if grep -q "/data/adb/box_pro/scripts/" "/proc/$PID/cmdline" 2>/dev/null; then
      kill -9 "$PID"
    fi
  done
  inotifyd "${scripts_dir}/box.inotify" "${moddir}" > "/dev/null" 2>&1 &
  net_inotifyd
}

is_original_box_active() {
  if [ -f "/data/adb/box/run/box.pid" ]; then
    local opid
    opid="$(cat /data/adb/box/run/box.pid 2>/dev/null)"
    [ -n "${opid}" ] && [ -d "/proc/${opid}" ] && return 0
  fi
  if [ -d "/data/adb/modules/box_for_root" ] && [ ! -f "/data/adb/modules/box_for_root/disable" ] && [ -d "/data/adb/box/bin" ]; then
    return 0
  fi
  return 1
}

start_pro_daemons() {
  if [ -f "${scripts_dir}/webui.service" ]; then
    /system/bin/sh "${scripts_dir}/webui.service" start >/dev/null 2>&1 || true
  fi
  if [ -f "/data/adb/box_pro/run/net_watcher.pid" ]; then
    kill "$(cat /data/adb/box_pro/run/net_watcher.pid 2>/dev/null)" >/dev/null 2>&1 || true
  fi
  if [ -f "${scripts_dir}/net_watcher.sh" ]; then
    nohup /system/bin/sh "${scripts_dir}/net_watcher.sh" </dev/null >/dev/null 2>&1 &
  fi
}

mkdir -p /data/adb/box_pro/run/ /data/adb/box_pro/run/state/ >/dev/null 2>&1 || true
if [ -f "/data/adb/box_pro/manual" ]; then
  if [ -f "/data/adb/box_pro/run/box.pid" ]; then
      rm /data/adb/box_pro/run/box.pid
  fi
  net_inotifyd
  start_pro_daemons
  exit 1
fi

if [ -f "$file_settings" ] && [ -r "$file_settings" ] && [ -s "$file_settings" ]; then
  wait_for_data_ready
  if is_original_box_active; then
    log Warn "检测到原版 Box 已启用或正在运行，Box Pro 跳过开机自启核心以避免冲突（仅启动管理面板）"
  else
    refresh_box
    start_service
    enable_iptables
  fi
fi

start_inotifyd
start_pro_daemons

(
  sleep 6
  if [ -f "${scripts_dir}/sub_manager.sh" ]; then
    /system/bin/sh "${scripts_dir}/sub_manager.sh" auto_switch </dev/null >/dev/null 2>&1 || true
  fi
) &
