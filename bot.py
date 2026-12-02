import asyncio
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

# Simbolo e intervallo segnali
SYMBOL = os.environ.get("TRADE_SYMBOL", "GC=F").strip()
INTERVAL = os.environ.get("TRADE_INTERVAL", "1m").strip()
CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "60"))
RR_RATIO = float(os.environ.get("RR_RATIO", "1.5"))
ALLOW_NEGATIVE_RSI = os.environ.get("ALLOW_NEGATIVE_RSI", "true").lower() in ("1", "true", "yes", "si")

# Feed XAU live (es. URL JSON che restituisce {"price": 3606.5}) e offset opzionale (es. -34.0)
XAU_PRICE_URL = os.environ.get("XAU_PRICE_URL", "").strip()
PRICE_OFFSET = float(os.environ.get("PRICE_OFFSET", "0.0"))

# Invio messaggi ai gruppi ogni 5 minuti
GROUP_INTERVAL_SECONDS = int(os.environ.get("GROUP_INTERVAL_SECONDS", "300"))

subscribed_chats: set[int] = set()
last_sent_key: str | None = None

# Gestione gruppi e broadcast
known_groups: dict[int, str] = {}
selected_groups: set[int] = set()
broadcast_text: str | None = None
broadcast_active: bool = False
waiting_for_text: bool = False


# ==========================================
# PREZZO XAU LIVE + ANALISI TECNICA
# ==========================================
def fetch_live_xau_price() -> float | None:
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

    live_xau = None
    source_label = f"{symbol} (yfinance)"
    try:
        fetched = fetch_live_xau_price()
        if fetched is not None:
            live_xau = fetched
            source_label = "XAU/USD Live API"
    except Exception as exc:
        print(f"Avviso fetch XAU_PRICE_URL: {exc}", flush=True)

    base_price = live_xau if live_xau is not None else yf_close
    current_price = base_price + PRICE_OFFSET

    # Adatta EMA e livelli allo scarto rispetto all'ultima chiusura di riferimento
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
        "symbol": "XAU/USD" if live_xau is not None or PRICE_OFFSET != 0.0 else symbol,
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


# ==========================================
# TASTIERE E PANNELLO GRUPPI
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
                InlineKeyboardButton("📡 Stato Bot", callback_data="cmd_status"),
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

    status_label = "⏹️ Ferma invio (5m)" if broadcast_active else "▶️ Avvia invio (5m)"
    rows.append(
        [
            InlineKeyboardButton("✍️ Scrivi testo", callback_data="set_text"),
            InlineKeyboardButton(status_label, callback_data="toggle_loop"),
        ]
    )
    rows.append([InlineKeyboardButton("⬅️ Menu Principale", callback_data="cmd_menu")])
    return InlineKeyboardMarkup(rows)


def build_panel_text() -> str:
    preview = broadcast_text if broadcast_text else "_Nessun testo impostato_"
    stato = "ATTIVO (ogni 5 min) 🟢" if broadcast_active else "FERMO 🔴"
    return (
        f"📣 *Pannello Invio Gruppi*\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Stato:* {stato}\n"
        f"• *Gruppi selezionati:* `{len(selected_groups)}/{len(known_groups)}`\n"
        f"• *Intervallo:* `{GROUP_INTERVAL_SECONDS}s` (5 min)\n"
        f"• *Testo attuale:*\n{preview}"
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
        f"⚠️ _Segnale rapido (anche con valori negativi): verifica su MT5._"
    )


def build_welcome_text() -> str:
    return (
        "🤖 *GOLD & MT5 SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `XAU/USD` (`{SYMBOL}`) | ⏱ *TF:* `{INTERVAL}`\n"
        f"🔄 *Segnali automatici:* ogni `{CHECK_SECONDS}s` (1 min)\n"
        f"📣 *Ripetitore gruppi:* ogni `{GROUP_INTERVAL_SECONDS}s` (5 min)\n"
        "🔔 *Avvisi automatici:* `ATTIVI ✅`\n\n"
        "Usa il pulsante *Menu* oppure i tasti rapidi qui sotto:"
    )


def build_help_text() -> str:
    return (
        "📖 *GUIDA & COMANDI DISPONIBILI*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "▶️ `/start` — Avvia il bot e attiva avvisi ogni 1 min\n"
        "🔍 `/scan` — Invia subito un segnale aggiornato\n"
        "📊 `/price` — Mostra prezzo XAU live, EMA 5/13 e RSI\n"
        "📣 `/panel` — Apri pannello gruppi (invio ogni 5 min)\n"
        "🧪 `/test` — Invia un segnale di prova simulato\n"
        "📡 `/status` — Controlla stato avvisi e impostazioni\n"
        "⚙️ `/asset` — Dettagli su simbolo, feed e frequenza\n"
        "⏸️ `/stop` — Metti in pausa gli avvisi automatici\n"
        "❓ `/help` — Mostra questo menu di aiuto"
    )


