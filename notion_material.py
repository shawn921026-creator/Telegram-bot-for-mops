#!/usr/bin/env python3
"""
Cover 個股重大訊息 → Notion「重訊追蹤」資料庫（投資集散地底下）

- 公司清單＝Model→Notion 同步的 Cover 個股（COHR 是美股，觀測站沒有，略過）
- 每則重訊寫一列：主旨／公司／股號／發言時間／類別／MOPS鍵，頁面內文＝完整內文
- 已寫過的記在 notion_seen.json（MOPS鍵），不會重複
- 第一次執行（notion_seen.json 不存在）回補 BACKFILL_DAYS 天
- 需要環境變數 NOTION_TOKEN（Notion integration，資料庫要分享給該 integration）
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import fetch as F

BASE = Path(__file__).resolve().parent
SEEN_FILE = BASE / "notion_seen.json"
NOTION_DB = "4285b4284d0e818e9832f9fc1ca364f0"   # 投資集散地 / 重訊追蹤
NOTION_VER = "2022-06-28"
LOOKBACK_DAYS = 7      # 平常每次看近 7 天（沒寫過的才寫）
BACKFILL_DAYS = 30     # 第一次建檔回補天數

COVER = [
    "2383", "1303", "6274", "6213", "6672", "2368", "3715", "2313", "3044", "8155",
    "2467", "2355", "3037", "3189", "8046", "4958", "1815", "1802", "5475", "3167",
    "4526", "7795", "6727", "3030", "2493", "8021", "8358", "4764", "4722", "5243",
    "6920", "3105",
]

# Notion「類別」：依主旨關鍵字分類，由上往下第一個命中的就是答案（順序有意義）
CLS_VERSION = 2   # 改了 RULES 就 +1，下次執行會把資料庫既有列全部重新分類
RULES = [
    ("注意股/澄清", r"注意交易資訊|澄清|不實"),
    ("法說會", r"受邀|法人說明會|法說|論壇|Corporate Day|Conference|CONFERENCE|座談會|路演|NDR|業績發表會|Access Day|Tech Trip|CEO Week"),
    ("人事異動", r"異動|更換會計師|永續長|推舉.{0,3}董事長|新任|辭任|解任"),
    ("投資/併購", r"受讓|股份交換|增加投資|設立.{0,8}子公司|現金增資子公司|收購|合併案|取得.{0,10}股權"),
    ("股利", r"股利|盈餘分配|盈餘轉增資"),
    ("資金貸與/背書", r"資金貸與|背書保證"),   # 要在籌資前面：「新增資金貸與」含「增資」
    ("籌資/股本", r"現金增資|轉換公司債|可轉換|可轉債|增資|減資|限制員工權利新股|員工認股權|庫藏股|私募|贖回"),
    ("財報/營收", r"財務報告|財務報表|財報|自結|自行結算|營業額|營收|營業收入|財務數據|iXBRL"),
    ("土地/廠房", r"土地|廠房|建廠|擴廠|增建|委建|興建|窯爐|冷修|不動產|廠務工程|配套工程|建物"),
    ("設備採購", r"設備"),
]


def classify(subject):
    s = re.sub(r"\s+", "", subject or "")   # 主旨常有斷行空白，先去掉
    for name, pat in RULES:
        if re.search(pat, s):
            return name
    return "其他"


def notion(method, path, payload=None, tries=5):
    token = os.environ.get("NOTION_TOKEN") or F._load_secret("NOTION_TOKEN")
    data = json.dumps(payload).encode() if payload is not None else None
    for i in range(tries):
        req = urllib.request.Request(
            f"https://api.notion.com/v1/{path}", data=data, method=method,
            headers={"Authorization": f"Bearer {token}", "Notion-Version": NOTION_VER,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            if e.code in (429, 500, 502, 503, 504) and i < tries - 1:
                time.sleep(3 * (i + 1))
                continue
            raise RuntimeError(f"Notion {e.code}: {body}")
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def rt(text):
    return [{"type": "text", "text": {"content": text[:2000]}}]


def body_blocks(text):
    blocks = []
    for para in [p for p in text.replace("\r", "").split("\n") if p.strip()]:
        for i in range(0, len(para), 1900):
            blocks.append({"object": "block", "type": "paragraph",
                           "paragraph": {"rich_text": rt(para[i:i + 1900])}})
    return blocks or [{"object": "block", "type": "paragraph",
                       "paragraph": {"rich_text": rt("（觀測站未提供內文）")}}]


def create_row(it, category, full_text):
    blocks = body_blocks(full_text)
    page = notion("POST", "pages", {
        "parent": {"database_id": NOTION_DB},
        "properties": {
            "主旨": {"title": rt(" ".join(it["subject"].split()))},
            "公司": {"rich_text": rt(it["name"])},
            "股號": {"rich_text": rt(it["code"])},
            "發言時間": {"date": {"start": it["dt"].strftime("%Y-%m-%dT%H:%M:%S+08:00")}},
            "類別": {"select": {"name": category}},
            "MOPS鍵": {"rich_text": rt(it["key"])},
        },
        "children": blocks[:100],
    })
    for i in range(100, len(blocks), 100):   # 超過 100 段再追加
        notion("PATCH", f"blocks/{page['id']}/children", {"children": blocks[i:i + 100]})
    return page


def main():
    first = not SEEN_FILE.exists()
    seen = json.loads(SEEN_FILE.read_text()) if not first else {}
    cutoff = datetime.now() - timedelta(days=BACKFILL_DAYS if first else LOOKBACK_DAYS)
    items = []
    for code in COVER:
        for row in F.fetch_material_list(code):
            try:
                dt = F.parse_roc_datetime(row[2], row[3])
            except Exception:
                continue
            key = F.material_key(row)
            if dt < cutoff or key in seen:
                continue
            items.append({"code": code, "name": (row[1] or "").strip(), "dt": dt, "key": key,
                          "subject": (row[4] or "").strip(),
                          "detail_params": (row[5] or {}).get("parameters") if len(row) > 5 else None})
    items.sort(key=lambda x: x["dt"])
    F.log(f"notion: {len(items)} 則新重訊（first={first}）")
    n = 0
    for it in items:
        detail = F.fetch_material_detail(it["detail_params"]) if it["detail_params"] else None
        full = (detail[-1] or "").strip() if detail and len(detail) >= 9 else ""
        try:
            create_row(it, classify(it["subject"]), full)
        except Exception as e:
            F.log(f"  ⚠ notion {it['code']} {it['subject'][:20]}: {e}")
            continue
        seen[it["key"]] = it["dt"].strftime("%Y-%m-%d %H:%M")
        n += 1
        SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0))
        time.sleep(0.4)
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0))
    F.log(f"notion: 寫入 {n}/{len(items)}")

    if seen.get("__cls_version__") != CLS_VERSION:
        reclassify_all()
        seen["__cls_version__"] = CLS_VERSION
        SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=0))


def reclassify_all():
    """分類規則改版後，把資料庫既有列的「類別」依新規則重算（只改有變的）。"""
    changed = total = 0
    cursor = None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        res = notion("POST", f"databases/{NOTION_DB}/query", body)
        for page in res.get("results", []):
            props = page["properties"]
            subject = "".join(t.get("plain_text", "") for t in props["主旨"]["title"])
            old = (props["類別"].get("select") or {}).get("name")
            new = classify(subject)
            total += 1
            if old != new:
                notion("PATCH", f"pages/{page['id']}", {"properties": {"類別": {"select": {"name": new}}}})
                changed += 1
                time.sleep(0.35)
        if not res.get("has_more"):
            break
        cursor = res.get("next_cursor")
    F.log(f"notion: 重新分類 {changed}/{total} 列（規則 v{CLS_VERSION}）")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        F.log(f"notion FATAL: {e}")
        sys.exit(1)
