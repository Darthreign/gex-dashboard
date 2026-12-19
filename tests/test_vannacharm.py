"""Cartes vanna / charm des cash pour Squirrel X (gex/vannacharm.py)."""
from __future__ import annotations

import io
import json
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from flask import Flask

from gex import metrics, store, ticksapi, vannacharm as vc
from gex.config import SETTINGS

TOKEN = "jeton-de-test"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 12, 3, 12, 0, tzinfo=vc.NY)


def _chain(spot=100.0, days=(0, 7), oi_put=1500.0) -> pd.DataFrame:
    rows = []
    for d in days:
        for k in np.arange(90.0, 110.5, 1.0):
            for typ in ("C", "P"):
                rows.append({"strike": k, "type": typ, "expiry": NOW.date() + timedelta(days=d),
                             "iv": 0.20, "open_interest": 1000.0 if typ == "C" else oi_put,
                             "settle_am": False, "underlying_symbol": "SPXW",
                             "multiplier": 100.0, "carry_q": 0.0, "spot": spot})
    return pd.DataFrame(rows)


def _with_times(df, now):
    am = metrics.am_settled(df)
    secs = metrics.seconds_to_expiry(df["expiry"], now, am)
    d = df[secs > 0].reset_index(drop=True)
    d["t_years"] = np.maximum(secs[secs > 0], 300.0) / metrics.YEAR_SECONDS
    d["t_var"] = metrics.t_var_years(now, d["expiry"], metrics.am_settled(d))
    return d


def test_au_spot_memes_valeurs_que_le_dashboard():
    df = _chain()
    ex = vc.exposures(df, NOW, np.array([100.0]))
    ref = metrics.add_second_order(_with_times(df, NOW), 100.0)
    assert ex["vex"][0] == pytest.approx(ref["vex"].sum(), rel=1e-9)
    assert ex["cex"][0] == pytest.approx(ref["cex"].sum(), rel=1e-9)


def test_part_0dte_isolee():
    only0 = vc.exposures(_chain(days=(0,)), NOW, vc.grid_for(100.0))
    assert np.allclose(only0["cex"], only0["cex_0dte"])
    later = vc.exposures(_chain(days=(7,)), NOW, vc.grid_for(100.0))
    assert np.allclose(later["cex_0dte"], 0.0)


def test_cadre_grille_et_ligne_zero():
    f = vc.frame(_chain(), 100.0, NOW)
    g = f["grid"]
    assert len(g) == vc.STEPS and g[0] == pytest.approx(92.0) and g[-1] == pytest.approx(108.0)
    assert f["scale_vex"] > 0 and f["scale_cex"] > 0
    prof = np.array([-2.0, -1.0, 1.0, 2.0])
    assert vc.zero_line(np.array([98.0, 99.0, 100.0, 101.0]), prof, 100.0) == pytest.approx(99.5)
    assert vc.zero_line(np.arange(4.0), np.ones(4), 1.0) is None


def test_projection_jusqu_a_16h():
    p = vc.projection(_chain(), 100.0, NOW, step_min=15)
    ts = sorted(p["ts"].unique())
    assert ts[0] == NOW.timestamp()
    assert ts[-1] == NOW.replace(hour=16, minute=0).timestamp()
    assert len(ts) == 1 + 15 + 1                            # 12:00, 12:15 ... 15:45, 16:00
    assert p.groupby("ts")["price"].apply(lambda s: tuple(s)).nunique() == 1   # grille fixe
    first = p[p.ts == ts[0]]
    assert np.allclose(first["dcum"], 0.0)
    last = p[p.ts == ts[-1]]
    assert last["vex"].isna().all() and last["dcum"].notna().all()
    assert all(p.dtypes == "float64")
    assert vc.projection(_chain(), 100.0, NOW.replace(hour=16, minute=5)) is None


