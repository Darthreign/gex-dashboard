"""Ingestion native des options sur futures (NQ, ES) via dxFeed.

Pourquoi ce module existe : les options sur future CME ont leur propre
structure de gamma, DISTINCTE de la chaîne d'indice transposée (SPX→ES,
NDX→NQ). Confirmé le 2026-07-27 en comparant à une plateforme tierce — son
Zero Gamma pour NQ colle à 25 points près au calcul fait ici, contre 81 à
160 points d'écart pour la version transposée depuis NDX. La transposition
convertit correctement les PRIX ; elle ne dit rien de la structure propre au
marché des options sur future, dont les teneurs ne se couvrent pas aux mêmes
strikes que sur l'indice cash.

Différence de contrat à ne pas oublier : le multiplicateur est celui du
FUTURE sous-jacent (20 $/point pour NQ, 50 $/point pour ES), pas 100 comme
les indices CBOE. Les options hebdomadaires livrent dans le contrat trimestriel
en cours (`future-price-ratio` = 1.0, vérifié via l'API) : le spot de référence
est donc celui du future, pas un cash inexistant. La semaine du roll, ce
contrat n'est plus celui affiché : strikes et primes sont alors ramenés au
contrat affiché (cf. `to_active_contract`, gex/contracts.py).

Le calcul lui-même réutilise `metrics.top_gex_levels`, `key_levels`,
`zero_gamma`, `gex_at_spot` : la chaîne native est construite avec exactement
les colonnes qu'ils attendent (strike, type, expiry, iv, t_years, gamma_bs,
delta_bs, gex, dex, open_interest, volume, bid, ask, spot), donc aucune
logique de niveau n'est dupliquée.

Comme pour rtquote, on prend l'IV que dxFeed calcule mais PAS son gamma : le
gamma est recalculé ici en Black-Scholes maison, pour rester cohérent avec le
reste de l'outil plutôt que de mélanger deux modèles dans le même historique.
"""
from __future__ import annotations

import asyncio
import json
import math
import time
import logging
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd
import requests

from . import contracts, greeks, store
from . import rates
from .metrics import (ET, YEAR_SECONDS, am_settled, calibrate_chain, seconds_to_expiry,
                      t_var_years)
from .rtquote import QUOTES, decode_compact_feed_data, feed_setup_message, quote_token

log = logging.getLogger(__name__)

FUTURES_URL = "https://api.tastyworks.com/instruments/futures"
CHAIN_URL = "https://api.tastyworks.com/futures-option-chains/{code}"

# Silence après lequel on considère que dxFeed a fini d'envoyer l'état courant
# de la souscription (pas un flux d'historique : ceci retourne l'existant puis
# se tait, contrairement à pricehist qui attend une clôture de connexion).
# Plus large que sur un flux simple : avec le fractionnement des souscriptions
# (cf. SUBSCRIBE_CHUNK), les derniers lots peuvent commencer à répondre
# plusieurs secondes après les premiers.
IDLE_TIMEOUT_S = 20.0

# Fenêtre par défaut resserrée sur le 0DTE et l'hebdomadaire — c'est ce qui
# motive ce module (cf. mémoire dxfeed-streaming-acquis.md). Une collecte
# native coûte du temps (une salve dxFeed de ~2000 contrats prend ~90 s, cf.
# MAX_BURST), donc élargir la fenêtre au-delà de ce qui est réellement utilisé
# ne fait qu'allonger la collecte pour des strikes jamais affichés.
DEFAULT_WINDOW = 0.08
DEFAULT_MAX_DAYS = 14

# Cadence rapide (scalping intraday) : seul le 0DTE/1DTE pèse vraiment sur le
# gamma net à cet horizon — le confirmer a demandé de constater qu'à 16h14 le
# 2026-09-23, NQ/ES affichaient encore le régime d'avant l'ouverture faute
# d'avoir été rafraîchis depuis le dernier pull natif (cadence 15 min). Une
# fenêtre à 2 jours DE BOURSE (D0 + D+1) au lieu de 14 jours calendaires
# réduit fortement le nombre de contrats à souscrire, donc le temps de la
# salve dxFeed — voir _trading_day_horizon pour la raison du calcul en jours
# de bourse plutôt qu'en jours calendaires.
FAST_TRADING_DAYS = 2

