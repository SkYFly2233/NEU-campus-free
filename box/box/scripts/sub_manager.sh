#!/system/bin/sh

# Box for Root - WebUI 订阅管理后端脚本
# 支持：添加订阅、改名、切换订阅、更新订阅、删除订阅、服务控制、Zashboard 地址、按网络(流量/WiFi/SSID)自动切换订阅

export PATH="/data/adb/magisk:/data/adb/ksu/bin:/data/adb/ap/bin:/data/adb/box_pro/bin:$PATH:/system/bin"

scripts_dir="$(dirname "$0")"
box_dir="/data/adb/box_pro"
box_run="${box_dir}/run"
box_pid="${box_run}/box.pid"
bin_name="mihomo"
name_mihomo_config="config.yaml"
name_sing_config="config.json"

# 安全读取 settings.ini 中的标量配置（避免 ash 下 source 遇到 bash 数组语法报错）
read_ini_val() {
  local key="$1"
  local file="${box_dir}/settings.ini"
  [ -r "${file}" ] || return 1
  busybox awk -F'=' -v k="${key}" '
    $0 ~ "^[[:space:]]*" k "=" {
      sub(/^[^=]*=/, "")
      gsub(/^[[:space:]]*["'\'']?|["'\'']?[[:space:]]*$/, "")
      gsub(/\r/, "")
      print
      exit
    }
  ' "${file}" 2>/dev/null
}

_v="$(read_ini_val bin_name)"; [ -n "${_v}" ] && bin_name="${_v}"
_v="$(read_ini_val name_mihomo_config)"; [ -n "${_v}" ] && name_mihomo_config="${_v}"
_v="$(read_ini_val name_sing_config)"; [ -n "${_v}" ] && name_sing_config="${_v}"

mihomo_config="${box_dir}/mihomo/${name_mihomo_config}"
mihomo_provide_path="${box_dir}/mihomo/proxy_provider"
sing_config="${box_dir}/sing-box/${name_sing_config}"

sub_dir="${box_dir}/subscriptions"
sub_files_dir="${sub_dir}/files"
sub_db="${sub_dir}/subs.db"
active_file="${sub_dir}/active_id"
net_rules_cfg="${sub_dir}/net_rules.cfg"
wifi_rules_db="${sub_dir}/wifi_rules.db"
night_cfg="${sub_dir}/night_direct.cfg"
night_saved_db="${sub_dir}/night_saved_choices.db"
night_state_file="${sub_dir}/night_state"
auto_switch_log="${box_run}/sub_autoswitch.log"
auto_switch_lock="${box_run}/state/sub_autoswitch.ts"
DEFAULT_NIGHT_KEYWORDS="国内域名,cn_domain,国内 IP,国内IP,cn_ip,国内直连"

mkdir -p "${sub_files_dir}" "${box_run}/state" "${mihomo_provide_path:-${box_dir}/mihomo/proxy_provider}" >/dev/null 2>&1

json_escape() {
  printf '%s' "$1" | busybox sed -e 's/\\/\\\\/g' -e 's/"/\\"/g' -e ':a' -e 'N' -e '$!ba' -e 's/\r//g' -e 's/\n/\\n/g'
}

b64_encode() {
  printf '%s' "$1" | busybox base64 | busybox tr -d '\n\r'
}

b64_decode() {
  printf '%s' "$1" | busybox base64 -d 2>/dev/null
}

json_err() {
  local msg
  msg="$(json_escape "$1")"
  printf '{"ok":false,"error":"%s"}\n' "${msg}"
  exit 1
}

json_ok() {
  local msg
  msg="$(json_escape "$1")"
  printf '{"ok":true,"message":"%s"}\n' "${msg}"
}

autoswitch_log() {
  printf '%s %s\n' "$(date '+%H:%M:%S')" "$*" >> "${auto_switch_log}" 2>/dev/null || true
  if [ -f "${auto_switch_log}" ]; then
    local lines
    lines="$(busybox wc -l < "${auto_switch_log}" 2>/dev/null || echo 0)"
    if [ "${lines}" -gt 60 ] 2>/dev/null; then
      busybox tail -n 40 "${auto_switch_log}" > "${auto_switch_log}.tmp" 2>/dev/null && mv -f "${auto_switch_log}.tmp" "${auto_switch_log}"
    fi
  fi
}

get_android_dns_list() {
  local d1 d2 list=""
  if command -v getprop >/dev/null 2>&1; then
    d1="$(getprop net.dns1 2>/dev/null | busybox tr -d '\r\n ')"
    d2="$(getprop net.dns2 2>/dev/null | busybox tr -d '\r\n ')"
  fi
  if printf '%s' "${d1}" | busybox grep -qE '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
    list="${d1}"
  fi
  if printf '%s' "${d2}" | busybox grep -qE '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' && [ "${d2}" != "${d1}" ]; then
    list="${list:+${list},}${d2}"
  fi
  list="${list:+${list},}223.5.5.5,119.29.29.29,114.114.114.114,8.8.8.8"
  printf '%s' "${list}"
}

get_curl_bin() {
  local c
  for c in "/system/bin/curl" "/vendor/bin/curl" "/data/adb/ksu/bin/curl" "/data/adb/ap/bin/curl" "/data/adb/magisk/curl" "${box_dir}/bin/curl" "/data/adb/box_pro/bin/curl" "$(command -v curl 2>/dev/null)"; do
    if [ -n "$c" ] && [ -x "$c" ] && "$c" --version >/dev/null 2>&1; then
      echo "$c"
      return 0
    fi
  done
  echo ""
}

get_yq_bin() {
  if [ -x "${box_dir}/bin/yq" ]; then
    echo "${box_dir}/bin/yq"
  elif command -v yq >/dev/null 2>&1; then
    command -v yq
  else
    echo ""
  fi
}

get_controller_info() {
  local raw_ctrl=""
  local secret=""
  if [ "${bin_name}" = "mihomo" ] && [ -f "${mihomo_config}" ]; then
    raw_ctrl="$(busybox awk '/^[[:space:]]*external-controller:/ {gsub(/["'\''[:space:]]/, "", $2); print $2; exit}' "${mihomo_config}")"
    secret="$(busybox awk '/^[[:space:]]*secret:/ {sub(/^[[:space:]]*secret:[[:space:]]*/, ""); gsub(/["'\''\r]/, ""); print; exit}' "${mihomo_config}")"
  elif [ "${bin_name}" = "sing-box" ] && [ -f "${sing_config}" ]; then
    raw_ctrl="$(busybox awk -F'"' '/"external_controller"/ {print $4; exit}' "${sing_config}")"
    secret="$(busybox awk -F'"' '/"secret"/ {print $4; exit}' "${sing_config}")"
  fi
  [ -z "${raw_ctrl}" ] && raw_ctrl="127.0.0.1:9090"

  case "${raw_ctrl}" in
    0.0.0.0:*) raw_ctrl="127.0.0.1:${raw_ctrl#0.0.0.0:}" ;;
    "[::]:"*)  raw_ctrl="127.0.0.1:${raw_ctrl#\[::\]:}" ;;
    :*)        raw_ctrl="127.0.0.1${raw_ctrl}" ;;
  esac

  CTRL_HOST_PORT="${raw_ctrl}"
  CTRL_SECRET="${secret}"
}

is_running() {
  if [ -f "${box_pid}" ]; then
    local pid
    pid="$(busybox tr -d '\r\n ' < "${box_pid}" 2>/dev/null)"
    if [ -n "${pid}" ] && [ -d "/proc/${pid}" ]; then
      return 0
    fi
  fi
  local p
  for p in $(busybox pidof "${bin_name}" 2>/dev/null); do
    if [ -r "/proc/${p}/cmdline" ] && busybox tr '\0' ' ' < "/proc/${p}/cmdline" 2>/dev/null | busybox grep -q '/data/adb/box_pro/'; then
      return 0
    fi
  done
  return 1
}

is_original_box_running() {
  if [ -f "/data/adb/box/run/box.pid" ]; then
    local opid
    opid="$(busybox tr -d '\r\n ' < /data/adb/box/run/box.pid 2>/dev/null)"
    if [ -n "${opid}" ] && [ -d "/proc/${opid}" ]; then
      return 0
    fi
  fi
  local p
  for p in $(busybox pidof mihomo sing-box xray v2fly hysteria 2>/dev/null); do
    if [ -r "/proc/${p}/cmdline" ] && busybox tr '\0' ' ' < "/proc/${p}/cmdline" 2>/dev/null | busybox grep -q '/data/adb/box/'; then
      return 0
    fi
  done
  return 1
}

