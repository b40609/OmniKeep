# 修過的 bug 轉成屬性測試，隱含不變量逐條查證（2026-12-09）

對象：`main`（`32e72a2`）上標題含 `fix` 的 140 個 commit（另有 1 個合併點），以及程式碼裡沒寫成文字、但別處依賴它成立的規則。

## 結論

- 140 個 fix 之中，27 個寫成屬性測試，79 個由當初隨 commit 附上的測試鎖住，34 個沒有任何測試。「每個 bug 都變成屬性測試」沒有做到，差距列在「沒做到的」。
- 新增兩個測試檔（`tests/test_fix_history_properties.py`、`tests/test_store_invariants.py`，共 110 個測試），找到 11 個反例，全部修掉並留下測試。
- 跨家審查兩輪在這些修正裡又找到 11 項問題（第 1 輪 8 項、第 2 輪 3 項，其中 5 項是修正本身帶進的回歸），都已修掉，見「審查找到的」。第 2 輪的修正改了正規形的定義，見「第 2 輪修正帶來的行為改變」。
- 這裡的「成立」指屬性測試在固定 100 例與探索 2,000 例下都找不到反例，不是數學證明。資料層測試每條 30 例（每例都要重建資料庫）。

| 歸類 | 後端邏輯 | 介面 | 安裝、腳本、CI 或文件 | 只改測試 | 合計 |
|---|---|---|---|---|---|
| 寫成屬性 | 24 | 2 | 1 | 0 | 27 |
| 原有測試鎖住 | 60 | 12 | 6 | 1 | 79 |
| 沒有測試 | 8 | 22 | 4 | 0 | 34 |
| 合併點 | 0 | 0 | 0 | 0 | 1 |
| 合計 | | | | | 141 |

「改到的範圍」看該 commit 改了哪些檔；「歸類」看的是測試：這份工作新寫的屬性測試有引用它、它自己附了測試、或兩者都沒有。

## 找到的反例

| # | 應該成立的規則 | 反例 | 使用者會遇到什麼 | 修在哪 |
|---|---|---|---|---|
| 1 | 不同的頁面不會被當成同一頁 | `https://en.wikipedia.org/wiki/Rust_(programming_language)` 與 `.../Rust_(video_game)` 得到同一個正規形 | 第二個連結被當成已收藏，存不進去 | `app/url_canon.py` `_link_in` |
| 2 | 句子裡的連結不論大小寫都認得出來 | `see HTTPS://example.com/a` 認不出連結，整句被當成位址 | 同一頁存成兩張卡 | `app/url_canon.py` |
| 3 | 正規形仍然是原本那個位址 | `http://[2001:db8::1]/x` 的方括號被拿掉，變成無效網址 | 連結打不開 | `app/url_canon.py` |
| 4 | 正規形再正規一次不會變 | `https://github.com/owner/.git`、`https://example.com/a/.git`、`a /` | 同一頁第二次存入時比對不到第一次 | `app/url_canon.py` |
| 5 | 用搜尋鍵一定找得到同一頁的舊連結 | `twitter.com/u/statuses/1`、`https://example.com:443/a`、路徑含 `Москва` | 已收藏的頁面再丟一次又存一張 | `app/url_canon.py` `search_key` |
| 6 | 模型回答裡的物件原樣讀回 | 字串值裡有 `<think></think>` 時那段被刪掉 | 摘要內容缺字 | `app/providers/openai_compatible.py` `json_part` |
| 7 | 同上 | 物件後面接一句話（`{"a": 1} 希望有幫助`） | 分析失敗 | 同上 |
| 8 | 問句裡的詞會被拿去搜尋 | 「向量資料庫是什麼」取不出「向量資料庫」 | 用問句搜尋找不到東西 | `app/database.py` `_CJK_STOP_WORDS` |
| 9 | 已存的金鑰不會出現在訊息或記錄裡，一部分也不會 | 金鑰 `myorg-sk-abcdefghijklmnop` 留下 `myorg-`；兩把金鑰一把以另一把開頭時留下尾巴 | 錯誤訊息露出金鑰的頭或尾 | `app/ai_status.py` `redact` |
| 10 | 內部位址不論怎麼寫都過不了網址檢查 | `http://127.1/`、`http://0x7f.0.0.1/`、`http://2130706433/`、`http://localhost./`、`http://127。0。0。1/` 通過 `validate_url` | 沒有實際影響：連線前還會再查一次解析結果並拒絕（`test_the_connection_refuses_a_name_that_resolves_inside`）。修的是第一道檢查 | `app/network.py` `validate_url` |
| 11 | 復原滑卡後，卡片和滑之前一模一樣 | 復原把 `updated_at` 寫成復原當下的時間 | 復原後卡片跑到清單最上面；還沒進過摘要的雷達卡會被當成剛分析完，列進下一次摘要 | `app/database.py` `record_swipe`、`undo_swipe_event` |

第 11 項只修了復原。滑卡本身也會改 `updated_at`，見「等使用者決定」。

## 查證過的規則

### 連結（`app/url_canon.py`）

| 規則 | 測試 | 結果 |
|---|---|---|
| 同一頁的各種寫法（協定與主機的大小寫、寫出預設埠、結尾斜線、片段、追蹤參數）只有一個正規形 | `test_every_link_to_a_page_has_one_canonical_form` | 成立 |
| 連結放進任何句子裡（括號、中文標點、大寫協定）都還是同一個連結 | `test_a_link_is_the_same_link_inside_any_sentence` | 修掉反例 2 與審查第 3 項之後成立 |
| IPv6 位址的連結正規化後仍指向同一個位址 | `test_an_ipv6_link_is_still_a_link_to_that_address` | 修掉反例 3 之後成立 |
| 不同頁面的正規形不同 | `test_different_pages_never_share_a_canonical_form`、`test_pages_with_brackets_in_the_address_stay_apart` | 修掉反例 1 之後成立 |
| 句子裡的連結只去掉句子的標點，不去掉連結自己的括號 | `test_a_link_inside_a_sentence_loses_the_sentence_not_its_own_brackets` | 成立 |
| 正規形再正規一次不變 | `test_canonical_form_is_stable` | 修掉反例 3、4 與第 2 輪順帶找到的兩處之後成立 |
| 只有連結樣式認得的才是連結；其餘文字是筆記，原樣保留 | `test_text_that_only_looks_like_a_link_is_kept_as_the_note_it_is` | 第 2 輪順帶找到並修掉之後成立 |
| 自己讀出的主機和 Python 讀的相同，只差非 ASCII 字母不轉小寫 | `test_the_host_of_a_link_is_the_one_python_reads_but_for_letters_outside_ascii` | 成立 |
| 追蹤參數拿掉，其他參數原樣留下 | `test_tracking_parameters_go_and_every_other_parameter_stays` | 成立 |
| YouTube 連結只看影片 id | `test_youtube_links_are_told_apart_by_video_and_by_nothing_else` | 成立 |
| GitHub 的子頁只有在要求時才併進 repo | `test_a_repository_page_folds_into_the_repository_only_when_asked` | 成立 |
| 搜尋鍵一定是同一頁每個連結的子字串（照 SQLite 的 `lower()` 算） | `test_search_key_is_inside_every_link_with_the_same_canonical_form`、`test_whatever_is_stored_holds_its_own_search_key` | 修掉反例 5、審查第 4 項與第 2 輪第 2 項之後成立 |

