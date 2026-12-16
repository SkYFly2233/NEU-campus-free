# NEU-campus-free — 校园网 IPv6 免流 + 多订阅聚合分流 + 手机无感自动切换全家桶

> 基于 `sing-box`（Hysteria2 + TUIC 双协议）、**NEU Verge 四合一网页控制台** 与 **Box Pro (KernelSU / Magisk) 透明代理模块** 打造的一站式校园网免流与多端分流方案。

---

## 一、这一套方案能实现什么功能？

部署完成后，你可以获得一套覆盖 **电脑、安卓手机/平板、软路由** 的完整代理与免流体系：

1. **校园网 IPv6 高速免流（双协议兜底）**
   - 仅需一台支持 IPv4 + IPv6 双栈的廉价 VPS（1C1G 即可），自动部署 **Hysteria2 + TUIC** 双协议节点，校园网内通过 IPv6 流量出校，省去昂贵的校园网 IPv4 流量费。
   - 支持 **多用户隔离与配额管理**（合租友好），每位用户拥有独立端口与独立订阅令牌。
2. **本机 VPS + 第三方机场订阅统一聚合（零泄露）**
   - 在网页端把「本机免流 VPS」与「自己购买的第三方机场订阅」合并到一个节点池里，支持按地区自动分组（超过 3 个节点自动成组）与一键测速。
   - **严格隐私隔离**：公开仓库只存放脱敏分流规则（`rules/`），你的机场链接、节点与数据库只保存在 VPS 本地，绝不上传 GitHub。
3. **可视化规则控制台 + 按设备生成专属聚合订阅**
   - 网页端图形化管理 11 组按优先级从上到下匹配的分流规则（默认内置 `school.list`、`direct.list`、`sub2.list`、`sub1.list` 4 套公开规则集，支持开关、改名、增删和外部规则订阅）。
   - 一键套用 **「免流模式（IPv6 优先）」「流量模式（国内直连）」「直连模式（极简代理）」** 预设，为电脑（Clash Verge Rev）、手机/平板（Box Pro / Mihomo）、软路由（OpenClash）分别生成统一聚合订阅链接；导入客户端后策略组顺序与网页 1:1 对应。
4. **丰富的实时监控图表与深浅色主题**
   - **60 秒实时网速波形图**、**近 30 天流量趋势柱状图（北京时间，支持按全服/单用户筛选）**、**服务器月配额环形图与重置倒计时**、**VPS CPU/内存/磁盘与 `sing-box` 健康状态（5 秒刷新）**、**用户 IPv4 / IPv6 / 双栈实时接入协议栈识别**。
   - 全站 4 个控制台统一支持 **深色 / 浅色 / 跟随系统** 一键切换，登录会话 30 分钟内免重复输密码。
