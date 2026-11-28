#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""qzx_full.py —— 完整正确的趣智校园蓝牙水表流程

所有关键点均已按官方实现（yehu-imei/linyu）校正：

  1. 设备查询    GET  /device/info/mac?macAddress=<台账MAC>
                 台账MAC = 广播地址首字节 & 0x3F
                 C0:15:83:00:00:01  →  00:15:83:00:00:01
  2. BLE 通道    SERVICE ff00 / NOTIFY **ff01** / WRITE ff02
  3. 线上帧      b"#" + frame.hex().upper() + b"\n"   ← 文本，不是二进制
  4. 写入        20 字节分片 + write-with-response + 20ms 间隔
  5. 查询        0x23 data=[00] → p[19]=state  p[21..22]=random(短) / p[24..27]=random(长)
  6. 下费率      0x21 downData  → p[0]==0x80 成功（真正开阀）
  7. 关阀        0x22 data=[00]
  8. 采集        0x85 data=[00] → payload 即 xfData
  9. 写回        0x86

用法：
    python qzx_full.py login      # 登录并保存会话
    python qzx_full.py info       # 查设备（用台账 MAC）
    python qzx_full.py status     # BLE 查询状态
    python qzx_full.py open       # 完整开阀流程
    python qzx_full.py close      # 关阀
