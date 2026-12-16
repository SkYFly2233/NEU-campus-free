#!/system/bin/sh

scripts_dir="${0%/*}"

user_agent="box_sub_pro"
source /data/adb/box_pro/settings.ini
export PATH="${bin_dir}:/data/adb/box_pro/bin:/data/adb/box/bin:/data/adb/ksu/bin:/data/adb/ap/bin:/data/adb/magisk:$PATH:/system/bin"

# 使用 settings.ini 中提供的 log()
TOOL_LOG="${box_run}/tool.log"
busybox mkdir -p "$(dirname "$TOOL_LOG")"
box_log="$TOOL_LOG"

# 构造纯 IPv4 的 Android DNS 列表（过滤 IPv6 避免 c-ares 格式报错）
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

# 优先使用系统/KSU 原生 curl（直连 Android Bionic DNS），没有再用内置静态 curl
find_working_curl() {
  local c
  for c in "/system/bin/curl" "/vendor/bin/curl" "/data/adb/ksu/bin/curl" "/data/adb/ap/bin/curl" "/data/adb/magisk/curl" "${bin_dir}/curl" "/data/adb/box_pro/bin/curl" "$(command -v curl 2>/dev/null)"; do
    if [ -n "$c" ] && [ -x "$c" ]; then
      if "$c" --version >/dev/null 2>&1; then
        printf '%s' "$c"
        return 0
      fi
    fi
  done
  return 1
}

curl_supports_dns_servers() {
  local c="$1"
  [ -n "$c" ] && "$c" --version 2>/dev/null | busybox grep -qi 'c-ares'
}

# 设置 GitHub API 访问配置
setup_github_api() {
  CURL_BIN="$(find_working_curl)"
  CURL_DNS_OPT=""
  if [ -n "${CURL_BIN}" ] && curl_supports_dns_servers "${CURL_BIN}"; then
    CURL_DNS_OPT="--dns-servers $(get_android_dns_list)"
  fi
  rev1="busybox wget --no-check-certificate -qO-"
  if [ -n "${CURL_BIN}" ]; then
    rev1="\"${CURL_BIN}\" ${CURL_DNS_OPT} --insecure -sL --connect-timeout 10 --max-time 20"
  fi
  if [ -n "$githubtoken" ]; then
    if [ -n "${CURL_BIN}" ]; then
      rev1="\"${CURL_BIN}\" ${CURL_DNS_OPT} --insecure -sL --connect-timeout 10 --max-time 20 -H \"Authorization: token ${githubtoken}\""
    else
      rev1="busybox wget --no-check-certificate -qO- --header=\"Authorization: token ${githubtoken}\""
    fi
    log Debug "GitHub Token 已配置，将使用认证访问 GitHub API"
  else
    log Debug "未配置 GitHub Token，将使用匿名访问 GitHub API"
  fi
}

# 极速获取 GitHub 最新版本 tag（不跟随重定向，直接读 Location 响应头 <1秒，失败即用内置稳定版兜底，绝不卡死）
github_latest_tag() {
  local repo="$1"
  local fallback="$2"
  local ver=""
  local curl_bin
  curl_bin="$(find_working_curl)"
  local dns_arg=""
  if [ -n "${curl_bin}" ] && curl_supports_dns_servers "${curl_bin}"; then
    dns_arg="$(get_android_dns_list)"
  fi

  local probe_urls=""
  if [ "${use_ghproxy}" = "true" ] && [ -n "${url_ghproxy}" ]; then
    probe_urls="${url_ghproxy}/https://github.com/${repo}/releases/latest
https://gh-proxy.com/https://github.com/${repo}/releases/latest
https://github.com/${repo}/releases/latest"
  else
    probe_urls="https://github.com/${repo}/releases/latest
https://ghfast.top/https://github.com/${repo}/releases/latest"
  fi

  if [ -n "${curl_bin}" ]; then
    local pu
    for pu in ${probe_urls}; do
      [ -z "${pu}" ] && continue
      local loc=""
      if [ -n "${dns_arg}" ]; then
        loc="$("${curl_bin}" --dns-servers "${dns_arg}" -sI -k --connect-timeout 4 --max-time 6 "${pu}" 2>/dev/null | busybox awk 'tolower($1)=="location:" {print $2; exit}' | busybox tr -d '\r\n')"
      else
        loc="$("${curl_bin}" -sI -k --connect-timeout 4 --max-time 6 "${pu}" 2>/dev/null | busybox awk 'tolower($1)=="location:" {print $2; exit}' | busybox tr -d '\r\n')"
      fi
      case "${loc}" in
        */releases/tag/*)
          ver="${loc##*/releases/tag/}"
          ver="${ver%%\?*}"
          [ -n "${ver}" ] && break
          ;;
      esac
    done
  fi

  if [ -z "${ver}" ] && [ -n "${fallback}" ]; then
    log Warn "未能快速获取 ${repo} 最新版本，使用内置稳定版: ${fallback}"
    ver="${fallback}"
  fi

  printf '%s' "${ver}"
}

mask_url() {
  local u="$1"
  echo "$u" | sed -E 's#^([a-zA-Z][a-zA-Z0-9+.-]*://)?([^/]+).*$#\1\2/***#'
}

# 启动提示
divider() {
  [ -n "$box_log" ] && log Info "----------------------------------------" >/dev/null
}
trap divider EXIT
log Info "执行命令: $0 $@"

