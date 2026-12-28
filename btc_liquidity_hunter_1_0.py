# -*- coding: utf-8 -*-
"""BTC Liquidity Hunter 1.0 - public API, RAM-only signal dashboard."""
from __future__ import annotations

import os
import sys
import threading
import traceback
import tkinter as tk
from tkinter import ttk, messagebox
from datetime import datetime, timezone

from market_data import BinanceMarketData
from coinglass_browser import CoinGlassBrowserFeed
from signal_engine import analyze_market
from realtime_stream import BinanceRealtimeStream


APP_VERSION = "1.0.0"
APP_ID = "BTC_LIQUIDITY_HUNTER_1_0"
SCAN_INTERVAL_MS = 60_000
WALL_EVENTS_INTERVAL_MS = 10_000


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


def utc_text(ms):
    try:
        return datetime.fromtimestamp(float(ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (TypeError, ValueError, OverflowError):
        return "—"


class LiquidityHunterApp:
    def __init__(self, root):
        self.root = root
        self.root.title("BTC Liquidity Hunter 1.0")
        self.root.geometry("1220x850")
        self.root.minsize(980, 680)
        self.root.configure(bg="#101722")
        self.market_data = BinanceMarketData()
        self.coinglass = CoinGlassBrowserFeed()
        self.realtime = BinanceRealtimeStream()
        self.realtime.start()
        self.scan_running = False
        self.refresh_queued = False
        self.auto_scan = tk.BooleanVar(value=True)
        self.last_snapshot = None
        self.last_analysis = None
        self.scan_count = 0
        self._timer_id = None
        self._wall_events_timer_id = None
        self.wall_events_running = False
        self.latest_wall_events = {
            "available": False, "tab_found": False, "tab_selected": False,
            "events": [], "source": "CoinGlass visible Wall events tab",
        }
        self._closing = False
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self._schedule_realtime_tick()
        self._set_status("Đang khởi tạo — Binance API + CoinGlass browser, không lưu database.")
        self._request_wall_events_scan()
        self._schedule_wall_events_tick()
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
        tk.Label(header, text="1.0  ·  BINANCE + COINGLASS",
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
        ttk.Button(controls, text="Mở CoinGlass", command=self._open_coinglass).pack(side="left", padx=(6, 0))
        ttk.Checkbutton(controls, text="Tự quét 1 phút", variable=self.auto_scan,
                        command=self._toggle_auto_scan).pack(side="left", padx=12)
        tk.Label(controls, text="SIGNAL MODE · XÁC NHẬN THỦ CÔNG · KHÔNG GỬI LỆNH",
                 bg="#101722", fg="#90a3b8", font=("Segoe UI", 8)).pack(side="right")
        self.auto_trade_button = ttk.Button(controls, text="Auto Trade OFF", state="disabled")
        self.auto_trade_button.pack(side="right", padx=(0, 10))

        self.signal_card = tk.Frame(self.root, bg="#172231", highlightbackground="#314357",
                                    highlightthickness=1)
        self.signal_card.pack(fill="x", padx=14, pady=(0, 8))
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
        self.signal_details.pack(fill="x", padx=12, pady=(0, 8))

        content = tk.Frame(self.root, bg="#101722")
        content.pack(fill="both", expand=True, padx=14, pady=(0, 7))
        content.grid_columnconfigure(0, weight=2, minsize=330)
        content.grid_columnconfigure(1, weight=3, minsize=520)
        content.grid_rowconfigure(0, weight=1)

        left = tk.Frame(content, bg="#101722")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        right = tk.Frame(content, bg="#101722")
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        market_panel = tk.Frame(left, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        market_panel.pack(fill="x", pady=(0, 7))
        tk.Label(market_panel, text="BINANCE MARKET SNAPSHOT", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(7, 4))
        market_frame = tk.Frame(market_panel, bg="#172231")
        market_frame.pack(fill="x", padx=8, pady=(0, 8))
        self.market_tree = ttk.Treeview(market_frame, columns=("metric", "value"),
                                        show="headings", height=8)
        self.market_tree.heading("metric", text="METRIC")
        self.market_tree.heading("value", text="VALUE")
        self.market_tree.column("metric", width=150, minwidth=125, anchor="w", stretch=True)
        self.market_tree.column("value", width=170, minwidth=125, anchor="e", stretch=True)
        self.market_tree.pack(fill="x", expand=True)
        self.market_metric_labels = {
            "price": "BTC price",
            "change": "24H change",
            "spot_delta": "Spot Delta 5M",
            "futures_delta": "Futures Delta 5M",
            "oi": "Open Interest",
            "funding": "Funding rate",
            "long_short": "Global Long/Short",
            "book": "Binance depth imbalance",
        }
        self._market_metric_items = {}
        for key, label in self.market_metric_labels.items():
            self._market_metric_items[key] = self.market_tree.insert(
                "", "end", iid=key, values=(label, "—")
            )

        score_panel = tk.Frame(left, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        score_panel.pack(fill="both", expand=True)
        tk.Label(score_panel, text="ENTRY SCORE", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=10, pady=(7, 4))
        self.score_tree = ttk.Treeview(score_panel, columns=("long", "short"),
                                       show="headings", height=7)
        self.score_tree.heading("long", text="LONG")
        self.score_tree.heading("short", text="SHORT")
        self.score_tree.column("long", width=190, minwidth=150, anchor="w")
        self.score_tree.column("short", width=190, minwidth=150, anchor="w")
        self.score_tree.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        cg_panel = tk.Frame(right, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        cg_panel.pack(fill="x", pady=(0, 7))
        cg_header = tk.Frame(cg_panel, bg="#172231")
        cg_header.pack(fill="x", padx=10, pady=(7, 4))
        tk.Label(cg_header, text="COINGLASS ORDERBOOK DATA", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 9, "bold")).pack(side="left")
        self.cg_data_status_var = tk.StringVar(value="Đang chờ dữ liệu CoinGlass...")
        tk.Label(cg_header, textvariable=self.cg_data_status_var, bg="#172231",
                 fg="#9fb2c8", font=("Segoe UI", 8)).pack(side="right")
        cg_table_frame = tk.Frame(cg_panel, bg="#172231")
        cg_table_frame.pack(fill="x", padx=8, pady=(0, 8))
        self.cg_data_tree = ttk.Treeview(
            cg_table_frame, columns=("metric", "value", "detail"),
            show="headings", height=5
        )
        self.cg_data_tree.heading("metric", text="DỮ LIỆU")
        self.cg_data_tree.heading("value", text="GIÁ TRỊ")
        self.cg_data_tree.heading("detail", text="CHI TIẾT")
        self.cg_data_tree.column("metric", width=175, minwidth=135, anchor="w", stretch=True)
        self.cg_data_tree.column("value", width=145, minwidth=115, anchor="e", stretch=True)
        self.cg_data_tree.column("detail", width=160, minwidth=115, anchor="e", stretch=True)
        self.cg_data_tree.pack(fill="x", expand=True)
        self._cg_metric_items = {}
        for key, label in (
            ("bid_depth", "Bid depth ±0.5%"),
            ("ask_depth", "Ask depth ±0.5%"),
            ("imbalance", "Imbalance ±0.5%"),
            ("bid_wall", "Largest Bid Wall"),
            ("ask_wall", "Largest Ask Wall"),
        ):
            self._cg_metric_items[key] = self.cg_data_tree.insert(
                "", "end", iid="cg_" + key, values=(label, "—", "—")
            )

        wall_panel = tk.Frame(right, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        wall_panel.pack(fill="both", expand=True)
        wall_header = tk.Frame(wall_panel, bg="#172231")
        wall_header.pack(fill="x", padx=10, pady=(7, 4))
        tk.Label(wall_header, text="OFFICIAL COINGLASS WALL EVENTS", bg="#172231",
                 fg="#dce6f2", font=("Segoe UI", 9, "bold")).pack(side="left")
        self.cg_wall_status_var = tk.StringVar(value="Đang chờ đọc tab Wall events...")
        tk.Label(wall_header, textvariable=self.cg_wall_status_var,
                 bg="#172231", fg="#9fb2c8", font=("Segoe UI", 8)).pack(side="right")
        cg_events_frame = tk.Frame(wall_panel, bg="#172231")
        cg_events_frame.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.cg_wall_tree = ttk.Treeview(
            cg_events_frame, columns=("time", "event", "details"),
            show="headings", height=6
        )
        self.cg_wall_tree.heading("time", text="TIME")
        self.cg_wall_tree.heading("event", text="EVENT")
        self.cg_wall_tree.heading("details", text="VISIBLE ROW")
        self.cg_wall_tree.column("time", width=135, minwidth=105, anchor="center", stretch=False)
        self.cg_wall_tree.column("event", width=85, minwidth=75, anchor="center", stretch=False)
        self.cg_wall_tree.column("details", width=330, minwidth=190, anchor="w", stretch=True)
        cg_scroll = ttk.Scrollbar(cg_events_frame, orient="vertical", command=self.cg_wall_tree.yview)
        self.cg_wall_tree.configure(yscrollcommand=cg_scroll.set)
        self.cg_wall_tree.pack(side="left", fill="both", expand=True)
        cg_scroll.pack(side="right", fill="y")
        self.cg_wall_tree.tag_configure("filled", foreground="#86efac")
        self.cg_wall_tree.tag_configure("pulled", foreground="#fcd34d")
        self.cg_wall_tree.tag_configure("placed", foreground="#cbd5e1")
        self._render_coinglass_wall_events({"tab_found": False, "events": []})
        self._render_coinglass_metrics({})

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

    def _update_market_metric(self, key, value):
        item = self._market_metric_items.get(key)
        label = self.market_metric_labels.get(key, key)
        if item:
            self.market_tree.item(item, values=(label, value))

    def _render_coinglass_metrics(self, payload):
        payload = payload if isinstance(payload, dict) else {}
        available = bool(payload.get("available"))
        self.cg_data_status_var.set(
            "LIVE · VISIBLE PAGE" if available else "CHƯA CÓ SỐ LIỆU"
        )
        rows = {
            "bid_depth": (fmt_num(payload.get("bid_depth"), 2, " USD"), "Below · ±0.5%"),
            "ask_depth": (fmt_num(payload.get("ask_depth"), 2, " USD"), "Above · ±0.5%"),
            "imbalance": (fmt_num(payload.get("imbalance_pct"), 2, "%"), "±0.5%"),
            "bid_wall": (fmt_price(payload.get("largest_bid_wall_price")),
                         fmt_num(payload.get("largest_bid_wall_size"), 2, " USD")),
            "ask_wall": (fmt_price(payload.get("largest_ask_wall_price")),
                         fmt_num(payload.get("largest_ask_wall_size"), 2, " USD")),
        }
        for key, (value, detail) in rows.items():
            item = self._cg_metric_items.get(key)
            if item:
                self.cg_data_tree.item(item, values=(self.cg_data_tree.item(item, "values")[0], value, detail))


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
            if price is not None:
                self._update_market_metric("price", fmt_price(price))
            # Only let actual recent trade events overwrite the closed-1m-Kline
            # fallback. bookTicker-only traffic must never turn a missing delta into +0.
            if (spot.get("trade_connected") and spot.get("trade_fresh")
                    and spot.get("trade_count_5m", 0) > 0 and spot.get("delta_5m_quote") is not None):
                self._update_market_metric("spot_delta", fmt_delta(spot.get("delta_5m_quote")))
            if (futures.get("trade_connected") and futures.get("trade_fresh")
                    and futures.get("trade_count_5m", 0) > 0 and futures.get("delta_5m_quote") is not None):
                self._update_market_metric("futures_delta", fmt_delta(futures.get("delta_5m_quote")))
            spot_trade_live = spot.get("trade_connected") and spot.get("trade_fresh")
            futures_trade_live = futures.get("trade_connected") and futures.get("trade_fresh")
            books_live = all(
                markets.get(name, {}).get("book_connected")
                and markets.get(name, {}).get("book_fresh")
                for name in ("spot", "futures")
            )
            if spot_trade_live and futures_trade_live:
                label = "TRADE STREAM: LIVE"
                if not books_live:
                    label += " · BOOK PARTIAL"
                self.realtime_label.configure(text=label, fg="#4ade80" if books_live else "#fbbf24")
            else:
                spot_state = "LIVE" if spot_trade_live else "WAIT"
                futures_state = "LIVE" if futures_trade_live else "WAIT"
                self.realtime_label.configure(
                    text="SPOT TRADE: %s · FUTURES TRADE: %s" % (spot_state, futures_state),
                    fg="#fbbf24" if spot_trade_live or futures_trade_live else "#fb923c",
                )
        except Exception:
            self.realtime_label.configure(text="REALTIME STREAM: UNAVAILABLE", fg="#fb7185")
        self._schedule_realtime_tick()

    def _manual_refresh(self):
        self._request_wall_events_scan()
        self.request_scan("Refresh thủ công")

    def _open_coinglass(self):
        def worker():
            result = self.coinglass.open_page()
            self.root.after(0, self._coinglass_opened, result)
        threading.Thread(target=worker, name="Open-CoinGlass", daemon=True).start()

    def _coinglass_opened(self, result):
        if result.get("ok"):
            self._set_status("COINGLASS PAGE ĐÃ MỞ", good=True)
        else:
            self._set_status("KHÔNG MỞ ĐƯỢC COINGLASS")
            self._write_data_text(str(result.get("error", "Không rõ lỗi")))

    def request_scan(self, source):
        if self.scan_running:
            self.refresh_queued = True
            self._set_status("ĐANG QUÉT — Refresh đã xếp hàng")
            self.refresh_button.configure(text="↻  Refresh đã xếp hàng")
            return
        self.scan_running = True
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
            # CoinGlass numeric summary remains on the 60-second market scan.
            snapshot["coinglass"] = self.coinglass.snapshot()
            # Wall Events are polled independently and cached in RAM at 10-second cadence.
            snapshot["coinglass_wall_events"] = dict(self.latest_wall_events)
            analysis = analyze_market(snapshot)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            error += "\n" + traceback.format_exc(limit=3)
        self.root.after(0, self._scan_finished, source, snapshot, analysis, error)

    def _request_wall_events_scan(self):
        """Start one CoinGlass Wall Events read without overlapping another."""
        if self._closing or self.wall_events_running:
            return
        self.wall_events_running = True
        worker = threading.Thread(
            target=self._wall_events_worker,
            name="CoinGlass-Wall-Events",
            daemon=True,
        )
        worker.start()

    def _wall_events_worker(self):
        try:
            payload = self.coinglass.wall_events_snapshot()
        except Exception as exc:
            payload = {
                "available": False, "tab_found": False, "tab_selected": False,
                "events": [], "source": "CoinGlass visible Wall events tab",
                "error": "%s: %s" % (type(exc).__name__, exc),
            }
        if self._closing:
            return
        try:
            self.root.after(0, self._wall_events_finished, payload)
        except tk.TclError:
            pass

    def _wall_events_finished(self, payload):
        self.wall_events_running = False
        if self._closing:
            return
        if not isinstance(payload, dict):
            return
        self.latest_wall_events = payload
        if self.last_snapshot is not None:
            # Re-score with the newest Wall Events and the current WebSocket price
            # without issuing another Binance REST snapshot.
            self.last_snapshot["coinglass_wall_events"] = payload
            self.last_snapshot["realtime"] = self.realtime.snapshot()
            self.last_analysis = analyze_market(self.last_snapshot)
            self._render(self.last_snapshot, self.last_analysis)
        else:
            self._render_coinglass_wall_events(payload)

    def _schedule_wall_events_tick(self):
        if self._closing:
            return
        if self._wall_events_timer_id is not None:
            try:
                self.root.after_cancel(self._wall_events_timer_id)
            except tk.TclError:
                pass
        self._wall_events_timer_id = self.root.after(
            WALL_EVENTS_INTERVAL_MS, self._wall_events_tick
        )

    def _wall_events_tick(self):
        self._wall_events_timer_id = None
        if self._closing:
            return
        # If the previous browser read is still running, skip this tick.
        # The next interval will retry; no queue of stale reads is created.
        self._request_wall_events_scan()
        self._schedule_wall_events_tick()

    def _scan_finished(self, source, snapshot, analysis, error):
        self.scan_running = False
        self.refresh_button.configure(text="↻  Refresh ngay")
        self.scan_count += 1
        if error:
            self._set_status("LỖI QUÉT — kiểm tra kết nối")
            self._write_data_text(error)
        else:
            # Use the most recent independently collected Wall Events result.
            snapshot["coinglass_wall_events"] = self.latest_wall_events
            snapshot["realtime"] = self.realtime.snapshot()
            analysis = analyze_market(snapshot)
            self.last_snapshot = snapshot
            self.last_analysis = analysis
            self._render(snapshot, analysis)
            cg = snapshot.get("coinglass", {})
            if snapshot.get("critical_ok") and cg.get("available"):
                self._set_status("BINANCE + COINGLASS LIVE", good=True)
            elif snapshot.get("critical_ok"):
                self._set_status("BINANCE OK · COINGLASS CHƯA CÓ SỐ LIỆU")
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
            self.request_scan("Lịch tự động 1 phút")
        self._schedule_next_scan()

    def _render(self, snapshot, analysis):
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
        self._render_coinglass_wall_events(snapshot.get("coinglass_wall_events", {}))

        ticker = snapshot.get("ticker_24h", {})
        change = ticker.get("priceChangePercent")
        flow = snapshot.get("flow", {})
        oi = snapshot.get("open_interest", {})
        funding = snapshot.get("funding", {})
        ls = snapshot.get("global_long_short") or {}
        spot_depth = snapshot.get("depth", {}).get("spot") or {}
        futures_depth = snapshot.get("depth", {}).get("futures") or {}
        depth_values = [v.get("imbalance") for v in (spot_depth, futures_depth) if v.get("imbalance") is not None]
        depth_avg = sum(depth_values) / len(depth_values) if depth_values else None
        values = {
            "price": fmt_price(analysis.get("price")),
            "change": fmt_num(change, 2, "%"),
            "spot_delta": fmt_delta(flow.get("spot", {}).get("delta_5m_quote")),
            "futures_delta": fmt_delta(flow.get("futures", {}).get("delta_5m_quote")),
            "oi": fmt_num(oi.get("current"), 2, " BTC") + (
                "  (" + fmt_num(oi.get("change_5m_pct"), 3, "%") + ")" if oi.get("change_5m_pct") is not None else ""
            ),
            "funding": fmt_num((funding.get("rate") * 100.0) if funding.get("rate") is not None else None, 5, "%"),
            "long_short": fmt_num(ls.get("longShortRatio"), 3, "x"),
            "book": fmt_num(depth_avg, 3),
            "cg_imbalance": fmt_num(snapshot.get("coinglass", {}).get("imbalance_pct"), 2, "%"),
        }
        for key, value in values.items():
            self._update_market_metric(key, value)
        self._render_coinglass_metrics(snapshot.get("coinglass", {}))

        self.score_tree.delete(*self.score_tree.get_children())
        long_result = analysis.get("long", {})
        short_result = analysis.get("short", {})
        rows = [
            ("Tổng điểm", str(long_result.get("score", 0)), str(short_result.get("score", 0))),
            ("Wall Events", "%+d" % long_result.get("components", {}).get("CoinGlass Wall Events", 0),
             "%+d" % short_result.get("components", {}).get("CoinGlass Wall Events", 0)),
            ("Setup", long_result.get("setup", "—"), short_result.get("setup", "—")),
            ("1M confirm", "Có" if any("1M đã phá" in s for s in long_result.get("reasons", [])) else "Không",
             "Có" if any("1M đã phá" in s for s in short_result.get("reasons", [])) else "Không"),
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
        lines.append("Required datasets: " + ("OK" if snapshot.get("critical_ok") else "PARTIAL"))
        lines.append("API key: " + ("configured (optional Top Trader)" if snapshot.get("api_key_configured") else "not set (public endpoints only)"))
        lines.append("Flow source: closed 1M Kline taker-buy quote volume")
        cg = snapshot.get("coinglass", {})
        lines.append("")
        lines.append("COINGLASS BTC ORDERBOOK PAGE:")
        lines.append("Connection: " + ("connected" if cg.get("connected") else "not connected"))
        lines.append("Visible metrics: " + ("available" if cg.get("available") else "not available"))
        if cg.get("available"):
            lines.append("Bid depth ±0.5%: " + fmt_num(cg.get("bid_depth"), 2, " USD"))
            lines.append("Ask depth ±0.5%: " + fmt_num(cg.get("ask_depth"), 2, " USD"))
            lines.append("Orderbook imbalance ±0.5%: " + fmt_num(cg.get("imbalance_pct"), 2, "%"))
            lines.append("Largest bid wall: price " + fmt_price(cg.get("largest_bid_wall_price")) + " · size " + fmt_num(cg.get("largest_bid_wall_size"), 2, " USD"))
            lines.append("Largest ask wall: price " + fmt_price(cg.get("largest_ask_wall_price")) + " · size " + fmt_num(cg.get("largest_ask_wall_size"), 2, " USD"))
        lines.append("WebSocket frames observed: %s · connections: %s" % (cg.get("websocket_frame_count", 0), cg.get("websocket_connections", 0)))
        lines.append("Use: CoinGlass visible summary is context only; not scored and not an Entry trigger.")
        cg_wall = snapshot.get("coinglass_wall_events", {})
        lines.append("Official Wall events tab: " + ("tab found" if cg_wall.get("tab_found") else "not available"))
        lines.append("Visible official event rows: %s" % len(cg_wall.get("events", [])))
        for event in cg_wall.get("events", [])[:12]:
            lines.append("%s · %s" % (event.get("event_type", "EVENT"), event.get("row_text", "")))
        lines.append("Limit: only rows visible in the official tab are read; this is not a complete historical archive.")
        if cg.get("error"):
            lines.append("CoinGlass status: " + str(cg.get("error"))[:220])
        lines.append("Closed 1M bars in window: Spot %s/5 · Futures %s/5" % (
            flow.get("spot", {}).get("sample_count_5m", 0),
            flow.get("futures", {}).get("sample_count_5m", 0),
        ))
        if snapshot.get("missing_required"):
            lines.append("")
            lines.append("MISSING REQUIRED:")
            lines.extend("• " + item for item in snapshot["missing_required"])
        errors = snapshot.get("errors", {})
        if errors:
            lines.append("")
            lines.append("API WARNINGS:")
            lines.extend("%s: %s" % (key, value[:180]) for key, value in errors.items())
        lines.append("")
        lines.append("LATEST DECISION REASONS:")
        lines.extend("• " + item for item in signal.get("reasons", [])[:10])
        if snapshot.get("top_trader_account"):
            lines.append("")
            lines.append("Top Trader Account Ratio: available")
        elif not snapshot.get("api_key_configured"):
            lines.append("")
            lines.append("Top Trader data: optional, requires Binance API key with read-only market data permission.")
        self._write_data_text("\n".join(lines))


    def _render_coinglass_wall_events(self, payload):
        payload = payload if isinstance(payload, dict) else {}
        events = payload.get("events", [])
        if not isinstance(events, list):
            events = []
        if not payload.get("tab_found"):
            status = "KHÔNG TÌM THẤY CONTROL WALL EVENTS"
        elif not payload.get("tab_selected"):
            status = "TÌM THẤY TAB · CHƯA XÁC MINH ĐÃ CHỌN"
        elif not events:
            status = "ĐÃ CHỌN TAB · DOM CHƯA TRẢ VỀ DÒNG EVENT"
        else:
            status = "COINGLASS LIVE · %d EVENT HIỂN THỊ · RAM ONLY" % len(events)
        debug = payload.get("debug") if isinstance(payload.get("debug"), dict) else {}
        if debug:
            status += " · ROWS=%s · CLICK=%s" % (
                debug.get("row_candidate_count", 0),
                "YES" if debug.get("clicked") else "NO",
            )
        if payload.get("error"):
            status += " · " + str(payload.get("error"))[:100]
        self.cg_wall_status_var.set(status)
        self.cg_wall_tree.delete(*self.cg_wall_tree.get_children())
        # CoinGlass presents newest Wall Events first; preserve the source order.
        for event in events[:50]:
            event_type = str(event.get("event_type", "EVENT")).upper()
            tag = event_type.lower() if event_type.lower() in ("filled", "pulled", "placed") else "placed"
            cells = event.get("cells", [])
            details = str(event.get("row_text", ""))
            if not details and isinstance(cells, list):
                details = " · ".join(str(cell) for cell in cells)
            time_label = event.get("time_label") or "—"
            self.cg_wall_tree.insert("", "end", values=(
                time_label, event_type, details[:500]
            ), tags=(tag,))
        if not events:
            self.cg_wall_tree.insert("", "end", values=(
                "—", "NO VISIBLE ROWS",
                str(payload.get("error") or "Không suy diễn rằng không có wall event; tab có thể chưa tải hoặc chưa có dòng trong vùng hiển thị.")
            ), tags=("placed",))

    def _write_data_text(self, value):
        self.data_text.configure(state="normal")
        self.data_text.delete("1.0", "end")
        self.data_text.insert("1.0", value)
        self.data_text.configure(state="disabled")

    def _close(self):
        self._closing = True
        for timer_id in (self._timer_id, self._wall_events_timer_id):
            if timer_id is not None:
                try:
                    self.root.after_cancel(timer_id)
                except tk.TclError:
                    pass
        self.realtime.stop()
        self.coinglass.close_connection()
        self.root.destroy()


def main():
    root = tk.Tk()
    LiquidityHunterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
