"""Niveaux QQQ / SPY convertis vers NQ / ES hors séance cash (23/5, bug du 08/12/2026)."""
from __future__ import annotations

import time
from datetime import datetime

import pytest

from gex import app
from gex.metrics import ET
from gex.rtquote import Tick


class _Mardi(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 8, 4, 38, tzinfo=ET)       # 10:38 Paris, cash fermé


class _Samedi(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2026, 12, 12, 10, 0, tzinfo=ET)


@pytest.fixture
def quotes(monkeypatch):
    monkeypatch.setattr(app, "market_is_open", lambda: False)
    monkeypatch.setattr(app, "datetime", _Mardi)
    saved = dict(app.QUOTES.ticks)
    app.QUOTES.ticks.clear()
    now = time.time()
    app.QUOTES.ticks.update({"QQQ": Tick(bid=649.15, ask=649.17, ts=now),
                             "NQ": Tick(bid=26693.0, ask=26693.0, ts=now),
                             "NDX": Tick(last=26500.0, ts=now)})
    yield app.QUOTES.ticks
    app.QUOTES.ticks.clear()
    app.QUOTES.ticks.update(saved)


def test_etf_qui_cote_ratio_sur_les_deux_prix_live(quotes):
    xf, ratio, mode = app._transform_for("QQQ", "NQ")
    assert mode == "ratio" and ratio == pytest.approx(26693.0 / 649.16)
    # un niveau au prix du QQQ tombe au prix du NQ : même écart relatif des deux côtés
    assert xf(649.16) == pytest.approx(26693.0)
    assert xf(648.81) < 26693.0
    assert app.etf_live_ratio("QQQ", "NQ") == pytest.approx(ratio)


def test_cotation_perimee_ou_week_end_comportement_inchange(quotes, monkeypatch):
    quotes["QQQ"].ts = time.time() - 3600
    assert app.etf_live_ratio("QQQ", "NQ") is None
    quotes["QQQ"].ts = time.time()
    monkeypatch.setattr(app, "datetime", _Samedi)
    assert app.etf_live_ratio("QQQ", "NQ") is None


def test_indice_jamais_concerne(quotes):
    assert app.etf_live_ratio("NDX", "NQ") is None
    assert app.etf_live_ratio("SPX", "ES") is None
    assert app.etf_live_ratio("QQQ", None) is None
