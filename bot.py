import asyncio
from datetime import datetime
import json
import os
import urllib.request
import pandas as pd
import yfinance as yf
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

# Feed spot XAU/USD gratuito + fallback yfinance
XAU_PRICE_URL = os.environ.get("XAU_PRICE_URL", "https://api.gold-api.com/price/XAU").strip()
FALLBACK_SYMBOL = os.environ.get("TRADE_SYMBOL", "GC=F").strip()
INTERVAL = os.environ.get("TRADE_INTERVAL", "1m").strip()
CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "60"))
RR_RATIO = float(os.environ.get("RR_RATIO", "1.5"))
ALLOW_NEGATIVE_RSI = os.environ.get("ALLOW_NEGATIVE_RSI", "true").lower() in ("1", "true", "yes", "si")
PRICE_OFFSET = float(os.environ.get("PRICE_OFFSET", "0.0"))

# Invio messaggi ai gruppi ogni 5 minuti
GROUP_INTERVAL_SECONDS = int(os.environ.get("GROUP_INTERVAL_SECONDS", "300"))

subscribed_chats: set[int] = set()
last_sent_key: str | None = None

# Gestione gruppi, broadcast e statistiche
known_groups: dict[int, str] = {}
selected_groups: set[int] = set()
broadcast_text: str | None = None
broadcast_active: bool = False
waiting_for_text: bool = False
pro_format_enabled: bool = True
total_group_sends: int = 0
total_group_errors: int = 0
last_group_send_time: str = "Mai"


# ==========================================
# PREZZO SPOT XAU/USD GREZZO + INDICATORI
# ==========================================
def fetch_spot_xau_price() -> float | None:
    if not XAU_PRICE_URL:
        return None
    req = urllib.request.Request(
        XAU_PRICE_URL,
        headers={"User-Agent": "Mozilla/5.0"},
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    if isinstance(payload, dict):
        for key in ("price", "last", "close", "xau_usd", "xauusd", "bid", "ask"):
            if key in payload and payload[key] is not None:
                return float(payload[key])
        for container in ("data", "quote", "result"):
            sub = payload.get(container)
            if isinstance(sub, dict):
                for key in ("price", "last", "close", "xau_usd", "xauusd", "bid", "ask"):
                    if key in sub and sub[key] is not None:
                        return float(sub[key])
    return None


def get_market_snapshot(symbol: str, interval: str) -> dict | None:
    df = yf.download(symbol, period="2d", interval=interval, progress=False, auto_adjust=True)
    if df is None or df.empty or len(df) < 20:
        return None

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    close = df["Close"].dropna()
    high = df["High"].dropna()
    low = df["Low"].dropna()
    if len(close) < 20:
        return None

    ema_fast = close.ewm(span=5, adjust=False).mean()
    ema_slow = close.ewm(span=13, adjust=False).mean()

    delta = close.diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))

    yf_close = float(close.iloc[-1])
    prev_close = float(close.iloc[-2])

    spot_xau = None
    source_label = f"{symbol} (fallback)"
    try:
        fetched = fetch_spot_xau_price()
        if fetched is not None:
            spot_xau = fetched
            source_label = "XAU/USD Spot Live"
    except Exception as exc:
        print(f"Avviso feed spot XAU: {exc}", flush=True)

    base_price = spot_xau if spot_xau is not None else yf_close
    current_price = base_price + PRICE_OFFSET

    delta_shift = current_price - yf_close
    fast_now = float(ema_fast.iloc[-1]) + delta_shift
    slow_now = float(ema_slow.iloc[-1]) + delta_shift

    rsi_raw = float(rsi.iloc[-1]) if not pd.isna(rsi.iloc[-1]) else 0.0
    rsi_val = (rsi_raw - 50.0) if ALLOW_NEGATIVE_RSI else rsi_raw

    recent_low = float(low.iloc[-8:-1].min()) + delta_shift if len(low) >= 8 else float(low.min()) + delta_shift
    recent_high = float(high.iloc[-8:-1].max()) + delta_shift if len(high) >= 8 else float(high.max()) + delta_shift
    candle_time = str(df.index[-1])

    if fast_now >= slow_now and current_price >= (prev_close + delta_shift):
        signal = "BUY"
    elif fast_now < slow_now and current_price < (prev_close + delta_shift):
        signal = "SELL"
    elif fast_now >= slow_now:
        signal = "BUY"
    else:
        signal = "SELL"

    if signal == "BUY":
        risk = max(abs(current_price - recent_low), current_price * 0.0008)
        sl = current_price - risk
        tp = current_price + (risk * RR_RATIO)
    else:
        risk = max(abs(recent_high - current_price), current_price * 0.0008)
        sl = current_price + risk
        tp = current_price - (risk * RR_RATIO)

    trend = "RIALZISTA 📈" if signal == "BUY" else "RIBASSISTA 📉"

    return {
        "signal": signal,
        "symbol": "XAU/USD",
        "source": source_label,
        "interval": interval,
        "entry": current_price,
        "sl": sl,
        "tp": tp,
        "ema_fast": fast_now,
        "ema_slow": slow_now,
        "rsi": rsi_val,
        "trend": trend,
        "candle_time": candle_time,
    }


