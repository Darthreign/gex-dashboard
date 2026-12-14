"""Persistance Parquet à deux niveaux :

- snapshots/ : chaîne complète enrichie, un fichier par pull "lent" (10 min)
- flows/     : agrégats de flux delta par minute, un fichier par jour (réécrit)
- history/   : métriques de synthèse par run (GEX net, zero gamma, P/C...)
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

import pandas as pd

from .config import SETTINGS

log = logging.getLogger(__name__)


def _ensure(p: Path) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


# Sous Windows, `os.replace` echoue (WinError 5) tant qu'un AUTRE processus
# garde la destination ouverte : lecteur concurrent (serveur MCP, script
# d'analyse), sauvegarde rclone, antivirus ou indexeur. Ces verrous sont
# generalement brefs, mais sans reprise chaque echec perd definitivement les
# donnees du cycle : le 2026-08-31, trois heures de bougies 1 min ont ete
# perdues sur les 21 symboles (recuperees depuis via gex.pricehist).
REPLACE_RETRIES = 6
REPLACE_DELAY_S = 0.25


def _replace_with_retry(tmp: Path, path: Path) -> None:
    """`os.replace`, en reessayant sur verrou transitoire (~5 s au total)."""
    for essai in range(REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if essai == REPLACE_RETRIES - 1:
                # Dernier instant ou le verrou est OBSERVABLE : on demande a
                # Windows qui tient le fichier et on l'ecrit dans
                # logs/lockdiag.log (cf. gex/lockdiag). En differe, la question
                # est sans reponse — c'est ce qui a rendu l'incident du
                # 2026-08-31 inexplicable apres coup.
                from . import lockdiag
                lockdiag.report_async(path)
                log.error(
                    "%s verrouille par un autre processus apres %d tentatives "
                    "— ecriture perdue. Bougies de prix recuperables via "
                    "`python -m gex.pricehist --days 3`.",
                    path.name, REPLACE_RETRIES)
                raise
            time.sleep(REPLACE_DELAY_S * (essai + 1))


def _read_parquet_retry(path: Path) -> pd.DataFrame:
    """`pd.read_parquet`, en réessayant sur verrou transitoire (~5 s au total).

    Symétrique à `_replace_with_retry` côté lecture : constaté le 2026-10-01,
    `load_history` (lue par le dashboard, écrite par 3 producteurs côté
    capture, cf. append_history) a planté avec `PermissionError` en tombant
    sur le court instant où `os.replace` remplace le fichier — Windows refuse
    l'ouverture en lecture pendant ce remplacement. Sans reprise, une seule
    collision faisait planter le callback /scalp entier (page blanche,
    « Error loading layout »)."""
    for essai in range(REPLACE_RETRIES):
        try:
            return pd.read_parquet(path)
        except PermissionError:
            if essai == REPLACE_RETRIES - 1:
                raise
            time.sleep(REPLACE_DELAY_S * (essai + 1))
    raise AssertionError("unreachable")  # pragma: no cover


def _write_atomic(df: pd.DataFrame, path: Path) -> None:
    """Écrit via un fichier temporaire puis remplace.

    Indispensable : le dashboard lit ces fichiers pendant que le scheduler les
    réécrit. Sans atomicité, une lecture peut tomber sur un fichier
    partiellement écrit — pyarrow lève alors « Invalid column metadata
    (corrupt file?) » alors que les données sont saines. os.replace est
    atomique sur un même système de fichiers.

    ⚠️ Le nom du temporaire doit être UNIQUE par écriture, pas dérivé de la
    seule destination. Avec un `.tmp` partagé, deux threads qui écrivent le
    même fichier entrelacent leurs octets dans ce temporaire, puis `os.replace`
    publie le résultat : la destination devient illisible alors que chaque
    écriture était correcte prise isolément. C'est exactement ce qui a détruit
    history/metrics.parquet le 2026-07-29 (« Page was smaller than expected »),
    ce fichier ayant trois producteurs dans trois threads APScheduler
    différents — pull_all, pull_native_options et pull_native_index.
    """
    tmp = path.with_suffix(f"{path.suffix}.{os.getpid()}.{threading.get_ident()}"
                           f".{uuid.uuid4().hex[:8]}.tmp")
    try:
        df.to_parquet(tmp, index=False)
        _replace_with_retry(tmp, path)
    except BaseException:
        # ne jamais laisser traîner un temporaire à moitié écrit
        tmp.unlink(missing_ok=True)
        raise


# Un verrou par fichier : les fonctions append_* font un lire-modifier-écrire,
# que deux threads peuvent entrelacer même avec des temporaires distincts —
# le second relit alors un état d'avant l'écriture du premier et l'écrase.
# Le temporaire unique évite la corruption, ce verrou évite la perte de lignes.
# (Portée intra-processus : deux instances du dashboard sur le même dossier
# resteraient exposées au dernier-qui-écrit-gagne, sans corruption pour
# autant. Ce n'est pas un mode d'emploi prévu.)
_LOCKS: dict[Path, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(path, threading.Lock())


def save_snapshot(symbol: str, df: pd.DataFrame, ts: datetime) -> Path:
    path = _ensure(
        SETTINGS.data_dir / "snapshots" / symbol / ts.strftime("%Y-%m-%d") / f"{ts:%H%M%S}.parquet"
    )
    _write_atomic(df, path)
    return path


def save_open_interest(symbol: str, df: pd.DataFrame, ts: datetime) -> Path:
    """Open interest de la chaîne COMPLÈTE, un fichier par jour de collecte
    (réécrit si la collecte est relancée le même jour)."""
    path = _ensure(SETTINGS.data_dir / "oi" / symbol / f"{ts:%Y-%m-%d}.parquet")
    _write_atomic(df, path)
    return path


def append_daily(kind: str, symbol: str, row: dict, ts: datetime) -> Path:
    """Ajoute une ligne à un fichier journalier (flows) — petit, réécrit à chaque fois."""
    path = _ensure(SETTINGS.data_dir / kind / symbol / f"{ts:%Y-%m-%d}.parquet")
    with _lock_for(path):
        new = pd.DataFrame([row])
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def append_history(row: dict) -> Path:
    """⚠️ Trois producteurs distincts écrivent ici, chacun dans son thread
    APScheduler : pull_all (CBOE), pull_native_options (NQ/ES) et
    pull_native_index (SPX/NDX). D'où le verrou — cf. _write_atomic pour la
    corruption que leur concurrence a provoquée le 2026-07-29."""
    path = _ensure(SETTINGS.data_dir / "history" / "metrics.parquet")
    with _lock_for(path):
        new = pd.DataFrame([row])
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def append_index_spot(key: str, row: dict) -> Path:
    """Historique léger d'un indice de contexte (ex. VIX) — un spot horodaté,
    pas une chaîne d'options. Alimente get_market_context (MCP), distinct de
    history/metrics.parquet qui suppose le schéma SummaryMetrics.as_row()."""
    path = _ensure(SETTINGS.data_dir / "history" / f"{key}.parquet")
    with _lock_for(path):
        new = pd.DataFrame([row])
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def load_index_spot(key: str) -> pd.DataFrame:
    path = SETTINGS.data_dir / "history" / f"{key}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def append_prices(symbol: str, rows: list[dict], ts: datetime) -> Path:
    """Ajoute des bougies 1 min au fichier du jour.

    ⚠️ Provenance marquée à l'ÉCRITURE (`source="dxfeed"`), pas devinée après
    coup : ces cotations viennent du courtier et ne sont pas redistribuables.
    Le filtre d'export ne laisse passer que `source == "cboe"`, donc les
    oublier ici les rendrait partageables par défaut.
    """
    # un lot à cheval sur minuit (New York) va dans deux fichiers, pas un seul
    days = {f"{r['timestamp']:%Y-%m-%d}" for r in rows if hasattr(r.get("timestamp"), "strftime")}
    if len(days) > 1:
        last = None
        for d in sorted(days):
            last = append_prices(symbol, [r for r in rows if f"{r['timestamp']:%Y-%m-%d}" == d],
                                 next(r["timestamp"] for r in rows if f"{r['timestamp']:%Y-%m-%d}" == d))
        return last
    path = _ensure(SETTINGS.data_dir / "prices" / symbol / f"{ts:%Y-%m-%d}.parquet")
    with _lock_for(path):
        new = pd.DataFrame(rows)
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        new = new.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
        _write_atomic(new, path)
    return path


# Indices dont la chaîne vient aussi de dxFeed sous la clé `<SYMBOLE>_RT`
# (cf. scheduler.native_index_key). Leur historique CBOE n'avance plus depuis
# la coupure du 19/11/2026 : sans la clé native, la clôture de référence restait
# figée à cette date et les murs étaient évalués à un prix périmé (QQQ à 646,7
# pour un cours de 674 le 03/12/2026).
NATIVE_SPOT_KEYS = {"SPX": "SPX_RT", "NDX": "NDX_RT", "SPY": "SPY_RT", "QQQ": "QQQ_RT"}


def _spot_history(symbol: str) -> pd.DataFrame:
    """Historique des relevés de spot de `symbol`, complété par celui de sa
    chaîne native s'il en a une : le plus récent des deux l'emporte."""
    h = load_history(symbol)
    native = NATIVE_SPOT_KEYS.get(symbol)
    if native is None:
        return h
    n = load_history(native)
    if n.empty or "spot" not in n.columns:
        return h
    if h.empty or "spot" not in h.columns:
        return n
    return pd.concat([h[["timestamp", "spot"]], n[["timestamp", "spot"]]], ignore_index=True)


def previous_close_spot(symbol: str, day: str | None = None) -> float | None:
    """Spot de clôture de la séance précédant `day`.

    C'est la référence à laquelle évaluer les murs de gamma : l'open interest
    qu'on lit le matin décrit les positions arrêtées à cette clôture. Évaluer
    le gamma au spot courant ferait glisser les murs avec le prix
    (cf. metrics.gex_at_spot).
    """
    day = day or datetime.now().strftime("%Y-%m-%d")
    h = _spot_history(symbol)
    if h.empty or "spot" not in h.columns:
        return None
    ts = pd.to_datetime(h["timestamp"])
    keep = ts.dt.strftime("%Y-%m-%d") < day
    if symbol in NATIVE_SPOT_KEYS:
        # La chaîne native est relevée jour et nuit : sans ce filtre, la
        # « clôture » était le dernier relevé de la nuit (QQQ à 659,35 à 23h58
        # le 03/12 pour une clôture à 671,9).
        minute = ts.dt.hour * 60 + ts.dt.minute
        lo, hi = session_spot_window(symbol)
        # jours ouvrés seulement : le samedi, la chaîne est relevée à un cours
        # figé (QQQ à 647,56 le 05/12/2026 pour une clôture vendredi à 654,8)
        keep &= (minute >= lo) & (minute <= hi) & (ts.dt.day_of_week < 5)
    prev = h[keep].sort_values("timestamp", kind="stable")
    if prev.empty:
        return None
    last = prev.iloc[-1]
    return float(last["spot"]) * _roll_factor(symbol, last["timestamp"])


SESSION_SPOT_MIN = (9 * 60 + 30, 16 * 60 + 15)   # minutes de New York, clôture + dernier relevé
# ETF : cotés après 16:00 (after-hours, puis nuit en 23/5) ; un relevé de 16:05
# n'est plus la clôture. Seule la minute 16:00 est gardée après la cloche.
EQUITY_SPOT_MIN = (9 * 60 + 30, 16 * 60)


def session_spot_window(symbol: str) -> tuple[int, int]:
    return EQUITY_SPOT_MIN if is_equity(symbol) else SESSION_SPOT_MIN


def _session_close_path() -> Path:
    return SETTINGS.data_dir / "session_close.json"


_SESSION_CLOSE: tuple[int, dict] | None = None      # (mtime_ns, contenu)


def session_close(symbol: str) -> tuple[str, float] | None:
    """(jour, prix) du dernier relevé de 16h00 New York pour `symbol` : les futures
    NQ/ES, dont l'historique ne porte que les collectes de 10h et 14h."""
    global _SESSION_CLOSE
    try:
        mtime = _session_close_path().stat().st_mtime_ns
        if _SESSION_CLOSE is None or _SESSION_CLOSE[0] != mtime:
            _SESSION_CLOSE = (mtime, json.loads(_session_close_path().read_text(encoding="utf-8")))
        hit = _SESSION_CLOSE[1].get(symbol)
        return (str(hit["day"]), float(hit["spot"])) if hit else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_session_close(symbol: str, day: str, spot: float) -> None:
    path = _session_close_path()
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        content = {}
    content[symbol] = {"day": day, "spot": float(spot)}
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(content, indent=1), encoding="utf-8")
    os.replace(tmp, path)


