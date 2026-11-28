# 趣智校园 KLCXKJ 蓝牙水表协议还原

纯协议研究与实现记录。**不含任何绕过付费、篡改计费的代码** —— 所有扣费都由官方云端完成。

> 目标：`com.klcxkj.zqxy` 6.5.30（网易易盾加固）
> 硬件：KLCXKJ 蓝牙水表（ISSC BT5050 模块，固件 `5050_SPP`）
> 状态：协议全链路实测通过

---

## 这套协议的关键（也是最容易踩的坑）

如果你也在这条路上卡住，先看这四条 —— **任意一条搞错，设备都只会静默不理你**：

| # | 项目 | 错误做法 | 正确做法 |
|---|---|---|---|
| 1 | **线上帧格式** | 发原始二进制 `60 00 04 80…` | **发 HEX 文本** `#60000480230000A316\n` |
| 2 | **通知通道** | 订阅 `FF03` | **订阅 `FF01`** |
| 3 | **设备查询端点** | `/device/list/mac` | **`/device/info/mac`** |
| 4 | **查询用 MAC** | 蓝牙广播地址 `C0:15:83:xx` | **台账 MAC `00:15:83:xx`**（首字节 `& 0x3F`） |

第 1 条最致命：官方实现的原话是「**直接把二进制帧写进去，设备不会报错，只会静默不理你**」。
我在这条上浪费了上千次尝试（1260 种帧结构 + 256 种帧头 + 9 种握手，全部返回 `01 01`）。

---

---

## ⚙️ 首次使用：先配置设备 MAC

所有脚本默认读环境变量 **`KLCXKJ_DEVICE_MAC`**，没设就用占位符 `C0:15:83:00:00:01`。

```bash
# Linux / macOS
export KLCXKJ_DEVICE_MAC="C0:15:83:AA:BB:CC"

# Windows PowerShell
$env:KLCXKJ_DEVICE_MAC = "C0:15:83:AA:BB:CC"
```

**怎么找到你的 MAC**：打开官方 App → 公寓洗澡 → 更换设备 → 搜索设备，列表里会显示 `MAC: C0:15:83:xx:xx:xx`。

> ⚠️ 这里填的是**蓝牙广播地址**（`C0:` 开头）。
> 查云端接口要用的**台账 MAC**（`00:` 开头）脚本会自动换算，不用手填。

## 快速开始

```bash
pip install -r requirements.txt

# 1. 登录（需要短信验证码）
python qzx_full.py login

# 2. 查设备（自动用台账 MAC 换算）
python qzx_full.py info

# 3. 查 BLE 状态
python qzx_full.py status

# 4. 开阀（真的出水，会走官方扣费）
python qzx_full.py open

# 5. 关阀 + 结算 + 清账
python close_settle.py

# 可选：只看消费数据，不上传（安全，不产生订单）
python settle.py
```

自检（对照官方真机抓包，不需要设备）：

```bash
python klcxkj_ble_v2.py --selftest
```

---

## 协议速览

### 帧结构

```
下标:  0     1     2       3     4     5      6 … 6+n-1   6+n    7+n
      0x60  0x00  n+3    0x80   cmd  0x00   data […]    crc    0x16

crc  = (sum(data) + 0x80 + cmd) % 256
总长 = n + 8
线上 = b'#' + frame.hex().upper() + b'\n'
```

### 命令

| cmd | 用途 | data | 成功标志 |
|---|---|---|---|
| `0x23` | 查询状态 | `[00]` | `payload[0] == 0x80` |
| `0x21` | **下发费率（开阀）** | downData | `payload == [0x80]` |
| `0x22` | 关阀 | `[00]` | `payload == [0x80]` |
| `0x85` | 采集消费数据 | `[00]` | `payload[0] == 0x80` |
| `0x86` | 写回清账 | 清账码 | `payload == [0x80]` |

### 写入方式

- 分片 **20 字节**（BLE MTU 23 - 3）
- **write-with-response**，每片等回执
- 片间隔 **20ms**
- 接收端**按 `0x0A` 切帧**（一帧可能分多次通知到达）

### `state` 状态机

| 值 | 含义 |
|---|---|
| 0 | 空闲，可开阀 |
| 1 | 使用中 |
| 3 | 消费已结束、数据待采集 |
| 6 | 有遗留未结算记录 |

非 0 状态都**必须先结算**（`0x85` → 上传 → `0x86`）才能再开阀。

### 完整时序

```
【开阀】
连接 → 订阅 FF01 → 0x23 查询(state 必须 0)
    → HTTP rateOrder 拿 downData
    → 0x21 写 downData（出水）

【结算】
0x22 关阀 → ⚠️ 断开重连 → 0x23 查询
    → 0x85 采集 → HTTP 上传 → 拿 clData
    → base64 解码 + AES/ECB 解密 → 取 "-" 后的清账码
    → 0x86 写回 → 0x23 复查(state 应回 0)
```

