# 課堂搶答

## 本機啟動（Windows PowerShell）

### 1. 切換到專案資料夾
從其他位置開啟 PowerShell 時，先執行：

~~~powershell
Set-Location -LiteralPath '(專案位置)'
~~~

若專案放在別處，請使用含有 requirements.txt 的資料夾路徑。指令找不到 .\.venv\Scripts\python.exe 時，先用 Get-Location 確認所在位置。

### 2. 首次安裝或修復 Python 環境

首次安裝需要 Python 3.11 以上版本。若專案尚未有 .venv，執行：

~~~powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
~~~

如果 .venv 已存在且可以正常啟動，直接進到下一節。如果 .venv 的 Python 可以執行，但啟動時出現 ModuleNotFoundError: No module named '_cffi_backend'，或更換 Python 版本後套件無法載入，請用目前的虛擬環境重新安裝：

~~~powershell
.\.venv\Scripts\python.exe -m pip install --force-reinstall -r requirements.txt
~~~

若搬移資料夾後連 .venv 的 Python 都無法啟動，先將舊的 .venv 改名備份，再執行首次安裝指令。

### 3. 設定老師密碼並啟動

在同一個 PowerShell 視窗執行：

~~~powershell
$env:QUIZ_SECRET_KEY = & .\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
$env:QUIZ_TEACHER_PASSWORD = Read-Host "請設定老師登入密碼"
.\.venv\Scripts\python.exe -m flask --app quiz run --host 127.0.0.1
~~~

出現密碼提示時，輸入自行設定的密碼並按 Enter。看到 Running on http://127.0.0.1:5000 後，用瀏覽器開啟該網址，在老師區輸入同一個密碼。使用期間請保持 PowerShell 開啟，停止時按 Ctrl+C。開新 PowerShell 視窗後，需重新設定這兩個環境變數。

活動資料只存在伺服器記憶體中，重新啟動後會清空。每個瀏覽器分頁各自登入；要同時模擬老師和兩個學生組別，請開啟三個分頁。

## Google Sheets API 設定

登入和建立組別可直接在本機試用。匯入學習單與寫回答案需要 Google Sheets API 和服務帳戶。

服務帳戶是搶答系統在 Google 上的身分。它的電子郵件通常以 @iam.gserviceaccount.com 結尾。共用試算表時填這個電子郵件。JSON 檔是系統登入該身分的憑證。試算表網址則貼在老師頁面的匯入欄位。

### 1. 啟用 API 並準備服務帳戶

如果團隊已啟用 API，且你有服務帳戶的電子郵件與對應的 JSON 檔，可以直接到下一節。

1. 在 [Google Cloud Console](https://console.cloud.google.com/) 選擇或建立一個專案。
2. 確認上方顯示正確的專案，搜尋「Google Sheets API」，進入後按「啟用」。
3. 到「IAM 與管理」→「服務帳戶」，建立服務帳戶，例如 quiz-sheets。只需要讀寫指定的試算表時，可跳過選填的專案角色。
4. 回到服務帳戶清單，複製該帳戶的「電子郵件」欄位。
5. 點進同一個服務帳戶，選「金鑰」→「新增金鑰」→「建立新金鑰」，選擇 JSON 並下載。將檔案保存在專案資料夾外，請勿上傳到 GitHub 或聊天。

[Google 官方服務帳戶與金鑰說明](https://developers.google.com/workspace/guides/create-credentials#service-account)

### 2. 共用試算表

用自己的 Google 帳號打開要匯入的試算表，按右上角「共用」，貼上服務帳戶的電子郵件，選擇「編輯者」並確認。一般存取權可保留「受限」。每份要寫回的試算表都要分別共用。

[Google 官方試算表共用說明](https://developers.google.com/workspace/guides/create-credentials#access-google-workspace-files-directly-with-a-service-account)

### 3. 在 PowerShell 設定憑證

在啟動 Flask 的同一個 PowerShell 視窗，先把第一行換成下載的 JSON 檔完整路徑，再執行：

~~~powershell
$env:GOOGLE_APPLICATION_CREDENTIALS = 'C:\path\to\service-account.json'
Test-Path -LiteralPath $env:GOOGLE_APPLICATION_CREDENTIALS
~~~

顯示 True 代表檔案路徑存在。顯示 False 時，請確認 JSON 的實際資料夾與檔名。設定後，依上方「設定老師密碼並啟動」的步驟啟動 Flask。如果 Flask 已在執行，先按 Ctrl+C，再在同一個視窗設定憑證並重新啟動。

登入老師頁面，建立活動並貼上試算表網址，按「讀取試算表」。系統依網址中的 `gid` 選擇工作表；沒有 `gid` 時讀取第一張。編輯權限可在測試活動結束後，透過寫回測試表確認。

## Guided Notes 準備與操作

1. 完成上方 Google Sheets API 設定，並將要匯入的試算表共用給服務帳戶。
2. 老師先按「建立活動」，新增組別並把六位數活動代碼提供給學生。學生輸入代碼、選組並填暱稱。開始前可以換組，開始後鎖定組別。老師可以查看各組在線成員。
3. 準備原版學習單時，保留同一列上的「題號」「題目」「作答」標題。單題寫回作答格或其合併範圍的左上角。題組可在作答區使用「（1）」「（2）」等獨立標籤，系統會定位右鄰格。若右鄰與標籤同一合併格或超出表格邊界，答案會接在標籤後。舊格式仍可在每個單題答案格使用相異的 `{{Q1}}`、`{{Q2}}` 等標記。
4. 老師輸入 Google Sheets 網址或 ID，依 `gid` 載入工作表；未指定時使用第一張。匯入後確認總題數、缺號提示，以及每題的題號、題型和填空數，再按「開始搶答」。每場需設定 2 至 20 組。學生需一次填完題組的所有答案。搶答中，每題只顯示本組的「未作答」或「已提交」。先送與晚送的有效提交都會顯示「已提交」，重新整理仍會保留該狀態。勝出組名與答案會在活動結束後公開。
5. 老師按「結束搶答」並確認後，學生才會看到勝出組名和答案。老師可對最近一場曾開始且已結束的活動按「寫回學習單」並確認，或按「下載 CSV」。重複寫回會覆寫原位置。

## 自動測試

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
