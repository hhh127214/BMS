# XM3568-2U-GW 上机 runbook（模型 A 原生部署）

> 所有硬件事实来自《XM3568-2U-GW-CMIAR162_Debian 系统使用说明书》：
> - 系统 **Debian 12 Server**，内核 **4.19.232**，架构 **aarch64（RK3568）**
> - 默认管理口 **LAN1 IP = 192.168.1.100**；账户 **ar162 / ar162**（sudo 密码同）
> - 16 路串口设备节点 = **/dev/COM1 … /dev/COM16**（大写 COM、从 1 数，非 /dev/ttySx）
> - 6 电口 + 2 光口节点：end0/end1、enP1p17s0/enP2p33s0、enp3s0…enp6s0
> - 永久静态 IP 走 **/etc/network/interfaces**（Debian ifupdown），不是 NetworkManager
>
> ⚠️ **上机先认清：当前 device_side 是 `DeviceSideSim`（进程内模拟六路数据源），
> 不连真实 13/ Modbus 主站 / 21/ 645 主站**。本 runbook 跑起来的是
> 「**模拟数据闭环 + IEC104 上送**」。真实设备接入（把 13/21 主站接进 device_side）
> 是独立工作流，不在本次范围。ser2net 步骤仅作准备。

---

## 阶段 0 — 上电、改密、联网

1. **接 LAN1**（调试口，默认 192.168.1.100）到笔记本，笔记本设同网段 IP（如 192.168.1.50/24）。
2. **SSH 登录**（推荐）：
   ```bash
   ssh ar162@192.168.1.100      # 密码 ar162
   ```
   若 SSH 连不上（系统可能只开了串口控制台），用串口调试口 + putty 登录，再开 sshd：
   ```bash
   sudo systemctl status ssh || sudo systemctl enable --now ssh
   ```
3. **立刻改弱口令**（ar162/ar162 太弱）：
   ```bash
   passwd                # 改 ar162 登录口令
   sudo passwd           # 改 root 口令（sudo 密码）
   ```
4. **配永久静态 IP**（编辑 /etc/network/interfaces，举例把 LAN1=end0 设成 192.168.1.100）：
   ```bash
   sudo vi /etc/network/interfaces
   # 增加：
   #   auto end0
   #   iface end0 inet static
   #     address 192.168.1.100
   #     netmask 255.255.255.0
   #     gateway 192.168.1.1
   sudo systemctl restart networking   # 或 reboot
   ```
5. **确保能装包**（apt 需要 internet）。三选一：
   - 另一个口（如 enP1p17s0）接可上网的交换机，配 DHCP：`sudo dhclient enP1p17s0`
   - **4G**：`4G-NDIS`（说明书 3.9，SIM7906E 拨号，拿到 IP 即通）
   - **WIFI**：`nmcli device wifi connect <SSID> password <密码>`
   ```bash
   ping -c3 baidu.com     # 能通再继续
   ```

---

## 阶段 1 — 准备工具链（aarch64 原生编译）

```bash
uname -m                 # 期望 aarch64
gcc --version; g++ --version; make --version; python3 --version
# 缺哪个装哪个：
sudo apt update
sudo apt install -y build-essential make git python3 ser2net
# build-essential 含 gcc/g++/make；git 用于拉仓库；ser2net 留到真实设备阶段
```

---

## 阶段 2 — 把代码弄到设备上

**方式 A（git 克隆，推荐，需仓库可读）**：
```bash
cd ~
git clone https://github.com/hhh127214/BMS.git      # 读操作匿名可用
# 若私有库 clone 401/403，改用方式 B
```
> 注：仓库的 `vendor/lib60870` 是**已落地目录**（非 submodule），clone 一次即得全部，无需 `submodule update`。

**方式 B（U 盘离线，最稳）**：
```bash
# 在开发机把整个 BMS 目录拷到 FAT32/exFAT U 盘
# 插到 3568 的 USB 口，自动挂载或手动挂：
lsblk                              # 看盘符，通常是 /dev/sda1
sudo mount /dev/sda1 /mnt
cp -r /mnt/BMS ~/
umount /mnt
```

**放哪儿**：建议 `/opt/ems/BMS`（生产态）。本 runbook 下面用 `EMS=/opt/ems/BMS` 指代。
```bash
sudo mkdir -p /opt/ems && sudo cp -r ~/BMS /opt/ems/BMS
EMS=/opt/ems/BMS
cd "$EMS"
```

---

## 阶段 3 — 构建（build-verify，首次实编）

