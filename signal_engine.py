# -*- coding: utf-8 -*-
"""Deterministic, closed-candle signal scoring for BTC Liquidity Hunter 1.0."""
from __future__ import annotations

import math


ENGINE_ID = "BTC_LIQUIDITY_HUNTER_SIGNAL_ENGINE"
ENGINE_VERSION = "1.0.0"
MIN_ENTRY_SCORE = 76
MIN_RR = 1.50
MIN_REALTIME_TRADES_1M = 3
MIN_REALTIME_TRADES_5M = 3


def _num(value, default=None):
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError, OverflowError):
        return default


def ema(values, period):
    values = [_num(value) for value in values]
    values = [value for value in values if value is not None]
    if not values:
        return None
    alpha = 2.0 / (period + 1.0)
    result = values[0]
    for value in values[1:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def atr(bars, period=14):
    if len(bars) < 2:
        return None
    ranges = []
    for index, bar in enumerate(bars):
        previous = bars[index - 1]["close"] if index else bar["close"]
        ranges.append(max(
            bar["high"] - bar["low"],
            abs(bar["high"] - previous),
            abs(bar["low"] - previous),
        ))
    sample = ranges[-min(period, len(ranges)):]
    return sum(sample) / len(sample) if sample else None


def market_bias(snapshot):
    daily = snapshot.get("spot_klines", {}).get("1d", [])
    four_hour = snapshot.get("spot_klines", {}).get("4h", [])
    states = []
    for bars in (daily, four_hour):
        closes = [bar["close"] for bar in bars]
        if len(closes) < 55:
            states.append("UNKNOWN")
            continue
        fast = ema(closes[-80:], 20)
        slow = ema(closes[-120:], 50)
        if fast is None or slow is None:
            states.append("UNKNOWN")
        elif fast > slow * 1.001:
            states.append("LONG")
        elif fast < slow * 0.999:
            states.append("SHORT")
        else:
            states.append("NEUTRAL")
    if states == ["LONG", "LONG"]:
        return "LONG"
    if states == ["SHORT", "SHORT"]:
        return "SHORT"
    if states[1] in ("LONG", "SHORT"):
        return states[1]
    if states[0] in ("LONG", "SHORT"):
        return states[0]
    return "NEUTRAL"


def _sweep(bars, direction, lookback=20):
    if len(bars) < lookback + 2:
        return None
    for index in range(len(bars) - 1, max(lookback, len(bars) - 4), -1):
        current = bars[index]
        prior = bars[index - lookback:index]
        if direction == "LONG":
            level = min(bar["low"] for bar in prior)
            if current["low"] < level and current["close"] > level and current["close"] >= current["open"]:
                return {"level": level, "extreme": current["low"], "bar": current}
        else:
            level = max(bar["high"] for bar in prior)
            if current["high"] > level and current["close"] < level and current["close"] <= current["open"]:
                return {"level": level, "extreme": current["high"], "bar": current}
    return None


def _micro_break(bars, direction):
    if len(bars) < 8:
        return False
    last = bars[-1]
    prior = bars[-7:-1]
    if direction == "LONG":
        return last["close"] > max(bar["high"] for bar in prior)
    return last["close"] < min(bar["low"] for bar in prior)


def _breakout(bars, direction, lookback=20):
    if len(bars) < lookback + 2:
        return None
    last = bars[-1]
    prior = bars[-(lookback + 1):-1]
    avg_volume = sum(bar["volume"] for bar in prior) / max(1, len(prior))
    if direction == "LONG":
        level = max(bar["high"] for bar in prior)
        crossed = last["close"] > level
    else:
        level = min(bar["low"] for bar in prior)
        crossed = last["close"] < level
    volume_ratio = last["volume"] / avg_volume if avg_volume > 0 else 0.0
    if crossed and volume_ratio >= 1.25:
        return {"level": level, "volume_ratio": volume_ratio, "bar": last}
    return None


def _absorption(bars, direction, flow_delta):
    if len(bars) < 12 or flow_delta is None:
        return False
    last = bars[-1]
    prior = bars[-12:-1]
    prior_low = min(bar["low"] for bar in prior)
    prior_high = max(bar["high"] for bar in prior)
    # Aggressive selling with price refusing to extend lower can indicate buy absorption.
    if direction == "LONG":
        sell_pressure = flow_delta < 0
        holds_level = last["low"] >= prior_low * 0.9995 and last["close"] >= bars[-2]["close"]
        return sell_pressure and holds_level
    buy_pressure = flow_delta > 0
    holds_level = last["high"] <= prior_high * 1.0005 and last["close"] <= bars[-2]["close"]
    return buy_pressure and holds_level


def _live_trade_quality(snapshot):
    realtime = snapshot.get("realtime") or {}
    markets = realtime.get("markets") or {}
    issues = []
    for name in ("spot", "futures"):
        row = markets.get(name) or {}
        if not row.get("trade_connected"):
            issues.append("%s trade stream disconnected" % name.upper())
        elif not row.get("trade_fresh"):
            issues.append("%s trade stream stale (age %s ms)" % (
                name.upper(), row.get("trade_age_ms", "unknown")
            ))
        for label, required_ms in (("1m", 60_000), ("5m", 300_000)):
            if not row.get("trade_window_ready_" + label):
                coverage_ms = row.get("trade_window_coverage_ms_" + label, 0) or 0
                issues.append(
                    "%s realtime Delta %s window warming up (%s/%s ms)"
                    % (name.upper(), label.upper(), coverage_ms, required_ms)
                )
        if row.get("trade_count_1m", 0) < MIN_REALTIME_TRADES_1M:
            issues.append("%s realtime trades below %d in 1M" % (name.upper(), MIN_REALTIME_TRADES_1M))
        if row.get("trade_count_5m", 0) < MIN_REALTIME_TRADES_5M:
            issues.append("%s realtime trades below %d in 5M" % (name.upper(), MIN_REALTIME_TRADES_5M))
        if row.get("delta_1m_quote") is None or row.get("delta_5m_quote") is None:
            issues.append("%s realtime Delta sample unavailable" % name.upper())
    return {"ok": len(issues) == 0, "issues": issues}


def _live_market_quality(snapshot):
    realtime = snapshot.get("realtime") or {}
    markets = realtime.get("markets") or {}
    issues = []
    for name in ("spot", "futures"):
        row = markets.get(name) or {}
        if not row.get("book_connected"):
            issues.append("%s bookTicker disconnected" % name.upper())
        elif not row.get("book_fresh"):
            issues.append("%s bookTicker stale (age %s ms)" % (
                name.upper(), row.get("book_age_ms", "unknown")
            ))
        if not row.get("depth_connected"):
            issues.append("%s depth stream disconnected" % name.upper())
        elif not row.get("depth_fresh"):
            issues.append("%s depth stream stale (age %s ms)" % (
                name.upper(), row.get("depth_age_ms", "unknown")
            ))
        if not row.get("depth_synced"):
            issues.append("%s depth book is not sequence-synced" % name.upper())
        elif not row.get("depth_coverage"):
            issues.append("%s depth book lacks usable 0.5%% coverage" % name.upper())
        elif not row.get("depth_ready"):
            issues.append("%s depth book is not ready for live use" % name.upper())
    return {"ok": len(issues) == 0, "issues": issues}


def flow_display_data(snapshot):
    """Choose a per-window display source without mutating REST snapshot data."""
    rest_flow = (snapshot or {}).get("flow") or {}
    realtime = (snapshot or {}).get("realtime") or {}
    markets = realtime.get("markets") or {}
    result = {}
    for name in ("spot", "futures"):
        rest_row = rest_flow.get(name) or {}
        live_row = markets.get(name) or {}
        output = {}
        for label in ("1m", "5m", "15m"):
            delta_field = "delta_" + label + "_quote"
            ready = bool(
                live_row.get("trade_connected")
                and live_row.get("trade_fresh")
                and live_row.get("trade_window_ready_" + label)
                and live_row.get(delta_field) is not None
            )
            if ready:
                output[label] = {
                    "value": live_row.get(delta_field),
                    "source": "WebSocket",
                    "source_detail": live_row.get(
                        "delta_" + label + "_source"
                    ) or live_row.get("trade_delta_source"),
                    "ready": True,
                }
            else:
                output[label] = {
                    "value": rest_row.get(delta_field),
                    "source": "REST",
                    "source_detail": rest_row.get("source") or "REST closed 1m Kline",
                    "ready": False,
                }
        result[name] = output
    return result


def _flow_direction(snapshot, direction):
    flow = snapshot.get("flow", {})
    realtime = snapshot.get("realtime") or {}
    markets = realtime.get("markets") or {}
    live_quality = _live_trade_quality(snapshot)
    spot_live = markets.get("spot") or {}
    futures_live = markets.get("futures") or {}

    # REST/Kline remains a reference series only. It must never feed flow
    # alignment points, realtime confirmation, or the absorption calculation.
    rest_spot = _num(flow.get("spot", {}).get("delta_5m_quote"))
    rest_futures = _num(flow.get("futures", {}).get("delta_5m_quote"))
    rest_spot_1m = _num(flow.get("spot", {}).get("delta_1m_quote"))
    rest_futures_1m = _num(flow.get("futures", {}).get("delta_1m_quote"))

    spot = _num(spot_live.get("delta_5m_quote")) if live_quality["ok"] else None
    futures = _num(futures_live.get("delta_5m_quote")) if live_quality["ok"] else None
    current_spot = _num(spot_live.get("delta_1m_quote")) if live_quality["ok"] else None
    current_futures = _num(futures_live.get("delta_1m_quote")) if live_quality["ok"] else None

    if live_quality["ok"] and direction == "LONG":
        aligned = [value > 0 for value in (spot, futures)]
        opposed = [value < 0 for value in (spot, futures)]
    elif live_quality["ok"]:
        aligned = [value < 0 for value in (spot, futures)]
        opposed = [value > 0 for value in (spot, futures)]
    else:
        aligned = [False, False]
        opposed = [False, False]

    current_aligned = bool(
        live_quality["ok"] and (
            (current_spot > 0 or current_futures > 0)
            if direction == "LONG"
            else (current_spot < 0 or current_futures < 0)
        )
    )
    confirmed = (
        live_quality["ok"] and sum(aligned) >= 1
        and sum(opposed) < 2 and current_aligned
    )
    return {
        "spot_delta": spot,
        "futures_delta": futures,
        "spot_delta_1m": current_spot,
        "futures_delta_1m": current_futures,
        "rest_spot_delta_5m_reference": rest_spot,
        "rest_futures_delta_5m_reference": rest_futures,
        "rest_spot_delta_1m_reference": rest_spot_1m,
        "rest_futures_delta_1m_reference": rest_futures_1m,
        "rest_reference_only": not live_quality["ok"],
        "aligned_count": sum(aligned),
        "opposed_count": sum(opposed),
        "realtime_ready": live_quality["ok"],
        "realtime_trade_count_spot_1m": spot_live.get("trade_count_1m", 0),
        "realtime_trade_count_futures_1m": futures_live.get("trade_count_1m", 0),
        "source": (
            "realtime Spot trade + Futures aggTrade (full 1M/5M windows)"
            if live_quality["ok"]
            else "REST reference only; realtime 1M/5M windows not ready"
        ),
        "spot_source": (
            "realtime Spot trade (full 1M/5M windows)"
            if live_quality["ok"] else "REST reference only; not scored"
        ),
        "futures_source": (
            "realtime Futures aggTrade (full 1M/5M windows)"
            if live_quality["ok"] else "REST reference only; not scored"
        ),
        "fallback_used": False,
        "rest_reference_available": rest_spot is not None or rest_futures is not None,
        "confirmed": confirmed,
    }


def _derivatives_trend(snapshot, direction, setup):
    oi = snapshot.get("open_interest") or {}
    taker = snapshot.get("taker_ratio") or {}
    global_ratio = snapshot.get("global_long_short") or {}
    top_position = snapshot.get("top_trader_position") or {}
    top_account = snapshot.get("top_trader_account") or {}
    reasons = []
    score = 0

    taker_now = _num(taker.get("buySellRatio"))
    taker_15m = _num(taker.get("change_15m_pct"))
    taker_1h = _num(taker.get("change_1h_pct"))
    if direction == "LONG":
        taker_aligned = taker_now is not None and taker_now > 1.02 and (
            (taker_15m is not None and taker_15m > 0)
            or (taker_1h is not None and taker_1h > 0)
        )
    else:
        taker_aligned = taker_now is not None and taker_now < 0.98 and (
            (taker_15m is not None and taker_15m < 0)
            or (taker_1h is not None and taker_1h < 0)
        )
    if taker_aligned:
        score += 2
        reasons.append("Taker Ratio xu hướng 15M/1H đồng thuận")

    global_now = _num(global_ratio.get("longShortRatio"))
    global_15m = _num(global_ratio.get("change_15m_pct"))
    global_1h = _num(global_ratio.get("change_1h_pct"))
    global_aligned = global_now is not None and (
        (direction == "LONG" and global_now > 1.0
         and ((global_15m is not None and global_15m > 0)
              or (global_1h is not None and global_1h > 0)))
        or
        (direction == "SHORT" and global_now < 1.0
         and ((global_15m is not None and global_15m < 0)
              or (global_1h is not None and global_1h < 0)))
    )
    if global_aligned:
        score += 1
        reasons.append("Global Long/Short xu hướng 15M/1H đồng thuận")

    oi5 = _num(oi.get("change_5m_pct"))
    oi15 = _num(oi.get("change_15m_pct"))
    oi1h = _num(oi.get("change_1h_pct"))
    if setup == "BREAKOUT":
        oi_aligned = oi15 is not None and oi1h is not None and oi15 > 0.05 and oi1h > 0.05
    elif setup == "SWEEP / RECLAIM":
        oi_aligned = oi5 is not None and oi15 is not None and oi5 < -0.05 and oi15 < 0
    else:
        oi_aligned = oi15 is not None and oi1h is not None and oi15 > 0.05 and oi1h > 0.05
    if oi_aligned:
        score += 3
        reasons.append("OI 5M/15M/1H xác nhận hoạt động vị thế")
    
    def top_trader_aligned(row):
        ratio_now = _num(row.get("longShortRatio"))
        ratio_15m = _num(row.get("change_15m_pct"))
        ratio_1h = _num(row.get("change_1h_pct"))
        if direction == "LONG":
            return ratio_now is not None and ratio_now > 1.0 and (
                (ratio_15m is not None and ratio_15m > 0)
                or (ratio_1h is not None and ratio_1h > 0)
            )
        return ratio_now is not None and ratio_now < 1.0 and (
            (ratio_15m is not None and ratio_15m < 0)
            or (ratio_1h is not None and ratio_1h < 0)
        )

    top_position_aligned = top_trader_aligned(top_position)
    top_account_aligned = top_trader_aligned(top_account)
    top_aligned = top_position_aligned or top_account_aligned
    if top_position_aligned:
        score += 2
        reasons.append("Top Trader Position Ratio xu hướng 15M/1H đồng thuận")
    if top_account_aligned:
        score += 1
        reasons.append("Top Trader Account Ratio xu hướng 15M/1H đồng thuận")

    funding = snapshot.get("funding") or {}
    funding_change = _num(funding.get("change_since_previous"))
    funding_change_3 = _num(funding.get("change_3_observations"))
    funding_rate = _num(funding.get("rate"))
    funding_shift_against = (
        direction == "LONG" and funding_rate is not None and funding_rate > 0
        and funding_change is not None and funding_change > 0
    ) or (
        direction == "SHORT" and funding_rate is not None and funding_rate < 0
        and funding_change is not None and funding_change < 0
    )
    funding_trend_against = (
        direction == "LONG" and funding_change_3 is not None and funding_change_3 > 0
        or direction == "SHORT" and funding_change_3 is not None and funding_change_3 < 0
    )
    if funding_shift_against or funding_trend_against:
        score = max(0, score - 1)
        reasons.append("Funding qua các kỳ công bố đang dịch chuyển bất lợi cho hướng giao dịch")

    return {"score": min(8, score), "reasons": reasons,
            "taker_aligned": taker_aligned, "oi_aligned": oi_aligned,
            "global_aligned": global_aligned,
            "top_trader_aligned": top_aligned,
            "top_account_aligned": top_account_aligned,
            "top_position_aligned": top_position_aligned,
            "funding_trend_observations": funding_change_3}



def _score_direction(snapshot, direction, bias):
    five = snapshot.get("futures_klines", {}).get("5m", [])
    fifteen = snapshot.get("futures_klines", {}).get("15m", [])
    one = snapshot.get("futures_klines", {}).get("1m", [])
    if not five or not fifteen or not one:
        return {"direction": direction, "score": 0, "ready": False, "reasons": ["Thiếu nến Futures cần thiết"]}

    sweep = _sweep(five, direction)
    breakout = _breakout(fifteen, direction)
    flow = _flow_direction(snapshot, direction)
    taker_row = snapshot.get("taker_ratio") or {}
    taker_ratio = _num(taker_row.get("buySellRatio"))
    taker_aligned = taker_ratio is not None and (
        (direction == "LONG" and taker_ratio > 1.05) or
        (direction == "SHORT" and taker_ratio < 0.95)
    )
    taker_opposed = taker_ratio is not None and (
        (direction == "LONG" and taker_ratio < 0.95) or
        (direction == "SHORT" and taker_ratio > 1.05)
    )
    flow_confirmed = bool(flow["confirmed"] and not taker_opposed)
    live_quality = _live_market_quality(snapshot)
    derivatives = _derivatives_trend(snapshot, direction, "SWEEP / RECLAIM" if sweep else ("BREAKOUT" if breakout else "ABSORPTION"))
    absorb = _absorption(five, direction, flow["futures_delta"])
    micro = _micro_break(one, direction)
    has_event = bool(sweep or breakout or absorb)
    reasons = []
    score = 0
    components = {}

    if bias == direction:
        components["1D/4H structure"] = 18
        reasons.append("Cấu trúc 1D/4H cùng hướng")
    elif bias == "NEUTRAL":
        components["1D/4H structure"] = 11
        reasons.append("Cấu trúc lớn chưa có xung đột rõ")
    else:
        components["1D/4H structure"] = 5
        reasons.append("Tín hiệu ngược bias lớn, giảm điểm")

    if sweep:
        components["Liquidity sweep/reclaim"] = 27
        reasons.append("Có sweep và reclaim đáy/đỉnh 5M")
    elif breakout:
        components["Confirmed breakout"] = 25
        reasons.append("15M phá cấu trúc kèm volume %.2fx" % breakout["volume_ratio"])
    elif absorb:
        components["Absorption"] = 19
        reasons.append("Có dấu hiệu hấp thụ lực chủ động")
    else:
        components["Setup"] = 0
        reasons.append("Chưa có sweep, absorption hoặc breakout đủ rõ")

    if micro:
        components["1M micro-break"] = 12
        reasons.append("1M đã phá cấu trúc vi mô")
    else:
        components["1M micro-break"] = 0
        reasons.append("Chưa có xác nhận phá cấu trúc 1M")

    if not flow["realtime_ready"]:
        components["Spot/Futures flow"] = 0
        reasons.append(
            "Realtime Delta 1M/5M chưa đủ thời lượng; REST Kline chỉ tham khảo, không cộng điểm xác nhận"
        )
    elif flow["aligned_count"] == 2:
        components["Spot + Futures flow"] = 20 if (taker_aligned or taker_ratio is None) else 13
        reasons.append("Spot và Futures WebSocket Delta 5M đồng thuận")
    elif flow["aligned_count"] == 1 and flow["opposed_count"] == 0:
        components["Spot/Futures flow"] = 14 if (taker_aligned or taker_ratio is None) else 9
        reasons.append("Một thị trường xác nhận WebSocket Delta 5M, thị trường kia không chống hướng")
    elif flow["aligned_count"] == 1:
        components["Spot/Futures flow"] = 8 if not taker_opposed else 4
        reasons.append("Dòng tiền WebSocket chỉ xác nhận một phần")
    else:
        components["Spot/Futures flow"] = 0
        reasons.append("WebSocket Delta 5M chưa xác nhận hướng")

    components["Taker Buy/Sell ratio"] = 4 if taker_aligned else (0 if taker_opposed else 1)
    components["Derivatives trend 15M/1H"] = derivatives["score"]
    reasons.extend(derivatives["reasons"])
    if taker_aligned:
        reasons.append("Taker Buy/Sell Ratio 5M xác nhận hướng")
    elif taker_opposed:
        reasons.append("Taker Buy/Sell Ratio 5M đang chống hướng")

    last_volume = five[-1]["volume"]
    avg_volume = sum(bar["volume"] for bar in five[-21:-1]) / max(1, len(five[-21:-1]))
    volume_ratio = last_volume / avg_volume if avg_volume > 0 else 0.0
    if volume_ratio >= 1.5:
        components["Volume"] = 9
        reasons.append("Volume 5M tăng %.2fx" % volume_ratio)
    elif volume_ratio >= 1.1:
        components["Volume"] = 6
    else:
        components["Volume"] = 2

    oi_change = _num(snapshot.get("open_interest", {}).get("change_5m_pct"))
    if oi_change is not None and breakout and oi_change > 0.10:
        components["Open Interest"] = 8
        reasons.append("OI tăng cùng breakout")
    elif oi_change is not None and sweep and oi_change < -0.10:
        components["Open Interest"] = 8
        reasons.append("OI giảm trong cú sweep, có thể là đóng vị thế")
    elif oi_change is not None:
        components["Open Interest"] = 4
    else:
        components["Open Interest"] = 1

    ratio_row = snapshot.get("global_long_short") or {}
    ls_ratio = _num(ratio_row.get("longShortRatio"))
    global_crowded_against = (
        ls_ratio is not None and ((direction == "LONG" and ls_ratio < 0.80) or
                                  (direction == "SHORT" and ls_ratio > 1.25))
    )
    funding_rate = _num(snapshot.get("funding", {}).get("rate"))
    funding_pct = funding_rate * 100.0 if funding_rate is not None else None
    funding_crowded_against = (
        funding_pct is not None and
        ((direction == "LONG" and funding_pct <= -0.02) or
         (direction == "SHORT" and funding_pct >= 0.02))
    )
    top_row = snapshot.get("top_trader_position") or snapshot.get("top_trader_account") or {}
    top_ratio = _num(top_row.get("longShortRatio"))
    top_crowded_against = (
        top_ratio is not None and ((direction == "LONG" and top_ratio < 0.85) or
                                   (direction == "SHORT" and top_ratio > 1.18))
    )
    crowd_count = sum((global_crowded_against, funding_crowded_against, top_crowded_against))
    components["Positioning context"] = min(7, 2 + 2 * crowd_count)
    if global_crowded_against:
        reasons.append("Global Long/Short nghiêng ngược hướng giao dịch")
    if funding_crowded_against:
        reasons.append("Funding cho thấy vị thế đối diện đang chịu chi phí cao")
    if top_crowded_against:
        reasons.append("Top Trader positioning nghiêng ngược hướng giao dịch")

    depth = snapshot.get("depth", {})
    depth_rows = [depth.get("spot"), depth.get("futures")]
    # Only score imbalance when the local book fully covers the displayed +/-0.5% band.
    imbalances = [
        _num(row.get("imbalance"))
        for row in depth_rows
        if isinstance(row, dict) and row.get("levels_covered_0_5pct")
    ]
    aligned_depth = any(
        value is not None and ((direction == "LONG" and value > 0.12) or
                               (direction == "SHORT" and value < -0.12))
        for value in imbalances
    )
    components["Order Book context"] = 5 if aligned_depth else 2
    if aligned_depth:
        reasons.append("Dynamic Spot/Futures Depth nghiêng cùng hướng")

    score = max(0, min(100, sum(components.values())))
    critical_ok = bool(snapshot.get("critical_ok")) and live_quality["ok"]
    flow_ok = flow_confirmed and live_quality["ok"]
    entry = one[-1]["close"]
    five_atr = atr(five, 14) or entry * 0.001
    recent = five[-12:]
    if direction == "LONG":
        structural = sweep["extreme"] if sweep else min(bar["low"] for bar in recent)
        stop = structural - max(five_atr * 0.20, entry * 0.00035)
        risk = entry - stop
        tp1 = entry + risk * 1.5
        tp2 = entry + risk * 2.5
    else:
        structural = sweep["extreme"] if sweep else max(bar["high"] for bar in recent)
        stop = structural + max(five_atr * 0.20, entry * 0.00035)
        risk = stop - entry
        tp1 = entry - risk * 1.5
        tp2 = entry - risk * 2.5
    rr = abs(tp1 - entry) / risk if risk > 0 else 0.0
    ready = (
        critical_ok and has_event and micro and flow_ok
        and score >= MIN_ENTRY_SCORE and risk > 0 and rr >= MIN_RR
    )
    if not snapshot.get("critical_ok"):
        reasons.append("REST/API data thiếu mẫu, lỗi hoặc đã quá cũ; khóa ENTRY")
        quality = snapshot.get("data_quality") or {}
        reasons.extend("Data quality: " + item for item in quality.get("missing", [])[:8])
    if not live_quality["ok"]:
        reasons.extend("Realtime quality: " + item for item in (live_quality["issues"] + _live_trade_quality(snapshot)["issues"])[:10])
    if not flow_ok:
        reasons.append("Dòng tiền chưa đủ xác nhận; khóa ENTRY")
    if not has_event:
        reasons.append("Không có mô hình setup đủ điều kiện")
    if score < MIN_ENTRY_SCORE:
        reasons.append("Điểm %d thấp hơn ngưỡng %d" % (score, MIN_ENTRY_SCORE))

    return {
        "direction": direction,
        "score": score,
        "ready": ready,
        "entry": entry,
        "stop_loss": stop,
        "tp1": tp1,
        "tp2": tp2,
        "rr": rr,
        "setup": "SWEEP / RECLAIM" if sweep else ("BREAKOUT" if breakout else ("ABSORPTION" if absorb else "NONE")),
        "components": components,
        "reasons": reasons,
        "flow": flow,
        "volume_ratio": volume_ratio,
        "live_market_quality": live_quality,
        "derivatives_trend": derivatives,
    }



def _early_live_1m_confirmation(snapshot, direction):
    """Check fresh 1M WebSocket flow only; deliberately does not require 5M warm-up."""
    markets = ((snapshot.get("realtime") or {}).get("markets") or {})
    deltas = []
    for name in ("spot", "futures"):
        row = markets.get(name) or {}
        delta = _num(row.get("delta_1m_quote"))
        valid = (
            row.get("trade_connected") and row.get("trade_fresh")
            and row.get("trade_window_ready_1m")
            and (row.get("trade_count_1m") or 0) >= MIN_REALTIME_TRADES_1M
            and delta is not None
        )
        if not valid:
            return {
                "ready": False, "confirmed": False,
                "aligned_count": 0, "opposed_count": 0,
                "reason": "%s 1M WebSocket Delta chưa đủ dữ liệu mới" % name.upper(),
            }
        deltas.append(delta)
    aligned = [
        value > 0 if direction == "LONG" else value < 0
        for value in deltas
    ]
    opposed = [
        value < 0 if direction == "LONG" else value > 0
        for value in deltas
    ]
    aligned_count = sum(aligned)
    opposed_count = sum(opposed)
    confirmed = aligned_count >= 1 and opposed_count < 2
    return {
        "ready": True, "confirmed": confirmed,
        "aligned_count": aligned_count, "opposed_count": opposed_count,
        "spot_delta_1m": deltas[0], "futures_delta_1m": deltas[1],
        "reason": (
            "Realtime Delta 1M xác nhận một phần/cùng hướng"
            if confirmed else "Realtime Delta 1M chưa đồng thuận"
        ),
    }


def _early_side_candidate(snapshot, direction, side_result, bias):
    """Create a watch-only setup from early structure; never grants ENTRY readiness."""
    if side_result.get("ready"):
        return None
    five = (snapshot.get("futures_klines") or {}).get("5m") or []
    fifteen = (snapshot.get("futures_klines") or {}).get("15m") or []
    one = (snapshot.get("futures_klines") or {}).get("1m") or []
    if len(five) < 22 or len(fifteen) < 22 or not one:
        return None

    live_markets = ((snapshot.get("realtime") or {}).get("markets") or {})
    live_price = (
        _num((live_markets.get("futures") or {}).get("price"))
        or _num((live_markets.get("spot") or {}).get("price"))
        or _num(one[-1].get("close"))
    )
    if live_price is None or live_price <= 0:
        return None

    flow_1m = _early_live_1m_confirmation(snapshot, direction)
    volume_ratio = _num(side_result.get("volume_ratio"), 0.0) or 0.0
    cues = []
    rank = 0

    sweep = _sweep(five, direction)
    breakout = _breakout(fifteen, direction)
    if sweep:
        cues.append("Có sweep/reclaim 5M tại vùng thanh khoản gần nhất")
        rank = max(rank, 4)
    if breakout:
        cues.append("15M đã breakout kèm volume %.2fx" % breakout["volume_ratio"])
        rank = max(rank, 4)

    # Early sweep watch: the wick has taken a 20-bar extreme, but the candle
    # has not closed far enough back through the level to qualify as a sweep.
    if not sweep:
        last = five[-1]
        prior = five[-21:-1]
        if direction == "LONG":
            level = min(bar["low"] for bar in prior)
            forming = (
                last["low"] < level
                and level * 0.9985 <= last["close"] <= level
                and (last["close"] >= last["open"] or live_price > last["close"])
            )
        else:
            level = max(bar["high"] for bar in prior)
            forming = (
                last["high"] > level
                and level <= last["close"] <= level * 1.0015
                and (last["close"] <= last["open"] or live_price < last["close"])
            )
        if forming:
            cues.append("Râu nến 5M vừa quét vùng cực trị; reclaim đang hình thành")
            rank = max(rank, 3)

    # Breakout preparation: price is close to the prior 20-bar 15M boundary.
    if not breakout:
        last15 = fifteen[-1]
        prior15 = fifteen[-21:-1]
        if direction == "LONG":
            level = max(bar["high"] for bar in prior15)
            distance = (level - live_price) / level
        else:
            level = min(bar["low"] for bar in prior15)
            distance = (live_price - level) / level
        near_level = -0.002 <= distance <= 0.0015
        if near_level and (volume_ratio >= 1.10 or flow_1m["confirmed"]):
            cues.append(
                "Giá đang áp sát vùng breakout 15M (cách %.3f%%)"
                % (abs(distance) * 100.0)
            )
            rank = max(rank, 2)

    # Absorption watch uses fresh Futures 1M Delta while the complete 5M
    # window is still warming up; this is a warning, not an Entry confirmation.
    futures_live = live_markets.get("futures") or {}
    futures_1m = _num(futures_live.get("delta_1m_quote"))
    futures_1m_ok = (
        futures_live.get("trade_connected") and futures_live.get("trade_fresh")
        and futures_live.get("trade_window_ready_1m")
        and (futures_live.get("trade_count_1m") or 0) >= MIN_REALTIME_TRADES_1M
        and futures_1m is not None
    )
    last5 = five[-1]
    prior5 = five[-12:-1]
    if futures_1m_ok and len(prior5) >= 10:
        prior_low = min(bar["low"] for bar in prior5)
        prior_high = max(bar["high"] for bar in prior5)
        if direction == "LONG":
            absorbing = (
                futures_1m < 0
                and last5["low"] >= prior_low * 0.9995
                and last5["close"] >= five[-2]["close"]
            )
        else:
            absorbing = (
                futures_1m > 0
                and last5["high"] <= prior_high * 1.0005
                and last5["close"] <= five[-2]["close"]
            )
        if absorbing:
            cues.append("Có dấu hiệu hấp thụ lực bán/mua; chờ xác nhận tiếp")
            rank = max(rank, 3)

    if side_result.get("setup") == "ABSORPTION":
        cues.append("Có dấu hiệu absorption theo cửa sổ realtime hiện tại")
        rank = max(rank, 3)

    if not cues:
        return None

    if flow_1m["confirmed"]:
        rank += 2
        stage = "EARLY CANDIDATE"
        cues.append("Spot/Futures realtime Delta 1M xác nhận sớm")
    else:
        stage = "STRUCTURE WATCH"
        cues.append(flow_1m["reason"])

    if bias == direction:
        rank += 1
    else:
        cues.append("Đang ngược bias %s; cần xác nhận đảo chiều rõ hơn" % bias)

    return {
        "active": True,
        "direction": direction,
        "stage": stage,
        "setup": side_result.get("setup") or "EARLY STRUCTURE",
        "score": int(side_result.get("score") or 0),
        "rank": rank,
        "price": live_price,
        "live_1m_confirmed": bool(flow_1m["confirmed"]),
        "entry_ready": False,
        "reasons": cues[:5],
    }


def _build_early_candidate(snapshot, bias, long_result, short_result):
    """Select one non-trading preparation warning and suppress conflicting sides."""
    candidates = [
        item for item in (
            _early_side_candidate(snapshot, "LONG", long_result, bias),
            _early_side_candidate(snapshot, "SHORT", short_result, bias),
        ) if item
    ]
    if not candidates:
        return {
            "active": False, "direction": "—", "stage": "NONE",
            "setup": "NONE", "score": 0, "live_1m_confirmed": False,
            "entry_ready": False, "reasons": ["Chưa có cấu trúc sớm đáng chú ý"],
        }
    candidates.sort(key=lambda item: (item["rank"], item["score"]), reverse=True)
    if (
        len(candidates) == 2
        and candidates[0]["rank"] - candidates[1]["rank"] <= 1
        and abs(candidates[0]["score"] - candidates[1]["score"]) < 8
    ):
        return {
            "active": True, "direction": "BOTH", "stage": "MIXED WATCH",
            "setup": "CONFLICTING STRUCTURE",
            "score": max(item["score"] for item in candidates),
            "live_1m_confirmed": False, "entry_ready": False,
            "reasons": [
                "Cả LONG và SHORT đều có dấu hiệu sớm; chưa chọn hướng.",
                "LONG: " + " / ".join(candidates[0]["reasons"][:2]),
                "SHORT: " + " / ".join(candidates[1]["reasons"][:2]),
                "Chờ một phía vượt trội và xác nhận thêm.",
            ],
        }
    best = dict(candidates[0])
    best.pop("rank", None)
    return best


def analyze_market(snapshot):
    """Return one best actionable side or WAIT. Never creates more than one entry."""
    bias = market_bias(snapshot)
    long_result = _score_direction(snapshot, "LONG", bias)
    short_result = _score_direction(snapshot, "SHORT", bias)
    candidates = [long_result, short_result]
    candidates.sort(key=lambda item: item["score"], reverse=True)
    best, other = candidates
    if best["ready"] and best["score"] - other["score"] >= 5:
        decision = "ENTRY READY"
        signal = best
    else:
        decision = "WAIT"
        signal = best
    early_candidate = _build_early_candidate(
        snapshot, bias, long_result, short_result
    )
    if decision == "ENTRY READY":
        early_candidate = {
            "active": False, "direction": "—", "stage": "ENTRY READY",
            "setup": "NONE", "score": 0, "live_1m_confirmed": False,
            "entry_ready": True, "reasons": ["Tín hiệu đã đạt điều kiện ENTRY READY"],
        }
    price = None
    for market in ("futures_klines", "spot_klines"):
        bars = snapshot.get(market, {}).get("1m", [])
        if bars:
            price = bars[-1]["close"]
            break
    return {
        "decision": decision,
        "signal": signal,
        "early_candidate": early_candidate,
        "long": long_result,
        "short": short_result,
        "bias": bias,
        "price": price,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "min_entry_score": MIN_ENTRY_SCORE,
        "entry_data_ok": bool(snapshot.get("critical_ok")) and _live_market_quality(snapshot)["ok"] and _live_trade_quality(snapshot)["ok"],
        "data_quality_issues": list((snapshot.get("data_quality") or {}).get("missing", [])) + _live_market_quality(snapshot)["issues"] + _live_trade_quality(snapshot)["issues"],
    }
