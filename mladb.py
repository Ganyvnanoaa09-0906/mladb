#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""mladb —— 相机版 ADB（Magic Lantern over PTP）

用法：
    mladb devices                   列出相机
    mladb version                   读 ML 版本 / commit / 构建时间
    mladb usbver                    ML PTP 扩展版本（握手）
    mladb mem read  <addr> <len>    读相机内存（hex 输出）
    mladb mem write <addr> <hex>    写相机内存
    mladb call <addr> [args...]     调用相机函数（最多 10 个参数）
      mladb pull <卡上路径> <本地>    从卡上拉文件
      mladb push <本地> <卡上路径>    推文件到卡
      mladb menus                     读菜单树（原始 hex）
      mladb shell                     交互式 shell（逐行跑命令；help / exit）

  依赖：pyusb（apt install python3-usb）；相机需通过 usbipd 挂进 WSL。
协议参考：Magic Lantern src/ptp-ml.c（opcode 0xA1E8）、src/ptp-chdk.c（opcode 0x9999）
"""

import os
import sys
import threading
import time

import usb.core
import usb.util

try:
    import libusb_package as _libusb_package
    _USB_BACKEND = _libusb_package.get_libusb1_backend()
except Exception:
    _USB_BACKEND = None

# ---------------------------------------------------------------- 协议常量

ML_CODE = 0xA1E8          # 'ALEX'
CHDK_CODE = 0x9999

# ML 子命令（param1）
ML_USB_VERSION = 0x0000
ML_VERSION = 0x0001
ML_GET_MEMORY = 0x0002
ML_SET_MEMORY = 0x0003
ML_GET_MENUS = 0x0004
ML_GET_MENU_STRUCTS = 0x0005
ML_GET_MENU_STRUCT = 0x0006
ML_SET_MENU = 0x0007
# 自定义文件传输（0.2 起）
ML_FILE_OPEN = 0x0010
ML_FILE_READ = 0x0011
ML_FILE_WRITE = 0x0012
ML_FILE_CLOSE = 0x0013
import os as _os
CHUNK = int(_os.environ.get("MLADB_CHUNK", "512"))

# CHDK 子命令（param1）
CHDK_VERSION = 0
CHDK_GET_MEMORY = 1
CHDK_SET_MEMORY = 2
CHDK_CALL_FUNCTION = 3
CHDK_TEMP_DATA = 4
CHDK_UPLOAD_FILE = 5
CHDK_DOWNLOAD_FILE = 6
CHDK_EXECUTE_SCRIPT = 7

# PTP 容器类型
PT_CONTAINER_COMMAND = 1
PT_CONTAINER_DATA = 2
PT_CONTAINER_RESPONSE = 3
PT_CONTAINER_EVENT = 4

PTP_OP_OPEN_SESSION = 0x1002
PTP_OP_CLOSE_SESSION = 0x1003

CANON_VID = 0x04A9


class PtpError(RuntimeError):
    pass


class PtpSession:
    """最小 PTP 客户端：只做我们需要的事"""

    def __init__(self, vid=CANON_VID, pid=None):
        kwargs = {"idVendor": vid}
        if pid:
            kwargs["idProduct"] = pid
        dev = usb.core.find(backend=_USB_BACKEND, **kwargs)
        if dev is None:
            raise PtpError("找不到相机（USB 上没有 04A9 设备）")
        self.dev = dev
        self.tid = 0
        import random
        self.session_id = random.randint(1, 0x7FFFFFFF)

        # 选 PTP 接口（Still Image class 或厂商自定义）
        cfg = dev.get_active_configuration()
        self.intf = None
        for intf in cfg:
            if intf.bInterfaceClass in (6, 0xFF):
                self.intf = intf
                break
        if self.intf is None:
            raise PtpError("没找到 PTP 接口")

        try:
            if dev.is_kernel_driver_active(self.intf.bInterfaceNumber):
                dev.detach_kernel_driver(self.intf.bInterfaceNumber)
        except (NotImplementedError, usb.core.USBError):
            pass
        usb.util.claim_interface(dev, self.intf.bInterfaceNumber)

        self.ep_out = None
        self.ep_in = None
        self.ep_evt = None
        for ep in self.intf:
            t = usb.util.endpoint_type(ep.bmAttributes)
            d = usb.util.endpoint_direction(ep.bEndpointAddress)
            if t == usb.util.ENDPOINT_TYPE_BULK and d == usb.util.ENDPOINT_OUT:
                self.ep_out = ep
            elif t == usb.util.ENDPOINT_TYPE_BULK and d == usb.util.ENDPOINT_IN:
                self.ep_in = ep
            elif t == usb.util.ENDPOINT_TYPE_INTR and d == usb.util.ENDPOINT_IN:
                self.ep_evt = ep
        if not self.ep_out or not self.ep_in:
            raise PtpError("没找到 bulk 端点")

        self.timeout = 2500
        self._rxbuf = bytearray()
        self._evt_stop = True
        self._evt_thread = None

    # ---------------------------------------------------------- 底层收发

    def _next_tid(self):
        self.tid = (self.tid + 1) & 0xFFFFFFFF
        return self.tid

    def _send(self, ctype, code, params=(), data=b"", tid=None):
        if tid is None:
            tid = self._next_tid()
        n = 12 + 4 * len(params)
        head = bytearray()
        head += n.to_bytes(4, "little")
        head += ctype.to_bytes(2, "little")
        head += code.to_bytes(2, "little")
        head += tid.to_bytes(4, "little")
        for p in params:
            head += (p & 0xFFFFFFFF).to_bytes(4, "little")
        self.ep_out.write(bytes(head) + data, timeout=self.timeout)
        return tid

    def _clear_halt(self):
        for ep in (self.ep_in, self.ep_out):
            try:
                ep.clear_halt()
            except Exception:
                pass

    def _read_container(self, want_tid=None):
        """读一个完整 PTP 容器；多余字节留在 self._rxbuf 供下次使用"""
        # 先凑够 12 字节头（缓冲优先）
        while len(self._rxbuf) < 12:
            chunk = self.ep_in.read(65536, timeout=self.timeout)
            if not chunk:
                raise PtpError("设备返回空包")
            self._rxbuf += bytes(chunk)

        length = int.from_bytes(self._rxbuf[0:4], "little")
        ctype = int.from_bytes(self._rxbuf[4:6], "little")
        code = int.from_bytes(self._rxbuf[6:8], "little")
        tid = int.from_bytes(self._rxbuf[8:12], "little")

        while len(self._rxbuf) < length:
            chunk = self.ep_in.read(65536, timeout=self.timeout)
            if not chunk:
                raise PtpError("设备返回空包")
            self._rxbuf += bytes(chunk)

        buf = bytes(self._rxbuf[:length])
        del self._rxbuf[:length]
        if os.environ.get("MLADB_VERBOSE"):
            print(f"    [rx] type={ctype} code=0x{code:04X} tid={tid} len={length} 余={len(self._rxbuf)}")
        return ctype, code, tid, buf

    def _evt_loop(self):
        """持续读 interrupt 端点：不读的话相机事件队列会满 → PTP 卡死"""
        while not self._evt_stop:
            try:
                data = self.ep_evt.read(64, timeout=200)
                if os.environ.get("MLADB_VERBOSE") and data:
                    print(f"    [evt] {bytes(data).hex()}")
            except usb.core.USBError:
                continue
            except Exception:
                break

    def _drain_events(self):
        """清掉 interrupt 端点(0x83)上的 PTP 事件（不读会把 Canon 事件队列堵满 → 卡死）"""
        if not self.ep_evt:
            return
        for _ in range(8):
            try:
                data = self.ep_evt.read(64, timeout=50)
            except usb.core.USBError:
                return
            if not data:
                return

    def command(self, opcode, params=(), data_out=None, expect_data=True, _retry=True):
        """发命令，返回 (rc, response_params, data_bytes)"""
        try:
            return self._command_once(opcode, params, data_out, expect_data)
        except usb.core.USBError:
            if not _retry:
                raise
            self._clear_halt()
            time.sleep(0.2)
            self._drain_events()
            return self._command_once(opcode, params, data_out, expect_data)

    def _command_once(self, opcode, params, data_out, expect_data):
        # 每次命令前先把 interrupt 端点的事件读掉，避免相机事件队列满
        try:
            self._drain_events()
        except Exception:
            pass
        cmd_tid = self._send(PT_CONTAINER_COMMAND, opcode, params)

        if data_out is not None:
            # 关键 1：数据容器沿用命令的 transaction id
            # 关键 2：容器头(12B) 与 数据本体 必须分成两次 USB 传输！
            #         （一次写合并会被 Canon 吃掉头、永远等第二包 → 卡死）
            time.sleep(0.05)                    # 命令后稍等（和探针时序一致）
            total = 12 + len(data_out)
            hdr = bytearray()
            hdr += total.to_bytes(4, "little")
            hdr += PT_CONTAINER_DATA.to_bytes(2, "little")
            hdr += opcode.to_bytes(2, "little")
            hdr += cmd_tid.to_bytes(4, "little")
            self.ep_out.write(bytes(hdr), timeout=self.timeout)
            time.sleep(0.03)
            if data_out:
                self.ep_out.write(bytes(data_out), timeout=self.timeout)

        data = b""
        if expect_data:
            try:
                ctype, code, tid, buf = self._read_container()
            except usb.core.USBError:
                # 数据阶段后端点可能被 halt：清掉再读一次（响应可能还在缓冲里）
                self._clear_halt()
                time.sleep(0.05)
                ctype, code, tid, buf = self._read_container()
            if ctype == PT_CONTAINER_DATA:
                data = buf[12:]
                ctype, code, tid, buf = self._read_container()   # 再读响应
            elif ctype == PT_CONTAINER_EVENT:
                ctype, code, tid, buf = self._read_container()   # 跳 event
                if ctype == PT_CONTAINER_DATA:
                    data = buf[12:]
                    ctype, code, tid, buf = self._read_container()
            # 若直接就是 RESPONSE：说明相机没有数据阶段（例如 size==0），data 保持空
        else:
            ctype, code, tid, buf = self._read_container()

        if ctype != PT_CONTAINER_RESPONSE:
            raise PtpError(f"期望 Response，收到 type={ctype}")

        rc = int.from_bytes(buf[6:8], "little")
        nparam = (len(buf) - 12) // 4
        rparams = [
            int.from_bytes(buf[12 + 4 * i:16 + 4 * i], "little") for i in range(nparam)
        ]
        return rc, rparams, data

    # ---------------------------------------------------------- 会话

    def open(self):
        rc, _, _ = self.command(PTP_OP_OPEN_SESSION, [self.session_id], expect_data=False)
        if rc == 0x2001:
            return
        # 0x2003 SessionAlreadyOpen / 0x2019 DeviceBusy：先把旧会话关掉再开
        if rc in (0x2003, 0x2019):
            try:
                self.command(PTP_OP_CLOSE_SESSION, [], expect_data=False)
            except PtpError:
                pass
            rc, _, _ = self.command(PTP_OP_OPEN_SESSION, [self.session_id], expect_data=False)
        if rc != 0x2001:
            raise PtpError(f"OpenSession 失败 rc=0x{rc:04X}（相机可能被上次的会话卡住：拔插 USB 或拨电源）")

    def close(self):
        self._evt_stop = True
        try:
            self.command(PTP_OP_CLOSE_SESSION, [], expect_data=False)
        except PtpError:
            pass
        # [win] 释放 USB 句柄（Windows WinUSB 独占，不释放第二次 open 会 Access denied）
        try:
            usb.util.dispose_resources(self.dev)
        except Exception:
            pass

    # ---------------------------------------------------------- ML / CHDK 调用

    def ml(self, sub, p1=0, p2=0, data_out=None, expect_data=True):
        return self.command(ML_CODE, [sub, p1, p2], data_out=data_out, expect_data=expect_data)

    def chdk(self, sub, p1=0, p2=0, data_out=None, expect_data=True):
        return self.command(CHDK_CODE, [sub, p1, p2], data_out=data_out, expect_data=expect_data)


# ---------------------------------------------------------------- 命令实现


def cmd_devices(args, pid=None):
    devs = list(usb.core.find(backend=_USB_BACKEND, find_all=True, idVendor=CANON_VID) or [])
    if not devs:
        print("（没有相机）")
        return 1
    for d in devs:
        try:
            prod = usb.util.get_string(d, d.iProduct) or ""
        except Exception:
            prod = ""
        print(f"04a9:{d.idProduct:04x}  {prod}  bus={d.bus} addr={d.address}")
    return 0


def with_session(fn):
    import functools
    @functools.wraps(fn)
    def wrapper(args, pid):
        s = PtpSession(pid=pid)
        try:
            s.open()
            return fn(s, args)
        finally:
            try:
                s.close()
            except Exception:
                pass
    return wrapper


@with_session
def cmd_usbver(s, args):
    rc, p, _ = s.ml(ML_USB_VERSION)
    print(f"rc=0x{rc:04X}  ML PTP 版本 {p[0] if p else '?'}.{p[1] if len(p) > 1 else '?'}")
    return 0


@with_session
def cmd_version(s, args):
    names = ["版本", "commit", "构建时间", "构建者"]
    for i, nm in enumerate(names):
        rc, _, data = s.ml(ML_VERSION, i)
        if rc != 0x2001:
            print(f"  {nm}: rc=0x{rc:04X}")
        else:
            print(f"  {nm}: {data.decode('utf-8', 'replace').strip()}")
    return 0


@with_session
def cmd_mem(s, args):
    if len(args) < 3:
        print("用法: mladb mem read <addr> <len> | mem write <addr> <hex>")
        return 2
    op, addr_s, rest = args[0], args[1], args[2:]
    addr = int(addr_s, 0)
    if op == "read":
        ln = int(rest[0], 0)
        rc, _, data = s.ml(ML_GET_MEMORY, addr, ln)
        if rc != 0x2001:
            print(f"读取失败 rc=0x{rc:04X}")
            return 1
        for off in range(0, len(data), 16):
            chunk = data[off:off + 16]
            hexs = " ".join(f"{b:02x}" for b in chunk)
            asc = "".join(chr(b) if 32 <= b < 127 else "." for b in chunk)
            print(f"  {addr + off:08x}  {hexs:<47}  {asc}")
        return 0
    elif op == "write":
        blob = bytes.fromhex(rest[0].replace(" ", ""))
        rc, _, _ = s.ml(ML_SET_MEMORY, addr, len(blob), data_out=blob)
        print(f"写入 {len(blob)} 字节 → 0x{addr:08x}  rc=0x{rc:04X}")
        return 0 if rc == 0x2001 else 1
    print("未知操作")
    return 2


@with_session
def cmd_call(s, args):
    if not args:
        print("用法: mladb call <addr> [args...]")
        return 2
    addr = int(args[0], 0)
    fargs = [int(a, 0) for a in args[1:]]
    # CHDK CallFunction: data = [func_ptr, arg1..arg10] (uint32 LE)
    payload = b"".join(x.to_bytes(4, "little") for x in [addr] + fargs[:10])
    rc, p, _ = s.chdk(CHDK_CALL_FUNCTION, 0, 0, data_out=payload)
    print(f"rc=0x{rc:04X}  返回值={p[0] if p else '?'}")
    return 0 if rc == 0x2001 else 1


def _open_remote(s, path):
    """打开远端正文件（手写流程，和 probe open2 完全一致），返回 (size, rc)"""
    payload = path.encode("utf-8")
    tid = s._send(PT_CONTAINER_COMMAND, ML_CODE, [ML_FILE_OPEN, 0, 0])
    time.sleep(0.05)
    total = 12 + len(payload)
    hdr = bytearray()
    hdr += total.to_bytes(4, "little")
    hdr += PT_CONTAINER_DATA.to_bytes(2, "little")
    hdr += ML_CODE.to_bytes(2, "little")
    hdr += tid.to_bytes(4, "little")
    s.ep_out.write(bytes(hdr), timeout=s.timeout)
    time.sleep(0.03)
    s.ep_out.write(payload, timeout=s.timeout)

    ctype, code, rtid, buf = s._read_container()
    if ctype == PT_CONTAINER_DATA:
        ctype, code, rtid, buf = s._read_container()
    rc = int.from_bytes(buf[6:8], "little")
    np = (len(buf) - 12) // 4
    params = [int.from_bytes(buf[12 + 4 * i:16 + 4 * i], "little") for i in range(np)]
    return (params[0] if params else 0), rc


@with_session
def cmd_pull(s, args):
    """pull <卡路径> <本地> [起始偏移]
       起始偏移用于断点续传（配合外部 USB 复位驱动）"""
    if len(args) < 2:
        print("用法: mladb pull <卡上路径> <本地文件> [起始偏移]")
        return 2
    path, local = args[0], args[1]
    base = int(args[2]) if len(args) > 2 else 0

    size, rc = _open_remote(s, path)
    if rc != 0x2001:
        print(f"OPENFAIL rc=0x{rc:04X}")
        return 3
    if base >= size:
        print(f"  already done ({size})")
        return 0
    print(f"  打开 {path}（{size} 字节），从 {base} 继续")

    got = bytearray()
    bad = 0
    pos = 0            # 本次 open 以来已读字节（文件指针位置）
    while base + len(got) < size:
        # 只有"重开后"才需要 skip；顺序读时 skip 必须为 0
        skip = base + len(got) - pos
        if skip < 0:
            skip = 0
        want = min(CHUNK, size - (base + len(got)))
        try:
            rc, p, data = s.ml(ML_FILE_READ, want, skip)
            n = p[0] if (p and p[0] > 0) else len(data)
            if rc == 0x2001 and n > 0 and data:
                got += data[:n]
                pos += n
                bad = 0
                continue
            bad += 1
        except Exception:
            bad += 1
        if bad >= 2:
            print(f"SUSPEND at {base + len(got)}")
            mode = "ab"
            with open(local, mode) as f:
                f.write(got)
            return 2

    with open(local, "ab") as f:
        f.write(got)
    print(f"  {path} → {local}（本次 {len(got)} 字节，总 {base + len(got)}/{size}）")
    return 0 if base + len(got) == size else 2


@with_session
def cmd_push(s, args):
    if len(args) != 2:
        print("用法: mladb push <本地文件> <卡上路径>")
        return 2
    local, path = args
    with open(local, "rb") as f:
        blob = f.read()
    rc, p, _ = s.ml(ML_FILE_OPEN, 1, 0, data_out=path.encode("utf-8"))
    if rc != 0x2001:
        print(f"创建失败 rc=0x{rc:04X}")
        return 1
    sent = 0
    while sent < len(blob):
        chunk = blob[sent:sent + CHUNK]
        rc, p, _ = s.ml(ML_FILE_WRITE, len(chunk), 0, data_out=chunk, expect_data=False)
        if rc != 0x2001:
            print(f"写入失败 rc=0x{rc:04X}（已发 {sent}/{len(blob)}）")
            break
        n = p[0] if p else len(chunk)
        sent += n if n else len(chunk)
    s.ml(ML_FILE_CLOSE, 0, 0, expect_data=False)
    print(f"  {local} → {path}（{sent}/{len(blob)} 字节）")
    return 0 if sent == len(blob) else 1

@with_session
def cmd_tempdata(s, args):
    """调试用：通过 CHDK TempData 把一段数据发给相机（不碰文件系统）"""
    blob = bytes.fromhex((args[0] if args else "41424344").replace(" ", ""))
    rc, p, _ = s.chdk(CHDK_TEMP_DATA, 0, 0, data_out=blob, expect_data=False)
    print(f"TempData {len(blob)} 字节 → rc=0x{rc:04X}")
    # 再清掉，避免占内存
    rc2, _, _ = s.chdk(CHDK_TEMP_DATA, 0, 2, expect_data=False)   # TD_CLEAR
    print(f"清理 → rc=0x{rc2:04X}")
    return 0 if rc == 0x2001 else 1


@with_session
def cmd_probe(s, args):
    """调试：分步探测 data-out（先只发命令，看相机回什么）"""
    import time as _t
    mode = args[0] if args else "cmdonly"
    # 手工发命令，不自动等数据
    if mode in ("open", "open2"):
        tid = 0
        print("  (skip preamble)")
    else:
        s._drain_events()
        tid = s._send(PT_CONTAINER_COMMAND, CHDK_CODE, [CHDK_TEMP_DATA, 0, 0])
        print(f"  发命令 tid={tid} 完毕（未发数据）")
    if mode == "cmdonly":
        try:
            ctype, code, rtid, buf = s._read_container()
            rc = int.from_bytes(buf[6:8], "little")
            print(f"  收到容器 type={ctype} rc=0x{rc:04X}")
        except Exception as e:
            print(f"  无响应/超时: {e}")
        return 0
    if mode == "open2":
        payload = b"ML/README"
        tid2 = s._send(PT_CONTAINER_COMMAND, ML_CODE, [ML_FILE_OPEN, 0, 0])
        _t.sleep(0.05)
        total = 12 + len(payload)
        hdr = bytearray()
        hdr += total.to_bytes(4, "little")
        hdr += PT_CONTAINER_DATA.to_bytes(2, "little")
        hdr += ML_CODE.to_bytes(2, "little")
        hdr += tid2.to_bytes(4, "little")
        s.ep_out.write(bytes(hdr), timeout=s.timeout)
        _t.sleep(0.03)
        s.ep_out.write(payload, timeout=s.timeout)
        print("  sent FileOpen cmd tid=%d + data header + path" % tid2)
        try:
            ctype, code, rtid, buf = s._read_container()
            rc = int.from_bytes(buf[6:8], "little")
            np = (len(buf) - 12) // 4
            params = [int.from_bytes(buf[12 + 4 * i:16 + 4 * i], "little") for i in range(np)]
            print("  resp type=%d rc=0x%04X params=%s" % (ctype, rc, params))
        except Exception as e:
            print("  no resp: %s" % e)
        return 0

    if mode == "open":
        path = b"ML/README"
        total = 12 + len(path)
        hdr = bytearray()
        hdr += total.to_bytes(4, "little")
        hdr += PT_CONTAINER_DATA.to_bytes(2, "little")
        hdr += ML_CODE.to_bytes(2, "little")
        hdr += tid.to_bytes(4, "little")
        s.ep_out.write(bytes(hdr), timeout=s.timeout)
        _t.sleep(0.03)
        s.ep_out.write(path, timeout=s.timeout)
        print(f"  sent FileOpen tid={tid} + path ({len(path)}B)")
        if s.ep_evt:
            try:
                ev = s.ep_evt.read(64, timeout=300)
                print(f"  interrupt: {bytes(ev).hex()}")
            except Exception:
                print("  interrupt: none")
        else:
            print("  no interrupt endpoint")
        try:
            ctype, code, rtid, buf = s._read_container()
            rc = int.from_bytes(buf[6:8], "little")
            print(f"  bulk resp: type={ctype} rc=0x{rc:04X}")
        except Exception as e:
            print(f"  bulk none: {e}")
        return 0

    if mode == "split":
        # 先写 12 字节容器头，再单独写数据（参考 libptp 的分包做法）
        payload = b"ABCD"
        total = 12 + len(payload)
        hdr = bytearray()
        hdr += total.to_bytes(4, "little")
        hdr += (2).to_bytes(2, "little")      # DATA
        hdr += CHDK_CODE.to_bytes(2, "little")
        hdr += tid.to_bytes(4, "little")
        s.ep_out.write(bytes(hdr), timeout=s.timeout)
        print("  已发容器头 12 字节")
        _t.sleep(0.02)
        s.ep_out.write(payload, timeout=s.timeout)
        print("  已发载荷 4 字节（第二包）")
        try:
            ctype, code, rtid, buf = s._read_container()
            rc = int.from_bytes(buf[6:8], "little")
            print(f"  收到容器 type={ctype} rc=0x{rc:04X}")
        except Exception as e:
            print(f"  无响应/超时: {e}")
        return 0

    # mode=delay：延迟后再发数据
    _t.sleep(float(args[1]) if len(args) > 1 else 0.05)
    s._send(PT_CONTAINER_DATA, CHDK_CODE, (), b"ABCD", tid=tid)
    print("  数据已发（沿用同一 tid）")
    try:
        ctype, code, rtid, buf = s._read_container()
        rc = int.from_bytes(buf[6:8], "little")
        print(f"  收到容器 type={ctype} rc=0x{rc:04X}")
    except Exception as e:
        print(f"  无响应/超时: {e}")
    return 0


@with_session
def cmd_fdebug(s, args):
    """调试：查询固件里文件传输任务状态"""
    rc, p, _ = s.ml(0x0014, 0, 0)
    if rc != 0x2001:
        print(f"rc=0x{rc:04X}")
        return 1
    print(f"  任务已启动={p[0] if p else '?'}  完成标志={p[1] if len(p)>1 else '?'}  上次结果={p[2] if len(p)>2 else '?'}")
    if len(p) > 3:
        print(f"  FileOpen 被调用次数={p[3]}  dsize/结果={p[4]}")
    return 0


@with_session
def cmd_fopen(s, args):
    path = args[0] if args else "ML/README"
    rc, p, _ = s.ml(ML_FILE_OPEN, 0, 0, data_out=path.encode("utf-8"))
    print(f"OPEN rc=0x{rc:04X}  size={p[0] if p else '?'}")
    return 0 if rc == 0x2001 else 1


@with_session
def cmd_fread(s, args):
    n = int(args[0]) if args else 8192
    rc, p, data = s.ml(ML_FILE_READ, n, 0)
    print(f"READ rc=0x{rc:04X}  n={p[0] if p else '?'}  data={len(data)}B")
    if data:
        open("/root/mladb/chunk.bin", "wb").write(data)
        print("  已写 /root/mladb/chunk.bin")
    return 0 if rc == 0x2001 else 1


@with_session
def cmd_fclose(s, args):
    rc, p, _ = s.ml(ML_FILE_CLOSE, 0, 0, expect_data=False)
    print(f"CLOSE rc=0x{rc:04X}")
    return 0 if rc == 0x2001 else 1


@with_session
def cmd_flog(s, args):
    """读取固件里的事件探针日志"""
    import struct as _st
    rc, p, data = s.ml(0x0015, 0, 0)
    if rc != 0x2001:
        print(f"rc=0x{rc:04X}")
        return 1
    if len(data) < 8:
        print(f"数据太短（{len(data)} 字节）")
        return 1
    n, start = _st.unpack_from("<II", data, 0)
    names = {
        1: "FileOpen调用", 2: "FileOpen结果", 3: "FileRead请求",
        4: "FileRead-FIO", 5: "FileRead-发送", 6: "FileWrite-接收",
        7: "FileWrite-FIO", 8: "任务等待超时", 9: "FileClose",
    }
    print(f"共 {n} 条事件（显示全部）")
    for k in range(n):
        off = 8 + k * 20
        if off + 20 > len(data):
            break
        t, ev, a, b, c = _st.unpack_from("<IH2xiii", data, off)   # ARM EABI: a 对齐到 4 字节
        print(f"  [{t:>8}] {names.get(ev, 'ev'+str(ev)):<14} a={a:<8} b={b:<8} c={c}")
    return 0


# ---------------- 文件服务器（PTP 只碰内存） ----------------
FS_OFF_SEQ = 0
FS_OFF_STATUS = 4
FS_OFF_OP = 8
FS_OFF_LEN = 12
FS_OFF_SKIP = 16
FS_OFF_RESULT = 20
FS_OFF_PATH = 24
FS_OFF_DATA = 284
FS_DATA_SIZE = int(__import__('os').environ.get('MLADB_FSCHUNK', '16384'))


def _read_u32(s, addr):
    rc, _, data = s.ml(ML_GET_MEMORY, addr, 4)
    if rc != 0x2001 or len(data) < 4:
        raise PtpError(f"mem read 0x{addr:x} rc=0x{rc:04X}")
    return int.from_bytes(data[:4], "little")


def _read_i32(s, addr):
    v = _read_u32(s, addr)
    return v - 0x100000000 if v & 0x80000000 else v


def _write_mem(s, addr, blob):
    rc, _, _ = s.ml(ML_SET_MEMORY, addr, len(blob), data_out=blob)
    if rc != 0x2001:
        raise PtpError(f"mem write 0x{addr:x} rc=0x{rc:04X}")


def _fs_mbox(s):
    rc, p, _ = s.ml(0x0020, 0, 0)
    if rc != 0x2001 or len(p) < 2:
        raise PtpError(f"fsinfo rc=0x{rc:04X}（固件不是文件服务器版？）")
    return p[0], p[1]


def _fs_call(s, base, op, length=0, skip=0, path=None, data=None):
    seq = (_read_u32(s, base + FS_OFF_SEQ) + 1) & 0xFFFFFFFF
    if path is not None:
        _write_mem(s, base + FS_OFF_PATH, path.encode("utf-8") + b"\x00")
    if data is not None:
        _write_mem(s, base + FS_OFF_DATA, data)
    hdr = bytearray()
    hdr += seq.to_bytes(4, "little")
    hdr += (0).to_bytes(4, "little")     # status 清 0
    hdr += op.to_bytes(4, "little")
    hdr += (length & 0xFFFFFFFF).to_bytes(4, "little")
    hdr += (skip & 0xFFFFFFFF).to_bytes(4, "little")
    hdr += (0).to_bytes(4, "little")
    _write_mem(s, base + FS_OFF_SEQ, hdr)
    # 轮询
    for _ in range(600):
        st = _read_u32(s, base + FS_OFF_STATUS)
        if st == 2:
            return _read_i32(s, base + FS_OFF_RESULT)
        time.sleep(0.01)
    raise PtpError("文件服务器超时")


@with_session
def cmd_fsinfo(s, args):
    base, size = _fs_mbox(s)
    print(f"  邮箱地址 0x{base:08X}  大小 {size} 字节")
    return 0


@with_session
def cmd_fspull(s, args):
    """fspull <卡上路径> <本地文件> [start] [length]
       — 可选：只拉 [start, start+length) 这一段（用于分段续拉）"""
    if len(args) < 2:
        print("用法: mladb fspull <卡上路径> <本地文件> [start] [length]")
        return 2
    path, local = args[0], args[1]
    base, _ = _fs_mbox(s)
    size = _fs_call(s, base, 1, path=path)
    if size <= 0:
        print(f"打开失败 result={size}")
        return 1
    print(f"  已打开 {path}（{size} 字节）")

    start = int(args[2], 0) if len(args) > 2 else 0
    length = int(args[3], 0) if len(args) > 3 else (size - start)
    if start < 0 or length <= 0 or start + length > size:
        print(f"  范围无效: start={start} length={length} size={size}")
        return 2
    print(f"  拉取范围 [{start}, {start + length})  共 {length} 字节")

    got = bytearray()
    failures = 0
    chunks = 0
    cam_pos = 0          # 相机侧文件指针当前偏移（刚 open → 0）
    while len(got) < length:
        want = min(FS_DATA_SIZE, length - len(got))
        skip = start + len(got) - cam_pos    # 顺序读时 skip=0；重开文件后从 0 跳过
        try:
            r = _fs_call(s, base, 3, length=want, skip=skip)
            if r <= 0:
                raise PtpError(f"result={r}")
            time.sleep(float(__import__('os').environ.get('MLADB_FSLEEP', '0.5')))   # [zh] 等相机忙完
            rc, _, blob = s.ml(ML_GET_MEMORY, base + FS_OFF_DATA, r)
            if rc != 0x2001 or len(blob) < r:
                raise PtpError(f"data rc=0x{rc:04X} len={len(blob)}")
            got += blob[:r]
            cam_pos = start + len(got)
            failures = 0
            chunks += 1
            if len(got) % (FS_DATA_SIZE * 8) == 0:
                print(f"  进度 {start + len(got)}/{size}  (本段 {len(got)}/{length})")
            continue
        except Exception as e:
            failures += 1
            print(f"  失败({failures}) @ {start + len(got)}: {type(e).__name__}: {e}")
            try:
                s._clear_halt()
            except Exception:
                pass
            time.sleep(0.2)
            if failures >= 3:
                try:
                    nsize = _fs_call(s, base, 1, path=path)
                    if nsize != size:
                        print("  文件大小变化，停止")
                        break
                    cam_pos = 0
                    print(f"  已重开，从 {start + len(got)} 继续")
                    failures = 0
                except Exception as e2:
                    print(f"  重开失败: {e2}")
                    break

    try:
        _fs_call(s, base, 5)
    except Exception:
        pass
    with open(local, "wb") as f:
        f.write(got)
    ok = len(got) == length
    print(f"  {path} → {local}（{len(got)}/{length}）{'✔' if ok else '✘'}")
    return 0 if ok else 1

CHDK_GDB_UPLOAD = 12
CHDK_GDB_DOWNLOAD = 13


@with_session
def cmd_gdb(s, args):
    """把 TCP 上的 GDB 远程协议桥接到相机的 GDB stub（CHDK opcode 0x9999）

       用法: mladb gdb [port]     默认 3333
       然后: arm-none-eabi-gdb -ex "target remote 127.0.0.1:3333"
    """
    import socket
    import select as _select

    port = int(args[0]) if args else 3333
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    print(f"GDB 桥已监听 127.0.0.1:{port}")
    print("  在另一个终端: arm-none-eabi-gdb <elf> -ex 'target remote 127.0.0.1:%d'" % port)
    cli, addr = srv.accept()
    print(f"  gdb 已连接: {addr}")
    cli.setblocking(False)
    idle = 0
    try:
        while True:
            try:
                r, _, _ = _select.select([cli], [], [], 0.02)
            except Exception:
                break
            if r:
                data = cli.recv(4096)
                if not data:
                    print("  gdb 断开")
                    break
                if os.environ.get("MLADB_VERBOSE"):
                    print(f"    [tx] {data[:60]!r}")
                try:
                    s.command(CHDK_CODE, [CHDK_GDB_DOWNLOAD, len(data), 0],
                              data_out=data, expect_data=False)
                except Exception as e:
                    print(f"  下发失败: {type(e).__name__}")
            # 轮询相机有没有回包
            try:
                rc, p, blob = s.command(CHDK_CODE, [CHDK_GDB_UPLOAD, 1024, 0])
                if rc == 0x2001 and blob:
                    if os.environ.get("MLADB_VERBOSE"):
                        print(f"    [rx] {blob[:60]!r}")
                    cli.sendall(blob)
                    idle = 0
                else:
                    idle += 1
            except Exception:
                idle += 1
            if idle > 3000:
                print("  相机长时间无响应，退出")
                break
    finally:
        try:
            cli.close()
        except Exception:
            pass
        srv.close()
    return 0


@with_session
def cmd_gdbmem(s, args):
    """GDB 桥（内存邮箱版）：直接驱动 ML 的 gdb_recv_buffer / gdb_send_buffer

       用法: mladb gdbmem [port]   默认 3333
    """
    import socket
    import select as _select

    port = int(args[0]) if args else 3333
    rc, p, _ = s.ml(0x0021, 0, 0)
    if rc != 0x2001 or len(p) < 4:
        print(f"固件不支持（rc=0x{rc:04X}）—— 需要 GDBSTUB 版固件")
        return 1
    a_recv, a_recvlen, a_send, a_sendlen = p[0], p[1], p[2], p[3]
    a_sendptr = p[4] if len(p) > 4 else 0
    print(f"GDB 邮箱: recv=0x{a_recv:08X} recvlen=0x{a_recvlen:08X} "
          f"send=0x{a_send:08X} sendlen=0x{a_sendlen:08X} sendptr=0x{a_sendptr:08X}")

    def wr32(addr, val):
        _write_mem(s, addr, val.to_bytes(4, "little"))

    def rd32(addr):
        return _read_u32(s, addr)

    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", port))
    srv.listen(1)
    print(f"GDB 桥已监听 127.0.0.1:{port}")
    cli, addr = srv.accept()
    print(f"  gdb 已连接: {addr}")
    cli.setblocking(False)
    idle = 0
    try:
        while True:
            try:
                r, _, _ = _select.select([cli], [], [], 0.01)
            except Exception:
                break
            if r:
                data = cli.recv(1024)
                if not data:
                    print("  gdb 断开")
                    break
                if os.environ.get("MLADB_VERBOSE"):
                    print(f"    [tx] {data[:50]!r}")
                try:
                    # 等 stub 把上一个包吃掉（recvlen 归零）再写
                    for _ in range(100):
                        if rd32(a_recvlen) == 0:
                            break
                        time.sleep(0.002)
                    _write_mem(s, a_recv, data)
                    wr32(a_recvlen, len(data))
                except Exception as e:
                    print(f"  写邮箱失败: {type(e).__name__}")
            try:
                slen = rd32(a_sendlen)
            except Exception:
                slen += 0
                slen = 0
            if slen == 2:
                # stub 收到命令后先回一个 '+' ACK（长度 2，含 NUL）；内部吃掉，不发 gdb
                wr32(a_sendlen, 0)
                if a_sendptr:
                    wr32(a_sendptr, a_send)
            elif slen > 2:
                # 正式回复 "$reply#xx"
                try:
                    rc2, _, blob = s.ml(ML_GET_MEMORY, a_send, slen)
                    if rc2 == 0x2001 and blob:
                        out = blob[:slen - 1] if blob[-1:] == b"\x00" else blob[:slen]
                        if os.environ.get("MLADB_VERBOSE"):
                            print(f"    [rx] {out[:50]!r}")
                        cli.sendall(out)
                    wr32(a_sendlen, 0)
                    if a_sendptr:
                        wr32(a_sendptr, a_send)
                    # 给 stub 补 '+' 应答（它在 gdb_send_packet 里等），并等它消费掉
                    _write_mem(s, a_recv, b"+")
                    wr32(a_recvlen, 1)
                    for _ in range(100):
                        if rd32(a_recvlen) == 0:
                            break
                        time.sleep(0.002)
                    idle = 0
                except Exception as e:
                    print(f"  读邮箱失败: {type(e).__name__}")
            else:
                idle += 1
                if idle > 20000:
                    print("  长时间无活动，退出")
                    break
    finally:
        try:
            cli.close()
        except Exception:
            pass
        srv.close()
    return 0


@with_session
def cmd_screenshot(s, args):
    """截图（ML 内置）：写 screenshot_sec=2 → debug_loop_task 约 2 秒后 take_screenshot
       → 卡根目录 VRAM<n>.BMP（约 1MB）"""
    import struct
    SCREENSHOT_SEC_ADDR = 0x004C6D84   # debug.c static int screenshot_sec
    n = int(args[0]) if args else 2
    rc, _, _ = s.ml(ML_SET_MEMORY, SCREENSHOT_SEC_ADDR, 4, data_out=n.to_bytes(4, "little"))
    if rc != 0x2001:
        print(f"  写入 screenshot_sec 失败 rc=0x{rc:04X}")
        return 1
    print(f"  已触发截图（{n} 秒后）…")
    t0 = time.time()
    while time.time() - t0 < n + 6:
        time.sleep(0.3)
        try:
            rc, _, b = s.ml(ML_GET_MEMORY, SCREENSHOT_SEC_ADDR, 4)
        except Exception:
            break
        if rc == 0x2001 and struct.unpack_from("<i", b, 0)[0] == 0:
            break
    time.sleep(1.0)   # 等它把 BMP 写完
    print(f"  截图完成（约 {time.time() - t0:.1f} 秒）→ 卡根目录 VRAM<n>.BMP")
    return 0

@with_session
def cmd_chdkpull(s, args):
    """CHDK 原生下载：TempData 传文件名 + DownloadFile 拉整文件（大块 128KB，避开小事务 stall）"""
    remote = args[0]
    local = args[1] if len(args) > 1 else os.path.basename(remote)

    # 1. TempData(4)：上传文件名（param2=0 = 上传模式）
    rc, p, _ = s.chdk(4, 0, 0, data_out=remote.encode("utf-8"), expect_data=False)
    if rc != 0x2001:
        print(f"  TempData 失败 rc=0x{rc:04X}")
        return 1

    # 2. DownloadFile(6)：拉整文件
    rc, p, data = s.chdk(6, 0, 0, expect_data=True)
    if rc != 0x2001:
        print(f"  DownloadFile 失败 rc=0x{rc:04X}")
        return 1
    size = p[0] if p else 0
    with open(local, "wb") as f:
        f.write(data)
    ok = len(data) == size and size > 0
    print(f"  {remote} -> {local}（{len(data)}/{size}）{'✔' if ok else '✘'}")
    return 0 if ok else 1


@with_session
def cmd_menus(s, args):
    rc, _, data = s.ml(ML_GET_MENUS)
    print(f"rc=0x{rc:04X}  数据 {len(data)} 字节")
    for off in range(0, min(len(data), 256), 16):
        chunk = data[off:off + 16]
        print("  " + " ".join(f"{b:02x}" for b in chunk))
    return 0 if rc == 0x2001 else 1


def cmd_menus_json(s, data):
    """把 GetMenus 的原始数据解析成菜单名列表"""
    names = []
    off = 0
    while off + 8 <= len(data):
        _id = int.from_bytes(data[off:off + 4], "little")
        strl = int.from_bytes(data[off + 4:off + 8], "little")
        off += 8
        if strl == 0 or off + strl > len(data):
            break
        names.append(data[off:off + strl].decode("utf-8", "replace"))
        off += strl
    return names


def cmd_reset(args, pid=None):
    """发 PTP DeviceReset(0x1008)，尝试软复位相机 PTP 状态（不需要会话）"""
    s = PtpSession(pid=pid)
    try:
        s.command(0x1008, [], expect_data=False)
        print("  已发送 DeviceReset")
    except Exception as e:
        print(f"  DeviceReset 异常: {e}")
    finally:
        try:
            s.close()
        except Exception:
            pass
    time.sleep(1)
    # 再试握手
    try:
        s2 = PtpSession(pid=pid)
        s2.open()
        rc, p, _ = s2.ml(ML_USB_VERSION)
        print(f"  复位后握手 rc=0x{rc:04X} params={p}")
        s2.close()
    except Exception as e:
        print(f"  复位后握手失败: {e}")
    return 0


@with_session
def cmd_dump(s, args):
    """dump <addr> <len> [outfile] — 相机内存转储（256 字节小块读，最稳）"""
    if len(args) < 2:
        print("用法: mladb dump <addr> <len> [outfile]")
        return 2
    addr = int(args[0], 0)
    ln = int(args[1], 0)
    out = args[2] if len(args) > 2 else f"/root/mladb/dump_{addr:08x}_{ln}.bin"
    got = bytearray()
    CH = 256
    while len(got) < ln:
        n = min(CH, ln - len(got))
        try:
            rc, _, b = s.ml(ML_GET_MEMORY, addr + len(got), n)
        except Exception as e:
            print(f"  读 {len(got)}/{ln} 时出错: {type(e).__name__}: {e}")
            break
        if rc != 0x2001:
            print(f"  读 {len(got)}/{ln} 失败 rc=0x{rc:04X}")
            break
        got += b[:n]
    with open(out, "wb") as f:
        f.write(got)
    ok = len(got) == ln
    print(f"  内存转储 {addr:#010x}..{addr + len(got):#010x} ({len(got)}/{ln}) -> {out} {'✔' if ok else '✘'}")
    return 0 if ok else 1


FAKE_SIMPLE_BUTTON = 0x00471C00   # void fake_simple_button(int bgmt_code)  (gui-common.c)

KEY_CODES = {
    "half": (0x50, 0x51),        # 半按快门  press / unpress
    "full": (0x52, 0x53),        # 全按快门
    "set": (0x04, 0x05),
    "zoom_in": (0x0E, 0x0F),
    "zoom_out": (0x10, 0x11),
    "menu": (0x06,),
    "info": (0x07,),
    "play": (0x0B,),
    "trash": (0x0D,),
    "q": (0x1D,),
    "rec": (0x1E,),
    "up": (0x2E,),
    "down": (0x32,),
    "left": (0x34,),
    "right": (0x30,),
    "wheel_up": (0x00,),
    "wheel_down": (0x01,),
}


@with_session
def cmd_key(s, args):
    """模拟按键: mladb key <name> [hold_ms] — fake_simple_button(bgmt_code)"""
    if not args:
        print("用法: mladb key <name> [hold_ms]")
        print("  键名: " + " ".join(KEY_CODES))
        return 2
    name = args[0].lower()
    if name not in KEY_CODES:
        print("未知键: " + name)
        print("  键名: " + " ".join(KEY_CODES))
        return 2
    hold = int(args[1]) if len(args) > 1 else 100
    codes = KEY_CODES[name]
    for i, c in enumerate(codes):
        try:
            ret, rc = _chdk_call(s, FAKE_SIMPLE_BUTTON, c)
            print(f"  fake_simple_button(0x{c:02X}) -> ret={ret}")
        except Exception as e:
            print(f"  fake_simple_button(0x{c:02X}) 出错: {type(e).__name__}: {e}")
            return 1
        if i == 0 and len(codes) > 1:
            time.sleep(hold / 1000.0)
    return 0


def cmd_bugreport(args, pid=None):
    """一条命令打包状态：batt/df/meminfo/uptime/getprop/top/ps → 文本文件"""
    import subprocess, sys, time as _t
    out = args[0] if args else ("/root/mladb/bugreport_%s.txt" % _t.strftime("%Y%m%d_%H%M%S"))
    cmds = ["batt", "df", "meminfo", "uptime", "getprop", "top"]
    lines = ["mladb bugreport %s" % _t.strftime("%Y-%m-%d %H:%M:%S"), ""]
    for c in cmds:
        lines.append("===== %s =====" % c)
        try:
            r = subprocess.run([sys.executable, os.path.abspath(__file__), c],
                               capture_output=True, text=True, timeout=200)
            lines.append((r.stdout or "").rstrip())
            if r.stderr and r.stderr.strip():
                lines.append(r.stderr.strip())
        except Exception as e:
            lines.append("err: %s" % e)
        lines.append("")
    txt = "\n".join(lines)
    try:
        with open(out, "w", encoding="utf-8") as f:
            f.write(txt)
    except Exception as e:
        print("写文件失败: %s" % e)
    print(txt)
    print("  写入 %s" % out)
    return 0


PROPAD_GET_PROPERTY_DATA = 0xFF12CB14   # PROPAD_GetPropertyData(prop, void** data, size_t* len)


@with_session
def cmd_getprop(s, args):
    """getprop [prop...] — 读 Canon 属性（PROPAD_GetPropertyData）"""
    import struct
    base, _ = _fs_mbox(s)
    scratch = base + FS_OFF_DATA
    props = [int(a, 0) for a in args] if args else [0x00000002, 0x02000001, 0x01000006]
    for prop in props:
        try:
            s.ml(ML_SET_MEMORY, scratch, 4, data_out=b"\x00\x00\x00\x00")
            s.ml(ML_SET_MEMORY, scratch + 4, 4, data_out=b"\x00\x00\x00\x00")
            ret, rc = _chdk_call(s, PROPAD_GET_PROPERTY_DATA, prop, scratch, scratch + 4)
            rc2, _, bb = s.ml(ML_GET_MEMORY, scratch, 8)
            ptr, ln = struct.unpack_from("<II", bb, 0)
            if ret != 0 or not ptr or ln == 0 or ln > 65536:
                print(f"  0x{prop:08X}: 读不到 (ret={ret}, ptr=0x{ptr:08X}, len={ln})")
                continue
            rc3, _, data = s.ml(ML_GET_MEMORY, ptr, ln)
            head = data.split(b"\0")[0]
            printable = len(head) >= 2 and all(32 <= c < 127 for c in head)
            txt = head.decode("latin1", "replace")
            if printable:
                print(f"  0x{prop:08X} len={ln}: \"{txt}\"")
            elif ln == 4:
                print(f"  0x{prop:08X} len=4: {struct.unpack_from('<I', data, 0)[0]}")
            else:
                print(f"  0x{prop:08X} len={ln}: {data[:48].hex()}...")
        except Exception as e:
            print(f"  0x{prop:08X}: 出错 {type(e).__name__}: {e}")
    return 0


TASK_INFO_BY_ID = 0x00051358     # Canon get_task_info_by_id(int, int, void*)
TASK_MAX_ADDR = 0x0007BEF4        # int task_max


def _read_cstr(s, ptr, n=24):
    try:
        rc, _, b = s.ml(ML_GET_MEMORY, ptr, n)
        if rc == 0x2001 and b:
            return b.split(b"\0")[0].decode("latin1", "replace")
    except Exception:
        pass
    return "?"


@with_session
def cmd_ps(s, args):
    """任务列表: get_task_info_by_id → task_attr_str (70D: V2, 0x24 字节)"""
    import struct
    base, _ = _fs_mbox(s)
    scratch = base + FS_OFF_DATA
    rc, _, b = s.ml(ML_GET_MEMORY, TASK_MAX_ADDR, 4)
    tmax = struct.unpack_from("<i", b, 0)[0] if (rc == 0x2001 and len(b) >= 4) else 64
    if tmax <= 0 or tmax > 512:
        tmax = 128
    rows = []
    for tid in range(1, tmax + 1):
        try:
            ret, rc = _chdk_call(s, TASK_INFO_BY_ID, 1, tid, scratch)
        except Exception:
            break
        if rc != 0x2001:
            break
        if ret != 0:
            continue
        rc2, _, bb = s.ml(ML_GET_MEMORY, scratch, 0x24)
        if rc2 != 0x2001 or len(bb) < 0x24:
            break
        entry, a2, stackp, size, used, namep, task_id, flags = struct.unpack_from("<8I", bb, 0)
        wait_id, pri, state, fpu = bb[0x20], bb[0x21], bb[0x22], bb[0x23]
        name = _read_cstr(s, namep)
        rows.append((tid, name, pri, state, used, size, wait_id, entry, stackp))

    print(f"  task_max={tmax}  共 {len(rows)} 个任务")
    print(f"  {'id':>3} {'name':<20} {'pri':>3} {'st':>2} {'stack used/size':>18} {'wait':>4}  entry")
    for tid, name, pri, state, used, size, wait_id, entry, stackp in rows:
        print(f"  {tid:3d} {name:<20} {pri:3d} {state:2d} {used:6d}/{size:<6d} {wait_id:4d}  0x{entry:08X}")
    return 0


@with_session
def cmd_top(s, args):
    """按栈用量排序看（top）"""
    import struct
    base, _ = _fs_mbox(s)
    scratch = base + FS_OFF_DATA
    rc, _, b = s.ml(ML_GET_MEMORY, TASK_MAX_ADDR, 4)
    tmax = struct.unpack_from("<i", b, 0)[0] if (rc == 0x2001 and len(b) >= 4) else 64
    if tmax <= 0 or tmax > 512:
        tmax = 128
    rows = []
    for tid in range(1, tmax + 1):
        try:
            ret, rc = _chdk_call(s, TASK_INFO_BY_ID, 1, tid, scratch)
        except Exception:
            break
        if rc != 0x2001:
            break
        if ret != 0:
            continue
        rc2, _, bb = s.ml(ML_GET_MEMORY, scratch, 0x24)
        if rc2 != 0x2001 or len(bb) < 0x24:
            break
        entry, a2, stackp, size, used, namep, task_id, flags = struct.unpack_from("<8I", bb, 0)
        wait_id, pri, state, fpu = bb[0x20], bb[0x21], bb[0x22], bb[0x23]
        name = _read_cstr(s, namep)
        pct = (used * 100 // size) if size else 0
        rows.append((pct, tid, name, pri, state, used, size))
    rows.sort(reverse=True)
    print(f"  {'%':>4} {'id':>3} {'name':<20} {'pri':>3} {'st':>2} {'used/size':>16}")
    for pct, tid, name, pri, state, used, size in rows[:25]:
        print(f"  {pct:3d}% {tid:3d} {name:<20} {pri:3d} {state:2d} {used:6d}/{size:<6d}")
    return 0


ML_GET_SHOOTING_CARD = 0x00455D74
ML_GET_FREE_SPACE_32K = 0x00455DC4
ML_GET_FREE_MEM = 0x00456918
ML_GET_SECONDS_CLOCK = 0x0047862C
ML_GET_MS_CLOCK = 0x004787DC


def _chdk_call(s, addr, *args):
    """CHDK CallFunction：调 ML/Canon 函数，返回 (返回值, rc)"""
    payload = b"".join(x.to_bytes(4, "little") for x in [addr, *args])
    rc, p, _ = s.chdk(CHDK_CALL_FUNCTION, 0, 0, data_out=payload)
    return (p[0] if p else None), rc


@with_session
def cmd_df(s, args):
    """卡剩余空间：调 get_shooting_card() → get_free_space_32k(ptr)"""
    ptr, rc = _chdk_call(s, ML_GET_SHOOTING_CARD)
    fs, rc2 = _chdk_call(s, ML_GET_FREE_SPACE_32K, ptr)
    if fs is None:
        print(f"调用失败 rc=0x{rc2:04X}")
        return 1
    total = fs * 32768
    print(f"  卡剩余: {total / 2**30:.1f} GiB  ({total} 字节, {fs} × 32KB)")
    return 0


@with_session
def cmd_meminfo(s, args):
    """ML malloc 可用内存（GetFreeMemForMalloc）"""
    v, rc = _chdk_call(s, ML_GET_FREE_MEM)
    if v is None:
        print(f"调用失败 rc=0x{rc:04X}")
        return 1
    print(f"  可用内存: {v} 字节 ({v / 1024:.1f} KB)")
    return 0


@with_session
def cmd_uptime(s, args):
    """开机时长：get_seconds_clock / get_ms_clock"""
    sec, rc = _chdk_call(s, ML_GET_SECONDS_CLOCK)
    ms, rc2 = _chdk_call(s, ML_GET_MS_CLOCK)
    print(f"  uptime: {sec} 秒 ({sec // 3600}h{(sec % 3600) // 60:02d}m{sec % 60:02d}s)")
    print(f"  ms_clock: {ms} ms")
    return 0


PROP_REQUEST_CHANGE = 0x00470DF4   # prop_request_change — 随固件构建变化！必须对照同版 ML/modules/70D_112.sym（12-15 build was 0x470A94）
PROP_REBOOT = 0x80010003           # PROP_REBOOT


@with_session
def cmd_reboot(s, args):
    """软重启相机（不需要拔电池）：prop_request_change(PROP_REBOOT, &0, 4)"""
    base, _ = _fs_mbox(s)
    scratch = base + FS_OFF_SKIP
    s.ml(ML_SET_MEMORY, scratch, 4, data_out=b"\x00\x00\x00\x00")
    payload = b"".join(x.to_bytes(4, "little") for x in [PROP_REQUEST_CHANGE, PROP_REBOOT, scratch, 4])
    try:
        rc, p, _ = s.chdk(CHDK_CALL_FUNCTION, 0, 0, data_out=payload)
        print(f"  已发送 reboot 请求 rc=0x{rc:04X}")
    except Exception as e:
        print(f"  发送后连接断开（正常，要重启了）: {type(e).__name__}")
    return 0


BAT_INFO_ADDR = 0x004CDD58   # static struct battery_info (ML battery.c)，地址来自当前 70D.112 构建的 sym
BAT_TIME_VAR   = 0x004B5ACC   # battery_seconds_same_level_ok


@with_session
def cmd_batt(s, args):
    """读相机电池信息：mladb batt"""
    import struct
    rc, _, data = s.ml(ML_GET_MEMORY, BAT_INFO_ADDR, 36)
    if rc != 0x2001 or len(data) < 34:
        print(f"读取失败 rc=0x{rc:04X} len={len(data)}")
        return 1
    num, level, perf, expo, serial, nhist, act = struct.unpack_from("<7i", data, 0)
    serial &= 0xFFFFFFFF
    name = data[28:34].split(b"\0")[0].decode("latin1", "replace")
    print(f"  电池数      : {num}")
    print(f"  电量        : {level} %")
    print(f"  健康度      : {perf}  (0-3，3=新电池满绿点)")
    print(f"  已拍张数    : {expo}")
    print(f"  序列号      : 0x{serial:08X}")
    print(f"  历史电池    : 共 {nhist} 块，当前是第 {act} 块")
    print(f"  型号        : {name if name else '(未填)'}")
    try:
        rc2, _, b2 = s.ml(ML_GET_MEMORY, BAT_TIME_VAR, 4)
        if rc2 == 0x2001 and len(b2) >= 4:
            secs = struct.unpack_from("<i", b2, 0)[0]
            remain = secs * level
            print(f"  估算剩余    : {remain // 3600}h{(remain % 3600) // 60:02d}m  (每 1% ≈ {secs}s)")
    except Exception:
        pass
    return 0


_SHELL_CWD = ""          # shell 当前目录（"" = 卡根；否则如 "ML/ZH"）


def _shell_resolve(path=""):
    """shell 路径解析：返回不带前导 / 的规范路径（.. 已折叠）。"""
    p = (path or "").strip().replace("\\", "/")
    if p.startswith("/"):
        cur = ""
        p = p.lstrip("/")
    else:
        cur = _SHELL_CWD
    stack = [x for x in (cur + "/" + p).split("/") if x]
    out = []
    for x in stack:
        if x == ".":
            continue
        if x == "..":
            if out:
                out.pop()
            continue
        out.append(x)
    return "/".join(out)


@with_session
def cmd_ls(s, args):
    """ls [路径] — 列目录（固件 fs 邮箱 op 6 listdir；需要带 listdir 的固件）"""
    path = _shell_resolve(args[0] if args else "")
    base, _ = _fs_mbox(s)
    d = (path + "/") if path else ""
    n = _fs_call(s, base, 6, path=d)
    if n < 0:
        print("ls: %s: 失败 result=%d" % (args[0] if args else ".", n))
        return 1
    rc, _, blob = s.ml(ML_GET_MEMORY, base + FS_OFF_DATA, n)
    if rc != 0x2001:
        print("ls: 读数据失败 rc=0x%04X" % rc)
        return 1
    rows = []
    for ln in blob[:n].decode("utf-8", "replace").split("\n"):
        if not ln:
            continue
        parts = ln.split("\t")
        if len(parts) < 3:
            continue
        try:
            size = int(parts[1])
        except ValueError:
            size = None      # 固件 snprintf 不支持 %u 时 size 显示为 "u"
        rows.append((parts[0], size, parts[2] == "1"))
    if not rows:
        print("(空)")
        return 0
    rows.sort(key=lambda t: (not t[2], t[0].lower()))
    for name, size, isdir in rows:
        ssize = "-" if isdir else ("?" if size is None else str(size))   # dirent 的目录 size 无意义
        print("  %s %10s  %s%s" % ("d" if isdir else "-", ssize, name, "/" if isdir else ""))
    return 0


@with_session
def cmd_cat(s, args):
    """cat <路径> — 打印卡上文件内容（经 fs 邮箱读）"""
    if not args:
        print("用法: cat <路径>")
        return 2
    path = _shell_resolve(args[0])
    base, _ = _fs_mbox(s)
    size = _fs_call(s, base, 1, path=path)
    if size <= 0:
        print("cat: %s: 打不开 result=%d" % (args[0], size))
        return 1
    got = bytearray()
    while len(got) < size:
        want = min(FS_DATA_SIZE, size - len(got))
        r = _fs_call(s, base, 3, length=want, skip=0)
        if r <= 0:
            print("\ncat: 读失败 result=%d" % r)
            break
        time.sleep(float(__import__('os').environ.get('MLADB_FSLEEP', '0.5')))
        rc, _, blob = s.ml(ML_GET_MEMORY, base + FS_OFF_DATA, r)
        if rc != 0x2001:
            print("\ncat: data rc=0x%04X" % rc)
            break
        got += blob[:r]
    sys.stdout.write(got.decode("utf-8", "replace"))
    if not got.endswith(b"\n"):
        print()
    return 0


COMMANDS = {
    "devices": (cmd_devices, False),
    "reset": (cmd_reset, False),
    "usbver": (cmd_usbver, True),
    "version": (cmd_version, True),
    "mem": (cmd_mem, True),
    "call": (cmd_call, True),
    "pull": (cmd_pull, True),
    "push": (cmd_push, True),
    "menus": (cmd_menus, True),
    "batt": (cmd_batt, True),
    "reboot": (cmd_reboot, True),
    "df": (cmd_df, True),
    "meminfo": (cmd_meminfo, True),
    "uptime": (cmd_uptime, True),
    "ps": (cmd_ps, True),
    "getprop": (cmd_getprop, True),
    "dump": (cmd_dump, True),
    "key": (cmd_key, True),
    "bugreport": (cmd_bugreport, False),
    "top": (cmd_top, True),
    "chdkpull": (cmd_chdkpull, True),
    "screenshot": (cmd_screenshot, True),
    "screencap": (cmd_screenshot, True),
    "gdbmem": (cmd_gdbmem, True),
    "gdb": (cmd_gdb, True),
    "fsinfo": (cmd_fsinfo, True),
    "fspull": (cmd_fspull, True),
    "flog": (cmd_flog, True),
    "fopen": (cmd_fopen, True),
    "fread": (cmd_fread, True),
    "fclose": (cmd_fclose, True),
    "tempdata": (cmd_tempdata, True),
    "probe": (cmd_probe, True),
    "fdebug": (cmd_fdebug, True),
    "ls": (cmd_ls, True),
    "cat": (cmd_cat, True),
}


_EXTRA_HELP = {
    "devices": "列出 USB 上的 Canon 设备",
    "usbver": "ML PTP 扩展版本（握手）",
    "version": "固件版本 / commit / 构建时间 / 构建者",
    "mem": "mem read <addr> <len> | mem write <addr> <hex>",
    "call": "call <addr> [args...] — 调相机函数（CHDK CallFunction）",
    "push": "push <本地> <卡上路径> — 写卡（未完成，小心 Err70）",
    "fopen": "fopen [卡上路径] — 打开文件（0x0010）",
    "fread": "fread [n] — 读文件（0x0011）",
    "fclose": "fclose — 关文件（0x0013）",
    "fsinfo": "显示 fs 邮箱地址/大小（0x0020）",
    "menus": "读 ML 菜单树（原始 hex）",
}


def _shell_builtin(name, args):
    """shell 内置命令（pwd / cd）；返回 True 表示已处理。"""
    global _SHELL_CWD
    if name == "pwd":
        print("/" + _SHELL_CWD)
        return True
    if name == "cd":
        _SHELL_CWD = _shell_resolve(args[0] if args else "/")
        return True
    return False


def _shell_help():
    print("mladb shell —— 交互式命令（等价于 mladb <命令> ...）")
    print("内置: help / ?        显示这份帮助")
    print("      exit / quit / q  退出 shell")
    print("      pwd / cd <目录>   当前目录 / 切换目录（卡上路径）")
    print("可用命令:")
    for name, (fn, _np) in COMMANDS.items():
        d = (getattr(fn, "__doc__", "") or "").strip().split("\n")[0].strip()
        if not d:
            d = _EXTRA_HELP.get(name, "")
        print("  %-11s %s" % (name, d[:78]))


def _shell_exec_line(line):
    """跑一行 shell 命令；返回 False 表示要退出。"""
    import shlex
    line = (line or "").strip()
    if not line:
        return True
    if line in ("exit", "quit", "q"):
        return False
    if line in ("help", "?", "h"):
        _shell_help()
        return True
    try:
        toks = shlex.split(line)
    except ValueError as e:
        print("✘ 解析失败: %s" % e)
        return True
    name, rest = toks[0], toks[1:]
    if name in ("pwd", "cd"):
        return _shell_builtin(name, rest)
    if name == "shell":
        print("已经在 shell 里了")
        return True
    ent = COMMANDS.get(name)
    if ent is None:
        print("未知命令: %s（help 查看）" % name)
        return True
    fn, _np = ent
    try:
        fn(rest, None)
    except PtpError as e:
        print("✘ %s" % e)
    except usb.core.USBError as e:
        print("✘ USB 错误: %s" % e)
    except KeyboardInterrupt:
        print("^C")
    except Exception as e:
        print("✘ %s: %s" % (type(e).__name__, e))
    return True


def _shell_prompt():
    return "shell@EOS70D:/%s $ " % (_SHELL_CWD + "/" if _SHELL_CWD else "")


def run_shell(args=None):
    """mladb shell：逐行读命令，等价于一条条 mladb <命令>；支持 shell -c \"...\" / shell <命令>。"""
    args = args or []
    if args:
        if args[0] == "-c":
            _shell_exec_line(" ".join(args[1:]))
        else:
            _shell_exec_line(" ".join(args))
        return 0
    print("mladb shell — 输入 help 看命令，exit 退出")
    while True:
        try:
            line = input(_shell_prompt())
        except EOFError:
            print()
            break
        except KeyboardInterrupt:
            print()
            break
        if not _shell_exec_line(line):
            break
    return 0


def main(argv):
    if len(argv) < 2 or argv[1] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    if argv[1] == "shell":
        return run_shell(argv[2:])
    name = argv[1]
    fn, needs_pid = COMMANDS.get(name, (None, None))
    if fn is None:
        print(f"未知命令: {name}")
        print(__doc__)
        return 2
    pid = None
    try:
        return fn(argv[2:], pid)
    except PtpError as e:
        print(f"✘ {e}")
        return 1
    except usb.core.USBError as e:
        print(f"✘ USB 错误: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