# dxFeed livre fiablement une salve de souscriptions envoyée D'UN SEUL COUP à
# la connexion (constaté : jusqu'à 9 000 passent, 15 000 sont rejetées avec
# "BAD_ACTION: Your subscription rate is too high"). Fractionner en plusieurs
# messages sur la MÊME connexion a été tenté et rejeté d'une autre façon : les
# lots sont acceptés (FEED_CONFIG en retour) mais aucune donnée n'arrive
# jamais — le mécanisme de snapshot initial de dxLink ne semble répondre qu'à
# la toute première demande d'un canal. La solution qui marche à coup sûr :
# une salve unique par connexion, et plusieurs connexions SÉQUENTIELLES si le
# nombre de contrats dépasse le seuil sûr.
MAX_BURST = 6000  # marge sous le seuil de rejet observé (9000)
# Filet de sécurité : quoi qu'il arrive, une collecte planifiée ne doit jamais
# tourner indéfiniment. Découvert le 2026-07-27 : un calcul de silence basé sur
# TOUT message (KEEPALIVE compris) ne s'arrête jamais, puisqu'un serveur en vit
# indéfiniment — d'où ce plafond, en plus du calcul corrigé sur le seul FEED_DATA.
MAX_DURATION_S = 90.0

# Délai laissé au flux après que tous les symboles d'un lot ont livré leur IV,
# pour drainer les événements plus lents (Summary/open interest). Calibré le
# 2026-07-29 sur SPX en comparant l'OI collecté à celui de CBOE, qui fait
# référence : 0 s -> 94,1 % de l'OI (6 s de collecte), 4 s -> 100,0 % (18 s),
# 8 et 15 s n'apportent plus rien. Retenu 5 s, soit la valeur mesurée plus une
# marge, le coût d'une seconde de trop étant négligeable devant celui d'une
# chaîne amputée (94 % de l'OI faisait 1 Md$ d'écart sur le GEX net).
COMPLETION_GRACE_S = 5.0
# Coupure anticipée d'un lot incomplet : au moins cette part des contrats avec
# leur IV, et plus aucune nouvelle depuis COMPLETION_STALL_S (cf. _all_have_iv).
COMPLETION_FRACTION = 0.75
COMPLETION_STALL_S = 3.0

_multiplier_cache: dict[str, float] = {}


