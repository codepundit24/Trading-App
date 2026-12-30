import asyncio
import random
import feedparser
import json,os,urllib.request
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

app = FastAPI(title="BANKNIFTY Custom Trading Terminal")
CONFIG_PATH = os.path.join(os.path.dirname(__file__),"app_config.json")


VALID_CANDLE_EXIT_MODES = {"OFF", "EMA9_ONLY", "STRICT_EMA_BARS"}
candle_exit_mode = "STRICT_EMA_BARS"
candle_exit_max_bars = 8

def load_app_config()->dict:
    default_cfg = {
        "data_mode": "SIMULATED",
        "broker_api_url": "",
        "broker_symbol": "NSE:NIFTYBANK-INDEX",
        "broker_token": "",
        "initial_capital": 500000.0
    }
    try:
        with open(CONFIG_PATH,"r",encoding="utf-8") as f:
           return {**default_cfg, **json.load(f)}
    except Exception:
        return default_cfg

def get_next_banknifty_price(last_price: float) -> float:
    cfg = load_app_config()  # Har tick par app_config.json se latest setting padhega
    if cfg.get("data_mode") == "LIVE_API" and cfg.get("broker_api_url"):
        try:
            url = f"{cfg['broker_api_url']}?symbols={cfg['broker_symbol']}"
            req = urllib.request.Request(
                url,
                headers={"Authorization": cfg["broker_token"]}
            )
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                data = json.loads(resp.read().decode())
                # Fyers / standard broker JSON format:
                live_ltp = float(data["d"][0]["v"]["lp"])
                return round(live_ltp, 2)
        except Exception as e:
            print(f"Live API Error: {e}")
            return last_price

    # Simulated (Fake) mode
    return round(last_price + random.uniform(-16.0, 16.0), 2)


# --- Account & Risk Guardrail State ---
INITIAL_CAPITAL = 500000.0
available_margin = INITIAL_CAPITAL
max_daily_loss = 2000.0
trading_locked = False
trailing_sl_enabled = True
auto_trend_trade = False
last_auto_signal = None

# --- Market & Timeframe State ---
SYMBOL = "BANKNIFTY"
TIMEFRAME_SECONDS = {"10s": 10, "1m": 60, "5m": 300, "15m": 900}
active_timeframe = "10s"

current_price = 52450.0
positions = []       # OPEN and CLOSED trades
pending_orders = []  # LIMIT orders waiting for trigger
candles_by_tf = {}
current_candle_by_tf = {}

# Curated Banking & Market News Feed
FALLBACK_NEWS = [
    {"time": "09:15", "tag": "RBI POLICY", "sentiment": "VOLATILE", "title": "RBI MPC liquidity stance in focus; PSU & Private bank stocks open with strong volume."},
    {"time": "10:05", "tag": "BANKNIFTY", "sentiment": "BULLISH", "title": "HDFC Bank and ICICI Bank lead index recovery above key intraday moving averages."}
]

RSS_FEEDS = [
    ("ET MARKETS", "https://economictimes.indiatimes.com/markets/rssfeeds/1977021501.cms"),
    ("LIVEMINT", "https://www.livemint.com/rss/markets")
]

def detect_sentiment(headline: str) -> str:
    h = headline.lower()
    bullish_words = ["surge", "rally", "gain", "jump", "high", "bull", "up", "rise", "profit", "growth", "buy", "strong"]
    bearish_words = ["fall", "drop", "crash", "slump", "low", "bear", "down", "loss", "weak", "sell", "warn", "inflation"]
    if any(w in h for w in bullish_words):
        return "BULLISH"
    if any(w in h for w in bearish_words):
        return "BEARISH"
    return "VOLATILE"

def fetch_live_market_news():
    items = []
    for tag, url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in feed.entries[:6]:
                title = entry.get("title", "").strip()
                if not title:
                    continue
                pub = entry.get("published", "")
                time_str = pub[17:22] if len(pub) >= 22 else datetime.now().strftime("%H:%M")
                items.append({
                    "time": time_str,
                    "tag": tag,
                    "sentiment": detect_sentiment(title),
                    "title": title
                })
        except Exception:
            continue
    return items if items else FALLBACK_NEWS

def calculate_ema(prices: list[float], period: int) -> list[float]:
    if not prices:
        return []
    k = 2 / (period + 1)
    ema_values = [prices[0]]
    for price in prices[1:]:
        ema_values.append(round(price * k + ema_values[-1] * (1 - k), 2))
    return ema_values

