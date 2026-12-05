"""API JSON locale (gex/api.py) : vérifie le contrat de données exposé,
pas le réseau — utilise le client de test Flask directement, sans lancer de
vrai serveur.
"""
from __future__ import annotations

from datetime import datetime

import pandas as pd
import pytest
from flask import Flask

from gex import metrics
from gex.api import register_api
from gex.ingest import ChainSnapshot
from gex.metrics import ET
from gex.scheduler import STATE


def _seed(symbol: str, source: str = "cboe") -> None:
    """Peuple STATE[symbol] avec une chaîne minimale mais réaliste (asymétrie
    call/put pour éviter le cas dégénéré où GEX/DEX net s'annulent, cf.
    test_metrics.py)."""
    exp = (datetime.now(ET) + pd.Timedelta(days=30)).date()
    rows = []
    for typ, oi in (("C", 100.0), ("P", 200.0)):
        rows.append({
            "contract": f"TST{typ}", "strike": 100.0, "type": typ, "expiry": exp,
            "bid": 1.0, "ask": 1.2, "iv": 0.2, "open_interest": oi,
            "volume": 10.0, "delta_cboe": 0.0, "gamma_cboe": 0.0,
            "last_trade_price": 0.0,
        })
    now = datetime.now(ET)
    snap = ChainSnapshot(symbol=symbol, spot=100.0, feed_timestamp=now.replace(tzinfo=None),
                        fetched_at=now.replace(tzinfo=None), options=pd.DataFrame(rows))
    df = metrics.enrich(snap)
    summary = metrics.summarize(snap, df, with_basis=False)
    summary.source = source
    st = STATE.get(symbol)
    st.snapshot, st.enriched, st.summary = snap, df, summary


def _client():
    app = Flask(__name__)
    register_api(app)
    return app.test_client()


def test_symbols_liste_ce_qui_a_un_summary():
    _seed("TST1")
    r = _client().get("/api/v1/symbols")
    assert r.status_code == 200
    assert "TST1" in r.get_json()


def test_summary_sert_toutes_les_sources_y_compris_dxfeed():
    """Portée volontaire de la licence (cf. docstring du module) : ce flux
    local sert TOUTES les sources, y compris dxfeed — contrairement à
    gex.export, qui lui filtre parce qu'il prépare un partage à des tiers."""
    _seed("TST2", source="dxfeed")
    r = _client().get("/api/v1/TST2/summary")
    assert r.status_code == 200
    body = r.get_json()
    assert body["source"] == "dxfeed"
    assert body["spot"] == 100.0
    assert "net_dex" in body


def test_symbole_sans_donnees_404():
    r = _client().get("/api/v1/UNSYMBOLEJAMAISVU/summary")
    assert r.status_code == 404


def test_levels_et_regime():
    _seed("TST3")
    c = _client()
    r = c.get("/api/v1/TST3/levels")
    assert r.status_code == 200
    body = r.get_json()
    assert "gex_walls" in body and "key_levels" in body

    r2 = c.get("/api/v1/TST3/regime")
    assert r2.status_code == 200
    body2 = r2.get_json()
    assert "severity" in body2 and "disclaimer" in body2


def test_strikes_colonnes_attendues():
    _seed("TST4")
    r = _client().get("/api/v1/TST4/strikes")
    assert r.status_code == 200
    rows = r.get_json()["rows"]
    assert rows
    assert set(rows[0]) == {"strike", "type", "expiry", "open_interest", "gex", "dex"}


def test_vix_endpoint(monkeypatch):
    """`/api/v1/vix` renvoie la valeur courante, le seuil, et si on est au-dessus."""
    from gex import digest
    monkeypatch.setattr(digest, "_current_vix", lambda: 16.5)
    r = _client().get("/api/v1/vix")
    assert r.status_code == 200
    body = r.get_json()
    assert body["available"] is True and body["vix"] == 16.5
    assert body["seuil"] == digest.VIX_SEUIL and body["above"] is True
    assert body["grade"]["label"] == "Normal-haut"      # 16.5 -> régime gradé
    # indisponible -> available False
    monkeypatch.setattr(digest, "_current_vix", lambda: None)
    assert _client().get("/api/v1/vix").get_json()["available"] is False


