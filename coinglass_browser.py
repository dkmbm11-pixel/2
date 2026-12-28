# -*- coding: utf-8 -*-
"""Read visible CoinGlass BTC order-book summary through local Chrome DevTools.

Only values rendered in the user's normal browser session are read. No private
endpoints are called, no login is bypassed, and no market snapshots are persisted.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import threading
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

COINGLASS_URL = "https://www.coinglass.com/LiquidityHeatmap/BTC"
DEBUG_HOST = "127.0.0.1"
DEBUG_PORT = 9222


def _number_from_text(value):
    if value is None:
        return None
    text = str(value).replace("\u2212", "-").replace("\u00a0", " ").strip()
    match = re.search(r"(?<![A-Za-z])([+-]?\$?\s*\d[\d,]*(?:\.\d+)?)(?:\s*([KMB])\b)?", text, re.I)
    if not match:
        return None
    try:
        number = float(match.group(1).replace("$", "").replace(" ", "").replace(",", ""))
    except (TypeError, ValueError):
        return None
    number *= {"K": 1_000.0, "M": 1_000_000.0, "B": 1_000_000_000.0}.get((match.group(2) or "").upper(), 1.0)
    return number if number == number and abs(number) != float("inf") else None


def parse_visible_summary(body_text):
    """Read adjacent values from CoinGlass's visible summary labels."""
    lines = [line.strip() for line in str(body_text or "").replace("\r", "\n").split("\n")]
    lines = [line for line in lines if line]

    def adjacent(label, max_lines=4):
        for index, line in enumerate(lines):
            if label.casefold() in line.casefold():
                values = []
                for candidate in lines[index + 1:index + 1 + max_lines]:
                    value = _number_from_text(candidate)
                    if value is not None:
                        values.append(value)
                        if len(values) == 2:
                            break
                return values
        return []

    last_price = adjacent("Last price", 3)

    # Accept only the selected 0.5% depth/imbalance range.
    def adjacent_range(label, range_pattern, max_lines=3):
        for index, line in enumerate(lines):
            if label.casefold() in line.casefold() and re.search(range_pattern, line, re.I):
                values = []
                for candidate in lines[index + 1:index + 1 + max_lines]:
                    value = _number_from_text(candidate)
                    if value is not None:
                        values.append(value)
                        if len(values) == 2:
                            break
                return values
        return []

    bid_depth = adjacent_range("Bid depth", r"0\s*\.\s*5\s*%")
    ask_depth = adjacent_range("Ask depth", r"0\s*\.\s*5\s*%")
    imbalance = adjacent_range("Imbalance", r"(?:±|\+/-)\s*0\s*\.\s*5\s*%")
    bid_wall = adjacent("Largest bid wall", 4)
    ask_wall = adjacent("Largest ask wall", 4)
    result = {
        "last_price": last_price[0] if last_price else None,
        "bid_depth": bid_depth[0] if bid_depth else None,
        "ask_depth": ask_depth[0] if ask_depth else None,
        "imbalance_pct": imbalance[0] if imbalance else None,
        "largest_bid_wall_price": bid_wall[0] if bid_wall else None,
        "largest_bid_wall_size": bid_wall[1] if len(bid_wall) > 1 else None,
        "largest_ask_wall_price": ask_wall[0] if ask_wall else None,
        "largest_ask_wall_size": ask_wall[1] if len(ask_wall) > 1 else None,
    }
    result["available"] = any(result[key] is not None for key in (
        "last_price", "bid_depth", "ask_depth", "imbalance_pct",
        "largest_bid_wall_price", "largest_ask_wall_price",
    ))
    return result


