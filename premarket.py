#!/usr/bin/env python3
"""
盤前市場整理 → Telegram（每個交易日 08:00 開始抓，08:20 前發出）

資料來源
- 美股 / 指數：yfinance（前一交易日收盤）
- 日韓：開盤漲跌幅＝TradingView 即時開盤價 ÷ yfinance 前一日收盤（08:01 抓，抓不到寫「待編輯」；每天發完另傳一則提醒核對／補上）
- 注意自結：前一交易日「注意股票」名單（證交所 notice + 櫃買 openapi）
            → 公開資訊觀測站重大訊息「達公布注意交易資訊標準…財務業務」→ 解析單月 EPS / YoY
            上市另以證交所 opendata t187ap04_L（每日重大訊息）補
- 處置：證交所 announcement/punish（可查區間）、櫃買 openapi tpex_disposal_information（只列進行中，
        所以把看過的記錄存在 premarket_state.json，才算得出「出處置」）
    今日進處置   = 處置起日 == 今天
    今日出處置   = 處置迄日 == 前一交易日
    下交易日出處置 = 處置迄日 == 今天
- 除權息：證交所 exRight/TWT48U（除權除息預告表）、櫃買 openapi tpex_exright_prepost
- 今日法說：公開資訊觀測站 法人說明會一覽表 t100sb02_1（上市→上櫃→興櫃）
- 新聞 (+)/(-)：工商時報每日「MM／DD盤前」（約 07:15 發布，RSS 證券頻道），h3「利多因子」→(+)、「利空因子」→(-)
- 交易日：證交所休市日 + 週末
"""
import html
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fetch import (BOT_TOKEN, CHAT_ID, fetch_material_detail,  # noqa: F401
                   fetch_material_list, log, tg_send_long)

BASE = Path(__file__).resolve().parent
STATE_FILE = BASE / "premarket_state.json"
AUTO_CUTOFF_HOUR = 10  # 自動觸發超過 10:00 才跑到就不發
START_AT = (8, 0)   # 08:00 開始抓資料，抓完（約 2–5 分）立刻發，08:20 前完成

# 美股重點（顯示名稱, ticker），依漲跌幅由大到小排
US_STOCKS = [
    ("AMD", "AMD"), ("Google", "GOOGL"), ("Tesla", "TSLA"), ("Amazon", "AMZN"),
    ("Microsoft", "MSFT"), ("Apple", "AAPL"), ("NVIDIA", "NVDA"), ("TSMC ADR", "TSM"),
    ("Bloom Energy", "BE"), ("SuperMicro", "SMCI"),
]
US_INDICES = [("DJI", "^DJI"), ("SPX", "^GSPC"), ("NDX", "^NDX"), ("SOX", "^SOX")]
# 日韓（顯示名稱, yfinance ticker 取前收, TradingView symbol 取即時開盤）
ASIA = [("日本", "^N225", "TVC:NI225"), ("韓國", "^KS11", "TVC:KOSPI")]
ASIA_OPEN_AT = (8, 1)         # 日韓 09:00 開盤＝台北 08:00；08:01 開始抓開盤價
ASIA_OPEN_DEADLINE = (8, 5)   # 抓不到就重試到 08:05，再不行顯示「（待編輯）」並另傳提醒
ASIA_MISSING = []             # 本次沒抓到開盤價的市場（section_markets 填，main 發提醒）
ASIA_REMIND = []              # 當天即時發送才非空 → 發完另傳日韓核對提醒（回測不發）

NEWS_PLACEHOLDER = "（新聞待編輯）"
CTEE_RSS = "https://www.ctee.com.tw/rss_web/livenews/stock"

INCLUDE_ETF = False  # 除權息是否列 ETF（代號 0 開頭）


# ─── HTTP ─────────────────────────────────────────────────────────────────────

def get_json(url, retries=4):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return json.loads(r.read().decode("utf-8-sig"))
        except Exception as e:
            if i == retries - 1:
                log(f"  ⚠ GET {url}: {e}")
                return None
            time.sleep(3 * (i + 1))