def test_spot_context_live_avec_variation_du_jour(monkeypatch):
    """`/api/v1/<symbol>/spot` — pour les sous-jacents SANS chaîne d'options
    (ZT, ZN, CL, GC, 6E), pour lesquels `/summary` renvoie 404 (STATE n'est
    jamais peuplé, cf. api._context_spot). Régression du 2026-09-23 : le
    skill premarket-nq visait `/summary` pour ces 5 axes, qui échouait
    systématiquement."""
    from gex import rtquote, store

    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "price", lambda sym: 110.25)
    monkeypatch.setattr(store, "load_prices", lambda sym, day: pd.DataFrame(
        {"open": [110.0], "close": [110.25]}))

    r = _client().get("/api/v1/ZN/spot")
    assert r.status_code == 200
    body = r.get_json()
    assert body["spot"] == 110.25 and body["live"] is True
    assert body["open"] == 110.0
    assert body["change"] == pytest.approx(0.25)


def test_spot_context_repli_sur_bougies_sans_flux_live(monkeypatch):
    """Sans compte courtier connecté, repli sur la dernière bougie 1 min du
    jour au lieu du flux live."""
    from gex import rtquote, store

    monkeypatch.setattr(rtquote, "credentials_present", lambda: False)
    monkeypatch.setattr(store, "load_prices", lambda sym, day: pd.DataFrame(
        {"open": [80.0], "close": [80.5]}))

    body = _client().get("/api/v1/ZT/spot").get_json()
    assert body["spot"] == 80.5 and body["live"] is False


def test_spot_context_sans_donnee_404(monkeypatch):
    from gex import rtquote, store

    monkeypatch.setattr(rtquote, "credentials_present", lambda: False)
    monkeypatch.setattr(store, "load_prices", lambda sym, day: pd.DataFrame())

    r = _client().get("/api/v1/GC/spot")
    assert r.status_code == 404


def test_digest_expose_les_familles():
    """Le digest doit exposer le détail par famille (score/statut/confiance) —
    c'est ce que le journal stocke pour le backtest."""
    from gex import digest as digest_mod

    def _row(sym, gex, dex):
        return {"symbol": sym, "net_gex": gex, "net_dex": dex, "hist": None}

    rows = [_row(s, +1e9, +1e9) for s in ("SPX", "SPY", "ES")]
    rows += [_row("NDX", -1e9, +1e9), _row("QQQ", -1e9, +1e9), _row("NQ", +1e9, +1e9)]
    d = digest_mod.build_digest(rows, vix=12.0)
    assert set(d.families) == {"S&P", "Nasdaq"}
    assert d.families["Nasdaq"]["statut"] == "neg"
    assert "score" in d.families["Nasdaq"] and "confiance" in d.families["Nasdaq"]


def test_count_reversals():
    from gex.api import _count_reversals
    # monte à 130 (établit la hausse), reflue à 95 (1er retournement), remonte
    # à 135 (2e). Le mouvement initial d'établissement ne compte pas.
    closes = [100, 110, 105, 130, 95, 100, 135]
    assert _count_reversals(closes, threshold=30) == 2
    assert _count_reversals(closes, threshold=100) == 0   # rien d'assez ample
    assert _count_reversals([], threshold=30) == 0


def test_session_context_depuis_les_bougies(monkeypatch):
    from gex import store
    from gex.api import _session_context

    jour = pd.DataFrame({
        "timestamp": pd.date_range("2026-08-03 09:30", periods=5, freq="min"),
        "open":  [20000, 20050, 20100, 20080, 20120],
        "high":  [20060, 20110, 20130, 20120, 20160],
        "low":   [19990, 20040, 20070, 20060, 20100],
        "close": [20050, 20100, 20080, 20110, 20150],
    })
    veille = pd.DataFrame({
        "timestamp": pd.date_range("2026-07-31 09:30", periods=2, freq="min"),
        "open": [19900, 19950], "high": [20000, 19980],
        "low": [19850, 19900], "close": [19950, 19970],
    })

    def fake_load(symbol, day):
        if day == "2026-08-03":
            return jour
        if day == "2026-07-31":
            return veille
        return pd.DataFrame()

    monkeypatch.setattr(store, "load_prices", fake_load)
    ctx = _session_context("NQ", "2026-08-03")
    assert ctx["available"] is True
    assert ctx["open"] == 20000 and ctx["close"] == 20150
    assert ctx["high"] == 20160 and ctx["low"] == 19990
    assert ctx["prev_close"] == 19970                 # dernière clôture de la veille
    assert ctx["gap"] == round(20000 - 19970, 2)
    assert ctx["max_up"] == 160 and ctx["max_down"] == 10
    assert ctx["weekday"] == 0                         # 2026-08-03 est un lundi