# 准确检测当前网络类型 (wifi / mobile) 与 WiFi SSID
detect_network() {
  NET_TYPE="mobile"
  NET_SSID=""

  # 1. 优先使用 Android 11+ 原生 cmd wifi status
  local wifi_status_out=""
  if command -v cmd >/dev/null 2>&1; then
    wifi_status_out="$(cmd wifi status 2>/dev/null)"
  fi

  if [ -n "${wifi_status_out}" ]; then
    if printf '%s\n' "${wifi_status_out}" | busybox grep -qiE 'Wifi is connected to|Wifi is enabled.*connected'; then
      NET_TYPE="wifi"
      NET_SSID="$(printf '%s\n' "${wifi_status_out}" | busybox sed -n 's/.*Wifi is connected to "\(.*\)".*/\1/p' | head -n 1)"
      if [ -z "${NET_SSID}" ]; then
        NET_SSID="$(printf '%s\n' "${wifi_status_out}" | busybox sed -n 's/.*SSID: "\([^"]*\)".*/\1/p' | head -n 1)"
      fi
      if [ -z "${NET_SSID}" ]; then
        NET_SSID="$(printf '%s\n' "${wifi_status_out}" | busybox sed -n 's/.*Wifi is connected to \([^,]*\).*/\1/p' | busybox sed 's/^"//;s/"$//' | head -n 1)"
      fi
    elif printf '%s\n' "${wifi_status_out}" | busybox grep -qi 'Wifi is not connected'; then
      NET_TYPE="mobile"
      NET_SSID=""
      return 0
    fi
  fi

  # 2. 兜底检测 wlan 接口
  local wlan_iface=""
  wlan_iface="$(ip -o -4 addr show up 2>/dev/null | busybox awk '$2 ~ /^(wlan|swlan)[0-9]+$/ {print $2; exit}')"
  if [ "${NET_TYPE}" != "wifi" ] && [ -n "${wlan_iface}" ]; then
    NET_TYPE="wifi"
  fi

  # 3. 兜底获取 SSID（dumpsys wifi / iw）
  if [ "${NET_TYPE}" = "wifi" ] && { [ -z "${NET_SSID}" ] || [ "${NET_SSID}" = "<unknown ssid>" ]; }; then
    if command -v dumpsys >/dev/null 2>&1; then
      local dump_line
      dump_line="$(dumpsys wifi 2>/dev/null | busybox grep -m 1 'mWifiInfo SSID:')"
      if [ -n "${dump_line}" ]; then
        NET_SSID="$(printf '%s\n' "${dump_line}" | busybox sed -n 's/.*mWifiInfo SSID: "\([^"]*\)".*/\1/p')"
        if [ -z "${NET_SSID}" ]; then
          NET_SSID="$(printf '%s\n' "${dump_line}" | busybox sed -n 's/.*mWifiInfo SSID: \([^,]*\),.*/\1/p' | busybox sed 's/^"//;s/"$//')"
        fi
      fi
    fi
  fi

  if [ "${NET_TYPE}" = "wifi" ] && { [ -z "${NET_SSID}" ] || [ "${NET_SSID}" = "<unknown ssid>" ]; }; then
    if [ -n "${wlan_iface}" ] && command -v iw >/dev/null 2>&1; then
      NET_SSID="$(iw dev "${wlan_iface}" link 2>/dev/null | busybox sed -n 's/^[[:space:]]*SSID:[[:space:]]*//p' | head -n 1)"
    fi
  fi

  NET_SSID="$(printf '%s' "${NET_SSID}" | busybox sed 's/\r//g; s/^[[:space:]]*//; s/[[:space:]]*$//')"
  if [ "${NET_SSID}" = "<unknown ssid>" ] || [ "${NET_SSID}" = "off/any" ] || [ "${NET_SSID}" = "0x" ]; then
    NET_SSID=""
  fi
}

# 读取手机历史保存过的 WiFi SSID 列表（每行一个，去重）
collect_saved_ssids() {
  local tmp_list="${box_run}/state/saved_ssids.tmp"
  : > "${tmp_list}"

  # 优先将当前已连接的 WiFi 放最前面
  if [ -n "${NET_SSID}" ]; then
    printf '%s\n' "${NET_SSID}" >> "${tmp_list}"
  fi

  # 1. 解析 Android 系统 WifiConfigStore.xml（最准确，完整支持中文/空格）
  local xml_file
  for xml_file in \
    "/data/misc/apexdata/com.android.wifi/WifiConfigStore.xml" \
    "/data/misc/wifi/WifiConfigStore.xml"; do
    if [ -r "${xml_file}" ]; then
      busybox sed -n 's/.*<string name="SSID">\(.*\)<\/string>.*/\1/p' "${xml_file}" 2>/dev/null \
        | busybox sed -e 's/&quot;/"/g' -e 's/&amp;/\&/g' -e 's/&lt;/</g' -e 's/&gt;/>/g' -e "s/&apos;/'/g" \
        -e 's/^"//;s/"$//' \
        >> "${tmp_list}"
    fi
  done

  # 2. 老版本 Android wpa_supplicant.conf 兜底
  if [ -r "/data/misc/wifi/wpa_supplicant.conf" ]; then
    busybox sed -n 's/^[[:space:]]*ssid="\([^"]*\)".*/\1/p' "/data/misc/wifi/wpa_supplicant.conf" 2>/dev/null >> "${tmp_list}"
  fi

  # 3. 如果以上文件都未读到，尝试 cmd wifi list-networks
  if [ ! -s "${tmp_list}" ] && command -v cmd >/dev/null 2>&1; then
    cmd wifi list-networks 2>/dev/null \
      | busybox awk '
        NR > 1 && $1 ~ /^[0-9]+$/ {
          sub(/^[[:space:]]*[0-9]+[[:space:]]+/, "")
          sub(/[[:space:]]+(wpa2-psk|wpa-psk|sae|open|owe|wep|eap|wpa2-eap|wpa3|none|unknown|passpoint).*$/, "")
          sub(/[[:space:]]+$/, "")
          if (length($0) > 0) print $0
        }
      ' >> "${tmp_list}"
  fi

  # 保序去重，过滤空行与无效占位符
  busybox awk '
    NF > 0 && $0 != "<unknown ssid>" && $0 != "off/any" && !seen[$0]++ { print }
  ' "${tmp_list}" 2>/dev/null
  rm -f "${tmp_list}"
}

load_net_rules_cfg() {
  auto_switch_enabled="false"
  mobile_sub_id=""
  wifi_default_sub_id=""
  if [ -f "${net_rules_cfg}" ]; then
    # shellcheck disable=SC1090
    . "${net_rules_cfg}"
  fi
}

save_net_rules_cfg() {
  cat > "${net_rules_cfg}" <<EOF
auto_switch_enabled="${auto_switch_enabled}"
mobile_sub_id="${mobile_sub_id}"
wifi_default_sub_id="${wifi_default_sub_id}"
EOF
}

sub_exists() {
  local target_id="$1"
  [ -n "${target_id}" ] && [ -f "${sub_db}" ] && busybox grep -q "^${target_id}|" "${sub_db}" 2>/dev/null
}

download_url() {
  local url="$1"
  local target="$2"
  local ua="clash.meta"
  [ "${bin_name}" = "sing-box" ] && ua="sing-box"

  local curl_bin
  curl_bin="$(get_curl_bin)"

  rm -f "${target}"
  if [ -n "${curl_bin}" ]; then
    if "${curl_bin}" --version 2>/dev/null | busybox grep -qi 'c-ares'; then
      "${curl_bin}" --dns-servers "$(get_android_dns_list)" -fsSLk --connect-timeout 15 --max-time 45 -A "${ua}" -o "${target}" "${url}" >/dev/null 2>&1
    else
      "${curl_bin}" -fsSLk --connect-timeout 15 --max-time 45 -A "${ua}" -o "${target}" "${url}" >/dev/null 2>&1
    fi
    return $?
  elif command -v busybox >/dev/null 2>&1; then
    busybox wget -q --no-check-certificate -U "${ua}" -T 30 -O "${target}" "${url}" >/dev/null 2>&1
    return $?
  else
    return 127
  fi
}

process_sub_file() {
  local raw_file="$1"
  local out_file="$2"
  local yq_bin
  yq_bin="$(get_yq_bin)"

  if [ ! -s "${raw_file}" ]; then
    return 1
  fi

  if [ "${bin_name}" = "sing-box" ]; then
    if busybox grep -q '"outbounds"' "${raw_file}" 2>/dev/null; then
      cp -f "${raw_file}" "${out_file}"
      local cnt
      cnt="$(busybox grep -c '"server"' "${out_file}" 2>/dev/null || echo 0)"
      echo "${cnt}"
      return 0
    fi
    return 2
  fi

  local decoded_tmp="${raw_file}.dec"
  if busybox base64 -d "${raw_file}" > "${decoded_tmp}" 2>/dev/null; then
    if busybox grep -qE '(vless|vmess|ss|ssr|trojan|hysteria|hysteria2|hy2|tuic|anytls)://' "${decoded_tmp}" 2>/dev/null; then
      mv -f "${decoded_tmp}" "${out_file}"
      local cnt
      cnt="$(busybox grep -cE '(vless|vmess|ss|ssr|trojan|hysteria|hysteria2|hy2|tuic|anytls)://' "${out_file}" 2>/dev/null || echo 0)"
      echo "${cnt}"
      return 0
    fi
  fi
  rm -f "${decoded_tmp}"

  # 完整 Clash / Mihomo 配置（包含 proxy-groups: 或 proxy-providers:）：原样完整保留全部代理组、分流规则和节点！
  if busybox grep -qE '^[[:space:]]*(proxy-groups|proxy-providers)[[:space:]]*:' "${raw_file}" 2>/dev/null; then
    cp -f "${raw_file}" "${out_file}"
    local cnt=0
    if [ -n "${yq_bin}" ]; then
      cnt="$("${yq_bin}" '.proxies | length' "${out_file}" 2>/dev/null || echo 0)"
      if ! printf '%s' "${cnt}" | busybox grep -qE '^[0-9]+$'; then
        cnt=0
      fi
    fi
    if [ "${cnt}" -eq 0 ] 2>/dev/null; then
      cnt="$(busybox awk '
        /^[[:space:]]*proxies[[:space:]]*:/ { in_p=1; next }
        in_p && /^[a-zA-Z0-9_-]+:/ { in_p=0 }
        in_p && /^[[:space:]]*-[[:space:]]*\{?[[:space:]]*name[[:space:]]*:/ { c++ }
        END { print c+0 }
      ' "${out_file}" 2>/dev/null)"
    fi
    echo "${cnt:-0}"
    return 0
  fi

  # 仅含 proxies: 的纯节点 YAML
  if busybox grep -qE '^[[:space:]]*proxies[[:space:]]*:' "${raw_file}" 2>/dev/null; then
    local cnt=0
    if [ -n "${yq_bin}" ]; then
      local tmp_p="${raw_file}.proxies"
      if "${yq_bin}" '.proxies' "${raw_file}" > "${tmp_p}" 2>/dev/null && [ -s "${tmp_p}" ]; then
        cnt="$("${yq_bin}" 'length' "${tmp_p}" 2>/dev/null || echo 0)"
        if [ "${cnt}" -gt 0 ] 2>/dev/null; then
          "${yq_bin}" -i '{"proxies": .}' "${tmp_p}" 2>/dev/null
          mv -f "${tmp_p}" "${out_file}"
          echo "${cnt}"
          return 0
        fi
      fi
      rm -f "${tmp_p}"
    fi
    cp -f "${raw_file}" "${out_file}"
    cnt="$(busybox grep -cE '^[[:space:]]*-[[:space:]]*\{?[[:space:]]*name[[:space:]]*:' "${out_file}" 2>/dev/null || echo 0)"
    echo "${cnt}"
    return 0
  fi

  if busybox grep -qE '(vless|vmess|ss|ssr|trojan|hysteria|hysteria2|hy2|tuic|anytls)://' "${raw_file}" 2>/dev/null; then
    cp -f "${raw_file}" "${out_file}"
    local cnt
    cnt="$(busybox grep -cE '(vless|vmess|ss|ssr|trojan|hysteria|hysteria2|hy2|tuic|anytls)://' "${out_file}" 2>/dev/null || echo 0)"
    echo "${cnt}"
    return 0
  fi

  return 2
}

# 提取 mihomo config.yaml 中所有被 use: 引用的 proxy-provider 名称（兼容单行/多行/YAML锚点）
extract_mihomo_provider_names() {
  local cfg="$1"
  [ -f "${cfg}" ] || return 0
  busybox awk '
    {
      line = $0
      sub(/\r$/, "", line)
      # 跳过纯注释行
      if (line ~ /^[[:space:]]*#/) next
      # 去掉行内注释
      sub(/[[:space:]]+#.*/, "", line)

      # 情况1: 单行 use: [a, b] 或 { ..., use: [a, b] }
      if (match(line, /(^|[[:space:],{])use[[:space:]]*:[[:space:]]*\[[^]]*\]/)) {
        seg = substr(line, RSTART, RLENGTH)
        sub(/^.*\[/, "", seg)
        sub(/\].*$/, "", seg)
        n = split(seg, arr, ",")
        for (i = 1; i <= n; i++) {
          item = arr[i]
          gsub(/^[[:space:]"'\'']+|[[:space:]"'\'']+$/, "", item)
          if (item != "" && !seen[item]++) print item
        }
        in_use_list = 0
        next
      }

      # 情况2: 多行列表开头 use:
      if (match(line, /^[[:space:]]*use[[:space:]]*:[[:space:]]*$/)) {
        match(line, /^[[:space:]]*/)
        use_indent = RLENGTH
        in_use_list = 1
        next
      }

      if (in_use_list) {
        if (line ~ /^[[:space:]]*$/) next
        match(line, /^[[:space:]]*/)
        cur_indent = RLENGTH
        if (cur_indent > use_indent && line ~ /^[[:space:]]*-[[:space:]]+/) {
          item = line
          sub(/^[[:space:]]*-[[:space:]]+/, "", item)
          gsub(/^[[:space:]"'\'']+|[[:space:]"'\'']+$/, "", item)
          if (item != "" && !seen[item]++) print item
          next
        } else {
          in_use_list = 0
        }
      }
    }
  ' "${cfg}" 2>/dev/null
}

# 为完整 Clash/Mihomo 订阅补齐面板与基础字段（不改动用户的代理组和分流规则）
patch_full_mihomo_config() {
  local cfg="$1"
  [ -f "${cfg}" ] || return 1

  # 确保文件末尾有换行
  printf '\n' >> "${cfg}"

  if ! busybox grep -qE '^[[:space:]]*external-controller[[:space:]]*:' "${cfg}" 2>/dev/null; then
    printf 'external-controller: 0.0.0.0:9090\n' >> "${cfg}"
  fi

  if busybox grep -qE '^[[:space:]]*external-ui[[:space:]]*:' "${cfg}" 2>/dev/null; then
    busybox sed -i 's|^[[:space:]]*external-ui[[:space:]]*:.*|external-ui: ./dashboard|' "${cfg}"
  else
    printf 'external-ui: ./dashboard\n' >> "${cfg}"
  fi

  if ! busybox grep -qE '^[[:space:]]*tproxy-port[[:space:]]*:' "${cfg}" 2>/dev/null; then
    printf 'tproxy-port: 9898\n' >> "${cfg}"
  fi

  if ! busybox grep -qE '^[[:space:]]*redir-port[[:space:]]*:' "${cfg}" 2>/dev/null; then
    printf 'redir-port: 9797\n' >> "${cfg}"
  fi
}

apply_mihomo_config() {
  local sub_id="$1"
  local sub_url="$2"
  local cached_file="${sub_files_dir}/${sub_id}.yaml"
  local provider_dir="${mihomo_provide_path:-${box_dir}/mihomo/proxy_provider}"
  local target_provider="${provider_dir}/active_sub.yaml"
  local template_cfg="${sub_dir}/template_config.yaml"

  LAST_APPLIED_FULL_CONFIG="false"
  mkdir -p "${provider_dir}" >/dev/null 2>&1

  # 首次保存一份模块自带的精简模板，供纯节点(Base64/URI)订阅使用
  if [ ! -f "${template_cfg}" ] && [ -f "${mihomo_config}" ]; then
    cp -f "${mihomo_config}" "${template_cfg}" 2>/dev/null || true
  fi

  # 情况 A：订阅本身是完整的 Clash/Mihomo 配置（包含 proxy-groups:）
  # 直接完整应用，100% 保留订阅自带的所有代理组、策略和分流规则！
  if [ -n "${sub_id}" ] && [ -s "${cached_file}" ] && busybox grep -qE '^[[:space:]]*proxy-groups[[:space:]]*:' "${cached_file}" 2>/dev/null; then
    [ -f "${mihomo_config}" ] && cp -f "${mihomo_config}" "${mihomo_config}.bak" 2>/dev/null
    cp -f "${cached_file}" "${mihomo_config}" || return 1
    patch_full_mihomo_config "${mihomo_config}"
    LAST_APPLIED_FULL_CONFIG="true"
    return 0
  fi

  # 情况 B：纯节点订阅（Base64 / URI / 仅含 proxies:），使用模板 + proxy-providers 注入
  if [ -n "${sub_id}" ] && [ -s "${cached_file}" ]; then
    cp -f "${cached_file}" "${target_provider}"
  fi
  if [ ! -s "${target_provider}" ]; then
    return 1
  fi

  # 如果之前切换过完整配置，切回纯节点订阅时先恢复精简模板
  if [ -f "${template_cfg}" ]; then
    cp -f "${template_cfg}" "${mihomo_config}"
  fi

  if [ ! -f "${mihomo_config}" ]; then
    return 1
  fi

  cp -f "${mihomo_config}" "${mihomo_config}.bak" 2>/dev/null

  local escaped_url=""
  if [ -n "${sub_url}" ]; then
    escaped_url="$(printf '%s' "${sub_url}" | busybox sed 's/\\/\\\\/g; s/"/\\"/g')"
  fi

  # 自动识别 config.yaml 里所有被 proxy-groups 通过 use: 引用的 provider 名称（如 sub1_all）
  local used_names
  used_names="$(extract_mihomo_provider_names "${mihomo_config}")"
  if [ -z "${used_names}" ]; then
    used_names="active_sub"
  fi

  local temp_providers="${mihomo_config}.providers.tmp"
  printf 'proxy-providers:\n' > "${temp_providers}"

  local pname
  while IFS= read -r pname; do
    [ -z "${pname}" ] && continue
    local safe_file
    safe_file="$(printf '%s' "${pname}" | busybox sed 's/[^a-zA-Z0-9._-]/_/g')"
    [ -z "${safe_file}" ] && safe_file="active_sub"
    cp -f "${target_provider}" "${provider_dir}/${safe_file}.yaml"

    if [ -n "${escaped_url}" ]; then
      cat >> "${temp_providers}" <<EOF
  ${pname}:
    type: http
    url: "${escaped_url}"
    path: ./proxy_provider/${safe_file}.yaml
    interval: 86400
    health-check:
      enable: true
      url: https://cp.cloudflare.com
      interval: 300
      timeout: 1000
      tolerance: 100
EOF
    else
      cat >> "${temp_providers}" <<EOF
  ${pname}:
    type: file
    path: ./proxy_provider/${safe_file}.yaml
    health-check:
      enable: true
      url: https://cp.cloudflare.com
      interval: 300
      timeout: 1000
      tolerance: 100
EOF
    fi
  done <<EOF
${used_names}
EOF

  local temp_out="${mihomo_config}.output.tmp"
  busybox awk -v new_providers="${temp_providers}" '
    BEGIN {
      in_providers = 0
      providers_done = 0
    }
    /^proxy-providers:/ {
      in_providers = 1
      if (providers_done == 0) {
        while ((getline line < new_providers) > 0) {
          print line
        }
        close(new_providers)
        providers_done = 1
      }
      next
    }
    in_providers == 1 && /^[a-zA-Z0-9_-]+:/ {
      in_providers = 0
      print
      next
    }
    in_providers == 1 {
      next
    }
    {
      print
    }
    END {
      if (providers_done == 0) {
        print ""
        while ((getline line < new_providers) > 0) {
          print line
        }
        close(new_providers)
      }
    }
  ' "${mihomo_config}" > "${temp_out}"

  if [ -s "${temp_out}" ]; then
    mv -f "${temp_out}" "${mihomo_config}"
  else
    rm -f "${temp_out}" "${temp_providers}"
    return 1
  fi
  rm -f "${temp_providers}"
  return 0
}

# 启动前自检并自动修复 mihomo config.yaml 中缺失的 proxy-providers 名称
ensure_mihomo_providers_valid() {
  [ "${bin_name}" = "mihomo" ] || return 0
  [ -f "${mihomo_config}" ] || return 0
  [ -x "${box_dir}/bin/mihomo" ] || return 0

  local test_out
  test_out="$("${box_dir}/bin/mihomo" -t -d "${box_dir}/mihomo" -f "${mihomo_config}" 2>&1)"
  if [ $? -eq 0 ]; then
    return 0
  fi

  # 如果报 proxy group 引用某个 provider not found，自动按当前订阅修复 config.yaml
  if printf '%s\n' "${test_out}" | busybox grep -q 'not found'; then
    local cur_id="" cur_url=""
    [ -f "${active_file}" ] && cur_id="$(busybox tr -d '\r\n' < "${active_file}")"
    if [ -n "${cur_id}" ] && [ -f "${sub_db}" ]; then
      while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
        if [ "${id}" = "${cur_id}" ]; then
          cur_url="$(b64_decode "${url_b64}")"
          break
        fi
      done < "${sub_db}"
    fi
    apply_mihomo_config "${cur_id}" "${cur_url}" >/dev/null 2>&1 || true
  fi
}

reload_core() {
  if ! is_running; then
    return 0
  fi

  # 切换完整 Clash 配置时，调用 box.service restart 自动跑完 TUN/TProxy 适配，确保全部代理组和透明代理均正常生效
  if [ "${LAST_APPLIED_FULL_CONFIG}" = "true" ]; then
    /system/bin/sh "${box_dir}/scripts/box.service" restart </dev/null >/dev/null 2>&1 || true
    return 0
  fi

  if [ "${bin_name}" = "mihomo" ]; then
    get_controller_info
    local curl_bin
    curl_bin="$(get_curl_bin)"
    if [ -n "${curl_bin}" ]; then
      local http_code=""
      if [ -n "${CTRL_SECRET}" ]; then
        http_code="$("${curl_bin}" -s --connect-timeout 3 --max-time 6 -o /dev/null -w '%{http_code}' -X PUT \
          -H "Content-Type: application/json" \
          -H "Authorization: Bearer ${CTRL_SECRET}" \
          -d "{\"path\":\"${mihomo_config}\",\"payload\":\"\"}" \
          "http://${CTRL_HOST_PORT}/configs?force=true" 2>/dev/null)"
      else
        http_code="$("${curl_bin}" -s --connect-timeout 3 --max-time 6 -o /dev/null -w '%{http_code}' -X PUT \
          -H "Content-Type: application/json" \
          -d "{\"path\":\"${mihomo_config}\",\"payload\":\"\"}" \
          "http://${CTRL_HOST_PORT}/configs?force=true" 2>/dev/null)"
      fi
      if [ "${http_code}" = "204" ] || [ "${http_code}" = "200" ]; then
        return 0
      fi
    fi
  fi

  /system/bin/sh "${box_dir}/scripts/box.service" restart </dev/null >/dev/null 2>&1 || true
  return 0
}

# 内部切换逻辑（不直接打印 JSON），成功返回 0，设置 SWITCHED_NAME
do_switch_internal() {
  local target_id="$1"
  SWITCHED_NAME=""
  [ -z "${target_id}" ] && return 1
  [ ! -f "${sub_db}" ] && return 1

  local target_url="" target_name=""
  while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
    if [ "${id}" = "${target_id}" ]; then
      target_name="$(b64_decode "${name_b64}")"
      target_url="$(b64_decode "${url_b64}")"
      break
    fi
  done < "${sub_db}"

  [ -z "${target_url}" ] && return 1

  local ext="yaml"
  [ "${bin_name}" = "sing-box" ] && ext="json"
  local cached_file="${sub_files_dir}/${target_id}.${ext}"

  if [ ! -s "${cached_file}" ]; then
    local tmp_raw="${sub_files_dir}/${target_id}.raw"
    if ! download_url "${target_url}" "${tmp_raw}"; then
      rm -f "${tmp_raw}"
      return 2
    fi
    if ! process_sub_file "${tmp_raw}" "${cached_file}" >/dev/null; then
      rm -f "${tmp_raw}" "${cached_file}"
      return 3
    fi
    rm -f "${tmp_raw}"
  fi

  if [ "${bin_name}" = "sing-box" ]; then
    cp -f "${cached_file}" "${sing_config}" || return 4
  else
    apply_mihomo_config "${target_id}" "${target_url}" || return 4
  fi

  printf '%s\n' "${target_id}" > "${active_file}"
  reload_core
  (sleep 2; /system/bin/sh "${scripts_dir}/sub_manager.sh" night_check </dev/null >/dev/null 2>&1 || true) &
  SWITCHED_NAME="${target_name}"
  return 0
}

auto_migrate() {
  [ -f "${sub_db}" ] && return 0
  touch "${sub_db}"

  if [ "${bin_name}" = "mihomo" ] && [ -f "${mihomo_config}" ]; then
    local existing_url
    existing_url="$(busybox awk '
      /^proxy-providers:/ { in_p=1; next }
      in_p && /^[a-zA-Z0-9_-]+:/ { in_p=0 }
      in_p && /^[[:space:]]*url:/ {
        sub(/^[[:space:]]*url:[[:space:]]*/, "")
        gsub(/["'\''\r]/, "")
        if ($0 ~ /^https?:\/\//) { print $0; exit }
      }
    ' "${mihomo_config}")"

    if [ -n "${existing_url}" ]; then
      local id="sub_init"
      local name_b64 url_b64 now
      name_b64="$(b64_encode "默认订阅")"
      url_b64="$(b64_encode "${existing_url}")"
      now="$(date '+%Y-%m-%d %H:%M')"
      local cnt=0
      if [ -f "${mihomo_provide_path}/proxy1.yaml" ]; then
        cp -f "${mihomo_provide_path}/proxy1.yaml" "${sub_files_dir}/${id}.yaml"
        cnt="$(busybox grep -cE '^[[:space:]]*-[[:space:]]*\{?[[:space:]]*name[[:space:]]*:|(vless|vmess|ss|ssr|trojan|hysteria2?)://' "${sub_files_dir}/${id}.yaml" 2>/dev/null || echo 0)"
      fi
      printf '%s|%s|%s|%s|%s\n' "${id}" "${name_b64}" "${url_b64}" "${now}" "${cnt}" >> "${sub_db}"
      printf '%s\n' "${id}" > "${active_file}"
    fi
  fi
}

cmd_status() {
  auto_migrate
  get_controller_info
  detect_network
  load_net_rules_cfg

  local running="false"
  is_running && running="true"

  local orig_running="false"
  is_original_box_running && orig_running="true"

  local active_id=""
  [ -f "${active_file}" ] && active_id="$(busybox tr -d '\r\n' < "${active_file}")"

  local dashboard_ready="false"
  if [ -f "${box_dir}/${bin_name}/dashboard/index.html" ]; then
    dashboard_ready="true"
  fi

  local kernel_ready="false"
  if [ -x "${box_dir}/bin/${bin_name}" ]; then
    kernel_ready="true"
  fi

  local dash_url="http://${CTRL_HOST_PORT}/ui/"
  if [ -n "${CTRL_SECRET}" ]; then
    dash_url="http://${CTRL_HOST_PORT}/ui/?hostname=${CTRL_HOST_PORT%:*}&port=${CTRL_HOST_PORT##*:}&secret=${CTRL_SECRET}"
  fi

  local as_enabled="false"
  [ "${auto_switch_enabled}" = "true" ] && as_enabled="true"

  printf '{"ok":true,"bin_name":"%s","running":%s,"orig_box_running":%s,"kernel_ready":%s,"active_id":"%s","dashboard_url":"%s","dashboard_ready":%s,"network":{"type":"%s","ssid":"%s"},"auto_switch":{"enabled":%s,"mobile_sub_id":"%s","wifi_default_sub_id":"%s","wifi_rules":[' \
    "$(json_escape "${bin_name}")" \
    "${running}" \
    "${orig_running}" \
    "${kernel_ready}" \
    "$(json_escape "${active_id}")" \
    "$(json_escape "${dash_url}")" \
    "${dashboard_ready}" \
    "$(json_escape "${NET_TYPE}")" \
    "$(json_escape "${NET_SSID}")" \
    "${as_enabled}" \
    "$(json_escape "${mobile_sub_id}")" \
    "$(json_escape "${wifi_default_sub_id}")"

  local first_rule=1
  if [ -f "${wifi_rules_db}" ]; then
    while IFS='|' read -r ssid_b64 rule_sub_id; do
      [ -z "${ssid_b64}" ] && continue
      local r_ssid
      r_ssid="$(b64_decode "${ssid_b64}")"
      if [ "${first_rule}" -eq 0 ]; then
        printf ','
      fi
      first_rule=0
      printf '{"ssid":"%s","sub_id":"%s"}' \
        "$(json_escape "${r_ssid}")" \
        "$(json_escape "${rule_sub_id}")"
    done < "${wifi_rules_db}"
  fi

  printf ']},"saved_ssids":['

  local first_ssid=1
  local saved_ssid
  while IFS= read -r saved_ssid; do
    [ -z "${saved_ssid}" ] && continue
    if [ "${first_ssid}" -eq 0 ]; then
      printf ','
    fi
    first_ssid=0
    printf '"%s"' "$(json_escape "${saved_ssid}")"
  done <<EOF
$(collect_saved_ssids)
EOF

  printf '],"recent_logs":['

  local first_log=1
  if [ -f "${auto_switch_log}" ]; then
    local log_line
    while IFS= read -r log_line; do
      [ -z "${log_line}" ] && continue
      if [ "${first_log}" -eq 0 ]; then
        printf ','
      fi
      first_log=0
      printf '"%s"' "$(json_escape "${log_line}")"
    done <<EOF
$(busybox tail -n 8 "${auto_switch_log}" 2>/dev/null)
EOF
  fi

  # 输出夜间直连状态与当前匹配的国内代理组
  load_night_cfg
  local bj_time bj_in_win="false" night_act="false"
  bj_time="$(get_beijing_hm)"
  is_in_night_window && bj_in_win="true"
  [ -f "${night_state_file}" ] && [ "$(busybox tr -d '\r\n ' < "${night_state_file}")" = "night" ] && night_act="true"
  local night_en="false"
  [ "${night_enabled}" = "true" ] && night_en="true"
  local night_ssid_txt night_kw_txt
  night_ssid_txt="$(b64_decode "${night_wifi_ssid_b64}")"
  night_kw_txt="$(get_effective_night_keywords)"

  printf '],"night_direct":{"enabled":%s,"start_hour":%s,"end_hour":%s,"net_scope":"%s","wifi_ssid":"%s","keywords":"%s","beijing_time":"%s","in_night_window":%s,"active":%s,"matched_groups":[' \
    "${night_en}" \
    "${night_start_hour}" \
    "${night_end_hour}" \
    "$(json_escape "${night_net_scope}")" \
    "$(json_escape "${night_ssid_txt}")" \
    "$(json_escape "${night_kw_txt}")" \
    "$(json_escape "${bj_time}")" \
    "${bj_in_win}" \
    "${night_act}"

  local first_ng=1
  if is_running && [ "${bin_name}" = "mihomo" ]; then
    local ng_line ng_name ng_now
    while IFS='|' read -r ng_name ng_now; do
      [ -z "${ng_name}" ] && continue
      if match_night_group_name "${ng_name}" "${night_kw_txt}"; then
        if [ "${first_ng}" -eq 0 ]; then
          printf ','
        fi
        first_ng=0
        printf '{"name":"%s","now":"%s"}' "$(json_escape "${ng_name}")" "$(json_escape "${ng_now}")"
      fi
    done <<EOF
$(list_mihomo_selector_groups)
EOF
  fi

  printf ']},"panel_url":"http://127.0.0.1:9099/","subscriptions":['

  local first=1
  if [ -f "${sub_db}" ]; then
    while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
      [ -z "${id}" ] && continue
      local name url is_act
      name="$(b64_decode "${name_b64}")"
      url="$(b64_decode "${url_b64}")"
      is_act="false"
      [ "${id}" = "${active_id}" ] && is_act="true"
      [ -z "${node_count}" ] && node_count="0"
      if [ "${first}" -eq 0 ]; then
        printf ','
      fi
      first=0
      printf '{"id":"%s","name":"%s","url":"%s","updated_at":"%s","node_count":%s,"active":%s}' \
        "$(json_escape "${id}")" \
        "$(json_escape "${name}")" \
        "$(json_escape "${url}")" \
        "$(json_escape "${updated_at}")" \
        "${node_count}" \
        "${is_act}"
    done < "${sub_db}"
  fi

  printf ']}\n'
}

cmd_add() {
  local name_b64="$1"
  local url_b64="$2"
  [ -z "${url_b64}" ] && json_err "订阅链接不能为空"

  local name url
  name="$(b64_decode "${name_b64}")"
  url="$(b64_decode "${url_b64}")"

  url="$(printf '%s' "${url}" | busybox sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  name="$(printf '%s' "${name}" | busybox sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"

  case "${url}" in
    http://*|https://*) ;;
    *) json_err "订阅链接必须以 http:// 或 https:// 开头" ;;
  esac

  auto_migrate

  local ext="yaml"
  [ "${bin_name}" = "sing-box" ] && ext="json"

  local id="sub_$(date +%s)_$$"
  if [ -z "${name}" ]; then
    local total
    total="$(busybox grep -c '|' "${sub_db}" 2>/dev/null || echo 0)"
    name="订阅 $((total + 1))"
  fi

  local tmp_raw="${sub_files_dir}/${id}.raw"
  local out_file="${sub_files_dir}/${id}.${ext}"

  if ! download_url "${url}" "${tmp_raw}"; then
    rm -f "${tmp_raw}"
    json_err "订阅下载失败，请检查网络连接或链接是否有效"
  fi

  local node_count
  if ! node_count="$(process_sub_file "${tmp_raw}" "${out_file}")"; then
    rm -f "${tmp_raw}" "${out_file}"
    json_err "订阅内容格式无法识别（请确认是有效的 Clash/Mihomo 或 Base64 订阅）"
  fi
  rm -f "${tmp_raw}"
  [ -z "${node_count}" ] && node_count="0"

  local now
  now="$(date '+%Y-%m-%d %H:%M')"
  local clean_name_b64 clean_url_b64
  clean_name_b64="$(b64_encode "${name}")"
  clean_url_b64="$(b64_encode "${url}")"

  printf '%s|%s|%s|%s|%s\n' "${id}" "${clean_name_b64}" "${clean_url_b64}" "${now}" "${node_count}" >> "${sub_db}"

  local cur_active=""
  [ -f "${active_file}" ] && cur_active="$(busybox tr -d '\r\n' < "${active_file}")"
  if [ -z "${cur_active}" ]; then
    if [ "${bin_name}" = "sing-box" ]; then
      cp -f "${out_file}" "${sing_config}"
    else
      apply_mihomo_config "${id}" "${url}"
    fi
    printf '%s\n' "${id}" > "${active_file}"
    reload_core
  fi

  printf '{"ok":true,"id":"%s","name":"%s","node_count":%s,"message":"订阅添加成功（共 %s 个节点）"}\n' \
    "$(json_escape "${id}")" \
    "$(json_escape "${name}")" \
    "${node_count}" \
    "${node_count}"
}

cmd_rename() {
  local target_id="$1"
  local new_name_b64="$2"
  [ -z "${target_id}" ] && json_err "缺少订阅 ID"

  local new_name
  new_name="$(b64_decode "${new_name_b64}" | busybox sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  [ -z "${new_name}" ] && json_err "新名称不能为空"

  [ ! -f "${sub_db}" ] && json_err "订阅列表为空"

  local encoded_new
  encoded_new="$(b64_encode "${new_name}")"

  local tmp_db="${sub_db}.tmp"
  local found=0
  : > "${tmp_db}"
  while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
    [ -z "${id}" ] && continue
    if [ "${id}" = "${target_id}" ]; then
      found=1
      printf '%s|%s|%s|%s|%s\n' "${id}" "${encoded_new}" "${url_b64}" "${updated_at}" "${node_count}" >> "${tmp_db}"
    else
      printf '%s|%s|%s|%s|%s\n' "${id}" "${name_b64}" "${url_b64}" "${updated_at}" "${node_count}" >> "${tmp_db}"
    fi
  done < "${sub_db}"

  if [ "${found}" -eq 0 ]; then
    rm -f "${tmp_db}"
    json_err "未找到指定订阅"
  fi

  mv -f "${tmp_db}" "${sub_db}"
  json_ok "改名成功"
}

cmd_switch() {
  local target_id="$1"
  [ -z "${target_id}" ] && json_err "缺少订阅 ID"
  do_switch_internal "${target_id}"
  local rc=$?
  case "${rc}" in
    0) json_ok "已切换到订阅：${SWITCHED_NAME}" ;;
    2) json_err "本地缓存缺失且重新下载失败" ;;
    3) json_err "订阅内容解析失败" ;;
    4) json_err "写入配置文件失败" ;;
    *) json_err "未找到指定订阅" ;;
  esac
}

cmd_update() {
  local target_id="$1"
  [ -z "${target_id}" ] && json_err "缺少订阅 ID"
  [ ! -f "${sub_db}" ] && json_err "订阅列表为空"

  local target_url="" target_name=""
  while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
    if [ "${id}" = "${target_id}" ]; then
      target_name="$(b64_decode "${name_b64}")"
      target_url="$(b64_decode "${url_b64}")"
      break
    fi
  done < "${sub_db}"

  [ -z "${target_url}" ] && json_err "未找到指定订阅"

  local ext="yaml"
  [ "${bin_name}" = "sing-box" ] && ext="json"
  local tmp_raw="${sub_files_dir}/${target_id}.raw"
  local out_file="${sub_files_dir}/${target_id}.${ext}"
  local tmp_out="${sub_files_dir}/${target_id}.${ext}.new"

  if ! download_url "${target_url}" "${tmp_raw}"; then
    rm -f "${tmp_raw}"
    json_err "更新下载失败，请检查网络或订阅链接"
  fi

  local node_count
  if ! node_count="$(process_sub_file "${tmp_raw}" "${tmp_out}")"; then
    rm -f "${tmp_raw}" "${tmp_out}"
    json_err "订阅内容格式无法识别"
  fi
  rm -f "${tmp_raw}"
  mv -f "${tmp_out}" "${out_file}"
  [ -z "${node_count}" ] && node_count="0"

  local now
  now="$(date '+%Y-%m-%d %H:%M')"
  local tmp_db="${sub_db}.tmp"
  : > "${tmp_db}"
  while IFS='|' read -r id name_b64 url_b64 updated_at old_cnt; do
    [ -z "${id}" ] && continue
    if [ "${id}" = "${target_id}" ]; then
      printf '%s|%s|%s|%s|%s\n' "${id}" "${name_b64}" "${url_b64}" "${now}" "${node_count}" >> "${tmp_db}"
    else
      printf '%s|%s|%s|%s|%s\n' "${id}" "${name_b64}" "${url_b64}" "${updated_at}" "${old_cnt}" >> "${tmp_db}"
    fi
  done < "${sub_db}"
  mv -f "${tmp_db}" "${sub_db}"

  local cur_active=""
  [ -f "${active_file}" ] && cur_active="$(busybox tr -d '\r\n' < "${active_file}")"
  if [ "${cur_active}" = "${target_id}" ]; then
    if [ "${bin_name}" = "sing-box" ]; then
      cp -f "${out_file}" "${sing_config}"
    else
      apply_mihomo_config "${target_id}" "${target_url}"
    fi
    reload_core
  fi

  json_ok "「${target_name}」更新成功（共 ${node_count} 个节点）"
}

cmd_delete() {
  local target_id="$1"
  [ -z "${target_id}" ] && json_err "缺少订阅 ID"
  [ ! -f "${sub_db}" ] && json_err "订阅列表为空"

  local tmp_db="${sub_db}.tmp"
  local found=0
  : > "${tmp_db}"
  while IFS='|' read -r id name_b64 url_b64 updated_at node_count; do
    [ -z "${id}" ] && continue
    if [ "${id}" = "${target_id}" ]; then
      found=1
    else
      printf '%s|%s|%s|%s|%s\n' "${id}" "${name_b64}" "${url_b64}" "${updated_at}" "${node_count}" >> "${tmp_db}"
    fi
  done < "${sub_db}"

  if [ "${found}" -eq 0 ]; then
    rm -f "${tmp_db}"
    json_err "未找到指定订阅"
  fi

  mv -f "${tmp_db}" "${sub_db}"
  rm -f "${sub_files_dir}/${target_id}.yaml" "${sub_files_dir}/${target_id}.json"

  local cur_active=""
  [ -f "${active_file}" ] && cur_active="$(busybox tr -d '\r\n' < "${active_file}")"
  if [ "${cur_active}" = "${target_id}" ]; then
    : > "${active_file}"
  fi

  # 同步清理网络规则中对该已删除订阅的引用
  load_net_rules_cfg
  local cfg_changed=0
  if [ "${mobile_sub_id}" = "${target_id}" ]; then
    mobile_sub_id=""
    cfg_changed=1
  fi
  if [ "${wifi_default_sub_id}" = "${target_id}" ]; then
    wifi_default_sub_id=""
    cfg_changed=1
  fi
  [ "${cfg_changed}" -eq 1 ] && save_net_rules_cfg

  if [ -f "${wifi_rules_db}" ]; then
    local tmp_w="${wifi_rules_db}.tmp"
    : > "${tmp_w}"
    while IFS='|' read -r s_b64 r_sub; do
      [ -z "${s_b64}" ] && continue
      [ "${r_sub}" = "${target_id}" ] && continue
      printf '%s|%s\n' "${s_b64}" "${r_sub}" >> "${tmp_w}"
    done < "${wifi_rules_db}"
    mv -f "${tmp_w}" "${wifi_rules_db}"
  fi

  json_ok "订阅已删除"
}

# 按当前网络规则自动切换订阅
# $1 可选: "force" 跳过防抖冷却（供 WebUI 手动触发）
cmd_auto_switch() {
  local mode="$1"
  load_net_rules_cfg

  if [ "${auto_switch_enabled}" != "true" ]; then
    if [ "${mode}" = "force" ]; then
      json_ok "按网络自动切换未开启"
    fi
    return 0
  fi

  detect_network
  # 后台触发时，若刚连上 WiFi 尚未获取到 SSID，等待重试最多 3 次
  if [ "${mode}" != "force" ] && [ "${NET_TYPE}" = "wifi" ] && [ -z "${NET_SSID}" ]; then
    local retry=0
    while [ "${retry}" -lt 3 ]; do
      sleep 2
      detect_network
      [ -n "${NET_SSID}" ] && break
      retry=$((retry + 1))
    done
  fi

  local target_id=""
  local reason=""

  if [ "${NET_TYPE}" = "wifi" ]; then
    # 1. 优先匹配指定 WiFi SSID
    if [ -n "${NET_SSID}" ] && [ -f "${wifi_rules_db}" ]; then
      local cur_ssid_b64
      cur_ssid_b64="$(b64_encode "${NET_SSID}")"
      while IFS='|' read -r s_b64 r_sub; do
        [ -z "${s_b64}" ] && continue
        if [ "${s_b64}" = "${cur_ssid_b64}" ]; then
          target_id="${r_sub}"
          reason="WiFi(${NET_SSID})"
          break
        fi
      done < "${wifi_rules_db}"
    fi
    # 2. 回退通用 WiFi 默认订阅
    if [ -z "${target_id}" ] && [ -n "${wifi_default_sub_id}" ]; then
      target_id="${wifi_default_sub_id}"
      reason="默认WiFi(${NET_SSID:-未知})"
    fi
  else
    # 移动流量
    if [ -n "${mobile_sub_id}" ]; then
      target_id="${mobile_sub_id}"
      reason="移动流量"
    fi
  fi

  if [ -z "${target_id}" ]; then
    if [ "${mode}" = "force" ]; then
      json_ok "当前网络（${NET_TYPE}${NET_SSID:+: ${NET_SSID}}）未配置自动切换规则"
    fi
    return 0
  fi

  if ! sub_exists "${target_id}"; then
    autoswitch_log "规则目标订阅不存在: ${target_id} (${reason})"
    if [ "${mode}" = "force" ]; then
      json_err "匹配到的目标订阅已不存在，请重新配置"
    fi
    return 1
  fi

  local cur_active=""
  [ -f "${active_file}" ] && cur_active="$(busybox tr -d '\r\n' < "${active_file}")"
  if [ "${cur_active}" = "${target_id}" ]; then
    if [ "${mode}" = "force" ]; then
      json_ok "当前已是匹配 ${reason} 的订阅，无需切换"
    fi
    return 0
  fi

  if do_switch_internal "${target_id}"; then
    autoswitch_log "[自动切换] ${reason} -> ${SWITCHED_NAME} (${target_id})"
    if [ "${mode}" = "force" ]; then
      json_ok "已按 ${reason} 自动切换到：${SWITCHED_NAME}"
    fi
    return 0
  else
    autoswitch_log "[切换失败] ${reason} -> ${target_id}"
    if [ "${mode}" = "force" ]; then
      json_err "自动切换失败，请检查订阅文件"
    fi
    return 1
  fi
}

cmd_set_net_config() {
  local enabled="$1"
  local mob_id="$2"
  local wifi_id="$3"

  [ "${enabled}" = "true" ] || enabled="false"
  [ "${mob_id}" = "none" ] && mob_id=""
  [ "${wifi_id}" = "none" ] && wifi_id=""

  auto_switch_enabled="${enabled}"
  mobile_sub_id="${mob_id}"
  wifi_default_sub_id="${wifi_id}"
  save_net_rules_cfg

  if [ "${auto_switch_enabled}" = "true" ]; then
    cmd_auto_switch "force"
  else
    json_ok "网络自动切换规则已保存（已关闭自动切换）"
  fi
}

cmd_add_wifi_rule() {
  local ssid_b64="$1"
  local target_sub="$2"
  [ -z "${ssid_b64}" ] && json_err "WiFi 名称不能为空"
  [ -z "${target_sub}" ] && json_err "请选择要绑定的订阅"

  local ssid
  ssid="$(b64_decode "${ssid_b64}" | busybox sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  [ -z "${ssid}" ] && json_err "WiFi 名称不能为空"

  if ! sub_exists "${target_sub}"; then
    json_err "所选订阅不存在"
  fi

  local clean_ssid_b64
  clean_ssid_b64="$(b64_encode "${ssid}")"

  local tmp_w="${wifi_rules_db}.tmp"
  : > "${tmp_w}"
  if [ -f "${wifi_rules_db}" ]; then
    while IFS='|' read -r s_b64 r_sub; do
      [ -z "${s_b64}" ] && continue
      [ "${s_b64}" = "${clean_ssid_b64}" ] && continue
      printf '%s|%s\n' "${s_b64}" "${r_sub}" >> "${tmp_w}"
    done < "${wifi_rules_db}"
  fi
  printf '%s|%s\n' "${clean_ssid_b64}" "${target_sub}" >> "${tmp_w}"
  mv -f "${tmp_w}" "${wifi_rules_db}"

  # 如果自动切换已开启且当前正好连着此 WiFi，立刻生效
  load_net_rules_cfg
  if [ "${auto_switch_enabled}" = "true" ]; then
    cmd_auto_switch "force"
  else
    json_ok "已添加 WiFi「${ssid}」的专属规则"
  fi
}

cmd_del_wifi_rule() {
  local ssid_b64="$1"
  [ -z "${ssid_b64}" ] && json_err "缺少 WiFi 名称"
  [ ! -f "${wifi_rules_db}" ] && json_ok "规则已删除"

  local ssid clean_ssid_b64
  ssid="$(b64_decode "${ssid_b64}")"
  clean_ssid_b64="$(b64_encode "${ssid}")"

  local tmp_w="${wifi_rules_db}.tmp"
  : > "${tmp_w}"
  while IFS='|' read -r s_b64 r_sub; do
    [ -z "${s_b64}" ] && continue
    [ "${s_b64}" = "${clean_ssid_b64}" ] && continue
    printf '%s|%s\n' "${s_b64}" "${r_sub}" >> "${tmp_w}"
  done < "${wifi_rules_db}"
  mv -f "${tmp_w}" "${wifi_rules_db}"

  json_ok "已删除 WiFi「${ssid}」规则"
}

cmd_toggle_service() {
  local svc_log="${box_run}/service_action.log"
  if [ ! -f "${box_dir}/scripts/box.service" ]; then
    json_err "未找到服务脚本 (${box_dir}/scripts/box.service)"
  fi

  if is_running; then
    /system/bin/sh "${box_dir}/scripts/box.iptables" disable </dev/null >"${svc_log}" 2>&1
    /system/bin/sh "${box_dir}/scripts/box.service" stop </dev/null >>"${svc_log}" 2>&1
    sleep 1
    if is_running; then
      json_err "停止服务失败，请查看 ${svc_log}"
    fi
    json_ok "Box Pro 代理服务已停止"
  else
    if is_original_box_running; then
      json_err "检测到原版 Box 正在运行，两套代理不能同时开启！请先点击上方「停止原版 Box」。"
    fi
    ensure_mihomo_providers_valid
    /system/bin/sh "${box_dir}/scripts/box.service" start </dev/null >"${svc_log}" 2>&1
    /system/bin/sh "${box_dir}/scripts/box.iptables" enable </dev/null >>"${svc_log}" 2>&1

    local wait_i=0
    while [ "${wait_i}" -lt 4 ]; do
      if is_running; then
        (sleep 2; /system/bin/sh "${scripts_dir}/sub_manager.sh" night_check </dev/null >/dev/null 2>&1 || true) &
        json_ok "Box Pro 代理服务已启动"
        return 0
      fi
      sleep 1
      wait_i=$((wait_i + 1))
    done

    local err_hint=""
    if [ -f "${svc_log}" ]; then
      err_hint="$(busybox grep -iE 'Error|失败|未找到|not found|invalid|fatal' "${svc_log}" 2>/dev/null | busybox tail -n 1)"
    fi
    if [ -z "${err_hint}" ] && [ -f "${box_run}/runs.log" ]; then
      err_hint="$(busybox grep -iE 'Error|失败|未找到' "${box_run}/runs.log" 2>/dev/null | busybox tail -n 1)"
    fi
    if [ -z "${err_hint}" ]; then
      err_hint="请检查是否已下载 ${bin_name} 内核及配置文件是否有效"
    fi
    json_err "启动失败：${err_hint}"
  fi
}

cmd_stop_original_box() {
  if [ -f "/data/adb/box/scripts/box.iptables" ]; then
    /system/bin/sh "/data/adb/box/scripts/box.iptables" disable </dev/null >/dev/null 2>&1 || true
  fi
  if [ -f "/data/adb/box/scripts/box.service" ]; then
    /system/bin/sh "/data/adb/box/scripts/box.service" stop </dev/null >/dev/null 2>&1 || true
  fi
  sleep 1
  if is_original_box_running; then
    json_err "未能完全停止原版 Box，请在 KernelSU 中手动关闭原版 Box"
  fi
  json_ok "原版 Box 已停止，现在可以启动 Box Pro"
}

cmd_download_kernel_start() {
  local target_core="${1:-${bin_name}}"
  case "${target_core}" in
    mihomo|sing-box|xray|v2fly|hysteria) ;;
    *) target_core="${bin_name}" ;;
  esac

  local prog_file="${box_run}/dl_progress.json"
  local dl_log="${box_run}/kernel_dl.log"
  local pid_file="${box_run}/kernel_dl.pid"

  if [ -f "${pid_file}" ]; then
    local old_pid
    old_pid="$(cat "${pid_file}" 2>/dev/null)"
    if [ -n "${old_pid}" ] && [ -d "/proc/${old_pid}" ]; then
      json_ok "已有下载任务正在进行中"
      return 0
    fi
  fi

  if [ -f "${box_dir}/settings.ini" ]; then
    busybox sed -i 's/^use_ghproxy=.*/use_ghproxy="true"/' "${box_dir}/settings.ini" 2>/dev/null || true
    if [ "${target_core}" != "${bin_name}" ]; then
      busybox sed -i "s/^bin_name=.*/bin_name=\"${target_core}\"/" "${box_dir}/settings.ini" 2>/dev/null || true
    fi
  fi
  [ -f "${box_dir}/bin/curl" ] && chmod 755 "${box_dir}/bin/curl" 2>/dev/null || true

  printf '{"state":"starting","percent":2,"downloaded_kb":0,"total_kb":0,"speed_kbs":0,"source":"","stage":"正在获取 %s 版本并连接下载源...","error":""}\n' \
    "$(json_escape "${target_core}")" > "${prog_file}"

  (
    printf '%s\n' "$$" > "${pid_file}"
    PROGRESS_JSON="${prog_file}" /system/bin/sh "${box_dir}/scripts/box.tool" upkernel "${target_core}" </dev/null >"${dl_log}" 2>&1
    rc=$?
    if [ "${rc}" -eq 0 ] && [ -x "${box_dir}/bin/${target_core}" ]; then
      printf '{"state":"done","percent":100,"downloaded_kb":0,"total_kb":0,"speed_kbs":0,"source":"","stage":"%s 内核下载并安装成功！","error":""}\n' \
        "$(json_escape "${target_core}")" > "${prog_file}.tmp" && mv -f "${prog_file}.tmp" "${prog_file}"
    else
      err_line="$(busybox grep -iE 'Error|Warn|失败|curl exit|wget|syntax|not found' "${dl_log}" 2>/dev/null | busybox tail -n 1)"
      [ -z "${err_line}" ] && err_line="$(busybox tail -n 1 "${dl_log}" 2>/dev/null)"
      [ -z "${err_line}" ] && err_line="下载失败 (exit=${rc})"
      printf '{"state":"error","percent":0,"downloaded_kb":0,"total_kb":0,"speed_kbs":0,"source":"","stage":"下载失败","error":"%s"}\n' \
        "$(json_escape "${err_line}")" > "${prog_file}.tmp" && mv -f "${prog_file}.tmp" "${prog_file}"
    fi
    rm -f "${pid_file}"
  ) </dev/null >/dev/null 2>&1 &

  json_ok "已开始下载 ${target_core} 内核"
}

cmd_download_progress() {
  local prog_file="${box_run}/dl_progress.json"
  if [ -f "${prog_file}" ] && [ -s "${prog_file}" ]; then
    local raw
    raw="$(busybox tr -d '\r\n' < "${prog_file}")"
    printf '{"ok":true,"progress":%s}\n' "${raw}"
  else
    printf '{"ok":true,"progress":{"state":"idle","percent":0,"downloaded_kb":0,"total_kb":0,"speed_kbs":0,"source":"","stage":"","error":""}}\n'
  fi
}

cmd_download_kernel() {
  cmd_download_kernel_start "$1"
}

cmd_install_zashboard() {
  if /system/bin/sh "${box_dir}/scripts/box.tool" upxui </dev/null >/dev/null 2>&1; then
    json_ok "Zashboard 面板已下载/更新完成"
  else
    json_err "Zashboard 下载失败，请检查网络连接"
  fi
}

cmd_open_browser() {
  if [ -x "${scripts_dir}/webui.service" ]; then
    "${scripts_dir}/webui.service" start >/dev/null 2>&1 || true
  fi
  if command -v am >/dev/null 2>&1; then
    am start -a android.intent.action.VIEW -d "http://127.0.0.1:9099/?add_shortcut=1" >/dev/null 2>&1
    json_ok "正在用浏览器打开面板，请在浏览器菜单点击「添加到主屏幕」"
  else
    json_err "未找到 am 命令，请手动在浏览器打开 http://127.0.0.1:9099/"
  fi
}

# ══════════════════════════════════════════════════
# 夜间校园网免费直连（北京时间 00:00 - 06:00 国内域名/IP 自动切 DIRECT）
# ══════════════════════════════════════════════════

urlencode_utf8() {
  printf '%s' "$1" | busybox od -An -tx1 -v | busybox tr -s ' \n' ' ' | busybox awk '{for(i=1;i<=NF;i++) printf "%%%s", toupper($i)}'
}

get_beijing_hour() {
  local h
  h="$(TZ='UTC-8' date +%H 2>/dev/null)"
  h="${h#0}"
  [ -z "${h}" ] && h=0
  printf '%s' "${h}"
}

get_beijing_hm() {
  TZ='UTC-8' date +%H:%M 2>/dev/null || date +%H:%M
}

load_night_cfg() {
  night_enabled="true"
  night_start_hour="0"
  night_end_hour="6"
  night_net_scope="all"
  night_wifi_ssid_b64=""
  night_keywords_b64=""
  if [ -f "${night_cfg}" ]; then
    # shellcheck disable=SC1090
    . "${night_cfg}"
  fi
  night_start_hour="${night_start_hour#0}"; [ -z "${night_start_hour}" ] && night_start_hour=0
  night_end_hour="${night_end_hour#0}"; [ -z "${night_end_hour}" ] && night_end_hour=0
}

save_night_cfg() {
  cat > "${night_cfg}" <<EOF
night_enabled="${night_enabled}"
night_start_hour="${night_start_hour}"
night_end_hour="${night_end_hour}"
night_net_scope="${night_net_scope}"
night_wifi_ssid_b64="${night_wifi_ssid_b64}"
night_keywords_b64="${night_keywords_b64}"
EOF
}

get_effective_night_keywords() {
  local kw=""
  if [ -n "${night_keywords_b64}" ]; then
    kw="$(b64_decode "${night_keywords_b64}" | busybox sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
  fi
  [ -z "${kw}" ] && kw="${DEFAULT_NIGHT_KEYWORDS}"
  printf '%s' "${kw}"
}

is_in_night_window() {
  local h s e
  h="$(get_beijing_hour)"
  s="${night_start_hour}"
  e="${night_end_hour}"
  if [ "${s}" -lt "${e}" ] 2>/dev/null; then
    [ "${h}" -ge "${s}" ] && [ "${h}" -lt "${e}" ] && return 0
  elif [ "${s}" -gt "${e}" ] 2>/dev/null; then
    { [ "${h}" -ge "${s}" ] || [ "${h}" -lt "${e}" ]; } && return 0
  fi
  return 1
}

night_network_matches() {
  case "${night_net_scope}" in
    all|"") return 0 ;;
    wifi)
      detect_network
      [ "${NET_TYPE}" = "wifi" ] && return 0
      return 1
      ;;
    ssid)
      detect_network
      [ "${NET_TYPE}" = "wifi" ] || return 1
      local target_ssid
      target_ssid="$(b64_decode "${night_wifi_ssid_b64}")"
      [ -n "${target_ssid}" ] && [ "${NET_SSID}" = "${target_ssid}" ] && return 0
      return 1
      ;;
    *) return 0 ;;
  esac
}