class _WebSocket:
    """Minimal RFC6455 client for the local DevTools WebSocket endpoint."""
    def __init__(self, url):
        parts = urlsplit(url)
        if parts.scheme != "ws" or parts.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise RuntimeError("DevTools endpoint is not a local ws:// address")
        port = parts.port or 80
        self.sock = socket.create_connection((parts.hostname, port), timeout=8)
        self.sock.settimeout(30.0)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        request = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
            "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
            "Sec-WebSocket-Version: 13\r\nOrigin: http://localhost\r\n\r\n"
        ) % (path, parts.hostname, port, key)
        self.sock.sendall(request.encode("ascii"))
        response = b""
        while b"\r\n\r\n" not in response and len(response) < 16384:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise RuntimeError("DevTools WebSocket closed during handshake")
            response += chunk
        header, remainder = response.split(b"\r\n\r\n", 1)
        status = header.split(b"\r\n", 1)[0]
        if b" 101 " not in status:
            raise RuntimeError("DevTools WebSocket handshake failed: " + status.decode("latin1", "replace"))
        expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode("ascii")).digest())
        headers = {}
        for line in header.split(b"\r\n")[1:]:
            if b":" in line:
                name, value = line.split(b":", 1)
                headers[name.strip().lower()] = value.strip()
        if headers.get(b"sec-websocket-accept") != expected:
            raise RuntimeError("Invalid DevTools WebSocket accept key")
        self._initial = bytearray(remainder)
        self._send_lock = threading.Lock()

    def _recv_exact(self, count):
        chunks = []
        remaining = count
        while remaining:
            if self._initial:
                take = min(remaining, len(self._initial))
                chunks.append(bytes(self._initial[:take]))
                del self._initial[:take]
                remaining -= take
                continue
            part = self.sock.recv(remaining)
            if not part:
                raise ConnectionError("DevTools WebSocket closed")
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks)

    def send_frame(self, payload, opcode=1):
        payload = payload if isinstance(payload, bytes) else str(payload).encode("utf-8")
        first, size = 0x80 | (opcode & 15), len(payload)
        if size < 126:
            header = bytes((first, 0x80 | size))
        elif size < 65536:
            header = bytes((first, 0x80 | 126)) + struct.pack("!H", size)
        else:
            header = bytes((first, 0x80 | 127)) + struct.pack("!Q", size)
        mask = os.urandom(4)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        with self._send_lock:
            self.sock.sendall(header + mask + masked)

    def receive_text(self):
        while True:
            first, second = self._recv_exact(2)
            opcode, masked, size = first & 15, bool(second & 128), second & 127
            if size == 126:
                size = struct.unpack("!H", self._recv_exact(2))[0]
            elif size == 127:
                size = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            payload = self._recv_exact(size) if size else b""
            if masked:
                payload = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
            if opcode == 8:
                raise ConnectionError("DevTools WebSocket sent close")
            if opcode == 9:
                self.send_frame(payload, opcode=10)
                continue
            if opcode in (10, 2):
                continue
            if opcode == 1:
                return payload.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


class _CDPPage:
    def __init__(self, websocket_url):
        self.ws = _WebSocket(websocket_url)
        self._next_id = 0
        self._lock = threading.Lock()
        self._pending = {}
        self.events = queue.Queue(maxsize=500)
        self._closed = threading.Event()
        self._reader = threading.Thread(target=self._read_loop, name="CoinGlass-CDP", daemon=True)
        self._reader.start()

    def _read_loop(self):
        try:
            while not self._closed.is_set():
                message = json.loads(self.ws.receive_text())
                if "id" in message:
                    with self._lock:
                        waiter = self._pending.get(message["id"])
                    if waiter:
                        waiter.put(message)
                else:
                    try:
                        self.events.put_nowait(message)
                    except queue.Full:
                        try:
                            self.events.get_nowait()
                        except queue.Empty:
                            pass
                        try:
                            self.events.put_nowait(message)
                        except queue.Full:
                            pass
        except Exception as exc:
            if not self._closed.is_set():
                try:
                    self.events.put_nowait({"method": "__transport_error__", "message": str(exc)})
                except queue.Full:
                    pass

    def command(self, method, params=None, timeout=8):
        with self._lock:
            self._next_id += 1
            command_id = self._next_id
            waiter = queue.Queue(maxsize=1)
            self._pending[command_id] = waiter
        try:
            self.ws.send_frame(json.dumps({"id": command_id, "method": method, "params": params or {}}))
            response = waiter.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError("DevTools command timed out: " + method) from exc
        finally:
            with self._lock:
                self._pending.pop(command_id, None)
        if "error" in response:
            raise RuntimeError("DevTools command failed: " + str(response["error"]))
        return response.get("result", {})

    @property
    def alive(self):
        return self._reader.is_alive() and not self._closed.is_set()

    def close(self):
        self._closed.set()
        self.ws.close()


