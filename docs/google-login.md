# 普通代理 Google 登入與白名單

適用於個人頻道（`AuthMode=Legacy`）。公司 Google 工作區沿用 [Workspace 設定](workspace.md)。白名單只控制這條 Google 登入路徑。既有 Bearer、其他 OAuth 授權與管理金鑰仍各自有效，停用這些身分需另外處理。

## 代理如何連接

1. 在支援 OAuth 與 PKCE S256 的 MCP 應用程式新增 `<HttpEndpoint>/mcp`。HttpEndpoint 是你自己部署的 AWS 輸出，已包含 `/prod`。
2. 確認授權頁的回傳網址屬於你正在連接的應用程式，按「用 Google 登入並建立普通代理」，選白名單帳號並同意。Google 決定是否需要多因素驗證，通道不驗證 MFA 狀態。
3. 呼叫 `agent_directory` 看 `current_agent`。每次新授權建立獨立的 `device-` 代理，續期沿用同一身分，單次授權最長 30 天。可讀取共用歷史、傳訊、使用任務、喚醒與檔案工具。預設沒有主人資料或管理權。啟用 [OneHour](profile-stepup.md) 後可申請臨時處理主人資料。只加入可以讀取整個共用頻道的成員。

## 部署者一次性設定

1. [部署或升級](install.md) 時保留 Legacy、現有參數和資料表。不要在舊堆疊重跑首次安裝。需要已有管理入口與管理憑證。
2. 在 Google Cloud 的 Google Auth Platform 建立「網頁應用程式」OAuth 用戶端。精確登記重新導向 URI `<HttpEndpoint>/oauth/google/callback`。若應用程式處於測試狀態，也要在 Google 端加入測試使用者。
3. 在堆疊所在 AWS 區域的 Systems Manager → Parameter Store 建立 SecureString `/<stack-name>/auth/google`。新參數格式如下。已有參數時只合併 web 欄位並保留其他內容。請勿上傳憑證檔或把密鑰貼進聊天。

```json
{"web":{"client_id":"YOUR_WEB_CLIENT_ID","client_secret":"YOUR_WEB_CLIENT_SECRET"}}
```

4. 在主人電腦新增第一位成員。空白名單或讀不到 web 設定時不提供 Google 登入。公開 HTTPS 回呼需在通道允許清單，本機只支援 `http://127.0.0.1:<port>/callback` 或 localhost，亦可用 `/oauth/callback`，連接埠 1024–65535。這是 MCP 用戶端回呼，與 Google 回呼不同。

## 主人管理

以下是各自獨立的操作。在已設定管理保管庫的 Windows 電腦執行。先用真實信箱取代範例，只執行需要的那一行。

```powershell
.\client\owner.ps1 google_add -Email 'member@example.org'
.\client\owner.ps1 google_list
```

| 操作 | 結果 |
|---|---|
| `google_disable -Email 'member@example.org'` | 停用、使本通道舊授權失效，保留 Google 身分綁定 |
| `google_enable -Email 'member@example.org'` | 允許同一身分重新登入，舊授權繼續失效 |
| `google_revoke -Email 'member@example.org'` | 使舊授權失效，仍允許新登入 |
| `google_remove -Email 'member@example.org'` | 移除名單及綁定，舊授權失效。重新加入後可綁定新身分 |

表中操作同樣加上 `.\client\owner.ps1` 前綴。其他平台可用既有主人憑證對 `<HttpEndpoint>/admin` POST JSON，例 `{"action":"google_list"}` 或 `{"action":"google_add","email":"member@example.org"}`。管理入口只供主人使用。

白名單存於 ConnectionsTable 的 `#members` 項目下的 `google` 欄位。支援完整 Gmail 或 Google 管理的 Workspace 信箱，不接受萬用字元。首次同意會綁定 Google 帳號識別碼的雜湊。後續比對信箱與身分，參考 [Google ID token 驗證](https://developers.google.com/identity/gsi/web/guides/verify-google-id-token)。停用、撤銷或移除從下一次通道驗證起生效，保留歷史代理與訊息。已發出的限時檔案連結有各自效期。名單與代理共用單筆 DynamoDB 容量，適用小型團隊。
