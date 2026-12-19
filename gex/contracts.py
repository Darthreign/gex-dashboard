"""Changement de contrat des futures (roll) : tout ramener au contrat affiché.

Les options hebdomadaires NQ / ES livrent le contrat trimestriel en cours
jusqu'à son échéance, alors que le prix affiché passe au contrat suivant quelques
jours plus tôt (drapeau `active-month` du courtier). Pendant cette semaine, un
strike 26 300 sur décembre n'est PAS à 26 300 sur un graphique de mars : il
manquait 277 points au NQ et 64 à l'ES le 14/12/2026.

La conversion est un RAPPORT de prix (portage), pas un décalage : elle est exacte
pour Black-Scholes (gamma, delta, IV inchangés à strike / prix constant) et les
montants en dollars le restent en divisant le multiplicateur par ce rapport.

État dans `data/contracts.json`, écrit par le process qui collecte les chaînes :

    {"NQ": [{"from": "/NQZ6", "to": "/NQH7", "session": "2026-12-14", "ratio": 1.0105}]}

`session` = première séance CME cotée sur le contrat `to`.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import requests

from .config import SETTINGS
from .metrics import ET, third_friday

log = logging.getLogger(__name__)

FUTURES_URL = "https://api.tastyworks.com/instruments/futures"
TABLE_TTL_S = 600.0          # référentiel des contrats : une requête par 10 min et par produit
# Le rapport mesuré ne remplace le précédent qu'au-delà de cet écart (~2,7 pts sur
# NQ) : sans cela les strikes convertis changeraient à chaque collecte.
RATIO_STEP = 1e-4
RATIO_MAX_GAP = 0.05         # deux trimestriels d'indice ne s'écartent jamais de 5 %
MAX_SPREAD = 2e-3            # fourchette plus large que 0,2 % : cotation inexploitable
KEEP_ROLLS = 8
# mêmes échéances et mêmes prix que le contrat plein, dont les options donnent le rapport
MICROS = {"MNQ": "NQ", "MES": "ES"}

_lock = threading.Lock()
_tables: dict[str, tuple[float, dict]] = {}
_state: tuple[tuple, dict] | None = None


def _path() -> Path:
    return SETTINGS.data_dir / "contracts.json"


def cme_session(ts_et: datetime) -> str:
    """Séance CME d'un instant de New York : ouverte à 18:00 la veille."""
    return (ts_et + timedelta(hours=6)).strftime("%Y-%m-%d")


def load() -> dict:
    """État du disque, relu seulement si le fichier a changé."""
    global _state
    p = _path()
    try:
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size)
        if _state is None or _state[0] != sig:
            _state = (sig, json.loads(p.read_text(encoding="utf-8")))
        return _state[1]
    except (OSError, ValueError):
        return {}


def _save(state: dict) -> None:
    p = _path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
    os.replace(tmp, p)


# -- référentiel du courtier ------------------------------------------------

def parse_table(items: list[dict]) -> dict:
    """{"active": symbole ou None, "streamers": {symbole: symbole dxFeed}}."""
    known = [i for i in items if i.get("symbol") and i.get("streamer-symbol")]
    active = next((i["symbol"] for i in known if i.get("active-month")), None)
    return {"active": active, "streamers": {i["symbol"]: i["streamer-symbol"] for i in known}}


def table(product: str, access: str) -> dict:
    """Contrats de `product` ; dernier état connu si le courtier refuse l'appel."""
    hit = _tables.get(product)
    if hit and time.monotonic() - hit[0] < TABLE_TTL_S:
        return hit[1]
    try:
        r = requests.get(FUTURES_URL, params={"product-code": product},
                         headers={"Authorization": f"Bearer {access}"}, timeout=30)
        r.raise_for_status()
        t = parse_table(r.json()["data"]["items"])
    except Exception:  # noqa: BLE001 — un 429 ne doit pas arrêter la collecte
        if hit:
            log.warning("%s : contrats non relus, derniers connus conservés", product)
            return hit[1]
        raise
    _tables[product] = (time.monotonic(), t)
    return t