```bash
cd "$EMS"
bash scripts/build_linux.sh
# 末尾应见到：
#   === BUILD OK ===
#   -rwxr-xr-x ... 11/build/rtdb_initializer 11/build/device_side 11/build/ems_side
#   -rwxr-xr-x ... P3/build/iec104_gateway P3/build/iec104_master
#   vendor/lib60870/.../lib60870.a
```
- 这一步是**首次在 aarch64/Linux 上实编** `21/src/dlt645_tcp_link.h` 的 POSIX 分支和 lib60870。
  若报 POSIX 编译错（socket/select/fcntl 相关），把报错贴回来。
- 想顺带编现场工具（main_field / modbus_probe / meter645）：
  ```bash
  BUILD_TOOLS=1 bash scripts/build_linux.sh
  ```

---

## 阶段 4 — 起服务（install-verify，模拟数据闭环）

```bash
cd "$EMS"
sudo bash 19/scripts/install_systemd.sh --root "$EMS"
# 脚本会：校验 4 个产物存在 → 建 log/19/build/config/point-map
#        → 写 conf/supervisor.json（4 进程、去 .exe）
#        → 把 19/conf/ems_site.service 的 __EMS_ROOT__ 替换后落到
#          /etc/systemd/system/ems_site.service → daemon-reload + enable --now
```

**看状态**：
```bash
systemctl status ems_site
journalctl -u ems_site -f          # 守护器日志（Ctrl-C 退出跟踪）
ls "$EMS"/log                       # 各子进程 .out.log + supervisor.log
```

**判就绪**（每个子进程打到自己的横幅才算起来，守护器据此级联）：
```bash
grep -h -E '\[INITIALIZER\] segment|\[DEVICE\] connected|\[EMS\] connected|从站已监听' "$EMS"/log/*.out.log
# 应四行都出现；缺哪个就是哪个没起来
```

**跑一次 preflight**：
```bash
python3 "$EMS"/19/src/ems_supervisor.py --root "$EMS" check
# 期望：[CHECK OK] 进程清单可用（可执行文件齐、依赖不成环）
```

**到这就成了**：模拟数据的 EMS 闭环 + IEC104 网关已在 2404 监听。
可用任意 IEC104 主站模拟器连 `3568的IP:2404` 验证上送（默认 CA=1、内置上送 24/下行 6 点）。
> 此时数据是**模拟**的（device_side 用 DeviceSideSim），不是真机读数。

---

## 阶段 5 —（可选）真实 RS485 设备接入准备

> 仅当要把真机接进来才做。且注意：**当前 device_side 不消费这些端口**，
> 配了 ser2net 也只是"端口已开、无人连"。真正接通需把 13/ Modbus 主站 + 21/ 645 主站
> 接进 device_side 进程（独立工作流）。

1. 改模板里的设备节点（说明书是 /dev/COMx，不是 ttySx），按实际接线选端口：
   ```bash
   sudo apt install -y ser2net
   sudo cp "$EMS"/19/conf/ser2net.conf.example /etc/ser2net/ser2net.yaml
   sudo vi /etc/ser2net/ser2net.yaml     # 把 9600n81 改成设备铭牌速率/校验
   sudo systemctl restart ser2net
   ss -ltnp | grep -E ':201(0[0-9]|1[0-5])$'   # 16 个端口应监听 127.0.0.1
   ```
2. 端口映射：COM1→20100, COM2→20101, … , COM16→20115（见模板）。
3. EMS 设备侧将来连 `127.0.0.1:201xx`（本机回路）即可，无需改 C++。

---

## 阶段 6 — 运维

```bash
systemctl restart ems_site          # 整体重启（守护器会级联重启 4 子进程）
systemctl stop  ems_site           # 停机（KillMode=control-group 连带清子进程）
# 共享内存段是 SysV SHM，进程全退后可能驻留内核：
ipcs -m                            # 看段
sudo ipcrm -m <shmid>              # 必要时手动清（下次启动由初始化器重建）
```

---

## 已知缺口（向上汇报时分开说）

1. **DeviceSideSim**：本次上机是"模拟数据演示"，不是真机接入。
2. **未实编/实装验证**：build_linux.sh、dlt645 POSIX 分支、install_systemd.sh 在本环境（Windows）无法编译，
   阶段 3/4 是它们**第一次**在真实 aarch64/Linux 跑——报错即第一手证据，贴回来即可。
3. 默认网关监听 2404、CA=1、内置 IOA 转发表；要改需在 15/ 界面导出
   `active.upstream` / `active.pointmap.csv` 放到 `$EMS/config/point-map/`。
