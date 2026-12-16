#!/system/bin/sh

# Box for Root - WebUI CGI API 端点
# 仅由本地 127.0.0.1:9099 busybox httpd 调用

export PATH="/data/adb/ksu/bin:/data/adb/ap/bin:/data/adb/magisk:/data/adb/box_pro/bin:$PATH:/system/bin"

printf 'Status: 200 OK\r\n'
printf 'Content-Type: application/json; charset=utf-8\r\n'
printf 'Cache-Control: no-store, no-cache, must-revalidate\r\n'
printf '\r\n'

SUB_MANAGER="/data/adb/box_pro/scripts/sub_manager.sh"
if [ ! -f "${SUB_MANAGER}" ]; then
  printf '{"ok":false,"error":"未找到 sub_manager.sh"}\n'
  exit 0
fi

# 读取 POST body 或 GET QUERY_STRING
RAW_DATA="${QUERY_STRING}"
if [ "${REQUEST_METHOD}" = "POST" ]; then
  if [ -n "${CONTENT_LENGTH}" ] && [ "${CONTENT_LENGTH}" -gt 0 ] 2>/dev/null; then
    RAW_DATA="$(busybox dd bs=1 count="${CONTENT_LENGTH}" 2>/dev/null)"
  else
    RAW_DATA="$(cat)"
  fi
fi

urldecode() {
  if busybox httpd -d "a" >/dev/null 2>&1; then
    busybox httpd -d "$1"
  else
    printf '%s' "$1" | busybox sed -e 's/%2B/+/g' -e 's/%2b/+/g' -e 's/%2F/\//g' -e 's/%2f/\//g' -e 's/%3D/=/g' -e 's/%3d/=/g' -e 's/%20/ /g'
  fi
}

get_param() {
  local key="$1"
  local val
  val="$(printf '%s' "${RAW_DATA}" | busybox tr '&' '\n' | busybox awk -F'=' -v k="${key}" '$1 == k { sub(/^[^=]*=/, ""); print; exit }')"
  urldecode "${val}"
}

ACTION="$(get_param action)"
A1="$(get_param a1)"
A2="$(get_param a2)"
A3="$(get_param a3)"
A4="$(get_param a4)"
A5="$(get_param a5)"
A6="$(get_param a6)"

# 仅允许白名单内的安全操作（显式使用 /system/bin/sh）
case "${ACTION}" in
  status|toggle_service|install_zashboard|open_browser|stop_original_box|download_progress)
    /system/bin/sh "${SUB_MANAGER}" "${ACTION}" 2>/dev/null | busybox tail -n 1
    ;;
  switch|update|delete|del_wifi_rule|download_kernel|download_kernel_start|night_check)
    /system/bin/sh "${SUB_MANAGER}" "${ACTION}" "${A1}" 2>/dev/null | busybox tail -n 1
    ;;
  auto_switch)
    /system/bin/sh "${SUB_MANAGER}" auto_switch "${A1}" 2>/dev/null | busybox tail -n 1
    ;;
  add|rename|add_wifi_rule)
    /system/bin/sh "${SUB_MANAGER}" "${ACTION}" "${A1}" "${A2}" 2>/dev/null | busybox tail -n 1
    ;;
  set_net_config)
    /system/bin/sh "${SUB_MANAGER}" set_net_config "${A1}" "${A2}" "${A3}" 2>/dev/null | busybox tail -n 1
    ;;
  set_night_config)
    /system/bin/sh "${SUB_MANAGER}" set_night_config "${A1}" "${A2}" "${A3}" "${A4}" "${A5}" "${A6}" 2>/dev/null | busybox tail -n 1
    ;;
  *)
    printf '{"ok":false,"error":"不支持的操作"}\n'
    ;;
esac
