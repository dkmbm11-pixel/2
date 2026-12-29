# -*- coding: utf-8 -*-
"""Create safe BTC Liquidity Hunter diagnostics and upload them via GitHub Contents API."""
from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


REPOSITORY = "dkmbm11-pixel/2"
BRANCH = "main"
REPORT_DIRECTORY = "reports/btc-liquidity-hunter"
GITHUB_API = "https://api.github.com"


class GitHubReportError(RuntimeError):
    def __init__(self, message, status_code=None):
        super().__init__(message)
        self.status_code = status_code


def _safe_text(value, secrets=()):
    text = str(value)
    for secret in secrets:
        if secret:
            text = text.replace(str(secret), "[REDACTED]")
    text = re.sub(
        r"(?i)(authorization\s*[:=]\s*bearer)\s+\S+",
        r"\1 [REDACTED]",
        text,
    )
    text = re.sub(
        r"(?i)(github_pat_|ghp_)[A-Za-z0-9_]+",
        "[REDACTED_GITHUB_TOKEN]",
        text,
    )
    return text[:1200]


def _ratio_summary(row):
    if not isinstance(row, dict):
        return None
    fields = (
        "longShortRatio", "buySellRatio", "longAccount", "shortAccount",
        "sample_count", "timestamp", "last_timestamp_ms",
        "change_15m_pct", "change_1h_pct",
    )
    return {key: row.get(key) for key in fields if key in row}


def _candle_summary(collection):
    result = {}
    for market, frames in (collection or {}).items():
        result[market] = {}
        for interval, rows in (frames or {}).items():
            rows = rows or []
            first = rows[0] if rows else {}
            last = rows[-1] if rows else {}
            result[market][interval] = {
                "samples": len(rows),
                "first_open_time_ms": first.get("open_time_ms"),
                "last_open_time_ms": last.get("open_time_ms"),
                "last_close_time_ms": last.get("close_time_ms"),
            }
    return result


def _depth_summary(row):
    if not isinstance(row, dict):
        return None
    fields = (
        "best_bid", "best_ask", "mid", "spread_pct",
        "bid_qty_0_5pct", "ask_qty_0_5pct", "imbalance",
        "levels_covered_0_5pct", "source",
    )
    result = {key: row.get(key) for key in fields if key in row}
    levels = row.get("levels")
    if isinstance(levels, dict):
        result["bid_levels"] = len(levels.get("bids") or [])
        result["ask_levels"] = len(levels.get("asks") or [])
    return result


def _realtime_summary(realtime, secrets=()):
    markets = (realtime or {}).get("markets") or {}
    output = {
        "source": (realtime or {}).get("source"),
        "as_of_ms": (realtime or {}).get("as_of_ms"),
        "markets": {},
    }
    fields = (
        "connected", "trade_connected", "book_connected", "depth_connected",
        "trade_fresh", "book_fresh", "depth_fresh", "trade_age_ms",
        "book_age_ms", "depth_age_ms", "trade_buffer_span_ms", "trade_buffer_samples",
        "trade_count_1m", "trade_count_5m", "trade_count_15m",
        "trade_window_coverage_ms_1m", "trade_window_coverage_ms_5m",
        "trade_window_coverage_ms_15m", "trade_window_duration_ready_1m",
        "trade_window_duration_ready_5m", "trade_window_duration_ready_15m",
        "trade_window_ready_1m", "trade_window_ready_5m", "trade_window_ready_15m",
        "delta_1m_quote", "delta_5m_quote", "delta_15m_quote",
        "delta_1m_partial_quote", "delta_5m_partial_quote", "delta_15m_partial_quote",
        "delta_1m_source", "delta_5m_source", "delta_15m_source", "trade_delta_source",
        "depth_synced", "depth_ready",
        "depth_coverage", "depth_update_id", "price", "best_bid", "best_ask",
        "bid_qty", "ask_qty", "trade_event_time_ms", "book_event_time_ms",
        "depth_event_time_ms", "trade_received_at_ms", "book_received_at_ms",
        "depth_received_at_ms", "trade_error", "book_error", "depth_error",
    )
    for name, row in markets.items():
        output["markets"][name] = {
            key: (_safe_text(row.get(key), secrets) if key.endswith("_error") and row.get(key) else row.get(key))
            for key in fields if key in row
        }
        depth = row.get("depth")
        if isinstance(depth, dict):
            output["markets"][name]["live_depth"] = _depth_summary(depth)
    return output


