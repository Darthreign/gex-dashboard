"""Order flow SIGNÉ sur options — le vrai, pas le proxy.

Ce que ce module apporte face à `metrics.flow_delta` : celui-ci mesure
Δvolume × δ entre deux pulls, sans savoir qui a agressé le carnet. Sa
docstring le dit depuis toujours — « le sens taker n'est pas observable dans
ce feed ». C'était vrai de la source CBOE ; ça ne l'est plus du flux
courtier.

L'événement dxFeed `TimeAndSale` livre chaque transaction individuellement,
avec le bid/ask au moment du print ET un champ `aggressorSide` renseigné par
la source. Mesuré le 2026-07-29 : 937 prints SPX sur 937 avec un côté
explicite (aucun indéterminé), 96,6 % sur ES. Aucune heuristique de
classification (Lee-Ready et consorts) n'est donc nécessaire — on lit le
côté, on ne le devine pas.

Deux pièges que ce module traite explicitement plutôt que de les ignorer :

1. **Les jambes de spread** (`spreadLeg`). 23 % des prints SPX sont des
   morceaux de combos (verticales, condors…). Un « BUY » sur une jambe n'est
   PAS un pari haussier : l'autre jambe part souvent dans l'autre sens. Les
   compter comme du flux directionnel fausserait le signal d'un quart. Ils
   sont donc comptés à part, jamais mélangés au flux net.
2. **Les tailles très inégales** selon le marché. 2,1 contrats en moyenne sur
   SPX contre 10,9 sur ES : compter les prints reviendrait à donner le même
   poids à un lot de 1 et à un bloc de 500. Tout est pondéré par la taille.

Débits mesurés (fenêtre ±1,5 %, 2 échéances) : QQQ 39/s, SPY 32/s, SPX 31/s,
ES 0,6/s, NQ 0,1/s — soit ~2,4 M de prints par séance. D'où l'agrégation en
barres d'une minute EN MÉMOIRE : seules les barres touchent le disque, jamais
les prints bruts.

⚠️ Licence : données courtier, usage personnel, jamais redistribuables. Les
barres sont écrites avec `source="dxfeed"`, ce qui les exclut de l'export
(cf. gex/export.py). Sans identifiants, ce module ne démarre pas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field

import requests

from .config import CONTRACT_MULTIPLIER
from .greeks import gex_dollars
from .rtquote import (
    BACKOFF_MAX,
    BACKOFF_START,
    QUOTES,
    credentials_present,
    quote_token,
)

log = logging.getLogger(__name__)

# Sous-jacents suivis, et comment construire leur univers de souscription.
# SPY/QQQ sont inclus alors que leurs chaînes GEX restent sur CBOE : ici on ne
# lit pas une structure d'open interest mais un flux de transactions, et ce
# sont parmi les options les plus traitées au monde (39 et 32 prints/s).
TRACKED: dict[str, str] = {
    "SPX": "index", "NDX": "index", "SPY": "index", "QQQ": "index",
    "ES": "future", "NQ": "future",
}

# Fenêtre de souscription. Volontairement serrée : le flux qui compte se
# concentre près de la monnaie et sur les échéances proches, et chaque strike
# supplémentaire coûte du débit sans rien apprendre (cf. les mesures en tête
# de module).
STRIKE_WINDOW = 0.015
MAX_EXPIRIES = 2

# L'univers est reconstruit périodiquement : les échéances roulent et, à
# défaut de dérive marquée, le centrage se rafraîchit quand même. On reconnecte
# plutôt que d'empiler les souscriptions sur un canal déjà ouvert — un ajout
# tardif n'est pas fiable sur dxLink (cf. futopt).
UNIVERSE_REFRESH_S = 1800

# Recentrage anticipé : dès que le spot d'un sous-jacent s'éloigne de son
# centre de plus de cette FRACTION de la demi-fenêtre, l'univers est
# reconstruit sans attendre les 30 min. Sinon, un mouvement rapide fait sortir
# le prix de la bande souscrite : on écouterait alors des strikes que le marché
# a quittés et on raterait ceux vers lesquels il va — précisément les jours qui
# bougent, quand le flux compte le plus. Mesuré le 2026-07-29 : NQ sortait de
# la fenêtre 3 minutes sur 550. À 0,5, on recentre à mi-chemin du bord, ce qui
# laisse toujours une demi-fenêtre de marge du côté où le prix se dirige.
RECENTER_FRACTION = 0.5
# La dérive se vérifie au plus toutes les N secondes : le flux FEED_DATA passe
# des milliers de fois par seconde, inutile de recalculer à chaque print.
DRIFT_CHECK_S = 5.0

INDEX_CHAIN_URL = "https://api.tastyworks.com/option-chains/{symbol}/nested"

# Transactions individuelles gardées PAR sous-jacent pour l'affichage du Tape,
# en plus de l'agrégation en barres. Un tampon par symbole (et non global)
# pour qu'un marché très actif — SPX à ~30 prints/s — n'évince pas les
# transactions d'un marché plus lent comme NQ.
#
# Dimensionné pour que le FILTRE PAR BLOCS reste utile : à 500 prints, SPX ne
# garde que ~16 s d'historique, et un bloc de 50+ contrats (rare sur du 0DTE
# où la taille moyenne est ~2) n'y tombe presque jamais — le filtre ≥50
# affichait alors un tableau vide en permanence. 5000 couvrent ~2-3 min sur
# SPX, bien plus sur les marchés lents. Mémoire volatile, jamais persistée, de
# petits dicts : négligeable même à 6 sous-jacents.
PRINT_BUFFER = 5000


@dataclass
class FlowBar:
    """Agrégat d'une minute pour un sous-jacent.

    Tout est signé du point de vue de l'AGRESSEUR : +1 quand l'acheteur
    traverse le spread, -1 quand c'est le vendeur. Un `net_contracts` positif
    signifie donc que les preneurs de liquidité ont acheté plus qu'ils n'ont
    vendu sur la minute.
    """
    minute: int
    # TOUS les agrégats signés ci-dessous sont en POINT DE VUE DEALER, la même
    # convention que le bandeau et les graphes par strike (cf. ingest_print).
    # Un « + » y veut dire la même chose que sur le GEX/DEX statique.
    net_contracts: float = 0.0      # convention GEX : call acheté +, put acheté −
    net_premium: float = 0.0        # $ encaissés par le dealer (opposé du preneur)
    net_calls: float = 0.0          # contrats, calls (achat preneur -> +)
    net_puts: float = 0.0           # contrats, puts (achat preneur -> −)
    # Delta net des DEALERS, en dollars de sous-jacent — même sens que la tuile
    # « DEX net ». Positif = dealers longs delta (issu d'achats de puts par les
    # preneurs, ou de ventes de calls). C'est l'opposé du delta pris par le
    # preneur, cohérent avec dex = −δ·oi de metrics.enrich.
    net_delta: float = 0.0
    delta_prints: int = 0           # prints ayant un delta connu
    no_delta_prints: int = 0        # delta pas encore reçu : exclu de net_delta
    # Gamma net à l'échelle du GEX ($ par 1 % de move), signe-type GEX (call +,
    # put −). Positif = flux qui ajoute du gamma côté dealers (stabilisant),
    # négatif = qui en retire — même lecture que « GEX net ».
    net_gamma: float = 0.0
    net_gamma_calls: float = 0.0
    net_gamma_puts: float = 0.0
    # PRESSION DE COUVERTURE des dealers sur le SOUS-JACENT, en $, découpée par
    # (type, sens du preneur). Positif = les dealers doivent ACHETER du
    # sous-jacent pour se recouvrir, négatif = le VENDRE. C'est l'opposé du delta
    # dealer (net_delta) : un preneur qui achète un call rend le dealer court
    # delta, qui rachète (hedge > 0) ; un preneur qui achète un put le rend long
    # delta, qui vend (hedge < 0). Ce qui permet de lire, en direct, QUI pousse
    # le sous-jacent : achats de calls / ventes de puts = pression haussière,
    # ventes de calls / achats de puts = pression baissière.
    hedge_call_buy: float = 0.0     # preneur ACHÈTE des calls  (dealer vend des calls)
    hedge_call_sell: float = 0.0    # preneur VEND des calls    (dealer achète des calls)
    hedge_put_buy: float = 0.0      # preneur ACHÈTE des puts   (dealer vend des puts)
    hedge_put_sell: float = 0.0     # preneur VEND des puts     (dealer achète des puts)
    # Notionnel BRUT traité, en $ de sous-jacent, sans signe : taille ×
    # multiplicateur × spot de CHAQUE print (combos et agresseur inconnu compris).
    # Une taille d'activité, pas une direction ; rien n'est compté sans spot.
    notional_calls: float = 0.0
    notional_puts: float = 0.0
    buy_contracts: float = 0.0      # bruts, pour retrouver le volume total
    sell_contracts: float = 0.0
    prints: int = 0
    spread_contracts: float = 0.0   # jambes de combos, isolées volontairement
    spread_prints: int = 0
    undefined_prints: int = 0       # agresseur non renseigné : ni compté, ni caché
    # multiplicateur utilisé pour les montants en dollars de la barre et sa
    # provenance (contrat / courtier / specification, cf. multiplier_info) ;
    # vide si aucun print n'a pu être valorisé
    mult: float | None = None
    mult_source: str | None = None

    def as_row(self, symbol: str, timestamp) -> dict:
        return {
            "timestamp": timestamp, "symbol": symbol,
            "net_contracts": self.net_contracts, "net_premium": self.net_premium,
            "net_calls": self.net_calls, "net_puts": self.net_puts,
            "net_delta": self.net_delta,
            "net_gamma": self.net_gamma,
            "net_gamma_calls": self.net_gamma_calls,
            "net_gamma_puts": self.net_gamma_puts,
            "hedge_call_buy": self.hedge_call_buy,
            "hedge_call_sell": self.hedge_call_sell,
            "hedge_put_buy": self.hedge_put_buy,
            "hedge_put_sell": self.hedge_put_sell,
            "notional_calls": self.notional_calls, "notional_puts": self.notional_puts,
            "delta_prints": float(self.delta_prints),
            "no_delta_prints": float(self.no_delta_prints),
            "buy_contracts": self.buy_contracts, "sell_contracts": self.sell_contracts,
            "prints": float(self.prints),
            "spread_contracts": self.spread_contracts,
            "spread_prints": float(self.spread_prints),
            "undefined_prints": float(self.undefined_prints),
            "mult": self.mult, "mult_source": self.mult_source,
            "source": "dxfeed",
        }


def option_type_of(streamer_symbol: str) -> str | None:
    """C ou P, lu directement dans le symbole streamer.

    Évite d'avoir à porter une table de correspondance en parallèle du flux :
    les deux conventions rencontrées portent le type juste avant le strike —
    `.SPXW260729C7400` (OPRA) et `./EWN26C7500:XCME` (CME). On lit donc le
    dernier C/P qui précède une suite de chiffres, plutôt que le premier venu
    (la racine peut contenir un C ou un P : QQQ n'en a pas, mais `.SPXWC…`
    n'aurait rien d'impossible sur un autre produit).
    """
    core = streamer_symbol.split(":")[0]
    for i in range(len(core) - 1, -1, -1):
        if core[i] in ("C", "P") and i + 1 < len(core) and core[i + 1].isdigit():
            return core[i]
    return None


def strike_of(streamer_symbol: str) -> float | None:
    """Strike lu dans le symbole streamer, pour l'affichage du Tape.

    Même logique que `option_type_of` : on repère le C/P qui précède les
    chiffres du strike, et on lit le nombre qui suit. Couvre les deux
    conventions — `.SPXW260729C7400` (OPRA) -> 7400 et `./EWN26C7500:XCME`
    (CME) -> 7500. Renvoie None si le format ne s'y prête pas plutôt que de
    risquer un strike faux.
    """
    core = streamer_symbol.split(":")[0]
    for i in range(len(core) - 1, -1, -1):
        if core[i] in ("C", "P") and i + 1 < len(core) and core[i + 1].isdigit():
            reste = core[i + 1:]
            try:
                return float(reste)
            except ValueError:
                return None
    return None


# Valeur du point des futures suivis, spécification CME : E-mini Nasdaq-100
# 20 $ × l'indice, E-mini S&P 500 50 $ × l'indice. Une option sur ces futures
# porte sur UN contrat : même valeur du point. Mêmes valeurs que
# moc.FAMILIES["fut_mult"]. Référence tant que l'API courtier n'a pas répondu.
FUTURE_POINT_VALUE: dict[str, float] = {"NQ": 20.0, "ES": 50.0}


def multiplier_info(symbol: str) -> tuple[float | None, str | None]:
    """(multiplicateur $/point, provenance) — provenance : « contrat » (indices
    et ETF, 100), « courtier » (valeur du point lue chez le courtier),
    « specification » (repli sur la spécification CME), None si inconnu."""
    kind = TRACKED.get(symbol)
    if kind == "index":
        return float(CONTRACT_MULTIPLIER), "contrat"
    if kind == "future":
        from .futopt import _multiplier_cache
        live = _multiplier_cache.get(symbol)
        if live:
            return float(live), "courtier"
        ref = FUTURE_POINT_VALUE.get(symbol)
        if ref:
            return float(ref), "specification"
    return None, None


def multiplier_of(symbol: str) -> float | None:
    """Multiplicateur $/point du contrat d'option, ou None s'il est inconnu.

    100 pour les indices et ETF ; la valeur du point du future pour NQ/ES (20 $
    sur NQ, 50 sur ES), sans quoi primes et expositions ne seraient pas
    comparables d'un marché à l'autre. Pour un future : celle lue chez le
    courtier (`futopt.get_multiplier`, mise en cache) si elle est connue,
    sinon la spécification du contrat (`FUTURE_POINT_VALUE`).

    ⚠️ Jamais de 100 par défaut pour un future : jusqu'au 10/10/2026, un cache
    vide (démarrage de la capture, ou capture séparée sans moteur, qui ne
    collecte aucune chaîne) faisait retomber NQ sur 100 au lieu de 20 (×5) et
    ES sur 100 au lieu de 50 (×2). Un produit inconnu renvoie None : l'appelant
    n'en calcule aucune exposition en dollars (cf. `ingest_print`).
    """
    return multiplier_info(symbol)[0]


def resolve_future_multiplier(symbol: str, access_token: str) -> float | None:
    """Lit chez le courtier la valeur du point du future (mise en cache pour
    `multiplier_of`) dès la construction de l'univers, avant le premier print.
    En cas d'échec réseau, la spécification du contrat sert de repli ; un écart
    entre les deux est journalisé (il signalerait un mauvais contrat)."""
    from . import futopt
    try:
        live = futopt.get_multiplier(symbol, access_token)
    except Exception as exc:  # noqa: BLE001 — le repli sur la spécification suffit
        live = None
        log.warning("%s : valeur du point introuvable chez le courtier (%s) — "
                    "spécification du contrat utilisée", symbol, exc)
    else:
        if not live:
            log.warning("%s : le courtier n'a renvoyé aucune valeur du point — "
                        "spécification du contrat utilisée", symbol)
    ref = FUTURE_POINT_VALUE.get(symbol)
    if live and ref and abs(live - ref) > 1e-9:
        log.warning("%s : valeur du point courtier %.2f ≠ spécification %.2f — "
                    "valeur courtier retenue", symbol, live, ref)
    mult, source = multiplier_info(symbol)
    # ligne à chercher dans capture.log pour vérifier le démarrage
    log.info("%s : valeur du point des options %s $ (%s)", symbol,
             f"{mult:g}" if mult else "inconnue", source or "aucune source")
    return mult


def build_index_universe(symbol: str, spot: float, access_token: str,
                         window: float = STRIKE_WINDOW,
                         max_expiries: int = MAX_EXPIRIES) -> list[str]:
    """Symboles streamer à suivre pour un indice ou un ETF (SPX, NDX, SPY, QQQ)."""
    r = requests.get(INDEX_CHAIN_URL.format(symbol=symbol),
                     headers={"Authorization": f"Bearer {access_token}"}, timeout=90)
    r.raise_for_status()
    lo, hi = spot * (1 - window), spot * (1 + window)
    out: list[str] = []
    for item in r.json()["data"]["items"]:
        for exp in item.get("expirations", [])[:max_expiries]:
            for st in exp.get("strikes", []):
                if not lo <= float(st["strike-price"]) <= hi:
                    continue
                for key in ("call-streamer-symbol", "put-streamer-symbol"):
                    if st.get(key):
                        out.append(st[key])
    return out


def build_future_universe(code: str, spot: float, access_token: str,
                          window: float = STRIKE_WINDOW,
                          max_days: int = 5) -> list[str]:
    """Symboles streamer à suivre pour une option sur future (NQ, ES)."""
    from .futopt import fetch_chain_instruments, filter_chain
    chain = fetch_chain_instruments(code, access_token)
    if not chain.empty:
        # semaine de roll : `spot` est celui du contrat affiché, les strikes ceux
        # du contrat livré (cf. gex/contracts.py)
        from . import contracts
        active = contracts.table(code, access_token)["active"]
        chain["strike"] *= chain["underlying_symbol"].map(
            lambda u: (contracts.stored_ratio(code, u, active) or 1.0) if u else 1.0)
    chain = filter_chain(chain, spot, window, max_days)
    return chain["streamer_symbol"].tolist() if not chain.empty else []


@dataclass
class FlowTape:
    """Collecteur de prints signés, agrégés en barres d'une minute.

    Une seule connexion dxLink pour tous les sous-jacents suivis : ~500
    souscriptions au total, très en dessous du seuil de rejet, et cela évite
    de multiplier les sessions pour rien.
    """
    bars: dict[str, FlowBar] = field(default_factory=dict)      # symbole -> barre courante
    done: list[tuple[str, FlowBar]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    _by_stream: dict[str, str] = field(default_factory=dict)    # streamer -> sous-jacent
    # delta courant par contrat, alimenté par l'événement Greeks du MÊME flux.
    # Pris chez dxFeed plutôt que recalculé : ici on veut le delta au moment
    # exact du print, pas celui d'un snapshot de chaîne vieux de 15 minutes.
    # (Le GEX, lui, reste sur du Black-Scholes maison — cf. futopt : c'est un
    # historique cohérent qu'on y construit, pas une mesure instantanée.)
    _delta: dict[str, float] = field(default_factory=dict)
    _gamma: dict[str, float] = field(default_factory=dict)
    # spot par sous-jacent, figé à la construction de l'univers : il sert à
    # convertir un delta en dollars de sous-jacent. Une dérive intra-session
    # de quelques dixièmes de pour cent ne change pas la lecture d'un flux
    # cumulé, et le rafraîchir à chaque print coûterait un verrou par message.
    _spot: dict[str, float] = field(default_factory=dict)
    # Transactions récentes par sous-jacent (tampon circulaire) pour le Tape.
    # Distinct de l'agrégation en barres : ici on garde le détail par print,
    # là on cumule. Volatil, jamais persisté.
    _prints: dict[str, deque] = field(default_factory=dict)
    # pression de couverture par seconde (tampon d'affichage du mode « live »)
    _secs: dict[str, deque] = field(default_factory=dict)
    # et par PRINT : (epoch, pression) — alimente la courbe live, mise à jour à
    # chaque transaction plutôt qu'à la seconde
    _pts: dict[str, deque] = field(default_factory=dict)
    # compteurs cumulés d'éléments ajoutés (jamais remis à zéro) : le process
    # capture s'en sert pour n'envoyer aux abonnés que ce qui est NOUVEAU
    # prints BRUTS en attente d'écriture disque (cf. drain_raw / scheduler.flush_optprints)
    _raw: list = field(default_factory=list)
    _seq_prints: dict[str, int] = field(default_factory=dict)
    _seq_pts: dict[str, int] = field(default_factory=dict)
    # spot autour duquel la fenêtre de souscription courante a été centrée. On
    # y compare le spot LIVE pour décider d'un recentrage : `_spot` peut être
    # figé au spot de construction, `_center` l'est délibérément — c'est le
    # point de référence de la fenêtre, pas une estimation du prix courant.
    _center: dict[str, float] = field(default_factory=dict)
    # Contrats échangés par contrat (streamer) depuis le début de la séance
    # CME en cours (bascule à 18h00 ET), tous prints confondus : complète le
    # volume des salves de chaîne entre deux collectes (cf. futopt.reprice_native).
    _vol: dict[str, float] = field(default_factory=dict)
    _vol_day: str = ""
    _vol_seq: int = 0
    _vol_changed: dict[str, int] = field(default_factory=dict)
    # prints dont le multiplicateur est inconnu (cf. multiplier_of)
    _unpriced: dict[str, int] = field(default_factory=dict)
    _started: bool = False
    _state: str = "off"

    def _drifted(self) -> str | None:
        """Nom du premier sous-jacent dont le spot live a trop dérivé de son
        centre, ou None. Compare au spot temps réel de `rtquote.QUOTES`, déjà
        abonné à tous les sous-jacents suivis — aucun appel réseau ajouté.
        """
        seuil = STRIKE_WINDOW * RECENTER_FRACTION
        with self.lock:
            centres = dict(self._center)
        for symbol, centre in centres.items():
            live = QUOTES.price(symbol)
            if live and centre and abs(live - centre) / centre > seuil:
                return symbol
        return None

    def ingest_print(self, item: dict, now: float) -> None:
        """Range un print dans la barre de sa minute.

        Public (et non préfixé) parce que c'est LE point testable du module :
        toute la logique de signe, d'exclusion des combos et de pondération
        par la taille tient ici, sans réseau.
        """
        stream = item.get("eventSymbol")
        symbol = self._by_stream.get(stream)
        if symbol is None:
            return
        size = item.get("size")
        price = item.get("price")
        if not isinstance(size, (int, float)) or size != size or size <= 0:
            return

        minute = int(now // 60) * 60
        with self.lock:
            self._count_volume(stream, float(size), now)
            bar = self.bars.get(symbol)
            if bar is None:
                self.bars[symbol] = bar = FlowBar(minute)
            elif bar.minute != minute:
                self.done.append((symbol, bar))
                self.bars[symbol] = bar = FlowBar(minute)

            bar.prints += 1
            size = float(size)

            # Brut : CHAQUE print, avant tout filtre (combos et agresseur inconnu
            # compris), pour pouvoir tout reconstruire après coup.
            self._record_raw(symbol, stream, item, price, size, now)

            # Tape : on garde la transaction TELLE QUELLE avant tout filtrage
            # d'agrégation — combos et côté indéterminé compris, marqués pour
            # que le lecteur les voie plutôt qu'ils disparaissent en silence.
            self._record_print(symbol, stream, item, price, size, now)

            # Notionnel brut : avant les filtres ci-dessous, il compte tout.
            gross_mult, gross_spot = multiplier_of(symbol), self._spot.get(symbol)
            if gross_mult is not None and gross_spot:
                gross_typ = option_type_of(stream or "")
                if gross_typ == "C":
                    bar.notional_calls += size * gross_mult * gross_spot
                elif gross_typ == "P":
                    bar.notional_puts += size * gross_mult * gross_spot

            # Jambe de combo : comptée à part. La classer en directionnel
            # fausserait le flux net (cf. docstring du module).
            if item.get("spreadLeg"):
                bar.spread_contracts += size
                bar.spread_prints += 1
                return

            side = item.get("aggressorSide")
            if side == "BUY":
                sign = 1.0
            elif side == "SELL":
                sign = -1.0
            else:
                # Ni compté dans le net, ni passé sous silence : un flux dont
                # une part n'est pas classable doit pouvoir être audité.
                bar.undefined_prints += 1
                return

            # Tout ce qui suit est écrit du POINT DE VUE DEALER, comme le reste
            # du tableau (bandeau, GEX/DEX par strike, cadre de régime). C'est
            # ce qui garde une seule convention partout : un « + » veut dire la
            # même chose sur une courbe de flux et sur un graphe statique. Le
            # dealer prend le côté opposé du preneur, d'où les signes ci-dessous
            # — dérivés de sorte que la CONTRIBUTION PAR TYPE d'un print colle à
            # celle du contrat correspondant dans metrics.enrich (gex/dex).
            typ = option_type_of(stream or "")
            # signe-type du GEX : call +1, put −1 (dealers longs calls / courts
            # puts). Sans lui, calls et puts seraient indiscernables sur le
            # gamma, dont la valeur est toujours positive — exactement la raison
            # d'être du même flip dans metrics.enrich.
            type_sign = 1.0 if typ == "C" else -1.0 if typ == "P" else 0.0

            # Contrats signés en convention GEX : un call acheté monte, un put
            # acheté descend — comme les barres du graphe par strike.
            dealer_contracts = sign * type_sign * size
            bar.net_contracts += dealer_contracts
            if typ == "C":
                bar.net_calls += dealer_contracts
            elif typ == "P":
                bar.net_puts += dealer_contracts
            # bruts, hors convention : servent à retrouver le volume total
            if sign > 0:
                bar.buy_contracts += size
            else:
                bar.sell_contracts += size

            mult, mult_src = multiplier_info(symbol)
            if mult is None:
                # Multiplicateur introuvable : le print reste compté en
                # contrats (ci-dessus), mais aucune exposition en dollars n'est
                # calculée — mieux vaut un trou signalé qu'un montant faux.
                self._unpriced_print(symbol)
                return
            bar.mult, bar.mult_source = mult, mult_src
            # Prime encaissée par le dealer : + quand le preneur ACHÈTE (le
            # dealer vend et encaisse), − quand le preneur vend. En valeur
            # c'est la prime que paie le preneur, vue de l'autre côté.
            if isinstance(price, (int, float)) and price == price:
                bar.net_premium += sign * size * float(price) * mult

            # DELTA dealer = opposé du delta pris par le preneur. On vérifie
            # que le signe colle à la tuile DEX (metrics.enrich : dex = −δ·oi) :
            #   preneur achète un CALL (δ>0)  -> dealer court delta -> négatif,
            #   comme la contribution −δ_call d'un call à l'open interest ;
            #   preneur achète un PUT (δ<0)   -> dealer long delta  -> positif.
            # Positif = dealers longs delta, exactement comme « DEX net » > 0.
            delta = self._delta.get(stream)
            spot = self._spot.get(symbol)
            if delta is None or not spot:
                bar.no_delta_prints += 1
            else:
                bar.net_delta += -sign * size * delta * mult * spot
                bar.delta_prints += 1
                # pression de couverture = delta PRIS par le preneur (l'opposé du
                # delta dealer ci-dessus), rangée par type et par sens
                hedge = sign * size * delta * mult * spot
                if typ == "C":
                    if sign > 0:
                        bar.hedge_call_buy += hedge
                    else:
                        bar.hedge_call_sell += hedge
                elif typ == "P":
                    if sign > 0:
                        bar.hedge_put_buy += hedge
                    else:
                        bar.hedge_put_sell += hedge
                self._record_second(symbol, typ, sign, hedge, now)

            # Gamma signé, à l'échelle du GEX ($ par 1 % de move). Même signe-
            # type que metrics.enrich (call +, put −) : un call acheté ajoute du
            # gamma positif, un put acheté du négatif — exactement comme les
            # barres du graphe GEX par strike. Le gamma d'une option étant
            # toujours positif, c'est ce flip qui rend calls et puts lisibles au
            # lieu de les empiler tous du même côté.
            gamma = self._gamma.get(stream)
            if gamma is not None and spot and type_sign:
                g = gex_dollars(sign * type_sign, gamma, size, mult, spot)
                bar.net_gamma += g
                if typ == "C":
                    bar.net_gamma_calls += g
                elif typ == "P":
                    bar.net_gamma_puts += g

    def _unpriced_print(self, symbol: str) -> None:
        """Print sans multiplicateur connu (appelé sous `self.lock`) : compté,
        et signalé une fois par sous-jacent dans le journal."""
        n = self._unpriced.get(symbol, 0) + 1
        self._unpriced[symbol] = n
        if n == 1:
            log.warning("%s : multiplicateur du contrat inconnu — prints comptés en "
                        "contrats, sans exposition en dollars", symbol)

    def unpriced_prints(self) -> dict[str, int]:
        """Prints ignorés pour le calcul en dollars, par sous-jacent (diagnostic)."""
        with self.lock:
            return dict(self._unpriced)

    def _count_volume(self, stream: str, size: float, now: float) -> None:
        """Cumul de séance par contrat (appelé sous `self.lock`)."""
        from .tickcapture import _session_day
        day = _session_day(now)
        if day != self._vol_day:
            self._vol_day = day
            self._vol = {}
            self._vol_changed = {}
        self._vol[stream] = self._vol.get(stream, 0.0) + size
        self._vol_seq += 1
        self._vol_changed[stream] = self._vol_seq

    def contract_volumes(self) -> dict[str, float]:
        """streamer -> contrats échangés depuis le début de la séance."""
        with self.lock:
            return dict(self._vol)

    def _record_print(self, symbol: str, stream: str, item: dict,
                      price, size: float, now: float) -> None:
        """Ajoute une transaction au tampon du Tape (appelé sous `self.lock`).

        `notional` = prix × taille × multiplicateur : le vrai poids d'un print
        en dollars, qui permet de classer les blocs autrement que par le seul
        nombre de contrats (10 lots à 50 $ pèsent plus que 40 lots à 2 $).
        """
        side = item.get("aggressorSide")
        px = float(price) if isinstance(price, (int, float)) and price == price else None
        mult = multiplier_of(symbol)
        notional = (px * size * mult) if px is not None and mult is not None else None
        buf = self._prints.get(symbol)
        if buf is None:
            buf = self._prints[symbol] = deque(maxlen=PRINT_BUFFER)
        buf.append({
            "t": now,
            "symbol": symbol,
            "strike": strike_of(stream or ""),
            "type": option_type_of(stream or ""),
            "price": px,
            "size": size,
            "side": side if side in ("BUY", "SELL") else "?",
            "notional": notional,
            "combo": bool(item.get("spreadLeg")),
        })
        self._seq_prints[symbol] = self._seq_prints.get(symbol, 0) + 1

    def recent_prints(self, symbol: str, min_size: float = 0.0,
                      include_combos: bool = True, limit: int = 60) -> list[dict]:
        """Dernières transactions d'un sous-jacent, les plus récentes d'abord.

        `min_size` isole les blocs (le firehose est illisible sans filtre) ;
        `include_combos=False` masque les jambes de combos, qui ne sont pas
        directionnelles. Renvoie une COPIE — l'appelant (un callback Dash)
        n'accède jamais au tampon vivant.
        """
        with self.lock:
            buf = list(self._prints.get(symbol, ()))
        out = []
        for rec in reversed(buf):
            if rec["size"] < min_size:
                continue
            if rec["combo"] and not include_combos:
                continue
            out.append(dict(rec))
            if len(out) >= limit:
                break
        return out

    def ingest_greeks(self, item: dict) -> None:
        """Mémorise delta ET gamma courants d'un contrat (événement Greeks).

        Les deux arrivent dans le MÊME message : ne prendre que le delta
        revenait à jeter le gamma pour le recalculer ailleurs, ou à laisser le
        gamma échangé sur le proxy CBOE délayé faute de mieux.
        """
        stream = item.get("eventSymbol")
        if stream not in self._by_stream:
            return
        for champ, cible in (("delta", self._delta), ("gamma", self._gamma)):
            v = item.get(champ)
            if isinstance(v, (int, float)) and v == v:
                cible[stream] = float(v)

    def drain_bars(self, flush: bool = False) -> list[tuple[str, FlowBar]]:
        """Retire et renvoie les barres achevées.

        `flush` force la sortie des barres en cours — réservé à l'arrêt, où
        perdre la minute courante serait dommage.
        """
        with self.lock:
            out = self.done
            self.done = []
            if flush:
                out += list(self.bars.items())
                self.bars = {}
        return out

    SECONDS_KEPT = 600      # fenêtre gardée en mémoire pour le mode « live » (10 min)

    def _record_second(self, symbol: str, typ: str | None, sign: float,
                       hedge: float, now: float) -> None:
        """Cumule la pression de couverture dans la SECONDE du print (appelé sous
        `self.lock`). Volatil, jamais persisté : c'est un tampon d'affichage,
        les barres d'une minute restent la référence écrite sur disque."""
        if typ not in ("C", "P"):
            return
        idx = (0 if sign > 0 else 3) if typ == "C" else (2 if sign > 0 else 1)
        q = self._secs.setdefault(symbol, deque())
        sec = int(now)
        if not q or q[-1][0] != sec:
            q.append([sec, 0.0, 0.0, 0.0, 0.0])
        q[-1][1 + idx] += hedge
        while q and q[0][0] < sec - self.SECONDS_KEPT:
            q.popleft()
        p = self._pts.setdefault(symbol, deque())
        p.append((now, hedge, idx))
        self._seq_pts[symbol] = self._seq_pts.get(symbol, 0) + 1
        while p and p[0][0] < now - self.SECONDS_KEPT:
            p.popleft()

    def live_points(self, symbol: str, window_s: int = 300,
                    now: float | None = None) -> list[tuple[float, float, int]]:
        """(epoch, pression de couverture, catégorie) de CHAQUE print des
        `window_s` dernières secondes, du plus ancien au plus récent. Catégorie =
        rang dans HEDGE_COLS : 0 calls achetés, 1 puts vendus, 2 puts achetés,
        3 calls vendus."""
        now = time.time() if now is None else now
        with self.lock:
            return [p for p in self._pts.get(symbol, ()) if p[0] >= now - window_s]

    def live_seconds(self, symbol: str, window_s: int = 300,
                     now: float | None = None) -> list[dict]:
        """Pression de couverture PAR SECONDE sur les `window_s` dernières
        secondes, une entrée par seconde (les secondes sans print à zéro pour
        que l'axe défile régulièrement). Ordre des champs = HEDGE_COLS."""
        now = time.time() if now is None else now
        end = int(now)
        start = end - window_s + 1
        with self.lock:
            by_sec = {r[0]: r for r in self._secs.get(symbol, ()) if r[0] >= start}
        out = []
        for s in range(start, end + 1):
            r = by_sec.get(s)
            out.append({"t": s, "hedge_call_buy": r[1] if r else 0.0,
                        "hedge_put_sell": r[2] if r else 0.0,
                        "hedge_put_buy": r[3] if r else 0.0,
                        "hedge_call_sell": r[4] if r else 0.0})
        return out

    RAW_MAX = 500_000        # garde-fou mémoire si l'écriture disque prend du retard

    def _record_raw(self, symbol: str, stream: str, item: dict, price,
                    size: float, now: float) -> None:
        """Ajoute le print brut au tampon d'écriture (appelé sous `self.lock`).

        On garde ce que le flux donne (heure d'échange, cotation bid/ask au
        moment du print, côté agresseur, jambe de spread, conditions de vente,
        type NEW/CORRECTION/CANCEL) ET le contexte que rien ne permettra de
        retrouver après coup : delta/gamma du contrat et spot du sous-jacent
        AU MOMENT du print. C'est ce qui rend la pression de couverture
        reconstruisible à l'identique."""
        if len(self._raw) >= self.RAW_MAX:
            return
        exch = item.get("time")
        ts = exch / 1000.0 if isinstance(exch, (int, float)) and exch == exch else now

        def num(v):
            return float(v) if isinstance(v, (int, float)) and v == v else None

        self._raw.append({
            "ts": float(ts), "ts_recv": float(now), "symbol": symbol,
            "contract": stream, "price": num(price), "size": float(size),
            "bid": num(item.get("bidPrice")), "ask": num(item.get("askPrice")),
            "side": item.get("aggressorSide") or None,
            "spread": bool(item.get("spreadLeg")),
            "exch": item.get("exchangeCode") or None,
            "cond": item.get("exchangeSaleConditions") or None,
            "ttype": item.get("type") or None,
            "delta": self._delta.get(stream), "gamma": self._gamma.get(stream),
            "und": num(QUOTES.price(symbol)),
            "source": "dxfeed",
        })

    def drain_raw(self) -> list[dict]:
        """Récupère et vide le tampon des prints bruts (swap sous verrou)."""
        with self.lock:
            out, self._raw = self._raw, []
        return out

    SNAPSHOT_PRINTS = 1500      # prints envoyés à un abonné qui se (re)connecte

    def export_delta(self, marks: dict | None) -> tuple[dict, dict]:
        """(charge utile, nouvelles marques) pour un abonné du process capture.

        `marks=None` : instantané (tout ce que le tampon contient d'utile pour
        reconstruire l'affichage : derniers prints, points de la fenêtre live,
        barres en cours). Ensuite `marks` (renvoyées par l'appel précédent) ne
        laisse passer que le NOUVEAU. Aucune donnée n'est rejouée deux fois."""
        snap = marks is None
        mp = {} if snap else marks.get("prints", {})
        mt = {} if snap else marks.get("pts", {})
        prints, pts = {}, {}
        with self.lock:
            symbols = set(self._prints) | set(self._pts) | set(self.bars) | {
                s for s, _ in self.done}
            for s in symbols:
                buf = self._prints.get(s, ())
                n = (min(len(buf), self.SNAPSHOT_PRINTS) if snap
                     else min(len(buf), self._seq_prints.get(s, 0) - mp.get(s, 0)))
                if n > 0:
                    prints[s] = [dict(buf[i]) for i in range(len(buf) - n, len(buf))]
                q = self._pts.get(s, ())
                m = (len(q) if snap
                     else min(len(q), self._seq_pts.get(s, 0) - mt.get(s, 0)))
                if m > 0:
                    pts[s] = [list(q[i]) for i in range(len(q) - m, len(q))]
            mv = -1 if snap else marks.get("vol", -1)
            vol = {k: v for k, v in self._vol.items()
                   if snap or self._vol_changed.get(k, 0) > mv}
            vol_day = self._vol_day
            new_marks = {"prints": dict(self._seq_prints), "pts": dict(self._seq_pts),
                         "vol": self._vol_seq}
        rows = {}
        for s in symbols:
            rows[s] = [{**r, "timestamp": r["timestamp"].isoformat()}
                       for r in self.live_rows(s)]
        state, n = self.status()
        return ({"snapshot": snap, "prints": prints, "pts": pts, "rows": rows,
                 "status": [state, n], "vol": vol, "vol_day": vol_day}, new_marks)

    def live_rows(self, symbol: str) -> list[dict]:
        """Barres de `symbol` pas encore écrites sur disque : les achevées en
        attente de flush + la minute EN COURS. C'est ce qui rend le graphe de
        couverture vivant à la seconde près, sans attendre le prochain flush."""
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        with self.lock:
            bars = [b for s, b in self.done if s == symbol]
            cur = self.bars.get(symbol)
            if cur is not None:
                bars.append(cur)
            return [b.as_row(symbol, datetime.fromtimestamp(b.minute, tz=timezone.utc)
                             .astimezone(et).replace(tzinfo=None)) for b in bars]

    # ------------------------------------------------------------------
    # Flux
    # ------------------------------------------------------------------

    def status(self) -> tuple[str, int]:
        """(état, nombre de contrats suivis) — pour l'affichage."""
        return self._state, len(self._by_stream)

    def start(self) -> None:
        if self._started:
            return
        if not credentials_present():
            log.info("Order flow options désactivé (identifiants absents)")
            self._state = "off"
            return
        self._started = True
        self._state = "connecting"
        threading.Thread(target=self._run, name="flowtape", daemon=True).start()

    def _build_universe(self) -> dict[str, str]:
        """streamer -> sous-jacent, pour tous les marchés suivis.

        Un échec sur un sous-jacent ne prive pas les autres de flux : on
        journalise et on continue, plutôt que d'abandonner la session entière
        parce qu'un référentiel a répondu de travers.
        """
        from . import futopt, idxopt

        _, _, access = quote_token()
        out: dict[str, str] = {}
        spots: dict[str, float] = {}
        for symbol, kind in TRACKED.items():
            try:
                if kind == "future":
                    resolve_future_multiplier(symbol, access)
                    spot = futopt._reference_spot(symbol, access)
                    syms = (build_future_universe(symbol, spot, access)
                            if spot else [])
                else:
                    spot = idxopt.reference_spot(symbol)
                    syms = (build_index_universe(symbol, spot, access)
                            if spot else [])
                if spot:
                    spots[symbol] = float(spot)
                for s in syms:
                    out[s] = symbol
            except Exception:  # noqa: BLE001 — un marché muet n'en condamne pas six
                log.exception("%s : univers de flux indisponible", symbol)
        with self.lock:
            self._spot.update(spots)
            # le centre est REMPLACÉ (pas mis à jour) : c'est le référentiel de
            # la fenêtre qu'on vient de construire, pas un cumul historique
            self._center = dict(spots)
        return out

    def _run(self) -> None:
        backoff = BACKOFF_START
        while True:
            try:
                asyncio.run(self._session())
                backoff = BACKOFF_START
            except Exception as exc:  # noqa: BLE001 — le flux doit survivre à tout
                self._state = "disconnected"
                log.warning("Order flow options interrompu (%s) — reprise dans %.0f s",
                            exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)

    async def _session(self) -> None:
        """Une session : univers, souscription unique, puis écoute.

        La session se termine d'elle-même au bout de `UNIVERSE_REFRESH_S` pour
        que `_run` la relance avec un univers reconstruit — le spot dérive et
        les échéances roulent. On reconnecte plutôt que d'ajouter des
        souscriptions à un canal ouvert : sur dxLink, un ajout tardif n'est pas
        fiable (cf. futopt._collect_one).
        """
        import websockets

        token, url, _ = quote_token()
        universe = self._build_universe()
        if not universe:
            self._state = "degraded"
            raise RuntimeError("aucun contrat à suivre")
        with self.lock:
            self._by_stream = universe

        # ping_interval/ping_timeout : cf. le même correctif sur tickcapture.py
        # (2026-09-29) — sans eux, une coupure réseau sans trame de fermeture
        # propre laisse le websocket « zombie » indéfiniment, sans jamais
        # déclencher la boucle de reprise. Corrigé ici par précaution, avant
        # qu'un incident réel ne le révèle (comme sur tickcapture.py).
        async with websockets.connect(url, max_size=2 ** 24,
                                      ping_interval=20, ping_timeout=20) as ws:
            async def send(m):
                await ws.send(json.dumps(m))

            await send({"type": "SETUP", "channel": 0, "version": "0.1-flow",
                        "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
            auth_sent = False
            # cf. rtquote._session : FEED_CONFIG est renvoyé à chaque évolution
            # de la configuration, réexpédier la salve fait rejeter la session
            subscribed = False
            deadline = time.monotonic() + UNIVERSE_REFRESH_S
            next_drift_check = time.monotonic() + DRIFT_CHECK_S

            async for raw in ws:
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
                    # aggregationPeriod 0 : on veut CHAQUE transaction, pas un
                    # échantillon — c'est la matière même du signal
                    await send({"type": "FEED_SETUP", "channel": 1,
                                "acceptAggregationPeriod": 0.0,
                                "acceptDataFormat": "FULL"})
                elif typ == "FEED_CONFIG" and not subscribed:
                    subscribed = True
                    # Greeks en plus des prints : le delta doit être celui du
                    # MOMENT de la transaction, pas celui d'un snapshot de
                    # chaîne vieux de plusieurs minutes.
                    await send({"type": "FEED_SUBSCRIPTION", "channel": 1,
                                "add": [{"type": e, "symbol": s}
                                        for s in universe
                                        for e in ("TimeAndSale", "Greeks")]})
                    self._state = "connected"
                    log.info("Order flow options actif — %d contrats sur %s",
                             len(universe), ", ".join(TRACKED))
                elif typ == "KEEPALIVE":
                    await send({"type": "KEEPALIVE", "channel": 0})
                elif typ == "ERROR":
                    log.warning("dxFeed ERROR (order flow) : %s", str(m)[:200])
                elif typ == "FEED_DATA":
                    now = time.time()
                    for item in m.get("data") or []:
                        if not isinstance(item, dict):
                            continue
                        etype = item.get("eventType")
                        if etype == "Greeks":
                            self.ingest_greeks(item)
                        elif etype == "TimeAndSale":
                            self.ingest_print(item, now)

                now_mono = time.monotonic()
                if now_mono > deadline:
                    log.info("Order flow : renouvellement périodique de l'univers")
                    return
                # Recentrage anticipé : ne se vérifie qu'après souscription (le
                # centre n'a de sens qu'une fois la fenêtre en place) et au plus
                # une fois toutes les DRIFT_CHECK_S.
                if subscribed and now_mono > next_drift_check:
                    next_drift_check = now_mono + DRIFT_CHECK_S
                    derive = self._drifted()
                    if derive is not None:
                        log.info("Order flow : %s a dérivé hors fenêtre — "
                                 "recentrage de l'univers", derive)
                        return


TAPE = FlowTape()