# 更新文件
upfile() {
  local file="$1"
  local update_url="$2"
  local custom_ua="$3" # 接收自定义 User-Agent
  local current_ua

  # 如果提供了自定义 UA, 则使用它; 否则使用全局默认值
  if [ -n "${custom_ua}" ]; then
    current_ua="${custom_ua}"
  else
    current_ua="${user_agent}"
  fi

  local file_bak="${file}.bak"
  [ -f "${file}" ] && mv "${file}" "${file_bak}"

  local raw_url="${update_url}"
  local url_list=""

  # 构造候选下载地址（100% 兼容 Android mksh，不用 local arr=()）
  case "${raw_url}" in
    https://github.com/*|https://raw.githubusercontent.com/*|https://gist.github.com/*|https://gist.githubusercontent.com/*)
      if [ "${use_ghproxy}" = "true" ]; then
        [ -n "${url_ghproxy}" ] && url_list="${url_ghproxy}/${raw_url}"
        if [ "${url_ghproxy}" != "https://gh-proxy.com" ]; then
          url_list="${url_list}
https://gh-proxy.com/${raw_url}"
        fi
        if [ "${url_ghproxy}" != "https://ghproxy.net" ]; then
          url_list="${url_list}
https://ghproxy.net/${raw_url}"
        fi
        url_list="${url_list}
${raw_url}"
      else
        url_list="${raw_url}
https://ghfast.top/${raw_url}
https://gh-proxy.com/${raw_url}"
      fi
      ;;
    *)
      url_list="${raw_url}"
      ;;
  esac

  local curl_bin
  curl_bin="$(find_working_curl)"
  local dns_arg=""
  if [ -n "${curl_bin}" ] && curl_supports_dns_servers "${curl_bin}"; then
    dns_arg="$(get_android_dns_list)"
  fi

  local download_ok="false"
  local try_url
  local last_err=""

  for try_url in ${url_list}; do
    [ -z "${try_url}" ] && continue
    log_url="${try_url}"
    if [ "${LOG_MASK_URL}" = "mask" ]; then
      log_url="$(mask_url "${try_url}")"
    fi
    log Info "开始下载: ${log_url}"
    log Debug "保存到: ${file}"
    log Debug "使用 User-Agent: ${current_ua}"

    rm -f "${file}" "${file}.hdr" "${file}.httpcode" "${file}.rc" "${file}.err"
    local src_host
    src_host="$(printf '%s' "${try_url}" | busybox sed -E 's#^https?://([^/]+).*#\1#')"

    if [ "${SHOW_PROGRESS}" = "true" ]; then
      echo "正在连接 ${src_host} ..."
    fi
    if [ -n "${PROGRESS_JSON}" ]; then
      printf '{"state":"downloading","percent":1,"downloaded_kb":0,"total_kb":0,"speed_kbs":0,"source":"%s","stage":"正在连接 %s ..."}\n' \
        "${src_host}" "${src_host}" > "${PROGRESS_JSON}.tmp" 2>/dev/null \
        && mv -f "${PROGRESS_JSON}.tmp" "${PROGRESS_JSON}" 2>/dev/null
    fi

    if [ -n "${curl_bin}" ]; then
      local code_file="${file}.httpcode"
      local hdr_file="${file}.hdr"

      # 单次请求直接落盘响应头 (-D) 实时读取 Content-Length，省去多余 HEAD 往返；
      # 增加 --speed-limit 1024 --speed-time 15 防止死链接永久卡住
      (
        if [ -n "${dns_arg}" ]; then
          "${curl_bin}" --dns-servers "${dns_arg}" -L -s --insecure --connect-timeout 10 --speed-limit 1024 --speed-time 15 --max-time 180 -A "${current_ua}" -D "${hdr_file}" -o "${file}" -w "%{http_code}" "${try_url}" > "${code_file}" 2>"${file}.err"
        else
          "${curl_bin}" -L -s --insecure --connect-timeout 10 --speed-limit 1024 --speed-time 15 --max-time 180 -A "${current_ua}" -D "${hdr_file}" -o "${file}" -w "%{http_code}" "${try_url}" > "${code_file}" 2>"${file}.err"
        fi
        printf '%s\n' "$?" > "${file}.rc"
      ) </dev/null >/dev/null 2>&1 &
      local dl_pid=$!

      local prev_bytes=0
      local total_bytes=0
      while kill -0 "${dl_pid}" 2>/dev/null; do
        sleep 1
        if [ "${total_bytes}" -le 0 ] 2>/dev/null && [ -s "${hdr_file}" ]; then
          total_bytes="$(busybox awk 'tolower($1)=="content-length:" {gsub(/\r/,"",$2); val=$2} END {print val+0}' "${hdr_file}" 2>/dev/null)"
          [ -z "${total_bytes}" ] && total_bytes=0
        fi
        local cur_bytes=0
        if [ -f "${file}" ]; then
          cur_bytes="$(busybox wc -c < "${file}" 2>/dev/null | busybox tr -d ' ')"
          [ -z "${cur_bytes}" ] && cur_bytes=0
        fi
        local diff_bytes=$((cur_bytes - prev_bytes))
        [ "${diff_bytes}" -lt 0 ] && diff_bytes=0
        prev_bytes="${cur_bytes}"

        local cur_kb=$((cur_bytes / 1024))
        local tot_kb=$((total_bytes / 1024))
        local spd_kbs=$((diff_bytes / 1024))
        local pct=0
        if [ "${total_bytes}" -gt 0 ] 2>/dev/null; then
          pct=$((cur_bytes * 100 / total_bytes))
          [ "${pct}" -gt 99 ] && pct=99
        fi

        if [ -n "${PROGRESS_JSON}" ]; then
          printf '{"state":"downloading","percent":%s,"downloaded_kb":%s,"total_kb":%s,"speed_kbs":%s,"source":"%s","stage":"正在下载 (%s)..."}\n' \
            "${pct}" "${cur_kb}" "${tot_kb}" "${spd_kbs}" "${src_host}" "${src_host}" > "${PROGRESS_JSON}.tmp" 2>/dev/null \
            && mv -f "${PROGRESS_JSON}.tmp" "${PROGRESS_JSON}" 2>/dev/null
        fi
        if [ "${SHOW_PROGRESS}" = "true" ]; then
          if [ "${tot_kb}" -gt 0 ]; then
            echo "[进度] ${pct}% | ${cur_kb} KB / ${tot_kb} KB | 速度: ${spd_kbs} KB/s (${src_host})"
          elif [ "${cur_kb}" -gt 0 ]; then
            echo "[进度] 已下载 ${cur_kb} KB | 速度: ${spd_kbs} KB/s (${src_host})"
          fi
        fi
      done
      wait "${dl_pid}" 2>/dev/null

      curl_exit_code="$(cat "${file}.rc" 2>/dev/null || echo 1)"
      http_code="$(cat "${code_file}" 2>/dev/null || echo 000)"
      local curl_err_msg="$(cat "${file}.err" 2>/dev/null | busybox tr '\r\n' ' ')"
      rm -f "${code_file}" "${hdr_file}" "${file}.rc" "${file}.err"

      if [ "${curl_exit_code}" -eq 0 ] && [ "${http_code}" = "200" ] && [ -s "${file}" ]; then
        download_ok="true"
        break
      else
        last_err="curl exit=${curl_exit_code}, http=${http_code} ${curl_err_msg}"
        log Warn "curl 下载失败 (${last_err})，尝试下一个源..."
        [ "${SHOW_PROGRESS}" = "true" ] && echo "源 ${src_host} 失败 (${last_err})，切换下一个镜像..."
      fi
    else
      local wget_err
      wget_err="$(busybox wget --no-check-certificate -U "${current_ua}" -O "${file}" "${try_url}" 2>&1)"
      if [ $? -eq 0 ] && [ -s "${file}" ]; then
        download_ok="true"
        break
      else
        last_err="wget: ${wget_err:-不支持HTTPS或网络不可达}"
        log Warn "busybox wget 下载失败 (${last_err})，尝试下一个源..."
      fi
    fi
  done

  if [ "${download_ok}" != "true" ] || [ ! -s "${file}" ]; then
    log Error "所有下载源均失败 (${last_err})"
    [ -f "${file_bak}" ] && mv "${file_bak}" "${file}"
    return 1
  fi
  
  log Info "下载成功"
  rm -f "${file_bak}" 2>/dev/null
  return 0
}

# CN IPv4/IPv6 列表更新
is_box_running() {
  [ -f "${box_pid}" ] && kill -0 "$(<"${box_pid}" 2>/dev/null)" 2>/dev/null
}

reload_cnip_set() {
  local set_name="$1"
  local family="$2"
  local source_file="$3"
  local entries=0

  if [ ! -s "${source_file}" ]; then
    log Error "${set_name} 重写入失败: 文件不存在或为空"
    return 1
  fi

  if ! command -v ipset >/dev/null 2>&1; then
    log Warning "ipset 不可用，跳过 ${set_name} 重写入"
    return 1
  fi

  entries="$(busybox awk '!/^[[:space:]]*#/ && NF > 0 {count++} END {print count + 0}' "${source_file}" 2>/dev/null)"
  log Info "正在重写入 ${set_name}，条目=${entries}"

  if {
    echo "create ${set_name} hash:net family ${family} hashsize 8192 maxelem 65536 -exist"
    echo "flush ${set_name}"
    busybox awk -v set="${set_name}" '!/^[[:space:]]*#/ && NF > 0 {printf "add %s %s\n", set, $0}' "${source_file}"
  } | ipset restore -exist 2>/dev/null; then
    log Info "${set_name} 重写入完成"
    return 0
  fi

  log Error "${set_name} 重写入失败"
  return 1
}

reload_cnip_sets_after_update() {
  local updated_v4="$1"
  local updated_v6="$2"
  local ok="true"

  [ "${bypass_cn_ip}" = "true" ] || return 0
  is_box_running || return 0

  if [ "${updated_v4}" = "true" ] || [ "${updated_v6}" = "true" ]; then
    log Info "服务运行中且已启用 CNIP，正在重写入 ipset"
  fi

  if [ "${updated_v4}" = "true" ]; then
    reload_cnip_set cnip inet "${cn_ip_file}" || ok="false"
  fi

  if [ "${updated_v6}" = "true" ]; then
    reload_cnip_set cnip6 inet6 "${cn_ipv6_file}" || ok="false"
  fi

  [ "${ok}" = "true" ]
}

upcnip() {
  local attempted=0
  local success=0
  local updated_v4="false"
  local updated_v6="false"

  # IPv4
  if [ "${bypass_cn_ip}" = "true" ] && [ "${bypass_cn_ip_v4}" = "true" ]; then
    if [ -z "${cn_ip_url}" ] || [ -z "${cn_ip_file}" ]; then
      log Warning "cn_ip_url 或 cn_ip_file 未配置，跳过 IPv4"
    else
      attempted=$((attempted + 1))
      busybox mkdir -p "$(dirname "${cn_ip_file}")" >/dev/null 2>&1 || true
      log Info "下载 CN IPv4 列表 → ${cn_ip_file}"
      if upfile "${cn_ip_file}" "${cn_ip_url}"; then
        log Info "CN IPv4 列表更新完成"
        success=$((success + 1))
        updated_v4="true"
      else
        log Error "CN IPv4 列表更新失败"
      fi
    fi
  else
    log Debug "未启用 IPv4 CN 分流（bypass_cn_ip/bypass_cn_ip_v4=false），跳过下载"
  fi

  # IPv6
  if [ "${bypass_cn_ip}" = "true" ] && [ "${ipv6}" = "true" ] && [ "${bypass_cn_ip_v6}" = "true" ]; then
    if [ -z "${cn_ipv6_url}" ] || [ -z "${cn_ipv6_file}" ]; then
      log Warning "cn_ipv6_url 或 cn_ipv6_file 未配置，跳过 IPv6"
    else
      attempted=$((attempted + 1))
      busybox mkdir -p "$(dirname "${cn_ipv6_file}")" >/dev/null 2>&1 || true
      log Info "下载 CN IPv6 列表 → ${cn_ipv6_file}"
      if upfile "${cn_ipv6_file}" "${cn_ipv6_url}"; then
        log Info "CN IPv6 列表更新完成"
        success=$((success + 1))
        updated_v6="true"
      else
        log Error "CN IPv6 列表更新失败"
      fi
    fi
  else
    log Debug "未启用 IPv6 CN 分流或未开启 IPv6，跳过下载"
  fi

  if [ "${attempted}" -eq 0 ]; then
    log Info "未启用 CNIP 更新项，已跳过"
    return 0
  fi

  if [ "${success}" -ne "${attempted}" ]; then
    log Error "CNIP 列表更新异常（成功 ${success}/${attempted}）"
    return 1
  fi

  if ! reload_cnip_sets_after_update "${updated_v4}" "${updated_v6}"; then
    log Error "CNIP ipset 重写入失败"
    return 1
  fi

  log Info "CNIP 列表更新完成（成功 ${success}/${attempted}）"
  return 0
}

