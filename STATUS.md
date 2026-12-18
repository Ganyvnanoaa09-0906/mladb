# mladb 状态报告（2026-12-14 下午）

## 一句话

相机版 ADB 的**控制面已通**（版本/内存/发数据/小文件拉取），
**大文件传输卡在相机侧**（持续传输 13~300KB 后 PTP 端点 stall，需拨电源恢复）。

## 已验证可用（真机）

| 命令 | 说明 |
|---|---|
| `mladb devices` | 列出相机 |
| `mladb usbver` | ML PTP 握手（版本 0.2） |
| `mladb version` | 固件/commit/构建时间/构建者 |
| `mladb mem read 0x800000 48` | 读相机 RAM（读到自家引导头） |
| `mladb mem write` | 写相机 RAM |
| `mladb tempdata <hex>` | 往相机发数据 |
| `mladb pull "ML/README"` | 小文件拉取（1594B 完整） |
| `mladb fdebug` / `flog` | 固件内部状态 / 事件日志 |
| `mladb reset` | PTP DeviceReset（实验） |

## 大文件为什么卡（已排除的假设）

```
✗ 块大小（512 / 1K / 4K 都试过）
✗ 块间延时（0 / 50 / 150ms）
✗ transaction id 错（已修：数据容器沿用命令 tid）
✗ 响应缓冲太小（64B → 已改 64KB + 余量缓冲）
✗ skip 断点续传（能续，但再次 stall）
✗ 每 16 块重置会话（stall 提前到 24KB）
✗ 主机侧 clear_halt 重试
```

**新证据：gphoto2（标准客户端）在这种 ML PTP 构建下连 OpenSession 都超时**
→ 说明 ML 的 PTP 层与标准会话方式不兼容，长时间/多次事务后状态会坏

## 已准备好的三个固件

| 目录 | 大小 | 用途 |
|---|---|---|
| `D:\work\ml\zh-ptp` | 448,064 B | 带探针+skip 续传（当前卡上） |
| `D:\work\ml\zh-ptp0` | 448,064 B | FileRead 响应改 0 参数（贴近上游 GetMemory 写法，待测） |
| `D:\work\ml\zh-noptp` | 443,072 B | 关闭 ML PTP 的对照版（验证 gphoto2 是否正常） |

## 回到电脑后的下一步

1. 相机开机 → 我跑 `when_ready.sh`（小文件回归 + 大文件，看 0 参数版有没有改善）
2. 若仍 stall：换 `zh-noptp` 对照，确认是 ML PTP 层的问题
3. 终极方案（需要逆向）：从相机导 ROM（ML 调试菜单 → 导出ROM和RAM）后
   用 REA 分析 Canon 的 PTP 数据阶段实现
   或分析官方 70D00112.FIR（Canon 加密，ML 的 fir_tool2.py 只支持到 6D）

## 工具位置

```
D:\work\cam\mladb.py          主工具
D:\work\cam\mladb\            工具包（README + 固件补丁 + 抓包笔记）
/root/mladb/mladb.py          WSL 里的副本（实际运行用这个）
D:\work\ml\STATE.md           全部踩坑记录（第九节）
```