def test_session_context_indisponible(monkeypatch):
    from gex import store
    from gex.api import _session_context
    monkeypatch.setattr(store, "load_prices", lambda s, d: pd.DataFrame())
    ctx = _session_context("NQ", "2026-08-03")
    assert ctx["available"] is False
    assert ctx["weekday"] == 0


def test_cors_ouvert_car_le_garde_fou_est_le_scope_reseau():
    """cf. docstring du module : le CORS large est volontaire, la vraie
    protection est de ne jamais exposer ce serveur au-delà du poste local."""
    _seed("TST5")
    r = _client().get("/api/v1/symbols")
    assert r.headers.get("Access-Control-Allow-Origin") == "*"


def test_last_trade_autonome_repli_sur_quotes_si_ticks_muet(monkeypatch):
    """Mode autonome (pas de capture séparée) : tickcapture.CAPTURE n'a encore
    rien vu -> repli sur le flux Quote (rtquote.QUOTES.last), arrondi au pas."""
    from gex import capturebus, rtquote
    from gex.tickcapture import CAPTURE
    monkeypatch.setattr(capturebus, "remote_url", lambda: None)
    monkeypatch.setattr(CAPTURE, "last_price", lambda s: None)
    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "last", lambda k: 30533.75 if k == "NQ" else None)
    r = _client().get("/api/v1/NQ/last")
    assert r.status_code == 200 and r.get_json() == {"symbol": "NQ", "price": 30533.75}


def test_last_trade_autonome_priorite_au_tick_accurate(monkeypatch):
    """Quand tickcapture.CAPTURE a une valeur, elle passe AVANT le flux Quote
    (conflaté, moins précis) — jamais l'inverse."""
    from gex import capturebus, rtquote
    from gex.tickcapture import CAPTURE
    monkeypatch.setattr(capturebus, "remote_url", lambda: None)
    monkeypatch.setattr(CAPTURE, "last_price", lambda s: 30500.25 if s == "NQ" else None)
    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "last", lambda k: 99999.0)   # ne doit jamais être lu
    r = _client().get("/api/v1/NQ/last")
    assert r.get_json()["price"] == 30500.25


def test_last_trade_separe_lit_le_miroir_remote_tape(monkeypatch):
    """Mode séparé (GEX_CAPTURE_URL défini) : la valeur vient du RemoteTape
    (flowtape.TAPE, remplacé au démarrage du dashboard — cf. gex/run.py)."""
    from gex import capturebus, flowtape

    class _FauxRemote:
        def last_price(self, s):
            return 30777.5 if s == "NQ" else None

    monkeypatch.setattr(capturebus, "remote_url", lambda: "ws://127.0.0.1:8765")
    monkeypatch.setattr(flowtape, "TAPE", _FauxRemote())
    r = _client().get("/api/v1/NQ/last")
    assert r.get_json()["price"] == 30777.5


def test_last_trade_404_si_indisponible(monkeypatch):
    from gex import capturebus, rtquote
    from gex.tickcapture import CAPTURE
    monkeypatch.setattr(capturebus, "remote_url", lambda: None)
    monkeypatch.setattr(CAPTURE, "last_price", lambda s: None)
    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "last", lambda k: None)
    assert _client().get("/api/v1/NQ/last").status_code == 404


def test_stream_route_refuse_les_symboles_hors_nq_es():
    assert _client().get("/api/v1/SPX/stream").status_code == 404


def test_stream_route_emet_un_evenement_sse_par_changement(monkeypatch):
    """Le flux SSE ne publie qu'au changement de prix, jamais à un rythme fixe :
    trois valeurs successives dont un doublon -> deux publications seulement,
    faites par UN producteur partagé (cf. gex/broadcast.py). Un abonné reçoit
    le dernier prix publié."""
    import time as _t
    from gex import api, broadcast, capturebus
    broadcast._channels.pop(("price", "NQ"), None)
    monkeypatch.setattr(capturebus, "remote_url", lambda: None)
    valeurs = iter([30500.0, 30500.0, 30500.25])
    monkeypatch.setattr(api, "_futures_last_price", lambda s: next(valeurs, 30500.25))

    resp = _client().get("/api/v1/NQ/stream")
    assert resp.mimetype == "text/event-stream"
    gen = resp.response
    assert next(gen) in (b"data: 30500.0\n\n", b"data: 30500.25\n\n")
    _t.sleep(0.5)
    ch = broadcast._channels[("price", "NQ")]
    assert ch._version == 2 and ch._payload == "data: 30500.25\n\n"
    gen.close()


