#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""settle_upload.py —— 上传消费数据结算 + 写回清账

流程（照官方 BleShowerController.settlePending）：
    0x85 采集 → HTTP 上传 → 解密 clData 取清账码 → 0x86 写回 → 查状态确认

签名（KlcxkjSigner，已交叉验证）：
    signature = md5( md5(raw + "&key=" + loginCode) + "&key=sign-kailu-855c74a88b8b494187c99b08b8c9a744" )
    raw(upload) = "loginCode"+lc + "telephone"+tel + "xfData"+xfData.lowercase()

⚠️ xfData 必须小写（大写会被判 170 签名错误）
⚠️ 上传成功的 errorCode 集合：0 / 206 / 209
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sys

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


def aes_ecb_decrypt(cl_data: str) -> str | None:
    """clData 是 **Base64**（不是 hex），AES/ECB/PKCS5 解密"""
    import base64

    raw = None
    s = cl_data.strip()
    # 先按 Base64 解
    try:
        raw = base64.b64decode(s)
    except Exception:
        pass
    # 兜底：若看起来像 hex
    if raw is None or len(raw) % 16 != 0:
        try:
            cand = bytes.fromhex(s)
            if len(cand) % 16 == 0:
                raw = cand
        except Exception:
            pass
    if raw is None or len(raw) % 16 != 0:
        print(f"    clData 无法解析（{len(s)} 字符）")
        return None

    try:
        from Crypto.Cipher import AES
        pt = AES.new(AES_KEY, AES.MODE_ECB).decrypt(raw)
    except ImportError:
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            dec = Cipher(algorithms.AES(AES_KEY), modes.ECB()).decryptor()
            pt = dec.update(raw) + dec.finalize()
        except Exception as e:
            print(f"    无可用 AES 库: {type(e).__name__}")
            return None
    except Exception as e:
        print(f"    AES 解密失败: {type(e).__name__}")
        return None

    pad = pt[-1] if pt else 0
    if 1 <= pad <= 16 and pt.endswith(bytes([pad]) * pad):
        pt = pt[:-pad]
    return pt.decode("utf-8", errors="replace")


async def main() -> int:
    async with ble.MeterSession(ADDR) as ms:
        # ① 查状态
        st = await ms.query()
        if not st:
            print("✗ 状态查询无应答")
            return 1
        print(f"\n状态: state={st['state']} protocol={st['protocolType']} "
              f"random={st['randomNumber']}")
        if st["state"] == 0:
            print("设备已空闲，无需结算")
            return 0
        if st["state"] not in (3, 6):
            print(f"✗ state={st['state']} 不是待结算状态")
            return 1

        # ② 采集
        print("\n=== 采集 (0x85) ===")
        p = await ms.collect()
        if not p or p[0] != 0x80 or len(p) < 42:
            print(f"✗ 采集无效: {p.hex().upper() if p else '无应答'}")
            return 1
        xf = p.hex().lower()
        print(f"  xfData({len(p)}B) = {xf}")

        # ③ 上传
        raw = ("loginCode" + SESS["loginCode"]
               + "telephone" + SESS["telephone"]
               + "xfData" + xf)
        signature = sign(raw, SESS["loginCode"])
        print(f"\n=== 上传结算 ===")
        print(f"  raw = {raw}")
        body = {
            "protocolType": st["protocolType"],
            "randomNumber": st["randomNumber"].lower(),
            "xfData": xf,
            "signature": signature,
            "loginCode": SESS["loginCode"],
            "userId": SESS["userId"],
            "telephone": SESS["telephone"],
            "projectId": SESS["projectId"],
            "accountId": SESS["accountId"],
        }
        r = requests.post(BASE + "/order/upload/bluetooth/data",
                          data=body, headers=HEADERS, timeout=30)
        j = r.json()
        code = j.get("errorCode")
        print(f"  ← code={code} {j.get('errorMessage')}")
        print(f"  ← data={json.dumps(j.get('data'), ensure_ascii=False)[:800]}")

        if code not in UPLOAD_OK or not j.get("data"):
            print("\n✗ 上传失败")
            if code == 170:
                print("  170 = 签名错误（检查 xfData 是否小写）")
            elif code == 226:
                print("  226 = 加密校验失败（需关阀后断开重连再采集）")
            return 1

        data = j["data"]
        up_money = data.get("upMoney")
        cl = data.get("clData") or ""
        print(f"\n★ 上传成功  upMoney={up_money}  clData={cl[:60]}{'…' if len(cl) > 60 else ''}")

        # ④ 解密 clData 取清账码
        back_hex = None
        if cl:
            plain = aes_ecb_decrypt(cl)
            print(f"  解密: {plain!r}")
            if plain and "-" in plain:
                back_hex = plain.split("-", 1)[1].strip()
        if back_hex:
            print(f"  清账码 hex = {back_hex}")
            ok = await ms.write_back(bytes.fromhex(back_hex))
            print(f"  0x86 写回: {'★ 成功' if ok else '✗ 未确认'}")
        else:
            print("  ⚠ 没有清账码，跳过写回（不影响记账）")

        # ⑤ 确认
        await asyncio.sleep(1.0)
        st2 = await ms.query()
        print(f"\n结算后状态: state={st2['state'] if st2 else '?'}")
        if st2 and st2["state"] == 0:
            print("★ 设备已回到空闲")
        return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    sys.exit(asyncio.run(main()))
