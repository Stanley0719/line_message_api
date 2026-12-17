# LINE 餐廳訂位系統

## 功能與操作

### 顧客 LINE 操作

- 傳送 `訂位`，依提示逐步輸入；也可一次傳送完整資料：
  `訂位 日期 2026-12-24 時間 18:00 人數 2 姓名 測試01 電話 0900-000-001 特殊需求 無`
- 欄位名稱後可不加冒號。若只輸入 `訂位 12/24 18:00 2人`，系統會辨識日期、時間和人數，再詢問缺少的姓名、聯絡方式及特殊需求。
- 系統顯示資料摘要後，回覆 `確認` 才會建立訂位；回覆 `取消` 可放棄。
- 成功訂位會回傳 `R0001` 格式的編號。用 `查詢 R0001` 或 `查詢 電話` 查詢；用 `取消 R0001` 取消。
- 客滿時回覆 `願意` 登記候補，再回覆 `確認` 完成登記。系統回傳 `W0001` 和候補順位；用 `查詢 W0001` 查順位、用 `取消 W0001` 取消候補。候補只告知登記與順位，不估算或承諾等候時間；有空桌時才會依序通知。
- 正取與候補編號使用各自獨立的流水號；不論已有幾筆正取，第一筆候補都會是 `W0001`。候補接受遞補後，系統會另發下一個正取 `R` 編號。
- 收到候補遞補通知（桌位已空出）後，需在 10 分鐘內回覆 `確認` 接受，或回覆 `放棄` 讓下一位候補。這 10 分鐘是接受保留的期限，不是預估候補等候時間。
- 同一電話同一天有重疊訂位時，系統先詢問；回覆 `確認` 才建立另一筆，回覆 `否` 放棄新訂位。

營業時段是 11:30–14:30、17:00–20:00，每桌用餐 90 分鐘，並須距打烊至少 20 分鐘；因此午餐最晚 13:00、晚餐最晚 18:30 開始。2 人用 2 人桌、3–4 人用 4 人桌；較多人數會組合桌位。

若聯絡方式填有效 Email，訂位成立或候補遞補確認時會寄送確認信。SMTP 未設定或寄送失敗時，訂位仍保留，LINE 會提示寄信失敗。

### 管理後台

部署後從 Render 服務的 `/admin` 開啟，輸入 `ADMIN_USERNAME`、`ADMIN_PASSWORD` 及欲查詢日期。後台顯示訂位、桌位使用量、候補佇列、保留中訂位、模擬時間及最近 100 筆通知紀錄。

- 測試提醒或候補逾時：在「設定模擬時間」輸入例如 `2026-12-24T11:00`，按「設定並執行到期工作」。
- 完成後按「恢復真實時間」。模擬時間存在記憶體，服務重啟後會回到真實時間。
- 若後台部署在不同網域，Render 還需設定 `ADMIN_ALLOWED_ORIGINS`，值為完整來源網址（多個來源以逗號分隔）。不要設定成 `*`。

### 設定與執行

使用標準 Python，無第三方套件需求。必要環境變數：

- `LINE_CHANNEL_SECRET`、`LINE_CHANNEL_ACCESS_TOKEN`
- `ADMIN_USERNAME`、`ADMIN_PASSWORD`

使用 Email 時設定 `SMTP_HOST`、`SMTP_FROM_EMAIL`；依郵件服務設定 `SMTP_PORT`（預設 587）、`SMTP_USERNAME`、`SMTP_PASSWORD`，若使用 implicit TLS 則設 `SMTP_USE_SSL=true`。所有密碼、Token、`.env` 都不可提交到 Git。

本機測試：

```powershell
python -m unittest -v test_server
```

LINE webhook URL 設為服務的 `/callback`。候補通知與用餐提醒由 LINE Push API 發送，必須使用有效的 Channel Access Token，並會使用 LINE 訊息額度。

## 資料結構分析

### 候補佇列：`collections.deque`

- **資料內容**：以 `(訂位日期, 訂位時間, 桌型)` 為 key；每個時段各有 2 人桌與 4 人桌候補 deque，元素為訂位 id。桌型依人數分組，候補資料本身留在 SQLite。
- **選擇理由**：候補先到先服務，deque 從尾端加入、從前端遞補，不需每次排序。佇列在啟動時由 `status='waiting'` 的訂位依 id 重建。
- **複雜度**：尾端加入與前端取出為 O(1)；查順位及刪除任意候補需在該佇列搜尋，為 O(k)，k 是該時段該桌型的候補數。
- **程式位置**：`build_waitlist_queues`、`enqueue_waitlist_reservation`、`waitlist_position`、`promote_waitlist`、`remove_waitlist_reservation`。
- **重啟與保留**：SQLite 的候補狀態為持久資料；服務啟動時重建 deque。取消或遞補時同步更新資料庫和記憶體佇列。

