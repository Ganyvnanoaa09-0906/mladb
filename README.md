# mladb —— 相机版 ADB（Magic Lantern over PTP）

给 Canon EOS（Magic Lantern 固件）用的命令行工具：列设备、读版本、读写相机内存、
模拟按键、截屏、看电量/内存/任务，从相机拉文件。用 **pyusb** 直接讲 PTP 协议。

> 目标机：Canon EOS 70D + ML（需要 `CONFIG_PTP=y CONFIG_PTP_CHDK=y CONFIG_PTP_ML=y` 构建，见 `firmware/`）
> 接入方式二选一：
> - **Windows 原生（WinUSB）**：用 [Zadig](https://zadig.akeo.ie/) 把相机驱动换成 WinUSB，
>   `pip install pyusb libusb-package` 后直接跑 `python mladb.py …` —— 不用 usbipd
> - **Linux / WSL**：用 [usbipd-win](https://github.com/dorssel/usbipd-win) 把 USB 设备挂进 WSL

## 快速开始

```bash
# 1) 相机固件需要带 PTP 扩展（见 firmware/ 里的补丁 + 构建参数）
cd platform/70D.112
make -j4 ARM_BINPATH=/opt/xpack-arm-none-eabi-gcc-10.3.1-2.3/bin \
     CONFIG_PTP=y CONFIG_PTP_CHDK=y CONFIG_PTP_ML=y

# 2a) Windows：Zadig → 选 Canon Digital Camera → Replace Driver (WinUSB)
#     pip install pyusb libusb-package
python mladb.py usbver

# 2b) WSL（管理员 PowerShell）
usbipd bind --busid 3-2 --force
usbipd attach --wsl --busid 3-2
python3 mladb.py usbver

# 3) 用工具
python3 mladb.py devices
python3 mladb.py batt
python3 mladb.py mem read 0x800000 48
python3 mladb.py ps
python3 mladb.py bugreport
python3 mladb.py key menu
python3 mladb.py screenshot

# 交互式 shell（类似 adb shell）：逐行敲命令，help / exit
python3 mladb.py shell
#   shell@EOS70D:/ $ ls
#   shell@EOS70D:/ $ cd ML
#   shell@EOS70D:/ML/ $ ls
#   shell@EOS70D:/ML/ $ cat README
#   shell@EOS70D:/ML/ $ exit
# 或者只跑一条
python3 mladb.py shell -c "batt"
python3 mladb.py shell ls ML
```

> 环境变量：`MLADB_VERBOSE=1` 打协议日志；`MLADB_CHUNK`（默认 512）写卡块大小。

## 命令一览（36 个命令 + shell 内置）

### 设备 / 会话

| 命令 | 作用 |
|---|---|
| `devices` | 列出 USB 上的 Canon 设备 |
| `usbver` | ML PTP 扩展版本（0xA1E8 0x0000，握手） |
| `version` | 固件版本 / commit / 构建时间 / 构建者 |
| `reset` | 发 PTP DeviceReset（0x1008）；不需要会话，实验性 |

### 系统信息（adb 思路）

| 命令 | 作用 |
|---|---|
| `batt` | 电量 / 健康度 / 序列号 / 估算剩余 |
| `df` | 卡剩余空间 |
| `meminfo` | 可用内存 |
| `uptime` | 开机时长 |
| `ps` | 任务列表（name/pri/state/stack） |
| `top` | 按内存占用排序（前 N） |
| `getprop` | 读属性（型号、固件版本、BODY_ID 等） |
| `bugreport` | 一次保存 batt+df+meminfo+uptime+getprop+top → 文本文件 |

### 控制

| 命令 | 作用 |
|---|---|
| `reboot` | 软重启（prop_request_change PROP_REBOOT） |
| `key <name> [hold_ms]` | 模拟按键：half/full/set/menu/info/play/q/rec/up/down/left/right/zoom_in/out/wheel… |
| `screenshot` / `screencap` | 延迟后截屏 → 卡根 VRAM*.BMP（找 `VRAM*.BMP`） |

### 内存 / 函数

| 命令 | 作用 |
|---|---|
| `mem read <addr> <len>` | 读相机内存（hex+ascii） |
| `mem write <addr> <hex>` | 写相机内存 |
| `call <addr> [args…]` | 调相机函数（CHDK CallFunction，最多 10 个参数） |
| `dump <addr> <len> [out]` | 内存转储到本地文件 |
| `tempdata <hex>` | 通过 CHDK TempData 往相机内存发数据 |
| `gdbmem` / `gdb [port]` | GDB 邮箱调试桩（默认 3333） |

### 文件

| 命令 | 作用 |
|---|---|
| `pull <卡路径> <本地> [起始偏移]` | 标准 PTP GetPartialObject 拉文件（**只到 12288 字节**，见限制） |
| `push <本地> <卡路径>` | ML FileWrite 推文件（⚠ 未完成） |
| `fspull <卡路径> <本地> [start] [length]` | fs 邮箱读文件，支持范围续拉（**当前最远 135168 字节**） |
| `fopen` / `fread` / `fclose` / `fsinfo` | 文件句柄级操作 / fs 邮箱地址 |
| `chdkpull` | CHDK 原生 DownloadFile |
| `flog` / `probe` / `fdebug` | 事件日志 / data-out 分步探针 / 文件任务状态 |
| `menus` | 读 ML 菜单树（原始 hex） |
| `ls [路径]` | 列目录（固件 fs 邮箱 op 6 listdir，需带 listdir 的固件） |
| `cat <文件>` | 打印卡上文件内容（fs 邮箱读） |
| `shell [-c "命令"]` / `shell <命令>` | 交互式 REPL（adb 风格提示符 `shell@EOS70D:/ML/ $`），逐行跑上面这些命令 + 内置 `pwd` / `cd`（+ `ls` / `cat`）；`help` / `exit` |

## 协议笔记（血泪总结）

### ML 自有扩展：opcode `0xA1E8`（'ALEX'）

命令参数：`param1 = 子命令`，`param2/param3 = 参数`

| 子命令 | 作用 |
|---|---|
| `0x0000` | USB 版本（返回 major/minor） |
| `0x0001` | 版本字符串（param2 = 0..3） |
| `0x0002` | GetMemory（param2=地址, param3=长度） |
| `0x0003` | SetMemory（同上，数据随命令下发） |
| `0x0004` | GetMenus（返回菜单名列表） |
| `0x0010` | **FileOpen**（flags: 0=读 1=写；路径随命令下发；返回 size） |
| `0x0011` | **FileRead**（param2=长度, param3=跳过字节数 → 断点续传） |
| `0x0012` | **FileWrite**（param2=长度；数据随命令下发） |
| `0x0013` | **FileClose** |
| `0x0014` | 调试状态（任务启动/完成标志/结果/调用次数） |
| `0x0015` | 事件日志（环形 128 条） |
| `0x0020` | fs 邮箱地址（param0=地址, param1=大小）→ fspull / ls / cat 用；邮箱 op：1=open_r 2=open_w 3=read 4=write 5=close 6=listdir |

### CHDK 兼容扩展：opcode `0x9999`

`0 Version / 1 GetMemory / 2 SetMemory / 3 CallFunction / 4 TempData / 5 UploadFile / 6 DownloadFile / 7 ExecuteScript`
（ExecuteScript 上游未实现；DownloadFile 用 Canon 的 send_data 分段，主机侧很难对接）

### 主机侧的四个坑（必须按这个来）

1. **data-out 必须拆两次 USB 传输**
   ```
   写 [12B 容器头] → 短暂等待 → 写 [数据本体]
   合并成一包写 → Canon 只吃头，永远等第二包 → PTP 线程死锁（表现为超时/Err70）
   ```
2. **数据容器的 transaction id = 命令的 tid**（自己新生成会失败）
3. **读响应的缓冲区必须够大**（64B 缓冲遇到 1594B 数据包直接 stall）
   而且**一次 USB 传输里可能塞了 data + response 两个容器** →
   必须做接收缓冲，把余量留给下一次解析
4. **固件侧 FIO 不能在 PTP 线程里调**（会 Err70）
   → 独立任务 + `msleep` 轮询完成标志；
   `task_create` 返回的是任务 ID（0=失败），不是 0/1；
   不要在 PTP 线程里 `take_semaphore`

### 已知限制

- **大文件传输有相机侧上限**（实测）：
  - 标准 PTP `GetPartialObject`（0x101B）/ EOS 私有 `0x9107`：每会话最多 **12288 B**（3×4096），
    之后必超时；块大小只能 4096（8192 起第一发就挂）
  - ML 邮箱 `GetMemory` 读：最多 **135168 B**（33×4096）
  - 试过 EOS 事件流（SetRemoteMode / SetEventMode / GetEvent）、TransferComplete 0x9117、
    块大小扫描 —— 都没突破
  - **超时后相机 PTP 会卡死** → 拨电池 / 关机重开才能恢复
- `push` 会触发 Err 70（相机内部错误），恢复需拔电池

## 固件补丁

`firmware/ptp-ml-fileops.patch` 是对上游 `magiclantern_simplified` 的改动：
- 新增 0x0010~0x0013 文件操作、0x0014 调试、0x0015 日志
- 独立任务 `ml_ptp_fio` 执行 FIO
- `INIT_FUNC` 里创建任务（PTP 线程创建会失败）

构建需要：`CONFIG_PTP=y CONFIG_PTP_CHDK=y CONFIG_PTP_ML=y`
另外要修几处上游死代码（`SmallAlloc` → `malloc`、`menu_get_root` 缺声明、
`ptpPropSetUILock` 缺声明 → 允许隐式声明）。

## 目录

```
mladb.py                         主工具（单文件，依赖 pyusb；
                                 Windows 上另装 libusb-package 提供 libusb DLL）
firmware/ptp-ml-fileops.patch    固件补丁
docs/usbmon-notes.md             USB 抓包分析记录
```

## License

[0BSD](LICENSE) — BSD Zero Clause License. See [LICENSE](LICENSE).
