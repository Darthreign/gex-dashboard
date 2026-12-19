"""Semaine de roll : options du contrat livré ramenées au contrat affiché."""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from gex import app, contracts, futopt, livechain, roll, rtquote, scheduler, store, tickcapture
from gex.metrics import ET
from gex.rtquote import RealtimeQuotes, Tick

R = 1.0105
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=ET)


@pytest.fixture(autouse=True)
def _neuf():
    contracts._tables.clear()
    contracts._samples.clear()


def _roll(session="2026-12-14"):
    d = datetime.fromisoformat(session).replace(hour=2, tzinfo=ET)
    contracts.note_ratio("NQ", "/NQZ6", "/NQH7", R, d)


def _chain(spot, und="/NQZ6", n=9):
    rows = []
    for k in range(int(spot) // 100 * 100 - 100 * (n // 2), int(spot) // 100 * 100 + 100 * (n // 2 + 1), 100):
        for c in "CP":
            rows.append({"strike": float(k), "type": c, "expiry": date(2026, 12, 16),
                         "streamer_symbol": f"./{und}{c}{k}", "underlying_symbol": und, "settle_am": False})
    return pd.DataFrame(rows)


def _raw(chain, fwd):
    """Cotations de parité exacte autour de `fwd`, IV et OI constants."""
    out = {}
    for r in chain.itertuples():
        intr = max(fwd - r.strike, 0) if r.type == "C" else max(r.strike - fwd, 0)
        px = intr + 60.0
        out[r.streamer_symbol] = {"iv": 0.2, "oi": 100.0, "volume": 10.0,
                                  "bidPrice": px - 0.5, "askPrice": px + 0.5}
    return out


def test_conversion_laisse_gamma_et_dollars_inchanges():
    """La chaîne de décembre vue au prix de mars : mêmes GEX et DEX, strikes
    déplacés dans le rapport des deux prix."""
    ch = _chain(26340.0)
    raw = _raw(ch, 26340.0)
    ref = futopt.enrich_native(ch, raw, 26340.0, 20.0, NOW)
    conv = futopt.to_active_contract(ch, {"/NQZ6": R, "/NQH7": 1.0}, "/NQH7")
    got = futopt.enrich_native(conv, raw, 26340.0 * R, 20.0, NOW)
    assert np.allclose(got["strike"], ref["strike"] * R, atol=0.126)
    assert got["strike_native"].tolist() == ref["strike"].tolist()
    assert (got["strike"] * 4 % 1 == 0).all()
    assert got["gex"].sum() == pytest.approx(ref["gex"].sum(), rel=2e-3, abs=abs(ref["gex"]).max() * 2e-3)
    assert np.allclose(got["gex"].abs(), ref["gex"].abs(), rtol=5e-3)
    assert np.allclose(got["dex"], ref["dex"], rtol=5e-3)
    assert set(got["quote_contract"]) == {"/NQH7"}


def test_hors_roll_aucune_cotation_ni_changement(monkeypatch):
    monkeypatch.setattr(futopt, "_collect", lambda *a, **k: pytest.fail("cotation inutile"))
    ch = _chain(26600.0, "/NQH7")
    t = {"active": "/NQH7", "streamers": {"/NQH7": "/NQH27:XCME"}}
    r = futopt.contract_ratios("NQ", ch, "jeton", t)
    assert r == {"/NQH7": 1.0}
    out = futopt.to_active_contract(ch, r, "/NQH7")
    assert out["strike"].tolist() == ch["strike"].tolist()


def _quotes(monkeypatch, z, h):
    async def fake(symbols, **k):
        return {"/NQZ26:XCME": {"bidPrice": z - .5, "askPrice": z + .5},
                "/NQH27:XCME": {"bidPrice": h - .5, "askPrice": h + .5}}
    monkeypatch.setattr(futopt, "_collect", fake)


TABLE = {"active": "/NQH7", "streamers": {"/NQZ6": "/NQZ26:XCME", "/NQH7": "/NQH27:XCME"}}


def test_rapport_mesure_memorise_et_stable(monkeypatch):
    ch = pd.concat([_chain(26340.0), _chain(26600.0, "/NQH7")], ignore_index=True)
    _quotes(monkeypatch, 26340.0, 26617.0)
    r = futopt.contract_ratios("NQ", ch, "jeton", TABLE)
    assert r["/NQH7"] == 1.0 and r["/NQZ6"] == pytest.approx(26617 / 26340, abs=1e-6)
    _quotes(monkeypatch, 26340.0, 26617.5)           # bruit de cotation : rapport gardé
    assert futopt.contract_ratios("NQ", ch, "jeton", TABLE) == r

    async def panne(*a, **k):
        raise RuntimeError("flux")
    monkeypatch.setattr(futopt, "_collect", panne)   # flux coupé : dernier connu
    assert futopt.contract_ratios("NQ", ch, "jeton", TABLE) == r


def test_rapport_inconnu_options_ecartees(monkeypatch):
    async def vide(*a, **k):
        return {}
    monkeypatch.setattr(futopt, "_collect", vide)
    ch = pd.concat([_chain(26340.0), _chain(26600.0, "/NQH7")], ignore_index=True)
    out = futopt.to_active_contract(ch, futopt.contract_ratios("NQ", ch, "j", TABLE), "/NQH7")
    assert set(out["underlying_symbol"]) == {"/NQH7"}


def test_cotation_aberrante_refusee():
    assert contracts.mid({"bidPrice": 26000.0, "askPrice": 26600.0}) is None
    assert contracts.mid({"bidPrice": 26340.0, "askPrice": float("nan")}) is None
    assert contracts.note_ratio("NQ", "/NQZ6", "/NQH7", 1.4) is None


def test_table_garde_le_dernier_etat_si_le_courtier_refuse(monkeypatch):
    class Rep:
        def raise_for_status(self): pass
        def json(self):
            return {"data": {"items": [
                {"symbol": "/NQZ6", "streamer-symbol": "/NQZ26:XCME"},
                {"symbol": "/NQH7", "streamer-symbol": "/NQH27:XCME", "active-month": True}]}}
    monkeypatch.setattr(contracts.requests, "get", lambda *a, **k: Rep())
    assert contracts.table("NQ", "j") == TABLE
    contracts._tables["NQ"] = (-1e9, TABLE)
    def refus(*a, **k):
        raise RuntimeError("429")
    monkeypatch.setattr(contracts.requests, "get", refus)
    assert contracts.table("NQ", "j") == TABLE


def test_prix_des_seances_d_avant_le_roll():
    _roll()
    assert contracts.factor_since("NQ", "2026-12-11") == pytest.approx(R)
    assert contracts.factor_since("NQ", "2026-12-14") == 1.0
    assert contracts.factor_since("MNQ", "2026-12-11") == pytest.approx(R)
    assert contracts.factor_since("ES", "2026-12-11") == 1.0
    store.save_session_close("NQ", "2026-12-11", 26000.0)
    assert store.last_session_spot("NQ") == pytest.approx(26000.0 * R)
    # bascule du dimanche 17:11 NY, avant la réouverture : séance du lundi
    contracts.note_ratio("ES", "/ESZ6", "/ESH7", 1.009, datetime(2026, 12, 13, 17, 11, tzinfo=ET))
    assert contracts.load()["ES"][0]["session"] == "2026-12-14"


def test_cloture_de_la_veille_au_prix_du_nouveau_contrat():
    _roll()
    for day, px in (("2026-12-11", 26351.0), ("2026-12-14", 26749.25)):
        ts = datetime.fromisoformat(day).replace(hour=10, tzinfo=ET)
        store.append_ticks("NQ", [{"ts": ts.timestamp(), "price": px, "volume": 1}], ts)
    store._SESSION_REF.clear()
    ref = store.session_reference("NQ", NOW)
    store._SESSION_REF.clear()
    assert ref["open"] == 26749.25
    assert ref["prev_close"] == pytest.approx(26351.0 * R)


def test_echeances_lointaines_d_un_autre_contrat_ignorees():
    fast = futopt.to_active_contract(_chain(26600.0, "/NQH7"), {"/NQH7": 1.0}, "/NQH7")
    wide = futopt.to_active_contract(_chain(26340.0), {"/NQZ6": 1.0}, "/NQZ6")
    wide["expiry"] = date(2026, 12, 23)
    assert scheduler.with_far_expiries(fast, (wide, NOW - timedelta(hours=1)), NOW) is fast


def test_le_flux_change_de_contrat_sans_melanger_les_cotations():
    q = RealtimeQuotes()
    q._follow({"NQ": "/NQZ26:XCME", "SPX": "SPX"})
    q.ticks.update({"NQ": Tick(bid=26340.0, ask=26341.0, ts=1.0), "SPX": Tick(last=7080.0, ts=1.0)})
    q._follow({"NQ": "/NQH27:XCME", "SPX": "SPX"})
    assert q.price("NQ") is None and q.price("SPX") == 7080.0
    assert q.stream_of("NQ") == "/NQH27:XCME"


def test_la_connexion_se_ferme_quand_le_contrat_change(monkeypatch):
    import asyncio
    monkeypatch.setattr(rtquote, "ROLL_CHECK_S", 0.0)
    q = RealtimeQuotes()
    reponses = [{"NQ": "/NQZ26:XCME"}, RuntimeError("429"), {}, {"NQ": "/NQH27:XCME"}]

    def resolve(_):
        r = reponses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r
    monkeypatch.setattr(q, "_quote_token", lambda: ("", "", ""))
    monkeypatch.setattr(q, "_resolve_symbols", resolve)

    class Ws:
        ferme = False
        async def close(self):
            self.ferme = True
    ws = Ws()
    asyncio.run(asyncio.wait_for(q._watch_roll(ws, {"NQ": "/NQZ26:XCME"}), 5))
    assert ws.ferme and not reponses


def test_contrat_relu_apres_expiration_du_cache(monkeypatch):
    monkeypatch.setattr(rtquote, "_FUTURE_STREAM_CACHE", {"NQ": "/NQZ26:XCME", "ES": "/ESZ26:XCME"})
    monkeypatch.setattr(rtquote, "_FUTURE_STREAM_AT", {"NQ": -1e9, "ES": time.monotonic()})

    class Rep:
        def raise_for_status(self): pass
        def json(self):
            return {"data": {"items": [{"streamer-symbol": "/NQH27:XCME", "active-month": True}]}}

    def get(url, params, **k):
        if params["product-code"] == "NQ":
            return Rep()
        raise RuntimeError("429")
    monkeypatch.setattr(rtquote.requests, "get", get)
    out = rtquote.resolve_symbols("j")
    assert out["NQ"] == "/NQH27:XCME" and out["ES"] == "/ESZ26:XCME"


def test_vue_live_refusee_entre_deux_contrats(monkeypatch):
    df = futopt.to_active_contract(_chain(26340.0), {"/NQZ6": 1.0}, "/NQZ6")
    monkeypatch.setattr(rtquote.QUOTES, "_by_stream", {"/NQH27:XCME": "NQ"})
    assert not livechain._same_contract("NQ", df)
    monkeypatch.setattr(rtquote.QUOTES, "_by_stream", {"/NQZ26:XCME": "NQ"})
    assert livechain._same_contract("NQ", df)
    # chaîne collectée avant la conversion (pas de `quote_contract`) : même règle
    monkeypatch.setattr(rtquote.QUOTES, "_by_stream", {"/NQH27:XCME": "NQ"})
    assert not livechain._same_contract("NQ", _chain(26340.0))
    assert livechain._same_contract("SPX", _chain(7080.0, "SPXW"))
    assert livechain._same_contract("SPX", pd.DataFrame({"strike": [1.0]}))


# -- contrat sortant ----------------------------------------------------------

def _items(*rows):
    class Rep:
        def raise_for_status(self): pass
        def json(self):
            return {"data": {"items": list(rows)}}
    return lambda *a, **k: Rep()


def test_contrat_sortant_jusqu_a_son_echeance(monkeypatch):
    d = lambda n: (date.today() + timedelta(days=n)).isoformat()      # noqa: E731
    it = lambda s, n, **k: {"symbol": s, "streamer-symbol": s + ":X", "expiration-date": d(n), **k}  # noqa: E731
    actif = it("/NQH7", 95, **{"active-month": True})
    monkeypatch.setattr(roll.requests, "get", _items(it("/NQZ6", 4), actif, it("/NQM7", 180)))
    assert roll.resolve_outgoing("NQ", "j") == ("/NQZ6:X", "/NQZ6")
    monkeypatch.setattr(roll.requests, "get", _items(it("/NQZ6", -1), actif))
    assert roll.resolve_outgoing("NQ", "j") is None


def test_ticks_du_contrat_sortant_dans_leur_dossier(monkeypatch, tmp_path):
    ts = NOW.timestamp()
    row = lambda px, v: {"ts": ts, "price": px, "volume": v}          # noqa: E731
    monkeypatch.setattr(scheduler.CAPTURE, "drain", lambda: {
        "NQ": {"/NQH7": [row(26617.0, 1)], "/NQZ6": [row(26340.0, 50)]}})
    monkeypatch.setattr(scheduler.CAPTURE, "contract_order", lambda s: ["/NQH7", "/NQM7"])
    monkeypatch.setattr(scheduler.CAPTURE, "outgoing", lambda s: "/NQZ6")
    roll.record_volumes("NQ", "2026-12-11", {"/NQZ6": 900, "/NQH7": 100})
    scheduler.flush_ticks()
    assert store.load_ticks("NQ", "2026-12-14")["price"].tolist() == [26617.0]
    part = pd.read_parquet(tmp_path / "ticks_sortant" / "NQ" / "2026-12-14.parquet")
    assert part["price"].tolist() == [26340.0] and part["contract"].tolist() == ["/NQZ6"]
    assert roll.load_state()["NQ"]["2026-12-14"] == {"/NQH7": 1, "/NQZ6": 50}


def test_minute_sans_echange_du_dominant(monkeypatch):
    ts = NOW.timestamp()
    monkeypatch.setattr(scheduler.CAPTURE, "drain", lambda: {
        "NQ": {"/NQM7": [{"ts": ts, "price": 26900.0, "volume": 1}]}})
    monkeypatch.setattr(scheduler.CAPTURE, "contract_order", lambda s: ["/NQH7", "/NQM7"])
    monkeypatch.setattr(scheduler.CAPTURE, "outgoing", lambda s: None)
    roll.record_volumes("NQ", "2026-12-11", {"/NQM7": 1, "/NQH7": 100})
    scheduler.flush_ticks()
    assert store.load_ticks("NQ", "2026-12-14").empty


def test_univers_de_capture_avec_contrat_sortant(monkeypatch):
    monkeypatch.setattr(roll, "resolve_pair",
                        lambda c, a: [(f"/{c}H27:X", f"/{c}H7"), (f"/{c}M27:X", f"/{c}M7")])
    monkeypatch.setattr(roll, "resolve_outgoing", lambda c, a: (f"/{c}Z26:X", f"/{c}Z6"))
    cap = tickcapture.TickCapture(("NQ", "CL"))
    u = cap._build_universe("j")
    assert u["/NQZ26:X"] == ("NQ", "/NQZ6") and "/CLZ26:X" not in u
    assert cap.contract_order("NQ") == ["/NQH7", "/NQM7"] and cap.outgoing("NQ") == "/NQZ6"
    # un échange du contrat sortant ne touche jamais le prix affiché
    cap.record(u, {"eventSymbol": "/NQH27:X", "price": 26617.0, "size": 1, "aggressorSide": "BUY",
                   "time": NOW.timestamp() * 1000}, NOW.timestamp())
    cap.record(u, {"eventSymbol": "/NQZ26:X", "price": 26340.0, "size": 1, "aggressorSide": "BUY",
                   "time": NOW.timestamp() * 1000}, NOW.timestamp())
    assert cap.last_price("NQ") == 26617.0


# -- basis des indices marché fermé ---------------------------------------------

def test_basis_releve_en_seance_et_ramene_au_nouveau_contrat(monkeypatch):
    q = scheduler.QUOTES
    monkeypatch.setattr(q, "_by_stream", {"/NQZ26:XCME": "NQ", "/ESZ26:XCME": "ES"})
    ven = datetime(2026, 12, 11, 15, 50, tzinfo=ET)
    ts = ven.timestamp()
    monkeypatch.setattr(q, "ticks", {"NDX": Tick(last=26312.0, ts=ts), "NQ": Tick(last=26320.0, ts=ts)})
    scheduler.record_index_basis(ven)
    assert contracts.index_basis("NDX", "/NQZ6", NOW)[0] == 8.0
    assert contracts.index_basis("SPX", "/ESZ6", NOW) is None
    # après le roll : sans rapport connu on s'abstient, avec, l'écart suit mars
    assert contracts.index_basis("NDX", "/NQH7", NOW) is None
    _roll()
    assert contracts.index_basis("NDX", "/NQH7", NOW)[0] == pytest.approx(26320.0 * R - 26312.0)
    assert contracts.index_basis("NDX", "/NQZ6", ven + timedelta(days=6)) is None
    # l'indice est figé après 16:00 : rien ne doit être relevé
    soir = ven.replace(hour=16, minute=5)
    q.ticks["NQ"] = Tick(last=26500.0, ts=soir.timestamp())
    q.ticks["NDX"].ts = soir.timestamp()
    scheduler.record_index_basis(soir)
    assert contracts.index_basis("NDX", "/NQZ6", NOW)[0] == 8.0


def test_conversion_indice_marche_ferme(monkeypatch):
    monkeypatch.setattr(app, "market_is_open", lambda: False)
    monkeypatch.setattr(app.QUOTES, "_by_stream", {"/NQH27:XCME": "NQ"})
    contracts.note_index_basis("NDX", "NQ", 26312.0, 26590.0, "/NQH7")
    st = scheduler.STATE.get("NDX")
    monkeypatch.setattr(st, "summary", type("S", (), {"spot": 26517.0, "basis": 91.8})())
    xf, _, mode = app._transform_for("NDX", "NQ")
    assert mode == "basis" and xf(26300.0) == pytest.approx(26578.0)


def test_symbole_court():
    assert contracts.short_symbol("/NQH27:XCME") == "/NQH7"
    assert contracts.short_symbol(None) is None


def test_contrat_echu_ne_fait_pas_attendre_ni_deriver(monkeypatch):
    """Vendredi d'échéance : options de décembre échues ignorées, et un contrat
    muet n'allonge pas la collecte."""
    import asyncio

    async def muet(*a, **k):
        await asyncio.sleep(30)
    monkeypatch.setattr(futopt, "_collect", muet)
    monkeypatch.setattr(futopt, "RATIO_WAIT_S", 0.05)
    _roll()
    ch = pd.concat([_chain(26340.0), _chain(26600.0, "/NQH7")], ignore_index=True)
    t0 = time.monotonic()
    assert futopt.contract_ratios("NQ", ch, "j", TABLE)["/NQZ6"] == pytest.approx(R)
    assert time.monotonic() - t0 < 5

    appels = []
    async def note(symbols, **k):
        appels.append(symbols)
        return {}
    monkeypatch.setattr(futopt, "_collect", note)
    monkeypatch.setattr(futopt, "quote_token", lambda: ("", "", "j"))
    monkeypatch.setattr(futopt, "_reference_spot", lambda *a: 26600.0)
    monkeypatch.setattr(futopt, "get_multiplier", lambda *a: 20.0)
    monkeypatch.setattr(contracts, "table", lambda *a: TABLE)
    today = datetime.now(ET).date()
    ch["expiry"] = [today - timedelta(days=1) if u == "/NQZ6" else today + timedelta(days=3)
                    for u in ch["underlying_symbol"]]
    monkeypatch.setattr(futopt, "fetch_chain_instruments", lambda *a: ch)
    df = futopt.build_native_chain("NQ")
    assert set(df["underlying_symbol"]) == {"/NQH7"}
    assert not any("/NQZ26:XCME" in a for a in appels)


def test_champs_contrat_et_rapports_du_flux(monkeypatch):
    """Format convenu avec Squirrel X le 14/12/2026 : prix × rapport."""
    assert contracts.feed_fields("NQ", None) == {}
    assert contracts.feed_fields("NQ", "/NQH7", date(2026, 12, 14)) == {"contract": "NQH7"}
    _roll()
    f = contracts.feed_fields("NQ", "/NQH7", date(2026, 12, 18))
    assert f == {"contract": "NQH7", "ratios": {"NQH7": 1, "NQZ6": round(1 / R, 6)}}
    assert contracts.feed_fields("NQ", "/NQZ6", date(2026, 12, 14))["ratios"] == {"NQZ6": 1, "NQH7": R}
    # échu : plus proposé
    assert contracts.feed_fields("NQ", "/NQH7", date(2026, 12, 19)) == {"contract": "NQH7"}


def test_contrat_de_la_chaine_affichee(monkeypatch):
    st = type("S", (), {})()
    monkeypatch.setattr(app, "chain_state", lambda s: st)
    st.enriched = _chain(26340.0)
    assert app._chain_contract("NQ") == "/NQZ6"
    st.enriched = futopt.to_active_contract(_chain(26340.0), {"/NQZ6": R}, "/NQH7")
    assert app._chain_contract("NQ") == "/NQH7"
    assert app._chain_contract("SPX") is None


def test_cloture_de_reference_dans_le_contrat_de_la_chaine(monkeypatch):
    _roll()
    monkeypatch.setattr(store, "previous_close_spot", lambda s: 26000.0 * R)
    monkeypatch.setattr(app, "_chain_contract", lambda s: "/NQZ6")
    assert app.ref_spot("NQ", 1.0) == pytest.approx(26000.0)
    monkeypatch.setattr(app, "_chain_contract", lambda s: "/NQH7")
    assert app.ref_spot("NQ", 1.0) == pytest.approx(26000.0 * R)