def roc_to_date(s):
    """'115/11/19'、'1151119'、'115年11月19日'、'115.11.19' → date"""
    nums = re.findall(r"\d+", s or "")
    if len(nums) == 1 and len(nums[0]) == 7:
        n = nums[0]
        nums = [n[:3], n[3:5], n[5:]]
    if len(nums) < 3:
        return None
    try:
        return date(int(nums[0]) + 1911, int(nums[1]), int(nums[2]))
    except ValueError:
        return None


def is_stock(code):
    return bool(re.fullmatch(r"[1-9]\d{3}", code or ""))


# ─── 交易日 ───────────────────────────────────────────────────────────────────

_closed = None
HOLIDAY_FILE = BASE / "holidays.json"
# 證交所 API 只回傳「最新公布」那一年，換年前拿不到今年的 → 手動補已知休市日，並把抓過的存檔累積
KNOWN_CLOSED = {"2026-12-25"}  # 115 年行憲紀念日（週五）休市


def closed_days():
    global _closed
    if _closed is None:
        try:
            saved = set(json.loads(HOLIDAY_FILE.read_text(encoding="utf-8")))
        except Exception:
            saved = set()
        _closed = {date.fromisoformat(x) for x in saved | KNOWN_CLOSED}
        for _ in (0,):
            d = get_json("https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
                         "?response=json") or {}
            for row in d.get("data") or []:
                try:
                    day = date.fromisoformat(row[0])
                except Exception:
                    day = roc_to_date(row[0])
                name = row[1] or ""
                # 「開始交易日」「最後交易日」仍有交易；其餘（含「市場無交易」）休市
                if day and ("無交易" in name or "交易" not in name):
                    _closed.add(day)
        try:
            HOLIDAY_FILE.write_text(json.dumps(sorted(x.isoformat() for x in _closed)), encoding="utf-8")
        except Exception:
            pass
    return _closed


def is_trading_day(d):
    return d.weekday() < 5 and d not in closed_days()


def shift_trading_day(d, step):
    d += timedelta(days=step)
    while not is_trading_day(d):
        d += timedelta(days=step)
    return d


# ─── 美股 / 指數 ─────────────────────────────────────────────────────────────

def fetch_pct(tickers, before, include_today=(), prev_closes=None):
    """before 當天（台北）以前的最後兩個收盤 → 漲跌幅；回測也適用。
    prev_closes 給 dict 時，順便記下每檔「before 以前最後一個收盤」（日韓開盤漲跌幅要用）。"""
    import yfinance as yf
    out = {}
    for t in tickers:
        try:
            df = None
            for attempt in range(3):   # yfinance 偶爾逾時或回空表，重試
                try:
                    df = yf.download(t, start=before - timedelta(days=12), end=before + timedelta(days=1),
                                     interval="1d", progress=False, auto_adjust=False, timeout=15)
                    if df is not None and len(df):
                        break
                except Exception:
                    pass
                time.sleep(3)
            all_closes = df[("Close", t)].dropna()
            before_closes = all_closes[all_closes.index.date < before]
            if prev_closes is not None and len(before_closes):
                prev_closes[t] = float(before_closes.iloc[-1])
            # 美股取台北今天以前的收盤；回測時日韓取當天收盤
            closes = all_closes[all_closes.index.date <= before] if t in include_today else before_closes
            if len(closes) >= 2:
                out[t] = (float(closes.iloc[-1]) / float(closes.iloc[-2]) - 1) * 100
        except Exception as e:
            log(f"  ⚠ {t}: {e}")
    return out