# 查询 Mihomo Clash API 返回所有 Selector 策略组（格式：group_name|current_now）
list_mihomo_selector_groups() {
  [ "${bin_name}" = "mihomo" ] || return 0
  is_running || return 0
  get_controller_info
  local curl_bin
  curl_bin="$(get_curl_bin)"
  [ -n "${curl_bin}" ] || return 0

  local tmp_json="${box_run}/state/clash_proxies.json"
  if [ -n "${CTRL_SECRET}" ]; then
    "${curl_bin}" -s --connect-timeout 2 --max-time 4 -H "Authorization: Bearer ${CTRL_SECRET}" "http://${CTRL_HOST_PORT}/proxies" -o "${tmp_json}" 2>/dev/null
  else
    "${curl_bin}" -s --connect-timeout 2 --max-time 4 "http://${CTRL_HOST_PORT}/proxies" -o "${tmp_json}" 2>/dev/null
  fi
  [ -s "${tmp_json}" ] || return 0

  local yq_bin
  yq_bin="$(get_yq_bin)"
  if [ -n "${yq_bin}" ]; then
    local yq_out
    yq_out="$("${yq_bin}" -p=json '.proxies[] | select(.type == "Selector") | .name + "|" + (.now // "")' "${tmp_json}" 2>/dev/null)"
    if [ -n "${yq_out}" ]; then
      printf '%s\n' "${yq_out}"
      rm -f "${tmp_json}"
      return 0
    fi
  fi

  # 无 yq 兜底：通用 JSON 分块解析，不受字段顺序影响
  busybox awk '
    {
      txt = txt $0
    }
    END {
      n = split(txt, parts, /\},"/ )
      for (i = 1; i <= n; i++) {
        seg = parts[i]
        if (index(seg, "\"type\":\"Selector\"") == 0) continue
        name = ""; now = ""
        if (match(seg, /"name":"[^"]*"/)) {
          name = substr(seg, RSTART + 8, RLENGTH - 9)
        }
        if (match(seg, /"now":"[^"]*"/)) {
          now = substr(seg, RSTART + 7, RLENGTH - 8)
        }
        if (name != "" && name != "GLOBAL") {
          print name "|" now
        }
      }
    }
  ' "${tmp_json}" 2>/dev/null
  rm -f "${tmp_json}"
}

