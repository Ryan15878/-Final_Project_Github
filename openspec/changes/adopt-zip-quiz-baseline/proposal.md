# Proposal

## Why

本機版與 GitHub ZIP 在活動管理、即時更新及寫回流程有版本差異。以 ZIP 為基準可對齊兩組操作，並補齊老師核對匯入結果所需的資訊。

## What Changes

- 採用使用者提供的 `-Final_Project_Github-main.zip` 應用程式基準，包括分頁身分、記憶體活動資料、伺服器推播、2 至 20 組限制、依 gid 選表、提交者暱稱及寫回資格。
- 老師匯入後逐題看到題號、題型與填空數，保留總題數與缺號提示。
- 搶答中學生送出後只看到本次是否成功，活動結束後才公開勝出組名與答案。前端與後端遵守相同的公開時機。

## Capabilities

### New Capabilities

- `quiz-zip-baseline` 涵蓋採用 ZIP 應用程式行為、老師匯入題目清單及學生可見性例外。

### Modified Capabilities

## Impact

影響 Flask、資料庫預設值、前端、測試與操作說明。ZIP 中編入的虛擬環境及本機暫存檔不屬於應用程式來源。既有 OpenSpec 變更保留其驗收紀錄，相關重疊條文須在封存或同步前核對。
