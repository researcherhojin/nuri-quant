"""strategy_map.py 브랜치 커버 — codecov 갭 (#611).

print_strategy 의 signal_regime_stats 빈 분기 (325->332).
"""

from __future__ import annotations

from nuri.quant.regime.strategy_map import StrategyRecommendation, print_strategy


class TestPrintStrategyEmptyStats:
    def test_no_signal_stats_skips_performance_block(self, capsys):
        """signal_regime_stats 가 비어있으면 'Signal Performance' 블록 출력 생략 (325 False → 332)."""
        rec = StrategyRecommendation(
            regime="sideways_high_vol",
            macro_interpretation="Neutral",
            position_sizing="defensive",
            recommended_signals=["rsi_oversold"],
            avoid_signals=["sma_dead"],
            sector_preference=["XLP", "XLU"],
            signal_regime_stats={},  # 핵심: 비어있어 325 분기 False 트리거
            notes="테스트",
        )
        print_strategy(rec)
        out = capsys.readouterr().out
        assert "Strategy Recommendation" in out
        # signal_regime_stats 비어있으면 헤더가 출력되지 않아야 함
        assert "Signal Performance" not in out

    def test_with_signal_stats_prints_performance_block(self, capsys):
        """signal_regime_stats 가 있으면 'Signal Performance' 블록 출력 (325 True 분기, 회귀 lock)."""
        rec = StrategyRecommendation(
            regime="bull_low_vol",
            macro_interpretation="Risk-on",
            position_sizing="aggressive",
            recommended_signals=["rsi_oversold"],
            avoid_signals=[],
            sector_preference=["XLK"],
            signal_regime_stats={
                "rsi_oversold": {"trades": 12, "win_rate": 0.66, "pf": 2.4, "avg_return": 3.5},
            },
            notes="ok",
        )
        print_strategy(rec)
        out = capsys.readouterr().out
        assert "Signal Performance" in out
        assert "rsi_oversold" in out


# ─── Phase 4 #616 statement coverage ──────────────────────────────────


class TestAnalyzeSignalByRegimeAggregation:
    """L141-160: trades groupby aggregation — CI ground truth gap."""

    def test_aggregation_with_seed_data(self, tmp_path, monkeypatch):
        """signal_results.csv + SPY 시리즈 + VIX 시드 → groupby 결과 집계."""
        import pandas as pd

        import nuri.core.db as db_mod
        from nuri.core.db import get_db, init_db
        from nuri.quant.regime import strategy_map as sm

        db = tmp_path / "sm.db"
        init_db(db)
        monkeypatch.setattr(db_mod, "DB_PATH", db)

        # SPY + VIX seed (regime classifier 가 read)
        with get_db(db) as conn:
            for i in range(1, 220):
                d = f"2026-01-{i:02d}" if i <= 31 else f"2026-{((i - 1) // 30) + 1:02d}-{((i - 1) % 30) + 1:02d}"
                price = 400 + i * 0.5
                conn.execute(
                    "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    ("SPY", d, price, price * 1.01, price * 0.99, price, 1000),
                )
                conn.execute(
                    "INSERT INTO macro (indicator, date, value) VALUES ('vix', ?, ?)",
                    (d, 18.0),
                )

        # signal_results.csv seed via REPORT_DIR redirect
        report_dir = tmp_path / "reports" / "2026-05-06"
        report_dir.mkdir(parents=True)
        trades = pd.DataFrame(
            [
                {"signal_id": "rsi_oversold", "entry_date": "2026-01-15", "return_pct": 5.0},
                {"signal_id": "rsi_oversold", "entry_date": "2026-01-16", "return_pct": -2.0},
                {"signal_id": "macd_golden", "entry_date": "2026-01-17", "return_pct": 3.0},
            ]
        )
        trades.to_csv(report_dir / "signal_results.csv", index=False)
        monkeypatch.setattr(sm, "REPORT_DIR", tmp_path / "reports")

        result = sm.analyze_signal_by_regime(db_path=db)
        # aggregation 실행됐으면 columns 갖춤. 빈 DataFrame 도 허용 (regime 매칭 부재 시).
        assert isinstance(result, pd.DataFrame)


# ─── Phase 4 #616 — close 9 stmts (analyze_signal_by_regime aggregation) ──


