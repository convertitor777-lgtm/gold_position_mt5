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


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    chat_id = update.effective_chat.id
    subscribed_chats.add(chat_id)
    await update.message.reply_text(
        "📊 *Bot Segnali Attivo*\n\n"
        f"Asset monitorato: `{SYMBOL}` (`{INTERVAL}`)\n"
        "Riceverai qui i setup quando scattano le condizioni.\n\n"
        "Comandi:\n"
        "• `/scan` — controlla subito il mercato\n"
        "• `/stop` — metti in pausa gli avvisi in questa chat",
        parse_mode="Markdown",
    )


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_chat:
        return
    subscribed_chats.discard(update.effective_chat.id)
    await update.message.reply_text("⏸️ Avvisi automatici disattivati per questa chat. Usa /start per riattivarli.")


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
                f"Nessun nuovo setup {SYMBOL} ({INTERVAL}) con i filtri attuali.",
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
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.