### 用餐提醒：`heapq` 最小堆積

- **資料內容**：堆積元素是 `(提醒到期 epoch, reservation_id)`；到期時間存於 SQLite `reminder_jobs`。
- **選擇理由**：堆頂永遠是最早提醒，不必每次掃描所有訂位。scheduler 每 5 秒檢查堆頂，到期即取出並加入通知 outbox。
- **複雜度**：新增與取出 O(log n)，查看最早提醒 O(1)，n 為待處理提醒數。服務啟動時將資料庫中待處理工作 heapify，建堆 O(n)。
- **程式位置**：`schedule_reminder`、`process_due_reminders`、`rebuild_reminder_heap`、`scheduler_loop`。
- **取消與重啟**：取消訂位會將提醒標記 `cancelled`；堆中舊元素採 lazy deletion，在到期取出時檢查資料庫狀態並略過。提醒工作持久化於 SQLite，重啟後重建堆積。

### 查詢與重複訂位：雜湊表 `dict`

- **資料內容**：`RESERVATIONS_BY_ID` 是訂位 id 到訂位資料；`RESERVATIONS_BY_CONTACT` 是電話到該電話所有訂位資料的 list。同一電話多筆訂位因此不會互相覆蓋。
- **選擇理由**：訂位編號查找平均 O(1)；電話查找平均 O(1)，再檢查該電話的 k 筆有效訂位，總計 O(k)，不逐筆掃描所有訂位。資料表索引另供資料庫查詢使用，記憶體雜湊表提供聊天流程查詢。
- **重複判斷**：先用電話 key 找出該電話資料，再只比較同一天、狀態為 confirmed/offered/waiting 的項目；兩個 90 分鐘區間相交即視為重疊。待確認的新資料只存在 `reservation_conversations` 草稿，不寫入 `reservations`、不分配桌位，確認後才建立。
- **程式位置**：`build_reservation_hashes`、`lookup_reservation`、`ensure_runtime_structures`，以及 `process_text` 的 duplicate stage。
- **重啟與同步**：訂位資料持久化於 SQLite，啟動時一次重建雜湊表；建立、取消、候補遞補等狀態變化同步更新記憶體索引。

### 候補保留逾時加分功能

保留截止時間存於 `reservations.offer_expires_at`，保留中的桌位由 `status='offered'` 和 `assigned_tables` 占用。scheduler 依模擬時間檢查逾時項目，通知原候補保留已逾時、釋出桌位，再從同日期、重疊時段和相同桌型的 deque 前端遞補下一位。保留到期目前以資料庫查詢檢查；提醒最小堆則專門管理用餐提醒。

模擬時間目前只存在服務程序記憶體中；資料庫重啟重建佇列、索引和提醒堆積，但不保存模擬時鐘設定。

### 佇列（① 候補機制）：`collections.deque`

