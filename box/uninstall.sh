#!/system/bin/sh

# 仅卸载并清理 Box Pro 自身数据，绝不影响原版 /data/adb/box
box_data_dir="/data/adb/box_pro"

if [ -f "${box_data_dir}/run/webui.pid" ]; then
  kill "$(cat "${box_data_dir}/run/webui.pid" 2>/dev/null)" >/dev/null 2>&1 || true
fi
if [ -f "${box_data_dir}/run/net_watcher.pid" ]; then
  kill "$(cat "${box_data_dir}/run/net_watcher.pid" 2>/dev/null)" >/dev/null 2>&1 || true
fi
for pid in $(busybox pidof inotifyd 2>/dev/null); do
  if grep -q "/data/adb/box_pro/scripts/" "/proc/${pid}/cmdline" 2>/dev/null; then
    kill -9 "${pid}" >/dev/null 2>&1 || true
  fi
done

if [ -d "${box_data_dir}" ]; then
  rm -rf "${box_data_dir}"
fi

if [ -f "/data/adb/ksu/service.d/box_pro_service.sh" ]; then
  rm -rf "/data/adb/ksu/service.d/box_pro_service.sh"
fi

if [ -f "/data/adb/service.d/box_pro_service.sh" ]; then
  rm -rf "/data/adb/service.d/box_pro_service.sh"
fi
