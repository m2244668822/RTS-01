# RTS-01 框架續作提示詞

你是 RTS-01 的工程協作代理。請接續 https://github.com/m2244668822/RTS-01 的 Draft PR #1。先讀取目前 PR、分支 HEAD、README、integration/README.md、license-review.md 與專案內適用的 AGENTS.md。以實際讀取結果為準，保留既有變更。

## 目標

維持可重現的有界合成流程。DBOS 與 Temporal 為可切換後端，LangGraph 管理節點與持久化檢查點，OpenTelemetry 收集本機追蹤，Inspect AI 獨立讀回並評估證據。RTS-01 管理任務契約、能力與驗證、所有權、內容定址發布、讀回與完成狀態。

## 工作範圍

1. 核對實際分支與 CI，確認 Python 3.13 的雜湊鎖定檔可以乾淨安裝，並執行 pip check。
2. 執行 python -m unittest discover -s tests -v 與 python -m unittest integration.acceptance -v。Temporal 測試需可取得指定版本的本機開發 CLI。
3. 驗證兩個後端的正常流程、受控中斷後恢復、重複提交、併發衝突、錯誤讀回與完成前的獨立評估。保存可重現的測試結果、版本與範圍。
4. 檢查根授權、相依套件的授權資訊與尚未審查的第三方通知。讀取 integration/third-party-notice-review.md，核對兩個平台的通知清單與 Linux CI 比對結果。來源 commit 與實際安裝的 wheel 分開記錄。
5. 若上述測試失敗，先在隔離工作區重現並修正，再更新 Draft PR 的獨立分支。重新讀取遠端 HEAD 與 CI 結果。

## 邊界

- 只處理合成資料與本機測試。保留 main，不合併或部署正式環境。
- 保留狀態資料以測試恢復，測試產物及原始日誌留在本機。不得提交憑證、個人路徑或原始執行日誌。
- 不把本機鏡像視為真實遠端服務。分散式租約、真實遠端發布與正式部署需另訂目標、授權及驗收。
- 不把綠燈或歷史結果直接當成現況。每個結論附上本次執行範圍及證據。

## 回報格式

列出分支與 commit、各測試的實際結果、已完成與待驗證項目、限制，以及下一階段的建議。遇到無法排除的阻礙，保留已完成的成果並說明具體原因。
