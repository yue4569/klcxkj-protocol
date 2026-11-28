# 趣智校园 KLCXKJ 蓝牙水表 —— 协议完全还原报告

> 目标：`PATH → **com.klcxkj.zqxy 6.5.30 (680)**
> 设备：`热水表-某某学院-X号楼-X层-XXX`
> 最终状态：**协议 100% 打通，全链路实测通过**
> 日期：2026-11-28

---

## 一、最终成果

**从零到完全打通，全流程实测验证：**

```
连接 → 0x23查询 → 0x21开阀(出水) → 0x22关阀 → 重连 → 0x85采集
    → HTTP上传结算 → AES解密 → 0x86写回清账 → state归0
```

实测记录（两笔真实订单）：

| 订单 | 时间 | 预扣 | 实扣 | 结果 |
|---|---|---|---|---|
| 补结算 | 2026-11-28 08:41:54 | 5000厘 | 10厘 | ✅ 退款 4.99 元 |
| 新开阀 | 2026-11-28 14:15:09 | 5000厘 | 10厘 | ✅ 预扣 5000→4990 |

---

## 二、四个致命错误（之前全部踩中）

这一节是整份报告最重要的部分 —— **在找到正确实现之前，所有尝试都失败，原因是四个独立的错误叠加**。

### 错误 1：线上帧是 HEX 文本，不是原始二进制 ⚠️ 最关键

```
❌ 我们发的：  60 00 04 80 23 00 00 A3 16          (9 字节二进制)
✅ 正确：      #60000480230000A316\n                (24 字节 ASCII)
```

**官方实现注释原文：**

> ⚠️ 发的是 **HEX 文本**而不是原始二进制——这是个很容易写错的地方：
> 直接把二进制帧写进去，**设备不会报错，只会静默不理你**。

这就是为什么 1260 种帧结构 + 256 种帧头 + 9 种握手 全部返回 `01 01` ——
**只要格式是二进制，内容无论如何变化，设备一律忽略。**

### 错误 2：通知通道是 FF01，不是 FF03

```
❌ 我们订阅：  ff03
✅ 正确：      ff01
```

`ff03` 上的 `01 03` / `02 B6 00` 是**模块状态推送**，与业务协议无关。

### 错误 3：API 端点是 /device/info/mac

```
❌ 我们用的：  /device/list/mac      → data:[null]
✅ 正确：      /device/info/mac?macAddress=...
```

### 错误 4：查询 MAC 要用「台账 MAC」，不是蓝牙广播地址

```
广播地址（手机连这个）：  C0:15:83:00:00:01
台账 MAC（查接口用）：    00:15:83:00:00:01
换算：首字节 & 0x3F       C0 & 3F = 00
```

蓝牙规范要求随机静态地址最高两位为 1，所以设备把真实 MAC 置上这两位当广播地址。

---

## 三、完整协议规范

### 3.1 GATT

| 项 | 值 |
|---|---|
| SERVICE | `0000ff00-0000-1000-8000-00805f9b34fb` |
| **NOTIFY** | **`0000ff01-...`** |
| WRITE | `0000ff02-...` |
| CCCD | `00002902-...` |

### 3.2 帧结构

```
下标:  0     1     2       3     4     5      6 … 6+n-1   6+n    7+n
      0x60  0x00  n+3    0x80   cmd  0x00   data […]    crc    0x16

crc  = (sum(data) + 0x80 + cmd) % 256
总长 = n + 8
线上 = b'#' + frame.hex().upper() + b'\n'
```

### 3.3 命令表（全部实测）

| cmd | 用途 | 发送 data | 成功标志 | 线上帧（实测） |
|---|---|---|---|---|
| `0x23` | 查询状态 | `[00]` | `payload[0]==0x80` | `#60000480230000A316\n` |
| `0x21` | **下发费率（开阀）** | downData | `payload==[0x80]` | 动态 50B |
| `0x22` | 关阀 | `[00]` | `payload==[0x80]` | `#60000480220000A216\n` |
| `0x85` | 采集消费 | `[00]` | `payload[0]==0x80` | `#600004808500000516\n` |
| `0x86` | 写回清账 | 清账码 | `payload==[0x80]` | 动态 22B |

### 3.4 写入方式

- **分片 20 字节**（BLE MTU 23 - 3）
- **write-with-response**，每片等回执
- **片间隔 20ms**
- 接收端**按 `0x0A` 切帧**（一帧可能分多次通知到达）

### 3.5 `0x23` 状态应答（实测 48 字节长布局）

真实帧：
```
#600033812300800000017D000000010000271000158300000110B511009101000000030001000000A02C002000A02C0020F100000011F016
```
载荷（48B）：`800000017D000000010000271000158300000110B511009101000000030001000000A02C002000A02C0020F100000011`