def build_diagnostic_report(snapshot, analysis, app_version="1.0.0", secrets=()):
    """Build a compact report with diagnostics and no credentials or full order book."""
    snapshot = snapshot or {}
    analysis = analysis or {}
    quality = snapshot.get("data_quality") or {}
    funding = snapshot.get("funding") or {}
    oi = snapshot.get("open_interest") or {}
    flow = snapshot.get("flow") or {}
    rest_depth = snapshot.get("depth") or {}
    klines = {
        "spot": snapshot.get("spot_klines") or {},
        "futures": snapshot.get("futures_klines") or {},
    }
    endpoint_errors = snapshot.get("errors") or {}

    def rest_flow_summary(name):
        row = flow.get(name) or {}
        source = row.get("source") or "unknown"
        source_type = (
            "REST closed 1m Kline"
            if source == "closed_1m_kline_taker_buy_quote"
            else source
        )
        fields = (
            "delta_1m_quote", "delta_5m_quote", "delta_15m_quote",
            "source", "sample_count_5m", "sample_count_15m",
            "trade_count_1m", "trade_count_5m",
        )
        return {
            **{field: row.get(field) for field in fields if field in row},
            "source_type": source_type,
            "entry_valid": False,
        }

    def side_summary(name):
        side = analysis.get(name) or {}
        return {
            "score": side.get("score"),
            "setup": side.get("setup"),
            "ready": side.get("ready"),
            "reasons": [_safe_text(item, secrets) for item in (side.get("reasons") or [])[:20]],
            "components": side.get("components") or {},
            "flow": side.get("flow") or {},
            "live_market_quality": side.get("live_market_quality") or {},
        }

    signal = analysis.get("signal") or {}
    signal_fields = (
        "direction", "setup", "entry", "stop_loss", "tp1", "tp2", "rr",
        "score", "reasons",
    )
    report = {
        "report_schema": "btc-liquidity-hunter-diagnostic-v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "application": {
            "name": "BTC Liquidity Hunter",
            "version": str(app_version),
            "symbol": snapshot.get("symbol", "BTCUSDT"),
        },
        "market_data": {
            "as_of_ms": snapshot.get("as_of_ms"),
            "core_data_ok": snapshot.get("critical_ok"),
            "missing_required": [_safe_text(item, secrets) for item in (snapshot.get("missing_required") or [])],
            "optional_missing": [_safe_text(item, secrets) for item in (snapshot.get("optional_missing") or [])],
            "data_quality": {
                "ok": quality.get("ok"),
                "missing": [_safe_text(item, secrets) for item in (quality.get("missing") or [])],
                "errors": {
                    str(key): _safe_text(value, secrets)
                    for key, value in (quality.get("errors") or {}).items()
                },
                "endpoint_received_ms": quality.get("endpoint_received_ms") or {},
                "endpoint_latency_ms": quality.get("endpoint_latency_ms") or {},
                "checked_at_ms": quality.get("checked_at_ms"),
            },
            "api_errors": {
                str(key): _safe_text(value, secrets)
                for key, value in endpoint_errors.items()
            },
            "candles": _candle_summary(klines),
            "flow": {
                name: rest_flow_summary(name)
                for name in ("spot", "futures")
            },
            "rest_flow": {
                name: rest_flow_summary(name)
                for name in ("spot", "futures")
            },
            "open_interest": {
                "current": oi.get("current"),
                "change_5m_pct": oi.get("change_5m_pct"),
                "change_15m_pct": oi.get("change_15m_pct"),
                "change_1h_pct": oi.get("change_1h_pct"),
                "history_samples": len(oi.get("history") or []),
            },
            "funding": {
                key: funding.get(key)
                for key in (
                    "rate", "mark_price", "index_price", "next_funding_time",
                    "change_since_previous", "change_3_observations", "history_count",
                )
                if key in funding
            },
            "taker_ratio": _ratio_summary(snapshot.get("taker_ratio")),
            "global_long_short": _ratio_summary(snapshot.get("global_long_short")),
            "top_trader_account": _ratio_summary(snapshot.get("top_trader_account")),
            "top_trader_position": _ratio_summary(snapshot.get("top_trader_position")),
            "rest_depth": {
                "spot": _depth_summary(rest_depth.get("spot")),
                "futures": _depth_summary(rest_depth.get("futures")),
            },
        },
        "realtime": _realtime_summary(snapshot.get("realtime"), secrets),
        "analysis": {
            "decision": analysis.get("decision"),
            "bias": analysis.get("bias"),
            "price": analysis.get("price"),
            "early_candidate": {
                key: (analysis.get("early_candidate") or {}).get(key)
                for key in (
                    "active", "direction", "stage", "setup", "score",
                    "live_1m_confirmed", "entry_ready", "reasons",
                )
                if key in (analysis.get("early_candidate") or {})
            },
            "entry_data_ok": analysis.get("entry_data_ok"),
            "signal": {key: signal.get(key) for key in signal_fields if key in signal},
            "long": side_summary("long"),
            "short": side_summary("short"),
        },
    }
    return report


