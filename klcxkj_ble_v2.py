#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""klcxkj_ble_v2.py —— 正确的 KLCXKJ 水表协议实现

来源：yehu-imei/linyu（Kotlin，★78，2026-11 仍在维护）
     app/src/main/java/com/hualala/linyu/ble/BleFrame.kt
     app/src/main/java/com/hualala/linyu/ble/BleController.kt
     app/src/test/java/com/hualala/linyu/ble/DeviceQueryParserTest.kt（含真机抓包）

═══ 三条关键差异（之前全错） ═══

1. 线上格式是 **HEX 文本**，不是原始二进制：
       b"#" + frame.hex().upper().encode() + b"\n"
   直接写二进制设备不回错，只静默 —— 这就是我们一直收到 01 01 的原因。

2. 通知通道是 **FF01**（不是 FF03）：
       SERVICE ff00 / NOTIFY ff01 / WRITE ff02 / CCCD 2902

3. 写入用 **write-with-response**，20 字节分片，片间隔 20ms。

═══ 二进制帧 ═══
    下标:  0     1     2      3     4     5     6…      6+n    7+n
          0x60  0x00  n+3   0x80   cmd  0x00  data      crc   0x16
    crc = (sum(data) + 0x80 + cmd) % 256
    总长 = n + 8

═══ 命令 ═══
    0x23 查询状态  data=[00]   应答: p[19]=protocolType  p[24..27]=random  p[28]=state
    0x21 下发费率  data=downData  应答 p[0]==0x80 表示成功（真正开阀）
    0x22 关阀      data=[00]   应答 p[0]==0x80
    0x85 采集消费  data=[00]   应答 payload 即 xfData
    0x86 写回清账  data=写入内容  应答 p[0]==0x80

═══ 状态机 ═══
    state 0 = 空闲（可开阀）
    state 3 = 有待采集遗留数据（需先 0x85 → 上传 → 0x86）
    state 6 = 同上（官方不识别，按 3 处理）
    其他    = 正在使用中

═══ MAC 两套 ═══
    蓝牙广播地址  C0:15:83:00:00:01   ← 手机连这个
    服务端台账   001583000001          ← 查 /device/info/mac 用这个
    换算：广播地址首字节 & 0x3F
