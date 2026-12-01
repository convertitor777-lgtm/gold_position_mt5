import asyncio
import os
import pandas as pd
import yfinance as yf
from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

# ==========================================
# CONFIGURAZIONE PRINCIPALE
# ==========================================
TOKEN = os.environ.get("BOT_TOKEN", "9244098296:AAGYOA-nyviRpl8oW0AvCR-OaPI2nkSA5KU").strip()

SYMBOL = os.environ.get("TRADE_SYMBOL", "GC=F").strip()
INTERVAL = os.environ.get("TRADE_INTERVAL", "1m").strip()
CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "60"))
RR_RATIO = float(os.environ.get("RR_RATIO", "1.5"))
ALLOW_NEGATIVE_RSI = os.environ.get("ALLOW_NEGATIVE_RSI", "true").lower() in ("1", "true", "yes", "si")

subscribed_chats: set[int] = set()
last_sent_key: str | None = None


# ==========================================
# ANALISI TECNICA (OGNI MINUTO, SENZA BLOCCO RSI)
# ==========================================
def get_market_snapshot(symbol: str, interval: str, force_signal: bool = False) -> dict | None:
    df = yf.download(symbol, period="5d", interval=interval, progress=False, auto_adjust=True)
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

    last_close = float(close.iloc[-1])
    prev_close = float(close.iloc[-2])

    fast_now, fast_prev = float(ema_fast.iloc[-1]), float(ema_fast.iloc[-2])
    slow_now, slow_prev = float(ema_slow.iloc[-1]), float(ema_slow.iloc[-2])
    rsi_raw = float(rsi.iloc[-1]) if not pd.isna(rsi.iloc[-1]) else 0.0
    rsi_display = (rsi_raw - 50.0) if ALLOW_NEGATIVE_RSI else rsi_raw

    recent_low = float(low.iloc[-8:-1].min()) if len(low) >= 8 else float(low.min())
    recent_high = float(high.iloc[-8:-1].max()) if len(high) >= 8 else float(high.max())
    candle_time = str(df.index[-1])

    # Direzione senza vincoli stretti su RSI
    if fast_now >= slow_now and last_close >= prev_close:
        signal = "BUY"
    elif fast_now < slow_now and last_close < prev_close:
        signal = "SELL"
    elif fast_now >= slow_now:
        signal = "BUY"
    else:
        signal = "SELL"

    if signal == "BUY":
        risk = max(abs(last_close - recent_low), last_close * 0.0008)
        sl = last_close - risk
        tp = last_close + (risk * RR_RATIO)
    else:
        risk = max(abs(recent_high - last_close), last_close * 0.0008)
        sl = last_close + risk
        tp = last_close - (risk * RR_RATIO)

    trend = "RIALZISTA 📈" if signal == "BUY" else "RIBASSISTA 📉"

    return {
        "signal": signal if (force_signal or True) else None,
        "symbol": symbol,
        "interval": interval,
        "entry": last_close,
        "sl": sl,
        "tp": tp,
        "ema_fast": fast_now,
        "ema_slow": slow_now,
        "rsi": rsi_display,
        "trend": trend,
        "candle_time": candle_time,
    }


# ==========================================
# TASTIERE E FORMATTAZIONE MESSAGGI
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
                InlineKeyboardButton("⚙️ Info Asset", callback_data="cmd_asset"),
                InlineKeyboardButton("❓ Guida", callback_data="cmd_help"),
            ],
        ]
    )


def format_signal_message(data: dict, is_test: bool = False) -> str:
    icon = "🟢" if data["signal"] == "BUY" else "🔴"
    title = f"🧪 *TEST SEGNALE {data['signal']}*" if is_test else f"{icon} *SEGNALE 1m {data['signal']}*"
    return (
        f"{title}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `{data['symbol']}` (`{data['interval']}`)\n"
        f"🎯 *Ingresso:* `{data['entry']:.2f}`\n"
        f"🛑 *Stop Loss (SL):* `{data['sl']:.2f}`\n"
        f"✅ *Take Profit (TP):* `{data['tp']:.2f}`\n"
        f"📉 *RSI:* `{data['rsi']:.1f}` | *RR:* `1:{RR_RATIO}`\n"
        f"🕒 *Aggiornamento:* `{data['candle_time']}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ _Segnale rapido (anche con valori negativi): verifica su MT5._"
    )


# ==========================================
# TESTI DEI COMANDI
# ==========================================
def build_welcome_text() -> str:
    return (
        "🤖 *GOLD & MT5 SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `{SYMBOL}` | ⏱ *TF:* `{INTERVAL}`\n"
        f"🔄 *Segnali automatici:* ogni `{CHECK_SECONDS}s` (1 min)\n"
        "🔔 *Avvisi automatici:* `ATTIVI ✅`\n\n"
        "Usa il pulsante *Menu* in basso a sinistra oppure i tasti rapidi qui sotto:"
    )


def build_help_text() -> str:
    return (
        "📖 *GUIDA & COMANDI DISPONIBILI*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "▶️ `/start` — Avvia il bot e attiva gli avvisi ogni 1 min\n"
        "🔍 `/scan` — Invia subito un segnale aggiornato\n"
        "📊 `/price` — Mostra prezzo live, EMA 5/13 e RSI\n"
        "🧪 `/test` — Invia un segnale di prova simulato\n"
        "📡 `/status` — Controlla stato avvisi e impostazioni\n"
        "⚙️ `/asset` — Dettagli su simbolo, timeframe e frequenza\n"
        "⏸️ `/stop` — Metti in pausa gli avvisi automatici\n"
        "❓ `/help` — Mostra questo menu di aiuto"
    )


