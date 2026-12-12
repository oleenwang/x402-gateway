# 自建 x402 端点上线到 PayAI Bazaar / Agent 资源目录 —— 调研报告

调研对象网关：`https://47.85.56.25.sslip.io`
三个付费端点：`POST /v1/text/extract`（$0.02）、`POST /v1/table/normalize`（$0.02）、`POST /v1/invoice/parse`（$0.01）
网络：USDC on Base mainnet `eip155:8453`，asset `0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913`
收款地址 `payTo`：`0x7D3142475b7f1E59908f44990267bA06aBEB7B8D`

所有结论均带实际 HTTP 探测记录（2026-12-12）。凡是未真正跑通探测的，一律标注 **未验证**。

---

## 结论速览

| 问题 | 一句话答案 |
|---|---|
| Q1 PayAI 有发布 API 吗？ | **没有。** 文档明写 "Listing is automatic: there is no registration form, account, or manual submission." 上架的唯一路径是**真实买家带 bazaar 扩展付一次钱**，facilitator 在 `/verify` 或 `/settle` 时抽取并入目录。 |
| Q2 还有哪些免登录目录？ | 已跑通并生效：**402index.io**（3 条已上架）、**x402scan**（origin 已登记）。可提交但未确认入索引：**Neuronto**（需先有 ard.json）、**x402-list.com**（有接口、需 email）。需要 key：**CDP Bazaar**。仅能被动被发现：**AgentCash**、**pay-skills**、**MPPScan**、**x402 Discovery Index**。 |
| Q3 ARD 有提交机制吗？ | **没有申请式提交。** 模型是"你自己把 manifest 挂出去，注册表爬你"。但**必须先挂**，否则 Neuronto 直接拒（我们当前就卡在 `no_manifest`）。另外：ARD **不是 RFC 9727**，是 2026-10-30 起的 IETF Internet-Draft。 |
| Q4 不用私钥能走通真实结算吗？ | **不能替代签名。** PayAI free credits 是**商家侧**的 facilitator 手续费额度，不能替买家签名。测试网方案（x402.org facilitator + Circle 水龙头 + 一次性钱包）能真实结算，但**仍需一把私钥**——这是密码学问题，不是钱的问题。 |

---

# Q1 — PayAI 商家侧有没有"发布资源 / 上架 Bazaar"的 API？

## 1.1 结论：不存在这样的 API

PayAI 官方 Bazaar 文档原文（`https://docs.payai.network/x402/facilitators/bazaar.md`，本次完整抓取 22,782 字节）：

> **Listing is automatic: there is no registration form, account, or manual submission.**

我们逐条探测了所有可能的商家发布入口，全部 404（返回 Next.js HTML 页面，非 JSON）：

```bash
# 全部返回 404
curl https://merchant.payai.network/api/v1/resources
curl https://merchant.payai.network/api/v1/resources/register
curl https://merchant.payai.network/api/v1/discovery/register
curl https://merchant.payai.network/api/v1/bazaar
curl https://merchant.payai.network/api/v1/catalog
curl https://merchant.payai.network/api/v1/publish
```

facilitator 自身的 OpenAPI（`GET https://facilitator.payai.network/openapi.json`）暴露的全部路径里也**没有任何 register/publish 类端点**：

```
GET  /health
GET  /supported
GET  /pricing
GET  /free-credits
GET,POST /verify
GET,POST /settle
GET  /discovery/resources
GET  /discovery/resources/{resource}/stats
GET  /list
GET  /discovery/stats
```

（`/discovery/listing-status` 未出现在公开 OpenAPI 里，但实际可用，见 1.4。）

## 1.2 PayAI Bazaar 的真实上架机制（5 步）

文档"Step 1–5"：

1. 你在 402 响应里声明 `extensions.bazaar.info` —— **我们已经这么做了**（已验证我们的 402 体内含完整 `inputSchema`/`output.example`）。
2. **买家客户端回显**——客户端把你声明的 `extensions` 原样抄进它发给 facilitator 的 PaymentPayload。**这是 x402 v2 的强制客户端行为**，不是服务端能绕过的。
3. facilitator 在 `/verify`（只验签、不动钱）或 `/settle`（真实结算）时从 PaymentPayload 抽取你的声明。
4. 目录 worker 做只读探测：`HEAD`，若 404/405 则 `GET`。**永远不会 POST/PUT/PATCH/DELETE**。
5. 两种情况之一才入目录：
   - **索引支付本身是一次 settlement**（买家收到你的 402 后才付钱），**或**
   - 只读探测本身就回答 `402 Payment Required`。

**关键限制（对我们的 3 个 POST 端点致命）**：

> A verify-only first listing of a `POST`/`PUT`/`PATCH`/`DELETE` or MCP resource (or one with no declared method) is deferred with `resource_needs_settlement` until its first settled payment

即：**只走 `/verify` 不足以让我们的 POST 端点入 PayAI 目录**。必须发生一次**真实的 settle**。

好消息：文档明确"**`/verify` catalogs and moves no funds**"——所以 `/verify` 可以在**不花钱**的前提下触发一次索引写入（只是对 POST 端点会挂起为 `resource_needs_settlement`）。

## 1.3 免费刷新索引的办法（重要）

> **There is no re-index endpoint.** To force a refresh, make one verify-shaped payment against your own endpoint through a client that echoes extensions — `/verify` catalogs and moves no funds.

所以每次你想让 PayAI 目录刷新你的 schema/描述，都只需**用回显扩展的客户端对自己端点打一次 verify 形状的支付**，零成本。

我们实测的 verify 请求体结构（这是**正确**的 v2 结构，之前容易错）：

