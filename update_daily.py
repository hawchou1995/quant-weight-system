# -*- coding: utf-8 -*-
"""日线增量更新（真正的一键增量：扫描滞后文件 → 拉最新 → 合并去重）
====================================================================
替代 fetch_full_universe.py 的"存在即跳过"（那只是全量建库，不会更新已有文件）。
流程：
1. 扫描 data_full 全部 csv 尾部日期，找出 < 最新交易日 的滞后文件
2. 对滞后文件重新拉取（默认自动选源）→ 与本地合并去重 → 覆盖保存
3. 输出滞后清单/失败清单

⚠ 多源自动降级（2026-08-19 修复，8/17、8/19 两次新浪滞后 3 个交易日致收盘管道卡死）：
   - 探样 sh600000：新浪返回日期 < 预期最新交易日（工作日 15:00 后=今日，其余=上一交易日）→ 自动切换腾讯 qfq 降级源
   - 腾讯 qfq 也失效 → 报错并给出 westock MCP 降级指引，不再盲目拉取卡死
- 覆盖范围 = 扫描全部滞后文件（含中长线 track_v9 / 短线 track 掉榜标的——它们都在 data_full 里，
  之前只补池内 45 只导致跟踪池标的涨跌停留在旧日）
- 第三源预留（2026-09-05 借鉴 Rockyzsu 多源容错）：tushare pro（pro.daily + adj='qfq'）可在
  新浪/腾讯双源失效时作补充源；需自备 token（环境变量 TUSHARE_TOKEN），接入时在 fetchers
  字典注册 fetch_ts_pro_daily 即可，当前无 token 故仅占位不启用

⭐ 2026-09-10 吸收 Sequoia-X (⭐7001) `sequoia_x/data/engine.py` 的三项工程写法：
   ① **断点表+索引**（engine.py L14-27 / L72-78 / L105-108）→ 新增 `data_index.py`：
      `data_full/_index.csv` manifest 记录 (sym,last_date,rows,mtime,size)，
      ≡ SQL `SELECT symbol, MAX(date) GROUP BY symbol`。滞后扫描 4.5s → 0.53s（8.5x）。
      manifest 缺失/过期(>3天)/文件数不符 → **自动回退全量扫描**（已实测 7539 只零差异）。
   ② **单只重试退避**（L218-253）→ 并行更新路径加 max_retries=3 + 2s/4s/8s 指数退避
   ③ **幂等覆盖**（L150-151 先 DELETE 后 append）→ 保留原 drop_duplicates(keep='last') 语义
   ⚠ **未吸收**：SQLite 存储 与 后复权(adjustflag="1")。本项目全链路按 CSV 路径读取、
      且统一前复权(qfq)——换存储/换复权口径会让全部历史回测数值作废，收益远小于风险。

用法：python update_daily.py [--limit N] [--only etf|stock] [--source auto|sina|tx] [--pools-only|--all] [--force]
   --pools-only  仅更新「池内+跟踪池（含掉榜）」（降级源激活时自动启用）
   --all         全量更新所有滞后文件（降级源下约 1-2 小时，慎用）
   --force       即使源滞后也强制继续（节假日等场景）
"""
import os
import sys, time, json, threading
from pathlib import Path
import pandas as pd
import requests

BASE = Path(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, str(BASE))
from tickflow_dates import ms_to_cst_date
import fetch_full_universe as F
import data_index as DI          # 2026-09-10 吸收 Sequoia-X engine.py 的「断点表+索引」工程写法

OUT_DIR = BASE / "data_full"
FAIL_FILE = BASE / "data_full_fail_list.csv"
LAG_FILE = BASE / "data_lag_list.csv"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

# 2026-09-10 吸收 Sequoia-X「断点表」写法：更新成功的 (sym,last_date,rows) 先入内存，
# main() 末尾一次批量回写 data_full/_index.csv（避免逐只读写 manifest 的 O(n²)）
_IDX_PENDING = []


def _flush_index():
    """批量回写 manifest（更新完成后调用一次）"""
    if not _IDX_PENDING:
        return
    ok = DI.update_entries(list(_IDX_PENDING))
    print(f"  [index] manifest 回写 {len(_IDX_PENDING)} 只：{'成功' if ok else '跳过（无 manifest，下次自动重建）'}", flush=True)
    _IDX_PENDING.clear()


def tail_date(f):
    """快速读 csv 尾部日期（不加载全文件）"""
    try:
        with open(f, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 2048))
            tail = fh.read().decode("utf-8", errors="ignore")
        lines = [ln for ln in tail.strip().splitlines() if ln.strip()]
        return lines[-1].split(",")[0].strip() if lines else None
    except Exception:
        return None


def _repair_amount(df):
    """2024+ amount<=0 行的成交额兜底（复用 short_engine.fix_amount_units 的 vol×close×自锚定 mult）。
    2026-09-11 amount 事故修复的一部分：新增行本地无锚点，靠该函数回填。失败时原样返回。"""
    try:
        df = df.copy()
        if "amount" in df.columns:
            df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
        if "volume" in df.columns:
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0.0)
        import short_engine as SH
        return SH.fix_amount_units(df)
    except Exception:
        return df


