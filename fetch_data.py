"""每天從證交所抓資料，整理成 app 讀的 JSON。

抓的內容：全部上市股票收盤價、三大法人買賣超、融資餘額（算大盤融資維持率）、
加權指數歷史（2000 年起，大跌比較用）、盤中加權指數（估算當天維持率）。

由 GitHub Actions 自動執行，不需要自己跑。
  python3 fetch_data.py                 抓最近幾天缺少的資料
  python3 fetch_data.py --backfill 100  補抓到有 100 個交易日（第一次用）
  python3 fetch_data.py --intraday      盤中：只抓即時加權指數，估算今日維持率
"""
import datetime as dt
import email.utils
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
RAW = os.path.join(DATA, "raw")
STK = os.path.join(DATA, "stocks")
KEEP_DAYS = 500          # 保留幾個交易日（K 線用約 2 年）
SIGNAL_DAYS = 130        # 訊號、法人資料保留天數
PAUSE = 3.5              # 每次查詢間隔秒數，避免被證交所擋
TPE = dt.timezone(dt.timedelta(hours=8))
UA = "Mozilla/5.0 (personal stock app; GitHub Actions)"
CODE_RE = re.compile(r"^(\d{4}|00\d{2,4}[A-Z]?)$")

PRICE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?date={d}&type=ALLBUT0999&response=json"
INST_URL = "https://www.twse.com.tw/rwd/zh/fund/T86?date={d}&selectType=ALLBUT0999&response=json"
MARGIN_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN?date={d}&selectType=ALL&response=json"
TAIEX_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST?date={d}&response=json"
MIS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0"
MIS_STOCKS_URL = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ch}&json=1&delay=0"
SHARES_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TAIFEX_INST_URL = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
TAIFEX_LARGE_URL = "https://www.taifex.com.tw/cht/3/largeTraderFutDown"
TAIFEX_VIX_URL = "https://www.taifex.com.tw/file/taifex/Dailydownload/vix/log2data/{ym}new.txt"
TAIFEX_OPT_URL = "https://www.taifex.com.tw/cht/3/callsAndPutsDateDown"
TAIFEX_OPT_LARGE_URL = "https://www.taifex.com.tw/cht/3/largeTraderOptDown"
DIV_URL = "https://www.twse.com.tw/rwd/zh/exRight/TWT49U?startDate={a}&endDate={b}&response=json"
MONTHLY_START = "2014-12"
STOCK_RE = re.compile(r"^[1-9]\d{3}$")   # 指數成分：一般股票，不含 ETF
HIST_START = (2000, 1)


def get_json(url, tries=4):
    for attempt in range(tries):
        try:
            hd = {"User-Agent": UA, "Accept": "application/json"}
            if "tpex.org.tw" in url:
                hd["User-Agent"] = "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"
                hd["Referer"] = "https://www.tpex.org.tw/zh-tw/mainboard/trading/info/pricing.html"
            req = urllib.request.Request(url, headers=hd)
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # 網路錯誤就等一下再試
            print(f"  第 {attempt + 1} 次失敗：{e}", flush=True)
            time.sleep(PAUSE * (attempt + 2))
    return None


def num(s):
    s = str(s).replace(",", "").replace("+", "").strip()
    try:
        return float(s)
    except ValueError:
        return None


def clean(s):
    return re.sub(r"<[^>]+>", "", str(s)).replace("=", "").replace('"', "").strip()


def tables(j):
    """MI_INDEX 有新舊兩種格式，都轉成 (fields, data) 清單。"""
    out = []
    for t in j.get("tables") or []:
        if t.get("fields") and t.get("data"):
            out.append((t["fields"], t["data"]))
    for k, v in j.items():
        if k.startswith("fields") and isinstance(v, list):
            d = j.get("data" + k[6:])
            if d:
                out.append((v, d))
    return out


def parse_prices(j):
    res = {}
    for fields, data in tables(j):
        f = [clean(x) for x in fields]
        if "證券代號" not in f or "收盤價" not in f:
            continue
        ic, inm, ip = f.index("證券代號"), f.index("證券名稱"), f.index("收盤價")
        isg = f.index("漲跌(+/-)") if "漲跌(+/-)" in f else -1
        idf = f.index("漲跌價差") if "漲跌價差" in f else -1
        io_, ih, il = (f.index(k) if k in f else -1 for k in ("開盤價", "最高價", "最低價"))
        iv = f.index("成交股數") if "成交股數" in f else -1
        for row in data:
            code = clean(row[ic])
            close = num(clean(row[ip]))
            if CODE_RE.match(code) and close and close > 0:
                chg = None
                if isg >= 0 and idf >= 0:
                    sg, df = clean(row[isg]), num(clean(row[idf]))
                    if df is not None and sg in ("+", "-", ""):
                        chg = -df if sg == "-" else df
                o = num(clean(row[io_])) if io_ >= 0 else None
                h = num(clean(row[ih])) if ih >= 0 else None
                l_ = num(clean(row[il])) if il >= 0 else None
                vol = num(clean(row[iv])) if iv >= 0 else None
                res[code] = [close, clean(row[inm]), chg, o or close, h or close, l_ or close, round((vol or 0) / 1000)]
    return res


def parse_inst(j):
    f = [clean(x) for x in j.get("fields") or []]
    if "證券代號" not in f:
        return {}

    def idx(test):
        for i, x in enumerate(f):
            if test(x):
                return i
        return -1

    ic = f.index("證券代號")
    i_f1 = idx(lambda x: "外陸資買賣超" in x or ("外資" in x and "買賣超" in x and "自營商" not in x))
    i_f2 = idx(lambda x: "外資自營商買賣超" in x)
    i_t = idx(lambda x: "投信買賣超" in x)
    i_d = idx(lambda x: x.startswith("自營商買賣超"))
    i_tot = idx(lambda x: "三大法人買賣超" in x)
    res = {}
    for row in j.get("data") or []:
        code = clean(row[ic])
        if not CODE_RE.match(code):
            continue

        def v(i):
            return int(num(clean(row[i])) or 0) if i >= 0 else 0

        fo = v(i_f1) + v(i_f2)
        res[code] = [fo, v(i_t), v(i_d), v(i_tot)]
    return res


def raw_path(day):
    return os.path.join(RAW, day.isoformat() + ".json")


def load_raw(day):
    p = raw_path(day)
    if os.path.exists(p):
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    return None


def roc_to_iso(s):
    m = re.match(r"^(\d{2,4})/(\d{1,2})/(\d{1,2})", clean(s))
    if not m:
        return None
    y = int(m.group(1))
    if y < 1000:
        y += 1911
    return f"{y:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def parse_margin(j, prices):
    """大盤融資維持率 = 所有融資股票（餘額張數 × 1000 × 收盤價）÷ 融資金額。"""
    amt, val, n = None, 0.0, 0
    for fields, data in tables(j):
        f = [clean(x) for x in fields]
        if "項目" in f and "今日餘額" in f:
            ii, it = f.index("項目"), f.index("今日餘額")
            for row in data:
                if "融資金額" in clean(row[ii]):
                    amt = num(clean(row[it]))
        else:
            ic = f.index("代號") if "代號" in f else (f.index("股票代號") if "股票代號" in f else -1)
            if ic < 0 or "今日餘額" not in f:
                continue
            it = f.index("今日餘額")  # 第一個「今日餘額」是融資
            for row in data:
                code, bal = clean(row[ic]), num(clean(row[it]))
                if bal and code in prices:
                    val += bal * 1000 * prices[code][0]
                    n += 1
    if not amt or not val:
        return None
    return {"r": round(val / (amt * 1000) * 100, 2), "amt": amt, "n": n}


# ---------------- 櫃買中心（上櫃） ----------------
TPEX = "https://www.tpex.org.tw"
TPEX_QUOTE_URLS = [
    TPEX + "/www/zh-tw/afterTrading/dailyQuotes?date={w}&type=EW&id=&response=json",
    TPEX + "/www/zh-tw/afterTrading/otc?date={w}&type=EW&id=&response=json",
    TPEX + "/web/stock/aftertrading/daily_close_quotes/stk_quote_result.php?l=zh-tw&d={r}&se=EW&o=json",
]
TPEX_INST_URLS = [
    TPEX + "/www/zh-tw/insti/dailyTrade?type=Daily&sect=EW&date={w}&id=&response=json",
]
TPEX_EXR_URLS = [
    TPEX + "/www/zh-tw/bulletin/exDailyQ?startDate={wa}&endDate={wb}&id=&response=json",
    TPEX + "/web/stock/exright/dailyquo/exDailyQ_result.php?l=zh-tw&d={ra}&ed={rb}&o=json",
]
OTC = {"fail": 0, "pref": {}}   # 連續失敗 3 次就停用到這次執行結束，避免拖垮上市資料


def roc(day):
    return f"{day.year - 1911}/{day.month:02d}/{day.day:02d}"


def otc_ok():
    return OTC["fail"] < 3


def tpex_rows(j, legacy_fields):
    """回傳 [(欄位, 列)]，相容新版（tables／fields+data）和舊版（aaData）。"""
    out = []
    if not isinstance(j, dict):
        return out
    for fields, data in tables(j):
        out.append(([clean(x) for x in fields], data))
    if isinstance(j.get("fields"), list) and isinstance(j.get("data"), list) and j["data"]:
        out.append(([clean(x) for x in j["fields"]], j["data"]))
    if isinstance(j.get("aaData"), list) and j["aaData"] and legacy_fields:
        out.append((legacy_fields, j["aaData"]))
    return out


def get_tpex(kind, urls, legacy, parse, **fmt):
    if not otc_ok():
        return None
    order = sorted(range(len(urls)), key=lambda i: 0 if OTC["pref"].get(kind) == i else 1)
    for i in order:
        j = get_json(urls[i].format(**fmt), tries=2)
        time.sleep(PAUSE)
        res = parse(tpex_rows(j, legacy)) if j else None
        if res:
            OTC["pref"][kind], OTC["fail"] = i, 0
            return res
    OTC["fail"] += 1
    if not otc_ok():
        print("  櫃買中心連續讀不到資料，這次先跳過上櫃", flush=True)
    return None


QUOTE_LEGACY = ["代號", "名稱", "收盤", "漲跌", "開盤", "最高", "最低", "均價", "成交股數", "成交金額(元)", "成交筆數"]


def fidx(f, *keys, exact=None, avoid=()):
    for i, x in enumerate(f):
        if exact and x == exact:
            return i
    for i, x in enumerate(f):
        if all(k in x for k in keys) and not any(a in x for a in avoid):
            return i
    return -1


def parse_tpex_quotes(rows):
    """上櫃收盤行情 → {代號: [收盤, 名稱, 漲跌, 開, 高, 低, 成交張數, 成交金額]}"""
    res = {}
    for f, data in rows:
        ic, inm = fidx(f, "代號"), fidx(f, "名稱")
        ip = f.index("收盤") if "收盤" in f else fidx(f, "收盤", avoid=("均", "前"))
        if ic < 0 or ip < 0:
            continue
        ich = f.index("漲跌") if "漲跌" in f else fidx(f, "漲跌", avoid=("幅", "%"))
        io_, ih, il = fidx(f, "開盤"), fidx(f, "最高"), fidx(f, "最低")
        iv, ival = fidx(f, "成交股數"), fidx(f, "成交金額")
        for row in data:
            if len(row) <= max(ic, ip):
                continue
            code = clean(row[ic])
            close = num(clean(row[ip]))
            if not CODE_RE.match(code) or not close or close <= 0:
                continue
            def g(i):
                return num(clean(row[i])) if 0 <= i < len(row) else None
            chg = first_num(clean(row[ich])) if 0 <= ich < len(row) else None
            vol = g(iv)
            res[code] = [close, clean(row[inm]) if inm >= 0 else code, chg, g(io_) or close, g(ih) or close, g(il) or close,
                         round((vol or 0) / 1000), g(ival) or 0]
        if res:
            break
    return res


def parse_tpex_inst(rows):
    """上櫃三大法人 → {代號: [外資, 投信, 自營商, 合計]}（股數）"""
    res = {}
    for f, data in rows:
        ic = fidx(f, "代號")
        i_tot = fidx(f, "三大法人", "買賣超")
        if ic < 0 or i_tot < 0:
            continue
        i_f = fidx(f, "外資", "買賣超", avoid=("不含", "自營商"))
        i_f1, i_f2 = fidx(f, "外資", "不含", "買賣超"), fidx(f, "外資自營商", "買賣超")
        i_t = fidx(f, "投信", "買賣超")
        i_d = fidx(f, "自營商", "買賣超", avoid=("外資", "自行", "避險"))
        i_d1, i_d2 = fidx(f, "自營商", "自行", "買賣超"), fidx(f, "自營商", "避險", "買賣超")
        if not OTC.get("shown"):
            OTC["shown"] = True
            print("  櫃買中心三大法人欄位：" + "｜".join(f), flush=True)
        # 新版表格是兩層標題，下層欄位名稱重複（買進／賣出／買賣超），改用固定順序：
        # 外資(不含自營商)、外資自營商、外資合計、投信、自營商(自行)、自營商(避險)、自營商合計、三大法人合計
        if (i_f < 0 and i_f1 < 0) or i_t < 0:
            L = [i for i, x in enumerate(f) if "買賣超" in x or "淨" in x]
            if len(L) >= 8:
                i_f, i_t, i_d, i_tot = L[2], L[3], L[6], L[-1]
            elif len(f) >= 24:
                i_f, i_t, i_d, i_tot = 10, 13, 22, 23
            i_f1 = i_f2 = i_d1 = i_d2 = -1
        for row in data:
            code = clean(row[ic]) if ic < len(row) else ""
            if not CODE_RE.match(code):
                continue
            def v(i):
                return int(num(clean(row[i])) or 0) if 0 <= i < len(row) else 0
            fo = v(i_f) if i_f >= 0 else v(i_f1) + v(i_f2)
            de = v(i_d) if i_d >= 0 else v(i_d1) + v(i_d2)
            res[code] = [fo, v(i_t), de, v(i_tot)]
        if res:
            break
    return res


def has_ohlc(prices):
    return bool(prices) and len(next(iter(prices.values()))) >= 7


def fetch_day(day, full=True):
    """回傳 True 表示這天是交易日且已存檔。full=False 只補開高低收（K 線用的較舊日子）。
    p／i／m＝上市收盤、法人、融資；po／io＝上櫃收盤、法人。"""
    old = load_raw(day) or {}
    need_p = not has_ohlc(old.get("p"))
    need_i = full and not old.get("i")
    need_m = full and not old.get("m")
    need_po = otc_ok() and not has_ohlc(old.get("po"))
    need_io = otc_ok() and full and (not old.get("io") or old.get("iov") != 2)
    if not (need_p or need_i or need_m or need_po or need_io):
        return True
    if not old and day.weekday() >= 5:
        return False
    d = day.strftime("%Y%m%d")
    print(f"抓取 {day}", flush=True)
    prices = None if need_p else old["p"]
    if need_p:
        pj = get_json(PRICE_URL.format(d=d))
        time.sleep(PAUSE)
        if not pj or pj.get("stat") != "OK":
            print("  沒有收盤資料（假日或尚未公布）", flush=True)
            return False
        prices = parse_prices(pj)
        if not prices:
            print("  收盤資料格式看不懂，略過", flush=True)
            return False
    inst = old.get("i") or {}
    if need_i:
        ij = get_json(INST_URL.format(d=d))
        time.sleep(PAUSE)
        inst = parse_inst(ij) if ij and ij.get("stat") == "OK" else {}
        if not inst:
            print("  三大法人尚未公布", flush=True)
    margin = old.get("m")
    if need_m:
        mj = get_json(MARGIN_URL.format(d=d))
        time.sleep(PAUSE)
        margin = parse_margin(mj, prices) if mj and mj.get("stat") == "OK" else None
        if not margin:
            print("  融資資料尚未公布", flush=True)
    po = old.get("po") or {}
    if need_po:
        r = get_tpex("quote", TPEX_QUOTE_URLS, QUOTE_LEGACY, parse_tpex_quotes, w=day.strftime("%Y/%m/%d"), r=roc(day))
        if r:
            po = {c: v[:7] for c, v in r.items()}
    io = old.get("io") or {}
    if need_io:
        io = get_tpex("inst", TPEX_INST_URLS, None, parse_tpex_inst, w=day.strftime("%Y/%m/%d"), r=roc(day)) or {}
    os.makedirs(RAW, exist_ok=True)
    with open(raw_path(day), "w", encoding="utf-8") as fh:
        json.dump({"date": day.isoformat(), "p": prices, "i": inst, "m": margin, "po": po, "io": io, "iov": 2 if io else 0}, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"  完成：上市 {len(prices)} 檔、上櫃 {len(po)} 檔收盤價，法人 {len(inst)}＋{len(io)} 檔，維持率 {margin['r'] if margin else '—'}", flush=True)
    return True