def _roll_factor(symbol: str, session) -> float:
    """Rapport qui ramène un prix NQ / ES au contrat affiché aujourd'hui
    (cf. gex/contracts.py). `session` : jour de séance CME, ou horodatage NY."""
    from . import contracts
    if not isinstance(session, str):
        session = contracts.cme_session(pd.Timestamp(session))
    return contracts.factor_since(symbol, session)


def last_session_spot(symbol: str) -> float | None:
    """Dernier spot relevé EN SÉANCE cash (09:30–16:15 New York), quel qu'en soit
    le jour : la clôture du jour dès 16:00, celle de la veille avant l'ouverture.

    Sert au CÔTÉ des murs hors séance (cf. app.side_spot). Les relevés hors
    séance (relance, futures de nuit) sont écartés : un gap de nuit ne doit pas
    déplacer les murs avant l'ouverture du cash. L'historique est daté en heure
    de New York. Le relevé de 16h00 (`session_close`, NQ/ES) l'emporte s'il est
    plus récent que le dernier point d'historique en séance."""
    close = session_close(symbol)
    if close:
        close = (close[0], close[1] * _roll_factor(symbol, close[0]))
    h = _spot_history(symbol)
    if h.empty or "spot" not in h.columns:
        return close[1] if close else None
    ts = pd.to_datetime(h["timestamp"])
    minute = ts.dt.hour * 60 + ts.dt.minute
    lo, hi = session_spot_window(symbol)
    ok = h[(minute >= lo) & (minute <= hi) & (ts.dt.day_of_week < 5)]
    if ok.empty:
        return close[1] if close else None
    last = ok.sort_values("timestamp", kind="stable").iloc[-1]
    if close and pd.Timestamp(f"{close[0]} 16:00") >= pd.Timestamp(last["timestamp"]):
        return close[1]
    return float(last["spot"]) * _roll_factor(symbol, last["timestamp"])


