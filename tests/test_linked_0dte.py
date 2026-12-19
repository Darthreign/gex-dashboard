"""Niveaux liés (Squirrel X) : le jeu 0DTE a son propre flip et son HVL, et les
deux jeux portent le max pain (08/12/2026). Chaîne QQQ réelle du 08/12/2026."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from gex import app, metrics

SNAP = Path(__file__).resolve().parents[1] / "data/snapshots/QQQ_RT/2026-12-08/103024.parquet"


@pytest.fixture
def linked(monkeypatch):
    if not SNAP.exists():
        pytest.skip("snapshot QQQ du 08/12/2026 absent")
    df = pd.read_parquet(SNAP)
    spot = float(df["spot"].iloc[0])
    st = SimpleNamespace(enriched=df, snapshot=SimpleNamespace(spot=spot, fetched_at=1.0),
                         summary=SimpleNamespace(zero_gamma=metrics.zero_gamma(df, spot)))
    monkeypatch.setattr(app, "chain_state", lambda s: st)
    monkeypatch.setattr(app, "_scalp_as_of", lambda s: "x")
    monkeypatch.setattr(app, "ref_spot", lambda s, x: x)
    monkeypatch.setattr(app, "side_spot", lambda s, x: x)
    monkeypatch.setattr(app, "datetime", type("D", (datetime,), {
        "now": classmethod(lambda cls, tz=None: datetime(2026, 12, 8, 10, 30, tzinfo=tz))}))
    app._LINKED_NATIVE.clear()
    app._LINKED_FLIPS.clear()
    return df, spot, st.summary.zero_gamma


def test_flip_0dte_distinct_et_max_pain(linked):
    df, spot, zg_all = linked
    native = app._linked_native("QQQ")
    by = {s: {r.kind: r for r in native[k]} for s, k in (("all", "levels"), ("0", "levels_0dte"))}
    sub = df[df["expiry"] == df["expiry"].min()]
    assert by["all"]["zg"].price == zg_all                    # flip publié toutes échéances
    assert by["0"]["zg"].price == pytest.approx(metrics.zero_gamma(sub, spot))
    assert by["0"]["zg"].price != pytest.approx(zg_all)
    assert by["0"]["mp"].price == metrics.max_pain(sub) == by["all"]["mp"].price
    assert by["all"]["mp"].name == "Max Pain" and app.rung_color(by["0"]["mp"]) == app.C["muted"]
    assert by["0"]["zcum"].price == metrics.cumulative_zero(sub)
    assert by["all"]["zcum"].price == metrics.cumulative_zero(df)
    prices = [r.price for r in native["levels_0dte"]]
    assert prices == sorted(prices, reverse=True)


def test_flux_produit_flip_0dte_et_max_pain(monkeypatch):
    """levels:<SYM> (options du future) : le jeu 0DTE prend `flips_0dte`, et le
    max pain sort dans le jeu dont il vient."""
    ctx = {"snap_spot": 20000.0, "zg": 20100.0, "hvl": 20050.0,
           "keys": {"call_wall": 20200.0, "max_pain": 19950.0}, "walls": [],
           "keys_0dte": {"max_pain": 20025.0}, "walls_0dte": [],
           "flips_0dte": (19980.0, None), "zeros": {"": (20310.0, False), "_0dte": (None, False)}}
    monkeypatch.setattr(app, "scalp_context", lambda s: ctx)
    monkeypatch.setattr(app, "_scalp_as_of", lambda s: "x")
    monkeypatch.setattr(app, "_feed_notional", lambda s: None)
    d = app.scalp_feed_levels("NQ")
    tout = {r["kind"]: r["price"] for r in d["levels"]}
    zero = {r["kind"]: r["price"] for r in d["levels_0dte"]}
    assert (tout["zg"], tout["hvl"], tout["mp"]) == (20100.0, 20050.0, 19950.0)
    assert (zero["zg"], zero["mp"]) == (19980.0, 20025.0) and "hvl" not in zero
    assert tout["zcum"] == 20310.0 and "zcum" not in zero      # absent : omis
    row = next(r for r in d["levels"] if r["kind"] == "zcum")
    assert row["name"] == "Zéro Gamma" and row["gex"] is None and "trough" not in row
    ctx["zeros"] = {"": (20310.0, False), "_0dte": (19900.0, True)}
    d = app.scalp_feed_levels("NQ")
    assert [r["kind"] for r in d["levels"] + d["levels_0dte"] if "trough" in r] == ["zcum"]
    assert next(r for r in d["levels_0dte"] if r["kind"] == "zcum")["trough"] is True


def _gex(*vals):
    return pd.DataFrame({"strike": [100.0 + 10 * i for i in range(len(vals))], "gex": vals})


def test_zero_du_cumul_ou_point_bas():
    z = metrics.cumulative_zero
    assert z(_gex(-2.0, -4.0, 3.0, 6.0)) == pytest.approx(125.0)   # cumul -2 -6 -3 +3
    assert z(_gex(-2.0, -4.0, 3.0, 1.0)) == 110.0                  # jamais compensé : point bas
    assert z(_gex(-1.0, 2.0, -8.0, 3.0, 8.0)) == pytest.approx(135.0)  # passage d'avant ignoré
    assert z(_gex(1.0, 2.0)) is None and z(_gex(-1.0, -2.0)) is None
    assert z(_gex()) is None
    info = metrics.cumulative_zero_info
    assert info(_gex(-2.0, -4.0, 3.0, 1.0)) == (110.0, True)
    assert info(_gex(-2.0, -4.0, 3.0, 6.0))[1] is False and info(_gex(1.0, 2.0)) == (None, False)
