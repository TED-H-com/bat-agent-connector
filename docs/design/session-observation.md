# 中央 session 對話與等待

依 [共同產品決策](../product/realignment-v2.md) D02／agent principal 邊界與 Tauri
計畫 §20，標準 MCP agent 必須能以自己的 observe 身分讀取送出後的對話。
這是既有唯讀 service 的中央 adapter，不是 operation、排程或另一份 event journal。

## 接口與語意

[註冊位置](session-placement.md)共用下列並行上限、取消與重新授權機制。
HTTP `GET /api/v1/sessions/{host}/{session_id}/placement` 與 RPC／MCP
`session_placement_get(host, session_id)` 僅接受已觀測的完整識別碼，使用 Inventory
唯讀連線，取消時保留此連線。以下 prefix 與獨立 Fleet 的說明只適用於對話與等待。

- RPC／MCP `session_read(host, session_id, last_n=20, offset=0,
  include_tools=false, max_chars=12000, after=null, source="live", snapshot_id=null)`；HTTP 沿用
  `GET /api/v1/sessions/{host}/{id}/messages`。
- RPC／MCP `session_wait(host, session_id, until="attention", timeout_s=120,
  require_new=false, after=null)`；HTTP 新增相同 session 的 `/wait`。
- CLI `read`／`wait` 與兩種 MCP profile 均走中央，需要自己的 `BATC_API_TOKEN`。
  缺 token／daemon 時拒絕，不讀本機 admin token、不自行啟 daemon、不用本機 Fleet 旁路。
  `--read-only` 仍可使用這兩個工具；中央要求 observe，不要求 managed 或 write scope。
- 沿用唯一 prefix（至少六字元）解析，單次 wait 固定完整 session ID。人工與 unknown
  可觀察，不能由此取得 mutation authority；原 Claude 缺 cwd 的 state 安全判斷保留。
- 原 service 的 messages、next_offset、size truncation、pending、turn_started／done／
  attribution／phase 原樣回傳。Claude echo correlation 與 queued boundary 不降級；
  Codex timestamp fallback 不提升為確定歸屬。`idle`／event／無 tab 不是 task 完成證據。

以上 prefix、BAT Fleet 與 turn observation 語意適用於預設 `source=live`。
`source=retained` 從同一 Connector 的[對話保存庫](session-retention.md)讀取，使用完整 session ID，
不開 BAT 連線，也不藉 prefix、標題或路徑猜來源。`snapshot_id` 可省略以選取最新保存版本；
後續分頁帶回同一 64 位小寫十六進位 digest，固定正文及順序。保存讀取不接受 `after`，
live 讀取不接受 `snapshot_id`；`session_wait` 維持即時路徑。保存正文僅有 user／assistant
文字，`include_tools` 不會使它取得未保存的工具紀錄。

所有型別、必要字串、有限數字、boolean 與 allowed fields 在建立 readonly Fleet 或 BAT frame
前檢查。read 最多 100 messages、60000 characters；offset 最多 1000000，after 最多 512
characters。沿用 read 的數值 clamp（last_n 至少 1，max_chars 至少 500），offset 不可負。
`max_message_chars` 預設 2000，可指定 100–60000；仍受整體 max_chars 上限限制。
wait 保留 1–1800 秒 clamp（預設 120），until 為 attention／turn-end／ask-user。
HTTP 拒絕重複／未知 query keys；RPC 拒絕未知欄位或 caller 提供 transport／principal。

## 主機分頁與讀取上限

中央依 [BAT 分頁標記](../PROTOCOL.md) 取回較早的 live 訊息，抵達開頭才讀
`claude:load-archived`。舊主機及完整單頁沿用原有 offset。多頁 live 對話的
`offset` 從最新來源列往回數，接續封存來源，包含隱藏工具及交界重複列。
逐頁讀取請原樣傳回 `next_offset`，勿以顯示筆數推算。遇到無法確認的頁面且
游標不再前進時，停止翻頁並顯示缺口。不同次讀取之間若有新訊息，位置仍會移動。

未指定 `after` 的一般分頁，包括同時建立閱讀索引的讀取，直接跳到指定位置，任何 offset
都回傳該頁；載入較早訊息持續到第 0 列與封存結尾，之後 `next_offset` 為 null。閱讀索引在
自己的預算內另外取列，見[對話閱讀](session-reading.md)。移轉時尋找第一則使用者提示，
從最舊頁往上讀，找到即停止。讀取未指定游標的完整回合時，仍從最新列開始，
在預算內掃描全部 live 與封存列，最後才以 `offset` 切出顯示頁。

