# Proposal

## Why

將老師收回紙本學習單、學生上台寫答案的課堂活動改成線上分組搶答，縮短操作時間，並將優勝答案留在原學習單。

## What Changes

- 建立可在本機操作的老師端與學生端，支援老師開啟和結束搶答、各組送出答案，以及所有端同步活動階段。
- 每題由最早成功送出答案的組別勝出。老師可查看作答進度，學生可在活動結束後查看結果。
- 從 Google Sheets 匯入單題 Guided Notes，依標記辨識題數與填空位置，將優勝答案寫回原表。
- 第一版以核心流程為範圍。題組、CSV 與公平性加分機制留待後續評估。完成核心流程後，再與 SpecKit 組的功能清單比對。

## Capabilities

### New Capabilities

- `guided-notes` 承擔學習單辨識、題目匯入及優勝答案寫回。
- `quiz-session` 承擔活動階段、分組作答、搶答順位與結果可見性。

### Modified Capabilities

## Impact

專案將新增本機 Web 應用程式、測試及操作說明，並使用 Google Sheets API 存取授權的學習單。