# --- Séances des actions et ETF (23/5 depuis le 06/12/2026) ------------------
# Une séance va de son ouverture à sa clôture : de 20:00 New York la veille
# (séance de nuit : ATS dès 20:00, Nasdaq / NYSE Arca à partir de 21:00 depuis
# le 06/12/2026) jusqu'à 20:00 (fin de l'after-hours). La séance porte la date
# de son jour de bourse : celle qui s'ouvre dimanche 20:00 est celle du lundi.
# La clôture de référence reste la clôture officielle de 16:00.
# Les fichiers data/prices restent datés au jour calendaire de New York ;
# `load_session_prices` recompose la séance à la lecture.
EQUITY_SESSION_START_H = 20
REGULAR_MIN = (9 * 60 + 30, 16 * 60)          # séance régulière, minutes de New York


def is_equity(symbol: str) -> bool:
    """Action ou ETF coté en 23/5 : SPY, QQQ et les constituants suivis."""
    from .config import UNDERLYINGS
    u = UNDERLYINGS.get(symbol)
    return symbol in ("SPY", "QQQ") or (u is not None and u.role == "constituent")


def equity_session_day(ts_et: datetime) -> str:
    """Jour de bourse d'un instant (heure de New York, avec ou sans fuseau)."""
    from datetime import timedelta
    return (ts_et + timedelta(hours=24 - EQUITY_SESSION_START_H)).strftime("%Y-%m-%d")


