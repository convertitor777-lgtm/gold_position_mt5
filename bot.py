import asyncio
import os
import pandas as pd
import yfinance as yf
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

TOKEN = os.environ.get("BOT_TOKEN", "9244098296:AAGYOA-nyviRpl8oW0AvCR-OaPI2nkSA5KU").strip()

SYMBOL = os.environ.get("TRADE_SYMBOL", "GC=F").strip()
INTERVAL = os.environ.get("TRADE_INTERVAL", "15m").strip()
CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "300"))
RR_RATIO = float(os.environ.get("RR_RATIO", "1.5"))

subscribed_chats: set[int] = set()
last_signal_key: str | None = None


def analyze_market(symbol: str, interval: str) -> dict | None:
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

    ema_fast = close.ewm(span=9, adjust=False).mean()
    ema_slow = close.ewm(span=21, adjust=False).mean()

    delta = close.diff()
    gain = delta.where(delta > 0, 0.0).rolling(14).mean()
    loss = (-delta.where(delta < 0, 0.0)).rolling(14).mean()
    rs = gain / loss.replace(0, 1e-9)
    rsi = 100 - (100 / (1 + rs))

    last_close = float(close.iloc[-1])
    prev_close = float(close.iloc[-2])

    fast_now, fast_prev = float(ema_fast.iloc[-1]), float(ema_fast.iloc[-2])
    slow_now, slow_prev = float(ema_slow.iloc[-1]), float(ema_slow.iloc[-2])
    rsi_now = float(rsi.iloc[-1])

    recent_low = float(low.iloc[-8:-1].min())
    recent_high = float(high.iloc[-8:-1].max())

    signal = None
    sl = None
    tp = None

    if fast_prev <= slow_prev and fast_now > slow_now and 45 <= rsi_now <= 68:
        risk = max(last_close - recent_low, last_close * 0.0015)
        signal = "BUY"
        sl = last_close - risk
        tp = last_close + (risk * RR_RATIO)

    elif fast_prev >= slow_prev and fast_now < slow_now and 32 <= rsi_now <= 55:
        risk = max(recent_high - last_close, last_close * 0.0015)
        signal = "SELL"
        sl = last_close + risk
        tp = last_close - (risk * RR_RATIO)

    if not signal:
        return None

    candle_time = str(df.index[-1])
    return {
        "signal": signal,
        "symbol": symbol,
        "interval": interval,
        "entry": last_close,
        "prev_close": prev_close,
        "sl": sl,
        "tp": tp,
        "rsi": rsi_now,
        "candle_time": candle_time,
    }


def format_signal_message(data: dict) -> str:
    icon = "🟢" if data["signal"] == "BUY" else "🔴"
    return (
        f"{icon} *SEGNALE {data['signal']}* — `{data['symbol']}` ({data['interval']})\n\n"
        f"• *Ingresso indicativo:* `{data['entry']:.2f}`\n"
        f"• *Stop Loss (SL):* `{data['sl']:.2f}`\n"
        f"• *Take Profit (TP):* `{data['tp']:.2f}`\n"
        f"• *RSI (14):* `{data['rsi']:.1f}`\n"
        f"• *Candela:* `{data['candle_time']}`\n\n"
        "⚠️ _Verifica prezzo, spread e volatilità su MT5 prima di aprire l'operazione._"
    )


def commands_text() -> str:
    return (
        "📋 *Comandi disponibili:*\n"
        "• `/start` — attiva gli avvisi automatici in questa chat\n"
        "• `/help` — mostra questa lista comandi\n"
        "• `/scan` — analizza subito il mercato e cerca un setup\n"
        "• `/status` — mostra asset, timeframe e stato avvisi\n"
        "• `/asset` — mostra come cambiare asset o timeframe\n"
        "• `/stop` — disattiva gli avvisi automatici in questa chat"
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    subscribed_chats.add(chat_id)
    await update.message.reply_text(
        "📊 *Bot Segnali Attivo*\n\n"
        f"Asset: `{SYMBOL}` | Timeframe: `{INTERVAL}`\n"
        "Avvisi automatici: *ATTIVI*\n\n"
        f"{commands_text()}",
        parse_mode="Markdown",
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(commands_text(), parse_mode="Markdown")


async def status_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    is_active = update.effective_chat.id in subscribed_chats
    stato = "ATTIVI ✅" if is_active else "PAUSA ⏸️"
    await update.message.reply_text(
        "📡 *Stato Bot*\n\n"
        f"• *Asset:* `{SYMBOL}`\n"
        f"• *Timeframe:* `{INTERVAL}`\n"
        f"• *Controllo ogni:* `{CHECK_SECONDS}s`\n"
        f"• *Rischio/Rendimento (RR):* `1:{RR_RATIO}`\n"
        f"• *Avvisi chat:* {stato}",
        parse_mode="Markdown",
    )


async def asset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "⚙️ *Configurazione Asset*\n\n"
        f"Attuale: `{SYMBOL}` su `{INTERVAL}`\n"
        "Per cambiarlo su Render imposta nelle variabili d'ambiente:\n"
        "• `TRADE_SYMBOL` (es. `GC=F` per l'oro)\n"
        "• `TRADE_INTERVAL` (es. `5m`, `15m`, `1h`)",
        parse_mode="Markdown",
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.discard(update.effective_chat.id)
    await update.message.reply_text(
        "⏸️ *Avvisi automatici disattivati* per questa chat.\nUsa `/start` per riattivarli.",
        parse_mode="Markdown",
    )


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.add(update.effective_chat.id)
    await update.message.reply_text("🔍 Analisi in corso...")

    try:
        setup = await asyncio.to_thread(analyze_market, SYMBOL, INTERVAL)
        if setup:
            await update.message.reply_text(format_signal_message(setup), parse_mode="Markdown")
        else:
            await update.message.reply_text(
                f"Nessun nuovo setup `{SYMBOL}` (`{INTERVAL}`) con i filtri attuali.",
                parse_mode="Markdown",
            )
    except Exception as exc:
        await update.message.reply_text(f"Errore durante l'analisi: `{exc}`", parse_mode="Markdown")


async def scanner_loop(app) -> None:
    global last_signal_key
    while True:
        await asyncio.sleep(CHECK_SECONDS)
        if not subscribed_chats:
            continue

        try:
            setup = await asyncio.to_thread(analyze_market, SYMBOL, INTERVAL)
            if not setup:
                continue

            signal_key = f"{setup['signal']}_{setup['candle_time']}"
            if signal_key == last_signal_key:
                continue

            last_signal_key = signal_key
            msg = format_signal_message(setup)

            for chat_id in list(subscribed_chats):
                try:
                    await app.bot.send_message(chat_id=chat_id, text=msg, parse_mode="Markdown")
                except Exception:
                    pass
        except Exception as exc:
            print(f"Errore loop scanner: {exc}", flush=True)


async def post_init(app) -> None:
    asyncio.create_task(scanner_loop(app))


def main() -> None:
    if not TOKEN:
        raise RuntimeError("Token Telegram mancante.")

    app = ApplicationBuilder().token(TOKEN).post_init(post_init).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("status", status_cmd))
    app.add_handler(CommandHandler("asset", asset_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))

    print("Trading Signal Bot avviato!", flush=True)
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
