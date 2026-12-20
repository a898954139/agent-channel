# 六碼授權一小時

適用於個人頻道（`AuthMode=Legacy`）。所有普通代理使用原本的 `/mcp`，Google 登入與頻道金鑰都能申請。核准後，該次連線可讀全部主人欄位和草稿，也能新增、修改與刪除。沒有管理權。希望所有變更都要再確認，請先開啟 [approval 模式](operations.md#主人資料核准)。公司 [Workspace](workspace.md) 繼續使用原本的角色和工具限制。

## 部署者設定一次

1. 新用戶先依[個人頻道安裝](install.md)建立堆疊，保管好管理憑證。已安裝者保留既有堆疊。若舊堆疊沒有 AuthMode 參數，請先依[升級指南](install.md#升級既有堆疊)補上 AuthMode=Legacy，再設定驗證器。下例的區域、名稱請換成自己的值。從可信任的本機桌面執行，需要 Python Tk、AWS 設定檔及對該堆疊的 DescribeStacks 與指定參數的 GetParameter、PutParameter 權限。
2. 核對 AWS 帳號後，執行下列指令。在私人畫面用驗證器掃描 QR，再在本機視窗輸入當下的六位數。程式驗證成功才建立 `/<stack-name>/auth/profile-totp` SecureString，不覆蓋既有參數。不要截圖、錄影或將種子傳給代理。

```sh
aws sts get-caller-identity
python -m pip install boto3 pyotp==2.9.0 qrcode==8.2
python client/setup_profile.py --stack agent-channel --region us-east-1
```

3. 使用同一 AWS 帳號、區域和堆疊部署。先確認變更集保留 TokenHashes、AdminHash、OAuthRedirects 與全部資料表，並允許函式讀取上述參數、對 ConnectionsTable 和 WakeTable 執行 ConditionCheckItem。使用自訂權限邊界也要同步設定。

```sh
sam build --region us-east-1
sam deploy --stack-name agent-channel --region us-east-1 --resolve-s3 --capabilities CAPABILITY_IAM --confirm-changeset --parameter-overrides AuthMode=Legacy ProfileAccess=OneHour
```

4. 重新整理 MCP 工具與應用程式的允許清單。確認 `/mcp` 有 `owner_profile`，舊 `/owner/mcp` 回 403，再移除舊資料連線。預設 `ProfileAccess=LegacyKeys` 保留舊行為。之後部署要保留 OneHour，回滾舊版或切回 LegacyKeys 可能重新開放原有憑證。啟用後，驗證器設定缺失或讀取失敗時拒絕新核准。

## 貼給代理

> 請私下呼叫 owner_profile，action 用 list。若需要驗證，只給我 approval_url 和 reference，保留 session 供後續工具使用，勿貼進聊天。等我確認後用 status 檢查。先不要讀取或修改資料。結束後呼叫 lock。

請在尚未授權時做初次測試。核對 HTTPS 網域、`/prod/oauth/profile`、代理名稱和核對碼。五分鐘內在網頁輸入六碼，同一個 30 秒時段只能成功一次。不要把六碼交給代理。申請時的操作不會由伺服器自動重播。核准後回原對話請代理繼續。已授權時呼叫 list 會讀取資料。

OAuth 依 grant 隔離，續期不延長一小時。共用同一 grant 的用戶端也共用權限。重複申請只保留最新連結。固定金鑰需由代理保留回傳的 session，後續連同金鑰使用。兩者一起外洩就可使用權限。不要把工具結果傳到共用紀錄。時間到後重新申請需省略舊 session。

## 提早結束與復原

代理可用 `lock` 結束本次權限。主人可在原管理電腦查看申請並依 id 撤銷。非 Windows 環境可透過原有 [管理 API](operations.md) 使用相同 action 與 id。

```powershell
.\client\owner.ps1 profile_sessions
.\client\owner.ps1 profile_lock -Id '<id>'
```

每個代理每日最多 60 次申請及 12 次六碼嘗試，頻道每日合計 40 次六碼嘗試。變更紀錄位於 WakeTable 的 PROFILE_AUDIT，記錄時間、欄位、版本及操作者，不含欄位值。遺失驗證器時先撤銷現有授權與申請，再由 AWS 管理員依原有程序輪替專用參數，核對新裝置。切勿記錄完整查詢字串、表單或授權標頭。
