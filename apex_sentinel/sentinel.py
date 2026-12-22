import os
import time
import pandas as pd
import numpy as np
import yfinance as yf
import requests

# === 5 ACTIFS MAJEURS UNIQUEMENT ===
ASSETS = {
    "BTC-USD":  {"name": "BTC/USD",      "24_7": True,  "decimals": 2, "pip_size": 1.0,    "unit": "pts"},
    "GC=F":     {"name": "OR (XAU/USD)", "24_7": False, "decimals": 2, "pip_size": 0.1,    "unit": "pips"},
    "CL=F":     {"name": "PETROLE WTI",  "24_7": False, "decimals": 2, "pip_size": 0.01,   "unit": "pips"},
    "YM=F":     {"name": "WALL ST US30", "24_7": False, "decimals": 2, "pip_size": 1.0,    "unit": "pts"},
    "EURUSD=X": {"name": "EUR/USD",      "24_7": False, "decimals": 5, "pip_size": 0.0001, "unit": "pips"},
}

# === PARAMÈTRES GÉNÉRAUX (H1 / H4) ===
SESSION_START_GMT = 7    # Ouverture Londres
SESSION_END_GMT = 20     # Fin de session New York

EMA_FAST = 20
EMA_SLOW = 50
ATR_LEN = 14
ATR_MULT_SL = 1.5
RR_RATIO = 2.0
MIN_CANDLE_ATR = 0.7     # Ignore les micro-bougies mortes

NTFY_TOPIC = os.getenv("NTFY_TOPIC")
NTFY_SERVER = os.getenv("NTFY_SERVER", "https://ntfy.sh")


def fetch_h1_data(symbol: str) -> pd.DataFrame:
    df = yf.download(symbol, interval="1h", period="60d", progress=False, auto_adjust=False)
    if df.empty or len(df) < 120:
        raise ValueError(f"Données H1 insuffisantes pour {symbol}")
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    return df.dropna(subset=["Open", "High", "Low", "Close"])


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


def detect_rsi_divergence(df_closed: pd.DataFrame, lookback: int = 35) -> str | None:
    sub = df_closed.tail(lookback).reset_index(drop=True)
    n = len(sub)
    if n < 15:
        return None

    lows = sub["Low"].values
    highs = sub["High"].values
    rsis = sub["rsi"].values

    pivot_lows = []
    pivot_highs = []

    for i in range(2, n - 2):
        if lows[i] == np.min(lows[i - 2 : i + 3]):
            pivot_lows.append(i)
        if highs[i] == np.max(highs[i - 2 : i + 3]):
            pivot_highs.append(i)

    # Divergence Haussière : prix plus bas, RSI plus haut (contexte survente < 40)
    if len(pivot_lows) >= 2:
        p1, p2 = pivot_lows[-2], pivot_lows[-1]
        if (n - 1 - p2) <= 5 and lows[p2] < lows[p1] and rsis[p2] > rsis[p1] and rsis[p1] < 40:
            return "BULL"

    # Divergence Baissière : prix plus haut, RSI plus bas (contexte surachat > 60)
    if len(pivot_highs) >= 2:
        p1, p2 = pivot_highs[-2], pivot_highs[-1]
        if (n - 1 - p2) <= 5 and highs[p2] > highs[p1] and rsis[p2] < rsis[p1] and rsis[p1] > 60:
            return "BEAR"

    return None


def send_ntfy(title: str, message: str, priority: str = "high", tags: str = "dart") -> None:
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


def build_signal(meta: dict, side: str, setup_type: str, bar: pd.Series, bar_time: str, note: str = "") -> dict:
    is_buy = side == "ACHAT"
    entry = float(bar["Close"])
    if is_buy:
        sl = float(min(bar["Low"], entry - bar["atr"] * ATR_MULT_SL))
        tp = float(entry + (entry - sl) * RR_RATIO)
        tags = "green_circle,dart"
    else:
        sl = float(max(bar["High"], entry + bar["atr"] * ATR_MULT_SL))
        tp = float(entry - (sl - entry) * RR_RATIO)
        tags = "red_circle,dart"

    sl_dist = abs(entry - sl)
    tp_dist = abs(tp - entry)
    sl_pips = sl_dist / meta["pip_size"]
    tp_pips = tp_dist / meta["pip_size"]
    tp_pct = (tp_dist / entry) * 100.0

    return {
        "name": meta["name"],
        "side": side,
        "setup_type": setup_type,
        "tags": tags,
        "price": entry,
        "sl": sl,
        "tp": tp,
        "sl_pips": sl_pips,
        "tp_pips": tp_pips,
        "tp_pct": tp_pct,
        "unit": meta["unit"],
        "decimals": meta["decimals"],
        "bar_time": bar_time,
        "rsi": float(bar["rsi"]),
        "note": note,
    }


