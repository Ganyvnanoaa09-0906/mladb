# USB 抓包记录（usbmon）

抓包位置：WSL 里 `/sys/kernel/debug/usb/usbmon/1u`（相机挂在 vhci，bus=1）
工具：`cat /sys/kernel/debug/usb/usbmon/1u > cap.log`，同时跑 mladb 命令

## 一次成功的 FileOpen（pull ML/README）

```
# 1) 命令容器（24 字节 = 12 头 + 3 参数）
18 00 00 00 | 01 00 | E8 A1 | 02 00 00 00 | 10 00 00 00 | 00 00 00 00 | 00 00 00 00
len=0x18    type=1  code=0xA1E8  tid=2        param1=0x0010  param2=0      param3=0

# 2) 数据容器头（12 字节，len 含头）
15 00 00 00 | 02 00 | E8 A1 | 02 00 00 00
len=0x15(21) type=2  code=0xA1E8  tid=2

# 3) 数据本体（9 字节，单独一次 USB 传输！）
4D 4C 2F 52 45 41 44 4D 45      "ML/README"
```

**关键点：第 2 步和第 3 步是两次独立的 USB 传输。**
把 12+9=21 字节一次性写出去，相机会只吃掉头、然后永远等数据 → PTP 线程卡死。

## FileRead（512 字节块 + skip 续传）

```
命令：18 00 00 00 0100 E8A1 tid 11000000 | 00 02 00 00 | 00 00 00 00
                param1=0x0011  param2=0x200(512)  param3=0 (skip)

续传时 param3 递增：0x200 / 0x400 / 0x600 …
```

## 读响应时的坑

- 一次 `ep_in.read()` 可能同时收到 **data 容器 + response 容器**（粘在一起）
- 若按"只读一个容器"的写法解析，响应会被吃掉 → 下一次读超时
- 正确做法：维护接收缓冲区，按容器头里的 length 切分，余量留给下次

## 失败现场（大文件）

```
读 512B 块若干次后：
  FileRead 命令发出 → 无 data → 无 response → 端点 halt（EIO）
  之后 usbver / mem read 全部无响应，必须拔电池或拨电源
  已排除：块大小、块间延时、clear_halt、tid、响应缓冲
  怀疑：Canon PTP 侧每会话累计资源耗尽（~26 次事务后）
```