match_night_group_name() {
  local gname="$1"
  local kw_csv="$2"
  busybox awk -v g="${gname}" -v kws="${kw_csv}" '
    BEGIN {
      gl = tolower(g)
      n = split(kws, arr, ",")
      for (i = 1; i <= n; i++) {
        k = arr[i]
        gsub(/^[[:space:]]+|[[:space:]]+$/, "", k)
        if (k != "" && index(gl, tolower(k)) > 0) {
          exit 0
        }
      }
      exit 1
    }
  '
}

put_mihomo_group_choice() {
  local gname="$1"
  local target_node="$2"
  get_controller_info
  local curl_bin
  curl_bin="$(get_curl_bin)"
  [ -n "${curl_bin}" ] || return 1

  local enc_name esc_node code
  enc_name="$(urlencode_utf8 "${gname}")"
  esc_node="$(json_escape "${target_node}")"

  if [ -n "${CTRL_SECRET}" ]; then
    code="$("${curl_bin}" -s --connect-timeout 2 --max-time 5 -o /dev/null -w '%{http_code}' -X PUT \
      -H "Content-Type: application/json" \
      -H "Authorization: Bearer ${CTRL_SECRET}" \
      -d "{\"name\":\"${esc_node}\"}" \
      "http://${CTRL_HOST_PORT}/proxies/${enc_name}" 2>/dev/null)"
  else
    code="$("${curl_bin}" -s --connect-timeout 2 --max-time 5 -o /dev/null -w '%{http_code}' -X PUT \
      -H "Content-Type: application/json" \
      -d "{\"name\":\"${esc_node}\"}" \
      "http://${CTRL_HOST_PORT}/proxies/${enc_name}" 2>/dev/null)"
  fi
  [ "${code}" = "204" ] || [ "${code}" = "200" ]
}