def parse_visible_wall_events(payload):
    """Parse only explicit Placed/Filled/Pulled rows exposed by the visible tab."""
    payload = payload if isinstance(payload, dict) else {}
    events, seen = [], set()
    rows = payload.get("rows", [])
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict):
            continue
        cells = item.get("cells") if isinstance(item.get("cells"), list) else []
        cells = [str(cell).strip() for cell in cells if str(cell).strip()]
        row_text = str(item.get("text") or " | ".join(cells)).strip()
        if not row_text:
            continue
        match = re.search(r"(?<![A-Za-z])(placed|filled|pulled)(?![A-Za-z])", row_text, re.I)
        if not match:
            continue

        # CoinGlass also renders a three-line status legend (Placed/Pulled/Filled).
        # It is not an event. Keep only rows with an explicit timestamp, Bid/Ask
        # side, and at least one numeric field beyond the timestamp.
        time_label = None
        for cell in cells:
            if re.search(r"(?:\b\d{1,2}:\d{2}(?::\d{2})?\b|\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b)", cell):
                time_label = cell
                break
        if not time_label or not re.search(r"\b(?:bid|ask)\b", row_text, re.I):
            continue
        detail_text = " ".join(cells) if cells else row_text
        detail_text = re.sub(
            r"\b\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?\b",
            " ", detail_text,
        )
        detail_text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", detail_text)
        detail_text = re.sub(r"\b(?:placed|filled|pulled|bid|ask)\b", " ", detail_text, flags=re.I)
        if not re.search(r"\d", detail_text):
            continue

        key = row_text.casefold()
        if key in seen:
            continue
        seen.add(key)
        events.append({
            "event_type": match.group(1).upper(),
            "time_label": time_label,
            "row_text": row_text[:500],
            "cells": cells[:12],
            "source": "CoinGlass visible Wall events tab",
        })
    return {
        "available": bool(events),
        "tab_found": bool(payload.get("tab_found")),
        "tab_selected": bool(payload.get("tab_selected")),
        "events": events[:50],
        "source": "CoinGlass visible Wall events tab",
        "note": "Only explicit Placed/Filled/Pulled rows visible in the user's normal browser session are returned; no hidden API or historical archive is queried.",
        "error": payload.get("error"),
    }



_WALL_EVENTS_CLICK_SCRIPT = r"""(()=> {
  const norm = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const activeHint = el => {
    let node = el;
    for (let i = 0; node && i < 5; i++, node = node.parentElement) {
      const cls = typeof node.className === 'string' ? node.className : '';
      if (node.getAttribute('aria-selected') === 'true' ||
          node.getAttribute('data-state') === 'active' ||
          node.getAttribute('aria-pressed') === 'true' ||
          node.getAttribute('aria-current') === 'page' ||
          /\b(active|selected|checked|tab-active)\b/i.test(cls)) return true;
    }
    return false;
  };
  const matches = [...document.querySelectorAll('body *')]
    .filter(el => visible(el) && norm(el.innerText || el.textContent) === 'wall events');
  const candidates = matches.map(el => {
    let node = el;
    for (let i = 0; node && i < 5; i++, node = node.parentElement) {
      const cls = typeof node.className === 'string' ? node.className : '';
      if (node.matches('button,[role="tab"],[role="button"],a,[aria-controls]') || /tab/i.test(cls)) return node;
    }
    return el;
  }).filter((el, index, all) => all.indexOf(el) === index);
  const target = candidates.sort((a,b) => {
    const semantic = el => el.matches('button,[role="tab"],[role="button"],a,[aria-controls]') ? 0 : 1;
    return semantic(a) - semantic(b) ||
      (a.getBoundingClientRect().width * a.getBoundingClientRect().height) -
      (b.getBoundingClientRect().width * b.getBoundingClientRect().height);
  })[0];
  if (!target) return {tab_found:false, clicked:false, selected_hint:false, target:""};
  const selected = activeHint(target);
  if (!selected) target.click();
  return {
    tab_found:true,
    clicked:!selected,
    selected_hint:selected,
    target:String(target.tagName || '') + "." + String(target.className || '').slice(0,100)
  };
})()""";


