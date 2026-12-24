# Relay 與固定 fan-out 的中央操作

依同一產品的 [legacy mutation 盤點](legacy-mutation-audit.md)、[operation／Task Service 合約](operations-unification.md)
及[產品澄清](../product/realignment-v2.md)。本切片先收斂 relay，再延伸固定 fan-out；不導入新 queue、schema step 或 user_version。

跟隨 BAT 應用程式設定檔時，若步驟的呼叫拋出 `ProfileOutOfStep`，該次連線尚未送出任何訊框，
但這不能證明同一步驟較早的訊框沒有生效。若該步驟的 `external_refs["<step>_sent"]` 不是 `true`，
且同一步驟較早的寫入訊框都有有效回覆（包括主機以 `invoke-error` 拒絕）、結果也未判定為不明，
步驟和操作都以設定檔的原始代碼（如 `PROFILE_DRIFT` 或 `PROFILE_MISSING`）結束為 `failed`。
同一步驟先前已完成的外部作用仍記在 `operation_steps.effects`。已標記送出、同一步驟較早的寫入訊框
沒有有效回覆或結果不明（處理程式自行接住後再呼叫亦同），或查回時才遇到設定檔拒絕，
仍按原本的 `uncertain` 規則查回，不重送。

## 第一片：session.relay

Canonical action `session.relay` 使用 `operate`。target 保留 caller 原始 `host`，另有 `session_id` 或
`workspace`（兩者並存時 session 是目標、workspace 是明示脈絡）。params 保留 `message`、`channel`、`thread`、
`earlier`、`brief`、`request_fanout`、`max_items`、`queue`、`start_if_missing`。preconditions 可有
`control_version`。`start_if_missing=true` 同時需要 `start`，包括 replay／resume／cancel；不得在保存後用
同 actor 的較小 scope credential 取得新的啟動權限。不存在 writable session 且未指定 fallback 時，保留
`sent=false`／`no_session`／`read_only` 結果，絕不寫人工 session。

Legacy `session_relay` 與 `batc relay` 只進入已存在中央 owner，保留 confirm、read-only、原始字句與參數。
不 autostart daemon，不 direct Fleet fallback。named key 在動態 session 選擇、transcript 或 rendering 前
重播原操作；no-key 每次新 operation，public key=null／idempotency_enabled=false，storage sentinel 不外洩。
只允許相容 adapter 使用 no-key；raw HTTP operation 仍要求顯式 key。dry-run 使用 observe，只回讀取／渲染，
不建立 operation；它不是永久 preview token，也不使下一次 apply 免除重新確認目標的必要。

`relay.resolve` 只讀並保存正向選擇 receipt：完整 session ID、當時 registry creation／owner binding、runtime
與 workspace identity、rendered text、text digest、原文與 brief、選定 send／new-start／refusal 分支。caller 的
literal request 不被改寫。未完成的純讀取可再讀；已有 receipt 永不重新挑最近 session、較新訊息或另一個 workspace。
Explicit session prefix 僅允許既有至少六字元唯一解析；之後每個 effect 只使用 exact full ID。

一個 parent 最多建立一個既有 canonical `session.send` 或 `session.start` child。child insert、parent／child
link 與 local effect receipt 在同一 journal transaction；其 scope 來自 parent admission 保存的原 caller，
actor／entry 不冒用 admin。child 使用私有無 key identity，不把內部 recovery key 冒充 client key。啟動 fallback
仍是獨立 Codex/worktree，不能把 task-owned 或人工 session 當成新 session 採用。

Send child 仍由既有 TaskCoordinator 建立原 command／FrameGuard。每個尚未送出的 resume/send frame 前重查
parent 固定 incarnation／task owner、task version、resource／cleanup／confinement gates；awaiter 結束後再同步
重查原 guard。新增 parent hook 不取代 Task FrameGuard。Start child 沿用既有 worktree／start／tab／prompt
各個 intent／receipt、capacity／registry claim 與 confinement；parent 固定 workspace/source 與 child plan 必須相符。
Positive completed receipts 先於現行 policy／runtime 的新檢查；未知 reply 只由原 child 的 readback 判定，不重送。

