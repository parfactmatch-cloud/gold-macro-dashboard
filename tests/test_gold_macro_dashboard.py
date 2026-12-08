"""Tests for the gold-macro-dashboard fixes.

No test hits a live API or Telegram. Network calls are monkeypatched
or avoided entirely; data is synthetic.
"""

import json
import os
import re
import sys
from datetime import datetime, timezone, timedelta

import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config
import telegram_commands
import jev_paper_engine as jev
import order_flow_dom_engine as dom
import free_gex_engine as gex
import kronos_gatekeeper as kronos
import weekly_report as weekly
import live_telegram_listener as listener


# ---------------------------------------------------------------- helpers
def _bars(rows):
    return pd.DataFrame(rows, columns=["Open", "High", "Low", "Close", "Volume"])


def _rising_bars(n=15):
    rows = []
    price = 3800.0
    for i in range(n):
        rows.append(
            {
                "Open": price,
                "High": price + 4.0,
                "Low": price - 1.0,
                "Close": price + 3.0,
                "Volume": 100.0,
            }
        )
        price += 3.0
    return _bars(rows)


def _divergence_bars():
    # First 3 bars: hard selling, CVD deeply negative, lows at 90.
    # Last 3 bars: lower lows (85) but buying volume, CVD recovering.
    rows = [
        {"Open": 100.0, "High": 100.0, "Low": 90.0, "Close": 90.0, "Volume": 1000.0},
        {"Open": 100.0, "High": 100.0, "Low": 90.0, "Close": 90.0, "Volume": 1000.0},
        {"Open": 100.0, "High": 100.0, "Low": 90.0, "Close": 90.0, "Volume": 1000.0},
        {"Open": 89.0, "High": 89.5, "Low": 85.0, "Close": 88.5, "Volume": 1000.0},
        {"Open": 89.0, "High": 89.5, "Low": 85.0, "Close": 88.5, "Volume": 1000.0},
        {"Open": 89.0, "High": 89.5, "Low": 85.0, "Close": 88.5, "Volume": 1000.0},
    ]
    return _bars(rows)


# ---------------------------------------------------------------- (a) FRED key
def test_no_hardcoded_fred_key_in_app():
    app_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")
    text = open(app_path).read()
    assert 'os.getenv("FRED_API_KEY"' in text
    # No 32-hex-char literal anywhere (the old hardcoded key format).
    assert not re.search(r'["\'][0-9a-fA-F]{32}["\']', text)


# ---------------------------------------------------------------- (b) Telegram auth
def test_sender_verification_accepts_configured_chat():
    assert telegram_commands.sender_is_authorized(
        {"chat": {"id": 12345}}, chat_id="12345"
    )
    assert telegram_commands.sender_is_authorized(
        {"chat": {"id": "12345"}}, chat_id="12345"
    )


def test_sender_verification_rejects_strangers_and_empty_config():
    assert not telegram_commands.sender_is_authorized(
        {"chat": {"id": 99999}}, chat_id="12345"
    )
    assert not telegram_commands.sender_is_authorized(
        {"chat": {"id": 12345}}, chat_id=""
    )
    assert not telegram_commands.sender_is_authorized({}, chat_id="12345")


def test_fetch_new_updates_ignores_unauthorized(monkeypatch, tmp_path):
    """Unauthorized updates are returned with authorized=False, and the
    shared offset still advances so they are not re-processed."""
    monkeypatch.setattr(telegram_commands, "OFFSET_FILE", str(tmp_path / "offset.json"))
    monkeypatch.setattr(telegram_commands, "TELEGRAM_CHAT_ID", "12345")

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "result": [
                    {"update_id": 10, "message": {"chat": {"id": 99999}, "text": "/close"}},
                    {"update_id": 11, "message": {"chat": {"id": 12345}, "text": "/status"}},
                ]
            }

    monkeypatch.setattr(telegram_commands.requests, "get", lambda *a, **k: FakeResp())
    updates = telegram_commands.fetch_new_updates(token="dummy")
    assert len(updates) == 2
    assert updates[0][1] is False
    assert updates[1][1] is True
    assert telegram_commands.load_offset() == 11


# ---------------------------------------------------------------- (c) CVD telemetry
def test_cvd_telemetry_present_and_rising_on_up_bars():
    result = dom.analyze_l2_l3_microstructure(_rising_bars())
    cvd = result["cvd_telemetry"]
    assert cvd["cvd"] > 0
    assert cvd["cvd_trend"] == "RISING"
    assert cvd["cvd_divergence"] in ("NONE", "BULLISH_ABSORPTION_DIV", "BEARISH_EXHAUSTION_DIV")


def test_cvd_bullish_absorption_divergence_detected():
    result = dom.analyze_l2_l3_microstructure(_divergence_bars())
    cvd = result["cvd_telemetry"]
    assert cvd["cvd_trend"] == "RISING"
    assert cvd["cvd_divergence"] == "BULLISH_ABSORPTION_DIV"


def test_cvd_telemetry_present_on_empty_data():
    result = dom.analyze_l2_l3_microstructure(pd.DataFrame())
    assert result["cvd_telemetry"] == {
        "cvd": 0.0,
        "cvd_trend": "FLAT",
        "cvd_divergence": "NONE",
    }


# ------------------------------------------------------- (d) synthetic labelling
def test_gex_fallback_is_flagged_synthetic(monkeypatch):
    """When the options chain cannot be fetched, the fallback is flagged."""
    class DeadTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("no network in tests")

    monkeypatch.setattr(gex.yf, "Ticker", DeadTicker)
    out = gex.compute_options_gex(3880.0)
    assert out["synthetic"] is True
    assert out["call_wall_xau"] == 3915.0  # spot + 35
    assert out["put_wall_xau"] == 3845.0   # spot - 35


