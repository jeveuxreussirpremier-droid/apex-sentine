# APEX FX & BTC Sentinel — Kit Complet d'Installation et Code Source (GitHub Actions + ntfy)

Ce document regroupe **l'intégralité du code, de la configuration et de la notice d'installation** pour déployer le bot d'alerte **APEX FX & BTC Sentinel** sur un dépôt GitHub existant, **sans perturber un premier bot déjà en place**, avec envoi des alertes sur **ntfy**.

---

## 1. Architecture de cohabitation (sans toucher au premier bot)

Pour éviter tout conflit avec un bot déjà présent sur votre dépôt GitHub, tous les fichiers du nouveau bot sont isolés dans un sous-dossier dédié (`apex_sentinel/`) et utilisent un workflow ainsi qu'un secret séparés :

```text
votre-depot/
├── (fichiers de votre premier bot — intacts)
├── apex_sentinel/
│   ├── sentinel.py
│   └── requirements.txt
└── .github/
    └── workflows/
        ├── (workflow de votre premier bot — intact)
        └── apex_sentinel.yml
```

- **Isolation des dépendances :** `apex_sentinel/requirements.txt` n'affecte pas votre premier bot.
- **Isolation d'exécution :** GitHub Actions lance chaque fichier `.yml` dans `.github/workflows/` sur une machine virtuelle indépendante.
- **Isolation ntfy :** le secret `NTFY_TOPIC_APEX` permet d'utiliser un canal ntfy dédié (ou de réutiliser le même canal si vous le souhaitez).
- **Décalage horaire (`cron`) :** le workflow tourne à `:02, :17, :32, :47` pour attendre la clôture de la bougie `15m` et éviter d'interroger Yahoo Finance en même temps qu'un autre bot qui tournerait à `:00, :15, :30, :45`.

---

## 2. Logique et paramètres du bot

- **Actifs surveillés :**
  - **7 paires Forex majeures :** `EURUSD`, `GBPUSD`, `USDJPY`, `USDCHF`, `USDCAD`, `AUDUSD`, `NZDUSD`
  - **14 croisements Forex liquides :** `EURGBP`, `EURJPY`, `GBPJPY`, `AUDJPY`, `EURAUD`, `EURCHF`, `GBPCHF`, `CADJPY`, `NZDJPY`, `AUDCAD`, `AUDNZD`, `EURCAD`, `GBPAUD`, `GBPCAD`
  - **Crypto :** `BTC-USD`
- **Horaires de scan :**
  - **Forex :** uniquement du lundi au vendredi, de **07:00 à 16:00 GMT** (session Londres + chevauchement New York).
  - **BTC-USD :** **24h/24 et 7j/7** par défaut (désactivable via `SCAN_BTC_24_7: "false"`).
- **Filtre de tendance 1H (sans repeint) :**
  - Achat autorisé uniquement si en `1H` (dernière bougie clôturée) : `Clôture > EMA 20 > EMA 50`.
  - Vente autorisée uniquement si en `1H` (dernière bougie clôturée) : `Clôture < EMA 20 < EMA 50`.
- **Conditions de signal (`15m`, sur clôture de bougie uniquement) :**
  - Alignement avec le **VWAP journalier** et les **EMA 20 / EMA 50**.
  - **Pic de volume** (`> 1.5 × moyenne 20`) sur `BTC-USD` (sur Forex Spot via Yahoo Finance, le volume centralisé est absent : le bot bascule automatiquement sur un TWAP et ignore le filtre de volume).
  - **Bougie de rejet** (mèche >= `0.6 × corps` ou cassure du plus haut/bas précédent).
  - **RSI (14) :** entre `45` et `70` pour un achat, entre `30` et `55` pour une vente.
- **Niveaux de risque calculés dans l'alerte :**
  - **Stop-Loss suggéré :** `min(low, close - 1.5 × ATR(14))` à l'achat ; `max(high, close + 1.5 × ATR(14))` à la vente.
  - **Take-Profit suggéré :** ratio **2R** (`RR_RATIO = 2.0`).
- **Filtre de corrélation dynamique :**
  - Calcule la corrélation de Pearson sur les rendements des **48 dernières bougies** (12h en `15m`), pondérée par le sens du trade (`corr × dir_A × dir_B`).
  - Si deux signaux simultanés ont une corrélation effective `>= 0.75` (ex. `EURUSD` Achat et `GBPUSD` Achat, ou `EURUSD` Achat et `USDCHF` Vente), seul le meilleur signal (selon le score de rejet et RSI) est envoyé sur ntfy, avec mention des paires écartées.