時間游標以已讀列中最早一筆有時間的訊息判斷是否抵達邊界。缺少時間的列不會讓
掃描提早停止，也不列入時間游標的回覆。找到指定的使用者回音即可停止搜尋。
等待剛送出的回音時，同一毫秒仍可能有回音，需繼續往前查。
同一次 wait 中，搜尋確切回音而沒有找到後，之後的檢查只讀比該次搜尋最新列更新的列；
同一分頁鍵下已搜尋的列位置不變，分頁鍵改變時才重新搜尋。排隊中的提示因此不會讓每次
檢查都重讀最多 25 個較早頁面。

單次多頁讀取最多掃描 3,000 筆，向主機要求至多 25 個較早頁面及 15 個封存頁面；
閱讀索引另有同樣的 3,000 筆與 25 頁上限。
版本失效時允許重讀一次 state，沿用剩餘預算。優先還原所讀頁的訊息，
每則 JSON 最多 1 MiB，單次讀取共用 4 MiB 與 64 次明細請求上限。
回傳仍受 `last_n` 最多 100 則及 `max_chars` 最多 60,000 字元限制。

`reading.incomplete_reasons` 涵蓋 live 與封存缺口。未要求閱讀索引的呼叫也需要
區分未確認的歷史與正常翻頁，因此顯示頁發生問題時回傳選填的 `history_issue`；
閱讀索引自己的缺口只記入 `reading.incomplete_reasons`。
`archive_budget` 表示掃描達上限，`archive_unconfirmed` 表示無法確認來源，
`history_changed` 表示重讀後仍無法確認同一份歷史，`detail_bounded` 表示回傳訊息中
仍有未還原的預覽。顯示字數上限截短已還原的文字時，不會觸發此原因。主機未提供剩餘字數時，預覽結尾的 `…[+0 chars]` 表示字數未知。
無法還原的回覆不能作為狀態、審查結論、配額或分工計畫的依據。

## Deadline、資源與身分

每次 live 受理擁有獨立 `Fleet(read_only=True, idle_timeout=0)`；只使用中央 host config。
其 lifetime 不依賴 inventory 每輪 refresh 的 close，取消也不 close coordinator／inventory。
同時最多 32 requests、每 actor 4、每 host 8，超額立即 429 `OBSERVATION_BUSY`，沒有排隊。
read wall deadline 30 秒；wait wall deadline 為 timeout_s + 30 秒，包含連線／初始觀察。
RPC client socket timeout 另外加 5 秒。wall deadline 到期回 504 `OBSERVATION_TIMEOUT`；
正常等待期限則保留 service 的 `status=timeout`，不假稱未啟動或已完成。

HTTP／RPC 在等待期間監看 client EOF，並每 10 秒重新驗證原 token；回傳資料前再驗一次。
revoked／expired／actor 或 scopes 改變回 `FORBIDDEN`，不回舊觀察結果。
EOF／caller cancellation／deadline 均取消自己的 reader coroutine、解除 subscription、close
自己的 Fleet 並釋放 counts。live 觀察不新增 operation／command，也不由讀取請求保存正文。
另以冪等 metadata 表記錄[對話閱讀](session-reading.md)的原 message ID／revision；觀察不會
標記已讀。index 取列也受同一 wall deadline 與 raw budget 限制。

保存庫由 daemon 的獨立背景 collector 在有效 owner lease 下寫入，不依賴任何 client 開啟。
retained 讀取沿用 observe、目前 host binding、完整 session identity 與 PM source 授權，
回傳前再驗 token／principal。正文、摘錄及保存版本清單受同一授權；曾經有權讀取
不構成現在的存取權。來源 BAT 暫時不可用仍可讀已存版本，但 Connector 本身離線時沒有
browser／Tauri 的第二份正文庫可旁路讀取。

## 驗證與尚未涵蓋

MockBat＋actual HTTP/RPC/MCP/CLI 覆蓋 scope／missing-token、malformed 零 frame、manual
read、prefix、pagination／after correlation、event filtering、長 timeout transport、超額拒絕、
token revoke、disconnect／cancel／deadline cleanup，及 inventory close 不干擾自己的 wait。
現有 service／turn-marker regressions 沿用。沒有 live BAT 或 installed agent 驗收宣稱。
對話不是跨頁 atomic snapshot，BAT reconnect 期間可能漏 event；原 polling／readback 規則仍適用。
其他 operator-only read tools 不在本次遷移；不能把它們列為 principal profile 已支援工具。