save_day_choice() {
  local gname="$1"
  local prev_node="$2"
  [ -z "${gname}" ] && return 0
  [ -z "${prev_node}" ] && return 0
  [ "${prev_node}" = "DIRECT" ] && return 0

  local g_b64 n_b64 tmp_f="${night_saved_db}.tmp"
  g_b64="$(b64_encode "${gname}")"
  n_b64="$(b64_encode "${prev_node}")"
  : > "${tmp_f}"
  if [ -f "${night_saved_db}" ]; then
    while IFS='|' read -r og on; do
      [ -z "${og}" ] && continue
      [ "${og}" = "${g_b64}" ] && continue
      printf '%s|%s\n' "${og}" "${on}" >> "${tmp_f}"
    done < "${night_saved_db}"
  fi
  printf '%s|%s\n' "${g_b64}" "${n_b64}" >> "${tmp_f}"
  mv -f "${tmp_f}" "${night_saved_db}"
}

get_saved_day_choice() {
  local gname="$1"
  [ -f "${night_saved_db}" ] || return 1
  local g_b64
  g_b64="$(b64_encode "${gname}")"
  while IFS='|' read -r og on; do
    if [ "${og}" = "${g_b64}" ]; then
      b64_decode "${on}"
      return 0
    fi
  done < "${night_saved_db}"
  return 1
}