---

## 3. Les 3 fichiers à créer dans votre dépôt GitHub

### Fichier 1 : `apex_sentinel/sentinel.py`

```python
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
```

---

### Fichier 2 : `apex_sentinel/requirements.txt`

```txt
yfinance
pandas
numpy
requests
```

---

### Fichier 3 : `.github/workflows/apex_sentinel.yml`

```yaml
name: APEX FX & BTC Sentinel

on:
  schedule:
    # Toutes les 15 min, 7j/7 (décalé de 2 min pour attendre la clôture et éviter la congestion)
    - cron: "2,17,32,47 * * * *"
  workflow_dispatch:

jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
      - name: Checkout repository
        uses: actions/checkout@v4

      - name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

      - name: Install dependencies
        run: pip install -r apex_sentinel/requirements.txt

      - name: Run Sentinel
        env:
          NTFY_TOPIC: ${{ secrets.NTFY_TOPIC_APEX }}
          EXEC_TF: "15m"
          SCAN_BTC_24_7: "true"
          CORR_THRESHOLD: "0.75"
          CORR_LOOKBACK: "48"
        run: python apex_sentinel/sentinel.py
```

---

## 4. Guide d'installation pas à pas sur GitHub

### Étape 1 — Créer le topic ntfy
1. Ouvrez l'application **ntfy** sur votre téléphone (ou `https://ntfy.sh`).
2. Appuyez sur **+** et créez un topic secret complexe (ex. `apex-sentinel-8f4b2c9a-71e3`).
3. Abonnez-vous à ce topic. *(Si vous préférez recevoir les alertes dans le même canal que votre premier bot, notez simplement le nom de votre secret existant.)*

### Étape 2 — Ajouter le secret dans GitHub
1. Sur votre dépôt GitHub, ouvrez **Settings** → **Secrets and variables** → **Actions**.
2. Cliquez sur **New repository secret**.
3. **Name :** `NTFY_TOPIC_APEX`
4. **Secret :** collez le nom exact du topic ntfy.
5. Cliquez sur **Add secret**.
*(Si vous réutilisez le secret de votre premier bot, remplacez `secrets.NTFY_TOPIC_APEX` dans `apex_sentinel.yml` par le nom de votre secret existant.)*

### Étape 3 — Créer les 3 fichiers dans le dépôt
Sur l'interface web GitHub :
1. Cliquez sur **Add file** → **Create new file**.
2. Tapez `apex_sentinel/sentinel.py` dans le nom du fichier (GitHub crée automatiquement le dossier `apex_sentinel/`), collez le code du **Fichier 1**, puis cliquez sur **Commit changes**.
3. Répétez pour `apex_sentinel/requirements.txt` (**Fichier 2**).
4. Répétez pour `.github/workflows/apex_sentinel.yml` (**Fichier 3**).

### Étape 4 — Tester immédiatement
1. Allez dans l'onglet **Actions** de votre dépôt.
2. Sélectionnez **APEX FX & BTC Sentinel** dans le menu de gauche.
3. Cliquez sur **Run workflow** → **Run workflow**.
4. Ouvrez l'exécution → **scan** → **Run Sentinel** pour vérifier les logs en direct (liste des paires scannées, filtre 1H, éventuels signaux et filtrages de corrélation).

---

## 5. Précautions d'exploitation (GitHub Actions)

- **Quota de minutes (dépôt privé) :** un `cron` toutes les 15 minutes 24h/24 représente ~2 880 exécutions/mois (~45–60 s chacune), ce qui peut dépasser le forfait gratuit de **2 000 minutes/mois** d'un dépôt privé (surtout avec un premier bot déjà actif).
  - *Pour réduire la consommation :* passez `SCAN_BTC_24_7: "false"` et remplacez le `cron` par `"2,17,32,47 7-15 * * 1-5"` (~720 exécutions/mois).
  - *Alternative :* un dépôt **public** bénéficie de minutes illimitées sur GitHub Actions (tant que `NTFY_TOPIC_APEX` reste dans **Secrets** et jamais dans le code).
- **Mise en pause automatique :** GitHub désactive les `schedule` après **60 jours sans commit** sur le dépôt. Pensez à faire un petit commit ou à réactiver le workflow tous les deux mois.
- **Routine à réception d'une alerte :** le bot ne passe aucun ordre. Vérifiez le graphique (contexte, annonces économiques à venir), validez la check-list pré-trade et calculez la taille de lot en fonction du SL suggéré avant d'entrer manuellement chez votre courtier.# APEX FX & BTC Sentinel — Kit Complet d'Installation et Code Source (GitHub Actions + ntfy)