def test_gex_main_marks_synthetic_status(monkeypatch, tmp_path):
    monkeypatch.setattr(gex, "OUTPUT_FILE", str(tmp_path / "gex_levels.json"))
    monkeypatch.setattr(gex, "fetch_spot_gold", lambda: (3880.0, "STATIC_SYNTHETIC_FALLBACK"))
    monkeypatch.setattr(
        gex, "compute_options_gex",
        lambda spot: {"gld_close": 355.0, "conv_ratio": 10.94, "call_wall_xau": 3915.0,
                      "put_wall_xau": 3845.0, "gamma_flip_xau": 3868.0, "net_dex_m": -2.5,
                      "net_gamma_regime": "LONG_GAMMA_MEAN_REVERT", "gamma_blast_active": False,
                      "synthetic": True},
    )
    monkeypatch.setattr(
        gex, "compute_volume_profile",
        lambda spot: {"poc": 3880.0, "vah": 3895.0, "val": 3865.0, "profile_status": "SYNTHETIC_ESTIMATE"},
    )
    gex.main()
    payload = json.loads((tmp_path / "gex_levels.json").read_text())
    assert payload["status"] == "DEGRADED_SYNTHETIC"
    assert payload["synthetic"] is True
    assert payload["is_corridor_valid"] is False
    assert payload["lse_telemetry"]["lse_status"] == "UNAVAILABLE"


def test_gex_main_healthy_when_live(monkeypatch, tmp_path):
    monkeypatch.setattr(gex, "OUTPUT_FILE", str(tmp_path / "gex_levels.json"))
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "fetch_spot_gold", lambda: (3880.0, "LSE_INSTITUTIONAL"))
    monkeypatch.setattr(
        gex, "compute_options_gex",
        lambda spot: {"gld_close": 355.0, "conv_ratio": 10.94, "call_wall_xau": 3930.0,
                      "put_wall_xau": 3820.0, "gamma_flip_xau": 3870.0, "net_dex_m": 1.2,
                      "net_gamma_regime": "LONG_GAMMA_MEAN_REVERT", "gamma_blast_active": False,
                      "synthetic": False},
    )
    monkeypatch.setattr(
        gex, "compute_volume_profile",
        lambda spot: {"poc": 3880.0, "vah": 3895.0, "val": 3865.0, "profile_status": "CALCULATED"},
    )
    gex.main()
    payload = json.loads((tmp_path / "gex_levels.json").read_text())
    assert payload["status"] == "HEALTHY"
    assert payload["synthetic"] is False
    assert payload["is_corridor_valid"] is True
    assert payload["lse_telemetry"]["lse_status"] == "ONLINE"


def test_norm_pdf_uses_public_scipy_api():
    import inspect

    src = inspect.getsource(gex.norm_pdf)
    assert "norm._pdf(" not in src  # the private call must be gone
    assert "norm.pdf(x)" in src
    assert abs(gex.norm_pdf(0.0) - 0.3989422804014327) < 1e-9


# ---------------------------------------------------------------- (e) raw URL
def test_listener_default_raw_base_is_parfactmatch():
    assert "parfactmatch-cloud" in listener.GITHUB_RAW_BASE
    assert "surfactmatch" not in listener.GITHUB_RAW_BASE