def load_session_prices(symbol: str, day: str) -> pd.DataFrame:
    """Bougies 1 min de la séance `day`. Actions / ETF : de 20:00 la veille à
    20:00, recomposées depuis deux fichiers calendaires ; autres symboles : le
    fichier du jour tel quel."""
    if not is_equity(symbol):
        return load_prices(symbol, day)
    prev = (pd.Timestamp(day) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    parts = []
    for d, evening in ((prev, True), (day, False)):
        df = load_prices(symbol, d)
        if df.empty or "timestamp" not in df:
            continue
        h = pd.to_datetime(df["timestamp"]).dt.hour
        parts.append(df[(h >= EQUITY_SESSION_START_H) if evening else (h < EQUITY_SESSION_START_H)])
    parts = [p for p in parts if not p.empty]
    if not parts:
        return pd.DataFrame()
    out = pd.concat(parts, ignore_index=True)
    return out.sort_values("timestamp", kind="stable").reset_index(drop=True)


def regular_close(bars: pd.DataFrame) -> tuple[float, pd.Timestamp] | None:
    """(clôture officielle, minute) : close de la dernière bougie de la séance
    régulière (15:59, qui se clôt à 16:00). None sans bougie régulière."""
    if bars is None or bars.empty:
        return None
    ts = pd.to_datetime(bars["timestamp"])
    m = ts.dt.hour * 60 + ts.dt.minute
    reg = bars[(m >= REGULAR_MIN[0]) & (m < REGULAR_MIN[1])]
    if reg.empty:
        return None
    reg = reg.sort_values("timestamp", kind="stable")
    return float(reg["close"].iloc[-1]), pd.Timestamp(reg["timestamp"].iloc[-1])


def previous_regular_close(symbol: str, day: str, lookback: int = 10):
    """Clôture officielle de la dernière séance antérieure à `day` qui en a une."""
    d = pd.Timestamp(day)
    for i in range(1, lookback + 1):
        if (d - pd.Timedelta(days=i)).weekday() >= 5:
            continue          # le week-end, la capture écrit des cotes figées : jamais une clôture
        prev = (d - pd.Timedelta(days=i)).strftime("%Y-%m-%d")
        hit = regular_close(load_session_prices(symbol, prev))
        if hit:
            return prev, *hit
    return None


def price_days(symbol: str) -> list[str]:
    """Jours (YYYY-MM-DD) pour lesquels des bougies existent."""
    root = SETTINGS.data_dir / "prices" / symbol
    if not root.exists():
        return []
    return sorted(p.stem for p in root.glob("*.parquet"))


def last_price_day(symbol: str) -> pd.DataFrame:
    """Bougies 1 min de la dernière journée qui en a (vide si aucune)."""
    for day in reversed(price_days(symbol)):
        bars = load_prices(symbol, day)
        if not bars.empty:
            return bars.sort_values("timestamp")
    return pd.DataFrame()


def load_prices(symbol: str, day: str) -> pd.DataFrame:
    path = SETTINGS.data_dir / "prices" / symbol / f"{day}.parquet"
    return _read_parquet_retry(path) if path.exists() else pd.DataFrame()


def append_ticks(symbol: str, rows: list[dict], ts: datetime,
                 root: str = "ticks") -> Path | None:
    """Ajoute des ticks bruts au PARQUET JOURNALIER du symbole. `root` :
    « ticks_sortant » pour le contrat que le courtier vient de quitter.

    Schéma aligné sur le jeu de référence `ticks_full` (Databento) pour que la
    capture live soit directement exploitable par le backtest : colonnes
    `ts` (epoch s), `price`, `volume`, `source`. Brut volontairement CONSERVÉ —
    la seule source qui permet de rejouer la séquence à la seconde (« un stop
    aurait-il été balayé ? »). Provenance courtier : `source="dxfeed"`, exclu
    de l'export par défaut.

    La capture continue (24/5, cf. gex/tickcapture) vide en mémoire toutes les
    ~60 s ; à ~3,5 Mo/jour/contrat le lire-concaténer-réécrire reste léger. Le
    verrou par fichier + le temporaire unique protègent des écritures
    concurrentes (cf. _write_atomic). Un flush vide n'écrit rien.
    """
    if not rows:
        return None
    path = _ensure(SETTINGS.data_dir / root / symbol / f"{ts:%Y-%m-%d}.parquet")
    with _lock_for(path):
        new = pd.DataFrame(rows)
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def append_quotes(symbol: str, day: str, hour: str, rows: list[tuple], columns) -> Path | None:
    """Ajoute des cotations au parquet HORAIRE `quotes/<produit>/<séance>/<HH>.parquet`
    (HH = heure UTC). Un fichier par heure et non par jour : les cotations sont
    bien plus nombreuses que les transactions, et relire-réécrire la journée
    entière à chaque vidange coûterait de plus en plus cher au fil de la séance."""
    if not rows:
        return None
    path = _ensure(SETTINGS.data_dir / "quotes" / symbol / day / f"{hour}.parquet")
    with _lock_for(path):
        new = pd.DataFrame(rows, columns=list(columns))
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def load_ticks(symbol: str, day: str) -> pd.DataFrame:
    path = SETTINGS.data_dir / "ticks" / symbol / f"{day}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def tick_days(symbol: str) -> list[str]:
    """Jours (YYYY-MM-DD) pour lesquels des ticks bruts existent — même
    pattern que `price_days`, pour le repli du graphique /scalp v2 quand la
    séance en cours n'a encore aucun tick (nuit, week-end)."""
    root = SETTINGS.data_dir / "ticks" / symbol
    if not root.exists():
        return []
    return sorted(p.stem for p in root.glob("*.parquet"))


_SESSION_REF: dict[tuple[str, str], tuple] = {}


def _edge_tick(symbol: str, day: str, last: bool):
    """(prix, epoch s) du premier ou du dernier tick d'un fichier de séance,
    tri stable (271 prints par milliseconde possibles, cf. ticks dxFeed)."""
    df = load_ticks(symbol, day)
    if df.empty or "price" not in df:
        return None
    df = df[["ts", "price"]].sort_values("ts", kind="stable")
    row = df.iloc[-1] if last else df.iloc[0]
    ts = row["ts"]
    ts = ts.timestamp() if hasattr(ts, "timestamp") else float(ts)
    return float(row["price"]), ts


def session_reference(symbol: str, now: datetime) -> dict | None:
    """Ouverture de la séance CME en cours et clôture de la séance précédente,
    lues sur les ticks. Un fichier `ticks/<sym>/<jour>.parquet` = une séance
    (ouverte à 18:00 ET la veille = 00:00 Paris, cf. scheduler : date ET + 6 h).

    Remplace, pour les futures, la « première bougie du jour de New York »
    (00:00 ET = 06:00 Paris) qui faisait disparaître les six premières heures
    de la séance — cause des variations fausses des briefs des 03 et 04/12/2026.
    `now` doit porter un fuseau. None si le symbole n'a pas de ticks."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo
    days = tick_days(symbol)
    if not days:
        return None
    current = (now.astimezone(ZoneInfo("America/New_York")) + timedelta(hours=6)).strftime("%Y-%m-%d")
    past = [d for d in days if d <= current]
    if not past:
        return None
    day = past[-1]
    prev = past[-2] if len(past) > 1 else None
    out = {"session": day}
    key = (symbol, day)
    if key not in _SESSION_REF:
        first = _edge_tick(symbol, day, last=False)
        if first is None:
            return None
        _SESSION_REF[key] = first            # l'ouverture ne bouge plus une fois écrite
    out["open"], out["open_ts"] = _SESSION_REF[key]
    if prev:
        pkey = (symbol, prev, "close")
        if pkey not in _SESSION_REF:
            last = _edge_tick(symbol, prev, last=True)
            if last is not None:
                _SESSION_REF[pkey] = last
        if pkey in _SESSION_REF:
            out["prev_session"] = prev
            px, out["prev_close_ts"] = _SESSION_REF[pkey]
            # roll depuis cette séance : clôture ramenée au contrat affiché
            out["prev_close"] = px * _roll_factor(symbol, prev)
    return out


def append_tape(symbol: str, rows: list[dict], ts: datetime) -> Path:
    """Ajoute des barres d'order flow signé (1 min) au fichier du jour.

    Séparé de `flows/` à dessein : `flows/` contient le proxy non signé
    calculé sur la source publique CBOE (redistribuable), `tape/` le flux
    réellement signé issu du courtier (usage personnel). Les mélanger
    rendrait impossible de dire, en relisant un fichier, si le signe est
    observé ou déduit.
    """
    path = _ensure(SETTINGS.data_dir / "tape" / symbol / f"{ts:%Y-%m-%d}.parquet")
    with _lock_for(path):
        new = pd.DataFrame(rows)
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        new = new.drop_duplicates(subset="timestamp", keep="last").sort_values("timestamp")
        _write_atomic(new, path)
    return path


def append_optprints(symbol: str, rows: list[dict], ts: datetime) -> Path | None:
    """Ajoute des prints BRUTS d'options au fichier de leur HEURE (ET) :
    `optprints/<SYM>/<jour>/<HH>.parquet`.

    Un fichier par heure plutôt qu'un par jour : un jour de SPX pèse ~1M de
    lignes, le réécrire toutes les 60 s serait lourd, alors qu'une heure (~110k)
    reste légère. Même mécanique que `append_ticks` (verrou par fichier +
    écriture atomique). Données courtier : usage personnel, jamais exportées
    (`source="dxfeed"`), et exclues du dépôt git de data/ (trop volumineuses)."""
    if not rows:
        return None
    path = _ensure(SETTINGS.data_dir / "optprints" / symbol / f"{ts:%Y-%m-%d}"
                   / f"{ts:%H}.parquet")
    with _lock_for(path):
        new = pd.DataFrame(rows)
        if path.exists():
            new = pd.concat([pd.read_parquet(path), new], ignore_index=True)
        _write_atomic(new, path)
    return path


def load_optprints(symbol: str, day: str, columns: list[str] | None = None) -> pd.DataFrame:
    """Tous les prints bruts d'options d'un sous-jacent pour un jour (ET), triés
    par heure d'échange (tri STABLE : plusieurs prints partagent la même ms).
    `columns` restreint la lecture (un jour de SPX pèse ~1 M de lignes)."""
    root = SETTINGS.data_dir / "optprints" / symbol / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    if not files:
        return pd.DataFrame()
    cols = None if columns is None else sorted(set(columns) | {"ts"})
    df = pd.concat([pd.read_parquet(f, columns=cols) for f in files], ignore_index=True)
    return df.sort_values("ts", kind="stable").reset_index(drop=True)


def load_tape(symbol: str, day: str) -> pd.DataFrame:
    path = SETTINGS.data_dir / "tape" / symbol / f"{day}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def tape_days(symbol: str) -> list[str]:
    root = SETTINGS.data_dir / "tape" / symbol
    if not root.exists():
        return []
    return sorted(p.stem for p in root.glob("*.parquet"))


def load_flows(symbol: str, day: str) -> pd.DataFrame:
    path = SETTINGS.data_dir / "flows" / symbol / f"{day}.parquet"
    return pd.read_parquet(path) if path.exists() else pd.DataFrame()


def snapshot_days(symbol: str) -> list[str]:
    """Jours (YYYY-MM-DD) pour lesquels au moins un snapshot existe."""
    root = SETTINGS.data_dir / "snapshots" / symbol
    if not root.exists():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and any(d.glob("*.parquet")))


def load_last_snapshot(symbol: str, day: str) -> pd.DataFrame | None:
    """Dernier snapshot de chaîne enregistré pour un jour donné."""
    root = SETTINGS.data_dir / "snapshots" / symbol / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    return pd.read_parquet(files[-1]) if files else None


def load_snapshot_near(symbol: str, day: str,
                       target_hhmmss: str = "160000") -> pd.DataFrame | None:
    """Snapshot de chaîne du jour le plus PROCHE d'une heure cible (défaut 16h00
    ET = clôture cash). Les fichiers sont nommés `HHMMSS.parquet` en heure ET —
    on choisit celui dont l'écart à la cible est minimal. Sert au pinning de
    clôture, où c'est la structure des strikes à ~16h qui compte."""
    root = SETTINGS.data_dir / "snapshots" / symbol / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    if not files:
        return None

    def _secs(stem: str) -> int:
        try:
            return int(stem[0:2]) * 3600 + int(stem[2:4]) * 60 + int(stem[4:6])
        except (ValueError, IndexError):
            return 0

    target = _secs(target_hhmmss)
    best = min(files, key=lambda f: abs(_secs(f.stem) - target))
    return pd.read_parquet(best)


