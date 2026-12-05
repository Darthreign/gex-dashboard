"""Bougies 1 minute des sous-jacents cash (QQQ, NDX, SPX, SPY) et du VIX pour Squirrel X.

Affichage seulement : ni transactions ni volume. Bornées à la séance de chaque
symbole :

- QQQ et SPY (23/5 depuis le 06/12/2026) : TOUTE la séance, de 20:00 New York
  la veille à 20:00 (nuit, pré-ouverture, séance régulière, after-hours), datée
  de son jour de bourse (cf. store.load_session_prices) ;
- indices (SPX, NDX, VIX, VXN) : 09:30–16:00 New York, jours ouvrés.

Deux lectures :

- l'historique, depuis `data/prices/<SYMBOLE>/<date>.parquet` (heure de New York
  naïve sur disque, cf. scheduler._flush_bars), resservi avec `ts` en secondes
  UTC ; ces fichiers ne sont que lus ;
- la bougie en cours, depuis le flux spot de CE processus (`rtquote.QUOTES`),
  poussée dans le flux SSE des ticks sous l'étiquette `bar:<SYMBOLE>`.

Données courtier : personnelles, non redistribuables.
"""
from __future__ import annotations

import io
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from . import broadcast, store
from .config import SETTINGS
from .rtquote import QUOTES, Bar

# VIX (25/11/2026) : servi sur la même fenêtre 09:30-16:00 que les autres, bien
# qu'il cote de 03:15 à 16:15 ; l'appli ignore les bougies hors de cette fenêtre.
SYMBOLS = ("QQQ", "NDX", "SPX", "SPY", "VIX", "VXN")
# VXN (26/11/2026) : VXN RECALCULE (gex/vxnlive.py), pas l'indice officiel CBOE.
# Bougies 1 min sur disque sous VXN_CALC ; avant le 26/11, un point par 15 min.
DIRS = {"VXN": "VXN_CALC"}
NY = ZoneInfo("America/New_York")
OPEN_MIN, CLOSE_MIN = 9 * 60 + 30, 16 * 60
# Séance régulière d'abord : un jour sans aucune bougie 09:30-16:00 (férié, cotes
# figées) n'est servi que s'il s'agit de la séance en cours (nuit avant l'ouverture).
COLUMNS = ["ts", "open", "high", "low", "close"]
FEED_INTERVAL_S = 0.5       # rythme du flux spot sans regroupement (cf. rtquote.spot_aggregation)
BUILT_MAX = 64
# attente du fichier avant d'émettre la bougie close locale (la capture écrit toutes les 30 s)
CLOSED_WAIT_S = 90.0

# chemin -> (mtime_ns, taille, a des bougies de séance)
_has_session: dict[tuple[str, str], tuple[tuple, bool]] = {}
# chemin -> (ETag, parquet servi) ; le fichier du jour change toutes les 30 s
_built: dict[tuple[str, str], tuple[str, bytes]] = {}
# chemin -> (signature, bougies de séance par minute), pour la clôture du flux
_file_bars: dict[tuple[str, str], tuple[tuple, dict]] = {}


def _root(symbol: str) -> Path:
    return SETTINGS.data_dir / "prices" / DIRS.get(symbol, symbol)


# Dossiers dont seules les bougies du calcul continu sont servies : le VXN ne
# sort qu'en vraies bougies 1 min, jamais les points de secours à 15 min.
LIVE_ONLY = {"VXN_CALC": "live_dxfeed"}


def _read(path: Path) -> pd.DataFrame:
    df = store._read_parquet_retry(path)
    src = LIVE_ONLY.get(path.parent.name)
    if src is None:
        return df
    return df[df["source"] == src] if "source" in df.columns else df.iloc[0:0]


def _weekday(day: str) -> bool:
    try:
        return datetime.strptime(day, "%Y-%m-%d").weekday() < 5
    except ValueError:
        return False