def merge_save(sym, df, name):
    """本地 + 新数据合并去重保存（df 为源返回全量）

    2026-09-10 吸收 Sequoia-X sync_today_bulk L150-151 的「先删后插」幂等思想：
      原 `drop_duplicates(subset='date', keep='last')` 已等价实现（新数据覆盖同日旧行），
      此处保留原语义不变；更新结果记入 _IDX_PENDING，由 main() 末尾**批量**回写 manifest
      （避免逐只 read+write 整个 manifest 造成 O(n²)）。

    ⚠ 2026-09-11 amount 事故修复（必须保留）：腾讯降级源 `fetch_tx_qfq` 的 row[6] 缺失
      → amount=0（"腾讯 day 接口不含成交额"），而 concat(keep="last") 会用这些 0 覆盖
      本地真实成交额 —— 当日 pools_only 命中 410 只池/跟踪标的，把 2024-01-17 起成交额
      整段打成 0 → v8_factor_cache 重建后 amt20=0 → v9_rank_board 的 `amt20<5e6` 过滤
      把它们全部剔除 → 选池被静默改写（事故：美盈森 002303 从 v9 中长线池消失）。
      两道防线：
        ① 新数据 amount<=0 时沿用本地同日真实值（绝不拿 0 覆盖非 0）；
        ② 合并后对仍为 0 的 2024+ 行做 vol×close×mult 自锚定兜底。
    """
    f = OUT_DIR / f"{sym}.csv"
    df = df.copy()
    df["date"] = df["date"].astype(str)
    if f.exists():
        old = pd.read_csv(f, dtype={"date": str})
        if "amount" in old.columns and "amount" in df.columns:
            _omap = dict(zip(old["date"].astype(str), pd.to_numeric(old["amount"], errors="coerce")))
            _na = pd.to_numeric(df["amount"], errors="coerce")
            df["amount"] = [
                (a if (a == a and a > 0) else _omap.get(d, a))
                for d, a in zip(df["date"].astype(str), _na)
            ]
        merged = pd.concat([old, df]).drop_duplicates(subset="date", keep="last")
        merged = merged.sort_values("date").reset_index(drop=True)
        merged = _repair_amount(merged)
        F.save_csv(sym, merged, name)
        _last, _rows = str(merged["date"].iloc[-1]), len(merged)
    else:
        df = _repair_amount(df)
        F.save_csv(sym, df, name)
        _last, _rows = str(df["date"].iloc[-1]), len(df)
    _IDX_PENDING.append((sym, _last, _rows))
    return f


def fetch_tickflow_batch(syms):
    """TickFlow 批量拉取（2026-09-08 投产 · 源思路来自 KHunter utils/stock_data_fetcher._fetch_stock_batch_tickflow）

    一次 HTTP 拿 ≤100 只全历史前复权日线。实测 100 只/批 0.83s，7419 只约 8-10 秒
    （对比 akshare 逐只 py_mini_racer 解码 1.79s/只 = 88 分钟）。
    返回 {sym: DataFrame(date/open/high/low/close/volume/amount)}；失败抛异常。
    ⚠ volume 单位=手，×100 转股；口径已对 akshare qfq 逐日验证（价格 max 相对误差 0.13%）
    """
    if not syms:
        return {}
    tf_syms = []
    for s in syms:
        code = s[2:]
        tf_syms.append(code + (".SH" if s.startswith("sh") else ".SZ" if s.startswith("sz") else ".BJ"))
    r = requests.get(
        "https://free-api.tickflow.org/v1/klines/batch",
        params={"symbols": ",".join(tf_syms), "period": "1d", "count": 10000, "adjust": "forward"},
        headers=UA, timeout=max(30, 15 + len(syms) * 0.3),
    )
    if r.status_code != 200:
        raise RuntimeError(f"TickFlow HTTP {r.status_code}: {r.text[:100]}")
    data = r.json().get("data", {})
    out = {}
    for s in syms:
        code = s[2:]
        key = code + (".SH" if s.startswith("sh") else ".SZ" if s.startswith("sz") else ".BJ")
        d = data.get(key)
        if not d or not d.get("timestamp"):
            continue
        df = pd.DataFrame({
            "date": [ms_to_cst_date(t) for t in d["timestamp"]],
            "open": d["open"], "high": d["high"], "low": d["low"], "close": d["close"],
            "volume": [int(v) * 100 if v else 0 for v in d["volume"]],   # 手 → 股
            "amount": d.get("amount") or [0] * len(d["timestamp"]),
        })
        df = df[df["date"] >= "2016-01-01"].reset_index(drop=True)
        if len(df):
            out[s] = df
    return out


def fetch_tx_qfq(sym, retries=3):
    """腾讯 fqkline 前复权（qfqday），纯 HTTP 降级源（与 sina 同口径=前复权，可无缝合并）。
    sym 形如 sh600498 / sz002185；行序 [date, open, close, high, low, volume(, amount?)]"""
    for attempt in range(1, retries + 1):
        try:
            url = (f"https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
                   f"?param={sym},day,,,2000,qfq")  # 2026-09-09: 带起止日期命中滞后缓存节点(止于前日)，无日期变体返回最新
            r = requests.get(url, timeout=20, headers=UA, proxies={"https": None, "http": None})
            j = r.json()
            data = j.get("data", {}).get(sym, {})
            if not isinstance(data, dict):
                continue
            kl = data.get("qfqday") or data.get("day") or []
            if not kl:
                F._backoff(attempt)
                continue
            out = []
            for row in kl:
                # row: [date, open, close, high, low, volume, (可选 dict/额)]
                d = row[0]
                if d < "2016-01-01":
                    continue
                vol = (float(row[5]) * 100.0) if len(row) > 5 and not isinstance(row[5], dict) else 0
                # ⚠ 2026-09-12：腾讯 fqkline volume=手 → ×100 转股（全库单位铁律；本次全库修复的源头补丁）
                # ⚠ 2026-09-11：腾讯 fqkline 的 row[6] 通常是 dict/缺失 → 此处 amount=0。
                #   绝不可让它覆盖本地真实成交额 —— merge_save 已加两道防线（本地值沿用 + 自锚定兜底）。
                amt = float(row[6]) if len(row) > 6 and isinstance(row[6], (int, float)) else 0.0
                out.append({"date": d, "open": float(row[1]), "high": float(row[3]),
                            "low": float(row[4]), "close": float(row[2]),
                            "volume": vol, "amount": amt})
            df = pd.DataFrame(out, columns=F.HEADERS)
            if len(df) > 0:
                return df
        except Exception:
            F._backoff(attempt)
    return None


def probe_date(fetcher, sym="sh600000", timeout_s=60):
    """探样返回最新交易日（YYYY-MM-DD），失败/超时返回 None。
    2026-09-15：加超时闸 —— 探针是链路里第一个网络调用，此前若 fetcher 卡死会先卡在这里。"""
    ok, df = _run_with_deadline(lambda: fetcher(sym), timeout_s)
    if ok and df is not None and len(df) > 0:
        return str(df["date"].iloc[-1])
    return None


