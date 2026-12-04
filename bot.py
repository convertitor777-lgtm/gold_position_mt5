import asyncio
from collections import deque
from datetime import datetime
import json
import os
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
BACKUP_XAU_URL = "https://data-asg.goldprice.org/dbXRates/USD"

CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "60"))
GROUP_INTERVAL_SECONDS = int(os.environ.get("GROUP_INTERVAL_SECONDS", "300"))
TIMEZONE = ZoneInfo("Europe/Rome")
STATE_FILE = "bot_state.json"

# Parametri operativi MT5 (in punti XAU/USD)
DEFAULT_OFFSET = float(os.environ.get("PRICE_OFFSET", "0.0"))
DEFAULT_SL_POINTS = float(os.environ.get("SL_POINTS", "4.0"))
DEFAULT_TP_POINTS = float(os.environ.get("TP_POINTS", "6.0"))

# Memoria tick live (ultimi 60 rilevamenti)
live_ticks: deque[tuple[str, float]] = deque(maxlen=60)

# Stato persistente del bot
state = {
    "subscribed_chats": [],
    "known_groups": {},
    "selected_groups": [],
    "broadcast_text": None,
    "broadcast_active": False,
    "pro_format_enabled": True,
    "price_offset": DEFAULT_OFFSET,
    "sl_points": DEFAULT_SL_POINTS,
    "tp_points": DEFAULT_TP_POINTS,
    "total_group_sends": 0,
    "total_group_errors": 0,
    "last_group_send_time": "Mai",
}

waiting_for_text: bool = False
last_signal_signature: str | None = None


# ==========================================
# SALVATAGGIO / CARICAMENTO STATO
# ==========================================
def load_state() -> None:
    if not os.path.exists(STATE_FILE):
        return
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if isinstance(saved, dict):
            state.update(saved)
    except Exception as exc:
        print(f"Avviso caricamento stato: {exc}", flush=True)


def save_state() -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as exc:
        print(f"Avviso salvataggio stato: {exc}", flush=True)


# ==========================================
# LETTURA PREZZO SPOT LIVE (ZERO DATI PASSATI)
# ==========================================
def _http_get_json(url: str) -> dict:
    # Parametro anti-cache per ottenere sempre il tick istantaneo
    sep = "&" if "?" in url else "?"
    fresh_url = f"{url}{sep}_t={int(time.time() * 1000)}"
    req = urllib.request.Request(
        fresh_url,
        headers={
            "User-Agent": "Mozilla/5.0",
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
        },
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode("utf-8"))