def upload_diagnostic_report(report, token):
    """Upload a timestamped report to GitHub Contents API."""
    token = (token or "").strip()
    if not token:
        raise GitHubReportError("GitHub upload token is missing.")

    now = datetime.now(timezone.utc)
    filename = "BTCUSDT_%s_%03d.json" % (
        now.strftime("%Y%m%dT%H%M%S"),
        now.microsecond // 1000,
    )
    path = REPORT_DIRECTORY + "/" + filename
    report_bytes = json.dumps(
        report, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False,
    ).encode("utf-8")
    if len(report_bytes) > 900_000:
        raise GitHubReportError("Report is too large for a single GitHub Contents API upload.")

    endpoint = "%s/repos/%s/contents/%s" % (
        GITHUB_API, REPOSITORY, quote(path, safe="/"),
    )
    body = {
        "message": "Upload BTC Liquidity Hunter diagnostic report " + now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "content": base64.b64encode(report_bytes).decode("ascii"),
        "branch": BRANCH,
    }
    request = Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "BTC-Liquidity-Hunter-1.0",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    try:
        with urlopen(request, timeout=30) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            detail = "GitHub rejected the request."
        if exc.code == 401:
            message = "GitHub token is invalid or expired. Enter a new fine-grained token."
        elif exc.code == 403:
            message = "GitHub denied the upload. Check token Contents: Read and write permission and repository access. " + detail
        elif exc.code == 404:
            message = "Repository or report path was not found. Check repository access."
        else:
            message = "GitHub upload failed (HTTP %s): %s" % (exc.code, detail)
        raise GitHubReportError(message, status_code=exc.code) from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise GitHubReportError("GitHub upload connection failed: %s" % exc) from exc

    content_url = (
        (payload.get("content") or {}).get("html_url")
        or "https://github.com/%s/blob/%s/%s" % (REPOSITORY, BRANCH, path)
    )
    commit = payload.get("commit") or {}
    return {
        "path": path,
        "url": content_url,
        "commit_sha": commit.get("sha"),
        "commit_url": commit.get("html_url"),
        "size_bytes": len(report_bytes),
    }


ENTRY_SNAPSHOT_DIRECTORY = "snapshots/btc-liquidity-hunter"


def _sanitize_entry_snapshot_value(value, secrets=(), key_name=""):
    """Remove credential-like fields and redact secrets before any public upload."""
    if re.search(
        r"(?i)(api[_-]?key|github[_-]?token|access[_-]?token|authorization|password|client[_-]?secret|(^|[_-])(token|secret)([_-]|$))",
        str(key_name),
    ):
        return None
    if isinstance(value, dict):
        output = {}
        for key, item in value.items():
            clean = _sanitize_entry_snapshot_value(item, secrets, str(key))
            if clean is not None:
                output[str(key)] = clean
        return output
    if isinstance(value, (list, tuple)):
        return [
            clean for clean in (
                _sanitize_entry_snapshot_value(item, secrets, key_name)
                for item in value
            ) if clean is not None
        ]
    if isinstance(value, str):
        return _safe_text(value, secrets)
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    if value is None or isinstance(value, (bool, int)):
        return value
    return _safe_text(value, secrets)