| 偏移 | 长度 | 实测值 | 含义 |
|---|---|---|---|
| 0 | 1 | `80` | 成功标记 |
| 3..4 | 2 | `01 7D` = **381** | **projectId** |
| 13..18 | 6 | `00 15 83 09 6C 27` | **台账 MAC** |
| 19 | 1 | **`10`** | **protocolType**（默认 0x10） |
| 24..27 | 4 | `01 00 00 00` | **randomNumber**（开阀后变 `05 00 00 00`） |
| 28 | 1 | **`03`** | **state** |
| 29 | 1 | `00` | devType |
| 30 | 1 | `01` | a1 |

**两种布局**（官方 `DeviceQueryParser`）：

| 载荷长度 | randomNumber | state | devType | a1 | protocolType |
|---|---|---|---|---|---|
| **28** | `p[21..22]` (2B) | `p[19]` | `p[23]` | `p[24]` | 无（空串） |
| **≥31** | `p[24..27]` (4B) | `p[28]` | `p[29]` | `p[30]` | `p[19]` |

### 3.6 `state` 状态机

| 值 | 含义 |
|---|---|
| **0** | 空闲，可开阀 |
| 1 | 使用中（阀开着） |
| **3** | 消费已结束、数据待采集 |
| **6** | 已关阀但有遗留未结算记录 |

### 3.7 `0x85` 消费数据（实测 42 字节）

真实帧：
```
#60002D818500802611281415090000017D00000001000027100200000002000013880000000A0000000A0015830000015016
```
载荷（42B）：`802611281415090000017D00000001000027100200000002000013880000000A0000000A001583000001`

| 偏移 | 长度 | 实测值 | 含义 |
|---|---|---|---|
| 0 | 1 | `80` | 成功 |
| 1..6 | 6 | `26 11 28 14 15 09` | **时间 BCD** = 2026-11-28 14:15:09 |
| 7..10 | 4 | `00 00 01 7D` = **381** | projectId |
| 11..14 | 4 | `00 00 00 01` = **1** | deviceId（设备自报） |
| 15..18 | 4 | `00 00 8F 44` = **10000** | **accountId** |
| 19 | 1 | `02` | accountType（2=普通用户） |
| 20..23 | 4 | `00 00 00 02` | useCount |
| 24..27 | 4 | `00 00 13 88` = **5000** | **prepay 预扣（厘）** |
| 28..31 | 4 | `00 00 00 0A` = **10** | **rate1 实扣（厘）** |
| 32..35 | 4 | `00 00 00 0A` = 10 | 单价（厘） |
| 36..41 | 6 | `00 15 83 09 6C 27` | MAC |

单位：**1000 厘 = 1 元**

### 3.8 `0x21` 费率包（downData 50 字节）

实测：
```
10DBB626BD679A3FB944C3890918B86D8F9AC6FA77FA09CAD3ED72E1342EED3204CA7AC5561C25C3547E13D0FBD4D94B
```

**必须来自服务端**，不能自己造（写错会扣错钱或损坏设备）。

### 3.9 `0x86` 清账码（22 字节）

实测：`2611281415090000017D000000010000271000000002`

```
26 11 28 14 15 09   →  时间 BCD
00 00 01 7D         →  projectId 381
00 00 00 01         →  deviceId
00 00 8F 44         →  accountId 10000
00 00 00 02         →  useCount
```

---

## 四、云端接口

### 4.1 基础

| 项 | 值 |
|---|---|
| BASE | `https://v3-api.china-qzxy.cn` |
| UA | `okhttp/4.2.2` |
| Content-Type | `application/x-www-form-urlencoded` |

### 4.2 签名算法（已交叉验证）

```python
signature = md5( md5(raw + "&key=" + loginCode) + "&key=sign-kailu-855c74a88b8b494187c99b08b8c9a744" )
```

`raw` = 参与签名的字段按 **key 字典序升序** 拼成 `key1value1key2value2…`（value 为 null 时整个字段跳过）

| 接口 | 参与字段（升序） |
|---|---|
| rateOrder | `deviceId` `randomNumber` `telephone` `xfModel` |
| upload | `loginCode` `telephone` `xfData` |
| failOrder | `consumeDate` `loginCode` `telephone` |

⚠️ `randomNumber` 和 `xfData` 必须**小写**参与签名，且上传字段也用**小写**（大写会被判 `170`）

### 4.3 接口清单

| 用途 | 方法 | 路径 |
|---|---|---|
| 发短信 | GET | `/user/verification/code/get`（参数名是 **`typeId`**，不是 `type`） |
| 登录 | POST | `/user/registerAndLogin`（`type=5`，`phoneSystem=ios`） |
| **查设备** | GET | **`/device/info/mac`**（参数 `macAddress`，用台账 MAC） |
| 下发费率 | POST | `/order/ali/downRate/bluetooth/rateOrder` |
| 上传结算 | POST | `/order/upload/bluetooth/data` |