Parent 結果包含固定 rendered text、selection、child operation ID/status/reason 與完整原 receipt。只有 child 正向
證明 initial prompt 已接受才 `sent=true`；未完成／未知為 null，沒有證明的副作用不能包成 succeeded。busy／quota／
manual refusal 的既有說明仍保留。Parent cancel 不把仍有 sent/unknown child 的操作直接 terminalize：先要求原 child
停止未送出工作、保留其 receipts／claims，再回報有待對帳的 outcome。resume 不建立第二 child、不換 target/text。
Child 不能在原 parent 已 cancelled 之後透過直接 resume 偷跑。

## 下一片與尚未涵蓋

固定 fan-out 將使用同一個 narrowly allowlisted parent/child contract，但必須保存原 plan block、exact items/text、
workspace/source、每個 child ID。只在每個 child 正向完成且原 planner incarnation 仍符合時，執行獨立 stop receipt；
worktree 交既有 reviewed cleanup，未知 child 不視為完成，不從新 transcript 重挑 plan。

Standalone failover 另行設計：它共享原 worktree、替代 capacity、持有 handoff fence；不能把整個 lifecycle helper
包一個 step，也不能暗改成 fresh `session.start`。Task-owned failover 繼續只接受 coordinator 發行的 authority。
Task control 的 no-key null projection 可獨立接續，保留 task_send 的既有 step_id retry identity。
本文件不宣稱後兩者已交付，也不變更原 public worktree merge／停用 remove 的決議。

驗證使用 MockBat／臨時 Git／中央 HTTP-RPC-MCP-CLI：scope、named/no-key、exact prefix、workspace choice、manual
不變、owner/version race、lost child reply、重啟、parent cancel/resume、逐 effect receipt 與 zero resend。後端與 UI
分開；full CI 由整合者序列執行，測試不代表 installed/live host 驗收。

## 第二片：固定 fan-out（實作前合約）

`fanout.plan`（start）target 固定 host/workspace；params 是原 message、brief、earlier、channel、thread、max_items。
純讀 resolve receipt 固定 workspace ID／folder／Git root、branch、HEAD 與 planner 完整 prompt。唯一 start child
透過 server-only parent receipt 選用 Codex read-only sandbox、never approval 和 role=planner；公開 session.start
仍不接受 role／permission override。role 隨最初 reservation 保存，不能在 initial prompt 未完成時被 main relay 選中。

`fanout.start` target 有 host，加上 source session_id 或 workspace。來源 session 的模式需要 start＋operate；
純 caller-reviewed `params.plan=[{index,title,prompt,area?}]` 的模式只需 start，沒有 source stop 權限。
前者 resolve 時一次讀原 session 最近回覆，固定 exact full ID、選中 block／digest、每項原字句、來源 incarnation
和 destination workspace Git identity；後者直接保存 caller literal plan。agent=claude|codex、model、max_items
保留原語意與每次 cap。Read dry-run（observe）不寫 registry／operation，apply 不可暗中換 source 或較新 plan。
Source-session 的每項 prompt 保留原文加既有 BAT-STATUS footer；file plan 保留已解析 prompt，不另改寫。

每項依序建立單一 `session.start` child，同 journal transaction 保存 link／intent receipt。只在前項正向證明
prompt acceptance 後派下一項；部分失敗／未知停止新派送，保存每項 operation/session/carrier evidence。
Parent cancel 逐一取消已建立 child 的未送工作；sent unknown 不隱藏，resume 僅續讀原 children，永不另挑 plan。
控制／replay 保留最初 actor 及目前所需 caller scopes；children 私有 no-key identity 不暴露作 caller retry key。

