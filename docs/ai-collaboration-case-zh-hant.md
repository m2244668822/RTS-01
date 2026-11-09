# RTS-01｜AI 協作作品集摘要

> 公開、去識別化版本。這一頁只記錄一個完整案例，保留可重用的工程方法；不公開私有 Runner 身份、主機路徑、原始 Actions logs、私有 commit 或認證資料。

## 案例範圍

這個案例驗證一筆受限的 agentic Inbox contract，是否能從隔離 checkout 經過 executor、bounded tests、Result writeback，最後完成遠端 readback。

這是一次完整閉環的公開摘要，不是 production certification，也不宣稱所有未來任務都會成功。

## 1. 原始模糊需求

原始需求可蒸餾為：

> 確認 unattended Runner 能取得正確 Runtime，找到可用的 headless executor，執行一個受限任務，通過測試，並安全回寫結果。

這句話不能用「任務看得到」或「Runner 顯示 online」代替。它至少包含六個問題：

1. Runner 是否真的接手？
2. Checkout 是否隔離且使用正確 Runtime？
3. 執行身份是否能讀取必要的 runtime 狀態？
4. Headless executor 是否真的被呼叫？
5. Result 是否通過 bounded validation 與 CAS 保護？
6. 遠端是否能讀回同一份 Result？

## 2. Agent 任務與驗收條件

### 任務拆解

1. 讀取 queued contract，固定 route、task path 與 revision。
2. 在隔離 Runner checkout 執行，不修改來源工作樹。
3. 驗證 Runtime pin、preflight 與 executor 檔案存在。
4. 在實際 unattended execution identity 下檢查 headless readiness。
5. 只執行這一筆 contract，禁止擴大任務範圍。
6. 執行固定的 bounded tests。
7. 只寫回指定 Result，使用 CAS guard 防止舊 contract 覆蓋新狀態。
8. 重新讀取遠端結果，建立完整 trace。

### 驗收條件

- checkout、Runtime preflight 與 executor readiness 都為 PASS。
- executor route 與實際呼叫的 runtime 元件一致。
- bounded tests 通過，失敗時保留錯誤證據。
- Result 只修改指定 Inbox task。
- 遠端 readback 的 Result revision 與本次執行一致。
- 沒有把單次成功升級成長期可靠性或 production readiness。

## 3. AI 第一版的具體錯誤

這裡的「第一版」是自動化 workflow 的第一版實作，不是把錯誤虛構成模型文字回答。

### 錯誤一：錯把 reused checkout 當成完整工作樹

第一版直接讀取 `.gitmodules`，但 reused sparse checkout 沒有物化該檔案，導致 checkout 在 task claim 前失敗：

```text
Cannot find path '.gitmodules' because it does not exist.
```

### 錯誤二：第一個修補的 revision/path 引用不正確

修補改成讀取 tracked blob 後，Windows PowerShell 的字串插值仍讓 `git show` 收到錯誤的 revision/path，出現：

```text
fatal: ambiguous argument '.gitmodules'
```

這兩個錯誤都說明：檔案存在於 repository，和本次工作樹能安全讀取，不是同一個命題。

## 4. 如何發現、退回與修正

1. **分離階段**：先確認錯誤在 checkout，沒有把它誤報成 executor failure。
2. **保留反證**：第二個修補再次失敗，因此沒有標記 PASS，也沒有重跑舊 contract 製造假成功。
3. **最小修正**：改用明確的 tracked revision/path 字串，再從 Git object 讀取 `.gitmodules`。

   ```powershell
   $gitmodulesSpec = "{0}:.gitmodules" -f $env:GITHUB_SHA
   $gitmodulesLines = @(git show $gitmodulesSpec 2>$null)
   ```

4. **低成本驗證**：先跑 workflow regression tests，再跑 Runtime executor tests。
5. **一次正式執行**：validation-only 通過後，才派發一筆完整 agentic contract。
6. **結果確認**：executor、Result writeback 與遠端 readback 全部對上，才結束案例。

## 5. 測試結果與可驗證成果

公開版只保留不含私人識別子的摘要：

- workflow regression tests：`7 passed`。
- Runtime executor tests：`15 passed`。
- checkout 與 Runtime preflight：`PASS`。
- unattended headless readiness：`PASS`。
- agentic executor：`PASS`。
- Result staging 與 CAS writeback：`PASS`。
- remote readback：`PASS`。
- 最終狀態：`INBOX_RESULT_PUSHED`。

![去識別化測試結果摘要](assets/ai-collaboration-verification.svg)

這張圖是由上述驗收結果整理出的公開證據卡，不是原始 Actions screenshot。原始 logs、主機名稱、服務身份、私有路徑與 commit 識別碼不進入公開 repository。

## 6. 人與 AI 的責任邊界

### 人負責

- 定義目標、範圍與停止條件。
- 授權執行環境與公開邊界。
- 決定哪些證據才算驗收成立。
- 在證據不足時拒絕把安裝或歷史 PASS 當成完成。
- 保留覆核、回退與停止權。

### AI／自動化系統負責

- 把模糊需求拆成 contract、executor、gate 與 publication stages。
- 從錯誤 log 找出最小可驗證修正。
- 執行 bounded tests、保留失敗證據、寫回 Result。
- 遵守 CAS、公開邊界與不擴大範圍的規則。

GitHub Actions 與 Runner 是執行基礎設施，不是需求決策者，也不是人的替代者。

## 7. 流程圖

```mermaid
flowchart TD
    A[模糊需求] --> B[queued contract]
    B --> C[Agent 分解與驗收條件]
    C --> D[隔離 checkout]
    D --> E[Runtime pin + preflight]
    E --> F[headless readiness]
    F --> G[agentic executor]
    G --> H{bounded tests}
    H -- 失敗 --> I[保留證據<br/>退回錯誤結論並修正]
    I --> D
    H -- 通過 --> J[CAS Result writeback]
    J --> K[remote readback]
```

## 證據邊界

這個案例證明一個受限 contract 可以完成一次可追溯閉環。它沒有證明連續多次派工、網路切換、服務重啟或 production environment 的長期可靠性。下一層驗收應使用同一組條件做低頻重複測試；否則最容易出現的誤判，是把單次 PASS 當成系統已經商品化。
