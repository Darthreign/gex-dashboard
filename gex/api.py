"""API JSON minimale, en lecture seule, greffée sur le serveur Flask que Dash
utilise déjà (`app.server`) — pour qu'un outil externe (indicateur de
charting, script) tournant SUR LA MÊME MACHINE puisse lire l'état courant
sans passer par l'interface.

⚠️ Portée de la licence — à ne pas confondre avec `gex.export` (qui, lui,
prépare un export destiné à être PARTAGÉ avec d'autres personnes, et filtre
donc sur `source == "cboe"` uniquement). Ici, c'est différent : ce flux sert
TOUTES les données disponibles, y compris celles issues d'un compte courtier
(dxFeed) — parce que la licence « usage personnel, non redistribuable »
autorise le titulaire du compte à utiliser SES PROPRES données dans SES
PROPRES outils (un indicateur de charting local, par exemple). Ce qu'elle
interdit, c'est de les REDISTRIBUER À DES TIERS — quelqu'un d'autre, sans son
propre compte, qui consommerait ce flux à distance. D'où la limite réelle à
respecter : ce serveur ne doit pas être exposé au-delà de la machine locale
(pas de port forwarding, pas d'écoute sur 0.0.0.0 ouverte à l'extérieur).
"""
from __future__ import annotations

import time
from datetime import datetime
from datetime import time as dt_time

import pandas as pd
from flask import Flask, jsonify, request

from . import broadcast, metrics
from .metrics import ET, EXPIRY_BUCKETS
from .scheduler import STATE
from .ticksapi import register_ticks_api


def _futures_last_price(symbol: str) -> float | None:
    """Dernier prix RÉELLEMENT échangé pour NQ/ES, tick-accurate.

    Mode séparé (GEX_CAPTURE_URL défini) : `flowtape.TAPE` a été remplacé par un
    `RemoteTape` au démarrage du dashboard (cf. gex/run.py) — c'est lui qui reçoit
    le prix relayé depuis `tickcapture.TickCapture` du process capture. Mode
    autonome : `tickcapture.CAPTURE` tourne dans CE process, on le lit directement.
    Repli sur le flux Quote conflaté (`rtquote.QUOTES.last`) si rien n'est encore
    arrivé par cette voie (ex. juste après un démarrage) ou pour un symbole hors
    NQ/ES qu'un appelant interrogerait quand même."""
    from . import flowtape
    from .capturebus import remote_url
    from .rtquote import QUOTES, credentials_present

    px = None
    # en mode séparé, TAPE est un RemoteTape (cf. gex/run.py) ; sinon, ou
    # tant qu'il n'est pas installé, la capture locale fait foi
    remote_last = getattr(flowtape.TAPE, "last_price", None)
    if remote_url() and remote_last is not None:
        px = remote_last(symbol)
    else:
        from .tickcapture import CAPTURE
        px = CAPTURE.last_price(symbol)
    if px is None and credentials_present():
        px = QUOTES.last(symbol)
    return px


def price_channel(symbol: str) -> broadcast.Channel:
    """Canal du flux /stream (dernier prix NQ/ES), partagé par les serveurs
    WSGI et asynchrone (cf. gex/asgi.py)."""
    from . import scalp
    # UN producteur par symbole (canal partagé, cf. gex/broadcast.py) : le
    # prix est lu ~10 fois/s une seule fois, quel que soit le nombre
    # d'onglets, et poussé à chaque changement. Le keepalive (15 s) garde
    # la détection rapide des connexions mortes.
    def factory():
        last = {"v": None}

        def produce():
            px = _futures_last_price(symbol)
            if px is None:
                return None
            rounded = scalp.round_to_tick(symbol, float(px))
            if rounded == last["v"]:
                return None
            last["v"] = rounded
            return f"data: {rounded}\n\n"
        return produce

    return broadcast.channel(("price", symbol), factory, 0.1)


def _summary_dict(symbol: str, s) -> dict:
    return {
        "symbol": symbol,
        "source": s.source,
        "timestamp": s.timestamp.isoformat(),
        "spot": s.spot,
        "net_gex": s.net_gex,
        "net_gex_0dte": s.net_gex_0dte,
        "zero_gamma": s.zero_gamma,
        "net_dex": s.net_dex,
        "pc_oi": s.pc_oi,
        "pc_volume": s.pc_volume,
        "basis": s.basis,
    }


