import os
import time
import pandas as pd
import numpy as np
import yfinance as yf
import requests

# === LISTE DES ACTIFS SURVEILLÉS ===
FOREX_MAJORS = [
    "EURUSD=X", "GBPUSD=X", "USDJPY=X", "USDCHF=X",
    "USDCAD=X", "AUDUSD=X", "NZDUSD=X",
]

FOREX_CROSSES = [
    "EURGBP=X", "EURJPY=X", "GBPJPY=X", "AUDJPY=X",
    "EURAUD=X", "EURCHF=X", "GBPCHF=X", "CADJPY=X",
    "NZDJPY=X", "AUDCAD=X", "AUDNZD=X", "EURCAD=X",
    "GBPAUD=X", "GBPCAD=X",
]

CRYPTO_SYMBOLS = [
    "BTC-USD",
]

# === PARAMÈTRES STRATÉGIE & CORRÉLATION ===
EXEC_TF = os.getenv("EXEC_TF", "15m")
HTF_TF = "1h"

SESSION_START_GMT = 7
SESSION_END_GMT = 16
SCAN_BTC_24_7 = os.getenv("SCAN_BTC_24_7", "true").lower() == "true"

EMA_FAST = 20
EMA_SLOW = 50
VOL_LEN = 20
VOL_MULT = 1.5
ATR_LEN = 14
ATR_MULT = 1.5
RR_RATIO = 2.0

CORR_LOOKBACK = int(os.getenv("CORR_LOOKBACK", "48"))     # 48 bougies 15m = 12h
CORR_THRESHOLD = float(os.getenv("CORR_THRESHOLD", "0.75"))

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")


def fetch_data(symbol: str, interval: str, period: str) -> pd.DataFrame:
    df = yf.download(symbol, interval=interval, period=period, progress=False, auto_adjust=False)
    if df.empty or len(df) < 60:
        raise ValueError(f"Données insuffisantes pour {symbol} ({interval})")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df


def compute_rsi(series: pd.Series, length: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / length, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / length, adjust=False).mean()
    rs = gain / loss.replace(0, np.nan)
    return 100 - (100 / (1 + rs))


def compute_atr(df: pd.DataFrame, length: int = 14) -> pd.Series:
    high_low = df["High"] - df["Low"]
    high_close = (df["High"] - df["Close"].shift(1)).abs()
    low_close = (df["Low"] - df["Close"].shift(1)).abs()
    tr = pd.concat([high_low, high_close, low_close], axis=1).max(axis=1)
    return tr.ewm(alpha=1 / length, adjust=False).mean()


def compute_daily_vwap(df: pd.DataFrame) -> pd.Series:
    hlc3 = (df["High"] + df["Low"] + df["Close"]) / 3.0
    vol = df["Volume"].where(df["Volume"] > 0, 1.0)
    day_group = df.index.date
    cum_pv = (hlc3 * vol).groupby(day_group).cumsum()
    cum_v = vol.groupby(day_group).cumsum()
    return cum_pv / cum_v


def format_price(symbol: str, price: float) -> str:
    if "BTC" in symbol:
        return f"{price:.2f}"
    if "JPY" in symbol:
        return f"{price:.3f}"
    return f"{price:.5f}"


def clean_name(symbol: str) -> str:
    return symbol.replace("=X", "")


def send_ntfy(title: str, message: str, priority: str = "high", tags: str = "chart_with_upwards_trend") -> None:
    if not NTFY_TOPIC:
        raise ValueError("La variable d'environnement NTFY_TOPIC est manquante.")
    url = f"{NTFY_SERVER.rstrip('/')}/{NTFY_TOPIC}"
    resp = requests.post(
        url,
        data=message.encode("utf-8"),
        headers={
            "Title": title,
            "Priority": priority,
            "Tags": tags,
        },
        timeout=10,
    )
    resp.raise_for_status()