### 搜尋（`app/database.py`）

| 規則 | 測試 | 結果 |
|---|---|---|
| 搜尋字詞就是輸入的不重複字詞，放進 FTS 字串不會壞 | `test_search_words_are_the_distinct_words_typed_and_safe_inside_an_fts_string` | 成立 |
| 句子拆出來的詞都來自原句，數量有上限 | `test_sentence_terms_come_from_the_query_and_stay_few` | 成立 |
| 中文問句裡的詞會被取出來 | `test_a_term_inside_a_chinese_question_is_searched_as_a_term` | 修掉反例 8 之後成立 |
| `%`、`_`、`\` 當成字面字元比對 | `test_like_pattern_finds_the_word_as_written` | 成立 |
| 搜尋結果等於「含全部字詞的卡」，沒有就是「含任一字詞的卡」，筆數和清單一致 | `test_a_search_finds_exactly_the_cards_holding_the_words` | 成立 |
| 搜尋框輸入任何文字都不會出錯 | `test_no_text_typed_into_the_search_box_breaks_the_search` | 成立 |
| 新增、修改、刪除之後，搜尋索引和 `items` 一致 | `test_the_search_index_always_mirrors_the_items` | 成立 |

### 清單與數字（`app/database.py`）

| 規則 | 測試 | 結果 |
|---|---|---|
| 每個檢視列出的卡、顯示的筆數、規則算出來的卡，三者相同 | `test_every_view_lists_what_its_count_says_and_what_the_rule_says` | 成立 |
| 側邊欄每個數字等於點進去看到的卡數 | `test_sidebar_numbers_are_the_number_of_cards_behind_them` | 成立 |
| 各頁接起來就是整份清單，不重複不遺漏 | `test_pages_put_end_to_end_are_the_whole_list` | 成立 |
| 每張卡恰好屬於一種類型 | `test_every_item_is_exactly_one_kind` | 成立 |
| 刪掉的卡在整個資料庫裡都找不到它的 id | `test_a_deleted_card_is_named_nowhere_in_the_database` | 成立（向量表要有 sqlite-vec 才查得到，沒有就略過那張表） |
| 已收藏的頁面用任何一種連結都找得到，再存一次不會蓋掉原本的 | `test_a_page_already_kept_is_found_under_any_of_its_links_and_never_overwritten`、`test_older_twitter_links_and_explicit_ports_are_the_same_page`、`test_a_repository_with_git_a_post_on_the_other_domain_and_a_note_are_found_again`、`test_a_host_or_a_name_outside_ascii_is_found_again_and_not_kept_twice` | 修掉反例 5、審查第 4 項與第 2 輪第 2 項之後成立 |
| 一張卡只算一次滑卡；復原後卡片與主題權重整列和之前相同 | `test_a_swipe_counts_once_and_undo_puts_everything_back` | 修掉反例 11 之後成立 |

### 模型回答、文字、其他

| 規則 | 測試 | 結果 |
|---|---|---|
| 物件不論包在程式碼區塊、思考區塊或句子裡，都原樣讀回 | `test_the_object_in_a_models_answer_is_read_back_whole`、`test_thinking_anywhere_outside_the_strings_is_still_dropped` | 修掉反例 6、7 之後成立 |
| 被截斷、提早關閉或不是單一物件的回答會被拒絕，不會讀成裡面的某個物件或它的前半段 | `test_an_answer_cut_short_is_refused_not_read_as_something_inside_it`、`test_an_answer_that_is_not_one_object_is_refused`、`test_an_object_closed_too_early_is_refused_not_read_as_its_first_half` | 修掉審查第 2 項與第 2 輪第 1 項之後成立（物件前面有句子時的限制見「沒做到的」） |
| 字串裡直接換行也讀得回來 | `test_a_line_break_typed_raw_inside_a_string_is_accepted` | 成立 |
| 相似度是餘弦：和長度無關、自己對自己是 1 | `test_cosine_similarity_is_a_cosine` | 成立 |
| 版本號補零不影響比較 | `test_versions_are_equal_exactly_when_their_numbers_are` | 成立 |
| 字幕的中文字之間不加空白，中英之間加 | `test_auto_caption_tokens_join_without_spaces_between_chinese_characters`、`test_caption_lines_join_with_a_space_except_between_chinese_characters` | 成立 |
| 靜音主題只比對完整的詞；中文主題出現就算；卡片的網址不算 | `test_a_tag_is_found_as_a_word_of_its_own_only`、`test_a_chinese_tag_is_found_anywhere`、`test_the_address_of_an_item_never_mutes_it` | 成立 |
| 任何失敗都翻得出種類和一句提示 | `test_every_failure_translates_to_a_kind_and_a_hint` | 成立 |
| 已存的金鑰整把遮掉；長得像金鑰的字串不論旁邊是什麼也遮掉 | `test_a_saved_key_never_survives_redaction`、`test_a_saved_key_is_masked_whole_not_in_part`、`test_a_key_next_to_or_across_another_is_hidden_with_it`、`test_two_saved_keys_that_overlap_leave_nothing_of_either` | 修掉反例 9 與審查第 1 項之後成立 |
| 內部位址的各種寫法（IPv4、對映的 IPv6、6to4、NAT64、舊式數字寫法）都被拒絕 | `test_an_address_inside_the_network_is_refused_however_it_is_written`、`test_an_address_in_an_older_spelling_is_refused_before_anything_resolves_it`、`test_every_spelling_of_this_machine_is_refused`、`test_an_address_written_with_other_full_stops_or_digits_is_refused`、`test_local_names_credentials_other_ports_and_other_schemes_are_refused` | 修掉反例 10 與審查第 6 項之後成立 |
| 合法的公開位址不會被擋；拒絕時一律是同一種錯誤，`/api/ingest` 回 400 | `test_public_addresses_are_still_let_through`、`test_a_refusal_is_always_the_same_kind_of_error`、`test_an_address_nothing_can_read_is_turned_down_at_the_door` | 第 2 輪第 3 項：測試改成直接看拒絕時拋出的錯誤之後成立 |
| 名稱解析到內部位址就不連線，就算同時也解析到公開位址 | `test_the_connection_refuses_a_name_that_resolves_inside` | 成立 |
| 存下來的頁面不會執行任何東西，也不會載入別的文件 | `test_nothing_in_a_snapshot_runs_or_loads_another_document` | 成立 |
| 文字清理做兩次和做一次一樣 | `test_cleaning_a_models_text_twice_changes_nothing_more` | 成立 |
| 通知狀態寫下去再讀回來相同；其他內容不會被讀成狀態 | `test_a_notification_state_reads_back_as_written`、`test_anything_else_in_that_column_is_not_a_notification_state` | 成立 |

## 審查找到的（第 1 輪，`reports/2026-12-09-pr5-review-r1.md`）

| # | 問題 | 是不是這個 PR 帶進的 | 怎麼修 |
|---|---|---|---|
| 1 | 先遮已存金鑰會把旁邊「長得像金鑰」的字串切開，後半段露出來；兩把已存金鑰在訊息裡重疊時第二把的尾巴露出來 | 是（回歸） | `redact` 改成在原訊息上一次找出全部要遮的範圍，合併後再遮 |
| 2 | 回答被截斷或壞掉時，`json_part` 會回傳裡面的某個物件，失敗的分析被當成成功；開頭有 BOM 或一句話時 `<think>` 沒拿掉 | 是（回歸） | 不再逐個 `{` 嘗試。只有整段是單一物件才採用；否則照原本的做法交給呼叫端的解析器拒絕 |
| 3 | 單獨一個連結後面緊接 `)` 或中文時，整串被當成連結 | `)` 是回歸；中文標點在 `main` 上就是這樣 | 連結沒打開的括號就是連結的結尾；中文標點一律結束連結 |
| 4 | 搜尋鍵不在已存連結裡：帶 `.git` 的 GitHub 子頁、另一個網域的 Threads 貼文、沒有 ASCII 的筆記 | 筆記是回歸；另外兩個是修反例 5 時沒顧到 | GitHub 的 owner/repo 與其餘路徑分開取；Threads 不用網域；筆記用原文 |
| 5 | `repo.git.git` 再正規一次會變 | 否（反例 4 沒修完） | 結尾的 `.git` 重複幾次都拿掉 |
| 6 | `127。0。0。1`、`localhost。` 通過第一道檢查（連線層仍會擋） | 否 | 連同 HTTP 客戶端實際讀到的主機名稱一起檢查；它讀不了的名稱一律拒絕 |
| 7 | 把反例 2、3 的修正還原，測試仍然全過 | 是（測試沒鎖住） | 新增兩條測試；這一輪 18 項突變只有 1 項沒被測試抓到（見「沒做到的」） |
| 8 | 這份報告寫錯：`www.`、`m.` 並不會併成同一頁；fix commit 少算 1 個（`32e72a2`） | 是 | 已更正 |

## 審查找到的（第 2 輪，`reports/2026-12-09-pr5-review-r2.md`）

| # | 問題 | 是不是這個 PR 帶進的 | 怎麼修 |
|---|---|---|---|
| 1 | 物件提早關閉時（`{"a": 1}, "b": 2}`、`{"ok": true}} extra`、`{"a": 1}]`），`json_part` 回傳前半段，後面的欄位不見：分析少了後半，雷達判斷裡的 `"relevant": false` 被丟掉 | 是（回歸，第 1 輪的修正帶進的） | 物件後面只接受一句話：出現 `{`、`}`、`[`、`]`、`"` 任一個，或緊接著 `,`、`:`，就照 `main` 的做法交給呼叫端的解析器拒絕 |
| 2 | 搜尋鍵：主機沒有 ASCII（`http://中文/`）時是空字串，同一頁會存成兩張；主機、GitHub 或 Threads 的名稱含 `İ`、開爾文符號時，搜尋鍵不在已存連結裡。屬性測試的輸入範圍裡就有這些反例，只是固定 100 例沒抽到 | 空字串是回歸；其餘在 `main` 上就有 | 根因是正規形用 Python 的 `lower()`，它會動非 ASCII 字母，SQLite 的 `lower()` 不會。正規形改成只把 ASCII 字母轉小寫（主機、GitHub 的 owner 與 repo、Threads 的使用者名稱），搜尋鍵照同一種方式取，主機不論有沒有 ASCII 都能用 |
| 3 | `validate_url` 新加的 `httpx.InvalidURL` 捕獲沒有測試鎖住：拿掉後測試全過，但 `/api/ingest` 收到 `http://１２７.０.０.１/` 會回 500 | 是（測試沒鎖住） | 產品碼沒動。測試改成直接看 `validate_url` 拋出的錯誤（原本用 `is_safe_url`，它把任何錯誤都算成「不安全」）；輸入加上 HTTP 客戶端讀不了的主機；另加 `/api/ingest` 回 400 的測試 |