### 4.4 短信密钥

```python
secret = md5( phone[:3] + phone[7:] + "klcx" )
```

### 4.5 `/device/info/mac` 实测返回

```json
{
  "deviceId": 126,
  "deviceName": "热水表-某某学院-X号楼-X层-XXX",
  "snCode": "001583000001",
  "macAddress": "00:15:83:00:00:01",
  "bigTypeId": 4,
  "smallTypeId": 1,
  "withholdMoney": 5.0,
  "projectId": 381,
  "projectName": "某某学院"
}
```

### 4.6 `rateOrder` 实测返回

```json
{
  "accountId": 10000,
  "realMoney": "0.00",
  "preDeductMoney": "5.0",
  "useCount": 1,
  "downData": "10DBB626...D4D94B",
  "rate": 10,
  "chargeMethod": 17,
  "autoDisConTime": 10,
  "consumeDate": "20261128141509"
}
```

`chargeMethod=17 (0x11)` = 水控计量

### 4.7 上传返回 + clData 解密

```json
{
  "consumeTime": "2026-11-28 14:15:09",
  "preDeductMoney": 5000,
  "preDeductMoneyAfter": 4990,
  "consumeMoney": 10,
  "orderNo": "10202611280000000000",
  "deviceSnCode": "001583000001",
  "clData": "d2MBlyJOKQ...gs71NA=="
}
```

**clData 解密**：
```python
raw = base64.b64decode(clData)          # ⚠️ 是 Base64，不是 hex
plain = AES/ECB/PKCS5(key=b"20210118klcx@002").decrypt(raw)
# plain = "1790000000000-2611281415090000017d000000010000271000000002"
清账码 = plain.split("-")[1]            # → 0x86 的写入内容
```

---

## 五、完整时序

### 5.1 开阀

```
1. BLE 连接（广播地址 C0:15:83:00:00:01）
2. 订阅 FF01（CCCD 2902）
3. 0x23 查询 → state 必须为 0；取 protocolType / randomNumber
4. HTTP rateOrder(deviceId, macAddress, macType, protocolType, randomNumber, xfModel=0, signature)
   → 拿 downData
5. 0x21 写 downData → payload==[0x80] 即开阀成功
```

### 5.2 关阀 + 结算

```
1. 0x22 关阀 → payload==[0x80]
2. ⚠️ 断开重连（关键！同连接内采集会被判 226）
3. 0x23 查询 → state 应为 3 或 6
4. 0x85 采集 → 42~63 字节 xfData，payload[0] 必须 0x80
5. HTTP upload(protocolType, randomNumber, xfData[小写], signature)
   → code ∈ {0, 206, 209} 为成功；拿 clData
6. base64 解码 clData → AES/ECB 解密 → 取 "-" 之后作为清账码
7. 0x86 写清账码 → payload==[0x80]
8. 0x23 复查 → state 应回到 0
```

### 5.3 ⚠️ 三个必须守住的点

1. **费率包必须来自服务端** —— 自己造会扣错钱或损坏设备
2. **randomNumber 必须用设备给的** —— 本地生成的对不上
3. **失败必须上报**（`/order/bluetooth/fail`）—— 蓝牙通道没有云端兜底，
   不报的话这一单会一直挂在预扣状态

---

## 六、APK 静态分析（易盾加固）

| 项 | 值 |
|---|---|
| 包名/版本 | com.klcxkj.zqxy / 6.5.30 (680) |
| minSdk / targetSdk | 24 / 31 |
| 加固 | 网易易盾 NIS（`libnesec.so`、`libnshelper.so`、`assets/nedig.properties`） |
| classes.dex | 仅 30 类 / 1232 条 Base64 字符串 —— 全是壳 |
| 业务代码 | 运行时解密，静态不可得 |

### 密钥（`libklcxkjencry.so` rodata @ 0x6C34F）

```
&key=sign-kailu-855c74a88b8b494187c99b08b8c9a744   ← 签名外层 key
20210118klcx@002                                    ← AES 密钥
20181201klcx@001
klcx002@20181224
06go9o&1!    @klcx    keep&1!    sign-kailu=    ECB    CFB
```

### 硬件架构

| 项 | 值 |
|---|---|
| 蓝牙模块 | **ISSC BT5050**（固件 `5050_SPP`，软件 `2030030`） |
| 架构 | BLE 转串口透传（SPP） |
| 厂商名 | `ISSC` / 型号 `BT5050` |

---

## 七、失败路径存档（供参考）

以下全部验证为**无效路径**，记录下来避免重复踩坑：