def build_status_text(chat_id: int) -> str:
    is_active = chat_id in subscribed_chats
    stato = "ATTIVI ✅" if is_active else "IN PAUSA ⏸️"
    feed_mode = "XAU_PRICE_URL" if XAU_PRICE_URL else f"{SYMBOL} + offset {PRICE_OFFSET:+.2f}"
    return (
        "📡 *STATO SISTEMA*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Avvisi chat:* {stato}\n"
        f"• *Feed prezzo:* `{feed_mode}`\n"
        f"• *Timeframe:* `{INTERVAL}`\n"
        f"• *Frequenza segnali:* ogni `{CHECK_SECONDS}s` (1 min)\n"
        f"• *RSI negativo attivo:* `{'SI' if ALLOW_NEGATIVE_RSI else 'NO'}`\n"
        f"• *Gruppi attivi:* `{len(selected_groups)}/{len(known_groups)}`\n"
        f"• *Risk/Reward:* `1:{RR_RATIO}`"
    )


def build_asset_text() -> str:
    return (
        "⚙️ *CONFIGURAZIONE ASSET*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Simbolo base:* `{SYMBOL}`\n"
        f"🌐 *XAU_PRICE_URL:* `{'IMPOSTATO ✅' if XAU_PRICE_URL else 'NON IMPOSTATO'}`\n"
        f"📐 *PRICE_OFFSET:* `{PRICE_OFFSET:+.2f}`\n"
        f"⏱ *Timeframe:* `{INTERVAL}`\n"
        f"🔄 *Intervallo segnali:* `{CHECK_SECONDS}s` (1 min)\n"
        f"📣 *Intervallo gruppi:* `{GROUP_INTERVAL_SECONDS}s` (5 min)"
    )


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
        parse_mode="Markdown",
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


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    await update.message.reply_text(
        build_status_text(update.effective_chat.id),
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def asset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        build_asset_text(),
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
        "entry": 3606.40,
        "sl": 3611.60,
        "tp": 3598.60,
        "ema_fast": 3605.80,
        "ema_slow": 3607.10,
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
    await update.message.reply_text("⏳ Recupero prezzo XAU live...")
    try:
        snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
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
    await update.message.reply_text("🔍 Scansione mercato in corso...")
    try:
        snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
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
            "✅ Testo salvato! Seleziona i gruppi e premi *Avvia invio (5m)*:",
            parse_mode="Markdown",
            reply_markup=build_selector_keyboard(),
        )


async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    global broadcast_active, waiting_for_text
    query = update.callback_query
    if not query or not query.message or not update.effective_chat:
        return
    await query.answer()

    chat_id = update.effective_chat.id
    data = query.data or ""

    if data == "cmd_menu":
        await query.message.edit_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_panel":
        await query.message.edit_text(
            build_panel_text(),
            parse_mode="Markdown",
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
        await query.message.edit_text(
            build_panel_text(),
            parse_mode="Markdown",
            reply_markup=build_selector_keyboard(),
        )
    elif data == "set_text":
        waiting_for_text = True
        await query.message.reply_text("✍️ Invia ora il messaggio che vuoi far ripetere ogni 5 minuti:")
    elif data == "toggle_loop":
        if not broadcast_active:
            if not broadcast_text:
                await query.message.reply_text("⚠️ Prima imposta un testo con *Scrivi testo*.", parse_mode="Markdown")
                return
            if not selected_groups:
                await query.message.reply_text("⚠️ Seleziona almeno un gruppo con ✅.", parse_mode="Markdown")
                return
            broadcast_active = True
        else:
            broadcast_active = False
        await query.message.edit_text(
            build_panel_text(),
            parse_mode="Markdown",
            reply_markup=build_selector_keyboard(),
        )
    elif data == "cmd_start":
        subscribed_chats.add(chat_id)
        await query.message.reply_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_stop":
        subscribed_chats.discard(chat_id)
        await query.message.reply_text(
            "⏸️ *Avvisi automatici messi in pausa.*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_status":
        await query.message.reply_text(
            build_status_text(chat_id),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_asset":
        await query.message.reply_text(
            build_asset_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_help":
        await query.message.reply_text(
            build_help_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_test":
        fake_setup = {
            "signal": "SELL",
            "symbol": "XAU/USD",
            "source": "SIMULAZIONE",
            "interval": INTERVAL,
            "entry": 3606.40,
            "sl": 3611.60,
            "tp": 3598.60,
            "ema_fast": 3605.80,
            "ema_slow": 3607.10,
            "rsi": -18.4,
            "candle_time": "SIMULAZIONE TEST (1m)",
        }
        await query.message.reply_text(
            format_signal_message(fake_setup, is_test=True),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif data == "cmd_price":
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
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
        subscribed_chats.add(chat_id)
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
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
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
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

        for gid in list(selected_groups):
            try:
                await app.bot.send_message(chat_id=gid, text=broadcast_text)
            except Exception as exc:
                print(f"Errore invio al gruppo {gid}: {exc}", flush=True)


async def post_init(app) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "▶️ Avvia bot e attiva avvisi 1m"),
            BotCommand("scan", "🔍 Invia subito un segnale"),
            BotCommand("price", "📊 Prezzo XAU live, EMA e RSI"),
            BotCommand("panel", "📣 Pannello gruppi (ogni 5m)"),
            BotCommand("test", "🧪 Invia segnale di prova"),
            BotCommand("status", "📡 Stato bot e impostazioni"),
            BotCommand("asset", "⚙️ Dettagli asset e feed"),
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
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("test", test_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("asset", asset_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(MessageHandler(filters.ChatType.GROUPS, track_groups))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & filters.ChatType.PRIVATE, handle_private_text))
    app.add_handler(CallbackQueryHandler(button_callback))

    print("Trading Signal & Group Repeater Bot PRO avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
