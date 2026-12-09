"""Cartes vanna / charm (prix × temps) des sous-jacents cash pour Squirrel X.

À chaque instant, exposition NETTE de la chaîne sur une grille de prix
hypothétiques autour du spot (même principe que `metrics.vanna_profile` et
`gamma_profile`) : IV de chaque contrat et open interest figés, seul le prix
supposé (et l'instant, pour le temps restant) change.

- `vex` : $ de delta par point de vol (1 %), cf. `metrics.add_second_order`.
- `cex` : $ de delta par séance (horloge de variance), même convention.
- `cex_0dte` : la part de `cex` portée par l'échéance du jour (incluse dans `cex`).
- `dcum` (projection seulement) : delta CUMULÉ que les dealers auront à couvrir
  entre maintenant et l'instant de la ligne, en $ : Σ signe × (δ(t) − δ(maintenant))
  × OI × multiplicateur × prix. Intégrale du charm, bornée (|δ| ≤ 1 par contrat) :
  elle n'explose pas à la cloche comme le charm 0DTE instantané.

Signe : hypothèse dealers longs calls / courts puts, comme le GEX. Positif =
les dealers gagnent du delta (ils VENDENT pour se couvrir), négatif = ils en
perdent (ils ACHÈTENT).

Grille : ±8 % du spot, 161 prix (pas de 0,1 %).

Échelle : `scale_vex` / `scale_cex` = 95e centile de |valeur| sur la grille
(par instant en direct, sur la séance pour l'historique). Couleur conseillée :
tanh(valeur / échelle), qui sature les extrêmes du charm 0DTE de fin de séance
sans écraser le reste. Le client peut aussi afficher `cex − cex_0dte`.

Routes (sous /api/v1/ticks, jeton obligatoire) et canal : cf. gex/ticksapi.py.
"""
from __future__ import annotations

import io
import json
import math
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from . import broadcast, greeks, metrics, rates, store

SYMBOLS = ("QQQ", "NDX", "SPX", "SPY")
NY = ZoneInfo("America/New_York")
# ±8 % comme le Gamma Flip du dashboard (SETTINGS.zg_range) : à ±3 %, les
# lignes zéro (souvent à 3-4 % du spot le 03/12/2026) sortaient de la grille.
RANGE_PCT = 0.08
STEPS = 161                      # pas de 0,1 % du spot
FEED_INTERVAL_S = 15.0
PROJECTION_STEP_MIN = 5
PROJECTION_STEPS = (5, 10, 15, 30)
PROJECTION_CACHE_S = 60.0
SESSION_START = (9, 30)
SESSION_END = (16, 15)
CLOSE = (16, 0)
SCALE_PCTL = 95
_COLS = ["strike", "type", "expiry", "iv", "open_interest", "settle_am",
         "underlying_symbol", "multiplier", "carry_q", "spot"]


def _prep(df: pd.DataFrame, now_et: datetime) -> pd.DataFrame | None:
    """Contrats utiles à `now_et` avec leur temps restant, calendaire et de variance."""
    d = df[(df["iv"] > 1e-4) & (df["open_interest"] > 0)]
    if d.empty:
        return None
    am = metrics.am_settled(d)
    secs = metrics.seconds_to_expiry(d["expiry"], now_et, am)
    keep = secs > 0
    if not keep.any():
        return None
    d = d[keep].reset_index(drop=True)
    d["_t"] = np.maximum(secs[keep], 300.0) / metrics.YEAR_SECONDS
    d["_tv"] = metrics.t_var_years(now_et, d["expiry"], metrics.am_settled(d))
    return d


def _arrays(d: pd.DataFrame):
    col = lambda name: d[name].to_numpy(dtype=float)[:, None]  # noqa: E731
    q = np.asarray(metrics.carry(d), dtype=float)
    mult = np.asarray(metrics.multiplier(d), dtype=float)
    return (col("strike"), col("_t"), col("_tv"), col("iv"), col("open_interest"),
            (q[:, None] if q.ndim else q), (mult[:, None] if mult.ndim else mult),
            np.where((d["type"] == "C").to_numpy(), 1.0, -1.0)[:, None],
            (d["type"] == "C").to_numpy()[:, None])