_WALL_EVENTS_READ_SCRIPT = r"""(()=> {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  };
  const status = /\b(placed|filled|pulled)\b/i;
  const timeLike = /(?:\b\d{1,2}:\d{2}(?::\d{2})?\b|\b\d{4}[-/]\d{1,2}[-/]\d{1,2}\b)/;
  const rowSelectors = 'tr,[role="row"],[data-row-key],[class*="row"],[class*="item"],li';
  const candidates = [...document.querySelectorAll(rowSelectors)];
  const add = node => { if (node && !candidates.includes(node)) candidates.push(node); };
  // Some React/virtualized tables do not expose a semantic row class.
  const statusLeaves = [...document.querySelectorAll('body *')].filter(el => {
    if (!visible(el)) return false;
    const text = String(el.innerText || el.textContent || '').replace(/\s+/g,' ').trim();
    if (!text || text.length > 220 || !status.test(text)) return false;
    return ![...el.children].some(child => status.test(String(child.innerText || child.textContent || '')));
  });
  for (const leaf of statusLeaves) {
    let node = leaf;
    for (let depth = 0; node && depth < 7; depth++, node = node.parentElement) {
      const text = String(node.innerText || node.textContent || '').replace(/\s+/g,' ').trim();
      if (!text || text.length > 500) break;
      const cells = [...node.querySelectorAll('td,[role="cell"],[role="gridcell"],[class*="cell"]')];
      const cls = typeof node.className === 'string' ? node.className : '';
      const rowLike = node.tagName === 'TR' || node.getAttribute('role') === 'row' ||
        /row|item/i.test(cls) || cells.length >= 2 ||
        (timeLike.test(text) && /\b(bid|ask)\b/i.test(text) && text.length > 20);
      if (rowLike && status.test(text)) { add(node); break; }
    }
  }

  // Keep the same top-to-bottom order as the visible CoinGlass table.
  candidates.sort((a,b) => {
    const position = a.compareDocumentPosition(b);
    if (position & Node.DOCUMENT_POSITION_FOLLOWING) return -1;
    if (position & Node.DOCUMENT_POSITION_PRECEDING) return 1;
    return 0;
  });
  const rows = [];
  const seen = new Set();
  for (const node of candidates) {
    if (!visible(node)) continue;
    const text = String(node.innerText || node.textContent || '').replace(/\s+/g,' ').trim();
    if (!text || text.length > 500 || !status.test(text)) continue;
    // Keep the most specific row candidate, not its containing table/panel.
    if ([...node.querySelectorAll(rowSelectors)].some(child => {
      const childText = String(child.innerText || child.textContent || '').replace(/\s+/g,' ').trim();
      return childText && childText.length < text.length && status.test(childText);
    })) continue;
    if (seen.has(text)) continue;
    let cells = [...node.querySelectorAll('td,[role="cell"],[role="gridcell"],[class*="cell"]')]
      .map(cell => String(cell.innerText || cell.textContent || '').replace(/\s+/g,' ').trim())
      .filter(Boolean);
    if (cells.length < 2) {
      cells = [...node.children].map(child =>
        String(child.innerText || child.textContent || '').replace(/\s+/g,' ').trim()
      ).filter(Boolean);
    }
    if (cells.length < 2) cells = text.split(/\s{2,}|\n/).map(x => x.trim()).filter(Boolean);

    // Exclude the Placed/Pulled/Filled legend: real rows need a timestamp,
    // Bid/Ask side, and numeric event detail outside the timestamp itself.
    if (!timeLike.test(text) || !/\b(bid|ask)\b/i.test(text)) continue;
    const detail = (cells.length ? cells.join(' ') : text)
      .replace(/\b\d{4}[-/]\d{1,2}[-/]\d{1,2}(?:[ T]\d{1,2}:\d{2}(?::\d{2})?)?\b/g, ' ')
      .replace(/\b\d{1,2}:\d{2}(?::\d{2})?\b/g, ' ')
      .replace(/\b(placed|filled|pulled|bid|ask)\b/ig, ' ');
    if (!/\d/.test(detail)) continue;

    seen.add(text);
    rows.push({text, cells:cells.slice(0,12)});
  }

  const tabMatches = [...document.querySelectorAll('body *')]
    .filter(el => visible(el) && String(el.innerText || el.textContent || '').replace(/\s+/g,' ').trim().toLowerCase() === 'wall events');
  const active = tabMatches.some(el => {
    let node = el;
    for (let i=0; node && i<5; i++, node=node.parentElement) {
      const cls = typeof node.className === 'string' ? node.className : '';
      if (node.getAttribute('aria-selected') === 'true' ||
          node.getAttribute('data-state') === 'active' ||
          node.getAttribute('aria-pressed') === 'true' ||
          node.getAttribute('aria-current') === 'page' ||
          /\b(active|selected|checked|tab-active)\b/i.test(cls)) return true;
    }
    return false;
  });
  return {
    tab_selected:active,
    row_candidate_count:rows.length,
    rows:rows.slice(0,50),
    body_has_wall_events:normBodyHasWallEvents()
  };
  function normBodyHasWallEvents() {
    return String(document.body ? document.body.innerText : '').toLowerCase().includes('wall events');
  }
})()""";