def analyze_symbol(symbol: str) -> dict | None:
    # 1. Tendance 1H sur la dernière bougie 1H clôturée (iloc[-2])
    df_htf = fetch_data(symbol, HTF_TF, period="30d")
    df_htf["ema_fast"] = df_htf["Close"].ewm(span=EMA_FAST, adjust=False).mean()
    df_htf["ema_slow"] = df_htf["Close"].ewm(span=EMA_SLOW, adjust=False).mean()

    htf_bar = df_htf.iloc[-2]
    htf_bull = (htf_bar["Close"] > htf_bar["ema_fast"]) and (htf_bar["ema_fast"] > htf_bar["ema_slow"])
    htf_bear = (htf_bar["Close"] < htf_bar["ema_fast"]) and (htf_bar["ema_fast"] < htf_bar["ema_slow"])

    if not htf_bull and not htf_bear:
        print(f"[{clean_name(symbol)}] Neutre en 1H — ignoré.")
        return None

    # 2. Unité d'exécution sur la dernière bougie clôturée (iloc[-2])
    df = fetch_data(symbol, EXEC_TF, period="5d")
    df["vwap"] = compute_daily_vwap(df)
    df["ema_fast"] = df["Close"].ewm(span=EMA_FAST, adjust=False).mean()
    df["ema_slow"] = df["Close"].ewm(span=EMA_SLOW, adjust=False).mean()
    df["rsi"] = compute_rsi(df["Close"], 14)
    df["atr"] = compute_atr(df, ATR_LEN)
    df["vol_avg"] = df["Volume"].rolling(VOL_LEN).mean()

    bar = df.iloc[-2]
    prev_bar = df.iloc[-3]

    has_volume_data = df["Volume"].tail(VOL_LEN).sum() > 0
    vol_spike = (bar["Volume"] > bar["vol_avg"] * VOL_MULT) if has_volume_data else True

    body = max(abs(bar["Close"] - bar["Open"]), 1e-9)
    lower_wick = min(bar["Open"], bar["Close"]) - bar["Low"]
    upper_wick = bar["High"] - max(bar["Open"], bar["Close"])

    bull_rejection = (bar["Close"] > bar["Open"]) and (lower_wick >= body * 0.6 or bar["Close"] > prev_bar["High"])
    bear_rejection = (bar["Close"] < bar["Open"]) and (upper_wick >= body * 0.6 or bar["Close"] < prev_bar["Low"])

    bull_signal = (
        htf_bull
        and bar["Close"] > bar["vwap"]
        and bar["ema_fast"] > bar["ema_slow"]
        and vol_spike
        and bull_rejection
        and (45 < bar["rsi"] < 70)
    )

    bear_signal = (
        htf_bear
        and bar["Close"] < bar["vwap"]
        and bar["ema_fast"] < bar["ema_slow"]
        and vol_spike
        and bear_rejection
        and (30 < bar["rsi"] < 55)
    )

    bar_time = df.index[-2].strftime("%Y-%m-%d %H:%M UTC")
    label = clean_name(symbol)
    print(f"[{label} | {bar_time}] Close={format_price(symbol, bar['Close'])} | Buy={bull_signal} | Sell={bear_signal}")

    if not bull_signal and not bear_signal:
        return None

    returns = df["Close"].iloc[:-1].pct_change().tail(CORR_LOOKBACK).dropna()

    if bull_signal:
        sl = min(bar["Low"], bar["Close"] - bar["atr"] * ATR_MULT)
        tp = bar["Close"] + (bar["Close"] - sl) * RR_RATIO
        wick_ratio = lower_wick / body
        score = wick_ratio + (bar["rsi"] - 45) / 25.0
        return {
            "symbol": symbol,
            "label": label,
            "direction": 1,
            "side": "ACHAT",
            "price": bar["Close"],
            "sl": sl,
            "tp": tp,
            "bar_time": bar_time,
            "score": float(score),
            "returns": returns,
        }

    sl = max(bar["High"], bar["Close"] + bar["atr"] * ATR_MULT)
    tp = bar["Close"] - (sl - bar["Close"]) * RR_RATIO
    wick_ratio = upper_wick / body
    score = wick_ratio + (55 - bar["rsi"]) / 25.0
    return {
        "symbol": symbol,
        "label": label,
        "direction": -1,
        "side": "VENTE",
        "price": bar["Close"],
        "sl": sl,
        "tp": tp,
        "bar_time": bar_time,
        "score": float(score),
        "returns": returns,
    }