def grid_for(spot: float) -> np.ndarray:
    return np.linspace(spot * (1 - RANGE_PCT), spot * (1 + RANGE_PCT), STEPS)


def exposures(df: pd.DataFrame, now_et: datetime, grid: np.ndarray) -> dict | None:
    """VEX, CEX et CEX 0DTE nets sur `grid` à l'instant `now_et`."""
    d = _prep(df, now_et)
    if d is None:
        return None
    k, t, tv, iv, oi, q, mult, sign, is_call = _arrays(d)
    r = rates.current_rate()
    g = grid[None, :]
    notional = sign * oi * mult * g
    vex = (notional * greeks.vanna(g, k, t, r, iv, q) * 0.01).sum(axis=0)
    ratio = t / tv                                   # horloge de variance (cf. metrics.variance_clock)
    c = greeks.charm(g, k, tv, r * ratio, iv * np.sqrt(ratio), q * ratio, is_call) / metrics.TRADING_DAYS
    per = notional * c
    zero_dte = (pd.to_datetime(d["expiry"]).dt.date == now_et.date()).to_numpy()[:, None]
    return {"vex": vex, "cex": per.sum(axis=0), "cex_0dte": (per * zero_dte).sum(axis=0)}


def _deltas(d: pd.DataFrame, now_et: datetime, g: np.ndarray) -> np.ndarray:
    """δ signé × OI × mult × prix par contrat et par prix, temps restant à `now_et`
    (contrat expiré : delta de règlement, 1/0 selon la moneyness)."""
    am = metrics.am_settled(d)
    secs = metrics.seconds_to_expiry(d["expiry"], now_et, am)
    t = (np.maximum(secs, 1.0) / metrics.YEAR_SECONDS)[:, None]
    k = d["strike"].to_numpy(dtype=float)[:, None]
    iv = d["iv"].to_numpy(dtype=float)[:, None]
    q = np.asarray(metrics.carry(d), dtype=float)
    q = q[:, None] if q.ndim else q
    mult = np.asarray(metrics.multiplier(d), dtype=float)
    mult = mult[:, None] if mult.ndim else mult
    is_call = (d["type"] == "C").to_numpy()[:, None]
    r = rates.current_rate()
    live = np.where(is_call, greeks.call_delta(g, k, t, r, iv, q), greeks.put_delta(g, k, t, r, iv, q))
    settled = np.where(is_call, (g > k).astype(float), -(g < k).astype(float))
    delta = np.where((secs > 0)[:, None], live, settled)
    sign = np.where(is_call, 1.0, -1.0)
    return sign * delta * d["open_interest"].to_numpy(dtype=float)[:, None] * mult * g


def zero_line(grid: np.ndarray, profile: np.ndarray, spot: float) -> float | None:
    hit = metrics._nearest_crossing(grid, profile, spot)
    return round(hit[0], 4) if hit else None


def _scale(*arrays) -> float | None:
    a = np.abs(np.concatenate([np.ravel(x) for x in arrays]))
    a = a[np.isfinite(a) & (a > 0)]
    return float(np.percentile(a, SCALE_PCTL)) if len(a) else None


def frame(df: pd.DataFrame, spot: float, now_et: datetime) -> dict | None:
    """Une colonne de la carte : grille centrée sur `spot`, valeurs et lignes zéro."""
    grid = grid_for(spot)
    ex = exposures(df, now_et, grid)
    if ex is None:
        return None
    rest = ex["cex"] - ex["cex_0dte"]
    return {"grid": grid, **ex, "spot": float(spot),
            "zero_vex": zero_line(grid, ex["vex"], spot),
            "zero_cex": zero_line(grid, ex["cex"], spot),
            "zero_cex_ex0dte": zero_line(grid, rest, spot),
            "scale_vex": _scale(ex["vex"]), "scale_cex": _scale(ex["cex"])}


def _close_of(now_et: datetime) -> datetime:
    return now_et.replace(hour=CLOSE[0], minute=CLOSE[1], second=0, microsecond=0)