# ------------------------------------------------------- (f) ledger reconciliation
def _open_trade_state():
    return {
        "balance": 10000.0,
        "active_trade": {
            "trade_id": "JEV-1",
            "side": "BUY",
            "entry_price": 4000.0,
            "units": 10.0,
            "initial_risk": 10.0,
            "sl": 3990.0,
            "tp": 4030.0,
            "partial_pnl": 0.0,
            "partial_taken": False,
        },
        "closed_trades": [],
        "daily": {"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                  "trades_opened": 1, "daily_pnl": 0.0},
    }


def test_scale_out_then_close_reconciles(tmp_path, monkeypatch):
    """Balance change must equal the closed trade's PnL (scale-out included)."""
    monkeypatch.setattr(jev, "TRADES_FILE", str(tmp_path / "paper_trades.json"))
    state = _open_trade_state()
    start_balance = state["balance"]

    # Simulate the 50% scale-out at +$15/oz on 5 of 10 units = +$75.
    active = state["active_trade"]
    partial = round(5.0 * 15.0, 2)
    state["balance"] += partial
    active["partial_pnl"] = partial
    active["units"] = 5.0
    active["partial_taken"] = True

    closed = jev.close_active_trade(state, spot=4010.0)
    # Remaining 5 units at +$10 = +$50; total +$125.
    assert closed["pnl"] == 125.0
    assert state["balance"] == start_balance + 125.0
    assert state["balance"] - start_balance == sum(
        t["pnl"] for t in state["closed_trades"]
    )


def test_close_without_partial_reconciles(tmp_path, monkeypatch):
    monkeypatch.setattr(jev, "TRADES_FILE", str(tmp_path / "paper_trades.json"))
    state = _open_trade_state()
    closed = jev.close_active_trade(state, spot=3990.0)
    assert closed["pnl"] == -100.0
    assert state["balance"] == 9900.0


# ---------------------------------------------------------------- (g) risk limits
def test_risk_limits_defaults():
    assert config.MAX_DAILY_LOSS_USD == 500
    assert config.MAX_TRADES_PER_DAY == 3
    assert config.BALANCE_FLOOR_USD == 9000
    assert config.MAX_OPEN_POSITIONS == 1


def test_daily_loss_limit_blocks():
    state = _open_trade_state()
    state["daily"]["daily_pnl"] = -600.0
    assert "daily loss" in jev.risk_limits_blocked(state)


def test_max_trades_per_day_blocks():
    state = _open_trade_state()
    state["daily"]["trades_opened"] = 3
    assert "max trades" in jev.risk_limits_blocked(state)


def test_balance_floor_blocks():
    state = _open_trade_state()
    state["balance"] = 8500.0
    assert "balance floor" in jev.risk_limits_blocked(state)


def test_no_block_when_within_limits():
    state = _open_trade_state()
    assert jev.risk_limits_blocked(state) == ""


def test_daily_stats_reset_on_new_day():
    state = _open_trade_state()
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    state["daily"] = {"date": yesterday, "trades_opened": 3, "daily_pnl": -600.0}
    assert jev.risk_limits_blocked(state) == ""


# ---------------------------------------------------------------- (h) Kronos honesty
def test_kronos_has_no_torch_dependency():
    src = open(kronos.__file__).read()
    assert "import torch" not in src
    assert "from torch" not in src
    # The docstring may mention torch only to say it was removed.
    assert src.count("torch") <= 2


def test_kronos_momentum_probability(monkeypatch, tmp_path):
    """A +1% 10-bar move gives a high bull probability via the sigmoid."""
    import numpy as np

    klines = np.zeros((64, 5))
    klines[:, 3] = 4000.0
    klines[-10:, 3] = 4000.0
    klines[-1, 3] = 4040.0  # +1% over the last 10 bars
    monkeypatch.setattr(kronos, "fetch_recent_klines", lambda *a, **k: (klines, 4040.0))
    monkeypatch.setattr(kronos, "OUTPUT_AI_FILE", str(tmp_path / "kronos_signal.json"))
    kronos.run_kronos_inference()
    payload = json.loads((tmp_path / "kronos_signal.json").read_text())
    assert payload["model"] == "momentum_sigmoid_10bar"
    assert payload["predicted_regime"] == "BULLISH_EXPANSION"
    assert payload["bullish_probability"] > 0.8


def test_kronos_data_unavailable_is_neutral(monkeypatch, tmp_path):
    monkeypatch.setattr(kronos, "fetch_recent_klines", lambda *a, **k: (None, 0.0))
    monkeypatch.setattr(kronos, "OUTPUT_AI_FILE", str(tmp_path / "kronos_signal.json"))
    kronos.run_kronos_inference()
    payload = json.loads((tmp_path / "kronos_signal.json").read_text())
    assert payload["predicted_regime"] == "NEUTRAL"
    assert payload["bullish_probability"] == 0.50


# ---------------------------------------------------------------- (i) weekly report
def test_weekly_report_uses_real_ledger(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    trades = {
        "balance": 10100.0,
        "active_trade": None,
        "closed_trades": [
            {"trade_id": f"JEV-{int((now - timedelta(days=1)).timestamp())}",
             "side": "BUY", "entry_price": 4000.0, "sl": 3990.0, "tp": 4030.0,
             "pnl": 50.0, "exit_reason": "TARGET_HIT_POC"},
            {"trade_id": f"JEV-{int((now - timedelta(days=2)).timestamp())}",
             "side": "SELL", "entry_price": 4010.0, "sl": 4020.0, "tp": 3990.0,
             "pnl": -30.0, "exit_reason": "STOP_LOSS_HIT"},
            # 30 days ago: outside the 7-day window, must be excluded.
            {"trade_id": f"JEV-{int((now - timedelta(days=30)).timestamp())}",
             "side": "BUY", "entry_price": 4000.0, "sl": 3990.0, "tp": 4030.0,
             "pnl": 999.0, "exit_reason": "TARGET_HIT_POC"},
        ],
    }
    ledger = tmp_path / "paper_trades.json"
    ledger.write_text(json.dumps(trades))
    monkeypatch.setattr(weekly, "TRADES_FILE", str(ledger))
    monkeypatch.setattr(weekly, "SCALP_LOG_FILE", str(tmp_path / "nope.csv"))
    monkeypatch.setattr(weekly, "TRADE_LOG_FILE", str(tmp_path / "nope.csv"))

    df = weekly.load_and_clean_logs(now - timedelta(days=7), now)
    assert len(df) == 2
    assert sorted(df["pnl"].tolist()) == [-30.0, 50.0]


def test_weekly_report_empty_state_is_honest(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(weekly, "TRADES_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setattr(weekly, "SCALP_LOG_FILE", str(tmp_path / "nope.csv"))
    monkeypatch.setattr(weekly, "TRADE_LOG_FILE", str(tmp_path / "nope.csv"))
    monkeypatch.setattr(weekly, "dispatch_telegram", lambda text: False)
    with caplog.at_level("INFO", logger="weekly_report"):
        weekly.generate_weekly_report()
    assert "No closed trades in the window" in caplog.text
    assert "successfully prevented" not in caplog.text


# ---------------------------------------------------------------- (k) LBMA docstring
def test_lbma_docstring_matches_london_time_windows():
    import lbma_benchmark_engine as lbma

    doc = lbma.inspect_lbma_auction_window.__doc__
    assert "London time" in doc
    assert "10:05 - 10:29 London" in doc
    assert "3:05 PM - 3:29 PM IST" not in doc


# ---------------------------------------------------------------- misc
def test_paper_mode_defaults_and_no_live_execution():
    # The repo must not contain any broker order-placement code.
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in os.listdir(repo):
        if name.endswith(".py"):
            text = open(os.path.join(repo, name)).read()
            assert "place_order" not in text
            assert "create_order" not in text


# ---------------------------------------------------------------- (l) LSE hybrid GEX
def _fake_gld_ticker(monkeypatch, expiry="2026-12-18"):
    """GLD ticker with a 355 close and one expiry, OI 1000 on each side."""
    import numpy as _np

    class FakeChain:
        def __init__(self, strikes):
            self.calls = pd.DataFrame(
                {"strike": strikes, "openInterest": [1000] * len(strikes),
                 "impliedVolatility": [0.20] * len(strikes)}
            )
            self.puts = pd.DataFrame(
                {"strike": strikes, "openInterest": [1000] * len(strikes),
                 "impliedVolatility": [0.20] * len(strikes)}
            )

    class FakeTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            return pd.DataFrame({"Close": [355.0, 355.0]})

        @property
        def options(self):
            return [expiry]

        def option_chain(self, exp):
            return FakeChain([350.0, 355.0, 360.0])

    monkeypatch.setattr(gex.yf, "Ticker", FakeTicker)
    return expiry


def test_hybrid_gex_uses_lse_gamma_and_yfinance_oi(monkeypatch):
    expiry = _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")

    class FakeResp:
        status_code = 200

        def json(self):
            return {
                "contracts": 6,
                "data": [
                    {"expiry": expiry, "strike": 350.0, "contract_type": "call",
                     "gamma": 0.02, "delta": 0.6, "iv": 0.20, "dte": 32},
                    {"expiry": expiry, "strike": 355.0, "contract_type": "call",
                     "gamma": 0.03, "delta": 0.5, "iv": 0.20, "dte": 32},
                    {"expiry": expiry, "strike": 360.0, "contract_type": "call",
                     "gamma": 0.01, "delta": 0.4, "iv": 0.20, "dte": 32},
                    {"expiry": expiry, "strike": 350.0, "contract_type": "put",
                     "gamma": 0.02, "delta": -0.4, "iv": 0.20, "dte": 32},
                    {"expiry": expiry, "strike": 355.0, "contract_type": "put",
                     "gamma": 0.03, "delta": -0.5, "iv": 0.20, "dte": 32},
                    {"expiry": expiry, "strike": 360.0, "contract_type": "put",
                     "gamma": 0.01, "delta": -0.6, "iv": 0.20, "dte": 32},
                ],
            }

    monkeypatch.setattr(gex.requests, "get", lambda *a, **k: FakeResp())
    out = gex.compute_options_gex(3880.0)
    assert out["synthetic"] is False
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["gex_gamma_source"] == "LSE"
    assert out["gex_oi_source"] == "YFINANCE"
    assert out["lse_contracts_used"] == 6
    assert out["lse_gamma_contracts"] == 6
    assert out["call_wall_xau"] > out["put_wall_xau"]


def test_hybrid_gex_falls_back_to_yfinance_when_lse_fails(monkeypatch):
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("LSE down")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["synthetic"] is False
    assert out["gex_source"] == "YFINANCE_BSM"
    assert out["lse_contracts_used"] == 0


def test_hybrid_gex_skipped_without_key(monkeypatch):
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"


def test_lse_chain_parser_handles_list_payload(monkeypatch):
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")

    class FakeResp:
        status_code = 200

        def json(self):
            return [{"expiry": "2026-12-18", "strike": 355.0}]

    monkeypatch.setattr(gex.requests, "get", lambda *a, **k: FakeResp())
    rows = gex.fetch_lse_gld_chain("test-key")
    assert rows and rows[0]["strike"] == 355.0


def test_lse_chain_paginates_in_2500_row_pages(monkeypatch):
    """Live finding 16 Nov 2026: limit=10000 is HTTP 400, 2500 works."""
    calls = []

    class FakeResp:
        def __init__(self, rows):
            self.status_code = 200
            self._rows = rows

        def json(self):
            return {"contracts": 3, "rows": self._rows}

    def fake_get(url, params=None, headers=None, timeout=None):
        calls.append(params["limit"])
        offset = params["offset"]
        if offset == 0:
            return FakeResp([{"strike": 350.0}] * 2500)
        return FakeResp([{"strike": 351.0}])

    monkeypatch.setattr(gex.requests, "get", fake_get)
    rows = gex.fetch_lse_gld_chain("test-key")
    assert calls == [2500, 2500]
    assert len(rows) == 2501


# ---------------------------------------------------------------- (m) LSE chain throttle + last-good reuse
# 7 Dec 2026: LSE's free tier rate-limits the GLD chain endpoint (429
# "Too Many Requests") when the 15-min sync fetches it ~96x/day, even
# though the key is valid (no 401) and spot works. The chain is now
# fetched at most once an hour and last-good LSE levels are reused
# between fetches / on failure instead of inventing synthetic levels.
@pytest.fixture(autouse=True)
def _isolate_gex_output_file(tmp_path, monkeypatch):
    """The throttle reads gex_levels.json from disk; keep every test off
    the real checkout file so results never depend on repo state."""
    monkeypatch.setattr(gex, "OUTPUT_FILE", str(tmp_path / "gex_levels.json"))


def _write_last_good(path, ts_age_minutes, source="LSE_HYBRID", as_of_age_minutes=None, synthetic=False,
                     attempt_age_minutes=None, attempt_error=None):
    """A gex_levels.json as a previous sync run would have committed it.

    timestamp_utc is ts_age_minutes old; for a REUSED file, as_of_age_minutes
    is the age of the original fresh computation (the clock that matters).
    attempt_age_minutes/attempt_error record the last LSE chain fetch
    attempt (None = no attempt ever recorded, e.g. a pre-fix file).
    """
    now = datetime.now(timezone.utc)
    data = {
        "timestamp_utc": (now - timedelta(minutes=ts_age_minutes)).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "status": "HEALTHY",
        "synthetic": synthetic,
        "data_source": "LSE_INSTITUTIONAL",
        "spot_xau": 3880.0,
        "gld_close": 355.0,
        "conv_ratio": 10.94,
        "call_wall_xau": 3930.0,
        "put_wall_xau": 3820.0,
        "gamma_flip_xau": 3870.0,
        "net_dex_m": 1.2,
        "net_gamma_regime": "LONG_GAMMA_MEAN_REVERT",
        "gamma_blast_active": False,
        "gex_source": source,
        "gex_gamma_source": "LSE",
        "gex_oi_source": "YFINANCE",
        "lse_contracts_used": 6,
        "lse_gamma_contracts": 6,
    }
    if as_of_age_minutes is not None:
        data["lse_levels_reused"] = True
        data["lse_levels_as_of"] = (now - timedelta(minutes=as_of_age_minutes)).strftime("%Y-%m-%d %H:%M:%S UTC")
        data["lse_levels_age_minutes"] = float(as_of_age_minutes)
    if attempt_age_minutes is not None:
        data["lse_chain_last_attempt_utc"] = (now - timedelta(minutes=attempt_age_minutes)).strftime("%Y-%m-%d %H:%M:%S UTC")
        data["lse_chain_last_error"] = attempt_error
    path.write_text(json.dumps(data))
    return data


def _fake_lse_chain_rows(monkeypatch, expiry):
    class FakeResp:
        status_code = 200

        def json(self):
            return {"contracts": 6, "data": [
                {"expiry": expiry, "strike": s, "contract_type": k,
                 "gamma": 0.02, "delta": 0.5 if k == "call" else -0.5, "iv": 0.20, "dte": 32}
                for s in (350.0, 355.0, 360.0) for k in ("call", "put")
            ]}

    monkeypatch.setattr(gex.requests, "get", lambda *a, **k: FakeResp())


def test_lse_chain_throttled_within_one_hour(monkeypatch):
    """Levels computed 15 min ago: no chain fetch at all, reuse them."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 15)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("chain must not be fetched")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID_REUSED"
    assert out["lse_levels_reused"] is True
    assert 14.0 <= out["lse_levels_age_minutes"] <= 16.0
    assert out["call_wall_xau"] == 3930.0
    assert out["synthetic"] is False


def test_lse_chain_refetched_after_ttl(monkeypatch):
    """Levels 61 min old: the TTL expired, fetch the chain fresh."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 61)
    expiry = _fake_gld_ticker(monkeypatch)
    _fake_lse_chain_rows(monkeypatch, expiry)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 6
    assert out.get("lse_levels_reused") is not True


def test_lse_429_reuses_last_good(monkeypatch):
    """Hybrid fails with the 7 Dec rate-limit error, levels 3h old:
    reuse them (within the 6h max age) instead of going synthetic."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 180)
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("429 Too Many Requests. Rate limited. Try after a while.")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID_REUSED"
    assert out["lse_levels_reused"] is True
    assert 179.0 <= out["lse_levels_age_minutes"] <= 181.0
    assert out["call_wall_xau"] == 3930.0
    assert out["synthetic"] is False


def test_lse_failure_without_last_good_falls_back_to_yfinance(monkeypatch):
    """No last-good file on disk (fresh checkout): 429 -> yfinance BSM."""
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429 Too Many Requests")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"
    assert out["synthetic"] is False


def test_lse_failure_without_last_good_or_yfinance_goes_synthetic(monkeypatch):
    """No last-good file and Yahoo dead too: synthetic, honestly flagged."""
    class DeadTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("no network in tests")

    monkeypatch.setattr(gex.yf, "Ticker", DeadTicker)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429 Too Many Requests")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["synthetic"] is True
    assert out["gex_source"] == "SYNTHETIC_FALLBACK"
    assert out["call_wall_xau"] == 3915.0  # spot + 35


def test_reuse_does_not_reset_clock(monkeypatch):
    """A REUSED file's age is measured from the original fresh compute,
    not from the reuse run's timestamp — otherwise reuse could extend
    a stale wall forever."""
    import pathlib
    path = pathlib.Path(gex.OUTPUT_FILE)
    # Reuse run wrote this 5 min ago, but the levels were computed 50 min ago.
    _write_last_good(path, ts_age_minutes=5, source="LSE_HYBRID_REUSED", as_of_age_minutes=50)
    out = gex._load_last_good_lse_levels()
    assert out is not None
    assert 49.0 <= out["lse_levels_age_minutes"] <= 51.0
    assert out["lse_levels_as_of"].endswith(" UTC")
    # 5h-old levels are still reusable; 7h-old levels are not (6h cap).
    _write_last_good(path, ts_age_minutes=300, source="LSE_HYBRID_REUSED", as_of_age_minutes=300)
    assert gex._load_last_good_lse_levels() is not None
    _write_last_good(path, ts_age_minutes=420, source="LSE_HYBRID_REUSED", as_of_age_minutes=420)
    assert gex._load_last_good_lse_levels() is None


def test_load_last_good_uses_fake_clock(monkeypatch):
    """The loader takes an explicit now so tests don't depend on wall time."""
    import pathlib
    path = pathlib.Path(gex.OUTPUT_FILE)
    _write_last_good(path, ts_age_minutes=30)
    fixed = datetime.now(timezone.utc)
    out = gex._load_last_good_lse_levels(now=fixed)
    assert out is not None
    assert 29.0 <= out["lse_levels_age_minutes"] <= 31.0
    # Same file, "now" 5h later: still within the 6h reuse cap.
    out = gex._load_last_good_lse_levels(now=fixed + timedelta(hours=5))
    assert out is not None
    assert 329.0 <= out["lse_levels_age_minutes"] <= 331.0
    out = gex._load_last_good_lse_levels(now=fixed + timedelta(hours=7))
    assert out is None


def test_malformed_last_good_file_ignored(monkeypatch):
    """Garbage on disk must never crash the engine or fake a reuse."""
    import pathlib
    pathlib.Path(gex.OUTPUT_FILE).write_text("{not json")
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429 Too Many Requests")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"


def test_synthetic_file_is_never_reused(monkeypatch):
    """A committed SYNTHETIC_FALLBACK file is not 'last-good'."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 10, synthetic=True)
    assert gex._load_last_good_lse_levels() is None


def test_main_spot_stays_fresh_while_levels_reused(monkeypatch):
    """Spot keeps the 15-min cadence even when the chain is throttled:
    fresh LSE spot in, reused walls out, staleness recorded."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 15)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "fetch_spot_gold", lambda: (3900.0, "LSE_INSTITUTIONAL"))
    monkeypatch.setattr(
        gex, "compute_volume_profile",
        lambda spot: {"poc": 3900.0, "vah": 3915.0, "val": 3885.0, "profile_status": "CALCULATED"},
    )
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("chain must not be fetched")),
    )
    gex.main()
    payload = json.loads(pathlib.Path(gex.OUTPUT_FILE).read_text())
    assert payload["spot_xau"] == 3900.0
    assert payload["data_source"] == "LSE_INSTITUTIONAL"
    assert payload["gex_source"] == "LSE_HYBRID_REUSED"
    assert payload["lse_levels_reused"] is True
    assert payload["lse_levels_as_of"] is not None
    assert 14.0 <= payload["lse_levels_age_minutes"] <= 16.0
    assert payload["status"] == "HEALTHY"
    assert payload["synthetic"] is False


def test_reuse_note():
    """The Telegram staleness line: empty when fresh, explicit when reused."""
    import telegram_engine as tg
    assert tg.reuse_note({}) == ""
    assert tg.reuse_note({"lse_levels_reused": False}) == ""
    note = tg.reuse_note({
        "lse_levels_reused": True,
        "lse_levels_as_of": "2026-12-07 10:00:00 UTC",
        "lse_levels_age_minutes": 45.0,
    })
    assert "2026-12-07 10:00:00 UTC" in note
    assert "45 min old" in note
    assert "not a fresh fetch" in note

# ---------------------------------------------------------------- (n) Synthetic card honesty + attempt throttle
# 7 Dec 2026: the radar card printed synthetic walls as institutional
# levels (every number .96 — all spot ± round offsets) with
# "Data Core: LSE_INSTITUTIONAL" and "CORRIDOR CLEAR", and the
# playbook derived entry/SL/TP from those invented walls. The card
# and the playbook must now warn loudly when synthetic.
# The throttle gap underneath: PR #6 throttled the chain by reusing
# last-good levels, but with no LSE fetch ever stored
# (lse_levels_as_of null) the reuse path returns None, so every
# 15-min run re-fetched the chain (~288 requests/day) into LSE's
# 429. The last attempt (time + error) is now recorded in the
# committed gex_levels.json, so a failed attempt throttles the next
# runs too — the chain is genuinely fetched at most once an hour.
def _pulse_kwargs(**over):
    kw = dict(spot=3771.96, data_source="LSE_INSTITUTIONAL", us10y=5.08,
              yield_bias="BEARISH_PRESSURE",
              regime_str="🟩 LONG GAMMA (Mean-Reverting)", dex=-2.5,
              dex_color="🔴", dex_label="Dealer Net Short",
              call_wall=3806.96, put_wall=3736.96, gamma_flip=3759.96,
              call_dist=35.0, put_dist=35.0, sync_time="2026-12-07 15:20:26 UTC")
    kw.update(over)
    return kw


def test_radar_card_warns_when_synthetic():
    """The 7 Dec card, rebuilt: warning up front, no LSE claim, no CLEAR."""
    import telegram_engine as tg
    card = tg.format_original_radar_card(**_pulse_kwargs(), synthetic=True, corridor_valid=False)
    assert "SYNTHETIC LEVELS" in card
    assert "NOT LIVE DATA" in card
    assert "spot ± fixed offsets" in card
    assert "Data Core</b>: LSE_INSTITUTIONAL" not in card
    assert "SYNTHETIC (spot via LSE_INSTITUTIONAL)" in card
    assert "CORRIDOR CLEAR" not in card
    assert "CORRIDOR NOT VALID" in card
    # Spot is the one live value and stays on the card.
    assert "$3771.96" in card


def test_radar_card_clean_when_healthy():
    """Healthy levels: no warning, LSE credit kept, corridor clear."""
    import telegram_engine as tg
    card = tg.format_original_radar_card(**_pulse_kwargs(), synthetic=False, corridor_valid=True)
    assert "SYNTHETIC" not in card
    assert "Data Core</b>: LSE_INSTITUTIONAL" in card
    assert "CORRIDOR CLEAR" in card


def test_radar_card_no_corridor_clear_when_invalid():
    """Corridor validity alone gates the CLEAR line, even if not synthetic."""
    import telegram_engine as tg
    card = tg.format_original_radar_card(**_pulse_kwargs(), synthetic=False, corridor_valid=False)
    assert "CORRIDOR CLEAR" not in card
    assert "CORRIDOR NOT VALID" in card


def test_playbook_warns_when_synthetic():
    """Playbook on synthetic levels: retitled, warned, not institutional."""
    import telegram_engine as tg
    book = tg.format_actionable_playbook(3771.96, 3806.96, 3736.96, 3759.96,
                                         -2.5, "CHOP_CONSOLIDATION", 0.5, synthetic=True)
    assert "SYNTHETIC LEVELS, DO NOT TRADE" in book
    assert "SYNTHETIC LEVELS — NOT LIVE DATA" in book
    assert "ACTIONABLE INSTITUTIONAL PLAYBOOK" not in book


def test_playbook_clean_when_healthy():
    import telegram_engine as tg
    book = tg.format_actionable_playbook(3771.96, 3806.96, 3736.96, 3759.96,
                                         -2.5, "CHOP_CONSOLIDATION", 0.5, synthetic=False)
    assert "SYNTHETIC" not in book
    assert "ACTIONABLE INSTITUTIONAL PLAYBOOK" in book


def test_synthetic_warning_helper():
    """synthetic_warning: empty when healthy, loud when synthetic."""
    import telegram_engine as tg
    assert tg.synthetic_warning({}) == ""
    assert tg.synthetic_warning({"synthetic": False, "status": "HEALTHY"}) == ""
    warn = tg.synthetic_warning({"synthetic": True, "status": "DEGRADED_SYNTHETIC"})
    assert "SYNTHETIC LEVELS" in warn
    assert "do NOT trade" in warn
    # Status alone (no synthetic flag) is enough to warn.
    assert "SYNTHETIC" in tg.synthetic_warning({"status": "DEGRADED_SYNTHETIC"})


def test_reuse_note_appears_on_pulse():
    """The reuse line PR #6 added must actually reach the sent card:
    main() appends reuse_note() to the pulse, so compose the same way."""
    import telegram_engine as tg
    card = tg.format_original_radar_card(**_pulse_kwargs(), synthetic=False, corridor_valid=True)
    card += tg.reuse_note({
        "lse_levels_reused": True,
        "lse_levels_as_of": "2026-12-07 10:00:00 UTC",
        "lse_levels_age_minutes": 45.0,
    })
    assert "reused from 2026-12-07 10:00:00 UTC (45 min old)" in card
    assert "not a fresh fetch" in card


def test_lse_chain_http_error_names_status(monkeypatch):
    """A 429 from LSE must raise naming the status, so the failure can
    be recorded in the attempt log instead of vanishing as 'empty chain'."""
    class FakeResp:
        status_code = 429

        def json(self):
            return {"error": "Too Many Requests"}

    monkeypatch.setattr(gex.requests, "get", lambda *a, **k: FakeResp())
    with pytest.raises(ValueError, match="429"):
        gex.fetch_lse_gld_chain("test-key")


def test_chain_attempt_throttled_after_429_without_last_good(monkeypatch):
    """The PR #6 gap: a synthetic file with a failed attempt 15 min ago
    and no last-good levels — the chain must NOT be fetched again."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 15, synthetic=True,
                     attempt_age_minutes=15, attempt_error="LSE chain HTTP 429")
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("chain must not be fetched")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"
    assert out["synthetic"] is False
    # The attempt record survives: the next run throttles on it too.
    assert "LSE chain HTTP 429" in (out.get("lse_chain_last_error") or "")
    assert out.get("lse_chain_last_attempt_utc", "").endswith(" UTC")


def test_chain_refetched_after_attempt_ttl(monkeypatch):
    """Attempt 61 min ago: TTL expired, fetch the chain fresh and
    record the new attempt."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 61, synthetic=True,
                     attempt_age_minutes=61, attempt_error="LSE chain HTTP 429")
    expiry = _fake_gld_ticker(monkeypatch)
    _fake_lse_chain_rows(monkeypatch, expiry)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 6
    assert out.get("lse_chain_last_error") is None
    ts = gex._parse_levels_timestamp(out.get("lse_chain_last_attempt_utc"))
    assert ts is not None
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 300


def test_failed_attempt_is_recorded(monkeypatch):
    """No attempt on record and the hybrid 429s: fall back to yfinance
    AND record the attempt, so the next 15-min run throttles."""
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429 Too Many Requests")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"
    assert out["synthetic"] is False
    assert "429" in (out.get("lse_chain_last_error") or "")
    ts = gex._parse_levels_timestamp(out.get("lse_chain_last_attempt_utc"))
    assert ts is not None
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 300


def test_main_persists_attempt_fields(monkeypatch, tmp_path):
    """gex.main() writes the attempt record into the committed payload."""
    import pathlib
    _fake_gld_ticker(monkeypatch)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "fetch_spot_gold", lambda: (3900.0, "LSE_INSTITUTIONAL"))
    monkeypatch.setattr(
        gex, "compute_volume_profile",
        lambda spot: {"poc": 3900.0, "vah": 3915.0, "val": 3885.0, "profile_status": "CALCULATED"},
    )
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("429 Too Many Requests")),
    )
    gex.main()
    payload = json.loads(pathlib.Path(gex.OUTPUT_FILE).read_text())
    assert payload["gex_source"] == "YFINANCE_BSM"
    assert "429" in (payload.get("lse_chain_last_error") or "")
    assert payload.get("lse_chain_last_attempt_utc", "").endswith(" UTC")