def tv_quotes(symbols):
    """TradingView scanner（日經、KOSPI 是即時串流）→ {symbol: (開盤跳空%, 日K日期)}
    gap＝開盤價相對前一日收盤的漲跌幅；time＝日K的 UTC 00:00 時間戳，用來確認是今天這盤。"""
    body = json.dumps({"symbols": {"tickers": list(symbols)},
                       "columns": ["gap", "time"]}).encode()
    req = urllib.request.Request("https://scanner.tradingview.com/global/scan", data=body,
                                 headers={"User-Agent": "Mozilla/5.0", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        data = json.loads(r.read())
    out = {}
    for row in data.get("data", []):
        gap, ts = row["d"]
        d = datetime.fromtimestamp(ts, timezone.utc).date() if ts else None
        out[row["s"]] = (gap, d)
    return out


def fetch_asia_open(today, prev_closes=None):
    """日韓 09:00（台北 08:00）開盤 → 開盤價相對前一日收盤的漲跌幅（TradingView gap 欄位）。
    yfinance／Yahoo 的日經延遲 15 分、KOSPI 更久，前收也常缺最新一天（12/15 曾缺 12/14），所以全改用 TradingView。
    驗證：日K日期要等於今天，才代表已是今天這盤（還沒開盤或休市時是上一盤）。"""
    start = datetime.combine(today, datetime.min.time()).replace(hour=ASIA_OPEN_AT[0], minute=ASIA_OPEN_AT[1])
    deadline = start.replace(hour=ASIA_OPEN_DEADLINE[0], minute=ASIA_OPEN_DEADLINE[1])
    wait = (start - datetime.now()).total_seconds()
    if 0 < wait < 600:
        time.sleep(wait)
    out = {}
    while True:
        try:
            q = tv_quotes(sym for _, _, sym in ASIA)
        except Exception as e:
            log(f"  ⚠ TradingView: {e}")
            q = {}
        for _, t, sym in ASIA:
            if t in out or sym not in q:
                continue
            gap, d = q[sym]
            if gap is not None and d == today:
                out[t] = gap
        if len(out) == len(ASIA) or datetime.now() >= deadline:
            break
        time.sleep(15)
    log(f"  asia open {len(out)}/{len(ASIA)}")
    return out


def fmt_pct(p):
    return "N/A" if p is None else f"{p:+.2f}%"


def section_markets(today):
    live = today == date.today() and datetime.now().hour < AUTO_CUTOFF_HOUR
    asia_t = [t for _, t, _ in ASIA]
    tickers = [t for _, t in US_INDICES + US_STOCKS] + asia_t
    prev_closes = {}
    # 當天發送：日韓用開盤漲跌幅；回測或補發：日韓用當天收盤漲跌幅（舊行為）
    q = fetch_pct(tickers, today, include_today=() if live else set(asia_t), prev_closes=prev_closes)
    log(f"  quotes {len(q)}/{len(tickers)}")
    opens = fetch_asia_open(today, prev_closes) if live else {}
    idx = "、".join(f"{n} {fmt_pct(q.get(t))}" for n, t in US_INDICES)
    if live:
        # 開盤價抓不到（休市、資料源掛掉）：留「待編輯」給使用者自己補，發完另外傳提醒
        ASIA_MISSING[:] = [n for n, t, _ in ASIA if t not in opens]
        ASIA_REMIND[:] = [True]
        asia = "，".join(f"{n}開盤 {fmt_pct(opens[t])}" if t in opens else f"{n}（待編輯）"
                        for n, t, _ in ASIA)
    else:
        asia = "，".join(f"{n} {fmt_pct(q.get(t))}" for n, t, _ in ASIA)
    stocks = sorted(US_STOCKS, key=lambda x: q.get(x[1], -1e9), reverse=True)
    us = "、".join(f"{n} {fmt_pct(q.get(t))}" for n, t in stocks)
    return f"{idx}\n{asia}\n\n美股重點\n{us}"


# ─── 新聞 (+)/(-)：工商時報盤前 ────────────────────────────────────────────────

def get_text(url, retries=3):
    for i in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=25) as r:
                return r.read().decode("utf-8", "replace")
        except Exception:
            if i == retries - 1:
                raise
            time.sleep(2 * (i + 1))


def _clean(frag):
    return html.unescape(re.sub(r"<[^>]+>", "", frag)).strip()


def find_ctee_premarket(today):
    """RSS 證券頻道找標題「M／D盤前」的文章網址（全形／，也容許半形）"""
    rss = get_text(CTEE_RSS)
    pat = re.compile(rf"^\s*0?{today.month}\s*[／/]\s*0?{today.day}\s*盤前")
    for item in re.findall(r"<item>(.*?)</item>", rss, re.S):
        t = re.search(r"<title>(.*?)</title>", item, re.S)
        l = re.search(r"<link>(.*?)</link>", item, re.S)
        if t and l and pat.search(_clean(t.group(1).replace("<![CDATA[", "").replace("]]>", ""))):
            return l.group(1).strip()
    return None


def parse_ctee_premarket(page):
    """依序掃 h2/h3（利多因子/利空因子）與 p，回傳 [(sign, 段落)]"""
    items, sign = [], None
    # 2026-12-15 起改版：因子標題改成 <h2><span>利多因子</span></h2>，個別新聞小標也用 h2 → 只在標題含利多/利空時切換
    for m in re.finditer(r"<h[23][^>]*>(.*?)</h[23]>|<p[^>]*>(.*?)</p>", page, re.S):
        if m.group(1) is not None:
            h = _clean(m.group(1))
            if "利多因子" in h or "利空因子" in h:
                sign = "+" if "利多" in h else "-"
            continue
        if not sign:
            continue
        t = _clean(m.group(2))
        if not t or "免責聲明" in t:
            if "免責聲明" in t:
                break
            continue
        t = re.sub(r"[（(]閱讀全文[：:].*?[）)]\s*$", "", t).strip()
        items.append((sign, t))
    return items


def section_news(today, wait_until=None):
    """找不到今天的文章就每 2 分鐘重試，直到 wait_until（避免工商偶爾晚發）"""
    while True:
        url = find_ctee_premarket(today)
        if url or not wait_until or datetime.now() >= wait_until:
            break
        log("  工商盤前尚未發布，2 分後重試")
        time.sleep(120)
    if not url:
        log("  ⚠ 找不到工商時報今日盤前")
        return NEWS_PLACEHOLDER
    items = parse_ctee_premarket(get_text(url))
    log(f"  news {len(items)} 則 {url}")
    if not items:
        return NEWS_PLACEHOLDER
    return "\n\n".join(f"({s}){t}" for s, t in items)


# ─── 注意自結 ─────────────────────────────────────────────────────────────────

NOTICE_KEY = "注意交易資訊"
NUM = r"-?\(?[\d,]+(?:\.\d+)?\)?"


def _num(tok):
    tok = tok.replace(",", "")
    neg = tok.startswith("(") or tok.startswith("-")
    v = float(tok.strip("()-"))
    return -v if neg else v


def parse_self_settle(text):
    """回傳 (單月EPS, YoY%)；抓第一個「每股盈餘」那列的數字。"""
    text = text.replace("\u3000", " ").replace("\r", "")
    text = re.sub(r"([-－])\s+(?=\d)", "-", text)  # 「- 0.58」「- 2.74%」
    line = None
    for m in re.finditer("每股盈餘", text):
        rest = re.sub(r"^\s*[（(]元[)）]", "", text[m.end():])
        if re.match(rf"[ \t]*{NUM}", rest):   # 跳過說明文字裡的「每股盈餘、每股淨值」
            line = rest.split("\n", 1)[0]
            break
    if line is None:
        return None
    toks = re.findall(rf"{NUM}%?|不適用|N/?A", line)
    nums = [t for t in toks if re.fullmatch(NUM, t)]
    if not nums:
        return None
    eps = _num(nums[0])
    pct_tok = next((t for t in toks if t.endswith("%")), None)
    if pct_tok:
        yoy = _num(pct_tok[:-1])
    elif len(nums) >= 2 and _num(nums[1]) != 0:   # 格式：本月 / 去年同月 / 增減% 但% 欄寫不適用
        yoy = (eps - _num(nums[1])) / abs(_num(nums[1])) * 100
    else:
        yoy = None
    return eps, yoy


NOTICE_LOOKBACK_DAYS = 14  # 「近期多次達注意標準」的公告，當天不一定在注意名單上


def notice_codes(d, state, include_twse=True):
    """近 NOTICE_LOOKBACK_DAYS 天（到 d 為止）曾列注意股票的代號 → 名稱（上市 + 上櫃）"""
    codes = {}
    start = d - timedelta(days=NOTICE_LOOKBACK_DAYS)
    if not include_twse:
        tw = {}
    else:
        tw = get_json("https://www.twse.com.tw/rwd/zh/announcement/notice?response=json&querytype=1"
                      f"&startDate={start:%Y%m%d}&endDate={d:%Y%m%d}") or {}
    for r in tw.get("data") or []:
        if is_stock(r[1]):
            codes[r[1]] = r[2].strip()
    seen = state.setdefault("tpex_notice", {})  # code -> [name, 最後注意日 iso]
    for r in get_json("https://www.tpex.org.tw/openapi/v1/tpex_trading_warning_information") or []:
        c, nd = r.get("SecuritiesCompanyCode", ""), roc_to_date(r.get("Date"))
        if is_stock(c) and nd:
            if c not in seen or seen[c][1] < nd.isoformat():
                seen[c] = [r.get("CompanyName", "").strip(), nd.isoformat()]
    for c, (name, nd) in list(seen.items()):
        if nd < (d - timedelta(days=60)).isoformat():
            del seen[c]
        elif start.isoformat() <= nd <= d.isoformat():
            codes.setdefault(c, name)
    return codes


def section_self_settle(prev_day, today, state):
    found = {}  # code -> (name, eps, yoy)

    # 1) 上市每日重大訊息 opendata（不用逐家查）
    for r in get_json("https://openapi.twse.com.tw/v1/opendata/t187ap04_L") or []:
        subj = r.get("主旨 ") or r.get("主旨") or ""
        if NOTICE_KEY in subj and prev_day <= (roc_to_date(r.get("發言日期")) or date.min) < today:
            res = parse_self_settle(r.get("說明") or "")
            if res:
                found[r["公司代號"]] = (r["公司名稱"].strip(), *res)

    # 2) 注意股票名單逐家查 MOPS（主要補上櫃；opendata 上櫃版會晚一天）
    # 即時跑：上市已由 opendata t187ap04_L 涵蓋，只需逐家查上櫃；回測才逐家查上市
    codes = notice_codes(prev_day, state, include_twse=(today != date.today()))
    log(f"  notice stocks {prev_day}: {len(codes)}")
    for code, name in codes.items():
        if code in found:
            continue
        for row in fetch_material_list(code):
            try:
                d = roc_to_date(row[2])
                subj = row[4] or ""
            except Exception:
                continue
            if not d or not (prev_day <= d < today) or NOTICE_KEY not in subj:
                continue
            params = (row[5] or {}).get("parameters") if isinstance(row[5], dict) else None
            detail = fetch_material_detail(params) if params else None
            text = (detail[-1] or "") if detail else ""
            res = parse_self_settle(text)
            if res:
                found[code] = (name, *res)
                break
        time.sleep(0.3)

    if not found:
        return "注意自結：\n無"
    lines = []
    for code, (name, eps, yoy) in found.items():
        y = f" (YoY {yoy:+.2f}%)" if yoy is not None else ""
        lines.append(f"{code} {name}：{eps:.2f}{y}")
    return "注意自結：\n" + "\n".join(lines)


# ─── 處置 ─────────────────────────────────────────────────────────────────────

def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"disposal": {}}