def analyze_asset(symbol: str, meta: dict) -> dict | None:
    df_h1 = fetch_h1_data(symbol)

    # 1. Tendance de fond 4H (bougie 4H clôturée)
    df_h4 = df_h1.resample("4h").agg({
        "Open": "first",
        "High": "max",
        "Low": "min",
        "Close": "last",
    }).dropna()
    df_h4["ema_fast"] = df_h4["Close"].ewm(span=EMA_FAST, adjust=False).mean()
    df_h4["ema_slow"] = df_h4["Close"].ewm(span=EMA_SLOW, adjust=False).mean()

    h4_bar = df_h4.iloc[-2]
    h4_bull = (h4_bar["Close"] > h4_bar["ema_fast"]) and (h4_bar["ema_fast"] > h4_bar["ema_slow"])
    h4_bear = (h4_bar["Close"] < h4_bar["ema_fast"]) and (h4_bar["ema_fast"] < h4_bar["ema_slow"])

    # 2. Indicateurs H1 (EMA, RSI, ATR, Bollinger + Keltner pour Squeeze)
    df_h1["ema_fast"] = df_h1["Close"].ewm(span=EMA_FAST, adjust=False).mean()
    df_h1["ema_slow"] = df_h1["Close"].ewm(span=EMA_SLOW, adjust=False).mean()
    df_h1["rsi"] = compute_rsi(df_h1["Close"], 14)
    df_h1["atr"] = compute_atr(df_h1, ATR_LEN)

    bb_mid = df_h1["Close"].rolling(20).mean()
    bb_std = df_h1["Close"].rolling(20).std()
    df_h1["bb_upper"] = bb_mid + 2.0 * bb_std
    df_h1["bb_lower"] = bb_mid - 2.0 * bb_std

    kc_mid = df_h1["ema_fast"]
    df_h1["kc_upper"] = kc_mid + 1.5 * df_h1["atr"]
    df_h1["kc_lower"] = kc_mid - 1.5 * df_h1["atr"]
    df_h1["in_squeeze"] = (df_h1["bb_upper"] < df_h1["kc_upper"]) & (df_h1["bb_lower"] > df_h1["kc_lower"])

    # Bougies clôturées uniquement
    df_closed = df_h1.iloc[:-1]
    bar = df_closed.iloc[-1]
    prev_bar = df_closed.iloc[-2]
    bar_time = df_closed.index[-1].strftime("%Y-%m-%d %H:%M UTC")
    bar_range = max(bar["High"] - bar["Low"], 1e-9)

    valid_size = bar_range >= (bar["atr"] * MIN_CANDLE_ATR)
    bull_confirm = (bar["Close"] > bar["Open"]) and ((bar["Close"] - bar["Low"]) / bar_range >= 0.60)
    bear_confirm = (bar["Close"] < bar["Open"]) and ((bar["High"] - bar["Close"]) / bar_range >= 0.60)

    # Détection Divergence RSI H1
    rsi_div = detect_rsi_divergence(df_closed)

    # --- MOTEUR 1 : CONTINUATION SNIPER (H4 + Pullback EMA20 H1) ---
    bull_pullback = min(bar["Low"], prev_bar["Low"]) <= max(bar["ema_fast"], prev_bar["ema_fast"])
    bear_pullback = max(bar["High"], prev_bar["High"]) >= min(bar["ema_fast"], prev_bar["ema_fast"])

    cont_buy = (
        h4_bull and bar["ema_fast"] > bar["ema_slow"] and bar["Close"] > bar["ema_fast"]
        and bull_pullback and bull_confirm and valid_size and (48 < bar["rsi"] < 68)
    )
    cont_sell = (
        h4_bear and bar["ema_fast"] < bar["ema_slow"] and bar["Close"] < bar["ema_fast"]
        and bear_pullback and bear_confirm and valid_size and (32 < bar["rsi"] < 52)
    )

    # --- MOTEUR 2 : SQUEEZE / DÉBUT DE TENDANCE ---
    was_squeezed = df_closed["in_squeeze"].iloc[-4:-1].all()
    strong_impulse = bar_range >= (bar["atr"] * 1.0)
    squeeze_buy = was_squeezed and (bar["Close"] > bar["bb_upper"]) and bull_confirm and strong_impulse
    squeeze_sell = was_squeezed and (bar["Close"] < bar["bb_lower"]) and bear_confirm and strong_impulse

    # --- MOTEUR 3 : RETOURNEMENT PAR DIVERGENCE RSI ---
    div_buy = (rsi_div == "BULL") and bull_confirm and valid_size
    div_sell = (rsi_div == "BEAR") and bear_confirm and valid_size

    dec = meta["decimals"]
    print(
        f"[{meta['name']} | {bar_time}] Close={bar['Close']:.{dec}f} | "
        f"Cont=({cont_buy}/{cont_sell}) | Squeeze=({squeeze_buy}/{squeeze_sell}) | DivRSI={rsi_div}"
    )

    # Priorité d'envoi (1 seule alerte max par actif et par heure)
    if cont_buy:
        return build_signal(meta, "ACHAT", "CONTINUATION SNIPER (H4+H1)", bar, bar_time)
    if cont_sell:
        return build_signal(meta, "VENTE", "CONTINUATION SNIPER (H4+H1)", bar, bar_time)

    if squeeze_buy:
        note = "Bonus: Divergence RSI Haussiere detectee!" if rsi_div == "BULL" else ""
        return build_signal(meta, "ACHAT", "SQUEEZE DEBUT DE TENDANCE", bar, bar_time, note)
    if squeeze_sell:
        note = "Bonus: Divergence RSI Baissiere detectee!" if rsi_div == "BEAR" else ""
        return build_signal(meta, "VENTE", "SQUEEZE DEBUT DE TENDANCE", bar, bar_time, note)

    if div_buy:
        return build_signal(meta, "ACHAT", "DIVERGENCE RSI HAUSSIERE", bar, bar_time, "Attention: Setup contre-tendance, verifier structure.")
    if div_sell:
        return build_signal(meta, "VENTE", "DIVERGENCE RSI BAISSIERE", bar, bar_time, "Attention: Setup contre-tendance, verifier structure.")

    return None