def test_load_last_chain_attempt_handles_old_files(monkeypatch, tmp_path):
    """Pre-fix files have no attempt fields: attempt proceeds (None)."""
    import pathlib
    _write_last_good(pathlib.Path(gex.OUTPUT_FILE), 10, synthetic=True)
    rec = gex._load_last_chain_attempt()
    assert rec == {"lse_chain_last_attempt_utc": None, "lse_chain_last_error": None}
    pathlib.Path(gex.OUTPUT_FILE).write_text("{not json")
    rec = gex._load_last_chain_attempt()
    assert rec == {"lse_chain_last_attempt_utc": None, "lse_chain_last_error": None}


# ---------------------------------------------------------------- (o) Accurate LSE hybrid data filters
# 8 Dec 2026: the hybrid failed two ways with no diagnosable trace —
# (a) "No strikes processed from LSE hybrid" (01:26 UTC) with every
# strike silently rejected, and (b) "Too Many Requests. Rate limited.
# Try after a while." recorded as an LSE chain failure even though
# that exact string is yfinance's YFRateLimitError — a Yahoo-side
# failure that never touched LSE, yet burned the LSE throttle.
# The hybrid now validates each strike against named rules, never
# treats a missing field as zero, logs the per-run breakdown as
# lse_filter_report, and only records an LSE attempt when the LSE
# fetch was actually attempted.
def _near_expiry(days=10):
    return (datetime.now(timezone.utc).date() + timedelta(days=days)).isoformat()


