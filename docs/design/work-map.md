# Work map v1 · 工作地圖

[English](#english) · [繁體中文](#繁體中文) · [HTTP / MCP](#http-and-mcp)

## English

**Available in Connector 0.2.24.** [Open the map](../getting-started.md#check-yesterdays-merges-and-pick-up-work)
to check deliveries and open work. **Yesterday → PRs merged** lists merges during that day.
**Where to pick up** shows current blockers, PRs awaiting merge and topics idle for at least 72 hours.
Expand a topic to check its sources and next step. A merged PR may still have pending acceptance.
Work approval and a verified deployment each need separate evidence.

### Scope and handoff

Python Connector owns the Work records, permissions and counts. The Dashboard reads a snapshot from
one Central. **Work map** covers active projects bound to your visible PM workspaces.
**Workspace map** narrows it to one workspace. The same Work ID in two workspaces appears once
with two destinations. Different IDs stay separate even if the titles or checkout paths match.
The embedded BAT selector must resolve to one authorized project and workspace through the configured
host fingerprint, profile, workspace and repository binding. An ambiguous match fails closed.

Use **Handoff preview** beside the destination. Check the reasons under **Resume original session**,
**New work from checkpoint** and **Cross-agent handoff**. A rotated session cannot stand in for the original.
A verified checkpoint may still be usable. **Copy prompt** and **Copy summary** put the selected text on
your clipboard. Review names, blockers and instructions before sharing. Preview sends no message,
runs no Git command, starts no work and leaves HEAD unverified. Recheck host, workspace, repository,
worktree, HEAD and permissions in the existing workflow before continuing. Manual resources stay read-only.

### Evidence and coverage

- **Confirmed** means that the original managed turn has evidence for a fixed, delivered candidate SHA.
  This can come from verified batch execution evidence or a correlated original turn and matching publication
  receipt. It does not establish who wrote the code. A turn-end HEAD alone is **Inferred**.
  A branch, timestamp, author or selected excerpt plus SHA cannot confirm delivery.
- When linking a newly observed manual session in Work, choose **Session purpose** and **Started (local time)**
  together, or **Link without classifying**. A classified link pins that session generation.
  The supplied purpose and time can place it in a cohort. They cannot prove a commit.
  Old links without these facts remain unclassified. External history excerpts provide context only.
- Board's authorized GitHub sync supplies PR dates and commit membership. Map reads use saved metadata.
  A provider origin, repository ID and exact SHA connect a candidate to a PR. Its final commit list can
  preserve the link after squash. A rewritten SHA needs fresh proof. A closed, unmerged PR stops at PR.
- **PR data out of date** and **Partial results** limit what the totals can tell you. Check the timestamp,
  binding, permissions and sync status. A read examines up to 500 Work bindings. A sync considers up to
  500 PRs and verifies at most 250 commits per PR. On first sync, the most recent 31 days of closed PR dates can contribute to activity without
  importing old cards or fetching their commit lists. Older closures may be outside coverage.
  After access changes, refresh the map. Each new read rechecks membership and source visibility.

### Reading the numbers

**Delivery activity** counts distinct confirmed candidates by evidence time, and PR openings and merges
by event time. **Development funnel** follows distinct coding sessions that began in the selected period.
Each session counts once per confirmed stage within 14 × 24 hours of its start. Younger starts stay in
**Still observing**. **Progress so far** shows their provisional counts separately.
The default **Last 7 days** therefore has no mature starts. Select **Last 30 days**
or **All time** to inspect them. Research, missing data and mature sessions without a confirmed commit
are shown separately. Click a count to inspect the underlying records.
With an agent filter, PR traffic requires a confirmed candidate from that agent.
The topic still shows evidence from other contributors.

For example, two starts deliver different verified commits to one squash-merged PR. A third coding
session shares the branch without proof and a fourth is research. Once all windows close, the funnel
is **3 → 2 → 2 → 2** if both deliveries and the merge were in time. If one older PR also merged during
the period, activity shows **1 opened, 2 merged**. Neither number settles acceptance or deployment.

Model comparisons and offline weekly or annual HTML/CSV reports are planned for v1.1.
Unknown model versions, human turns or interventions stay unknown. Agent names and configured defaults
cannot identify the model that actually ran.

## 繁體中文

**Connector 0.2.24 已提供。** [開啟地圖](../getting-started.zh-TW.md#看昨天合併了什麼再選今天要接的工作)，選「昨天」→「已合併 PR」，就能查當天合併的紀錄。
「今天接哪件工作」會優先列出目前阻塞、待合併及至少 72 小時未更新的主題。展開主題可看來源與下一步。
PR 合併後，驗收可能仍未通過。工作核准和部署成功也各自需要證據。

### 範圍與接續

Python Connector 管理工作紀錄、權限和統計。Dashboard 一次讀取一個 Central。
「工作地圖」涵蓋可見 PM 工作區已綁定且未封存的專案。「工作區地圖」只看單一工作區。
同一個 Work ID 在兩個工作區只算一個主題，保留兩個入口。即使標題或路徑相同，不同 ID 仍分開。
BAT 內嵌入口會透過主機指紋、profile、工作區與儲存庫綁定，核對唯一獲授權的專案和工作區。無法唯一辨識時停止載入。

在目標工作區旁點「接續預覽」，查看「原生續談」、「從檢查點建立新工作」及「跨工具摘要交接」的可用原因。
原工作階段輪替後，不會拿新階段代替。若有經核對的檢查點，仍可評估從固定版本接手。
「複製提示詞」與「複製摘要」會把內容放到剪貼簿，分享前請檢查名稱、卡點和指示。
預覽不發訊息、不執行 Git、不啟動工作，也未核對目前 HEAD。接手前仍須透過原流程核對主機、工作區、儲存庫、工作樹、HEAD 和權限。手動工作階段與工作樹維持唯讀。

### 證據與涵蓋率

- 「已確認」代表託管工作的原始回合有固定候選版本的交付證據。依據可以是經核對的批次執行紀錄，或能對應原始回合的固定成果及發布收據。作者歸屬仍未核對。只有回合結束時的 HEAD 屬於「推測」。同分支、時間接近、作者名稱或自選對話摘錄配上 SHA，都不足以確認交付。
- 在工作中新增已觀測的手動工作階段連結時，一併填「工作階段用途」與「開始時間（本地）」，或選「僅連結，暫不分類」。分類會固定當時的工作階段身分。用途與時間可用來分組，無法證明 commit 歸屬。缺少這些資料的舊連結維持未分類。外部歷史摘錄僅供參考。
- 看板已授權的 GitHub 同步提供 PR 日期與 commit 清單。地圖讀取已保存的資料，以來源站台、儲存庫 ID 和完整 SHA 核對關聯。squash 後可由 PR 最終清單追溯。改寫 SHA 後需重新取得證據。關閉但未合併的 PR 最多只計到 PR 階段。
- 看到「PR 資料過期」或「資料不完整」時，先核對時間、綁定、權限與同步狀態。每次查詢最多檢視 500 個工作綁定，每次同步最多納入 500 個 PR，每個 PR 最多核對 250 個 commit。首次同步會從既有看板資料取得最近 31 天關閉的 PR 日期，不會因此匯入舊卡或另查 commit。較早關閉的 PR 可能不在同步範圍。權限變更後請重新整理，每次查詢會重驗成員資格和來源可見性。

### 解讀數字

「交付流量」按證據時間統計不重複的已確認候選版本，按事件時間統計開立和合併的 PR。
「開發漏斗」追蹤選定期間開始的開發工作階段。從各自開始起算 14 × 24 小時，每個起點在各確證階段最多計一次。
未滿期的另列「觀察中」。若有「目前進度」，其中的暫計數字仍會變動。預設「最近 7 天」沒有滿期樣本，可改選「最近 30 天」或「全部期間」。
純研究、資料缺失、已滿期但未確認 commit 的工作階段分列。點數字可查看明細。

例如，兩個工作階段各交付一個已確認的 commit，進入同一個 squash 合併的 PR。第三個開發工作階段僅在同分支，第四個為純研究。
若交付和合併都在各自期限內，觀察期滿後漏斗為 **3 → 2 → 2 → 2**。若另有一個先前開立的 PR 也在當期合併，流量為**新開 1、合併 2**。驗收與部署仍需另查。

篩選代理後，PR 流量只計入該代理有確證的候選版本。主題仍保留其他參與者的證據。

模型比較與離線週報、年報的 HTML／CSV 匯出規劃於 v1.1。缺少實際模型版本、人工指示輪數或接手紀錄時保留未知，不用代理名稱或預設模型代填。

## HTTP and MCP

Both reads require `observe` and current source access. 兩個查詢均須有 `observe` 與現行來源權限。

| HTTP | MCP | Parameters / 參數 |
| --- | --- | --- |
| `GET /api/v1/pm/work-map` | `pm_work_map` | Optional / 選填 `workspace_id`, `project_id`, `agent`, `period`, `timezone` |
| `POST /api/v1/pm/work-map/handoff-preview` | `pm_work_handoff_preview` | `workspace_id`, `work_item_id`, optional / 選填 `locale` (`en` or `zh-TW`) |

- `period` ∈ `yesterday`, `week` (Monday / 週一起), `last7` (default / 預設), `last30`, `all`.
  IANA `timezone` defaults to `America/New_York`. Dashboard 使用紐約時間。Dates use Unix seconds and
  a half-open interval `[from, until)` / 時間採 Unix 秒，含起點、不含終點。
- Read the same response for `projects[].topics[]`, `flow`, `cohort.drilldown` and `coverage`.
  Keep `snapshot_id`, `rules_version` (`funnel_v1`), `as_of`, `period`, `timezone`, `from` and `until` together.
  專案、流量、漏斗與涵蓋率應來自同一份回應，並一併保留快照識別、口徑版本、截止時間與查詢期間。
- Embedded HTTP requests can also supply `bat_scope`. The selector grants no access.
  內嵌 HTTP 可另帶 `bat_scope` 限縮範圍，該值不授予權限。
- Separately, `work_item.link` requires `manage`. Classifying a new `kind=session` link also requires
  `observe` and the pair `session_kind` (`coding` or `research`) and `started_at` (Unix seconds).
  新增連結另需 `manage`，若分類則還須 `observe` 並同時提供用途及實際開始時間。