def calculate_rsi(prices: list[float], period: int = 14) -> float:
    if len(prices) < period + 1:
        return 50.0
    gains, losses = [], []
    for i in range(1, len(prices)):
        diff = prices[i] - prices[i - 1]
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return round(100 - (100 / (1 + rs)), 1)

def init_all_timeframes():
    global current_price
    now_ts = int(datetime.now().timestamp())
    base_price = 52400.0

    for tf, sec in TIMEFRAME_SECONDS.items():
        now_bucket = (now_ts // sec) * sec
        tf_candles = []
        p = base_price
        for i in range(45, 0, -1):
            t = now_bucket - (i * sec)
            o = round(p, 2)
            c = round(o + random.uniform(-28.0, 30.0), 2)
            h = round(max(o, c) + random.uniform(4.0, 15.0), 2)
            l = round(min(o, c) - random.uniform(4.0, 15.0), 2)
            tf_candles.append({"time": t, "open": o, "high": h, "low": l, "close": c})
            p = c
        candles_by_tf[tf] = tf_candles
        current_candle_by_tf[tf] = {
            "time": now_bucket, "open": p, "high": p, "low": p, "close": p
        }
        if tf == "10s":
            current_price = p

init_all_timeframes()

def get_tf_snapshot(tf: str):
    all_c = candles_by_tf[tf] + [current_candle_by_tf[tf]]
    closes = [c["close"] for c in all_c]
    times = [c["time"] for c in all_c]

    ema9 = calculate_ema(closes, 9)
    ema20 = calculate_ema(closes, 20)
    rsi = calculate_rsi(closes, 14)

    latest_c = closes[-1]
    e9, e20 = ema9[-1], ema20[-1]

    if rsi >= 72:
        trend, color = "OVERBOUGHT", "#FFB74D"
    elif rsi <= 28:
        trend, color = "OVERSOLD", "#FFB74D"
    elif latest_c > e9 > e20 and rsi >= 52:
        trend, color = "STRONG UPTREND", "#089981"
    elif latest_c < e9 < e20 and rsi <= 48:
        trend, color = "STRONG DOWNTREND", "#F23645"
    else:
        trend, color = "SIDEWAYS", "#848E9C"

    return {
        "candles": all_c,
        "ema9_series": [{"time": t, "value": v} for t, v in zip(times, ema9)],
        "ema20_series": [{"time": t, "value": v} for t, v in zip(times, ema20)],
        "latest_ema9": e9,
        "latest_ema20": e20,
        "rsi": rsi,
        "trend": trend,
        "trend_color": color
    }

def calculate_margin_required(price: float, qty: int) -> float:
    # Approx 20% intraday leverage margin simulation
    return round((price * qty) * 0.20, 2)

def compute_journal_stats():
    closed = [p for p in positions if p["status"] == "CLOSED"]
    wins = [p for p in closed if p["pnl"] > 0]
    losses = [p for p in closed if p["pnl"] <= 0]
    total_realized = round(sum(p["pnl"] for p in closed), 2)
    win_rate = round((len(wins) / len(closed)) * 100, 1) if closed else 0.0
    avg_win = round(sum(p["pnl"] for p in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(p["pnl"] for p in losses) / len(losses), 2) if losses else 0.0

    return {
        "total_trades": len(closed),
        "win_rate": win_rate,
        "total_realized": total_realized,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "closed_trades": closed
    }

class OrderRequest(BaseModel):
    side: str
    order_type: str = "MARKET"  # "MARKET" or "LIMIT"
    limit_price: Optional[float] = None
    qty: int = 15
    sl_percent: float = 0.15
    target_percent: float = 0.30

class GuardrailUpdate(BaseModel):
    max_daily_loss: float

def execute_trade(side: str, entry: float, qty: int, sl_pct: float, tgt_pct: float, tag: str = "MANUAL"):
    global available_margin
    req_margin = calculate_margin_required(entry, qty)
    if req_margin > available_margin:
        return None, "Insufficient Margin"

    available_margin = round(available_margin - req_margin, 2)
    sl_dist = round(entry * (sl_pct / 100), 2)
    tgt_dist = round(entry * (tgt_pct / 100), 2)

    if side == "BUY":
        sl_price = round(entry - sl_dist, 2)
        target_price = round(entry + tgt_dist, 2)
    else:
        sl_price = round(entry + sl_dist, 2)
        target_price = round(entry - tgt_dist, 2)

    trade = {
        "id": len(positions) + len(pending_orders) + 1,
        "symbol": SYMBOL,
        "side": side,
        "qty": qty,
        "entry": entry,
        "sl": sl_price,
        "sl_dist": sl_dist,
        "target": target_price,
        "margin_used": req_margin,
        "tag": tag,
        "status": "OPEN",
        "exit_price": None,
        "exit_reason": None,
        "pnl": 0.0,
        "time": datetime.now().strftime("%H:%M:%S")
    }
    positions.insert(0, trade)
    return trade, None

@app.get("/", response_class=HTMLResponse)
async def serve_app():
    with open("index.html", "r", encoding="utf-8") as f:
        return f.read()

@app.get("/api/state")
def get_full_state(tf: str = "10s"):
    global active_timeframe
    if tf in TIMEFRAME_SECONDS:
        active_timeframe = tf
    snap = get_tf_snapshot(active_timeframe)
    return {
        "symbol": SYMBOL,
        "timeframe": active_timeframe,
        "price": current_price,
        "available_margin": available_margin,
        "initial_capital": INITIAL_CAPITAL,
        "max_daily_loss": max_daily_loss,
        "trading_locked": trading_locked,
        "trailing_sl": trailing_sl_enabled,
        "auto_trend": auto_trend_trade,
        "snapshot": snap,
        "positions": positions,
        "pending_orders": pending_orders,
        "journal": compute_journal_stats(),
        "news": fetch_live_market_news()
    }

@app.post("/api/place-order")
def place_order(req: OrderRequest):
    if trading_locked:
        return {"status": "ERROR", "message": "Daily Loss Limit Hit! Trading Locked."}

    side = req.side.upper()
    if req.order_type.upper() == "LIMIT" and req.limit_price:
        pending = {
            "id": len(positions) + len(pending_orders) + 1,
            "symbol": SYMBOL,
            "side": side,
            "qty": req.qty,
            "limit_price": round(req.limit_price, 2),
            "sl_percent": req.sl_percent,
            "target_percent": req.target_percent,
            "time": datetime.now().strftime("%H:%M:%S")
        }
        pending_orders.insert(0, pending)
        return {"status": "PENDING", "message": f"Limit {side} placed @ ₹{pending['limit_price']}"}

    trade, err = execute_trade(side, current_price, req.qty, req.sl_percent, req.target_percent, "MARKET")
    if err:
        return {"status": "ERROR", "message": err}
    return {"status": "SUCCESS", "order": trade}

@app.post("/api/cancel-pending/{order_id}")
def cancel_pending(order_id: int):
    global pending_orders
    pending_orders = [o for o in pending_orders if o["id"] != order_id]
    return {"status": "CANCELLED"}

def close_position_by_id(order_id: int, exit_price: float, reason: str) -> bool:
    global available_margin
    for p in positions:
        if p["id"] == order_id and p["status"] == "OPEN":
            p["status"] = "CLOSED"
            p["exit_price"] = round(exit_price, 2)
            p["exit_reason"] = reason
            diff = (exit_price - p["entry"]) if p["side"] == "BUY" else (p["entry"] - exit_price)
            p["pnl"] = round(diff * p["qty"], 2)
            available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)
            return True
    return False

@app.post("/api/close-order/{order_id}")
def manual_close(order_id: int):
    closed = close_position_by_id(order_id, current_price, "MANUAL EXIT")
    return {"status": "CLOSED" if closed else "NOT FOUND"}

@app.post("/api/guardrails")
def update_guardrails(payload: dict):
    global max_daily_loss, candle_exit_mode, candle_exit_max_bars

    if payload.get("max_daily_loss") is not None:
        max_daily_loss = abs(float(payload["max_daily_loss"]))

    if payload.get("candle_exit_mode") is not None:
        mode = str(payload["candle_exit_mode"]).upper()
        if mode in VALID_CANDLE_EXIT_MODES:
            candle_exit_mode = mode

    if payload.get("candle_exit_max_bars") is not None:
        bars = int(payload["candle_exit_max_bars"])
        candle_exit_max_bars = max(1, min(50, bars))

    return {
        "status": "OK",
        "max_daily_loss": max_daily_loss,
        "candle_exit_mode": candle_exit_mode,
        "candle_exit_max_bars": candle_exit_max_bars,
    }

@app.post("/api/toggle/{feature}")
def toggle_feature(feature: str):
    global trailing_sl_enabled, auto_trend_trade, trading_locked
    if feature == "tsl":
        trailing_sl_enabled = not trailing_sl_enabled
    elif feature == "autotrend":
        auto_trend_trade = not auto_trend_trade
    elif feature == "unlock":
        trading_locked = False
    return {"tsl": trailing_sl_enabled, "autotrend": auto_trend_trade, "locked": trading_locked}

def process_market_tick(price: float):
    global available_margin, trading_locked, pending_orders

    # 1. Check Pending Limit Orders
    remaining_pending = []
    for po in pending_orders:
        triggered = (po["side"] == "BUY" and price <= po["limit_price"]) or \
                    (po["side"] == "SELL" and price >= po["limit_price"])
        if triggered and not trading_locked:
            execute_trade(po["side"], po["limit_price"], po["qty"], po["sl_percent"], po["target_percent"], "LIMIT")
        else:
            remaining_pending.append(po)
    pending_orders = remaining_pending

    # 2. Evaluate Open Positions (Live P&L, Trailing SL, Auto SL/TGT)
    for p in positions:
        if p["status"] != "OPEN":
            continue

        diff = (price - p["entry"]) if p["side"] == "BUY" else (p["entry"] - price)
        p["pnl"] = round(diff * p["qty"], 2)

        # Trailing Stop-Loss Logic
        if trailing_sl_enabled:
            if p["side"] == "BUY":
                new_sl = round(price - p["sl_dist"], 2)
                if new_sl > p["sl"]:
                    p["sl"] = new_sl
            else:
                new_sl = round(price + p["sl_dist"], 2)
                if new_sl < p["sl"]:
                    p["sl"] = new_sl

        # Check SL / Target Hit
        if p["side"] == "BUY":
            if price <= p["sl"]:
                p["status"], p["exit_price"], p["exit_reason"] = "CLOSED", p["sl"], "SL / TSL HIT"
                p["pnl"] = round((p["sl"] - p["entry"]) * p["qty"], 2)
                available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)
            elif price >= p["target"]:
                p["status"], p["exit_price"], p["exit_reason"] = "CLOSED", p["target"], "TARGET HIT"
                p["pnl"] = round((p["target"] - p["entry"]) * p["qty"], 2)
                available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)
        else:
            if price >= p["sl"]:
                p["status"], p["exit_price"], p["exit_reason"] = "CLOSED", p["sl"], "SL / TSL HIT"
                p["pnl"] = round((p["entry"] - p["sl"]) * p["qty"], 2)
                available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)
            elif price <= p["target"]:
                p["status"], p["exit_price"], p["exit_reason"] = "CLOSED", p["target"], "TARGET HIT"
                p["pnl"] = round((p["entry"] - p["target"]) * p["qty"], 2)
                available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)

    # 3. Check Max Daily Loss Kill-Switch
    total_pnl = sum(p["pnl"] for p in positions)
    if total_pnl <= -max_daily_loss and not trading_locked:
        trading_locked = True
        for p in positions:
            if p["status"] == "OPEN":
                p["status"] = "CLOSED"
                p["exit_price"] = price
                p["exit_reason"] = "MAX LOSS LOCK"
                diff = (price - p["entry"]) if p["side"] == "BUY" else (p["entry"] - price)
                p["pnl"] = round(diff * p["qty"], 2)
                available_margin = round(available_margin + p["margin_used"] + p["pnl"], 2)

