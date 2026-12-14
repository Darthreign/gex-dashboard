"""NQ/ES : la collecte rapide garde les échéances lointaines de la large."""
from __future__ import annotations

from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from gex import futopt, metrics, scheduler as sch

NOW = datetime(2026, 12, 14, 11, 0, tzinfo=metrics.ET)      # lundi


def _chain(days, spot=100.0, oi=10.0, now=NOW):
    rows = [{"strike": k, "type": t, "expiry": d, "streamer_symbol": f"{d}{t}{k}",
             "underlying_symbol": "X", "settle_am": False, "open_interest": oi, "bid": 1.0,
             "ask": 1.2, "iv": 0.2, "volume": 5.0, "carry_q": 0.04, "multiplier": 20.0}
            for d in days for k in (95.0, 100.0, 105.0) for t in ("C", "P")]
    df = pd.DataFrame(rows)
    secs = np.asarray(metrics.seconds_to_expiry(df["expiry"], now, metrics.am_settled(df)))
    df["t_years"] = secs / metrics.YEAR_SECONDS
    df["t_var"] = df["t_years"]
    return futopt.apply_greeks(df, spot, 0.04)


D = [date(2026, 12, d) for d in (14, 15, 16, 18, 24)]


def test_echeances_lointaines_ajoutees_au_spot_du_moment():
    fast = _chain(D[:3], spot=102.0, oi=20.0)
    wide = _chain(D, spot=100.0, now=NOW - timedelta(hours=1))
    out = sch.with_far_expiries(fast, (wide, NOW - timedelta(hours=1)), NOW)
    assert sorted(out["expiry"].unique()) == D
    near, far = out[out["expiry"] <= D[2]], out[out["expiry"] > D[2]]
    assert len(near) == len(fast) and (near["open_interest"] == 20.0).all()   # pas de doublon
    assert (out["spot"] == 102.0).all()
    ref = _chain(D[3:], spot=102.0)
    assert far["gex"].sum() == pytest.approx(ref["gex"].sum(), rel=1e-6)
    assert (far["volume"] == 5.0).all()                       # même séance CME : gardé
    assert not out.isna().any().any()


def test_volume_de_la_veille_ecarte_et_chaine_trop_vieille_ignoree():
    fast = _chain(D[:3])
    wide = _chain(D)
    old = datetime(2026, 12, 11, 14, 0, tzinfo=metrics.ET)     # vendredi 14h
    out = sch.with_far_expiries(fast, (wide, old), NOW)
    assert (out.loc[out["expiry"] > D[2], "volume"] == 0.0).all()
    for w in (None, (wide, NOW - timedelta(days=5)), (_chain(D[:2]), old)):
        assert sch.with_far_expiries(fast, w, NOW) is fast


def test_collecte_rapide_complete_state_mais_pas_le_snapshot(monkeypatch):
    fast, wide, saved, state = _chain(D[:3]), _chain(D), {}, {}
    monkeypatch.setattr(sch, "credentials_present", lambda: True)
    monkeypatch.setattr(sch.futopt, "build_native_chain", lambda code, **k: fast.copy())
    monkeypatch.setattr(sch.store, "save_snapshot", lambda c, df, ts: saved.update({c: df}))
    monkeypatch.setattr(sch, "set_state", lambda c, snap, df, summ: state.update({c: df}))
    monkeypatch.setattr(sch, "with_far_expiries",
                        lambda f, w, now, _f=sch.with_far_expiries: _f(f, w, NOW))
    monkeypatch.setattr(sch, "_WIDE", {"NQ": (wide, NOW - timedelta(hours=1))})
    sch.pull_native_options_fast(persist=True)
    assert state["NQ"]["expiry"].max() == D[-1] and state["ES"]["expiry"].max() == D[2]
    assert saved["NQ"]["expiry"].max() == D[2]


def test_un_snapshot_rapide_ne_passe_pas_pour_une_collecte_large():
    assert sch._is_wide(_chain(D), NOW) and not sch._is_wide(_chain(D[:3]), NOW)