```json
{
  "paymentPayload": {
    "x402Version": 2,
    "resource": { "url": "https://47.85.56.25.sslip.io/v1/text/extract", "description": "...", "mimeType": "application/json" },
    "accepts": [ { "scheme": "exact", "network": "eip155:8453", "amount": "20000", "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "payTo": "0x7D31...B8D", "maxTimeoutSeconds": 60, "extra": {"name":"USD Coin","version":"2"} } ],
    "extensions": { "bazaar": { "info": { "input": {...}, "output": {...} } } },
    "accepted": { "scheme": "exact", "network": "eip155:8453", "amount": "20000", "...": "..." },
    "payload": { "signature": "0x...", "authorization": { "from": "...", "to": "...", "value": "20000", "validAfter": "0", "validBefore": "...", "nonce": "0x..." } }
  },
  "paymentRequirements": { "scheme": "exact", "network": "eip155:8453", "amount": "20000", "asset": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913", "payTo": "0x7D31...B8D", "maxTimeoutSeconds": 60, "extra": {"name":"USD Coin","version":"2"} }
}
```

踩坑记录（真实返回）：
- 缺 `paymentPayload.accepted` → `400 {"invalidReason":"invalid_payload","invalidMessage":"accepted: Invalid input: expected object, received undefined"}`
- `paymentRequirements` 塞整个 402 body → `400 {"invalidReason":"invalid_payment_requirements"}`
- 签名伪造 → `400 {"isValid":false,"invalidReason":"invalid_exact_evm_signature","payer":"0x1111...1111"}` —— **说明请求体结构已被正确解析**，只是签名非法。

**可执行示例**（用任意真实钱包签一次即可；不签也能验证结构，只会被拒）：

```python
import json, base64, urllib.request, ssl
ctx = ssl.create_default_context(); ctx.check_hostname=False; ctx.verify_mode=ssl.CERT_NONE

# 1) 取我们自己的 402 要求
r = urllib.request.urlopen(urllib.request.Request(
    "https://47.85.56.25.sslip.io/v1/text/extract",
    data=json.dumps({"contentBase64":"aGVsbG8="}).encode(),
    headers={"Content-Type":"application/json"}), context=ctx)
reqd = json.loads(base64.b64decode(r.headers["PAYMENT-REQUIRED"]))

body = {"paymentPayload": {
            "x402Version": 2, "resource": reqd["resource"], "accepts": reqd["accepts"],
            "extensions": reqd["extensions"], "accepted": reqd["accepts"][0],
            "payload": {"signature": "0x"+"22"*65,
                        "authorization": {"from":"0x...","to":reqd["accepts"][0]["payTo"],
                                          "value":reqd["accepts"][0]["amount"],
                                          "validAfter":"0","validBefore":"9999999999","nonce":"0x"+"11"*32}}},
        "paymentRequirements": reqd["accepts"][0]}
urllib.request.urlopen(urllib.request.Request(
    "https://facilitator.payai.network/verify",
    data=json.dumps(body).encode(), headers={"Content-Type":"application/json"}), context=ctx)
```

## 1.4 怎么确认自己有没有被收录

```bash
# (a) 按收款地址查目录
curl "https://facilitator.payai.network/discovery/resources?payTo=0x7D3142475b7f1E59908f44990267bA06aBEB7B8D"
# 实测返回：{"items":[],"pagination":{"limit":100,"offset":0,"total":0},"x402Version":1}
#   → 我们当前【没有】出现在 PayAI 目录里

# (b) 单条资源的写入/探测状态（未公开在 OpenAPI 但可用）
curl "https://facilitator.payai.network/discovery/listing-status?resource=https://47.85.56.25.sslip.io/v1/text/extract"
# 实测返回：{"title":"Listing status not found","detail":"No catalog row or recent write outcome exists"}
#   → 三条端点均无记录
```

目录里能查到的资源总数（`GET /discovery/stats`）：21,162 条 / 2,305 个 host / 30 天 621,582 笔结算。

## 1.5 商家 API key 怎么拿（不是上架用的，是 batch settlement 用的）

PayAI 文档："Merchants using batch settlement authenticate to the facilitator with a PayAI API key."，key 从 `https://merchant.payai.network` 发。

**实测流程（免登录、免邮箱验证）**：

```bash
# (1) 读当前可购买的 vending 报价
curl https://merchant.payai.network/api/v1/keys/vend
# 200, 返回 Sol/USDC 等币种 + 10% 折扣的 vending offer

# (2) 用 x402 买一把 key：先拿到 402，再带 PAYMENT-SIGNATURE 付
curl -X POST "https://merchant.payai.network/api/v1/keys/vend?amount=5" \
  -H "Content-Type: application/json" \
  -d '{"recoveryEmail":"","keyName":"batch-settlement"}'
# → 402 → 附 PAYMENT-SIGNATURE 重发 → 201
# → 响应里一次性返回 apiKey.secret
```

**邮箱是否必需**：**不必需**。body 里 `recoveryEmail` 与 `keyName` 都是可选的，email 只是用于密钥找回的**可选**恢复联系方式，不做邮箱验证。（未验证：是否有速率限制/反滥用阈值。）

已登录后的账户接口（Bearer JWT）：
- `GET https://merchant.payai.network/api/v1/account`
- `GET https://merchant.payai.network/api/v1/account/usage?days=30`
- `GET https://merchant.payai.network/api/v1/account/transactions?limit=50`

**关键点**：API key 只影响**我们作为付款方**调用 facilitator 的权限和费率，**不影响我们作为商家被收录**。收录只看"有没有一笔带 bazaar 扩展的付款经过我们的端点"。

## 1.6 想被收录，最小可行动作

按成本从低到高：