def update_taiex(today):
    """加權指數每日開高低收，2000 年起。缺的月份補抓，最近兩個月每次重抓。"""
    path = os.path.join(DATA, "taiex.json")
    rows = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for r in json.load(fh)["rows"]:
                rows[r[0]] = r
    have = {d[:7] for d in rows}
    y, m = HIST_START
    months = []
    while (y, m) <= (today.year, today.month):
        months.append((y, m))
        m += 1
        if m > 12:
            y, m = y + 1, 1
    recent = set(months[-2:])
    todo = [ym for ym in months if f"{ym[0]:04d}-{ym[1]:02d}" not in have or ym in recent]
    print(f"加權指數歷史：要抓 {len(todo)} 個月", flush=True)
    for y, m in todo:
        j = get_json(TAIEX_URL.format(d=f"{y:04d}{m:02d}01"))
        time.sleep(PAUSE)
        if not j or j.get("stat") != "OK":
            continue
        f = [clean(x) for x in j.get("fields") or []]
        for fields, data in ([(f, j.get("data") or [])] if f else tables(j)):
            f2 = [clean(x) for x in fields]
            if "日期" not in f2 or "收盤指數" not in f2:
                continue
            idx = [f2.index("日期")] + [next((i for i, x in enumerate(f2) if x.startswith(k)), -1) for k in ("開盤", "最高", "最低", "收盤")]
            for row in data:
                iso = roc_to_iso(row[idx[0]])
                vals = [num(clean(row[i])) if i >= 0 else None for i in idx[1:]]
                if iso and vals[3]:
                    rows[iso] = [iso] + [v if v is not None else vals[3] for v in vals]
    out = sorted(rows.values())
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"), "rows": out}, fh, separators=(",", ":"))
    print(f"加權指數歷史：共 {len(out)} 天", flush=True)
    return {r[0]: r[4] for r in out}


def build_market(closes):
    """融資維持率歷史＋維持率對指數的彈性（估算盤中用）。"""
    files = sorted(f for f in os.listdir(RAW) if f.endswith(".json")) if os.path.isdir(RAW) else []
    series = []
    for fn in files:
        with open(os.path.join(RAW, fn), encoding="utf-8") as fh:
            day = json.load(fh)
        m = day.get("m")
        if m and day["date"] in closes:
            series.append([day["date"], m["r"], m["amt"], closes[day["date"]]])
    sxy = sxx = 0.0
    pairs = []
    for a, b in zip(series, series[1:]):
        x, yv = b[3] / a[3] - 1, b[1] / a[1] - 1
        pairs.append((x, yv))
        sxy += x * yv
        sxx += x * x
    e = sxy / sxx if sxx > 0 and len(pairs) >= 10 else 1.6
    e = max(0.8, min(3.0, e))
    res = [yv - e * x for x, yv in pairs]
    sigma = (sum(r * r for r in res) / len(res)) ** 0.5 if len(res) >= 10 else 0.008
    out = {"updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"), "elasticity": round(e, 3),
           "sigma": round(sigma, 5), "margin": series}
    with open(os.path.join(DATA, "market.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))
    print(f"融資維持率：{len(series)} 天，彈性 {e:.2f}", flush=True)


def intraday():
    """盤中抓即時加權指數，用彈性估算今天的融資維持率。"""
    j = get_json(MIS_URL)
    try:
        q = j["msgArray"][0]
        z = num(q.get("z")) or num(q.get("o"))
        prev = num(q.get("y"))
        d = q.get("d")
        t = q.get("t")
    except Exception:
        print("讀不到即時指數", flush=True)
        return
    if not z or not prev:
        print("即時指數尚未開盤", flush=True)
        return
    iso = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    out = {"date": iso, "time": t, "index": z, "prev": prev, "updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M")}
    with open(os.path.join(DATA, "intraday.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, separators=(",", ":"))
    print(f"盤中指數 {iso} {t}：{z}（昨收 {prev}）", flush=True)
    time.sleep(1)
    contrib_live(z, prev, t, iso)


def live_quotes():
    """盤中：抓全部上市櫃股票的即時成交價（證交所 MIS），寫到 data/live.json。"""
    with open(os.path.join(DATA, "index.json"), encoding="utf-8") as fh:
        idx = json.load(fh)
    path = os.path.join(DATA, "live.json")
    old = {}
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as fh:
                old = json.load(fh)
        except Exception:
            old = {}
    chans = [("otc_" if (len(r) > 2 and r[2] == "上櫃") else "tse_") + r[0] + ".tw" for r in idx["stocks"]]
    q, d_, t_ = {}, None, None
    for i in range(0, len(chans), 50):
        j = get_json(MIS_STOCKS_URL.format(ch="|".join(chans[i:i + 50])), tries=2)
        for m in (j or {}).get("msgArray", []):
            code, y = m.get("c"), num(m.get("y"))
            if not code or not y:
                continue
            z = num(m.get("z"))
            if z is None:   # 這一刻沒有成交：用上一次抓到的價，再沒有就用買一價
                prev = (old.get("q") or {}).get(code) if old.get("date") == fmt_d(m.get("d")) else None
                z = prev[0] if prev else num(str(m.get("b", "")).split("_")[0])
            if z is None:
                continue
            q[code] = [z, y, num(m.get("o")), num(m.get("h")), num(m.get("l")), num(m.get("v"))]
            d_ = d_ or fmt_d(m.get("d"))
            t_ = max(t_ or "", m.get("t") or "")
        time.sleep(0.6)
    if not q:
        print("即時報價：抓不到", flush=True)
        return False
    out = {"date": d_, "time": t_, "updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M:%S"), "q": q}
    try:
        cx = live_contrib(q, {r[0]: r[1] for r in idx["stocks"]}, {r[0] for r in idx["stocks"] if len(r) < 3 or r[2] != "上櫃"})
        if cx:
            out["cx"] = cx
    except Exception as e:
        print(f"即時貢獻略過：{e}", flush=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"即時報價：{len(q)} 檔，{d_} {t_}" + (f"；加權指數 {out['cx']['index']}" if out.get("cx") else ""), flush=True)
    return True


def live_contrib(q, names, listed):
    """用即時股價算全部上市股票對加權指數的貢獻點數。"""
    j = get_json(MIS_URL, tries=2)
    try:
        m = j["msgArray"][0]
        z, y = num(m.get("z")) or num(m.get("o")), num(m.get("y"))
        d, t = fmt_d(m.get("d")), m.get("t")
    except Exception:
        return None
    if not z or not y:
        return None
    sp = os.path.join(DATA, "shares.json")
    if not os.path.exists(sp):
        return None
    with open(sp, encoding="utf-8") as fh:
        shares = json.load(fh).get("shares", {})
    rows, total = [], 0.0
    for code, v in q.items():
        if code not in listed or code not in shares or not STOCK_RE.match(code):
            continue
        px, ref = v[0], v[1]
        total += shares[code] * ref
        rows.append((code, px, ref, shares[code]))
    if not total:
        return None
    out = []
    for code, px, ref, sh in rows:
        chg = px - ref
        out.append([code, names.get(code, code), px, round(chg, 2), round(chg / ref * 100, 2), round(y * sh * chg / total, 2), round(sh * px / 1e8)])
    out.sort(key=lambda r: -r[6])
    return {"date": d, "time": t, "index": z, "prev": y, "stocks": out}


def fmt_d(d):
    d = str(d or "")
    return f"{d[:4]}-{d[4:6]}-{d[6:8]}" if len(d) == 8 else None


def get_raw(url, data=None):
    """抓網頁或 CSV（期交所用 POST，回傳 Big5 文字）。"""
    import urllib.parse
    body = urllib.parse.urlencode(data).encode() if data else None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=body, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                b = r.read()
            for enc in ("utf-8", "cp950", "big5"):
                try:
                    return b.decode(enc)
                except UnicodeDecodeError:
                    pass
            return b.decode("cp950", errors="replace")
        except Exception as e:
            print(f"  第 {attempt + 1} 次失敗：{e}", flush=True)
            time.sleep(PAUSE * (attempt + 2))
    return None


def update_shares():
    """上市公司已發行股數（算貢獻點數用），每週更新一次。"""
    path = os.path.join(DATA, "shares.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("date", "") >= (dt.datetime.now(TPE).date() - dt.timedelta(days=7)).isoformat() and old.get("shares"):
            return old["shares"]
    j = get_json(SHARES_URL)
    shares = {}
    if isinstance(j, list):
        for row in j:
            code = clean(row.get("公司代號", ""))
            key = next((k for k in row if "已發行普通股數" in k), None)
            n = num(row.get(key, "")) if key else None
            if code and n:
                shares[code] = n
    if not shares:
        print("讀不到已發行股數，沿用舊資料", flush=True)
        return old.get("shares", {})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"date": dt.datetime.now(TPE).date().isoformat(), "shares": shares}, fh, separators=(",", ":"))
    print(f"已發行股數：{len(shares)} 家", flush=True)
    return shares


def build_contrib(closes, shares):
    """每檔股票對加權指數的貢獻點數 ≈ 昨日指數 × 市值變動 ÷ 昨日總市值。"""
    files = sorted(f for f in os.listdir(RAW) if f.endswith(".json")) if os.path.isdir(RAW) else []
    if len(files) < 2 or not shares:
        return
    with open(os.path.join(RAW, files[-1]), encoding="utf-8") as fh:
        today = json.load(fh)
    with open(os.path.join(RAW, files[-2]), encoding="utf-8") as fh:
        prev = json.load(fh)
    d, pd_ = today["date"], prev["date"]
    if d not in closes or pd_ not in closes:
        print("貢獻點數：缺少加權指數，略過", flush=True)
        return
    rows, total_prev = [], 0.0
    for code, v in today["p"].items():
        if not STOCK_RE.match(code) or code not in shares:
            continue
        close = v[0]
        chg = v[2] if len(v) > 2 and v[2] is not None else (close - prev["p"][code][0] if code in prev["p"] else None)
        if chg is None:
            continue
        ref = close - chg
        if ref <= 0:
            continue
        total_prev += shares[code] * ref
        rows.append([code, v[1], close, round(chg, 2), shares[code]])
    if not total_prev:
        return
    idx_prev = closes[pd_]
    out = []
    for code, name, close, chg, sh in rows:
        pts = idx_prev * sh * chg / total_prev
        out.append([code, name, close, chg, round(chg / (close - chg) * 100, 2), round(pts, 2), round(sh * close / 1e8)])
    out.sort(key=lambda r: -r[6])
    res = {"date": d, "index": closes[d], "prev": idx_prev, "total_prev": total_prev, "stocks": out}
    with open(os.path.join(DATA, "contrib.json"), "w", encoding="utf-8") as fh:
        json.dump(res, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"貢獻點數：{len(out)} 檔，指數 {idx_prev} → {closes[d]}", flush=True)


def contrib_live(index_now, index_prev, t, iso):
    """盤中：用即時股價算前 50 大權值股的貢獻點數。"""
    path = os.path.join(DATA, "contrib.json")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        base = json.load(fh)
    top = base["stocks"][:50]
    sh = {r[0]: r[6] * 1e8 / r[2] for r in top}   # 由市值反推股數
    total = sum(r[6] * 1e8 for r in base["stocks"])  # 昨日收盤總市值
    ch = "|".join(f"tse_{r[0]}.tw" for r in top)
    j = get_json(MIS_STOCKS_URL.format(ch=ch))
    out = []
    for q in (j or {}).get("msgArray", []):
        code, y = q.get("c"), num(q.get("y"))
        z = num(q.get("z"))
        if z is None:
            b = str(q.get("b", "")).split("_")[0]
            z = num(b) or y
        if not code or not y or code not in sh:
            continue
        chg = z - y
        out.append([code, q.get("n", code), z, round(chg, 2), round(chg / y * 100, 2), round(index_prev * sh[code] * chg / total, 2), round(sh[code] * z / 1e8)])
    if not out:
        print("讀不到即時個股", flush=True)
        return
    out.sort(key=lambda r: -r[6])
    with open(os.path.join(DATA, "contrib_live.json"), "w", encoding="utf-8") as fh:
        json.dump({"date": iso, "time": t, "index": index_now, "prev": index_prev, "stocks": out}, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"盤中貢獻：{len(out)} 檔", flush=True)


def parse_csv_text(text):
    import csv, io
    return [[c.strip() for c in row] for row in csv.reader(io.StringIO(text)) if row]


def first_num(s):
    m = re.search(r"-?[\d,]+(?:\.\d+)?", str(s))
    return num(m.group(0)) if m else None


def update_futures(today, last_trade=None):
    """期交所：三大法人台指期／小台／微台淨未平倉、大額交易人、VIX、臺指選擇權籌碼。"""
    path = os.path.join(DATA, "futures.json")
    KEYS = ("inst", "large", "vix", "opt", "optl")
    fut = {k: {} for k in KEYS}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
        for k in KEYS:
            fut[k] = old.get(k + "_map", {})
    start = today - dt.timedelta(days=180)
    # 只補最近 10 天＋缺的區段（以 30 天為一段查詢）
    # 期交所只給已公布的日期：查詢結束日用「最近一個有收盤資料的交易日」，
    # 避免排程延遲到隔天時，查詢到還沒有資料的日子而整段查不到。
    end_day = min(today, last_trade) if last_trade else today

    def chunks(have_dates):
        last = max(have_dates) if have_dates else None
        s0 = start if not last else max(start, dt.date.fromisoformat(last) - dt.timedelta(days=10))
        cur = s0
        while cur <= end_day:
            e = min(end_day, cur + dt.timedelta(days=29))
            yield cur, e
            cur = e + dt.timedelta(days=1)
    for cid in ("TXF", "MXF", "TMF"):
        m = fut["inst"].setdefault(cid, {})
        for a, b in chunks(list(m.keys())):
            txt = get_raw(TAIFEX_INST_URL, {"queryStartDate": a.strftime("%Y/%m/%d"), "queryEndDate": b.strftime("%Y/%m/%d"), "commodityId": cid})
            time.sleep(PAUSE)
            if not txt or "查無資料" in txt:
                continue
            rows_ = parse_csv_text(txt)
            hh = rows_[0] if rows_ else []
            i_net = next((i for i, x in enumerate(hh) if "未平倉" in x and "口數" in x and "淨額" in x), 13)
            i_who = next((i for i, x in enumerate(hh) if "身份" in x), 2)
            for row in rows_[1:]:
                if len(row) <= i_net:
                    continue
                iso = row[0].replace("/", "-")
                if not re.match(r"^\d{4}-\d{2}-\d{2}$", iso):
                    continue
                who = row[i_who]
                net = first_num(row[i_net])
                if net is None:
                    continue
                rec = m.setdefault(iso, [0, 0, 0])
                if "外資" in who:
                    rec[0] = net
                elif "投信" in who:
                    rec[1] = net
                elif "自營" in who:
                    rec[2] = net
        print(f"期貨三大法人 {cid}：{len(m)} 天", flush=True)
    lm = fut["large"]
    for a, b in chunks(list(lm.keys())):
        txt = get_raw(TAIFEX_LARGE_URL, {"queryStartDate": a.strftime("%Y/%m/%d"), "queryEndDate": b.strftime("%Y/%m/%d")})
        time.sleep(PAUSE)
        if not txt or "查無資料" in txt:
            continue
        best = {}
        for row in parse_csv_text(txt)[1:]:
            if len(row) < 10 or row[1].strip() != "TX":
                continue
            iso = row[0].replace("/", "-")
            vals = [first_num(x) for x in row[5:10]]
            if None in vals:
                continue
            all_type = row[4].strip() in ("0", "全部", "所有交易人")
            score = (1 if all_type else 0, vals[4], 1 if "999999" in row[3] else 0)
            if iso not in best or score > best[iso][0]:
                best[iso] = (score, vals)
        for iso, (_, v) in best.items():
            lm[iso] = [v[0] - v[1], v[2] - v[3], v[4]]
    print(f"大額交易人：{len(lm)} 天", flush=True)
    # VIX：期交所每月一個文字檔（當月＋前 3 個月），每列：日期、時間、收盤值…
    ym_list, y, m = [], today.year, today.month
    for _ in range(4):
        ym_list.append(f"{y:04d}{m:02d}")
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    for ym in ym_list:
        txt = get_raw(TAIFEX_VIX_URL.format(ym=ym))
        time.sleep(PAUSE)
        if not txt or "<html" in txt.lower():
            continue
        for line in txt.splitlines():
            parts = [x.strip() for x in re.split(r"[\t,]+", line.strip()) if x.strip()]
            if len(parts) < 2:
                continue
            dm = re.match(r"^(\d{4})[/-]?(\d{2})[/-]?(\d{2})$", parts[0])
            if not dm:
                continue
            nums = [first_num(x) for x in parts[1:] if re.match(r"^-?\d+\.\d+$", x)]
            if nums and 3 < nums[0] < 200:
                fut["vix"][f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"] = nums[0]
    print(f"VIX：{len(fut['vix'])} 天", flush=True)

    def col(h, *keys, default=-1):
        for i, x in enumerate(h):
            if all(k in x for k in keys):
                return i
        return default

    # 三大法人臺指選擇權：淨留倉（口）＝買權淨未平倉 − 賣權淨未平倉
    om = fut["opt"]

    def parse_opt(txt):
        rows = parse_csv_text(txt) if txt else []
        if len(rows) < 2:
            return {}
        h = rows[0]
        i_cp, i_who = col(h, "買賣權", default=2), col(h, "身份", default=3)
        i_pd = col(h, "商品", default=1)
        i_net = col(h, "未平倉", "口數", "淨額", default=14)
        i_amt = col(h, "未平倉", "金額", "淨額", default=15)
        fresh = {}
        for row in rows[1:]:
            if len(row) <= max(i_net, i_amt):
                continue
            iso = row[0].replace("/", "-")
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", iso):
                continue
            pd_ = row[i_pd] if 0 <= i_pd < len(row) else ""
            if pd_ and not ("臺指" in pd_ or "台指" in pd_ or "TXO" in pd_.upper()):
                continue  # 只要臺指選擇權
            cp = row[i_cp].upper()
            sign = 1 if ("買權" in cp or "CALL" in cp) else -1 if ("賣權" in cp or "PUT" in cp) else 0
            who = row[i_who]
            k = 0 if "外資" in who else 1 if "投信" in who else 2 if "自營" in who else -1
            n, amt = first_num(row[i_net]), first_num(row[i_amt])
            if not sign or k < 0 or n is None:
                continue
            rec = fresh.setdefault(iso, [0, 0, 0, 0, 0, 0])
            rec[k] += sign * n
            rec[3 + k] += sign * (amt or 0)
        return fresh

    shown = False
    for a, b in chunks(list(om.keys())):
        base = {"queryStartDate": a.strftime("%Y/%m/%d"), "queryEndDate": b.strftime("%Y/%m/%d")}
        fresh, txt = {}, None
        # 先指定臺指選擇權；抓不到就改抓「全部」再自己篩出臺指選擇權
        for extra in ({"commodityId": "TXO"}, {"commodityId": ""}, {}):
            txt = get_raw(TAIFEX_OPT_URL, dict(base, **extra))
            time.sleep(PAUSE)
            if txt and "查無資料" not in txt:
                fresh = parse_opt(txt)
                if fresh:
                    break
        if not fresh and not shown:
            shown = True
            head = (txt or "（沒有回應）").replace("\n", " ")[:200]
            print(f"  選擇權三大法人抓不到，期交所回應開頭：{head}", flush=True)
        om.update(fresh)
    print(f"選擇權三大法人：{len(om)} 天", flush=True)

    # 大額交易人臺指選擇權：前五大、前十大淨留倉（買權淨 − 賣權淨）
    ol = fut["optl"]
    for a, b in chunks(list(ol.keys())):
        txt = get_raw(TAIFEX_OPT_LARGE_URL, {"queryStartDate": a.strftime("%Y/%m/%d"), "queryEndDate": b.strftime("%Y/%m/%d")})
        time.sleep(PAUSE)
        if not txt or "查無資料" in txt:
            continue
        rows = parse_csv_text(txt)
        if len(rows) < 2:
            continue
        h = rows[0]
        i_cp = col(h, "買賣權", default=3)
        i_mon = col(h, "到期月份", default=4)
        i_typ = col(h, "交易人類別", default=5)
        i_b5, i_s5 = col(h, "前五大", "買方", default=6), col(h, "前五大", "賣方", default=7)
        i_b10, i_s10 = col(h, "前十大", "買方", default=8), col(h, "前十大", "賣方", default=9)
        i_oi = col(h, "全市場", default=10)
        best = {}
        for row in rows[1:]:
            if len(row) <= i_oi or "TXO" not in [c.strip() for c in row[:3]]:
                continue
            iso = row[0].replace("/", "-")
            cp = "C" if "買權" in row[i_cp] else "P" if "賣權" in row[i_cp] else None
            vals = [first_num(row[i]) for i in (i_b5, i_s5, i_b10, i_s10, i_oi)]
            if not cp or None in vals:
                continue
            score = (1 if row[i_typ].strip() in ("0", "全部", "所有交易人") else 0, 1 if "999999" in row[i_mon] else 0, vals[4])
            key = (iso, cp)
            if key not in best or score > best[key][0]:
                best[key] = (score, vals)
        for (iso, cp), (_, v) in best.items():
            if cp == "C" and (iso, "P") in best:
                p = best[(iso, "P")][1]
                ol[iso] = [(v[0] - v[1]) - (p[0] - p[1]), (v[2] - v[3]) - (p[2] - p[3])]
    print(f"選擇權大額交易人：{len(ol)} 天", flush=True)

    keep = (today - dt.timedelta(days=400)).isoformat()
    out = {"updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M")}
    for k in KEYS:
        if k == "inst":
            out["inst_map"] = {cid: {d: v for d, v in mp.items() if d >= keep} for cid, mp in fut["inst"].items()}
            out["inst"] = {cid: sorted([d] + v for d, v in mp.items()) for cid, mp in out["inst_map"].items()}
        else:
            out[k + "_map"] = {d: v for d, v in fut[k].items() if d >= keep}
            out[k] = sorted(([d] + v) if isinstance(v, list) else [d, v] for d, v in out[k + "_map"].items())
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))