def _valid_lse_row(expiry, strike, kind="call", **over):
    row = {"expiry": expiry, "strike": strike, "contract_type": kind,
           "gamma": 0.02, "delta": 0.6 if kind == "call" else -0.4,
           "iv": 0.20, "dte": 10}
    row.update(over)
    return row


def _fake_lse_rows(monkeypatch, rows):
    class FakeResp:
        status_code = 200

        def json(self):
            return {"contracts": len(rows), "data": rows}

    monkeypatch.setattr(gex.requests, "get", lambda *a, **k: FakeResp())


def _fake_gld_ticker_oi(monkeypatch, expiry, oi_by_key):
    """GLD ticker whose option_chain returns OI from oi_by_key[(kind, strike)];
    strikes are 350/355/360 on both sides (absent key = OI 1000)."""
    class FakeChain:
        def __init__(self, strikes):
            self.calls = pd.DataFrame(
                {"strike": strikes,
                 "openInterest": [oi_by_key.get(("call", s), 1000) for s in strikes],
                 "impliedVolatility": [0.20] * len(strikes)})
            self.puts = pd.DataFrame(
                {"strike": strikes,
                 "openInterest": [oi_by_key.get(("put", s), 1000) for s in strikes],
                 "impliedVolatility": [0.20] * len(strikes)})

    class FakeTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            return pd.DataFrame({"Close": [355.0, 355.0]})

        @property
        def options(self):
            return [expiry]

        def option_chain(self, exp):
            return FakeChain([350.0, 355.0, 360.0])

    monkeypatch.setattr(gex.yf, "Ticker", FakeTicker)
    return expiry