def fetch_raw_spot_xau() -> tuple[float | None, str]:
    # 1. Prova feed primario (gold-api) con 2 tentativi rapidi
    for _ in range(2):
        try:
            data = _http_get_json(PRIMARY_XAU_URL)
            if isinstance(data, dict):
                for key in ("price", "last", "close", "xau_usd", "bid", "ask"):
                    if key in data and data[key] is not None:
                        val = float(data[key])
                        if val > 1000:
                            return val, "XAU/USD Live Direct"
        except Exception:
            time.sleep(0.4)

    # 2. Fallback secondario live (goldprice.org)
    try:
        data = _http_get_json(BACKUP_XAU_URL)
        items = data.get("items") if isinstance(data, dict) else None
        if isinstance(items, list) and items:
            val = float(items[0].get("xauPrice", 0))
            if val > 1000:
                return val, "XAU/USD Live Backup"
    except Exception as exc:
        print(f"Errore feed backup XAU: {exc}", flush=True)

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
    if len(values) < 3:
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
    avg_gain = sum(gains) / len(gains)
    avg_loss = sum(losses) / len(losses)
    if avg_loss == 0:
        return 35.0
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

    offset = float(state.get("price_offset", 0.0))
    live_price = round(raw_price + offset, 2)

    # Registra il tick live nella serie storica
    live_ticks.append((now_str, live_price))
    prices = [p for _, p in live_ticks]

    # Calcola indicatori sui tick reali raccolti
    ema_fast = round(compute_ema(prices[-15:], 5), 2)
    ema_slow = round(compute_ema(prices[-30:], 13), 2)
    rsi_val = compute_rsi(prices, 14)

    prev_price = prices[-2] if len(prices) >= 2 else live_price
    delta_tick = round(live_price - prev_price, 2)

    if ema_fast > ema_slow or delta_tick > 0:
        signal = "BUY"
    elif ema_fast < ema_slow or delta_tick < 0:
        signal = "SELL"
    else:
        signal = "BUY"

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
    known_groups: dict = state["known_groups"]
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
    broadcast_text = state["broadcast_text"]
    preview = broadcast_text if broadcast_text else "Nessun testo impostato"
    stato = "ATTIVO (ogni 5 min) 🟢" if state["broadcast_active"] else "FERMO 🔴"
    fmt_stato = "ATTIVO ✨" if state["pro_format_enabled"] else "TESTO PURO 📝"
    return (
        f"📣 Pannello Invio Gruppi PRO\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Stato: {stato}\n"
        f"• Gruppi selezionati: {len(state['selected_groups'])}/{len(state['known_groups'])}\n"
        f"• Intervallo: {GROUP_INTERVAL_SECONDS}s (5 min)\n"
        f"• Formato messaggio: {fmt_stato}\n"
        f"• Invii riusciti: {state['total_group_sends']} | Errori: {state['total_group_errors']}\n"
        f"• Ultimo invio: {state['last_group_send_time']}\n"
        f"• Testo attuale:\n{preview}"
    )


def format_signal_message(data: dict) -> str:
    icon = "🟢" if data["signal"] == "BUY" else "🔴"
    offset = float(state.get("price_offset", 0.0))
    return (
        f"{icon} *SEGNALE LIVE {data['signal']} — XAU/USD*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Ingresso Immediato:* `{data['entry']:.2f}`\n"
        f"🛑 *Stop Loss (SL):* `{data['sl']:.2f}` (`-{data['sl_pts']:.1f} pt`)\n"
        f"✅ *Take Profit (TP):* `{data['tp']:.2f}` (`+{data['tp_pts']:.1f} pt`)\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 *Trend:* {data['trend']} (`{data['delta_tick']:+.2f}`)\n"
        f"⚡ *EMA 5/13 Live:* `{data['ema_fast']:.2f}` / `{data['ema_slow']:.2f}`\n"
        f"📉 *RSI Live:* `{data['rsi']:.1f}` | *RR:* `1:{data['rr']}`\n"
        f"🌐 *Feed:* `{data['source']}` (Offset `{offset:+.2f}`)\n"
        f"🕒 *Ora Reale (IT):* `{data['timestamp']}`"
    )


def build_welcome_text() -> str:
    offset = float(state.get("price_offset", 0.0))
    return (
        "🤖 *XAU/USD LIVE MT5 SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"💵 *Feed:* `100% Spot Live` (zero candele vecchie)\n"
        f"🎯 *Offset MT5:* `{offset:+.2f}` | *SL/TP:* `{state['sl_points']}` / `{state['tp_points']}` pt\n"
        f"🔄 *Scansione Live:* ogni `{CHECK_SECONDS}s` | *Gruppi:* ogni `{GROUP_INTERVAL_SECONDS}s`\n\n"
        "💡 *Tip rapido:* Se MT5 segna es. `3728.50`, invia `/sync 3728.50` per allineare il prezzo al centesimo!"
    )


def build_help_text() -> str:
    return (
        "📖 *COMANDI & FUNZIONI PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "⚡ `/scan` — Genera subito un segnale sul prezzo live\n"
        "💵 `/price` — Leggi il prezzo istantaneo XAU/USD\n"
        "🎯 `/sync 3728.50` — Allinea automaticamente il bot al prezzo MT5\n"
        "📐 `/offset +4.0` — Imposta manualmente lo scarto punti\n"
        "🛡️ `/risk 4.0 6.0` — Imposta punti Stop Loss e Take Profit\n"
        "📣 `/panel` — Apri pannello gruppi (invio ogni 5 min)\n"
        "📈 `/stats` — Stato system, tick raccolti e invii gruppi\n"
        "▶️ `/start` — Attiva segnali automatici ogni minuto\n"
        "⏸️ `/stop` — Metti in pausa i segnali automatici"
    )