只有所有子項正向完成、原 source 的 creation/role=planner/standalone binding 未變、無 successor／active writer／
pending prompt 且目前允許 orchestrate 時，獨立 `planner.stop` step 才可送一個 stop frame。每個 await 後重查原 binding、
取消與 resource policy；stop ACK 與 unloaded readback 分開保存。Sent/unknown stop 永不重送；之後 meta=None 只能
證明原被綁定 runtime 已不 loaded，不能聲稱由本操作唯一造成。原 reservation 在 stop 有 ACK／readback 且 registry
CAS 仍屬此 incarnation 時才 retire；不刪 worktree／branch／tab，不採用 task-owned session，不釋放 shared successor。
若原 planner 已被後續擁有者替換，保留 child successes 並顯式回報 retained，不覆蓋較新 record。

Stop frame 前，`fanout_stop_sent=false` 先提交；transport fence 在 frame 交給 socket 前存 true。只要本機旗標仍是
false，idle 讀取、audit attempt、journal 寫入或 fence 內發生的 lost connection、timeout、`OSError`、`sqlite3.Error`
都以 `FANOUT_STOP_NOT_SENT` 結束 step：planner 與 worktree 保留，fan-out 照常完成（`next_action` 不變）。
idle 檢查的 `FANOUT_PLANNER_ACTIVE`／`FANOUT_PLANNER_CHANGED` 與其他拒絕保留自己的 code。重啟後讀回先看已存的
`fanout_stop_sent`：不存在或 false 證明前次未送出，回 `RERUN`（照常重查取消、restart admission 與 stop 前檢查）；
true 才走原本只讀的 unloaded 讀回，永不重送。

MCP fanout_plan_session／fanout_from_plan 與 CLI fanout-plan／fanout-start／fanout PLAN --start 全進入中央；
保留 confirm、read-only、optional explicit key、無 key 各自獨立。CLI 解析檔案本身純本機，未 --start 不呼叫寫 API。
Standalone failover／task no-key 仍是下一片，不借此開回 raw fallback 或 parallel authority。

### Planner runtime 的缺值也是固定身分

來源選定時保存 `runtime_loaded` 與 SDK/cwd 的完整投影（包含 null）。原先 unloaded 或歷史 receipt
沒有正向 loaded 證據時，後來出現的 runtime 不可被本操作 stop；partial metadata 的缺值後來補上也視為
身分改變。這項比較在初次 stop 檢查、最後 frame 及重啟讀回皆成立。已成功的 children 保留，cleanup
回報 retained，worktree 與 capacity 不自動退休；穩定的 unloaded readback 仍可用於原操作的退休證據。

## 已完成的外部效果 / Completed external effects

名稱表示該步驟已確認的外部效果。它只描述該動作，例如 session 已恢復，不代表
後續訊息已送出或整個操作成功。非主機 frame 的動作須先驗證自己的成功回執。
每次寫入 frame 交給傳輸層時各自記錄一次嘗試，包含同通道的重試。判定規則如下。

- 主機的有效回覆經明確判定為 `accepted` 即確認，即使步驟稍後失敗仍保留。
  明確拒絕、`unknown`、協定錯誤、無效回覆與斷線都不計入，也不影響上一次嘗試。
- 尚未個別判定的有效回覆，只有步驟結算為 `succeeded` 才視為已接受。失敗、
  結果不明、等待或取消時都不採計這類回覆。
- 步驟因讀回而結算時合併 `reconciled`。它表示查回了結果，原回覆遺失時可能
  只有這個名稱，不能據此推斷又執行了一次。

`operation_steps.effects` 在結算交易內按觀測順序合併已確認的名稱，以 JSON 陣列
保存最多 32 個不重複的名稱，沒有時為 SQL `NULL`。步驟因 `Wait` 或取消而中斷時，
已明確確認的效果與稽核警告一起寫入，保留原步驟狀態。若額外寫入失敗，仍沿用
原警告處理流程，可能缺少這些效果。