def projection(df: pd.DataFrame, spot: float, now_et: datetime,
               step_min: int = PROJECTION_STEP_MIN) -> pd.DataFrame | None:
    """Carte de maintenant à 16:00 ET, chaîne actuelle figée (IV, OI), grille
    FIXE centrée sur le spot actuel. None après 16:00 ET."""
    close = _close_of(now_et)
    if now_et >= close:
        return None
    times = [now_et]
    nxt = now_et.replace(second=0, microsecond=0) + timedelta(minutes=step_min - now_et.minute % step_min)
    while nxt < close:
        times.append(nxt)
        nxt += timedelta(minutes=step_min)
    times.append(close)
    grid = grid_for(spot)
    d0 = df[(df["iv"] > 1e-4) & (df["open_interest"] > 0)].reset_index(drop=True)
    d0 = d0[metrics.seconds_to_expiry(d0["expiry"], now_et, metrics.am_settled(d0)) > 0].reset_index(drop=True)
    if d0.empty:
        return None
    base = _deltas(d0, now_et, grid[None, :]).sum(axis=0)
    rows = []
    for t in times:
        ex = exposures(d0, t, grid) if t < close else None
        dcum = _deltas(d0, t, grid[None, :]).sum(axis=0) - base
        zero = lambda a: zero_line(grid, a, spot) if a is not None else None  # noqa: E731
        vex = ex["vex"] if ex else np.full(len(grid), np.nan)
        cex = ex["cex"] if ex else np.full(len(grid), np.nan)
        c0 = ex["cex_0dte"] if ex else np.full(len(grid), np.nan)
        rows.append(pd.DataFrame({
            "ts": float(t.timestamp()), "price": grid, "vex": vex, "cex": cex,
            "cex_0dte": c0, "dcum": dcum, "spot": float(spot),
            "zero_vex": zero(ex["vex"]) if ex else None,
            "zero_cex": zero(ex["cex"]) if ex else None,
            "zero_dcum": zero(dcum) if t > now_et else None}))
    out = _floats(pd.concat(rows, ignore_index=True))
    out["scale_vex"] = _scale(out["vex"].dropna())
    out["scale_cex"] = _scale(out["cex"].dropna())
    out["scale_dcum"] = _scale(out["dcum"])
    return out


# --- direct -----------------------------------------------------------------

def live_chain(symbol: str) -> tuple[pd.DataFrame, float] | None:
    from .app import STATE, chain_state
    st = chain_state(symbol)
    with STATE.lock:
        df, snap = st.enriched, st.snapshot
    if df is None or snap is None or not snap.spot:
        return None
    return df, float(snap.spot)


def _round(a) -> list:
    return [None if not math.isfinite(v) else round(float(v)) for v in np.asarray(a, dtype=float)]


def event(symbol: str, clock=None, chain=None) -> dict | None:
    now = clock() if clock else datetime.now(NY)
    got = (chain or live_chain)(symbol)
    if got is None:
        return None
    df, spot = got
    f = frame(df, spot, now)
    if f is None:
        return None
    g = f["grid"]
    return {"symbol": symbol, "t": int(now.timestamp()), "spot": round(spot, 4),
            "price0": round(float(g[0]), 4), "step": round(float(g[1] - g[0]), 6), "n": len(g),
            "vex": _round(f["vex"]), "cex": _round(f["cex"]), "cex_0dte": _round(f["cex_0dte"]),
            "zero_vex": f["zero_vex"], "zero_cex": f["zero_cex"],
            "zero_cex_ex0dte": f["zero_cex_ex0dte"],
            "scale_vex": f["scale_vex"] and round(f["scale_vex"]),
            "scale_cex": f["scale_cex"] and round(f["scale_cex"])}


def producer(symbol: str, build=event):
    last = {"j": None}

    def produce() -> str | None:
        content = build(symbol)
        if content is None:
            return None
        body = {k: v for k, v in content.items() if k != "t"}
        j = json.dumps(body, allow_nan=False)
        if j == last["j"]:                 # rien n'a bougé (marché fermé) : pas d'envoi
            return None
        last["j"] = j
        return f"data: {json.dumps(content, allow_nan=False)}\n\n"
    return produce