# 重启核心进程
restart_box() {
  local core_to_restart=${1:-$bin_name}
  if [ -z "$core_to_restart" ]; then
    log Error "restart_box: 未指定需要重启的核心"
    return 1
  fi
  
  "${scripts_dir}/box.service" restart "$core_to_restart"
  
  local pid
  pid=$(busybox pidof "$core_to_restart")

  if [ -n "$pid" ]; then
    log Info "$core_to_restart 重启完成 [$(date +"%F %R")]"
  else
    log Error "重启 $core_to_restart 失败."
    "${scripts_dir}/box.iptables" disable >/dev/null 2>&1
  fi
}

# 检查配置
check() {
  case "${bin_name}" in
    sing-box)
      if ${bin_path} check -c "${sing_config}" > "${box_run}/${bin_name}_report.log" 2>&1; then
        log Info "${sing_config} 检查通过"
      else
        log Debug "${sing_config}"
        log Error "$(<"${box_run}/${bin_name}_report.log")" >&2
      fi
      ;;
    mihomo)
      if ${bin_path} -t -d "${box_dir}/mihomo" -f "${mihomo_config}" > "${box_run}/${bin_name}_report.log" 2>&1; then
        log Info "${mihomo_config} 检查通过"
      else
        log Debug "${mihomo_config}"
        log Error "$(<"${box_run}/${bin_name}_report.log")" >&2
      fi
      ;;
    xray)
      export XRAY_LOCATION_ASSET="${box_dir}/xray"
      if ${bin_path} -test -confdir "${box_dir}/${bin_name}" > "${box_run}/${bin_name}_report.log" 2>&1; then
        log Info "配置检查通过"
      else
        log Debug "$(ls ${box_dir}/${bin_name})"
        log Error "$(<"${box_run}/${bin_name}_report.log")" >&2
      fi
      ;;
    v2fly)
      export V2RAY_LOCATION_ASSET="${box_dir}/v2fly"
      if ${bin_path} test -d "${box_dir}/${bin_name}" > "${box_run}/${bin_name}_report.log" 2>&1; then
        log Info "配置检查通过"
      else
        log Debug "$(ls ${box_dir}/${bin_name})"
        log Error "$(<"${box_run}/${bin_name}_report.log")" >&2
      fi
      ;;
    hysteria)
      true
      ;;
    *)
      log Error "<${bin_name}> 未知的二进制文件."
      exit 1
      ;;
  esac
}

# 重载基础配置
reload() {
  ip_port=$(if [ "${bin_name}" = "mihomo" ]; then busybox awk '/external-controller:/ {print $2}' "${mihomo_config}" | sed "s/'//g"; else busybox awk -F'[:,]' '/"external_controller"/ {print $2":"$3}' "${sing_config}" | sed 's/^[ \t]*//;s/"//g'; fi;)
  secret=$(if [ "${bin_name}" = "mihomo" ]; then busybox awk '/^secret:/ {print $2}' "${mihomo_config}" | sed 's/"//g'; else busybox awk -F'"' '/"secret"/ {print $4}' "${sing_config}" | head -n 1; fi;)

  curl_command="curl"
  if ! command -v curl >/dev/null; then
    if [ ! -e "${bin_dir}/curl" ]; then
      log Debug "$bin_dir/curl 文件未找到, 无法重载配置"
      log Debug "开始从 GitHub 下载"
      upcurl || exit 1
    fi
    curl_command="${bin_dir}/curl"
  fi

  check

  case "${bin_name}" in
    "mihomo")
      endpoint="http://${ip_port}/configs?force=true"

      if ${curl_command} -X PUT -H "Authorization: Bearer ${secret}" "${endpoint}" -d '{"path": "", "payload": ""}' 2>&1; then
        log Info "${bin_name} 配置重载成功"
        return 0
      else
        log Error "${bin_name} 配置重载失败 !"
        return 1
      fi
      ;;
    "sing-box")
      endpoint="http://${ip_port}/configs?force=true"
      if ${curl_command} -X PUT -H "Authorization: Bearer ${secret}" "${endpoint}" -d '{"path": "", "payload": ""}' 2>&1; then
        log Info "${bin_name} 配置重载成功."
        return 0
      else
        log Error "${bin_name} 配置重载失败 !"
        return 1
      fi
      ;;
    "xray"|"v2fly"|"hysteria")
      if [ -f "${box_pid}" ]; then
        if kill -0 "$(<"${box_pid}" 2>/dev/null)"; then
          restart_box
        fi
      fi
      ;;
    *)
      log Warning "${bin_name} 不支持使用 API 重载配置."
      return 1
      ;;
  esac
}

# 获取最新的 curl
upcurl() {
  setup_github_api
  
  local arch
  case $(uname -m) in
    "aarch64") arch="aarch64" ;;
    "armv7l"|"armv8l") arch="armv7" ;;
    "i686") arch="i686" ;;
    "x86_64") arch="amd64" ;;
    *) log Warning "不支持的架构: $(uname -m)" >&2; return 1 ;;
  esac

  mkdir -p "${bin_dir}/backup"
  [ -f "${bin_dir}/curl" ] && cp "${bin_dir}/curl" "${bin_dir}/backup/curl.bak" >/dev/null 2>&1

  local latest_version="$(github_latest_tag "stunnel/static-curl" "8.24.0")"
  latest_version="${latest_version#v}"
  local download_link="https://github.com/stunnel/static-curl/releases/download/${latest_version}/curl-linux-${arch}-musl-${latest_version}.tar.xz"
  local temp_archive="${box_dir}/curl.tar.xz"
  local temp_extract_dir="${box_dir}/curl_temp"

  log Debug "下载 ${download_link}"
  if ! upfile "${temp_archive}" "${download_link}"; then
    log Error "下载 curl 失败"
    return 1
  fi
  
  rm -rf "${temp_extract_dir}"
  mkdir -p "${temp_extract_dir}"

  if ! busybox tar -xJf "${temp_archive}" -C "${temp_extract_dir}" >&2; then
    log Error "解压 ${temp_archive} 失败" >&2
    cp "${bin_dir}/backup/curl.bak" "${bin_dir}/curl" >/dev/null 2>&1 && log Info "已恢复 curl"
    rm -f "${temp_archive}"
    rm -rf "${temp_extract_dir}"
    return 1
  fi

  local curl_binary=$(find "${temp_extract_dir}" -type f -name "curl")
  if [ -n "${curl_binary}" ]; then
    mv "${curl_binary}" "${bin_dir}/curl"
    log Info "curl 已成功更新到 ${bin_dir}/curl"
  else
    log Error "在解压的存档中未找到 curl 二进制文件"
    rm -f "${temp_archive}"
    rm -rf "${temp_extract_dir}"
    return 1
  fi
  
  chown "${box_user_group}" "${box_dir}/bin/curl"
  chmod 0755 "${bin_dir}/curl"

  rm -f "${temp_archive}"
  rm -rf "${temp_extract_dir}"
}

# 获取最新的 yq
upyq() {
  local arch platform
  case $(uname -m) in
    "aarch64") arch="arm64"; platform="android" ;;
    "armv7l"|"armv8l") arch="arm"; platform="android" ;;
    "i686") arch="386"; platform="android" ;;
    "x86_64") arch="amd64"; platform="android" ;;
    *) log Warning "不支持的架构: $(uname -m)" >&2; return 1 ;;
  esac

  local download_link="https://github.com/taamarin/yq/releases/download/prerelease/yq_${platform}_${arch}"

  log Debug "下载 ${download_link}"
  upfile "${box_dir}/bin/yq" "${download_link}"

  chown "${box_user_group}" "${box_dir}/bin/yq"
  chmod 0755 "${box_dir}/bin/yq"
}

