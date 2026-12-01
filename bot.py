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
INTERVAL = os.environ.get("TRADE_INTERVAL", "5m").strip()
CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "120"))
RR_RATIO = float(os.environ.get("RR_RATIO", "1.5"))

subscribed_chats: set[int] = set()
last_signal_key: str | None = None


# ==========================================
# ANALISI TECNICA (EMA 5/13 + RSI 14)
# ==========================================
def get_market_snapshot(symbol: str, interval: str) -> dict | None:
    df = yf.download(symbol, period="5d", interval=interval, progress=False, auto_adjust=True)
    if df is None or df.empty or len(df) < 30:
        return None

    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    close = df["Close"].dropna()
    high = df["High"].dropna()
    low = df["Low"].dropna()
    if len(close) < 30:
        return None

    ema_fast = close.ewm(span=5, adjust=False).mean()
    ema_slow = close.ewm(span=13, adjust=False).mean()

    delta = close.diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))

    last_close = float(close.iloc[-1])
    fast_now, fast_prev = float(ema_fast.iloc[-1]), float(ema_fast.iloc[-2])
    slow_now, slow_prev = float(ema_slow.iloc[-1]), float(ema_slow.iloc[-2])
    rsi_now = float(rsi.iloc[-1])

    recent_low = float(low.iloc[-8:-1].min())
    recent_high = float(high.iloc[-8:-1].max())
    candle_time = str(df.index[-1])

    signal = None
    sl = None
    tp = None

    if fast_prev <= slow_prev and fast_now > slow_now and 35 <= rsi_now <= 72:
        risk = max(last_close - recent_low, last_close * 0.0012)
        signal = "BUY"
        sl = last_close - risk
        tp = last_close + (risk * RR_RATIO)

    elif fast_prev >= slow_prev and fast_now < slow_now and 28 <= rsi_now <= 65:
        risk = max(recent_high - last_close, last_close * 0.0012)
        signal = "SELL"
        sl = last_close + risk
        tp = last_close - (risk * RR_RATIO)

    trend = "RIALZISTA 📈" if fast_now > slow_now else "RIBASSISTA 📉"

    return {
        "signal": signal,
        "symbol": symbol,
        "interval": interval,
        "entry": last_close,
        "sl": sl,
        "tp": tp,
        "ema_fast": fast_now,
        "ema_slow": slow_now,
        "rsi": rsi_now,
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
    title = f"🧪 *TEST SEGNALE {data['signal']}*" if is_test else f"{icon} *NUOVO SEGNALE {data['signal']}*"
    return (
        f"{title}\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `{data['symbol']}` (`{data['interval']}`)\n"
        f"🎯 *Ingresso:* `{data['entry']:.2f}`\n"
        f"🛑 *Stop Loss (SL):* `{data['sl']:.2f}`\n"
        f"✅ *Take Profit (TP):* `{data['tp']:.2f}`\n"
        f"📈 *RSI (14):* `{data['rsi']:.1f}` | *RR:* `1:{RR_RATIO}`\n"
        f"🕒 *Candela:* `{data['candle_time']}`\n"
        f"━━━━━━━━━━━━━━━━━━━━\n"
        f"⚠️ _Controlla spread e quotazione su MT5 prima di aprire._"
    )


# ==========================================
# TESTI DEI COMANDI
# ==========================================
def build_welcome_text() -> str:
    return (
        "🤖 *GOLD & MT5 SIGNAL BOT PRO*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Asset:* `{SYMBOL}` | ⏱ *TF:* `{INTERVAL}`\n"
        f"🔄 *Scansione:* ogni `{CHECK_SECONDS}s` (2 min)\n"
        "🔔 *Avvisi automatici:* `ATTIVI ✅`\n\n"
        "Usa il pulsante *Menu* in basso a sinistra oppure i tasti rapidi qui sotto:"
    )


def build_help_text() -> str:
    return (
        "📖 *GUIDA & COMANDI DISPONIBILI*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        "▶️ `/start` — Avvia il bot e attiva gli avvisi 24/7\n"
        "🔍 `/scan` — Cerca subito un segnale BUY/SELL\n"
        "📊 `/price` — Mostra prezzo live, EMA 5/13 e RSI\n"
        "🧪 `/test` — Invia un segnale di prova simulato\n"
        "📡 `/status` — Controlla stato avvisi e impostazioni\n"
        "⚙️ `/asset` — Dettagli su simbolo, timeframe e strategia\n"
        "⏸️ `/stop` — Metti in pausa gli avvisi automatici\n"
        "❓ `/help` — Mostra questo menu di aiuto"
    )


def build_status_text(chat_id: int) -> str:
    is_active = chat_id in subscribed_chats
    stato = "ATTIVI ✅" if is_active else "IN PAUSA ⏸️"
    return (
        "📡 *STATO SISTEMA & STRATEGIA*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"• *Avvisi chat:* {stato}\n"
        f"• *Asset:* `{SYMBOL}`\n"
        f"• *Timeframe:* `{INTERVAL}`\n"
        f"• *Frequenza check:* ogni `{CHECK_SECONDS}s`\n"
        f"• *Strategia:* `EMA 5 / EMA 13 + RSI 14`\n"
        f"• *Risk/Reward:* `1:{RR_RATIO}`"
    )


def build_asset_text() -> str:
    return (
        "⚙️ *CONFIGURAZIONE ASSET & STRATEGIA*\n"
        "━━━━━━━━━━━━━━━━━━━━\n"
        f"🏅 *Simbolo Yahoo:* `{SYMBOL}` (Oro Futures / XAUUSD)\n"
        f"⏱ *Timeframe:* `{INTERVAL}`\n"
        f"📐 *Medie Mobili:* `EMA 5` (veloce) / `EMA 13` (lenta)\n"
        f"📊 *Filtro RSI:* BUY `35-72` | SELL `28-65`\n"
        f"🎯 *Gestione Rischio:* SL su swing 7 candele, TP `1:{RR_RATIO}`"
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
        "signal": "BUY",
        "symbol": SYMBOL,
        "interval": INTERVAL,
        "entry": 2652.40,
        "sl": 2647.20,
        "tp": 2660.20,
        "rsi": 56.4,
        "candle_time": "SIMULAZIONE TEST",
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
        snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
        if not snap:
            await update.message.reply_text("⚠️ Dati di mercato non disponibili al momento.")
            return
        msg = (
            f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
            f"━━━━━━━━━━━━━━━━━━━━\n"
            f"💵 *Prezzo attuale:* `{snap['entry']:.2f}`\n"
            f"📈 *Trend EMA:* {snap['trend']}\n"
            f"⚡ *EMA 5:* `{snap['ema_fast']:.2f}` | *EMA 13:* `{snap['ema_slow']:.2f}`\n"
            f"📊 *RSI (14):* `{snap['rsi']:.1f}`\n"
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
            await update.message.reply_text("⚠️ Impossibile scaricare le candele ora.")
            return

        if snap["signal"]:
            await update.message.reply_text(
                format_signal_message(snap),
                parse_mode="Markdown",
                reply_markup=main_keyboard(),
            )
        else:
            msg = (
                f"🔎 *NESSUN SEGNALE OPERATIVO ORA*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"🏅 *Asset:* `{snap['symbol']}` (`{snap['interval']}`)\n"
                f"💵 *Prezzo:* `{snap['entry']:.2f}` | *RSI:* `{snap['rsi']:.1f}`\n"
                f"📈 *Trend:* {snap['trend']}\n\n"
                f"_In attesa di un nuovo incrocio EMA 5/13 valido._"
            )
            await update.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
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
            "signal": "BUY",
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "entry": 2652.40,
            "sl": 2647.20,
            "tp": 2660.20,
            "rsi": 56.4,
            "candle_time": "SIMULAZIONE TEST",
        }
        await query.message.reply_text(
            format_signal_message(fake_setup, is_test=True),
            parse_mode="Markdown",
            reply_markup=main_keyboard(),
        )
    elif action == "cmd_price":
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
            if not snap:
                await query.message.reply_text("⚠️ Dati non disponibili al momento.")
                return
            msg = (
                f"📊 *PANORAMICA LIVE — {snap['symbol']} ({snap['interval']})*\n"
                f"━━━━━━━━━━━━━━━━━━━━\n"
                f"💵 *Prezzo attuale:* `{snap['entry']:.2f}`\n"
                f"📈 *Trend EMA:* {snap['trend']}\n"
                f"⚡ *EMA 5:* `{snap['ema_fast']:.2f}` | *EMA 13:* `{snap['ema_slow']:.2f}`\n"
                f"📊 *RSI (14):* `{snap['rsi']:.1f}`\n"
                f"🕒 *Ultimo agg.:* `{snap['candle_time']}`"
            )
            await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
        except Exception as exc:
            await query.message.reply_text(f"❌ Errore: `{exc}`", parse_mode="Markdown")
    elif action == "cmd_scan":
        subscribed_chats.add(chat_id)
        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
            if not snap:
                await query.message.reply_text("⚠️ Dati non disponibili al momento.")
                return
            if snap["signal"]:
                await query.message.reply_text(
                    format_signal_message(snap),
                    parse_mode="Markdown",
                    reply_markup=main_keyboard(),
                )
            else:
                msg = (
                    f"🔎 *NESSUN SEGNALE OPERATIVO ORA*\n"
                    f"━━━━━━━━━━━━━━━━━━━━\n"
                    f"🏅 *Asset:* `{snap['symbol']}` (`{snap['interval']}`)\n"
                    f"💵 *Prezzo:* `{snap['entry']:.2f}` | *RSI:* `{snap['rsi']:.1f}`\n"
                    f"📈 *Trend:* {snap['trend']}\n\n"
                    f"_In attesa di un nuovo incrocio EMA 5/13 valido._"
                )
                await query.message.reply_text(msg, parse_mode="Markdown", reply_markup=main_keyboard())
        except Exception as exc:
            await query.message.reply_text(f"❌ Errore: `{exc}`", parse_mode="Markdown")


# ==========================================
# LOOP AUTOMATICO OGNI 2 MINUTI
# ==========================================
async def scanner_loop(app) -> None:
    global last_signal_key
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        if not subscribed_chats:
            continue

        try:
            snap = await asyncio.to_thread(get_market_snapshot, SYMBOL, INTERVAL)
            if not snap or not snap["signal"]:
                continue

            signal_key = f"{snap['signal']}_{snap['candle_time']}"
            if signal_key == last_signal_key:
                continue

            last_signal_key = signal_key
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
            BotCommand("start", "▶️ Avvia bot e attiva avvisi"),
            BotCommand("scan", "🔍 Scansiona subito il mercato"),
            BotCommand("price", "📊 Prezzo live, EMA e RSI"),
            BotCommand("test", "🧪 Invia segnale di prova"),
            BotCommand("status", "📡 Stato bot e strategia"),
            BotCommand("asset", "⚙️ Dettagli asset e filtri"),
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

    print("Trading Signal Bot PRO avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