def format_broadcast_payload(raw_text: str) -> str:
    if not state["pro_format_enabled"]:
        return raw_text
    now_str = datetime.now(TIMEZONE).strftime("%H:%M:%S")
    return f"📢 AGGIORNAMENTO ({now_str})\n━━━━━━━━━━━━━━━━━━━━\n{raw_text}"


async def push_to_selected_groups(bot) -> tuple[int, int]:
    broadcast_text = state["broadcast_text"]
    selected_groups = state["selected_groups"]
    if not broadcast_text or not selected_groups:
        return 0, 0

    payload = format_broadcast_payload(broadcast_text)
    sent_ok = 0
    sent_err = 0

    for gid_str in list(selected_groups):
        try:
            await bot.send_message(chat_id=int(gid_str), text=payload)
            sent_ok += 1
            state["total_group_sends"] += 1
        except Exception as exc:
            sent_err += 1
            state["total_group_errors"] += 1
            print(f"Errore invio al gruppo {gid_str}: {exc}", flush=True)

    if sent_ok > 0 or sent_err > 0:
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
        if state["known_groups"].get(gid_str) != title:
            state["known_groups"][gid_str] = title
            save_state()


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    cid = update.effective_chat.id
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
            "`/sync 3728.50` *(sostituendo con il numero che vedi su MT5)*",
            parse_mode="Markdown",
        )
        return
    try:
        mt5_price = float(context.args[0].replace(",", "."))
        raw_price, source = await asyncio.to_thread(fetch_raw_spot_xau)
        if raw_price is None:
            await update.message.reply_text("⚠️ Feed spot momentaneamente non raggiungibile, riprova tra 5 secondi.")
            return
        new_offset = round(mt5_price - raw_price, 2)
        state["price_offset"] = new_offset
        save_state()
        await update.message.reply_text(
            f"✅ *Calibrazione completata!*\n"
            f"• Prezzo grezzo feed: `{raw_price:.2f}`\n"
            f"• Prezzo MT5 inserito: `{mt5_price:.2f}`\n"
            f"• Nuovo offset salvato: `{new_offset:+.2f}`\n"
            f"Ora il bot è allineato al tuo broker MT5.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Inserisci un prezzo numerico valido, es. `/sync 3728.50`.", parse_mode="Markdown")


async def offset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            f"📐 Offset attuale: `{state['price_offset']:+.2f}`\nUsa `/offset +3.5` oppure `/sync PREZZO_MT5`.",
            parse_mode="Markdown",
        )
        return
    try:
        state["price_offset"] = round(float(context.args[0].replace(",", ".")), 2)
        save_state()
        await update.message.reply_text(
            f"✅ Offset aggiornato a `{state['price_offset']:+.2f}`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Inserisci un numero valido, es. `/offset -2.5`.", parse_mode="Markdown")


