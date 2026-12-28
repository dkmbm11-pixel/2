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
from wall_events import WallEventMonitor
from signal_engine import analyze_market


APP_VERSION = "1.0.0"
APP_ID = "BTC_LIQUIDITY_HUNTER_1_0"
SCAN_INTERVAL_MS = 60_000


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
        self.root.geometry("1280x960")
        self.root.minsize(1080, 800)
        self.root.configure(bg="#101722")
        self.market_data = BinanceMarketData()
        self.coinglass = CoinGlassBrowserFeed()
        self.wall_monitor = WallEventMonitor()
        self.scan_running = False
        self.refresh_queued = False
        self.auto_scan = tk.BooleanVar(value=True)
        self.last_snapshot = None
        self.last_analysis = None
        self.scan_count = 0
        self._timer_id = None
        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._close)
        self._set_status("Đang khởi tạo — Binance API + CoinGlass browser, không lưu database.")
        self.request_scan("Khởi động")
        self._schedule_next_scan()

    def _build_ui(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("Treeview", background="#172231", foreground="#e8eef7",
                        fieldbackground="#172231", rowheight=27, borderwidth=0)
        style.configure("Treeview.Heading", background="#243448", foreground="#dce6f2",
                        font=("Segoe UI", 9, "bold"))
        style.map("Treeview", background=[("selected", "#304d70")])
        style.configure("TButton", font=("Segoe UI", 10, "bold"), padding=(12, 8))
        style.configure("TCheckbutton", background="#101722", foreground="#cbd5e1",
                        font=("Segoe UI", 9))

        header = tk.Frame(self.root, bg="#101722")
        header.pack(fill="x", padx=20, pady=(18, 10))
        tk.Label(header, text="BTC LIQUIDITY HUNTER", bg="#101722", fg="#f1f5f9",
                 font=("Segoe UI", 20, "bold")).pack(side="left")
        tk.Label(header, text="1.0  |  BINANCE + COINGLASS BTC ORDERBOOK",
                 bg="#101722", fg="#8fa4bb", font=("Segoe UI", 9, "bold")).pack(side="left", padx=15, pady=(9, 0))
        self.status_label = tk.Label(header, text="ĐANG KẾT NỐI", bg="#243448", fg="#dce6f2",
                                     font=("Segoe UI", 9, "bold"), padx=12, pady=7)
        self.status_label.pack(side="right")

        controls = tk.Frame(self.root, bg="#101722")
        controls.pack(fill="x", padx=20, pady=(0, 12))
        self.refresh_button = ttk.Button(controls, text="↻  Refresh ngay", command=self._manual_refresh)
        self.refresh_button.pack(side="left")
        ttk.Button(controls, text="Mở CoinGlass", command=self._open_coinglass).pack(side="left", padx=(8, 0))
        ttk.Checkbutton(controls, text="Tự động quét mỗi 1 phút", variable=self.auto_scan, command=self._toggle_auto_scan).pack(side="left", padx=18)
        self.auto_trade_button = ttk.Button(controls, text="Auto Trade: DISABLED", state="disabled")
        self.auto_trade_button.pack(side="right")
        tk.Label(controls, text="Signal Mode · Xác nhận thủ công · Không gửi lệnh",
                 bg="#101722", fg="#90a3b8", font=("Segoe UI", 9)).pack(side="right", padx=15)

        self.signal_card = tk.Frame(self.root, bg="#172231", highlightbackground="#314357",
                                    highlightthickness=1)
        self.signal_card.pack(fill="x", padx=20, pady=(0, 12))
        top = tk.Frame(self.signal_card, bg="#172231")
        top.pack(fill="x", padx=18, pady=(14, 7))
        self.decision_label = tk.Label(top, text="WAIT", bg="#172231", fg="#facc15",
                                       font=("Segoe UI", 22, "bold"))
        self.decision_label.pack(side="left")
        self.score_label = tk.Label(top, text="SCORE —", bg="#172231", fg="#b8c7d8",
                                    font=("Segoe UI", 11, "bold"))
        self.score_label.pack(side="right")
        self.signal_details = tk.Label(self.signal_card, text="Chưa có dữ liệu phân tích.",
                                       bg="#172231", fg="#d5dfeb", justify="left",
                                       anchor="w", font=("Segoe UI", 10))
        self.signal_details.pack(fill="x", padx=18, pady=(0, 14))

        metrics = tk.Frame(self.root, bg="#101722")
        metrics.pack(fill="x", padx=20, pady=(0, 12))
        self.metric_vars = {}
        metric_names = [
            ("price", "BTC PRICE"), ("change", "24H CHANGE"),
            ("spot_delta", "SPOT DELTA 5M"), ("futures_delta", "FUTURES DELTA 5M"),
            ("oi", "OPEN INTEREST"), ("funding", "FUNDING RATE"),
            ("long_short", "GLOBAL LONG/SHORT"), ("book", "BINANCE DEPTH IMBALANCE"),
            ("cg_imbalance", "COINGLASS IMBALANCE ±0.5%"),
        ]
        for index, (key, label) in enumerate(metric_names):
            r, c = divmod(index, 3)
            card = tk.Frame(metrics, bg="#172231", highlightbackground="#25384c", highlightthickness=1)
            card.grid(row=r, column=c, sticky="nsew", padx=4, pady=4)
            tk.Label(card, text=label, bg="#172231", fg="#8fa4bb",
                     font=("Segoe UI", 8, "bold")).pack(anchor="w", padx=11, pady=(9, 3))
            var = tk.StringVar(value="—")
            self.metric_vars[key] = var
            tk.Label(card, textvariable=var, bg="#172231", fg="#f0f5fb",
                     font=("Segoe UI", 12, "bold")).pack(anchor="w", padx=11, pady=(0, 10))
        for column in range(3):
            metrics.grid_columnconfigure(column, weight=1)

        wall_panel = tk.Frame(self.root, bg="#172231", highlightbackground="#314357", highlightthickness=1)
        wall_panel.pack(fill="x", padx=20, pady=(0, 12))
        wall_header = tk.Frame(wall_panel, bg="#172231")
        wall_header.pack(fill="x", padx=12, pady=(9, 5))
        tk.Label(wall_header, text="WALL EVENTS · BINANCE SNAPSHOT + COINGLASS OFFICIAL",
                 bg="#172231", fg="#dce6f2", font=("Segoe UI", 10, "bold")).pack(side="left")
        self.wall_status_var = tk.StringVar(value="Đang chờ snapshot order book đầu tiên...")
        tk.Label(wall_header, textvariable=self.wall_status_var,
                 bg="#172231", fg="#9fb2c8", font=("Segoe UI", 8)).pack(side="right")

        wall_table_frame = tk.Frame(wall_panel, bg="#172231")
        wall_table_frame.pack(fill="x", padx=10, pady=(0, 9))
        wall_columns = ("time", "market", "side", "event", "price", "notional", "change", "certainty")
        self.wall_tree = ttk.Treeview(wall_table_frame, columns=wall_columns,
                                      show="headings", height=5)
        wall_headers = {
            "time": ("UTC", 145, "center"),
            "market": ("MARKET", 75, "center"),
            "side": ("SIDE", 58, "center"),
            "event": ("WALL EVENT", 155, "center"),
            "price": ("PRICE", 105, "e"),
            "notional": ("SIZE (USDT)", 125, "e"),
            "change": ("CHANGE", 82, "e"),
            "certainty": ("CLASSIFICATION", 190, "center"),
        }
        for column, (heading, width, anchor) in wall_headers.items():
            self.wall_tree.heading(column, text=heading)
            self.wall_tree.column(column, width=width, minwidth=55, anchor=anchor, stretch=True)
        wall_scroll = ttk.Scrollbar(wall_table_frame, orient="vertical", command=self.wall_tree.yview)
        self.wall_tree.configure(yscrollcommand=wall_scroll.set)
        self.wall_tree.pack(side="left", fill="x", expand=True)
        wall_scroll.pack(side="right", fill="y")
        self.wall_tree.tag_configure("positive", foreground="#86efac")
        self.wall_tree.tag_configure("negative", foreground="#fda4af")
        self.wall_tree.tag_configure("warning", foreground="#fcd34d")
        self.wall_tree.tag_configure("neutral", foreground="#cbd5e1")
        self._wall_first_render = True
        self._render_wall_events({"baseline_ready": False, "recent_events": [], "tracked_wall_count": {}})

        cg_header = tk.Frame(wall_panel, bg="#172231")
        cg_header.pack(fill="x", padx=12, pady=(5, 4))
        tk.Label(cg_header, text="COINGLASS OFFICIAL WALL EVENTS · PLACED / FILLED / PULLED",
                 bg="#172231", fg="#dce6f2", font=("Segoe UI", 9, "bold")).pack(side="left")
        self.cg_wall_status_var = tk.StringVar(value="Đang chờ đọc tab Wall events...")
        tk.Label(cg_header, textvariable=self.cg_wall_status_var,
                 bg="#172231", fg="#9fb2c8", font=("Segoe UI", 8)).pack(side="right")
        cg_table_frame = tk.Frame(wall_panel, bg="#172231")
        cg_table_frame.pack(fill="x", padx=10, pady=(0, 10))
        self.cg_wall_tree = ttk.Treeview(
            cg_table_frame, columns=("time", "event", "details"),
            show="headings", height=4
        )
        self.cg_wall_tree.heading("time", text="TIME (AS SHOWN)")
        self.cg_wall_tree.heading("event", text="COINGLASS EVENT")
        self.cg_wall_tree.heading("details", text="VISIBLE ROW")
        self.cg_wall_tree.column("time", width=150, minwidth=100, anchor="center", stretch=False)
        self.cg_wall_tree.column("event", width=110, minwidth=95, anchor="center", stretch=False)
        self.cg_wall_tree.column("details", width=820, minwidth=300, anchor="w", stretch=True)
        cg_scroll = ttk.Scrollbar(cg_table_frame, orient="vertical", command=self.cg_wall_tree.yview)
        self.cg_wall_tree.configure(yscrollcommand=cg_scroll.set)
        self.cg_wall_tree.pack(side="left", fill="x", expand=True)
        cg_scroll.pack(side="right", fill="y")
        self.cg_wall_tree.tag_configure("filled", foreground="#86efac")
        self.cg_wall_tree.tag_configure("pulled", foreground="#fcd34d")
        self.cg_wall_tree.tag_configure("placed", foreground="#cbd5e1")
        self._render_coinglass_wall_events({"tab_found": False, "events": []})


        lower = tk.Frame(self.root, bg="#101722")
        lower.pack(fill="both", expand=True, padx=20, pady=(0, 12))
        left = tk.Frame(lower, bg="#172231", highlightbackground="#25384c", highlightthickness=1)
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        right = tk.Frame(lower, bg="#172231", highlightbackground="#25384c", highlightthickness=1)
        right.pack(side="left", fill="both", expand=True, padx=(6, 0))
        tk.Label(left, text="ĐIỂM TÍN HIỆU", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=12, pady=10)
        self.score_tree = ttk.Treeview(left, columns=("long", "short"), show="headings", height=8)
        self.score_tree.heading("long", text="LONG")
        self.score_tree.heading("short", text="SHORT")
        self.score_tree.column("long", width=210, anchor="center")
        self.score_tree.column("short", width=210, anchor="center")
        self.score_tree.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        tk.Label(right, text="TÌNH TRẠNG DỮ LIỆU", bg="#172231", fg="#dce6f2",
                 font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=12, pady=10)
        self.data_text = tk.Text(right, bg="#172231", fg="#cbd5e1", insertbackground="#ffffff",
                                 relief="flat", wrap="word", height=8, font=("Consolas", 9))
        self.data_text.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        self.data_text.configure(state="disabled")

        footer = tk.Frame(self.root, bg="#101722")
        footer.pack(fill="x", padx=20, pady=(0, 12))
        self.footer_label = tk.Label(footer, text="CoinGlass LIVE · Không lưu snapshot · Không database · RAM-only",
                                     bg="#101722", fg="#71869d", font=("Segoe UI", 8))
        self.footer_label.pack(side="left")
        self.last_scan_label = tk.Label(footer, text="Chưa quét", bg="#101722", fg="#71869d",
                                        font=("Segoe UI", 8))
        self.last_scan_label.pack(side="right")

    def _set_status(self, text, good=False):
        self.status_label.configure(
            text=text,
            bg="#174a3a" if good else "#493c24",
            fg="#c9f7dd" if good else "#f9dda0",
        )

    def _manual_refresh(self):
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
            # CoinGlass is optional context: Binance scans remain usable if the browser is unavailable.
            snapshot["coinglass"] = self.coinglass.snapshot()
            snapshot["coinglass_wall_events"] = self.coinglass.wall_events_snapshot()
            snapshot["wall_events"] = self.wall_monitor.update(snapshot.get("depth", {}), snapshot.get("as_of_ms"))
            analysis = analyze_market(snapshot)
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            error += "\n" + traceback.format_exc(limit=3)
        self.root.after(0, self._scan_finished, source, snapshot, analysis, error)

    def _scan_finished(self, source, snapshot, analysis, error):
        self.scan_running = False
        self.refresh_button.configure(text="↻  Refresh ngay")
        self.scan_count += 1
        if error:
            self._set_status("LỖI QUÉT — kiểm tra kết nối")
            self._write_data_text(error)
        else:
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
        self._render_wall_events(snapshot.get("wall_events", {}))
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
            self.metric_vars[key].set(value)

        self.score_tree.delete(*self.score_tree.get_children())
        long_result = analysis.get("long", {})
        short_result = analysis.get("short", {})
        rows = [
            ("Tổng điểm", str(long_result.get("score", 0)), str(short_result.get("score", 0))),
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
            lines.append("CoinGlass price: " + fmt_price(cg.get("last_price")))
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
        walls = snapshot.get("wall_events", {})
        lines.append("")
        lines.append("BINANCE WALL EVENTS: xem bảng WALL EVENTS riêng phía trên.")
        lines.append("Status: " + ("baseline ready" if walls.get("baseline_ready") else "waiting for first valid order-book baseline"))
        lines.append("Source: " + str(walls.get("source", "not available")))
        tracked = walls.get("tracked_wall_count", {})
        lines.append("Tracked candidates: Spot BID %s / ASK %s · Futures BID %s / ASK %s" % (
            tracked.get("spot_bid", 0), tracked.get("spot_ask", 0),
            tracked.get("futures_bid", 0), tracked.get("futures_ask", 0),
        ))
        fresh_events = walls.get("new_events", [])
        if fresh_events:
            lines.append("New events this scan:")
            for event in fresh_events[:12]:
                event_text = "%s · %s %s · %s · %s USD" % (
                    utc_text(event.get("timestamp_ms")),
                    str(event.get("market", "")).upper(), event.get("side", ""),
                    event.get("event_type", ""),
                    fmt_num(event.get("notional_usdt"), 0),
                )
                if event.get("change_pct") is not None:
                    event_text += " · Δ " + fmt_num(event.get("change_pct"), 1, "%")
                if event.get("previous_price") is not None:
                    event_text += " · from " + fmt_price(event.get("previous_price"))
                event_text += " · @ " + fmt_price(event.get("price"))
                lines.append(event_text)
        else:
            lines.append("New events this scan: none (or baseline is still initializing).")
        lines.append("Sampling: " + str(walls.get("interval_note", "—")))
        lines.append("Important: WALL_DISAPPEARED is not proof of Filled or Pulled; these are changes between REST snapshots.")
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
            status = "KHÔNG ĐỌC ĐƯỢC TAB WALL EVENTS"
        elif not events:
            status = "TAB ĐÃ MỞ · CHƯA CÓ DÒNG PLACED / FILLED / PULLED HIỂN THỊ"
        else:
            status = "TAB OK · %d DÒNG EVENT HIỂN THỊ · RAM ONLY" % len(events)
        if payload.get("error"):
            status += " · " + str(payload.get("error"))[:100]
        self.cg_wall_status_var.set(status)
        self.cg_wall_tree.delete(*self.cg_wall_tree.get_children())
        for event in reversed(events[-50:]):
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
                "Không suy diễn rằng không có wall event; tab có thể chưa tải hoặc chưa có dòng trong vùng hiển thị."
            ), tags=("placed",))

    def _render_wall_events(self, walls):
        walls = walls if isinstance(walls, dict) else {}
        tracked = walls.get("tracked_wall_count", {})
        baseline = bool(walls.get("baseline_ready"))
        status = "BASELINE OK" if baseline else "ĐANG LẤY SNAPSHOT CƠ SỞ"
        status += " · Spot B/A %s/%s · Futures B/A %s/%s" % (
            tracked.get("spot_bid", 0), tracked.get("spot_ask", 0),
            tracked.get("futures_bid", 0), tracked.get("futures_ask", 0),
        )
        status += " · Lịch sử RAM: tối đa 80 sự kiện"
        self.wall_status_var.set(status)

        self.wall_tree.delete(*self.wall_tree.get_children())
        events = walls.get("recent_events", [])
        if not isinstance(events, list):
            events = []
        # The monitor appends chronologically; the table displays newest first.
        for event in reversed(events[-80:]):
            event_type = str(event.get("event_type", "UNKNOWN"))
            market = str(event.get("market", "")).upper()
            side = str(event.get("side", "")).upper()
            price = event.get("price")
            notional = event.get("notional_usdt")
            if notional is None:
                notional = event.get("previous_notional_usdt")
            change = event.get("change_pct")
            if event_type == "WALL_DISAPPEARED":
                certainty = "Filled / Pulled chưa xác minh"
                tag = "negative"
            elif event_type in ("WALL_APPEARED", "WALL_INCREASED", "WALL_RELOADED"):
                certainty = "Thay đổi quan sát từ snapshot"
                tag = "positive"
            elif event_type == "WALL_REDUCED":
                certainty = "Giảm quy mô quan sát được"
                tag = "warning"
            else:
                certainty = "Dịch chuyển suy luận từ snapshot"
                tag = "neutral"
            self.wall_tree.insert("", "end", values=(
                utc_text(event.get("timestamp_ms")),
                market,
                side,
                event_type.replace("WALL_", "").replace("_", " "),
                fmt_price(price),
                fmt_num(notional, 0),
                fmt_num(change, 1, "%") if change is not None else "—",
                certainty,
            ), tags=(tag,))

        if not events:
            message = (
                "Đang chờ snapshot thứ hai để so sánh Wall."
                if baseline else
                "Đang lấy baseline — cần snapshot order book hợp lệ từ Binance."
            )
            self.wall_tree.insert("", "end", values=(
                "—", "—", "—", "NO EVENTS", "—", "—", "—", message
            ), tags=("neutral",))

    def _write_data_text(self, value):
        self.data_text.configure(state="normal")
        self.data_text.delete("1.0", "end")
        self.data_text.insert("1.0", value)
        self.data_text.configure(state="disabled")

    def _close(self):
        self.coinglass.close_connection()
        self.root.destroy()


def main():
    root = tk.Tk()
    LiquidityHunterApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
