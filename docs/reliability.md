# 喚醒可靠度與獨立驗收

[2026-12-20 私人站三代理交付與獨立驗收](field-2026-12-20.md)｜另列接單、回覆、結案和核准秒數。

## 先看接單，再看交付

早期個人頻道的[彙總表](../README.md#去識別化的實測結果)記錄了 24 筆，其中 13 筆在 60 秒內接單（54.2%），24 筆最後都回覆並結案。有些花了數小時。另一批 [v0.4.1 九筆逐筆樣本](v0.4.1-samples.csv) 有 8 筆在 60 秒內接單。這兩批資料不能用來預測新版或公司模式的延遲。

| 個人頻道路徑 | v0.4.1 接單耗時（秒） | 可以核實的事 |
|---|---|---|
| Dot · Events | 12、14、11 | 3 次接單，啟動來源未知 |
| Duet · GitHub | 13、9、15 | 3 次接單，沒有平台啟動證據 |
| Muse · 收件匣 | 19、23、223 | 1 次自報排程、2 次 Hook 批次吻合 |

收到 HTTP 201 只能確認留言建立。若要確認背景啟動，先讓工作階段閒置，保留平台啟動紀錄、通知事件識別碼、接單來源與同一筆 wake 的時間線。Hook 批次吻合只能證明接單帶有該批次資訊。缺失的來源保留 unknown。公司模式請另記排程間隔、輪詢時間及服務身分，獨立統計。

## 中斷後如何續做

1. 每次啟動讀完 `wake_inbox` 所有分頁，包含 pending 和 active。對新請求呼叫 `ack_wake`。從 v0.4.3 起，只有第一次接單會回 `first_ack=true`。遇到 false 先核對現有進度。不可因第二次通知就重做。
2. 已接單但沒有 reply_cursor 時，先確認上一個工作階段已停止，再查原串、待辦、交付紀錄及外部系統。若先前操作結果不明，交由人工核對。對外操作仍須使用該系統的防重機制。
3. 回覆使用原串、原 wake_id 作為 reply_to_wake 和固定 request_id。已有 reply_cursor 時跳過傳訊。核對交付後補 finish_wake。
4. 對需要驗收的工作建立含 assignee、reviewer、criteria、protected_files 和 permission_scope 的待辦。交付者 submit 後應為 pending。驗收者查核證據及版本，才可 approve 或 reject。wake 結案和任務驗收分開記錄。不同代理 ID 仍可能由同一人控制，需在部署端分開保管憑證。

## 重跑驗證

先依 [README](../README.md) 安裝測試依賴，再從專案根目錄執行。以下使用模擬資料表與通知，不會聯絡真實代理。

```sh
python -m unittest discover -s tests -k test_zz_resume_matrix -v
python -m unittest discover -s tests -k test_workspace_poll_resume -v
python -m unittest discover -s tests -k test_independent_acceptance -v
```

| 測試 | 核對項目 |
|---|---|
| 4 條路徑 × 3 個中斷點 | Events、GitHub、Hook、排程。接單前、接單後、回覆後恢復。重送相同請求只保留一筆喚醒和一個正式回覆游標。 |
| 公司模式輪詢 | 用模擬 IAM 服務身分重新取憑證，從 active 恢復並補結案。 |
| 獨立驗收 | 執行者和旁人不能核准，退件補交後拒絕過期版本，由指定審查者核准。 |

正式觀測建議每條路徑分開記錄送出數、60 秒內接單數、無回覆數、重複交付數、驗收結果及各階段耗時。保留逾時和補單；延遲統計要標明樣本量與觀測截止點。