def test_levels_expose_statut_du_flip_et_book():
    _seed("TST9")
    c = _client()
    body = c.get("/api/v1/TST9/levels").get_json()
    assert body["zero_gamma_status"] in ("ok", "no_flip", "no_data")
    assert "zero_gamma_moneyness" in body and body["scale_warning"] is None
    book = c.get("/api/v1/TST9/book").get_json()
    assert book["net_gex_book"] == pytest.approx(book["net_gex_naive"])  # aucun print


def test_levels_transposition_croisee_signalee(monkeypatch):
    from gex import app as app_mod
    _seed("SPX")
    monkeypatch.setattr(app_mod, "_transform_for", lambda s, k: ((lambda v: v * 3.6), 3.6, "ratio"))
    body = _client().get("/api/v1/SPX/levels?scale=NDX").get_json()
    assert body["scale_warning"] and "dérive" in body["scale_warning"]


def test_levels_expose_le_notionnel_de_l_open_interest():
    """Σ OI × multiplicateur × spot : 100 calls et 200 puts au strike 100, spot 100."""
    _seed("TSTN")
    body = _client().get("/api/v1/TSTN/levels?bucket=Tout").get_json()
    mur = body["gex_walls"][0]
    assert mur["notional_calls"] == pytest.approx(100 * 100 * 100.0)
    assert mur["notional_puts"] == pytest.approx(200 * 100 * 100.0)
    assert mur["notional"] == pytest.approx(3_000_000.0)
    assert body["notional_total"] == pytest.approx(3_000_000.0)
    assert body["notional_calls_total"] + body["notional_puts_total"] == body["notional_total"]
    assert "gex_gross" in mur                      # champs ajoutés, rien de retiré


def test_spot_futures_reference_seance_cme(tmp_path, monkeypatch):
    """Futures : ouverture = premier tick de la séance CME (00:00 Paris), plus
    la clôture de la séance précédente (dernier tick, 23:00 Paris). Régression
    du 04/12/2026 : l'« open » était la bougie de 00:00 New York (06:00 Paris)
    et les briefs annonçaient des variations fausses."""
    from datetime import datetime as dt, timezone
    from gex import rtquote, store
    from gex.config import SETTINGS

    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    store._SESSION_REF.clear()
    d = tmp_path / "ticks" / "NQ"
    d.mkdir(parents=True)
    ep = lambda *a: dt(*a, tzinfo=timezone.utc).timestamp()  # noqa: E731
    pd.DataFrame({"ts": [ep(2026, 12, 2, 23, 0), ep(2026, 12, 3, 21, 59), ep(2026, 12, 3, 21, 59)],
                  "price": [27500.0, 27650.0, 27655.75]}).to_parquet(d / "2026-12-03.parquet")
    pd.DataFrame({"ts": [ep(2026, 12, 3, 23, 0), ep(2026, 12, 3, 23, 0), ep(2026, 12, 4, 5, 0)],
                  "price": [27676.5, 27677.0, 27100.0]}).to_parquet(d / "2026-12-04.parquet")
    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "price", lambda sym: 27051.25)
    monkeypatch.setattr(store, "load_prices", lambda sym, day: pd.DataFrame(
        {"open": [27087.25], "close": [27051.25]}))

    class _Now(dt):
        @classmethod
        def now(cls, tz=None):
            return dt(2026, 12, 4, 7, 19, tzinfo=timezone.utc).astimezone(tz)
    from gex import api
    monkeypatch.setattr(api, "datetime", _Now)

    body = _client().get("/api/v1/NQ/spot").get_json()
    assert body["reference"] == "seance_cme" and body["session"] == "2026-12-04"
    assert body["open"] == 27676.5 and body["prev_close"] == 27655.75
    assert body["change"] == pytest.approx(-625.25)
    assert body["change_vs_prev_close"] == pytest.approx(-604.5)
    assert body["change_pct_vs_prev_close"] == pytest.approx(-2.186, abs=1e-3)
    assert body["open_time"].startswith("2026-12-03T18:00")