def load_latest_snapshot(symbol: str) -> tuple[pd.DataFrame, datetime] | None:
    """Dernier snapshot toutes séances confondues, avec son horodatage (naïf
    en ET, comme le reste du feed — cf. gex.metrics.ET).

    Sert à réamorcer STATE au démarrage sans redéclencher une collecte
    complète si la donnée persistée est encore fraîche (cf.
    scheduler.pull_native_options) : un redémarrage du process perd STATE
    (mémoire pure) même quand le disque a une donnée vieille de quelques
    minutes seulement.
    """
    days = snapshot_days(symbol)
    if not days:
        return None
    day = days[-1]
    root = SETTINGS.data_dir / "snapshots" / symbol / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    if not files:
        return None
    f = files[-1]
    try:
        ts = datetime.strptime(f"{day} {f.stem}", "%Y-%m-%d %H%M%S")
    except ValueError:
        return None
    return pd.read_parquet(f), ts


def load_first_snapshot(symbol: str, day: str) -> pd.DataFrame | None:
    """Premier snapshot de la séance — celui sur lequel un plan se construit.

    L'open interest est publié le matin : les niveaux du début de séance sont
    ceux qu'un trader avait réellement sous les yeux, et donc les seuls qu'il
    soit honnête de tester a posteriori.
    """
    root = SETTINGS.data_dir / "snapshots" / symbol / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    return pd.read_parquet(files[0]) if files else None