def upload_entry_snapshot(snapshot, entry, token, secrets=()):
    """Upload only the selected ENTRY row and its captured market snapshot."""
    token = (token or "").strip()
    if not token:
        raise GitHubReportError("GitHub upload token is missing.")
    if not isinstance(snapshot, dict) or not snapshot:
        raise GitHubReportError("The selected ENTRY has no market snapshot to upload.")
    if not isinstance(entry, dict):
        raise GitHubReportError("ENTRY metadata is invalid.")

    safe_entry_fields = (
        "timestamp", "direction", "setup", "entry", "stop_loss",
        "tp1", "tp2", "score",
    )
    safe_entry = {
        key: entry.get(key)
        for key in safe_entry_fields
        if key in entry
    }
    direction = str(safe_entry.get("direction") or "").upper()
    if direction not in ("LONG", "SHORT"):
        raise GitHubReportError("ENTRY direction is invalid.")
    safe_entry["direction"] = direction

    now = datetime.now(timezone.utc)
    setup_slug = re.sub(
        r"[^A-Z0-9_-]+", "_", str(safe_entry.get("setup") or "SETUP").upper()
    ).strip("_")[:24] or "SETUP"
    try:
        entry_price = float(safe_entry.get("entry"))
        price_slug = ("%.2f" % entry_price).replace(".", "_")
    except (TypeError, ValueError, OverflowError):
        price_slug = "PRICE"
    filename = "BTCUSDT_%s_%s_%s_%s.json" % (
        now.strftime("%Y%m%dT%H%M%S_%fZ"),
        direction, setup_slug, price_slug,
    )
    path = ENTRY_SNAPSHOT_DIRECTORY + "/" + filename

    safe_snapshot = _sanitize_entry_snapshot_value(
        snapshot, tuple(secrets) + (token,)
    )
    payload = {
        "snapshot_schema": "btc-liquidity-hunter-entry-snapshot-v1",
        "uploaded_at_utc": now.isoformat(timespec="milliseconds"),
        "application": "BTC Liquidity Hunter 1.0",
        "entry": _sanitize_entry_snapshot_value(safe_entry, tuple(secrets) + (token,)),
        "snapshot": safe_snapshot,
    }
    snapshot_bytes = json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False,
    ).encode("utf-8")
    if len(snapshot_bytes) > 900_000:
        raise GitHubReportError("ENTRY snapshot is too large for a single GitHub Contents API upload.")

    endpoint = "%s/repos/%s/contents/%s" % (
        GITHUB_API, REPOSITORY, quote(path, safe="/"),
    )
    body = {
        "message": "Upload BTC Liquidity Hunter ENTRY snapshot " + now.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "content": base64.b64encode(snapshot_bytes).decode("ascii"),
        "branch": BRANCH,
    }
    request = Request(
        endpoint,
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + token,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "BTC-Liquidity-Hunter-1.0",
            "Content-Type": "application/json",
        },
        method="PUT",
    )
    try:
        with urlopen(request, timeout=30) as response:
            result_payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", errors="replace")[:500]
        except Exception:
            detail = "GitHub rejected the request."
        if exc.code == 401:
            message = "GitHub token is invalid or expired. Enter a new fine-grained token."
        elif exc.code == 403:
            message = "GitHub denied the snapshot upload. Check Contents: Read and write permission and repository access. " + detail
        elif exc.code == 404:
            message = "Repository or snapshot path was not found. Check repository access."
        else:
            message = "ENTRY snapshot upload failed (HTTP %s): %s" % (exc.code, detail)
        raise GitHubReportError(message, status_code=exc.code) from exc
    except (URLError, TimeoutError, OSError, ValueError) as exc:
        raise GitHubReportError("ENTRY snapshot upload connection failed: %s" % exc) from exc

    content_url = (
        (result_payload.get("content") or {}).get("html_url")
        or "https://github.com/%s/blob/%s/%s" % (REPOSITORY, BRANCH, path)
    )
    commit = result_payload.get("commit") or {}
    return {
        "path": path,
        "url": content_url,
        "commit_sha": commit.get("sha"),
        "commit_url": commit.get("html_url"),
        "size_bytes": len(snapshot_bytes),
    }