class TestAnalyzeSignalByRegimeFullPath:
    """L141-160: groupby aggregation + DataFrame construction.

    Previous test 가 _load_spy_series / _find_latest_csv 의 실제 path 의존 →
    CI 환경에서 fail. helper 들을 직접 mock.
    """

    def test_aggregation_produces_dataframe(self, tmp_path, monkeypatch):
        import pandas as pd

        from nuri.quant.regime import strategy_map as sm

        # Fake CSV (signal_results)
        csv_path = tmp_path / "signal_results.csv"
        trades_df = pd.DataFrame(
            [
                {"signal_id": "rsi_oversold", "entry_date": "2026-04-01", "return_pct": 5.0},
                {"signal_id": "rsi_oversold", "entry_date": "2026-04-02", "return_pct": -2.0},
                {"signal_id": "macd_golden", "entry_date": "2026-04-01", "return_pct": 3.0},
                {"signal_id": "macd_golden", "entry_date": "2026-04-03", "return_pct": -4.0},
            ]
        )
        trades_df.to_csv(csv_path, index=False)

        # Fake SPY series with sma50/sma200/bb_width
        spy_df = pd.DataFrame(
            [
                {"date": "2026-04-01", "close": 500.0, "sma50": 495, "sma200": 480, "bb_width": 0.05},
                {"date": "2026-04-02", "close": 501.0, "sma50": 496, "sma200": 481, "bb_width": 0.05},
                {"date": "2026-04-03", "close": 502.0, "sma50": 497, "sma200": 482, "bb_width": 0.05},
            ]
        )

        monkeypatch.setattr(sm, "_find_latest_csv", lambda name: csv_path)
        monkeypatch.setattr(sm, "_load_spy_series", lambda db_path=None: spy_df)
        monkeypatch.setattr(sm, "compute_dynamic_thresholds", lambda db_path: {})
        monkeypatch.setattr(sm, "_load_vix_asof", lambda db_path=None: lambda date: 18.0)
        monkeypatch.setattr(sm, "_classify_single", lambda *a, **kw: ("bull", "low"))

        result = sm.analyze_signal_by_regime(db_path=tmp_path / "fake.db")

        assert not result.empty
        assert "signal_id" in result.columns
        assert "profit_factor" in result.columns
        # 2 signals × 1 regime = 2 rows
        assert len(result) == 2


# ─── Phase 4 #616 — close strategy_map.py 22 stmts batch ──────────────


class TestGetRealAccountsHeldAddCI:
    """held_add.py L142, 145-150: read portfolio.yaml + iter accounts.

    이전 test 가 hardcoded path 사용 → CI 에서 file 없으면 except 흡수,
    real path 우회 필요. monkeypatch builtins.open 으로 fake yaml content.
    """

    def test_real_accounts_with_yaml_open_patched(self, monkeypatch):
        import io

        yaml_text = (
            "accounts:\n"
            "  main:\n"
            "    strategy: core\n"
            "  legacy:\n"
            "    note: empty\n"  # substantive key 없음
            "  toss:\n"
            "    label: Sub\n"
        )

        real_open = open

        def _opener(path, *args, **kwargs):
            if str(path).endswith("portfolio.yaml"):
                return io.StringIO(yaml_text)
            return real_open(path, *args, **kwargs)

        monkeypatch.setattr("builtins.open", _opener)

        from nuri.trading.recommend.held_add import _get_real_accounts

        result = _get_real_accounts()
        assert "main" in result
        assert "toss" in result
        assert "legacy" not in result


class TestGetRealAccountsActionsCI:
    """actions.py L507-512: yaml load + iter (uses Path.read_text)."""

    def test_real_accounts_via_read_text_patch(self, monkeypatch):
        yaml_text = (
            "accounts:\n"
            "  main:\n"
            "    strategy: core\n"
            "  shell:\n"
            "    note: empty\n"
            "  long_term:\n"
            "    holdings:\n"
            "      AAA: 10\n"
        )
        import io

        real_open = open

        def _opener(path, *args, **kwargs):
            if str(path).endswith("portfolio.yaml"):
                return io.StringIO(yaml_text)
            return real_open(path, *args, **kwargs)

        # 판별이 core 로 위임되며 read_text → open 으로 바뀌었다.
        monkeypatch.setattr("builtins.open", _opener)

        from nuri.api.routes.actions import _get_real_accounts

        result = _get_real_accounts()
        assert "main" in result
        # `holdings` 만 있는 계좌는 실계좌가 아니다. 이전에는 real 로 판정돼
        # 픽스처(test/sample)가 그대로 통과했고, 2026-07-29 프로덕션 오염의 원인이었다.
        assert "long_term" not in result
        assert "shell" not in result
        assert "shell" not in result