def load_day_snapshots(symbol: str, day: str,
                       columns: list[str] | None = None) -> list[tuple[datetime, pd.DataFrame]]:
    """Tous les snapshots d'une séance, horodatés depuis le nom de fichier.

    `columns` restreint les colonnes lues : une chaîne SPX pèse ~30 000 lignes
    et une séance en compte une quarantaine, donc lire les 17 colonnes quand
    trois suffisent multiplie le temps de chargement par cinq.
    """
    root = SETTINGS.data_dir / "snapshots" / symbol / day
    if not root.exists():
        return []
    out = []
    for f in sorted(root.glob("*.parquet")):
        try:
            ts = datetime.strptime(f"{day} {f.stem}", "%Y-%m-%d %H%M%S")
        except ValueError:
            continue          # fichier au nom inattendu : ignoré, pas fatal
        cols = columns
        if cols is not None:
            # Les snapshots antérieurs à l'ajout d'une colonne ne la portent
            # pas ; réclamer une colonne absente fait échouer la lecture, donc
            # on n'en demande que l'intersection avec ce que le fichier a.
            import pyarrow.parquet as pq
            have = set(pq.ParquetFile(f).schema_arrow.names)
            cols = [c for c in columns if c in have]
        out.append((ts, pd.read_parquet(f, columns=cols)))
    return out


