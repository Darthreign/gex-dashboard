"""API de ticks en lecture seule pour String X Chart (repli de Rithmic).

Contrat : docs/api-ticks.md du dépôt String X Chart. Adresse de base à régler
dans l'application : https://<hôte>/api/v1

    GET {base}/ticks/{PRODUIT}/days
    GET {base}/ticks/{PRODUIT}/{AAAA-MM-JJ}.parquet
    GET {base}/ticks/{PRODUIT}/{AAAA-MM-JJ}.parquet?offset=N   (lignes à partir de la N-ième)
    GET {base}/ticks/stream?products=NQ,ES      (niveaux et profil de /scalp, en SSE)
    GET {base}/ticks/stream?cash=QQQ,SPX        (bougie 1 min en cours, `bar:<SYMBOLE>`)
    GET {base}/ticks/stream?products=NQ&linked=1  (niveaux des sous-jacents liés, `levels:NQ:QQQ`)
    GET {base}/ticks/stream?quotes=NQ,ES        (bid / ask / dernier prix en direct, `quote:<PRODUIT>`)
    GET {base}/ticks/stream?flow=NQ,QQQ         (flux d'options de la séance, `flow:<SYMBOLE>`)
    GET {base}/ticks/flow/{SYMBOLE}/days        (barres 1 min du flux d'options, cf. gex/flowfeed.py)
    GET {base}/ticks/flow/{SYMBOLE}/{AAAA-MM-JJ}.parquet
    GET {base}/ticks/bars/{SYMBOLE}/days        (bougies 1 min cash, cf. gex/cashbars.py)
    GET {base}/ticks/bars/{SYMBOLE}/{AAAA-MM-JJ}.parquet
    GET {base}/ticks/stream?vannacharm=QQQ,SPX  (carte vanna/charm en direct, `vannacharm:<SYMBOLE>`)
    GET {base}/ticks/vannacharm/{SYMBOLE}/days
    GET {base}/ticks/vannacharm/{SYMBOLE}/{AAAA-MM-JJ}.parquet   (une carte par snapshot de chaîne)
    GET {base}/ticks/vannacharm/{SYMBOLE}/projection.parquet?step=5   (maintenant -> 16:00 ET)

Sécurité : jeton `Authorization: Bearer` obligatoire (variable GEX_TICKS_TOKEN).
Sans cette variable (ni GEX_TICKS_SECRET), tout est refusé : les routes restent inertes
tant qu'on ne l'a pas définie. Données personnelles et non redistribuables.

Jetons personnels : la page d'invités de Squirrel X délivre à chacun un jeton signé
`v1.<charge>.<signature>` (charge = e-mail et échéance, signature = HMAC-SHA256 avec
GEX_TICKS_SECRET). Il est vérifié ici sans base de données. Un e-mail listé dans le fichier
GEX_TICKS_REVOKED (un par ligne ; par défaut data/ticks_revoked.txt) est refusé aussitôt.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import io
import itertools
import json
import logging
import os
import re
import threading
import time
import weakref
from collections import deque
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from flask import Flask, Response, jsonify, request

from .config import SETTINGS
from .rtquote import _env
from .store import REPLACE_DELAY_S, REPLACE_RETRIES

log = logging.getLogger(__name__)

PRODUCT_RE = re.compile(r"^[A-Z0-9]{1,8}$")
DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# Colonnes exigées : String X Chart refuse un fichier auquel l'une d'elles manque.
REQUIRED = {"ts", "price", "volume", "side"}
RATE_MAX = 120
RATE_WINDOW_S = 60.0
# Garde-fou contre le partage de clé : flux ouverts en même temps par clé.
STREAM_MAX_CONN = 3
STREAM_RECHECK_S = 60.0
STREAM_RETRY_S = 15
STREAM_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}

_hits: dict[str, deque[float]] = {}
_conns: dict[str, int] = {}
# Flux vivants par clé, en références faibles : une place jamais démarrée doit
# rester libérable par le ramasse-miettes.
_slots: dict[str, "weakref.WeakSet[StreamSlot]"] = {}
_slot_seq = itertools.count()
# RLock : StreamSlot.__del__ peut se déclencher pendant que le verrou est tenu.
_hits_lock = threading.RLock()
_schema_ok: dict[Path, tuple[int, int, bool]] = {}


def _roots(product: str) -> tuple[Path, Path, Path]:
    """Dans l'ordre de préférence : l'export de fin de séance, définitif (repli
    Databento si le live était incomplet) ; sa copie avec le côté agresseur
    reconstruit pour l'historique ancien (scripts/rebuild_ticks_side.py) ; puis
    la capture live, seule à avoir la séance en cours."""
    imp = SETTINGS.data_dir / "import"
    return (imp / "ticks_full" / product, imp / "ticks_full_side" / product,
            SETTINGS.data_dir / "ticks" / product)


def _retry_locked(fn):
    """Windows refuse l'ouverture pendant que la capture remplace le fichier."""
    for essai in range(REPLACE_RETRIES):
        try:
            return fn()
        except PermissionError:
            if essai == REPLACE_RETRIES - 1:
                raise
            time.sleep(REPLACE_DELAY_S * (essai + 1))
    raise AssertionError("unreachable")  # pragma: no cover