Ce document regroupe **l'intégralité du code, de la configuration et de la notice d'installation** pour déployer le bot d'alerte **APEX FX & BTC Sentinel** sur un dépôt GitHub existant, **sans perturber un premier bot déjà en place**, avec envoi des alertes sur **ntfy**.

---

## 1. Architecture de cohabitation (sans toucher au premier bot)

Pour éviter tout conflit avec un bot déjà présent sur votre dépôt GitHub, tous les fichiers du nouveau bot sont isolés dans un sous-dossier dédié (`apex_sentinel/`) et utilisent un workflow ainsi qu'un secret séparés :

```text
votre-depot/
├── (fichiers de votre premier bot — intacts)
├── apex_sentinel/
│   ├── sentinel.py
│   └── requirements.txt
└── .github/
    └── workflows/
        ├── (workflow de votre premier bot — intact)
        └── apex_sentinel.yml
```

- **Isolation des dépendances :** `apex_sentinel/requirements.txt` n'affecte pas votre premier bot.
- **Isolation d'exécution :** GitHub Actions lance chaque fichier `.yml` dans `.github/workflows/` sur une machine virtuelle indépendante.
- **Isolation ntfy :** le secret `NTFY_TOPIC_APEX` permet d'utiliser un canal ntfy dédié (ou de réutiliser le même canal si vous le souhaitez).
- **Décalage horaire (`cron`) :** le workflow tourne à `:02, :17, :32, :47` pour attendre la clôture de la bougie `15m` et éviter d'interroger Yahoo Finance en même temps qu'un autre bot qui tournerait à `:00, :15, :30, :45`.

---

## 2. Logique et paramètres du bot

- **Actifs surveillés :**
  - **7 paires Forex majeures :** `EURUSD`, `GBPUSD`, `USDJPY`, `USDCHF`, `USDCAD`, `AUDUSD`, `NZDUSD`
  - **14 croisements Forex liquides :** `EURGBP`, `EURJPY`, `GBPJPY`, `AUDJPY`, `EURAUD`, `EURCHF`, `GBPCHF`, `CADJPY`, `NZDJPY`, `AUDCAD`, `AUDNZD`, `EURCAD`, `GBPAUD`, `GBPCAD`
  - **Crypto :** `BTC-USD`
- **Horaires de scan :**
  - **Forex :** uniquement du lundi au vendredi, de **07:00 à 16:00 GMT** (session Londres + chevauchement New York).
  - **BTC-USD :** **24h/24 et 7j/7** par défaut (désactivable via `SCAN_BTC_24_7: "false"`).
- **Filtre de tendance 1H (sans repeint) :**
  - Achat autorisé uniquement si en `1H` (dernière bougie clôturée) : `Clôture > EMA 20 > EMA 50`.
  - Vente autorisée uniquement si en `1H` (dernière bougie clôturée) : `Clôture < EMA 20 < EMA 50`.
- **Conditions de signal (`15m`, sur clôture de bougie uniquement) :**
  - Alignement avec le **VWAP journalier** et les **EMA 20 / EMA 50**.
  - **Pic de volume** (`> 1.5 × moyenne 20`) sur `BTC-USD` (sur Forex Spot via Yahoo Finance, le volume centralisé est absent : le bot bascule automatiquement sur un TWAP et ignore le filtre de volume).
  - **Bougie de rejet** (mèche >= `0.6 × corps` ou cassure du plus haut/bas précédent).
  - **RSI (14) :** entre `45` et `70` pour un achat, entre `30` et `55` pour une vente.
- **Niveaux de risque calculés dans l'alerte :**
  - **Stop-Loss suggéré :** `min(low, close - 1.5 × ATR(14))` à l'achat ; `max(high, close + 1.5 × ATR(14))` à la vente.
  - **Take-Profit suggéré :** ratio **2R** (`RR_RATIO = 2.0`).
- **Filtre de corrélation dynamique :**
  - Calcule la corrélation de Pearson sur les rendements des **48 dernières bougies** (12h en `15m`), pondérée par le sens du trade (`corr × dir_A × dir_B`).
  - Si deux signaux simultanés ont une corrélation effective `>= 0.75` (ex. `EURUSD` Achat et `GBPUSD` Achat, ou `EURUSD` Achat et `USDCHF` Vente), seul le meilleur signal (selon le score de rejet et RSI) est envoyé sur ntfy, avec mention des paires écartées.

---

