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
    prices = [r.price for r in native["levels_0dte"]]
    assert prices == sorted(prices, reverse=True)