apply_night_enter() {
  local kw_txt="$1"
  local switched=0
  local matched=0
  local switched_names=""
  local gname gnow

  while IFS='|' read -r gname gnow; do
    [ -z "${gname}" ] && continue
    if match_night_group_name "${gname}" "${kw_txt}"; then
      matched=$((matched + 1))
      if [ "${gnow}" != "DIRECT" ]; then
        save_day_choice "${gname}" "${gnow}"
        if put_mihomo_group_choice "${gname}" "DIRECT"; then
          switched=$((switched + 1))
          switched_names="${switched_names:+${switched_names}、}${gname}"
        fi
      fi
    fi
  done <<EOF
$(list_mihomo_selector_groups)
EOF

  printf 'night\n' > "${night_state_file}"
  if [ "${switched}" -gt 0 ]; then
    autoswitch_log "[夜间直连] 北京时间 $(get_beijing_hm) 已切为 DIRECT：${switched_names}"
  fi
  NIGHT_MATCHED="${matched}"
  NIGHT_SWITCHED="${switched}"
  NIGHT_NAMES="${switched_names}"
}

apply_night_exit() {
  local kw_txt="$1"
  local restored=0
  local restored_names=""
  local gname gnow prev_node

  while IFS='|' read -r gname gnow; do
    [ -z "${gname}" ] && continue
    if match_night_group_name "${gname}" "${kw_txt}"; then
      prev_node="$(get_saved_day_choice "${gname}")"
      if [ -n "${prev_node}" ] && [ "${prev_node}" != "DIRECT" ] && [ "${gnow}" = "DIRECT" ]; then
        if put_mihomo_group_choice "${gname}" "${prev_node}"; then
          restored=$((restored + 1))
          restored_names="${restored_names:+${restored_names}、}${gname}→${prev_node}"
        fi
      fi
    fi
  done <<EOF
$(list_mihomo_selector_groups)
EOF

  printf 'day\n' > "${night_state_file}"
  if [ "${restored}" -gt 0 ]; then
    autoswitch_log "[日间恢复] 北京时间 $(get_beijing_hm) 已恢复白天节点：${restored_names}"
  fi
  NIGHT_RESTORED="${restored}"
  NIGHT_NAMES="${restored_names}"
}