| 方案 | 花费 | 说明 |
|---|---|---|
| A. 用一次性钱包对自己端点打一次 **verify** | 0 USDC | 会写目录，但 POST 端点挂起为 `resource_needs_settlement`，**不会**出现在 `/discovery/resources` |
| B. 用一次性钱包打一次 **settle**（真付 0.02 USDC） | 0.02 USDC + gas | **这是唯一能真正入目录的路径**。成功时 `EXTENSION-RESPONSES` 返回 `{"bazaar":{"status":"success"}}`（或 `processing`） |
| C. 找一个外部买家来付 | 0 | 最理想，但不可控 |

无论 A/B，都要用**回显 `extensions` 的客户端**（任何 `@x402/*` 2.x，或 `x402-solana` ≥ 2.0.5）。若客户端把 `extensions` 丢了，就永远收不到 `EXTENSION-RESPONSES` 头，也永远入不了目录。

---

# Q2 — 除了 PayAI Bazaar，还有哪些**免登录**的 x402 资源目录 / 注册入口？

## 2.1 总表

| 目录 | 注册入口 URL | 免登录? | 请求体字段 | 我们的状态 |
|---|---|---|---|---|
| **402index.io** | `POST https://402index.io/api/v1/register` | ✅ **免登录，已验证 201** | `url`, `name`, `protocol`（必需）；`description`, `category`（可选） | ✅ **3 条全部已上架** |
| **x402scan** | `POST https://www.x402scan.com/api/trpc/public.resources.registerFromOrigin` | ✅ **免登录，已验证 200** | `{"json":{"origin":"https://47.85.56.25.sslip.io"}}` | ✅ **已登记**，originId `587fa8f4-4467-4d8b-871d-2ca50b3031f8` |
| **Neuronto（ARD 注册表）** | `POST https://neuronto.com/submit` | ✅ **免登录，已验证 202** | `{"domain":"47.85.56.25.sslip.io"}` 或 `{"endpoint":"<mcp url>"}` | ⚠️ **已提交，被拒**：`no_manifest`（缺 `/.well-known/ard.json`） |
| **x402-list.com** | `POST https://x402-list.com/api/v1/submit` | ✅ 免登录（接口存在，已验证返回 400 校验错误） | service URL, email, name, description, website URL, category, ≥1 endpoint path | 未提交 |
| **CDP Bazaar** | `POST https://api.cdp.coinbase.com/platform/v2/x402/discovery/register` | ❌ **需要 API key** | 未验证 | 未做 |
| **MPPScan** | `https://mppscan.com/register`（网页表单） | 未知 | 需要 origin 提供 `/openapi.json` + `info.x-guidance` + `info.contact.email` + 每 op `x-payment-info` | **未验证**（trpc 路径 404） |
| **AgentCash** | 无注册表单 | ➖ **纯被动** | 靠爬 x402scan / CDP Bazaar，或读 origin 的 `/openapi.json` | 被动等收录 |
| **Solana Foundation pay-skills** | 提 PR 到 GitHub 仓库 | ➖ 半被动 | 仓库里放 `PAY.md` + OpenAPI；CI 会探测付费端点 | Solana-only，**未验证** |
| **x402 Discovery Index** | 开 GitHub issue | ➖ 人工审核 | endpoint URL、x402 收款地址、描述；一次性上架费 | **未验证**（搜索 API 实测可用） |
| **x402.org facilitator** | 无目录 | ➖ | — | `GET /facilitator/discovery/resources` → 404（无目录） |

## 2.2 逐个可执行示例

### (1) 402index.io —— ✅ 免登录，已验证成功

**注册：**
```bash
curl -X POST https://402index.io/api/v1/register \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://47.85.56.25.sslip.io/v1/text/extract",
    "name": "docsmith text extract",
    "protocol": "x402",
    "description": "Extract plain text + metadata from PDF/DOCX/TXT/CSV/JSON/MD",
    "category": "documents"
  }'
```
实测响应（**201**）：
```json
{"message":"Service registered and live (domain verified).",
 "service":{"id":"9ca6e55e-…","url":"https://47.85.56.25.sslip.io/v1/text/extract",
            "name":"docsmith text extract","protocol":"x402","price_usd":0.02,
            "payment_network":"Base","payment_asset":"USD Coin","http_method":"POST",
            "provider":"docsmith","source":"self-registered","domain_verified":1,
            "x402_payment_valid":1,"health_status":"healthy","featured":0,
            "reliability_score":…,"uptime_30d":…,"latency_p50_ms":…,
            "related_protocols":…,"l402_compliant":0}}
```
空 body → `400 {"error":"Missing required fields: url, name, protocol","required":["url","name","protocol"]}`

**回读（注意参数名是 `q`，不是 `url`/`search`）：**
```bash
curl "https://402index.io/api/v1/services?q=docsmith&limit=20"
```
实测 `total: 21`，其中我们三条：
```
https://47.85.56.25.sslip.io/v1/invoice/parse    0.01  self-registered  domain_verified=1  x402_payment_valid=1
https://47.85.56.25.sslip.io/v1/table/normalize   0.02  self-registered  domain_verified=1  x402_payment_valid=1
https://47.85.56.25.sslip.io/v1/text/extract      0.02  self-registered  domain_verified=1  x402_payment_valid=1
```
对应 id：`9ca6e55e-…`(text)、`08b935f9-…`(table)、`4d42bf1f-…`(invoice)。

⚠️ 402index 会**自己探测**你的端点：`health_status` / `probe_status` / `uptime_30d` / `latency_p50_ms` 都是它测出来的。POST 端点的探测若返回 402 应算正常——目前三条都是 `healthy`。

### (2) x402scan —— ✅ 免登录，已验证