"""
from __future__ import annotations

import asyncio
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
HERE = os.path.dirname(os.path.abspath(__file__))
SESS = os.path.join(HERE, "session.json")
STORE = os.path.join(HERE, "device.json")

BLE_ADDR = os.environ.get("KLCXKJ_DEVICE_MAC", "C0:15:83:00:00:01")  # 改成你自己的水表广播地址       # 手机连这个
XF_MODEL = "0"


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def sig(param: str, lc: str) -> str:
    """双重 MD5：md5( md5(raw & key=loginCode) & key=SIGN_KEY )"""
    return md5(md5(param + "&key=" + lc) + "&key=" + SIGN_KEY)


def sms_secret(phone: str) -> str:
    return md5(phone[:3] + phone[7:] + "klcx")


def ledger_mac_of(broadcast: str) -> str:
    """广播地址 → 台账 MAC（首字节 & 0x3F）"""
    hexs = broadcast.replace(":", "").upper()
    first = int(hexs[:2], 16)
    return f"{(first & 0x3F):02X}" + hexs[2:]


def with_colons(hexs: str) -> str:
    h = hexs.replace(":", "").upper()
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


# ══════════════════════════ login ══════════════════════════

def do_login() -> int:
    phone = input("手机号: ").strip()
    sec = sms_secret(phone)
    r = requests.get(BASE + "/user/verification/code/get", params={
        "phoneSystem": "ios", "platform": "1", "secret": sec,
        "telephone": phone, "type": "3", "version": "6.5.30",
    }, headers=HEADERS, timeout=25)
    j = r.json()
    print(f"发送验证码: code={j.get('errorCode')} {j.get('errorMessage')}")
    if j.get("errorCode") != 0:
        return 1

    code = input("验证码: ").strip()
    r = requests.post(BASE + "/user/registerAndLogin", data={
        "phoneSystem": "ios", "smsCode": code, "telephone": phone,
        "type": "5", "version": "6.5.30",
    }, headers=HEADERS, timeout=25)
    j = r.json()
    if j.get("errorCode") != 0:
        print(f"登录失败: {j}")
        return 1
    d = j["data"]
    acc = d.get("userAccount") or {}
    sess = {
        "loginCode": d["loginCode"],
        "userId": d["userId"],
        "telephone": phone,
        "projectId": acc.get("projectId"),
        "accountId": acc.get("accountId"),
        "accountRealMoney": acc.get("accountRealMoney"),
    }
    json.dump(sess, open(SESS, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"登录成功 userId={sess['userId']} projectId={sess['projectId']} "
          f"accountId={sess['accountId']} 余额={sess['accountRealMoney']}")
    return 0


def load_sess() -> dict:
    if not os.path.exists(SESS):
        print("没有 session.json，先跑 `python qzx_full.py login`")
        sys.exit(2)
    return json.load(open(SESS, encoding="utf-8"))


# ══════════════════════════ info ══════════════════════════

def do_info() -> int:
    s = load_sess()
    ledger = ledger_mac_of(BLE_ADDR)
    cands = [
        with_colons(ledger),            # 00:15:83:00:00:01
        ledger.lower(),                 # 001583000001
        ledger,                         # 001583000001
        BLE_ADDR,                       # C0:15:83:00:00:01
    ]
    for mac in cands:
        print(f"\n--- macAddress={mac} ---")
        try:
            r = requests.get(BASE + "/device/info/mac", params={
                "macAddress": mac,
                "loginCode": s["loginCode"],
                "userId": s["userId"],
                "projectId": s["projectId"],
                "accountId": s["accountId"],
            }, headers=HEADERS, timeout=25)
            j = r.json()
        except Exception as e:
            print(f"    异常 {type(e).__name__}")
            continue
        code = j.get("errorCode")
        data = j.get("data")
        if data:
            print(f"  ★★★ code={code}")
            print("      " + json.dumps(data, ensure_ascii=False, indent=2)[:900])
            json.dump(data, open(STORE, "w", encoding="utf-8"),
                      ensure_ascii=False, indent=2)
            print(f"\n已保存到 {STORE}")
            return 0
        print(f"    code={code} {j.get('errorMessage')} data={data}")
        time.sleep(0.8)
    return 1


# ══════════════════════════ BLE ══════════════════════════

async def do_status() -> int:
    async with ble.MeterSession(BLE_ADDR) as ms:
        st = await ms.query()
        if st:
            print("\n★★★ 设备状态:")
            for k, v in st.items():
                print(f"    {k:14} = {v}")
            return 0
        print("\n无有效应答")
        return 1


async def do_open() -> int:
    s = load_sess()
    dev = json.load(open(STORE, encoding="utf-8")) if os.path.exists(STORE) else None
    if not dev:
        print("没有 device.json，先跑 `python qzx_full.py info`")
        return 2

    device_id = str(dev["deviceId"])
    sn_code = dev["snCode"]

    async with ble.MeterSession(BLE_ADDR) as ms:
        # ① 查询状态
        st = await ms.query()
        if not st:
            print("✗ 设备无应答")
            return 1
        print(f"\n★★★ 状态: state={st['state']} random={st['randomNumber']} "
              f"protocol={st['protocolType']} devType={st['devType']} a1={st['a1']}")

        if st["state"] != 0:
            print(f"✗ 设备不是空闲（state={st['state']}），不能开阀")
            return 1

        # ② 下费率（HTTP）
        mt = ble.mac_type(st["devType"], st["a1"])
        rn = st["randomNumber"].lower()
        raw = ("deviceId" + device_id
               + "randomNumber" + rn
               + "telephone" + s["telephone"]
               + "xfModel" + XF_MODEL)
        signature = sig(raw, s["loginCode"])
        print(f"\n→ rateOrder  raw={raw}")

        body = {
            "deviceId": device_id,
            "macAddress": dev.get("macAddress", "").replace(":", "").upper(),
            "macType": mt,
            "protocolType": st["protocolType"],
            "randomNumber": rn,
            "xfModel": XF_MODEL,
            "signature": signature,
            "loginCode": s["loginCode"],
            "userId": s["userId"],
            "projectId": s["projectId"],
            "accountId": s["accountId"],
            "telephone": s["telephone"],
        }
        r = requests.post(BASE + "/order/ali/downRate/bluetooth/rateOrder",
                          data=body, headers=HEADERS, timeout=25)
        j = r.json()
        print(f"   → code={j.get('errorCode')} {j.get('errorMessage')}")
        print(f"   → data={json.dumps(j.get('data'), ensure_ascii=False)[:600]}")
        if j.get("errorCode") != 0 or not j.get("data"):
            return 1

        down = (j["data"].get("downData") or "")
        if not down:
            print("✗ downData 为空")
            return 1

        # ③ 写费率包（开阀）
        ok = await ms.open_valve(bytes.fromhex(down))
        print(f"\n{'★ 开阀成功' if ok else '✗ 开阀未确认'}  downData={down}")
        return 0 if ok else 1


async def do_close() -> int:
    async with ble.MeterSession(BLE_ADDR) as ms:
        ok = await ms.close_valve()
        print(f"{'★ 关阀成功' if ok else '✗ 关阀未确认'}")
        return 0 if ok else 1


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    cmd = sys.argv[1] if len(sys.argv) > 1 else "info"
    table = {
        "login": lambda: do_login(),
        "info": lambda: do_info(),
        "status": lambda: asyncio.run(do_status()),
        "open": lambda: asyncio.run(do_open()),
        "close": lambda: asyncio.run(do_close()),
    }
    if cmd not in table:
        print(__doc__)
        sys.exit(2)
    sys.exit(table[cmd]())