def expected_trade_date(now=None):
    """预期最新交易日（工作日启发式，无节假日历）：15:00 后=今日，否则=上一交易日（跳过周末）。
    节假日会误判为滞后 → 自动切腾讯源（腾讯同样返回最近交易日，切换无害），腾讯也滞后才报错。"""
    now = now or pd.Timestamp.now()
    d = now.normalize()
    if now.hour < 15:
        d -= pd.Timedelta(days=1)
    while d.weekday() >= 5:
        d -= pd.Timedelta(days=1)
    return d


def scan_lag(target_date, use_index=True):
    """扫描滞后文件清单 [(sym, name, src, tail)]

    2026-09-10 吸收 Sequoia-X data/engine.py 的工程写法：
      原实现每次都遍历 1900+ 个 CSV 尾部（≈4.5s）；现优先读 `data_full/_index.csv` manifest
      （≡ Sequoia-X `SELECT symbol, MAX(date) GROUP BY symbol`）→ 单文件读取（≈0.5s）。
      manifest 缺失/过期/文件数不符时**自动回退全量扫描**，行为与旧版逐位一致（已实测 7539 只零差异）。
    """
    if use_index:
        lag = DI.get_lag(target_date)
        if lag is not None:
            return lag
    lag, ok_cnt = [], 0
    for f in sorted(OUT_DIR.glob("*.csv")):
        if f.name.startswith("_") or f.stat().st_size < 100:
            continue
        td = tail_date(f)
        if td is None:
            continue
        if td < target_date:
            lag.append((f.stem, "", "", td))
        else:
            ok_cnt += 1
    print(f"扫描完成：最新 {ok_cnt} 只已到位，滞后 {len(lag)} 只", flush=True)
    return lag


