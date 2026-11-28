#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""close_settle.py —— 关阀 + 结算（完整闭环）

官方流程（BleShowerController.closeAndSettle）：

    ① 0x22 关阀
    ② ⚠️ 断开重连 —— 同一连接里「关阀后立刻采集」会被服务端判 226 加密校验失败
    ③ 查询状态 → 0x85 采集
    ④ HTTP 上传 → 拿 clData
    ⑤ AES 解密 → 清账码 → 0x86 写回
    ⑥ 再查状态确认 state 回到 0
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import sys
import time

import requests

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import klcxkj_ble_v2 as ble

BASE = "https://v3-api.china-qzxy.cn"
HEADERS = {"User-Agent": "okhttp/4.2.2",
           "Content-Type": "application/x-www-form-urlencoded"}
SIGN_KEY = "sign-kailu-855c74a88b8b494187c99b08b8c9a744"
AES_KEY = b"20210118klcx@002"
ADDR = os.environ.get("KLCXKJ_DEVICE_MAC", "C0:15:83:00:00:01")  # 改成你自己的水表广播地址
HERE = os.path.dirname(os.path.abspath(__file__))
UPLOAD_OK = {0, 206, 209}
try:
    SESS = json.load(open(os.path.join(HERE, "session.json"), encoding="utf-8"))
except FileNotFoundError:
    print("没有 session.json，先跑 `python qzx_full.py login` 登录")
    sys.exit(2)


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def sign(raw: str, lc: str) -> str:
    return md5(md5(raw + "&key=" + lc) + "&key=" + SIGN_KEY)


def decrypt_cl(cl: str) -> str | None:
    raw = base64.b64decode(cl)
    try:
        from Crypto.Cipher import AES
        pt = AES.new(AES_KEY, AES.MODE_ECB).decrypt(raw)
    except ImportError:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        dec = Cipher(algorithms.AES(AES_KEY), modes.ECB()).decryptor()
        pt = dec.update(raw) + dec.finalize()
    pad = pt[-1]
    if 1 <= pad <= 16 and pt.endswith(bytes([pad]) * pad):
        pt = pt[:-pad]
    return pt.decode("utf-8", errors="replace")


async def main() -> int:
    # ① 关阀
    print("=== ① 关阀 (0x22) ===")
    async with ble.MeterSession(ADDR) as ms:
        ok = await ms.close_valve()
        print(f"  0x22 关阀: {'★ 成功' if ok else '✗ 未确认'}")
        if not ok:
            print("  关阀未确认 —— 谨慎起见仍继续尝试结算")
    await asyncio.sleep(0.6)

    # ② 断开重连 + ③④⑤⑥
    print("\n=== ② 重连后结算 ===")
    async with ble.MeterSession(ADDR) as ms:
        st = await ms.query()
        if not st:
            print("✗ 状态查询无应答")
            return 1
        print(f"  状态: state={st['state']} protocol={st['protocolType']} "
              f"random={st['randomNumber']}")
        if st["state"] == 0:
            print("  设备已空闲（无消费记录），无需结算")
            return 0

        # ③ 采集
        p = await ms.collect()
        if not p or p[0] != 0x80 or len(p) < 42:
            print(f"✗ 采集无效: {p.hex().upper() if p else '无应答'}")
            return 1
        xf = p.hex().lower()
        print(f"  xfData({len(p)}B) = {xf}")

        # 解析展示
        def u32(o):
            return int.from_bytes(p[o:o + 4], "big")
        print(f"    时间={''.join(f'{b:02X}' for b in p[1:7])} "
              f"projectId={u32(7)} deviceId={u32(11)} accountId={u32(15)} "
              f"prepay={u32(24)}厘 rate1={u32(28)}厘")

        # ④ 上传
        raw = ("loginCode" + SESS["loginCode"]
               + "telephone" + SESS["telephone"]
               + "xfData" + xf)
        r = requests.post(BASE + "/order/upload/bluetooth/data", data={
            "protocolType": st["protocolType"],
            "randomNumber": st["randomNumber"].lower(),
            "xfData": xf,
            "signature": sign(raw, SESS["loginCode"]),
            "loginCode": SESS["loginCode"],
            "userId": SESS["userId"],
            "telephone": SESS["telephone"],
            "projectId": SESS["projectId"],
            "accountId": SESS["accountId"],
        }, headers=HEADERS, timeout=30)
        j = r.json()
        code = j.get("errorCode")
        print(f"\n  上传: code={code} {j.get('errorMessage')}")
        if code not in UPLOAD_OK or not j.get("data"):
            print(f"  ✗ 上传失败 data={j.get('data')}")
            return 1
        d = j["data"]
        print(f"  ★ 上传成功  消费={d.get('consumeMoney')}厘 "
              f"预扣={d.get('preDeductMoney')}→{d.get('preDeductMoneyAfter')} "
              f"orderNo={d.get('orderNo')}")

        # ⑤ 解密 + 写回
        cl = d.get("clData") or ""
        if cl:
            plain = decrypt_cl(cl)
            print(f"  clData 明文: {plain}")
            if plain and "-" in plain:
                code_hex = plain.split("-", 1)[1].strip()
                ok = await ms.write_back(bytes.fromhex(code_hex))
                print(f"  0x86 写回: {'★ 成功' if ok else '✗ 未确认'}  ({code_hex})")
        else:
            print("  ⚠ 无 clData，跳过写回")

        # ⑥ 确认
        await asyncio.sleep(1.2)
        st2 = await ms.query()
        s = st2["state"] if st2 else "?"
        print(f"\n  最终状态: state={s}")
        print("  ★ 完整闭环完成" if s == 0 else "  ⚠ 状态未复位")
        return 0 if s == 0 else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.exit(asyncio.run(main()))
