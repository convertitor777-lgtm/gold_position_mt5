import asyncio
import logging
import os
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import zoneinfo

import numpy as np
import pandas as pd
import yfinance as yf
from telegram import ReplyKeyboardMarkup, Update
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
logger = logging.getLogger(__name__)

ROME_TZ = zoneinfo.ZoneInfo("Europe/Rome")

BOT_TOKEN = (
    os.getenv("BOT_TOKEN") or "9244098296:AAGYOA-nyviRpl8oW0AvCR-OaPI2nkSA5KU"
).strip()

DEFAULT_OFFSET = float(os.getenv("DEFAULT_OFFSET", "1.0"))
MAX_JUMP_ALLOWED = float(os.getenv("MAX_JUMP_ALLOWED", "15.0"))
SL_POINTS = float(os.getenv("SL_POINTS", "4.0"))
TP_POINTS = float(os.getenv("TP_POINTS", "6.0"))
GROUP_CHAT_IDS_RAW = os.getenv("GROUP_CHAT_IDS", "").strip()

STATE = {
    "offset": DEFAULT_OFFSET,
    "last_raw_price": None,
    "last_aligned_price": None,
    "last_source": "MT5 Live Feed",
    "last_sync_time": None,
    "signals_sent": 0,
    "buy_count": 0,
    "sell_count": 0,
}

MAIN_KEYBOARD = ReplyKeyboardMarkup(
    [
        ["⚡ Segnale Live Ora", "📊 Prezzo MT5 Live"],
        ["🎯 Calibra con MT5", "📈 Statistiche"],
        ["▶️ Attiva Loop 1m", "⏸️ Pausa Loop 1m"],
        ["📢 Gruppi (5m)", "❓ Comandi"],
    ],
    resize_keyboard=True,
)


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        return


def start_health_server():
    port_str = os.getenv("PORT")
    if not port_str:
        return
    try:
        port = int(port_str)
    except ValueError:
        port = 10000

    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()


def now_rome_str() -> str:
    return datetime.now(ROME_TZ).strftime("%d/%m/%Y %H:%M:%S")


def compute_rsi(series: pd.Series, period: int = 14) -> float:
    if len(series) < period + 1:
        return 50.0
    delta = series.diff()
    gain = delta.clip(lower=0).rolling(window=period).mean()
    loss = (-delta.clip(upper=0)).rolling(window=period).mean()
    rs = gain / loss.replace(0, np.nan)
    rsi = 100 - (100 / (1 + rs))
    val = rsi.iloc[-1]
    return float(val) if pd.notna(val) else 50.0