def filter_correlated_signals(signals: list[dict], threshold: float = CORR_THRESHOLD) -> list[dict]:
    if len(signals) <= 1:
        for s in signals:
            s["suppressed"] = []
        return signals

    ranked = sorted(signals, key=lambda x: x["score"], reverse=True)
    accepted = []

    for cand in ranked:
        is_correlated = False
        for kept in accepted:
            aligned = pd.concat([cand["returns"], kept["returns"]], axis=1, join="inner").dropna()
            if len(aligned) >= 20:
                corr = aligned.iloc[:, 0].corr(aligned.iloc[:, 1])
                effective_corr = corr * cand["direction"] * kept["direction"]
                if pd.notna(effective_corr) and effective_corr >= threshold:
                    kept["suppressed"].append(f"{cand['label']} ({cand['side']}, corr={effective_corr:.2f})")
                    print(f"[FILTRE CORRÉLATION] {cand['label']} ignoré car corrélé à {kept['label']} (eff={effective_corr:.2f})")
                    is_correlated = True
                    break

        if not is_correlated:
            cand["suppressed"] = []
            accepted.append(cand)

    return accepted


def run_sentinel() -> None:
    now_utc = pd.Timestamp.now(tz="UTC")
    is_weekday = now_utc.weekday() < 5
    in_forex_session = is_weekday and (SESSION_START_GMT <= now_utc.hour < SESSION_END_GMT)

    symbols_to_scan = []
    if in_forex_session:
        symbols_to_scan.extend(FOREX_MAJORS)
        symbols_to_scan.extend(FOREX_CROSSES)
    else:
        print(f"Forex hors session ({now_utc.strftime('%a %H:%M')} UTC) — paires Forex ignorées.")

    if SCAN_BTC_24_7 or in_forex_session:
        symbols_to_scan.extend(CRYPTO_SYMBOLS)

    if not symbols_to_scan:
        print("Aucun actif à scanner sur ce créneau.")
        return

    raw_signals = []
    for symbol in symbols_to_scan:
        try:
            sig = analyze_symbol(symbol)
            if sig is not None:
                raw_signals.append(sig)
        except Exception as exc:
            print(f"[ERREUR] {symbol}: {exc}")
        time.sleep(0.4)

    final_signals = filter_correlated_signals(raw_signals)

    for sig in final_signals:
        trend_txt = "Haussiere" if sig["direction"] == 1 else "Baissiere"
        tags = "green_circle,chart_with_upwards_trend" if sig["direction"] == 1 else "red_circle,chart_with_downwards_trend"

        msg = (
            f"{sig['side']} {sig['label']} ({EXEC_TF} | Tendance 1H {trend_txt})\n"
            f"Bougie: {sig['bar_time']}\n"
            f"Prix: {format_price(sig['symbol'], sig['price'])}\n"
            f"SL suggere: {format_price(sig['symbol'], sig['sl'])}\n"
            f"TP ({RR_RATIO}R): {format_price(sig['symbol'], sig['tp'])}\n"
        )
        if sig["suppressed"]:
            msg += f"Paires correlees filtrees: {', '.join(sig['suppressed'])}\n"
        msg += "Action: Verifier Check-list + Lots."

        send_ntfy(f"APEX {sig['side']} {sig['label']}", msg, priority="high", tags=tags)


if __name__ == "__main__":
    run_sentinel()
