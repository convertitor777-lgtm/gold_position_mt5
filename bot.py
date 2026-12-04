import asyncio
from collections import deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import threading
import time
import urllib.request
from zoneinfo import ZoneInfo

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# ==========================================
# CONFIGURAZIONE PRINCIPALE
# ==========================================
TOKEN = os.environ.get("BOT_TOKEN", "9244098296:AAGYOA-nyviRpl8oW0AvCR-OaPI2nkSA5KU").strip()
PRIMARY_XAU_URL = os.environ.get("XAU_PRICE_URL", "https://api.gold-api.com/price/XAU").strip()
CURRENCY_XAU_URLS = [
    "https://cdn.jsdelivr.net/npm/@fawazahmed0/currency-api@latest/v1/currencies/xau.json",
    "https://latest.currency-api.pages.dev/v1/currencies/xau.json",
]

CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "60"))
GROUP_INTERVAL_SECONDS = int(os.environ.get("GROUP_INTERVAL_SECONDS", "300"))
TIMEZONE = ZoneInfo("Europe/Rome")
STATE_FILE = "bot_state.json"

DEFAULT_SL_POINTS = float(os.environ.get("SL_POINTS", "4.0"))
DEFAULT_TP_POINTS = float(os.environ.get("TP_POINTS", "6.0"))
FALLBACK_XAU_PRICE = float(os.environ.get("FALLBACK_XAU_PRICE", "0.0"))

live_ticks: deque[tuple[str, float]] = deque(maxlen=60)
state_lock = threading.Lock()

state = {
    "subscribed_chats": [],
    "known_groups": {},
    "selected_groups": [],
    "broadcast_text": None,
    "broadcast_active": False,
    "pro_format_enabled": True,
    "price_offset": 0.0,
    "sl_points": DEFAULT_SL_POINTS,
    "tp_points": DEFAULT_TP_POINTS,
    "total_group_sends": 0,
    "total_group_errors": 0,
    "last_group_send_time": "Mai",
}

waiting_for_text: bool = False
last_signal_signature: str | None = None


# ==========================================
# SERVER PORTA RENDER (SE WEB SERVICE)
# ==========================================
def start_health_server_if_web_service() -> None:
    port_str = os.environ.get("PORT", "").strip()
    if not port_str:
        return
    try:
        port = int(port_str)
    except ValueError:
        return

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(b"OK")

        def log_message(self, format, *args):
            return

    def _serve():
        try:
            server = HTTPServer(("0.0.0.0", port), HealthHandler)
            server.serve_forever()
        except Exception as exc:
            print(f"Avviso server porta {port}: {exc}", flush=True)

    threading.Thread(target=_serve, daemon=True).start()


# ==========================================
# SALVATAGGIO / CARICAMENTO STATO
# ==========================================
def load_state() -> None:
    with state_lock:
        if not os.path.exists(STATE_FILE):
            return
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                state.update(saved)
                state["price_offset"] = float(state.get("price_offset", 0.0))
                state["sl_points"] = float(state.get("sl_points", DEFAULT_SL_POINTS))
                state["tp_points"] = float(state.get("tp_points", DEFAULT_TP_POINTS))
        except Exception as exc:
            print(f"Avviso caricamento stato: {exc}", flush=True)