def _usable(path: Path) -> bool:
    st = path.stat()
    hit = _schema_ok.get(path)
    if hit and hit[:2] == (st.st_mtime_ns, st.st_size):
        return hit[2]
    try:
        ok = REQUIRED <= set(_retry_locked(lambda: pq.read_schema(path)).names)
    except pa.ArrowInvalid:
        # Fichier tronqué (plantage pendant l'écriture, 06/11) : cette séance est
        # absente, sans faire échouer la liste entière en 500.
        log.warning("Ticks : fichier illisible ignoré, %s", path)
        ok = False
    _schema_ok[path] = (st.st_mtime_ns, st.st_size, ok)
    return ok


def _session_file(product: str, day: str) -> Path | None:
    for root in _roots(product):
        path = root / f"{day}.parquet"
        if path.exists() and _usable(path):
            return path
    return None


def available_days(product: str) -> list[str]:
    stems = {p.stem for root in _roots(product) if root.exists() for p in root.glob("*.parquet")}
    return sorted(d for d in stems if DAY_RE.match(d) and _session_file(product, d))


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign_token(email: str, expires: int, secret: str) -> str:
    """Jeton personnel `v1.<charge>.<signature>` (même format que la page d'invités)."""
    payload = _b64(json.dumps({"e": email.lower(), "exp": int(expires)}, separators=(",", ":")).encode())
    return f"v1.{payload}.{_b64(hmac.new(secret.encode(), payload.encode(), hashlib.sha256).digest())}"


def _revoked(email: str) -> bool:
    """Sans fichier, personne n'est révoqué. Un fichier illisible refuse tous les jetons
    personnels : mieux vaut un refus de trop qu'un e-mail bloqué qui passe."""
    path = Path(_env("GEX_TICKS_REVOKED") or SETTINGS.data_dir / "ticks_revoked.txt")
    try:
        lines = _retry_locked(lambda: path.read_text(encoding="utf-8")).splitlines()
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError) as exc:
        log.warning("Liste de révocation illisible, jetons personnels refusés : %s", type(exc).__name__)
        return True
    return email.lower() in {l.strip().lower() for l in lines if l.strip() and not l.startswith("#")}


