# -*- coding: utf-8 -*-
"""Deterministic, closed-candle signal scoring for BTC Liquidity Hunter 1.0."""
from __future__ import annotations

import math
import re
from datetime import datetime, timedelta


ENGINE_ID = "BTC_LIQUIDITY_HUNTER_SIGNAL_ENGINE"
ENGINE_VERSION = "1.0.0"
MIN_ENTRY_SCORE = 76
MIN_RR = 1.50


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


def _flow_direction(snapshot, direction):
    flow = snapshot.get("flow", {})
    spot = _num(flow.get("spot", {}).get("delta_5m_quote"), 0.0)
    futures = _num(flow.get("futures", {}).get("delta_5m_quote"), 0.0)
    aligned = [value > 0 for value in (spot, futures)] if direction == "LONG" else [value < 0 for value in (spot, futures)]
    opposed = [value < 0 for value in (spot, futures)] if direction == "LONG" else [value > 0 for value in (spot, futures)]
    current_spot = _num(flow.get("spot", {}).get("current", {}).get("delta_quote"), 0.0)
    current_futures = _num(flow.get("futures", {}).get("current", {}).get("delta_quote"), 0.0)
    current_aligned = (
        current_spot > 0 or current_futures > 0
        if direction == "LONG"
        else current_spot < 0 or current_futures < 0
    )
    return {
        "spot_delta": spot,
        "futures_delta": futures,
        "aligned_count": sum(aligned),
        "opposed_count": sum(opposed),
        "confirmed": sum(aligned) >= 1 and sum(opposed) < 2 and current_aligned,
    }



def _event_timestamp_ms(label, as_of_ms):
    """Parse only explicit local/ISO event times; unknown formats are not scored."""
    if not label or _num(as_of_ms) is None:
        return None
    text = str(label).strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed.timestamp() * 1000.0
    except (TypeError, ValueError, OverflowError):
        pass
    now = datetime.fromtimestamp(float(as_of_ms) / 1000.0)
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed_time = datetime.strptime(text, fmt).time()
            parsed = datetime.combine(now.date(), parsed_time)
            if parsed.timestamp() * 1000.0 > float(as_of_ms) + 60_000:
                parsed -= timedelta(days=1)
            return parsed.timestamp() * 1000.0
        except ValueError:
            continue
    return None