# Seuil (points) au-delà duquel un retournement compte comme un « vrai »
# retracement, par instrument. Sert au comptage n_reversals — première version
# volontairement simple, recalculable plus tard depuis les bougies brutes.
_REV_THRESHOLD = {"NQ": 30.0, "ES": 8.0, "SPX": 10.0, "NDX": 40.0,
                  "SPY": 1.0, "QQQ": 1.2}


def _count_reversals(closes, threshold: float) -> int:
    """Compte les retournements de la série de clôtures dépassant `threshold`.

    Zigzag : on suit le plus haut et le plus bas depuis le dernier pivot ; un
    reflux de `threshold` depuis l'extrême marque un pivot. Le tout PREMIER
    mouvement (celui qui établit la tendance de départ) ne compte pas comme un
    retournement — seuls les changements de sens suivants comptent. Mesure
    objective de « combien de fois le marché s'est retourné », indépendante de
    la perception du trader.
    """
    if not closes:
        return 0
    n, direction = 0, 0            # direction : 0 inconnue, +1 haussier, -1 baissier
    hi = lo = closes[0]
    for c in closes:
        hi, lo = max(hi, c), min(lo, c)
        if direction >= 0 and hi - c >= threshold:        # reflux depuis le haut
            if direction == 1:                            # on tendait à la hausse -> vrai retournement
                n += 1
            direction, hi, lo = -1, c, c
        elif direction <= 0 and c - lo >= threshold:      # rebond depuis le bas
            if direction == -1:
                n += 1
            direction, hi, lo = 1, c, c
    return n


def _session_context(symbol: str, day: str, rev_threshold: float | None = None) -> dict:
    """Vérité de marché OBJECTIVE d'une séance, calculée depuis les bougies
    1 min stockées (`store.load_prices`). Sert au journal de recherche : ce qui
    s'est réellement passé, à confronter au ressenti du sondage.

    Fonctionne en intraday (bougies partielles du jour) comme en fin de séance.
    Renvoie `available: False` si aucune bougie n'existe pour ce symbole/jour.
    """
    from datetime import date as _date, timedelta

    from . import store

    equity = store.is_equity(symbol)
    bars = store.load_session_prices(symbol, day)
    d = _date.fromisoformat(day)
    out = {"symbol": symbol, "date": day, "weekday": d.weekday(), "available": False}
    if bars is None or bars.empty:
        return out
    bars = bars.sort_values("timestamp")
    o = float(bars["open"].iloc[0])
    hi = float(bars["high"].max())
    lo = float(bars["low"].min())
    last = float(bars["close"].iloc[-1])

    # clôture de la veille + ATR (moyenne des ranges quotidiens sur ~14 jours)
    prev_close, ranges = None, []
    probe = d
    for _ in range(20):
        probe -= timedelta(days=1)
        if equity and probe.weekday() >= 5:
            continue                      # cotes figées du week-end : pas une séance
        prior = store.load_session_prices(symbol, probe.isoformat())
        if prior is None or prior.empty:
            continue
        if prev_close is None:
            # actions / ETF : clôture officielle de 16:00, pas la fin de l'after-hours
            reg = store.regular_close(prior) if equity else None
            if equity and reg is None:
                continue
            if reg:
                prev_close = reg[0]
            else:
                end = prior.sort_values("timestamp").iloc[-1]
                # roll entre les deux séances : clôture ramenée au contrat affiché
                prev_close = float(end["close"]) * store._roll_factor(symbol, end["timestamp"])
        ranges.append(float(prior["high"].max() - prior["low"].min()))
        if len(ranges) >= 14:
            break
    prev_atr = round(sum(ranges) / len(ranges), 2) if ranges else None

    rng = hi - lo
    thr = rev_threshold or _REV_THRESHOLD.get(symbol, 30.0)
    out.update({
        "available": True,
        "open": o, "high": hi, "low": lo, "close": last, "price": last,
        "prev_close": prev_close,
        "gap": round(o - prev_close, 2) if prev_close is not None else None,
        "prev_atr": prev_atr,
        "range": round(rng, 2),
        "max_up": round(hi - o, 2),
        "max_down": round(o - lo, 2),
        "close_location": round((last - lo) / rng, 3) if rng else None,
        "n_reversals": _count_reversals(bars["close"].tolist(), thr),
        "rev_threshold": thr,
    })
    return out