def parse_prices_value(j):
    """收盤價＋成交金額（月底資料用）。"""
    res = {}
    for fields, data in tables(j):
        f = [clean(x) for x in fields]
        if "證券代號" not in f or "收盤價" not in f:
            continue
        ic, inm, ip = f.index("證券代號"), f.index("證券名稱"), f.index("收盤價")
        iv = f.index("成交金額") if "成交金額" in f else -1
        for row in data:
            code = clean(row[ic])
            close = num(clean(row[ip]))
            if CODE_RE.match(code) and close and close > 0:
                res[code] = [close, num(clean(row[iv])) if iv >= 0 else 0, clean(row[inm])]
    return res


def update_monthly(taiex_rows, today):
    """真實回測資料：每月最後交易日收盤價（含成交金額），用除權息資料還原配息。"""
    raw_path_ = os.path.join(DATA, "monthly_raw.json")
    raw = {}
    if os.path.exists(raw_path_):
        with open(raw_path_, encoding="utf-8") as fh:
            raw = json.load(fh)
    # 每月最後一個交易日（不含本月）
    ends = {}
    for d in taiex_rows:
        ym = d[:7]
        if ym >= MONTHLY_START and ym < today.strftime("%Y-%m"):
            ends[ym] = max(ends.get(ym, d), d)
    todo = [ym for ym in sorted(ends) if ym not in raw or raw[ym].get("d") != ends[ym] or (otc_ok() and not raw[ym].get("otc"))]
    print(f"月底資料：要抓 {len(todo)} 個月", flush=True)
    for ym in todo:
        d = ends[ym]
        if ym in raw and raw[ym].get("d") == d:
            pv = dict(raw[ym]["p"])          # 上市已經有了，只補上櫃
        else:
            j = get_json(PRICE_URL.format(d=d.replace("-", "")))
            time.sleep(PAUSE)
            if not j or j.get("stat") != "OK":
                continue
            pv = parse_prices_value(j)
            if not pv:
                continue
        got_otc = False
        if otc_ok():
            day = dt.date.fromisoformat(d)
            r = get_tpex("quote", TPEX_QUOTE_URLS, QUOTE_LEGACY, parse_tpex_quotes, w=day.strftime("%Y/%m/%d"), r=roc(day))
            if r:
                got_otc = True
                for c, v in r.items():
                    pv.setdefault(c, [v[0], v[7], v[1]])
        # 只留成交金額前 250 名和 ETF 0050，控制檔案大小
        keep = sorted((c for c in pv if not c.startswith("00")), key=lambda c: -(pv[c][1] or 0))[:300]
        if "0050" in pv:
            keep.append("0050")
        raw[ym] = {"d": d, "p": {c: pv[c] for c in keep}, "otc": got_otc or raw.get(ym, {}).get("otc", False)}
        with open(raw_path_, "w", encoding="utf-8") as fh:
            json.dump(raw, fh, ensure_ascii=False, separators=(",", ":"))
    # 除權息還原因子：除權息前收盤價 ÷ 除權息參考價
    div_path = os.path.join(DATA, "dividends.json")
    divs = {}
    if os.path.exists(div_path):
        with open(div_path, encoding="utf-8") as fh:
            divs = json.load(fh)
    y0 = int(MONTHLY_START[:4])
    for y in range(y0, today.year + 1):
        ys = str(y)
        if ys in divs and y < today.year - 1:
            continue
        j = get_json(DIV_URL.format(a=f"{y}0101", b=f"{y}1231"))
        time.sleep(PAUSE)
        if not j or j.get("stat") != "OK":
            continue
        f = [clean(x) for x in j.get("fields") or []]
        try:
            idd, ic = f.index("資料日期"), f.index("股票代號")
            ib = next(i for i, x in enumerate(f) if x.startswith("除權息前收盤價"))
            ir = next(i for i, x in enumerate(f) if x.startswith("除權息參考價"))
        except (ValueError, StopIteration):
            print("除權息欄位看不懂", f, flush=True)
            continue
        ev = []
        for row in j.get("data") or []:
            m = re.match(r"^(\d{2,3})年(\d{1,2})月(\d{1,2})日", clean(row[idd]))
            iso = f"{int(m.group(1)) + 1911:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}" if m else roc_to_iso(row[idd])
            b, r = num(clean(row[ib])), num(clean(row[ir]))
            if iso and b and r and 1 < b / r < 3:
                ev.append([iso, clean(row[ic]), round(b / r, 6)])
        divs[ys] = ev
        print(f"除權息 {y}：{len(ev)} 筆", flush=True)
    # 上櫃除權息（欄位名稱和上市類似）
    for y in range(y0, today.year + 1):
        ys = f"{y}o"
        if ys in divs and y < today.year - 1:
            continue
        a_, b_ = dt.date(y, 1, 1), dt.date(y, 12, 31)

        def parse_exr(rows):
            ev = []
            for f, data in rows:
                idd, ic = fidx(f, "日期"), fidx(f, "代號")
                ib, ir = fidx(f, "前收盤"), fidx(f, "參考價", avoid=("漲", "跌", "開盤"))
                if min(idd, ic, ib, ir) < 0:
                    continue
                for row in data:
                    ds = clean(row[idd])
                    m = re.match(r"^(\d{2,4})[/年-]?(\d{1,2})[/月-]?(\d{1,2})", ds)
                    if not m:
                        continue
                    yy = int(m.group(1)); yy = yy + 1911 if yy < 1000 else yy
                    b, r = num(clean(row[ib])), num(clean(row[ir]))
                    if b and r and 1 < b / r < 3:
                        ev.append([f"{yy:04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}", clean(row[ic]), round(b / r, 6)])
                if ev:
                    break
            return ev
        ev = get_tpex("exr", TPEX_EXR_URLS, None, parse_exr, wa=a_.strftime("%Y/%m/%d"), wb=b_.strftime("%Y/%m/%d"), ra=roc(a_), rb=roc(b_))
        if ev:
            divs[ys] = ev
            print(f"上櫃除權息 {y}：{len(ev)} 筆", flush=True)
    with open(div_path, "w", encoding="utf-8") as fh:
        json.dump(divs, fh, ensure_ascii=False, separators=(",", ":"))
    factors = {}
    for ev in divs.values():
        for iso, code, fct in ev:
            factors.setdefault(code, []).append((iso, fct))
    months = sorted(raw)
    if len(months) < 24:
        print("月底資料不足，暫不產生回測檔", flush=True)
        return
    # 每月選股池：近 3 個月月底成交金額平均前 50 名（不含 ETF）
    univ, codes, names = [], set(["0050"]), {}
    for i, ym in enumerate(months):
        score = {}
        for k in range(max(0, i - 2), i + 1):
            for c, v in raw[months[k]]["p"].items():
                if not c.startswith("00"):
                    score[c] = score.get(c, 0) + (v[1] or 0)
        top = [c for c, _ in sorted(score.items(), key=lambda x: -x[1])[:50] if c in raw[ym]["p"]]
        univ.append(top)
        codes.update(top)
        for c, v in raw[ym]["p"].items():
            names[c] = v[2]
    p = {}
    for c in sorted(codes):
        ser, prev_close, prev_d, adj = [], None, None, None
        evs = sorted(factors.get(c, []))
        for ym in months:
            v = raw[ym]["p"].get(c)
            d = raw[ym]["d"]
            if not v:
                ser.append(None); prev_close = None; adj = None; prev_d = d
                continue
            close = v[0]
            if prev_close is None or adj is None:
                adj = close
            else:
                f = 1.0
                for iso, fct in evs:
                    if prev_d < iso <= d:
                        f *= fct
                r = close / prev_close * f
                # 股票分割（例如 0050 在 2025 年 1 拆 4）或減資：價格突然變成幾分之一或幾倍
                for n_ in (2, 3, 4, 5, 8, 10):
                    if r < 0.6 and abs(r * n_ - 1) < 0.15:
                        r *= n_
                        print(f"  {c} {ym} 偵測到 1 拆 {n_}，已還原", flush=True)
                        break
                    if r > 1.8 and abs(r / n_ - 1) < 0.15:
                        r /= n_
                        print(f"  {c} {ym} 偵測到減資 {n_} 比 1，已還原", flush=True)
                        break
                adj = adj * r
            ser.append(round(adj, 4))
            prev_close, prev_d = close, d
        p[c] = ser
    out = {"updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"), "months": months, "p": p, "univ": univ,
           "names": {c: names.get(c, c) for c in codes}}
    with open(os.path.join(DATA, "monthly.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"真實回測資料：{len(months)} 個月，{len(codes)} 檔", flush=True)


def rebuild():
    """整理每檔股票的檔案：p＝收盤（訊號用）、i＝三大法人、k＝日 K（開高低收量，已還原分割）。"""
    files = sorted(f for f in os.listdir(RAW) if f.endswith(".json")) if os.path.isdir(RAW) else []
    for old in files[:-KEEP_DAYS]:
        os.remove(os.path.join(RAW, old))
    files = files[-KEEP_DAYS:]
    sig_from = files[-SIGNAL_DAYS][:10] if len(files) >= SIGNAL_DAYS else ""
    stocks = {}
    for fn in files:
        with open(os.path.join(RAW, fn), encoding="utf-8") as fh:
            day = json.load(fh)
        d = day["date"]
        allp = [(c, v, "上市") for c, v in day["p"].items()] + [(c, v, "上櫃") for c, v in (day.get("po") or {}).items()]
        for code, v, mk in allp:
            close, name = v[0], v[1]
            s = stocks.setdefault(code, {"code": code, "name": name, "p": [], "i": [], "k": [], "_ref": []})
            s["name"], s["mk"] = name, mk
            if d >= sig_from:
                s["p"].append([d, close])
            if len(v) >= 7:
                s["k"].append([d, v[3], v[4], v[5], close, v[6]])
                s["_ref"].append(close - v[2] if v[2] is not None else None)
        if d >= sig_from:
            for code, vals in list(day.get("i", {}).items()) + list((day.get("io") or {}).items()):
                s = stocks.setdefault(code, {"code": code, "name": code, "p": [], "i": [], "k": [], "_ref": []})
                s["i"].append([d] + vals)
    for s in stocks.values():
        k, ref = s["k"], s.pop("_ref")
        # 分割（例如 1 拆 4）或減資：用當天參考價和前一天收盤比較，把之前的 K 棒換算到現在的股數
        splits = {}
        for j in range(1, len(k)):
            r = ref[j]
            if r and r > 0:
                ratio = k[j - 1][4] / r
                if ratio > 1.8 or ratio < 0.55:
                    splits[j] = ratio
        cum = 1.0
        for j in range(len(k) - 1, -1, -1):
            if cum != 1.0:
                b = k[j]
                k[j] = [b[0], round(b[1] / cum, 2), round(b[2] / cum, 2), round(b[3] / cum, 2), round(b[4] / cum, 2), round(b[5] * cum)]
            if j in splits:
                cum *= splits[j]
    try:
        build_burst(stocks, [f[:10] for f in files])
    except Exception as e:  # 策略出錯不影響其他資料
        print(f"噴發策略略過：{e}", flush=True)
    try:
        pe_for_stocks(stocks)
    except Exception as e:
        print(f"個股本益比略過：{e}", flush=True)
    os.makedirs(STK, exist_ok=True)
    for fn in os.listdir(STK):
        if fn[:-5] not in stocks:
            os.remove(os.path.join(STK, fn))
    for code, s in stocks.items():
        with open(os.path.join(STK, code + ".json"), "w", encoding="utf-8") as fh:
            json.dump(s, fh, ensure_ascii=False, separators=(",", ":"))
    sig_files = files[-SIGNAL_DAYS:]
    index = {
        "updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
        "first_date": sig_files[0][:10] if sig_files else None,
        "last_date": files[-1][:10] if files else None,
        "days": len(sig_files),
        "kline_from": files[0][:10] if files else None,
        "stocks": sorted([c, s["name"], s.get("mk", "上市")] for c, s in stocks.items()),
    }
    with open(os.path.join(DATA, "index.json"), "w", encoding="utf-8") as fh:
        json.dump(index, fh, ensure_ascii=False, separators=(",", ":"))
    n_otc = sum(1 for s in stocks.values() if s.get("mk") == "上櫃")
    print(f"整理完成：{len(stocks)} 檔（上櫃 {n_otc} 檔），{len(files)} 個交易日（K 線）", flush=True)


# ================= 噴發策略（日線，多指標共振） =================
BURST_MAX = 5            # 最多同時持有幾檔
BURST_STOP = 0.08        # 停損：收盤比買進價跌 8%
FEE_BUY, FEE_SELL = 0.001425, 0.001425 + 0.003
BURST_NAMES = [
    ("ma", "均線多頭排列"),
    ("seq", "從 20 日線依序站上 10 日、5 日線"),
    ("boll", "布林通道收斂後噴發"),
    ("wr", "威廉指標在 −50 以上且沒有轉弱"),
    ("rsi", "RSI 偏強但未過熱"),
    ("macd", "MACD 紅柱放大"),
    ("dmi", "DMI 多方且趨勢增強"),
    ("vol", "成交量慢慢放大"),
]


def _ma(a, n):
    o, s = [], 0.0
    for i, v in enumerate(a):
        s += v
        if i >= n:
            s -= a[i - n]
        o.append(s / n if i >= n - 1 else None)
    return o


def _ema(a, n):
    k, e, o = 2 / (n + 1), None, []
    for i, v in enumerate(a):
        e = v if e is None else v * k + e * (1 - k)
        o.append(e if i >= n - 1 else None)
    return o


def _rma(a, n):
    o, e, s = [], None, 0.0
    for i, v in enumerate(a):
        if i < n:
            s += v
            if i == n - 1:
                e = s / n
            o.append(e if i == n - 1 else None)
        else:
            e = (e * (n - 1) + v) / n
            o.append(e)
    return o


def burst_indicators(k):
    """k：[日期, 開, 高, 低, 收, 量]。算法和 app 的 K 線圖一致。"""
    c = [b[4] for b in k]
    h = [b[2] for b in k]
    lo = [b[3] for b in k]
    v = [b[5] or 0 for b in k]
    n = len(c)
    I = {"c": c, "o": [b[1] for b in k], "v": v}
    for m in (5, 10, 20):
        I["ma%d" % m] = _ma(c, m)
    I["vma5"], I["vma20"] = _ma(v, 5), _ma(v, 20)
    e12, e26 = _ema(c, 12), _ema(c, 26)
    dif = [a - b if a is not None and b is not None else None for a, b in zip(e12, e26)]
    first = next((i for i, x in enumerate(dif) if x is not None), n)
    dea = [None] * first + _ema(dif[first:], 9)
    I["osc"] = [a - b if a is not None and b is not None else None for a, b in zip(dif, dea)]
    wr = []
    for i in range(n):
        if i >= 13:
            hh, ll = max(h[i - 13:i + 1]), min(lo[i - 13:i + 1])
            wr.append((hh - c[i]) / (hh - ll) * -100 if hh > ll else -50)
        else:
            wr.append(None)
    I["wr"] = wr
    tr, pdm, mdm = [0.0], [0.0], [0.0]
    for j in range(1, n):
        tr.append(max(h[j] - lo[j], abs(h[j] - c[j - 1]), abs(lo[j] - c[j - 1])))
        up, dn = h[j] - h[j - 1], lo[j - 1] - lo[j]
        pdm.append(up if up > dn and up > 0 else 0.0)
        mdm.append(dn if dn > up and dn > 0 else 0.0)
    st, sp, sm = _rma(tr, 14), _rma(pdm, 14), _rma(mdm, 14)
    pdi = [sp[i] / st[i] * 100 if st[i] else None for i in range(n)]
    mdi = [sm[i] / st[i] * 100 if st[i] else None for i in range(n)]
    dx = [abs(p - m) / (p + m) * 100 if p is not None and m is not None and p + m > 0 else 0.0 for p, m in zip(pdi, mdi)]
    fst = next((i for i, x in enumerate(pdi) if x is not None), n)
    I["pdi"], I["mdi"], I["adx"] = pdi, mdi, [None] * fst + _rma(dx[fst:], 14)
    g = [max(c[q] - c[q - 1], 0) for q in range(1, n)]
    ls = [max(c[q - 1] - c[q], 0) for q in range(1, n)]
    ag, al = [None] + _rma(g, 14), [None] + _rma(ls, 14)
    I["rsi"] = [None if a is None or b is None else 100.0 if b == 0 else 100 - 100 / (1 + a / b) for a, b in zip(ag, al)]
    mid, bw, upb = I["ma20"], [], []
    for i in range(n):
        if mid[i] is None or mid[i] <= 0:
            bw.append(None)
            upb.append(None)
            continue
        win = c[i - 19:i + 1]
        sd = (sum((x - mid[i]) ** 2 for x in win) / 20) ** 0.5
        upb.append(mid[i] + 2 * sd)
        bw.append(4 * sd / mid[i])
    I["up"], I["bw"] = upb, bw
    return I


def burst_check(I, t):
    """第 t 天收盤後，各條件是否成立。回傳 (dict 條件→True/False/None, 數值)。"""
    c, ma5, ma10, ma20 = I["c"], I["ma5"], I["ma10"], I["ma20"]
    if t < 130 or None in (ma20[t - 20], I["adx"][t - 3], I["osc"][t - 3], I["bw"][t - 120]):
        return None, None

    def aligned(j):
        return c[j] > ma5[j] > ma10[j] > ma20[j]
    ok = {}
    ok["ma"] = aligned(t) and ma20[t] > ma20[t - 1]
    # 近 20 日曾回到 20 日線附近，多頭排列是近 10 天內才形成（剛發動，不是漲一大段的末端）
    touched = any(I["c"][j] <= ma20[j] * 1.02 for j in range(t - 19, t + 1))
    fresh = any(not (ma5[j] > ma10[j] > ma20[j]) for j in range(t - 10, t))
    ok["seq"] = touched and fresh
    # 布林：近 20 日頻寬曾縮到近 120 日最窄的 20%，今天收盤貼近上軌而且開口放大
    hist = sorted(x for x in I["bw"][t - 119:t + 1] if x is not None)
    p20 = hist[int(len(hist) * 0.2)] if hist else None
    squeeze = p20 is not None and min(x for x in I["bw"][t - 20:t] if x is not None) <= p20
    ok["boll"] = squeeze and c[t] >= I["up"][t] * 0.985 and I["bw"][t] > I["bw"][t - 1]
    wr = I["wr"]
    ok["wr"] = wr[t] > -50 and wr[t] >= wr[t - 3]
    ok["rsi"] = 50 < I["rsi"][t] <= 85
    osc = I["osc"]
    ok["macd"] = osc[t] > 0 and osc[t] > osc[t - 1]
    ok["dmi"] = I["pdi"][t] > I["mdi"][t] and I["adx"][t] > I["adx"][t - 1]
    v5, v20, v = I["vma5"], I["vma20"], I["v"]
    vr = v5[t] / v20[t] if v20[t] else 0
    ok["vol"] = 1.1 <= vr <= 3 and v5[t] > v5[t - 1] > v5[t - 2] and v[t] <= 5 * v20[t]
    vals = {"rsi": round(I["rsi"][t], 1), "wr": round(wr[t], 1), "adx": round(I["adx"][t], 1),
            "vr": round(vr, 2), "bw": round(I["bw"][t] * 100, 1)}
    return ok, vals


def burst_liquid(I, t, code):
    return STOCK_RE.match(code) and I["c"][t] >= 10 and (I["vma20"][t] or 0) >= 300


def build_burst(stocks, dates):
    """掃描今天符合的股票，並在現有日線（約 2 年）上回測。"""
    ind, pos = {}, {}
    for code, s in stocks.items():
        k = s["k"]
        if len(k) < 140:
            continue
        I = burst_indicators(k)
        ind[code] = I
        pos[code] = {b[0]: j for j, b in enumerate(k)}
        ok, vals = burst_check(I, len(k) - 1)
        if ok is not None:
            s["bx"] = {"d": k[-1][0], "ok": [ok[x] for x, _ in BURST_NAMES], "v": vals,
                       "liq": bool(burst_liquid(I, len(k) - 1, code))}
    last = dates[-1] if dates else None

    def sig(code, d):
        j = pos[code].get(d)
        if j is None:
            return None, None, None
        I = ind[code]
        ok, vals = burst_check(I, j)
        return ok, vals, j

    # ---- 今天的名單 ----
    today, near, funnel = [], [], [0] * len(BURST_NAMES)
    for code, I in ind.items():
        ok, vals, j = sig(code, last)
        if ok is None or not burst_liquid(I, j, code):
            continue
        flags = [ok[x] for x, _ in BURST_NAMES]
        for q in range(len(flags)):
            if all(flags[:q + 1]):
                funnel[q] += 1
        row = {"c": code, "n": stocks[code]["name"], "mk": stocks[code].get("mk", "上市"), "p": I["c"][j],
               "chg": round(I["c"][j] / I["c"][j - 1] - 1, 4), **vals}
        miss = [name for (x, name), f in zip(BURST_NAMES, flags) if not f]
        if not miss:
            today.append(row)
        elif len(miss) == 1:
            row["miss"] = miss[0]
            near.append(row)
    today.sort(key=lambda r: -r["vr"])
    near.sort(key=lambda r: -r["vr"])
    n_univ = sum(1 for code, I in ind.items() if pos[code].get(last) is not None and burst_liquid(I, pos[code][last], code))

    # ---- 回測：收盤出訊號，隔天開盤買；出場訊號隔天開盤賣 ----
    start_i = 130
    cash, hold, trades, eq = 1.0, {}, [], []
    bench = ind.get("0050")
    b0 = None
    pending_buy, pending_sell = [], []
    for di in range(start_i, len(dates)):
        d = dates[di]
        # 1) 開盤執行昨天的訊號
        for code, why in pending_sell:
            h = hold.get(code)
            j = pos[code].get(d)
            if not h or j is None:
                continue
            px = ind[code]["o"][j] or ind[code]["c"][j]
            cash += h["sh"] * px * (1 - FEE_SELL)
            trades.append([code, stocks[code]["name"], h["d"], round(h["px"], 2), d, round(px, 2), round(px * (1 - FEE_SELL) / (h["px"] * (1 + FEE_BUY)) - 1, 4), why])
            del hold[code]
        pending_sell = []
        equity_open = cash + sum(h["sh"] * ind[c_]["c"][pos[c_][h["last"]]] for c_, h in hold.items())
        for code in pending_buy:
            if len(hold) >= BURST_MAX or code in hold:
                continue
            j = pos[code].get(d)
            if j is None:
                continue
            I = ind[code]
            px = I["o"][j] or I["c"][j]
            if px >= I["c"][j - 1] * 1.095:   # 開盤漲停買不到
                continue
            amt = min(cash, equity_open / BURST_MAX)
            if amt <= equity_open * 0.02:
                continue
            cash -= amt
            hold[code] = {"sh": amt / (px * (1 + FEE_BUY)), "px": px, "d": d, "last": d}
        pending_buy = []
        # 2) 收盤檢查出場、找新訊號
        for code, h in hold.items():
            j = pos[code].get(d)
            if j is None:
                continue
            h["last"] = d
            I = ind[code]
            why = None
            if I["c"][j] <= h["px"] * (1 - BURST_STOP):
                why = "停損 −8%"
            elif I["wr"][j] < -50 and I["wr"][j] < I["wr"][j - 1]:
                why = "威廉跌破 −50 轉弱"
            elif I["c"][j] < I["ma20"][j]:
                why = "跌破 20 日線"
            if why:
                pending_sell.append((code, why))
        if len(hold) - len(pending_sell) < BURST_MAX:
            cand = []
            for code, I in ind.items():
                if code in hold:
                    continue
                j = pos[code].get(d)
                if j is None or j < 130 or not burst_liquid(I, j, code):
                    continue
                ok, vals = burst_check(I, j)
                if ok and all(ok.values()):
                    cand.append((-vals["vr"], code))
            pending_buy = [c_ for _, c_ in sorted(cand)]
        val = cash + sum(h["sh"] * ind[c_]["c"][pos[c_][h["last"]]] for c_, h in hold.items())
        bj = pos["0050"].get(d) if bench else None
        if bj is not None:
            if b0 is None:
                b0 = bench["c"][bj]
            eq.append([d, round(val, 4), round(bench["c"][bj] / b0, 4), len(hold)])
    openpos = [[c_, stocks[c_]["name"], h["d"], round(h["px"], 2), round(ind[c_]["c"][pos[c_][h["last"]]] / h["px"] - 1, 4)] for c_, h in hold.items()]

    def mdd(xs):
        pk, m = xs[0], 0.0
        for x in xs:
            pk = max(pk, x)
            m = min(m, x / pk - 1)
        return round(m, 4)
    stats = {}
    if len(eq) > 20:
        yrs = len(eq) / 250
        sv, bv = [x[1] for x in eq], [x[2] for x in eq]
        wins = [t_ for t_ in trades if t_[6] > 0]
        held = [(dt.date.fromisoformat(t_[4]) - dt.date.fromisoformat(t_[2])).days for t_ in trades]
        # 逐月對戰
        mon = {}
        for d, s_, b_, _ in eq:
            mon[d[:7]] = (s_, b_)
        ms = sorted(mon)
        mw = mt = 0
        for a_, b_ in zip(ms, ms[1:]):
            rs = mon[b_][0] / mon[a_][0] - 1
            rb = mon[b_][1] / mon[a_][1] - 1
            if abs(rs - rb) < 1e-4:
                continue
            mt += 1
            mw += rs > rb
        stats = {"start": eq[0][0], "end": eq[-1][0], "days": len(eq),
                 "ret": round(sv[-1] - 1, 4), "bret": round(bv[-1] / bv[0] - 1, 4),
                 "cagr": round(sv[-1] ** (1 / yrs) - 1, 4), "bcagr": round((bv[-1] / bv[0]) ** (1 / yrs) - 1, 4),
                 "mdd": mdd(sv), "bmdd": mdd(bv), "n": len(trades),
                 "win": round(len(wins) / len(trades), 4) if trades else None,
                 "avg": round(sum(t_[6] for t_ in trades) / len(trades), 4) if trades else None,
                 "hold": round(sum(held) / len(held), 1) if held else None,
                 "inmkt": round(sum(1 for x in eq if x[3]) / len(eq), 4),
                 "mwin": mw, "mtot": mt}
    def thin(xs):
        step = max(1, len(xs) // 260)
        ys = xs[::step]
        if xs and ys[-1] is not xs[-1]:
            ys.append(xs[-1])
        return ys
    out = {"date": last, "univ": n_univ, "names": [nm for _, nm in BURST_NAMES], "funnel": funnel,
           "today": today[:30], "near": near[:30], "stats": stats,
           "eq": thin(eq),
           "trades": trades[-40:][::-1], "open": openpos,
           "rules": {"max": BURST_MAX, "stop": BURST_STOP}}
    with open(os.path.join(DATA, "burst.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"噴發策略：今天符合 {len(today)} 檔、差一項 {len(near)} 檔；回測 {len(trades)} 筆交易，"
          f"策略 {stats.get('ret', 0):+.1%}／0050 {stats.get('bret', 0):+.1%}，回撤 {stats.get('mdd', 0):.1%}", flush=True)


# ================= 美股融資餘額（FINRA）vs 大盤 =================
FINRA_XLSX = "https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx"
# 美股指數：Yahoo（主要）→ Stooq → FRED（只有近 10 年）→ 舊資料
US_IDX = {  # key: (Yahoo 代號, Stooq 代號, FRED 代號, 名稱)
    "spx": ("%5EGSPC", "%5Espx", "SP500", "S&P 500"),
    "dji": ("%5EDJI", "%5Edji", "DJIA", "道瓊"),
    "sox": ("%5ESOX", "%5Esox", None, "費半"),
}
FINRA_SEED_START = "1997-01"
FINRA_SEED = (  # FINRA 融資餘額（百萬美元），1997-01 起每月一筆，到 2026-10
    "103337,103886,104835,102842,111097,118843,121090,124404,131962,134491,132741,131560,132912,141328,14"
    "6536,146589,150293,154357,160980,155879,144541,138399,148697,148674,162322,162909,166212,184329,1899"
    "50,187695,189503,187616,189741,194259,218304,241967,260409,284206,299933,268716,256862,264471,263729"
    ",265166,270208,250965,237913,210385,208687,198887,174797,176096,183041,179585,173680,169316,157931,1"
    "52367,159440,160473,160906,154931,160089,159072,157802,153972,143905,139146,136107,138647,139472,139"
    "451,141391,140516,144267,143237,153725,168281,174427,167200,171194,175428,182587,181459,189429,19044"
    "8,191451,198778,193843,193993,187844,187828,193668,197999,211012,217573,220122,223155,226876,217447,"
    "219404,224153,233585,231400,244669,239868,242904,244098,255795,249609,259370,265164,255608,251495,25"
    "6016,249368,261769,267710,294899,303288,311506,321171,317737,342084,382312,408444,416403,362475,3591"
    "04,376979,379593,355292,365592,377088,349419,332303,341610,346892,343297,324814,345745,277568,227334"
    ",210185,205007,199655,203967,208010,214401,217140,228734,236251,254107,265404,250988,262399,266455,2"
    "63657,277798,295550,268566,263202,267468,268371,288540,303428,309340,313678,326868,348979,355413,360"
    "883,355736,345273,344572,308866,298277,317028,303930,301616,309844,323021,330815,335154,315147,32095"
    "2,313525,320395,339159,342325,351441,355009,388123,390351,403933,408677,401606,407681,412101,414442,"
    "432852,445022,456378,478502,487549,502093,487932,475195,475362,502270,498671,501000,503901,492888,49"
    "6341,495756,485872,504923,518055,549964,541671,547957,530744,515960,497279,513941,515410,503444,4872"
    "00,474156,483909,495178,489867,487636,513221,510157,540615,523760,539972,529372,553557,568637,577674"
    ",590797,582764,584258,594414,596567,606334,607838,627422,642798,665716,645064,645235,652303,668940,6"
    "46931,652790,652395,648126,607645,592593,554285,568433,581205,574013,588721,568751,596304,602139,564"
    "894,555910,554604,563482,579221,561812,545127,479291,524696,552543,584676,613830,645547,654324,65931"
    "3,722118,778037,798605,813680,822551,847186,861626,882103,844324,911545,903117,935862,918598,910021,"
    "829637,835255,799660,772940,752944,683445,696781,687787,664009,649618,643783,606659,641228,624379,64"
    "5429,631949,644170,681228,709834,689185,680846,635276,660887,700774,701975,742963,784136,775464,8094"
    "31,809322,810835,797162,813211,815369,890852,899168,937253,918144,880316,850558,920960,1007961,10225"
    "48,1059723,1126494,1183654,1214321,1225597,1279042,1253192,1220922,1304281,1415557,1502072,1417225,1"
    "453832,1480054,1448360,"
)
US_EPISODES = [  # 融資餘額短期暴增 65% 以上的 4 次（起點月份, 高點最晚月份, 名稱）
    ("1999-03", "2000-06", "網路泡沫"),
    ("2006-06", "2007-10", "金融海嘯"),
    ("2020-03", "2022-01", "疫後寬鬆"),
    ("2025-04", None, "AI 熱潮（本次）"),
]


def get_bytes(url, tries=3):
    for attempt in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36", "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9", "Referer": "https://www.finra.org/rules-guidance/key-topics/margin-accounts/margin-statistics"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read()
        except Exception as e:
            print(f"  第 {attempt + 1} 次失敗：{e}", flush=True)
            time.sleep(PAUSE * (attempt + 2))
    return None


def parse_xlsx_first_sheet(data):
    """不用套件讀 xlsx 第一張工作表 → [[儲存格...], ...]"""
    import io
    import zipfile
    import xml.etree.ElementTree as ET
    ns = {"a": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    z = zipfile.ZipFile(io.BytesIO(data))
    shared = []
    if "xl/sharedStrings.xml" in z.namelist():
        for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("a:si", ns):
            shared.append("".join(t.text or "" for t in si.iter("{%s}t" % ns["a"])))
    sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    rows = []
    for row in ET.fromstring(z.read(sheets[0])).iter("{%s}row" % ns["a"]):
        cells = {}
        for c in row.findall("a:c", ns):
            ref = re.match(r"([A-Z]+)", c.get("r", "A")).group(1)
            col_i = 0
            for ch in ref:
                col_i = col_i * 26 + ord(ch) - 64
            v = c.find("a:v", ns)
            if v is None:
                t = c.find("a:is", ns)
                val = "".join(x.text or "" for x in t.iter("{%s}t" % ns["a"])) if t is not None else None
            elif c.get("t") == "s":
                val = shared[int(v.text)]
            else:
                val = v.text
            cells[col_i - 1] = val
        if cells:
            rows.append([cells.get(i) for i in range(max(cells) + 1)])
    return rows


def ym_from_cell(x):
    if x is None:
        return None
    x = str(x).strip()
    if re.match(r"^\d{4,5}(\.\d+)?$", x):        # Excel 日期序號
        d = dt.date(1899, 12, 30) + dt.timedelta(days=int(float(x)))
        return f"{d.year:04d}-{d.month:02d}"
    m = re.match(r"^([A-Za-z]{3})[a-z]*[-\s']+(\d{2,4})$", x)
    if m:
        mon = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(m.group(1).lower()) + 1
        y = int(m.group(2))
        y = y + (2000 if y < 70 else 1900) if y < 100 else y
        return f"{y:04d}-{mon:02d}"
    m = re.match(r"^(\d{4})[-/](\d{1,2})", x)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}"
    return None


def finra_seed():
    y, mo = int(FINRA_SEED_START[:4]), int(FINRA_SEED_START[5:])
    out = {}
    for v in "".join(FINRA_SEED).strip(",").split(","):
        out[f"{y:04d}-{mo:02d}"] = float(v)
        mo += 1
        if mo > 12:
            y, mo = y + 1, 1
    return out


def fetch_finra():
    data = get_bytes(FINRA_XLSX, tries=1)
    return parse_finra_xlsx(data) if data and data[:2] == b"PK" else {}


def parse_finra_xlsx(data):
    out = {}
    for row in parse_xlsx_first_sheet(data):
        if len(row) < 2:
            continue
        ym, v = ym_from_cell(row[0]), num(row[1]) if row[1] is not None else None
        if ym and v and v > 1000:
            out[ym] = v
    return out


def fetch_us_index(key):
    ysym, ssym, fsym, name = US_IDX[key]
    out, src = {}, []
    for host in ("query1", "query2"):
        # 用日線取每月最後一個交易日的收盤（月線偶爾會缺月份或給到月中）
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}?interval=1d&period1=852076800&period2={int(time.time())}&includePrePost=false"
        j = get_json(url, tries=3)
        try:
            r = j["chart"]["result"][0]
            for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
                if c:
                    d = dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=-5)))
                    out[f"{d.year:04d}-{d.month:02d}"] = round(c, 2)   # 時間由舊到新，最後留下的就是月底
        except Exception:
            out = {}
        if len(out) > 200:
            src.append("Yahoo")
            break
        time.sleep(PAUSE)
    if len(out) < 200:
        raw = get_bytes(f"https://stooq.com/q/d/l/?s={ssym}&i=m", tries=2)
        if raw:
            for line in raw.decode("utf-8", "ignore").splitlines()[1:]:
                p_ = line.split(",")
                if len(p_) >= 5 and re.match(r"^\d{4}-\d{2}", p_[0]) and num(p_[4]):
                    out[p_[0][:7]] = num(p_[4])
            if len(out) > 200:
                src.append("Stooq")
    if fsym:   # FRED 只有近 10 年，補最近的月份
        raw = get_bytes(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={fsym}", tries=2)
        if raw:
            fr = {}
            for line in raw.decode("utf-8", "ignore").splitlines()[1:]:
                p_ = line.split(",")
                if len(p_) == 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", p_[0]) and num(p_[1]):
                    fr[p_[0][:7]] = num(p_[1])   # 同一個月取最後一天＝月收盤
            for k, v in fr.items():
                out.setdefault(k, v)
            if fr:
                src.append("FRED")
    if key == "spx" and len([k for k in out if k < "2015-01"]) < 100:   # 早年缺：用 GitHub 上的公開資料集（月平均價）補
        raw = get_bytes("https://raw.githubusercontent.com/datasets/s-and-p-500/main/data/data.csv", tries=2)
        if raw:
            n0 = len(out)
            for line in raw.decode("utf-8", "ignore").splitlines()[1:]:
                p_ = line.split(",")
                if len(p_) >= 2 and re.match(r"^\d{4}-\d{2}", p_[0]) and num(p_[1]) and p_[0][:7] >= "1996-01":
                    out.setdefault(p_[0][:7], num(p_[1]))
            if len(out) > n0:
                src.append("datasets/s-and-p-500")
    print(f"  {name}：{len(out)} 個月（{'、'.join(src) or '都抓不到'}）", flush=True)
    return out


def update_us_margin(closes):
    path = os.path.join(DATA, "usmargin.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
    today = dt.datetime.now(TPE).strftime("%Y-%m-%d")
    now = dt.datetime.now(TPE)
    have = {k: len(old.get(k) or []) for k in US_IDX}
    fresh_idx = old.get("idxv") != 2   # 指數改用日線取月底收盤：抓到新資料就不混舊資料
    if fresh_idx:
        old["checked"] = old["tried"] = None
        have = {k: 0 for k in US_IDX}
    if old.get("checked") == today and old.get("m") and all(v > 200 for v in have.values()):
        print("美股融資：今天已更新過", flush=True)
        return
    if old.get("checked") == today:
        print(f"美股融資：今天抓過但指數不齊（{have}），重抓", flush=True)
        old["tried"] = None
    if old.get("tried") and (now - dt.datetime.fromisoformat(old["tried"])).total_seconds() < 80 * 60:
        print("美股融資：上次指數沒抓齊，80 分鐘後再試", flush=True)
        return
    m = finra_seed()
    m.update({r[0]: r[1] for r in old.get("m", [])})
    local = os.path.join(DATA, "margin-statistics.xlsx")   # 也可以手動上傳 FINRA 的 Excel 到 data 資料夾
    if os.path.exists(local):
        with open(local, "rb") as fh:
            m.update(parse_finra_xlsx(fh.read()))
    got = fetch_finra()
    m.update(got)
    print(f"美股融資：FINRA 網站{'有抓到 ' + max(got) if got else '擋住了，用內建／上傳的資料'}", flush=True)
    us = {}
    for key in US_IDX:
        got_ = fetch_us_index(key)
        prev = {r[0]: r[1] for r in old.get(key, [])}
        if fresh_idx and len(got_) > 200:
            prev = {}
        prev.update(got_)
        us[key] = prev
        time.sleep(PAUSE)
    spx = us["spx"]
    complete = all(len(v) > 200 for v in us.values())
    tw = {}
    for d in sorted(closes or {}):
        tw[d[:7]] = closes[d]
    ms = sorted(m)
    idx = {k: i for i, k in enumerate(ms)}

    def add_months(ym, k):
        y, mo = int(ym[:4]), int(ym[5:]) + k
        y += (mo - 1) // 12
        mo = (mo - 1) % 12 + 1
        return f"{y:04d}-{mo:02d}"

    def max_dd(series, start, months=36):
        """從 start 前後 6 個月的最高點起算，之後 months 個月內的最大跌幅（月收盤）"""
        keys = [add_months(start, k) for k in range(-6, 7)]
        hi_k = max((k for k in keys if k in series), key=lambda k: series[k], default=None)
        if not hi_k:
            return None, None, None
        lo_k, lo_v = None, series[hi_k]
        for k in range(1, months + 1):
            kk = add_months(hi_k, k)
            if kk in series and series[kk] < lo_v:
                lo_k, lo_v = kk, series[kk]
        return (round(lo_v / series[hi_k] - 1, 4) if lo_k else 0.0), hi_k, lo_k

    eps = []
    for st, last, name in US_EPISODES:
        if st not in idx:
            continue
        end = last or ms[-1]
        win = [k for k in ms if st <= k <= end]
        pk = max(win, key=lambda k: m[k])
        tr = min((k for k in ms if st <= k <= pk), key=lambda k: m[k])
        cur = last is None
        e = {"name": name, "start": tr, "peak": pk, "low": m[tr], "high": m[pk], "rise": round(m[pk] / m[tr] - 1, 4),
             "months": idx[pk] - idx[tr], "cur": cur}
        for key, ser in (("spx", us["spx"]), ("dji", us["dji"]), ("sox", us["sox"]), ("tw", tw)):
            dd_, hk, lk = max_dd(ser, pk)
            e[key] = {"dd": dd_, "hi": hk, "lo": lk}
            path_ = []
            for k in range(-12, 37):
                kk = add_months(pk, k)
                if kk in ser and pk in ser:
                    path_.append([k, round(ser[kk] / ser[pk] * 100, 1)])
            e[key]["path"] = path_
        if cur:
            e["now"] = m[ms[-1]]
            e["since"] = idx[ms[-1]] - idx[pk]
            e["fromPeak"] = round(m[ms[-1]] / m[pk] - 1, 4)
        eps.append(e)
    # 最近 24 個月內，從低點到現在的最大漲幅（判斷是否「暴增」）
    last24 = ms[-25:]
    surge = round(m[ms[-1]] / min(m[k] for k in last24) - 1, 4)
    out = {"checked": today if complete else None, "tried": None if complete else now.isoformat(timespec="seconds"),
           "updated": now.strftime("%Y-%m-%d %H:%M"), "idxv": 2, "m": [[k, m[k]] for k in ms],
           "spx": [[k, spx[k]] for k in sorted(spx) if k >= "1997-01"],
           "dji": [[k, v] for k, v in sorted(us["dji"].items()) if k >= "1997-01"],
           "sox": [[k, v] for k, v in sorted(us["sox"].items()) if k >= "1997-01"],
           "tw": [[k, tw[k]] for k in sorted(tw)], "ep": eps, "surge": surge}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"美股融資：{len(ms)} 個月（最新 {ms[-1]} {m[ms[-1]]:,.0f} 百萬美元），S&P {len(us['spx'])}／道瓊 {len(us['dji'])}／費半 {len(us['sox'])} 個月" + ("" if complete else "，沒抓齊，稍後重試"), flush=True)


# ================= 本益比（大盤、櫃買、個股）＋ 便宜／合理／昂貴價 =================
PE_START = "2016-01"
PE_TWSE_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/BWIBBU_d?date={d}&selectType=ALL&response=json"
PE_TPEX_URLS = [
    TPEX + "/www/zh-tw/afterTrading/peQryDate?date={w}&id=&response=json",
    TPEX + "/web/stock/aftertrading/peratio_analysis/pera_result.php?l=zh-tw&d={r}&c=&o=json",
]
PE_TPEX_LEGACY = ["股票代號", "名稱", "本益比", "每股股利", "股利年度", "殖利率(%)", "股價淨值比"]
OTC_SHARES_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
PE_LOW, PE_MID, PE_HIGH = 0.2, 0.5, 0.8     # 便宜／合理／昂貴：歷史本益比的第 20／50／80 百分位


def parse_pe_twse(j):
    """證交所個股本益比 → {代號: [收盤或 None, 本益比]}（虧損公司本益比是空的，略過）"""
    out = {}
    for f, data in tables(j):
        f = [clean(x) for x in f]
        ic, ipe, ip = fidx(f, "代號"), fidx(f, "本益比"), fidx(f, "收盤")
        if ic < 0 or ipe < 0:
            continue
        for row in data:
            if len(row) <= max(ic, ipe):
                continue
            code, pe = clean(row[ic]), num(clean(row[ipe]))
            if CODE_RE.match(code) and pe and pe > 0:
                out[code] = [num(clean(row[ip])) if 0 <= ip < len(row) else None, pe]
        if out:
            break
    return out


def parse_pe_tpex(rows):
    out = {}
    for f, data in rows:
        ic, ipe = fidx(f, "代號"), fidx(f, "本益比")
        if ic < 0 or ipe < 0:
            continue
        for row in data:
            if len(row) <= max(ic, ipe):
                continue
            code, pe = clean(row[ic]), num(clean(row[ipe]))
            if CODE_RE.match(code) and pe and pe > 0:
                out[code] = [None, pe]
        if out:
            break
    return out


def fetch_pe_day(day):
    """抓某一天上市＋上櫃的本益比和收盤價；不是交易日回傳 None。"""
    j = get_json(PE_TWSE_URL.format(d=day.strftime("%Y%m%d")))
    time.sleep(PAUSE)
    if not j or j.get("stat") not in (None, "OK"):
        return None
    t = parse_pe_twse(j)
    if not t:
        return None
    if any(v[0] is None for v in t.values()):   # 舊年份沒有收盤價欄位：另外抓收盤
        pj = get_json(PRICE_URL.format(d=day.strftime("%Y%m%d")))
        time.sleep(PAUSE)
        px = parse_prices(pj) if pj else {}
        for c, v in t.items():
            if v[0] is None and c in px:
                v[0] = px[c][0]
    o = {}
    if otc_ok():
        o = get_tpex("pe", PE_TPEX_URLS, PE_TPEX_LEGACY, parse_pe_tpex, w=day.strftime("%Y/%m/%d"), r=roc(day)) or {}
        if o:
            q = get_tpex("quote", TPEX_QUOTE_URLS, QUOTE_LEGACY, parse_tpex_quotes, w=day.strftime("%Y/%m/%d"), r=roc(day)) or {}
            for c, v in o.items():
                if c in q:
                    v[0] = q[c][0]
    t = {c: [v[0], v[1]] for c, v in t.items() if v[0]}
    o = {c: [v[0], v[1]] for c, v in o.items() if v[0]}
    return {"d": day.isoformat(), "t": t, "o": o}


def otc_shares():
    path = os.path.join(DATA, "shares_otc.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
        if old.get("date", "") >= (dt.datetime.now(TPE).date() - dt.timedelta(days=7)).isoformat() and old.get("shares"):
            return old["shares"]
    j = get_json(OTC_SHARES_URL)
    shares = {}
    if isinstance(j, list):
        for row in j:
            code = clean(str(row.get("SecuritiesCompanyCode") or row.get("公司代號") or ""))
            key = next((k for k in row if "已發行普通股數" in k or "IssueShares" in k), None)
            n = num(str(row.get(key, ""))) if key else None
            if not n:   # 沒有股數欄位就用實收資本額 ÷ 10
                kc = next((k for k in row if "實收資本額" in k or "Paidin" in k or "PaidIn" in k), None)
                cap = num(str(row.get(kc, ""))) if kc else None
                n = cap / 10 if cap else None
            if code and n:
                shares[code] = n
    if not shares:
        return old.get("shares", {})
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"date": dt.datetime.now(TPE).date().isoformat(), "shares": shares}, fh, separators=(",", ":"))
    print(f"上櫃已發行股數：{len(shares)} 家", flush=True)
    return shares