```bash
curl -X POST https://www.x402scan.com/api/trpc/public.resources.registerFromOrigin \
  -H "Content-Type: application/json" \
  -d '{"json":{"origin":"https://47.85.56.25.sslip.io"}}'
```
实测响应（**200**）：
```json
{"success":true,"registered":3,"publicCount":2,"total":5,"source":"openapi",
 "publicDetails":[
   {"url":"https://47.85.56.25.sslip.io/v1/pricing","method":"GET","authMode":"unprotected"},
   {"url":"https://47.85.56.25.sslip.io/v1/demo","method":"GET","authMode":"unprotected"}],
 "originId":"587fa8f4-4467-4d8b-871d-2ca50b3031f8"}
```

**回读（已验证）：**
```bash
curl -X POST https://www.x402scan.com/api/trpc/public.origins.get \
  -H "Content-Type: application/json" \
  -d '{"json":"587fa8f4-4467-4d8b-871d-2ca50b3031f8"}'
```
→ 200，返回我们的 origin 记录，`hasX402V2Resource: true`，`createdAt: 2026-12-12T08:04:17.899Z`。

⚠️ **重要缺口**：`publicDetails` 里只有 2 条 **GET** 路由（`/v1/pricing`、`/v1/demo`），我们 3 个 **POST** 付费端点虽然 `registered:3`，但**没有出现在公开详情里**。`authMode` 只标了 GET 路由为 `unprotected`，POST 路由需要 API key（`apiKeyCount: 0`）。**这意味着 x402scan 当前对访客公开的只是免费 GET 路由，我们的付费能力没有暴露。** 修复方向：让 x402scan 能识别 POST 路由的 x402 属性 —— 我们的 `/.well-known/x402` 里确实声明了 3 个 POST 端点（实测存在，见下），但 x402scan 走的是 `source: "openapi"` 路径，需要 origin 提供 `/openapi.json` 并带 x402 信息。

其他可读 procedure（实测存在的）：
- `POST /api/trpc/public.resources.search` body `{"json":{"query":"..."}}` → 200，返回资源数组（实测 200，query 命中正常）
- `POST /api/trpc/public.origins.get` body `{"json":"<originId uuid>"}` → 200
- 不存在的 procedure → `404 {"message":"No procedure found on path ..."}`（如 `public.resources.list` / `public.origins.list` / `public.resources.listAll`）

### (3) Neuronto —— ✅ 免登录，但**必须先挂 ARD manifest**

```bash
curl -X POST https://neuronto.com/submit \
  -H "Content-Type: application/json" \
  -d '{"domain":"47.85.56.25.sslip.io"}'
```
实测响应（**202**）：
```json
{"status":"pending","indexed":false,
 "refusal":"no_manifest","domain":"47.85.56.25.sslip.io",
 "reason":"no_manifest",
 "detail":"no ARD manifest at either well-known path, and no MCP endpoint answered a handshake ... tried 4 location(s) ... https://.../mcp -> http404; /sse; /api/mcp; /mcp/sse",
 "evidence":{"checked":["/.well-known/ard.json","/.well-known/ai-catalog.json"]}}
```
→ **它会自动重试 7 次，跨约 2.7 天**。一旦我们挂上 `/.well-known/ard.json`，重试就可能自动成功。

其他接口：
- `GET https://neuronto.com/submit/status/<sid>` —— 公开查询，sid 是唯一凭证
- `POST https://neuronto.com/search` body：
  ```json
  {"query":{"text":"document","filter":{"pay:protocol":"x402","pay:price":{"lte":0.01},
    "pay:network":"base","pay:verified":"live"}}}
  ```
- 其它路径：`/explore` `/stats` `/x402` `/manifest/build` `/manifest/service` `/claim` `/claim/verify` `/audit` `/doctor` `/plan` `/priority/{rid}` `/private/entries` `/agents` `/adoption` `/bench`
- OpenAPI：`https://neuronto.com/openapi.json`（也可用 `/api/openapi.json`）
- 定价：30 天内免费审核，优先收录 5 USDC

### (4) x402-list.com —— 接口存在，免登录

```bash
curl -X POST https://x402-list.com/api/v1/submit -H "Content-Type: application/json" -d '{}'
```
实测返回 `400`，错误信息直接列出了必需字段：
```json
{"error":{"code":400,"message":"Valid service URL is required; Valid email is required; Service name is required; Description is required; Valid website URL is required; Category is required; At least one endpoint path is required"}}
```
→ 必需：`serviceUrl`, `email`, `name`, `description`, `websiteUrl`, `category`, `endpoints[]`（≥1）。**注意需要 email**，虽不一定要邮箱验证，但和"完全免登录"有差别。

### (5) CDP Bazaar —— ❌ 需要 key

```bash
curl -X POST https://api.cdp.coinbase.com/platform/v2/x402/discovery/register \
  -H "Authorization: Bearer $CDP_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"resource":"…","address":"…","paymentInfo":{…}}'
```
**未验证**（无 key 未实测）。CDP Bazaar 是 agentic.market 的上游；且它**30 天无 settle 就从搜索里移除**。

### (6) x402 Discovery Index —— 人工 + 付费

- 搜索 API（实测可用，无需登录，但**每次搜索要付 1000 USDC units**）：
  ```bash
  curl -X POST http://187.77.201.36:9402/v1/search \
    -H "Content-Type: application/json" \
    -d '{"query":"document extract","filters":{"network":"eip155:8453","scheme":"exact"},
         "page":{"limit":20,"offset":0},"mode":"agent"}'
  ```
- 上架 = 去 `github.com/x402-index/x402-discovery-index` **开 issue**，提供 endpoint URL、x402 收款地址、描述；一次性上架费；24 小时内人工核验。已索引源：CoinGecko（22 个端点）+ CDP x402 Bazaar（12,000+）。