def test_dcum_reste_borne_quand_le_charm_explose():
    """Le charm 0DTE explose à la cloche ; le delta cumulé reste borné par
    Σ |OI × mult × prix| (|δ| ≤ 1 par contrat)."""
    df = _chain(days=(0,))
    late = NOW.replace(hour=15, minute=55)
    p = vc.projection(df, 100.0, late, step_min=5)
    bound = (df["open_interest"] * 100.0).sum() * 108.0
    assert p["dcum"].abs().max() <= bound


def test_evenement_direct_et_deduplication():
    chain = lambda s: (_chain(), 100.0)  # noqa: E731
    ev = vc.event("SPX", clock=lambda: NOW, chain=chain)
    assert ev["n"] == vc.STEPS == len(ev["vex"]) == len(ev["cex"]) == len(ev["cex_0dte"])
    assert ev["price0"] == pytest.approx(92.0) and ev["step"] == pytest.approx(0.1)
    json.dumps(ev, allow_nan=False)
    prod = vc.producer("SPX", build=lambda s: vc.event(s, clock=lambda: NOW, chain=chain))
    assert prod().startswith("data: ") and prod() is None


def _write_snaps(root, day):
    d = root / "snapshots" / "SPX_RT" / day
    d.mkdir(parents=True)
    for hms in ("080000", "100000", "103000"):
        _chain().to_parquet(d / f"{hms}.parquet", index=False)


def test_historique_depuis_les_snapshots(tmp_path, monkeypatch):
    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    vc._hist_cache.clear()
    _write_snaps(tmp_path, "2026-12-03")
    df = pd.read_parquet(io.BytesIO(vc.session_parquet("SPX", "2026-12-03")))
    assert df["ts"].nunique() == 2                          # 08:00 ET hors séance
    assert df["ts"].min() == datetime(2026, 12, 3, 10, 0, tzinfo=vc.NY).timestamp()
    assert all(df.dtypes == "float64")
    assert {"vex", "cex", "cex_0dte", "zero_vex", "zero_cex", "scale_cex"} <= set(df.columns)


def test_canaux_et_routes(tmp_path, monkeypatch):
    assert set(ticksapi.stream_channels(None, None, vannacharm="SPX,QQQ,NQ")) == {
        "vannacharm:SPX", "vannacharm:QQQ"}
    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    monkeypatch.setenv("GEX_TICKS_TOKEN", TOKEN)
    ticksapi._hits.clear()
    vc._hist_cache.clear()
    vc._proj_cache.clear()
    _write_snaps(tmp_path, "2026-12-03")
    monkeypatch.setattr(vc, "live_chain", lambda s: (_chain(), 100.0))
    monkeypatch.setattr(vc, "datetime", type("D", (datetime,), {
        "now": classmethod(lambda cls, tz=None: NOW)}))
    server = Flask(__name__)
    ticksapi.register_ticks_api(server)
    c = server.test_client()
    assert c.get("/api/v1/ticks/vannacharm/SPX/days").status_code == 401
    assert c.get("/api/v1/ticks/vannacharm/SPX/days", headers=AUTH).get_json() == {"days": ["2026-12-03"]}
    assert c.get("/api/v1/ticks/vannacharm/NQ/days", headers=AUTH).status_code == 404
    r = c.get("/api/v1/ticks/vannacharm/SPX/2026-12-03.parquet", headers=AUTH)
    assert r.status_code == 200 and pd.read_parquet(io.BytesIO(r.data))["ts"].nunique() == 2
    assert c.get("/api/v1/ticks/vannacharm/SPX/2026-12-02.parquet", headers=AUTH).status_code == 404
    r = c.get("/api/v1/ticks/vannacharm/SPX/projection.parquet?step=30", headers=AUTH)
    assert r.status_code == 200 and pd.read_parquet(io.BytesIO(r.data))["ts"].nunique() == 1 + 7 + 1
    assert c.get("/api/v1/ticks/vannacharm/SPX/projection.parquet?step=7", headers=AUTH).status_code == 400