修第 2 項時用隨機輸入對照前一版，又找到 4 個同類問題，一併修掉：

- Python 的 `urlsplit` 會把不是連結的文字讀成連結：它會拿掉任何位置的換行與 tab，主機可以是引號開頭或一個空白。這種文字的正規形再讀一次會變，搜尋鍵也不在原文裡（`http://<host>/api/v1` 換行再接第二行）。現在只有連結樣式（`http://` 或 `https://` 後面接著非空白字元）認得的才是連結，其餘是筆記。
- 比對 `https://` 不分大小寫時，`s` 會配到長 s（`ſ`），`httpſ://…` 被當成連結，筆記的其餘文字被丟掉。改成只認 ASCII 字母。
- 主機只有 `www.` 時被當成筆記，搜尋鍵取到整個正規形，不在已存連結裡。
- 連結的 `user@` 段裡有左括號時，正規形再正規一次會變：那一段不會留下來，它打開的括號卻算進去了。

### 第 2 輪修正帶來的行為改變

- 主機、GitHub 的 owner 與 repo、Threads 的使用者名稱裡，非 ASCII 字母不再轉小寫。`HTTP://ПРЕЗИДЕНТ.РФ/` 與 `http://президент.рф/` 不再是同一個正規形。資料庫用 SQLite 的 `lower()` 找舊連結，這兩種寫法在 `main` 上本來就互相找不到；只在 Python 裡比對正規形的地方（雷達去重、引用）以前會當成同一頁，現在不會。瀏覽器複製出來的網址是小寫或 Punycode，GitHub 與 Threads 的名稱只有 ASCII。
- `http://<host>/api` 換行再接文字、`http://"x"` 這類文字，以前被當成連結，現在是筆記，正規形就是原文。
- 模型回答的物件後面如果有引號或括號（例如結語裡引用了一個詞），會被拒絕。這和 `main` 相同；第 1 輪修正之後曾經讀得出來。

## 等使用者決定

滑卡會把卡片的 `updated_at` 改成滑的當下（`app/database.py` `record_swipe`）。清單照 `updated_at` 排序，雷達摘要也用它判斷哪些卡是新分析的。`update_item_field` 和 `set_items_archived` 都寫明「切換狀態不改 `updated_at`」，滑卡是唯一的例外。

- 維持現狀：在雷達按「想看」的卡會出現在收件匣最上面；這張卡如果還沒進過摘要，會被當成新分析的卡列進下一次摘要（`app/radar/scheduler.py` `_daily_digest_candidates` 只排除最近 20 次摘要列過的卡）。
- 改成不動 `updated_at`：和其他狀態切換一致，摘要不會重複；按「想看」的卡留在原本的時間位置，不會跳到最上面。