def _session(df: pd.DataFrame, whole: bool = False) -> pd.DataFrame:
    """Bougies de la séance, `ts` en secondes UTC (début de minute). `whole` :
    toutes les bougies (séance 23/5 déjà recomposée), sinon 09:30-16:00."""
    if df.empty or not {"timestamp", *COLUMNS[1:]} <= set(df.columns):
        return pd.DataFrame(columns=COLUMNS)
    t = pd.to_datetime(df["timestamp"])
    minute = t.dt.hour * 60 + t.dt.minute
    keep = pd.Series(True, index=df.index) if whole else (minute >= OPEN_MIN) & (minute < CLOSE_MIN)
    ts = t[keep].dt.tz_localize(NY).dt.tz_convert("UTC").astype("datetime64[s, UTC]").astype("int64")
    out = df.loc[keep, COLUMNS[1:]].astype(float)
    out.insert(0, "ts", ts.values)
    return out.sort_values("ts", kind="stable").reset_index(drop=True)


def _etag(path: Path) -> tuple[str, tuple[int, int]]:
    st = path.stat()
    return f'"b{st.st_mtime_ns:x}-{st.st_size:x}"', (st.st_mtime_ns, st.st_size)


def _whole(symbol: str) -> bool:
    return store.is_equity(symbol)