def save_state(st):
    STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")


def fetch_disposals(today, state):
    """回傳 list of (code, name, start, end)；順便把櫃買記錄存進 state。"""
    recs = {}
    start = (today - timedelta(days=45)).strftime("%Y%m%d")
    end = today.strftime("%Y%m%d")
    tw = get_json("https://www.twse.com.tw/rwd/zh/announcement/punish"
                  f"?response=json&startDate={start}&endDate={end}") or {}
    for r in tw.get("data") or []:
        code, name, period = r[2], r[3].strip(), r[6]
        parts = re.split(r"[～~]", period)
        if len(parts) == 2:
            recs[f"{code}|{parts[0]}"] = [code, name, parts[0].strip(), parts[1].strip()]

    for r in get_json("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information") or []:
        parts = (r.get("DispositionPeriod") or "").split("~")
        if len(parts) == 2:
            code = r.get("SecuritiesCompanyCode", "")
            state["disposal"][f"{code}|{parts[0]}"] = [code, r.get("CompanyName", "").strip(),
                                                       parts[0].strip(), parts[1].strip()]
    # 清掉 60 天前結束的
    cutoff = today - timedelta(days=60)
    state["disposal"] = {k: v for k, v in state["disposal"].items()
                         if (roc_to_date(v[3]) or today) >= cutoff}
    recs.update(state["disposal"])

    out = []
    for code, name, s, e in recs.values():
        sd, ed = roc_to_date(s), roc_to_date(e)
        if is_stock(code) and sd and ed:
            out.append((code, name, sd, ed))
    return out