def format_broadcast_payload(raw_text: str) -> str:
    if not pro_format_enabled:
        return raw_text
    now_str = datetime.now().strftime("%H:%M:%S")
    return f"📢 AGGIORNAMENTO ({now_str})\n━━━━━━━━━━━━━━━━━━━━\n{raw_text}"


# ==========================================
# TASTIERE E PANNELLO GRUPPI PRO
# ==========================================
def main_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔍 Scansiona Ora", callback_data="cmd_scan"),
                InlineKeyboardButton("📊 Prezzo Live", callback_data="cmd_price"),
            ],
            [
                InlineKeyboardButton("🧪 Test Segnale", callback_data="cmd_test"),
                InlineKeyboardButton("📈 Statistiche", callback_data="cmd_stats"),
            ],
            [
                InlineKeyboardButton("▶️ Attiva Avvisi", callback_data="cmd_start"),
                InlineKeyboardButton("⏸️ Pausa Avvisi", callback_data="cmd_stop"),
            ],
            [
                InlineKeyboardButton("📣 Gruppi (5m)", callback_data="cmd_panel"),
                InlineKeyboardButton("❓ Guida", callback_data="cmd_help"),
            ],
        ]
    )


def build_selector_keyboard() -> InlineKeyboardMarkup:
    rows = []
    for chat_id, title in known_groups.items():
        checked = "✅ " if chat_id in selected_groups else "⬜ "
        rows.append([InlineKeyboardButton(f"{checked}{title}", callback_data=f"toggle_{chat_id}")])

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
    preview = broadcast_text if broadcast_text else "Nessun testo impostato"
    stato = "ATTIVO (ogni 5 min) 🟢" if broadcast_active else "FERMO 🔴"
    fmt_stato = "ATTIVO ✨" if pro_format_enabled else "TESTO PURO 📝"
    return (
        f"📣 Pannello Invio Gruppi PRO\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• Stato: {stato}\n"
        f"• Gruppi selezionati: {len(selected_groups)}/{len(known_groups)}\n"
        f"• Intervallo: {GROUP_INTERVAL_SECONDS}s (5 min)\n"
        f"• Formato messaggio: {fmt_stato}\n"
        f"• Invii riusciti: {total_group_sends} | Errori: {total_group_errors}\n"
        f"• Ultimo invio: {last_group_send_time}\n"
        f"• Testo attuale:\n{preview}"
    )


def format_signal_message(data: dict, is_test: bool = False) -> str:
    icon = "🟢" if data["signal"] == "BUY" else "🔴"
    title = f"🧪 *TEST SEGNALE {data['signal']}*" if is_test else f"{icon} *SEGNALE 1m {data['signal']}*"
    return (
        f"{title}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `{data['symbol']}` (`{data['interval']}`)\n"
        f"🌐 *Fonte:* `{data['source']}`\n"
        f"🎯 *Ingresso:* `{data['entry']:.2f}`\n"
        f"🛑 *Stop Loss (SL):* `{data['sl']:.2f}`\n"
        f"✅ *Take Profit (TP):* `{data['tp']:.2f}`\n"
        f"⚡ *EMA 5/13:* `{data['ema_fast']:.2f}` / `{data['ema_slow']:.2f}`\n"
        f"📉 *RSI:* `{data['rsi']:.1f}` | *RR:* `1:{RR_RATIO}`\n"
        f"🕒 *Aggiornamento:* `{data['candle_time']}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ _Valore spot grezzo XAU/USD (offset {PRICE_OFFSET:+.2f}): verifica su MT5._"
    )