def save_state() -> None:
    with state_lock:
        try:
            with open(STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
        except Exception as exc:
            print(f"Avviso salvataggio stato: {exc}", flush=True)


def get_offset() -> float:
    with state_lock:
        return round(float(state.get("price_offset", 0.0)), 2)


def set_offset(new_offset: float) -> float:
    val = round(float(new_offset), 2)
    with state_lock:
        state["price_offset"] = val
    save_state()
    print(f"[OFFSET] Impostato a {val:+.2f}", flush=True)
    return val


# ==========================================
# LETTURA PREZZO SPOT LIVE
# ==========================================
def _http_get_text(url: str, add_cache_bust: bool = True) -> str:
    if add_cache_bust:
        sep = "&" if "?" in url else "?"
        target_url = f"{url}{sep}_t={int(time.time() * 1000)}"
    else:
        target_url = url

    req = urllib.request.Request(
        target_url,
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Cache-Control": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return resp.read().decode("utf-8", errors="ignore").strip()


def _extract_gold_price(obj, depth: int = 0) -> float | None:
    if depth > 4 or obj is None:
        return None
    if isinstance(obj, (int, float)):
        val = float(obj)
        return val if 500 < val < 20000 else None
    if isinstance(obj, dict):
        for key in ("price", "last", "close", "xau_usd", "xauusd", "xauPrice", "bid", "ask", "value"):
            if key in obj and obj[key] is not None:
                try:
                    val = float(obj[key])
                    if 500 < val < 20000:
                        return val
                except (TypeError, ValueError):
                    pass
        for v in obj.values():
            found = _extract_gold_price(v, depth + 1)
            if found is not None:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _extract_gold_price(item, depth + 1)
            if found is not None:
                return found
    return None


def fetch_raw_spot_xau() -> tuple[float | None, str]:
    if PRIMARY_XAU_URL:
        for attempt in range(2):
            try:
                raw = _http_get_text(PRIMARY_XAU_URL, add_cache_bust=True)
                data = json.loads(raw)
                val = _extract_gold_price(data)
                if val is not None:
                    return round(val, 2), "XAU/USD Live Primary"
            except Exception as exc:
                print(f"Feed primario tentativo {attempt + 1}: {exc}", flush=True)
                time.sleep(0.3)

    for idx, fx_url in enumerate(CURRENCY_XAU_URLS, start=1):
        try:
            raw = _http_get_text(fx_url, add_cache_bust=False)
            data = json.loads(raw)
            if isinstance(data, dict):
                xau_block = data.get("xau")
                if isinstance(xau_block, dict) and "usd" in xau_block:
                    val = float(xau_block["usd"])
                    if 500 < val < 20000:
                        return round(val, 2), f"XAU/USD Live FX #{idx}"
        except Exception as exc:
            print(f"Errore feed FX #{idx}: {exc}", flush=True)

    if FALLBACK_XAU_PRICE > 500:
        return round(FALLBACK_XAU_PRICE, 2), "XAU/USD Manual Fallback"

    return None, "OFFLINE"


def compute_ema(values: list[float], period: int) -> float:
    if not values:
        return 0.0
    k = 2 / (period + 1)
    ema = values[0]
    for price in values[1:]:
        ema = (price * k) + (ema * (1 - k))
    return ema


def compute_rsi(values: list[float], period: int = 14) -> float:
    if len(values) < 2:
        return 0.0
    subset = values[-(period + 1):]
    gains = []
    losses = []
    for i in range(1, len(subset)):
        diff = subset[i] - subset[i - 1]
        if diff >= 0:
            gains.append(diff)
            losses.append(0.0)
        else:
            gains.append(0.0)
            losses.append(abs(diff))
    if not gains:
        return 0.0
    avg_gain = sum(gains) / len(gains)
    avg_loss = sum(losses) / len(losses)
    if avg_loss == 0:
        return 25.0 if avg_gain > 0 else 0.0
    rs = avg_gain / avg_loss
    rsi_standard = 100 - (100 / (1 + rs))
    return round(rsi_standard - 50.0, 1)


def get_live_market_snapshot() -> dict | None:
    raw_price, source = fetch_raw_spot_xau()
    if raw_price is None:
        return None

    now_rome = datetime.now(TIMEZONE)
    now_str = now_rome.strftime("%H:%M:%S")
    full_time_str = now_rome.strftime("%d/%m/%Y %H:%M:%S")

    offset = get_offset()
    live_price = round(raw_price + offset, 2)

    live_ticks.append((now_str, live_price))
    prices = [p for _, p in live_ticks]

    ema_fast = round(compute_ema(prices[-15:], 5), 2)
    ema_slow = round(compute_ema(prices[-30:], 13), 2)
    rsi_val = compute_rsi(prices, 14)

    prev_price = prices[-2] if len(prices) >= 2 else live_price
    delta_tick = round(live_price - prev_price, 2)

    if delta_tick > 0 or ema_fast > ema_slow:
        signal = "BUY"
    elif delta_tick < 0 or ema_fast < ema_slow:
        signal = "SELL"
    else:
        signal = "BUY"

    with state_lock:
        sl_pts = float(state.get("sl_points", DEFAULT_SL_POINTS))
        tp_pts = float(state.get("tp_points", DEFAULT_TP_POINTS))

    if signal == "BUY":
        sl = round(live_price - sl_pts, 2)
        tp = round(live_price + tp_pts, 2)
        trend = "RIALZISTA 📈"
    else:
        sl = round(live_price + sl_pts, 2)
        tp = round(live_price - tp_pts, 2)
        trend = "RIBASSISTA 📉"

    rr = round(tp_pts / sl_pts, 2) if sl_pts > 0 else 1.5

    return {
        "signal": signal,
        "symbol": "XAU/USD",
        "source": source,
        "raw_price": round(raw_price, 2),
        "offset": offset,
        "entry": live_price,
        "sl": sl,
        "tp": tp,
        "sl_pts": sl_pts,
        "tp_pts": tp_pts,
        "rr": rr,
        "ema_fast": ema_fast,
        "ema_slow": ema_slow,
        "rsi": rsi_val,
        "delta_tick": delta_tick,
        "trend": trend,
        "timestamp": full_time_str,
        "ticks_count": len(prices),
    }


# ==========================================
# FORMATTAZIONE MESSAGGI E TASTIERE
# ==========================================
def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("⚡ Segnale Live Ora", callback_data="cmd_scan"),
                InlineKeyboardButton("💵 Prezzo MT5 Live", callback_data="cmd_price"),
            ],
            [
                InlineKeyboardButton("🎯 Calibra con MT5", callback_data="cmd_sync_help"),
                InlineKeyboardButton("📈 Statistiche", callback_data="cmd_stats"),
            ],
            [
                InlineKeyboardButton("▶️ Attiva Loop 1m", callback_data="cmd_start"),
                InlineKeyboardButton("⏸️ Pausa Loop 1m", callback_data="cmd_stop"),
            ],
            [
                InlineKeyboardButton("📣 Gruppi (5m)", callback_data="cmd_panel"),
                InlineKeyboardButton("❓ Comandi", callback_data="cmd_help"),
            ],
        ]
    )