def mid(quote: dict | None) -> float | None:
    """Milieu d'une cotation exploitable (deux côtés, fourchette serrée)."""
    q = quote or {}
    bid, ask = q.get("bidPrice"), q.get("askPrice")
    if not bid or not ask or bid <= 0 or not 0 <= ask - bid <= MAX_SPREAD * bid:
        return None
    return (bid + ask) / 2


# -- rapport entre deux contrats ---------------------------------------------

def stored_ratio(product: str, old: str, new: str) -> float | None:
    for r in reversed(load().get(product) or []):
        if r["from"] == old and r["to"] == new:
            return float(r["ratio"])
    return None


def note_ratio(product: str, old: str, new: str, measured: float | None,
               now_et: datetime | None = None) -> float | None:
    """Enregistre le rapport `new / old` mesuré et renvoie celui à appliquer :
    l'ancien s'il n'a pas vraiment bougé ou si la mesure manque, None si aucun
    n'est connu."""
    if measured is not None and not abs(measured - 1) < RATIO_MAX_GAP:
        log.warning("%s : rapport %s/%s aberrant (%.4f), ignoré", product, new, old, measured)
        measured = None
    prev = stored_ratio(product, old, new)
    if measured is None or (prev is not None and abs(measured / prev - 1) < RATIO_STEP):
        return prev
    with _lock:
        state = json.loads(json.dumps(load()))
        rolls = state.setdefault(product, [])
        hit = next((r for r in rolls if r["from"] == old and r["to"] == new), None)
        if hit is None:
            # le courtier bascule pendant la pause (17:00-18:00) : la séance qui
            # vient de fermer appartient encore à l'ancien contrat, d'où l'heure
            # de plus
            session = cme_session((now_et or datetime.now(ET)) + timedelta(hours=1))
            rolls.append({"from": old, "to": new, "session": session, "ratio": round(measured, 6)})
            state[product] = rolls[-KEEP_ROLLS:]
            log.info("Roll %s : %s -> %s à partir de la séance %s, rapport %.5f",
                     product, old, new, session, measured)
        else:
            hit["ratio"] = round(measured, 6)
        _save(state)
    return round(measured, 6)


def _expired(symbol: str, today: date) -> bool:
    """Trimestriel d'indice (« /NQZ6 ») échu : 3e vendredi de son mois passé."""
    month = {"H": 3, "M": 6, "U": 9, "Z": 12}.get(symbol[-2:-1])
    if month is None or not symbol[-1].isdigit():
        return False
    year = today.year // 10 * 10 + int(symbol[-1])
    year += 10 if year < today.year - 5 else -10 if year > today.year + 5 else 0
    return third_friday(year, month) < today


def feed_fields(product: str, contract: str | None, today: date | None = None) -> dict:
    """Champs `contract` et `ratios` des flux distants (Squirrel X) : contrat dans
    lequel sont les prix du message, et rapport à appliquer pour les lire sur
    l'autre contrat encore coté (prix = prix du message × rapport). `contract`
    seul si aucun rapport n'est connu, {} si le contrat ne l'est pas."""
    if not contract:
        return {}
    today = today or datetime.now(ET).date()
    ratios = {}
    for r in load().get(product) or []:
        if r["to"] == contract:
            ratios[r["from"]] = 1 / float(r["ratio"])
        elif r["from"] == contract:
            ratios[r["to"]] = float(r["ratio"])
    live = {c.lstrip("/"): round(v, 6) for c, v in ratios.items() if not _expired(c, today)}
    out: dict = {"contract": contract.lstrip("/")}
    if live:
        out["ratios"] = {out["contract"]: 1, **live}
    return out


def chain_contract(df) -> str | None:
    """Contrat dans lequel sont les strikes d'une chaîne NQ / ES : `quote_contract`
    depuis la conversion au roll, sinon le contrat livré si toutes les options
    portent sur le même. None pour un sous-jacent cash."""
    if df is None or df.empty:
        return None
    if "quote_contract" in df.columns:
        return str(df["quote_contract"].iloc[0])
    if "underlying_symbol" not in df.columns:
        return None
    known = df["underlying_symbol"].dropna().unique()
    return str(known[0]) if len(known) == 1 and str(known[0]).startswith("/") else None