5. **安卓 Root（Box Pro）无感自动化体验**
   - 配套独立刷机模块 **`box-pro-1.2.8.zip`**（位于 [GitHub Releases](https://github.com/SkYFly2233/NEU-campus-free/releases)），支持**按 WiFi 名称（SSID）与移动流量自动切换订阅**：连上校园网（如 `NEU-Mobile`）自动切「免流方案」，切到 5G/外网 WiFi 自动切「流量直连方案」，全程无感。
   - 内置 **「夜间免流直连（校园网）」**：在设定的北京时间夜间免费时段（如 `00:00–06:00`），自动将「国内域名」「国内 IP」代理组切换为 `DIRECT` 走校园网高速直连，天亮后自动恢复白天免流节点。

---

## 目录

- [一、这一套方案能实现什么功能？](#一这一套方案能实现什么功能)
- [二、部署前准备（VPS 与 IPv6 检查）](#二部署前准备vps-与-ipv6-检查)
- [三、全新安装 & 旧版本无损升级到新版](#三全新安装--旧版本无损升级到新版)
- [四、部署后按顺序配置 NEU Verge 四大控制台](#四部署后按顺序配置-neu-verge-四大控制台)
  - [第 0 步：首次登录管理后台](#第-0-步首次登录管理后台)
  - [第 1 步：流量控制台（/page）— 监控大屏、月配额与多用户](#第-1-步流量控制台page-监控大屏月配额与多用户)
  - [第 2 步：订阅节点台（/hub）— 管理本机节点与第三方机场](#第-2-步订阅节点台hub-管理本机节点与第三方机场)
  - [第 3 步：规则控制台（/rules）— 管理分流规则与规则订阅](#第-3-步规则控制台rules-管理分流规则与规则订阅)
  - [第 4 步：聚合订阅（/profiles）— 合成并获取新的统一订阅链接](#第-4-步聚合订阅profiles-合成并获取新的统一订阅链接)
- [五、电脑端导入 Clash Verge Rev](#五电脑端导入-clash-verge-rev)
- [六、安卓手机安装 Box Pro 实现 WiFi 自动切换与夜间直连](#六安卓手机安装-box-pro-实现-wifi-自动切换与夜间直连)
  - [6.1 下载并刷入 Box Pro](#61-下载并刷入-box-pro)
  - [6.2 打开面板并导入「免流」与「流量」两套聚合订阅](#62-打开面板并导入免流与流量两套聚合订阅)
  - [6.3 设置按 WiFi / 移动流量自动切换订阅](#63-设置按-wifi--移动流量自动切换订阅)
  - [6.4 开启「夜间免流直连（校园网）」](#64-开启夜间免流直连校园网)
  - [6.5 使用 Zashboard / MetaCubeXD 查看与切换节点](#65-使用-zashboard--metacubexd-查看与切换节点)
- [七、常见问题与排错](#七常见问题与排错)
- [致谢与开源证书](#致谢与开源证书)

---

## 二、部署前准备（VPS 与 IPv6 检查）

1. **服务器要求**：1 核 1G 内存（Ubuntu / Debian / CentOS 均可，推荐 Ubuntu），**必须同时具备公网 IPv4 和公网 IPv6 双栈**（如 CloudCone、RackNerd 等活动机，一般 2T～4T/月，宿舍合租很划算）。
2. **开启 IPv6**：部分商家（如 CloudCone）创建机器后需在后台手动启用 IPv6 并重启服务器。

   ![开启 IPv6 入口](images/image-20260813234440624.png)
   ![IPv6 已开启](images/image-20260813234624307.png)

3. **SSH 登录并验证双栈**：使用 FinalShell 等终端工具以 `root` 登录后运行 `ip addr`，确认同时存在公网 `inet`（IPv4）与 `inet6`（IPv6）。
4. **测试 IPv6 连通性**：在自己电脑的命令提示符（cmd）中执行：
   ```cmd
   ping -6 -n 20 你服务器的IPv6地址
   ```
   丢包率 0% 且延迟稳定即可继续部署；新开的 IPv6 若暂时 ping 不通，通常等待 1～2 天路由收敛即可恢复。

---

## 三、全新安装 & 旧版本无损升级到新版

### 3.1 全新 VPS 一键部署

在服务器终端中粘贴执行：

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/sing-box.sh) -l
```

- 菜单中选择 **`1`（极速安装模式）**，脚本会自动安装 `sing-box`（Hysteria2 + TUIC）、多用户管理器、独立 Nginx、Python 依赖（`python3-yaml`）以及全新的 **NEU Verge 四个网页控制台**。
- 请耐心等待出现 **「多用户管理器已经就绪」** 并回到 `root@xxx:~#` 提示符，不要中途按 `Ctrl+C`。
- 安装完成后创建第一个管理员用户（`0` 表示不限额，单位 GB）：
  ```bash
  sb-user add admin 0
  ```
  终端会输出你的**管理员控制台地址**（形如 `http://服务器IP:端口/user/64位令牌/page`），请妥善保存，不要泄露给他人。

### 3.2 老版本如何无损更新到新版（保留现有用户与流量）

如果你之前已经部署过旧版 `NEU-campus-free`，**无需卸载重装、不会丢失任何用户和流量记录**，在服务器终端执行下面一段命令即可原地升级到最新 4 页面 UI + 实时监控图表 + 聚合订阅：

```bash
set -e
RAW="https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main"

# 1. 安装聚合订阅所需的 PyYAML 依赖
apt-get update -y && apt-get install -y python3-yaml 2>/dev/null || pip3 install -q pyyaml

# 2. 备份旧脚本并拉取最新后端与 4 个前端页面
cp -a /etc/sing-box/users.db /etc/sing-box/users.db.bak.$(date +%Y%m%d%H%M%S)
curl -fsSL "$RAW/sb-user.py"        -o /etc/sing-box/sb-user.py        && chmod 700 /etc/sing-box/sb-user.py
curl -fsSL "$RAW/sub_hub.py"        -o /etc/sing-box/sub_hub.py        && chmod 644 /etc/sing-box/sub_hub.py
curl -fsSL "$RAW/admin-page.html"   -o /etc/sing-box/admin-page.html   && chmod 600 /etc/sing-box/admin-page.html
curl -fsSL "$RAW/sub-hub.html"      -o /etc/sing-box/sub-hub.html      && chmod 600 /etc/sing-box/sub-hub.html
curl -fsSL "$RAW/rules-hub.html"    -o /etc/sing-box/rules-hub.html    && chmod 600 /etc/sing-box/rules-hub.html
curl -fsSL "$RAW/profiles-hub.html" -o /etc/sing-box/profiles-hub.html && chmod 600 /etc/sing-box/profiles-hub.html

# 3. 确认 Nginx 已放行 /hub /rules /profiles 及 /sub/<token> 聚合订阅路由
if ! grep -q "location ~ \^/sub/" /etc/sing-box/nginx.conf; then
  sed -i 's|page|page\|hub\|rules\|profiles|g' /etc/sing-box/nginx.conf
  sed -i '/location = \/user\//i \    location ~ ^/sub/[A-Za-z0-9_-]{32,128}$ {\n        proxy_pass http://127.0.0.1:18081;\n        proxy_set_header Host $http_host;\n        proxy_set_header X-Real-IP $remote_addr;\n    }\n' /etc/sing-box/nginx.conf
  nginx -t -c /etc/sing-box/nginx.conf && systemctl reload sing-box-nginx.service 2>/dev/null || nginx -s reload -c /etc/sing-box/nginx.conf
fi

# 4. 重启后台服务（数据库新表会在启动时自动建好）
systemctl restart sb-user-web.service
systemctl is-active sb-user-web.service
echo "升级完成！刷新管理网页即可体验新版 UI。"
```

> 如果升级后访问 `/sub/...` 仍返回 404，也可以直接重跑一次 `bash <(curl -fsSL https://raw.githubusercontent.com/SkYFly2233/NEU-campus-free/main/sing-box.sh) -l` 覆盖刷新 Nginx 配置。

---

## 四、部署后按顺序配置 NEU Verge 四大控制台

新版控制台采用仿 **Clash Verge Rev** 的可折叠左侧导航栏，包含 **4 个核心页面**，左下角支持 **「🌓 跟随系统 / 🌙 深色模式 / ☀️ 浅色模式」** 一键切换以及 **「收起菜单」**。

**强烈建议首次部署后按照下面的先后顺序依次配置：**
> **① 流量控制台（设配额、建用户） → ② 订阅节点台（加机场、测延迟） → ③ 规则控制台（微调分流规则） → ④ 聚合订阅（组合生成并复制最终订阅链接）**

---

### 第 0 步：首次登录管理后台

在浏览器打开部署后生成的管理地址 `http://服务器IP:端口/user/你的管理员令牌/page`：

- 首次打开会提示设置管理员账号与密码（至少 6 位）；以后打开进入登录弹窗，输入账号密码即可进入。
- 单个浏览器登录成功后 **30 分钟内免重复输密码**；超时、更换浏览器或更换设备需重新登录。
- 如忘记密码，在服务器终端执行 `sb-user reset-web-password` 即可立即清空重设（不影响任何用户的正常上网）。

![管理员登录](images/ui-01-login.png)

---

### 第 1 步：流量控制台（`/page`）— 监控大屏、月配额与多用户

左侧菜单点击 **「流量控制台」**，这里是服务器总览与多用户管理中心：

![流量控制台](images/ui-02-traffic-console.png)

**核心功能：**
- **2×2 实时监控大屏**：
  - **实时网速（60 秒波形）**：每秒刷新全服实时速率与 60 秒峰值。
  - **近 30 天流量趋势（北京时间）**：柱状图按日统计，右上角下拉框可在「全服总计」与任意单个用户之间切换，鼠标悬停查看当日详情。
  - **服务器月流量配额环**：显示本月已消耗百分比、上传/下载/剩余流量与「剩余 X 天重置」倒计时。
  - **VPS 健康状态（5 秒刷新）**：实时监测 `sing-box` 运行状态与连续运行时长，以及 CPU、内存、磁盘占用。
- **用户与额度管理**：
  - 表格新增 **「接入协议栈」** 列，根据最近 60 秒双栈防火墙流量实时显示每位用户当前是 `IPv6`（免流）、`IPv4`、`双栈 v4+v6` 还是 `空闲`。
  - 点击右上角 **「设置月流量」** 可填写你 VPS 的实际月套餐上限（如 `4 TB`），同步更新订阅进度条；点击 **「＋ 新建用户」** 可为舍友或自己的不同设备创建独立账号（额度填 `0` 表示不限额）。

![设置服务器月流量](images/ui-03-server-quota.png)

---

### 第 2 步：订阅节点台（`/hub`）— 管理本机节点与第三方机场

左侧菜单切换到 **「订阅节点台」**，把所有要用到的代理节点集中到这里：

![订阅节点台](images/ui-04-sub-hub.png)

**核心功能与操作：**
1. 系统已自动内置 **`VPS-admin（本机默认）`** 节点组（包含你 VPS 上自动生成的 Hysteria2 与 TUIC IPv4/IPv6 节点）。
2. 如果你还购买了外部第三方机场，可在中间栏顶部填入**订阅名称**和**私密订阅链接**，点击 **「+ 添加并拉取节点」**（带绿色「仅存本地 · 不入库」标记，绝不泄露到 GitHub）。
3. 点击左侧任意订阅卡片，右侧即显示该订阅的全部节点：
   - 第三方机场节点会自动**按国家/地区折叠分组**（同一地区超过 3 个节点独立成组，不足 3 个自动归入「其他地区」）。
   - 支持点击单个节点卡片测速、按地区批量测速、全组测速以及按延迟排序，同时支持给订阅改名、刷新和删除。

---

### 第 3 步：规则控制台（`/rules`）— 管理分流规则与规则订阅

左侧菜单切换到 **「规则控制台」**，这里决定哪些网站/App 走直连、哪些走特定机场、哪些走本机免流：

![规则控制台](images/ui-05-rules-hub.png)

**核心功能与默认规则顺序（严格按从上到下优先匹配）：**
- **DNS**：`Fake-IP-Filter`（内置 DNS 过滤规则集）
- **`#1 私有 / 内网 IP (private_ip)`**（内置局域网/内网直连）
- **`#2 校内网站`** — 默认已预置公开规则集 `rules/school.list`（东北大学域名与 8 段校园网 IPv4 网段，可删可改）
- **`#3 广告屏蔽 (reject)`**（内置去广告规则集）
- **`#4 直接连接`** — 默认已预置 `rules/direct.list`（组网 Tailscale / Moonlight 串流 / 微信 QQ / 百度网盘 / 小米全系 / 银行政务 / 国内主流购物与美团等，开代理易风控或原生 IPv6 友好的应用）
- **`#5 必须走特定代理`** — 默认已预置 `rules/sub2.list`（如 X/Twitter 等需要特定地区/机场节点的应用）
- **`#6 必须走本机默认代理`** — 默认已预置 `rules/sub1.list`（Google / AI / 学术 / 漫画 / 微软等必须外网才能用的站点与包名）
- **`#7 自定义可选代理`** — 留给你按需灵活切换的软件
- **`#8 国内域名 (cn_domain)`** & **`#9 国内 IP (cn_ip)`** — 其余所有国内流量（例如 B 站等未单独列出的国内应用都会落在这里）
- **`#10 其余国外网站 (MATCH 兜底)`** — 兜底规则

**日常自定义：**
- 每个规则组都支持 **开关启用/停用**、**点击「改名」**（会同步更新到客户端显示的策略组名），也可以在顶部新增自定义规则组。
- 在右侧既可以**粘贴远程 `.list` / `.yaml` 规则订阅链接**（自动展开在下方表格中预览），也可以**单条添加**或**批量导入**域名、Windows 进程名（`PROCESS-NAME,xxx.exe`）、安卓包名（`PROCESS-NAME,com.xxx`）与 IP 网段。

---

### 第 4 步：聚合订阅（`/profiles`）— 合成并获取新的统一订阅链接

完成前 3 步后，左侧菜单切换到 **「聚合订阅」**，这里就是**把节点池 + 规则组打包生成最终订阅链接**的地方！

![聚合订阅](images/ui-06-profiles-hub.png)

**操作步骤：**
1. **选择或新建方案**：左侧默认自带「电脑端 (Clash Verge)」「安卓端 (手机/平板)」「软路由 (OpenClash)」3 套方案；你也可以点击卡片上的 **「复制方案」「改名」** 快速为手机建两套方案——例如 **`手机-免流`** 和 **`手机-流量`**（供后文 Box Pro 自动切换使用）。
2. **勾选节点来源与绑定账号**：
   - 在「基础设置与节点来源」中勾选要合并进本订阅的节点池（如同时勾选 `VPS-admin` 和第三方机场）。
   - 「本机 VPS 绑定账号」选择该设备归属的用户（用于精确统计该设备的独立流量）。
3. **一键套用分流模式预设（最省心）**：
   - **🎓 免流模式（IPv6 优先）**：校园网专用！国内流量（`cn_domain` / `cn_ip`）与国外免流流量默认全部走本机 VPS IPv6 免流，同时保留你已配置好的「必须走特定代理」组指向第三方机场指定地区。
   - **📱 流量模式（国内直连）**：外出用手机 5G 流量或非校园网 WiFi 专用！国内流量走 `DIRECT` 直连不绕路，国外与特定代理按需走代理。
   - **⚡ 直连模式（极简代理）**：最大限度直连，仅必须代理的分组走代理。
   - 也可以在下方表格逐行精细调整每个规则组的「分流动作」「节点来源」「地区筛选」和「选点模式」，修改后**自动保存**，随时可点右上角「↺ 还原默认」或「👁️ 预览 YAML」。
4. **在哪里找到并复制新的订阅链接？**
   - 就在页面最顶部 **「🔗 统一聚合订阅链接」** 卡片里！点击蓝色 **「复制链接」** 按钮即可复制完整地址（形如 `http://你的VPS:端口/sub/64位令牌`）。
   - 如果怀疑链接泄露，点击右侧 **「轮换令牌」** 即可让旧链接立即失效并生成新链接。

---

## 五、电脑端导入 Clash Verge Rev

1. 打开 **Clash Verge Rev** → 左侧进入 **「订阅」** → 粘贴上面在「聚合订阅」页复制的电脑端链接 → 点击 **「导入」** 并选中激活。
2. 打开 **「系统代理」**；如需让 Steam、Xbox、游戏或命令行工具也走免流，请开启 **「虚拟网卡模式（TUN）」**（首次使用需点击右侧小扳手图标安装服务）。
3. 切换到 **「代理」** 页面，可以看到所有策略组已经**与网页规则控制台 1:1 按顺序对应**（含你改过的组名）：

   ![Clash Verge Rev 代理组效果](images/ui-07-clash-groups.png)

4. **小提示（Tailscale / Moonlight 局域网串流）**：
   - 聚合订阅已经默认在生成的配置里写入 `tun.route-exclude-address` 排除 Tailscale 的 IPv4（`100.64.0.0/10`）和 IPv6（`fd7a:115c:a1e0::/48`）网段；如果你本地 Clash Verge Rev 开启了自定义覆写导致串流受阻，在虚拟网卡设置中确认这两个网段处于排除列表即可畅通。

---

## 六、安卓手机安装 Box Pro 实现 WiFi 自动切换与夜间直连

如果你使用的是**已 Root（KernelSU / Magisk）的安卓手机或平板**，强烈推荐使用本仓库配套的 **Box Pro (`box_sub_pro`)** 透明代理模块，实现**开机自启、系统级透明代理、按 WiFi 自动切换免流/流量方案、夜间免费时段自动切国内直连**。

> 非 Root 安卓设备可直接使用 **Clash Meta for Android / FlClash**，直接导入上面「聚合订阅」生成的安卓端链接即可。

### 6.1 下载并刷入 Box Pro

1. 前往本仓库的 **[GitHub Releases 页面](https://github.com/SkYFly2233/NEU-campus-free/releases)** 下载最新刷机包 **`box-pro-1.2.8.zip`**（模块源码位于本仓库 [`box/`](box/) 目录，与原版 `box_for_root` 完全隔离共存且互斥防冲突）。
2. 打开 **KernelSU**（或 Magisk）→ 「模块」→「从本地安装」→ 选择 `box-pro-1.2.8.zip`。
3. 刷入过程中按音量键选择安装 **`mihomo`** 内核，完成后重启手机。
4. 重启后可在 KernelSU 模块列表中启动服务，确认日志显示 `IPv4 TUN 规则创建完成`、`IPv6 TUN 规则创建完成`、`mihomo 已连接` 即表示运行正常：

   <img src="images/box-01-ksu-start.jpg" alt="KernelSU 启动 Box Pro 日志" width="320">

### 6.2 打开面板并导入「免流」与「流量」两套聚合订阅

1. 在 KernelSU 模块列表中点击 **Box Pro 的「打开 WebUI」**，或者在手机浏览器访问 `http://127.0.0.1:9099/`（建议点击面板顶部的 **「添加到桌面」** 生成独立 PWA 图标，以后像普通 App 一样直接点开）。
2. 建议先在电脑网页的「聚合订阅」页为手机准备好两套方案并分别复制链接：
   - **方案 A（命名为 `免流`）**：使用「免流模式（IPv6 优先）」预设；
   - **方案 B（命名为 `流量`）**：使用「流量模式（国内直连）」预设。
3. 在 Box Pro 面板的 **「添加新订阅」** 中，依次填入名称和对应的聚合订阅链接，点击 **「添加并拉取订阅」**：

   <img src="images/box-02-panel-add-sub.jpg" alt="Box Pro 添加订阅面板" width="320">
   <img src="images/box-03-saved-subs.jpg" alt="Box Pro 已保存的免流与流量订阅" width="320">

### 6.3 设置按 WiFi / 移动流量自动切换订阅

往下滑动到 **「按网络自动切换」** 卡片，开启右上角绿色开关（匹配优先级：**指定 WiFi 名称 > 其他 WiFi 默认 > 移动流量**）：

1. **移动流量时使用**：选择 **`流量`**（出门用 4G/5G 时国内全直连，省电低延迟且不消耗 VPS 流量）。
2. **其他 WiFi 默认使用**：根据习惯选择 `免流` 或 `流量`，点击 **「保存规则并立即检测」**。
3. 在下方的 **「指定 WiFi 名称（SSID）专属订阅」** 中，直接从「手机历史连过的 WiFi」列表点选（或点「填入当前 WiFi」）选中校园网 WiFi（例如 **`NEU-Mobile`**），下方「连上该 WiFi 时切换到」选择 **`免流`**，点击 **「添加 / 更新该 WiFi 规则」**。

   <img src="images/box-04-net-autoswitch.jpg" alt="Box Pro 按网络自动切换" width="320">
   <img src="images/box-05-wifi-ssid-rules.jpg" alt="Box Pro 指定 WiFi SSID 规则" width="320">

设置完成后，每次手机连上 `NEU-Mobile` 校园网会自动切到 `免流` 订阅，断开校园网切回 5G 流量会自动切回 `流量` 订阅，下方「最近自动切换记录」可实时查看切换日志。

### 6.4 开启「夜间免流直连（校园网）」

针对校园网夜间免费时段（不计费），无需手动换订阅——继续往下滑动到 **「夜间免流直连（校园网）」** 卡片：

1. 打开右上角开关。
2. 设置 **开始时间** 和 **结束时间**（均为**北京时间**，默认 `00:00` ～ `06:00`，可按学校政策自由调整如 `00:00` ～ `05:00`）。
3. 选择 **生效网络范围**（全部网络或仅 WiFi）。
4. **自动匹配的国内代理组关键词** 默认已完美适配本项目聚合订阅（`国内域名,cn_domain,国内 IP,国内IP,cn_ip,国内直连`），下方「已识别国内代理组」会自动列出当前识别到的 `国内 IP (cn_ip)` 和 `国内域名 (cn_domain)`。
5. 点击 **「保存设置」** 即可！到点会自动将国内代理组切为 `DIRECT` 走校园网高速直连，时段结束后自动恢复回白天原节点；也可以随时点击 **「测试切 DIRECT」** / **「恢复白天节点」** 立即验证效果：

   <img src="images/box-06-night-direct.jpg" alt="Box Pro 夜间免流直连设置" width="320">

### 6.5 使用 Zashboard / MetaCubeXD 查看与切换节点

点击 Box Pro 面板顶部的 **「打开 Zashboard」**，即可进入原生 Mihomo 图形面板（MetaCubeXD / Zashboard），实时查看所有代理组、测速、查看连接与手动切节点：

<img src="images/box-07-zashboard.jpg" alt="MetaCubeXD / Zashboard 代理组界面" width="320">

---

## 七、常见问题与排错

- **Q1：导入聚合订阅后节点全部超时怎么办？**
  1. 先用电脑 `ping -6 你服务器的IPv6地址` 确认校园网到 VPS 的 IPv6 通畅；
  2. 在服务器执行 `systemctl status sing-box.service --no-pager` 确认 `sing-box` 为 `active (running)`；
  3. 检查 VPS 商家防火墙/安全组是否放行了用户的 Hysteria2 / TUIC UDP 端口（默认 `30000+`、`40000+`）。
- **Q2：网页提示 403 或打不开管理页面？**
  - 管理网页只能通过**第一个管理员用户**的令牌路径 `/user/<管理员令牌>/page` 访问；普通用户令牌只能拉取订阅，不能进管理后台。可在服务器执行 `sb-user list` 或 `sb-user show admin` 重新查看完整地址。
- **Q3：忘记管理网页密码怎么办？**
  - 在服务器终端执行 `sb-user reset-web-password`，无需重启服务，刷新网页即可重新设置管理员账号密码。
- **Q4：修改了 GitHub 公开规则（`rules/*.list`）后怎么生效？**
  - 在「规则控制台」点击对应规则链接右侧的 **「刷新」** 按钮，然后客户端更新一下聚合订阅即可拉到最新规则。
- **Q5：执行 `sb-user` 提示 `command not found`？**
  - 说明安装脚本中途被中断，未安装完成。请重新运行一键安装命令并等待出现「多用户管理器已经就绪」。

---

## 致谢与开源证书

- 本项目底层 `sing-box` 部署逻辑修改自 [fscarmen/sing-box](https://github.com/fscarmen/sing-box)，手机端模块 `box/` 基于 [Box for Root](https://github.com/taamarin/box_for_magisk) 深度二次开发。
- **免责声明**：本项目仅供网络技术学习与校园网 IPv6 双栈研究，请遵守当地及服务器所在地法律法规，严禁用于任何商业或违法用途。
- **开源证书**：本项目遵循 GNU GPL v3 许可证（详见 [LICENSE](LICENSE)）。任何复制、分发或修改须保留原版权声明并以相同许可证开源。