cmd_night_check() {
  local mode="$1"
  load_night_cfg
  local kw_txt
  kw_txt="$(get_effective_night_keywords)"

  if ! is_running || [ "${bin_name}" != "mihomo" ]; then
    if [ "${mode}" = "force" ] || [ "${mode}" = "enter" ] || [ "${mode}" = "exit" ]; then
      json_err "代理服务未运行（或当前核心不是 mihomo），无法切换策略组"
    fi
    return 0
  fi

  if [ "${mode}" = "enter" ]; then
    apply_night_enter "${kw_txt}"
    if [ "${NIGHT_MATCHED}" -eq 0 ]; then
      json_err "未找到匹配「${kw_txt}」的国内代理组，请检查关键词设置"
    elif [ "${NIGHT_SWITCHED}" -gt 0 ]; then
      json_ok "测试成功：已将「${NIGHT_NAMES}」切换为 DIRECT（原白天节点已自动记住）"
    else
      json_ok "匹配的 ${NIGHT_MATCHED} 个国内代理组当前已是 DIRECT"
    fi
    return 0
  fi

  if [ "${mode}" = "exit" ]; then
    apply_night_exit "${kw_txt}"
    if [ "${NIGHT_RESTORED}" -gt 0 ]; then
      json_ok "已恢复白天节点：${NIGHT_NAMES}"
    else
      json_ok "当前无需恢复（代理组已非 DIRECT 或暂无记住的白天节点）"
    fi
    return 0
  fi

  local cur_state="day"
  [ -f "${night_state_file}" ] && cur_state="$(busybox tr -d '\r\n ' < "${night_state_file}")"

  if [ "${night_enabled}" != "true" ]; then
    if [ "${cur_state}" = "night" ]; then
      apply_night_exit "${kw_txt}"
    fi
    if [ "${mode}" = "force" ]; then
      json_ok "夜间直连已关闭"
    fi
    return 0
  fi

  if is_in_night_window && night_network_matches; then
    apply_night_enter "${kw_txt}"
    if [ "${mode}" = "force" ]; then
      if [ "${NIGHT_SWITCHED}" -gt 0 ]; then
        json_ok "当前处于北京时间夜间免费时段，已切换为 DIRECT：${NIGHT_NAMES}"
      else
        json_ok "当前处于北京时间夜间免费时段（国内代理组已是 DIRECT）"
      fi
    fi
  else
    if [ "${cur_state}" = "night" ]; then
      apply_night_exit "${kw_txt}"
      if [ "${mode}" = "force" ]; then
        json_ok "当前处于日间时段，已恢复白天节点：${NIGHT_NAMES:-完成}"
      fi
    else
      if [ "${mode}" = "force" ]; then
        json_ok "规则已保存！当前北京时间 $(get_beijing_hm)，不在 ${night_start_hour}:00-${night_end_hour}:00 夜间时段"
      fi
    fi
  fi
}