def run_sentinel() -> None:
    now_utc = pd.Timestamp.now(tz="UTC")
    is_weekday = now_utc.weekday() < 5
    in_market_session = is_weekday and (SESSION_START_GMT <= now_utc.hour < SESSION_END_GMT)

    for symbol, meta in ASSETS.items():
        if not meta["24_7"] and not in_market_session:
            print(f"[{meta['name']}] Hors session ({now_utc.strftime('%a %H:%M')} UTC) — ignoré.")
            continue

        try:
            sig = analyze_asset(symbol, meta)
            if sig is not None:
                d = sig["decimals"]
                u = sig["unit"]
                msg = (
                    f"{sig['side']} {sig['name']}\n"
                    f"Type: {sig['setup_type']}\n"
                    f"Bougie H1: {sig['bar_time']}\n"
                    f"---------------------------\n"
                    f"Entree: {sig['price']:.{d}f}\n"
                    f"Stop Loss (SL): {sig['sl']:.{d}f} (-{sig['sl_pips']:.1f} {u})\n"
                    f"Take Profit (TP): {sig['tp']:.{d}f} (+{sig['tp_pips']:.1f} {u})\n"
                    f"Gain potentiel: +{sig['tp_pips']:.1f} {u} (+{sig['tp_pct']:.2f}% | Ratio 1:{RR_RATIO:g})\n"
                    f"---------------------------\n"
                    f"RSI H1: {sig['rsi']:.1f}\n"
                )
                if sig["note"]:
                    msg += f"{sig['note']}\n"
                msg += "Action: Verifier Check-list (Annonces + 1-2% risque)."

                send_ntfy(f"APEX V2 {sig['side']} {sig['name']}", msg, priority="high", tags=sig["tags"])
        except Exception as exc:
            print(f"[ERREUR] {meta['name']} ({symbol}): {exc}")

        time.sleep(0.5)


if __name__ == "__main__":
    run_sentinel()
