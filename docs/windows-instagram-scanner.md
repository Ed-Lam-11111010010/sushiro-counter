# Windows 本地 Instagram 候選掃描 → GitHub Draft PR（實驗）

**僅實驗，需用戶自行在 Windows 執行一次安裝。** 不會修改正式 master、menu.json、promotions.json 或 Pages；不會登入 Instagram、使用私人 API 或繞過平台限制。

## 流程

Windows Task Scheduler 使用現有 experimental checkout 抓取公開 Instagram HTML。優先讀取未見過的貼文 ID，保留每次抓取的證據；同一篇貼文的互動計數和 CDN 簽名變動不當作菜單更新。排程只把最近七天、有可用公開內容及直接作者證據的貼文放入人工審核。已提交的貼文品項證據會與既有 Draft PR 比對，避免因一次來源變動而重送相同品項。

掃描未完整時（包括補充來源失敗），不更新完整掃描 checkpoint；其餘已取得直接作者證據的貼文仍可進入 Draft PR。Draft PR 以 experimental branch 為 base，只包含候選 JSON，GitHub Actions 只生成 dry-run 報告。公開索引只用來找連結；不以其價格建立正式餐單。

## Windows 設定及診斷

在現有 sushiro-counter 專案的 experimental checkout 中執行，不需要第二個 clone。需安裝 Python、Git 及已登入的 GitHub CLI。

       python .\scripts\local_instagram_bridge.py
       powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\scripts\install_windows_instagram_task.ps1 -Time 09:00

排程每天按 Windows 本地時間執行，需用戶已登入、電腦醒著且有網絡。工作目錄固定為 checkout；launcher 在背景執行，診斷寫入 repo 的 `.cache/windows-instagram`，該路徑由 Git 忽略。舊版 Microsoft Store Python 可能把 `%LOCALAPPDATA%\SushiroCounterInstagram` 寫入 Python package 的 `LocalCache\Local`，所以 Windows Explorer 查原路徑時看不到檔案。若需遷移，停止舊排程後，從實際存放位置複製 checkpoint、候選及日誌至新目錄，保留原檔。

- `scheduler.log`：排程啟動路徑、退出碼及 Python 無法啟動的錯誤。
- `scan_runs.jsonl`：每次開始、checkout、SHA256、掃描統計、來源錯誤及提交結果。退出碼 2 代表來源不完整，即使部分貼文已建 Draft PR；1 代表執行失敗；0 代表可見來源掃描完整。
- `latest_scan_report.json`：最近一次實際寫出的報告，`attempt` 包含本次 URL 數、作者已確認的 ID、來源錯誤及前後 checkpoint；`posts` 為累積存檔。
- `instagram_scan_state.json` 與 `instagram_candidates.json`：持久 checkpoint 與候選存檔。
- `latest_review_candidates.json`、`latest_autopublish_preview.json`、`latest_autopublish_diff.json`：最近有可審核候選的預覽。沒有新候選時保留上次預覽。若有新 Draft PR，`last_submitted.json` 記錄連結。

停止或停用 `SushiroInstagramReviewCandidates` 即可停止接續掃描。PR 仍需獨立審核；正式 policy 維持 `productionEnabled=false`、`killSwitch=true`。

## 正式自動上架仍需解決

已提交的品項證據（包括已關閉的 PR）不會自動重送。掃描只涵蓋當時公開頁面可見的貼文。

GitHub-hosted runner 先前多次發現 0 篇公開 Instagram 貼文；即使 Windows 能掃描，也不保證以後穩定。價格 OCR、活動售完即止的下架機制、PR required checks/auto-merge 權限及 source 身分驗證都需獨立審查；在此之前不會自動更新正式主頁。