"""
from __future__ import annotations

import os

import asyncio
import sys
import time

SERVICE_UUID = "0000ff00-0000-1000-8000-00805f9b34fb"
NOTIFY_UUID = "0000ff01-0000-1000-8000-00805f9b34fb"
WRITE_UUID = "0000ff02-0000-1000-8000-00805f9b34fb"

HEAD, TAIL, FLAG = 0x60, 0x16, 0x80
WIRE_START, WIRE_END = ord("#"), 0x0A
CHUNK = 20
CHUNK_GAP = 0.020
ACK_OK = 0x80

CMD_QUERY = 0x23
CMD_RATE = 0x21
CMD_CLOSE = 0x22
CMD_COLLECT = 0x85
CMD_WRITE_BACK = 0x86

CMD_NAMES = {
    0x23: "查询状态", 0x21: "下发费率", 0x22: "关阀",
    0x85: "采集消费", 0x86: "写回清账",
}


# ─────────────────────────── 帧编解码 ───────────────────────────

def build_frame(cmd: int, data: bytes = b"") -> bytes:
    """组二进制帧"""
    n = len(data)
    f = bytearray(n + 8)
    f[0] = HEAD
    f[1] = 0x00
    f[2] = (n + 3) & 0xFF
    f[3] = FLAG
    f[4] = cmd & 0xFF
    f[5] = 0x00
    f[6:6 + n] = data
    f[6 + n] = (sum(data) + FLAG + cmd) & 0xFF
    f[7 + n] = TAIL
    return bytes(f)


def to_wire(frame: bytes) -> bytes:
    """二进制帧 → 线上帧： b'#' + HEX大写 + b'\\n'"""
    return bytes([WIRE_START]) + frame.hex().upper().encode("ascii") + bytes([WIRE_END])


def cmd_to_wire(cmd: int, data: bytes = b"") -> bytes:
    return to_wire(build_frame(cmd, data))


def parse_wire(wire: bytes) -> bytes | None:
    """线上帧 → 二进制帧（校验魔数/长度/尾/CRC）

    ⚠️ 不能用 strip()——它会把结尾的 \\n 也删掉
    """
    if not wire or wire[-1] != WIRE_END:
        return None
    start = 1 if wire[0] == WIRE_START else 0
    hexpart = wire[start:-1]
    if len(hexpart) == 0 or len(hexpart) % 2:
        return None
    try:
        frame = bytes.fromhex(hexpart.decode("ascii", errors="replace"))
    except ValueError:
        return None
    return frame if verify(frame) else None


def verify(frame: bytes) -> bool:
    if len(frame) < 8:
        return False
    if frame[0] != HEAD:
        return False
    ln = frame[2]
    if len(frame) != ln + 5:
        return False
    if frame[-1] != TAIL:
        return False
    dn = ln - 3
    if dn < 0:
        return False
    expected = (sum(frame[6:6 + dn]) + frame[3] + frame[4]) & 0xFF
    return frame[-2] == expected


def payload_of(frame: bytes) -> bytes | None:
    if not verify(frame):
        return None
    dn = frame[2] - 3
    return frame[6:6 + dn] if dn >= 0 else None


def cmd_of(frame: bytes) -> int:
    return frame[4]


# ─────────────────────────── 状态解析 ───────────────────────────

def parse_state(p: bytes) -> dict | None:
    """解析 0x23 应答 payload（偏移严格照抄官方 DeviceQueryParser）

    28 字节短布局： random @21..22(2B)  state @19  devType @23  a1 @24  无 protocolType
    31+ 字节长布局：protocolType @19    random @24..27(4B)  state @28  devType @29  a1 @30
    """
    if not p or p[0] != ACK_OK:
        return None
    n = len(p)
    if n == 28:
        return {
            "layout": 28,
            "protocolType": "",
            "randomNumber": p[21:23].hex().upper(),
            "state": p[19],
            "devType": p[23],
            "a1": p[24],
            "fault": p[20],
            "raw": p.hex().upper(),
        }
    if n >= 31:
        return {
            "layout": n,
            "protocolType": f"{p[19]:02X}",
            "randomNumber": p[24:28].hex().upper(),
            "state": p[28],
            "devType": p[29],
            "a1": p[30],
            "fault": None,
            "raw": p.hex().upper(),
        }
    return None


def mac_type(dev_type: int, a1: int) -> str:
    """macType = 两字节小写 hex 拼接（官方 BleSignBuilder.macType）"""
    return f"{dev_type & 0xFF:02x}{a1 & 0xFF:02x}"


# ─────────────────────────── BLE 会话 ───────────────────────────

class MeterSession:
    """一次 BLE 会话：连接 → 订阅 FF01 → 收发"""

    def __init__(self, address: str, verbose: bool = True):
        self.address = address
        self.verbose = verbose
        self.client = None
        self._rx = bytearray()
        self._frames: asyncio.Queue = asyncio.Queue()

    def log(self, msg: str) -> None:
        if self.verbose:
            print(msg, flush=True)

    async def __aenter__(self):
        from bleak import BleakClient

        # 直接按地址连接（不预扫描 —— 有的设备不广播但可直连）。
        # 失败时把 bleak 的原始异常翻译成人话。
        try:
            self.client = BleakClient(self.address, timeout=25.0)
            await self.client.__aenter__()
        except Exception as e:
            name = type(e).__name__
            if "BluetoothNotAvailable" in name:
                raise SystemExit("蓝牙未打开：请先打开电脑的蓝牙开关再试")
            if "BluetoothNotSupported" in name:
                raise SystemExit("这台电脑不支持蓝牙低功耗（BLE）")
            if name in ("TimeoutError", "BleakError"):
                raise SystemExit(
                    f"连不上设备 {self.address}\n"
                    "  1. 确认水表在附近、已通电\n"
                    "  2. 官方 App 是否正占用着它（蓝牙只允许一个连接），关掉 App 再试\n"
                    f"  3. MAC 是否填对（当前 KLCXKJ_DEVICE_MAC = {self.address}）"
                )
            raise

        self.log(f"[+] 已连接 {self.address}")
        await self.client.start_notify(NOTIFY_UUID, self._on_notify)
        self.log(f"[+] 订阅 {NOTIFY_UUID[-12:]} (FF01)")
        await asyncio.sleep(0.5)
        return self

    async def __aexit__(self, *exc):
        if self.client:
            try:
                await self.client.__aexit__(*exc)
            except Exception:
                pass

    def _on_notify(self, _ch, data: bytearray) -> None:
        b = bytes(data)
        self.log(f"    RX chunk {b!r}")
        self._rx.extend(b)
        # 按 0x0A 切帧
        while True:
            idx = self._rx.find(WIRE_END)
            if idx < 0:
                break
            line = bytes(self._rx[:idx + 1])
            del self._rx[:idx + 1]
            frame = parse_wire(line)
            if frame is None:
                self.log(f"    RX 非法帧 {line!r}")
                continue
            self.log(f"    帧 cmd=0x{cmd_of(frame):02X} payload={payload_of(frame).hex().upper()}")
            self._frames.put_nowait(frame)

    async def drain(self) -> None:
        while not self._frames.empty():
            try:
                f = self._frames.get_nowait()
                self.log(f"    丢弃残留帧 cmd=0x{cmd_of(f):02X}")
            except asyncio.QueueEmpty:
                break

    async def send(self, cmd: int, data: bytes = b"", timeout: float = 8.0) -> bytes | None:
        """发命令并等对应 cmd 的应答 payload"""
        await self.drain()

        wire = cmd_to_wire(cmd, data)
        self.log(f"\n>>> cmd=0x{cmd:02X} {CMD_NAMES.get(cmd, '')}  wire={wire!r}")

        # 20 字节分片，write-with-response，片间隔 20ms
        off = 0
        while off < len(wire):
            chunk = wire[off:off + CHUNK]
            try:
                await self.client.write_gatt_char(WRITE_UUID, chunk, response=True)
            except Exception as e:
                self.log(f"    写入失败 {type(e).__name__}: {str(e)[:60]}")
                return None
            off += len(chunk)
            if off < len(wire):
                await asyncio.sleep(CHUNK_GAP)

        # 等应答
        t_end = time.time() + timeout
        while time.time() < t_end:
            try:
                frame = await asyncio.wait_for(self._frames.get(), timeout=t_end - time.time())
            except asyncio.TimeoutError:
                break
            if cmd_of(frame) == cmd:
                return payload_of(frame)
            self.log(f"    丢弃非期望帧 cmd=0x{cmd_of(frame):02X}")
        self.log(f"    等应答超时 cmd=0x{cmd:02X}")
        return None

    # ── 高层操作 ──

    async def query(self) -> dict | None:
        p = await self.send(CMD_QUERY, b"\x00")
        return parse_state(p) if p else None

    async def open_valve(self, down_data: bytes) -> bool:
        p = await self.send(CMD_RATE, down_data)
        return bool(p) and p[0] == ACK_OK

    async def close_valve(self) -> bool:
        p = await self.send(CMD_CLOSE, b"\x00")
        return bool(p) and p[0] == ACK_OK

    async def collect(self) -> bytes | None:
        return await self.send(CMD_COLLECT, b"\x00")

    async def write_back(self, data: bytes) -> bool:
        p = await self.send(CMD_WRITE_BACK, data)
        return bool(p) and p[0] == ACK_OK


# ─────────────────────────── 自检 ───────────────────────────

def selftest() -> bool:
    ok = True

    # 真机抓包的三条帧
    cases = [
        (0x23, b"\x00", "#60000480230000A316\n"),
        (0x22, b"\x00", "#60000480220000A216\n"),
        (0x85, b"\x00", "#600004808500000516\n"),
    ]
    print("=== 帧构造自检（对照 linyu 真机抓包）===")
    for cmd, data, expect in cases:
        got = cmd_to_wire(cmd, data).decode()
        mark = "✓" if got == expect else "✗"
        if got != expect:
            ok = False
        print(f"  {mark} cmd=0x{cmd:02X}  got={got!r}  expect={expect!r}")

    # 解析真机应答
    print("\n=== 应答解析自检（真机 28B 短布局样本）===")
    real = bytes.fromhex("800000020100000A0400004BB5C47F0E3E4CFD030000000001000000")
    st = parse_state(real)
    if st:
        print(f"  layout={st['layout']}  state={st['state']}  random={st['randomNumber']}  raw={st['raw']}")
        if st["state"] != 3:
            print("  ✗ state 应为 3")
            ok = False
        else:
            print("  ✓ state=3（有待采集遗留数据）")
    else:
        print("  ✗ 解析失败")
        ok = False

    # 往返
    print("\n=== 往返自检 ===")
    f = build_frame(0x21, bytes.fromhex("DEADBEEF"))
    w = to_wire(f)
    back = parse_wire(w)
    if back == f:
        print(f"  ✓ build→wire→parse 一致  {w!r}")
    else:
        print("  ✗ 往返失败")
        ok = False

    print("\n" + ("全部通过 ✅" if ok else "有失败 ❌"))
    return ok


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    if "--selftest" in sys.argv:
        sys.exit(0 if selftest() else 1)

    # 实测
    addr = (sys.argv[1] if len(sys.argv) > 1
            else os.environ.get("KLCXKJ_DEVICE_MAC", "C0:15:83:00:00:01"))

    async def main():
        async with MeterSession(addr) as s:
            print("\n=== 查询状态（0x23）===")
            st = await s.query()
            if st:
                print(f"\n★★★ 状态: {st}")
            else:
                print("\n无有效应答")
            await asyncio.sleep(1)

    asyncio.run(main())