def _coinglass_wall_confirmation(snapshot, direction, reference_price):
    """Score only fresh, explicit CoinGlass events with a readable BTC price near setup."""
    payload = snapshot.get("coinglass_wall_events") or {}
    if not (payload.get("available") and payload.get("tab_found") and payload.get("tab_selected")):
        return {"points": 0, "matched": 0, "reasons": ["CoinGlass Wall Events chưa khả dụng; không tính điểm"]}
    reference = _num(reference_price)
    as_of_ms = _num(payload.get("as_of_ms"))
    if reference is None or reference <= 0 or as_of_ms is None:
        return {"points": 0, "matched": 0, "reasons": ["Thiếu giá tham chiếu hoặc thời điểm đọc CoinGlass; không tính điểm"]}
    supportive = []
    adverse = []
    for event in payload.get("events", []):
        if not isinstance(event, dict):
            continue
        kind = str(event.get("event_type", "")).upper()
        if kind not in ("FILLED", "PULLED"):
            continue
        event_ms = _event_timestamp_ms(event.get("time_label"), as_of_ms)
        if event_ms is None:
            continue
        age_ms = as_of_ms - event_ms
        if age_ms < -60_000 or age_ms > 5 * 60_000:
            continue
        cells = event.get("cells") if isinstance(event.get("cells"), list) else []
        row_text = str(event.get("row_text", ""))
        text = " ".join([str(x) for x in cells] + [row_text]).lower()
        side = "BID" if re.search(r"\bbid\b", text) else ("ASK" if re.search(r"\bask\b", text) else None)
        if side is None:
            continue
        prices = []
        for cell in cells:
            raw = str(cell).strip().replace("$", "").replace(",", "")
            if not re.fullmatch(r"\d+(?:\.\d+)?", raw):
                continue
            value = _num(raw)
            if value is not None and reference * 0.80 <= value <= reference * 1.20:
                prices.append(value)
        if not prices:
            continue
        event_price = min(prices, key=lambda value: abs(value - reference))
        if abs(event_price - reference) / reference > 0.0035:
            continue
        is_supportive = (
            (direction == "LONG" and ((side == "BID" and kind == "FILLED") or (side == "ASK" and kind == "PULLED")))
            or (direction == "SHORT" and ((side == "ASK" and kind == "FILLED") or (side == "BID" and kind == "PULLED")))
        )
        (supportive if is_supportive else adverse).append((kind, side, event_price))
    if supportive and not adverse:
        return {"points": 4, "matched": len(supportive),
                "reasons": ["CoinGlass xác nhận thanh khoản cùng hướng: %s %s gần vùng setup (event ≤5 phút)" %
                            (supportive[-1][0], supportive[-1][1])]}
    if adverse and not supportive:
        return {"points": -5, "matched": len(adverse),
                "reasons": ["CoinGlass cảnh báo Wall Event ngược hướng: %s %s gần vùng setup (event ≤5 phút)" %
                            (adverse[-1][0], adverse[-1][1])]}
    if supportive and adverse:
        return {"points": 0, "matched": len(supportive) + len(adverse),
                "reasons": ["CoinGlass Wall Events gần vùng setup đang mâu thuẫn; không cộng điểm"]}
    return {"points": 0, "matched": 0,
            "reasons": ["Không có Filled/Pulled CoinGlass event đủ gần và đủ mới; không tính điểm"]}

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
    absorb = _absorption(five, direction, flow["futures_delta"])
    micro = _micro_break(one, direction)
    has_event = bool(sweep or breakout or absorb)
    reasons = []
    cg = snapshot.get("coinglass") or {}
    cg_imbalance = _num(cg.get("imbalance_pct")) if cg.get("available") else None
    if cg_imbalance is not None:
        reasons.append("CoinGlass orderbook imbalance %+.1f%% (context only; not scored)" % cg_imbalance)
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

    if flow["aligned_count"] == 2:
        components["Spot + Futures flow"] = 20 if (taker_aligned or taker_ratio is None) else 13
        reasons.append("Spot và Futures Delta 5M đồng thuận")
    elif flow["aligned_count"] == 1 and flow["opposed_count"] == 0:
        components["Spot/Futures flow"] = 14 if (taker_aligned or taker_ratio is None) else 9
        reasons.append("Một thị trường xác nhận Delta 5M, thị trường kia không chống hướng")
    elif flow["aligned_count"] == 1:
        components["Spot/Futures flow"] = 8 if not taker_opposed else 4
        reasons.append("Dòng tiền chỉ xác nhận một phần")
    else:
        components["Spot/Futures flow"] = 0
        reasons.append("Delta 5M chưa xác nhận hướng")

    components["Taker Buy/Sell ratio"] = 4 if taker_aligned else (0 if taker_opposed else 1)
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
    imbalances = [_num(row.get("imbalance")) for row in depth_rows if isinstance(row, dict)]
    aligned_depth = any(
        value is not None and ((direction == "LONG" and value > 0.12) or
                               (direction == "SHORT" and value < -0.12))
        for value in imbalances
    )
    components["Order Book context"] = 5 if aligned_depth else 2

    wall_reference = (sweep.get("level") if sweep else
                      (breakout.get("level") if breakout else one[-1]["close"]))
    wall_context = _coinglass_wall_confirmation(snapshot, direction, wall_reference)
    components["CoinGlass Wall Events"] = wall_context["points"]
    reasons.extend(wall_context["reasons"])

    score = max(0, min(100, sum(components.values())))
    critical_ok = bool(snapshot.get("critical_ok"))
    flow_ok = flow_confirmed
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
    if not critical_ok:
        reasons.append("Nguồn dữ liệu bắt buộc chưa đầy đủ; khóa ENTRY")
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
    }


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
    price = None
    for market in ("futures_klines", "spot_klines"):
        bars = snapshot.get(market, {}).get("1m", [])
        if bars:
            price = bars[-1]["close"]
            break
    return {
        "decision": decision,
        "signal": signal,
        "long": long_result,
        "short": short_result,
        "bias": bias,
        "price": price,
        "engine_id": ENGINE_ID,
        "engine_version": ENGINE_VERSION,
        "min_entry_score": MIN_ENTRY_SCORE,
    }