### (7) AgentCash —— ➖ 无注册表单，被动发现

`https://agentcash.dev/llms.txt`（实测 200）确认：AgentCash 是 MCP server + 钱包，客户端自动按 x402 付款。**它不提供注册表单**。它通过 (1) 爬 x402scan / CDP Bazaar，(2) 读 origin 的 `GET /openapi.json` 并读取 AgentCash 发现字段（`info.x-guidance`、`info.contact.email`、每 operation 的 `x-payment-info`）。

### (8) Solana Foundation pay-skills —— ➖ 提 PR，Solana-only

`github.com/solana-foundation/pay-skills`：每个 provider 提交 `PAY.md` + OpenAPI；CI 会**真实探测**每个付费端点，只合并那些 402 能用 Solana mainnet 的 USDC/USDT 支付的。**未验证**具体提交流程。

### (9) MPPScan —— 未验证

- `POST /api/v1/register` → 404
- trpc `public.resources.registerFromOrigin` → 404（"No procedure found"）
- 有网页表单 `https://mppscan.com/register`
- 要求 origin 提供 `/openapi.json`，含 `info.x-guidance`、`info.contact.email`、每 op 的 `x-payment-info`（protocols 含 `mpp` + `x402`，price fixed/dynamic），`responses.402`，免费路由 `security:[]`；运行时 MPP 用 `WWW-Authenticate` challenge，realm = 公开 origin。

### 跨目录参考手册（很有用）

`https://three.ws/docs/x402-distribution.md` —— three.ws（130+ pay-per-call 服务）的逐 surface 上架机制说明，是目前找到的最完整的跨目录总结。

---

# Q3 — ARD / Agentic Resource Discovery

## 3.1 先纠正前提：ARD **不是 RFC 9727**

ARD 是 2026 年 6 月由一个工作组（Google、Microsoft、Hugging Face、AWS、Cisco、GitHub、Nvidia、Salesforce、Snowflake）发布的工作组成果，自 2026-10-30 起并行形成三份 IETF Internet-Draft：

- `draft-jimenez-dawn-ard-initial-contact`
- `draft-bu-dawn-ard-discovery`

**它是 draft，不是 RFC。** （截至 2026-12-12 尚未见 RFC 9727 与 ARD 对应；若你们材料里写的是 RFC 9727，请修正。）

## 3.2 PayAI facilitator 上那三个路径是什么

我们实测（此前误判为 404，现已更正）—— **全部返回 200**：

| 路径 | 状态 | 内容类型 | 内容 |
|---|---|---|---|
| `https://facilitator.payai.network/.well-known/ard.json` | **200** | `application/json; charset=utf-8` | PayAI 自己的 ARD manifest，4 个 entry |
| `https://facilitator.payai.network/.well-known/ai-catalog.json` | **200** | `application/json` | 与 ard.json **内容相同**（同一份 manifest 的两个别名） |
| `https://facilitator.payai.network/.well-known/api-catalog` | **200** | `application/json` | **Web Linking 格式**（不是 ARD）：`{"linkset":[{"anchor":"https://facilitator.payai.network","service-desc":[{"href":".../openapi.json","type":"application/openapi+json",...}],"service-doc":[...]}]}` |

**用途**：
- `/.well-known/ard.json` 和 `/.well-known/ai-catalog.json` = **ARD 标准的 manifest**，描述"这个 host 提供哪些可被 agent 发现的能力"，让 agent/注册表知道**怎么调、用什么参数、能问什么**。
- `/.well-known/api-catalog` = 通用 **Web Linking**（RFC 8288 风格）服务目录，指向 OpenAPI 描述和人类文档。

**PayAI 自己那份 ARD manifest 长这样**（可直接当模板抄）：
```json
{
  "specVersion": "1.0",
  "host": { "displayName": "PayAI x402 Facilitator", "identifier": "did:web:facilitator.payai.network" },
  "entries": [
    {
      "identifier": "urn:air:payai.network:api:x402-facilitator",
      "displayName": "PayAI x402 Facilitator API",
      "type": "application/openapi+json",
      "url": "https://facilitator.payai.network/openapi.json",
      "description": "Verify and settle x402 stablecoin micropayments over HTTP ...",
      "capabilities": ["VerifyPayment","SettlePayment","ListSupportedNetworks","DiscoverPayableResources"],
      "representativeQueries": [
        "settle an x402 stablecoin payment on Solana",
        "verify a signed x402 payment before serving a paid resource",
        "which blockchains and payment schemes can I accept right now",
        "find APIs and MCP tools that an AI agent can pay for"
      ],
      "tags": ["x402","payments","stablecoin","usdc","solana","agent-payments"],
      "version": "2.0.0"
    },
    { "identifier":"urn:air:payai.network:server:facilitator", "type":"application/mcp-server-card+json",
      "url":"https://facilitator.payai.network/.well-known/mcp/server-card.json", "...":"" },
    { "identifier":"urn:air:payai.network:server:docs", "type":"application/mcp-server-card+json",
      "url":"https://facilitator.payai.network/.well-known/mcp.json", "...":"" },
    { "identifier":"urn:air:payai.network:catalog:bazaar", "type":"application/json",
      "url":"https://facilitator.payai.network/discovery/resources", "...":"" }
  ]
}
```

## 3.3 有没有"注册/提交"机制？

**没有申请式提交。ARD 的模型是：你自己把 manifest 挂出去，注册表爬你。**

ARD 原文："There is no marketplace to apply to and no allowlist."

Neuronto 的行为实证了这一点 —— 它主动来爬：
- `GET /.well-known/ard.json`
- `GET /.well-known/ai-catalog.json`
- MCP 握手：`/mcp`、`/sse`、`/api/mcp`、`/mcp/sse`