* **用了什麼結構、裡面存什麼**：全域字典 `WAITLIST_QUEUES` 以 `(訂位日期, 訂位時間, 桌型分組)` 為 key（桌型分組依人數分為 `2` 人桌或 `4` 人桌），每個時段與桌型各對應一條 `collections.deque`，裡面存放候補訂位的資料庫主鍵 `reservation_id`；另搭配 `WAITLIST_QUEUE_BY_RESERVATION` 字典記錄 `reservation_id` 所在的 key，詳細訂位資料則持久化在 SQLite 的 `reservations` 表中。
* **為什麼選它**：候補制度採「先登記先遞補（FIFO）」，若用一般 list（陣列）並每次依時間排序，每次新增或遞補都要 $O(k \log k)$ 排序或 $O(k)$ 搬移元素；改用雙端佇列 `deque`，新候補直接從尾端加入、釋出空桌時直接從前端取出，完全不需重新排序。
* **主要操作的時間複雜度**：尾端加入（`append`）與前端檢視/取出（`queue[0]`、`popleft`）皆為 $O(1)$；查詢目前排第幾位（`waitlist_position`）或主動取消指定候補（`remove`）需在該時段佇列中線性搜尋，時間複雜度為 $O(k)$（$k$ 為該時段該桌型的候補人數）。
* **程式在哪裡**：位於 `server.py` 的 `build_waitlist_queues`（第 184–198 行）、`enqueue_waitlist_reservation`（第 229–235 行）、`remove_waitlist_reservation`（第 238–251 行）、`waitlist_position`（第 254–261 行）與 `promote_waitlist`（第 344–413 行）。
* **遇到的問題**：記憶體中的 `deque` 在 Render 服務重啟或休眠喚醒後會清空，因此啟動時透過 `initialize_database` 呼叫 `build_waitlist_queues`，從 SQLite 撈出所有 `status = 'waiting'` 的紀錄並依 `id`（先後順序）重新建立各時段佇列；此外，當顧客在候補期間主動取消或狀態已變更時，除了更新資料庫，也會透過 `remove_waitlist_reservation` 同步從佇列移除，並在 `promote_waitlist` 取出隊首時再次驗證狀態是否仍為 `'waiting'`，避免遞補到無效紀錄。
* **（加分功能）保留到期時間、找出最早到期與逾時換下一位**：
* **保留到期時間存在哪裡**：當佇列前端的候補被遞補時，狀態改為 `'offered'`，並將「當下時間 + 10 分鐘（`OFFER_HOLD_SECONDS`）」的 Unix timestamp 寫入 SQLite `reservations.offer_expires_at` 欄位，同時更新記憶體雜湊表 `RESERVATIONS_BY_ID`。
* **怎麼找出最早到期的保留**：目前實作在 `expire_waitlist_offers` 中以 SQL 查詢 `WHERE status = 'offered' AND offer_expires_at <= ?` 找出所有已逾時紀錄；與 ② 的提醒最小堆積（`heapq`，堆頂即最早到期、查詢為 $O(1)$）相比，因為同一時間處於「10 分鐘保留中」的訂位數量極少（受限於餐廳總桌數 12 桌），直接透過 `idx_reservations_status_date` 索引查詢資料庫即可快速找出到期項目，並與資料庫交易狀態保持嚴格一致。
* **逾時換下一位時，佇列做了哪些操作**：當顧客回覆「放棄」或背景排程偵測到逾時，系統會先將該筆訂位狀態改為 `'expired'` 並清空 `assigned_tables` 與 `offer_expires_at`（該筆紀錄先前在進入 `'offered'` 時已從佇列移除），接著呼叫 `promote_waitlist` 找出同日期、用餐時段有重疊且符合釋出桌型（2 人桌或 4 人桌）的 `WAITLIST_QUEUES`，從該佇列前端 `queue[0]` 取出下一位候補，確認空桌足夠後呼叫 `remove_waitlist_reservation` 將其移出等待佇列，並設定新的 10 分鐘保留期與推播通知。

### 堆積（② 用餐提醒排程）：`heapq`（最小堆積）

* **用了什麼結構、裡面存什麼**：全域 list `REMINDER_HEAP` 搭配 Python 標準函式庫 `heapq` 實作最小堆積（Min-Heap），每個元素為 `(due_at, reservation_id)` 的 tuple，其中 `due_at` 為「用餐時間前 1 小時（`REMINDER_LEAD_SECONDS = 3600`）」的 Unix timestamp；對應的提醒狀態（`pending`、`processed`、`cancelled`）則持久化於 SQLite 的 `reminder_jobs` 資料表。
* **為什麼選它**：如果背景執行緒每分鐘掃描資料庫中所有訂位來判斷是否該發提醒，隨著歷史訂位累積，每次掃描成本會線性膨脹成 $O(N)$；使用最小堆積後，最接近提醒時間的訂位永遠維持在堆頂 `REMINDER_HEAP[0]`，排程器每 5 秒只需檢查堆頂是否到期，完全不用掃描未到期的訂位。
* **主要操作的時間複雜度**：新增提醒（`heapq.heappush`）與取出到期提醒（`heapq.heappop`）皆為 $O(\log n)$；查看最早一筆提醒是否到期為 $O(1)$；伺服器重啟時將待處理提醒一次轉成堆積（`heapq.heapify`）為 $O(n)$（$n$ 為待發送的提醒筆數）。
* **程式在哪裡**：位於 `server.py` 的 `rebuild_reminder_heap`（第 201–211 行）、`schedule_reminder`（第 307–314 行）、`process_due_reminders`（第 317–341 行）與 `scheduler_loop`（第 485–491 行）。
* **遇到的問題**：
* **取消的提醒怎麼處理**：標準二元堆積不支援 $O(\log n)$ 刪除任意中間元素，若直接從 list 尋找並刪除會退化成 $O(n)$。因此本系統採用 **Lazy Deletion（惰性刪除）**：取消訂位時，`cancel_reservation` 僅將 SQLite `reminder_jobs` 的 `status` 更新為 `'cancelled'`，不動堆積結構；等到該時間點到達、`process_due_reminders` 從堆頂 `heappop` 取出元素時，再比對資料庫確認 `r.status = 'confirmed' AND j.status = 'pending'`，若已取消便直接略過不發送。
* **伺服器重啟後資料怎麼重建**：所有提醒任務皆寫入 SQLite `reminder_jobs` 資料表；服務重啟執行 `initialize_database` 時，會先補齊尚未排程的未來有效訂位，再呼叫 `rebuild_reminder_heap` 撈出所有 `status = 'pending'` 的 `(due_at, reservation_id)` 並執行 `heapq.heapify` 還原記憶體堆積。