def _six_valid_rows(expiry):
    return [
        _valid_lse_row(expiry, 350.0, "call", gamma=0.02, delta=0.6),
        _valid_lse_row(expiry, 355.0, "call", gamma=0.03, delta=0.5),
        _valid_lse_row(expiry, 360.0, "call", gamma=0.01, delta=0.4),
        _valid_lse_row(expiry, 350.0, "put", gamma=0.02, delta=-0.4),
        _valid_lse_row(expiry, 355.0, "put", gamma=0.03, delta=-0.5),
        _valid_lse_row(expiry, 360.0, "put", gamma=0.01, delta=-0.6),
    ]


def test_filter_rejects_each_bad_strike_for_the_right_reason(monkeypatch):
    """One bad row per rule: each is counted under its own reason and
    the six valid rows still produce hybrid levels."""
    expiry = _fake_gld_ticker(monkeypatch, _near_expiry())
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    bad = [
        _valid_lse_row(expiry, 350.0, "call"),  # strike key deleted below -> missing
        _valid_lse_row(expiry, 355.0, "call", iv=None),
        _valid_lse_row(expiry, 360.0, "call", iv=0.005),
        _valid_lse_row(expiry, 350.0, "put", contract_type="future"),
        _valid_lse_row(expiry, 500.0, "call"),
        _valid_lse_row(expiry, 365.0, "call"),  # in band, Yahoo lists no such strike
    ]
    del bad[0]["strike"]
    _fake_lse_rows(monkeypatch, _six_valid_rows(expiry) + bad)
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 6
    rep = out["lse_filter_report"]
    assert rep["received"] == 12
    assert rep["used"] == 6
    assert rep["rejected"] == {
        "strike_missing": 1, "iv_missing": 1, "iv_too_low": 1,
        "kind_unknown": 1, "strike_out_of_band": 1, "oi_not_listed": 1,
    }