CANDLE_EXIT_MODE = "STRICT_EMA_BARS"  # Options: "OFF" | "EMA9_ONLY" | "STRICT_EMA_BARS"
CANDLE_EXIT_MAX_BARS = 8

def evaluate_candle_exit(
    pos: dict,
    candles: list[dict],
    ema9: float,
    mode: str = CANDLE_EXIT_MODE,
    max_bars: int = CANDLE_EXIT_MAX_BARS,
) -> str | None:
    if mode == "OFF" or len(candles) < 2:
        return None

    prev_c = candles[-2]
    curr_c = candles[-1]
    side = pos.get("side", "BUY")

    if side == "BUY":
        if curr_c["close"] < ema9:
            return "EXIT_EMA9_BREAK"
        if mode == "STRICT_EMA_BARS":
            bear_engulf = curr_c["close"] < curr_c["open"] and curr_c["close"] < prev_c["low"]
            if bear_engulf:
                return "EXIT_BEAR_CANDLE"
    else:
        if curr_c["close"] > ema9:
            return "EXIT_EMA9_BREAK"
        if mode == "STRICT_EMA_BARS":
            bull_engulf = curr_c["close"] > curr_c["open"] and curr_c["close"] > prev_c["high"]
            if bull_engulf:
                return "EXIT_BULL_CANDLE"

    if mode == "STRICT_EMA_BARS":
        bars_held = int(pos.get("bars_held", 0))
        if bars_held >= max_bars and float(pos.get("pnl", 0.0)) <= 0.0:
            return "EXIT_MAX_BARS"

    return None

