# 设置收款地址（payTo）与切换验证器

本文件是**运维手册**：如何把 x402 网关的收款地址换成真实的 Base 主网 USDC 地址，
以及如何把验证器从 `mock` 切到真实的 facilitator（`https://facilitator.payai.network`）。

> 约定：`payTo` 必须是 **Base 主网 USDC** 合约能收款的地址；
> 资产固定为 `0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913`（EIP-3009 `TransferWithAuthorization`）。

---

## 一、当前线上状态（切换后应为下列形态）

| 项目 | 值 |
|---|---|
| 公网地址 | `https://47.85.56.25.sslip.io` |
| 网关监听 | `127.0.0.1:8649`（明文，只由 nginx 反代） |
| TLS | nginx 终止，Let's Encrypt 证书 |
| 验证器 | `facilitator` → `https://facilitator.payai.network` |
| 收款地址来源 | systemd drop-in `X402_PAY_TO` 环境变量 |
| 配置文件 | `/root/.hermes/gateway-x402/config.json` |

**配置优先级（已实现，勿改）**

```
config.json 里的 key  >  命令行 flag  >  argparse 默认值  >  X402_PAY_TO 环境变量
```

因此：
* `config.json` 里**不要**写 `payTo`（否则它会盖掉 drop-in 注入的地址）；
* `config.json` 里**可以**写 `verifier` / `facilitatorUrl` / `network` / `asset` / `tls` / `requirePayTo`；
* drop-in 的环境变量名固定是 `X402_PAY_TO`，**不要改名**。

---

## 二、步骤 A：设置收款地址（无需重新编译、无需改代码）

### 方式 A1 —— 用运维脚本（推荐）

```bash
python venture/ops/set_payto.py --show            # 只看当前配置与健康状态
python venture/ops/set_payto.py 0x<40位十六进制>   # 切换并全量验收
```

脚本做的事情等价于下面三步（它还会顺带跑一遍 x402 v1 规范检查）。

### 方式 A2 —— 手工三步（等价，30 秒）

```bash
# 1) 写 systemd drop-in（不动主 unit 文件，网关代码重写不会冲掉它）
mkdir -p /etc/systemd/system/x402.service.d
printf '%s\n' '[Service]' \
  'Environment=X402_PAY_TO=0xB6DF7913df4A11346dFDF13F10BC68974B4cca81' \
  > /etc/systemd/system/x402.service.d/payto.conf

# 2) 重载并重启
systemctl daemon-reload && systemctl restart x402

# 3) 验收：payTo 必须已经生效，readyForRealPayments 必须为 true
curl -s http://127.0.0.1:8649/healthz | python3 -m json.tool
```

把上面的 `0xB6DF...` 换成你自己的 Base 地址即可（必须 `0x` + 40 位十六进制，
且不能是 USDC 合约本身）。

### 方式 A3 —— 改 config.json（**不推荐**，仅当不想用 drop-in）

```bash
# 一行修改（注意是合法 JSON：上一行要补逗号）
python3 - <<'PY'
import json, pathlib
p = pathlib.Path('/root/.hermes/gateway-x402/config.json')
doc = json.loads(p.read_text())
doc['payTo'] = '0xB6DF7913df4A11346dFDF13F10BC68974B4cca81'
p.write_text(json.dumps(doc, indent=2))
PY
systemctl restart x402
```

---

## 三、步骤 B：把验证器切到真实 facilitator

同样**一行修改 + 重启**，不用重新编译任何东西。

```bash
python3 - <<'PY'
import json, pathlib
p = pathlib.Path('/root/.hermes/gateway-x402/config.json')
doc = json.loads(p.read_text())
doc['verifier'] = 'facilitator'                                  # <- 关键的一行
doc['facilitatorUrl'] = 'https://facilitator.payai.network'
doc['network'] = 'base'
doc['asset'] = '0x833589fCD6eDb6E08f4c7C32D4f71b54bda02913'
doc['tls'] = True
doc['requirePayTo'] = True
doc['settleAfterVerify'] = True
p.write_text(json.dumps(doc, indent=2))
PY
systemctl restart x402
```