def test_filter_oi_zero_is_not_the_same_as_oi_missing(monkeypatch):
    """Yahoo lists the 350 call with OI 0: rejected as zero, not as
    not-listed; the other five valid rows still count."""
    expiry = _fake_gld_ticker_oi(monkeypatch, _near_expiry(), {("call", 350.0): 0})
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    _fake_lse_rows(monkeypatch, _six_valid_rows(expiry))
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 5
    rep = out["lse_filter_report"]
    assert rep["rejected"] == {"oi_zero_or_negative": 1}
    assert "oi_not_listed" not in rep["rejected"]


def test_filter_expiry_beyond_first_four_rejected(monkeypatch):
    """Five valid expiries: only the first four are considered; the
    fifth expiry's rows are rejected, not silently dropped."""
    expiries = [_near_expiry(d) for d in (5, 10, 15, 20, 25)]
    _fake_gld_ticker(monkeypatch, expiries[0])
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    rows = []
    for exp in expiries:
        rows.append(_valid_lse_row(exp, 355.0, "call"))
        rows.append(_valid_lse_row(exp, 355.0, "put"))
    _fake_lse_rows(monkeypatch, rows)
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 8
    rep = out["lse_filter_report"]
    assert rep["rejected"] == {"expiry_not_in_first_four": 2}
    assert rep["expiries_considered"] == expiries[:4]