def section_disposal(today, prev_day, state):
    recs = fetch_disposals(today, state)

    def fmt(items):
        seen, names = set(), []
        for code, name, *_ in sorted(items):
            if code not in seen:
                seen.add(code)
                names.append(f"{name}({code})")
        return "、".join(names) or "無"

    next_day = shift_trading_day(today, 1)
    starts_today = {r[0] for r in recs if r[2] == today}
    starts_next = {r[0] for r in recs if r[2] == next_day}
    enter = [r for r in recs if r[2] == today]
    # 迄日到了但緊接著又被處置（續處置）就不算出處置
    exit_today = [r for r in recs if r[3] == prev_day and r[0] not in starts_today]
    exit_next = [r for r in recs if r[3] == today and r[0] not in starts_next]
    return (f"今日進處置：{fmt(enter)}\n"
            f"今日出處置：{fmt(exit_today)}\n"
            f"下交易日出處置：{fmt(exit_next)}")


# ─── 除權息 ───────────────────────────────────────────────────────────────────

def _money(v):
    try:
        f = float(str(v).replace(",", ""))
    except ValueError:
        return None
    return f"{f:.4f}".rstrip("0").rstrip(".") if f else None


def fetch_exrights(past_days=()):
    """回傳 list of (date, code, name, cash, stock_ratio, sub_ratio, sub_price)"""
    out = []
    tw = get_json("https://www.twse.com.tw/rwd/zh/exRight/TWT48U?response=json") or {}
    for r in tw.get("data") or []:
        cash = re.sub(r"<[^>]+>", "", r[7] or "").strip()
        out.append((roc_to_date(r[0]), r[1], r[2].strip(), cash, r[4], r[5], r[6]))
    for d in past_days:
        t49 = get_json("https://www.twse.com.tw/rwd/zh/exRight/TWT49U?response=json"
                       f"&startDate={d:%Y%m%d}&endDate={d:%Y%m%d}") or {}
        for r in t49.get("data") or []:   # 權值+息值 拆不開，只有息就當現金股利
            v = _money(r[5])
            label = r[5] if r[6] == "息" else f"{'除權息' if r[6] == '權息' else '除權'}（權值+息值{v}元）"
            out.append((roc_to_date(r[0]), r[1], r[2].strip(), label, "", "", ""))
    for r in get_json("https://www.tpex.org.tw/openapi/v1/tpex_exright_prepost") or []:
        out.append((roc_to_date(r.get("ExRrightsExDividendDate")), r.get("SecuritiesCompanyCode", ""),
                    r.get("CompanyName", "").strip(), r.get("CashDividend", ""),
                    r.get("StockDividendRatio", ""), r.get("SubscriptionRatioToNewSharesIssued", ""),
                    r.get("SubscriptionPricePerShare", "")))
    return out


