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
- **選擇理由**：候補先到先服務，deque 從尾端加入，透過隊首維持 FIFO 順序，不需每次排序。佇列在啟動時由 `status='waiting'` 的訂位依 id 重建。
- **複雜度**：尾端加入與查看隊首為 O(1)；查順位及透過 `remove_waitlist_reservation` 移除候補需要在該佇列搜尋，為 O(k)，k 是該時段該桌型的候補數。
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

#### 保留截止時間存在哪裡？

當候補取得空桌時，系統將狀態設為 `offered`、把桌號寫入 `assigned_tables`，並將「當下時間 + 10 分鐘」的 Unix timestamp 存在 SQLite `reservations.offer_expires_at`。同一筆狀態也會同步更新記憶體索引 `RESERVATIONS_BY_ID`。這 10 分鐘是候補接受桌位的期限，不是預估候補等候時間。

#### 怎麼找出最早到期的保留？和提醒最小堆比較

目前候補保留**沒有使用最小堆，也不會只挑出單一最早項目**。排程器每 5 秒呼叫 `expire_waitlist_offers`，以目前時間作為參數執行 SQL：

```sql
SELECT ...
FROM reservations
WHERE status = 'offered' AND offer_expires_at <= ?
```

因此每次會一次取出「所有已到期」的保留；尚未到期的保留不會被處理。現有資料庫有 `(status, reservation_date)` 索引，但沒有專門以 `offer_expires_at` 排序／查找的索引；這個查詢不是依到期時間排序，也不能據此宣稱找到唯一「最早」的一筆。因每筆保留只維持 10 分鐘，預期同時待檢查的保留數較少，所以目前用資料庫查詢處理，避免多維護一份記憶體排程結構。

相較之下，用餐提醒確實使用 `heapq` 最小堆，元素為 `(due_at, reservation_id)`：查看堆頂可在 O(1) 得知下一個提醒時間，新增及取出為 O(log n)。候補保留現行 SQL 每次查詢已到期項目，不具有上述堆頂操作特性；若未來保留量增加，可考慮為 `(status, offer_expires_at)` 建索引，或改用持久化到期佇列／最小堆。

#### 逾時換下一位時，候補佇列做了哪些操作？

1. `expire_waitlist_offers` 找出到期的 `offered` 訂位，把狀態改為 `expired`、清空 `assigned_tables` 和 `offer_expires_at`，同步更新 `RESERVATIONS_BY_ID`，並通知原候補保留已逾時。
2. 釋出的日期、時段及桌型交給 `promote_waitlist`。它只檢查同日期、用餐區間重疊且桌型相符的候補 deque。
3. 從符合條件的 deque 前端查看候補（FIFO，`queue[0]`）。若隊首資料已不存在或不再是 `waiting`，就用 `remove_waitlist_reservation` 將它從 deque 和 `WAITLIST_QUEUE_BY_RESERVATION` 移除，再檢查下一位；若桌位仍不足，則停止處理該佇列，保留候補順序。
4. 若桌位可安排，透過 `remove_waitlist_reservation`（在 deque 中搜尋並移除，O(k)）將該候補從 deque 和反向索引移除，再改為 `offered`、分配桌號、設定新的 10 分鐘到期時間，並排入遞補通知。後面的候補仍留在 deque，順位自然往前移。

目前以模擬時間測試逾時；`SIMULATED_NOW` 只存在服務程序記憶體，服務重啟後回到真實時間。SQLite 會保留保留到期資料，服務啟動時則依資料庫重建候補 deque、雜湊索引及提醒堆。

### 佇列（① 候補機制）：`collections.deque`

* **用了什麼結構、裡面存什麼**：全域字典 `WAITLIST_QUEUES` 以 `(訂位日期, 訂位時間, 桌型分組)` 為 key（桌型分組依人數分為 `2` 人桌或 `4` 人桌），每個時段與桌型各對應一條 `collections.deque`，裡面存放候補訂位的資料庫主鍵 `reservation_id`；另搭配 `WAITLIST_QUEUE_BY_RESERVATION` 字典記錄 `reservation_id` 所在的 key，詳細訂位資料則持久化在 SQLite 的 `reservations` 表中。
* **為什麼選它**：候補制度採「先登記先遞補（FIFO）」，`deque` 可在尾端以 $O(1)$ 加入新候補，並以 $O(1)$ 查看隊首，不需重新排序。取消候補或遞補完成時，程式透過 `remove_waitlist_reservation` 從 deque 移除指定 ID。
* **主要操作的時間複雜度**：尾端加入（`append`）及查看隊首（`queue[0]`）為 $O(1)$；目前實作透過 `deque.remove` 移除被取消或遞補的 ID，需搜尋該佇列，為 $O(k)$；查詢目前順位也需搜尋，為 $O(k)$（$k$ 為該時段該桌型的候補人數）。因此程式不是使用 `popleft` 作 $O(1)$ 取出。
* **程式在哪裡**：位於 `server.py` 的 `build_waitlist_queues`（第 184–198 行）、`enqueue_waitlist_reservation`（第 229–235 行）、`remove_waitlist_reservation`（第 238–251 行）、`waitlist_position`（第 254–261 行）與 `promote_waitlist`（第 344–413 行）。
* **遇到的問題**：記憶體中的 `deque` 在 Render 服務重啟或休眠喚醒後會清空，因此啟動時透過 `initialize_database` 呼叫 `build_waitlist_queues`，從 SQLite 撈出所有 `status = 'waiting'` 的紀錄並依 `id`（先後順序）重新建立各時段佇列；此外，當顧客在候補期間主動取消或狀態已變更時，除了更新資料庫，也會透過 `remove_waitlist_reservation` 同步從佇列移除，並在 `promote_waitlist` 取出隊首時再次驗證狀態是否仍為 `'waiting'`，避免遞補到無效紀錄。
* **（加分功能）保留到期時間、找出最早到期與逾時換下一位**：
* **細節說明**：保留資料位置、逾期 SQL 與提醒堆比較，以及逾時後 deque 的操作流程，請見本節上方「候補保留逾時加分功能」。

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

## 整體心得與 AI 協作說明

這次實作讓我理解，訂位機器人除了收集日期、時間、人數和聯絡方式，也必須妥善處理營業時間、用餐時長、桌位分配、候補順序、取消與提醒等彼此相關的規則。我提出增加「特殊需求」欄位，讓顧客能在訂位時一併說明例如兒童餐具等需求；這是我提出的功能需求。AI 協助我修改訂位對話流程、後台呈現、測試案例及相關文件，也協助整理候補佇列、提醒堆積和查詢索引的設計說明。我再依照作業要求和實際對話結果調整需求與內容，並以測試驗證主要流程。透過這次的實作，我學到使用 AI 產生的程式和說明仍須自行檢查以及哪裡可以改得更好：特別是實際執行結果、邊界情況，以及文件描述是否與程式目前行為一致。