def calendar_gap_detected(base, data_dir, target_date, sample_n=20, lookback=60):
    """2026-12-22：检测 data_full 与交易日历（index_000300.csv）之间的市场级历史缺口。

    背景：TickFlow 日期错位期间，链每天都用腾讯批量把当日一根 K 线补上，文件尾日期是新的，
    但中间整段交易日缺失（11-16..12-18）——只看尾日期的 scan_lag 永远发现不了，
    universe_cal 却因日历覆盖 0/20 拒推。
    判据：取日历最近 lookback 个交易日；抽样 active 标的（优先 universe.json，否则均匀抽样），
    任一交易日缺失 ≥50% 即判市场级缺口（个股停牌/新股上市不会过半）。
    """
    idx_p = base / "index_000300.csv"
    try:
        cal = []
        for ln in idx_p.read_text(encoding="utf-8-sig").splitlines():
            d = ln.split(",")[0].strip()[:10]
            if len(d) == 10 and d[:4].isdigit() and d[4] == "-":
                cal.append(d)
    except Exception:
        return False
    cal = sorted({d for d in cal if d <= str(target_date)})[-lookback:]
    if len(cal) < 2:
        return False
    syms = []
    try:
        uni = json.loads((base / "backtest" / "wechat_hotspot_leader_0925" / "universe.json").read_text(encoding="utf-8"))
        for u in sorted(uni.get("universe") or [], key=lambda x: str(x.get("sym", ""))):
            if (data_dir / (str(u.get("sym", "")) + ".csv")).exists():
                syms.append(str(u["sym"]))
            if len(syms) >= sample_n:
                break
    except Exception:
        syms = []
    if not syms:
        files = sorted(p for p in data_dir.glob("*.csv") if not p.name.startswith("_"))
        step = max(1, len(files) // sample_n) if files else 1
        syms = [p.stem for p in files[::step][:sample_n]]
    if not syms:
        return False
    want = set(cal)
    have_by = {}
    for s in syms:
        try:
            with open(data_dir / (s + ".csv"), encoding="utf-8", errors="replace") as fh:
                head = fh.readline().rstrip("\n").split(",")
                ci = head.index("date") if "date" in head else 0
                have = set()
                for ln in fh:
                    parts = ln.split(",")
                    if len(parts) > ci:
                        d = parts[ci].strip()[:10]
                        if d in want:
                            have.add(d)
        except Exception:
            continue
        if have:
            have_by[s] = have
    if len(have_by) < max(3, len(syms) // 2):
        return False
    for d in cal:
        miss = sum(1 for h in have_by.values() if d not in h)
        if miss * 2 >= len(have_by):
            print(f"  [gap] 交易日 {d}：{miss}/{len(have_by)} 只抽样标的缺行 → 判定 data_full 存在市场级历史缺口", flush=True)
            return True
    return False


def pools_only_mode(args, source):
    """2026-12-22：腾讯降级源（tx）在批量通道可用时不再预过滤到池内。

    背景：run 51003597159（15:48 北京）TickFlow 当日 K 线尚未发布（返回 12-21 < 期望 12-22），
    回退 tx 后又因旧规则只补池内 113 只 → 全市场 12-22 仍缺 → universe_cal 0/20 拒推。
    批量通道（腾讯 400 码/请求）可秒级补全市场，慢通道 8 线程全量约 12-15 分钟也能兜住。
    仅显式 --pools-only，或未 --all 且关闭批量通道（--no-bulk）时仍限池内（旧兜底语义）。
    """
    if "--pools-only" in args:
        return True
    if "--all" in args:
        return False
    return source == "tx" and "--no-bulk" in args


def load_pool_codes():
    """当前需保持新鲜的代码集 = 看板池（v9 全量池，2026-08-21 起固定池已去除）+ 两跟踪池（含掉榜标的，backfill 曾漏掉它们）。
    返回 {sym 形如 sh600498} 集合"""
    codes = set()
    try:
        js = (BASE / "enhanced_data.js").read_text(encoding="utf-8")
        E = json.loads(js[len("window.ENH = "):].rstrip().rstrip(";"))
        codes.update(E.get("details", {}).keys())
        codes.update(E.get("track_v9", {}).keys())
        codes.update(E.get("track_pending_v9", {}).keys())
    except Exception:
        pass
    try:
        sp = json.load(open(BASE / "short_pool.json", encoding="utf-8"))
        codes.update(sp.get("details", {}).keys())
        codes.update(sp.get("track", {}).keys())
        codes.update(sp.get("track_pending_short", {}).keys())
    except Exception:
        pass
    # 卫星池（2026-09-17 P1 修复）：三轨卫星目标清单 + 双卫星模拟盘持仓纳入降级补数范围——
    # 事故根因之一=降级补数不含卫星池标的，一批标的滞后即卡住卫星建仓判定。
    try:
        sp2 = json.loads((BASE / "backtest" / "satellite_pool.json").read_text(encoding="utf-8"))
        for tk in ("track_a", "track_b"):
            for r in ((sp2.get(tk) or {}).get("rows") or []):
                if r.get("code"):
                    codes.add(str(r["code"]))
        for wf in ("satellite_paper_a.json", "satellite_paper_b.json"):
            try:
                w = json.loads((BASE / "backtest" / wf).read_text(encoding="utf-8"))
                for _tk, _pos in (w.get("positions") or {}).items():
                    codes.update((_pos or {}).keys())
            except Exception:
                pass
    except Exception:
        pass
    syms = set()
    for c in codes:
        c6 = c[-6:]
        syms.add(("sh" if c6[0] in ("5", "6") else "sz") + c6)
    return syms


# ════════ 复权基准漂移检测（2026-09-05 借鉴 Rockyzsu/stock 前复权纪律）════════
# 问题：滞后文件全量重拉 qfq 后基准一致；但「当天除权」的股票尾日=最新 → 判定 fresh →
#   不重拉 → 本地历史停在除权前基准，新增行情行是真实价 → 除权日出现假缺口
#   （假 -X% 会污染 RSI/突破信号 → 误触发超卖买入）。此处收盘管道每日兜底检测。
REBASE_JUMP_PCT = 5.0     # 近 32 日存在 |单日跳变| ≥ 此值 → 候选（疑似除权假缺口）
REBASE_VOL_MAX = 4.0      # 且跳变日成交量 ≤ 前5日均量×此值（真涨跌停通常放量，除权正常量）
REBASE_DRIFT_PCT = 0.3    # 重拉 qfq 对比重叠区 |Δ| > 此值 → 确认基准漂移
                          # 2026-09-05 对齐 A1 证据阈值：0.5 会漏掉 sh603259(-0.329%)
                          # 与 sz300012(-0.367%)。统一新浪源验证（新浪 vs 自身）噪声≈0，
                          # 无假阳性风险，可放心收紧到 0.3。
REBASE_MAX_CAND = 400     # 每日候选上限（防异常行情日扫崩）

UPD_RETRIES = 3           # 2026-09-10 吸收 Sequoia-X backfill max_retries=3（单只重试次数）


def _tail_rows(f, n=40):
    """快速读 CSV 尾部 n 行（date,close,volume 足够）"""
    try:
        with open(f, "rb") as fh:
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read().decode("utf-8", errors="ignore")
        lines = [ln for ln in tail.strip().splitlines() if ln.strip()]
        rows = []
        for ln in lines[-n:]:
            p = ln.split(",")
            if len(p) >= 6:
                try:
                    rows.append((p[0], float(p[4]), float(p[5])))
                except ValueError:
                    pass
        return rows
    except Exception:
        return []


def scan_rebase_candidates(target_date):
    """fresh 文件（尾日=最新）中近 32 日有 ≥REBASE_JUMP_PCT% 单日跳变且未放量者 → 候选"""
    cands = []
    for f in sorted(OUT_DIR.glob("*.csv")):
        if f.stem.startswith("bj"):
            continue   # 2026-09-21：不做北交所（与滞后清单同口径；否则每日候选首位全被 bj* 占满）
        if f.stat().st_size < 100:
            continue
        rows = _tail_rows(f, 40)
        if len(rows) < 15:
            continue
        closes = [c for _, c, _ in rows]
        vols = [v for _, _, v in rows]
        for i in range(5, len(rows)):
            chg = closes[i] / closes[i - 1] - 1
            if abs(chg) * 100 < REBASE_JUMP_PCT:
                continue
            v5 = sum(vols[max(0, i - 5):i]) / max(1, i - max(0, i - 5))
            if vols[i] > v5 * REBASE_VOL_MAX:
                continue  # 放量跳变=真实行情，跳过
            cands.append(f.stem)
            break
        if len(cands) >= REBASE_MAX_CAND:
            break
    return cands


def verify_rebase_drift(sym, fetcher):
    """重拉 qfq 近 45 日 vs 本地重叠区：最大 |Δ闭|>REBASE_DRIFT_PCT% → 漂移 True"""
    f = OUT_DIR / f"{sym}.csv"
    if not f.exists():
        return False
    try:
        loc = pd.read_csv(f, dtype={"date": str})
    except Exception:
        return False
    if len(loc) < 30:
        return False
    try:
        new = fetcher(sym)
    except Exception:
        return False
    if new is None or len(new) < 10:
        return False
    m = loc.merge(new, on="date", suffixes=("_loc", "_new"))
    if m.empty:
        return False
    drift = (m["close_new"] / m["close_loc"] - 1).abs().max()
    return bool(drift * 100 > REBASE_DRIFT_PCT)


# ---------------------------------------------------------------------------
# 复权检测的取数通道（2026-09-15 修复「无超时阻塞」：0914 卡 52min / 0915 卡 76min）
# 根因：run_rebase_check 用 F.fetch_sina_daily → akshare stock_zh_a_daily，其内部 requests
#       **不带 timeout**（且每次新建 py_mini_racer VM）→ 单个候选把整段挂死且无法自愈。
# 处置：改用项目自带直连（fast_sina_fetch，两处请求各 timeout=10s），口径不变（新浪 qfq、volume=股）；
#       再加两道闸：单候选墙钟上限 + 整相位预算，保证「最坏情况有界」。
# ---------------------------------------------------------------------------
REBASE_TRY_TIMEOUT = 90      # 单候选上限（秒）：verify + 必要时全量重拉
REBASE_BUDGET_S = int(os.environ.get("REBASE_BUDGET_S", "2400"))  # 整相位预算（秒，可 env 覆盖）
#   默认 2400s（40min）：实测 336 只 / 1500s ≈ 4.5s/只（akshare 每调用新建 JS VM 1.79s + 取数 + 1.2s 节流）
#   → 400 候选正常需 ~30min，1500s 会切掉尾部 64 只（0916 实测 336/400）。


def fetch_sina_daily_direct(sym, retries=3):
    """新浪前复权日线（直连，带硬超时）。返回列与 F.fetch_sina_daily 的 HEADERS 完全一致。"""
    try:
        from fast_sina_fetch import fetch_fast
        df = fetch_fast(sym)
        if df is None or len(df) == 0:
            return None
        return df[["date", "open", "high", "low", "close", "volume", "amount"]].reset_index(drop=True)
    except Exception:
        return None


def _run_with_deadline(fn, timeout_s):
    """在有界时间内跑 fn()（含网络）。超时返回 (False, None) —— 用 daemon 线程，
    即便底层卡死不阻塞进程退出（这正是 akshare 通道做不到的）。"""
    box = {}
    def _worker():
        try:
            box["r"] = fn()
        except Exception as e:
            box["e"] = e
    th = threading.Thread(target=_worker, daemon=True)
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        return False, None
    return True, box.get("r")


def run_rebase_check(target_date, source):
    """收盘管道兜底：候选剪枝（无网络）→ 重拉验证（有网络）→ 全量 qfq 重拉覆盖。

    ⚠ 规范化源固定为「新浪」(F.fetch_sina_daily)，参数 source 仅保留调用兼容、一律忽略。
    2026-09-05 三源对照实测：新浪 vs 腾讯 qfq 存在最高 0.72% 系统性口径差
    （如 sh600351 实测 53 行不一致）。若用活动 source（可能为 tx）做验证/覆盖，
    会把基准在 sina/tx 之间来回振荡，漂移永远修不干净。
    腾讯仅作增量更新降级源（增量 append 今日行不受 qfq 基准影响，安全），
    绝不用于复权重拉覆盖。
    """
    cands = scan_rebase_candidates(target_date)
    if not cands:
        print(f"  复权基准检测：近 30 日无 ≥{REBASE_JUMP_PCT}% 未放量跳变候选，通过", flush=True)
        return 0
    print(f"  复权基准检测：候选 {len(cands)} 只（≥{REBASE_JUMP_PCT}% 跳变未放量）→ 重拉验证", flush=True)
    # 规范化源固定新浪（见函数注释）；活动 source 参数忽略，腾讯绝不用于复权重拉
    # 2026-09-15：**保持 akshare 通道**（口径基准权威）。实测 fast_sina_fetch 直连与之存在历史基准差
    #   （茅台 2203/2590 行差>0.01、北交所 bj920006 最大差 31%）→ 换通道会改写历史基准，禁用。
    #   阻塞问题改由「单候选 90s 上限 + 相位 1500s 预算」兜住（见下方 _run_with_deadline）。
    fetcher = F.fetch_sina_daily
    # 新浪可用性探针：不可用时跳过本轮（verify_rebase_drift 虽容错返回 False，
    # 但需显式告知，避免静默漏检漂移）
    if probe_date(fetcher) is None:
        print("  复权基准检测：新浪源不可用，本次跳过（漂移将在下次收盘管道重试）", flush=True)
        return 0
    fixed = 0
    t_phase = time.time()
    for i, sym in enumerate(cands, 1):
        if time.time() - t_phase > REBASE_BUDGET_S:
            print(f"    [收工] 相位预算 {REBASE_BUDGET_S}s 用尽，已处理 {i-1}/{len(cands)} 只，"
                  f"剩余候选下次收盘管道继续（数据已落盘的部分不受影响）", flush=True)
            break
        try:
            ok, drifted = _run_with_deadline(lambda: verify_rebase_drift(sym, fetcher), REBASE_TRY_TIMEOUT)
            if not ok:
                print(f"    [超时] {sym} 验证超过 {REBASE_TRY_TIMEOUT}s，跳过（不再阻塞整相位）", flush=True)
            elif drifted:
                ok2, full = _run_with_deadline(lambda: fetcher(sym), REBASE_TRY_TIMEOUT)
                if not ok2:
                    print(f"    [超时] {sym} 全量重拉超过 {REBASE_TRY_TIMEOUT}s，跳过", flush=True)
                elif full is not None and len(full) > 0:
                    F.save_csv(sym, full, "")
                    fixed += 1
                    print(f"    [修复] {sym} 基准漂移 → 已全量重拉 qfq 覆盖 ({len(full)} 行)", flush=True)
        except Exception as e:
            print(f"    [跳过] {sym} 验证异常: {str(e)[:50]}", flush=True)
        # 2026-09-05 实测：0.35s 间隔连发 400 请求触发新浪限流（整批 verify 静默失败→0 修复）
        # 调至 1.2s 躲限流；全量 400 候选扫描约 8-10 分钟，可接受
        time.sleep(1.2)
    print(f"  复权基准检测完成：候选 {len(cands)} / 确认漂移修复 {fixed} 只", flush=True)
    return fixed


def main():
    t0 = time.time()
    args = sys.argv[1:]
    limit = 0
    only = None
    source = "auto"
    if "--limit" in args:
        limit = int(args[args.index("--limit") + 1])
    if "--only" in args:
        only = args[args.index("--only") + 1]
    if "--source" in args:
        source = args[args.index("--source") + 1]
    force = "--force" in args
    bulk_source = "auto"   # 2026-09-23 ③：批量通道源 auto|tx|westock（auto=腾讯失败/残缺自动降级 westock CLI）
    if "--bulk-source" in args:
        bulk_source = args[args.index("--bulk-source") + 1]

    # 1. 探样 + 多源自动降级（2026-08-19 修复：新浪滞后未检测 → 20 分钟无输出卡死）
    #    ⚠ 2026-09-08 提速：TickFlow 批量源优先（一次 100 只，7419 只约 8-10 秒 vs akshare 88 分钟）
    fetchers = {"sina": F.fetch_sina_daily, "tx": fetch_tx_qfq}
    # 2026-09-23 用户要求：**逐票**数据源兜底（源级回退只解决"整源滞后"，解决不了"单票被主源限流"）
    src_fallback = fetchers["tx"] if source != "tx" else fetchers["sina"]
    if source == "auto":
        # TickFlow 优先：单只探样即验证可用性与新鲜度
        try:
            _tf = fetch_tickflow_batch(["sh600000"])
            tf_d = str(_tf["sh600000"]["date"].iloc[-1]) if _tf.get("sh600000") is not None else None
        except Exception as _e:
            tf_d = None
            print(f"⚠️ TickFlow 探样异常: {str(_e)[:80]}", flush=True)
        exp = expected_trade_date()
        if tf_d and pd.Timestamp(tf_d) >= exp:
            source = "tickflow"
            print(f"✅ TickFlow 源可用（探样 {tf_d}）", flush=True)
        else:
            reason = "失败" if tf_d is None else f"滞后（返回 {tf_d}，预期 ≥{str(exp.date())}）"
            print(f"⚠️ TickFlow 源探样{reason} → 回退新浪/腾讯", flush=True)
            sina_d = probe_date(fetchers["sina"])
            if sina_d is None or (pd.Timestamp(sina_d) < exp):
                reason2 = "失败" if sina_d is None else f"滞后（返回 {sina_d}）"
                print(f"⚠️ 新浪源探样{reason2} → 自动切换腾讯 qfq 降级源", flush=True)
                source = "tx"
            else:
                source = "sina"
    if source == "tickflow":
        src_fetch = None
        target_date = str(fetch_tickflow_batch(["sh600000"])["sh600000"]["date"].iloc[-1])
    else:
        src_fetch = fetchers[source]
        target_date = probe_date(src_fetch)
    if target_date is None:
        print(f"❌ {source} 源无法获取最新交易日（探样失败）", flush=True)
        print("   降级指引：westock MCP data_kline 拉池内+跟踪池代码 → 写 westock_dump_<date>.json →", flush=True)
        print("   python fetch_close_westock.py --dump westock_dump_<date>.json 合并进 data_full；确认后再重跑本脚本", flush=True)
        print("   （确认源已恢复可加 --force 继续，或 --source sina/tx 指定源）", flush=True)
        return
    exp = expected_trade_date()
    if not force and pd.Timestamp(target_date) < exp:
        print(f"❌ {source} 源也滞后（返回 {target_date}，预期 ≥{str(exp.date())}）——不盲目拉取，避免以旧数据覆盖/卡死", flush=True)
        print("   降级指引：westock MCP data_kline 拉池内+跟踪池代码 → 写 westock_dump_<date>.json →", flush=True)
        print("   python fetch_close_westock.py --dump westock_dump_<date>.json 合并进 data_full；确认后再重跑本脚本", flush=True)
        print("   （若今日为节假日属正常，可加 --force 继续）", flush=True)
        return
    print(f"数据源: {source} | 最新交易日: {target_date}", flush=True)

    # 2. 扫描滞后
    lag = scan_lag(target_date)
    # 2026-09-18 用户拍板：**不做北交所** → 不再重拉（data_full/bj*.csv 保留不删，故可逆；
    # 需要临时拉回用 --include-bj）。北交所无任何下游消费者（引擎宇宙/短池宇宙均不含）。
    if "--include-bj" not in args:
        _bj = [x for x in lag if str(x[0]).startswith("bj")]
        if _bj:
            lag = [x for x in lag if not str(x[0]).startswith("bj")]
            print(f"  跳过北交所 {len(_bj)} 只（不做北交所；--include-bj 可覆盖）", flush=True)
    # 2026-12-22：data_full 与日历存在市场级历史缺口时，尾日期扫描发现不了（尾日期已是 target）
    # → 全量 TickFlow 全历史回补；并跳过腾讯单日批量通道（否则只补当日一根，缺口仍在）
    gap_heal = False
    if source == "tickflow" and "--no-gap-heal" not in args and calendar_gap_detected(BASE, OUT_DIR, target_date):
        gap_heal = True
        print("⚠️ 检测到 data_full 与交易日历存在历史缺口 → 本轮全量 TickFlow 全历史回补（--no-gap-heal 可关）", flush=True)
        lag = []
        for _f in sorted(OUT_DIR.glob("*.csv")):
            if _f.name.startswith("_") or _f.stat().st_size < 100:
                continue
            _sym = _f.stem
            if _sym.startswith("bj") and "--include-bj" not in args:
                continue
            lag.append((_sym, "", "", tail_date(_f) or ""))
        print(f"  全量回补清单：{len(lag)} 只", flush=True)
    # ⚠ 2026-08-19 修复：新浪源连续多日滞后时全市场滞后来高达数千只——
    #    降级源激活（tx）时默认只补「池内 + 跟踪池（含掉榜）」代码，避免 2 小时全量重拉；
    #    需全量重建请显式 --all
    pools_only = pools_only_mode(args, source)
    if pools_only:
        _psyms = load_pool_codes()
        _before = len(lag)
        lag = [x for x in lag if x[0] in _psyms]
        print(f"  降级源模式：仅补池内+跟踪池 {len(lag)}/{_before} 只（--all 可全量，约 1-2 小时）", flush=True)
    if only == "etf":
        lag = [x for x in lag if x[0].startswith(("sh5", "sz1", "sz15", "sz16"))]
        print(f"  仅 ETF: {len(lag)} 只", flush=True)
    elif only == "stock":
        lag = [x for x in lag if not x[0].startswith(("sh5", "sz1", "sz15", "sz16"))]
        print(f"  仅股票: {len(lag)} 只", flush=True)
    if limit > 0:
        lag = lag[:limit]
        print(f"  限 {limit} 只", flush=True)
    if not lag:
        print("✅ 全部已是最新，无需更新")
        # 无滞后也要跑复权基准漂移检测（fresh 文件除权日假缺口兜底）
        run_rebase_check(target_date, source)
        return
    print(f"滞后清单已存 {LAG_FILE}（含跟踪池掉榜标的——只要在 data_full 就会一并补齐）", flush=True)
    pd.DataFrame(lag, columns=["sym", "name", "src", "tail"]).to_csv(LAG_FILE, index=False)

    # 3-pre. 【2026-09-23 用户批准】批量通道先行（EM clist 持久被拦后的主力补齐路径）
    #   --bulk-source auto|tx|westock（默认 auto：腾讯失败/残缺 → 自动降级 westock CLI）
    #   实现单一来源：腾讯 = backtest/em_tencent_fill.py（--syms-file 限定）；
    #                westock = westock_dump_builder.py + fetch_close_westock.py（复用解析，不重写）
    #   ① 传「过滤后的 lag syms」→ --limit/--only/--pools-only 语义不被绕过（防意外全市场写盘）
    #   ② 收盘硬门由子脚本保证（时间戳==交易日且 ≥15:00）；写盘后回写 manifest（腾讯子脚本自带、westock 由本块补）
    #   ③ 写后重扫 + 剩余走慢通道：批量失败/部分成功都不会让标的静默丢失（--no-bulk 可整体关闭）
    if lag and "--no-bulk" not in args and not gap_heal:
        import subprocess as _sp
        import tempfile as _tfm
        if bulk_source not in ("auto", "tx", "westock"):
            print(f"  ⚠️ 未知 --bulk-source {bulk_source!r} → 回退 auto", flush=True)
            bulk_source = "auto"
        print(f"批量通道（--bulk-source={bulk_source}）：{len(lag)} 只滞后", flush=True)

        # 3-pre-1. 腾讯批量快照（主力：400 码/请求，全市场约 6s）
        if bulk_source in ("auto", "tx"):
            print(f"  腾讯批量（400 码/请求）：{len(lag)} 只", flush=True)
            try:
                _sf = BASE / "_bulk_syms.txt"
                _sf.write_text("\n".join(str(x[0]) for x in lag) + "\n", encoding="utf-8")
                _r = _sp.run([sys.executable, str(BASE / "backtest" / "em_tencent_fill.py"),
                              "--syms-file", str(_sf), "--date", str(target_date)],
                             cwd=str(BASE), capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
                for _ln in ((_r.stdout or "") + (_r.stderr or "")).strip().splitlines()[-4:]:
                    print("  " + _ln, flush=True)
            except Exception as _e:
                print(f"  ⚠️ 腾讯批量异常（软降级）：{type(_e).__name__}: {_e}", flush=True)
            _filled = [x for x in lag if (tail_date(OUT_DIR / f"{x[0]}.csv") or "") >= str(target_date)]
            if _filled:
                lag = [x for x in lag if x not in _filled]
                print(f"  腾讯补齐 {len(_filled)} 只；剩余 {len(lag)} 只", flush=True)
                pd.DataFrame(lag, columns=["sym", "name", "src", "tail"]).to_csv(LAG_FILE, index=False)

        # 3-pre-2. westock CLI 批量（auto 下腾讯失败/残缺时降级；亦可用 --bulk-source westock 显式指定）
        #   路径可被环境变量 WESTOCK_EXE 覆盖（默认 C:\Users\Admin\.local\bin\westock.exe）
        if lag and bulk_source in ("auto", "westock"):
            print(f"  westock 批量（100 码/批次，全量约 2-3 分钟）：{len(lag)} 只", flush=True)
            _wfilled = []
            try:
                _tmpd = Path(_tfm.gettempdir())
                _lagcsv = _tmpd / "wd_bulk_lag.csv"
                _dump = _tmpd / "wd_bulk_dump.json"
                if _dump.exists():
                    _dump.unlink()
                pd.DataFrame(lag, columns=["sym", "name", "src", "tail"]).to_csv(_lagcsv, index=False, header=False)
                _rb = _sp.run([sys.executable, str(BASE / "westock_dump_builder.py"),
                               "--lag-list", str(_lagcsv), "--out", str(_dump)],
                              cwd=str(BASE), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
                for _ln in ((_rb.stdout or "") + (_rb.stderr or "")).strip().splitlines()[-4:]:
                    print("  " + _ln, flush=True)
                if _dump.exists():
                    _rf = _sp.run([sys.executable, str(BASE / "fetch_close_westock.py"), "--dump", str(_dump)],
                                  cwd=str(BASE), capture_output=True, text=True,
                                  encoding="utf-8", errors="replace")
                    for _ln in ((_rf.stdout or "") + (_rf.stderr or "")).strip().splitlines()[-4:]:
                        print("  " + _ln, flush=True)
                _wfilled = [x for x in lag if (tail_date(OUT_DIR / f"{x[0]}.csv") or "") >= str(target_date)]
                if _wfilled:
                    try:
                        DI.update_entries([(x[0], str(target_date), 0) for x in _wfilled])
                    except Exception as _e2:
                        print(f"  ⚠️ manifest 回写失败（软，仅影响下轮滞后判定）：{type(_e2).__name__}: {_e2}", flush=True)
            except Exception as _e:
                print(f"  ⚠️ westock 批量异常（软降级）：{type(_e).__name__}: {_e}", flush=True)
            if _wfilled:
                lag = [x for x in lag if x not in _wfilled]
                print(f"  westock 补齐 {len(_wfilled)} 只；剩余 {len(lag)} 只走慢通道", flush=True)
                pd.DataFrame(lag, columns=["sym", "name", "src", "tail"]).to_csv(LAG_FILE, index=False)
    if not lag:
        print("✅ 全部已是最新（批量通道生效），无需慢通道更新", flush=True)
        run_rebase_check(target_date, source)
        return

    # 3. 更新（2026-09-08：TickFlow 批量 100 只/批 ≈ 8-10 秒；回退源走并行单只）
    if source == "tickflow":
        print(f"TickFlow 批量更新：{len(lag)} 只，按 100 只/批并发", flush=True)
        _syms = [x[0] for x in lag]
        _batches = [_syms[i:i + 100] for i in range(0, len(_syms), 100)]
        fails, ok = [], 0
        FB_OK = []   # 2026-09-23 逐票兜底源成功清单
        _done = 0

        def _tf_work(batch):
            return batch, fetch_tickflow_batch(batch)

        from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
        with ThreadPoolExecutor(max_workers=10) as ex:
            _futs = {ex.submit(_tf_work, b): b for b in _batches}
            for fut in _as_completed(_futs):
                batch = _futs[fut]
                try:
                    _syms_b, res = fut.result()
                    for sym in _syms_b:
                        df = res.get(sym)
                        if df is not None and len(df) > 0:
                            merge_save(sym, df, "")
                            ok += 1
                        else:
                            fails.append((sym, "", "tickflow", "no data"))
                except Exception as e:
                    for sym in batch:
                        fails.append((sym, "", "tickflow", str(e)[:60]))
                _done += 1
                if _done % 5 == 0 or _done == len(_batches):
                    print(f"  [{_done}/{len(_batches)} 批] 成功 {ok} 失败 {len(fails)} 耗时 {time.time()-t0:.0f}s", flush=True)
        pd.DataFrame(fails, columns=["sym", "name", "src", "err"]).to_csv(FAIL_FILE, index=False)
        print(f"✅ 增量更新完成（源 tickflow）：成功 {ok} / 滞后 {len(lag)} / 失败 {len(fails)}，总耗时 {(time.time()-t0)/60:.1f} 分钟", flush=True)
        _flush_index()
        run_rebase_check(target_date, source)
        if fails:
            print(f"失败清单: {FAIL_FILE}（前几个: {[x[0] for x in fails[:5]]}）", flush=True)
        return

    # 3b. 回退源：并行单只更新（2026-09-08 并行化：原串行 7521 只约 88 分钟 → 8 线程约 12-15 分钟；
    #     不同 sym 写不同文件无冲突；--parallel N 可调并发，默认 8）
    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = 8
    if "--parallel" in args:
        try:
            workers = max(1, min(32, int(args[args.index("--parallel") + 1])))
        except Exception:
            workers = 8
    print(f"并行更新：{workers} 线程 × {len(lag)} 只", flush=True)

    def _update_one(item):
        """2026-09-10 吸收 Sequoia-X backfill L218-253 的重试写法：
        单只失败重试 max_retries 次、间隔指数退避（2s/4s/8s），全部失败才计入 fails。
        原实现失败即放弃 → 降级源抖动时会漏掉整批；现由 fetch 层 retries=3 + 本层重试叠加。"""
        sym, _n, _s, _t = item
        last_err = "empty"
        for attempt in range(1, UPD_RETRIES + 1):
            try:
                if source == "sina" and sym.startswith(("sh5", "sz1", "sz15", "sz16")):
                    df = F.fetch_sina_etf(sym)
                else:
                    df = src_fetch(sym)
            except Exception as e:
                last_err = str(e)[:60]
                df = None
            if df is not None and len(df) > 0:
                merge_save(sym, df, "")
                return (sym, str(df["date"].iloc[-1]), None)
            if attempt < UPD_RETRIES:
                F._backoff(attempt)          # 2s/4s/8s 指数退避
        # 2026-09-23 用户要求：主源重试耗尽 → 换备用源再试 2 次（**逐票**兜底，解决单票被主源限流）
        if src_fallback is not None:
            for attempt in range(1, 3):
                try:
                    df = src_fallback(sym)
                except Exception as e:
                    last_err = "fallback:" + str(e)[:50]
                    df = None
                if df is not None and len(df) > 0:
                    merge_save(sym, df, "")
                    FB_OK.append(sym)
                    return (sym, str(df["date"].iloc[-1]), None)
                if attempt < 2:
                    F._backoff(attempt)
        return (sym, None, last_err)

    fails, ok = [], 0
    FB_OK = []   # 2026-09-23 逐票兜底源成功清单
    _lock = __import__("threading").Lock()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_update_one, x): x for x in lag}
        for i, fut in enumerate(as_completed(futs), 1):
            sym, last, err = fut.result()
            if err:
                with _lock:
                    fails.append((sym, "", source, err))
            else:
                with _lock:
                    ok += 1
                if ok % 200 == 0 or i == len(lag):
                    print(f"  [{i}/{len(lag)}] 已更新 {ok} 只（{sym} → {last}）耗时 {time.time()-t0:.0f}s", flush=True)
    pd.DataFrame(fails, columns=["sym", "name", "src", "err"]).to_csv(FAIL_FILE, index=False)
    print(f"✅ 增量更新完成（源 {source} 并行{workers}）：成功 {ok} / 滞后 {len(lag)} / 失败 {len(fails)}，总耗时 {(time.time()-t0)/60:.1f} 分钟", flush=True)
    if FB_OK:
        print(f"   ↻ 逐票兜底源成功 {len(FB_OK)} 只（主源失败 → 备用源；样例 {FB_OK[:5]}）", flush=True)
    _flush_index()
    # 滞后更新完成后：复权基准漂移检测兜底（fresh 文件除权假缺口）
    run_rebase_check(target_date, source)
    if fails:
        print(f"失败清单: {FAIL_FILE}（前几个: {[x[0] for x in fails[:5]]}）", flush=True)
        print("  失败标的若在跟踪池（track_v9 / 短线 track）→ 用 westock 降级补数后重跑 build_dual_system.py", flush=True)


if __name__ == "__main__":
    # ⚠ 2026-09-16 根因修复：本环境下 py_mini_racer（akshare 的 JS 解码依赖）会在解释器退出时
    #   join 其 run_event_loop 线程且无超时 → **进程永不退出**（实测最小复现：仅 MiniRacer()+eval("1+1")
    #   的脚本，退出阶段被 timeout 杀掉 exit=124）。复权检测是唯一使用 MiniRacer 的相位，故 0914/0915/0916
    #   三天日志都停在「复权基准检测完成」后不再推进。→ 所有真实工作落盘后，用 os._exit 直接终结进程。
    _rc = 0
    try:
        main()
    except SystemExit as _e:
        _rc = int(_e.code or 0)
    except Exception:
        import traceback as _tb
        _tb.print_exc()
        _rc = 1
    try:
        sys.stdout.flush()
        sys.stderr.flush()
    except Exception:
        pass
    os._exit(_rc)