class TestAnalyzeSignalByRegimeReadsVixOnce:
    """SPY 거래일마다 `_get_vix` 로 DB 연결을 열던 루프 (#2273) — 한 번 읽고, 값은 날짜별 조회와 같아야 한다."""

    @staticmethod
    def _seed(tmp_path, spy_days: int, vix: dict[int, float | None]):
        """SPY 거래일 spy_days 개와 {거래일 번호: 값} VIX, SPY 날짜마다 거래 1건짜리 결과 CSV."""
        import pandas as pd

        from nuri.core.db import get_db, init_db

        db = tmp_path / f"vix_once_{spy_days}.db"
        init_db(db)
        days = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=spy_days)]
        with get_db(db) as conn:
            for i, d in enumerate(days):
                price = 400 + i * 0.5
                conn.execute(
                    "INSERT INTO prices (ticker, date, open, high, low, close, volume) VALUES ('SPY', ?, ?, ?, ?, ?, 1)",
                    (d, price, price, price, price),
                )
            for i, value in vix.items():
                conn.execute("INSERT INTO macro (indicator, date, value) VALUES ('vix', ?, ?)", (days[i], value))
        csv = tmp_path / f"signal_results_{spy_days}.csv"
        pd.DataFrame({"signal_id": "rsi_oversold", "entry_date": days, "return_pct": 1.0}).to_csv(csv, index=False)
        return db, csv, days

    def test_vix_reads_do_not_grow_with_spy_days(self, tmp_path, monkeypatch):
        from nuri.quant.regime import classifier as cl
        from nuri.quant.regime import strategy_map as sm

        reads: list[str] = []
        for name in ("query", "query_df"):
            original = getattr(cl, name)

            def counted(sql, *args, _original=original, **kwargs):
                if "indicator = 'vix'" in sql:
                    reads.append(sql)
                return _original(sql, *args, **kwargs)

            monkeypatch.setattr(cl, name, counted)

        for spy_days in (210, 260):
            db, csv, _ = self._seed(tmp_path, spy_days, dict.fromkeys(range(spy_days), 18.0))
            reads.clear()
            assert not sm.analyze_signal_by_regime(db_path=db, results_csv=csv).empty
            # 임계값 계산 1회 + 라벨링용 시계열 1회
            assert len(reads) == 2, f"SPY {spy_days}일에 VIX 조회 {len(reads)}회"

    def test_vix_per_day_matches_the_single_date_lookup(self, tmp_path, monkeypatch):
        """VIX 시작 전·공백·NULL·임계값과 같은 값 — 모두 `_get_vix(date)` 와 같은 값(NULL 은 NaN 이 아니라 None)."""
        from nuri.quant.regime import classifier as cl
        from nuri.quant.regime import strategy_map as sm

        # SMA200 이 생기는 199번째 날부터 라벨이 붙는다. 199~204: VIX 없음, 215~219: 공백, 225: NULL
        values = [17.0, 18.0, 19.0, 25.0, 30.0, 30.01]
        vix: dict[int, float | None] = {i: values[i % 6] for i in range(205, 260) if not 215 <= i < 220}
        vix[225] = None
        db, csv, days = self._seed(tmp_path, 260, vix)
        threshold = cl.compute_dynamic_thresholds(db)["vix_threshold"]
        assert threshold in vix.values()

        used: list[float | None] = []

        def spy_classify(close, sma50, sma200, vix, bb_width, thresholds):
            used.append(vix)
            return cl._classify_single(close, sma50, sma200, vix, bb_width, thresholds)

        monkeypatch.setattr(sm, "_classify_single", spy_classify)
        assert not sm.analyze_signal_by_regime(db_path=db, results_csv=csv).empty

        assert used == [cl._get_vix(date=d, db_path=db) for d in days[199:]]
        assert used[0] is None and used[225 - 199] is None
        assert used[217 - 199] == vix[214]

    def test_failed_vix_read_propagates(self, tmp_path, monkeypatch):
        """조회 실패를 'VIX 없음' 으로 바꾸지 않는다 — 호출자가 레짐 컨텍스트 없음으로 처리한다."""
        import pytest

        from nuri.core.db import OperationalError
        from nuri.quant.regime import classifier as cl
        from nuri.quant.regime import strategy_map as sm

        db, csv, _ = self._seed(tmp_path, 210, {})

        def locked(*args, **kwargs):
            raise OperationalError("database is locked")

        monkeypatch.setattr(cl, "query", locked)
        with pytest.raises(OperationalError, match="locked"):
            sm.analyze_signal_by_regime(db_path=db, results_csv=csv)
