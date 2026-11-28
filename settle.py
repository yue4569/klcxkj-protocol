#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""settle.py —— 采集 / 查看消费数据（只采集，不上传）

state=3 表示设备有未结算的消费记录。
流程：0x85 采集 → 得到 xfData → （上传）→ 0x86 写回清账
本脚本只做 0x85 并解析，不产生任何云端请求，安全。
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import klcxkj_ble_v2 as ble

ADDR = os.environ.get("KLCXKJ_DEVICE_MAC", "C0:15:83:00:00:01")  # 水表广播地址


def u32(b: bytes, o: int) -> int:
    return int.from_bytes(b[o:o + 4], "big")


def parse_consumption(p: bytes) -> None:
    """按官方 KRConsumptionDetailsObject 的 42B 基础段解析"""
    print(f"\n载荷长度: {len(p)} 字节")
    print(f"原始: {p.hex().upper()}")
    if not p or p[0] != 0x80:
        print(f"✗ 首字节非 0x80（{(p[0] if p else -1):#04x}），不是有效消费数据")
        return

    n = len(p)
    print(f"\n{'偏移':>6} {'长度':>4}  {'值':<24} 说明")
    print("-" * 70)

    def row(off, ln, desc, fmt="u32"):
        if off + ln > n:
            print(f"{off:>6} {ln:>4}  {'(越界)':<24} {desc}")
            return
        raw = p[off:off + ln]
        if fmt == "u32":
            val = u32(p, off) if ln == 4 else int.from_bytes(raw, "big")
        elif fmt == "hex":
            val = raw.hex().upper()
        elif fmt == "bcd":
            val = "20" + "".join(f"{b:02X}" for b in raw)
        else:
            val = str(raw[0])
        print(f"{off:>6} {ln:>4}  {str(val):<24} {desc}")

    row(0, 1, "status/ack (0x80=成功)", "u8")
    row(1, 6, "time (BCD YYMMDDhhmmss)", "bcd")
    row(7, 4, "productId")
    row(11, 4, "deviceId")
    row(15, 4, "accountId")
    row(19, 1, "accountType", "u8")
    row(20, 4, "useCount (使用次数)")
    row(24, 4, "prepay/ykMoney (预扣, 厘)")
    row(28, 4, "rate1 (扣费金额, 厘)")
    row(32, 4, "rate2 (单价)")
    row(36, 6, "MAC", "hex")

    if n > 42:
        print("\n--- 扩展段 ---")
        row(42, 2, "pluseNum (脉冲数)")
        row(44, 2, "flowRate (流速 mL/6S)")
        row(46, 4, "useTime (使用秒数)")
        row(50, 1, "pauseCnt (暂停次数)", "u8")
        row(51, 4, "totalCapacity (累计用水升)")
        row(55, 1, "waterTemp (水温)", "u8")


async def main() -> int:
    async with ble.MeterSession(ADDR) as ms:
        # 先查状态
        st = await ms.query()
        if st:
            print(f"\n状态: state={st['state']} protocol={st['protocolType']} "
                  f"random={st['randomNumber']} devType={st['devType']} a1={st['a1']}")

        print("\n=== 采集消费数据 (0x85) ===")
        p = await ms.collect()
        if p:
            parse_consumption(p)
        else:
            print("无应答")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.exit(asyncio.run(main()))