def test_filter_gamma_and_delta_fallbacks_are_counted(monkeypatch):
    """A row with no LSE gamma/delta still counts, via BSM — but the
    report says so instead of hiding the fallback."""
    expiry = _fake_gld_ticker(monkeypatch, _near_expiry())
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    rows = _six_valid_rows(expiry)
    rows[1]["gamma"] = None
    rows[1]["delta"] = None
    _fake_lse_rows(monkeypatch, rows)
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    assert out["lse_contracts_used"] == 6
    assert out["lse_gamma_contracts"] == 5
    rep = out["lse_filter_report"]
    assert rep["gamma_bsm_fallback"] == 1
    assert rep["delta_bsm_fallback"] == 1


def test_filter_all_rejected_falls_back_with_breakdown(monkeypatch):
    """The 01:26 UTC case, replayed: every strike rejected (IV missing)
    -> yfinance fallback AND the breakdown survives in the out dict."""
    expiry = _fake_gld_ticker(monkeypatch, _near_expiry())
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    rows = [_valid_lse_row(expiry, s, k, iv=None)
            for s in (350.0, 355.0, 360.0) for k in ("call", "put")]
    _fake_lse_rows(monkeypatch, rows)
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "YFINANCE_BSM"
    assert out["synthetic"] is False
    rep = out["lse_filter_report"]
    assert rep is not None
    assert rep["received"] == 6
    assert rep["used"] == 0
    assert rep["rejected"] == {"iv_missing": 6}
    assert "No strikes processed" in (rep["hybrid_error"] or "")
    # The LSE fetch itself succeeded, so the attempt is recorded clean.
    assert out.get("lse_chain_last_error") is None
    ts = gex._parse_levels_timestamp(out.get("lse_chain_last_attempt_utc"))
    assert ts is not None


def test_filter_yahoo_rate_limit_is_not_blamed_on_lse(monkeypatch):
    """yfinance's own rate-limit message must not be recorded as an LSE
    chain attempt: the hybrid fails before any LSE fetch happens, so
    the attempt record stays empty and the report names Yahoo."""
    class FakeTicker:
        def __init__(self, *a, **k):
            pass

        def history(self, *a, **k):
            raise RuntimeError("Too Many Requests. Rate limited. Try after a while.")

        @property
        def options(self):
            return []

        def option_chain(self, exp):
            raise RuntimeError("Too Many Requests. Rate limited. Try after a while.")

    monkeypatch.setattr(gex.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    monkeypatch.setattr(
        gex.requests, "get",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("LSE must not be fetched")),
    )
    out = gex.compute_options_gex(3880.0)
    assert out["synthetic"] is True
    assert out["gex_source"] == "SYNTHETIC_FALLBACK"
    # No LSE attempt was made: nothing to record, nothing to throttle on.
    assert out.get("lse_chain_last_attempt_utc") is None
    assert out.get("lse_chain_last_error") is None
    rep = out["lse_filter_report"]
    assert rep is not None
    assert rep["lse_fetch"] == "not_attempted"
    assert rep["yahoo_history"] == "failed"
    assert "Too Many Requests" in (rep["hybrid_error"] or "")


def test_fresh_hybrid_success_sets_levels_as_of(monkeypatch):
    """Before this fix lse_levels_as_of was only set by the reuse path,
    so it stayed null forever. A fresh hybrid success stamps it now."""
    expiry = _fake_gld_ticker(monkeypatch, _near_expiry())
    _fake_lse_rows(monkeypatch, _six_valid_rows(expiry))
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "GEX_SOURCE", "hybrid")
    out = gex.compute_options_gex(3880.0)
    assert out["gex_source"] == "LSE_HYBRID"
    ts = gex._parse_levels_timestamp(out.get("lse_levels_as_of"))
    assert ts is not None
    assert abs((datetime.now(timezone.utc) - ts).total_seconds()) < 300
    assert out.get("lse_levels_age_minutes") == 0.0
    assert out.get("lse_levels_reused") is False


def test_main_persists_filter_report(monkeypatch, tmp_path):
    """gex.main() writes the filter report into the committed payload."""
    import pathlib
    expiry = _fake_gld_ticker(monkeypatch, _near_expiry())
    _fake_lse_rows(monkeypatch, _six_valid_rows(expiry))
    monkeypatch.setattr(gex, "LSE_API_KEY", "test-key")
    monkeypatch.setattr(gex, "fetch_spot_gold", lambda: (3900.0, "LSE_INSTITUTIONAL"))
    monkeypatch.setattr(
        gex, "compute_volume_profile",
        lambda spot: {"poc": 3900.0, "vah": 3915.0, "val": 3885.0, "profile_status": "CALCULATED"},
    )
    gex.main()
    payload = json.loads(pathlib.Path(gex.OUTPUT_FILE).read_text())
    assert payload["gex_source"] == "LSE_HYBRID"
    rep = payload.get("lse_filter_report")
    assert rep is not None
    assert rep["received"] == 6
    assert rep["used"] == 6
    assert rep["rejected"] == {}
    assert payload.get("lse_levels_as_of", "").endswith(" UTC")