def build_welcome_text() -> str:
    return (
        "🤖 *GOLD XAU/USD SPOT SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `XAU/USD` | 📐 *Offset:* `{PRICE_OFFSET:+.2f}`\n"
        f"🔄 *Segnali automatici:* ogni `{CHECK_SECONDS}s` (1 min)\n"
        f"📣 *Ripetitore gruppi:* ogni `{GROUP_INTERVAL_SECONDS}s` (5 min)\n"
        "🔔 *Avvisi automatici:* `ATTIVI ✅`\n\n"
        "Usa i pulsanti qui sotto o `/panel` per i gruppi:"
    )


def build_help_text() -> str:
    return (
        "📖 *GUIDA & COMANDI DISPONIBILI*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "▶️ `/start` — Avvia bot e attiva avvisi ogni 1 min\n"
        "🔍 `/scan` — Invia subito un segnale XAU/USD\n"
        "📊 `/price` — Mostra prezzo spot XAU/USD, EMA e RSI\n"
        "📣 `/panel` — Apri pannello gruppi (invio ogni 5 min)\n"
        "📐 `/offset +5.0` — Aggiorna offset prezzo al volo\n"
        "📈 `/stats` — Statistiche invii gruppi e sistema\n"
        "🧪 `/test` — Invia un segnale di prova simulato\n"
        "⏸️ `/stop` — Metti in pausa gli avvisi automatici\n"
        "❓ `/help` — Mostra questa guida"
    )


def build_stats_text(chat_id: int) -> str:
    is_active = chat_id in subscribed_chats
    stato = "ATTIVI ✅" if is_active else "IN PAUSA ⏸️"
    loop_stato = "ATTIVO 🟢" if broadcast_active else "FERMO 🔴"
    return (
        "📈 *STATISTICHE & STATO SISTEMA*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Avvisi segnali chat:* {stato}\n"
        f"• *Loop gruppi (5m):* {loop_stato}\n"
        f"• *Gruppi rilevati:* `{len(known_groups)}` | *Selezionati:* `{len(selected_groups)}`\n"
        f"• *Invii gruppi totali:* `{total_group_sends}`\n"
        f"• *Errori invio gruppi:* `{total_group_errors}`\n"
        f"• *Ultimo invio gruppi:* `{last_group_send_time}`\n"
        f"• *PRICE_OFFSET attivo:* `{PRICE_OFFSET:+.2f}`"
    )


async def push_to_selected_groups(bot) -> tuple[int, int]:
    global total_group_sends, total_group_errors, last_group_send_time
    if not broadcast_text or not selected_groups:
        return 0, 0

    payload = format_broadcast_payload(broadcast_text)
    sent_ok = 0
    sent_err = 0

    for gid in list(selected_groups):
        try:
            await bot.send_message(chat_id=gid, text=payload)
            sent_ok += 1
            total_group_sends += 1
        except Exception as exc:
            sent_err += 1
            total_group_errors += 1
            print(f"Errore invio al gruppo {gid}: {exc}", flush=True)

    if sent_ok > 0 or sent_err > 0:
        last_group_send_time = datetime.now().strftime("%H:%M:%S")
    return sent_ok, sent_err