def load_previous_snapshot(symbol: str, before_day: str) -> tuple[str, pd.DataFrame] | None:
    """Dernier snapshot de la séance précédant `before_day` (jour + données)."""
    days = [d for d in snapshot_days(symbol) if d < before_day]
    if not days:
        return None
    prev = days[-1]
    df = load_last_snapshot(symbol, prev)
    return (prev, df) if df is not None else None


_HISTORY_CACHE: tuple[float, pd.DataFrame] | None = None
HISTORY_CACHE_S = 5.0


def load_history(symbol: str | None = None) -> pd.DataFrame:
    """⚠️ Mis en cache `HISTORY_CACHE_S` (lecture BRUTE, avant filtrage par
    symbole) : `metrics.parquet` a 3 producteurs côté capture (cf.
    append_history) ET plusieurs lecteurs par cycle côté dashboard (5 points
    d'appel dans gex/app.py). Sans ce cache, `_read_parquet_retry` tolère la
    collision mais ne la réduit pas — constaté le 2026-10-01 : les échecs
    d'écriture sont passés d'un toutes les 15-45 min à un toutes les 15-50 s
    après l'ajout de la seule reprise en lecture, le dashboard retenant le
    fichier plus longtemps (jusqu'à ~5 s de retries) sans en lire moins
    souvent. L'historique n'a de toute façon pas besoin d'une fraîcheur
    inférieure à la cadence des pulls (20-60 s par symbole)."""
    global _HISTORY_CACHE
    path = SETTINGS.data_dir / "history" / "metrics.parquet"
    now = time.time()
    if _HISTORY_CACHE and now - _HISTORY_CACHE[0] < HISTORY_CACHE_S:
        df = _HISTORY_CACHE[1]
    else:
        df = _read_parquet_retry(path) if path.exists() else pd.DataFrame()
        _HISTORY_CACHE = (now, df)
    return df[df["symbol"] == symbol] if symbol and not df.empty else df