命令行等价写法（`config.json` 优先，所以改完文件后命令行不再重复传）：

```bash
systemctl edit x402     # 或者直接改 /etc/systemd/system/x402.service
# ExecStart 末尾加：
#   --verifier facilitator \
#   --facilitator-url https://facilitator.payai.network \
#   --require-pay-to --tls
```

验收：

```bash
curl -s https://47.85.56.25.sslip.io/healthz | python3 -m json.tool
```

必须看到：

```json
{
  "verifier": "facilitator",
  "payTo": "0x....（你的地址）",
  "payToConfigured": true,
  "tls": true,
  "facilitator": { "reachable": true, "supportsNetwork": true, "error": null },
  "readyForRealPayments": true
}
```

---

## 四、`readyForRealPayments` 的判定逻辑

`readyForRealPayments` 只有在**三个条件同时成立**时才是 `true`：

1. 生效的验证器是 `facilitator`（不是 `mock`，也不是 `auto` 降级后的 `mock`）；
2. `payTo` 是一个真实的、非占位符的 EVM 地址（`payToConfigured == true`）；
3. TLS 已开启（`tls == true`）。

任一条件不满足时 `/healthz` 会同时给出 `notReadyBecause` 列表，逐条说明差在哪。

---

## 五、故障时的行为（fail-closed，不会白送钱）

| 情况 | 行为 |
|---|---|
| facilitator 不可达 | 付费端点返回 **HTTP 503** `payment_facilitator_unavailable`，**不降级到 mock**、不返回内容 |
| facilitator 判定签名无效 | **HTTP 402**，`X-PAYMENT-RESPONSE` 里 `success=false`、`errorReason=invalid_exact_evm_payload_signature` |
| `--require-pay-to` 且未配置收款地址 | 付费端点返回 **HTTP 503** `payment_disabled`（服务照常启动，`/healthz` 仍可用） |
| mock 模式且未加 `--allow-insecure-mock-public` | 付费端点返回 **HTTP 503** `payment_disabled` |

`X-PAYMENT-RESPONSE` 里的 `errorReason` 只会取 x402 v1 §9 的标准错误码，不会出现自造码。

---

## 六、只读自检（不花钱、不动钱）

用一个**故意错误的签名**打自己的网关，期望结果是 **402 + `invalid_exact_evm_payload_signature`**。
facilitator 在签名校验阶段就会拒绝，交易根本不会发生。

```bash
PAY=$(python3 - <<'PY'
import base64, json
payload = {
  "x402Version": 1, "scheme": "exact", "network": "base",
  "payload": {
    "signature": "0x" + "11"*32 + "22"*32,
    "authorization": {
      "from": "0x" + "11"*20,
      "to": "0xB6DF7913df4A11346dFDF13F10BC68974B4cca81",
      "value": "20000", "validAfter": "1700000000",
      "validBefore": "1800000000", "nonce": "0x" + "33"*32,
    },
  },
}
print(base64.b64encode(json.dumps(payload).encode()).decode())
PY
)

curl -si -X POST https://47.85.56.25.sslip.io/v1/text/extract \
  -H 'Content-Type: application/json' \
  -H "X-PAYMENT: $PAY" \
  -d '{"contentBase64":"YSxiCjEsMgo="}'
```

期望：`HTTP/2 402`，响应头里有 `X-PAYMENT-RESPONSE: <base64>`，
解 base64 后是

```json
{"success": false, "transaction": "", "network": "base",
 "payer": "0x1111111111111111111111111111111111111111",
 "errorReason": "invalid_exact_evm_payload_signature"}
```

---

## 七、真正的端到端结算（需要钱包，本手册不执行）

要拿到真实结算，必须用钱包对 **USDC / EIP-3009 / Base 主网** 生成
`X-PAYMENT` 头（EIP-712 域为 `USDC` / `2`），然后发一次请求。
网关会在 `X-PAYMENT-RESPONSE` 里返回 facilitator 给出的**真实交易哈希**
（`0x` + 64 位十六进制）。

这一步会真的动钱，需要单独授权后再做。