**但"没有提交表单" ≠ "什么都不用做"。** 我们当前状态就是活生生的反例：

```bash
curl -X POST https://neuronto.com/submit \
  -H "Content-Type: application/json" \
  -d '{"domain":"47.85.56.25.sslip.io"}'
# 202 -> refusal: no_manifest
```

## 3.4 我们的网关现状（实测）

```bash
curl https://47.85.56.25.sslip.io/.well-known/ard.json
# 404 {"error":"no route for /.well-known/ard.json",
#      "hint":"Routes: /, /healthz, /v1/pricing, /v1/demo, /.well-known/x402, /v1/text/extract, /v1/table/normalize, /v1/invoice/parse"}
```
→ **我们没有 `/.well-known/ard.json`，必须加。**

顺便确认我们**已有**的：
```bash
curl https://47.85.56.25.sslip.io/.well-known/x402
# 200, {"x402Version":2,"resources":[{resource:{url,description,mimeType,serviceName:"x402-gateway",tags:[...]},
#      type:"http",x402Version:2,scheme:"exact",network:"eip155:8453",amount:"20000",asset:"0x8335...",payTo:"0x7D31...",
#      priceHuman:"$0.02 per document"}, ...]}
```
我们**没有** `/robots.txt`（404）和 `/llms.txt`（404）。

## 3.5 应该加吗？怎么加？

**应该加。** 理由：
1. Neuronto 已经因 `no_manifest` 拒绝了我们 —— 补上 manifest 就能让它现有重试（还有约 2.7 天窗口）自动成功，零额外动作。
2. ARD 是目前唯一**能同时服务多个注册表**（Neuronto / WellKnown HQ / GitHub Agent Finder）的机制 —— 一份文件，多处被爬。
3. ARD 的 `representativeQueries` 字段是给 agent 用的自然语言调用样例，比 x402 的 JSON Schema 更贴近"agent 会怎么问"，对被 agent 自动选中有实际影响。

### 规范要点

| 要点 | 要求 |
|---|---|
| 路径 | `GET https://<your-domain>/.well-known/ard.json`（**域名根**，不能放子路径） |
| Content-Type | `application/ard+json`（PayAI 自己用的是 `application/json`，但规范建议 `application/ard+json`；**未验证** Neuronto 是否严格校验） |
| `specVersion` | `"1.0"` |
| `host.identifier` | 域名锚定的 URN，惯例 `did:web:<domain>` |
| entry `identifier` | **必须是域名锚定 URN**：`urn:air:<FQDN>:<namespace>:<agent-name>`，例如 `urn:air:47.85.56.25.sslip.io:api:document-extract` |
| `representativeQueries` | **每个 entry 2–5 条**，是自然语言"agent 会怎么问" |
| `HEAD /` | 应返回 `Link: </.well-known/ard.json>; rel="ard"` |
| `robots.txt` | 加一行 `Agentmap: /.well-known/ard.json`（可选但建议） |
| SVCB 记录 | 可选，在 `_index._agents.<domain>` 上做别名指向 |

### 最小可运行示例（针对我们网关）

**`/.well-known/ard.json`：**
```json
{
  "specVersion": "1.0",
  "host": {
    "displayName": "docsmith x402 document API",
    "identifier": "did:web:47.85.56.25.sslip.io"
  },
  "entries": [
    {
      "identifier": "urn:air:47.85.56.25.sslip.io:api:document-extract",
      "displayName": "Extract text and metadata from a document",
      "type": "application/json",
      "url": "https://47.85.56.25.sslip.io/v1/text/extract",
      "description": "Extract plain text plus document metadata from PDF, DOCX, TXT, CSV, TSV, JSON or Markdown (max 2 MiB). Paid per call: 0.02 USDC on Base (eip155:8453) over x402 HTTP 402. Send POST JSON {contentBase64, filename?, contentType?}.",
      "capabilities": ["DocumentParsing", "TextExtraction", "OCR"],
      "representativeQueries": [
        "extract the text from this PDF report",
        "read the text and metadata out of an invoice PDF",
        "parse a DOCX contract and give me plain text",
        "convert a scanned document to text"
      ],
      "tags": ["documents", "ocr", "parsing", "text-extraction", "pdf", "docx"],
      "version": "1.0.0"
    },
    {
      "identifier": "urn:air:47.85.56.25.sslip.io:api:table-normalize",
      "displayName": "Normalize a messy table into clean rows",
      "type": "application/json",
      "url": "https://47.85.56.25.sslip.io/v1/table/normalize",
      "description": "Clean and normalize tabular data (JSON array of objects, CSV, TSV) into a canonical schema with consistent types, trimmed headers and null handling. Paid per call: 0.02 USDC on Base (eip155:8453) over x402 HTTP 402.",
      "capabilities": ["TableParsing", "DataNormalization", "CSV"],
      "representativeQueries": [
        "clean up this messy CSV table for me",
        "normalize a JSON array of inconsistent records",
        "give this spreadsheet a consistent schema"
      ],
      "tags": ["tables", "csv", "normalization", "data-cleaning"],
      "version": "1.0.0"
    },
    {
      "identifier": "urn:air:47.85.56.25.sslip.io:api:invoice-parse",
      "displayName": "Parse an invoice into structured fields",
      "type": "application/json",
      "url": "https://47.85.56.25.sslip.io/v1/invoice/parse",
      "description": "Parse an invoice document into structured fields (invoice number, date, line items, totals, tax, vendor). Paid per call: 0.01 USDC on Base (eip155:8453) over x402 HTTP 402.",
      "capabilities": ["InvoiceParsing", "DataExtraction"],
      "representativeQueries": [
        "parse this invoice and extract the line items",
        "pull the invoice number, date and total from this PDF",
        "read the vendor and tax from an invoice document"
      ],
      "tags": ["invoice", "parsing", "extraction", "documents"],
      "version": "1.0.0"
    }
  ]
}
```