@app.websocket("/ws/ticks")
async def websocket_ticks(websocket: WebSocket):
    await websocket.accept()
    global current_price, last_auto_signal
    try:
        while True:
            # BankNifty realistic tick movement (-18 to +18 points)
            current_price = get_next_banknifty_price(current_price)
            now_ts = int(datetime.now().timestamp())

            # Update candles for all timeframes
            for tf, sec in TIMEFRAME_SECONDS.items():
                bucket = (now_ts // sec) * sec
                cur_c = current_candle_by_tf[tf]
                if bucket > cur_c["time"]:
                    candles_by_tf[tf].append(cur_c.copy())
                    if len(candles_by_tf[tf]) > 200:
                        candles_by_tf[tf].pop(0)
                    current_candle_by_tf[tf] = {
                        "time": bucket, "open": current_price, "high": current_price, "low": current_price, "close": current_price
                    }
                    if tf == active_timeframe:
                        snap_tf = get_tf_snapshot(active_timeframe)
                        latest_ema9 = snap_tf["latest_ema9"]
                        mode = globals().get("candle_exit_mode", CANDLE_EXIT_MODE)
                        max_bars = int(globals().get("candle_exit_max_bars", CANDLE_EXIT_MAX_BARS))
                        for pos in list(positions):
                            if pos.get("status") != "OPEN":
                                continue
                            pos["bars_held"] = int(pos.get("bars_held", 0)) + 1
                            reason = evaluate_candle_exit(
                                pos=pos,
                                candles=candles_by_tf[active_timeframe],
                                ema9=latest_ema9,
                                mode=mode,
                                max_bars=max_bars,
                            )
                            if reason:
                                close_position_by_id(pos["id"], current_price, reason)
                else:
                    cur_c["high"] = round(max(cur_c["high"], current_price), 2)
                    cur_c["low"] = round(min(cur_c["low"], current_price), 2)
                    cur_c["close"] = current_price

            snap = get_tf_snapshot(active_timeframe)

            # Auto-Trend Execution if enabled
            open_count = sum(1 for p in positions if p["status"] == "OPEN")
            if auto_trend_trade and not trading_locked and open_count == 0:
                if snap["trend"] == "STRONG UPTREND" and last_auto_signal != "BUY":
                    execute_trade("BUY", current_price, 15, 0.15, 0.30, "AUTO-TREND")
                    last_auto_signal = "BUY"
                elif snap["trend"] == "STRONG DOWNTREND" and last_auto_signal != "SELL":
                    execute_trade("SELL", current_price, 15, 0.15, 0.30, "AUTO-TREND")
                    last_auto_signal = "SELL"

            process_market_tick(current_price)

            await websocket.send_json({
                "price": current_price,
                "timeframe": active_timeframe,
                "candle": current_candle_by_tf[active_timeframe],
                "ema9": {"time": current_candle_by_tf[active_timeframe]["time"], "value": snap["latest_ema9"]},
                "ema20": {"time": current_candle_by_tf[active_timeframe]["time"], "value": snap["latest_ema20"]},
                "rsi": snap["rsi"],
                "trend": snap["trend"],
                "trend_color": snap["trend_color"],
                "available_margin": available_margin,
                "trading_locked": trading_locked,
                "max_daily_loss": max_daily_loss,
                "candle_exit_mode": candle_exit_mode,
                "candle_exit_max_bars": candle_exit_max_bars,
                "positions": positions,
                "pending_orders": pending_orders,
                "journal": compute_journal_stats()
            })
            await asyncio.sleep(1)
    except WebSocketDisconnect:
        print("Client disconnected")