這會改變使用者看到的排序，所以沒有動。

## 沒做到的

- 物件前面的句子裡如果有大括號（`說明 {如下}: {"a": 1}`），回答仍然讀不出來，和 `main` 一樣。要支援就得猜哪個 `{` 才是物件，審查第 2 項就是這樣出事的。
- 單獨一個連結結尾的 `.`、`,` 會保留（句子裡的才去掉）；連結裡沒有成對的 `)` 會被當成連結的結尾。
- 物件前面有句子、或包在程式碼區塊裡時，物件後面多出來的東西仍然被略過（`Here: {"a": 1}, "b": [2]` 讀成 `{"a": 1}`），和 `main` 相同。要拒絕就會讓 `main` 讀得出來的回答變成讀不出來，沒有動。
- X（推特）的使用者名稱仍用 Python 的 `lower()`。搜尋鍵只用貼文編號，不受影響。
- 追蹤參數的名稱也用 Python 的 `lower()` 比對，名稱是 `p`、開爾文符號、`_` 開頭的參數會被當成 `pk_` 追蹤參數拿掉。和 `main` 相同，沒有動。
- 第 2 輪修正之後另做 20 項突變（模型回答 6 項、連結 11 項、網址檢查 3 項），19 項被測試抓到；沒抓到的是下一條說的那一項。
- `validate_url` 同時檢查「照字面讀到的主機」與「HTTP 客戶端讀到的主機」。把前者拿掉，現有測試不會變紅：目前找不到兩者讀法不同、又只有前者擋得到的輸入，留著防兩種解析器不一致。
- 34 個 fix 沒有任何測試。其中 22 個只改介面（版面、樣式、文案），這類問題由 `scripts/verify_mobile_webkit.py` 與 `frontend/tests/mobile-guardrails.test.mjs` 把關，沒有逐一對回 commit；4 個是安裝腳本、CI 或文件；8 個是後端邏輯，在下表標為「沒有測試」。
- 79 個「原有測試鎖住」是範例測試，沒有改寫成屬性。其中適合寫成屬性的（連結、搜尋、解析、遮蔽、網址檢查）已經寫了；其餘多半是流程（排程、佇列、通知、安裝），輸入空間小，改寫沒有多查到東西。
- 「原有測試鎖住」只確認該 commit 附了測試，沒有逐一做突變驗證那些測試真的會在 bug 回來時變紅。
- 網址檢查對一般網域名稱（例如會解析到 `127.0.0.1` 的公開網域）只能靠連線層擋，這一層用替身解析器測過，沒有對真的 DNS 測。
- 搜尋結果同一秒建立的卡之間沒有固定的先後（排序只到 `created_at`）。屬性測試沒有找到分頁重複或遺漏的反例，沒有改。
- 前端 `frontend/src/lib/wall.ts` 的 `itemKind` 和後端 `item_kind` 必須一致，目前沒有測試同時檢查兩邊。

## 怎麼跑

```
pytest tests/test_fix_history_properties.py tests/test_store_invariants.py
HYPOTHESIS_PROFILE=explore pytest tests/test_fix_history_properties.py
```

預設是固定種子的 100 例，每次結果相同；`explore` 跑 2,000 例。設定在 `tests/conftest.py`。

## 全部 fix commit