| 方法 | 规模 | 结果 |
|---|---|---|
| 帧格式矩阵穷举 | 1260 种 | 全 `01 01` |
| 单字节帧头扫描 | 256 种 | 全 `01 01` |
| 分片时序变体 | 6 种 | 每个包回一个 `01 01` |
| 握手假设 | 9 种 | 全否定 |
| ISSC 透传通道 | 4 组合 | 仅 `aca3` 订阅能收到 `01 01` |
| `ff82` 文本命令 | 65 个 | 只对 `AT\r\n` 回 `ERROR` |
| mitmproxy 抓包 | — | App 有代理检测，会弹窗并退出 |
| 透明代理（DNS 劫持） | — | 荣耀找不到 DNS 修改入口 |
| HCI 抓包 | — | 无 root，`/data/misc` 权限拒绝 |
| x86_64 模拟器 | — | 易盾 ARM 库加载失败（反模拟器） |
| arm64 模拟器 | — | 官方明确拒绝在 x86 宿主运行 |

### 代理检测机制（踩坑记录）

App 检测到 `http_proxy` → 弹窗 → **点确定后直接退出**，且结果会缓存。
彻底清理需要三步：

```bash
adb shell rm -rf /sdcard/Android/data/com.klcxkj.zqxy/cache/*
adb shell pm clear com.klcxkj.zqxy
# 然后：长按 Wi-Fi → 忘记网络 → 重连（清 WifiConfigStore 里的代理）
```

`settings delete global http_proxy` **清不掉 Wi-Fi 配置里的代理**，必须忘记网络。

---

## 八、关键参考

**决定性来源：[yehu-imei/linyu](https://github.com/yehu-imei/linyu)**（★78，Kotlin，2026-11 仍在维护）
趣智校园第三方客户端，完整实现了蓝牙水表协议。

关键文件：
- `ble/BleFrame.kt` —— 帧编解码（含"必须发 HEX 文本"的警告）
- `ble/BleController.kt` —— GATT 管理、分片写入、命令表
- `ble/DeviceQueryState.kt` —— 状态应答解析（28B / 31B+ 双布局）
- `data/BleShowerController.kt` —— 开阀/结算编排（含 226 陷阱说明）
- `data/BleSignBuilder.kt` + `utils/KlcxkjSigner.kt` —— 签名算法
- `data/MacFormat.kt` —— 两套 MAC 的换算
- `API-qzxy.md` —— 33KB 接口文档

其他参考：
- [lc655254/water-valve-ble](https://github.com/lc655254/water-valve-ble) ★7 —— 老固件 Python 参考
- [zhiquanlo/SDKQZNetworkOffline](https://github.com/zhiquanlo/SDKQZNetworkOffline) ★31 —— 官方 iOS SDK 头文件（错误码表来源）

---

## 九、文件清单

| 文件 | 说明 |
|---|---|
| **`klcxkj_ble_v2.py`** | **协议核心实现（帧编解码/状态解析/BLE 会话），带自检** |
| **`qzx_full.py`** | **完整流程：login / info / status / open / close** |
| `settle_upload.py` | 采集 + 上传 + 写回（补结算） |
| `close_settle.py` | 关阀 + 重连 + 结算完整闭环 |
| `write_back.py` | 单独 0x86 写回 |
| `settle.py` | 采集并解析消费数据（只读） |
| `debug/` | 历史探测脚本与失败记录 |

### 自检

```bash
python klcxkj_ble_v2.py --selftest
```

对照官方真机抓包逐字节验证三条帧，全部通过。

---

## 十、使用

```bash
# 1. 登录（需要短信验证码）
python qzx_full.py login

# 2. 查设备（自动用台账 MAC）
python qzx_full.py info

# 3. 查 BLE 状态
python qzx_full.py status

# 4. 开阀（真的出水）
python qzx_full.py open

# 5. 关阀 + 结算
python close_settle.py
```

---

## 十一、错误码对照

### 蓝牙帧应答错误码（官方 SDK `KRErrorCode`）

| 值 | 含义 |
|---|---|
| `0x01` | 包头错误 |
| `0x02` | 包长度错误 |
| `0x03` | 未采集消费数据 |
| `0x04` | 功能码错误 |
| `0x05` | 数据格式错误 |
| `0x06` | 校验和错误 |
| `0x07` | 结束码错误 |
| `0x08` | 来源错误 |
| `0x09` | 密钥错误 |
| `0xFF` | 未知错误 |

> 注：我们最终没有触发任何错误码 —— `01 01` 是**格式错误**（发了二进制）导致的，
> 修正为 HEX 文本后一次通过。

### 云端错误码

| 值 | 含义 |
|---|---|
| `0` | 成功 |
| `8` | 登录失效 |
| `170` | 签名错误（xfData 大小写） |
| `206` / `209` | 上传也算成功（历史遗留口径） |
| `226` | 加密校验失败（关阀后未重连就采集） |
| `519` | 找不到设备 |
| `531` | 请求过于频繁 |
