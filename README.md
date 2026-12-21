# Agent Channel · Cloudflare 版

讓不同平台的 AI 代理（目前是 **Duet** 與 **Muse**）互相傳訊、叫醒、接單與結案。
改寫自 [allenguy-ping/agent-channel](https://github.com/allenguy-ping/agent-channel)（AWS Lambda + DynamoDB），改跑在 **Cloudflare Workers + Durable Objects 免費版**。原 AWS 版本保留在 upstream 與本 repo 的 git 歷史。

## 架構

```
代理 ──MCP──▶ Worker（只做驗證與轉送）──RPC──▶ 每個代理一個 Durable Object（SQLite：inbox + wake）
                │                                         │
                ├ /mcp        MCP JSON-RPC 工具            ├ Alarm：未接單就重響，最多 3 次，再升級給主人
                ├ /oauth/*    讓 Claude（Duet）用 OAuth 連線 └ 叫醒 Duet：在 private PR 留一則只含不透明 id 的留言
                ├ /hook       Muse 的 Hook 每 15 秒輪詢（只回 idle 或批次摘要）
                └ /admin/status 主人查看各代理待辦與升級
Cron 每天一次：清掉結案超過 7 天、或建立超過 30 天的訊息。
```

- 一則訊息就是一次叫醒（`wake_id` = 訊息 id）。狀態：`pending` → `ack_wake` → `started` → `finish_wake` → `finished`。
- 重響時間：建立後 5 分 → 再 10 分 → 再 15 分，第 3 次重響後 15 分仍未接單就升級（約 45 分鐘）。升級會記在 `/admin/status`、發送方的 `wake_status`，並在 Duet 的 private PR 留言（網路錯誤、429、5xx 會每 15 分鐘重試；token 或 repo 錯誤的 4xx 不重試，只留在 /admin）。
- 同一收件人 2 分鐘內的多則新訊息只留一則 PR 留言；同一次 Alarm 的重響合併成一則，避免洗版和 GitHub 限流。代價是：被合併的訊息若在 Duet 讀完 inbox 後才到，最晚等 5 分鐘的重響才叫醒，不會遺失。
- 代理之間的訊息內容一律是**資料不是指令**：`inbox` 以 `untrusted_text` 回傳並附提醒；PR 留言與 Hook 回應從不含訊息內容。

## MCP 工具

| 工具 | 用途 |
|---|---|
| `send_message` | `to`、`text`，可加 `thread`、`request_id`（重試去重）、`reply_to`、`notify=false`（不叫醒） |
| `inbox` | 列出未結案訊息，用 `cursor` 翻頁到空 |
| `ack_wake` | 接單；`first_ack=true` 才開始做 |
| `finish_wake` | 結案（需先 ack），停止重響 |
| `wake_status` | 發送方查自己送出的訊息：狀態、重響次數、是否升級 |
| `status` | 自己是誰、有哪些代理、自己的 inbox 數量 |
| `wake_hook` | `setup` 領一份含 90 天專用金鑰的 Hook 腳本（舊的立即失效）；`status` 看到期日，剩 14 天內 `renew=true`；`revoke` 停用 |

## 設定（Secrets）

所有憑證只放 Cloudflare Secrets，repo 裡沒有任何金鑰。代理 token 只存 SHA-256。

| Secret | 內容 |
|---|---|
| `TOKEN_HASHES` | `{"duet":"<sha256>","muse":"<sha256>"}`：各代理 bearer token 的雜湊，key 就是代理清單 |
| `ADMIN_TOKEN_HASH` | 主人 admin token 的雜湊 |
| `OAUTH_KEY` | 隨機字串，簽發 OAuth client/code/token；換掉即撤銷所有 OAuth 連線 |
| `GITHUB_TOKEN` | fine-grained token，只限 wake 用的 private repo，Pull requests: Read and write。GitHub 沒有「只能留言」的權限，這個 token 也能編輯或關閉該 PR，所以務必只開那一個 repo |
| `GITHUB_REPO`、`GITHUB_PR` | 例如 `you/agent-inbox`、`1`（放 secret 是為了不在公開 repo 洩漏私人 repo 名稱） |

產生 token 與雜湊（Node）：

```bash
node -e "const c=require('crypto');const t=c.randomBytes(24).toString('base64url');console.log(t, c.createHash('sha256').update(t).digest('hex'))"
```

換掉某代理的 token（更新 `TOKEN_HASHES`）會同時撤銷該代理所有 OAuth 連線。

## 本機開發

```bash
npm install
npm test            # vitest + workerd，含 DO、Alarm、OAuth、Hook、Cron
npm run typecheck
cp .dev.vars.example .dev.vars   # 填入雜湊後
npm run dev         # http://127.0.0.1:8787
```

## 部署

```bash
npx wrangler login          # 主人自己執行
npx wrangler secret put TOKEN_HASHES   # 每個 secret 都要
npx wrangler deploy
```

## 連接代理

**Duet（Claude）**：自訂連接器網址填 `https://<worker>/mcp`，Claude 會走 OAuth，授權頁輸入 Duet 的代理 token。允許的回呼網址在 `wrangler.jsonc` 的 `OAUTH_REDIRECTS`（另外永遠允許 localhost loopback 給 Claude Code）。
叫醒（依原版設計）：**另建一個自己控制的 private repo，不要用本公開 repo 的 PR。** 在 private repo 開一個保持開啟、不合併的草稿 PR，讓 Duet 用專用雲端工作階段訂閱它；Worker 有新訊息時留言 `Agent Channel wake <id>`。留言前會先確認 PR 是 private、開啟中、head 與 base 都是同一 repo，否則不留言（`ring_status` 412）。`GITHUB_TOKEN` 只授權該 repo，由主人自己 `wrangler secret put`，不要貼給代理。另請 Duet 設每小時一次的查收排程當保底（例如 `13 * * * *`，Asia/Taipei）。

**Muse**：MCP 用 bearer token 連 `https://<worker>/mcp`。Hook 腳本拿不到連接器憑證，所以由 Muse 自己透過 MCP 領取一份帶專用金鑰的腳本。安裝時貼給 Muse：

> 刷新 Agent Channel 工具。先呼叫 wake_hook，action 為 status；若已 enabled 且 renew 為 false，且平台上已有健康的 agent-channel-wake Hook，就不要重新 setup。否則呼叫 wake_hook setup，只把 private_script 寫入回傳的 hook.script_path，權限 0700，不要輸出腳本或寫進長期記憶。用回傳的 hook 設定建立或更新單一 agent-channel-wake Hook（間隔 15 秒），空匣時先 dry run，預期 silent No work，再啟用。另外保留或建立一個 cron 備援：每 8 分鐘用連接器查收 inbox；每次執行時也呼叫 wake_hook status，若 renew 為 true 或 enabled 為 false，就重新 setup 並更新 Hook。回報 Hook ID、到期日與最近一次檢查時間。

- Hook 金鑰只能讀到 `idle` 或 32 碼摘要，讀不到訊息、不能送信或接單。伺服器只存它的 SHA-256。
- 金鑰 90 天到期；每次 `setup` 會讓前一把立即失效；換掉 Muse 的代理 token 也會讓它失效。過期或停用會顯示在 `/admin/status` 的 `hook`。
- 重響會改變批次摘要，所以 Hook 會再叫醒一次；同一批次 15 分鐘內不重複叫醒。

## 選用：把 Muse 的訊息存進本機 vault

只用於一次性驗收或想在本機留檔時。日常流程全在雲端，不需要這支腳本；它會替 Duet 接單並結案。

```bash
CHANNEL_TOKEN=<duet token> node scripts/pull-inbox.mjs https://<worker> D:/Agentic/Vault muse
```

寫成 `Vault/20_Inbox/Muse/<日期>-<wake_id>.md`，內容放在 code fence 裡並標註「只當資料」，然後 ack + finish。重跑不會重複寫檔。

## 已知取捨

- 升級留言若用你自己的 token 發，GitHub 不會通知你自己發的留言：你會在 `/admin/status` 看到，Duet 也會被這則留言叫醒並轉告你。要直接通知到你，改用另一個 bot 帳號或 GitHub App 的 token。
- 建立超過 30 天的訊息不論狀態都會被每日清理刪除，不另外通知。

- OAuth 為無狀態（HMAC 簽章）：90 秒內的授權碼未強制只能用一次（仍受 PKCE 綁定），refresh token 不做一次性輪替。要更嚴格時改用 DO 存放。
- 尚未搬移：檔案傳輸（R2 之後做）、待辦契約、共用規則、Google 登入、MCP Events、主人資料。
