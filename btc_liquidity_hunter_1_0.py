# -*- coding: utf-8 -*-
"""BTC Liquidity Hunter 1.0 - RAM market data with local CSV entry history."""
from __future__ import annotations

import csv
import json
import os
import sys
import threading
import traceback
import math
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
from datetime import datetime, timezone

from credential_store import (
    CredentialStoreError, load_api_key, save_api_key, delete_api_key,
    load_github_token, save_github_token, delete_github_token,
)
from market_data import BinanceMarketData
from signal_engine import analyze_market, flow_display_data
from realtime_stream import BinanceRealtimeStream
from github_report import (
    GitHubReportError, build_diagnostic_report, upload_diagnostic_report,
    upload_entry_snapshot,
)


APP_VERSION = "1.0.0"
APP_ID = "BTC_LIQUIDITY_HUNTER_1_0"
SCAN_INTERVAL_MS = 10_000


def fmt_price(value):
    try:
        return f"{float(value):,.2f}"
    except (TypeError, ValueError):
        return "—"


def fmt_num(value, digits=2, suffix=""):
    try:
        return f"{float(value):,.{digits}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def fmt_delta(value):
    try:
        amount = float(value)
        return f"{amount:+,.0f} USDT"
    except (TypeError, ValueError):
        return "—"


def _json_safe(value):
    """Convert captured exchange state to strict JSON-compatible values."""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _pick_snapshot_fields(row, fields):
    if not isinstance(row, dict):
        return {}
    return {key: row[key] for key in fields if key in row}


def build_entry_context_snapshot(snapshot, analysis, captured_at=None):
    """Capture market inputs, realtime state, candle context and score reasons."""
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    analysis = analysis if isinstance(analysis, dict) else {}
    realtime = snapshot.get("realtime") or {}
    live_markets = realtime.get("markets") or {}
    flow = flow_display_data(snapshot)
    ratio_fields = (
        "longShortRatio", "longAccount", "shortAccount", "timestamp",
        "change_15m_pct", "change_1h_pct", "sample_count", "source",
    )
    oi_row = snapshot.get("open_interest") or {}
    oi = _pick_snapshot_fields(oi_row, (
        "current", "change_5m_pct", "change_15m_pct", "change_1h_pct",
    ))
    oi_history = oi_row.get("history") or []
    oi["history_last_13"] = oi_history[-13:] if isinstance(oi_history, list) else []
    funding_row = snapshot.get("funding") or {}
    funding = _pick_snapshot_fields(funding_row, (
        "rate", "mark_price", "index_price", "next_funding_time",
        "change_since_previous", "change_3_observations", "history_count",
    ))
    funding_history = funding_row.get("history") or []
    funding["history_last_13"] = funding_history[-13:] if isinstance(funding_history, list) else []

    realtime_context = {}
    for name in ("spot", "futures"):
        row = live_markets.get(name) or {}
        depth = row.get("depth") or {}
        realtime_context[name] = {
            "connection": _pick_snapshot_fields(row, (
                "trade_connected", "book_connected", "depth_connected",
                "trade_fresh", "book_fresh", "depth_fresh",
                "trade_age_ms", "book_age_ms", "depth_age_ms",
                "trade_event_time_ms", "book_event_time_ms", "depth_event_time_ms",
                "depth_synced", "depth_update_id", "depth_coverage", "depth_ready",
                "price", "best_bid", "best_ask", "bid_qty", "ask_qty",
                "trade_buffer_span_ms", "trade_buffer_samples",
                "trade_error", "book_error", "depth_error",
            )),
            "delta_windows": {
                label: _pick_snapshot_fields(row, (
                    "trade_count_" + label,
                    "trade_window_coverage_ms_" + label,
                    "trade_window_duration_ready_" + label,
                    "trade_window_ready_" + label,
                    "delta_" + label + "_quote",
                    "delta_" + label + "_partial_quote",
                    "delta_" + label + "_source",
                ))
                for label in ("1m", "5m", "15m")
            },
            "depth_0_5pct": _pick_snapshot_fields(depth, (
                "mid", "best_bid", "best_ask", "spread_pct",
                "bid_qty_0_5pct", "ask_qty_0_5pct", "imbalance",
                "levels_covered_0_5pct", "source",
            )),
        }

    candles = {}
    for market_key, market_name in (
        ("spot_klines", "spot"), ("futures_klines", "futures"),
    ):
        market_rows = snapshot.get(market_key) or {}
        candles[market_name] = {}
        for timeframe in ("1d", "4h", "1h", "15m", "5m", "1m"):
            bars = market_rows.get(timeframe) or []
            candles[market_name][timeframe] = [
                _pick_snapshot_fields(bar, (
                    "open_time_ms", "open", "high", "low", "close",
                    "volume", "close_time_ms",
                ))
                for bar in bars[-2:]
            ] if isinstance(bars, list) else []

    def score_context(row):
        return _pick_snapshot_fields(row, (
            "score", "setup", "ready", "entry", "stop_loss", "tp1", "tp2",
            "rr", "reasons",
        ))

    signal = analysis.get("signal") or {}
    ticker = snapshot.get("ticker_24h") or {}
    data_quality = snapshot.get("data_quality") or {}
    context = {
        "schema_version": 1,
        "captured_at_utc": captured_at or datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "snapshot_as_of_ms": snapshot.get("as_of_ms"),
        "symbol": snapshot.get("symbol", "BTCUSDT"),
        "signal": {
            "decision": analysis.get("decision"),
            "bias": analysis.get("bias"),
            "price": analysis.get("price"),
            "direction": signal.get("direction"),
            "setup": signal.get("setup"),
            "score": signal.get("score"),
            "min_entry_score": analysis.get("min_entry_score"),
            "entry_data_ok": analysis.get("entry_data_ok"),
            "signal_reasons": signal.get("reasons", []),
            "long": score_context(analysis.get("long")),
            "short": score_context(analysis.get("short")),
            "data_quality_issues": analysis.get("data_quality_issues", []),
        },
        "price": {
            "spot_last_price": (live_markets.get("spot") or {}).get("price"),
            "futures_last_price": (live_markets.get("futures") or {}).get("price"),
            "change_24h_pct": ticker.get("priceChangePercent"),
            "quote_volume_24h": ticker.get("quoteVolume"),
        },
        "flow": flow,
        "derivatives": {
            "open_interest": oi,
            "funding": funding,
            "taker_ratio": _pick_snapshot_fields(snapshot.get("taker_ratio"), (
                "buySellRatio", "timestamp", "change_15m_pct", "change_1h_pct",
                "sample_count", "source",
            )),
            "global_long_short": _pick_snapshot_fields(snapshot.get("global_long_short"), ratio_fields),
            "top_trader_account": _pick_snapshot_fields(snapshot.get("top_trader_account"), ratio_fields),
            "top_trader_position": _pick_snapshot_fields(snapshot.get("top_trader_position"), ratio_fields),
        },
        "liquidity_realtime": realtime_context,
        "data_quality": {
            "critical_ok": snapshot.get("critical_ok"),
            "ok": data_quality.get("ok"),
            "missing": snapshot.get("missing_required") or data_quality.get("missing", []),
            "optional_missing": snapshot.get("optional_missing") or data_quality.get("optional_missing", []),
            "endpoint_latency_ms": snapshot.get("endpoint_latency_ms") or data_quality.get("endpoint_latency_ms", {}),
            "errors": snapshot.get("errors", {}),
        },
        "candles_last_2": candles,
    }
    return _json_safe(context)


def build_entry_history_record(analysis, snapshot=None, timestamp=None):
    """Build an ENTRY row with the exchange context captured at signal time."""
    if not isinstance(analysis, dict) or analysis.get("decision") != "ENTRY READY":
        return None
    signal = analysis.get("signal") or {}
    direction = signal.get("direction")
    if direction not in ("LONG", "SHORT"):
        return None
    try:
        prices = {
            "entry": float(signal.get("entry")),
            "stop_loss": float(signal.get("stop_loss")),
            "tp1": float(signal.get("tp1")),
            "tp2": float(signal.get("tp2")),
        }
        score = int(signal.get("score", 0))
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in prices.values()):
        return None
    snapshot_json = ""
    if isinstance(snapshot, dict):
        snapshot_json = json.dumps(
            build_entry_context_snapshot(snapshot, analysis),
            ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        )
    return {
        "timestamp": timestamp or datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S"),
        "direction": direction,
        "setup": str(signal.get("setup") or "—"),
        "entry": prices["entry"],
        "stop_loss": prices["stop_loss"],
        "tp1": prices["tp1"],
        "tp2": prices["tp2"],
        "score": score,
        "snapshot_json": snapshot_json,
    }