def section_exrights(today, next_day):
    recs = fetch_exrights([d for d in (today, next_day) if d < date.today()])

    def fmt(d):
        lines, seen = [], set()
        for day, code, name, cash, ratio, sub_ratio, sub_price in sorted(recs, key=lambda x: x[1]):
            if day != d or code in seen:
                continue
            if not (is_stock(code) or (INCLUDE_ETF and code.startswith("0"))):
                continue
            seen.add(code)
            cash_s = _money(cash) if re.fullmatch(r"[\d.,]+", cash or "") else (cash or None)
            stock_s = _money(float(ratio) * 10) if _money(ratio) else None  # 配股率 → 每股配股（元）
            vals = []
            if cash_s:
                vals.append(f"{cash_s}元" if re.match(r"[\d.]", cash_s) else cash_s)
            if stock_s:
                vals.append(f"股票{stock_s}元")
            if _money(sub_ratio):
                vals.append(f"現增每股認{float(sub_ratio):.4f}股@{_money(sub_price)}元")
            if cash_s and len(vals) > 1:
                vals[0] = "現金" + vals[0]
            val = "、".join(vals) or "—"
            lines.append(f"{code} {name}：{val}")
        return "\n".join(lines) or "無"

    return f"今日除權息個股：\n{fmt(today)}\n\n下交易日除權息個股：\n{fmt(next_day)}"