def market_pe(snap, shares):
    """整體本益比＝總市值 ÷ 總獲利（只算有獲利的普通股，和證交所做法相同）；沒有股數就用中位數。"""
    cap = earn = 0.0
    pes = []
    for c, (px, pe) in snap.items():
        if not STOCK_RE.match(c) or not px or not pe or pe <= 0 or pe > 500:
            continue
        pes.append(pe)
        sh = shares.get(c)
        if sh:
            cap += sh * px
            earn += sh * px / pe
    if earn > 0 and cap > 0:
        return round(cap / earn, 2)
    if pes:
        pes.sort()
        return round(pes[len(pes) // 2], 2)
    return None


def pct_of(xs, q):
    xs = sorted(x for x in xs if x)
    if not xs:
        return None
    k = (len(xs) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return round(xs[lo] + (xs[hi] - xs[lo]) * (k - lo), 2)


def update_pe(closes, today):
    path = os.path.join(DATA, "pe_raw.json")
    raw = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    ends = {}
    for d in closes:
        if d[:7] >= PE_START:
            ends[d[:7]] = max(ends.get(d[:7], d), d)
    this_m = today.strftime("%Y-%m")
    todo = [ym for ym in sorted(ends) if ym < this_m and (ym not in raw or raw[ym].get("d") != ends[ym] or (otc_ok() and not raw[ym].get("o")))]
    print(f"本益比：要補 {len(todo)} 個月", flush=True)
    for n_, ym in enumerate(todo):
        snap = fetch_pe_day(dt.date.fromisoformat(ends[ym]))
        if snap:
            raw[ym] = snap
        if n_ % 12 == 11:   # 中途存檔，避免逾時白抓
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(raw, fh, ensure_ascii=False, separators=(",", ":"))
    last = max(closes) if closes else None
    if last and (raw.get("cur", {}).get("d") != last):
        snap = fetch_pe_day(dt.date.fromisoformat(last))
        if snap:
            raw["cur"] = snap
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(raw, fh, ensure_ascii=False, separators=(",", ":"))
    # 大盤／櫃買整體本益比
    sh_t, sh_o = update_shares(), otc_shares()
    months = sorted(k for k in raw if k != "cur")
    series_t, series_o = [], []
    for ym in months + (["cur"] if "cur" in raw and raw["cur"]["d"][:7] >= (months[-1] if months else "") else []):
        r = raw[ym]
        key = r["d"][:7] if ym == "cur" else ym
        if ym == "cur" and key in raw and raw[key]["d"] == r["d"]:
            continue
        pt, po = market_pe(r.get("t", {}), sh_t), market_pe(r.get("o", {}), sh_o)
        ix = closes.get(r["d"])
        if pt:
            series_t.append([r["d"], pt, ix])
        if po:
            series_o.append([r["d"], po])

    def bands(series, years=10):
        if not series:
            return None
        cut = (dt.date.fromisoformat(series[-1][0]) - dt.timedelta(days=365 * years)).isoformat()
        xs = [x[1] for x in series if x[0] >= cut]
        return {"low": pct_of(xs, PE_LOW), "mid": pct_of(xs, PE_MID), "high": pct_of(xs, PE_HIGH), "min": min(xs), "max": max(xs), "n": len(xs), "from": cut}
    out = {"updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"), "q": [PE_LOW, PE_MID, PE_HIGH],
           "twse": series_t, "otc": series_o, "bt": bands(series_t), "bo": bands(series_o),
           "otc_weight": "cap" if sh_o else "median"}
    with open(os.path.join(DATA, "pe_market.json"), "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"本益比：{len(months)} 個月；大盤 {series_t[-1][1] if series_t else '—'}、櫃買 {series_o[-1][1] if series_o else '—'}", flush=True)


def pe_for_stocks(stocks):
    """把每檔的月底本益比放進個股檔：s['pe'] = [[日期, 收盤, 本益比], ...]，加上便宜／合理／昂貴本益比。"""
    path = os.path.join(DATA, "pe_raw.json")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    keys = sorted(k for k in raw if k != "cur")
    snaps = [raw[k] for k in keys]
    if "cur" in raw and (not keys or raw["cur"]["d"] > raw[keys[-1]]["d"]):
        snaps.append(raw["cur"])
    for code, s in stocks.items():
        mk = "o" if s.get("mk") == "上櫃" else "t"
        ser = []
        for r in snaps:
            v = (r.get(mk) or {}).get(code) or (r.get("t" if mk == "o" else "o") or {}).get(code)
            if v and v[0] and v[1]:
                ser.append([r["d"], v[0], v[1]])
        if len(ser) < 6:
            continue
        cut = (dt.date.fromisoformat(ser[-1][0]) - dt.timedelta(days=365 * 5)).isoformat()
        xs = [x[2] for x in ser if x[0] >= cut and x[2] < 300]
        if len(xs) < 6:
            continue
        s["pe"] = {"s": ser, "low": pct_of(xs, PE_LOW), "mid": pct_of(xs, PE_MID), "high": pct_of(xs, PE_HIGH), "n": len(xs), "from": cut}

# ================= 估值與恐慌：美股本益比、比特幣、VIX =================
VAL_SYMS = {  # key: (Yahoo 代號, 名稱)
    "spx": ("%5EGSPC", "標普 500"), "ixic": ("%5EIXIC", "那斯達克"), "dji": ("%5EDJI", "道瓊"),
    "sox": ("%5ESOX", "費半"), "btc": ("BTC-USD", "比特幣"), "vix": ("%5EVIX", "VIX"),
}


def yahoo_daily(ysym, start=631152000):
    """Yahoo 日線 → [(日期, 收盤)]（1990 年起）"""
    for host in ("query1", "query2"):
        url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{ysym}?interval=1d&period1={start}&period2={int(time.time())}&includePrePost=false"
        j = get_json(url, tries=3)
        try:
            r = j["chart"]["result"][0]
            out = []
            for t, c in zip(r["timestamp"], r["indicators"]["quote"][0]["close"]):
                if c:
                    d = dt.datetime.fromtimestamp(t, dt.timezone(dt.timedelta(hours=-5))).date().isoformat()
                    out.append((d, round(c, 4)))
            if len(out) > 300:
                return out
        except Exception:
            pass
        time.sleep(PAUSE)
    return []


def parse_multpl(html):
    """multpl.com 月表格 → {YYYY-MM: 數值}"""
    out = {}
    mon = {m: i + 1 for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}
    for m in re.finditer(r"<td[^>]*>\s*([A-Z][a-z]{2})\s+\d{1,2},\s+(\d{4})\s*</td>\s*<td[^>]*>(.*?)</td>", html, re.S):
        v = re.sub(r"<[^>]+>|&[#\w]+;", " ", m.group(3))
        n_ = re.search(r"-?\d+(\.\d+)?", v)
        if m.group(1) in mon and n_:
            out[f"{m.group(2)}-{mon[m.group(1)]:02d}"] = float(n_.group(0))
    return out


def spx_pe_history():
    """標普 500 本益比（月）：multpl.com，抓不到就用 GitHub 上的 Shiller 資料（股價 ÷ 盈餘）。"""
    src, out = [], {}
    raw = get_bytes("https://www.multpl.com/s-p-500-pe-ratio/table/by-month", tries=2)
    if raw:
        out = parse_multpl(raw.decode("utf-8", "ignore"))
        if len(out) > 100:
            src.append("multpl")
    if len(out) < 100:
        raw = get_bytes("https://raw.githubusercontent.com/datasets/s-and-p-500/main/data/data.csv", tries=2)
        if raw:
            lines = raw.decode("utf-8", "ignore").splitlines()
            h = [x.strip() for x in lines[0].split(",")]
            ip, ie = (h.index("SP500") if "SP500" in h else 1), (h.index("Earnings") if "Earnings" in h else 3)
            for line in lines[1:]:
                p_ = line.split(",")
                if len(p_) > max(ip, ie) and num(p_[ip]) and num(p_[ie]):
                    out[p_[0][:7]] = round(num(p_[ip]) / num(p_[ie]), 2)
            if out:
                src.append("Shiller")
    return {k: v for k, v in out.items() if k >= "1990-01"}, src


def cape_history():
    """標普 500 席勒本益比 CAPE（月，1881 年起）：multpl.com，抓不到就用 GitHub 上 Shiller 資料的 PE10 欄位。"""
    out, src = {}, ""
    raw = get_bytes("https://www.multpl.com/shiller-pe/table/by-month", tries=2)
    if raw:
        out = parse_multpl(raw.decode("utf-8", "ignore"))
        src = "multpl" if len(out) > 500 else ""
    if len(out) < 500:
        raw = get_bytes("https://raw.githubusercontent.com/datasets/s-and-p-500/main/data/data.csv", tries=2)
        if raw:
            lines = raw.decode("utf-8", "ignore").splitlines()
            h = [x.strip() for x in lines[0].split(",")]
            if "PE10" in h:
                i = h.index("PE10")
                for line in lines[1:]:
                    p_ = line.split(",")
                    if len(p_) > i and num(p_[i]):
                        out[p_[0][:7]] = round(num(p_[i]), 2)
                src = "Shiller" if out else ""
    return {k: v for k, v in out.items() if k >= "1881-01" and 3 < v < 80}, src


def update_valuation():
    path = os.path.join(DATA, "valuation.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
    today = dt.datetime.now(TPE).date().isoformat()
    if old.get("checked") == today and all(old.get("px", {}).get(k) for k in VAL_SYMS if k != "vix") and old.get("vix") and old.get("cape") and old.get("px", {}).get("twoii"):
        print("估值資料：今天已更新過", flush=True)
        return
    px, log = dict(old.get("px", {})), []
    vix, mayer = old.get("vix", []), old.get("btc_mayer", [])
    for key, (ysym, name) in VAL_SYMS.items():
        rows = yahoo_daily(ysym, 1262304000 if key == "btc" else 631152000)
        time.sleep(PAUSE)
        if not rows:
            log.append(f"{name} 抓不到")
            continue
        if key == "vix":
            mon = {}
            for d, c in rows:
                mon.setdefault(d[:7], []).append(c)
            vix = [[k, round(sum(v) / len(v), 2), round(max(v), 2), round(v[-1], 2)] for k, v in sorted(mon.items())]
            vix.append(["now", rows[-1][0], rows[-1][1]])
        else:
            mon = {}
            for d, c in rows:
                mon[d[:7]] = c
            px[key] = [[k, round(v, 2)] for k, v in sorted(mon.items())]
            if key == "btc":   # Mayer 倍數：價格 ÷ 200 日均線（比特幣沒有獲利，用這個當估值）
                closes = [c for _, c in rows]
                mm, s = {}, sum(closes[:200])
                for i in range(200, len(rows)):
                    s += closes[i] - closes[i - 200]
                    mm[rows[i][0][:7]] = round(closes[i] / (s / 200), 3)
                mayer = [[k, v] for k, v in sorted(mm.items())]
        log.append(f"{name} {len(rows)} 天")
    rows = yahoo_daily("%5ETWOII", 946684800)   # 櫃買指數（算上櫃席勒本益比用）
    if rows:
        mon = {}
        for d, c in rows:
            mon[d[:7]] = c
        px["twoii"] = [[k, round(v, 2)] for k, v in sorted(mon.items())]
        log.append(f"櫃買指數 {len(rows)} 天")
    else:
        log.append("櫃買指數 抓不到")
    pe, src = spx_pe_history()
    spx_pe = [[k, v] for k, v in sorted(pe.items())] if pe else old.get("spx_pe", [])
    log.append(f"標普本益比 {len(spx_pe)} 個月（{'、'.join(src) or '沿用舊資料'}）")
    cp, csrc = cape_history()
    cape = [[k, v] for k, v in sorted(cp.items())] if len(cp) > 500 else old.get("cape", [])
    log.append(f"席勒本益比 {len(cape)} 個月（{csrc or '沿用舊資料'}）")
    complete = all(px.get(k) for k in VAL_SYMS if k != "vix") and vix and spx_pe
    out = {"checked": today if complete else None, "updated": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"),
           "vix": vix, "px": px, "spx_pe": spx_pe, "cape": cape, "btc_mayer": mayer}
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print("估值資料：" + "；".join(log), flush=True)

# ================= 行事曆相關新聞（Google 新聞 RSS，自動追蹤沒有固定日期的事件） =================
NEWS_TOPICS = {
    "nv": ("輝達／黃仁勳", "黃仁勳 OR 輝達 OR Nvidia when:14d"),
    "qs": ("量子／資安", "(量子 比特幣) OR (後量子 密碼) OR (加密貨幣 駭客) OR (私鑰 被盜) OR (交易所 遭駭) when:14d"),
    "ai": ("AI 公司", "(Anthropic OR OpenAI) (量子 OR 加密 OR 論文 OR 融資 OR 政治獻金 OR 遊說 OR IPO OR 上市) when:14d"),
    "rt": ("利率會議", "(聯準會 OR FOMC OR 央行理監事會 OR 日銀 OR 歐洲央行) (升息 OR 降息 OR 利率決議 OR 按兵不動 OR 點陣圖) when:14d"),
}


def update_rates():
    """美國聯準會政策利率區間（FRED：DFEDTARL 下限、DFEDTARU 上限），App 用來自動判斷 FOMC 結果。"""
    path = os.path.join(DATA, "rates.json")
    ser = {}
    for sid in ("DFEDTARL", "DFEDTARU"):
        raw = get_bytes(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd=2024-01-01", tries=2)
        d = {}
        for line in (raw.decode("utf-8", "ignore").splitlines()[1:] if raw else []):
            p_ = line.split(",")
            if len(p_) == 2 and re.match(r"^\d{4}-\d{2}-\d{2}$", p_[0]) and num(p_[1]) is not None:
                d[p_[0]] = num(p_[1])
        ser[sid] = d
    lo, hi = ser["DFEDTARL"], ser["DFEDTARU"]
    days = sorted(set(lo) & set(hi))
    if len(days) < 100:
        print("聯準會利率：抓不到（保留舊資料）", flush=True)
        return
    fed, last = [], None
    for d in days:   # 只留變動的日子和最後一天，檔案很小
        v = (lo[d], hi[d])
        if v != last:
            fed.append([d, v[0], v[1]])
            last = v
    if fed[-1][0] != days[-1]:
        fed.append([days[-1], lo[days[-1]], hi[days[-1]]])
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": dt.datetime.now(TPE).strftime("%Y-%m-%d %H:%M"), "fed": fed}, fh, separators=(",", ":"))
    print(f"聯準會利率：目前 {fed[-1][1]:.2f}%–{fed[-1][2]:.2f}%（{fed[-1][0]}）", flush=True)


def update_news():
    import xml.etree.ElementTree as ET
    import urllib.parse
    path = os.path.join(DATA, "news.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
    now = dt.datetime.now(TPE)
    if old.get("at") and (now - dt.datetime.fromisoformat(old["at"])).total_seconds() < 50 * 60:
        return
    out, log = {}, []
    for key, (name, q) in NEWS_TOPICS.items():
        url = "https://news.google.com/rss/search?q=" + urllib.parse.quote(q) + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
        raw = get_bytes(url, tries=2)
        items, seen = [], set()
        try:
            root = ET.fromstring(raw) if raw else None
            for it in (root.iter("item") if root is not None else []):
                title = (it.findtext("title") or "").strip()
                src = (it.findtext("source") or "").strip()
                if src and title.endswith(" - " + src):
                    title = title[: -len(src) - 3]
                k_ = re.sub(r"\W", "", title)[:30]
                if not title or k_ in seen:
                    continue
                seen.add(k_)
                try:
                    pd_ = email.utils.parsedate_to_datetime(it.findtext("pubDate")).astimezone(TPE)
                except Exception:
                    continue
                items.append([pd_.strftime("%Y-%m-%d %H:%M"), title, src, it.findtext("link") or ""])
        except Exception as e:
            log.append(f"{name} 解析失敗：{e}")
        items.sort(reverse=True)
        out[key] = items[:25] if items else old.get("t", {}).get(key, [])
        log.append(f"{name} {len(items)} 則")
        time.sleep(1)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": now.isoformat(timespec="seconds"), "names": {k: v[0] for k, v in NEWS_TOPICS.items()}, "t": out}, fh, ensure_ascii=False, separators=(",", ":"))
    print("相關新聞：" + "；".join(log), flush=True)


# ---------- Polymarket 預測市場（和股市波動相關的題目） ----------
PM_GAMMA = "https://gamma-api.polymarket.com"
PM_PINNED = ["ai-bubble-burst-by", "nvidias-market-cap-end-of-2026", "largest-company-end-of-december-2026",
             "us-recession-by-end-of-2026", "spx-close-dec-2026"]
PM_QUERIES = ["AI bubble", "Nvidia", "largest company", "market cap", "S&P 500", "Nasdaq", "stock market",
              "Fed decision", "Fed rate", "rate hike", "inflation", "CPI", "recession", "unemployment",
              "tariffs", "Taiwan", "China invade", "TSMC", "semiconductor", "OpenAI", "Anthropic",
              "Apple", "Microsoft", "Tesla", "Bitcoin", "Ethereum", "Jensen Huang", "Warsh", "gold price", "oil price"]
PM_CATS = [  # (代號, 中文, 題目關鍵字)
    ("ai", "AI 泡沫", r"\bAI\b|bubble|OpenAI|Anthropic|AGI|xAI|Gemini|ChatGPT"),
    ("nv", "輝達／科技股", r"Nvidia|NVDA|Jensen|largest company|market cap|Apple|Microsoft|Alphabet|Google|Amazon|Meta\b|Tesla|TSMC|Broadcom|semiconductor|chip|IPO"),
    ("fed", "聯準會／利率", r"\bFed\b|FOMC|interest rate|rate (?:cut|hike)|Warsh|Powell|inflation|CPI|PCE|bps|Treasury|yield"),
    ("idx", "美股指數", r"S&P|SPX|SPY|Nasdaq|NDX|QQQ|Dow\b|Russell|VIX|stock market"),
    ("eco", "經濟／關稅", r"recession|GDP|unemployment|jobs|payroll|tariff|trade deal|shutdown|debt ceiling|gold|oil|crude"),
    ("geo", "地緣政治", r"Taiwan|China|Xi\b|invade|blockade|war\b|Iran|Russia|Ukraine|Israel|North Korea|sanction"),
    ("cx", "加密貨幣", r"Bitcoin|BTC|Ethereum|ETH\b|crypto|Solana|stablecoin|MicroStrategy|Strategy\b"),
]
PM_SKIP = r"NFL|NBA|NHL|MLB|UFC|FIFA|Premier League|Champions League|Super Bowl|Oscar|Grammy|Eurovision|election|primary|nominee|mayor|governor|tweets?\b|# of|up or down|price on|above .* on (?:January|February|March|April|May|June|July|August|September|October|November|December) \d|(?:today|this week|tomorrow)\?"
PM_COND = [("NVDA", "輝達", 50), ("SOXX", "半導體 ETF（SOXX）", 40), ("AVGO", "博通", 50), ("TSM", "台積電 ADR", 50),
           ("ASML", "ASML", 50), ("ANET", "Arista", 50), ("MU", "美光", 50)]


def _pm_list(x):
    if isinstance(x, list):
        return x
    try:
        return json.loads(x or "[]")
    except Exception:
        return []


def _pm_history(token, interval="max", step=86400):
    """一個選項（Yes）的歷史價格 → [[秒, 機率%]]，每天一點"""
    for url in (f"https://clob.polymarket.com/prices-history?market={token}&interval={interval}&fidelity={step // 60}",
                f"https://data-api.polymarket.com/v2/prices-history?token_id={token}&interval={interval}&bucket_seconds={step}"):
        j = get_json(url, tries=2)
        try:
            rows = j.get("history") if isinstance(j, dict) and "history" in j else (j or {}).get("data")
            out = []
            for r in rows or []:
                t, p_ = (r.get("t"), r.get("p")) if "t" in r else (r.get("timestamp"), r.get("price"))
                if t is not None and p_ is not None:
                    out.append([int(t), round(float(p_) * 100, 2)])
            if len(out) >= 3:
                return out
        except Exception:
            pass
    return []


def _pm_translate(texts, cache):
    """英文題目 → 繁體中文（Google 翻譯公開介面，翻過的存起來不重翻；失敗就保留英文）"""
    import urllib.parse
    n = 0
    for t in texts:
        if not t or t in cache or n >= 80 or not re.search(r"[A-Za-z]{3}", t):
            continue
        url = "https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=zh-TW&dt=t&q=" + urllib.parse.quote(t)
        j = get_json(url, tries=1)
        try:
            zh = "".join(seg[0] for seg in j[0] if seg and seg[0]).strip()
            if zh:
                cache[t] = zh
        except Exception:
            pass
        n += 1
        time.sleep(0.3)
    return cache


PM_FIX = [  # 翻譯常見錯誤修正
    ("英偉達", "輝達"), ("輝達的", "輝達"), ("美聯儲", "聯準會"), ("美聯準會", "聯準會"), ("聯邦儲備", "聯準會"),
    ("標準普爾 500 指數", "標普 500"), ("標普 500 指數", "標普 500"), ("標準普爾500指數", "標普500"), ("台灣積體電路", "台積電"),
    ("  ", " "),
]


def _pm_zh(t, cache):
    z = cache.get(t, "")
    for a, b in PM_FIX:
        z = z.replace(a, b)
    return z.strip()


def update_polymarket():
    import urllib.parse
    path = os.path.join(DATA, "polymarket.json")
    trp = os.path.join(DATA, "pm_tr.json")
    hp = os.path.join(DATA, "pm_hist.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
    now = dt.datetime.now(TPE)
    if old.get("at") and (now - dt.datetime.fromisoformat(old["at"])).total_seconds() < 25 * 60:
        return
    tr = {}
    if os.path.exists(trp):
        with open(trp, encoding="utf-8") as fh:
            tr = json.load(fh)
    hist = {}
    if os.path.exists(hp):
        with open(hp, encoding="utf-8") as fh:
            hist = json.load(fh)
    events, log = {}, []

    def add(ev, pinned=False):
        if not isinstance(ev, dict) or ev.get("closed") or ev.get("archived"):
            return
        if not pinned and ev.get("active") is False:
            return
        events.setdefault(str(ev.get("id")), (ev, pinned))

    for slug in PM_PINNED:
        j = get_json(f"{PM_GAMMA}/events?slug={slug}", tries=2)
        for ev in (j if isinstance(j, list) else []):
            add(ev, True)
    for q in PM_QUERIES:
        j = get_json(f"{PM_GAMMA}/public-search?q={urllib.parse.quote(q)}&limit_per_type=20&events_status=active&search_profiles=false&search_tags=false", tries=2)
        for ev in ((j or {}).get("events") or []):
            add(ev)
        time.sleep(0.4)
    today = now.date().isoformat()
    out = []
    for eid, (ev, pinned) in events.items():
        title = (ev.get("title") or "").strip()
        if not title or (not pinned and re.search(PM_SKIP, title, re.I)):
            continue
        cat = next((k for k, _, rx in PM_CATS if re.search(rx, title, re.I)), None)
        if not cat:
            continue
        end = (ev.get("endDate") or "")[:10]
        if end and end < today and not pinned:
            continue
        vol = float(ev.get("volume") or 0)
        if vol < 50000 and not pinned:
            continue
        mks = []
        for m in ev.get("markets") or []:
            if m.get("closed") or m.get("active") is False:
                continue
            outs, prices = _pm_list(m.get("outcomes")), _pm_list(m.get("outcomePrices"))
            if not prices:
                continue
            try:
                yes = float(prices[0]) * 100
            except Exception:
                continue
            label = (m.get("groupItemTitle") or "").strip() or (m.get("question") or "").strip()
            if outs and outs[0] not in ("Yes", "是") and len(outs) == 2 and not m.get("groupItemTitle"):
                label = f"{outs[0]}（對 {outs[1]}）"
            try:
                d1 = float(m.get("oneDayPriceChange") or 0) * 100
            except Exception:
                d1 = 0
            toks = _pm_list(m.get("clobTokenIds"))
            mks.append({"id": str(m.get("id")), "l": label, "p": round(yes, 1), "d1": round(d1, 1),
                        "v": round(float(m.get("volumeNum") or m.get("volume") or 0)), "end": (m.get("endDate") or "")[:10],
                        "tok": toks[0] if toks else ""})
        if not mks:
            continue
        if len(mks) == 1 and mks[0]["l"] == (ev.get("markets") or [{}])[0].get("question", "").strip():
            mks[0]["l"] = "Yes"
        ordered = all(re.search(r"[$%]|bps|\d{4}|^[<>≥≤]|\d+(?:\.\d+)?[TBMK]\b|No change|increase|decrease", m["l"], re.I) for m in mks)
        if not ordered or len(mks) > 12:   # 一般題目照機率排；金額／日期級距保持原本順序
            keep = {m["id"] for m in sorted(mks, key=lambda x: -x["p"])[:12]}
            mks = [m for m in mks if m["id"] in keep] if ordered else sorted(mks, key=lambda x: -x["p"])
        out.append({"id": eid, "slug": ev.get("slug") or "", "t": title, "cat": cat, "end": end, "vol": round(vol),
                    "v24": round(float(ev.get("volume24hr") or 0)), "pin": 1 if pinned else 0, "m": mks[:12], "n": len(mks)})
    out.sort(key=lambda e: (-e["pin"], -e["vol"]))
    out = out[:70]
    if not out:
        print("Polymarket：抓不到（保留舊資料）", flush=True)
        return
    # 翻譯（題目＋選項）
    _pm_translate([e["t"] for e in out] + [m["l"] for e in out for m in e["m"]], tr)
    for e in out:
        e["tz"] = _pm_zh(e["t"], tr)
        for m in e["m"]:
            m["lz"] = "是" if m["l"] == "Yes" else _pm_zh(m["l"], tr) if re.search(r"[A-Za-z]{3}", m["l"]) else ""
    # 自己累積每天的機率（每個選項一天一筆），App 用來看 1 天／7 天變化
    for e in out:
        for m in e["m"]:
            h = hist.setdefault(m["id"], [])
            if h and h[-1][0] == today:
                h[-1][1] = m["p"]
            else:
                h.append([today, m["p"]])
            del h[:-120]
    live_ids = {m["id"] for e in out for m in e["m"]}
    hist = {k: v for k, v in hist.items() if k in live_ids}
    # 置頂題目抓完整走勢
    curves, recent = {}, {}
    for e in out:
        if e["slug"] in ("ai-bubble-burst-by", "nvidias-market-cap-end-of-2026"):
            for m in e["m"][:4] if e["slug"] != "ai-bubble-burst-by" else e["m"]:
                if m["tok"]:
                    c = _pm_history(m["tok"])
                    if c:
                        curves[m["id"]] = c[-400:]
                    if e["slug"] == "ai-bubble-burst-by":   # 最近一週每小時一點，比較「幾小時前／昨天」用
                        r = _pm_history(m["tok"], "1w", 3600)
                        if r:
                            recent[m["id"]] = r[-200:]
    # AI 泡沫 6 個條件裡和股價有關的：離歷史高點跌了多少
    cond = old.get("cond", {})
    if not cond.get("d") or cond.get("d") != today:
        rows = []
        for sym, name, need in PM_COND:
            px = yahoo_daily(sym, start=946684800)
            if not px:
                continue
            hi = max(px, key=lambda r: r[1])
            last = px[-1]
            lo90 = min(r[1] for r in px[-63:])
            rows.append([sym, name, need, hi[0], hi[1], last[0], last[1], round((1 - last[1] / hi[1]) * 100, 1), round((1 - lo90 / hi[1]) * 100, 1)])
            time.sleep(0.5)
        if rows:
            cond = {"d": today, "rows": rows}
    for e in out:
        for m in e["m"]:
            m.pop("tok", None)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": now.isoformat(timespec="seconds"), "cats": [[k, n] for k, n, _ in PM_CATS], "ev": out,
                   "curves": curves, "recent": recent, "cond": cond, "hist": {k: v[-60:] for k, v in hist.items()}}, fh, ensure_ascii=False, separators=(",", ":"))
    with open(trp, "w", encoding="utf-8") as fh:
        json.dump(tr, fh, ensure_ascii=False, separators=(",", ":"))
    with open(hp, "w", encoding="utf-8") as fh:
        json.dump(hist, fh, separators=(",", ":"))
    print(f"Polymarket：{len(out)} 個題目、走勢 {len(curves)} 條、股價條件 {len((cond or {}).get('rows') or [])} 檔", flush=True)


# ---------- 美股指數本益比（用成分股自己算，每天一筆累積） ----------
US_PE_MEMBERS = {
    "dji": "AAPL AMGN AMZN AXP BA CAT CRM CSCO CVX DIS GS HD HON IBM JNJ JPM KO MCD MMM MRK MSFT NKE NVDA PG SHW TRV UNH V VZ WMT",
    "sox": "NVDA AVGO AMD TSM ASML QCOM TXN MU AMAT LRCX KLAC ADI INTC MRVL NXPI MCHP ON MPWR ARM TER ENTG SWKS COHR LSCC MKSI AMKR GFS RMBS ONTO ALAB",
    "ndx": ("AAPL MSFT NVDA AMZN GOOGL GOOG META AVGO TSLA COST NFLX PLTR AMD CSCO TMUS ASML AZN LIN PEP ISRG INTU TXN QCOM "
            "AMGN BKNG ADBE AMAT SHOP PDD GILD HON ARM MU LRCX PANW ADP CMCSA KLAC APP ADI MELI CRWD SBUX INTC VRTX CEG DASH "
            "MSTR CDNS SNPS ORLY CTAS ABNB MDLZ FTNT MAR MRVL PYPL ADSK WDAY REGN ROP CSX AEP AXON MNST NXPI CHTR PCAR FAST "
            "IDXX PAYX TTWO ROST KDP EA DDOG ZS XEL BKR CPRT VRSK EXC FANG CCEP TEAM KHC CTSH GEHC ODFL MCHP LULU CSGP DXCM "
            "TTD ANSS ON BIIB CDW WBD GFS MDB TRI")
}
US_PE_NAMES = {"dji": "道瓊", "sox": "費城半導體", "ndx": "那斯達克 100"}


def _yahoo_session():
    """Yahoo 報價要先拿 cookie 和 crumb（不需要帳號）"""
    import http.cookiejar
    cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))
    hd = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
          "Accept": "*/*", "Accept-Language": "en-US,en;q=0.9"}
    for u in ("https://fc.yahoo.com", "https://finance.yahoo.com/"):
        try:
            op.open(urllib.request.Request(u, headers=hd), timeout=20).read()
        except Exception:
            pass
        try:
            crumb = op.open(urllib.request.Request("https://query2.finance.yahoo.com/v1/test/getcrumb", headers=hd), timeout=20).read().decode().strip()
            if crumb and len(crumb) < 40 and "<" not in crumb:
                return op, hd, crumb
        except Exception as e:
            print(f"  Yahoo crumb 失敗：{e}", flush=True)
        time.sleep(2)
    return None, hd, None


def _yahoo_quotes(symbols):
    op, hd, crumb = _yahoo_session()
    if not crumb:
        return {}
    out = {}
    fields = "regularMarketPrice,marketCap,trailingPE,forwardPE,epsTrailingTwelveMonths,epsForward,shortName"
    syms = sorted(set(symbols))
    for i in range(0, len(syms), 50):
        part = ",".join(syms[i:i + 50])
        url = f"https://query2.finance.yahoo.com/v7/finance/quote?symbols={urllib.parse.quote(part)}&fields={fields}&crumb={urllib.parse.quote(crumb)}"
        for attempt in range(3):
            try:
                j = json.loads(op.open(urllib.request.Request(url, headers=hd), timeout=30).read().decode())
                for q in (j.get("quoteResponse") or {}).get("result") or []:
                    out[q.get("symbol")] = q
                break
            except Exception as e:
                print(f"  Yahoo 報價第 {attempt + 1} 次失敗：{e}", flush=True)
                time.sleep(5 * (attempt + 1))
        time.sleep(1.5)
    return out


def _sox_weights(caps):
    """費半權重規則（約）：前 3 大上限 12%／10%／8%，其餘 4%，超出部分按市值分給其他成分股"""
    order = sorted(caps, key=lambda k: -caps[k])
    limit = {k: (0.12 if i == 0 else 0.10 if i == 1 else 0.08 if i == 2 else 0.04) for i, k in enumerate(order)}
    w = {k: caps[k] / sum(caps.values()) for k in order}
    for _ in range(30):
        over = {k: w[k] - limit[k] for k in order if w[k] > limit[k] + 1e-9}
        if not over:
            break
        free = [k for k in order if w[k] < limit[k] - 1e-9]
        if not free:
            break
        extra = sum(over.values())
        for k in over:
            w[k] = limit[k]
        tot = sum(w[k] for k in free)
        for k in free:
            w[k] += extra * w[k] / tot
    return w


def update_us_pe():
    import urllib.parse
    path = os.path.join(DATA, "us_pe.json")
    old = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            old = json.load(fh)
    now = dt.datetime.now(TPE)
    if old.get("at") and (now - dt.datetime.fromisoformat(old["at"])).total_seconds() < 6 * 3600:
        print("美股本益比：6 小時內已更新過", flush=True)
        return
    members = {k: v.split() for k, v in US_PE_MEMBERS.items()}
    q = _yahoo_quotes([s for v in members.values() for s in v])
    if len(q) < 60:
        print(f"美股本益比：Yahoo 報價只拿到 {len(q)} 檔（保留舊資料）", flush=True)
        return
    day = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))).date().isoformat()   # 美東日期
    idx = old.get("idx", {})
    log = []
    for key, syms in members.items():
        rows = []
        for s_ in syms:
            r = q.get(s_)
            if not r:
                continue
            px_, cap = r.get("regularMarketPrice"), r.get("marketCap")
            eps, feps = r.get("epsTrailingTwelveMonths"), r.get("epsForward")
            if not px_ or not cap:
                continue
            rows.append((s_, float(px_), float(cap), eps, feps))
        if key == "ndx":   # GOOG／GOOGL 只算一次
            rows = [r for r in rows if r[0] != "GOOG"]
        if len(rows) < len(syms) * 0.7:
            log.append(f"{US_PE_NAMES[key]} 只有 {len(rows)} 檔，略過")
            continue
        loss = sum(1 for r in rows if r[3] is None or r[3] <= 0)
        if key == "dji":   # 道瓊是股價加權：本益比＝成分股股價合計 ÷ 每股盈餘合計
            se = sum(r[3] for r in rows if r[3] is not None)
            sf = sum(r[4] for r in rows if r[4] is not None)
            sp = sum(r[1] for r in rows if r[3] is not None)
            spf = sum(r[1] for r in rows if r[4] is not None)
            pe = sp / se if se > 0 else None
            fpe = spf / sf if sf > 0 else None
        else:              # 市值加權（費半照它的權重上限），有獲利的公司：本益比＝1 ÷ 加權盈餘殖利率
            w = _sox_weights({r[0]: r[2] for r in rows}) if key == "sox" else {r[0]: r[2] for r in rows}
            def agg(col):
                pos = [r for r in rows if r[col] is not None and r[col] > 0]
                tw = sum(w[r[0]] for r in pos)
                ey = sum(w[r[0]] * (r[col] / r[1]) for r in pos)
                return tw / ey if ey > 0 else None
            pe, fpe = agg(3), agg(4)
        if not pe or pe <= 0 or pe > 200:
            log.append(f"{US_PE_NAMES[key]} 算不出來")
            continue
        it = idx.setdefault(key, {"hist": []})
        h = it["hist"]
        rec = [day, round(pe, 2), round(fpe, 2) if fpe else None]
        if h and h[-1][0] == day:
            h[-1] = rec
        else:
            h.append(rec)
        del h[:-2000]
        it.update({"pe": rec[1], "fpe": rec[2], "n": len(rows), "loss": loss, "of": len(syms) - (1 if key == "ndx" else 0)})
        log.append(f"{US_PE_NAMES[key]} {rec[1]} 倍（預估 {rec[2]}，{len(rows)} 檔）")
    if not log:
        return
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"at": now.isoformat(timespec="seconds"), "idx": idx}, fh, ensure_ascii=False, separators=(",", ":"))
    print("美股本益比：" + "；".join(log), flush=True)