# 检查并更新 geoip 和 geosite
upgeox() {
  geodata_mode=$(busybox awk '!/^ *#/ && /geodata-mode:*./{print $2}' "${mihomo_config}")
  [ -z "${geodata_mode}" ] && geodata_mode=false
  case "${bin_name}" in
    mihomo)
      geoip_file="${box_dir}/mihomo/Country.mmdb"
      geoip_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/country-lite.mmdb"
      geosite_file="${box_dir}/mihomo/GeoSite.dat"
      geosite_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/geosite.dat"
      ;;
    sing-box)
      geoip_file="${box_dir}/sing-box/geoip.db"
      geoip_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/geoip-lite.db"
      geosite_file="${box_dir}/sing-box/geosite.db"
      geosite_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/geosite.db"
      ;;
    *)
      geoip_file="${box_dir}/${bin_name}/geoip.dat"
      geoip_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/geoip-lite.dat"
      geosite_file="${box_dir}/${bin_name}/geosite.dat"
      geosite_url="https://github.com/MetaCubeX/meta-rules-dat/raw/release/geosite.dat"
      ;;
  esac
  if [ "${update_geo}" = "true" ] && { log Info "每日更新 GeoX" && log Debug "正在下载 ${geoip_url}"; } && upfile "${geoip_file}" "${geoip_url}" && { log Debug "正在下载 ${geosite_url}" && upfile "${geosite_file}" "${geosite_url}"; }; then

    find "${box_dir}/${bin_name}" -maxdepth 1 -type f -name "*.db.bak" -delete
    find "${box_dir}/${bin_name}" -maxdepth 1 -type f -name "*.dat.bak" -delete
    find "${box_dir}/${bin_name}" -maxdepth 1 -type f -name "*.mmdb.bak" -delete

    log Debug "更新 GeoX 于 $(date "+%F %R")"
    return 0
  else
   return 1
  fi
}

upgeox_all() {
  local original_bin_name=$bin_name
  for core in mihomo sing-box xray v2fly; do
      bin_name=$core
      upgeox
  done
  bin_name=$original_bin_name
}

# 更新 mihomo 配置的 proxy-providers
update_mihomo_providers() {
  yq="yq"
  if ! command -v yq &>/dev/null; then
    if [ ! -e "${box_dir}/bin/yq" ]; then
      log Debug "yq 文件未找到, 开始从 GitHub 下载"
      ${scripts_dir}/box.tool upyq
    fi
    yq="${box_dir}/bin/yq"
  fi

  if [ ! -f "${mihomo_config}" ]; then
    log Error "配置文件不存在: ${mihomo_config}"
    return 1
  fi
  cp "${mihomo_config}" "${mihomo_config}.bak" 2>/dev/null
  local file_count=${#name_provide_mihomo_config[@]}
  if [ "$file_count" -eq 0 ]; then
    log Warning "没有配置的订阅文件"
    return 1
  fi

  log Debug "开始更新 proxy-providers 配置项..."
  local config_dir="$(dirname "${mihomo_config}")"  
  
  local temp_providers="${mihomo_config}.providers.tmp"
  echo "proxy-providers:" > "${temp_providers}"
  
  for i in $(seq 0 $((file_count - 1))); do
    local file_name="${name_provide_mihomo_config[$i]}"
    local provider_file="${mihomo_provide_path}/${file_name}"
    local provider_name="${file_name%.yaml}"
    local provider_url="${subscription_url_mihomo[$i]}"
    local escaped_url

    if [ -z "${provider_url}" ]; then
      log Warning "订阅链接为空，跳过: ${provider_name}"
      continue
    fi
    escaped_url="$(echo "${provider_url}" | busybox sed 's/\\/\\\\/g; s/\"/\\"/g')"
    
    local relative_path
    if command -v realpath >/dev/null 2>&1 && [ -e "${provider_file}" ]; then
      relative_path="$(realpath --relative-to="${config_dir}" "${provider_file}")"
      [ -z "${relative_path}" ] && relative_path="./$(basename "${mihomo_provide_path}")/${file_name}"
    else
      relative_path="./$(basename "${mihomo_provide_path}")/${file_name}"
    fi

    log Debug "添加 provider: ${provider_name} -> ${relative_path} (http)"
    
    cat >> "${temp_providers}" <<EOF
  ${provider_name}:
    type: http
    url: "${escaped_url}"
    path: ${relative_path}
    interval: 86400
    health-check:
      enable: true
      url: https://cp.cloudflare.com
      interval: 300
      timeout: 1000
      tolerance: 100
EOF
  done
  
  local temp_output="${mihomo_config}.output.tmp"
  
  awk -v new_providers="${temp_providers}" '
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
    in_providers == 1 && /^[a-zA-Z-]+:/ {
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
        while ((getline line < new_providers) > 0) {
          print line
        }
        close(new_providers)
      }
    }
  ' "${mihomo_config}" > "${temp_output}"
  
  mv "${temp_output}" "${mihomo_config}"
  
  rm -f "${temp_providers}"
  
  log Debug "proxy-providers 配置构建完成"
  return 0
}

# 检查并更新订阅
upsubs() {
  if [ "${update_subscription}" != "true" ]; then
    log Warning "更新订阅已禁用: update_subscription=\"${update_subscription}\""
    return 1
  fi

  yq="yq"
  if ! command -v yq &>/dev/null; then
    if [ ! -e "${box_dir}/bin/yq" ]; then
      log Debug "yq 文件未找到, 开始从 GitHub 下载"
      ${scripts_dir}/box.tool upyq
    fi
    yq="${box_dir}/bin/yq"
  fi
  case "${bin_name}" in
    "mihomo")
      local url_count=${#subscription_url_mihomo[@]}
      local file_count=${#name_provide_mihomo_config[@]}

      if [ "$url_count" -eq 0 ]; then
        log Warning "${bin_name} 订阅链接为空"
        return 1
      fi

      if [ "$url_count" -ne "$file_count" ]; then
        log Error "订阅链接数量 (${url_count}) 与文件名数量 (${file_count}) 不匹配!"
        return 1
      fi

      log Info "${bin_name} 开始更新 ${url_count} 个订阅 → $(date)"
      
      if [ -z "${mihomo_provide_path}" ] || ! mkdir -p "${mihomo_provide_path}"; then
          log Error "mihomo_provide_path 未定义或无法创建目录!"
          return 1
      fi

      local success_count=0
      local update_failed=false
      local rules_extracted=false

      for i in $(seq 0 $((url_count - 1))); do
        local url="${subscription_url_mihomo[$i]}"
        local file_name="${name_provide_mihomo_config[$i]}"
        local provider_file="${mihomo_provide_path}/${file_name}"
        
        log Info "--> 正在处理订阅 #${i}: ${file_name}"

        if [ "${renew}" = "true" ] && [ "$i" -eq 0 ]; then
          log Info "检测到 renew=true, 仅使用第一个订阅链接更新"
          if LOG_MASK_URL=mask upfile "${mihomo_config}" "${url}" "ClashMeta"; then
            log Info "${mihomo_config} 更新成功"
            if [ -f "${box_pid}" ]; then
              kill -0 "$(<"${box_pid}" 2>/dev/null)" && \
              $scripts_dir/box.service restart 2>/dev/null
            fi
            log Info "${bin_name} 订阅更新完成 → $(date)"
            exit 0
          else
            log Error "${mihomo_config} 更新失败"
            exit 1
          fi
        fi
        
        if LOG_MASK_URL=mask upfile "${provider_file}" "${url}" "ClashMeta"; then
          log Debug "文件大小: $(wc -c < "${provider_file}" 2>/dev/null || echo "未知") 字节"
          log Debug "文件路径: ${provider_file}"
          
          local decoded_content
          decoded_content=$(base64 -d "${provider_file}" 2>/dev/null)

          if [ $? -eq 0 ] && echo "${decoded_content}" | grep -qE "vless://|vmess://|ss://|hysteria://|hysteria2://|anytls://|trojan://"; then
            log Info "检测到 Base64 编码订阅, 正在解码..."
            echo "${decoded_content}" > "${provider_file}"
            local proxy_count=$(echo "${decoded_content}" | grep -cE "vless://|vmess://|ss://|hysteria://|hysteria2://|anytls://|trojan://")
            log Debug "提取到 ${proxy_count} 个代理节点"
            log Info "订阅 #${i} (Base64解码/原始链接) 已保存"
            success_count=$((success_count + 1))
          elif ${yq} 'has("proxies")' "${provider_file}" 2>/dev/null; then
            if [ "${custom_rules_subs}" = "true" ] && [ "$rules_extracted" = "false" ]; then
              if ${yq} 'has("rules")' "${provider_file}" &>/dev/null; then
                log Info "在 ${file_name} 中找到规则, 正在提取..."
                ${yq} '.rules' "${provider_file}" > "${mihomo_provide_rules}"
                ${yq} -i '{"rules": .}' "${mihomo_provide_rules}"
                log Info "规则已提取到 ${mihomo_provide_rules}"
                rules_extracted=true
              fi
            fi

            log Debug "标准订阅格式, 正在提取 proxies 并覆盖原文件..."
            local temp_proxies_file
            temp_proxies_file=$(mktemp)
            
            # 提取 proxies 数组并验证
            log Debug "尝试提取 proxies 字段..."     
            if ${yq} '.proxies' "${provider_file}" > "${temp_proxies_file}" 2>/dev/null; then
              if [ -s "${temp_proxies_file}" ]; then
                local proxy_count=$(${yq} 'length' "${temp_proxies_file}" 2>/dev/null || echo "0")
                log Debug "提取到 ${proxy_count} 个代理节点"
                ${yq} -i '{"proxies": .}' "${temp_proxies_file}"
                mv "${temp_proxies_file}" "${provider_file}"
                log Info "订阅 #${i} (标准格式) 已处理并保存"
                success_count=$((success_count + 1))
              else
                log Error "订阅 #${i} (${file_name}) proxies 字段为空"
                rm -f "${temp_proxies_file}" "${provider_file}"
                update_failed=true
              fi
            else
              log Error "订阅 #${i} (${file_name}) yq 提取 proxies 失败"
              rm -f "${temp_proxies_file}" "${provider_file}"
              update_failed=true
            fi

          elif ${yq} '.. | select(tag == "!!str")' "${provider_file}" 2>/dev/null | grep -qE "vless://|vmess://|ss://|hysteria://|hysteria2://|anytls://|trojan://"; then
            local proxy_count=$(${yq} '.. | select(tag == "!!str")' "${provider_file}" 2>/dev/null | grep -cE "vless://|vmess://|ss://|hysteria://|hysteria2://|anytls://|trojan://")
            log Debug "提取到 ${proxy_count} 个代理节点"
            log Info "订阅 #${i} (原始链接) 已保存"
            success_count=$((success_count + 1))
          else
            log Error "订阅 #${i} (${file_name}) 格式无法识别或内容为空, 已删除"
            rm -f "${provider_file}"
            update_failed=true
          fi
        else
          log Error "订阅 #${i} (${file_name}) 下载失败"
          update_failed=true
        fi
      done

      log Info "成功更新 ${success_count} / ${url_count} 个订阅"
      
      if [ "${renew}" != "true" ] && [ "${success_count}" -gt 0 ]; then
        if [ "${auto_modify_config}" = "true" ]; then
          log Info "正在更新 ${name_mihomo_config} 的 proxy-providers 配置..."
          if update_mihomo_providers; then
            log Info "proxy-providers 配置更新成功"
          else
            log Warning "proxy-providers 配置更新失败，请手动检查配置文件"
          fi
        else
          log Info "auto_modify_config 未启用，跳过更新 proxy-providers 配置"
        fi
      fi
      
      if [ "${update_failed}" = "true" ]; then
        log Error "部分订阅链接更新失败"
        return 1
      else
        log Info "更新订阅于 $(date +"%F %R")"
        return 0
      fi
      ;;
    "sing-box")
      update_file_name="${sing_config}"
      if [ -n "${subscription_url_singbox}" ]; then
        log Info "${bin_name} 每日更新订阅 → $(date)"
        log Debug "正在下载 ${update_file_name}"
        if upfile "${update_file_name}" "${subscription_url_singbox}" "sing-box"; then
          log Info "${update_file_name} 已保存"
          log Info "更新订阅于 $(date +"%F %R")"
          if [ -f "${box_pid}" ]; then
            kill -0 "$(<"${box_pid}" 2>/dev/null)" && \
            $scripts_dir/box.service restart 2>/dev/null
          fi
          return 0
        else
          log Error "更新订阅失败"
          return 1
        fi
      else
        log Warning "${bin_name} 订阅链接为空..."
        return 1
      fi
      ;;
    "xray"|"v2fly"|"hysteria")
      log Warning "${bin_name} 不支持订阅功能.."
      return 1
      ;;
    *)
      log Error "<${bin_name}> 未知的二进制文件."
      return 1
      ;;
  esac
}