def fetch_market_snapshot() -> dict:
    # Usiamo solo GC=F (Gold Futures in USD) per evitare feed spot inversi o sballati
    candidates = [
        ("GC=F", "1m", "1d", "MT5 Feed Live 1m"),
        ("GC=F", "5m", "2d", "MT5 Feed Live 5m"),
        ("GC=F", "15m", "5d", "MT5 Feed Live 15m"),
    ]

    last_error = None
    for ticker, interval, period, label in candidates:
        try:
            df = yf.download(
                tickers=ticker,
                interval=interval,
                period=period,
                progress=False,
                auto_adjust=False,
            )
            if df is None or df.empty:
                continue

            if isinstance(df.columns, pd.MultiIndex):
                close = df["Close"].iloc[:, 0].dropna()
            else:
                close = df["Close"].dropna()

            if close.empty:
                continue

            # Prendiamo l'ultimo valore reale per seguire subito su e giù senza ritardi
            raw_price = float(close.iloc[-1])
            if raw_price <= 0:
                continue

            prev_raw = STATE.get("last_raw_price")
            if prev_raw is not None and abs(raw_price - prev_raw) > MAX_JUMP_ALLOWED:
                logger.warning(
                    "Sbalzo anomalo ignorato su %s: %.2f vs %.2f",
                    ticker,
                    raw_price,
                    prev_raw,
                )
                continue

            ema5_val = float(close.ewm(span=5, adjust=False).mean().iloc[-1])
            ema13_val = float(close.ewm(span=13, adjust=False).mean().iloc[-1])
            rsi_val = compute_rsi(close, 14)

            offset = float(STATE["offset"])
            aligned_price = round(raw_price + offset, 2)
            ema5_aligned = round(ema5_val + offset, 2)
            ema13_aligned = round(ema13_val + offset, 2)

            STATE["last_raw_price"] = round(raw_price, 2)
            STATE["last_aligned_price"] = aligned_price
            STATE["last_source"] = label

            direction = "BUY" if ema5_aligned >= ema13_aligned else "SELL"
            trend_label = "RIALZISTA" if direction == "BUY" else "RIBASSISTA"

            if direction == "BUY":
                sl_price = round(aligned_price - SL_POINTS, 2)
                tp_price = round(aligned_price + TP_POINTS, 2)
            else:
                sl_price = round(aligned_price + SL_POINTS, 2)
                tp_price = round(aligned_price - TP_POINTS, 2)

            rr_ratio = round(TP_POINTS / SL_POINTS, 2) if SL_POINTS > 0 else 1.5

            return {
                "raw_price": round(raw_price, 2),
                "offset": round(offset, 2),
                "aligned_price": aligned_price,
                "ema5": ema5_aligned,
                "ema13": ema13_aligned,
                "rsi": round(rsi_val, 1),
                "direction": direction,
                "trend_label": trend_label,
                "sl_price": sl_price,
                "tp_price": tp_price,
                "rr": rr_ratio,
                "source": label,
                "time_str": now_rome_str(),
            }
        except Exception as exc:
            last_error = exc
            logger.warning("Errore feed %s: %s", ticker, exc)
            continue

    raise RuntimeError(f"Feed temporaneamente non disponibile: {last_error}")


def format_price_message(data: dict) -> str:
    sign = "+" if data["offset"] >= 0 else ""
    return (
        f"📊 *MT5 PREZZO LIVE — XAU/USD*\n"
        f"• Prezzo Attuale: *{data['aligned_price']:.2f}*\n"
        f"• Feed: `{data['raw_price']:.2f}` (`{sign}{data['offset']:.2f}`)\n"
        f"• Trend: *{data['trend_label']}*\n"
        f"• EMA 5/13: `{data['ema5']:.2f}` / `{data['ema13']:.2f}`\n"
        f"• RSI (14): `{data['rsi']:.1f}`\n"
        f"• Ora IT: `{data['time_str']}`"
    )


def format_signal_message(data: dict) -> str:
    sign = "+" if data["offset"] >= 0 else ""
    side = "🟢 BUY" if data["direction"] == "BUY" else "🔴 SELL"
    return (
        f"⚡ *MT5 SEGNALE LIVE {side} — XAU/USD*\n"
        f"• Ingresso Live: *{data['aligned_price']:.2f}*\n"
        f"• Stop Loss (SL): *{data['sl_price']:.2f}* (`{SL_POINTS:.1f}` pt)\n"
        f"• Take Profit (TP): *{data['tp_price']:.2f}* (`+{TP_POINTS:.1f}` pt)\n"
        f"• R:R: `1:{data['rr']}` | Trend: *{data['trend_label']}*\n"
        f"• EMA 5/13: `{data['ema5']:.2f}` / `{data['ema13']:.2f}`\n"
        f"• RSI (14): `{data['rsi']:.1f}`\n"
        f"• Feed: `{data['raw_price']:.2f}` (`{sign}{data['offset']:.2f}`)\n"
        f"• Ora IT: `{data['time_str']}`"
    )