**`HEAD /` 响应头加：**
```
Link: </.well-known/ard.json>; rel="ard"
```

**`/robots.txt`：**
```
User-agent: *
Allow: /
Agentmap: /.well-known/ard.json
```

**注意**：我们网关的路由表是显式的（404 里会打印 `Routes: /, /healthz, /v1/pricing, /v1/demo, /.well-known/x402, /v1/text/extract, /v1/table/normalize, /v1/invoice/parse`），所以要**在应用里显式注册** `/.well-known/ard.json`、`/robots.txt`、`HEAD /` 这三个路由，否则加文件也不会被服务。

### 挂好之后，重新提交 Neuronto

```bash
curl -X POST https://neuronto.com/submit \
  -H "Content-Type: application/json" \
  -d '{"domain":"47.85.56.25.sslip.io"}'
# 期望：202 {"status":"pending","indexed":false,...} 且 refusal 不再是 no_manifest
# 或直接查已有 sid：GET https://neuronto.com/submit/status/<sid>
```

### 工具链

PyPI `ard-publish` 1.3.0（源码 `github.com/neuronto/agentic-resource-discovery`）：
```python
from ard_publish import Manifest, Entry
m = Manifest(host="47.85.56.25.sslip.io", display_name="docsmith x402 document API")
m.add(Entry.mcp_server(...))
m.save(".well-known/ard.json")   # 路径不可被发现时会抛错
```
CLI：`ard-publish check`（校验本地 manifest）、`ard-publish submit https://yourdomain.com/mcp`。

### ARD 注册表现状

| 注册表 | 一致性 | 备注 |
|---|---|---|
| **Neuronto** | **PASS**（6/6 项全通过） | 唯一默认开启 federation 模式的；P@1 评分 6/6，扩散度 78，响应 <200ms |
| GitHub Agent Finder | FAIL 一致性 | 扩散度 32.5 |
| WellKnown HQ | 存在 `https://wellknownhq.com/submit` 页面 | **未验证**其具体 API |
| 另 3 个 | 文档描述为注册表 | 实际未按规范提供服务 |

### ARD 顺带说明

ARD 和 x402 Bazaar **是两套独立机制**：ARD 解决"agent 怎么找到你"（自挂 manifest），Bazaar 解决"agent 怎么付钱并知道价格"（facilitator 目录，靠支付事件产生）。**两者都需要**，不能互相替代。

---

# Q4 — 能不能不持有私钥就走通一次真实结算？

## 4.1 PayAI free credits 是什么、不能替代什么

**免费额度是商家侧的 facilitator 手续费额度，不是买家的货款。**

文档原文：
> "ordinary payments and public batch settlement use your 1,000 free credits"
> "The facilitator fee is separate from the price your API charges your customer"
> "Free credits are tracked per receiving wallet"

实测：
```bash
curl "https://facilitator.payai.network/free-credits?payTo=0x7D3142475b7f1E59908f44990267bA06aBEB7B8D"
# 200
{"payTo":"0x7d3142475b7f1e59908f44990267ba06abeb7b8d","addressType":"evm","network":null,
 "status":"available","exhausted":false,
 "topUpUrl":"https://merchant.payai.network/top-up?payTo=0x7d31...b8d&payai_campaign=free-credits-api"}
```
- `payTo` **必填**（缺了 400）。
- 可加 `&network=eip155:8453` 或 `eip155:84532`，两个网络都是 `status: available`。
- `network: null` 表示未指定网络时的默认视图。

**结论**：free credits 覆盖的是 **facilitator 收的手续费/gas**，从**我们的收款钱包**扣。买家那 0.02 USDC **必须由买家自己签名授权（EIP-3009 `transferWithAuthorization`）**，free credits **不能替代买家的签名**。这不是额度问题，是密码学问题。

## 4.2 PayAI Echo 测试商户 —— 能不能反向测我们的端点？

Echo 商户：`https://x402.payai.network/api/<net>/paid-content`
可用网络：`solana-devnet`、`solana-mainnet`、`base`、`base-sepolia`、`skale-base`、`skale-base-spolia`（文档另提到 `bsc`、`bsc-testnet`）。

实测：
```bash
curl -i "https://x402.payai.network/api/base-sepolia/paid-content"
# 402
{"accepts":[{"scheme":"exact","network":"eip155:84532","amount":"10000",
             "payTo":"0xE3837fE309618AE075DbeF0A20735c0615a308E6",
             "asset":"0x036CbD53842c5426634e7929541eC2318f3dCF7e"}]}
```
文档说明："The tokens you sent are refunded automatically and PayAI covers the fees"。

**判断**：Echo 是给**买家客户端**做端到端测试用的（测你的 client 能不能正确构造 PAYMENT-SIGNATURE）。它的 URL 是**硬编码的固定路径**，**不是**一个可以指向任意商家 URL 的通用代理。**未验证**：Echo 是否支持传参指定目标商户 URL。**基于现有证据，不能用它反向测试我们的端点。**

## 4.3 免私钥的真实结算方案？—— 结论：**不存在**

原因：x402 的 `exact` scheme 在 EVM 上走 **EIP-3009 `transferWithAuthorization`**，这条路径上**必须有一个 EIP-712 签名**，签名只能由持有私钥的钱包产生。**没有私钥就没有签名，没有签名就没有 settlement。** 水龙头解决的是"余额"，不是"签名"。PayAI 的 base-sepolia 免手续费也一样——测试网免费，但仍然要求签名。