def main():
    os.makedirs(DATA, exist_ok=True)
    if "--live" in sys.argv:
        sys.exit(0 if live_quotes() else 1)
    if "--intraday" in sys.argv:
        rebuild()   # 個股檔不進 git，每次部署前都要重新產生
        intraday()
        try:   # 美股融資一天只抓一次；盤中更新也檢查，避免被盤中排程擠掉
            tp = os.path.join(DATA, "taiex.json")
            closes = {}
            if os.path.exists(tp):
                with open(tp, encoding="utf-8") as fh:
                    closes = {r[0]: r[4] for r in json.load(fh)["rows"]}
            update_us_margin(closes)
        except Exception as e:
            print(f"美股融資略過：{e}", flush=True)
        try:
            update_valuation()
        except Exception as e:
            print(f"估值資料略過：{e}", flush=True)
        try:
            update_us_pe()
        except Exception as e:
            print(f"美股本益比略過：{e}", flush=True)
        try:
            update_news()
        except Exception as e:
            print(f"相關新聞略過：{e}", flush=True)
        try:
            update_rates()
        except Exception as e:
            print(f"聯準會利率略過：{e}", flush=True)
        try:
            update_polymarket()
        except Exception as e:
            print(f"Polymarket 略過：{e}", flush=True)
        return
    backfill = 0
    if "--backfill" in sys.argv:
        try:
            backfill = int(sys.argv[sys.argv.index("--backfill") + 1] or 0)
        except (IndexError, ValueError):
            backfill = 0
    today = dt.datetime.now(TPE).date()
    if backfill > 0:
        have, day, limit = 0, today, today - dt.timedelta(days=int(backfill * 1.6) + 20)
        while have < backfill and day >= limit:
            # 最近 130 個交易日抓完整資料，更早的只補 K 線用的開高低收
            if day.weekday() < 5 and fetch_day(day, full=have < SIGNAL_DAYS):
                have += 1
            day -= dt.timedelta(days=1)
    else:
        for back in range(7):
            day = today - dt.timedelta(days=back)
            if day.weekday() < 5:
                fetch_day(day)
    rebuild()
    closes = update_taiex(today)
    build_market(closes)
    last_trade = dt.date.fromisoformat(max(closes)) if closes else None
    for step in (lambda: build_contrib(closes, update_shares()), lambda: update_futures(today, last_trade),
                 lambda: update_monthly(sorted(closes), today), lambda: update_us_margin(closes),
                 lambda: update_pe(closes, today), update_valuation, update_us_pe, update_news, update_rates, update_polymarket):
        try:
            step()
        except Exception as e:  # 單一功能失敗不影響其他資料
            print(f"略過：{e}", flush=True)


if __name__ == "__main__":
    main()