def build_status_text(chat_id: int) -> str:
    is_active = chat_id in subscribed_chats
    stato = "ATTIVI ✅" if is_active else "IN PAUSA ⏸️"
    return (
        "📡 *STATO SISTEMA*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Avvisi chat:* {stato}\n"
        f"• *Asset:* `{SYMBOL}`\n"
        f"• *Timeframe:* `{INTERVAL}`\n"
        f"• *Frequenza segnali:* ogni `{CHECK_SECONDS}s` (1 min)\n"
        f"• *RSI negativo attivo:* `{'SI' if ALLOW_NEGATIVE_RSI else 'NO'}`\n"
        f"• *Risk/Reward:* `1:{RR_RATIO}`"
    )


def build_asset_text() -> str:
    return (
        "⚙️ *CONFIGURAZIONE ASSET*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Simbolo:* `{SYMBOL}`\n"
        f"⏱ *Timeframe:* `{INTERVAL}`\n"
        f"🔄 *Intervallo invio:* `{CHECK_SECONDS}s` (ogni minuto)\n"
        f"📐 *Medie Mobili:* `EMA 5` / `EMA 13`\n"
        f"🎯 *Gestione Rischio:* TP `1:{RR_RATIO}`"
    )


# ==========================================
# HANDLER COMANDI TELEGRAM
# ==========================================
async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.add(update.effective_chat.id)
    await update.message.reply_text(
        build_welcome_text(),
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
        "⏸️ *Avvisi automatici messi in pausa.*\nPremi *Attiva Avvisi* o usa `/start` per riattivarli.",
        parse_mode="Markdown",
        reply_markup=main_keyboard(),
    )


async def test_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    fake_setup = {
        "signal": "SELL",
        "symbol": SYMBOL,
        "interval": INTERVAL,
        "entry": 2652.40,
        "sl": 2657.60,
        "tp": 2644.60,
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
    await update.message.reply_text("⏳ Recupero dati live...")
    try:
        snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL, True)
        if not snap:
            await update.message.reply_text("⚠️ Dati di mercato non disponibili al momento.")
            return
        msg = (
            f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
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
        snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL, True)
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


# ==========================================
# GESTIONE PULSANTI INLINE (TASTIERA)
# ==========================================
async def button_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query or not query.message or not update.effective_chat:
        return
    await query.answer()

    chat_id = update.effective_chat.id
    action = query.data

    if action == "cmd_start":
        subscribed_chats.add(chat_id)
        await query.message.reply_text(
            build_welcome_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_stop":
        subscribed_chats.discard(chat_id)
        await query.message.reply_text(
            "⏸️ *Avvisi automatici messi in pausa.*",
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_status":
        await query.message.reply_text(
            build_status_text(chat_id),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_asset":
        await query.message.reply_text(
            build_asset_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_help":
        await query.message.reply_text(
            build_help_text(),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_test":
        fake_setup = {
            "signal": "SELL",
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "entry": 2652.40,
            "sl": 2657.60,
            "tp": 2644.60,
            "rsi": -18.4,
            "candle_time": "SIMULAZIONE TEST (1m)",
        }
        await query.message.reply_text(
            format_signal_message(fake_setup, is_test=True),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_price":
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL, True)
            if not snap:
                await query.message.reply_text("⚠️ Dati non disponibili al momento.")
                return
            msg = (
                f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💵 *Prezzo attuale:* `{snap['entry']:.2f}`\n"
                f"📈 *Direzione:* {snap['trend']}\n"
                f"⚡ *EMA 5:* `{snap['ema_fast']:.2f}` | *EMA 13:* `{snap['ema_slow']:.2f}`\n"
                f"📉 *RSI:* `{snap['rsi']:.1f}`\n"
                f"🕒 *Ultimo agg.:* `{snap['candle_time']}`"
            )
            await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
        except Exception as exc:
            await query.message.reply_text(f"❌ Errore: `{exc}`", parse_mode="Markdown")
    elif action == "cmd_scan":
        subscribed_chats.add(chat_id)
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL, True)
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
# LOOP AUTOMATICO OGNI 1 MINUTO
# ==========================================
async def scanner_loop(app) -> None:
    global last_sent_key
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        if not subscribed_chats:
            continue

        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL, True)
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


async def post_init(app) -> None:
    await app.bot.set_my_commands(
        [
            BotCommand("start", "▶️ Avvia bot e attiva avvisi 1m"),
            BotCommand("scan", "🔍 Invia subito un segnale"),
            BotCommand("price", "📊 Prezzo live, EMA e RSI"),
            BotCommand("test", "🧪 Invia segnale di prova"),
            BotCommand("status", "📡 Stato bot e impostazioni"),
            BotCommand("asset", "⚙️ Dettagli asset e frequenza"),
            BotCommand("stop", "⏸️ Metti in pausa gli avvisi"),
            BotCommand("help", "❓ Guida e lista comandi"),
        ]
    )
    asyncio.create_task(scanner_loop(app))


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Token Telegram mancante.")

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("test", test_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("asset", asset_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CallbackQueryHandler(button_callback))

    print("Trading Signal Bot PRO (1m) avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