def _paths(symbol: str, day: str) -> list[Path]:
    """Fichiers calendaires qui composent la séance `day`."""
    if not _whole(symbol):
        return [_root(symbol) / f"{day}.parquet"]
    prev = (pd.Timestamp(day) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    return [_root(symbol) / f"{prev}.parquet", _root(symbol) / f"{day}.parquet"]


def _sig(paths: list[Path]) -> tuple:
    out = []
    for p in paths:
        try:
            st = p.stat()
            out.append((st.st_mtime_ns, st.st_size))
        except OSError:
            out.append(None)
    return tuple(out)


def _raw(symbol: str, day: str) -> pd.DataFrame:
    if _whole(symbol):
        return store.load_session_prices(symbol, day)
    return _read(_root(symbol) / f"{day}.parquet")


def _current_day(symbol: str) -> str:
    now = datetime.now(NY)
    return store.equity_session_day(now) if _whole(symbol) else now.strftime("%Y-%m-%d")


def _day_has_session(symbol: str, day: str) -> bool:
    paths = _paths(symbol, day)
    sig = _sig(paths)
    key = (symbol, day)
    hit = _has_session.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        raw = _raw(symbol, day)
        if _whole(symbol):
            ok = not raw.empty and (not _session(raw).empty or day == _current_day(symbol))
        else:
            ok = not _session(raw).empty
    except Exception:  # noqa: BLE001 — fichier illisible : séance absente, pas une erreur 500
        ok = False
    _has_session[key] = (sig, ok)
    return ok


def available_days(symbol: str) -> list[str]:
    """Séances disposant d'au moins une bougie ; week-ends et fériés absents."""
    if symbol not in SYMBOLS or not _root(symbol).exists():
        return []
    stems = {p.stem for p in _root(symbol).glob("*.parquet")}
    if _whole(symbol):           # la séance du lendemain commence dans le fichier de la veille
        stems |= {(pd.Timestamp(d) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
                  for d in stems if _weekday_ok(d)}
    return sorted(d for d in stems if _weekday(d) and _day_has_session(symbol, d))


def _weekday_ok(day: str) -> bool:
    try:
        pd.Timestamp(day)
        return True
    except ValueError:
        return False


def session_file(symbol: str, day: str) -> bool:
    """La séance `day` de `symbol` est-elle servie ?"""
    if symbol not in SYMBOLS or not _weekday(day):
        return False
    if not any(p.exists() for p in _paths(symbol, day)):
        return False
    return _day_has_session(symbol, day)


def session_parquet(symbol: str, day: str, matches) -> tuple[str, bytes | None] | None:
    """(ETag, parquet de la séance), contenu à None si `matches(etag)` : le client
    a déjà cette version. None si la séance n'est pas servie."""
    if not session_file(symbol, day):
        return None
    sig = _sig(_paths(symbol, day))
    etag = '"b' + "-".join(f"{s[0]:x}.{s[1]:x}" if s else "0" for s in sig) + '"'
    if matches(etag):
        return etag, None
    key = (symbol, day)
    hit = _built.get(key)
    if hit and hit[0] == etag:
        return hit
    buf = io.BytesIO()
    _session(_raw(symbol, day), whole=_whole(symbol)).to_parquet(buf, index=False)
    if len(_built) >= BUILT_MAX:
        _built.pop(next(iter(_built)))
    _built[key] = (etag, buf.getvalue())
    return _built[key]


def in_session(minute: int, symbol: str | None = None) -> bool:
    d = datetime.fromtimestamp(minute, NY)
    if symbol is not None and _whole(symbol):
        return _weekday(store.equity_session_day(d))
    return d.weekday() < 5 and OPEN_MIN <= d.hour * 60 + d.minute < CLOSE_MIN


def _event(symbol: str, bar, closed: bool) -> str:
    content = {"symbol": symbol, "t": bar.minute, "o": round(bar.open, 4), "h": round(bar.high, 4),
               "l": round(bar.low, 4), "c": round(bar.close, 4)}
    if closed:
        content["closed"] = True
    return json.dumps(content, allow_nan=False)


def _file_bar(symbol: str, minute: int):
    """Bougie `minute` telle que la capture l'a écrite, ou None si elle n'y est pas encore."""
    d = datetime.fromtimestamp(minute, NY)
    day = store.equity_session_day(d) if _whole(symbol) else f"{d:%Y-%m-%d}"
    try:
        sig = _sig(_paths(symbol, day))
        if all(x is None for x in sig):
            return None
        key = (symbol, day)
        hit = _file_bars.get(key)
        if not hit or hit[0] != sig:
            df = _session(_raw(symbol, day), whole=_whole(symbol))
            hit = _file_bars[key] = (sig, {int(r.ts): r for r in df.itertuples(index=False)})
    except Exception:  # noqa: BLE001 — fichier absent ou en cours de remplacement : on réessaiera
        return None
    r = hit[1].get(minute)
    return None if r is None else Bar(minute, r.open, r.high, r.low, r.close)


def bar_producer(symbol: str, quotes=QUOTES, clock=time.time, file_bar=_file_bar):
    """Producteur du canal `bar:<symbol>` : la bougie en cours quand elle change,
    et une fois chaque bougie close (`closed: true`).

    La bougie close est celle du FICHIER (écrite par la capture, qui fait foi) :
    celle de ce processus vient d'une autre connexion de cotations et en diffère.
    Elle part donc dès que le fichier la contient (0 à ~30 s après la minute), la
    bougie suivante étant émise entre-temps ; passé `CLOSED_WAIT_S`, c'est la
    bougie locale qui part, pour ne jamais laisser une minute sans clôture."""
    last = {"j": None, "closed_t": 0}
    pending: list = []                       # bougies locales closes, en attente du fichier

    def produce():
        cur, done = quotes.bar_state(symbol)
        now = clock()
        current = int(now // 60) * 60
        if cur is not None and cur.minute < current:
            cur, done = None, cur            # minute passée, pas encore de nouveau prix
        if done is not None and done.minute > last["closed_t"]:
            last["closed_t"] = done.minute
            # une bougie close ancienne (flux resté sans abonné) n'est pas renvoyée
            if done.minute == current - 60 and in_session(done.minute, symbol):
                pending.append(done)
        if pending:
            local = pending[0]
            bar = file_bar(symbol, local.minute)
            if bar is None and now - (local.minute + 60) >= CLOSED_WAIT_S:
                bar = local
            if bar is not None:
                pending.pop(0)
                return f"data: {_event(symbol, bar, True)}\n\n"
        if cur is None or not in_session(cur.minute, symbol):
            return None
        j = _event(symbol, cur, False)
        if j == last["j"]:
            return None
        last["j"] = j
        return f"data: {j}\n\n"
    return produce


def feed_channels(cash: str | None) -> dict[str, broadcast.Channel]:
    """Canaux `bar:<SYMBOLE>` demandés par `cash=QQQ,SPX` ; un symbole inconnu est ignoré."""
    from .vxnlive import LIVE_BARS

    def make(s):
        # VXN : bougie en cours publiée par la capture (seul process qui le calcule)
        return bar_producer(s, quotes=LIVE_BARS) if s == "VXN" else bar_producer(s)
    return {f"bar:{s}": broadcast.channel(("cash-bar", s), lambda s=s: make(s), FEED_INTERVAL_S)
            for s in (cash or "").split(",") if s in SYMBOLS}