---

### 雜湊表（③ 查詢訂位 & ④ 重複訂位檢查）：`dict` / `defaultdict(list)`

* **用了什麼結構、裡面存什麼**：在記憶體中維護兩張雜湊表：`RESERVATIONS_BY_ID`（一般 `dict`，key 為整數訂位 ID，value 為單筆訂位資料字典）以及 `RESERVATIONS_BY_CONTACT`（`defaultdict(list)`，key 為聯絡電話/Email 字串，value 為該聯絡方式名下所有訂位字典組成的 `list`）。
* **為什麼選它**：若每次顧客輸入「查詢編號/電話」或進行重複訂位檢查時都逐筆掃描所有訂位紀錄，時間複雜度為 $O(N)$；透過雜湊表建立記憶體索引，可依編號或電話直接定位目標資料，避免全表掃描。
* **主要操作的時間複雜度**：新增訂位索引（`add_reservation_to_hashes`）、更新狀態（`update_reservation_hash`）與依訂位編號查詢（`RESERVATIONS_BY_ID.get`）平均皆為 $O(1)$；依電話查詢並檢查時間重疊為 $O(1 + k) = O(k)$（$k$ 為該支電話名下的訂位筆數）。
* **程式在哪裡**：位於 `server.py` 的 `build_reservation_hashes`（第 171–181 行）、`add_reservation_to_hashes`（第 218–223 行）、`update_reservation_hash`（第 226–230 行）、`lookup_reservation`（第 264–273 行），以及 `process_text` 內的重複訂位檢查與 `duplicate` 對話階段（第 756–763 行、第 868–892 行）。
* **遇到的問題**：當多個測試案例切換 `DATABASE_PATH` 或伺服器重啟時，記憶體雜湊表可能與資料庫不同步；因此啟動時會呼叫 `rebuild_runtime_structures` 從 SQLite 一次重建兩張雜湊表，且每次查詢前 `ensure_runtime_structures` / `lookup_reservation` 也會比對 `RUNTIME_DATABASE_PATH` 是否一致，若路徑變更則自動重建，確保資料一致性。
* **雜湊表專屬設計說明**：
* **用電話當 key 時，value 存什麼？同一支電話有多筆訂位時怎麼辦？**：`RESERVATIONS_BY_CONTACT` 的 value 是一個 `list`，裡面依序存放該電話對應的所有訂位資料字典（`[reservation_dict_1, reservation_dict_2, ...]`）。同一支電話在不同日期或時段建立多筆訂位時，會透過 `contact_rows.append(reservation)` 附加進同一個 `list` 中，不會互相覆蓋。
* **怎麼判斷時間重疊？檢查一支電話的時間複雜度是多少？**：先以電話為 key 從 `RESERVATIONS_BY_CONTACT` 取出該顧客的訂位清單（雜湊查找平均 $O(1)$），接著走訪該清單中的 $k$ 筆訂位，篩選出「同一天（`reservation_date` 相同）」且狀態為有效（`confirmed`、`offered`、`waiting`）的紀錄，將新舊訂位各自換算成 90 分鐘用餐區間 `[start, end)`，以區間交集條件 `new_start < existing_end and existing_start < new_end` 判斷是否重疊。因此檢查一支電話的總時間複雜度為 $O(k)$（$k$ 通常為個位數，遠小於系統總訂位數 $N$）。
* **「等待確認」的訂位存在哪裡？為什麼不能先佔用桌位？**：顧客在對話過程中尚未最終回覆「確認」前（包含系統提示時間重疊、詢問「仍要建立另一筆訂位嗎？」的 `stage = "duplicate"` 階段），所有輸入欄位都暫存在 SQLite 的 `reservation_conversations` 草稿資料表中（如 `draft_date`、`draft_time`、`draft_duplicate_accepted` 等），尚未寫入 `reservations` 主表，也不會執行 `choose_tables` 分配實體桌號。因為顧客隨時可能回覆「否」或「取消」放棄這筆交易，若在等待確認期間就先鎖定桌位，會導致其他真正要訂位的顧客被誤判客滿或被迫進入候補，造成幽靈佔桌與資源浪費。