cmd_set_night_config() {
  local en="$1"
  local shour="$2"
  local ehour="$3"
  local scope="$4"
  local ssid_b64="$5"
  local kw_b64="$6"

  [ "${en}" = "true" ] || en="false"
  shour="$(printf '%s' "${shour}" | busybox sed 's/[^0-9]//g')"
  ehour="$(printf '%s' "${ehour}" | busybox sed 's/[^0-9]//g')"
  shour="${shour#0}"; [ -z "${shour}" ] && shour=0
  ehour="${ehour#0}"; [ -z "${ehour}" ] && ehour=6
  [ "${shour}" -gt 23 ] 2>/dev/null && shour=0
  [ "${ehour}" -gt 23 ] 2>/dev/null && ehour=6
  [ "${shour}" -eq "${ehour}" ] && json_err "开始时间和结束时间不能相同"

  case "${scope}" in
    all|wifi|ssid) ;;
    *) scope="all" ;;
  esac

  night_enabled="${en}"
  night_start_hour="${shour}"
  night_end_hour="${ehour}"
  night_net_scope="${scope}"
  night_wifi_ssid_b64="${ssid_b64}"
  night_keywords_b64="${kw_b64}"
  save_night_cfg

  if is_running && [ "${bin_name}" = "mihomo" ]; then
    cmd_night_check "force"
  else
    json_ok "夜间直连规则已保存（北京时间 ${shour}:00 - ${ehour}:00）"
  fi
}

case "$1" in
  status)                cmd_status ;;
  add)                   cmd_add "$2" "$3" ;;
  rename)                cmd_rename "$2" "$3" ;;
  switch)                cmd_switch "$2" ;;
  update)                cmd_update "$2" ;;
  delete)                cmd_delete "$2" ;;
  auto_switch)           cmd_auto_switch "$2" ;;
  set_net_config)        cmd_set_net_config "$2" "$3" "$4" ;;
  add_wifi_rule)         cmd_add_wifi_rule "$2" "$3" ;;
  del_wifi_rule)         cmd_del_wifi_rule "$2" ;;
  night_check)           cmd_night_check "$2" ;;
  set_night_config)      cmd_set_night_config "$2" "$3" "$4" "$5" "$6" "$7" ;;
  toggle_service)        cmd_toggle_service ;;
  stop_original_box)     cmd_stop_original_box ;;
  download_kernel)       cmd_download_kernel "$2" ;;
  download_kernel_start) cmd_download_kernel_start "$2" ;;
  download_progress)     cmd_download_progress ;;
  install_zashboard)     cmd_install_zashboard ;;
  open_browser)          cmd_open_browser ;;
  *)                     json_err "未知操作: $1" ;;
esac