def _close_context(symbol: str, day: str) -> dict:
    """Pinning de clôture d'une séance : le prix s'est-il collé sur un strike /
    un mur GEX à 16h ET ? Calcul DÉRIVÉ à la demande depuis le brut (snapshot de
    chaîne ~16h + bougies), rien n'est stocké. `available: False` si les sources
    manquent (chaîne ou bougies)."""
    from . import pinning, store

    out = {"symbol": symbol, "date": day, "available": False}

    # Chaîne la plus proche de 16h ET : natif (_RT) prioritaire, sinon CBOE.
    chain = None
    for key in (f"{symbol}_RT", symbol):
        chain = store.load_snapshot_near(key, day)
        if chain is not None and not chain.empty:
            break
    if chain is None or chain.empty or "strike" not in chain or "gex" not in chain:
        out["reason"] = "pas de snapshot de chaîne pour cette séance"
        return out

    bars = store.load_prices(symbol, day)
    if bars is None or bars.empty:
        out["reason"] = "pas de bougies (prix de clôture indisponible)"
        return out
    bars = bars.sort_values("timestamp")
    target = pd.Timestamp(f"{day} 16:00:00")
    ts = pd.to_datetime(bars["timestamp"])
    close_price = float(bars["close"].iloc[(ts - target).abs().values.argmin()])

    # Fenêtre pré-clôture 15h50-16h00 ET (franchissements de strike).
    window = bars[(ts.dt.time >= dt_time(15, 50)) & (ts.dt.time <= dt_time(16, 0))]
    window_closes = [float(c) for c in window["close"].tolist()] or None

    out.update({"available": True})
    out.update(pinning.pin_metrics(chain, close_price, window_closes))
    return out


def _tick_context(symbol: str, day: str, entry: float | None = None,
                  stop: float | None = None, direction: int = 1) -> dict:
    """Fenêtre de clôture à la résolution du TICK (brut capturé 15h45-16h05 ET).

    Métriques d'excursion avant/après la clôture, et — si `entry`/`stop` sont
    fournis — le rejeu « un stop aurait-il sauté ? ». `available: False` si aucun
    tick n'a été capturé ce jour-là (capture = compte courtier requis)."""
    from . import store, tickstats

    ticks = store.load_ticks(symbol, day)
    out = {"symbol": symbol, "date": day}
    if ticks is None or ticks.empty:
        out.update({"available": False, "reason": "pas de ticks capturés cette séance"})
        return out
    split = datetime.combine(datetime.fromisoformat(day).date(),
                             dt_time(16, 0), ET).timestamp()
    out.update(tickstats.window_metrics(ticks, split))
    if entry is not None and stop is not None:
        out["stop_check"] = tickstats.stop_swept(ticks, entry, stop, direction, after_ts=split)
    return out


def _preferred(symbol: str) -> str:
    """Clé de STATE à lire : la chaîne native _RT si un compte est configuré et
    qu'elle a un état, sinon le symbole de base — même règle que l'interface
    (app.chain_state) pour que l'API montre ce que le dashboard montre."""
    from .rtquote import credentials_present
    if symbol in ("SPX", "NDX", "SPY", "QQQ") and credentials_present():
        rt = STATE.get(f"{symbol}_RT")
        with STATE.lock:
            if rt.summary is not None:
                return f"{symbol}_RT"
    return symbol


def _current_summary(symbol: str):
    """(summary, enriched) pour ce symbole, quelle que soit la source — cf.
    docstring du module sur la portée réelle de la licence."""
    st = STATE.get(_preferred(symbol))
    with STATE.lock:
        s, df = st.summary, st.enriched
    if s is None:
        return None, None
    return s, df