def test_spot_sans_ticks_garde_le_jour_new_york(monkeypatch, tmp_path):
    from gex import rtquote, store
    from gex.config import SETTINGS

    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    monkeypatch.setattr(rtquote, "credentials_present", lambda: False)
    monkeypatch.setattr(store, "load_prices", lambda sym, day: pd.DataFrame(
        {"open": [80.0], "close": [80.5]}))
    body = _client().get("/api/v1/ZT/spot").get_json()
    assert body["reference"] == "jour_new_york" and "prev_close" not in body


def test_spot_etf_seance_23h_et_cloture_officielle(tmp_path, monkeypatch):
    """QQQ : séance de lundi 20:00 à mardi 20:00, variation depuis la clôture
    officielle de 16:00 de la veille (pas la dernière bougie d'after-hours)."""
    from datetime import datetime as dt
    from gex import api, rtquote, store
    from gex.config import SETTINGS
    from gex.metrics import ET

    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    d = tmp_path / "prices" / "QQQ"
    d.mkdir(parents=True)
    row = lambda t, c: {"timestamp": pd.Timestamp(t), "open": c, "high": c, "low": c,  # noqa: E731
                        "close": c, "source": "dxfeed"}
    pd.DataFrame([row("2026-12-07 15:59", 700.0), row("2026-12-07 19:59", 702.0),
                  row("2026-12-07 20:00", 703.0)]).to_parquet(d / "2026-12-07.parquet")
    pd.DataFrame([row("2026-12-08 03:00", 707.0)]).to_parquet(d / "2026-12-08.parquet")
    monkeypatch.setattr(rtquote, "credentials_present", lambda: False)

    class _Now(dt):
        @classmethod
        def now(cls, tz=None):
            return dt(2026, 12, 8, 3, 5, tzinfo=ET)
    monkeypatch.setattr(api, "datetime", _Now)
    body = _client().get("/api/v1/QQQ/spot").get_json()
    assert body["reference"] == "seance_23h" and body["session"] == "2026-12-08"
    assert body["open"] == 703.0 and body["open_time"].startswith("2026-12-07T20:00")
    assert body["prev_close"] == 700.0 and body["prev_close_time"].startswith("2026-12-07T16:00")
    assert body["spot"] == 707.0 and body["change_pct_vs_prev_close"] == pytest.approx(1.0)


def test_spot_etf_le_week_end_vise_la_seance_de_lundi(tmp_path, monkeypatch):
    from datetime import datetime as dt
    from gex import api, rtquote
    from gex.config import SETTINGS
    from gex.metrics import ET

    monkeypatch.setattr(SETTINGS, "data_dir", tmp_path)
    d = tmp_path / "prices" / "QQQ"
    d.mkdir(parents=True)
    row = lambda t, c: {"timestamp": pd.Timestamp(t), "open": c, "high": c, "low": c,  # noqa: E731
                        "close": c, "source": "dxfeed"}
    pd.DataFrame([row("2026-12-04 15:59", 654.785), row("2026-12-04 18:38", 649.55)]
                 ).to_parquet(d / "2026-12-04.parquet")
    pd.DataFrame([row("2026-12-05 07:51", 647.56)]).to_parquet(d / "2026-12-05.parquet")
    monkeypatch.setattr(rtquote, "credentials_present", lambda: False)

    class _Now(dt):
        @classmethod
        def now(cls, tz=None):
            return dt(2026, 12, 5, 13, 0, tzinfo=ET)
    monkeypatch.setattr(api, "datetime", _Now)
    r = _client().get("/api/v1/QQQ/spot")
    assert r.status_code == 404            # séance de lundi pas encore ouverte, rien à coter
    pd.DataFrame([row("2026-12-05 13:44", 647.56)]).to_parquet(d / "2026-12-05.parquet")
    monkeypatch.setattr(rtquote, "credentials_present", lambda: True)
    monkeypatch.setattr(rtquote.QUOTES, "price", lambda sym: 647.56)
    body = _client().get("/api/v1/QQQ/spot").get_json()
    assert body["session"] == "2026-12-07" and body["prev_close"] == 654.785   # pas le samedi