upkernel() {
  setup_github_api
  
  local core_to_update="$1"
  if [ -z "$core_to_update" ]; then
    log Error "upkernel: 未提供核心名称"
    return 1
  fi

  local target_bin_name="${core_to_update}"
  case "${core_to_update}" in
    "mihomo_smart")
      target_bin_name="mihomo"
      ;;
    "sing-box_ref1nd")
      target_bin_name="sing-box"
      ;;
  esac

  mkdir -p "${bin_dir}/backup"
  if [ -f "${bin_dir}/${target_bin_name}" ]; then
    cp "${bin_dir}/${target_bin_name}" "${bin_dir}/backup/${target_bin_name}.bak" >/dev/null 2>&1
  fi
  case $(uname -m) in
    "aarch64") 
      if [ "$core_to_update" = "mihomo" ]; then 
        arch="arm64-v8"
      else 
        arch="arm64"
      fi
      platform="android"
      ;;
    "armv7l"|"armv8l") arch="armv7"; platform="linux" ;;
    "i686") arch="386"; platform="linux" ;;
    "x86_64") arch="amd64"; platform="linux" ;;
    *) log Warning "不支持的架构: $(uname -m)" >&2; return 1 ;;
  esac
  
  local file_kernel="${core_to_update}-${arch}"
  case "${core_to_update}" in
    "mihomo_smart")
      log Info "正在更新 mihomo-smart 核心 (来自 vernesong/mihomo)"
      local arch_smart
      case $(uname -m) in
        "aarch64") arch_smart="arm64-v8" ;;
        *) log Error "mihomo-smart 当前仅支持 aarch64 架构"; return 1 ;;
      esac

      local release_page_url="https://github.com/vernesong/mihomo/releases/expanded_assets/Prerelease-Alpha"
      [ "${use_ghproxy}" = "true" ] && release_page_url="${url_ghproxy}/${release_page_url}"
      
      local smart_version_tag=$($rev1 "${release_page_url}" | busybox grep -oE "smart-[a-f0-9]+" | head -1)

      if [ -z "$smart_version_tag" ]; then
        log Error "获取 mihomo-smart 最新版本标签失败"
        return 1
      fi

      local download_link="https://github.com/vernesong/mihomo/releases/download/Prerelease-Alpha/mihomo-android-${arch_smart}-alpha-${smart_version_tag}.gz"
      local file_kernel="${core_to_update}-${arch_smart}"
      
      log Debug "下载 ${download_link}"
      upfile "${box_dir}/${file_kernel}.gz" "${download_link}" && xkernel "$core_to_update" "" "" "" "$file_kernel"
      ;;
    "sing-box_ref1nd")
      log Info "正在更新 sing-box reF1nd 核心"
      local api_url="https://api.github.com/repos/reF1nd/sing-box-releases/releases"
      local url_down="https://github.com/reF1nd/sing-box-releases/releases"

      if [ "${singbox_stable}" = "disable" ]; then
        log Debug "正在下载 ${core_to_update} 预发布版本"
        latest_version=$($rev1 "${api_url}" | grep "tag_name" | busybox grep -oE "v[0-9].*" | head -1 | cut -d'"' -f1)
      else
        log Debug "正在下载 ${core_to_update} 最新稳定版本"
        latest_version=$($rev1 "${api_url}/latest" | grep "tag_name" | busybox grep -oE "v[0-9].*" | head -1 | cut -d'"' -f1)
      fi

      if [ -z "$latest_version" ]; then
        log Error "获取 sing-box reF1nd 最新版本失败"
        return 1
      fi

      local file_kernel="${core_to_update}-${arch}"
      local download_link="${url_down}/download/${latest_version}/sing-box-${latest_version#v}-${platform}-${arch}.tar.gz"
      log Debug "下载 ${download_link}"
      upfile "${box_dir}/${file_kernel}.tar.gz" "${download_link}" && xkernel "$core_to_update" "$platform" "$arch" "$latest_version" "$file_kernel"
      ;;
    "sing-box")
      api_url="https://api.github.com/repos/SagerNet/sing-box/releases"
      url_down="https://github.com/SagerNet/sing-box/releases"

      if [ "${singbox_stable}" = "disable" ]; then
        log Debug "下载 ${core_to_update} 预发行版"
        latest_version=$($rev1 "${api_url}" | grep "tag_name" | busybox grep -oE "v[0-9].*" | head -1 | cut -d'"' -f1)
      else
        log Debug "下载 ${core_to_update} 最新稳定版"
        latest_version="$(github_latest_tag "SagerNet/sing-box" "v1.11.4")"
      fi

      if [ -z "$latest_version" ]; then
        log Error "获取 sing-box 最新 稳定版/测试版/Alpha版 失败"
        return 1
      fi

      download_link="${url_down}/download/${latest_version}/sing-box-${latest_version#v}-${platform}-${arch}.tar.gz"
      log Debug "下载 ${download_link}"
      upfile "${box_dir}/${file_kernel}.tar.gz" "${download_link}" && xkernel "$core_to_update" "$platform" "$arch" "$latest_version" "$file_kernel"
      ;;
    "mihomo")
      download_link="https://github.com/MetaCubeX/mihomo/releases"

      if [ "${mihomo_stable}" = "enable" ]; then
        latest_version="$(github_latest_tag "MetaCubeX/mihomo" "v1.19.2")"
        tag="$latest_version"
      else
        if [ "$use_ghproxy" == true ]; then
          download_link="${url_ghproxy}/${download_link}"
        fi
        tag="Prerelease-Alpha"
        latest_version=$($rev1 "${download_link}/expanded_assets/${tag}" | busybox grep -oE "alpha-[0-9a-z]+" | head -1)
      fi

      if [ -z "$latest_version" ]; then
        log Error "获取 mihomo 最新 稳定版/预发行版 失败"
        return 1
      fi

      local extension="gz"
      if [ "${platform}" = "android" ]; then
        extension="zip"
      fi

      filename="mihomo-${platform}-${arch}-${latest_version}"
      log Debug "下载 ${download_link}/download/${tag}/${filename}.gz"
      upfile "${box_dir}/${file_kernel}.gz" "${download_link}/download/${tag}/${filename}.gz" && xkernel "$core_to_update" "" "" "" "$file_kernel"
      ;;
    "xray"|"v2fly")
      [ "${core_to_update}" = "xray" ] && bin='Xray' || bin='v2ray'
      local xrepo
      [ "${core_to_update}" = "xray" ] && xrepo="XTLS/Xray-core" || xrepo="v2fly/v2ray-core"
      latest_version="$(github_latest_tag "${xrepo}" "v25.1.30")"

      if [ -z "$latest_version" ]; then
        log Error "获取 ${core_to_update} 最新版本号失败"
        return 1
      fi

      case $(uname -m) in
        "i386") download_file="$bin-linux-32.zip" ;;
        "x86_64") download_file="$bin-linux-64.zip" ;;
        "armv7l"|"armv8l") download_file="$bin-linux-arm32-v7a.zip" ;;
        "aarch64") download_file="$bin-android-arm64-v8a.zip" ;;
        *) log Error "不支持的架构: $(uname -m)" >&2; return 1 ;;
      esac
      download_link="https://github.com/$(if [ "${core_to_update}" = "xray" ]; then echo "XTLS/Xray-core/releases"; else echo "v2fly/v2ray-core/releases"; fi)"
      log Debug "正在下载 ${download_link}/download/${latest_version}/${download_file}"
      upfile "${box_dir}/${file_kernel}.zip" "${download_link}/download/${latest_version}/${download_file}" && xkernel "$core_to_update" "" "" "" "$file_kernel"
      ;;
    "hysteria")
      local arch
      case $(uname -m) in
        "aarch64") arch="arm64" ;;
        "armv7l" | "armv8l") arch="armv7" ;;
        "i686") arch="386" ;;
        "x86_64") arch="amd64" ;;
        *)
          log Warning "不支持的架构: $(uname -m)"
          return 1
          ;;
      esac
      mkdir -p "${bin_dir}/backup"
      if [ -f "${bin_dir}/hysteria" ]; then
        cp "${bin_dir}/hysteria" "${bin_dir}/backup/hysteria.bak" >/dev/null 2>&1
      fi
      local latest_version=$($rev1 "https://api.github.com/repos/apernet/hysteria/releases" | grep "tag_name" | grep -oE "[0-9.].*" | head -1 | sed 's/,//g' | cut -d '"' -f 1)

      if [ -z "$latest_version" ]; then
        log Error "获取 hysteria 最新版本号失败"
        return 1
      fi

      local download_link="https://github.com/apernet/hysteria/releases/download/app%2Fv${latest_version}/hysteria-android-${arch}"

      log Debug "正在下载 ${download_link}"
      upfile "${bin_dir}/hysteria" "${download_link}" && xkernel "$core_to_update"
      ;;
    *)
      log Error "<${core_to_update}> 未知的二进制文件."
      return 1
      ;;
  esac
}