def entry_history_fingerprint(record):
    """Stable key used to avoid a duplicate row on every 500ms UI refresh."""
    if not isinstance(record, dict):
        return None
    try:
        return (
            record["direction"],
            record["setup"],
            round(float(record["entry"]), 1),
            round(float(record["stop_loss"]), 1),
            round(float(record["tp1"]), 1),
            round(float(record["tp2"]), 1),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None



ENTRY_HISTORY_LEGACY_FIELDS = (
    "timestamp", "direction", "setup", "entry", "stop_loss", "tp1", "tp2", "score",
)
ENTRY_HISTORY_FIELDS = ENTRY_HISTORY_LEGACY_FIELDS + ("snapshot_json",)


def entry_history_file_path():
    """Keep the human-readable signal log beside the desktop application."""
    return Path(__file__).resolve().with_name("entry_history.csv")


def _normalize_entry_history_record(record):
    if not isinstance(record, dict):
        return None
    direction = str(record.get("direction") or "")
    if direction not in ("LONG", "SHORT"):
        return None
    try:
        prices = {
            key: float(record.get(key))
            for key in ("entry", "stop_loss", "tp1", "tp2")
        }
        score = int(record.get("score"))
    except (TypeError, ValueError, OverflowError):
        return None
    if not all(math.isfinite(value) and value > 0 for value in prices.values()):
        return None
    if score < 0 or score > 100:
        return None
    timestamp = str(record.get("timestamp") or "").strip()
    setup = str(record.get("setup") or "—").strip() or "—"
    if not timestamp:
        return None
    snapshot_json = str(record.get("snapshot_json") or "").strip()
    if snapshot_json:
        try:
            parsed_snapshot = json.loads(snapshot_json)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(parsed_snapshot, dict):
            return None
    return {
        "timestamp": timestamp,
        "direction": direction,
        "setup": setup,
        "entry": prices["entry"],
        "stop_loss": prices["stop_loss"],
        "tp1": prices["tp1"],
        "tp2": prices["tp2"],
        "score": score,
        "snapshot_json": snapshot_json,
    }


def load_entry_history_file(path=None):
    """Load the complete persisted signal history; the UI shows its newest 100 rows."""
    target = Path(path) if path is not None else entry_history_file_path()
    if not target.exists():
        return []
    with target.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if reader.fieldnames not in (
            list(ENTRY_HISTORY_FIELDS), list(ENTRY_HISTORY_LEGACY_FIELDS)
        ):
            raise ValueError("ENTRY history CSV has an unexpected header.")
        # Preserve older 8-column records; they simply have no retrospective snapshot.
        records = []
        for line_number, row in enumerate(reader, start=2):
            record = _normalize_entry_history_record(row)
            if record is None:
                raise ValueError("Invalid ENTRY history CSV row %d." % line_number)
            records.append(record)
    return records


def save_entry_history_file(records, path=None):
    """Atomically replace the local CSV so a crash cannot leave a half-written file."""
    target = Path(path) if path is not None else entry_history_file_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    temp_path = target.with_name(target.name + ".tmp")
    try:
        with temp_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(
                handle, fieldnames=ENTRY_HISTORY_FIELDS, extrasaction="ignore",
                lineterminator="\n",
            )
            writer.writeheader()
            for row in records:
                normalized = _normalize_entry_history_record(row)
                if normalized is None:
                    raise ValueError("Cannot save an invalid ENTRY history record.")
                writer.writerow(normalized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(str(temp_path), str(target))
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
    return target


def clear_entry_history_file(path=None):
    target = Path(path) if path is not None else entry_history_file_path()
    try:
        target.unlink()
    except FileNotFoundError:
        pass
    return target


def utc_text(ms):
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OverflowError):
        return "—"


class LiquidityHunterApp:
    def __init__(self, root):
        self.root = root
        self.root.title("BTC Liquidity Hunter 1.0")
        self.root.geometry("720x900")
        self.root.minsize(680, 720)
        self.root.configure(bg="#101722")
        self.api_key_load_error = ""
        try:
            stored_api_key = load_api_key()
        except CredentialStoreError as exc:
            stored_api_key = ""
            self.api_key_load_error = str(exc)
        self.api_key_source = "file" if stored_api_key else ""
        self.market_data = BinanceMarketData(api_key=stored_api_key or None)
        if not self.api_key_source and self.market_data.api_key:
            self.api_key_source = "environment"
        self.api_key_visible = False
        self.realtime = BinanceRealtimeStream()
        self.realtime.start()
        self.scan_running = False
        self.refresh_queued = False
        self.auto_scan = tk.BooleanVar(value=True)
        self.last_snapshot = None
        self.last_analysis = None
        self.entry_history_path = entry_history_file_path()
        self.entry_history_limit = 100
        self.entry_history_file_error = ""
        self.entry_history_load_error = ""
        try:
            self.entry_history_records = load_entry_history_file(self.entry_history_path)
        except (OSError, csv.Error, ValueError) as exc:
            self.entry_history_records = []
            self.entry_history_load_error = str(exc)
        self.entry_history_sequence = 0
        self.entry_history_by_iid = {}
        self._last_entry_fingerprint = (
            entry_history_fingerprint(self.entry_history_records[0])
            if self.entry_history_records else None
        )
        self.scan_count = 0
        self._timer_id = None
        self._build_ui()
        self._restore_entry_history_table()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self._schedule_realtime_tick()
        self._set_status("Đang khởi tạo — Binance API, không lưu database.")
        self.request_scan("Khởi động")
        self._schedule_next_scan()

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background="#172231", foreground="#e8eef7",
                        fieldbackground="#172231", rowheight=23, borderwidth=0,
                        font=("Segoe UI", 9))
        style.configure("Treeview.Heading", background="#243448", foreground="#dce6f2",
                        font=("Segoe UI", 8, "bold"))
        style.map("Treeview", background=[("selected", "#304d70")])
        style.configure("TButton", font=("Segoe UI", 9, "bold"), padding=(9, 5))
        style.configure("TCheckbutton", background="#101722", foreground="#cbd5e1",
                        font=("Segoe UI", 8))

        header = tk.Frame(self.root, bg="#101722")
        header.pack(fill="x", padx=14, pady=(10, 5))
        tk.Label(header, text="BTC LIQUIDITY HUNTER", bg="#101722", fg="#f1f5f9",
                 font=("Segoe UI", 16, "bold")).pack(side="left")
        tk.Label(header, text="1.0  ·  BINANCE SPOT + USDⓈ-M FUTURES",
                 bg="#101722", fg="#8fa4bb", font=("Segoe UI", 8, "bold")).pack(side="left", padx=12, pady=(5, 0))
        self.status_label = tk.Label(header, text="ĐANG KẾT NỐI", bg="#243448", fg="#dce6f2",
                                     font=("Segoe UI", 8, "bold"), padx=9, pady=5)
        self.status_label.pack(side="right")
        self.realtime_label = tk.Label(header, text="STREAM: CONNECTING",
                                       bg="#101722", fg="#fbbf24",
                                       font=("Segoe UI", 8, "bold"))
        self.realtime_label.pack(side="right", padx=9)

        controls = tk.Frame(self.root, bg="#101722")
        controls.pack(fill="x", padx=14, pady=(0, 7))
        self.refresh_button = ttk.Button(controls, text="↻ Refresh", command=self._manual_refresh)
        self.refresh_button.pack(side="left")
        self.upload_report_button = ttk.Button(
            controls, text="↑ Up Report", command=self._upload_report, state="disabled"
        )
        self.upload_report_button.pack(side="left", padx=(8, 0))
        ttk.Checkbutton(controls, text="Tự quét 10 giây", variable=self.auto_scan,
                        command=self._toggle_auto_scan).pack(side="left", padx=12)
        tk.Label(controls, text="SIGNAL MODE · XÁC NHẬN THỦ CÔNG · KHÔNG GỬI LỆNH",
                 bg="#101722", fg="#90a3b8", font=("Segoe UI", 8)).pack(side="right")

        panel_controls = tk.Frame(self.root, bg="#101722")
        panel_controls.pack(fill="x", padx=14, pady=(0, 4))
        self.binance_data_visible = False
        self.binance_panel_toggle_button = ttk.Button(
            panel_controls, text="Hiện BINANCE DATA",
            command=self._toggle_binance_data_panel,
        )
        self.binance_panel_toggle_button.pack(side="right")

        # Both panels share the same dashboard. DATA is hidden at startup and
        # the main window expands inline when it is shown; CORE stays 650px wide.
        content = tk.Frame(self.root, bg="#101722")
        self.content_panel = content
        content.pack(fill="both", expand=True, padx=14, pady=(0, 7))
        content.grid_columnconfigure(0, weight=0, minsize=650)
        content.grid_columnconfigure(1, weight=0, minsize=0)
        content.grid_rowconfigure(0, weight=1)

        market_panel = tk.Frame(content, bg="#172231", width=520, highlightbackground="#314357", highlightthickness=1)
        self.market_panel = market_panel
        market_panel.grid_propagate(False)
        tk.Label(market_panel, text="BINANCE DATA · BTCUSDT", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(7, 4))
        api_panel = tk.Frame(market_panel, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        api_panel.pack(fill="x", padx=8, pady=(0, 6))
        api_controls = tk.Frame(api_panel, bg="#172231")
        api_controls.pack(fill="x")
        tk.Label(
            api_controls, text="API KEY · TOP TRADER",
            bg="#172231", fg="#dce6f2", font=("Segoe UI", 8, "bold")
        ).pack(side="left", padx=(7, 5), pady=4)
        self.api_key_var = tk.StringVar(value=self.market_data.api_key)
        self.api_key_entry = ttk.Entry(
            api_controls, textvariable=self.api_key_var, width=22, show="*"
        )
        self.api_key_entry.pack(side="left", padx=(0, 5), pady=4)
        self.api_key_entry.bind("<Return>", lambda _event: self._apply_api_key())
        self.api_key_reveal_button = ttk.Button(
            api_controls, text="Hiện", width=5, command=self._toggle_api_key_visibility
        )
        self.api_key_reveal_button.pack(side="left", padx=(0, 4), pady=4)
        self.api_key_apply_button = ttk.Button(
            api_controls, text="Lưu", width=5, command=self._apply_api_key
        )
        self.api_key_apply_button.pack(side="left", padx=(0, 4), pady=4)
        self.api_key_clear_button = ttk.Button(
            api_controls, text="Xóa", width=4, command=self._clear_api_key
        )
        self.api_key_clear_button.pack(side="left", padx=(0, 5), pady=4)
        if self.api_key_source == "file":
            key_status = "Đã nạp key từ file mã hóa DPAPI"
        elif self.api_key_source == "environment":
            key_status = "Đã nạp key từ biến môi trường"
        elif self.api_key_load_error:
            key_status = "Không đọc được file key · vui lòng nhập lại"
        else:
            key_status = "Chưa nhập key · Top Trader không khả dụng"
        self.api_key_status = tk.Label(
            api_panel, text=key_status, bg="#172231", fg="#93a7bd",
            font=("Segoe UI", 8), justify="left", anchor="w", wraplength=490,
        )
        self.api_key_status.pack(fill="x", padx=8, pady=(0, 4))
        market_frame = tk.Frame(market_panel, bg="#172231")
        market_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.market_tree = ttk.Treeview(
            market_frame,
            columns=("metric_a", "value_a", "metric_b", "value_b"),
            show="headings",
            height=21,
        )
        for column, heading in (
            ("metric_a", "METRIC"), ("value_a", "VALUE"),
            ("metric_b", "METRIC"), ("value_b", "VALUE"),
        ):
            self.market_tree.heading(column, text=heading)
        self.market_tree.column("metric_a", width=126, minwidth=90, anchor="w", stretch=True)
        self.market_tree.column("value_a", width=106, minwidth=82, anchor="e", stretch=True)
        self.market_tree.column("metric_b", width=126, minwidth=90, anchor="w", stretch=True)
        self.market_tree.column("value_b", width=106, minwidth=82, anchor="e", stretch=True)
        self.market_tree.tag_configure(
            "section", background="#243448", foreground="#93c5fd",
            font=("Segoe UI", 8, "bold")
        )
        market_scroll = ttk.Scrollbar(market_frame, orient="vertical", command=self.market_tree.yview)
        self.market_tree.configure(yscrollcommand=market_scroll.set)
        self.market_tree.pack(side="left", fill="both", expand=True)
        market_scroll.pack(side="right", fill="y")

        market_sections = [
            ("PRICE", [
                [("price", "BTC Price"), ("change", "24H Change")],
                [("mark_price", "Mark Price"), ("index_price", "Index Price")],
                [("basis", "Futures Basis"), None],
            ]),
            ("FLOW", [
                [("spot_delta_1m", "Spot Delta 1M"), ("spot_delta_5m", "Spot Delta 5M")],
                [("spot_delta_15m", "Spot Delta 15M"), ("futures_delta_1m", "Futures Delta 1M")],
                [("futures_delta_5m", "Futures Delta 5M"), ("futures_delta_15m", "Futures Delta 15M")],
                [("taker_ratio", "Taker Buy/Sell 5M"), None],
            ]),
            ("DERIVATIVES", [
                [("oi", "Open Interest"), ("oi_5m", "OI Change 5M")],
                [("oi_15m", "OI Change 15M"), ("oi_1h", "OI Change 1H")],
                [("funding", "Funding Rate"), ("global_long_short", "Global Long/Short")],
                [("top_trader_account", "Top Trader Account"), ("top_trader_position", "Top Trader Position")],
            ]),
            ("LIQUIDITY · SPOT / FUTURES DEPTH ±0.5%", [
                [("spot_best_bid", "Spot Best Bid"), ("spot_best_ask", "Spot Best Ask")],
                [("spot_bid_depth", "Spot Bid Depth"), ("spot_ask_depth", "Spot Ask Depth")],
                [("spot_imbalance", "Spot Imbalance"), ("spot_spread", "Spot Spread")],
                [("futures_best_bid", "Futures Best Bid"), ("futures_best_ask", "Futures Best Ask")],
                [("futures_bid_depth", "Futures Bid Depth"), ("futures_ask_depth", "Futures Ask Depth")],
                [("futures_imbalance", "Futures Imbalance"), ("futures_spread", "Futures Spread")],
            ]),
        ]
        self._market_metric_items = {}
        row_number = 0
        for section, section_rows in market_sections:
            self.market_tree.insert(
                "", "end", iid="section_%d" % row_number,
                values=(section, "", "", ""), tags=("section",)
            )
            row_number += 1
            for pair in section_rows:
                left_metric, right_metric = pair
                left_label = left_metric[1] if left_metric else ""
                right_label = right_metric[1] if right_metric else ""
                iid = "metric_row_%d" % row_number
                self.market_tree.insert(
                    "", "end", iid=iid,
                    values=(left_label, "—" if left_metric else "",
                            right_label, "—" if right_metric else "")
                )
                if left_metric:
                    self._market_metric_items[left_metric[0]] = (iid, 1)
                if right_metric:
                    self._market_metric_items[right_metric[0]] = (iid, 3)
                row_number += 1

        score_panel = tk.Frame(content, bg="#172231", width=650, highlightbackground="#314357", highlightthickness=1)
        self.entry_core_panel = score_panel
        score_panel.grid(row=0, column=0, sticky="nsew")
        score_panel.grid_propagate(False)
        tk.Label(score_panel, text="ENTRY CORE · BTCUSDT", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(7, 4))
        self.signal_card = tk.Frame(score_panel, bg="#172231", highlightbackground="#314357",
                                    highlightthickness=1)
        self.signal_card.pack(fill="x", padx=8, pady=(0, 7))
        top = tk.Frame(self.signal_card, bg="#172231")
        top.pack(fill="x", padx=12, pady=(7, 3))
        self.decision_label = tk.Label(top, text="WAIT", bg="#172231", fg="#facc15",
                                       font=("Segoe UI", 18, "bold"))
        self.decision_label.pack(side="left")
        self.score_label = tk.Label(top, text="BEST SCORE —/100", bg="#172231", fg="#b8c7d8",
                                    font=("Segoe UI", 9, "bold"))
        self.score_label.pack(side="right")
        self.signal_details = tk.Label(self.signal_card, text="Chưa có dữ liệu phân tích.",
                                       bg="#172231", fg="#d5dfeb", justify="left",
                                       anchor="w", font=("Segoe UI", 9))
        self.signal_details.pack(fill="x", padx=12, pady=(0, 4))
        self.early_warning_label = tk.Label(
            self.signal_card, text="EARLY WARNING · NONE",
            bg="#172231", fg="#93a7bd", justify="left", anchor="w",
            font=("Segoe UI", 8, "bold"),
        )
        self.early_warning_label.pack(fill="x", padx=12, pady=(0, 2))
        self.early_warning_details = tk.Label(
            self.signal_card, text="Chưa có dấu hiệu cấu trúc sớm.",
            bg="#172231", fg="#aab9c9", justify="left", anchor="w",
            wraplength=620, font=("Segoe UI", 8),
        )
        self.early_warning_details.pack(fill="x", padx=12, pady=(0, 8))

        tk.Label(score_panel, text="ENTRY SCORE", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(3, 4))
        self.score_tree = ttk.Treeview(score_panel, columns=("long", "short"),
                                       show="headings", height=8)
        self.score_tree.heading("long", text="LONG")
        self.score_tree.heading("short", text="SHORT")
        self.score_tree.column("long", width=190, minwidth=150, anchor="w")
        self.score_tree.column("short", width=190, minwidth=150, anchor="w")
        self.score_tree.pack(fill="x", expand=False, padx=8, pady=(0, 6))

        history_panel = tk.Frame(score_panel, bg="#172231")
        history_panel.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        history_header = tk.Frame(history_panel, bg="#172231")
        history_header.pack(fill="x", pady=(0, 4))
        tk.Label(
            history_header, text="ENTRY HISTORY · ENTRY READY ONLY",
            bg="#172231", fg="#dce6f2", font=("Segoe UI", 8, "bold")
        ).pack(side="left")
        self.entry_history_count_label = tk.Label(
            history_header, text="0 total · CSV", bg="#172231", fg="#90a3b8",
            font=("Segoe UI", 7)
        )
        self.entry_history_count_label.pack(side="right", padx=(4, 6))
        self.entry_history_view_button = ttk.Button(
            history_header, text="Xem snapshot", command=self._view_entry_snapshot
        )
        self.entry_history_view_button.pack(side="right", padx=(0, 4))
        self.entry_snapshot_upload_button = ttk.Button(
            history_header, text="↑ Upload snapshot",
            command=self._upload_entry_snapshot,
        )
        self.entry_snapshot_upload_button.pack(side="right", padx=(0, 4))
        self.entry_history_clear_button = ttk.Button(
            history_header, text="Xóa lịch sử", command=self._clear_entry_history
        )
        self.entry_history_clear_button.pack(side="right")
        history_table_frame = tk.Frame(history_panel, bg="#172231")
        history_table_frame.pack(fill="both", expand=True)
        self.entry_history_tree = ttk.Treeview(
            history_table_frame,
            columns=("time", "side", "setup", "entry", "sl", "tp1", "tp2", "score", "context"),
            show="headings",
            height=8,
        )
        history_columns = (
            ("time", "TIME", 105, "center"),
            ("side", "SIDE", 52, "center"),
            ("setup", "SETUP", 90, "center"),
            ("entry", "ENTRY", 72, "e"),
            ("sl", "SL", 72, "e"),
            ("tp1", "TP1", 72, "e"),
            ("tp2", "TP2", 72, "e"),
            ("score", "SCORE", 52, "center"),
            ("context", "CTX", 42, "center"),
        )
        for column, heading, width, anchor in history_columns:
            self.entry_history_tree.heading(column, text=heading)
            self.entry_history_tree.column(
                column, width=width, minwidth=width, anchor=anchor, stretch=False
            )
        self.entry_history_tree.tag_configure("LONG", foreground="#4ade80")
        self.entry_history_tree.tag_configure("SHORT", foreground="#fb7185")
        history_y_scroll = ttk.Scrollbar(
            history_table_frame, orient="vertical", command=self.entry_history_tree.yview
        )
        history_x_scroll = ttk.Scrollbar(
            history_table_frame, orient="horizontal", command=self.entry_history_tree.xview
        )
        self.entry_history_tree.configure(
            yscrollcommand=history_y_scroll.set, xscrollcommand=history_x_scroll.set
        )
        self.entry_history_tree.grid(row=0, column=0, sticky="nsew")
        history_y_scroll.grid(row=0, column=1, sticky="ns")
        history_x_scroll.grid(row=1, column=0, sticky="ew")
        history_table_frame.grid_rowconfigure(0, weight=1)
        history_table_frame.grid_columnconfigure(0, weight=1)
        self.entry_history_tree.bind("<Double-1>", lambda _event: self._view_entry_snapshot())

        diagnostics = tk.Frame(self.root, bg="#172231", highlightbackground="#25384c", highlightthickness=1)
        diagnostics.pack(fill="x", padx=14, pady=(0, 5))
        tk.Label(diagnostics, text="DATA STATUS / ENTRY REASONS", bg="#172231", fg="#90a3b8",
                 font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=9, pady=(5, 2))
        text_frame = tk.Frame(diagnostics, bg="#172231")
        text_frame.pack(fill="x", padx=8, pady=(0, 6))
        self.data_text = tk.Text(text_frame, bg="#172231", fg="#cbd5e1",
                                 insertbackground="#ffffff", relief="flat",
                                 wrap="word", height=4, font=("Consolas", 8))
        data_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.data_text.yview)
        self.data_text.configure(yscrollcommand=data_scroll.set)
        self.data_text.pack(side="left", fill="x", expand=True)
        data_scroll.pack(side="right", fill="y")
        self.data_text.configure(state="disabled")

        footer = tk.Frame(self.root, bg="#101722")
        footer.pack(fill="x", padx=14, pady=(0, 7))
        self.footer_label = tk.Label(footer, text="RAM ONLY · NO DATABASE · MANUAL EXECUTION",
                                     bg="#101722", fg="#71869d", font=("Segoe UI", 8))
        self.footer_label.pack(side="left")
        self.last_scan_label = tk.Label(footer, text="Chưa quét", bg="#101722", fg="#71869d",
                                        font=("Segoe UI", 8))
        self.last_scan_label.pack(side="right")

    def _resize_main_dashboard(self, width):
        self.root.update_idletasks()
        x = max(8, self.root.winfo_x())
        y = max(8, self.root.winfo_y())
        height = max(720, self.root.winfo_height())
        screen_width = self.root.winfo_screenwidth()
        width = min(width, max(680, screen_width - 16))
        if x + width > screen_width - 8:
            x = max(8, screen_width - width - 8)
        self.root.geometry("%dx%d+%d+%d" % (width, height, x, y))

    def _hide_binance_data_panel(self):
        self.market_panel.grid_remove()
        self.binance_data_visible = False
        self.binance_panel_toggle_button.configure(text="Hiện BINANCE DATA")
        self.content_panel.grid_columnconfigure(1, minsize=0)
        self.root.minsize(680, 720)
        self._resize_main_dashboard(720)

    def _toggle_binance_data_panel(self):
        if self.binance_data_visible:
            self._hide_binance_data_panel()
            return
        self.content_panel.grid_columnconfigure(1, minsize=520)
        self.market_panel.grid(row=0, column=1, sticky="nsew", padx=(7, 0))
        self.binance_data_visible = True
        self.binance_panel_toggle_button.configure(text="Ẩn BINANCE DATA")
        screen_width = self.root.winfo_screenwidth()
        self.root.minsize(min(1180, screen_width - 16), 720)
        self._resize_main_dashboard(1220)

    def _toggle_api_key_visibility(self):
        self.api_key_visible = not self.api_key_visible
        self.api_key_entry.configure(show="" if self.api_key_visible else "*")
        self.api_key_reveal_button.configure(
            text="Ẩn" if self.api_key_visible else "Hiện"
        )

    def _apply_api_key(self):
        if self.scan_running:
            self.api_key_status.configure(
                text="Đợi lượt quét hiện tại xong rồi áp dụng",
                fg="#fbbf24",
            )
            return
        key = self.api_key_var.get().strip()
        if not key:
            self._clear_api_key()
            return
        try:
            save_api_key(key)
        except CredentialStoreError as exc:
            messagebox.showerror(
                "Không thể lưu Binance API key",
                "Key chưa được áp dụng vì không lưu được file mã hóa.\n\n%s" % exc,
            )
            return
        self.market_data.set_api_key(key)
        self.api_key_source = "file"
        self.api_key_load_error = ""
        self.api_key_status.configure(
            text="Đã lưu key mã hóa DPAPI · đang kiểm tra Top Trader",
            fg="#4ade80",
        )
        self.request_scan("Lưu và áp dụng Binance API key")

    def _clear_api_key(self):
        if self.scan_running:
            self.api_key_status.configure(
                text="Đợi lượt quét hiện tại xong rồi xóa key",
                fg="#fbbf24",
            )
            return
        try:
            delete_api_key()
        except CredentialStoreError as exc:
            messagebox.showerror("Không thể xóa Binance API key", str(exc))
            return
        self.api_key_var.set("")
        self.market_data.set_api_key("")
        self.api_key_source = ""
        self.api_key_status.configure(
            text="Đã xóa key khỏi RAM và file mã hóa",
            fg="#93a7bd",
        )
        self.request_scan("Xóa Binance API key")

    def _update_market_metric(self, key, value):
        target = self._market_metric_items.get(key)
        if not target:
            return
        item, value_column = target
        values = list(self.market_tree.item(item, "values"))
        if len(values) <= value_column:
            return
        values[value_column] = value
        self.market_tree.item(item, values=values)

    def _set_status(self, text, good=False):
        self.status_label.configure(
            text=text,
            bg="#174a3a" if good else "#493c24",
            fg="#c9f7dd" if good else "#f9dda0",
        )

    def _schedule_realtime_tick(self):
        self.root.after(500, self._realtime_tick)

    def _realtime_tick(self):
        try:
            live = self.realtime.snapshot()
            markets = live.get("markets", {})
            futures = markets.get("futures", {})
            spot = markets.get("spot", {})
            price = futures.get("price") or spot.get("price")

            live_trade = all(
                markets.get(name, {}).get("trade_connected")
                and markets.get(name, {}).get("trade_fresh")
                and markets.get(name, {}).get("trade_window_ready_1m")
                and markets.get(name, {}).get("trade_window_ready_5m")
                and markets.get(name, {}).get("delta_1m_quote") is not None
                and markets.get(name, {}).get("delta_5m_quote") is not None
                for name in ("spot", "futures")
            )
            live_depth = all(
                markets.get(name, {}).get("depth_ready")
                and markets.get(name, {}).get("book_fresh")
                for name in ("spot", "futures")
            )
            full_depth_band = all(
                markets.get(name, {}).get("depth_coverage")
                for name in ("spot", "futures")
            )
            if live_trade and live_depth:
                suffix = "BAND FULL" if full_depth_band else "BAND PARTIAL"
                self.realtime_label.configure(
                    text="TRADE DELTA + DEPTH LIVE · " + suffix,
                    fg="#4ade80" if full_depth_band else "#fbbf24",
                )
            elif live_trade:
                self.realtime_label.configure(text="TRADE DELTA: LIVE · DEPTH: SYNCING", fg="#fbbf24")
            else:
                self.realtime_label.configure(
                    text="TRADE DELTA: WAIT · DEPTH: %s" % ("LIVE" if live_depth else "SYNCING"),
                    fg="#fbbf24" if live_depth else "#fb923c",
                )

            # Refresh the signal from live inputs, never from stale book or trade values.
            if self.last_snapshot is not None:
                snapshot = self.last_snapshot
                snapshot["realtime"] = live
                snapshot.setdefault("depth", {})
                for name in ("spot", "futures"):
                    row = markets.get(name, {})
                    snapshot["depth"][name] = row.get("depth") if row.get("depth_ready") else None
                # Keep snapshot["flow"] immutable: it is the REST closed-candle
                # reference series. WebSocket windows stay in snapshot["realtime"].
                self.last_analysis = analyze_market(snapshot)
                if price is not None:
                    self.last_analysis["price"] = price
                self._render(snapshot, self.last_analysis)
        except Exception:
            self.realtime_label.configure(text="REALTIME STREAM: UNAVAILABLE", fg="#fb7185")
        self._schedule_realtime_tick()

    def _manual_refresh(self):
        self.request_scan("Refresh thủ công")

    def _upload_report(self):
        if self.scan_running:
            messagebox.showinfo("Report", "Đợi lượt quét hiện tại hoàn tất rồi upload report.")
            return
        if not self.last_snapshot or not self.last_analysis:
            messagebox.showwarning("Report", "Chưa có snapshot Binance để tạo report. Hãy Refresh trước.")
            return
        confirmed = messagebox.askyesno(
            "Upload report lên GitHub",
            "Báo cáo chẩn đoán sẽ được commit vào repo dkmbm11-pixel/2. "
            "Repo có thể ở chế độ công khai. Report gồm trạng thái dữ liệu, lỗi API, "
            "số mẫu nến, realtime và kết quả phân tích; không gồm API key hoặc token.\n\n"
            "Bạn xác nhận upload report này?",
        )
        if not confirmed:
            return

        try:
            token = load_github_token()
        except CredentialStoreError as exc:
            messagebox.showerror("GitHub credential", str(exc))
            return
        if not token:
            token = simpledialog.askstring(
                "GitHub upload token",
                "Nhập GitHub Fine-grained Personal Access Token.\n"
                "Chỉ cấp quyền Contents: Read and write cho repo dkmbm11-pixel/2.\n"
                "Không nhập Binance API Key ở đây.",
                show="*",
                parent=self.root,
            )
            if not token:
                return
            token = token.strip()
            try:
                save_github_token(token)
            except CredentialStoreError as exc:
                messagebox.showerror("Không thể lưu GitHub token", str(exc))
                return

        secrets = [self.market_data.api_key, token]
        report = build_diagnostic_report(
            self.last_snapshot, self.last_analysis, APP_VERSION, secrets=secrets
        )
        self.upload_report_button.configure(state="disabled", text="↑ Uploading...")
        worker = threading.Thread(
            target=self._upload_report_worker,
            args=(report, token),
            daemon=True,
        )
        worker.start()

    def _upload_report_worker(self, report, token):
        result = None
        error = None
        try:
            result = upload_diagnostic_report(report, token)
        except GitHubReportError as exc:
            error = str(exc)
            if exc.status_code in (401, 403):
                try:
                    delete_github_token()
                except CredentialStoreError:
                    pass
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
        self.root.after(0, self._upload_report_finished, result, error)

    def _upload_report_finished(self, result, error):
        self.upload_report_button.configure(state="normal", text="↑ Up Report")
        if error:
            messagebox.showerror("GitHub report upload failed", error)
            return
        if result:
            messagebox.showinfo(
                "Report uploaded",
                "Đã upload report lên GitHub.\n\nFile: %s\nSize: %s bytes\n\n%s" % (
                    result.get("path"), result.get("size_bytes"), result.get("url")
                ),
            )

    def request_scan(self, source):
        if self.scan_running:
            self.refresh_queued = True
            self._set_status("ĐANG QUÉT — Refresh đã xếp hàng")
            self.refresh_button.configure(text="↻  Refresh đã xếp hàng")
            return
        self.scan_running = True
        self.api_key_apply_button.configure(state="disabled")
        self.api_key_clear_button.configure(state="disabled")
        self.refresh_button.configure(text="↻  Đang quét...")
        self._set_status("ĐANG QUÉT — " + source)
        worker = threading.Thread(target=self._scan_worker, args=(source,), daemon=True)
        worker.start()

    def _scan_worker(self, source):
        snapshot = None
        analysis = None
        error = None
        try:
            snapshot = self.market_data.fetch_snapshot()
            snapshot['realtime'] = self.realtime.snapshot()
            analysis = analyze_market(snapshot)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            error += "\n" + traceback.format_exc(limit=3)
        self.root.after(0, self._scan_finished, source, snapshot, analysis, error)

    def _scan_finished(self, source, snapshot, analysis, error):
        self.scan_running = False
        self.api_key_apply_button.configure(state="normal")
        self.api_key_clear_button.configure(state="normal")
        self.refresh_button.configure(text="↻  Refresh ngay")
        self.scan_count += 1
        if error:
            self._set_status("LỖI QUÉT — kiểm tra kết nối")
            self._write_data_text(error)
        else:
            snapshot["realtime"] = self.realtime.snapshot()
            analysis = analyze_market(snapshot)
            self.last_snapshot = snapshot
            self.last_analysis = analysis
            self.upload_report_button.configure(state="normal")
            if snapshot.get("api_key_configured"):
                trader_count = sum(bool(snapshot.get(key)) for key in (
                    "top_trader_account", "top_trader_position"
                ))
                if trader_count == 2:
                    key_status = "API key hợp lệ · đã tải đủ 2 dữ liệu Top Trader"
                    key_color = "#4ade80"
                elif trader_count == 1:
                    key_status = "Key đã kết nối · Top Trader chỉ tải được một phần"
                    key_color = "#fbbf24"
                else:
                    key_status = "Đã nhập key nhưng Top Trader chưa tải được · kiểm tra API warning"
                    key_color = "#fb7185"
            else:
                key_status = "Chưa nhập key · Top Trader không khả dụng"
                key_color = "#93a7bd"
            self.api_key_status.configure(text=key_status, fg=key_color)
            self._render(snapshot, analysis)
            if analysis.get("entry_data_ok"):
                self._set_status("BINANCE DATA + REALTIME OK", good=True)
            elif snapshot.get("critical_ok"):
                self._set_status("REST DATA OK · REALTIME CHƯA ĐỦ")
            else:
                self._set_status("BINANCE DATA CHƯA ĐỦ")
        self.last_scan_label.configure(text="Lượt %d · %s" % (
            self.scan_count, datetime.now().strftime("%H:%M:%S")
        ))
        if self.refresh_queued:
            self.refresh_queued = False
            self.refresh_button.configure(text="↻  Đang chạy lượt xếp hàng...")
            self.request_scan("Refresh xếp hàng")
            return
        self._schedule_next_scan()

    def _schedule_next_scan(self):
        if self._timer_id is not None:
            try:
                self.root.after_cancel(self._timer_id)
            except tk.TclError:
                pass
            self._timer_id = None
        if self.auto_scan.get():
            self._timer_id = self.root.after(SCAN_INTERVAL_MS, self._auto_tick)

    def _toggle_auto_scan(self):
        self._schedule_next_scan()

    def _auto_tick(self):
        self._timer_id = None
        if self.auto_scan.get():
            self.request_scan("Lịch tự động 10 giây")
        self._schedule_next_scan()

    def _insert_entry_history_row(self, record, at_top=False):
        self.entry_history_sequence += 1
        iid = "entry_%d" % self.entry_history_sequence
        self.entry_history_tree.insert(
            "", 0 if at_top else "end", iid=iid, tags=(record["direction"],),
            values=(
                record["timestamp"], record["direction"], record["setup"],
                fmt_price(record["entry"]), fmt_price(record["stop_loss"]),
                fmt_price(record["tp1"]), fmt_price(record["tp2"]), record["score"],
                "OK" if record.get("snapshot_json") else "—",
            ),
        )
        self.entry_history_by_iid[iid] = record

    def _view_entry_snapshot(self):
        selected = self.entry_history_tree.selection()
        if not selected:
            messagebox.showinfo("ENTRY snapshot", "Chọn một dòng ENTRY HISTORY trước.")
            return
        record = self.entry_history_by_iid.get(selected[0])
        if not record:
            messagebox.showwarning("ENTRY snapshot", "Không tìm thấy dữ liệu của dòng đã chọn.")
            return
        raw_snapshot = record.get("snapshot_json") or ""
        if not raw_snapshot:
            messagebox.showinfo(
                "ENTRY snapshot chưa có",
                "Đây là bản ghi lịch sử cũ, được tạo trước khi tool lưu snapshot. "
                "Không thể khôi phục dữ liệu Binance tại thời điểm đó.",
            )
            return
        try:
            snapshot_data = json.loads(raw_snapshot)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            messagebox.showerror("ENTRY snapshot lỗi", str(exc))
            return
        window = tk.Toplevel(self.root)
        window.title("ENTRY SNAPSHOT · %s · %s" % (
            record.get("direction", "—"), record.get("timestamp", "—")
        ))
        window.geometry("980x720")
        window.minsize(720, 520)
        window.configure(bg="#101722")
        text_frame = tk.Frame(window, bg="#101722")
        text_frame.pack(fill="both", expand=True, padx=10, pady=10)
        body = tk.Text(
            text_frame, wrap="none", bg="#172231", fg="#dce6f2",
            insertbackground="#ffffff", relief="flat", font=("Consolas", 9),
        )
        y_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=body.yview)
        x_scroll = ttk.Scrollbar(text_frame, orient="horizontal", command=body.xview)
        body.configure(yscrollcommand=y_scroll.set, xscrollcommand=x_scroll.set)
        body.grid(row=0, column=0, sticky="nsew")
        y_scroll.grid(row=0, column=1, sticky="ns")
        x_scroll.grid(row=1, column=0, sticky="ew")
        text_frame.grid_rowconfigure(0, weight=1)
        text_frame.grid_columnconfigure(0, weight=1)
        body.insert("1.0", json.dumps(snapshot_data, ensure_ascii=False, indent=2, allow_nan=False))
        body.configure(state="disabled")
        footer = tk.Frame(window, bg="#101722")
        footer.pack(fill="x", padx=10, pady=(0, 10))
        ttk.Button(
            footer, text="Copy JSON",
            command=lambda: self._copy_entry_snapshot(raw_snapshot),
        ).pack(side="right")

    def _upload_entry_snapshot(self):
        selected = self.entry_history_tree.selection()
        if not selected:
            messagebox.showinfo("Upload snapshot", "Chọn một dòng ENTRY HISTORY trước.")
            return
        record = self.entry_history_by_iid.get(selected[0])
        if not record:
            messagebox.showwarning("Upload snapshot", "Không tìm thấy dữ liệu của dòng đã chọn.")
            return
        raw_snapshot = record.get("snapshot_json") or ""
        if not raw_snapshot:
            messagebox.showinfo(
                "Snapshot chưa có",
                "Dòng lịch sử cũ không có dữ liệu Binance tại thời điểm vào lệnh. "
                "Chỉ snapshot của ENTRY mới được tạo từ phiên bản này mới upload được.",
            )
            return
        try:
            snapshot_data = json.loads(raw_snapshot)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            messagebox.showerror("Snapshot lỗi", str(exc))
            return

        confirmed = messagebox.askyesno(
            "Upload ENTRY snapshot lên GitHub",
            "Chỉ upload snapshot của dòng đang chọn vào repo dkmbm11-pixel/2 "
            "trong thư mục snapshots/btc-liquidity-hunter/. "
            "Repo có thể ở chế độ công khai. Snapshot không chứa API key hoặc GitHub token.\n\n"
            "Bạn xác nhận upload?",
        )
        if not confirmed:
            return
        try:
            token = load_github_token()
        except CredentialStoreError as exc:
            messagebox.showerror("GitHub credential", str(exc))
            return
        if not token:
            token = simpledialog.askstring(
                "GitHub upload token",
                "Nhập GitHub Fine-grained Personal Access Token.\n"
                "Chỉ cấp quyền Contents: Read and write cho repo dkmbm11-pixel/2.\n"
                "Không nhập Binance API Key ở đây.",
                show="*",
                parent=self.root,
            )
            if not token:
                return
            token = token.strip()
            try:
                save_github_token(token)
            except CredentialStoreError as exc:
                messagebox.showerror("Không thể lưu GitHub token", str(exc))
                return

        entry_metadata = {
            key: record.get(key)
            for key in (
                "timestamp", "direction", "setup", "entry",
                "stop_loss", "tp1", "tp2", "score",
            )
        }
        secrets = [self.market_data.api_key, token]
        self.entry_snapshot_upload_button.configure(
            state="disabled", text="↑ Uploading..."
        )
        worker = threading.Thread(
            target=self._upload_entry_snapshot_worker,
            args=(snapshot_data, entry_metadata, token, secrets),
            daemon=True,
        )
        worker.start()

    def _upload_entry_snapshot_worker(self, snapshot_data, entry_metadata, token, secrets):
        result = None
        error = None
        try:
            result = upload_entry_snapshot(
                snapshot_data, entry_metadata, token, secrets=secrets
            )
        except GitHubReportError as exc:
            error = str(exc)
            if exc.status_code == 401:
                try:
                    delete_github_token()
                except CredentialStoreError:
                    pass
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
        self.root.after(
            0, self._upload_entry_snapshot_finished, result, error
        )

    def _upload_entry_snapshot_finished(self, result, error):
        self.entry_snapshot_upload_button.configure(
            state="normal", text="↑ Upload snapshot"
        )
        if error:
            messagebox.showerror("ENTRY snapshot upload failed", error)
            return
        if result:
            self._set_status("Đã upload ENTRY snapshot lên GitHub.", good=True)
            messagebox.showinfo(
                "ENTRY snapshot uploaded",
                "Đã upload snapshot của ENTRY được chọn.\n\nFile: %s\nSize: %s bytes\n\n%s" % (
                    result.get("path"), result.get("size_bytes"), result.get("url")
                ),
            )

    def _update_entry_history_count(self):
        if self.entry_history_load_error:
            suffix = "FILE READ ERROR"
        elif self.entry_history_file_error:
            suffix = "FILE WRITE ERROR"
        else:
            suffix = "CSV"
        self.entry_history_count_label.configure(
            text="%d total · %s" % (len(self.entry_history_records), suffix)
        )

    def _restore_entry_history_table(self):
        # Persist the full history in CSV, but keep the dashboard table compact.
        for record in reversed(self.entry_history_records[:self.entry_history_limit]):
            self._insert_entry_history_row(record)
        self._update_entry_history_count()

    def _record_entry_history(self, snapshot, analysis):
        if self.entry_history_load_error:
            return
        record = build_entry_history_record(analysis, snapshot=snapshot)
        if record is None:
            return
        fingerprint = entry_history_fingerprint(record)
        if fingerprint is None or fingerprint == self._last_entry_fingerprint:
            return
        self._last_entry_fingerprint = fingerprint
        self.entry_history_records.insert(0, record)
        self._insert_entry_history_row(record, at_top=True)
        rows = self.entry_history_tree.get_children()
        while len(rows) > self.entry_history_limit:
            oldest_iid = rows[-1]
            self.entry_history_tree.delete(oldest_iid)
            self.entry_history_by_iid.pop(oldest_iid, None)
            rows = self.entry_history_tree.get_children()
        try:
            save_entry_history_file(self.entry_history_records, self.entry_history_path)
            self.entry_history_file_error = ""
        except (OSError, csv.Error, ValueError) as exc:
            self.entry_history_file_error = str(exc)
            self._set_status("Không ghi được ENTRY history CSV: " + str(exc))
        self._update_entry_history_count()

    def _clear_entry_history(self):
        if not messagebox.askyesno(
            "Xóa lịch sử ENTRY",
            "Xóa toàn bộ ENTRY HISTORY trên bảng và file entry_history.csv?",
        ):
            return
        try:
            clear_entry_history_file(self.entry_history_path)
        except OSError as exc:
            messagebox.showerror("Không xóa được lịch sử", str(exc))
            return
        self.entry_history_records.clear()
        self.entry_history_by_iid.clear()
        self.entry_history_tree.delete(*self.entry_history_tree.get_children())
        self.entry_history_load_error = ""
        self.entry_history_file_error = ""
        current_record = build_entry_history_record(self.last_analysis or {})
        self._last_entry_fingerprint = entry_history_fingerprint(current_record)
        self._update_entry_history_count()
        self._set_status("Đã xóa lịch sử ENTRY và file CSV.", good=True)

    def _render(self, snapshot, analysis):
        self._record_entry_history(snapshot, analysis)
        decision = analysis.get("decision", "WAIT")
        signal = analysis.get("signal", {})
        direction = signal.get("direction", "—")
        score = signal.get("score", 0)
        self.decision_label.configure(
            text=(direction + " · ENTRY READY") if decision == "ENTRY READY" else "WAIT",
            fg="#4ade80" if decision == "ENTRY READY" and direction == "LONG"
            else ("#fb7185" if decision == "ENTRY READY" else "#facc15"),
        )
        self.score_label.configure(text="BEST SCORE %s/100 · BIAS %s" % (score, analysis.get("bias", "—")))
        if decision == "ENTRY READY":
            detail = (
                "Setup: {setup}    Entry: {entry}    SL: {sl}    TP1: {tp1}    TP2: {tp2}    R:R: {rr:.2f}\n"
                "Chỉ là tín hiệu tham khảo, chưa gửi lệnh. Xác nhận thủ công trước khi giao dịch."
            ).format(
                setup=signal.get("setup", "—"), entry=fmt_price(signal.get("entry")),
                sl=fmt_price(signal.get("stop_loss")), tp1=fmt_price(signal.get("tp1")),
                tp2=fmt_price(signal.get("tp2")), rr=signal.get("rr", 0),
            )
        else:
            detail = "Chưa đủ điều kiện vào lệnh. LONG %s/100 · SHORT %s/100. " % (
                analysis.get("long", {}).get("score", 0),
                analysis.get("short", {}).get("score", 0),
            )
            detail += "Hệ thống không ép tạo tín hiệu khi thiếu xác nhận."
        self.signal_details.configure(text=detail)
        early = analysis.get("early_candidate") or {}
        if early.get("active"):
            stage = early.get("stage", "STRUCTURE WATCH")
            direction_text = early.get("direction", "—")
            self.early_warning_label.configure(
                text="%s · %s · %s" % (
                    stage, direction_text, early.get("setup", "—")
                ),
                fg="#60a5fa" if stage == "EARLY CANDIDATE" else "#fbbf24",
            )
            early_reasons = early.get("reasons") or []
            early_text = (
                "Score hiện tại %s/100 · Giá %s · %s. "
                "Chỉ là cảnh báo chuẩn bị, CHƯA phải tín hiệu vào lệnh."
                % (
                    early.get("score", 0), fmt_price(early.get("price")),
                    "Delta 1M đã xác nhận" if early.get("live_1m_confirmed")
                    else "đang chờ Delta 1M xác nhận",
                )
            )
            if early_reasons:
                early_text += "  " + " | ".join(early_reasons[:4])
            self.early_warning_details.configure(text=early_text)
        else:
            self.early_warning_label.configure(
                text="EARLY WARNING · NONE",
                fg="#93a7bd",
            )
            self.early_warning_details.configure(
                text="Chưa có dấu hiệu cấu trúc sớm đủ đáng chú ý."
            )
        ticker = snapshot.get("ticker_24h", {})
        change = ticker.get("priceChangePercent")
        flow = snapshot.get("flow", {})
        spot_flow = flow.get("spot", {})
        futures_flow = flow.get("futures", {})
        oi = snapshot.get("open_interest", {})
        funding = snapshot.get("funding", {})
        taker = snapshot.get("taker_ratio") or {}
        global_ls = snapshot.get("global_long_short") or {}
        top_account = snapshot.get("top_trader_account") or {}
        top_position = snapshot.get("top_trader_position") or {}
        depth = snapshot.get("depth", {})
        spot_depth = depth.get("spot") or {}
        futures_depth = depth.get("futures") or {}
        mark_price = funding.get("mark_price")
        index_price = funding.get("index_price")
        basis = (
            (mark_price - index_price)
            if mark_price is not None and index_price is not None else None
        )
        basis_pct = (
            basis / index_price * 100.0
            if basis is not None and index_price else None
        )

        def ratio_display(row):
            if not isinstance(row, dict) or row.get("longShortRatio") is None:
                return "—"
            ratio = fmt_num(row.get("longShortRatio"), 3, "x")
            trend15 = fmt_num(row.get("change_15m_pct"), 2, "%")
            trend1h = fmt_num(row.get("change_1h_pct"), 2, "%")
            try:
                long_pct = float(row.get("longAccount")) * 100.0
                short_pct = float(row.get("shortAccount")) * 100.0
                return "%s · L %.1f%% / S %.1f%% · Δ15M %s · Δ1H %s" % (
                    ratio, long_pct, short_pct, trend15, trend1h
                )
            except (TypeError, ValueError):
                return "%s · Δ15M %s · Δ1H %s" % (ratio, trend15, trend1h)

        def depth_value(row, field, digits=3, suffix=" BTC"):
            value = row.get(field) if isinstance(row, dict) else None
            return fmt_num(value, digits, suffix)

        values = {
            "price": fmt_price(analysis.get("price")),
            "change": fmt_num(change, 2, "%"),
            "mark_price": fmt_price(mark_price),
            "index_price": fmt_price(index_price),
            "basis": (
                fmt_num(basis, 2, " USDT") + " (" + fmt_num(basis_pct, 4, "%") + ")"
                if basis is not None else "—"
            ),
            "spot_delta_1m": fmt_delta(flow_display_data(snapshot)["spot"]["1m"]["value"]) + " · " + flow_display_data(snapshot)["spot"]["1m"]["source"],
            "spot_delta_5m": fmt_delta(flow_display_data(snapshot)["spot"]["5m"]["value"]) + " · " + flow_display_data(snapshot)["spot"]["5m"]["source"],
            "spot_delta_15m": fmt_delta(flow_display_data(snapshot)["spot"]["15m"]["value"]) + " · " + flow_display_data(snapshot)["spot"]["15m"]["source"],
            "futures_delta_1m": fmt_delta(flow_display_data(snapshot)["futures"]["1m"]["value"]) + " · " + flow_display_data(snapshot)["futures"]["1m"]["source"],
            "futures_delta_5m": fmt_delta(flow_display_data(snapshot)["futures"]["5m"]["value"]) + " · " + flow_display_data(snapshot)["futures"]["5m"]["source"],
            "futures_delta_15m": fmt_delta(flow_display_data(snapshot)["futures"]["15m"]["value"]) + " · " + flow_display_data(snapshot)["futures"]["15m"]["source"],
            "taker_ratio": fmt_num(taker.get("buySellRatio"), 3, "x") + " · Δ15M " + fmt_num(taker.get("change_15m_pct"), 2, "%") + " · Δ1H " + fmt_num(taker.get("change_1h_pct"), 2, "%"),
            "oi": fmt_num(oi.get("current"), 2, " BTC"),
            "oi_5m": fmt_num(oi.get("change_5m_pct"), 3, "%"),
            "oi_15m": fmt_num(oi.get("change_15m_pct"), 3, "%"),
            "oi_1h": fmt_num(oi.get("change_1h_pct"), 3, "%"),
            "funding": fmt_num(
                funding.get("rate") * 100.0 if funding.get("rate") is not None else None,
                5, "%"
            ) + " · Δprev " + fmt_num((funding.get("change_since_previous") * 100.0) if funding.get("change_since_previous") is not None else None, 5, "%")
            + " · Δ3 obs " + fmt_num((funding.get("change_3_observations") * 100.0) if funding.get("change_3_observations") is not None else None, 5, "%"),
            "global_long_short": ratio_display(global_ls),
            "top_trader_account": ratio_display(top_account),
            "top_trader_position": ratio_display(top_position),
            "spot_best_bid": fmt_price(spot_depth.get("best_bid")),
            "spot_best_ask": fmt_price(spot_depth.get("best_ask")),
            "spot_bid_depth": depth_value(spot_depth, "bid_qty_0_5pct"),
            "spot_ask_depth": depth_value(spot_depth, "ask_qty_0_5pct"),
            "spot_imbalance": fmt_num(
                spot_depth.get("imbalance") * 100.0
                if spot_depth.get("imbalance") is not None else None, 2, "%"
            ),
            "spot_spread": fmt_num(spot_depth.get("spread_pct"), 4, "%"),
            "futures_best_bid": fmt_price(futures_depth.get("best_bid")),
            "futures_best_ask": fmt_price(futures_depth.get("best_ask")),
            "futures_bid_depth": depth_value(futures_depth, "bid_qty_0_5pct"),
            "futures_ask_depth": depth_value(futures_depth, "ask_qty_0_5pct"),
            "futures_imbalance": fmt_num(
                futures_depth.get("imbalance") * 100.0
                if futures_depth.get("imbalance") is not None else None, 2, "%"
            ),
            "futures_spread": fmt_num(futures_depth.get("spread_pct"), 4, "%"),
        }
        for key, value in values.items():
            self._update_market_metric(key, value)
        self.score_tree.delete(*self.score_tree.get_children())
        long_result = analysis.get("long", {})
        short_result = analysis.get("short", {})
        rows = [
            ("Tổng điểm", str(long_result.get("score", 0)), str(short_result.get("score", 0))),
            ("Setup", long_result.get("setup", "—"), short_result.get("setup", "—")),
            ("1M confirm", "Có" if any("1M đã phá" in s for s in long_result.get("reasons", [])) else "Không",
             "Có" if any("1M đã phá" in s for s in short_result.get("reasons", [])) else "Không"),
            ("Realtime Delta", "OK" if long_result.get("flow", {}).get("realtime_ready") else "WAIT",
             "OK" if short_result.get("flow", {}).get("realtime_ready") else "WAIT"),
            ("Dynamic Depth", "OK" if long_result.get("live_market_quality", {}).get("ok") else "WAIT",
             "OK" if short_result.get("live_market_quality", {}).get("ok") else "WAIT"),
            ("Depth Band ±0.5%", "FULL" if all((snapshot.get("realtime") or {}).get("markets", {}).get(name, {}).get("depth_coverage") for name in ("spot", "futures")) else "PARTIAL",
             "FULL" if all((snapshot.get("realtime") or {}).get("markets", {}).get(name, {}).get("depth_coverage") for name in ("spot", "futures")) else "PARTIAL"),
            ("Flow confirm", "Có" if long_result.get("flow", {}).get("confirmed") else "Không",
             "Có" if short_result.get("flow", {}).get("confirmed") else "Không"),
            ("Entry status", "READY" if long_result.get("ready") else "WAIT",
             "READY" if short_result.get("ready") else "WAIT"),
        ]
        for name, long_value, short_value in rows:
            self.score_tree.insert("", "end", values=(name + ": " + long_value, name + ": " + short_value))
        self.score_tree.heading("long", text="LONG")
        self.score_tree.heading("short", text="SHORT")

        lines = []
        lines.append("As of: " + utc_text(snapshot.get("as_of_ms")))
        lines.append("Required REST datasets: " + ("OK" if snapshot.get("critical_ok") else "PARTIAL"))
        quality = snapshot.get("data_quality") or {}
        latency = quality.get("endpoint_latency_ms") or {}
        max_latency = max(latency.values()) if latency else None
        lines.append("API data_quality: %s · endpoints %d · max latency %s ms" % (
            "PASS" if quality.get("ok") else "FAIL",
            len(latency),
            int(max_latency) if max_latency is not None else "—",
        ))
        lines.append("Top Trader data: " + ("API key configured" if snapshot.get("api_key_configured") else "API key not set; other public data remains active"))
        live_markets = (snapshot.get("realtime") or {}).get("markets", {})
        lines.append("Flow source: WebSocket Spot trade + Futures aggTrade only after full 1M/5M windows (60s/300s); WebSocket 15M Delta is separate and valid only after 900s. REST closed 1M Kline flow is display-only and never Entry-valid.")
        for name in ("spot", "futures"):
            live_row = live_markets.get(name, {})
            lines.append("%s trade: %s · trades 1M %s · age %sms" % (
                name.upper(), "LIVE" if live_row.get("trade_fresh") else "STALE/WAIT",
                live_row.get("trade_count_1m", 0), live_row.get("trade_age_ms", "—")
            ))
            lines.append("%s depth: %s · synced %s · coverage ±0.5%% %s" % (
                name.upper(), "LIVE" if live_row.get("depth_ready") else "WAIT",
                live_row.get("depth_synced", False), live_row.get("depth_coverage", False)
            ))
        lines.append("Realtime trade samples: Spot %s 1M / %s 5M / %s 15M · Futures %s 1M / %s 5M / %s 15M" % (
            live_markets.get("spot", {}).get("trade_count_1m", 0),
            live_markets.get("spot", {}).get("trade_count_5m", 0),
            live_markets.get("spot", {}).get("trade_count_15m", 0),
            live_markets.get("futures", {}).get("trade_count_1m", 0),
            live_markets.get("futures", {}).get("trade_count_5m", 0),
            live_markets.get("futures", {}).get("trade_count_15m", 0),
        ))
        for name in ("spot", "futures"):
            row = live_markets.get(name, {})
            lines.append("%s Delta window coverage: 1M %sms/%sms ready %s · 5M %sms/%sms ready %s · 15M %sms/%sms ready %s" % (
                name.upper(),
                row.get("trade_window_coverage_ms_1m", 0), 60_000, row.get("trade_window_ready_1m", False),
                row.get("trade_window_coverage_ms_5m", 0), 300_000, row.get("trade_window_ready_5m", False),
                row.get("trade_window_coverage_ms_15m", 0), 900_000, row.get("trade_window_ready_15m", False),
            ))
        lines.append("Funding trend is measured between Binance funding observations, not synthetic 15M/1H candles.")
        if snapshot.get("missing_required"):
            lines.append("")
            lines.append("MISSING / STALE REQUIRED DATA:")
            lines.extend("• " + item for item in snapshot["missing_required"])
        if snapshot.get("optional_missing"):
            lines.append("")
            lines.append("OPTIONAL DATA:")
            lines.extend("• " + item for item in snapshot["optional_missing"])
        errors = snapshot.get("errors", {})
        if errors:
            lines.append("")
            lines.append("API WARNINGS:")
            lines.extend("%s: %s" % (key, value[:180]) for key, value in errors.items())
        lines.append("")
        lines.append("LATEST DECISION REASONS:")
        lines.extend("• " + item for item in signal.get("reasons", [])[:10])
        for title, key in (
            ("Top Trader Account Ratio", "top_trader_account"),
            ("Top Trader Position Ratio", "top_trader_position"),
        ):
            row = snapshot.get(key)
            lines.append("")
            if row:
                ratio = fmt_num(row.get("longShortRatio"), 3, "x")
                lines.append(title + ": available · L/S " + ratio)
            elif snapshot.get("api_key_configured"):
                lines.append(title + ": unavailable (check API warning)")
            else:
                lines.append(title + ": not loaded (Binance API key required)")
        self._write_data_text("\n".join(lines))


    def _write_data_text(self, value):
        self.data_text.configure(state="normal")
        self.data_text.delete("1.0", "end")
        self.data_text.insert("1.0", value)
        self.data_text.configure(state="disabled")

    def _close(self):
        for timer_id in (self._timer_id,):
            if timer_id is not None:
                try:
                    self.root.after_cancel(timer_id)
                except tk.TclError:
                    pass
        self.realtime.stop()
        self.root.destroy()


def main():
    root = tk.Tk()
    LiquidityHunterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