# ==========================================
# HANDLER COMANDI E MESSAGGI
# ==========================================
async def track_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat = update.effective_chat
    if chat and chat.type in ("group", "supergroup"):
        known_groups[chat.id] = chat.title or f"Gruppo {chat.id}"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.add(update.effective_chat.id)
    await update.message.reply_text(
        build_welcome_text(),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    if update.effective_chat.type != "private":
        return
    await update.message.reply_text(
        build_panel_text(),
        reply_markup=build_selector_keyboard(),
    )


async def offset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global PRICE_OFFSET
    if not update.message:
        return
    if not context.args:
        await update.message.reply_text(
            f"📐 Offset attuale: `{PRICE_OFFSET:+.2f}`\nUsa ad esempio: `/offset +5.0` oppure `/offset 0`",
            parse_mode="Markdown",
        )
        return
    try:
        new_val = float(context.args[0].replace(",", "."))
        PRICE_OFFSET = new_val
        await update.message.reply_text(
            f"✅ Offset aggiornato a `{PRICE_OFFSET:+.2f}`.",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except ValueError:
        await update.message.reply_text("⚠️ Inserisci un numero valido, es. `/offset +5.0`.", parse_mode="Markdown")


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    await update.message.reply_text(
        build_stats_text(update.effective_chat.id),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        build_help_text(),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.discard(update.effective_chat.id)
    await update.message.reply_text(
        "⏸️ *Avvisi automatici messi in pausa.*",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    fake_setup = {
        "signal": "SELL",
        "symbol": "XAU/USD",
        "source": "SIMULAZIONE",
        "interval": INTERVAL,
        "entry": 3617.00,
        "sl": 3622.20,
        "tp": 3609.20,
        "ema_fast": 3616.40,
        "ema_slow": 3617.80,
        "rsi": -18.4,
        "candle_time": "SIMULAZIONE TEST (1m)",
    }
    await update.message.reply_text(
        format_signal_message(fake_setup, is_test=True),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text("⏳ Recupero prezzo spot XAU/USD...")
    try:
        snap = await asyncio.to_thread(get_market_snapshot, FALLBACK_SYMBOL, INTERVAL)
        if not snap:
            await update.message.reply_text("⚠️ Dati di mercato non disponibili al momento.")
            return
        msg = (
            f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"🌐 *Fonte:* `{snap['source']}`\n"
            f"💵 *Prezzo attuale:* `{snap['entry']:.2f}`\n"
            f"📈 *Direzione:* {snap['trend']}\n"
            f"⚡ *EMA 5:* `{snap['ema_fast']:.2f}` | *EMA 13:* `{snap['ema_slow']:.2f}`\n"
            f"📉 *RSI:* `{snap['rsi']:.1f}`\n"
            f"🕒 *Ultimo agg.:* `{snap['candle_time']}`"
        )
        await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
    except Exception as exc:
        await update.message.reply_text(f"❌ Errore lettura dati: `{exc}`", parse_mode="Markdown")


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.add(update.effective_chat.id)
    await update.message.reply_text("🔍 Scansione XAU/USD in corso...")
    try:
        snap = await asyncio.to_thread(get_market_snapshot, FALLBACK_SYMBOL, INTERVAL)
        if not snap:
            await update.message.reply_text("⚠️ Impossibile scaricare i dati ora.")
            return
        await update.message.reply_text(
            format_signal_message(snap),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    except Exception as exc:
        await update.message.reply_text(f"❌ Errore durante la scansione: `{exc}`", parse_mode="Markdown")


async def handle_private_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global broadcast_text, waiting_for_text
    if not update.message or not update.effective_chat or update.effective_chat.type != "private":
        return
    if not update.message.text:
        return

    if waiting_for_text:
        broadcast_text = update.message.text
        waiting_for_text = False
        await update.message.reply_text(
            "✅ Testo salvato! Seleziona i gruppi e premi Avvia invio (5m):",
            reply_markup=build_selector_keyboard(),
        )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global broadcast_active, waiting_for_text, pro_format_enabled, known_groups, selected_groups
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
        raw_id = data.replace("toggle_", "")
        if raw_id.lstrip("-").isdigit():
            gid = int(raw_id)
            if gid in selected_groups:
                selected_groups.discard(gid)
            else:
                selected_groups.add(gid)
        await query.answer("Selezione aggiornata")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "select_all":
        selected_groups = set(known_groups.keys())
        await query.answer("Tutti i gruppi selezionati")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "select_none":
        selected_groups.clear()
        await query.answer("Selezione svuotata")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_pro_fmt":
        pro_format_enabled = not pro_format_enabled
        await query.answer("Formato aggiornato")
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "reset_groups":
        broadcast_active = False
        known_groups.clear()
        selected_groups.clear()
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
        if not broadcast_text:
            await query.answer("⚠️ Prima imposta un testo!", show_alert=True)
            return
        if not selected_groups:
            await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
            return
        ok, err = await push_to_selected_groups(context.bot)
        await query.answer(f"📤 Inviato a {ok} gruppi (errori: {err})", show_alert=True)
        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "toggle_loop":
        if not broadcast_active:
            if not broadcast_text:
                await query.answer("⚠️ Prima imposta un testo con Scrivi testo!", show_alert=True)
                return
            if not selected_groups:
                await query.answer("⚠️ Seleziona almeno un gruppo!", show_alert=True)
                return
            broadcast_active = True
            ok, err = await push_to_selected_groups(context.bot)
            await query.answer(f"✅ Loop 5m avviato! Primo invio: {ok} OK, {err} err", show_alert=True)
        else:
            broadcast_active = False
            await query.answer("⏹️ Loop 5m fermato.", show_alert=True)

        await query.message.edit_text(
            build_panel_text(),
            reply_markup=build_selector_keyboard(),
        )
    elif data == "cmd_start":
        await query.answer("Avvisi 1m attivi")
        subscribed_chats.add(chat_id)
        await query.message.reply_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stop":
        await query.answer("Avvisi 1m in pausa")
        subscribed_chats.discard(chat_id)
        await query.message.reply_text(
            "⏸️ *Avvisi automatici messi in pausa.*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stats":
        await query.answer()
        await query.message.reply_text(
            build_stats_text(chat_id),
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
    elif data == "cmd_test":
        await query.answer()
        fake_setup = {
            "signal": "SELL",
            "symbol": "XAU/USD",
            "source": "SIMULAZIONE",
            "interval": INTERVAL,
            "entry": 3617.00,
            "sl": 3622.20,
            "tp": 3609.20,
            "ema_fast": 3616.40,
            "ema_slow": 3617.80,
            "rsi": -18.4,
            "candle_time": "SIMULAZIONE TEST (1m)",
        }
        await query.message.reply_text(
            format_signal_message(fake_setup, is_test=True),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_price":
        await query.answer()
        try:
            snap = await asyncio.to_thread(get_market_snapshot, FALLBACK_SYMBOL, INTERVAL)
            if not snap:
                await query.message.reply_text("⚠️ Dati non disponibili al momento.")
                return
            msg = (
                f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🌐 *Fonte:* `{snap['source']}`\n"
                f"💵 *Prezzo attuale:* `{snap['entry']:.2f}`\n"
                f"📈 *Direzione:* {snap['trend']}\n"
                f"⚡ *EMA 5:* `{snap['ema_fast']:.2f}` | *EMA 13:* `{snap['ema_slow']:.2f}`\n"
                f"📉 *RSI:* `{snap['rsi']:.1f}`\n"
                f"🕒 *Ultimo agg.:* `{snap['candle_time']}`"
            )
            await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
        except Exception as exc:
            await query.message.reply_text(f"❌ Errore: `{exc}`", parse_mode="Markdown")
    elif data == "cmd_scan":
        await query.answer()
        subscribed_chats.add(chat_id)
        try:
            snap = await asyncio.to_thread(get_market_snapshot, FALLBACK_SYMBOL, INTERVAL)
            if not snap:
                await query.message.reply_text("⚠️ Dati non disponibili al momento.")
                return
            await query.message.reply_text(
                format_signal_message(snap),
                parse_mode="Markdown",
                reply_markup=main_keyboard(),
            )
        except Exception as exc:
            await query.message.reply_text(f"❌ Errore: `{exc}`", parse_mode="Markdown")


# ==========================================
# LOOP SEGNALI (1m) E GRUPPI (5m)
# ==========================================
async def scanner_loop(app) -> None:
    global last_sent_key
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        if not subscribed_chats:
            continue

        try:
            snap = await asyncio.to_thread(get_market_snapshot, FALLBACK_SYMBOL, INTERVAL)
            if not snap or not snap["signal"]:
                continue

            tick_key = f"{snap['signal']}_{snap['candle_time']}_{round(snap['entry'], 2)}"
            if tick_key == last_sent_key:
                continue

            last_sent_key = tick_key
            msg = format_signal_message(snap)

            for chat_id in list(subscribed_chats):
                try:
                    await app.bot.send_message(
                        chat_id=chat_id,
                        text=msg,
                        parse_mode="Markdown",
                        reply_markup=main_keyboard(),
                    )
                except Exception:
                    pass
        except Exception as exc:
            print(f"Errore loop scanner: {exc}", flush=True)


async def broadcast_worker(app) -> None:
    while True:
        await asyncio.sleep(GROUP_INTERVAL_SECONDS)
        if not broadcast_active or not broadcast_text or not selected_groups:
            continue
        await push_to_selected_groups(app.bot)


async def post_init(app) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "▶️ Avvia bot e attiva avvisi 1m"),
            BotCommand("scan", "🔍 Invia subito un segnale"),
            BotCommand("price", "📊 Prezzo spot XAU/USD, EMA e RSI"),
            BotCommand("panel", "📣 Pannello gruppi (ogni 5m)"),
            BotCommand("offset", "📐 Imposta offset prezzo (es. +5.0)"),
            BotCommand("stats", "📈 Statistiche invii e stato"),
            BotCommand("test", "🧪 Invia segnale di prova"),
            BotCommand("stop", "⏸️ Metti in pausa gli avvisi"),
            BotCommand("help", "❓ Guida e lista comandi"),
        ]
    )
    asyncio.create_task(scanner_loop(app))
    asyncio.create_task(broadcast_worker(app))


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Token Telegram mancante.")

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("panel", panel_cmd))
    app.add_handler(CommandHandler("offset", offset_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("test", test_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, track_groups))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_private_text))
    app.add_handler(CallbackQueryHandler(button_callback))

    print("Trading Signal & Group Repeater Bot PRO avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
