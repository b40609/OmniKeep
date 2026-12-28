"""Bounded, offline query expansion for the local lexical fallback."""
import re
import sqlite3
from typing import Any


def order_local_results(items: list[dict[str, Any]], query: str) -> None:
    """Keep main's RRF order for literal hits, then append lexical and hash suggestions."""
    literal = query.strip().strip('"').strip()
    # Inspect the original spelling including punctuation. A neighbouring letter,
    # digit or filename separator makes this part of a longer identifier.
    url = "://" in literal
    boundary = r"\S" if url else r"[\w.+-]"
    pattern = re.compile(rf"(?<!{boundary}){re.escape(literal)}(?!{boundary})", 0 if url else re.IGNORECASE)

    def priority(item: dict[str, Any]) -> tuple[int, float]:
        if item["fts_rank"] is None:
            return 2, item["vec_rank"]
        tags = item.get("tech_tags")
        fields = (item.get("title_l1"), item.get("summary_l1"), *(tags if isinstance(tags, list) else []),
                  item.get("deep_analysis"), item.get("content_raw"))
        if literal and (item.get("url") == literal or any(
            isinstance(field, str) and pattern.search(field) for field in fields
        )):
            return 0, -item["rrf_score"]
        return 1, item["fts_rank"]

    items.sort(key=priority)

# Short, interchangeable search terms. Each line is one piece of evidence,
# even if a bilingual article uses several names for it. Never expand recursively.
_GROUPS = """
搜尋 搜索 檢索 查找 search
人工智慧 人工智能 AI
機器學習 machine-learning
語音辨識 語音轉文字 語音轉錄 逐字稿 transcription
翻譯 翻譯器 translation
筆電 筆記型電腦 筆記本電腦 手提電腦 laptop
桌機 桌上型電腦 desktop
手機 行動電話 smartphone
螢幕 屏幕 顯示器 monitor
鍵盤 keyboard
滑鼠 鼠標 mouse
耳機 耳麥 headphones
硬碟 硬盤
記憶體 內存 RAM
無線網路 無線網絡 wifi wi-fi
路由器 分享器 router
網路 網絡 互聯網 internet
軟體 軟件 software
程式碼 代碼 code
資料庫 數據庫 database
資料 數據 data
檔案 文件 file
備份 backup
復原 恢復 還原 restore
雲端 雲端運算 cloud
快取 緩存 cache
效能 性能 performance
當機 崩潰 閃退 crash
錯誤 異常 error
延遲 lag latency
隱私 私隱 privacy
密碼 通行碼 password
電子郵件 電郵 email
影片 視頻 video
照片 相片 photo
拍照 拍攝 攝影 photography
剪輯 剪接 editing
聲量 音量 響度 聲音 sound loudness
噪音 噪聲 吵雜 吵鬧 太吵 noise
安靜 靜音 無聲 quiet
軌跡 軌道 路徑 trajectory
星空 星星 星辰 stars
夜間 晚上 夜晚 夜裡 night
過夜 一晚 隔夜 overnight
冷藏 冰箱 冰鎮 refrigerator
麵包 歐包 吐司 bread
酵母 酵種 麵種 starter
咖啡 coffee
茶葉 茶飲 tea
食譜 菜譜 recipe
馬鈴薯 土豆 potato
番茄 蕃茄 西紅柿 tomato
鳳梨 菠蘿 pineapple
栽培 栽種 種植 cultivation
澆水 澆花 灌溉 irrigation
雨水 降雨 降水 rainwater
回收 回收利用 recycling
褪色 退色 脫色 白化 bleaching
高溫 酷熱 炎熱 熱浪
飛禽 鳥類 鳥兒 birds
遷徙 遷移 移棲 migration
自行車 單車 腳踏車 bicycle bike
機車 摩托車 motorcycle
汽車 轎車 car
鐵路 鐵道 railway
列車 火車 電車 train
捷運 地鐵 metro subway
公車 巴士 公共汽車 bus
航班 班機 flight
行李 行囊 baggage luggage
旅館 飯店 酒店 hotel
旅遊 旅行 觀光 travel
租屋 租房 rental
公寓 住宅 apartment
維修 修理 修繕 repair
尺寸 大小 規格 size
價格 價錢 售價 price
費用 花費 支出 cost
便宜 低價 平價 廉價
教學 教程 指南 tutorial
範例 示例 例子 example
測量 量測 測定 measurement
追蹤 追查 tracking
比對 比較 對比 comparison
預約 預訂 booking
運動 鍛鍊 健身 exercise
睡眠 睡覺 sleep
醫療保健 健康照護 healthcare
""".lower().splitlines()
_ALIASES = tuple(tuple(line.split()) for line in _GROUPS if line)
_LATIN = re.compile("[a-z]{5,24}")


def _one_edit(a: str, b: str) -> bool:
    """One insertion, deletion, substitution, or adjacent transposition."""
    if len(a) > len(b):
        a, b = b, a
    if len(b) - len(a) > 1 or a == b:
        return False
    i = next((n for n, char in enumerate(a) if char != b[n]), len(a))
    if len(a) != len(b):
        return a[i:] == b[i + 1:]
    return a[i + 1:] == b[i + 1:] or a[i:i + 2][::-1] + a[i + 2:] == b[i:]


def _spellings(cursor: sqlite3.Cursor, word: str) -> list[str]:
    # Only ASCII letters reach MATCH. Inspect short windows around indexed
    # matches, never transfer entire article bodies into Python.
    grams = dict.fromkeys(word[i:i + 3] for i in range(len(word) - 2))
    match = " OR ".join(f'"{gram}"' for gram in grams)
    rows = cursor.execute("""
        SELECT snippet(items_fts, -1, '', '', ' ', 48)
        FROM items_fts WHERE items_fts MATCH ? ORDER BY rank LIMIT 64
    """, (match,))
    candidates = {}
    for row in rows:
        for token in re.findall(r"[a-z]+", (row[0] or "").lower()):
            if token == word:
                return []
            if _one_edit(word, token):
                candidates.setdefault(token, None)
    return list(candidates)[:3]


def related_terms(cursor: sqlite3.Cursor, words: list[str], use_fts: bool) -> list[tuple[str, ...]]:
    """One group per concept or misspelling. Cap both index probes and SQL size."""
    query = " ".join(words).lower()
    if len(query) > 128:
        return []
    tokens = set(re.findall(r"[a-z]+(?:-[a-z]+)*", query))
    groups: list[tuple[str, ...]] = []
    if use_fts:
        probes = [w.lower() for w in words if _LATIN.fullmatch(w.lower())]
        for word in probes[:3]:
            corrections = _spellings(cursor, word)
            if corrections:
                groups.append(tuple(corrections))
                tokens.update(corrections)
    for group in _ALIASES:
        if any(term in (tokens if term.isascii() else query) for term in group):
            # A corrected English spelling may itself have translations.
            groups = [existing for existing in groups if not set(existing).issubset(group)]
            groups.append(group)
    return groups[:6]


def scattered_clues(fragments: list[str]) -> list[str]:
    """Last resort for a short memory with no consecutive matching pair."""
    chars = dict.fromkeys(c for part in fragments for c in part
                          if "\u4e00" <= c <= "\u9fff" and c not in "那這一篇個時會用要在有是跟和與把就到很再都")
    return list(chars) if 4 <= len(chars) <= 16 else []