async def risk_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if len(context.args) < 2:
        await update.message.reply_text(
            f"🛡️ *Impostazioni SL / TP attuali:*\n"
            f"• Stop Loss: `{state['sl_points']} punti`\n"
            f"• Take Profit: `{state['tp_points']} punti`\n\n"
            f"Per modificarli scrivi ad esempio:\n`/risk 3.5 6.0`",
            parse_mode="Markdown",
        )
        return
    try:
        sl_p = abs(float(context.args[0].replace(",", ".")))
        tp_p = abs(float(context.args[1].replace(",", ".")))
        if sl_p <= 0 or tp_p <= 0:
            raise ValueError
        state["sl_points"] = round(sl_p, 2)
        state["tp_points"] = round(tp_p, 2)
        save_state()
        await update.message.reply_text(
            f"✅ Parametri aggiornati: SL `{state['sl_points']} pt` | TP `{state['tp_points']} pt`.",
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
        await update.message.reply_text("⚠️ Impossibile leggere il prezzo spot in questo secondo, riprova.")
        return
    msg = (
        f"💵 *QUOTAZIONE LIVE — XAU/USD*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🎯 *Prezzo MT5 (allineato):* `{snap['entry']:.2f}`\n"
        f"🌐 *Prezzo Grezzo Spot:* `{snap['raw_price']:.2f}` (Offset `{state['price_offset']:+.2f}`)\n"
        f"📊 *Direzione:* {snap['trend']} (`{snap['delta_tick']:+.2f}`)\n"
        f"⚡ *EMA 5/13:* `{snap['ema_fast']:.2f}` / `{snap['ema_slow']:.2f}`\n"
        f"📉 *RSI Live:* `{snap['rsi']:.1f}`\n"
        f"🕒 *Ora Reale (IT):* `{snap['timestamp']}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    cid = update.effective_chat.id
    if cid not in state["subscribed_chats"]:
        state["subscribed_chats"].append(cid)
        save_state()
    snap = await asyncio.to_thread(get_live_market_snapshot)
    if not snap:
        await update.message.reply_text("⚠️ Feed spot temporaneamente non disponibile, riprova tra poco.")
        return
    await update.message.reply_text(
        format_signal_message(snap),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    is_sub = update.effective_chat.id in state["subscribed_chats"]
    msg = (
        "📈 *STATO & TELEMETRIA BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Segnali Live 1m:* {'ATTIVI ✅' if is_sub else 'IN PAUSA ⏸️'}\n"
        f"• *Tick live in memoria:* `{len(live_ticks)}/60`\n"
        f"• *Offset MT5:* `{state['price_offset']:+.2f}`\n"
        f"• *SL / TP:* `{state['sl_points']} pt` / `{state['tp_points']} pt`\n"
        f"• *Loop Gruppi (5m):* {'ATTIVO 🟢' if state['broadcast_active'] else 'FERMO 🔴'}\n"
        f"• *Gruppi:* `{len(state['selected_groups'])}/{len(state['known_groups'])}`\n"
        f"• *Invii Gruppi:* `{state['total_group_sends']}` OK | `{state['total_group_errors']}` Errori\n"
        f"• *Ultimo invio gruppi:* `{state['last_group_send_time']}`"
    )
    await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())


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
        state["selected_groups"] = list(state["known_groups"].keys())
        save_state()
        await query.answer("Tutti i gruppi selezionati")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "select_none":
        state["selected_groups"] = []
        save_state()
        await query.answer("Selezione svuotata")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_pro_fmt":
        state["pro_format_enabled"] = not state["pro_format_enabled"]
        save_state()
        await query.answer("Formato aggiornato")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "reset_groups":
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
        if not state["broadcast_text"]:
            await query.answer("⚠️ Prima imposta un testo!", show_alert=True)
            return
        if not state["selected_groups"]:
            await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
            return
        ok, err = await push_to_selected_groups(context.bot)
        await query.answer(f"📤 Inviato a {ok} gruppi (errori: {err})", show_alert=True)
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_loop":
        if not state["broadcast_active"]:
            if not state["broadcast_text"]:
                await query.answer("⚠️ Prima imposta un testo con Scrivi testo!", show_alert=True)
                return
            if not state["selected_groups"]:
                await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
                return
            state["broadcast_active"] = True
            save_state()
            ok, err = await push_to_selected_groups(context.bot)
            await query.answer(f"✅ Loop 5m avviato! Primo invio: {ok} OK, {err} err", show_alert=True)
        else:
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
            "🎯 *Come allineare al centesimo con MT5:*\n"
            "Apri il grafico XAU/USD su MT5, leggi il prezzo esatto e scrivi qui:\n"
            "`/sync 3728.50`\n"
            "*(sostituendo 3728.50 con il prezzo che vedi ora sul tuo MT5)*",
            parse_mode="Markdown",
        )
    elif data == "cmd_start":
        await query.answer("Segnali live attivi")
        if chat_id not in state["subscribed_chats"]:
            state["subscribed_chats"].append(chat_id)
            save_state()
        await query.message.reply_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stop":
        await query.answer("Segnali live in pausa")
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
        is_sub = chat_id in state["subscribed_chats"]
        msg = (
            "📈 *STATO & TELEMETRIA BOT PRO*\n"
            "━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Segnali Live 1m:* {'ATTIVI ✅' if is_sub else 'IN PAUSA ⏸️'}\n"
            f"• *Tick live in memoria:* `{len(live_ticks)}/60`\n"
            f"• *Offset MT5:* `{state['price_offset']:+.2f}`\n"
            f"• *SL / TP:* `{state['sl_points']} pt` / `{state['tp_points']} pt`\n"
            f"• *Loop Gruppi (5m):* {'ATTIVO 🟢' if state['broadcast_active'] else 'FERMO 🔴'}\n"
            f"• *Gruppi:* `{len(state['selected_groups'])}/{len(state['known_groups'])}`\n"
            f"• *Invii Gruppi:* `{state['total_group_sends']}` OK | `{state['total_group_errors']}` Errori\n"
            f"• *Ultimo invio gruppi:* `{state['last_group_send_time']}`"
        )
        await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
    elif data == "cmd_help":
        await query.answer()
        await query.message.reply_text(
            build_help_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_price":
        await query.answer()
        snap = await asyncio.to_thread(get_live_market_snapshot)
        if not snap:
            await query.message.reply_text("⚠️ Feed spot temporaneamente non disponibile.")
            return
        msg = (
            f"💵 *QUOTAZIONE LIVE — XAU/USD*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🎯 *Prezzo MT5 (allineato):* `{snap['entry']:.2f}`\n"
            f"🌐 *Prezzo Grezzo Spot:* `{snap['raw_price']:.2f}` (Offset `{state['price_offset']:+.2f}`)\n"
            f"📊 *Direzione:* {snap['trend']} (`{snap['delta_tick']:+.2f}`)\n"
            f"⚡ *EMA 5/13:* `{snap['ema_fast']:.2f}` / `{snap['ema_slow']:.2f}`\n"
            f"📉 *RSI Live:* `{snap['rsi']:.1f}`\n"
            f"🕒 *Ora Reale (IT):* `{snap['timestamp']}`"
        )
        await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
    elif data == "cmd_scan":
        await query.answer()
        if chat_id not in state["subscribed_chats"]:
            state["subscribed_chats"].append(chat_id)
            save_state()
        snap = await asyncio.to_thread(get_live_market_snapshot)
        if not snap:
            await query.message.reply_text("⚠️ Feed spot temporaneamente non disponibile.")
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
        if not state["subscribed_chats"]:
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

            for cid in list(state["subscribed_chats"]):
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
        if not state["broadcast_active"] or not state["broadcast_text"] or not state["selected_groups"]:
            continue
        await push_to_selected_groups(app.bot)


async def post_init(app) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "▶️ Avvia bot e attiva segnali live 1m"),
            BotCommand("scan", "⚡ Genera subito segnale sul prezzo live"),
            BotCommand("price", "💵 Prezzo XAU/USD istantaneo"),
            BotCommand("sync", "🎯 Allinea al centesimo col prezzo MT5"),
            BotCommand("offset", "📐 Regola offset manualmente"),
            BotCommand("risk", "🛡️ Imposta punti Stop Loss e Take Profit"),
            BotCommand("panel", "📣 Pannello gruppi (ogni 5m)"),
            BotCommand("stats", "📈 Telemetria e stato bot"),
            BotCommand("stop", "⏸️ Metti in pausa i segnali"),
            BotCommand("help", "❓ Guida comandi"),
        ]
    )
    asyncio.create_task(scanner_loop(app))
    asyncio.create_task(broadcast_worker(app))


def main() -> None:
    load_state()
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

    print("XAU/USD Live MT5 Signal Bot PRO avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
