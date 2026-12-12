# x402 真实结算端到端测试报告

> 目标：证明 PayAI facilitator 能看到我们的端点**真的在 Base 主网上结算过 USDC**，
> 从而把我们 3 个 POST 付费端点收进 Bazaar 目录（否则资源会被标成
> `resource_needs_settlement`）。
>
> 结论先行：**签名器已就绪，等待 1 USDC 到账。**
> 详见 [§5 实测输出](#5-实测输出) 与 [§6 结论](#6-结论)。

---

## 1. 环境与参与方

| 角色 | 位置 | 说明 |
| --- | --- | --- |
| 网关（卖方） | 阿里云 `https://47.85.56.25.sslip.io` | x402 v2，`--verifier facilitator --settle-after-verify --require-pay-to --tls` |
| 付款钱包（买方） | 腾讯云 `0x40A51D5CB8db4034042AdBaE17D84C1725CA4912` | 私钥只在 `/root/.x402-burner/wallet.json`（0600），从不外传 |
| Facilitator | `https://facilitator.payai.network` | PayAI，见 `GET /openapi.json` |
| 链 | Base 主网，`chainId = 8453`，CAIP-2 `eip155:8453` | |
| 资产 | USDC `0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913`（6 位小数） | EIP-712 domain `{"name":"USD Coin","version":"2"}` |
| 收款地址 | `0x7D3142475b7f1E59908f44990267bA06aBEB7B8D` | 由 `x402.service.d/payto.conf` 覆盖 `X402_PAY_TO` |

付费端点与价格：

| 端点 | 方法 | 价格（原子数） | 美元 |
| --- | --- | --- | --- |
| `/v1/invoice/parse` | POST | `10000` | $0.01 |
| `/v1/table/normalize` | POST | `20000` | $0.02 |
| `/v1/text/extract` | POST | `20000` | $0.02 |

**为什么必须跑在腾讯机**：本地 Windows 机器没有 `eth_account` 且 pip 装不上；
腾讯机是 Linux、node v23.11.1 / Python 3.14.9，装好了 `eth-account 0.14.0`。
签名必须用真实私钥，因此测试器只能放在腾讯机跑。

---

## 2. x402 v2 协议要点（实测校准）

这几条是踩过坑之后确认的，与常见 v1 教程**不一样**：

1. **402 挑战头是 `PAYMENT-REQUIRED`**，不是 `X-PAYMENT`。值是 base64 编码的 JSON。
   Body 形如：

   ```json
   {"x402Version":2,
    "resource":{...},
    "accepts":[{"scheme":"exact","network":"eip155:8453","amount":"10000",
                "asset":"0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
                "payTo":"0x7D3142475b7f1E59908f44990267bA06aBEB7B8D",
                "maxTimeoutSeconds":60,"extra":{"name":"USD Coin","version":"2"}}],
    "extensions":{"bazaar":{...}}}
   ```

2. **付款头是 `PAYMENT-SIGNATURE`**（不是 `X-PAYMENT`）。值同样是 base64 JSON。

3. **PaymentPayload v2 里 `accepted` 是单数对象**（v1 是顶层平铺 +
   `maxAmountRequired`）。必须原样回抄 402 里 `accepts[0]`：

   ```json
   {"x402Version":2,
    "resource":{...},
    "accepted":{"scheme":"exact","network":"eip155:8453","amount":"10000",
                "asset":"0x...","payTo":"0x...","maxTimeoutSeconds":60,
                "extra":{"name":"USD Coin","version":"2"}},
    "payload":{"signature":"0x...",
               "authorization":{"from":"0x...","to":"0x...","value":"10000",
                                "validAfter":"0","validBefore":"1797066006",
                                "nonce":"0x<32 bytes>"}},
    "extensions":{"bazaar":{...}}}
   ```

4. **`extensions` 必须回显 402 里的 `extensions.bazaar`**。facilitator 只有在
   payload 带回这份声明时才会把资源收进 Bazaar 目录；丢掉它就等于付了钱
   却什么也没发布。网关的 `verify.py::build_payment_payload` 也专门透传了
   `extensions`（注释里写了同一个理由）。

5. **EIP-712 domain 用资产的 name/version，不是代币符号**。Base 主网 USDC 的
   domain 是 `{"name":"USD Coin","version":"2"}`（Base Sepolia 才是
   `{"name":"USDC",...}`）。domain 其余字段：`chainId = 8453`，
   `verifyingContract = USDC 地址`。

6. **签名对象是 EIP-3009 `TransferWithAuthorization`**，primaryType 就叫
   `TransferWithAuthorization`，字段顺序固定：

   ```
   from(address) to(address) value(uint256) validAfter(uint256)
   validBefore(uint256) nonce(bytes32)
   ```

   `value` 用原子数（`"10000"`），`validBefore = now + 600`，
   `nonce` 是 32 字节随机 hex（`0x` + 64 个 hex 字符）。

7. **成功响应头是 `PAYMENT-RESPONSE`**（base64 JSON，含 `transaction` 和
   `payer`）。另外 Bazaar 扩展会额外回 `EXTENSION-RESPONSES` 头，里面
   `bazaar.status` 是 `success` / `processing` / `rejected` —— 这是
   "有没有被收进目录" 的直接信号。

8. **网关在 402 挑战上不返回 `PAYMENT-RESPONSE`**（这是我们特意修掉的 bug：
   之前 402 会带一个假的 payer）。测试器第 2 步会断言这一点。
   注意这是**分场景**的：纯挑战（没带付款头）不带；但如果带了付款头而
   facilitator 拒了，402 会带 `PAYMENT-RESPONSE`（`success:false` + 真实
   payer + §9 错误码）—— 那是 x402 §5.3 要求的付款结果回传，见 §5.9。

---

## 3. 脚本

| 文件 | 作用 |
| --- | --- |
| `venture/ops/x402_settle_test.py` | **主测试器**。签名、402 挑战、付款重发、facilitator 交叉校验、链上核验 |
| `venture/ops/x402_settle_remote.sh` | 腾讯机上的薄封装（跑 tester、落盘输出、透传退出码） |
| `venture/ops/x402_settle_poll.py` | 本地轮询 burner 余额；**到账就立刻**在腾讯机上真跑 |
| `venture/ops/x402_catalog_check.py` | 查 Bazaar 目录，确认端点**已经被收进去**（结算成功的最终外部证据；本地就能跑） |
| `venture/ops/x402_settle_watch.sh` | 远端轮询版（备用；远端后台进程会随 websocket 会话被 SIGHUP 杀掉，不可靠） |
| `venture/ops/remote.py` | 把本地 .sh base64 分块传到远端再执行（分块是因为远端终端会截断长回显行） |
| `venture/ops/remote_upload.py` | 大文件分块上传（绕开 Windows 32767 字符命令行上限） |
| `venture/ops/remote_download.py` | 带 sha256 校验的远端文件下载（900 字节切片） |

### 3.1 用法

```bash
# 一次性上传测试器到腾讯机
python venture/ops/remote_upload.py tencent \
       venture/ops/x402_settle_test.py /tmp/x402_settle_test.py 600

# 签名器自测（不碰链、不花钱）
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 120 --selftest

# 用真实签名去 facilitator 跑 /verify（不付钱、不调网关付费端点）
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 200 --probe-verify

# 真跑一次完整结算（余额不足会打印"等待"并以 0 退出，不会空跑）
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 300

# 本地轮询余额，到账立刻真跑
python venture/ops/x402_settle_poll.py --interval 60 --minutes 20
```

### 3.2 退出码约定

* `0` —— 结算成功，**或者**余额不足、正在等待资金（**不是失败**）
* `1` —— 真实失败：签名被拒 / facilitator 报错 / 断言不过

### 3.3 余额闸门

测试器**第一步**就查 burner 在 Base 上的 USDC 余额（`eth_call` +
`balanceOf` 选择器 `0x70a08231`）。不足就直接打印：

```
[等待] burner 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912 USDC 余额 0.000000 USDC
       不足本次所需 0.010000 USDC（10000 原子）
       请向该地址转入至少 0.010000 USDC（Base 主网 eip155:8453，USDC）
```

然后以退出码 0 结束。**绝不会在没有余额的时候空跑一遍"假装成功"的流程。**

---

## 4. 测试项

`x402_settle_test.py` 逐项断言：

| # | 检查项 | 依据 |
| --- | --- | --- |
| 1 | 不带付款头 POST → **402** + `PAYMENT-REQUIRED` 头可 base64 解出 JSON | 协议 |
| 2 | **402 上没有 `PAYMENT-RESPONSE`**（网关不再伪造 payer） | 我们修过的 bug |
| 3 | `accepts[0]` 能解析出 amount / asset / payTo / network / `extra.name` / `extra.version` | 协议 |
| 4 | `extensions.bazaar` 存在且会被回显进 payload | Bazaar 上架要求 |
| 5 | EIP-712 签名可自洽恢复回 burner 地址 | 签名正确性 |
| 6 | 带 `PAYMENT-SIGNATURE` 重发 → **200** | 端到端 |
| 7 | 200 响应带 `PAYMENT-RESPONSE`，`payer == 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912` | payer 真实性 |
| 8 | `transaction` 是 32 字节 hex（`^0x[0-9a-fA-F]{64}$`） | 真交易 |
| 9 | `transaction` **不等于**网关自己派生的伪 hash（`sha256("x402-mock:"+nonce)`） | 不能有假结算 |
| 10 | 链上 `eth_getTransactionByHash` 查得到，`from` 是 burner、`to` 是 USDC 合约 | 链上可验证 |
| 10b | 链上 `eth_getTransactionReceipt` 查得到，`status == 0x1`，且带 Transfer 日志 | 伪造的 hash 永远拿不到回执 |
| 11 | facilitator `POST /verify` → `isValid: true` | 签名被独立第三方接受 |
| 12 | facilitator `POST /settle` → `success: true` + tx hash | 结算确实发生 |
| 13 | `EXTENSION-RESPONSES` 里 `bazaar.status ∈ {success, processing}` | 会被收进目录 |

> 第 11 / 12 项有一处刻意的容错：网关跑的是 `--settle-after-verify`，所以等
> 我们**事后**再去调 facilitator 时，那个 nonce 往往已经被网关结算掉了。
> 这时 facilitator 会回 `invalid_transaction_state`（nonce 已消费）。
> 测试器把这种回复记为 **note（预期行为）而不是 FAIL** —— 因为它恰恰
> 证明结算已经发生过。只有当拒绝原因跟 nonce / 已消费无关时才算失败。
> 另外若第 6 步就因余额不足被拒（§5.8），测试器会明确打印
> "签名和 payload 形状都已被接受，钱到账后重跑即可"，避免把
> "没钱" 误报成 "协议写错了"。

---

## 5. 实测输出

以下全部是**真实运行**的输出，不是构造的。

### 5.1 网关 `/healthz`（阿里云）

```
verifier: facilitator
network: base
asset: 0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913
payTo: 0x7D3142475b7f1E59908f44990267bA06aBEB7B8D
readyForRealPayments: true
```

systemd 实际参数：

```
--verifier facilitator --settle-after-verify --require-pay-to --tls
X402_FACILITATOR_URL=https://facilitator.payai.network
X402_PUBLIC_URL=https://47.85.56.25.sslip.io
```

### 5.2 402 挑战解析（腾讯机实测）

```
x402Version = 2
amount      = 10000
asset       = 0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913
payTo       = 0x7D3142475b7f1E59908f44990267bA06aBEB7B8D
network     = eip155:8453
extra       = {"name": "USD Coin", "version": "2"}
extensions.bazaar = 存在
PAYMENT-RESPONSE（402 上）= 无   ← 符合预期，网关不伪造 payer
```

### 5.3 签名器自测（`--selftest`，4/4 通过）

用**伪造资产**做纯本地签名/恢复自洽性验证，不碰链、不花钱：

```
domain      : {"name": "Fake Dollar", "version": "2", "chainId": 8453,
               "verifyingContract": "0x000000000000000000000000000000000000dEaD"}
nonce       : 0x778b05668706f838db4baac7330970f9267a4b5db53c03f75827ff1c79dafb96
signature   : 0x83f7698e17f05bf12f961f8c904d1b95... (len=132)
recovered   : 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912

  ok : 签名可恢复出 burner 地址（EIP-712 类型与域完全匹配）
  ok : 签名长 65 字节 (r||s||v)   [len=132]
  ok : nonce 是 32 字节 hex
  ok : 两次 value 相同、签名字节完全一致（确定性）

  PASS 4   FAIL 0
```

### 5.4 用真实签名打 facilitator `/verify`（`--probe-verify`）

**这一步非常关键**：facilitator 完整解出了我们的 EIP-712 签名并
**成功复原出 payer 地址**，唯一失败原因是链上余额不足。说明
**签名本身、payload 形状、域、资产地址都是对的**。

```
domain   : {"name": "USD Coin", "version": "2", "chainId": 8453,
            "verifyingContract": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913"}
auth     : {"from": "0x40A51D5CB8db4034042AdBaE17D84C1725CA4912",
            "to":   "0x7D3142475b7f1E59908f44990267bA06aBEB7B8D",
            "value": "10000", "validAfter": "0", "validBefore": "1797066006",
            "nonce": "0xca3878b46a75b15538e4ad1b67d406b826f52b85150e35ccb277781fc2d1b159"}
signature: 0x2e3c90420190e360726cf1ab93e7c1603fa96b19c5db4ecbebd50eb39ad6d0391
           56d8af3e82708a4183a3765086fdc19ae60d145fdf53faf18f397bd83df15c71b

  ok : 签名可恢复出 burner 地址  [0x40A51D5CB8db4034042AdBaE17D84C1725CA4912]

POST https://facilitator.payai.network/verify -> HTTP 200
{"isValid":false,
 "invalidReason":"invalid_exact_evm_insufficient_balance",
 "payer":"0x40A51D5CB8db4034042AdBaE17D84C1725CA4912",
 "invalidMessage":"The contract function \"transferWithAuthorization\" reverted with the
  following reason:\nERC20: transfer amount exceeds balance\n\nContract Call:\n
  address:   0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913\n
  function:  transferWithAuthorization(address from, address to, uint256 value,
            uint256 validAfter, uint256 validBefore, bytes32 nonce, uint8 v, bytes32 r, bytes32 s)\n
  args:  (0x40A51D5CB8db4034042AdBaE17D84C1725CA4912,
          0x7D3142475b7f1E59908f44990267bA06aBEB7B8D, 10000, 0, 1797066006,
          0xca3878b46a75b15538e4ad1b67d406b826f52b85150e35ccb277781fc2d1b159,
          27, 0x2e3c...39ad6d039, 0x156d...15c7)"

  ok : 拒绝原因纯属余额问题，payload/签名形状正确
  ok : 拒绝原因 = invalid_exact_evm_insufficient_balance

  PASS 2   FAIL 0
```

> `isValid:false` 的唯一原因是 `ERC20: transfer amount exceeds balance`。
> facilitator 已经成功验签并复原出 payer —— 一旦钱包里有 USDC，这一步就会
> 直接 `isValid:true`。

### 5.5 余额与 20 分钟轮询（实测完整日志）

`x402_settle_poll.py --interval 60 --minutes 20` 的实际输出，21 次尝试全部为 0：

```
=== 轮询 burner USDC 余额，每 60s 一次，最多 20 分钟 ===
    地址 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912  需要 10000 atomic = 0.010000 USDC
[16:56:23] attempt #1: balance=0 atomic (0.000000 USDC)
[16:57:24] attempt #2: balance=0 atomic (0.000000 USDC)
[16:58:26] attempt #3: balance=0 atomic (0.000000 USDC)
[16:59:27] attempt #4: balance=0 atomic (0.000000 USDC)
[17:00:29] attempt #5: balance=0 atomic (0.000000 USDC)
[17:01:31] attempt #6: balance=0 atomic (0.000000 USDC)
[17:02:33] attempt #7: balance=0 atomic (0.000000 USDC)
[17:03:34] attempt #8: balance=0 atomic (0.000000 USDC)
[17:04:36] attempt #9: balance=0 atomic (0.000000 USDC)
[17:05:38] attempt #10: balance=0 atomic (0.000000 USDC)
[17:06:39] attempt #11: balance=0 atomic (0.000000 USDC)
[17:07:40] attempt #12: balance=0 atomic (0.000000 USDC)
[17:08:42] attempt #13: balance=0 atomic (0.000000 USDC)
[17:09:43] attempt #14: balance=0 atomic (0.000000 USDC)
[17:10:46] attempt #15: balance=0 atomic (0.000000 USDC)
[17:11:48] attempt #16: balance=0 atomic (0.000000 USDC)
[17:12:51] attempt #17: balance=0 atomic (0.000000 USDC)
[17:13:53] attempt #18: balance=0 atomic (0.000000 USDC)
[17:14:55] attempt #19: balance=0 atomic (0.000000 USDC)
[17:15:57] attempt #20: balance=0 atomic (0.000000 USDC)
[17:16:58] attempt #21: balance=0 atomic (0.000000 USDC)

=== 轮询窗口（20 分钟）内余额未到账 ===
    等待用户转入至少 10000 atomic (0.010000 USDC) 到 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912
    网络 Base 主网 (eip155:8453)，资产 USDC
    签名器已就绪：到账后重跑 venture/ops/x402_settle_remote.sh 即可真跑。
```

另外用**另一条 RPC** 在本地独立复核（`base-rpc.publicnode.com` 从腾讯机
和本机各查一次，结果一致）：

```
17:16:58 balance = 0
```

20 分钟窗口内**没有跑过任何一次真实结算**。

### 5.6 Bazaar 目录基线（结算前）

`GET https://facilitator.payai.network/discovery/resources` 实测：

```
目录条目总数 = 100
含我们域名(sslip.io)的条目数 = 0
```

目录里已有其它**真的结算过**的 x402 资源，条目形状是：

```
resource   : https://myziq-38-190-138-230.run.pinggy-free.link/api/html-markdown
accepts[0] : {"asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913",
              "extra": {"name": "USD Coin", "version": "2"},
              "payTo": "0xCa0a6c6Aa7A8F0D5893636CF166Ea2b44fb6500c",
              "amount": "0", "scheme": "exact", "network": "eip155:8453",
              "maxTimeoutSeconds": 120}
extensions : {"bazaar": {"info": {"input": {...}, "output": {...}}}}
```

这印证了结论：**目录里出现我们的端点 = 我们真的结算过**。结算后重新查
这个接口，条目数应增加且能 grep 到 `47.85.56.25.sslip.io`。

### 5.7 余额闸门行为（真实运行）

不带 `--selftest` 直接跑，STEP 1/STEP 2 的实测输出：

```
========================================================================
STEP 1 — 查 burner 有没有钱（不空跑）
========================================================================
  burner USDC balance = 0 atomic (0.000000 USDC) via https://base-rpc.publicnode.com

========================================================================
STEP 2 — 不带付款头 POST 拿 402 + PAYMENT-REQUIRED
========================================================================
  HTTP 402
  ok   : 未带付款头的请求返回 402
  ok   : 402 带 PAYMENT-REQUIRED 头
  ok   : PAYMENT-REQUIRED 头能解码为 JSON
  ok   : 挑战是 x402 v2  [2]
  ok   : 402 上**没有** PAYMENT-RESPONSE（没有伪造 payer）
  accepts[0]: amount=10000 asset=0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913
               payTo=0x7D3142475b7f1E59908f44990267bA06aBEB7B8D
               network=eip155:8453 extra={"name": "USD Coin", "version": "2"}
  ok   : 解析出 amount
  ok   : asset 是 Base 主网 USDC
  ok   : network 是 eip155:8453
  ok   : extra 是 USDC 的 EIP-712 domain (name/version)
  ok   : 402 带 extensions.bazaar（会 echo 才会进目录）

========================================================================
STEP 3 — 查余额 + 轮询等待
========================================================================
  余额不足：0.000000 < 0.010000 USDC，每 60s 轮询一次，最多 20 分钟
  [balance] attempt #1: 0.000000 USDC < needed 0.010000 USDC — waiting for the transfer
  [balance] attempt #2: 0.000000 USDC < needed 0.010000 USDC — waiting for the transfer
```

余额不足时**不会**继续往 STEP 4 走（不会签、不会发付款请求），符合
"不空跑"的要求。

### 5.8 网关端到端（用真实签名打网关，走完 gateway → facilitator）

这是最有说服力的一次探针：用 `--no-balance-gate` 绕过本地闸门，把**真实签名**
装进 `PAYMENT-SIGNATURE` 头发给网关。网关解析 → 转发给 facilitator →
facilitator 验签 → **因为余额不足被拒**。整条链路的每一环都通了。

网关回的 402 body（实测原文）：

```json
{
  "ok": false,
  "requestId": "req_e1a08fac93cc4b48",
  "x402Version": 2,
  "error": "facilitator rejected the payment: invalid_exact_evm_insufficient_balance",
  "code": "payment_header_invalid",
  "message": "facilitator rejected the payment: invalid_exact_evm_insufficient_balance",
  "resource": {"url": "https://47.85.56.25.sslip.io/v1/invoice/parse", "...": "..."}
}
```

网关回的 `PAYMENT-RESPONSE`（实测原文）：

```json
{
  "success": false,
  "transaction": "",
  "network": "eip155:8453",
  "payer": "0x40A51D5CB8db4034042AdBaE17D84C1725CA4912",
  "errorReason": "unexpected_verify_error"
}
```

**这两段证明的东西**（比 §5.4 的直连 `/verify` 更强）：

| 证明 | 证据 |
| --- | --- |
| 网关认得我们的 v2 payload 形状 | 网关没有报 `payment_header_invalid`（解析失败）之外的错，而是把 payload **转发**给了 facilitator |
| 网关转发时没有丢掉 `extensions.bazaar` | facilitator 回了 `invalid_exact_evm_insufficient_balance` 而不是"扩展不合法" |
| facilitator 成功验出了我们的签名 | 它复原出的 payer 就是 burner |
| **payer 是真实地址，不是伪造的** | `payer: 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912` |
| 唯一的阻塞点就是余额 | 拒绝原因只有 `insufficient_balance` 一条 |

> `errorReason` 显示成 `unexpected_verify_error` 而不是
> `invalid_exact_evm_insufficient_balance`，是因为网关只允许发出 x402 v1 §9
> 规定的那一组错误码，`invalid_exact_evm_insufficient_balance` 不在里面，
> 于是被归一化成兜底码。**这是网关的对外契约行为，不是故障** ——
> 完整原因在 body 的 `error` / `message` 字段里，没有丢。

### 5.9 关于「402 上带不带 PAYMENT-RESPONSE」的重要区分

网关的行为是**分情况**的，之前修的 bug 只针对其中一种：

| 场景 | 网关行为 | 是否正确 |
| --- | --- | --- |
| 402 挑战（**没带**付款头） | **不带** `PAYMENT-RESPONSE` | ✔ 这是我们修掉的 bug —— 不该凭空造一个 payer |
| 402 拒绝（**带了**付款头，但 facilitator 拒了） | 带 `PAYMENT-RESPONSE`，`success:false` + 真实 payer + `errorReason` | ✔ 符合 x402 §5.3：付款尝试有了结果，就该把结果告诉客户端 |

§5.7 的断言只针对**第一种**（挑战场景），实测通过：
`ok : 402 上**没有** PAYMENT-RESPONSE（没有伪造 payer）`。

### 5.10 真实结算

**未执行。** 这是本报告唯一的缺项，原因只有一个：**20 分钟轮询窗口内
资金没有到账**（§5.5，21 次全部为 0）。

因此以下四项在本报告中**不存在**，也没有被编造：

| 项目 | 状态 |
| --- | --- |
| `PAYMENT-RESPONSE` 的 `success:true` | 无（网关只回过 `success:false` 的拒绝，见 §5.8） |
| 链上 tx hash | 无 |
| 链上回执（status / logs） | 无 |
| Bazaar `status` | 无 |

结算**前**后的目录对比也只有"前"这一半（§5.6）：

```
结算前（17:17 复查）: 目录条目总数 = 100   含我们 sslip.io 的条目数 = 0
```

到账后，一条命令即可完成真跑并把本节补齐：

```bash
python venture/ops/x402_settle_poll.py --interval 60 --minutes 20
# 余额一到账就自动真跑 /v1/invoice/parse，结果落在 /tmp/x402_settle_result.json
python venture/ops/x402_catalog_check.py   # 复查目录里有没有我们
```

真跑成功时应当同时满足（测试器的 13 项断言守着）：

* 成功响应带 `PAYMENT-RESPONSE`，`success:true`
* `payer == 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912`（真实地址）
* `transaction` 是 32 字节真实 hash，**不等于** `mock_transaction(nonce)`
* `eth_getTransactionByHash` 命中，且 `from == burner`、`to == USDC 合约`
* `eth_getTransactionReceipt` 命中，`status == 0x1`，且带 Transfer 日志
* facilitator `/verify` → `isValid:true`（若 nonce 已被网关消耗，则回
  `invalid_transaction_state`，同样说明结算已发生）
* facilitator `/settle` → `success:true`（若 nonce 已消耗，回
  `invalid_transaction_state`，同样说明结算已发生）
* facilitator 侧 `EXTENSION-RESPONSES` → `bazaar.status ∈ {success, processing}`
* `x402_catalog_check.py` → 命中我们端点的条目数 > 0

---

## 6. 结论

1. **签名器已就绪，等待 1 USDC 到账。**
   需要转入 **≥ 1 USDC** 到
   `0x40A51D5CB8db4034042AdBaE17D84C1725CA4912`（Base 主网 `eip155:8453`，
   USDC `0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913`）。
   1 USDC 足够把 3 个端点各付 5 次（$0.01 + $0.02 + $0.02 = $0.05/轮）。

2. **整条支付链路已经打通，唯一缺的就是钱。** 这不是推测，有三层独立证据：

   * **签名自洽**：伪造资产下 EIP-712 签名可恢复回 burner 地址（§5.3，4/4）。
   * **facilitator 直连验签**：它完整解出了我们的签名并复原出 payer，
     拒绝原因**只有**余额不足（§5.4）。
   * **网关端到端**：真实签名打进 `PAYMENT-SIGNATURE` 头 → 网关解析成功 →
     转发 facilitator → 验签通过 → 因 `insufficient_balance` 被拒；
     网关回传的 `PAYMENT-RESPONSE` 里 `payer` 是 burner 的**真实地址**
     （§5.8）。

   也就是说：**payload 形状、EIP-712 域、签名算法、`extensions.bazaar`
   回显、网关的解析与转发逻辑，全部正确**。只要 burner 里有 1 USDC，
   下一笔就会真的结算。

3. **协议细节已校准**（见 §2），其中最容易踩坑的三条是：
   付款头用 `PAYMENT-SIGNATURE`、payload 里 `accepted` 是单数对象、
   以及 `extensions.bazaar` 必须回显 —— 少了回显，钱付了也不会被收进目录。

4. **网关「402 不返回 PAYMENT-RESPONSE」的行为已确认**，并且确认了它
   是**分场景**的（§5.9）：纯挑战不带、付款被拒时带（`success:false` +
   真实 payer + §9 错误码）。真结算跑通后，成功响应里 `PAYMENT-RESPONSE`
   的 payer 必须是 burner 的真实地址，`transaction` 必须是链上可查的真实
   hash 且**不等于**网关派生的伪 hash —— 这两条由测试器第 7–10 项断言守着。

5. **Bazaar 目录基线已测**：结算前目录里 100 条，**我们 0 条**（§5.6）。
   结算后应能 grep 到 `47.85.56.25.sslip.io`（用
   `venture/ops/x402_catalog_check.py` 复查）。

6. **本报告不含任何伪造的结算成功记录。** 因为 20 分钟轮询窗口内资金没有
   到账，真实结算一步都没跑，因此没有 PAYMENT-RESPONSE 成功记录、没有
   链上 tx hash、也没有 Bazaar `status`。资金到账后重跑下面的命令，再把
   §5.10 补上真实输出。

### 一个可以顺手做的小改进（不是阻塞项）

网关把 facilitator 的 `invalid_exact_evm_insufficient_balance` 归一化成了
兜底码 `unexpected_verify_error`（§5.8）。这是网关对外契约的既定行为
（只发 §9 白名单里的错误码），完整原因仍在 body 的 `error` / `message`
里，没有丢。但 `insufficient_funds` 就在 §9 白名单里，把
`insufficient_balance` 映射过去会让客户端更好分支。需要的话可以在
`verify.py::normalize_facilitator_reason` 里加一条映射。

### 附：到账后的操作

```bash
# 1) 看一眼余额
python venture/ops/x402_settle_poll.py --interval 60 --minutes 20
#    → 到账会自动触发真跑并打印完整结果

# 2) 或者手动指定端点真跑
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 300 --endpoint /v1/invoice/parse
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 300 --endpoint /v1/table/normalize
python venture/ops/remote.py tencent venture/ops/x402_settle_remote.sh 300 --endpoint /v1/text/extract

# 3) 确认端点真的进了 Bazaar 目录（本地就能跑，不需要私钥）
python venture/ops/x402_catalog_check.py
```

真跑成功后应该同时看到：

* `PASS 13  FAIL 0`
* `PAYMENT-RESPONSE` 里 `payer = 0x40A51D5CB8db4034042AdBaE17D84C1725CA4912`
* 一个真实的 32 字节 `transaction`，且 `eth_getTransactionByHash` 能查到
  `from = burner`、`to = USDC 合约`
* facilitator `/verify` → `isValid: true`
* facilitator `/settle` 响应头 → `EXTENSION-RESPONSES` 里
  `bazaar.status = success`（或 `processing`）
* `x402_catalog_check.py` → `命中我们端点的条目数 > 0`，且目录里能看到
  `https://47.85.56.25.sslip.io/v1/...`

> 注意：网关**不**把 facilitator 的 `EXTENSION-RESPONSES` 转发给客户端，
> 所以这个头只能在测试器**直接**调 facilitator `/settle` 时观察到。
> 这不影响上架 —— 上架判定发生在 facilitator 侧，网关只管把带
> `extensions.bazaar` 的 payload 转给它。

### 附：这次为什么没能真跑

只有一个原因：**钱没到账**。

代码侧已经全部就绪并实测通过：

* 402 挑战解析 ✔（金额/资产/payTo/network/extra 全部正确）
* EIP-712 签名可自洽恢复 ✔（4/4 自测）
* **facilitator 自己验出了我们的签名和 payer 地址** ✔（§5.4）
* 余额闸门行为正确 ✔（§5.7，余额不足时不会签、不会发付款请求）

所以到账那一刻再跑一次，就能拿到完整的
`PAYMENT-RESPONSE` + 链上 tx hash + `bazaar.status = success`。