⚠️ **关阀后必须断开重连再采集** —— 同一连接里立刻采集会被云端判 `226 加密校验失败`。

---

## 云端接口

| 用途 | 方法 | 路径 |
|---|---|---|
| 发短信 | GET | `/user/verification/code/get`（参数名是 `typeId`） |
| 登录 | POST | `/user/registerAndLogin`（`type=5`，`phoneSystem=ios`） |
| 查设备 | GET | `/device/info/mac`（`macAddress` 用台账格式） |
| 下发费率 | POST | `/order/ali/downRate/bluetooth/rateOrder` |
| 上传结算 | POST | `/order/upload/bluetooth/data` |

### 签名

```python
signature = md5( md5(raw + "&key=" + loginCode) + "&key=" + SIGN_KEY )
SIGN_KEY  = "sign-kailu-855c74a88b8b494187c99b08b8c9a744"
```

`raw` = 参与签名的字段按 **key 字典序升序** 拼成 `key1value1key2value2…`

| 接口 | 参与字段 |
|---|---|
| rateOrder | `deviceId` `randomNumber` `telephone` `xfModel` |
| upload | `loginCode` `telephone` `xfData` |

⚠️ `randomNumber` 与 `xfData` 必须**小写**，且上传字段也用**小写**（大写会被判 `170 签名错误`）。

### clData 解密

```python
raw   = base64.b64decode(clData)              # Base64，不是 hex
plain = AES_ECB_PKCS5(key=b"20210118klcx@002").decrypt(raw)
# plain 形如 "1790000000000-2611280841540000017d000000010000271000000001"
清账码 = plain.split("-")[1]
```

---

## 数据布局

### `0x23` 状态应答（本项目设备 48 字节）

| 偏移 | 长度 | 含义 |
|---|---|---|
| 0 | 1 | `0x80` 成功 |
| 3..4 | 2 | projectId |
| 13..18 | 6 | 台账 MAC |
| 19 | 1 | protocolType（默认 `0x10`） |
| 24..27 | 4 | randomNumber |
| 28 | 1 | **state** |
| 29 | 1 | devType |
| 30 | 1 | a1 |

**另有 28 字节短布局**：randomNumber 在 `p[21..22]`、state 在 `p[19]`、无 protocolType。

### `0x85` 消费数据（42 字节基础段）

| 偏移 | 长度 | 含义 |
|---|---|---|
| 0 | 1 | `0x80` 成功 |
| 1..6 | 6 | 时间 BCD `YYMMDDhhmmss` |
| 7..10 | 4 | projectId |
| 11..14 | 4 | deviceId |
| 15..18 | 4 | accountId |
| 19 | 1 | accountType（2=普通用户） |
| 20..23 | 4 | useCount |
| 24..27 | 4 | **prepay 预扣**（厘） |
| 28..31 | 4 | **rate1 实扣**（厘） |
| 32..35 | 4 | 单价（厘） |
| 36..41 | 6 | MAC |

**单位：1000 厘 = 1 元**

扩展记录 63 字节，追加 pluseNum / flowRate / useTime / pauseCnt / totalCapacity / waterTemp。

---

## 文件

| 文件 | 说明 |
|---|---|
| `klcxkj_ble_v2.py` | 协议核心：帧编解码、状态解析、BLE 会话（带 `--selftest`） |
| `qzx_full.py` | 完整流程：`login` / `info` / `status` / `open` / `close` |
| `settle_upload.py` | 采集 + 上传 + 写回的补结算脚本 |
| `close_settle.py` | 关阀 + 重连 + 结算完整闭环 |
| `settle.py` | 只读：采集并解析消费数据（不上传，安全） |
| `PROTOCOL.md` | 完整技术报告（含失败路径存档） |
| `requirements.txt` | 依赖清单 |
| `LICENSE` | MIT |

---

## 说明

- 所有消费扣费均由**官方云端**计算与执行，本项目只负责按协议收发数据。
- 费率包 `downData` **必须来自服务端**，不能自行构造 —— 写错会扣错钱或损坏设备。
- 仅用于协议研究与学习。设备、账号、学校信息均已脱敏。

## 参考

- [yehu-imei/linyu](https://github.com/yehu-imei/linyu) —— 趣智校园第三方客户端，本项目的主要依据
- [lc655254/water-valve-ble](https://github.com/lc655254/water-valve-ble) —— 老固件 Python 参考
- [zhiquanlo/SDKQZNetworkOffline](https://github.com/zhiquanlo/SDKQZNetworkOffline) —— 官方 iOS SDK 头文件（错误码表来源）

## License

MIT