def register_signal_stats(direction: str):
    STATE["signals_sent"] += 1
    if direction == "BUY":
        STATE["buy_count"] += 1
    else:
        STATE["sell_count"] += 1


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sign = "+" if STATE["offset"] >= 0 else ""
    await update.message.reply_text(
        f"🤖 *MetaTrader 5 XAU/USD Signal Bot*\n"
        f"Prezzo live automatico con scarto `{sign}{STATE['offset']:.2f}`.",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def price_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await asyncio.to_thread(fetch_market_snapshot)
        await update.message.reply_text(
            format_price_message(data), parse_mode="Markdown", reply_markup=MAIN_KEYBOARD
        )
    except Exception as exc:
        await update.message.reply_text(
            f"⚠️ Errore aggiornamento prezzo: `{exc}`",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )


async def scan_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    try:
        data = await asyncio.to_thread(fetch_market_snapshot)
        register_signal_stats(data["direction"])
        await update.message.reply_text(
            format_signal_message(data), parse_mode="Markdown", reply_markup=MAIN_KEYBOARD
        )
    except Exception as exc:
        await update.message.reply_text(
            f"⚠️ Errore generazione segnale: `{exc}`",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "Usa `/sync <prezzo>` (es. `/sync 3780`).",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    try:
        target_price = float(context.args[0].replace(",", "."))
    except ValueError:
        await update.message.reply_text(
            "❌ Prezzo non valido.",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    try:
        data = await asyncio.to_thread(fetch_market_snapshot)
        raw_price = data["raw_price"]
        new_offset = round(target_price - raw_price, 2)
        STATE["offset"] = new_offset
        STATE["last_aligned_price"] = round(raw_price + new_offset, 2)
        STATE["last_sync_time"] = now_rome_str()
        sign = "+" if new_offset >= 0 else ""
        await update.message.reply_text(
            f"🎯 *Calibrazione MT5 Completata!*\n"
            f"• Feed: `{raw_price:.2f}`\n"
            f"• Prezzo MT5: *{target_price:.2f}*\n"
            f"• Nuovo Offset: *{sign}{new_offset:.2f}*",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
    except Exception as exc:
        await update.message.reply_text(
            f"⚠️ Errore calibrazione: `{exc}`",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )


async def setoffset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text(
            "Usa `/setoffset 1.0`.",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    try:
        val = round(float(context.args[0].replace(",", ".")), 2)
    except ValueError:
        await update.message.reply_text(
            "❌ Valore non valido.",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    STATE["offset"] = val
    sign = "+" if val >= 0 else ""
    await update.message.reply_text(
        f"✅ Offset impostato su *{sign}{val:.2f}*.",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def resetoffset_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    STATE["offset"] = DEFAULT_OFFSET
    sign = "+" if DEFAULT_OFFSET >= 0 else ""
    await update.message.reply_text(
        f"♻️ Offset ripristinato su *{sign}{DEFAULT_OFFSET:.2f}*.",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    sign = "+" if STATE["offset"] >= 0 else ""
    last_price = (
        f"{STATE['last_aligned_price']:.2f}"
        if STATE["last_aligned_price"] is not None
        else "N/D"
    )
    await update.message.reply_text(
        f"📈 *Statistiche MT5 Bot*\n"
        f"• Segnali inviati: *{STATE['signals_sent']}* (BUY `{STATE['buy_count']}` | SELL `{STATE['sell_count']}`)\n"
        f"• Offset attivo: *{sign}{STATE['offset']:.2f}*\n"
        f"• Ultimo prezzo live: *{last_price}*\n"
        f"• Ultima sync: `{STATE['last_sync_time'] or 'Automatica'}`",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "❓ *Comandi Disponibili*\n"
        "• `/price` — Prezzo live MT5 aggiornato\n"
        "• `/scan` — Segnale live sul momento\n"
        "• `/sync <prezzo>` — Calibra l'offset su MT5\n"
        "• `/setoffset <valore>` — Imposta scarto manuale\n"
        "• `/resetoffset` — Ripristina scarto base\n"
        "• `/loop1m` e `/stop1m` — Loop automatico 1 minuto\n"
        "• `/groups` — Invio segnali gruppi ogni 5 minuti\n"
        "• `/stats` — Statistiche",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def loop_1m_callback(context: ContextTypes.DEFAULT_TYPE):
    chat_id = context.job.chat_id
    try:
        data = await asyncio.to_thread(fetch_market_snapshot)
        register_signal_stats(data["direction"])
        await context.bot.send_message(
            chat_id=chat_id,
            text=format_signal_message(data),
            parse_mode="Markdown",
        )
    except Exception as exc:
        logger.warning("Errore loop 1m: %s", exc)


async def loop1m_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    job_name = f"loop_1m_{chat_id}"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()

    context.job_queue.run_repeating(
        loop_1m_callback, interval=60, first=1, chat_id=chat_id, name=job_name
    )
    await update.message.reply_text(
        "▶️ *Loop 1 minuto attivato.*",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def stop1m_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    job_name = f"loop_1m_{chat_id}"
    removed = 0
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()
        removed += 1

    await update.message.reply_text(
        "⏸️ *Loop 1 minuto fermato.*" if removed else "ℹ️ Nessun loop 1 minuto attivo.",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def group_5m_callback(context: ContextTypes.DEFAULT_TYPE):
    group_ids = context.job.data or []
    if not group_ids:
        return
    try:
        data = await asyncio.to_thread(fetch_market_snapshot)
        register_signal_stats(data["direction"])
        msg = format_signal_message(data)
        for gid in group_ids:
            try:
                await context.bot.send_message(chat_id=gid, text=msg, parse_mode="Markdown")
            except Exception as exc:
                logger.warning("Errore invio gruppo %s: %s", gid, exc)
    except Exception as exc:
        logger.warning("Errore fetch gruppi 5m: %s", exc)


async def groups_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not GROUP_CHAT_IDS_RAW:
        await update.message.reply_text(
            "ℹ️ Imposta `GROUP_CHAT_IDS` per attivare l'invio gruppi ogni 5 minuti.",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
        return

    group_ids = []
    for item in GROUP_CHAT_IDS_RAW.split(","):
        item = item.strip()
        if item:
            try:
                group_ids.append(int(item))
            except ValueError:
                group_ids.append(item)

    job_name = "groups_5m_broadcast"
    for job in context.job_queue.get_jobs_by_name(job_name):
        job.schedule_removal()

    context.job_queue.run_repeating(
        group_5m_callback, interval=300, first=1, name=job_name, data=group_ids
    )
    await update.message.reply_text(
        f"📢 *Loop gruppi (5m) attivato* (`{len(group_ids)}` chat).",
        parse_mode="Markdown",
        reply_markup=MAIN_KEYBOARD,
    )


async def handle_buttons(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = (update.message.text or "").strip()
    if text == "⚡ Segnale Live Ora":
        await scan_cmd(update, context)
    elif text == "📊 Prezzo MT5 Live":
        await price_cmd(update, context)
    elif text == "🎯 Calibra con MT5":
        await update.message.reply_text(
            "🎯 Scrivi `/sync <prezzo>` (es. `/sync 3780`) per allineare l'offset.",
            parse_mode="Markdown",
            reply_markup=MAIN_KEYBOARD,
        )
    elif text == "📈 Statistiche":
        await stats_cmd(update, context)
    elif text == "▶️ Attiva Loop 1m":
        await loop1m_cmd(update, context)
    elif text == "⏸️ Pausa Loop 1m":
        await stop1m_cmd(update, context)
    elif text == "📢 Gruppi (5m)":
        await groups_cmd(update, context)
    elif text == "❓ Comandi":
        await help_cmd(update, context)


def main():
    if not BOT_TOKEN:
        raise RuntimeError("Token del bot mancante.")

    start_health_server()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("price", price_cmd))
    app.add_handler(CommandHandler("scan", scan_cmd))
    app.add_handler(CommandHandler("sync", sync_cmd))
    app.add_handler(CommandHandler("setoffset", setoffset_cmd))
    app.add_handler(CommandHandler("resetoffset", resetoffset_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("loop1m", loop1m_cmd))
    app.add_handler(CommandHandler("stop1m", stop1m_cmd))
    app.add_handler(CommandHandler("groups", groups_cmd))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_buttons))

    logger.info("Bot MT5 XAU/USD avviato.")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