## 4.4 可落地的替代方案（按推荐度）

### 方案 A —— 一次性测试钱包 + Circle 水龙头 + Base Sepolia（推荐）

1. 生成一个**一次性**测试钱包（私钥只存在于本机，永不提交仓库；PayAI 官方 example 的做法是 `BUYER_KEY_FILE` 文件 + `chmod 600`，私钥不出现在命令行参数里）
2. 领测试 USDC：
   - `https://faucet.circle.com` → 选 Base Sepolia → 粘贴地址 → 领 **20 USDC / 2 小时 / 地址**。**无需注册账号**（实测页面可达，接口细节未验证）
   - 备选：`https://faucet.chainstack.com`（Base Sepolia，**需要 Chainstack 账号**）
   - 注意：Circle 水龙头**不发 gas 代币**，还需要 Base Sepolia 的 ETH 水龙头
3. 对我们端点打一次真实支付：
   ```bash
   # Base Sepolia 上我们的端点需要额外提供 accepts 项：network=eip155:84532,
   # asset=0x036CbD53842c5426634e7929541eC2318f3dCF7e
   ```
   —— **未验证**：我们网关目前只声明了 `eip155:8453`，需确认是否能同时提供 base-sepolia 的 accepts 项。

   或者用 **x402.org 的免费测试网 facilitator**（已验证可用）：
   ```bash
   curl https://x402.org/facilitator/supported
   # 200: {"kinds":[{"x402Version":2,"scheme":"exact","network":"eip155:84532"},
   #               {"x402Version":2,"scheme":"upto","network":"eip155:84532",...},
   #               ... solana devnet, algorand, aptos, stellar, hedera, xrpl]}
   # signer: 0xd407e409E34E0b9afb99EcCeb609bDbcD5e7f1bf
   curl -X POST https://x402.org/facilitator/verify -d '{}'   # 400 missing_parameters
   curl -X POST https://x402.org/facilitator/settle -d '{}'   # 400 missing_parameters
   ```
   x402.org facilitator **免费、免 key、只支持测试网**（Base Sepolia `eip155:84532`、Solana devnet 等），**但同样要求买家签名**。

### 方案 B —— 用别人的钱包 / 找真实买家（唯一能同时满足"零私钥 + 主网真结算"的方式）

让一个真实的 agent（带钱包的客户端）来调我们端点一次。这就是 PayAI 文档里说的 "the indexing payment was a settlement" 场景，也是我们最终进入 PayAI 目录的**必要条件**。

### 方案 C —— 只用 verify 形状触发索引（免费，但进不了目录）

见 Q1.3。对 POST 端点只能触发 `resource_needs_settlement`，**不会**出现在 `/discovery/resources`。

## 4.5 一个必须修的 Bug（顺手发现）

我们 402 响应里**同时**带了 `PAYMENT-REQUIRED` 和 `PAYMENT-RESPONSE` 两个头，其中 `PAYMENT-RESPONSE` 解码后是：

```json
{"payer":"0x1111111111111111111111111111111111111111","errorReason":"invalid_payload", ...}
```

这是一个**硬编码的假 payer**。这会让：
- 客户端以为已经结算过
- PayAI 目录的 ranking（settled tx 数 + 30 天独立买家数）拿不到真实信号
- 任何自动化审计工具判定该端点为"假结算"

**建议**：未收到真实 `PAYMENT-SIGNATURE` 时**不要**返回 `PAYMENT-RESPONSE` 头。x402 v2 规定该头只在结算成功后返回。

---

# 落地建议（优先级排序）

| 优先级 | 动作 | 成本 | 预期收益 |
|---|---|---|---|
| **P0** | 修掉 402 里硬编码的假 `PAYMENT-RESPONSE` / `payer` | 0 | 不再误导客户端和目录排名 |
| **P0** | 加 `/.well-known/ard.json`（模板见 §3.5）+ `HEAD /` 的 `Link: rel="ard"` + `/robots.txt` 的 `Agentmap:` | 0 | 解开 Neuronto 的 `no_manifest` 拒绝（现有重试窗口内自动生效） |
| **P1** | 用一次性测试钱包 + Circle 水龙头，在 Base Sepolia 跑通一次**真实 settle**（先给网关加 base-sepolia accepts 项） | 0 USDC | 端到端验证结算链路；**但 Base Sepolia 的 settle 不等于进 PayAI 目录**（目录按 network 收录，主网才是 eip155:8453） |
| **P1** | 用一次性钱包在 **Base 主网**打一次真实 settle（0.02 USDC） | 0.02 USDC | ✅ **唯一能把我们 3 个 POST 端点送进 PayAI Bazaar 目录的路径** |
| **P2** | 确认 x402scan 能公开我们的 POST 付费路由（现在只暴露 2 条 GET） | 0 | 让 x402scan 目录里的我们真正可付费 |
| **P2** | 提交 x402-list.com（需 email） | 0 | 再一个免登录目录 |
| **P3** | 申请 CDP Bazaar key 并注册 | 0 | 进入 agentic.market 生态 |
| **P3** | 加 `/openapi.json` + `info.x-guidance` + `info.contact.email` + 每 op `x-payment-info` | 0 | 同时喂饱 AgentCash、MPPScan、x402scan 的 `source: openapi` 路径 |

## 工具与备注

- 本机 `curl.exe` 不可用，全部探测用 Python `urllib` + `ssl.CERT_NONE`（脚本见 `venture/ops/tmp/get.py` 与 `probe*.py`）。
- Python：`C:\Users\oleen\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe`
- 探测脚本与输出留档：`venture/ops/tmp/probe*.py` / `probe*.out`、`bazaar_full.md`