| 來源 | 回報條件與名稱 |
| --- | --- |
| BAT 與 BAC 寫入 | 依上述規則確認後使用 canonical channel，例如 `worktree:create`、`claude:client-resume`。 |
| GitHub | `github:create-pull` 須收到原始 201。其他寫入收到 2xx 才記為 `github:create-issue`、`github:create-comment`、`github:update-pull`、`github:merge-pull`、`github:dispatch-workflow`。非同步合併及工作流程只確認請求已獲接受，後續結果另行查回。 |
| 分支推送 | 發布 PR 須讀到符合意圖摘要、候選 SHA 與分支的完整 `created` 回執。整合須由 `parse_push` 確認推送。兩者記為 `git:push`。整合回覆已在目標或 up-to-date 時略過。 |
| Git 工作樹 | 整合衝突修復、checkpoint、task、已發布版本同步的工作樹回執記為 `git:worktree-add`。 |
| Git 參照 | task 清理保留的 ref（removed）與同步固定的已發布 ref（fetch）記為 `git:update-ref`。already_removed 和純查詢不回報。同步的 prepare 另記工作樹。 |
| Artifact | 新建並同步 manifest 才記 `artifact:publish`。接收端確認本次傳輸已關閉且檔案身分、長度與摘要相符才記 `artifact:transfer`。既有 manifest 或檔案略過。 |

「已完成」指回執能證明的結果。整合修復的 HEAD、checkpoint 的 HEAD 與變更數、
task 建立的成功狀態與乾淨工作樹，以及同步的固定 ref 和工作樹回執，都無法區分
本次建立或已存在。task 的 removed 也可能沿用既有保留 ref。這些情況仍回報。
同步共用 Git helper 的一般、PM 和 native 路徑按相同規則判讀寫入回執。

不回報 / Does not report：`cleanup_host.py` 清理刪除與其保留處理可重複執行至相同結果，
`pm_revision_host.py` 的 revision refs 屬於 Connector 內部記錄，`native_process.py`
與 `goose_acp.py` 的程序啟動由 session 啟動本身的回執涵蓋。單純讀取、拒絕與無法判讀的
結果不產生新的外部效果名稱。

## 失敗操作的讀取 / Reading a failed operation

單筆、清單及同 key 查回的 operation 只有在 `status=failed` 且至少一步記錄了效果時
才有 `completed_effects`。按 step 序號列出有紀錄的步驟，每筆含 `step` 名稱和
`effects` 陣列，包括失敗步驟內先完成的動作。回覆中的 `steps` 不增加欄位。
事件只含摘要或轉移資料，不嵌入 operation，也不增加此欄位。

例如推送已完成但建立 PR 被拒，失敗原因仍是建立 PR 的錯誤，並附
`"completed_effects": [{"step":"pr.publication.push","effects":["git:push"]}]`。
重新開始可能再次執行這些動作。清單可能不完整，缺少名稱或整個欄位不能證明
動作未發生或可以安全重做。舊 journal、觀測中斷、名稱數量上限或非 failed 狀態
（包括已產生效果的取消）都可能讓讀者看不到名稱。若步驟結算寫入失敗，且處理程式
自行把該儲存錯誤轉成結果不明，記憶體中的回覆、稽核警告與效果可能一起遺失。
請用原 ID 和 key 查閱回執。重送、重試與清理都不讀取這份清單。操作狀態與錯誤不變。

Each name records a confirmed result in its step. A host write counts after explicit acceptance,
or when a successful step accepts an otherwise unclassified valid reply. Refused, unknown and
unanswered attempts never count. A read-back settlement adds `reconciled`. The list can be
incomplete, including when a handler turns a settlement storage failure into an uncertain result
and loses the buffered reply, warnings and effects. A missing name or field proves nothing.
Starting again may repeat an action. Resends, retries and cleanup never consult this list.
