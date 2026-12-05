

def test_cloture_de_reference_lue_aussi_sur_la_chaine_native(tmp_path, monkeypatch):
    """CBOE figé au 19/11/2026 : la clôture de référence de QQQ doit venir de
    QQQ_RT, sinon les murs sont évalués à un prix périmé."""
    import pandas as pd
    from gex import store
    rows = [{"timestamp": pd.Timestamp("2026-11-19 16:00"), "symbol": "QQQ", "spot": 646.7},
            {"timestamp": pd.Timestamp("2026-12-02 15:59"), "symbol": "QQQ_RT", "spot": 670.8},
            {"timestamp": pd.Timestamp("2026-12-02 23:58"), "symbol": "QQQ_RT", "spot": 659.35},
            {"timestamp": pd.Timestamp("2026-12-03 12:00"), "symbol": "QQQ_RT", "spot": 674.3}]
    monkeypatch.setattr(store, "load_history",
                        lambda s=None: pd.DataFrame([r for r in rows if r["symbol"] == s]))
    monkeypatch.setattr(store, "session_close", lambda s: None)
    assert store.previous_close_spot("QQQ", "2026-12-03") == 670.8
    assert store.last_session_spot("QQQ") == 674.3
    assert store.previous_close_spot("NQ", "2026-12-03") is None   # pas de clé native