def _personal_email(given: str) -> str | None:
    """E-mail d'un jeton personnel valide : signature exacte, non expiré, non révoqué."""
    secret = _env("GEX_TICKS_SECRET") or ""
    parts = given.split(".")
    if not secret or len(parts) != 3 or parts[0] != "v1":
        return None
    expected = _b64(hmac.new(secret.encode(), parts[1].encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(parts[2].encode(), expected.encode()):
        return None
    try:
        claims = json.loads(_unb64(parts[1]))
        email, expires = str(claims["e"]), int(claims["exp"])
    except (ValueError, KeyError, TypeError):
        return None
    return email.lower() if expires > time.time() and not _revoked(email) else None


def key_of(header: str) -> str | None:
    """Identité de la clé d'un en-tête Authorization, None si elle est refusée.
    Sans Flask : sert aussi au flux asynchrone de gex/asgi.py."""
    expected = _env("GEX_TICKS_TOKEN") or ""
    given = header[7:] if header.startswith("Bearer ") else ""
    if expected and hmac.compare_digest(given.encode(), expected.encode()):
        return "partage"
    email = _personal_email(given)
    return f"perso:{email}" if email else None


def _over_quota(key: str) -> bool:
    """Compte une requête pour `key`, True si sa limite est atteinte. Par clé : un
    utilisateur ne doit pas pouvoir bloquer les autres."""
    now = time.monotonic()
    with _hits_lock:
        hits = _hits.setdefault(key, deque())
        while hits and now - hits[0] > RATE_WINDOW_S:
            hits.popleft()
        if len(hits) >= RATE_MAX:
            return True
        hits.append(now)
    return False


def _refused() -> Response | None:
    key = key_of(request.headers.get("Authorization", ""))
    if key is None:
        return Response(status=401)
    if _over_quota(key):
        return Response(status=429, headers={"Retry-After": str(int(RATE_WINDOW_S))})
    return None


class StreamSlot:
    """Place d'un flux ouvert. Libérée une seule fois, y compris par le ramasse-miettes
    si le client part avant le démarrage du flux (son `finally` ne s'exécute alors pas)."""

    def __init__(self, key: str) -> None:
        self.key = key
        self._held = True
        self._opened = time.monotonic()
        self._seq = next(_slot_seq)

    @property
    def closed(self) -> bool:
        """Place rendue : le flux doit s'arrêter (remplacé par une ouverture plus récente)."""
        return not self._held

    def release(self) -> None:
        with _hits_lock:
            if not self._held:
                return
            self._held = False
            _conns[self.key] -= 1
            left = _conns[self.key]
            if not left:
                del _conns[self.key]
                _slots.pop(self.key, None)
        try:
            log.info("FLUX fermé — clé %s, durée %.0f s, %d encore ouvert(s)",
                     self.key, time.monotonic() - self._opened, left)
        except Exception:  # noqa: BLE001 — appelé aussi par le ramasse-miettes
            pass

    __del__ = release


def open_stream(header: str) -> tuple[StreamSlot | None, tuple[int, dict] | None]:
    """(place, None) si le flux peut s'ouvrir, sinon (None, (statut, en-têtes)). Seule
    l'ouverture compte dans le quota, jamais les événements."""
    key = key_of(header)
    if key is None:
        log.info("FLUX refusé 401 — clé absente ou invalide")
        return None, (401, {})
    if _over_quota(key):
        log.info("FLUX refusé 429 — clé %s, quota de requêtes atteint", key)
        return None, (429, {"Retry-After": str(int(RATE_WINDOW_S))})
    with _hits_lock:
        # Limite atteinte : le plus ancien flux de la clé cède sa place. À travers le
        # tunnel, une connexion abandonnée par le client reste ouverte 15 à 20 min ;
        # un refus laissait alors le client dehors (42 refus de suite le 16/11/2026).
        while _conns.get(key, 0) >= STREAM_MAX_CONN:
            live = [s for s in _slots.get(key, ()) if not s.closed]
            if not live:
                break
            oldest = min(live, key=lambda s: s._seq)
            log.info("FLUX remplacé — clé %s, le plus ancien (ouvert depuis %.0f s) cède sa place",
                     key, time.monotonic() - oldest._opened)
            oldest.release()
        held = _conns.get(key, 0)
        if held < STREAM_MAX_CONN:
            _conns[key] = held + 1
            slot = StreamSlot(key)
            _slots.setdefault(key, weakref.WeakSet()).add(slot)
    # La clé d'un jeton personnel est `perso:<e-mail>` : jamais la valeur du jeton.
    if held >= STREAM_MAX_CONN:
        log.info("FLUX refusé 429 — clé %s, %d flux déjà ouverts", key, held)
        return None, (429, {"Retry-After": str(STREAM_RETRY_S)})
    log.info("FLUX ouvert — clé %s, %d ouvert(s)", key, held + 1)
    return slot, None


def guarded_stream(events, header: str, slot: StreamSlot):
    """Flux WSGI : la clé est recontrôlée régulièrement (le keepalive garantit un
    passage ici), et la connexion se ferme si elle a expiré ou été révoquée."""
    next_check = time.monotonic() + STREAM_RECHECK_S
    try:
        for chunk in events:
            if slot.closed:
                return
            if time.monotonic() >= next_check:
                if key_of(header) != slot.key:
                    return
                next_check = time.monotonic() + STREAM_RECHECK_S
            yield chunk
    finally:
        slot.release()
        events.close()


async def guarded_stream_async(events, header: str, slot: StreamSlot):
    """Même contrôle en asynchrone. `key_of` peut attendre un fichier verrouillé :
    hors de la boucle, qui sert toutes les connexions SSE."""
    next_check = time.monotonic() + STREAM_RECHECK_S
    try:
        async for chunk in events:
            if slot.closed:
                return
            if time.monotonic() >= next_check:
                if await asyncio.to_thread(key_of, header) != slot.key:
                    return
                next_check = time.monotonic() + STREAM_RECHECK_S
            yield chunk
    finally:
        slot.release()
        await events.aclose()


def _guard(view):
    def wrapped(*args, **kwargs):
        # Flask ajoute HEAD à toute route GET : le contrat n'admet que GET.
        if request.method != "GET":
            return Response(status=405, headers={"Allow": "GET"})
        return _refused() or view(*args, **kwargs)
    wrapped.__name__ = view.__name__
    return wrapped


def _read_for_response(path: Path) -> tuple[str, bytes | None]:
    """(ETag, contenu), contenu à None si le client a déjà cette version. Le
    fichier est lu en mémoire puis refermé AVANT l'envoi : sous Windows, un
    fichier ouvert empêche la capture de le remplacer, et un client lent lui
    ferait perdre son écriture du cycle (cf. store._replace_with_retry)."""
    def read() -> tuple[str, bytes | None]:
        with path.open("rb") as f:
            st = os.fstat(f.fileno())
            etag = f'"{st.st_mtime_ns:x}-{st.st_size:x}"'
            if _matches(etag):
                return etag, None
            return etag, f.read()
    return _retry_locked(read)


def _tail_response(path: Path, raw: str) -> Response:
    """Lignes du fichier à partir de la `offset`-ième, pour un client qui suit la
    séance sans retélécharger la journée chaque minute (11,6 Mo sur MNQ à midi).

    Curseur par NUMÉRO DE LIGNE et non par heure : une ligne sur deux porte le même
    `ts` que la précédente et la vidange de la capture coupe n'importe où ; un filtre
    `ts > t` perdrait des transactions. Le fichier live ne fait que s'allonger, le
    numéro de ligne y est donc exact. `X-Ticks-Total` est le prochain `offset`.

    409 : le curseur ne correspond plus au fichier (remplacé par l'export de fin de
    séance, qui peut différer du live) ; le client reprend à `offset=0`."""
    try:
        offset = int(raw)
    except ValueError:
        return Response(status=400)
    if offset < 0:
        return Response(status=400)
    # Lu en mémoire puis refermé avant le décodage (cf. _read_for_response).
    pf = pq.ParquetFile(pa.BufferReader(_retry_locked(path.read_bytes)))
    total = pf.metadata.num_rows
    live = path.parent.parent == SETTINGS.data_dir / "ticks"
    headers = {"X-Ticks-Total": str(total), "X-Ticks-Source": "live" if live else "full",
               "Cache-Control": "no-store"}
    if offset > total or (not live and 0 < offset < total):
        return Response(status=409, headers=headers)
    table = pf.schema_arrow.empty_table() if offset == total else pf.read().slice(offset)
    out = io.BytesIO()
    pq.write_table(table, out, compression="snappy")
    return Response(out.getvalue(), mimetype="application/octet-stream", headers=headers)


def _matches(etag: str) -> bool:
    sent = request.headers.get("If-None-Match", "")
    return sent.strip() == "*" or etag in [t.strip().removeprefix("W/") for t in sent.split(",")]


def stream_channels(products: str | None, cash: str | None, linked: str | None = None,
                    quotes: str | None = None, flow: str | None = None,
                    vannacharm: str | None = None) -> dict:
    """Canaux d'un flux : niveaux et profil des `products`, bougies des `cash`,
    meilleur bid / ask et dernière transaction des `quotes` (`quote:NQ`...).
    Sans `products`, NQ et ES par défaut, sauf si `cash` ou `quotes` est demandé seul.
    `linked=1` ajoute les niveaux des sous-jacents cash liés (`levels:NQ:QQQ`...),
    `linked=full` y ajoute la grille de tous leurs strikes (`strikes:NQ:QQQ`...)."""
    from . import app, cashbars, flowfeed, livequote, vannacharm as vc
    alone = products is None and (cash is not None or quotes is not None or flow is not None
                                  or vannacharm is not None)
    chs = {} if alone else app.scalp_feed_channels(products)
    chs = {**chs, **cashbars.feed_channels(cash), **livequote.feed_channels(quotes),
           **flowfeed.feed_channels(flow), **vc.feed_channels(vannacharm)}
    if linked in ("1", "full"):
        chs.update(app.scalp_linked_channels(products, cash, full=linked == "full"))
    return chs


def register_ticks_api(server: Flask) -> None:
    _register_unknown_paths(server)

    def _ticks_stream():
        # Repli GEX_SERVER=waitress : sous ASGI, la route de gex/asgi.py passe avant.
        from . import broadcast
        if request.method != "GET":
            return Response(status=405, headers={"Allow": "GET"})
        header = request.headers.get("Authorization", "")
        slot, refusal = open_stream(header)
        if slot is None:
            return Response(status=refusal[0], headers=refusal[1])
        chs = stream_channels(request.args.get("products"), request.args.get("cash"),
                              request.args.get("linked"), request.args.get("quotes"),
                              request.args.get("flow"), request.args.get("vannacharm"))
        if not chs:
            slot.release()
            return Response(status=404)
        return Response(guarded_stream(broadcast.multi_events(chs), header, slot),
                        mimetype="text/event-stream", headers=STREAM_HEADERS)
    server.add_url_rule("/api/v1/ticks/stream", endpoint="_ticks_stream", view_func=_ticks_stream,
                        methods=["GET"], provide_automatic_options=False)

    @_route(server, "/api/v1/ticks/<product>/days")
    def _ticks_days(product):
        if not PRODUCT_RE.match(product):
            return Response(status=404)
        days = available_days(product)
        return jsonify({"days": days}) if days else Response(status=404)

    @_route(server, "/api/v1/ticks/<product>/<day>.parquet")
    def _ticks_file(product, day):
        if not PRODUCT_RE.match(product) or not DAY_RE.match(day):
            return Response(status=404)
        try:
            date.fromisoformat(day)
        except ValueError:
            return Response(status=404)
        path = _session_file(product, day)
        if path is None:
            return Response(status=404)
        if "offset" in request.args:
            return _tail_response(path, request.args["offset"])
        etag, data = _read_for_response(path)
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if data is None:
            return Response(status=304, headers=headers)
        return Response(data, mimetype="application/octet-stream", headers=headers)


    @_route(server, "/api/v1/ticks/flow/<symbol>/days")
    def _flow_days(symbol):
        from . import flowfeed
        days = flowfeed.available_days(symbol)
        return jsonify({"days": days}) if days else Response(status=404)

    @_route(server, "/api/v1/ticks/flow/<symbol>/<day>.parquet")
    def _flow_file(symbol, day):
        from . import flowfeed
        data = (flowfeed.session_parquet(symbol, day)
                if symbol in flowfeed.SYMBOLS and DAY_RE.match(day) else None)
        if data is None:
            return Response(status=404)
        # La journée en cours change à chaque minute : jamais de cache ni d'ETag.
        return Response(data, mimetype="application/octet-stream",
                        headers={"Cache-Control": "no-store"})

    @_route(server, "/api/v1/ticks/vannacharm/<symbol>/days")
    def _vannacharm_days(symbol):
        from . import vannacharm
        days = vannacharm.available_days(symbol)
        return jsonify({"days": days}) if days else Response(status=404)

    @_route(server, "/api/v1/ticks/vannacharm/<symbol>/projection.parquet")
    def _vannacharm_projection(symbol):
        from . import vannacharm
        try:
            step = int(request.args.get("step", vannacharm.PROJECTION_STEP_MIN))
        except ValueError:
            return Response(status=400)
        if step not in vannacharm.PROJECTION_STEPS:
            return Response(status=400)
        data = vannacharm.projection_parquet(symbol, step_min=step)
        if data is None:
            return Response(status=404)
        return Response(data, mimetype="application/octet-stream",
                        headers={"Cache-Control": "no-store"})

    @_route(server, "/api/v1/ticks/vannacharm/<symbol>/<day>.parquet")
    def _vannacharm_file(symbol, day):
        from . import vannacharm
        data = vannacharm.session_parquet(symbol, day) if DAY_RE.match(day) else None
        if data is None:
            return Response(status=404)
        return Response(data, mimetype="application/octet-stream",
                        headers={"Cache-Control": "no-store"})

    # Sous /ticks/ : seul chemin qui passe le Bypass Cloudflare Access.
    @_route(server, "/api/v1/ticks/bars/<symbol>/days")
    def _bars_days(symbol):
        from . import cashbars
        days = cashbars.available_days(symbol)
        return jsonify({"days": days}) if days else Response(status=404)

    @_route(server, "/api/v1/ticks/bars/<symbol>/<day>.parquet")
    def _bars_file(symbol, day):
        from . import cashbars
        path = cashbars.session_file(symbol, day) if DAY_RE.match(day) else None
        if path is None:
            return Response(status=404)
        etag, data = cashbars.session_parquet(path, _matches)
        headers = {"ETag": etag, "Cache-Control": "private, no-cache"}
        if data is None:
            return Response(status=304, headers=headers)
        return Response(data, mimetype="application/octet-stream", headers=headers)


def _register_unknown_paths(server: Flask) -> None:
    """Ce chemin passe le Bypass Cloudflare Access : sans cette règle, une adresse
    inconnue tomberait sur la page du dashboard (route attrape-tout de Dash) ou sur
    une route `/api/v1/<symbol>/...` avec « ticks » pour symbole, sans aucun jeton."""
    def _ticks_unknown(rest=""):
        return Response(status=404)
    for rule in ("/api/v1/ticks/", "/api/v1/ticks/<path:rest>"):
        server.add_url_rule(rule, endpoint="_ticks_unknown", view_func=_ticks_unknown,
                            methods=["GET"], provide_automatic_options=False)


def _route(server: Flask, rule: str):
    def deco(view):
        guarded = _guard(view)
        server.add_url_rule(rule, endpoint=view.__name__, view_func=guarded,
                            methods=["GET"], provide_automatic_options=False)
        return view
    return deco