upkernels() {
  for core in "$@"; do
    upkernel "$core"
  done
}

xkernel() {
  local core_to_process="$1"
  local platform="$2"
  local arch="$3"
  local latest_version="$4"
  local file_kernel="$5"
  
  local original_bin_name=$bin_name
  local target_bin_name="$core_to_process"
  if [ "$core_to_process" = "mihomo_smart" ]; then
    target_bin_name="mihomo"
  elif [ "$core_to_process" = "sing-box_ref1nd" ]; then
    target_bin_name="sing-box"
  fi
  
  bin_name=$core_to_process

  case "${core_to_process}" in
    "mihomo"|"mihomo_smart")
      gunzip_command="gunzip"
      if ! command -v gunzip >/dev/null; then
        gunzip_command="busybox gunzip"
      fi

      if ${gunzip_command} -f "${box_dir}/${file_kernel}.gz" >&2 && mv "${box_dir}/${file_kernel}" "${bin_dir}/${target_bin_name}"; then
        log Info "${target_bin_name} 已成功更新 (来自: ${core_to_process})"
      else
        log Error "解压或移动 ${target_bin_name} 核心失败."
        bin_name=$original_bin_name
        return 1
      fi
      ;;
    "sing-box"|"sing-box_ref1nd")
      tar_command="tar"
      if ! command -v tar >/dev/null; then
        tar_command="busybox tar"
      fi
      log Info "正在解压 Sing-Box 核心..."
      if ${tar_command} -xf "${box_dir}/${file_kernel}.tar.gz" -C "${bin_dir}" >/dev/null; then
        mv "${bin_dir}/sing-box-${latest_version#v}-${platform}-${arch}/sing-box" "${bin_dir}/${target_bin_name}"
        if [ -f "${box_pid}" ]; then
          rm -rf /data/adb/box_pro/sing-box/cache.db
          restart_box "$target_bin_name"
        else
          log Debug "${core_to_process} 无需重启."
        fi
      else
        log Error "解压 ${box_dir}/${file_kernel}.tar.gz 失败."
      fi
      [ -d "${bin_dir}/sing-box-${latest_version#v}-${platform}-${arch}" ] && \
        rm -r "${bin_dir}/sing-box-${latest_version#v}-${platform}-${arch}"
      ;;
    "v2fly"|"xray")
      bin="xray"
      if [ "${core_to_process}" != "xray" ]; then
        bin="v2ray"
      fi
      unzip_command="unzip"
      if ! command -v unzip >/dev/null; then
        unzip_command="busybox unzip"
      fi

      mkdir -p "${bin_dir}/update"
      log Info "正在解压 ${bin} 核心..."
      if ${unzip_command} -oq "${box_dir}/${file_kernel}.zip" "${bin}" -d "${bin_dir}/update"; then
        if mv "${bin_dir}/update/${bin}" "${bin_dir}/${core_to_process}"; then
          true # 成功
        else
          log Error "移动核心失败."
          rm -rf "${bin_dir}/update"
          return 1
        fi
      else
        log Error "解压 ${box_dir}/${file_kernel}.zip 失败."
        rm -rf "${bin_dir}/update"
        return 1
      fi
      rm -rf "${bin_dir}/update"
      ;;
    "hysteria")
      true
      ;;
    *)
      log Error "<${core_to_process}> 未知的二进制文件."
      bin_name=$original_bin_name
      return 1
      ;;
  esac

  find "${box_dir}" -maxdepth 1 -type f -name "${file_kernel}.*" -delete

  chown ${box_user_group} "${bin_dir}/${target_bin_name}"
  chmod 0755 "${bin_dir}/${target_bin_name}"
  
  if [ -f "${box_pid}" ]; then
    if [ "$original_bin_name" = "$target_bin_name" ]; then
      log Info "检测到正在运行的核心已被更新，将自动重启服务..."
      restart_box "$target_bin_name"
    else
      log Info "${target_bin_name} 已更新，但当前运行的是 ${original_bin_name}，无需重启。"
    fi
  else
    log Info "服务未在运行，无需重启。"
  fi
  
  bin_name=$original_bin_name
}
upxui() {
  if [[ "${bin_name}" == @(mihomo|sing-box) ]]; then
    local ui_path
    local ui_url
    if [ "${bin_name}" = "mihomo" ]; then
      ui_path=$(busybox awk '!/^ *#/ && /^external-ui:/ {print $2; exit}' "${mihomo_config}" | sed "s/[\"']//g")
      ui_url=$(busybox awk '!/^ *#/ && /^external-ui-url:/ {print $2; exit}' "${mihomo_config}" 2>/dev/null | sed "s/[\"']//g")
    else
      ui_path=$(busybox awk -F '"' '/"external_ui"/ {print $4}' "${sing_config}" | head -n 1)
      ui_url=$(busybox awk -F '"' '/"external_ui_download_url"/ {print $4; exit}' "${sing_config}" 2>/dev/null)
    fi
    
    if [ -z "${ui_path}" ]; then
      ui_path="./dashboard"
      log Warning "配置文件中未找到 external-ui/external_ui 字段，使用默认路径: ${ui_path}"
    fi
    log Debug "配置文件中的 UI 路径: ${ui_path}"
    
    local dashboard_dir
    if [[ "${ui_path}" == ./* ]]; then
      dashboard_dir="${box_dir}/${bin_name}/${ui_path#./}"
    elif [[ "${ui_path}" == /* ]]; then
      dashboard_dir="${ui_path}"
    else
      dashboard_dir="${box_dir}/${bin_name}/${ui_path}"
    fi
    log Info "Dashboard 目标目录: ${dashboard_dir}"
    
    file_dashboard="${box_dir}/${bin_name}_dashboard.zip"
    if [ -n "${ui_url}" ]; then
      url="${ui_url}"
    else
      url="https://github.com/Zephyruso/zashboard/releases/latest/download/dist.zip"
    fi
    
    if upfile "${file_dashboard}" "${url}"; then
      if [ ! -d "${dashboard_dir}" ]; then
        log Info "面板文件夹不存在, 正在创建: ${dashboard_dir}"
        mkdir -p "${dashboard_dir}"
      else
        log Debug "清理现有面板文件: ${dashboard_dir}"
        rm -rf "${dashboard_dir}/"*
      fi
      
      if command -v unzip >/dev/null; then
        unzip_command="unzip"
      else
        unzip_command="busybox unzip"
      fi
      
      log Info "正在解压 Dashboard..."
      local temp_extract_dir="${box_dir}/${bin_name}_dashboard_temp"
      rm -rf "${temp_extract_dir}"
      mkdir -p "${temp_extract_dir}"
      
      if "${unzip_command}" -oq "${file_dashboard}" -d "${temp_extract_dir}"; then
        local html_path
        html_path=$(busybox find "${temp_extract_dir}" -maxdepth 3 -type f -name index.html | head -n 1)
        if [ -n "${html_path}" ]; then
          local html_dir
          html_dir="${html_path%/*}"
          mv -f "${html_dir}"/* "${dashboard_dir}/"
        else
          local top_dir
          top_dir=$(find "${temp_extract_dir}" -mindepth 1 -maxdepth 1 -type d | head -n 1)
          if [ -n "${top_dir}" ] && [ -z "$(find "${temp_extract_dir}" -mindepth 1 -maxdepth 1 -type d | sed -n '2p')" ]; then
            mv -f "${top_dir}"/* "${dashboard_dir}/"
          else
            mv -f "${temp_extract_dir}"/* "${dashboard_dir}/"
          fi
        fi
      else
        log Error "解压 Dashboard 失败"
        rm -f "${file_dashboard}"
        rm -rf "${temp_extract_dir}"
        return 1
      fi

      if [ -z "$(find "${dashboard_dir}" -mindepth 1 -maxdepth 1 | head -n 1)" ]; then
        log Error "Dashboard 目录为空，更新失败"
        rm -f "${file_dashboard}"
        rm -rf "${temp_extract_dir}"
        return 1
      fi
      rm -f "${file_dashboard}"
      rm -rf "${temp_extract_dir}"
      log Info "Dashboard 更新成功 → ${dashboard_dir}"
    else
      log Error "下载 Dashboard 失败"
      return 1
    fi
    return 0
  else
    log Debug "${bin_name} 不支持面板"
    return 1
  fi
}

cgroup_blkio() {
  local pid_file="$1"
  local fallback_weight="${2:-900}"

  if [ -z "$pid_file" ] || [ ! -f "$pid_file" ]; then
    log Warning "PID 文件丢失或无效: $pid_file"
    return 1
  fi

  local PID=$(<"$pid_file" 2>/dev/null)
  if [ -z "$PID" ] || ! kill -0 "$PID" >/dev/null 2>&1; then
    log Warning "来自 ${pid_file} 的 PID $PID 无效或未运行"
    return 1
  fi

  if [ -z "$blkio_path" ]; then
    blkio_path=$(mount | grep cgroup | busybox awk '/blkio/{print $3}' | head -1)
    if [ -z "$blkio_path" ] || [ ! -d "$blkio_path" ]; then
      log Warning "blkio cgroup 路径未找到"
      return 1
    fi
  fi

  local target="${blkio_path}/box"
  
  if [ ! -d "$target" ]; then
    mkdir -p "$target" 2>/dev/null
    if [ ! -d "$target" ]; then
      log Warning "无法创建 box blkio 目录: $target"
      if [ -d "${blkio_path}/foreground" ]; then
        target="${blkio_path}/foreground"
        log Info "回退使用现有 blkio 目录: foreground"
      elif [ -d "${blkio_path}/top-app" ]; then
        target="${blkio_path}/top-app"
        log Info "回退使用现有 blkio 目录: top-app"
      else
        log Warning "blkio 目标未找到，无法设置 IO 权重"
        return 1
      fi
    else
      log Info "成功创建专用 box blkio 目录: $target"
      echo "$fallback_weight" > "${target}/blkio.weight" 2>/dev/null
      if [ $? -ne 0 ]; then
        log Warning "无法设置 blkio 权重到 ${target}/blkio.weight"
      else
        log Info "已设置 blkio 权重: $fallback_weight"
      fi
    fi
  fi

  echo "$PID" > "${target}/cgroup.procs" 2>/dev/null
  if [ $? -eq 0 ]; then
    log Info "已分配 PID $PID 到 ${target}，IO 权重 [$fallback_weight]"
    return 0
  else
    log Warning "无法将 PID $PID 分配到 ${target}"
    return 1
  fi
}

cgroup_memcg() {
  local pid_file="$1"
  local raw_limit="$2"

  if [ -z "$pid_file" ] || [ ! -f "$pid_file" ]; then
    log Warning "PID 文件丢失或无效: $pid_file"
    return 1
  fi

  if [ -z "$raw_limit" ]; then
    log Warning "未指定 memcg 限制"
    return 1
  fi

  local limit
  case "$raw_limit" in
    *[Mm])
      limit=$(( ${raw_limit%[Mm]} * 1024 * 1024 ))
      ;;
    *[Gg])
      limit=$(( ${raw_limit%[Gg]} * 1024 * 1024 * 1024 ))
      ;;
    *[Kk])
      limit=$(( ${raw_limit%[Kk]} * 1024 ))
      ;;
    *[0-9])
      limit=$raw_limit
      ;;
    *)
      log Warning "无效的 memcg 限制格式: $raw_limit"
      return 1
      ;;
  esac

  local PID
  PID=$(<"$pid_file" 2>/dev/null)
  if [ -z "$PID" ] || ! kill -0 "$PID" >/dev/null 2>&1; then
    log Warning "来自 ${pid_file} 的 PID $PID 无效或未运行"
    return 1
  fi

  if [ -z "$memcg_path" ]; then
    memcg_path=$(mount | grep cgroup | busybox awk '/memory/{print $3}' | head -1)
    if [ -z "$memcg_path" ] || [ ! -d "$memcg_path" ]; then
      log Warning "memory cgroup 路径未找到"
      return 1
    fi
  fi

  local target="${memcg_path}/box"
  
  if [ ! -d "$target" ]; then
    mkdir -p "$target" 2>/dev/null
    if [ ! -d "$target" ]; then
      log Warning "无法创建 box memory 目录: $target"
      local name="${bin_name:-app}"
      target="${memcg_path}/${name}"
      mkdir -p "$target" 2>/dev/null
      if [ ! -d "$target" ]; then
        log Warning "无法创建 memory 目录: $target"
        return 1
      fi
      log Info "回退使用 memory 目录: $target"
    else
      log Info "成功创建专用 box memory 目录: $target"
    fi
  fi

  local hr_limit="$limit B"
  if [ "$limit" -ge 1073741824 ]; then
    hr_limit="$(busybox awk -v b=$limit 'BEGIN{printf "%.2f GiB", b/1073741824}')"
  elif [ "$limit" -ge 1048576 ]; then
    hr_limit="$(busybox awk -v b=$limit 'BEGIN{printf "%.2f MiB", b/1048576}')"
  elif [ "$limit" -ge 1024 ]; then
    hr_limit="$(busybox awk -v b=$limit 'BEGIN{printf "%.2f KiB", b/1024}')"
  fi

  echo "$limit" > "${target}/memory.limit_in_bytes" 2>/dev/null
  if [ $? -ne 0 ]; then
    log Warning "无法设置内存限制到 ${target}/memory.limit_in_bytes"
    return 1
  fi
  log Info "已设置内存限制: ${hr_limit} (${limit} 字节)"

  echo "$PID" > "${target}/cgroup.procs" 2>/dev/null
  if [ $? -eq 0 ]; then
    log Info "已分配 PID $PID 到 ${target}，内存限制 [$hr_limit]"
    return 0
  else
    log Warning "无法将 PID $PID 分配到 ${target}"
    return 1
  fi
}

cgroup_cpuset() {
  local pid_file="${1}"
  local cores="${2}"

  if [ -z "${pid_file}" ] || [ ! -f "${pid_file}" ]; then
    log Warning "PID 文件丢失或无效: ${pid_file}"
    return 1
  fi

  local PID
  PID=$(<"${pid_file}" 2>/dev/null)
  if [ -z "$PID" ] || ! kill -0 "$PID" >/dev/null; then
    log Warning "来自 ${pid_file} 的 PID $PID 无效或未运行"
    return 1
  fi

  if [ -z "${cores}" ]; then
    local total_core
    total_core=$(nproc --all 2>/dev/null)
    if [ -z "$total_core" ] || [ "$total_core" -le 0 ]; then
      log Warning "检测 CPU 核心失败"
      return 1
    fi
    cores="0-$((total_core - 1))"
  fi

  if [ -z "${cpuset_path}" ]; then
    cpuset_path=$(mount | grep cgroup | busybox awk '/cpuset/{print $3}' | head -1)
    if [ -z "${cpuset_path}" ] || [ ! -d "${cpuset_path}" ]; then
      log Warning "cpuset_path 未找到"
      return 1
    fi
  fi

  local cpuset_target="${cpuset_path}/box"
  
  if [ ! -d "${cpuset_target}" ]; then
    mkdir -p "${cpuset_target}" 2>/dev/null
    if [ ! -d "${cpuset_target}" ]; then
      log Warning "无法创建 box cpuset 目录: ${cpuset_target}"
      cpuset_target="${cpuset_path}/foreground"
      if [ ! -d "${cpuset_target}" ]; then
        cpuset_target="${cpuset_path}/top-app"
      fi
      if [ ! -d "${cpuset_target}" ]; then
        cpuset_target="${cpuset_path}/apps"
        if [ ! -d "${cpuset_target}" ]; then
          log Warning "cpuset 目标未找到，无法设置 CPU 核心"
          return 1
        fi
      fi
      log Info "回退使用现有 cpuset 目录: ${cpuset_target}"
    else
      log Info "成功创建专用 box cpuset 目录: ${cpuset_target}"
      if [ -f "${cpuset_path}/cpus" ]; then
        cat "${cpuset_path}/cpus" > "${cpuset_target}/cpus" 2>/dev/null
      fi
      if [ -f "${cpuset_path}/mems" ]; then
        cat "${cpuset_path}/mems" > "${cpuset_target}/mems" 2>/dev/null
      fi
    fi
  fi

  echo "${cores}" > "${cpuset_target}/cpus" 2>/dev/null
  if [ $? -ne 0 ]; then
    log Warning "无法设置 CPU 核心到 ${cpuset_target}/cpus"
    return 1
  fi
  
  echo "0" > "${cpuset_target}/mems" 2>/dev/null
  if [ $? -ne 0 ]; then
    log Warning "无法设置内存节点到 ${cpuset_target}/mems"
    return 1
  fi

  echo "${PID}" > "${cpuset_target}/cgroup.procs" 2>/dev/null
  if [ $? -eq 0 ]; then
    log Info "已分配 PID $PID 到 ${cpuset_target}，CPU 核心 [$cores]"
    return 0
  else
    log Warning "无法将 PID $PID 分配到 ${cpuset_target}"
    return 1
  fi
}

webroot() {
  ip_port=$(if [ "${bin_name}" = "mihomo" ]; then busybox awk '/external-controller:/ {print $2}' "${mihomo_config}"; else busybox awk -F'[:,]' '/"external_controller"/ {print $2":"$3}' "${sing_config}" | sed 's/^[ \t]*//;s/"//g'; fi;)
  secret=$(if [ "${bin_name}" = "mihomo" ]; then busybox awk '/^secret:/ {print $2}' "${mihomo_config}" | sed 's/"//g'; else busybox awk -F'"' '/"secret"/ {print $4}' "${sing_config}" | head -n 1; fi;)
  path_webroot="/data/adb/modules/box_sub_pro/webroot/index.html"
  if [ -f "$path_webroot" ] && grep -q "sub_manager.sh" "$path_webroot" 2>/dev/null; then
    log Info "检测到自定义订阅管理面板，保留现有 WebUI: ${path_webroot} (Zashboard: http://${ip_port}/ui/)"
    return 0
  fi
  touch "$path_webroot"
  if [[ "${bin_name}" = @(mihomo|sing-box) ]]; then
    echo -e '
  <!DOCTYPE html>
  <script>
      document.location = 'http://127.0.0.1:9090/ui/'
  </script>
  </html>
  ' > $path_webroot
    sed -i "s#document\.location =.*#document.location = 'http://$ip_port/ui/'#" $path_webroot
  else
   echo -e '
  <!DOCTYPE html>
  <html lang="zh-CN">
  <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1.0">
      <title>不支持WebUI</title>
      <style>
          body {
              font-family: Arial, sans-serif;
              text-align: center;
              padding: 50px;
          }
          h1 {
              color: red;
          }
      </style>
  </head>
  <body>
      <h1>不支持WebUI</h1>
      <p>抱歉，xray/v2ray 不支持所需的WebUI功能。</p>
  </body>
  </html>' > $path_webroot
  fi
  log Info "已生成/更新 WebUI 页面: ${path_webroot} → http://${ip_port}/ui/ (内核: ${bin_name})"
}

bond0() {
  sysctl -w net.ipv4.tcp_low_latency=0 >/dev/null 2>&1
  log Debug "tcp 低延迟: 0"

  for dev in /sys/class/net/wlan*; do ip link set dev $(basename $dev) txqueuelen 3000; done
  log Debug "wlan* 传输队列长度: 3000"

  for txqueuelen in /sys/class/net/rmnet_data*; do txqueuelen_name=$(basename $txqueuelen); ip link set dev $txqueuelen_name txqueuelen 1000; done
  log Debug "rmnet_data* 传输队列长度: 1000"

  for mtu in /sys/class/net/rmnet_data*; do mtu_name=$(basename $mtu); ip link set dev $mtu_name mtu 1500; done
  log Debug "rmnet_data* MTU: 1500"
}

bond1() {
  sysctl -w net.ipv4.tcp_low_latency=1 >/dev/null 2>&1
  log Debug "tcp 低延迟: 1"

  for dev in /sys/class/net/wlan*; do ip link set dev $(basename $dev) txqueuelen 4000; done
  log Debug "wlan* 传输队列长度: 4000"

  for txqueuelen in /sys/class/net/rmnet_data*; do txqueuelen_name=$(basename $txqueuelen); ip link set dev $txqueuelen_name txqueuelen 2000; done
  log Debug "rmnet_data* 传输队列长度: 2000"

  for mtu in /sys/class/net/rmnet_data*; do mtu_name=$(basename $mtu); ip link set dev $mtu_name mtu 9000; done
  log Debug "rmnet_data* MTU: 9000"
}

case "$1" in
  check)
    check
    ;;
  memcg|cpuset|blkio)
    case "$1" in
      memcg)
        memcg_path=""
        cgroup_memcg "${box_pid}" ${memcg_limit}
        ;;
      cpuset)
        cpuset_path=""
        cgroup_cpuset "${box_pid}" ${allow_cpu}
        ;;
      blkio)
        blkio_path=""
        cgroup_blkio "${box_pid}" "${weight}"
        ;;
    esac
    ;;
  bond0|bond1)
    $1
    ;;
  geosub)
    upsubs || exit 1
    upgeox
    if [ -f "${box_pid}" ]; then
      kill -0 "$(<"${box_pid}" 2>/dev/null)" && reload
    fi
    ;;
  geox|subs)
    if [ "$1" = "geox" ]; then
      upgeox
    else
      upsubs || exit 1
    fi
    if [ -f "${box_pid}" ]; then
      kill -0 "$(<"${box_pid}" 2>/dev/null)" && reload
    fi
    ;;
  upkernel)
    upkernel "$2"
    ;;  
  upkernels)
    shift
    upkernels "$@"
    ;;
  upgeox_all)
    upgeox_all
    ;;
  upxui)
    upxui
    ;;
  upcnip)
    upcnip
    ;;
  upyq|upcurl)
    $1
    ;;
  reload)
    reload
    ;;
  webroot)
    webroot
    ;;
  all)
    upyq
    upcurl
    upgeox_all
    upkernels sing-box mihomo xray v2fly hysteria
    for bin_name in "${bin_list[@]}"; do
      upsubs
      upxui
    done
    ;;
  *)
    log Error "$0 $1 未找到"
    log Info "用法: $0 {check|memcg|cpuset|blkio|geosub|geox|subs|upkernel [name]|upkernels [name...]|upgeox_all|upxui|upyq|upcurl|upcnip|reload|webroot|bond0|bond1|all}"
    log Info "upkernel 支持的核心: sing-box, mihomo, mihomo_smart, xray, v2fly, hysteria"
    ;;
esac