# ─── 今日法說 ─────────────────────────────────────────────────────────────────
# 公開資訊觀測站「法人說明會一覽表」(t100sb02_1)：新版 MOPS 頁面也是 POST 到這支舊版 ajax

MOPS_CONF_URL = "https://mopsov.twse.com.tw/mops/web/ajax_t100sb02_1"
CONF_MARKETS = ("sii", "otc", "rotc")  # 上市、上櫃、興櫃（順序即顯示順序）


def fetch_conferences(d, market):
    """回傳 [(code, name, date, time)]，該月份該市場全部法說會。"""
    import html as htmllib
    form = urllib.parse.urlencode({
        "encodeURIComponent": 1, "step": 1, "firstin": 1, "off": 1,
        "TYPEK": market, "year": d.year - 1911, "month": f"{d.month:02d}", "co_id": "",
    }).encode()
    for i in range(4):
        try:
            req = urllib.request.Request(MOPS_CONF_URL, data=form, method="POST",
                                         headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                page = r.read().decode("utf-8", errors="replace")
            break
        except Exception as e:
            if i == 3:
                raise
            time.sleep(5 * (i + 1))
    if "查詢過於頻繁" in page or "Overrun" in page:
        raise RuntimeError("MOPS 回應查詢過於頻繁")
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
        cells = [htmllib.unescape(re.sub(r"<[^>]+>", "", c)).strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        if len(cells) >= 4 and re.fullmatch(r"\d{4}", cells[0]):
            if "至" in cells[2]:
                continue  # 多日海外論壇（例 115/11/18 至 115/11/19）不列，同手動整理習慣
            out.append((cells[0], cells[1], roc_to_date(cells[2]), cells[3]))
    return out


def section_conferences(today):
    names = []
    for i, m in enumerate(CONF_MARKETS):
        if i:
            time.sleep(3)  # MOPS 連續查詢太快會擋
        rows = fetch_conferences(today, m)
        log(f"  法說 {m}: {len(rows)} rows this month")
        for code, name, d, _ in rows:
            if d == today and name not in names:
                names.append(name)
    return "今日法說：" + ("、".join(names) or "無")


# ─── Telegram（含重試）─────────────────────────────────────────────────────────

def send_with_retry(text, limit=3800, tries=5):
    """依行切成多則；每則失敗就重試（網路 / TLS 逾時常見），全部成功才回 True。"""
    from fetch import tg_send_message
    chunks, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > limit and cur:
            chunks.append(cur)
            cur = ""
        cur += line + "\n"
    chunks.append(cur)
    all_ok = True
    for c in (c.rstrip("\n") for c in chunks if c.strip()):
        for i in range(tries):
            if tg_send_message(c):
                break
            log(f"  retry TG chunk ({i + 1}/{tries})")
            time.sleep(5 * (i + 1))
        else:
            all_ok = False
        time.sleep(0.5)
    return all_ok


# ─── Main ─────────────────────────────────────────────────────────────────────

def build(today, news_wait=None):
    prev_day = shift_trading_day(today, -1)
    next_day = shift_trading_day(today, 1)
    state = load_state()
    tag = os.environ.get("PREMARKET_TAG", "")  # 例：排程測試時加【排程測試】
    parts = [f"{tag}盤前市場整理_{today:%Y_%m%d}"]
    for name, fn in [
        ("markets", lambda: section_markets(today)),
        ("news", lambda: section_news(today, news_wait)),
        ("self_settle", lambda: section_self_settle(prev_day, today, state)),
        ("disposal", lambda: section_disposal(today, prev_day, state)),
        ("exrights", lambda: section_exrights(today, next_day)),
        ("conferences", lambda: section_conferences(today)),
    ]:
        try:
            parts.append(fn())
        except Exception as e:
            import traceback
            log(f"  ⚠ section {name}: {e}\n{traceback.format_exc()}")
            parts.append(f"（{name} 抓取失敗：{e}）")
    save_state(state)
    return "\n\n".join(parts)


def main():
    args = sys.argv[1:]
    dry = "--dry" in args
    force = "--force" in args
    day_arg = next((a for a in args if re.fullmatch(r"\d{4}-\d{2}-\d{2}", a)), None)
    today = date.fromisoformat(day_arg) if day_arg else date.today()

    log("=== premarket start ===")
    if not force and not is_trading_day(today):
        log(f"  {today} 非交易日，略過")
        return
    # 自動觸發（GitHub 排程 / cron-job.org / 本機 launchd 備援）：今天已發過就跳過；
    # 太晚才啟動（GitHub 排程常延遲好幾小時）也跳過，避免下午收到過期的盤前。手動執行不受影響。
    auto = os.environ.get("GITHUB_EVENT_NAME") == "schedule" or os.environ.get("PREMARKET_AUTO") == "1"
    if auto:
        if load_state().get("last_sent") == today.isoformat():
            log(f"  {today} 已發過，略過")
            return
        if datetime.now().hour >= AUTO_CUTOFF_HOUR:
            log(f"  自動觸發太晚（{datetime.now():%H:%M}），略過")
            return

    if not dry and not day_arg:
        # GitHub 07:20 觸發（吸收排程延遲），等到 08:00 才開始抓；晚於 08:00 觸發就直接跑
        target = datetime.combine(today, datetime.min.time()).replace(hour=START_AT[0], minute=START_AT[1])
        wait = (target - datetime.now()).total_seconds()
        if 0 < wait < 5400:
            log(f"  sleep {wait:.0f}s until {START_AT[0]:02d}:{START_AT[1]:02d}")
            time.sleep(wait)

    # 發今天的（含手動指定今天日期）時，工商盤前若還沒出來最多等到 08:15
    news_wait = None if (dry or today != date.today()) else datetime.combine(today, datetime.min.time()).replace(hour=8, minute=15)
    msg = build(today, news_wait)
    if dry:
        print(msg)
    elif auto and load_state().get("last_sent") == today.isoformat():
        # 抓資料要好幾分鐘，期間別的執行（手動 / 另一個觸發）可能已經發了；送出前再確認一次
        log(f"  {today} 抓資料期間已有其他執行發出，略過")
    else:
        ok = send_with_retry(msg)
        log(f"  sent at {datetime.now():%H:%M:%S} ok={ok}")
        if ok and ASIA_REMIND:
            # 使用者要求：日韓開盤每天都提醒（有抓到→核對；沒抓到→補上）
            got = [n for n, _, _ in ASIA if n not in ASIA_MISSING]
            lines = ["⚠ 提醒：日韓開盤數字"]
            if got:
                lines.append(f"・{'、'.join(got)}：已抓到開盤漲跌幅，請自己核對是否正確。")
            if ASIA_MISSING:
                lines.append(f"・{'、'.join(ASIA_MISSING)}：開盤價沒抓到（可能休市或資料源異常），"
                             f"盤前整理裡寫「待編輯」，請自己查正確數字補上。")
            send_with_retry("\n".join(lines))
            log(f"  asia reminder sent (missing={ASIA_MISSING})")
        if ok and not day_arg:
            st = load_state()
            st["last_sent"] = today.isoformat()
            save_state(st)
    log("=== premarket done ===")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        import traceback
        log(f"FATAL: {e}\n{traceback.format_exc()}")
        try:
            tg_send_long(f"⚠️ 盤前市場整理 bot 異常: {e}")
        except Exception:
            pass
        sys.exit(1)