def build_selector_keyboard() -> InlineKeyboardMarkup:
    with state_lock:
        known_groups: dict = dict(state["known_groups"])
        selected_groups: set = set(state["selected_groups"])
        broadcast_active: bool = bool(state["broadcast_active"])
        pro_format_enabled: bool = bool(state["pro_format_enabled"])

    rows = []
    for gid_str, title in known_groups.items():
        checked = "✅ " if gid_str in selected_groups else "⬜ "
        rows.append([InlineKeyboardButton(f"{checked}{title}", callback_data=f"toggle_{gid_str}")])

    if known_groups:
        rows.append(
            [
                InlineKeyboardButton("✅ Tutti", callback_data="select_all"),
                InlineKeyboardButton("⬜ Nessuno", callback_data="select_none"),
            ]
        )

    fmt_label = "✨ Formato Pro: ON" if pro_format_enabled else "📝 Formato Pro: OFF"
    status_label = "⏹️ Ferma invio (5m)" if broadcast_active else "▶️ Avvia invio (5m)"
    rows.append(
        [
            InlineKeyboardButton("✍️ Scrivi testo", callback_data="set_text"),
            InlineKeyboardButton(fmt_label, callback_data="toggle_pro_fmt"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton(status_label, callback_data="toggle_loop"),
            InlineKeyboardButton("📤 Invia Ora", callback_data="send_now_groups"),
        ]
    )
    rows.append(
        [
            InlineKeyboardButton("🗑️ Reset Lista", callback_data="reset_groups"),
            InlineKeyboardButton("⬅️ Menu Principale", callback_data="cmd_menu"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_panel_text() -> str:
    with state_lock:
        broadcast_text = state["broadcast_text"]
        preview = broadcast_text if broadcast_text else "Nessun testo impostato"
        stato = "ATTIVO (ogni 5 min) 🟢" if state["broadcast_active"] else "FERMO 🔴"
        fmt_stato = "ATTIVO ✨" if state["pro_format_enabled"] else "TESTO PURO 📝"
        sel_count = len(state["selected_groups"])
        tot_count = len(state["known_groups"])
        sends = state["total_group_sends"]
        errs = state["total_group_errors"]
        last_send = state["last_group_send_time"]

    return (
        f"📣 Pannello Invio Gruppi PRO\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Stato: {stato}\n"
        f"• Gruppi selezionati: {sel_count}/{tot_count}\n"
        f"• Intervallo: {GROUP_INTERVAL_SECONDS}s (5 min)\n"
        f"• Formato messaggio: {fmt_stato}\n"
        f"• Invii riusciti: {sends} | Errori: {errs}\n"
        f"• Ultimo invio: {last_send}\n"
        f"• Testo attuale:\n{preview}"
    )


def format_signal_message(data: dict) -> str:
    icon = "🟢" if data["signal"] == "BUY" else "🔴"
    return (
        f"{icon} *SEGNALE LIVE {data['signal']} — XAU/USD*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Ingresso MT5:* `{data['entry']:.2f}`\n"
        f"🌐 *Grezzo Feed:* `{data['raw_price']:.2f}` (Offset `{data['offset']:+.2f}`)\n"
        f"🛑 *Stop Loss (SL):* `{data['sl']:.2f}` (`-{data['sl_pts']:.1f} pt`)\n"
        f"✅ *Take Profit (TP):* `{data['tp']:.2f}` (`+{data['tp_pts']:.1f} pt`)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 *Trend:* {data['trend']} (`{data['delta_tick']:+.2f}`)\n"
        f"⚡ *EMA 5/13 Live:* `{data['ema_fast']:.2f}` / `{data['ema_slow']:.2f}`\n"
        f"📉 *RSI Live:* `{data['rsi']:.1f}` | *RR:* `1:{data['rr']}`\n"
        f"📡 *Fonte:* `{data['source']}`\n"
        f"🕒 *Ora Reale (IT):* `{data['timestamp']}`"
    )


def format_price_message(data: dict) -> str:
    return (
        f"💵 *QUOTAZIONE LIVE — XAU/USD*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Prezzo MT5 (allineato):* `{data['entry']:.2f}`\n"
        f"🌐 *Prezzo Grezzo Feed:* `{data['raw_price']:.2f}` (Offset `{data['offset']:+.2f}`)\n"
        f"📊 *Direzione:* {data['trend']} (`{data['delta_tick']:+.2f}`)\n"
        f"⚡ *EMA 5/13:* `{data['ema_fast']:.2f}` / `{data['ema_slow']:.2f}`\n"
        f"📉 *RSI Live:* `{data['rsi']:.1f}`\n"
        f"📡 *Fonte:* `{data['source']}`\n"
        f"🕒 *Ora Reale (IT):* `{data['timestamp']}`"
    )


def build_welcome_text() -> str:
    offset = get_offset()
    with state_lock:
        sl_p = state["sl_points"]
        tp_p = state["tp_points"]
    return (
        "🤖 *XAU/USD LIVE MT5 SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 *Feed:* `Multi-Fonte Live` + `Offset MT5`\n"
        f"🎯 *Offset Attivo:* `{offset:+.2f}` | *SL/TP:* `{sl_p}` / `{tp_p}` pt\n"
        f"🔄 *Loop Segnali:* ogni `{CHECK_SECONDS}s` | *Gruppi:* ogni `{GROUP_INTERVAL_SECONDS}s`\n\n"
        "💡 *Allineamento rapido:* Scrivi `/sync PREZZO_MT5` (es. `/sync 3761.00`) oppure `/offset +30.0`."
    )


def build_help_text() -> str:
    return (
        "📖 *COMANDI & FUNZIONI PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ `/scan` — Genera subito un segnale sul prezzo live\n"
        "💵 `/price` — Mostra prezzo grezzo feed, offset e prezzo MT5\n"
        "🎯 `/sync 3761.00` — Calcola e salva l'offset esatto su MT5\n"
        "📐 `/offset +30.0` — Imposta manualmente l'offset punti\n"
        "🛡️ `/risk 4.0 6.0` — Imposta punti Stop Loss e Take Profit\n"
        "📣 `/panel` — Apri pannello gruppi (invio ogni 5 min)\n"
        "📈 `/stats` — Stato sistema, tick raccolti e invii gruppi\n"
        "▶️ `/start` — Attiva segnali automatici ogni minuto\n"
        "⏸️ `/stop` — Metti in pausa i segnali automatici"
    )


def format_broadcast_payload(raw_text: str) -> str:
    with state_lock:
        pro_fmt = bool(state["pro_format_enabled"])
    if not pro_fmt:
        return raw_text
    now_str = datetime.now(TIMEZONE).strftime("%H:%M:%S")
    return f"📢 AGGIORNAMENTO ({now_str})\n━━━━━━━━━━━━━━━━━━━━\n{raw_text}"


async def push_to_selected_groups(bot) -> tuple[int, int]:
    with state_lock:
        broadcast_text = state["broadcast_text"]
        selected_groups = list(state["selected_groups"])
    if not broadcast_text or not selected_groups:
        return 0, 0

    payload = format_broadcast_payload(broadcast_text)
    sent_ok = 0
    sent_err = 0

    for gid_str in selected_groups:
        try:
            await bot.send_message(chat_id=int(gid_str), text=payload)
            sent_ok += 1
            with state_lock:
                state["total_group_sends"] += 1
        except Exception as exc:
            sent_err += 1
            with state_lock:
                state["total_group_errors"] += 1
            print(f"Errore invio al gruppo {gid_str}: {exc}", flush=True)

    if sent_ok > 0 or sent_err > 0:
        with state_lock:
            state["last_group_send_time"] = datetime.now(TIMEZONE).strftime("%H:%M:%S")
        save_state()
    return sent_ok, sent_err


# ==========================================
# HANDLER COMANDI
# ==========================================
async def track_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        gid_str = str(chat.id)
        title = chat.title or f"Gruppo {gid_str}"
        changed = False
        with state_lock:
            if state["known_groups"].get(gid_str) != title:
                state["known_groups"][gid_str] = title
                changed = True
        if changed:
            save_state()


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    cid = update.effective_chat.id
    with state_lock:
        if cid not in state["subscribed_chats"]:
            state["subscribed_chats"].append(cid)
    save_state()
    await update.message.reply_text(
        build_welcome_text(),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    cid = update.effective_chat.id
    with state_lock:
        if cid in state["subscribed_chats"]:
            state["subscribed_chats"].remove(cid)
    save_state()
    await update.message.reply_text(
        "⏸️ *Avvisi automatici messi in pausa.*",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            "🎯 *Calibrazione Automatica MT5*\n"
            "Guarda il prezzo attuale di XAU/USD su MT5 e scrivi:\n"
            "`/sync 3761.00` *(sostituendo con il numero che vedi su MT5)*",
            parse_mode="Markdown",
        )
        return
    try:
        mt5_price = float(context.args[0].replace(",", "."))
        raw_price, source = await asyncio.to_thread(fetch_raw_spot_xau)
        if raw_price is None:
            await update.message.reply_text("⚠️ Feed non raggiungibile ora, riprova tra qualche secondo.")
            return
        new_offset = set_offset(mt5_price - raw_price)
        aligned_price = round(raw_price + new_offset, 2)
        await update.message.reply_text(
            f"✅ *Calibrazione completata!*\n"
            f"• Fonte feed: `{source}`\n"
            f"• Prezzo grezzo feed: `{raw_price:.2f}`\n"
            f"• Prezzo MT5 inserito: `{mt5_price:.2f}`\n"
            f"• Nuovo offset salvato: `{new_offset:+.2f}`\n"
            f"• Prezzo allineato ora: `{aligned_price:.2f}`",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Inserisci un prezzo numerico valido, es. `/sync 3761.00`.", parse_mode="Markdown")


async def offset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            f"📐 Offset attuale: `{get_offset():+.2f}`\nUsa `/offset +30.0` oppure `/sync PREZZO_MT5`.",
            parse_mode="Markdown",
        )
        return
    try:
        new_val = set_offset(float(context.args[0].replace(",", ".")))
        await update.message.reply_text(
            f"✅ Offset aggiornato e salvato a `{new_val:+.2f}`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Inserisci un numero valido, es. `/offset +30.0`.", parse_mode="Markdown")


async def risk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if len(context.args) < 2:
        with state_lock:
            sl_p = state["sl_points"]
            tp_p = state["tp_points"]
        await update.message.reply_text(
            f"🛡️ *Impostazioni SL / TP attuali:*\n"
            f"• Stop Loss: `{sl_p} punti`\n"
            f"• Take Profit: `{tp_p} punti`\n\n"
            f"Per modificarli scrivi ad esempio:\n`/risk 4.0 6.0`",
            parse_mode="Markdown",
        )
        return
    try:
        sl_p = abs(float(context.args[0].replace(",", ".")))
        tp_p = abs(float(context.args[1].replace(",", ".")))
        if sl_p <= 0 or tp_p <= 0:
            raise ValueError
        with state_lock:
            state["sl_points"] = round(sl_p, 2)
            state["tp_points"] = round(tp_p, 2)
        save_state()
        await update.message.reply_text(
            f"✅ Parametri aggiornati: SL `{round(sl_p, 2)} pt` | TP `{round(tp_p, 2)} pt`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Usa due numeri positivi, es. `/risk 4.0 6.0`.", parse_mode="Markdown")


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    snap = await asyncio.to_thread(get_live_market_snapshot)
    if not snap:
        await update.message.reply_text(
            "⚠️ Feed spot temporaneamente non disponibile. Controlla i Logs su Render o imposta `FALLBACK_XAU_PRICE`.",
            reply_markup=main_keyboard(),
        )
        return
    await update.message.reply_text(
        format_price_message(snap),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    cid = update.effective_chat.id
    with state_lock:
        if cid not in state["subscribed_chats"]:
            state["subscribed_chats"].append(cid)
    save_state()
    snap = await asyncio.to_thread(get_live_market_snapshot)
    if not snap:
        await update.message.reply_text(
            "⚠️ Impossibile leggere il prezzo live in questo momento. Controlla i Logs su Render.",
            reply_markup=main_keyboard(),
        )
        return
    await update.message.reply_text(
        format_signal_message(snap),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


def _format_stats_message(chat_id: int) -> str:
    with state_lock:
        is_sub = chat_id in state["subscribed_chats"]
        off = float(state.get("price_offset", 0.0))
        sl_p = state.get("sl_points", DEFAULT_SL_POINTS)
        tp_p = state.get("tp_points", DEFAULT_TP_POINTS)
        loop_on = bool(state.get("broadcast_active", False))
        sel_c = len(state.get("selected_groups", []))
        tot_c = len(state.get("known_groups", {}))
        s_ok = state.get("total_group_sends", 0)
        s_err = state.get("total_group_errors", 0)
        last_t = state.get("last_group_send_time", "Mai")

    return (
        "📈 *STATO & TELEMETRIA BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Loop Segnali 1m:* {'ATTIVI ✅' if is_sub else 'IN PAUSA ⏸️'}\n"
        f"• *Tick live in memoria:* `{len(live_ticks)}/60`\n"
        f"• *Offset MT5:* `{off:+.2f}`\n"
        f"• *SL / TP:* `{sl_p} pt` / `{tp_p} pt`\n"
        f"• *Loop Gruppi (5m):* {'ATTIVO 🟢' if loop_on else 'FERMO 🔴'}\n"
        f"• *Gruppi:* `{sel_c}/{tot_c}`\n"
        f"• *Invii Gruppi:* `{s_ok}` OK | `{s_err}` Errori\n"
        f"• *Ultimo invio gruppi:* `{last_t}`"
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    await update.message.reply_text(
        _format_stats_message(update.effective_chat.id),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat or update.effective_chat.type != "private":
        return
    await update.message.reply_text(
        build_panel_text(),
        reply_markup=build_selector_keyboard(),
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        build_help_text(),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def handle_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global waiting_for_text
    if not update.message or not update.effective_chat or update.effective_chat.type != "private":
        return
    if not update.message.text:
        return

    if waiting_for_text:
        with state_lock:
            state["broadcast_text"] = update.message.text
        waiting_for_text = False
        save_state()
        await update.message.reply_text(
            "✅ Testo salvato! Seleziona i gruppi e premi Avvia invio (5m):",
            reply_markup=build_selector_keyboard(),
        )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global waiting_for_text
    query = update.callback_query
    if not query or not query.message or not update.effective_chat:
        return

    chat_id = update.effective_chat.id
    data = query.data or ""

    if data == "cmd_menu":
        await query.answer()
        await query.message.edit_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_panel":
        await query.answer()
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data.startswith("toggle_"):
        gid_str = data.replace("toggle_", "")
        with state_lock:
            selected = set(state["selected_groups"])
            if gid_str in selected:
                selected.discard(gid_str)
            else:
                selected.add(gid_str)
            state["selected_groups"] = list(selected)
        save_state()
        await query.answer("Gruppo aggiornato")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "select_all":
        with state_lock:
            state["selected_groups"] = list(state["known_groups"].keys())
        save_state()
        await query.answer("Tutti i gruppi selezionati")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "select_none":
        with state_lock:
            state["selected_groups"] = []
        save_state()
        await query.answer("Selezione svuotata")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_pro_fmt":
        with state_lock:
            state["pro_format_enabled"] = not bool(state["pro_format_enabled"])
        save_state()
        await query.answer("Formato aggiornato")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "reset_groups":
        with state_lock:
            state["broadcast_active"] = False
            state["known_groups"] = {}
            state["selected_groups"] = []
        save_state()
        await query.answer("Lista gruppi resettata")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "set_text":
        await query.answer()
        waiting_for_text = True
        await query.message.reply_text("✍️ Invia ora il messaggio che vuoi far ripetere ogni 5 minuti:")
    elif data == "send_now_groups":
        with state_lock:
            has_text = bool(state["broadcast_text"])
            has_groups = bool(state["selected_groups"])
        if not has_text:
            await query.answer("⚠️ Prima imposta un testo!", show_alert=True)
            return
        if not has_groups:
            await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
            return
        ok, err = await push_to_selected_groups(context.bot)
        await query.answer(f"📤 Inviato a {ok} gruppi (errori: {err})", show_alert=True)
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_loop":
        with state_lock:
            is_active = bool(state["broadcast_active"])
            has_text = bool(state["broadcast_text"])
            has_groups = bool(state["selected_groups"])

        if not is_active:
            if not has_text:
                await query.answer("⚠️ Prima imposta un testo con Scrivi testo!", show_alert=True)
                return
            if not has_groups:
                await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
                return
            with state_lock:
                state["broadcast_active"] = True
            save_state()
            ok, err = await push_to_selected_groups(context.bot)
            await query.answer(f"✅ Loop 5m avviato! Primo invio: {ok} OK, {err} err", show_alert=True)
        else:
            with state_lock:
                state["broadcast_active"] = False
            save_state()
            await query.answer("⏹️ Loop 5m fermato.", show_alert=True)

        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "cmd_sync_help":
        await query.answer()
        await query.message.reply_text(
            "🎯 *Come allineare con MT5:*\n"
            "Guarda il prezzo attuale di XAU/USD su MT5 e scrivi qui:\n"
            "`/sync 3761.00`\n"
            "oppure imposta direttamente lo scarto con:\n"
            "`/offset +30.0`",
            parse_mode="Markdown",
        )
    elif data == "cmd_start":
        await query.answer("Loop segnali 1m attivo")
        with state_lock:
            if chat_id not in state["subscribed_chats"]:
                state["subscribed_chats"].append(chat_id)
        save_state()
        await query.message.reply_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stop":
        await query.answer("Loop segnali 1m in pausa")
        with state_lock:
            if chat_id in state["subscribed_chats"]:
                state["subscribed_chats"].remove(chat_id)
        save_state()
        await query.message.reply_text(
            "⏸️ *Avvisi automatici messi in pausa.*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stats":
        await query.answer()
        await query.message.reply_text(
            _format_stats_message(chat_id),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_help":
        await query.answer()
        await query.message.reply_text(
            build_help_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_price":
        await query.answer("Lettura prezzo live...")
        snap = await asyncio.to_thread(get_live_market_snapshot)
        if not snap:
            await query.message.reply_text(
                "⚠️ Feed spot temporaneamente non disponibile. Controlla i Logs su Render.",
                reply_markup=main_keyboard(),
            )
            return
        await query.message.reply_text(
            format_price_message(snap),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_scan":
        await query.answer("Generazione segnale live...")
        with state_lock:
            if chat_id not in state["subscribed_chats"]:
                state["subscribed_chats"].append(chat_id)
        save_state()
        snap = await asyncio.to_thread(get_live_market_snapshot)
        if not snap:
            await query.message.reply_text(
                "⚠️ Impossibile generare segnale live ora. Controlla i Logs su Render.",
                reply_markup=main_keyboard(),
            )
            return
        await query.message.reply_text(
            format_signal_message(snap),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )


# ==========================================
# LOOP SEGNALI LIVE (1m) E GRUPPI (5m)
# ==========================================
async def scanner_loop(app) -> None:
    global last_signal_signature
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        with state_lock:
            subs = list(state["subscribed_chats"])
        if not subs:
            continue

        try:
            snap = await asyncio.to_thread(get_live_market_snapshot)
            if not snap:
                continue

            sig = f"{snap['signal']}_{snap['entry']}"
            if sig == last_signal_signature:
                continue

            last_signal_signature = sig
            msg = format_signal_message(snap)

            for cid in subs:
                try:
                    await app.bot.send_message(
                        chat_id=cid,
                        text=msg,
                        parse_mode="Markdown",
                        reply_markup=main_keyboard(),
                    )
                except Exception:
                    pass
        except Exception as exc:
            print(f"Errore loop scanner live: {exc}", flush=True)


async def broadcast_worker(app) -> None:
    while True:
        await asyncio.sleep(GROUP_INTERVAL_SECONDS)
        with state_lock:
            active = bool(state["broadcast_active"])
            has_text = bool(state["broadcast_text"])
            has_groups = bool(state["selected_groups"])
        if not active or not has_text or not has_groups:
            continue
        await push_to_selected_groups(app.bot)


async def post_init(app) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "▶️ Avvia bot e attiva loop segnali 1m"),
            BotCommand("scan", "⚡ Genera subito segnale sul prezzo live"),
            BotCommand("price", "💵 Prezzo grezzo, offset e prezzo MT5"),
            BotCommand("sync", "🎯 Calcola offset col prezzo MT5"),
            BotCommand("offset", "📐 Imposta offset manualmente"),
            BotCommand("risk", "🛡️ Imposta punti Stop Loss e Take Profit"),
            BotCommand("panel", "📣 Pannello gruppi (ogni 5m)"),
            BotCommand("stats", "📈 Telemetria e stato bot"),
            BotCommand("stop", "⏸️ Metti in pausa il loop segnali"),
            BotCommand("help", "❓ Guida comandi"),
        ]
    )
    asyncio.create_task(scanner_loop(app))
    asyncio.create_task(broadcast_worker(app))


def main() -> None:
    load_state()
    start_health_server_if_web_service()
    if not TOKEN:
        raise RuntimeError("Token Telegram mancante.")

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("sync", sync_cmd))
    app.add_handler(CommandHandler("offset", offset_cmd))
    app.add_handler(CommandHandler("risk", risk_cmd))
    app.add_handler(CommandHandler("panel", panel_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, track_groups))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_private_text))
    app.add_handler(CallbackQueryHandler(button_callback))

    print("Bot XAU/USD MT5 avviato e pronto!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