def in_contract(product: str, price: float, contract: str | None) -> float:
    """Prix du contrat affiché ramené à `contract` si celui-ci est le contrat
    quitté au dernier roll (chaîne pas encore convertie) ; inchangé sinon."""
    rolls = load().get(product) or []
    if rolls and rolls[-1]["from"] == contract:
        return price / float(rolls[-1]["ratio"])
    return price


def factor_since(product: str, session: str) -> float:
    """Rapport à appliquer à un prix de la séance `session` pour l'exprimer dans
    le contrat affiché aujourd'hui (1.0 s'il n'y a pas eu de roll depuis)."""
    f = 1.0
    for r in load().get(MICROS.get(product, product)) or []:
        if r["session"] > session:
            f *= float(r["ratio"])
    return f


def short_symbol(streamer: str | None) -> str | None:
    """« /NQH27:XCME » (dxFeed) -> « /NQH7 » (courtier)."""
    s = (streamer or "").split(":")[0]
    return s[:-2] + s[-1] if len(s) > 3 and s[-2:].isdigit() else (s or None)


# -- basis indice -> future, hors séance cash ---------------------------------
# En séance, l'écart est mesuré sur les deux prix en direct. Fermé, l'indice est
# figé : on garde le dernier écart MESURÉ en séance. (Il venait de la parité des
# chaînes CBOE, coupées le 20/11/2026 : il est resté celui du 19/11 jusqu'au
# 14/12.)
BASIS_SAMPLES = 10           # médiane des 10 dernières minutes de séance
BASIS_MAX_AGE = timedelta(days=5)
_samples: dict[str, list[float]] = {}
_basis: tuple[tuple, dict] | None = None


def _basis_path() -> Path:
    return SETTINGS.data_dir / "index_basis.json"


def note_index_basis(index: str, product: str, index_px: float, future_px: float,
                     contract: str | None, now_et: datetime | None = None) -> None:
    """Un échantillon par minute de séance (cf. scheduler.record_index_basis)."""
    key = f"{index}:{contract}"
    lst = _samples.setdefault(key, [])
    lst.append(future_px - index_px)
    del lst[:-BASIS_SAMPLES]
    entry = {"product": product, "contract": contract, "index": round(index_px, 2),
             "basis": round(sorted(lst)[len(lst) // 2], 2),
             "at": (now_et or datetime.now(ET)).isoformat(timespec="seconds")}
    with _lock:
        state = dict(_load_basis())
        state[index] = entry
        p = _basis_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(state, indent=1), encoding="utf-8")
        os.replace(tmp, p)


def _load_basis() -> dict:
    global _basis
    p = _basis_path()
    try:
        st = p.stat()
        sig = (str(p), st.st_mtime_ns, st.st_size)
        if _basis is None or _basis[0] != sig:
            _basis = (sig, json.loads(p.read_text(encoding="utf-8")))
        return _basis[1]
    except (OSError, ValueError):
        return {}


def index_basis(index: str, contract: str | None = None,
                now_et: datetime | None = None) -> tuple[float, datetime] | None:
    """(écart, heure de mesure) du dernier relevé de séance de `index`, exprimé
    dans le contrat `contract` s'il a changé depuis. None si trop vieux, ou si le
    rapport entre les deux contrats est inconnu."""
    e = _load_basis().get(index)
    if not e:
        return None
    at = datetime.fromisoformat(e["at"])
    if (now_et or datetime.now(ET)) - at > BASIS_MAX_AGE:
        return None
    basis = float(e["basis"])
    if contract and e.get("contract") and contract != e["contract"]:
        ratio = stored_ratio(e["product"], e["contract"], contract)
        if ratio is None:
            return None
        basis = (float(e["index"]) + basis) * ratio - float(e["index"])
    return basis, at
