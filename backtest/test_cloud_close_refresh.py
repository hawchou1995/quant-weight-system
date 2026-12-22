"""Regression contracts for the cloud closing data pipeline (no production writes)."""
import contextlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


TX = load("closing_tx", "backtest/em_tencent_fill.py")
INDEX = load("closing_index", "backtest/ensure_index_row.py")
CLOUD = load("closing_cloud", ".github/cloud/cloud_refresh.py")
BREADTH = load("closing_breadth", "build_market_breadth.py")
DAY = "2026-10-13"


class BatchDateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.data = self.base / "data_full"
        self.data.mkdir()
        self.cal = self.base / "index.csv"
        self.cal.write_text("date,open,high,low,close,volume\n2026-10-12,10,11,9,10,100\n", encoding="utf-8")
        self.csv = self.data / "sz000001.csv"
        self.csv.write_text("date,open,high,low,close,volume,amount\n2026-10-12,10,11,9,10,100,1000\n", encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def run_batch(self, timestamp, extra=()):
        quote = (timestamp, 10.0, 11.0, 9.0, 10.5, 100.0, 1050.0)
        with mock.patch.object(TX, "DATA", str(self.data)), mock.patch.object(TX, "CAL", str(self.cal)), \
             mock.patch.object(TX, "DI", None), mock.patch.object(TX, "fetch_tx", return_value={"000001": quote}), \
             mock.patch.object(sys, "argv", ["tx", "--date", DAY, *extra]), contextlib.redirect_stdout(io.StringIO()):
            return TX.main()

    def test_explicit_data_date_ignores_stale_index(self):
        self.assertEqual(self.run_batch("20261013150000"), 0)
        self.assertIn("2026-10-13,", self.csv.read_text(encoding="utf-8"))
        self.assertEqual(TX.trade_day(DAY), DAY)

    def test_intraday_and_stale_quotes_never_write(self):
        original = self.csv.read_bytes()
        for timestamp in ("20261013145959", "20261012161500", "20261014161500", "2026101315"):
            self.run_batch(timestamp)
            self.assertEqual(original, self.csv.read_bytes(), timestamp)

    def test_same_day_replay_is_byte_idempotent(self):
        self.run_batch("20261013150000")
        original = self.csv.read_bytes()
        self.run_batch("20261013161500")
        self.assertEqual(original, self.csv.read_bytes())
        self.assertEqual(self.csv.read_text(encoding="utf-8").count(DAY), 1)

    def test_dry_run_writes_nothing(self):
        original = self.csv.read_bytes()
        self.run_batch("20261013161500", ("--dry",))
        self.assertEqual(original, self.csv.read_bytes())

    def test_future_local_bar_is_not_overwritten(self):
        self.csv.write_text("date,open,high,low,close,volume,amount\n2026-10-14,10,11,9,10,100,1000\n", encoding="utf-8")
        original = self.csv.read_bytes()
        self.run_batch("20261013161500")
        self.assertEqual(original, self.csv.read_bytes())

    def test_bulk_caller_carries_probed_date(self):
        source = (ROOT / "update_daily.py").read_text(encoding="utf-8")
        self.assertIn('"--date", str(target_date)', source)


class IndexDateTests(unittest.TestCase):
    def test_midnight_target_is_actual_requested_bar_and_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "index.csv"
            p.write_text("date,open,high,low,close,volume\n2026-10-12,10,11,9,10,100\n", encoding="utf-8")
            bar = {"date": DAY, "open": 10, "high": 11, "low": 9, "close": 10.5, "vol_hand": 2}
            with mock.patch.dict(os.environ, {"QWS_TARGET_DATE": DAY}), \
                 mock.patch.object(sys, "argv", ["index", "--file", str(p)]), \
                 mock.patch.object(INDEX, "fetch_recent", return_value=({}, "")), \
                 mock.patch.object(INDEX, "fetch_em_bar", return_value=None), \
                 mock.patch.object(INDEX, "fetch_tx_bar", return_value=bar), \
                 mock.patch.object(INDEX, "fetch_sina_bar", return_value=None), \
                 contextlib.redirect_stdout(io.StringIO()):
                for _ in range(2):
                    with self.assertRaises(SystemExit) as ex:
                        INDEX.main()
                    self.assertEqual(ex.exception.code, 0)
            self.assertEqual(p.read_text(encoding="utf-8").count(DAY), 1)
            self.assertTrue(p.read_text(encoding="utf-8").rstrip().endswith("200"))


TFDATES = load("closing_tf_dates", "tickflow_dates.py")


class TickFlowDateTests(unittest.TestCase):
    """2026-12-22：TickFlow 时间戳是北京零点（前一日 16:00 UTC），必须按 UTC+8 取日期。

    旧实现（pd.Timestamp(t, unit="ms") / datetime.fromtimestamp(t/1000)）在 UTC runner 上
    把 2026-12-21 标成 2026-12-20 → 探样判滞后 → 降级源只补池内 → universe_cal 0/20 拒推。
    """

    def test_beijing_midnight_timestamps_map_to_trade_date(self):
        # 2026-12-22 实测 API：600000.SH 末 5 根为 12-15..12-21，时间戳均落在北京零点。
        self.assertEqual(TFDATES.ms_to_cst_date(1797264000000), "2026-12-15")
        self.assertEqual(TFDATES.ms_to_cst_date(1797782400000), "2026-12-21")

    def test_both_tickflow_fetchers_share_cst_conversion(self):
        ud = (ROOT / "update_daily.py").read_text(encoding="utf-8")
        tf = (ROOT / "tickflow_update.py").read_text(encoding="utf-8")
        self.assertIn('ms_to_cst_date(t) for t in d["timestamp"]', ud)
        self.assertNotIn('pd.Timestamp(t, unit="ms")', ud)
        self.assertIn("dt = ms_to_cst_date(t)", tf)
        self.assertNotIn("datetime.fromtimestamp(t / 1000)", tf)


class GapHealTests(unittest.TestCase):
    """2026-12-22：尾日期新鲜但历史缺口的 data_full 要被识别（否则只靠腾讯补当日一根，缺口永存）。"""

    @classmethod
    def setUpClass(cls):
        stub = None
        try:
            import akshare  # noqa: F401
        except Exception:
            stub = sys.modules.get("akshare")
            sys.modules["akshare"] = mock.MagicMock()
        try:
            cls.ud = load("closing_update_daily", "update_daily.py")
        finally:
            if stub is None and "akshare" in sys.modules and isinstance(sys.modules["akshare"], mock.MagicMock):
                sys.modules.pop("akshare", None)

    def _mk(self, td, drop=None):
        base = Path(td)
        data = base / "data_full"
        data.mkdir()
        days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
        (base / "index_000300.csv").write_text(
            "date,open,high,low,close,volume\n" + "\n".join(f"{d},1,1,1,1,1" for d in days) + "\n", encoding="utf-8")
        for s in ("sh600000", "sh600001", "sh600002", "sh600003"):
            rows = [d for d in days if not (drop and s in drop and d in drop[s])]
            (data / f"{s}.csv").write_text(
                "date,open,high,low,close,volume,amount\n" + "\n".join(f"{d},1,1,1,1,1,1" for d in rows) + "\n",
                encoding="utf-8")
        return base, data

    def test_clean_data_has_no_gap(self):
        with tempfile.TemporaryDirectory() as td:
            base, data = self._mk(td)
            self.assertFalse(self.ud.calendar_gap_detected(base, data, "2026-12-04"))

    def test_market_wide_missing_day_is_detected(self):
        with tempfile.TemporaryDirectory() as td:
            base, data = self._mk(td, drop={s: {"2026-12-02"} for s in ("sh600000", "sh600001", "sh600002")})
            self.assertTrue(self.ud.calendar_gap_detected(base, data, "2026-12-04"))

    def test_single_suspended_stock_is_not_a_gap(self):
        with tempfile.TemporaryDirectory() as td:
            base, data = self._mk(td, drop={"sh600000": {"2026-12-02"}})
            self.assertFalse(self.ud.calendar_gap_detected(base, data, "2026-12-04"))

    def test_tx_fallback_covers_whole_market_when_bulk_enabled(self):
        # TickFlow 盘后延迟时回退 tx：批量通道可用 → 不限池（全市场补当日）；只有显式限池或 --no-bulk 才限池
        self.assertFalse(self.ud.pools_only_mode([], "tx"))
        self.assertTrue(self.ud.pools_only_mode(["--no-bulk"], "tx"))
        self.assertFalse(self.ud.pools_only_mode(["--all"], "tx"))
        self.assertFalse(self.ud.pools_only_mode([], "tickflow"))
        self.assertTrue(self.ud.pools_only_mode(["--pools-only"], "sina"))


class CloudContractTests(unittest.TestCase):
    def test_legacy_cache_restore_and_save_layout_are_compatible(self):
        doc = yaml.safe_load((ROOT / ".github/workflows/close_refresh_cloud.yml").read_text(encoding="utf-8"))
        steps = doc["jobs"]["refresh"]["steps"]
        old = ["data_full", "data_hist", "fund_nav_cache", "data_fundamental", "backtest/a5_experiment"]
        restore = next(s for s in steps if s.get("id") == "cache")
        save = next(s for s in steps if s.get("name") == "保存数据缓存")
        self.assertEqual(restore["with"]["path"].split(), old)
        self.assertEqual(save["with"]["path"].split(), old)
        state_restore = next(s for s in steps if s.get("id") == "state_cache")
        self.assertNotIn("data_full", state_restore["with"]["path"])

    def test_new_production_data_are_hard_freshness_anchors(self):
        self.assertIn("a5_pool.js", CLOUD.G2_FILES)
        self.assertIn("market_breadth.js", CLOUD.G2_FILES)

    def test_breadth_generation_precedes_html_and_retired_views_are_absent(self):
        chain = (ROOT / "daily_refresh.py").read_text(encoding="utf-8")
        self.assertLess(chain.index('["build_market_breadth.py"'), chain.index('["build_dual_system.py"]'))
        src = (ROOT / "build_dual_system.py").read_text(encoding="utf-8")
        view = src[src.index("SHORT_VIEW_HTML ="):src.index("def qlch_live_payload")]
        for key, label in (("st-hpdk", "缩量超跌"), ("st-a5", "A5 实验盘")):
            self.assertNotIn(f'("{key}", "{label}")', view)
            self.assertNotIn(f'subview("{key}"', view)
        nav_start = src.index("window.ENH.nav = [")
        nav_end = src.index("];", nav_start)
        nav = src[nav_start:nav_end]
        self.assertNotIn('["hpdk-card","缩量超跌"]', nav)
        self.assertNotIn('["card-a5-current","A5 实验盘"]', nav)
        self.assertIn("def hpdk_card()", src)

    def test_cloud_probe_assembles_filtered_pool_and_both_dashboard_mirrors(self):
        import json

        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            repo.mkdir()
            stage = repo / "_cloud_dist"
            note = ("普通 ST、*ST、当前名称含‘退’已在共振计数前过滤；标签源 "
                    "data_full_names.json（名称快照截至 2026-08-17），非历史点时状态。")
            payload = {
                "as_of": DAY, "pool": [], "last_trigger_pool": {"entries": []}, "details": {},
                "classification_filter": {
                    "version": CLOUD.SENTINEL_FILTER_VERSION,
                    "source": CLOUD.SENTINEL_FILTER_SOURCE,
                    "source_snapshot_as_of": CLOUD.SENTINEL_FILTER_SNAPSHOT_AS_OF,
                    "source_sha256": "b" * 64, "point_in_time": False,
                    "applied_before_signal_count": True,
                    "unclassified_name_count": 0,
                    "rules": dict(CLOUD.SENTINEL_FILTER_RULES), "display_note": note,
                },
            }
            for name in CLOUD.SYNC:
                path = repo / name
                if name == "sentinel_pool.js":
                    content = "window.SENTINEL_POOL = " + json.dumps(payload, ensure_ascii=False) + ";"
                else:
                    content = json.dumps({"as_of": DAY})
                path.write_text(content, encoding="utf-8")
            html = ('<title>标的监控看板（数据截至 %s）</title>'
                    '<script src="enhanced_data.js"></script>'
                    '<div class="sub sentinel-name-filter-note" data-name-filter-version="%s">%s</div>'
                    % (DAY, CLOUD.SENTINEL_FILTER_VERSION, note))
            (repo / CLOUD.HTML).write_text(html, encoding="utf-8")
            (repo / "index_000300.csv").write_text("date,close\n%s,100\n" % DAY, encoding="utf-8")
            argv = ["cloud_refresh.py", "--mode", "probe", "--expect-as-of", DAY, "--no-live-check"]
            with (mock.patch.object(CLOUD, "REPO", repo),
                  mock.patch.object(CLOUD, "STAGING", stage),
                  mock.patch.object(CLOUD, "today_cn", return_value=DAY),
                  mock.patch.object(CLOUD, "latest_closed_weekday", return_value=DAY),
                  mock.patch.object(CLOUD, "CHAIN_RC", None),
                  mock.patch.object(sys, "argv", argv),
                  contextlib.redirect_stdout(io.StringIO())):
                self.assertEqual(CLOUD.main(), 0)
            self.assertTrue((stage / "sentinel_pool.js").is_file())
            self.assertTrue((stage / "dual_system.html").is_file())
            self.assertTrue((stage / "index.html").is_file())
            self.assertEqual((stage / "dual_system.html").read_bytes(), (stage / "index.html").read_bytes())
            manifest = json.loads((stage / "_cloud_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest["status"], "published-candidate")
            self.assertTrue({"sentinel_pool.js", "dual_system.html", "index.html"}.issubset(
                {item["name"] for item in manifest["files"]}))

    def test_timeout_stops_descendant_writes(self):
        with tempfile.TemporaryDirectory() as td:
            heartbeat = Path(td) / "heartbeat.txt"
            writer = "import time,sys; f=open(sys.argv[1],'a');\nwhile True: f.write('x'); f.flush(); time.sleep(.05)"
            parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); time.sleep(60)"
            with self.assertRaises(subprocess.TimeoutExpired):
                CLOUD.run_process_tree([sys.executable, "-c", parent, writer, str(heartbeat)], cwd=td, env=os.environ.copy(), timeout=2)
            self.assertTrue(heartbeat.exists())
            before = heartbeat.stat().st_size
            time.sleep(.4)
            self.assertEqual(before, heartbeat.stat().st_size)

    def test_midnight_expected_day_stays_latest_closed_session(self):
        from datetime import datetime, timezone, timedelta
        zone = timezone(timedelta(hours=8))
        self.assertEqual(CLOUD.latest_closed_weekday(datetime(2026, 10, 14, 1, tzinfo=zone)), DAY)
        self.assertEqual(CLOUD.latest_closed_weekday(datetime(2026, 10, 14, 15, tzinfo=zone)), "2026-10-14")

    def test_delayed_rt_job_does_not_roll_closing_files_back(self):
        guard = load("rt_guard", ".github/cloud/guard_rt_publish.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in guard.FILES:
                (root / name).write_bytes(b'{"as_of":"2026-10-12"}')
            output = root / "staging"
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(guard.stage(root, output, lambda name: b'{"as_of":"2026-10-13"}'), [])
            self.assertEqual(list(output.iterdir()), [])
            for name in guard.FILES:
                (root / name).write_bytes(b'{"as_of":"2026-10-13"}')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(len(guard.stage(root, output, lambda name: b'{"as_of":"2026-10-13"}')), 3)

    def test_rt_publication_fails_closed_when_live_date_unverifiable(self):
        guard = load("rt_guard_failure", ".github/cloud/guard_rt_publish.py")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in guard.FILES:
                (root / name).write_bytes(b'{"as_of":"2026-10-13"}')
            with self.assertRaises(ValueError):
                guard.stage(root, root / "staging", lambda name: b'not dated')


    @unittest.skipIf(os.name == "nt", "POSIX process group contract exercised by cloud Linux runner")
    def test_normal_parent_exit_also_cleans_lingering_descendants(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "child.txt"
            writer = "import time,sys; f=open(sys.argv[1],'a');\nwhile True: f.write('x'); f.flush(); time.sleep(.05)"
            parent = "import subprocess,sys,time; subprocess.Popen([sys.executable,'-c',sys.argv[1],sys.argv[2]]); time.sleep(.5)"
            self.assertEqual(CLOUD.run_process_tree([sys.executable, "-c", parent, writer, str(p)], cwd=td, env=os.environ.copy(), timeout=5), 0)
            before = p.stat().st_size
            time.sleep(.3)
            self.assertEqual(before, p.stat().st_size)


class ProductionViewTests(unittest.TestCase):
    def test_a5_projection_uses_real_date_prices_and_escapes_names(self):
        import ast
        src = (ROOT / "build_dual_system.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        names = {"asof_badge", "_a5_tbl_full", "a5_current_card"}
        nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        scope = {"A5": {"as_of": DAY, "watchlist": [], "positions": [
            {"code": "sz000001", "name": "<unsafe>", "entry_date": DAY, "entry_px": 11.57}],
            "closed": [], "stats": {"nav": 0.76}}}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), "projection", "exec"), scope)
        html = scope["a5_current_card"]()
        self.assertIn("数据截至 " + DAY, html)
        self.assertIn("11.57", html)
        self.assertIn("&lt;unsafe&gt;", html)
        self.assertNotIn("<unsafe>", html)
        self.assertIn('id="card-a5-current"', html)
        self.assertEqual(html.count("<div"), html.count("</div>"))

    def test_retired_short_strategy_views_are_not_registered(self):
        src = (ROOT / "build_dual_system.py").read_text(encoding="utf-8")
        view = src[src.index("SHORT_VIEW_HTML ="):src.index("def qlch_live_payload")]
        for key, label in (("st-hpdk", "缩量超跌"), ("st-a5", "A5 实验盘")):
            self.assertNotIn(f'("{key}", "{label}")', view)
            self.assertNotIn(f'subview("{key}"', view)
        nav_start = src.index("window.ENH.nav = [")
        nav_end = src.index("];", nav_start)
        nav = src[nav_start:nav_end]
        self.assertNotIn('"hpdk-card","缩量超跌"', nav)
        self.assertNotIn('"card-a5-current","A5 实验盘"', nav)

    def test_cloud_retired_view_guard_fails_closed(self):
        cloud_source = (ROOT / ".github/cloud/cloud_refresh.py").read_text(encoding="utf-8")
        guard_at = cloud_source.index("check_retired_short_views((REPO / HTML)")
        stage_at = cloud_source.index("# ---------- 5 组装 staging")
        self.assertLess(guard_at, stage_at)
        self.assertIn('emit(publish="false", status="retired-short-ui-present"', cloud_source)
        clean = '<button data-sub="st-qlch"></button><div id="sv-st-qlch"></div>'
        CLOUD.check_retired_short_views(clean)
        stale = '<button data-sub="st-hpdk"></button><section id="sv-st-a5"></section>'
        with self.assertRaisesRegex(ValueError, "st-hpdk, st-a5"):
            CLOUD.check_retired_short_views(stale)

    def test_sentinel_pool_is_hard_synced_and_filter_gate_precedes_staging(self):
        cloud_source = (ROOT / ".github/cloud/cloud_refresh.py").read_text(encoding="utf-8")
        self.assertIn("sentinel_pool.js", CLOUD.SYNC)
        self.assertNotIn("sentinel_pool.js", CLOUD.SYNC_SOFT)
        self.assertIn("sentinel_track.js", CLOUD.SYNC_SOFT)
        guard_at = cloud_source.index("check_sentinel_filter_contract(\n            (REPO / \"sentinel_pool.js\")")
        stage_at = cloud_source.index("# ---------- 5 组装 staging")
        self.assertLess(guard_at, stage_at)

    def test_sentinel_filter_gate_accepts_clean_pool_and_rejects_stale_or_leaking_pool(self):
        import copy
        import json

        note = ("普通 ST、*ST、当前名称含‘退’已在共振计数前过滤；标签源 "
                "data_full_names.json（名称快照截至 2026-08-17），非历史点时状态。")
        payload = {
            "as_of": DAY,
            "classification_filter": {
                "version": CLOUD.SENTINEL_FILTER_VERSION,
                "source": CLOUD.SENTINEL_FILTER_SOURCE,
                "source_snapshot_as_of": CLOUD.SENTINEL_FILTER_SNAPSHOT_AS_OF,
                "source_sha256": "a" * 64,
                "point_in_time": False,
                "applied_before_signal_count": True,
                "unclassified_name_count": 0,
                "rules": dict(CLOUD.SENTINEL_FILTER_RULES),
                "display_note": note,
            },
            "pool": [{"code": "sz000001", "name": "平安银行"}],
            "last_trigger_pool": {"entries": []},
            "details": {"sz000001": {"code": "sz000001", "name": "平安银行"}},
        }
        html = ('<div class="sub sentinel-name-filter-note" '
                'data-name-filter-version="%s">%s</div>'
                % (CLOUD.SENTINEL_FILTER_VERSION, note))
        text = "window.SENTINEL_POOL = " + json.dumps(payload, ensure_ascii=False) + ";"
        self.assertEqual(CLOUD.check_sentinel_filter_contract(text, html)["as_of"], DAY)

        stale = copy.deepcopy(payload)
        stale["classification_filter"]["point_in_time"] = True
        with self.assertRaisesRegex(ValueError, "point_in_time"):
            CLOUD.check_sentinel_filter_contract(
                "window.SENTINEL_POOL = " + json.dumps(stale, ensure_ascii=False) + ";", html)

        unknown = copy.deepcopy(payload)
        unknown["classification_filter"]["unclassified_name_count"] = 1
        with self.assertRaisesRegex(ValueError, "unclassified_name_count"):
            CLOUD.check_sentinel_filter_contract(
                "window.SENTINEL_POOL = " + json.dumps(unknown, ensure_ascii=False) + ";", html)

        leaking = copy.deepcopy(payload)
        leaking["pool"].append({"code": "sh603021", "name": "＊ ST华鹏"})
        with self.assertRaisesRegex(ValueError, "contains filtered name"):
            CLOUD.check_sentinel_filter_contract(
                "window.SENTINEL_POOL = " + json.dumps(leaking, ensure_ascii=False) + ";", html)

    def test_checked_in_sentinel_pool_and_dashboard_match_filter_contract(self):
        pool_text = (ROOT / "sentinel_pool.js").read_text(encoding="utf-8")
        dual = (ROOT / "dual_system.html").read_text(encoding="utf-8")
        index_bytes = (ROOT / "index.html").read_bytes()
        self.assertEqual((ROOT / "dual_system.html").read_bytes(), index_bytes)
        payload = CLOUD.check_sentinel_filter_contract(pool_text, dual)
        self.assertGreater(payload["classification_filter"]["excluded_union"], 0)
        self.assertIn("sentinel-name-filter-note", dual)
        self.assertIn(payload["classification_filter"]["display_note"], dual)

    def test_closed_breadth_view_does_not_mix_stale_live_pools(self):
        program = r'''
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const source=fs.readFileSync(process.argv[1],'utf8');
const part=source.slice(source.indexOf('function sentimentLevel('),source.indexOf('function renderIndices('));
const node={innerHTML:''};
const context={MB:{latest:{red:2790,green:2267,flat:167,limit_up:70,limit_down:10,broken_limit:22}},
 state:{breadth:{red:1,green:2,flat:3},pools:{limit_up:67,limit_down:8,broken_limit:19}},
 $:()=>node,isTrading:()=>false,fmtYi:String,fmtNum:String};
vm.runInNewContext(part+';renderSummary();',context);
assert(node.innerHTML.includes('2790'));assert(node.innerHTML.includes('2267'));
assert(node.innerHTML.includes('>70<'));assert(node.innerHTML.includes('>10<'));
console.log('CLOSED_BREADTH_RENDER_PASS');
'''
        result = subprocess.run(["node", "-e", program, str(ROOT / "market_weather.js")], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CLOSED_BREADTH_RENDER_PASS", result.stdout)


class BreadthDateTests(unittest.TestCase):
    def test_quote_day_not_wall_clock_day_is_published(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "breadth.js"
            summary = {"generated_at": DAY + " 16:15:00", "quote_count": 5000, "red": 2000, "green": 2900, "flat": 100}
            with mock.patch.object(BREADTH, "fetch_breadth_snapshot", return_value=summary), \
                 mock.patch.object(BREADTH, "compute_lianban", return_value={"lianban_max": 0, "lianban_count": 0, "lianban_top": []}):
                BREADTH.run_once(p, False, expect_as_of=DAY, close_only=True)
            payload = BREADTH.load_existing(p)
            self.assertEqual(payload["date"], DAY)
            self.assertEqual(payload["meta"]["as_of"], DAY)
            self.assertEqual(payload["latest"]["red"], 2000)

    def test_stale_or_empty_summary_never_relabels_old_prices(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "breadth.js"
            p.write_text("old", encoding="utf-8")
            for summary in ({"quote_count": 0}, {"quote_count": 5000, "generated_at": "2026-10-12 16:15:00"}):
                with mock.patch.object(BREADTH, "fetch_breadth_snapshot", return_value=summary):
                    with self.assertRaises(ValueError):
                        BREADTH.run_once(p, False, expect_as_of=DAY, close_only=True)
                self.assertEqual(p.read_text(encoding="utf-8"), "old")


class HPDKProjectionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.paper = load("closing_hpdk_paper", "backtest/hengpan_fangliang_dikai_0925/hpdk_paper.py")

    def setUp(self):
        import numpy as np
        self.np = np
        self.cal = ["2026-10-%02d" % i for i in range(1, 9)]
        self.F = {k: np.full((8, 1), 100.0, dtype=np.float32) for k in ("O", "H", "L", "C", "V", "A")}
        self.P = {"TP": 0.02, "COST_SIDE": 0.000346, "WORST_CASE_WIPEOUT": True}

    def assert_frozen_equivalent(self, cal=None, F=None):
        import textwrap
        cal, F = cal or self.cal, F or self.F
        source = (ROOT / "backtest/hengpan_fangliang_dikai_0925/oos_run.py").read_text(encoding="utf-8")
        start = source.index("            ex_t = t+2")
        stop = source.index("            have.add", start)
        block = textwrap.dedent(source[start:stop])
        ns = {"np": self.np, "P": self.P, "cal": cal, "T": len(cal), "t": 0, "j": 0,
              "entry": F["O"][1, 0], "O": F["O"], "H": F["H"], "C": F["C"],
              "g": 0.0, "sym": "sz000001", "settled": [], "n_pending": 0, "_ret_of": lambda entry, px: 0.0}
        exec(compile("for _once in [0]:\n" + textwrap.indent(block, "    "), "<frozen-oos-exit>", "exec"), ns)
        if ns["settled"]:
            rec = ns["settled"][0]
            expected = (rec["exit_date"], rec["exit_px"], rec["exit_flag"], rec["tp_hit"])
        else:
            expected = (None, None, 0, 0)
        actual = self.paper.frozen_exit(cal, F, 0, 0, self.P)
        self.assertEqual(actual, expected)
        return actual

    def test_open_above_tp_uses_real_open(self):
        self.F["O"][2, 0], self.F["H"][2, 0] = 104, 105
        self.assertEqual(self.assert_frozen_equivalent()[1:], (104.0, 0, 1))

    def test_intraday_tp_uses_frozen_target(self):
        self.F["H"][2, 0] = 104
        self.assertEqual(self.assert_frozen_equivalent()[1:], (102.0, 0, 1))

    def test_no_tp_uses_t_plus_two_close(self):
        self.F["C"][2, 0] = 99
        self.assertEqual(self.assert_frozen_equivalent()[1:], (99.0, 0, 0))

    def test_suspended_exit_uses_frozen_five_day_window(self):
        self.F["C"][2:4, 0] = 0
        self.F["C"][4, 0] = 98
        self.assertEqual(self.assert_frozen_equivalent(), (self.cal[4], 98.0, 1, 0))

    def test_wipeout_is_not_omitted_by_truthiness(self):
        self.F["C"][2:, 0] = 0
        self.assertEqual(self.assert_frozen_equivalent()[1:], (0.0, 2, 0))
        src = (ROOT / "backtest/hengpan_fangliang_dikai_0925/hpdk_paper.py").read_text(encoding="utf-8")
        self.assertIn('p.get("exit_px") is not None', src)

    def test_unclosed_future_bars_remain_unpriced(self):
        self.assertEqual(self.assert_frozen_equivalent(self.cal[:2], {k: v[:2] for k, v in self.F.items()}), (None, None, 0, 0))

    def test_buy_day_high_cannot_trigger_t_plus_one_sale(self):
        self.F["H"][1, 0] = 150
        self.F["C"][2, 0] = 99
        self.assertEqual(self.assert_frozen_equivalent()[1:], (99.0, 0, 0))

    def run_small_projection(self, tamper=None):
        import json
        from types import SimpleNamespace
        cal = ["2026-09-%02d" % i for i in range(1, 31)]
        sym, t = "sz000001", 25
        F = {k: self.np.full((30, 1), 100.0, dtype=self.np.float32) for k in ("O", "H", "L", "C", "V", "A")}
        F["A"][:] = 3e7
        F["O"][26, 0], F["O"][27, 0], F["H"][27, 0] = 98, 99, 104
        P = dict(self.P, SHADOW_START=cal[t], P1=0.01, P2=0.03, K=10)
        ex_date, px, flag, hit = self.paper.frozen_exit(cal, F, t, 0, P)
        led = {"signal_date": cal[t], "sym": sym, "entry_date": cal[t + 1], "entry_open": 98.0,
               "exit_date": ex_date, "exit_px": px, "exit_flag": flag, "tp_hit": hit}
        if tamper == "price":
            led["exit_px"] += 1
        elif tamper == "date":
            led["exit_date"] = cal[t + 3]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "ledger"
            out.mkdir()
            (root / "data_full_names.json").write_text(json.dumps({sym: "fixture"}), encoding="utf-8")
            uni = root / "universe.json"
            uni.write_text(json.dumps({"universe": [{"sym": sym}]}), encoding="utf-8")
            (out / "oos_trades.jsonl").write_text(json.dumps(led) + "\n", encoding="utf-8")
            mod = SimpleNamespace(P=P, FROZEN_SHA="unchanged-frozen-source", load_universe=lambda: (cal, [sym], []))
            with mock.patch.object(self.paper, "R", root), mock.patch.object(self.paper, "OUT", out), \
                 mock.patch.object(self.paper, "UNI", uni), mock.patch.object(self.paper, "load_mod", return_value=mod), \
                 mock.patch.object(self.paper, "get_panel", return_value=(cal, [sym], F)), \
                 mock.patch.object(self.paper, "allpicks", return_value={cal[t]: [sym]}), \
                 mock.patch.object(sys, "argv", ["paper", "--cache", td, "--outdir", td]), \
                 contextlib.redirect_stdout(io.StringIO()):
                rc = self.paper.main()
            payload = json.loads((root / "hpdk_paper.json").read_text(encoding="utf-8"))
        return rc, payload

    def test_matching_projection_passes_and_keeps_future_pending(self):
        rc, payload = self.run_small_projection()
        self.assertEqual(rc, 0)
        self.assertEqual(payload["reconcile"]["mismatches"], [])
        self.assertEqual(payload["account"]["n_settled"], 1)
        self.assertTrue(any(x["state"] == "待判定" for x in payload["track"]))

    def test_price_mismatch_still_fails_closed(self):
        rc, payload = self.run_small_projection("price")
        self.assertEqual(rc, 3)
        self.assertTrue(payload["reconcile"]["mismatches"])

    def test_exit_date_mismatch_still_fails_closed(self):
        rc, payload = self.run_small_projection("date")
        self.assertEqual(rc, 3)
        self.assertTrue(payload["reconcile"]["mismatches"])


if __name__ == "__main__":
    unittest.main()