class CoinGlassBrowserFeed:
    """Read visible CoinGlass summary cards and the official Wall events tab."""
    def __init__(self, debug_port=DEBUG_PORT):
        self.debug_port = int(debug_port)
        self._lock = threading.Lock()
        self._process = None
        self._cdp = None
        self._error = None
        self._ws_frames = 0
        self._ws_urls = set()

    def _debug_json(self, path, timeout=1.5):
        request = Request(
            "http://%s:%d%s" % (DEBUG_HOST, self.debug_port, path),
            headers={"User-Agent": "BTC-Liquidity-Hunter/1.0"},
        )
        with urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))

    @staticmethod
    def _browser_path():
        # An explicit path always wins; expand Windows environment variables and
        # accept paths pasted with surrounding quotes from browser shortcuts.
        configured = os.path.expandvars(
            os.path.expanduser(os.environ.get("COINGLASS_BROWSER_PATH", "").strip().strip('"'))
        )
        candidates = [
            configured,
            shutil.which("chrome"),
            shutil.which("msedge"),
            shutil.which("chromium"),
            shutil.which("chromium-browser"),
        ]
        roots = (
            os.environ.get("PROGRAMFILES", "C:\\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", "C:\\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        )
        for root in roots:
            if not root:
                continue
            candidates.extend((
                os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                # Chromium builds generally ship as chrome.exe; some portable
                # packages expose chromium.exe instead.
                os.path.join(root, "Chromium", "Application", "chrome.exe"),
                os.path.join(root, "Chromium", "Application", "chromium.exe"),
                os.path.join(root, "Chromium", "chrome.exe"),
                os.path.join(root, "Chromium", "chromium.exe"),
                os.path.join(root, "Programs", "Chromium", "Application", "chrome.exe"),
                os.path.join(root, "Programs", "Chromium", "Application", "chromium.exe"),
            ))
        seen = set()
        for path in candidates:
            if not path:
                continue
            normalized = os.path.normcase(os.path.abspath(path))
            if normalized in seen:
                continue
            seen.add(normalized)
            if os.path.isfile(path):
                return path
        return None

    def _launch_browser(self):
        path = self._browser_path()
        if not path:
            raise RuntimeError("Không tìm thấy Chrome/Edge/Chromium. Cài trình duyệt hoặc đặt COINGLASS_BROWSER_PATH trỏ tới file .exe.")
        local = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        profile = os.path.join(local, "BTC_Liquidity_Hunter", "coinglass_browser_profile")
        os.makedirs(profile, exist_ok=True)
        args = [
            path, "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=%d" % self.debug_port,
            "--remote-allow-origins=*", "--no-first-run", "--no-default-browser-check",
            "--user-data-dir=" + profile, "--new-window", COINGLASS_URL,
        ]
        creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
        self._process = subprocess.Popen(
            args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, creationflags=creationflags,
        )

    def _find_page_target(self):
        targets = self._debug_json("/json/list")
        pages = [item for item in targets if item.get("type") == "page"]
        for item in pages:
            if "coinglass.com/LiquidityHeatmap/BTC" in item.get("url", ""):
                return item
        for item in pages:
            if "coinglass.com" in item.get("url", ""):
                return item
        return pages[0] if pages else None

    def _ensure_connected(self):
        if self._cdp is not None and self._cdp.alive:
            return
        if self._cdp is not None:
            self._cdp.close()
            self._cdp = None
        try:
            self._debug_json("/json/version")
        except Exception:
            self._launch_browser()
            deadline = time.time() + 20
            while time.time() < deadline:
                try:
                    self._debug_json("/json/version")
                    break
                except Exception:
                    time.sleep(0.4)
            else:
                raise RuntimeError("Chrome/Edge không mở được cổng DevTools cục bộ.")

        target, deadline = None, time.time() + 15
        while time.time() < deadline:
            try:
                target = self._find_page_target()
                if target:
                    break
            except Exception:
                pass
            time.sleep(0.4)
        if not target:
            raise RuntimeError("Không tìm thấy tab CoinGlass trong Chrome/Edge.")
        websocket_url = target.get("webSocketDebuggerUrl", "")
        if not websocket_url:
            raise RuntimeError("Tab trình duyệt không cung cấp DevTools WebSocket.")
        self._cdp = _CDPPage(websocket_url)
        self._cdp.command("Page.enable")
        self._cdp.command("Runtime.enable")
        self._cdp.command("Network.enable", {"maxTotalBufferSize": 1_000_000})
        if "coinglass.com/LiquidityHeatmap/BTC" not in target.get("url", ""):
            self._cdp.command("Page.navigate", {"url": COINGLASS_URL})

    def open_page(self):
        with self._lock:
            try:
                self._ensure_connected()
                result = self._cdp.command("Runtime.evaluate", {
                    "expression": "location.href", "returnByValue": True,
                })
                return {"ok": True, "url": result.get("result", {}).get("value", COINGLASS_URL)}
            except Exception as exc:
                self._error = str(exc)
                return {"ok": False, "error": self._error}

    def snapshot(self):
        """Return visible page metrics; an empty/loading page stays unavailable."""
        with self._lock:
            now_ms = int(time.time() * 1000)
            try:
                self._ensure_connected()
                while True:
                    try:
                        event = self._cdp.events.get_nowait()
                    except queue.Empty:
                        break
                    method, params = event.get("method", ""), event.get("params", {})
                    if method == "Network.webSocketCreated":
                        self._ws_urls.add(str(params.get("url", "")))
                    elif method == "Network.webSocketFrameReceived":
                        self._ws_frames += 1
                    elif method == "__transport_error__":
                        self._error = event.get("message", "DevTools connection lost")
                evaluated = self._cdp.command("Runtime.evaluate", {
                    "expression": "document.body ? document.body.innerText : ''",
                    "returnByValue": True, "awaitPromise": False,
                }, timeout=10)
                remote = evaluated.get("result", {})
                body = remote.get("value", "") if isinstance(remote, dict) else ""
                metrics = parse_visible_summary(body)
                self._error = None if metrics.get("available") else (
                    "Trang đã mở nhưng chưa đọc được các thẻ số liệu; kiểm tra đăng nhập/kết nối hoặc chờ CoinGlass tải xong."
                )
                return {
                    **metrics, "connected": True, "as_of_ms": now_ms,
                    "source": "CoinGlass visible page summary", "page_url": COINGLASS_URL,
                    "websocket_frame_count": self._ws_frames,
                    "websocket_connections": len(self._ws_urls),
                    "detail": "Đọc các thẻ số liệu hiển thị; Wall events chính thức được đọc riêng từ tab hiển thị khi có dòng sự kiện.",
                    "error": self._error,
                }
            except Exception as exc:
                self._error = str(exc)
                return {
                    "available": False, "connected": False, "as_of_ms": now_ms,
                    "source": "CoinGlass browser", "page_url": COINGLASS_URL,
                    "websocket_frame_count": self._ws_frames,
                    "websocket_connections": len(self._ws_urls), "error": self._error,
                }


    def wall_events_snapshot(self):
        """Select the visible CoinGlass Wall events tab and read its rendered rows."""
        with self._lock:
            now_ms = int(time.time() * 1000)
            try:
                self._ensure_connected()
                click_result = self._cdp.command("Runtime.evaluate", {
                    "expression": _WALL_EVENTS_CLICK_SCRIPT,
                    "returnByValue": True,
                }, timeout=10)
                click_value = click_result.get("result", {}).get("value", {})
                if not isinstance(click_value, dict) or not click_value.get("tab_found"):
                    return parse_visible_wall_events({
                        "tab_found": False, "tab_selected": False, "rows": [],
                        "error": "Không tìm thấy control Wall events trong DOM hiện tại.",
                    })

                read_value = {}
                # CoinGlass renders the table asynchronously after tab selection.
                for attempt in range(8):
                    read_result = self._cdp.command("Runtime.evaluate", {
                        "expression": _WALL_EVENTS_READ_SCRIPT,
                        "returnByValue": True,
                    }, timeout=10)
                    value = read_result.get("result", {}).get("value", {})
                    read_value = value if isinstance(value, dict) else {}
                    if read_value.get("rows") or read_value.get("tab_selected"):
                        break
                    time.sleep(0.35)

                rows = read_value.get("rows", [])
                # A click plus rows rendered in the same panel is sufficient confirmation
                # when the site does not expose aria-selected or an active CSS class.
                selected = bool(read_value.get("tab_selected") or
                                click_value.get("selected_hint") or
                                click_value.get("clicked"))
                payload = {
                    "tab_found": True,
                    "tab_selected": selected,
                    "rows": rows if selected else [],
                    "error": None if selected else
                        "Đã thấy tab nhưng chưa xác minh được trạng thái chọn; không lấy dữ liệu từ tab khác.",
                    "debug": {
                        "clicked": bool(click_value.get("clicked")),
                        "target": click_value.get("target", ""),
                        "row_candidate_count": read_value.get("row_candidate_count", 0),
                        "body_has_wall_events": read_value.get("body_has_wall_events", False),
                    },
                }
                parsed = parse_visible_wall_events(payload)
                parsed["as_of_ms"] = now_ms
                parsed["debug"] = payload["debug"]
                if selected and not rows:
                    parsed["error"] = "Tab Wall events đã chọn nhưng DOM không trả về dòng Placed/Filled/Pulled."
                return parsed
            except Exception as exc:
                return {
                    "available": False, "tab_found": False, "tab_selected": False,
                    "events": [], "source": "CoinGlass visible Wall events tab",
                    "as_of_ms": now_ms, "error": str(exc),
                }
    def close_connection(self):
        with self._lock:
            if self._cdp is not None:
                self._cdp.close()
                self._cdp = None
