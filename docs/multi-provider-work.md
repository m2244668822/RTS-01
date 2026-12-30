# 多執行器工作流程

RTS-01 的工作佇列以本機 SQLite 保存任務、租約、事件和結果。Worker 取得租約後，在固定的執行範圍內工作。獨立稽核程式以唯讀方式核對事件、結果與產物。

## 接入方式

| Provider | 任務 | 執行範圍 |
| --- | --- | --- |
| `local` | `test` | 在指定 Git 提交的獨立 worktree 執行 Python unittest |
| `codex` | `edit-test` | Codex CLI 編修獨立 worktree，Runner 另行測試並保存 patch |
| `codex-structured` | `edit-test` | Codex 唯讀輸出結構化修改，Runner 只套用允許的既有檔案 |
| `ollama` | `edit-test` | 本機 Ollama 回傳結構化修改，僅能替換設定中列出的既有檔案 |
| `agent:名稱` | `edit-test` | 執行管理者設定的本機工具，使用固定 JSON 協定 |
| `github-actions` | `test` | 派送 GitHub 工作流程，核對指定提交與測試工作結果 |

使用 `--provider any` 時，第一個具備能力的 Worker 可以接單。需要可預測的執行器時，請指定 provider。任務只接受既有專案、完整提交 SHA 或 `HEAD`、固定的測試方式，以及有限長度的目標文字。

## 在本機執行

需求為 Python 3.10 以上及 Git。使用 Codex 或 GitHub Actions 時，另需已登入的 `codex` 或 `gh`。Ollama 需先啟動本機服務並安裝設定的模型。範例使用 PowerShell，從儲存庫根目錄執行。

```powershell
Copy-Item examples/rts01.local.example.json rts01.local.json
$job = (python -m src.rts01_work --config rts01.local.json --state .rts01-work submit --project rts01 --profile test --provider local | ConvertFrom-Json).job_id
python -m src.rts01_work --config rts01.local.json --state .rts01-work worker --provider local --job-id $job
python -m src.rts01_work_audit --state .rts01-work --job-id $job
```

範例設定的 `path` 相對於設定檔所在位置。可將它指向另一個 Git 專案，並設定相應的 GitHub 儲存庫和模型檔案範圍。工作基準會在送單時解析為提交 SHA。尚未提交的修改不會包含在 worktree 中。

Codex 編修範例

```powershell
$job = (python -m src.rts01_work --config rts01.local.json --state .rts01-work submit --project rts01 --profile edit-test --provider codex-structured --goal '改善指定函式並維持測試通過' | ConvertFrom-Json).job_id
python -m src.rts01_work --config rts01.local.json --state .rts01-work worker --provider codex-structured --job-id $job
python -m src.rts01_work_audit --state .rts01-work --job-id $job
```

`codex-structured` 和 `ollama` 只讀取並修改 `context_files` 列出的既有檔案。請先確認這些檔案可以交給模型。每檔上限 32 KiB，全部上限 64 KiB，最多 16 檔。Windows 上若 Codex 的寫入沙箱無法編修 worktree，可使用唯讀的 `codex-structured`。此路徑不支援新增檔案。需要較廣泛的編修時，可在沙箱正常運作的環境使用 `codex`。

改用 `--provider ollama` 時，橋接程式僅連線至 `127.0.0.1`，會拒絕已標示為遠端的模型。模型和本機服務仍須由操作者確認可信。這個介面不會自動下載模型。

成功的編修會將 patch 寫入 `.rts01-work/runs/<attempt-id>/changes.patch`。對應 worktree 保留在同一目錄的 `workspace`。Runner 不會提交或推送修改。請先檢查 patch 和測試範圍，再決定是否套用。工作目錄可能含有程式碼和任務文字，請限制存取。

## 常駐 Worker

```powershell
./scripts/run-rts01-worker.ps1 -Provider codex-structured
```

可在不同終端啟動多個 Worker。它們必須使用相同的本機 `--state`，SQLite 以交易協調接單。Windows 開機自啟或程序重啟可由作業系統的服務管理工具配置。此專案不會自行安裝服務。使用同一個資料庫路徑的程序應位於同一台主機，請勿把 SQLite 放在網路共享磁碟上供多台主機同時操作。

## GitHub Actions

`rts01-work.yml` 必須先存在於 GitHub 預設分支，且設定的 `workflow_ref` 必須指向含有該工作流程的分支。目標提交也必須已存在於設定的 GitHub 儲存庫。登入的 `gh` 身分需要派送工作流程及讀取執行結果的權限。

```powershell
$job = (python -m src.rts01_work --config rts01.local.json --state .rts01-work submit --project rts01 --profile test --provider github-actions | ConvertFrom-Json).job_id
python -m src.rts01_work --config rts01.local.json --state .rts01-work worker --provider github-actions --job-id $job
python -m src.rts01_work_audit --state .rts01-work --job-id $job --live
```

執行 GitHub Worker 會向設定的儲存庫派送工作流程，產生遠端執行紀錄。工作流程以唯讀內容權限執行，並核對測試提交。Runner 會保存派送識別碼與工作流程提交，透過 GitHub 回讀執行結果。只有遠端完成且指定測試步驟成功才會標記 `verified`。

## 中斷與稽核

```powershell
python -m src.rts01_work --config rts01.local.json --state .rts01-work recover --job-id $job
```

只有過期的執行中租約可復原。一般任務會建立一個連結的後繼任務，重複復原會回傳同一個後繼 ID。遠端派送若已記錄意圖，任務會停在 `blocked`，以避免不確定時重複派送。可用下列命令重新查詢既有派送。

```powershell
python -m src.rts01_work --config rts01.local.json --state .rts01-work resume --job-id $job
```

若 GitHub 無法找到既有執行，任務仍可能保持阻擋。請先在 GitHub 確認派送情況，再決定是否建立新任務。過期本機 Worker 的舊租約不能發布結果。

稽核報告中的 `receipt_sha256` 可存到獨立可信位置。之後用 `--expected-sha256` 比對。GitHub 任務可加 `--live` 再次向 GitHub 讀取執行資訊。稽核能檢查資料一致性和已記錄的證據，無法證明需求語意正確。若資料庫與雜湊都由同一方控制，未外部保存的收據也不能證明資料未被重寫。

## 其他工具

在私人設定檔的 `agents` 中加入名稱與固定的 `argv`。第一項必須是執行檔的絕對路徑。必要環境變數可透過 `pass_env` 明確允許。Worker 不會把目標文字拼進 shell 指令。

工具從標準輸入讀取 JSON，並在獨立 worktree 內修改檔案。輸入包含 `protocol` 值 `rts01.agent.v1` 和 `goal`。成功時標準輸出必須只有下列 JSON，並以結束碼 0 離開。

```json
{"protocol":"rts01.agent.v1","status":"completed"}
```

以 `--provider agent:名稱` 送單和啟動 Worker。工具本身必須可信，且不得提交、推送或自行呼叫外部服務。worktree 與環境變數篩選不構成完整的安全沙箱。測試也會執行目標儲存庫的程式碼，請只接入可信專案。

## 測試

```powershell
python -m unittest discover -s tests -v
```

真實模型測試預設關閉。設定 `RTS01_LIVE_CODEX=1` 或 `RTS01_LIVE_OLLAMA=1` 後，可對測試用的暫存 Git 專案執行對應測試。Codex 可能使用已登入帳號的模型服務，請先確認使用費用與資料處理方式。一般測試使用模擬的外部介面，不會派送 GitHub 工作流程。