def get_multiplier(product_code: str, access_token: str) -> float | None:
    """Multiplicateur $/point du future — PAS celui des options d'indice.

    Résolu une fois via l'API (`notional-multiplier`) et mis en cache : il ne
    change pas en cours de session.
    """
    if product_code in _multiplier_cache:
        return _multiplier_cache[product_code]
    r = requests.get(FUTURES_URL, params={"product-code": product_code},
                     headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
    r.raise_for_status()
    items = [i for i in r.json()["data"]["items"] if i.get("active-month")]
    if not items:
        return None
    mult = float(items[0]["notional-multiplier"])
    _multiplier_cache[product_code] = mult
    return mult


def fetch_chain_instruments(product_code: str, access_token: str) -> pd.DataFrame:
    """Référentiel des contrats : strike, type, échéance, symbole dxFeed.

    Une ligne par contrat, sans donnée de marché — celle-ci vient ensuite du
    flux dxLink (`_collect`).
    """
    r = requests.get(CHAIN_URL.format(code=product_code),
                     headers={"Authorization": f"Bearer {access_token}"}, timeout=90)
    r.raise_for_status()
    items = r.json()["data"]["items"]
    rows = [{
        "strike": float(i["strike-price"]),
        "type": i["option-type"],
        "expiry": pd.Timestamp(i["expiration-date"]).date(),
        "streamer_symbol": i["streamer-symbol"],
        "underlying_symbol": i.get("underlying-symbol"),
        "settle_am": _settles_am(i),
    } for i in items if i.get("streamer-symbol")]
    return pd.DataFrame(rows)


def _settles_am(item: dict) -> bool:
    """Les options trimestrielles CME se règlent sur la cotation d'ouverture ;
    l'API le dit via `settlement-type` ou l'heure de `expires-at`."""
    st = str(item.get("settlement-type") or "").upper()
    if st in ("AM", "PM"):
        return st == "AM"
    exp_at = item.get("expires-at")
    if exp_at:
        return pd.Timestamp(exp_at).tz_convert(ET).hour < 12
    return False


def _trading_day_horizon(n_days: int, now_et: datetime | None = None) -> date:
    """Horizon d'échéance à N JOURS DE BOURSE (week-ends sautés), pas
    calendaires. Un seuil calendaire trop court coupe le vendredi : D+1 (le
    lundi suivant) tombe alors à 3 jours calendaires et serait exclu par un
    seuil de 1 ou 2. Les jours fériés US ne sont PAS gérés ici (un jour de
    moins dans une fenêtre déjà courte est un écart mineur, sans commune
    mesure avec le risque d'une fenêtre trop courte un vendredi)."""
    now_et = now_et or datetime.now(ET)
    d = now_et.date()
    remaining = n_days
    while remaining > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            remaining -= 1
    return d


def filter_chain(chain: pd.DataFrame, spot: float, window: float = DEFAULT_WINDOW,
                 max_days: int = DEFAULT_MAX_DAYS,
                 trading_days: int | None = None) -> pd.DataFrame:
    """Restreint aux strikes et échéances qui comptent réellement.

    Contrôle le volume de souscriptions : la chaîne NQ complète avoisine les
    7 000 contrats, alors que les niveaux affichés ne portent jamais sur des
    strikes à plus de 15 % du spot ni des échéances à plus de 45 jours.

    `trading_days`, si fourni, REMPLACE `max_days` par un horizon en jours de
    bourse (cf. `_trading_day_horizon`) — c'est la fenêtre resserrée utilisée
    par la collecte rapide (FAST_TRADING_DAYS), `max_days` restant la fenêtre
    large (défaut 14 j calendaires) pour la collecte peu fréquente.
    """
    if chain.empty:
        return chain
    lo, hi = spot * (1 - window), spot * (1 + window)
    if trading_days is not None:
        horizon = _trading_day_horizon(trading_days)
    else:
        horizon = (pd.Timestamp.now(tz=ET).date()
                   + pd.Timedelta(days=max_days))
    return chain[chain["strike"].between(lo, hi)
                & (chain["expiry"] <= horizon)].reset_index(drop=True)


async def _collect_one(streamer_symbols: list[str],
                       events: tuple[str, ...],
                       timeout: float,
                       early_stop=None,
                       grace_s: float = 0.0) -> dict[str, dict]:
    """Une connexion, une salve unique de souscription, jusqu'à `MAX_BURST`.

    Envoyer la salve complète EN UN SEUL message est essentiel : fractionner
    en plusieurs `FEED_SUBSCRIPTION` sur la même connexion a été tenté et
    échoue silencieusement — chaque lot est accusé réception (`FEED_CONFIG`)
    mais aucune donnée n'arrive jamais. Le mécanisme de snapshot initial de
    dxLink ne semble répondre qu'à la toute première demande d'un canal.

    `early_stop(out)` : coupe la boucle dès que la condition est remplie,
    sans attendre le silence — indispensable pour un symbole très liquide
    (le future actif lui-même, coté en continu) où le flux ne se tait
    jamais avant `MAX_DURATION_S`. Sans early_stop, `_reference_spot`
    attendait systématiquement le plafond de 90 s pour UNE cotation.

    `grace_s` : délai accordé APRÈS le déclenchement d'`early_stop` avant de
    rendre la main. Les événements n'arrivent pas au même rythme — sur une
    chaîne d'indice, les Greeks (IV) sont tous servis bien avant les Summary
    (open interest). Couper net sur la complétude de l'IV amputait donc l'OI
    de ~6,5 % face à CBOE (mesuré le 2026-07-29 sur SPX), soit 1 Md$ d'écart
    sur le GEX net. Laisser 0 convient à une attente d'UNE cotation
    (`_reference_spot`), où il n'y a pas de traînard à drainer.
    """
    import time as _time

    import websockets

    token, url, _ = quote_token()
    out: dict[str, dict] = {}

    # ping_interval=None : dxLink a son PROPRE keepalive applicatif (le type
    # "KEEPALIVE" géré plus bas), redondant avec le ping WebSocket automatique
    # de la bibliothèque.
    async with websockets.connect(url, max_size=2 ** 24, ping_interval=None) as ws:
        async def send(m):
            await ws.send(json.dumps(m))

        await send({"type": "SETUP", "channel": 0, "version": "0.1-futopt",
                    "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
        auth_sent = False
        # cf. rtquote._session : FEED_CONFIG est renvoyé à chaque évolution de
        # la configuration du feed, pas une seule fois. Ici l'enjeu est plus
        # lourd qu'ailleurs — une salve NQ vaut ~3500 contrats x 3 événements,
        # donc trois renvois dépassaient les 30 000 souscriptions et faisaient
        # rejeter la collecte entière ("subscription rate is too high",
        # 2026-07-29 : plus aucune chaîne native ne passait).
        subscribed = False
        # Le silence qui compte est celui du FLUX DE DONNÉES, pas celui de la
        # connexion : un KEEPALIVE arrive indéfiniment sur une connexion
        # normale et rouvrirait la fenêtre à chaque fois si on l'y incluait —
        # la collecte n'aurait alors plus jamais de raison de s'arrêter, même
        # une fois toute la donnée reçue. Seul un FEED_DATA repousse
        # `last_data`, un KEEPALIVE est traité mais ignoré pour ce calcul.
        started = last_data = _time.monotonic()
        # Rempli quand `early_stop` se déclenche : la collecte ne s'arrête pas
        # net, elle se donne encore `grace_s` pour drainer les traînards
        # (cf. le paramètre, et la mesure qui l'a rendu nécessaire).
        stop_deadline: float | None = None
        while True:
            now = _time.monotonic()
            remaining = min(timeout - (now - last_data),
                            MAX_DURATION_S - (now - started))
            if stop_deadline is not None:
                remaining = min(remaining, stop_deadline - now)
            if remaining <= 0:
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except asyncio.TimeoutError:
                break
            except websockets.exceptions.ConnectionClosed:
                # dxFeed clôt parfois la connexion une fois livré (cf. pricehist)
                break
            m = json.loads(raw)
            typ = m.get("type")
            if typ == "AUTH_STATE":
                state = m.get("state")
                if state == "UNAUTHORIZED" and not auth_sent:
                    auth_sent = True
                    await send({"type": "AUTH", "channel": 0, "token": token})
                elif state == "UNAUTHORIZED":
                    raise RuntimeError("jeton dxFeed refusé")
                elif state == "AUTHORIZED":
                    await send({"type": "CHANNEL_REQUEST", "channel": 1,
                                "service": "FEED",
                                "parameters": {"contract": "AUTO"}})
            elif typ == "CHANNEL_OPENED":
                await send(feed_setup_message(1))
            elif typ == "FEED_CONFIG" and not subscribed:
                subscribed = True
                subs = [{"type": e, "symbol": s}
                       for s in streamer_symbols for e in events]
                await send({"type": "FEED_SUBSCRIPTION", "channel": 1, "add": subs})
            elif typ == "KEEPALIVE":
                await send({"type": "KEEPALIVE", "channel": 0})
            elif typ == "ERROR":
                log.warning("dxFeed ERROR pendant la collecte : %s", str(m)[:300])
            elif typ == "FEED_DATA":
                last_data = _time.monotonic()
                for item in decode_compact_feed_data(m.get("data") or []):
                    if not isinstance(item, dict):
                        continue
                    sym = item.get("eventSymbol")
                    if sym not in streamer_symbols:
                        continue
                    d = out.setdefault(sym, {})
                    etype = item.get("eventType")
                    if etype == "Quote":
                        for k in ("bidPrice", "askPrice"):
                            v = item.get(k)
                            if isinstance(v, (int, float)) and v == v:
                                d[k] = float(v)
                    elif etype == "Greeks":
                        v = item.get("volatility")
                        if isinstance(v, (int, float)) and v == v:
                            d["iv"] = float(v)
                    elif etype == "Trade":
                        # le volume du jour est ici, pas sur Summary
                        # (cf. rtquote.COMPACT_FIELDS)
                        v = item.get("dayVolume")
                        if isinstance(v, (int, float)) and v == v:
                            d["volume"] = float(v)
                    elif etype == "Summary":
                        v = item.get("openInterest")
                        if isinstance(v, (int, float)) and v == v:
                            d["oi"] = float(v)
                if (early_stop is not None and stop_deadline is None
                        and early_stop(out)):
                    if grace_s <= 0:
                        return out
                    stop_deadline = _time.monotonic() + grace_s
    return out


def _all_have_iv(symbols: list[str], clock=time.monotonic):
    """Condition d'arrêt : l'IV a été reçue pour TOUS les symboles du lot.

    L'IV (événement Greeks) est le seul champ livré systématiquement sur
    100 % des contrats — mesuré le 2026-07-29 : 3710/3710 sur SPX, 60/60 sur
    ES. L'open interest ne convient pas (les contrats sans position ouverte
    n'émettent rien) ni le volume (idem sans échange du jour), ce qui rendrait
    la condition indéclenchable.
    """
    # Plus 100 % depuis le 02/12/2026 : une partie des strikes NDXP des deux
    # échéances les plus proches (~10 % d'un lot, mesuré le 03/12) ne reçoit
    # plus jamais d'IV. Exiger 100 % faisait aller chaque lot au plafond
    # MAX_DURATION_S (90 s) : une chaîne SPX/NDX passait de ~20 s à ~6 min et
    # le rafraîchissement des indices de 3 à ~18 min. Le délai de grâce qui suit
    # rattrape les retardataires ; un contrat sans IV est écarté des calculs.
    # Condition : TOUS les contrats ont leur IV, ou au moins COMPLETION_FRACTION
    # d'entre eux et plus aucune IV nouvelle depuis COMPLETION_STALL_S.
    total = len(symbols)
    need = math.ceil(total * COMPLETION_FRACTION)
    state = {"n": -1, "since": clock()}

    def check(out: dict) -> bool:
        n = sum(1 for v in out.values() if "iv" in v)
        if n >= total:
            return True
        now = clock()
        if n != state["n"]:
            state["n"], state["since"] = n, now
            return False
        return n >= need and now - state["since"] >= COMPLETION_STALL_S

    return check


async def _collect(streamer_symbols: list[str],
                   events: tuple[str, ...] = ("Quote", "Trade", "Greeks", "Summary"),
                   timeout: float = IDLE_TIMEOUT_S,
                   early_stop=None,
                   stop_when_complete: bool = False,
                   grace_s: float = COMPLETION_GRACE_S) -> dict[str, dict]:
    """Souscrit et fusionne les événements reçus, un dict par symbole.

    Fractionne en plusieurs connexions séquentielles si le nombre de
    souscriptions dépasse `MAX_BURST` — chacune envoie sa salve en un seul
    message (cf. `_collect_one`). Contrairement au flux temps réel
    (`rtquote`), ce sont des connexions à usage unique : demander l'état
    courant, l'accumuler jusqu'au silence, puis fermer.

    `stop_when_complete` coupe chaque connexion dès que son lot est
    intégralement servi, sans attendre le silence. Sans lui, une chaîne
    d'options liquides ne se tait JAMAIS 20 s d'affilée : chaque connexion
    allait au plafond `MAX_DURATION_S`, et une collecte SPX coûtait
    mécaniquement 3 x 90 s (278 s mesurées le 2026-07-29) alors que la donnée
    était complète bien avant. La condition est construite par lot, pas sur
    le total : un lot ne peut pas attendre des symboles qu'il n'a pas
    souscrits.
    """
    per_symbol = max(len(events), 1)
    batch_size = max(MAX_BURST // per_symbol, 1)
    out: dict[str, dict] = {}
    for i in range(0, len(streamer_symbols), batch_size):
        batch = streamer_symbols[i:i + batch_size]
        if early_stop is not None:
            # condition fournie par l'appelant (ex. _reference_spot) : elle
            # sait ce qu'elle attend, on lui rend la main immédiatement
            stop, grace = early_stop, 0.0
        elif stop_when_complete:
            stop, grace = _all_have_iv(batch), grace_s
        else:
            stop, grace = None, 0.0
        out.update(await _collect_one(batch, events, timeout,
                                      early_stop=stop, grace_s=grace))
    return out


def enrich_native(chain: pd.DataFrame, raw: dict[str, dict], spot: float,
                  multiplier: float, now_et: datetime | None = None) -> pd.DataFrame:
    """Assemble référentiel + données de marché, calcule gamma/delta/GEX/DEX.

    Colonnes en sortie : celles qu'attendent `metrics.top_gex_levels`,
    `key_levels`, `zero_gamma`, `gex_at_spot` — aucune logique de niveau n'est
    dupliquée ici, seule la construction de la chaîne diffère de `metrics.enrich`
    (multiplicateur paramétrable, IV prise de dxFeed plutôt qu'inversée du prix).
    """
    now_et = now_et or datetime.now(ET)
    df = chain.copy()
    md = pd.DataFrame.from_dict(raw, orient="index")
    df = df.merge(md, left_on="streamer_symbol", right_index=True, how="left")
    for col in ("iv", "oi", "volume", "bidPrice", "askPrice"):
        if col not in df.columns:
            df[col] = np.nan
    df = df.rename(columns={"oi": "open_interest", "bidPrice": "bid", "askPrice": "ask"})
    df["open_interest"] = df["open_interest"].fillna(0.0)
    df["volume"] = df["volume"].fillna(0.0)
    df["bid"] = df["bid"].fillna(0.0)
    df["ask"] = df["ask"].fillna(0.0)
    # Options du contrat sortant (semaine de roll) : primes dans l'échelle du
    # contrat affiché, comme leurs strikes (cf. to_active_contract).
    ratio = df["roll_ratio"].to_numpy(dtype=float) if "roll_ratio" in df else 1.0
    df["bid"] *= ratio
    df["ask"] *= ratio
    # dans l'autre sens pour le multiplicateur : les dollars ne changent pas
    df["multiplier"] = float(multiplier) / ratio

    secs = seconds_to_expiry(pd.Series(df["expiry"]), now_et, am_settled(df))
    df = df[secs > 0].reset_index(drop=True)
    secs = secs[secs > 0]
    t = np.maximum(secs, 300.0) / YEAR_SECONDS
    df["t_years"] = t
    df["t_var"] = t_var_years(now_et, df["expiry"], am_settled(df))
    r = rates.current_rate()
    # Forward par parité et IV inversée du mid, comme metrics.enrich. Pour une
    # option sur future, le forward est le future de livraison : q ≈ r, soit
    # du Black-76 — que l'ancien BS à q=0 ignorait.
    df = calibrate_chain(df, spot, r)

    return apply_greeks(df, spot, r)


def apply_greeks(df: pd.DataFrame, spot: float, r: float) -> pd.DataFrame:
    """Gamma/delta Black-Scholes, GEX et DEX de chaque contrat au `spot` donné
    (sur place, renvoie `df`). L'IV, le portage `carry_q`, `t_years` et le
    multiplicateur sont lus dans `df` : c'est ce qui permet de réévaluer une
    chaîne déjà calibrée à un autre spot (cf. `reprice_native`)."""
    multiplier = df["multiplier"].to_numpy(dtype=float)
    t = df["t_years"].to_numpy(dtype=float)
    valid = df["iv"].to_numpy() > 1e-4
    iv = np.where(valid, df["iv"].to_numpy(), 1.0)
    q = df["carry_q"].to_numpy()
    is_call = (df["type"] == "C").to_numpy()
    k = df["strike"].to_numpy()
    g = np.where(valid, greeks.gamma(spot, k, t, r, iv, q), 0.0)
    d = np.where(valid, np.where(is_call, greeks.call_delta(spot, k, t, r, iv, q),
                                 greeks.put_delta(spot, k, t, r, iv, q)), 0.0)

    df["gamma_bs"] = g
    df["delta_bs"] = d
    sign = np.where(is_call, 1.0, -1.0)
    oi = df["open_interest"].to_numpy()
    df["gex"] = greeks.gex_dollars(sign, g, oi, multiplier, spot)
    # cf. metrics.enrich pour la justification complète (revue le 2026-07-28,
    # après un premier correctif erroné le 2026-07-27) : le DEX suit une
    # convention DIFFÉRENTE du GEX — dealers courts calls ET courts puts, donc
    # une négation UNIFORME du delta brut, pas le même flip différentiel
    # `sign` que la gamma. Réutiliser `sign` ici rendait chaque contrat
    # positif sans exception (call et put donnaient tous deux +|δ|), donc
    # plus aucun strike ne pouvait ressortir négatif dans le graphique.
    df["dex"] = -1.0 * d * oi * multiplier * spot
    df["spot"] = float(spot)
    return df


def reprice_native(df: pd.DataFrame, spot: float, now_et: datetime | None = None,
                   volume: dict[str, float] | None = None) -> pd.DataFrame:
    """Chaîne native réévaluée au spot temps réel, entre deux salves dxFeed.

    Seul ce qui dépend du spot et de l'horloge est recalculé : temps restant,
    gamma, delta, GEX, DEX. L'open interest (fixe en séance) et l'IV
    (« sticky strike ») restent ceux de la dernière salve, recalée toutes les
    quelques minutes. `volume` (streamer -> contrats échangés depuis le début
    de la séance, compté sur les prints OPRA) complète le volume de la salve :
    on garde le plus grand des deux, le flux ne couvrant qu'une fenêtre autour
    du spot et pouvant avoir démarré en cours de séance."""
    now_et = now_et or datetime.now(ET)
    out = df.copy()
    secs = np.asarray(seconds_to_expiry(pd.Series(out["expiry"]), now_et, am_settled(out)),
                      dtype=float)
    keep = secs > 0
    if not keep.all():
        out = out[keep].reset_index(drop=True)
        secs = secs[keep]
    out["t_years"] = np.maximum(secs, 300.0) / YEAR_SECONDS
    out["t_var"] = t_var_years(now_et, out["expiry"], am_settled(out))
    if volume and "streamer_symbol" in out.columns:
        live = out["streamer_symbol"].map(volume).fillna(0.0).to_numpy(dtype=float)
        out["volume"] = np.maximum(out["volume"].to_numpy(dtype=float), live)
    return apply_greeks(out, spot, rates.current_rate())


def _reference_spot(product_code: str, access_token: str,
                    streamer: str | None = None) -> float | None:
    """Spot du future actif : celui du flux temps réel si disponible, sinon un
    Quote ponctuel sur le contrat actif lui-même. `streamer` : contrat exigé —
    le flux n'est pas lu s'il suit encore l'ancien contrat (jour du roll)."""
    followed = QUOTES.stream_of(product_code)
    live = QUOTES.price(product_code)
    if live and (streamer is None or followed in (None, streamer)):
        return live
    r = requests.get(FUTURES_URL, params={"product-code": product_code},
                     headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
    r.raise_for_status()
    items = [i for i in r.json()["data"]["items"] if i.get("active-month")]
    if not items:
        return None
    stream_sym = items[0]["streamer-symbol"]
    # early_stop : le future actif se cote en continu, le flux ne va jamais
    # au silence avant MAX_DURATION_S — sans coupure explicite dès la
    # première cotation complète, cette recherche d'UN spot coûtait
    # systématiquement les 90 s du plafond (constaté le 2026-07-28).
    def _has_quote(out: dict) -> bool:
        d = out.get(stream_sym, {})
        return d.get("bidPrice") is not None and d.get("askPrice") is not None
    data = asyncio.run(_collect([stream_sym], events=("Quote",), early_stop=_has_quote))
    d = data.get(stream_sym, {})
    bid, ask = d.get("bidPrice"), d.get("askPrice")
    if bid and ask:
        return (bid + ask) / 2
    return None


RATIO_WAIT_S = 15.0


def contract_ratios(product_code: str, chain: pd.DataFrame, access_token: str,
                    table: dict) -> dict[str, float]:
    """{contrat de livraison: rapport contrat affiché / contrat de livraison}.

    Hors semaine de roll tous les strikes livrent le contrat affiché : aucun
    appel. Sinon les deux contrats sont cotés ENSEMBLE ; un contrat dont le
    rapport reste inconnu est absent du résultat (ses options sont écartées
    plutôt que tracées au mauvais prix)."""
    active = table.get("active")
    if not active or "underlying_symbol" not in chain:
        return {}
    streams = table["streamers"]
    others = [u for u in chain["underlying_symbol"].dropna().unique() if u != active]
    out = {active: 1.0}
    quoted: dict = {}
    wanted = [streams[u] for u in [active, *others] if u in streams]
    if others and active in streams:
        def _done(got: dict) -> bool:
            return all(contracts.mid(got.get(s)) for s in wanted)
        try:
            # borné : un contrat qui ne cote plus ferait attendre le plafond de 90 s
            quoted = asyncio.run(asyncio.wait_for(
                _collect(wanted, events=("Quote",), early_stop=_done), RATIO_WAIT_S))
        except Exception:  # noqa: BLE001 — repli sur le dernier rapport connu
            log.exception("%s : cotation des deux contrats impossible", product_code)
    new = contracts.mid(quoted.get(streams.get(active)))
    for u in others:
        old = contracts.mid(quoted.get(streams.get(u)))
        ratio = contracts.note_ratio(product_code, u, active,
                                     new / old if new and old else None)
        if ratio is None:
            log.warning("%s : rapport %s/%s inconnu, options écartées", product_code, active, u)
        else:
            out[u] = ratio
    return out


def to_active_contract(chain: pd.DataFrame, ratios: dict[str, float],
                       active: str | None) -> pd.DataFrame:
    """Strikes exprimés dans le prix du contrat affiché (cf. gex/contracts.py).
    `strike_native` garde le strike coté, `roll_ratio` le rapport appliqué et
    `quote_contract` le contrat de référence de toute la chaîne."""
    if not ratios:
        return chain
    out = chain.copy()
    out["roll_ratio"] = out["underlying_symbol"].map(ratios).astype(float)
    out.loc[out["underlying_symbol"].isna(), "roll_ratio"] = 1.0
    out = out[out["roll_ratio"].notna()].reset_index(drop=True)
    out["strike_native"] = out["strike"]
    rolled = out["roll_ratio"] != 1.0
    # au quart de point, le pas de cotation commun à NQ et ES
    out.loc[rolled, "strike"] = (out["strike"] * out["roll_ratio"] * 4).round()[rolled] / 4
    out["quote_contract"] = active
    return out


def build_native_chain(product_code: str, window: float = DEFAULT_WINDOW,
                       max_days: int = DEFAULT_MAX_DAYS,
                       trading_days: int | None = None) -> pd.DataFrame | None:
    """Chaîne d'options natives, prête pour les fonctions de `metrics`.

    Renvoie None si le spot ou le multiplicateur sont indisponibles — mieux
    vaut ne rien produire que des niveaux faux. `trading_days` : cf.
    `filter_chain` — fenêtre resserrée (jours de bourse) pour la collecte
    rapide, au lieu des `max_days` calendaires de la collecte large.
    """
    _, _, access = quote_token()
    table = contracts.table(product_code, access)
    active = table["active"]
    spot = _reference_spot(product_code, access, table["streamers"].get(active))
    if not spot:
        log.warning("%s : spot indisponible, chaîne native abandonnée", product_code)
        return None
    multiplier = get_multiplier(product_code, access)
    if not multiplier:
        log.warning("%s : multiplicateur indisponible", product_code)
        return None

    chain = fetch_chain_instruments(product_code, access)
    # options échues mais encore au référentiel (dernier matin du trimestriel) :
    # elles feraient coter un contrat qui ne se négocie plus
    left = seconds_to_expiry(pd.Series(chain["expiry"]), datetime.now(ET), am_settled(chain))
    chain = chain[np.asarray(left) > 0].reset_index(drop=True)
    # échéances d'abord : le rapport n'est mesuré que si une option RETENUE livre
    # un autre contrat que celui affiché
    chain = filter_chain(chain, spot, window + contracts.RATIO_MAX_GAP, max_days, trading_days)
    chain = to_active_contract(chain, contract_ratios(product_code, chain, access, table), active)
    chain = filter_chain(chain, spot, window, max_days, trading_days)
    if chain.empty:
        log.warning("%s : aucun contrat dans la fenêtre", product_code)
        return None

    raw = asyncio.run(_collect(chain["streamer_symbol"].tolist(),
                               stop_when_complete=True))
    df = enrich_native(chain, raw, spot, multiplier)
    log.info("%s : chaîne native — %d contrats, spot %.2f, multiplicateur %.0f",
             product_code, len(df), spot, multiplier)
    return df


def oi_frame(chain: pd.DataFrame, raw: dict[str, dict], ts: datetime) -> pd.DataFrame:
    """Référentiel + open interest reçu. `open_interest` reste NaN pour un
    contrat dont dxFeed n'a envoyé aucun Summary (sans position ouverte, il
    n'émet rien) : 0 serait une affirmation que la donnée ne porte pas."""
    df = chain.copy()
    df["open_interest"] = df["streamer_symbol"].map(
        lambda s: raw.get(s, {}).get("oi", np.nan)).astype(float)
    df["collected_at"] = pd.Timestamp(ts)
    return df


def collect_open_interest(product_code: str) -> pd.DataFrame | None:
    """Open interest de la chaîne COMPLÈTE (toutes échéances, tous strikes),
    pour l'archive quotidienne — les snapshots, eux, ne gardent que la fenêtre
    filtrée (`filter_chain`). Seul l'événement Summary est souscrit : une
    salve par connexion porte alors `MAX_BURST` contrats, soit ~2 connexions
    pour les ~7 000 contrats NQ. Pas de condition d'arrêt possible sur l'OI
    (un contrat sans position n'émet rien) : chaque connexion va au silence
    ou au plafond `MAX_DURATION_S`."""
    _, _, access = quote_token()
    chain = fetch_chain_instruments(product_code, access)
    if chain.empty:
        log.warning("%s : référentiel vide, OI non archivé", product_code)
        return None
    raw = asyncio.run(_collect(chain["streamer_symbol"].tolist(), events=("Summary",)))
    df = oi_frame(chain, raw, datetime.now(ET))
    log.info("%s : OI de la chaîne complète — %d contrats, %d avec OI, total %.0f",
             product_code, len(df), int(df["open_interest"].notna().sum()),
             df["open_interest"].sum())
    return df


def pull_native(product_code: str, persist: bool = True) -> pd.DataFrame | None:
    """Point d'entrée planifiable : construit la chaîne et la persiste.

    N'élève jamais — appelée depuis le planificateur, un échec ne doit pas
    interrompre le reste de la collecte.
    """
    try:
        df = build_native_chain(product_code)
    except Exception:  # noqa: BLE001
        log.exception("%s : échec de la chaîne native", product_code)
        return None
    if df is None or df.empty:
        return None
    if persist:
        # symbole distinct des clés d'échelle "NQ"/"ES" : celles-ci désignent
        # un PRIX transposé, "_OPT" une chaîne d'options natives — les deux ne
        # doivent jamais se confondre dans le stockage.
        try:
            store.save_snapshot(f"{product_code}_OPT", df, datetime.now(ET))
        except Exception:  # noqa: BLE001
            log.exception("%s : échec d'écriture du snapshot natif", product_code)
    return df