def register_api(app) -> None:
    """`app` : l'instance Dash (on grimpe à `.server`) ou directement une
    instance Flask — pratique pour les tests, qui n'ont pas besoin de monter
    tout le dashboard."""
    server: Flask = app.server if hasattr(app, "server") else app
    register_ticks_api(server)

    @server.after_request
    def _cors(resp):
        # CORS large parce que le risque visé est différent de celui d'un
        # site web classique : ce serveur n'écoute qu'en local (cf. docstring
        # du module) — le vrai garde-fou est là, pas dans l'en-tête CORS.
        resp.headers["Access-Control-Allow-Origin"] = "*"
        return resp

    @server.route("/api/v1/symbols")
    def _symbols():
        out = []
        with STATE.lock:
            items = list(STATE.per_symbol.items())
        for symbol, st in items:
            if st.summary is not None:
                out.append(symbol)
        return jsonify(sorted(out))

    @server.route("/api/v1/<symbol>/summary")
    def _summary(symbol):
        symbol = symbol.upper()
        s, _ = _current_summary(symbol)
        if s is None:
            return jsonify({"error": "indisponible (pas encore de premier pull)"}), 404
        return jsonify(_summary_dict(symbol, s))

    @server.route("/api/v1/<symbol>/levels")
    def _levels(symbol):
        symbol = symbol.upper()
        s, df = _current_summary(symbol)
        if s is None or df is None:
            return jsonify({"error": "indisponible (pas encore de premier pull)"}), 404
        # Source UNIQUE des niveaux (cf. metrics.compute_levels) : mêmes murs que
        # le dashboard. structural_spot = clôture veille (magnitude), live_spot =
        # spot courant en séance (côté). `?bucket=` fixe le périmètre d'échéances.
        from .app import ref_spot as _ref_spot, side_spot as _side_spot
        bucket = request.args.get("bucket", "0DTE")
        if bucket not in EXPIRY_BUCKETS:
            bucket = "0DTE"
        structural = _ref_spot(symbol, s.spot)
        live = _side_spot(symbol, s.spot)
        res = metrics.compute_levels(df, structural, live, bucket=bucket)
        levels, keys = res["levels"], res["keys"]
        # Notionnel de l'open interest RÉEL du périmètre : pour "Pondéré", les
        # poids d'échéance servent aux expositions, pas à mesurer une taille.
        perimetre = df if bucket == "Pondéré" else metrics.select_bucket(
            df, bucket, datetime.now(ET).date())
        notio = metrics.notional_by_strike(perimetre, s.spot)

        def _notional(strike) -> dict:
            row = notio.loc[strike] if strike in notio.index else None
            return {c: float(row[c]) if row is not None else 0.0 for c in notio.columns}
        hvl = metrics.zero_gamma(df, s.spot, weight_col="volume")
        zg_info = metrics.zero_gamma_info(df, s.spot)

        # Transposition d'échelle optionnelle : ?scale=NQ exprime les niveaux
        # NDX en prix NQ (cf. app._transform_for / le sélecteur d'unité). Utile
        # quand on trade le future mais que les niveaux viennent de l'indice.
        scale = request.args.get("scale")
        xf = (lambda v: v)
        scale_warning = None
        if scale and scale.upper() != symbol:
            from . import scales
            from .app import _transform_for
            xf, ratio, mode = _transform_for(symbol, scale.upper())
            target = scales.scale_by_key(scale.upper())
            # même mise en garde que le dashboard (app._scale_note) : un
            # ratio SP <-> ND dérive, ces niveaux ne sont qu'un repère instantané
            if mode == "ratio" and target is not None and target.cross_family(symbol):
                scale_warning = (f"transposition croisée {symbol} -> {target.label} "
                                 f"(ratio ×{ratio:.4f}) : repère instantané, "
                                 "le ratio dérive dans le temps")

        def _t(v):
            return float(xf(v)) if isinstance(v, (int, float)) else v

        return jsonify({
            "symbol": symbol,
            "scale": (scale.upper() if scale else symbol),
            "scale_warning": scale_warning,
            "spot": _t(s.spot),
            "zero_gamma": _t(s.zero_gamma),
            # "ok" | "no_flip" (régime franc jusqu'à ±25 %) | "no_data"
            "zero_gamma_status": zg_info["status"],
            # $ de GEX net par point d'indice au flip (non transposé)
            "zero_gamma_slope": zg_info["slope"],
            # même flip si le smile suit le spot (sticky moneyness) : l'écart
            # avec zero_gamma borne l'incertitude due à la dynamique de vol
            "zero_gamma_moneyness": _t(metrics.zero_gamma_info(
                df, s.spot, sticky="moneyness")["level"]),
            "hvl": _t(hvl),
            "key_levels": {k: _t(v) for k, v in keys.items()},
            # Notionnel de l'open interest du périmètre `bucket`, en $ (non
            # transposé) : Σ OI × multiplicateur × spot. Une taille, sans signe.
            "notional_total": float(notio["notional"].sum()),
            "notional_calls_total": float(notio["notional_calls"].sum()),
            "notional_puts_total": float(notio["notional_puts"].sum()),
            # GEX1-5 : classés par |GEX net| (`gex`, inchangé) ; décomposition en
            # $ par 1 % (non transposée) : calls (≥ 0), puts (≤ 0), brut
            "gex_walls": [
                {"strike": _t(float(r.strike)), "gex": float(r.gex), "expiry": str(r.expiry),
                 "gex_calls": float(r.gex_calls), "gex_puts": float(r.gex_puts),
                 "gex_gross": float(r.gex_gross), **_notional(r.strike)}
                for r in levels.itertuples()
            ],
        })

    @server.route("/api/v1/<symbol>/book")
    def _book(symbol):
        """GEX/DEX sur book dealer estimé (OI + flux signé du jour, cf.
        gex/positioning.py), à côté des valeurs naïves, avec la lecture de
        régime correspondante : une seule hypothèse pour GEX et DEX."""
        from . import positioning
        symbol = symbol.upper()
        s, df = _current_summary(symbol)
        if s is None or df is None:
            return jsonify({"error": "indisponible (pas encore de premier pull)"}), 404
        flow = positioning.daily_taker_flow(symbol, datetime.now(ET).date())
        b = positioning.book_summary(df, flow, s.spot)
        r = metrics.regime_read(b["net_gex_book"], b["net_dex_book"])
        return jsonify({"symbol": symbol, "spot": s.spot, **b,
                        "regime_book": {k: r[k] for k in ("gex_frein", "dex_sign", "severity")}})

    @server.route("/api/v1/<symbol>/regime")
    def _regime(symbol):
        symbol = symbol.upper()
        s, _ = _current_summary(symbol)
        if s is None:
            return jsonify({"error": "indisponible (pas encore de premier pull)"}), 404
        r = metrics.regime_read(s.net_gex, s.net_dex)
        return jsonify({
            "symbol": symbol,
            "gex_frein": r["gex_frein"],
            "dex_sign": r["dex_sign"],
            "severity": r["severity"],
            "disclaimer": "Lecture mécanique de la couverture dealers, pas un signal d'entrée.",
        })

    @server.route("/api/v1/<symbol>/strikes")
    def _strikes(symbol):
        symbol = symbol.upper()
        bucket = request.args.get("bucket", "Tout")
        s, df = _current_summary(symbol)
        if s is None or df is None:
            return jsonify({"error": "indisponible (pas encore de premier pull)"}), 404
        if bucket in EXPIRY_BUCKETS:
            today = datetime.now(ET).date()
            df = metrics.select_bucket(df, bucket, today)
        cols = ["strike", "type", "expiry", "open_interest", "gex", "dex"]
        rows = df[cols].copy()
        rows["expiry"] = rows["expiry"].astype(str)
        return jsonify({
            "symbol": symbol, "spot": s.spot, "bucket": bucket,
            "rows": rows.to_dict(orient="records"),
        })

    @server.route("/api/v1/<symbol>/session_context")
    def _session(symbol):
        """Vérité de marché objective d'une séance (OHLC, gap, ATR veille,
        excursions, retournements) — pour le journal de recherche.

        `?date=YYYY-MM-DD` (défaut : jour ET courant). `?rev=` force le seuil de
        retournement. En intraday, renvoie l'état courant (bougies partielles).
        """
        symbol = symbol.upper()
        day = request.args.get("date") or datetime.now(ET).date().isoformat()
        rev = request.args.get("rev", type=float)
        return jsonify(_session_context(symbol, day, rev))

    @server.route("/api/v1/<symbol>/close_context")
    def _close(symbol):
        """Pinning de clôture (16h ET) : distance au strike/mur GEX, pin_ratio,
        franchissements pré-clôture — calcul à la demande, pour le backtest du
        comportement de clôture. `?date=YYYY-MM-DD` (défaut : jour ET courant)."""
        symbol = symbol.upper()
        day = request.args.get("date") or datetime.now(ET).date().isoformat()
        return jsonify(_close_context(symbol, day))

    @server.route("/api/v1/<symbol>/tick_context")
    def _tick(symbol):
        """Fenêtre de clôture au tick. `?date=` ; `?entry=&stop=&dir=long|short`
        pour rejouer « un stop aurait-il sauté ? »."""
        symbol = symbol.upper()
        day = request.args.get("date") or datetime.now(ET).date().isoformat()
        entry = request.args.get("entry", type=float)
        stop = request.args.get("stop", type=float)
        direction = -1 if request.args.get("dir", "long").lower().startswith("s") else 1
        return jsonify(_tick_context(symbol, day, entry, stop, direction))

    @server.route("/api/v1/vix")
    def _vix():
        """VIX courant + seuil du digest (pour une interrogation directe)."""
        from . import digest as digest_mod
        v = digest_mod._current_vix()
        if v is None:
            return jsonify({"available": False})
        return jsonify({"available": True, "vix": round(float(v), 2),
                        "seuil": digest_mod.VIX_SEUIL,
                        "above": bool(v > digest_mod.VIX_SEUIL),
                        "grade": digest_mod.vix_grade(float(v))})

    @server.route("/api/v1/vxn")
    def _vxn():
        """VXN : recalculé en séance (méthode CBOE sur la chaîne NDX, non
        officiel) ou, à défaut, dernière clôture officielle CBOE. `source`
        dit lequel est affiché ; les deux sont détaillés."""
        from . import vxn as vxn_mod
        out = dict(vxn_mod.latest())
        if "value" in out:
            out["value"] = round(out["value"], 2)
        out["note"] = ("calc = recalculé à partir des options NDX, non officiel ; "
                       "officiel = clôture publiée par le CBOE")
        return jsonify(out)

    @server.route("/api/v1/<symbol>/spot")
    def _context_spot(symbol):
        """Spot temps réel + variation du jour pour un sous-jacent SANS chaîne
        d'options (role="context" — ZT, ZN, CL, GC, 6E, cf. gex/config.py) :
        `/summary` renvoie 404 pour ces symboles, `STATE` n'étant jamais
        peuplé pour eux (`pull_all` les saute explicitement, ils ne sont
        souscrits qu'au flux dxFeed live). Corrige l'impasse découverte le
        2026-09-23 : le skill premarket-nq visait `/summary` pour ces 5 axes
        intermarket, qui échouait systématiquement (« pas encore de premier
        pull »)."""
        from . import store
        from .rtquote import QUOTES, credentials_present
        symbol = symbol.upper()
        live = QUOTES.price(symbol) if credentials_present() else None
        equity = store.is_equity(symbol)
        day = request.args.get("date") or (store.equity_session_day(datetime.now(ET)) if equity
                                           else datetime.now(ET).date().isoformat())
        if equity and not request.args.get("date"):
            # week-end : pas de séance ; on se place sur la prochaine (lundi),
            # dont la référence est la clôture de vendredi 16:00
            while pd.Timestamp(day).weekday() >= 5:
                day = (pd.Timestamp(day) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        # actions / ETF : séance 23/5 (20:00 la veille -> 20:00), cf. store.load_session_prices
        bars = store.load_session_prices(symbol, day)
        open_ = float(bars["open"].iloc[0]) if not bars.empty else None
        spot = live if live is not None else (
            float(bars["close"].iloc[-1]) if not bars.empty else None)
        if spot is None:
            return jsonify({"error": "indisponible (pas de cotation aujourd'hui)"}), 404
        out = {"symbol": symbol, "spot": round(float(spot), 4), "live": live is not None}
        # Futures capturés en ticks : référence = séance CME (00:00 Paris) et
        # clôture de la séance précédente (23:00 Paris), pas minuit New York.
        ref = None if request.args.get("date") else store.session_reference(
            symbol, datetime.now(ET))
        if ref is not None:
            open_ = ref["open"]
            out["reference"] = "seance_cme"
            out["session"] = ref["session"]
            out["open_time"] = datetime.fromtimestamp(ref["open_ts"], ET).isoformat()
            if "prev_close" in ref:
                pc = ref["prev_close"]
                out["prev_close"] = round(pc, 4)
                out["prev_close_time"] = datetime.fromtimestamp(ref["prev_close_ts"], ET).isoformat()
                out["change_vs_prev_close"] = round(float(spot) - pc, 4)
                out["change_pct_vs_prev_close"] = round((float(spot) - pc) / pc * 100, 3) if pc else None
        elif equity:
            out["reference"] = "seance_23h"         # ouverture = 20:00 ET la veille
            out["session"] = day
            if open_ is not None:
                out["open_time"] = pd.Timestamp(bars["timestamp"].iloc[0]).tz_localize(ET).isoformat()
            prev = store.previous_regular_close(symbol, day)
            if prev:
                _, pc, pts = prev
                out["prev_close"] = round(pc, 4)          # clôture officielle 16:00
                out["prev_close_time"] = (pts + pd.Timedelta(minutes=1)).tz_localize(ET).isoformat()
                out["change_vs_prev_close"] = round(float(spot) - pc, 4)
                out["change_pct_vs_prev_close"] = round((float(spot) - pc) / pc * 100, 3) if pc else None
        elif open_ is not None:
            out["reference"] = "jour_new_york"     # première bougie après 00:00 ET
        if open_ is not None:
            out["open"] = round(open_, 4)
            out["change"] = round(float(spot) - open_, 4)
            out["change_pct"] = round((float(spot) - open_) / open_ * 100, 3) if open_ else None
        return jsonify(out)

    @server.route("/api/v1/<symbol>/last")
    def _last_trade(symbol):
        """Dernier prix RÉELLEMENT échangé, arrondi au pas de cotation — rien
        d'autre. Distincte de `/spot` (qui renvoie un milieu bid/ask lissé, pas
        tick-accurate — cf. gex/rtquote.py Tick.price). Gardée pour un client
        qui préfère interroger plutôt que s'abonner ; la page /scalp utilise
        désormais `/stream` (SSE, poussé) ci-dessous."""
        from . import scalp
        symbol = symbol.upper()
        px = _futures_last_price(symbol)
        if px is None:
            return jsonify({"error": "indisponible"}), 404
        return jsonify({"symbol": symbol, "price": scalp.round_to_tick(symbol, float(px))})

    @server.route("/api/v1/<symbol>/stream")
    def _last_trade_stream(symbol):
        """Flux SSE (Server-Sent Events) du dernier prix RÉELLEMENT échangé :
        le navigateur ouvre CETTE connexion une fois (EventSource JS), et reçoit
        une ligne à chaque fois que le prix change — sans jamais la réinterroger.
        Poussé jusqu'ici depuis `tickcapture.TickCapture` (tick-accurate, pas le
        flux Quote conflaté) via la liaison capturebus déjà en place (cf.
        gex/capture.py, gex/capturebus.py). Limité à NQ/ES : c'est le seul
        périmètre où `_futures_last_price` a un sens (options/indices n'ont pas
        cette source tick-par-tick)."""
        from flask import Response

        from . import scalp
        symbol = symbol.upper()
        if symbol not in ("NQ", "ES"):
            return jsonify({"error": "symbole non couvert (NQ/ES seulement)"}), 404

        ch = price_channel(symbol)
        return Response(broadcast.sse_events(ch), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache",
                                 "X-Accel-Buffering": "no"})

    @server.route("/api/v1/digest")
    def _digest():
        """Verdict d'état du gamma prêt à diffuser (cf. gex/digest.py).

        C'est ce qu'un bot Discord consomme : le texte, la couleur, et la
        `signature` de régime (pour ne re-poster que sur un vrai changement).
        Renvoie une analyse dérivée, jamais la chaîne brute.
        """
        from . import digest as digest_mod
        d = digest_mod.current_digest()
        return jsonify({
            "header": d.header,
            "lines": d.lines,
            "vix_line": d.vix_line,
            "verdict": d.verdict,
            "color": d.color,
            "discord_color": d.discord_color,
            "confidence": d.confidence,
            "families": d.families,
            "close_message": d.close_message,
            "text": d.to_text(),
            "signature": list(d.signature),
        })