## 3. Les 3 fichiers à créer dans votre dépôt GitHub

### Fichier 1 : `apex_sentinel/sentinel.py`

```python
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
```

---

### Fichier 2 : `apex_sentinel/requirements.txt`

```txt
yfinance
pandas
numpy
requests
```

---

### Fichier 3 : `.github/workflows/apex_sentinel.yml`

```yaml
name: APEX FX & BTC Sentinel

on:
  schedule:
    # Toutes les 15 min, 7j/7 (décalé de 2 min pour attendre la clôture et éviter la congestion)
- cron: "2,17,32,47 * * * *"
  workflow_dispatch:

jobs:
  scan:
    runs-on: ubuntu-latest
    steps:
- name: Checkout repository
        uses: actions/checkout@v4

- name: Setup Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"

- name: Install dependencies
        run: pip install -r apex_sentinel/requirements.txt

- name: Run Sentinel
        env:
          NTFY_TOPIC: ${{ secrets.NTFY_TOPIC_APEX }}
          EXEC_TF: "15m"
          SCAN_BTC_24_7: "true"
          CORR_THRESHOLD: "0.75"
          CORR_LOOKBACK: "48"
        run: python apex_sentinel/sentinel.py
```

---

## 4. Guide d'installation pas à pas sur GitHub

### Étape 1 — Créer le topic ntfy
1. Ouvrez l'application **ntfy** sur votre téléphone (ou `https://ntfy.sh`).
2. Appuyez sur **+** et créez un topic secret complexe (ex. `apex-sentinel-8f4b2c9a-71e3`).
3. Abonnez-vous à ce topic. *(Si vous préférez recevoir les alertes dans le même canal que votre premier bot, notez simplement le nom de votre secret existant.)*

### Étape 2 — Ajouter le secret dans GitHub
1. Sur votre dépôt GitHub, ouvrez **Settings** → **Secrets and variables** → **Actions**.
2. Cliquez sur **New repository secret**.
3. **Name :** `NTFY_TOPIC_APEX`
4. **Secret :** collez le nom exact du topic ntfy.
5. Cliquez sur **Add secret**.
*(Si vous réutilisez le secret de votre premier bot, remplacez `secrets.NTFY_TOPIC_APEX` dans `apex_sentinel.yml` par le nom de votre secret existant.)*

### Étape 3 — Créer les 3 fichiers dans le dépôt
Sur l'interface web GitHub :
1. Cliquez sur **Add file** → **Create new file**.
2. Tapez `apex_sentinel/sentinel.py` dans le nom du fichier (GitHub crée automatiquement le dossier `apex_sentinel/`), collez le code du **Fichier 1**, puis cliquez sur **Commit changes**.
3. Répétez pour `apex_sentinel/requirements.txt` (**Fichier 2**).
4. Répétez pour `.github/workflows/apex_sentinel.yml` (**Fichier 3**).

### Étape 4 — Tester immédiatement
1. Allez dans l'onglet **Actions** de votre dépôt.
2. Sélectionnez **APEX FX & BTC Sentinel** dans le menu de gauche.
3. Cliquez sur **Run workflow** → **Run workflow**.
4. Ouvrez l'exécution → **scan** → **Run Sentinel** pour vérifier les logs en direct (liste des paires scannées, filtre 1H, éventuels signaux et filtrages de corrélation).

---

## 5. Précautions d'exploitation (GitHub Actions)

- **Quota de minutes (dépôt privé) :** un `cron` toutes les 15 minutes 24h/24 représente ~2 880 exécutions/mois (~45–60 s chacune), ce qui peut dépasser le forfait gratuit de **2 000 minutes/mois** d'un dépôt privé (surtout avec un premier bot déjà actif).
  - *Pour réduire la consommation :* passez `SCAN_BTC_24_7: "false"` et remplacez le `cron` par `"2,17,32,47 7-15 * * 1-5"` (~720 exécutions/mois).
  - *Alternative :* un dépôt **public** bénéficie de minutes illimitées sur GitHub Actions (tant que `NTFY_TOPIC_APEX` reste dans **Secrets** et jamais dans le code).
- **Mise en pause automatique :** GitHub désactive les `schedule` après **60 jours sans commit** sur le dépôt. Pensez à faire un petit commit ou à réactiver le workflow tous les deux mois.
- **Routine à réception d'une alerte :** le bot ne passe aucun ordre. Vérifiez le graphique (contexte, annonces économiques à venir), validez la check-list pré-trade et calculez la taille de lot en fonction du SL suggéré avant d'entrer manuellement chez votre courtier.