def feed_channels(syms: str | None) -> dict[str, broadcast.Channel]:
    """Canaux `vannacharm:<SYMBOLE>` demandés par `vannacharm=QQQ,SPX`."""
    return {f"vannacharm:{s}": broadcast.channel(("vannacharm", s), lambda s=s: producer(s),
                                                 FEED_INTERVAL_S)
            for s in (syms or "").split(",") if s in SYMBOLS}


# --- historique (snapshots) -------------------------------------------------

def _snap_key(symbol: str) -> str:
    return f"{symbol}_RT"


def available_days(symbol: str) -> list[str]:
    return store.snapshot_days(_snap_key(symbol)) if symbol in SYMBOLS else []


_hist_cache: dict[tuple[str, str], tuple[tuple, bytes]] = {}
_hist_lock = threading.Lock()


def _in_session(ts: datetime) -> bool:
    hm = (ts.hour, ts.minute)
    return SESSION_START <= hm <= SESSION_END


def session(symbol: str, day: str) -> pd.DataFrame:
    """Une carte par snapshot de chaîne de la séance (09:30-16:15 ET), format
    long : une ligne par (instant, prix)."""
    snaps = store.load_day_snapshots(_snap_key(symbol), day, columns=_COLS)
    parts = []
    for ts, df in snaps:
        if not _in_session(ts) or df.empty or "spot" not in df:
            continue
        now = ts.replace(tzinfo=NY)
        f = frame(df, float(df["spot"].iloc[0]), now)
        if f is None:
            continue
        parts.append(pd.DataFrame({
            "ts": float(now.timestamp()), "price": f["grid"], "vex": f["vex"],
            "cex": f["cex"], "cex_0dte": f["cex_0dte"], "spot": f["spot"],
            "zero_vex": f["zero_vex"], "zero_cex": f["zero_cex"],
            "zero_cex_ex0dte": f["zero_cex_ex0dte"]}))
    if not parts:
        return pd.DataFrame()
    out = _floats(pd.concat(parts, ignore_index=True))
    out["scale_vex"] = _scale(out["vex"])
    out["scale_cex"] = _scale(out["cex"])
    return out


def _floats(df: pd.DataFrame) -> pd.DataFrame:
    """Toutes les colonnes en float64 : une ligne zéro absente devient NaN."""
    return df.apply(lambda c: pd.to_numeric(c, errors="coerce")).astype("float64")


def _to_parquet(df: pd.DataFrame) -> bytes:
    buf = io.BytesIO()
    df.to_parquet(buf, index=False)
    return buf.getvalue()


def session_parquet(symbol: str, day: str) -> bytes | None:
    """Parquet de la séance, recalculé seulement quand un snapshot s'ajoute."""
    if symbol not in SYMBOLS:
        return None
    root = store.SETTINGS.data_dir / "snapshots" / _snap_key(symbol) / day
    files = sorted(root.glob("*.parquet")) if root.exists() else []
    if not files:
        return None
    sig = (len(files), files[-1].name)
    with _hist_lock:
        hit = _hist_cache.get((symbol, day))
    if hit and hit[0] == sig:
        return hit[1]
    df = session(symbol, day)
    if df.empty:
        return None
    data = _to_parquet(df)
    with _hist_lock:
        if len(_hist_cache) > 64:
            _hist_cache.clear()
        _hist_cache[(symbol, day)] = (sig, data)
    return data


_proj_cache: dict[tuple[str, int], tuple[float, bytes | None]] = {}


def projection_parquet(symbol: str, clock=None, chain=None,
                       step_min: int = PROJECTION_STEP_MIN) -> bytes | None:
    """Projection recalculée au plus une fois par minute (~5 s de calcul sur SPX)."""
    if symbol not in SYMBOLS or step_min not in PROJECTION_STEPS:
        return None
    mono = time.monotonic()
    with _hist_lock:
        hit = _proj_cache.get((symbol, step_min))
    if hit and mono - hit[0] < PROJECTION_CACHE_S and clock is None:
        return hit[1]
    got = (chain or live_chain)(symbol)
    if got is None:
        return None
    df, spot = got
    out = projection(df, spot, clock() if clock else datetime.now(NY), step_min)
    data = None if out is None else _to_parquet(out)
    with _hist_lock:
        _proj_cache[(symbol, step_min)] = (mono, data)
    return data