| commit | 日期 | 標題 | 改到的範圍 | 歸類 | 鎖住它的測試 |
|---|---|---|---|---|---|
| `32e72a2` | 2026-12-09 | fix(install): 補上全新環境驗收的 L1–L6 缺口 (#4) | 後端邏輯 | 原有測試鎖住 | `test_app_settings.py`、`test_fresh_install_gaps.py` |
| `6acfa62` | 2026-12-08 | Merge pull request #3 from b40609/fix/watchdog-no-vbscript | — | 合併點 | — |
| `3877d0c` | 2026-12-08 | fix(install): 比對排程路徑改成不分大小寫 | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_watchdog_launcher.py` |
| `e20a3b5` | 2026-12-08 | fix(install): watchdog 排程改用 pythonw 跑啟動器，不再依賴 VBScript | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_watchdog_launcher.py` |
| `88d62ea` | 2026-12-07 | fix(ci): 修補長逐字稿非字串回傳防呆、.gitignore 誤掩 app/local_ai、deptry 與測試 stub | 後端邏輯 | 原有測試鎖住 | `test_agent_eval_loop.py`、`test_e2_e3.py`、`test_metadata_only.py` 等 5 檔 |
| `8d947c7` | 2026-12-07 | fix(watchdog): 過濾非本機代理埠口避免誤攔 Tailscale Serve，並正規化 yt-dlp 零填充版本比對 | 安裝、腳本、CI 或文件 | 寫成屬性 | `test_fix_history_properties.py` |
| `cb2cbeb` | 2026-12-02 | fix: 收斂 GPT-6.2 Sol 複審全部邊界（Transactional Outbox、評估快照封入收據、貼文改寫防重抓、junction 攔截、清單布林驗證與在線快照保護） | 後端邏輯 | 原有測試鎖住 | `test_digest_and_burn.py` |
| `ead6029` | 2026-12-02 | fix: 收斂跨家複驗 3 項 P2 邊界（帳本預設跟隨 DB 目錄、合併卡逐筆寫入收據與線上快照二次確認） | 後端邏輯 | 原有測試鎖住 | `test_digest_and_burn.py` |
| `cdd9e24` | 2026-12-02 | fix: 補齊 internalized_ledger 跨專案雙向檢索相容欄位 | 後端邏輯 | 原有測試鎖住 | `test_digest_and_burn.py` |
| `b380138` | 2026-11-30 | fix: 依跨家審查收斂 7 項 P1 與 P2（權重快照還原、snooze 隔離、冪等分流、回覆去重、主題 Lint 否定詞、前端競態與水平手勢） | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `f423c1d` | 2026-11-29 | fix(radar): 雷達找到的東西留在雷達，使用者加星或按想看才進主收件匣 | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `99b0b04` | 2026-11-29 | fix(archive): 側邊欄分類數字不算封存卡，和點進去列出的張數一致 | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `49f7d25` | 2026-11-29 | fix(fanout): 收藏內提到的網址只對 GitHub／Hugging Face repo 自動開子卡，並標成 fanout | 後端邏輯 | 原有測試鎖住 | `test_fanout_child_cards.py` |
| `5ff2bb9` | 2026-11-29 | fix(youtube): 子專案比對認得 owner、中文自動字幕不再每字一空格 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `13d2675` | 2026-11-28 | fix(covers): 卡片縮圖改由本機代理與磁碟快取供應，消除 Bilibili 403 與 GitHub OG 429 主控台錯誤 | 後端邏輯 | 原有測試鎖住 | `cover-cache.test.mjs`、`wall.test.mjs`、`conftest.py` 等 4 檔 |
| `c7542e0` | 2026-11-27 | fix(monitor): watchdog 寫記錄與無法重啟通知不再中止復原、Telegram 跳過改看時間與例外種類（審查 P1-1、P1-2、P1-4） | 後端邏輯 | 原有測試鎖住 | `test_monitoring_guardrails.py` |
| `bab0135` | 2026-11-27 | fix(cost): 額度通知去重鍵在重啟後恢復與編輯連線時也會重置（審查 P1-3） | 後端邏輯 | 原有測試鎖住 | `test_cost_guardrails.py` |
| `508d84e` | 2026-11-27 | fix(freellmapi): 依第二輪跨家複審修齊零寫入 dry-run、Cloudflare 金鑰格式、重跑保留與兩步確認 | 後端邏輯 | 原有測試鎖住 | `test_freellmapi_bridge.py` |
| `15cbc6a` | 2026-11-27 | fix(monitor): Telegram 毒訊息連續失敗 5 次跳過並通知，watchdog 卡死自動重啟並通知 | 後端邏輯 | 原有測試鎖住 | `test_monitoring_guardrails.py` |
| `9bd5588` | 2026-11-27 | fix(freellmapi): harden loopback bridge against proxy/userinfo and preserve peer slot models | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_freellmapi_bridge.py` |
| `1806d87` | 2026-11-27 | fix(trial): 「待決」改成實驗功能預設關閉，前端 commit 門禁 lint 失敗就擋 | 後端邏輯 | 原有測試鎖住 | `settings-sections.test.mjs`、`test_experiment_settings.py` |
| `b1334b6` | 2026-11-27 | fix(trial): 台灣對等資源拿掉英文 run、偵測 ffmpeg、試用指南改成實測延遲 | 後端邏輯 | 原有測試鎖住 | `test_ai_connections.py`、`test_tool_resolver.py` |
| `a56f2fe` | 2026-11-27 | fix: 依跨家 Opus 5.5 審查修齊 setup_cli 非同步、UTF-8、FreeLLMAPI 契約與 profile 容錯 | 後端邏輯 | 原有測試鎖住 | `test_mcp_profiles.py` |
| `6940d7f` | 2026-11-25 | fix(eval): OmniKitAdapter 相容 OmniKit 無帳本同步器（config.json 與 skill junction） | 後端邏輯 | 原有測試鎖住 | `test_agent_eval_loop.py` |
| `2f1edb9` | 2026-11-25 | fix(scripts): 重分析被 Vertex 限速（429）時改問同連線的備援模型（--fallback-model） | 安裝、腳本、CI 或文件 | 沒有測試 | — |
| `64feb20` | 2026-11-24 | fix(runtime): 啟動時自動導正短命 Agent 暫存目錄，防止背景服務因 TEMP 失效報 WinError 3 | 後端邏輯 | 原有測試鎖住 | `test_runtime_env.py` |
| `8e06f82` | 2026-11-24 | fix(mobile): 修復實機藍框殘留、清單破版、Dialog 暗幕失效與全站 WebKit 行動端細節 | 後端邏輯 | 原有測試鎖住 | `mobile-guardrails.test.mjs`、`ui-reliability.test.mjs` |
| `2aee15d` | 2026-11-24 | fix(ci): 修正 starlette 間接匯入、run_pipeline 預設參數相容性與 MCP 文件工具清單同步 | 後端邏輯 | 沒有測試 | — |
| `d05d18c` | 2026-11-24 | fix(mobile): 修復 iOS 捲動卡住需放手重滑問題（移除 content-visibility 陷阱、鎖定外層殼與捲動鏈、改被動觸控與輕量遮罩） | 介面 | 原有測試鎖住 | `pwa-contract.test.mjs` |
| `babb216` | 2026-11-24 | fix(mobile): 將 iOS 獨立 PWA 頂部緩衝由 28px 調整為 18px，平衡清晰度與留白 | 介面 | 原有測試鎖住 | `pwa-contract.test.mjs` |
| `8c7b5ed` | 2026-11-24 | fix(mobile): 補齊提問頁關閉鈕與全螢幕架構圖的 iOS PWA 頂部安全緩衝避讓 | 介面 | 沒有測試 | — |
| `4e5ac4d` | 2026-11-24 | fix(mobile): 修正 iOS 獨立 PWA 頂部系統模糊帶壓到 Header，依實機量測加上 28px 純色緩衝 | 介面 | 原有測試鎖住 | `pwa-contract.test.mjs` |
| `b7f2ab0` | 2026-11-24 | fix(mobile): 修正多行限流狀態圓點對齊、長模型路徑截斷與底部收件匣計數上限 | 介面 | 沒有測試 | — |
| `860e5ba` | 2026-11-24 | fix(mobile): 修正設定頁 AI 連線長狀態撐寬造成手機畫面左右晃動，並鎖定全站主捲動區橫向溢位 | 介面 | 沒有測試 | — |
| `b4456f3` | 2026-11-23 | fix(ai): 依 11-23 官方查證更新 6 張免費服務卡片 | 後端邏輯 | 沒有測試 | — |
| `a766e1c` | 2026-11-22 | fix(ai): 依 11-22 官方查證更新 18 張免費服務卡片的模型、限額與查證日期 | 後端邏輯 | 原有測試鎖住 | `test_extra_body.py` |
| `b7c1e69` | 2026-11-22 | fix(ai): 免費額度整期用完或要求等超過 90 秒的限流，不再原地等兩輪才換下一條連線 | 後端邏輯 | 原有測試鎖住 | `test_ai_failure_handling.py` |
| `0500b18` | 2026-11-22 | fix(ui): 原文空狀態補回原網頁入口、筆記不再顯示無效連結與快照、換篇無原文切回分析、未分析項目複製改標題連結、頂欄 Inbox 中文化 | 介面 | 沒有測試 | — |
| `f9be735` | 2026-11-21 | fix(ai): 修正開源專案比對同名跨領域誤判與清單筆數不一致 | 後端邏輯 | 原有測試鎖住 | `test_tool_resolver.py` |
| `6e95954` | 2026-11-20 | fix(ui): 修正右欄相關收藏溢位、Inbox 分類中文化、多連線警示收斂與無圖卡片邊框 | 介面 | 原有測試鎖住 | `format-display.test.mjs`、`service-banner.test.mjs` |
| `d6b4180` | 2026-11-18 | fix: 依新使用者實測修正首次引導、簡繁混雜、打不開的連結、長影片與社群貼文提示 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `1a9e2bc` | 2026-11-18 | fix(ai): 已裝 Ollama 的電腦，搜尋升級說明改成只要下載向量模型；服務選項拿掉訓練說明 | 後端邏輯 | 原有測試鎖住 | `setup-wizard.test.mjs`、`test_ai_connections.py` |
| `cc9e07f` | 2026-11-18 | fix(ai): 全新安裝只把 Ollama 裡已下載的模型排進用途；README 安裝步驟改回 pip | 後端邏輯 | 原有測試鎖住 | `test_ai_connections.py` |
| `1c47c5c` | 2026-11-18 | fix(ui): 金鑰失效時先自動試本機登入，這台電腦上不再跳出登入框 | 介面 | 寫成屬性 | `test_fix_history_properties.py` |
| `583f20f` | 2026-11-17 | fix(ui): 架構圖一區卡片太多時在文字欄內換行蛇行，不再整張退成直排；修第三個入口線穿過入口線 | 介面 | 原有測試鎖住 | `archchart-layout.test.mjs` |
| `f3195f0` | 2026-11-17 | fix(ai): 全新安裝不用註冊就能分析；修掉分析裡有架構圖就判定失敗的 JSON 擷取 bug | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `2e5bcad` | 2026-11-17 | fix(ui): 照 Hydrogen 審查修閱讀改版：Service Worker 能安裝、全螢幕圖的 Esc 與快捷鍵不再關掉背後的文章、換文章回到頂端 | 介面 | 原有測試鎖住 | `pwa-contract.test.mjs` |
| `810dc69` | 2026-11-17 | fix(ui): 改過「請求最小間隔」或「同時請求數」後儲存 AI 連線不再出現 trim is not a function | 介面 | 沒有測試 | — |
| `7998763` | 2026-11-17 | fix(ui): AI 連線的「請求最小間隔」填 1 秒這類整數不再被瀏覽器擋下 | 介面 | 沒有測試 | — |
| `4644f8a` | 2026-11-17 | fix(ui): 側邊預覽的頂部也從三層併成一層（面板夠寬時）或兩層（窄面板、手機），分頁和分類不再各佔一行 | 介面 | 沒有測試 | — |
| `ec651cd` | 2026-11-17 | fix(scripts): GitHub 架構圖重跑腳本會先載入設定頁存的值，才會用到 GitHub Token | 安裝、腳本、CI 或文件 | 沒有測試 | — |
| `f2c0fce` | 2026-11-17 | fix(ui): 資訊欄開著時，「離線快照」從標題下方移進資訊欄，標題下不再只剩一顆按鈕 | 介面 | 沒有測試 | — |
| `d73f145` | 2026-11-17 | fix(github): GitHub 額度用完或查不到專案時，不再整篇收藏失敗（回傳空的檔案清單，分析照常進行） | 後端邏輯 | 原有測試鎖住 | `test_arch_block.py` |
| `b6171ad` | 2026-11-17 | fix(ui): 閱讀畫面的捲軸改成細、透明，滑過才淡淡浮現；資訊欄內容不再貼著捲軸 | 介面 | 沒有測試 | — |
| `b888c19` | 2026-11-17 | fix(pwa): 首頁不再預先快取，打開網站一律先向伺服器拿最新版，連不上才用上次的 | 介面 | 沒有測試 | — |
| `f718194` | 2026-11-17 | fix(ui): 文章資料重新載入但內容沒變時，架構圖與流程圖不再被拆掉後停在空白（只剩線） | 介面 | 沒有測試 | — |
| `9530805` | 2026-11-17 | fix(ui): 照 Hydrogen 審查修架構圖：入口線不再和跨區線交叉或穿過旁支卡、說明框不蓋自己、滑過與點開不打架、淺色主題線與重點框加深、鍵盤開關說明框會移焦點 | 後端邏輯 | 原有測試鎖住 | `archchart-layout.test.mjs`、`test_arch_block.py` |
| `85e626e` | 2026-11-17 | fix(ui): 架構圖滑過時線上的字一起退後、重點卡改細框、小標籤改等寬字、說明框挑不擋上下游的位置 | 介面 | 沒有測試 | — |
| `55ddc63` | 2026-11-16 | fix(ui): 架構圖的線不再穿過區名、卡片照內容長高、名稱可排兩行 | 介面 | 原有測試鎖住 | `archchart-layout.test.mjs` |
| `8dfd8ac` | 2026-11-16 | fix(ui): 架構圖配色改成群組只留框線、卡片加淡邊，背景、群組、卡片不再疊在一起 | 介面 | 沒有測試 | — |
| `a8486d4` | 2026-11-16 | fix(ui): agent 架構圖的行號連結點得開、載入時顯示進度；指令提醒別在同步資料夾跑 Archify | 後端邏輯 | 原有測試鎖住 | `test_deep_diagram.py` |
| `0761a1d` | 2026-11-14 | fix(ui): 流程圖在寬螢幕放寬、卡片加回一行說明，修光束穿過卡片 | 介面 | 沒有測試 | — |
| `a500d9f` | 2026-11-14 | fix(ui): 流程圖減量：卡片只留標題，細節移到說明列跟著光束逐步講 | 介面 | 沒有測試 | — |
| `45c8617` | 2026-11-14 | fix(ui): 流程圖改成橫排換行並修掉重疊，動畫改成近卡片減速 | 介面 | 沒有測試 | — |
| `27795b1` | 2026-11-14 | fix(ui): 流程圖重新設計前先不顯示 | 介面 | 沒有測試 | — |
| `0da4d8f` | 2026-11-14 | fix(watchdog): Ollama 停掉時每分鐘自動拉起來，並保留輸出供查原因 | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_first_day_fixes.py` |
| `bd12db1` | 2026-11-14 | fix(ai): 流程圖標籤不加引號，避免 JSON 被未跳脫的雙引號弄斷 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `b358eb2` | 2026-11-14 | fix(ai): 模型 JSON 字串裡的直接換行改為可接受 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `b4e0017` | 2026-11-12 | fix(network): HTTPS 改用作業系統的憑證庫驗證，公司網路做 TLS 檢查時不再全部連不上 | 後端邏輯 | 原有測試鎖住 | `test_truststore.py` |
| `747de4f` | 2026-11-09 | fix(reel): 短影音畫面改由分析槽位讀圖，Facebook 登入頁不再洗掉貼文文字 | 後端邏輯 | 原有測試鎖住 | `test_openai_response_parsing.py`、`test_reel_vision.py` |
| `674674b` | 2026-11-12 | fix(brain): 提問與 agent 檢索略過沒有內容可引用的收藏 | 後端邏輯 | 原有測試鎖住 | `test_ask_retrieval.py` |
| `ec8c226` | 2026-11-12 | fix(onboarding): 略過的步驟不打勾，服務商卡片內容靠上 | 介面 | 沒有測試 | — |
| `dc7852a` | 2026-11-12 | fix: 新安裝第一天遇到的幾個小問題 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `9385e71` | 2026-11-12 | fix(vector): 查詢向量和索引不同模型時只用關鍵字，備援向量不再寫進索引 | 後端邏輯 | 原有測試鎖住 | `test_fix_vector_query.py` |
| `343e0bc` | 2026-11-12 | fix(search): 中文整句問句找得到收藏，不再整句當成一個詞 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `49b4787` | 2026-11-12 | fix(ingest): 沒有 AI 連線時也能收藏，標成「尚未分析」，接上後補分析 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `4275b78` | 2026-11-12 | fix(settings): 寬螢幕時內容靠近左側導覽，開關開啟時的滑塊改成白色 | 介面 | 沒有測試 | — |
| `0d180ad` | 2026-11-12 | fix(ui): 對話框與各處文字照設計規則清理用詞，內文提到 14px | 介面 | 原有測試鎖住 | `radar-schedule.test.mjs` |
| `83ae7c5` | 2026-11-11 | fix(ui): 清單在閱讀面板旁邊不再留空，專案卡在閱讀面板用 2:1 的框 | 介面 | 沒有測試 | — |
| `5a4c1ff` | 2026-11-11 | fix(ui): 手機的頁籤列放得下五個類型，閱讀面板封面降低高度，版本號測試改看頭像選單 | 介面 | 原有測試鎖住 | `test_version.py` |
| `331d1da` | 2026-11-11 | fix(session): 免登入的啟動紀錄保留設定名稱，測試改看一般紀錄 | 後端邏輯 | 原有測試鎖住 | `test_local_auth_proxy.py` |
| `f3d3fab` | 2026-11-11 | fix(session): 免登入的啟動訊息改成一般紀錄，Tailscale 文件的預設值跟著更新 | 後端邏輯 | 沒有測試 | — |
| `5cf849b` | 2026-11-11 | fix(snapshot): 離線快照改在沙箱 iframe 裡顯示，不再當成同源頁面開啟 | 介面 | 寫成屬性 | `test_fix_history_properties.py` |
| `3645a5f` | 2026-11-11 | fix(queue): 單筆任務加上逾時與重試上限，卡住或當機循環不再拖垮整個佇列 | 後端邏輯 | 原有測試鎖住 | `test_ai_failure_handling.py` |
| `3013049` | 2026-11-11 | fix(pipeline): AI 分析失敗時不再存成完成的空白項目，把原因交給呼叫端 | 後端邏輯 | 沒有測試 | — |
| `ade4e7a` | 2026-11-11 | fix(ai): 服務商回 400 或空白內容時不再當成成功，備援鏈會換下一條連線 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `a246302` | 2026-11-11 | fix(vector): 刪除項目時一併刪除向量，重建工具可清掉孤兒向量 | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `5aaa9ba` | 2026-11-11 | fix(setup): Skill 的範例答案改成伺服器接受的欄位，補上登入說明 | 安裝、腳本、CI 或文件 | 沒有測試 | — |
| `70908e8` | 2026-11-11 | fix(setup): 一行安裝先去掉 BOM，缺工具時不再關掉 PowerShell 視窗，前端改用 npm.cmd 建置 | 安裝、腳本、CI 或文件 | 沒有測試 | — |
| `a19d302` | 2026-11-11 | fix(vector): 向量搜尋回傳真正的 cosine 相似度，不再把 L2 距離當 cosine 換算 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `b64e965` | 2026-11-11 | fix(import): 不排 AI 的書籤匯入與示範資料不再蓋掉已存在的項目 | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `a014c93` | 2026-11-11 | fix(snapshot): 離線快照移除會執行或載入內容的標籤，回應加上沙箱標頭，並驗證項目 id | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `7174a62` | 2026-11-11 | fix(radar): 摘要產生失敗時不存不推播，雷達設定補上數值範圍檢查 | 後端邏輯 | 原有測試鎖住 | `test_radar_digest.py` |
| `b3918b2` | 2026-11-11 | fix(fts): 全文索引只在文字欄位變動時重建，備份前整理索引並回收空頁 | 後端邏輯 | 寫成屬性 | `test_store_invariants.py` |
| `87c86ba` | 2026-11-11 | fix(radar): Dream Pass 改走雷達的 AI 連線，後備寫法不再預設領域 | 後端邏輯 | 原有測試鎖住 | `test_b_full_features.py`、`test_fix_dreampass_llm.py` |
| `21a5a4a` | 2026-11-11 | fix(radar): 待分析項目一輪只分析一次，分析完不再被存回待分析 | 後端邏輯 | 原有測試鎖住 | `test_radar_cycle_pending.py` |
| `6d56a5d` | 2026-11-11 | fix(search): 多個詞預設都要命中，結果依相關性排序 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py`、`test_store_invariants.py` |
| `4b8283a` | 2026-11-11 | fix(radar): 靜音預篩改成整詞比對，不再比對網址 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `f7a38d2` | 2026-11-09 | fix(video): 平台自動字幕只收影片原本語言的那一條，中文影片不再拿到英文翻譯 | 後端邏輯 | 原有測試鎖住 | `test_transcript.py` |
| `0501716` | 2026-11-09 | fix(video): 影片改讀字幕或本機語音轉錄，讀不到逐字稿就標成擷取失敗並自動重抓 | 後端邏輯 | 原有測試鎖住 | `test_metadata_only.py`、`test_reel_unavailable.py`、`test_transcript.py` |
| `978e701` | 2026-11-08 | fix(refetch): 別的流程改寫過的項目不當成已重抓，免得超過 7 天都輪不到 | 後端邏輯 | 原有測試鎖住 | `test_refetch.py` |
| `b1c5b24` | 2026-11-08 | fix(parsers): npm 套件頁改讀 registry，YouTube 下載用 deno 解驗證 | 後端邏輯 | 原有測試鎖住 | `test_npm_and_ytdlp.py`、`test_optional_dependencies.py` |
| `06d524b` | 2026-11-08 | fix(parsers): X 貼文改從公開鏡像讀取，擷取失敗的項目背景自動重抓 | 後端邏輯 | 原有測試鎖住 | `test_refetch.py`、`test_x_posts.py` |
| `dd5084d` | 2026-11-07 | fix(ai): Gemini 與 Vertex 呼叫加上 15 分鐘逾時，連線卡住不再永遠等下去 | 後端邏輯 | 原有測試鎖住 | `test_b_full_features.py`、`test_fix_gemini_async.py`、`test_vertex_card.py` |
| `040019b` | 2026-11-07 | fix(pipeline): 擷取到的只是錯誤頁或擋爬頁時，不再讓 AI 寫深度分析 | 後端邏輯 | 原有測試鎖住 | `test_blocked_items_script.py`、`test_blocked_page.py`、`test_bookmarklet_ingest.py` |
| `7d99484` | 2026-11-07 | fix(scripts): 重新分析只處理備份裡有的項目，備份後才收進來的不動 | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_reanalyze_items.py` |
| `76adfd6` | 2026-11-06 | fix(ai): 連線換到別張卡片時，改用新卡片的能力，不沿用舊卡片的 | 後端邏輯 | 原有測試鎖住 | `test_vertex_card.py` |
| `62adaa9` | 2026-11-06 | fix(ai): Vertex 卡片不能解析 YouTube 影片，不讓它排進影片用途 | 後端邏輯 | 原有測試鎖住 | `test_vertex_card.py` |
| `e7ab107` | 2026-11-06 | fix(radar): 雷達去重比對同一頁，不把 repo 的新 release 當成已收錄 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `5d8e523` | 2026-11-06 | fix(dedupe): 網址正規化只去掉追蹤參數，不同 YouTube 影片不再被當成同一支 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py`、`test_store_invariants.py` |
| `276ca73` | 2026-11-06 | fix(ai): 舊設定搬移時，不把沒有向量的服務商放進向量備援 | 後端邏輯 | 原有測試鎖住 | `test_ai_connections.py` |
| `533a5f0` | 2026-11-05 | fix(settings): 用設定頁連結打開時不再卡在「讀取中」 | 介面 | 沒有測試 | — |
| `155b049` | 2026-11-05 | fix(brain): Ask Brain 不再被本機模型的上下文長度截斷 | 後端邏輯 | 原有測試鎖住 | `test_brain_context.py` |
| `af86aef` | 2026-11-05 | fix(radar): 每日摘要準時送出、LINE 收得到雷達通知、重要項目不再要求自動收藏 | 後端邏輯 | 原有測試鎖住 | `test_radar_notifications.py` |
| `3cdf412` | 2026-11-04 | fix(tests): 測試網路防護擋住 Windows 非同步連線、UDP 與 DNS 查詢 | 只改測試 | 原有測試鎖住 | `conftest.py`、`test_competitor_detector.py`、`test_network_isolation.py` |
| `672fced` | 2026-11-04 | fix(radar): 排程器每次啟動都建立新的 asyncio.Event | 後端邏輯 | 沒有測試 | — |
| `2b99f60` | 2026-11-04 | fix(pwa): 每次建置前先清空 static/dist，避免舊檔讓 Service Worker 裝不起來 | 介面 | 原有測試鎖住 | `test_service_worker_assets.py` |
| `fe9f6df` | 2026-11-04 | fix(ui): 補上 vue-sonner 的樣式，提示框終於顯示在畫面上 | 介面 | 原有測試鎖住 | `test_toast_styles.py` |
| `e6adf73` | 2026-11-04 | fix(stt): GPU 轉錄失敗後確實改用 CPU 重建模型 | 後端邏輯 | 原有測試鎖住 | `test_local_stt.py` |
| `6ea7f24` | 2026-11-04 | fix(deps): 宣告 playwright 與選用的本機語音轉錄套件，缺套件時明確提示 | 後端邏輯 | 原有測試鎖住 | `test_docker_layout.py`、`test_optional_dependencies.py`、`test_session_browser_mode.py` |
| `9fee1e3` | 2026-11-04 | fix(telegram): 擁有者改用網頁一次性配對連結綁定，不再先到先得 | 後端邏輯 | 原有測試鎖住 | `telegram.test.mjs`、`test_telegram_pairing.py` |
| `f9e9bbe` | 2026-11-04 | fix(cookies): 只匯出目標網站的 cookie，暫存檔限本人存取、用完即刪 | 後端邏輯 | 原有測試鎖住 | `test_cookie_bridge.py`、`test_cookie_scope.py` |
| `5fb3eff` | 2026-11-04 | fix(radar): 背景巡檢改由雷達設定的開關決定，切換立即生效 | 後端邏輯 | 原有測試鎖住 | `radar-schedule.test.mjs`、`test_public_defaults.py`、`test_radar.py` 等 4 檔 |
| `93d5d56` | 2026-11-04 | fix(config): 移除沒有作用的 RADAR_INTERVAL_SECONDS | 後端邏輯 | 沒有測試 | — |
| `2f1b99f` | 2026-11-04 | fix(docker): 映像檔補上 VERSION 檔 | 安裝、腳本、CI 或文件 | 原有測試鎖住 | `test_docker_layout.py` |
| `a9da6e9` | 2026-11-04 | fix(version): 版本號統一由根目錄 VERSION 檔提供，定為 1.5.0 | 後端邏輯 | 原有測試鎖住 | `test_audit_regressions.py`、`test_version.py` |
| `1260657` | 2026-11-04 | fix(bookmarklet): 書籤小工具送來的標題與描述不再被丟掉 | 後端邏輯 | 原有測試鎖住 | `bookmarklet.test.mjs`、`test_bookmarklet_ingest.py` |
| `f87488b` | 2026-11-04 | fix(export): 資料庫匯出改走 request()，不再直接讀 localStorage | 介面 | 原有測試鎖住 | `export.test.mjs` |
| `750e629` | 2026-11-04 | fix(pwa): manifest 圖示改用 repo 內檔案，新增 apple-touch-icon | 後端邏輯 | 原有測試鎖住 | `test_pwa_icons.py` |
| `32407ff` | 2026-11-04 | fix(static): 放行 sw.js 實際載入的 Workbox 執行庫，Service Worker 才能安裝 | 後端邏輯 | 原有測試鎖住 | `test_service_worker_assets.py` |
| `bb36d18` | 2026-11-04 | fix(session): local-auth 偵測反向代理標頭時拒絕自動登入，啟動時警告 LOCAL_AUTO_LOGIN | 後端邏輯 | 原有測試鎖住 | `test_local_auth_proxy.py` |
| `3e1d92a` | 2026-11-03 | fix(gemini): async 方法改用 SDK 非同步 client，不再阻塞 event loop | 後端邏輯 | 原有測試鎖住 | `test_fix_gemini_async.py` |
| `336a69d` | 2026-11-03 | fix(vector): 查詢端與索引端共用同一種向量，embeddings URL 改讀 OPENAI_BASE_URL | 後端邏輯 | 原有測試鎖住 | `test_fix_vector_query.py` |
| `edd11be` | 2026-11-03 | fix(radar): 來源類型白名單改由 adapter 註冊表推導 | 後端邏輯 | 原有測試鎖住 | `test_fix_radar_source_types.py` |
| `dc6b126` | 2026-11-03 | fix(dreampass): 使用 PRIMARY_MODEL 並記錄 LLM 路徑失敗原因 | 後端邏輯 | 原有測試鎖住 | `test_fix_dreampass_llm.py` |
| `229969a` | 2026-10-27 | fix(launcher): 自動解析 .env PORT 並預設 5000 埠啟動瀏覽器 | 後端邏輯 | 沒有測試 | — |
| `f921de1` | 2026-10-26 | fix(queue): 實作佇列任務完成通知之耐久鎖存與重試投遞 (Durable Delivery) | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `71cb11e` | 2026-10-26 | fix(core): 稽核修復—SSRF 網路層、遮蔽強化、併發與備份（49 回歸測試） | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `8de0a0c` | 2026-10-26 | fix(security): 全域保護 REST 與 MCP，補上私密換 key 流程 | 後端邏輯 | 寫成屬性 | `test_fix_history_properties.py` |
| `21004cd` | 2026-10-23 | fix(reel): implement parallel multi-frame vision OCR to extract all 10 bundle projects without attention truncation | 後端邏輯 | 沒有測試 | — |
| `3d96c92` | 2026-10-22 | fix(ui): remove stray closing tags causing Vue app container premature truncation | 介面 | 沒有測試 | — |
