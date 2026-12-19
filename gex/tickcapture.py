"""Capture TICK-PAR-TICK CONTINUE des futures NQ et ES — la totale, en
permanence sur toute la session (dimanche 18h ET → vendredi 17h ET).

Pourquoi une session dxLink DÉDIÉE, et non un tap sur le flux du dashboard :
le flux temps réel (`rtquote.QUOTES`) s'abonne à `Quote`/`Trade`, deux
événements CONFLATÉS — dxFeed n'y livre qu'un échantillon (~1 print toutes
les quelques secondes), suffisant pour un spot d'affichage mais pas pour
rejouer une séquence à la seconde. `TimeAndSale`, lui, livre CHAQUE
transaction, avec sa taille. On ouvre donc notre propre connexion, on
s'abonne à `TimeAndSale` sur NQ et ES, et on écoute en continu — sans jamais
toucher `QUOTES`, pour que le dashboard reste en direct quoi qu'il arrive ici.

Pour chaque future, on suit le contrat ACTIF **et le SUIVANT** : la série
continue bascule AU VOLUME (comme le `NQ.v.0` de Databento), ce qui suppose de
pouvoir comparer les deux. Seul le contrat dominant est écrit sur disque ; le
choix de la séance est figé d'après le volume de la veille (cf. gex/roll).

Ce qu'on garde : TOUT le brut du print, sans rien jeter — `ts` (epoch s, heure
d'échange), `price`, `volume`, `bid`, `ask`, `side` (côté agresseur),
`ts_recv` (heure de réception locale, pour mesurer la latence), `source`, et
depuis le 2026-09-28 les TAILLES affichées au meilleur bid / ask
(`bid_size`, `ask_size`, plus l'état précédent `prev_*`), tirées de l'événement
`Quote` : un print plus gros que la taille affichée est un indice de quantité
cachée (iceberg). Absentes des fichiers antérieurs (NaN).
Le socle `ts/price/volume/source` est aligné sur le jeu de référence
`ticks_full` (Databento), donc la capture reste DIRECTEMENT exploitable par le
backtest ; `bid/ask/side` sont un SURENSEMBLE (colonnes en plus, ignorées par
qui n'en veut pas). On les garde parce qu'un moteur de test qui évolue pourrait
en avoir besoin un jour (ex. classer les prints par l'agresseur) : c'est la
seule donnée non reconstituable — ni CBOE ni le feed courtier ne rejouent un
historique tick-par-tick (le courtier n'expose l'historique qu'en bougies
`Candle`). Un tick non capté est perdu pour toujours : d'où « brut conservé,
jamais recalculé ».

Débit : la session tourne ~23h/j, 5j/7, à quelques centaines de prints/s en
séance. On agrège en mémoire et le scheduler vide toutes les 60 s vers le
parquet JOURNALIER de la séance (cf. scheduler.flush_ticks) : le buffer ne
porte jamais plus d'une minute de flux.

La session se RECYCLE périodiquement (reconnexion) pour reconstruire l'univers :
les contrats roulent chaque trimestre, et une reconnexion propre vaut mieux
qu'un canal ouvert depuis des jours.

⚠️ Licence : données courtier, usage personnel, non redistribuables. Écrit
avec `source="dxfeed"`, ce qui exclut ces fichiers de l'export (cf.
gex/export.py). Sans identifiants, ce module ne démarre pas.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .metrics import ET
from .rtquote import (
    BACKOFF_MAX,
    BACKOFF_START,
    _env,
    credentials_present,
    quote_token,
)

log = logging.getLogger(__name__)

# Fenêtre glissante gardée en mémoire pour la détection d'absorption en direct
# (cf. absorption_now / gex/iceberg.py) — distincte de `_buf`, qui lui est drainé
# et vidé toutes les 60 s vers le disque. Recalculer une salve sur 3 min de ticks
# coûte cher en pur Python (jusqu'à ~10k lignes sur ES) : on ne le refait donc
# qu'au plus toutes les ABSORPTION_RECOMPUTE_S, et on ne considère « fraîche »
# (digne d'allumer une pastille) qu'une salve achevée depuis moins de
# ABSORPTION_FRESH_S.
ICEBERG_WINDOW_S = 180.0
ABSORPTION_RECOMPUTE_S = 2.0


def _session_day(ts: float) -> str:
    """Séance CME (18:00 ET -> 16:59 ET le lendemain) contenant `ts` (epoch s),
    même convention que scheduler.flush_ticks : `date = (heure ET + 6h).date()`.
    L'ET est la seule référence stable (cf. scheduler.flush_ticks pour le
    piège du décalage Paris/ET hors des bascules DST synchronisées)."""
    return (datetime.fromtimestamp(ts, tz=UTC).astimezone(ET)
           + timedelta(hours=6)).strftime("%Y-%m-%d")


ABSORPTION_FRESH_S = 20.0

# Enregistrement de CHAQUE changement de cotation (meilleur bid / ask et tailles)
# du contrat actif, pour rejouer le premier niveau du carnet entre deux
# transactions (replay Squirrel X). Désactivé par défaut : GEX_QUOTE_RECORD=1.
QUOTE_COLUMNS = ("ts", "ts_exch", "bid", "bid_size", "ask", "ask_size")
# Plafond du tampon entre deux vidanges (60 s) : au-delà, les cotations sont
# abandonnées et comptées plutôt que de laisser gonfler la mémoire de la capture.
QUOTE_BUFFER_MAX = 2_000_000


def quote_recording_enabled() -> bool:
    return (_env("GEX_QUOTE_RECORD") or "").strip() == "1"

# Les deux futures suivis : le libellé sert de dossier de stockage
# (data/ticks/NQ) et de code produit pour résoudre les contrats (cf. gex/roll).
TRACKED_FUTURES: tuple[str, ...] = ("NQ", "ES")
# Ticks seuls : écrits dans data/ticks/<produit>, mêmes colonnes que NQ/ES, et
# servis par gex/ticksapi, sans aucune analyse (absorption, profil, bougies). GC
# et CL ont déjà leurs bougies via rtquote : celles de la capture les écriraient
# en double.
TICK_ONLY_FUTURES: tuple[str, ...] = ("MNQ", "MES", "MGC", "GC", "CL", "MCL")

# Futures d'indice trimestriels dont on garde le contrat sortant jusqu'à échéance,
# dans data/ticks_sortant/<produit> (cf. scheduler.flush_ticks).
OUTGOING_FUTURES: tuple[str, ...] = ("NQ", "ES", "MNQ", "MES")

# La session se recycle (reconnexion + reconstruction d'univers) à ce rythme :
# suffisant pour rattraper un roll de contrat le jour dit et repartir sur une
# connexion fraîche, sans reconnecter pour rien en pleine séance.
UNIVERSE_REFRESH_S = 30 * 60


@dataclass
class PriceBar:
    """Bougie 1 min construite depuis les VRAIES transactions (TimeAndSale),
    pas le flux Quote/Trade conflaté de rtquote.Bar — même forme pour rester
    consommable par scheduler._flush_bars sans changement."""
    minute: int          # epoch de la minute (secondes, tronquées)
    open: float
    high: float
    low: float
    close: float
    ticks: int = 1

    def update(self, px: float) -> None:
        self.high = max(self.high, px)
        self.low = min(self.low, px)
        self.close = px
        self.ticks += 1


class TickCapture:
    """Collecteur continu : une session dxLink dédiée qui bufferise chaque
    `TimeAndSale` de NQ/ES. Démarré une fois au boot ; le scheduler vide le
    buffer sur disque toutes les ~30 s (cf. flush_ticks). Sans identifiants,
    `start()` est sans effet."""

    def __init__(self, symbols: tuple[str, ...] = TRACKED_FUTURES + TICK_ONLY_FUTURES) -> None:
        self.symbols = tuple(symbols)
        # dernier résultat de roll.resolve_pair : repli si l'API refuse un appel
        self._pairs: dict[str, list[tuple[str, str]]] = {}
        self._buf: dict[str, dict[str, list[dict]]] = {}
        # ordre OFFICIEL des contrats par sous-jacent : [actif, suivant], tel que
        # le courtier les déclare. Sert de repli au choix de roll quand aucun
        # volume de la veille n'est connu (cf. roll.dominant) — un ordre déduit
        # du volume de la minute courante ne serait pas un repli fiable.
        self._order: dict[str, list[str]] = {}
        # contrat que le courtier vient de quitter, encore coté (cf. roll.resolve_outgoing)
        self._outgoing: dict[str, tuple[str, str] | None] = {}
        self._lock = threading.Lock()
        self._started = False
        self._state = "off"
        # Dernier état de cotation par contrat (événement Quote) : sert à ajouter
        # les TAILLES du meilleur bid / ask à chaque transaction (cf. quote/record).
        self._quotes: dict[str, dict] = {}
        # Dernier prix RÉELLEMENT échangé par sous-jacent (NQ/ES), à jour à chaque
        # print — c'est la seule source tick-accurate (TimeAndSale sans agrégation,
        # contrairement à rtquote.QUOTES qui est CONFLATÉ côté dxFeed). Exposé au
        # dashboard via capturebus pour le ticker de prix de la page /scalp.
        self._last: dict[str, float] = {}
        # Dernière transaction du contrat ACTIF de chaque produit suivi, y compris
        # ceux sans /scalp (MNQ, CL...) : (prix, taille, heure d'échange). Sert au
        # canal `quote:<PRODUIT>` de Squirrel X (cf. live_quote, gex/livequote.py).
        self._trade: dict[str, tuple[float, int, float]] = {}
        # Enregistrement des cotations (cf. QUOTE_COLUMNS) : tampon par produit,
        # contrat actif seulement ; `_active` = streamer du contrat actif -> produit.
        self._record_quotes = quote_recording_enabled()
        self._active: dict[str, str] = {}
        self._qbuf: dict[str, list[tuple]] = {}
        self._qcount = 0
        self._qdropped = 0
        # second test d'un excès, détecté en direct (cf. gex/secondtest.py) —
        # NQ seulement, comme l'étude ; remis à zéro au changement de séance
        self._second: dict[str, tuple[str, object]] = {}
        # Fenêtre glissante par sous-jacent (ICEBERG_WINDOW_S), pour la détection
        # d'absorption en direct — mêmes colonnes que les lignes écrites sur
        # disque (cf. record), directement consommables par gex.iceberg.
        self._recent: dict[str, deque] = {}
        self._absorb_cache: dict[str, tuple[float, list]] = {}
        # Volume profile de LA SÉANCE (cf. gex.iceberg.update_profile/hvl_levels) :
        # {"session": "YYYY-MM-DD" (séance CME, cf. _session_day), "levels": {...}}
        # par symbole, remis à zéro au changement de séance. Contrairement à
        # `_recent`, ceci n'oublie jamais rien avant le prochain reset.
        self._vp: dict[str, dict] = {}
        # Bougies 1 min construites depuis les VRAIES transactions (cf. record,
        # PriceBar) — remplace, pour NQ/ES, les bougies de rtquote.QUOTES
        # (Quote/Trade CONFLATÉ côté dxFeed : quelques échantillons/minute,
        # capable de rater la vraie mèche ou la vraie clôture — constaté le
        # 2026-09-30, écart de 10 pts sur un plus bas face au flux Tradovate
        # réel). _price_bar : minute en cours par symbole ; _done_price_bars :
        # achevées, en attente du prochain drain_price_bars.
        self._price_bar: dict[str, PriceBar] = {}
        self._done_price_bars: dict[str, list[PriceBar]] = {}

    def last_price(self, symbol: str) -> float | None:
        """Dernier prix échangé pour `symbol` ("NQ" ou "ES"), ou None."""
        with self._lock:
            return self._last.get(symbol)

    def live_quote(self, symbol: str) -> dict | None:
        """Meilleur bid / ask (avec tailles) et dernière transaction du contrat
        ACTIF de `symbol`, tels que reçus de dxFeed sans regroupement. None tant
        que ni cotation ni transaction ne sont arrivées."""
        with self._lock:
            pair = self._pairs.get(symbol)
            if not pair:
                return None
            streamer, code = pair[0]
            q, t = self._quotes.get(streamer), self._trade.get(symbol)
            if not q and not t:
                return None
            out: dict = {"contract": code}
            if q:
                out.update(bid=q["bid"], ask=q["ask"], bid_size=q["bid_size"], ask_size=q["ask_size"])
            if t:
                out.update(last=t[0], last_size=t[1], last_t=t[2])
            return out

    def recent_rows(self, symbol: str) -> list[dict]:
        """Copie des lignes des `ICEBERG_WINDOW_S` dernières secondes pour
        `symbol` — public : c'est le point testable de la détection d'absorption
        en direct, sans dépendre du minuteur de cache."""
        with self._lock:
            return list(self._recent.get(symbol, ()))

    def _absorption_flags(self, symbol: str, now: float) -> list:
        """Salves flaguées sur la fenêtre (cf. gex.iceberg), la plus ANCIENNE
        d'abord. Mise en cache `ABSORPTION_RECOMPUTE_S` — recalculer sur la
        fenêtre à chaque appel serait trop coûteux, cette méthode étant lue à
        chaque envoi capturebus, ~4x/s. Base commune à `absorption_now`
        (la plus fraîche, pour le clignotement) et `absorption_recent` (les
        derniers niveaux, affichés en permanence)."""
        with self._lock:
            cached = self._absorb_cache.get(symbol)
        if cached and now - cached[0] < ABSORPTION_RECOMPUTE_S:
            return cached[1]
        rows = self.recent_rows(symbol)
        flags = []
        if rows:
            import pandas as pd

            from . import iceberg as ib
            # vectorisé (gex.iceberg.detect_absorptions) : quelques ms sur la
            # fenêtre, au lieu d'une boucle Python par tick toutes les 2 s
            flags = list(ib.detect_absorptions(pd.DataFrame(rows), symbol).itertuples())
        with self._lock:
            self._absorb_cache[symbol] = (now, flags)
        return flags

    def _sweep_dict(self, f, symbol: str) -> dict:
        """`hvl` : le niveau HVL de séance le plus proche (cf. gex.iceberg.hvl_near),
        None si aucun — CONFIRMATION, pas une condition pour afficher la salve."""
        from . import iceberg as ib
        hvl = ib.hvl_near(self.session_profile(symbol), f.price, symbol)
        return {"side": f.side, "price": f.price,
               "ratio": round(f.ratio, 1) if f.ratio else None,
               "total": f.total_size, "n_prints": f.n_prints, "ts": f.end_ts,
               "hvl": hvl}

    def absorption_now(self, symbol: str, now: float | None = None) -> dict | None:
        """Salve d'absorption la plus marquée, ACHEVÉE depuis moins de
        `ABSORPTION_FRESH_S` — ou None. C'est elle qui déclenche le clignotement."""
        now = time.time() if now is None else now
        fraiches = [f for f in self._absorption_flags(symbol, now)
                   if now - f.end_ts <= ABSORPTION_FRESH_S]
        if not fraiches:
            return None
        return self._sweep_dict(max(fraiches, key=lambda s: s.ratio or 0.0), symbol)

    def second_test(self, symbol: str, now: float | None = None) -> dict | None:
        """Dernier second test d'excès de la séance, s'il est frais (cf.
        gex/secondtest.py), ou None."""
        with self._lock:
            st = self._second.get(symbol)
            return st[1].current(now if now is not None else time.time()) if st else None

    def absorption_recent(self, symbol: str, limit: int = 3,
                          now: float | None = None) -> list[dict]:
        """Les `limit` dernières salves détectées sur la fenêtre (`ICEBERG_WINDOW_S`),
        la plus récente en premier — affichées en PERMANENCE (pas seulement tant
        que fraîches), pour garder une trace des derniers niveaux vus."""
        now = time.time() if now is None else now
        flags = self._absorption_flags(symbol, now)
        return [self._sweep_dict(f, symbol) for f in flags[-limit:][::-1]]

    def quote(self, item: dict, now: float | None = None) -> None:
        """Retient l'état de la cotation d'un contrat (bid/ask, tailles).

        On garde AUSSI l'état précédent des tailles : une transaction et la mise
        à jour de cotation qu'elle provoque arrivent dans un ordre non garanti.
        Si la cotation « après » précède le print, la taille affichée AVANT la
        transaction est dans `prev_*` ; sinon elle est dans les tailles courantes.
        C'est cette taille visible qui permet de juger un print trop gros pour ce
        qui était affiché (indice de quantité cachée, cf. détection d'iceberg)."""
        sym = item.get("eventSymbol")
        if not sym:
            return
        cur = {"bid": _num(item.get("bidPrice")), "bid_size": _num(item.get("bidSize")),
               "ask": _num(item.get("askPrice")), "ask_size": _num(item.get("askSize"))}
        with self._lock:
            old = self._quotes.get(sym)
            if old is None:
                cur.update(prev_bid_size=None, prev_ask_size=None)
            elif (old["bid"], old["bid_size"], old["ask"], old["ask_size"]) == (
                    cur["bid"], cur["bid_size"], cur["ask"], cur["ask_size"]):
                return                                    # doublon : rien ne change
            else:
                cur.update(prev_bid_size=old["bid_size"], prev_ask_size=old["ask_size"])
            self._quotes[sym] = cur
            if self._record_quotes:
                symbol = self._active.get(sym)
                if symbol is None:
                    return
                if self._qcount >= QUOTE_BUFFER_MAX:
                    self._qdropped += 1
                    return
                exch = max((v for k in ("time", "bidTime", "askTime")
                            if isinstance(v := item.get(k), (int, float)) and v == v and v > 0),
                           default=None)
                self._qbuf.setdefault(symbol, []).append((
                    time.time() if now is None else float(now),
                    None if exch is None else exch / 1000.0,
                    cur["bid"], cur["bid_size"], cur["ask"], cur["ask_size"]))
                self._qcount += 1

    def drain_quotes(self) -> tuple[dict[str, list[tuple]], int]:
        """Récupère et vide le tampon des cotations : ({produit: lignes dans l'ordre
        de `QUOTE_COLUMNS`}, nombre de cotations abandonnées faute de place)."""
        with self._lock:
            out, self._qbuf = self._qbuf, {}
            dropped, self._qdropped, self._qcount = self._qdropped, 0, 0
        return out, dropped

    def contract_order(self, symbol: str) -> list[str]:
        """[contrat actif, contrat suivant] pour `symbol`, ordre du courtier."""
        with self._lock:
            return list(self._order.get(symbol, []))

    def outgoing(self, symbol: str) -> str | None:
        """Contrat quitté par le courtier mais encore capturé, ou None."""
        with self._lock:
            hit = self._outgoing.get(symbol)
        return hit[1] if hit else None

    # -- cycle de vie -----------------------------------------------------

    def start(self) -> None:
        """Lance le collecteur en tâche de fond (idempotent). Sans identifiants
        courtier, ne fait rien — le repli public délayé ~15 min n'a aucune
        valeur pour du tick-par-tick."""
        if self._started:
            return
        if not credentials_present():
            log.info("Capture tick continue désactivée (identifiants absents)")
            self._state = "off"
            return
        self._started = True
        self._state = "connecting"
        threading.Thread(target=self._run, name="tickcapture", daemon=True).start()

    def drain(self) -> dict[str, dict[str, list[dict]]]:
        """Récupère et vide le buffer, sous la forme {sous-jacent: {contrat:
        lignes}} (appelé par le scheduler pour écrire sur disque). Un swap sous
        verrou : la capture continue d'alimenter un buffer neuf pendant
        l'écriture."""
        with self._lock:
            out, self._buf = self._buf, {}
        return out

    # -- capture (chemin réseau) ------------------------------------------

    def record(self, universe: dict[str, tuple[str, str]], item: dict,
               now: float) -> None:
        """Range un print TimeAndSale dans le buffer, sous (sous-jacent,
        contrat). Public : c'est le point testable du module (mapping, filtrage,
        forme de ligne), sans réseau.

        `now` (réception locale) ne sert que de repli : on préfère l'heure
        d'ÉCHANGE (`time`, en ms) quand elle est présente — c'est elle qui fait
        foi pour rejouer une séquence."""
        entry = universe.get(item.get("eventSymbol"))
        if entry is None:
            return
        symbol, contract = entry
        price = item.get("price")
        if not isinstance(price, (int, float)) or price != price:
            return  # pas de prix exploitable (NaN inclus) -> ignoré
        exch = item.get("time")
        ts = exch / 1000.0 if isinstance(exch, (int, float)) and exch == exch else now
        row = {
            "ts": float(ts),
            "price": float(price),
            "volume": _vol(item.get("size")),
            "bid": _num(item.get("bidPrice")),
            "ask": _num(item.get("askPrice")),
            "side": item.get("aggressorSide") or None,
            # Heure de RECEPTION locale, a cote de l'heure d'echange. L'ecart
            # entre les deux EST la latence : en backtest le moteur agit a `ts`,
            # en live il ne voit le tick qu'a `ts_recv`. Sans cette colonne le
            # backtest suppose implicitement une latence nulle — biais
            # systematiquement optimiste, et non mesurable apres coup.
            "ts_recv": float(now),
            "source": "dxfeed",
        }
        with self._lock:
            q = self._quotes.get(item.get("eventSymbol")) or {}
            # tailles affichées au meilleur bid / ask : état courant de la cotation
            # et état précédent (cf. quote()). None tant qu'aucune cotation n'est
            # arrivée — jamais 0, qui voudrait dire « rien d'affiché ».
            row["bid_size"] = q.get("bid_size")
            row["ask_size"] = q.get("ask_size")
            row["prev_bid_size"] = q.get("prev_bid_size")
            row["prev_ask_size"] = q.get("prev_ask_size")
            # TOUJOURS bufferisé, même le contrat SUIVANT : c'est la comparaison
            # de volume des deux qui décide du dominant (cf. gex/roll), après coup.
            self._buf.setdefault(symbol, {}).setdefault(contract, []).append(row)
            active = self._order.get(symbol)
            if (not active or contract == active[0]) and row["side"] in ("BUY", "SELL"):
                self._trade[symbol] = (row["price"], row["volume"], row["ts"])
            if symbol in TICK_ONLY_FUTURES:
                return
            # ⚠️ Tout ce qui suit (spot affiché, absorption, volume profile,
            # bougie) est un agrégat PAR SOUS-JACENT, pas par contrat — il ne
            # doit voir que le contrat ACTIF déclaré par le courtier
            # (self._order[symbol][0]). Constaté le 2026-09-30 : un print du
            # contrat SUIVANT (largement moins liquide, prix pas comparable) a
            # fait bondir le high d'une bougie de ~370 pts en une seule ligne.
            # Avant la résolution de l'univers (self._order pas encore
            # renseigné), on n'exclut rien plutôt que de tout perdre.
            order = self._order.get(symbol)
            if order and contract != order[0]:
                return
            # fenêtre glissante pour la détection d'absorption en direct (indépendante
            # du contrat : le dominant peut changer au roll, la fenêtre reste continue)
            recent = self._recent.setdefault(symbol, deque())
            recent.append(row)
            cutoff = row["ts"] - ICEBERG_WINDOW_S
            while recent and recent[0]["ts"] < cutoff:
                recent.popleft()
            # volume profile de séance (cf. gex.iceberg.update_profile) : remis
            # à zéro au changement de séance CME, jamais sur la fenêtre glissante
            # — update_profile ignore déjà un côté indéterminé, rien à faire ici.
            from . import iceberg as ib
            session = _session_day(row["ts"])
            vp = self._vp.get(symbol)
            if vp is None or vp["session"] != session:
                vp = {"session": session, "levels": {}}
                self._vp[symbol] = vp
            ib.update_profile(vp["levels"], row["price"], row["side"],
                              row["volume"], symbol)
            # ⚠️ Spot affiché (_last) et bougie (_price_bar) : un print au côté
            # agresseur INDÉTERMINÉ (ex. "UNDEFINED" dxFeed, cf. side ci-dessus)
            # peut être un print aberrant — constaté le 2026-10-01, un seul print
            # à +150 pts du marché a fait exploser une bougie. Aucune plateforme
            # grand public n'affiche ce genre de tick : on l'ignore purement pour
            # ces deux agrégats, tout en le gardant dans `_buf` (brut jamais
            # altéré) et `_recent` (déjà filtré en aval par build_sweeps/
            # flag_absorption, qui excluent aussi un côté indéterminé).
            if row["side"] not in ("BUY", "SELL"):
                return
            self._last[symbol] = float(price)
            if symbol == "NQ":
                from .secondtest import SecondTestTracker
                st = self._second.get(symbol)
                if st is None or st[0] != session:
                    st = (session, SecondTestTracker())
                    self._second[symbol] = st
                st[1].feed(row["ts"], float(price))
            # bougie 1 min depuis les vraies transactions (cf. PriceBar)
            minute = int(row["ts"] // 60) * 60
            cur = self._price_bar.get(symbol)
            if cur is None:
                self._price_bar[symbol] = PriceBar(minute, row["price"], row["price"],
                                                   row["price"], row["price"])
            elif cur.minute == minute:
                cur.update(row["price"])
            else:
                self._done_price_bars.setdefault(symbol, []).append(cur)
                self._price_bar[symbol] = PriceBar(minute, row["price"], row["price"],
                                                   row["price"], row["price"])

    def drain_price_bars(self, flush: bool = False, now: float | None = None
                         ) -> list[tuple[str, PriceBar]]:
        """Retire et renvoie les bougies 1 min ACHEVÉES (cf. record, PriceBar).

        Même sémantique que `rtquote.RealtimeQuotes.drain_bars` : une bougie
        dont la minute est passée est close même si aucun tick n'est arrivé
        depuis (NQ/ES ne s'arrêtent jamais de coter en séance, mais `flush`
        sert à l'arrêt propre du process). Public : lu par
        `scheduler.flush_prices`, testable sans réseau."""
        current = int((now if now is not None else time.time()) // 60) * 60
        with self._lock:
            out: list[tuple[str, PriceBar]] = []
            for symbol, lst in self._done_price_bars.items():
                out.extend((symbol, b) for b in lst)
            self._done_price_bars.clear()
            for symbol in list(self._price_bar):
                if flush or self._price_bar[symbol].minute < current:
                    out.append((symbol, self._price_bar.pop(symbol)))
        return out

    def session_profile(self, symbol: str) -> dict[float, dict]:
        """Copie du volume profile de la séance CME en cours pour `symbol` —
        {palier: {vol, bid_vol, ask_vol}}. Public : point testable, aussi lu
        par capturebus pour les niveaux HVL relayés au dashboard."""
        with self._lock:
            vp = self._vp.get(symbol)
            return dict(vp["levels"]) if vp else {}

    def hvl_levels(self, symbol: str, **kwargs) -> list[dict]:
        """Niveaux HVL (fort volume + delta marqué) de la séance en cours pour
        `symbol` — cf. gex.iceberg.hvl_levels."""
        from . import iceberg as ib
        return ib.hvl_levels(self.session_profile(symbol), **kwargs)

    def _build_universe(self, access: str) -> dict[str, tuple[str, str]]:
        """streamer -> (libellé NQ/ES, code contrat), pour le contrat ACTIF ET
        le SUIVANT de chaque future suivi.

        Les deux sont nécessaires : la série continue bascule au VOLUME (cf.
        gex/roll), ce qui suppose de pouvoir comparer les deux contrats. Seul le
        dominant est écrit sur disque, mais les volumes des deux sont mesurés.

        Un future non résolu est OMIS, jamais rabattu sur le ticker action
        homonyme (« NQ »/« ES » sont aussi des actions — cf.
        rtquote.resolve_symbols)."""
        from . import roll
        out: dict[str, tuple[str, str]] = {}
        for label in self.symbols:
            try:
                pair = roll.resolve_pair(label, access)
                if pair:
                    self._pairs[label] = pair
            except Exception:  # noqa: BLE001 — un référentiel muet n'en condamne pas deux
                pair = self._pairs.get(label)
                if pair:
                    log.warning("Capture tick : contrats %s non résolus — derniers connus", label)
                else:
                    log.exception("Capture tick : contrats %s non résolus — exclu", label)
                    continue
            if not pair:
                log.warning("Capture tick : aucun contrat %s — exclu", label)
                continue
            for streamer, code in pair:
                out[streamer] = (label, code)
            with self._lock:
                self._order[label] = [code for _, code in pair]
                self._active = {s: l for s, l in self._active.items() if l != label}
                self._active[pair[0][0]] = label
            if label not in OUTGOING_FUTURES:
                continue
            try:
                leaving = roll.resolve_outgoing(label, access)
            except Exception:  # noqa: BLE001 — complément : jamais bloquant
                leaving = self._outgoing.get(label)
                log.warning("Capture tick : contrat sortant %s non résolu", label)
            with self._lock:
                self._outgoing[label] = leaving
            if leaving:
                out[leaving[0]] = (label, leaving[1])
        return out

    def _run(self) -> None:
        backoff = BACKOFF_START
        while True:
            try:
                asyncio.run(self._session())
                backoff = BACKOFF_START
            except Exception as exc:  # noqa: BLE001 — la capture doit survivre à tout
                self._state = "disconnected"
                log.warning("Capture tick interrompue (%s) — reprise dans %.0f s",
                            exc, backoff)
                time.sleep(backoff)
                backoff = min(backoff * 2, BACKOFF_MAX)

    async def _session(self) -> None:
        """Une session : résout l'univers, s'abonne à TimeAndSale, écoute
        jusqu'au recyclage périodique (reconnexion pour reconstruire l'univers).

        Modelée sur `flowtape._session`, mais un SEUL type d'événement
        (TimeAndSale, pas de Greeks) et pas de recentrage (le sous-jacent est le
        future lui-même, pas une fenêtre de strikes)."""
        import websockets

        token, url, access = quote_token()
        universe = self._build_universe(access)
        if not universe:
            self._state = "degraded"
            raise RuntimeError("aucun future à suivre")

        # ping_interval/ping_timeout : SANS eux, une coupure réseau sans trame
        # de fermeture propre (constatée le 2026-09-29 14h20 — rtquote.QUOTES,
        # sur une connexion différente avec ping actif, a détecté la coupure et
        # s'est reconnectée en quelques secondes ; cette connexion-ci, muette
        # sur ce point, est restée « zombie » 14 minutes sans lever d'exception,
        # donc sans jamais déclencher la boucle de reprise de _run) : le websocket
        # ne remarque jamais qu'il ne reçoit plus rien, la boucle de reprise
        # (cf. _run) n'est donc jamais déclenchée. Mêmes valeurs que les autres
        # connexions dxLink de ce projet (rtquote, flowtape, capturebus).
        async with websockets.connect(url, max_size=2 ** 24,
                                      ping_interval=20, ping_timeout=20) as ws:
            async def send(m):
                await ws.send(json.dumps(m))

            await send({"type": "SETUP", "channel": 0, "version": "0.1-ticks",
                        "keepaliveTimeout": 60, "acceptKeepaliveTimeout": 60})
            auth_sent = False
            subscribed = False
            deadline = time.monotonic() + UNIVERSE_REFRESH_S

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
                    # aggregationPeriod 0 : CHAQUE transaction, pas un échantillon
                    await send({"type": "FEED_SETUP", "channel": 1,
                                "acceptAggregationPeriod": 0.0,
                                "acceptDataFormat": "FULL"})
                elif typ == "FEED_CONFIG" and not subscribed:
                    subscribed = True
                    # TimeAndSale = chaque transaction ; Quote = tailles du meilleur
                    # bid/ask, rattachées à chaque transaction (cf. quote/record)
                    await send({"type": "FEED_SUBSCRIPTION", "channel": 1,
                                "add": [{"type": t, "symbol": s}
                                        for s in universe for t in ("TimeAndSale", "Quote")]})
                    self._state = "connected"
                    log.info("Capture tick continue active — %s",
                             ", ".join(f"{lbl}:{code}={s}"
                                       for s, (lbl, code) in universe.items()))
                elif typ == "KEEPALIVE":
                    await send({"type": "KEEPALIVE", "channel": 0})
                elif typ == "ERROR":
                    log.warning("dxFeed ERROR (capture tick) : %s", str(m)[:200])
                elif typ == "FEED_DATA":
                    now = time.time()
                    for item in m.get("data") or []:
                        if not isinstance(item, dict):
                            continue
                        et = item.get("eventType")
                        if et == "TimeAndSale":
                            self.record(universe, item, now)
                        elif et == "Quote":
                            self.quote(item, now)

                # Recyclage périodique : reconnexion + univers reconstruit (roll).
                if time.monotonic() > deadline:
                    log.info("Capture tick : renouvellement périodique de la session")
                    return


def _vol(v) -> int:
    """Taille du print en entier (contrats), ou 0 si absente/invalide — la
    colonne `volume` reste int64 (comme le jeu de référence), sans NaN. Un
    future porte toujours une taille ; le 0 ne sert que de garde-fou."""
    return int(v) if isinstance(v, (int, float)) and v == v and v >= 0 else 0


def _num(v) -> float | None:
    """float propre, ou None (NaN et non-numérique compris) — pour bid/ask, où
    l'absence doit rester une absence, jamais un NaN déguisé en cotation."""
    return float(v) if isinstance(v, (int, float)) and v == v else None


# Singleton partagé : démarré au boot (run.py / tt_web.py), vidé par le scheduler.
CAPTURE = TickCapture()
