"""Dashboard Dash : GEX/DEX par strike, indicateurs, flux delta, skew IV.

Palette : polarité (GEX/flux +/-) en diverging bleu↔rouge, identité
(calls/puts, expirations) sur les slots catégoriels — thème sombre.
Interface FR/EN (gex/i18n.py) ; termes de trading standards dans les deux.
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections import deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.graph_objects as go
from dash import Dash, ctx, dcc, html, no_update
from dash.dependencies import Input, Output, State
from dash.exceptions import PreventUpdate

from . import broadcast, contracts, digest, livechain, metrics, mocpage, scales, scalp, store
from .bars import swing_move, volume_bars, zigzag
from .api import _futures_last_price, register_api
from .tt_web import connection_status, register_oauth
from .config import SETTINGS, UNDERLYINGS, targets
from .i18n import LANGS, regime_text, t, wall_labels
from .metrics import ET, EXPIRY_BUCKETS
from . import idxopt
from .rtquote import PUBLIC_QUOTES, QUOTES, credentials_present
from .scheduler import STATE, market_is_open

try:
    # gex/confluence.py : versionné depuis le 2026-10-26 (il était gardé hors
    # git jusque-là). Import défensif conservé : une erreur dans ce module ne
    # doit jamais empêcher le démarrage, /scalp perd seulement la confluence.
    from . import confluence as _confluence
except ImportError:
    _confluence = None
from .scheduler import native_index_key as scheduler_native_key

# --- Palette (mode sombre, cf. skill dataviz) ---
log = logging.getLogger(__name__)

C = {
    "surface": "#1a1a19",
    "page": "#0d0d0d",
    "ink": "#ffffff",
    "ink2": "#c3c2b7",
    "muted": "#898781",
    "grid": "#2c2c2a",
    "axis": "#383835",
    "pos": "#3987e5",   # GEX positif / flux acheteur (bleu)
    "neg": "#e66767",   # GEX négatif / flux vendeur (rouge)
    "spot": "#ffffff",
    "zg": "#c98500",    # jaune sombre — Gamma Flip
    "zcum": "#d95926",  # orange — Zéro Gamma du cumul par strike (flux distants)
    "lvl": "#9085e9",   # violet — niveaux GEX 0DTE (mur à GEX net positif)
    "lvlneg": "#e0709c",  # rose — mur à GEX net négatif (puts dominants)
    "hvl": "#199e70",   # aqua — HVL (bascule pondérée par le volume du jour)
    "cw": "#3987e5",    # bleu — Call Wall (résistance, au-dessus du spot)
    "ps": "#e66767",    # rouge — Put Support (support, sous le spot)
    "d1": "#898781",    # gris — bornes 1D Min / 1D Max (move attendu)
    "ok": "#199e70",    # vert — donnée temps réel
    "cat": ["#3987e5", "#d95926", "#199e70", "#c98500"],  # slots 1-4
}

FONT = 'system-ui, -apple-system, "Segoe UI", sans-serif'

# Fuseau local de la machine — tous les axes temps sont affichés en heure locale
LOCAL_TZ = datetime.now().astimezone().tzinfo

BUCKET_KEYS = {"0DTE": "bucket_0DTE", "Semaine": "bucket_week",
               "Mois": "bucket_month", "Tout": "bucket_all",
               "Pondéré": "bucket_weighted"}

TAB_STYLE = {"backgroundColor": "#0d0d0d", "color": "#898781",
             "border": "1px solid #2c2c2a", "padding": "8px 14px", "fontSize": "13px"}
TAB_SELECTED = {"backgroundColor": "#1a1a19", "color": "#ffffff",
                "border": "1px solid #2c2c2a", "borderTop": "2px solid #3987e5",
                "padding": "8px 14px", "fontSize": "13px", "fontWeight": "600"}
HINT_STYLE = {"color": "#898781", "fontSize": "11px", "marginBottom": "8px"}
TABS = ("main", "profile", "greeks2", "heat", "pos", "tape")


def to_local(ts: pd.Series) -> pd.Series:
    """Timestamps stockés naïfs en heure de New York → heure locale (naïve)."""
    return (
        pd.to_datetime(ts)
        .dt.tz_localize(ET, ambiguous="NaT", nonexistent="NaT")
        .dt.tz_convert(LOCAL_TZ)
        .dt.tz_localize(None)
    )


# Diviseur pour convertir un Series datetime64 tz-aware en epoch SECONDES via
# `.astype("int64")` — la résolution native (ns/us/ms/s) dépend de la version
# de pandas (ex. pandas 3.x choisit souvent "us", pas "ns"), donc un `// 10**9`
# en dur suppose à tort des nanosecondes et divise l'epoch par 1000 en trop
# dès que la résolution réelle est "us" (bug vérifié le 2026-10-04 : bougies
# datées 21/01/1970 sur /scalp v2, cf. audit-bug-epoch-microsecondes mémoire).
_EPOCH_DIVISOR = {"s": 1, "ms": 10**3, "us": 10**6, "ns": 10**9}


def _epoch_seconds(ts: pd.Series) -> pd.Series:
    """Series datetime64 tz-aware (ou naïve) -> epoch UTC entier en secondes,
    quelle que soit la résolution native de la Series."""
    return ts.astype("int64") // _EPOCH_DIVISOR[ts.dt.unit]


# --- Titres cliquables vers le guide -------------------------------------
# Chaque titre de graphique renvoie à l'ancre correspondante du guide sur
# GitHub. Plotly rend un sous-ensemble de HTML dans les titres, dont <a> :
# aucun composant supplémentaire n'est nécessaire.
#
# Les ancres sont posées EXPLICITEMENT dans les .md (<a id="..."></a>) plutôt
# que déduites du texte des titres : GitHub dérive ses ancres du libellé, donc
# reformuler un titre casserait silencieusement le lien — et nos titres sont
# traduits, ce qui donnerait deux ancres différentes pour un même graphique.
GUIDE_URL = ("https://github.com/Darthreign/gex-dashboard/blob/main/docs/guide/"
             "{page}#{anchor}")
GUIDE_ANCHORS: dict[str, tuple[str, str]] = {
    "gex_strike": ("1-vue-principale.md", "gex-par-strike"),
    "dex_strike": ("1-vue-principale.md", "dex-par-strike"),
    "flow": ("1-vue-principale.md", "flux-delta"),
    "gflow": ("1-vue-principale.md", "gamma-echange"),
    "tape": ("1-vue-principale.md", "order-flow-signe"),
    "history": ("1-vue-principale.md", "historique"),
    "spot_zg": ("1-vue-principale.md", "spot-vs-flip"),
    "smile": ("1-vue-principale.md", "skew-iv"),
    "profile": ("2-gamma-profile.md", "profil"),
    "vex": ("3-vanna-charm.md", "vanna"),
    "cex": ("3-vanna-charm.md", "charm"),
    "heat": ("4-heatmap.md", "heatmap"),
    "pos": ("5-positionnement.md", "positionnement"),
}


def guided(title: str, key: str) -> str:
    """Titre enrichi d'un lien vers la section du guide qui l'explique.

    Renvoie le titre nu si la clé est inconnue : un lien manquant ne doit
    jamais faire disparaître un titre.
    """
    entry = GUIDE_ANCHORS.get(key)
    if entry is None:
        return title
    page, anchor = entry
    url = GUIDE_URL.format(page=page, anchor=anchor)
    return f'<a href="{url}" target="_blank" style="color:inherit">{title} ↗</a>'


def _split_title(title: str) -> str:
    """Titre long sur deux lignes (coupé au dernier « — ») : sur téléphone un titre
    d'une seule ligne dépasse la largeur du graphe. Les titres courts, et ceux
    sans tiret cadratin, restent tels quels."""
    plain = re.sub(r"<[^>]+>", "", title)
    if len(plain) <= 52 or " — " not in title:
        return title
    if "<a " in title:                      # titre cliquable : coupe au premier tiret
        return title.replace(" — ", "<br>", 1)
    head, _, tail = title.rpartition(" — ")
    return f"{head}<br><sub>{tail}</sub>"


def base_layout(title: str, height: int = 420) -> dict:
    title = _split_title(title)
    deux_lignes = "<br>" in title
    return dict(
        title=dict(text=title, font=dict(size=13, color=C["ink"], family=FONT),
                   x=0.012, y=0.97, xanchor="left"),
        template=None,
        paper_bgcolor=C["surface"],
        plot_bgcolor=C["surface"],
        font=dict(family=FONT, size=11, color=C["ink2"]),
        margin=dict(l=58, r=18, t=58 if deux_lignes else 42, b=38),
        height=height,
        xaxis=dict(gridcolor=C["grid"], zerolinecolor=C["axis"], linecolor=C["axis"], tickfont=dict(color=C["muted"])),
        yaxis=dict(gridcolor=C["grid"], zerolinecolor=C["axis"], linecolor=C["axis"], tickfont=dict(color=C["muted"])),
        hoverlabel=dict(bgcolor=C["page"], font=dict(family=FONT, color=C["ink"])),
        showlegend=False,
        # Pan par défaut : avec le zoom, un simple glissement recadre le
        # graphique sans intention. Le zoom reste accessible à la molette
        # (scrollZoom) et par la barre d'outils.
        dragmode="pan",
    )


# Molette = zoom, barre d'outils allégée des sélections inutiles ici.
GRAPH_CONFIG = {
    "scrollZoom": True,
    "displaylogo": False,
    "modeBarButtonsToRemove": ["lasso2d", "select2d", "autoScale2d"],
}


def time_range_selector() -> dict:
    """Boutons de période sur les séries temporelles longues."""
    return dict(
        rangeselector=dict(
            buttons=[
                dict(count=1, label="1H", step="hour", stepmode="backward"),
                dict(count=1, label="1J", step="day", stepmode="backward"),
                dict(count=7, label="1S", step="day", stepmode="backward"),
                dict(count=1, label="1M", step="month", stepmode="backward"),
                dict(count=3, label="3M", step="month", stepmode="backward"),
                dict(step="all", label="Tout"),
            ],
            bgcolor=C["surface"], activecolor=C["axis"],
            bordercolor=C["grid"], borderwidth=1,
            font=dict(color=C["ink2"], size=10),
            x=1, xanchor="right", y=1.22, yanchor="top",
        ),
    )


def default_window(ts: pd.Series, days: int = 7) -> list | None:
    """Plage affichée par défaut : les `days` derniers jours, si l'historique
    est plus long. Les boutons de période permettent d'élargir."""
    if ts.empty:
        return None
    end = ts.max()
    start = end - pd.Timedelta(days=days)
    return [start, end] if ts.min() < start else None


def with_legend(lay: dict) -> dict:
    """Légende en haut à droite + marge suffisante : le titre est aligné à
    gauche, une légende centrée viendrait le chevaucher."""
    lay["showlegend"] = True
    lay["margin"]["t"] = max(62, lay["margin"]["t"] + 20)
    lay["legend"] = dict(orientation="h", y=1.13, x=1, xanchor="right",
                         font=dict(color=C["ink2"], size=11))
    return lay


def empty_fig(msg: str, title: str = "") -> go.Figure:
    fig = go.Figure()
    fig.update_layout(**base_layout(title))
    fig.add_annotation(text=msg, showarrow=False, font=dict(color=C["muted"], size=13))
    return fig


def tv_levels_string(levels: pd.DataFrame | None, hvl: float | None,
                     zg: float | None, keys: dict | None, xf=None) -> str:
    """Sérialise les niveaux au format attendu par l'indicateur TradingView
    « GEX Levels (Dealer Gamma Exposure) » : ``prix,libellé,type;...``

    Les codes de type (``res``, ``sup``, ``flip``…) pilotent le style de tracé
    côté indicateur. Deux correspondances méritent d'être signalées :
    - HVL est envoyé en ``flip`` : c'est bien une bascule, pondérée par le
      volume du jour plutôt que par l'open interest ;
    - 1D Min/Max part en ``eml``/``emh`` (expected move), ce qu'ils sont —
      les bornes du straddle ATM.

    Les prix sont transposés par ``xf`` : la chaîne sort donc déjà dans
    l'échelle affichée (indice, ES ou NQ), prête pour la zone de collage
    correspondante de l'indicateur.
    """
    xf = xf or (lambda v: v)
    out: list[str] = []
    seen: list[float] = []

    # Deux lignes plus proches que ça sont indiscernables à l'œil sur un
    # graphique, et leurs étiquettes se chevauchent. Le seuil reste très en
    # dessous de l'écart entre deux strikes (25-50 pts sur les indices, 1 $ sur
    # les ETF) : deux murs distincts ne peuvent donc jamais être confondus.
    MERGE_TOL = 0.0002  # 0,02 % — soit ~1,5 pt sur ES

    def add(value, label, kind, dedup=False):
        """dedup : n'écrit pas un mur déjà couvert par un niveau nommé.

        Call Wall et Put Support (concentrations call / put) tombent souvent
        sur un des murs GEX1-5 (classés au GEX net), et le flip aussi : sans
        ce filtre, TradingView superpose des lignes dont les étiquettes se
        recouvrent. Le niveau nommé l'emporte, étant le plus parlant. Les
        libellés de l'export restent « Call Wall » / « Put Support » : un
        script Pine peut les lire.
        """
        if value is None:
            return
        px = xf(value)
        if dedup and any(abs(px - s) <= MERGE_TOL * abs(px) for s in seen):
            return
        seen.append(px)
        out.append(f"{px:.2f},{label},{kind}")

    add(zg, "Gamma Flip", "flip")
    add(hvl, "HVL", "flip")
    k = keys or {}
    add(k.get("call_wall"), "Call Wall", "res")
    add(k.get("put_support"), "Put Support", "sup")
    add(k.get("d1_max"), "1D Max", "emh")
    add(k.get("d1_min"), "1D Min", "eml")
    if levels is not None and not levels.empty:
        labels = wall_labels(levels)
        for lv in levels.itertuples():
            # gpos/gneg = murs classés par gamma absolu, signe selon calls/puts
            add(lv.strike, labels[lv.strike], "gpos" if lv.gex > 0 else "gneg",
                dedup=True)
    return ";".join(out)


def _draw_levels(fig, items: list[dict], lo: float, hi: float) -> None:
    """Trace des lignes horizontales de niveau.

    Chaque étiquette reste posée SUR sa propre ligne, sans décalage : la
    déplacer pour éviter un voisin la ferait désigner un prix qui n'est pas le
    sien, ce qui trompe davantage qu'un chevauchement visible. Les niveaux
    sont répartis entre les deux graphiques et entre les deux côtés, ce qui
    suffit à les espacer dans la grande majorité des cas.

    items : dicts {y, label, color, dash, side} ; side ∈ {"left", "right"}.
    """
    for it in items:
        if it["y"] is None or not (lo <= it["y"] <= hi):
            continue
        fig.add_hline(
            y=it["y"], line_color=it["color"], line_dash=it.get("dash", "dash"),
            line_width=it.get("width", 1),
            annotation_text=(it["label"] if it.get("short")
                             else f"{it['label']} {it['y']:.0f}"),
            annotation_font=dict(color=it["color"], size=10),
            annotation_position=f"top {it.get('side', 'right')}",
        )


def _bar_width(strikes: np.ndarray) -> float:
    diffs = np.diff(np.sort(np.unique(strikes)))
    return float(np.median(diffs)) * 0.75 if len(diffs) else 1.0


def exposure_fig(df: pd.DataFrame, spot: float, zg: float | None, col: str, title: str,
                 lang: str, levels: pd.DataFrame | None = None, hvl: float | None = None,
                 window: float = 0.04, xf=None,
                 keys: dict | None = None, level_set: str = "walls") -> go.Figure:
    # `xf` transpose les prix vers l'échelle d'affichage choisie.
    xf = xf or (lambda v: v)
    lo, hi = spot * (1 - window), spot * (1 + window)
    d = df[df["strike"].between(lo, hi)]
    agg = metrics.exposure_by_strike(d, col)
    if agg.empty:
        return empty_fig(t(lang, "no_data_window"), title)
    net = agg["net"].to_numpy() / 1e9
    strikes = xf(agg["strike"].to_numpy())
    spot = xf(spot)
    zg = xf(zg) if zg is not None else None
    hvl = xf(hvl) if hvl is not None else None
    lo, hi = xf(lo), xf(hi)
    colors = np.where(net >= 0, C["pos"], C["neg"])
    fig = go.Figure(
        go.Bar(
            y=strikes, x=net, orientation="h",
            width=_bar_width(strikes),
            marker=dict(color=colors, line=dict(width=0)),
            customdata=np.stack([agg["C"] / 1e9, agg["P"] / 1e9], axis=-1),
            hovertemplate=(
                f"{t(lang, 'hover_strike')} %{{y}}<br>{t(lang, 'hover_net')}: %{{x:.2f}} $Bn"
                "<br>Calls: %{customdata[0]:.2f} $Bn"
                "<br>Puts: %{customdata[1]:.2f} $Bn<extra></extra>"
            ),
        )
    )
    fig.update_layout(**base_layout(title, height=560))
    fig.update_xaxes(title_text=t(lang, "axis_bn_per_move"), title_font=dict(color=C["muted"]))
    # Niveaux répartis entre les deux graphiques pour ne pas surcharger :
    #   "walls"  (GEX) : murs de gamma — c'est là qu'ils se lisent
    #   "regime" (DEX) : bascules de régime et bornes de move attendu
    items = [dict(y=spot, label="Spot", color=C["spot"], dash="dot", side="right")]
    if level_set == "walls":
        for key, color, label in (("call_wall", C["cw"], "Call Wall"),
                                  ("put_support", C["ps"], "Put Support")):
            v = (keys or {}).get(key)
            if v is not None:
                items.append(dict(y=xf(v), label=label, color=color,
                                  dash="solid", width=1.5, side="right"))
        if levels is not None and not levels.empty:
            labels = wall_labels(levels)
            for lv in levels.itertuples():
                # rang ET prix : les murs sont seuls du côté gauche depuis que
                # les niveaux de régime sont passés sur le graphe DEX, la place
                # est donc disponible
                items.append(dict(y=xf(lv.strike), label=labels[lv.strike],
                                  color=C["lvl"], dash="dashdot", side="left"))
    else:
        items += [dict(y=zg, label="Gamma Flip", color=C["zg"], side="left"),
                  dict(y=hvl, label="HVL", color=C["hvl"], side="left")]
        for key, label in (("d1_max", "1D Max"), ("d1_min", "1D Min")):
            v = (keys or {}).get(key)
            if v is not None:
                items.append(dict(y=xf(v), label=label, color=C["d1"],
                                  dash="dot", width=1.5, side="right"))
    _draw_levels(fig, items, lo, hi)
    return fig


def available_flow_days(symbol: str) -> list[str]:
    root = SETTINGS.data_dir / "flows" / symbol
    if not root.exists():
        return []
    return sorted(p.stem for p in root.glob("*.parquet"))


def _apply_user_zoom(lay: dict, relayout: dict | None) -> None:
    """Réapplique un zoom d'axe fait à la souris, lu dans `relayoutData`.

    La heatmap se régénère sur `tick` : sans cela, chaque rafraîchissement
    remettrait l'échelle des prix à sa vue complète. On ne touche qu'aux axes
    que l'utilisateur a RÉELLEMENT bougés — une plage explicite dans
    relayoutData —, et un double-clic (qui renvoie `axis.autorange: true`)
    laisse repartir en automatique, comme attendu.
    """
    if not relayout:
        return
    for axe in ("yaxis", "xaxis"):
        lo = relayout.get(f"{axe}.range[0]")
        hi = relayout.get(f"{axe}.range[1]")
        if lo is not None and hi is not None:
            lay[axe]["range"] = [lo, hi]
            lay[axe]["autorange"] = False


def heatmap_levels(symbol: str, df: pd.DataFrame, spot: float,
                   window: float = 0.04, shown: list[str] | None = None,
                   ref: float | None = None) -> dict | None:
    """Profil de gamma par strike et niveaux de la heatmap, en prix NATIFS du
    sous-jacent (aucune transposition) : un seul calcul pour l'affichage en
    direct (`_heatmap_inputs`) et pour le replay de la séance (gex/replay.py,
    qui enregistre ce dictionnaire chaque minute). None si aucun strike dans
    la fenêtre. `shown` (checklist de l'onglet) évite de calculer les niveaux
    non affichés ; None = tous (replay)."""
    want = (lambda k: True) if shown is None else (lambda k: k in shown)
    lo, hi = spot * (1 - window), spot * (1 + window)
    sel = df[df["strike"].between(lo, hi)]
    if sel.empty:
        return None
    oi = metrics.gex_by_strike_weighted(sel, spot, "open_interest") / 1e9
    vol = metrics.gex_by_strike_weighted(sel, spot, "volume") / 1e9
    # Murs classés au spot structurel (clôture veille), comme partout ailleurs.
    # `ref` : clôture de la veille d'une séance PASSÉE (replay reconstruit)
    _ref = ref if ref is not None else ref_spot(symbol, spot)
    keys = metrics.key_levels(sel, spot, ref_spot=_ref, all_expiries=True)
    walls = (metrics.top_gex_levels(sel, ref_spot=_ref, all_expiries=True)
             if want("gex_walls") else pd.DataFrame())
    labels = wall_labels(walls) if not walls.empty else {}
    strikes = sorted(set(oi.index) | set(vol.index))
    return {"spot": float(spot), "lo": float(lo), "hi": float(hi),
            "profile": [(float(k), float(oi.get(k, 0.0)), float(vol.get(k, 0.0)))
                        for k in strikes],
            "zero_gamma": metrics.zero_gamma(df, spot) if want("zero_gamma") else None,
            "hvl": (metrics.zero_gamma(df, spot, weight_col="volume")
                    if want("hvl") else None),
            **{k: keys.get(k) for k in ("call_wall", "put_support", "d1_min", "d1_max")},
            "walls": [(float(lv.strike), labels.get(lv.strike, "GEX"))
                      for lv in walls.itertuples()] if not walls.empty else []}


def heatmap_items(lv: dict, levels_shown: list[str], xf, lang: str) -> list[dict]:
    """Repères horizontaux de la heatmap d'après `heatmap_levels`, choisis par
    la checklist de l'onglet — seul le spot reste toujours affiché, comme
    référence de lecture systématique."""
    items = [dict(y=xf(lv["spot"]), label=t(lang, "legend_spot"), color=C["spot"], dash="dot")]
    if "zero_gamma" in levels_shown and lv.get("zero_gamma") is not None:
        items.append(dict(y=xf(lv["zero_gamma"]), label="Gamma Flip", color=C["zg"], dash="dash"))
    if "hvl" in levels_shown and lv.get("hvl") is not None:
        items.append(dict(y=xf(lv["hvl"]), label="HVL", color=C["hvl"], dash="dash"))
    for opt_key, key, color, label in (
        ("call_wall", "call_wall", C["cw"], "Call Wall"),
        ("put_support", "put_support", C["ps"], "Put Support"),
        ("d1", "d1_min", C["d1"], "1D Min"),
        ("d1", "d1_max", C["d1"], "1D Max"),
    ):
        if opt_key in levels_shown and lv.get(key) is not None:
            items.append(dict(y=xf(lv[key]), label=label, color=color, dash="dash"))
    if "gex_walls" in levels_shown:
        for strike, label in lv.get("walls") or ():
            items.append(dict(y=xf(strike), label=label, color=C["lvl"], dash="dot"))
    return items


def _heatmap_inputs(symbol: str, lang: str, day: str | None, window: float, xf,
                    unit: str | None, levels_shown: list[str] | None) -> dict:
    """Données de la heatmap (profil de gamma + parcours du prix + niveaux),
    partagées par la figure Plotly (PNG du bot) et le graphique Lightweight
    Charts du dashboard : un seul calcul, deux rendus. `error` renseigné quand
    il n'y a rien à tracer."""
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    title = guided(t(lang, "heat_title", day=day), "heat")
    xf = xf or (lambda v: v)
    levels_shown = (levels_shown if levels_shown is not None
                    else ["zero_gamma", "call_wall", "put_support"])

    df, spot = _chain_for_day(symbol, day)
    if df is None or df.empty or not spot:
        return {"title": title, "error": t(lang, "heat_none", day=day)}

    # Parcours du prix : si l'échelle affichée est un future qui a SON PROPRE
    # historique (NQ/ES), on le prend tel quel — inutile de transposer une
    # approximation quand le prix réel existe déjà à cette échelle. Sinon on
    # retombe sur l'historique du symbole natif, passé par xf.
    # Future NQ/ES : séance CME complète, depuis l'ouverture Globex de 18h00
    # la veille (bougies de la nuit comprises) et bougie en cours en direct.
    path, native_price, globex = None, False, False
    if unit and unit in ("NQ", "ES") and unit != symbol:
        alt = _futures_overlay(unit, day)
        if alt is not None and not alt.empty:
            path, native_price, globex = alt, True, True
    if path is None and symbol in ("NQ", "ES"):
        path = _futures_overlay(symbol, day)
        globex = path is not None and not path.empty
    if path is None:
        path = _price_overlay(symbol, day)

    lv = heatmap_levels(symbol, df, spot, window, levels_shown)
    if lv is None:
        return {"title": title, "error": t(lang, "no_data_window")}
    items = heatmap_items(lv, levels_shown, xf, lang)
    lo, hi = lv["lo"], lv["hi"]
    oi = pd.Series({k: o for k, o, _ in lv["profile"]}, dtype=float)
    vol = pd.Series({k: v for k, _, v in lv["profile"]}, dtype=float)
    # fenêtre de temps : la séance cash pour un indice ; toute la séance
    # Globex chargée pour un future (sinon la nuit serait hors champ)
    if globex:
        span = list(to_local(pd.Series([path["timestamp"].iloc[0],
                                         max(path["timestamp"].iloc[-1],
                                             pd.Timestamp(f"{day} 16:15"))])))
    else:
        span = _session_range(day)
    return {"title": title, "error": None, "day": day, "spot": spot, "path": path,
            "native_price": native_price, "oi": oi, "vol": vol, "items": items,
            "lo": lo, "hi": hi, "span": span}


def heatmap_fig(symbol: str, lang: str, day: str | None = None,
                window: float = 0.04, xf=None, unit: str | None = None,
                levels_shown: list[str] | None = None,
                relayout: dict | None = None) -> go.Figure:
    """Profil de gamma en barres + parcours du prix, sur un axe de prix commun.

    Deux échelles horizontales partagent l'axe vertical des prix : les barres
    se lisent en $Bn sur l'axe du haut, le prix en heures sur celui du bas.
    C'est ce partage qui fait tout l'intérêt — on voit immédiatement si le
    marché évolue au contact d'une concentration de gamma ou à distance.

    Deux pondérations sont tracées. L'open interest décrit le positionnement
    installé ; le volume du jour, ce qui se traite et donc se couvre
    maintenant. Un strike lourd en volume mais absent en open interest est un
    niveau qui prend de l'importance en séance.
    """
    xf = xf or (lambda v: v)
    h = _heatmap_inputs(symbol, lang, day, window, xf, unit, levels_shown)
    title = h["title"]
    if h["error"]:
        return empty_fig(h["error"], title)
    day, spot, path, native_price = h["day"], h["spot"], h["path"], h["native_price"]
    oi, vol, items, lo, hi = h["oi"], h["vol"], h["items"], h["lo"], h["hi"]

    fig = go.Figure()
    # Barres épaisses (open interest) en fond, barres fines (volume) devant :
    # superposées plutôt que côte à côte, l'écart entre les deux se lit d'un
    # coup d'œil sur un même strike.
    for serie, name, width, colors in (
        (oi, t(lang, "legend_gex_oi"), 0.75, (C["pos"], C["neg"])),
        (vol, t(lang, "legend_gex_vol"), 0.38, ("#7fb2ee", "#f0a1a1")),
    ):
        if serie.empty:
            continue
        v = serie.to_numpy()
        # Toutes les barres partent de zéro vers la droite : la longueur est la
        # magnitude, directement comparable d'un strike à l'autre, et la couleur
        # porte le signe. Les tracer de part et d'autre de zéro obligerait à
        # comparer deux demi-échelles opposées.
        fig.add_bar(
            y=xf(serie.index.to_numpy()), x=np.abs(v), orientation="h", name=name,
            width=_bar_width(xf(serie.index.to_numpy())) * width,
            marker=dict(color=np.where(v >= 0, colors[0], colors[1]),
                        line=dict(width=0)),
            xaxis="x2", customdata=v,
            hovertemplate=(f"{t(lang, 'hover_strike')} %{{y}}<br>{name}"
                           " %{customdata:+.2f} $Bn<extra></extra>"),
        )

    if path is not None and not path.empty:
        ts = to_local(path["timestamp"])
        # bougies véritables si open/high/low/close sont distincts quelque
        # part (sinon — repli sur les spots de snapshots — les 4 valent la
        # même chose et une bougie n'aurait aucun sens à tracer)
        has_ohlc = (path["open"] != path["close"]).any() or (path["high"] != path["low"]).any()
        _id = (lambda v: v) if native_price else xf
        if has_ohlc:
            fig.add_candlestick(
                x=ts, open=_id(path["open"].to_numpy()), high=_id(path["high"].to_numpy()),
                low=_id(path["low"].to_numpy()), close=_id(path["close"].to_numpy()),
                name=t(lang, "legend_spot"), increasing=dict(line=dict(color=C["pos"])),
                decreasing=dict(line=dict(color=C["neg"])),
            )
        else:
            fig.add_scatter(x=ts, y=_id(path["close"].to_numpy()),
                            mode="lines", name=t(lang, "legend_spot"),
                            line=dict(color="#22d3ee", width=1.3),
                            hovertemplate=(f"%{{x|%H:%M}}<br>{t(lang, 'legend_spot')}"
                                           " %{y:.0f}<extra></extra>"))

    _draw_levels(fig, items, xf(lo), xf(hi))

    lay = with_legend(base_layout(title, height=560))
    lay["barmode"] = "overlay"
    lay["yaxis"]["title"] = dict(text=t(lang, "heat_axis_strike"),
                                 font=dict(color=C["muted"]))
    # Déverrouille l'axe des prix : le montage à deux axes X superposés le
    # passait en fixedrange automatiquement, ce qui empêchait TOUT zoom
    # vertical (la molette ne bougeait que l'horizontale). Explicitement à
    # False, on peut resserrer la fenêtre de prix à la molette ou en glissant
    # sur l'axe — et _apply_user_zoom rend ce zoom persistant.
    lay["yaxis"]["fixedrange"] = False
    lay["xaxis"]["title"] = dict(text=t(lang, "heat_axis_time"),
                                 font=dict(color=C["muted"]))
    # Type déclaré explicitement : les seules traces portant des données sont
    # les barres, qui vivent sur le second axe. Sans cela Plotly ne peut pas
    # deviner que l'axe du bas est temporel et l'affiche en nanosecondes.
    lay["xaxis"]["type"] = "date"
    lay["xaxis"]["tickformat"] = "%H:%M"
    # Fenêtre fixée sur la séance : sans cela, une journée peu fournie écrase
    # l'échelle sur quelques minutes et le graphique devient illisible.
    lay["xaxis"]["range"] = h["span"]
    # Persistance de l'état d'interaction : la heatmap se régénère toutes les
    # quelques secondes (callback sur `tick`). Sans uirevision, un zoom manuel
    # sur l'axe des prix — pour resserrer la fenêtre — serait remis à zéro à
    # chaque rafraîchissement. La clé garde le zoom tant que le CONTEXTE ne
    # change pas ; elle exclut volontairement `levels_shown` (basculer un
    # niveau ne doit pas recadrer) et la langue, mais inclut symbole/jour/
    # échelle/fenêtre, où un recadrage automatique EST voulu.
    lay["uirevision"] = f"{symbol}-{day}-{unit}-{window}"
    # Réapplique le zoom manuel courant (cf. _apply_user_zoom). Placé APRÈS la
    # plage de séance par défaut : si l'utilisateur a resserré, sa fenêtre
    # prime ; sinon on garde la vue complète de la séance.
    _apply_user_zoom(lay, relayout)
    # axe des barres en haut, superposé à l'axe temps
    lay["xaxis2"] = dict(overlaying="x", side="top", showgrid=False,
                         zeroline=True, zerolinecolor=C["axis"],
                         rangemode="tozero",   # ancrage à gauche
                         tickfont=dict(color=C["muted"]),
                         title=dict(text=t(lang, "heat_axis_bn"),
                                    font=dict(color=C["muted"])))
    fig.update_layout(**lay)
    return fig


_LW_DASH = {"dash": 2, "dot": 1, "solid": 0}


def heatmap_spec(symbol: str, lang: str, day: str | None = None, window: float = 0.04,
                 unit: str | None = None, levels_shown: list[str] | None = None) -> dict:
    """Heatmap en Lightweight Charts : parcours du prix (bougies 1 min) avec
    le profil de gamma par strike en barres horizontales sur le bord droit —
    le même rendu que l'indicateur « Σ Profil gamma » de /scalp v2
    (gex/assets/gex-profile-overlay.js) — et les niveaux choisis."""
    from . import lwspec
    xf, _, _ = _transform_for(symbol, unit)
    h = _heatmap_inputs(symbol, lang, day, window, xf, unit, levels_shown)
    spec = {"title": lwspec._clean_title(h["title"]), "message": h["error"], "height": 560,
            # couleurs de gex-profile-overlay.js : vert = net call, rouge = net
            # put ; barre épaisse pâle = open interest, fine vive = volume
            "legend": [{"name": t(lang, "legend_gex_oi"), "color": "rgba(25, 158, 112, 0.45)"},
                       {"name": t(lang, "legend_gex_vol"), "color": "rgba(25, 158, 112, 0.85)"},
                       {"name": t(lang, "legend_heat_sign"), "color": "rgba(230, 103, 103, 0.85)"}],
            "range": None, "rangeButtons": False, "series": [], "lines": [],
            "profile": [], "priceRange": None,
            # longueur max des barres de gamma : 65 % de la largeur (30 % sur
            # /scalp v2, où elles ne doivent pas masquer les bougies récentes)
            "profileWidth": 0.65}
    if h["error"]:
        return spec
    path, native = h["path"], h["native_price"]
    if path is not None and not path.empty:
        ts = lwspec._epoch(to_local(path["timestamp"]))
        conv = (lambda v: v) if native else xf
        o, hi, lo, c = (np.asarray(conv(path[k].to_numpy()), dtype=float)
                        for k in ("open", "high", "low", "close"))
        ok = np.isfinite(ts) & np.isfinite(c)
        order = np.argsort(ts[ok], kind="stable")
        rows = list(zip(*(a[ok][order] for a in (ts, o, hi, lo, c))))
        has_ohlc = (path["open"] != path["close"]).any() or (path["high"] != path["low"]).any()
        seen, data = set(), []
        for tt, oo, hh, ll, cc in rows:
            if tt in seen:
                continue
            seen.add(tt)
            data.append({"time": float(tt), "open": float(oo), "high": float(hh),
                         "low": float(ll), "close": float(cc)} if has_ohlc
                        else {"time": float(tt), "value": float(cc)})
        spec["series"].append({
            "name": t(lang, "legend_spot"), "type": "Candlestick" if has_ohlc else "Line",
            "pane": 0, "scale": "right",
            "options": ({"upColor": C["pos"], "downColor": C["neg"], "wickUpColor": C["pos"],
                         "wickDownColor": C["neg"], "borderVisible": False} if has_ohlc
                        else {"color": "#22d3ee", "lineWidth": 1, "priceLineVisible": False}),
            "data": data})
    strikes = sorted(set(h["oi"].index) | set(h["vol"].index))
    spec["profile"] = [{"price": float(xf(np.array([k]))[0]), "oi": float(h["oi"].get(k, 0.0)),
                        "vol": float(h["vol"].get(k, 0.0))} for k in strikes]
    spec["lines"] = [{"series": 0, "price": float(it["y"]), "color": it["color"],
                      "title": it["label"], "style": _LW_DASH.get(it.get("dash"), 2),
                      "axisLabel": True} for it in h["items"]]
    spec["priceRange"] = [float(xf(np.array([h["lo"]]))[0]), float(xf(np.array([h["hi"]]))[0])]
    r = lwspec._epoch(h["span"])
    if np.isfinite(r).all():
        spec["range"] = [float(r[0]), float(r[1])]
    return spec


def heatmap_replay(symbol: str, lang: str, window: float = 0.04, unit: str | None = None,
                   levels_shown: list[str] | None = None, now: float | None = None,
                   day: str | None = None) -> dict:
    """Replay d'une séance (séance CME, depuis l'ouverture Globex) — celle du
    jour choisi dans le sélecteur de la heatmap (`day`), sinon la séance en
    cours. Images enregistrées chaque minute (gex/replay.py), complétées pour
    les heures non enregistrées par les chaînes sauvegardées sur disque
    (`replay.from_snapshots`, une image par chaîne) :
    la heatmap complète actuelle (`base`, bougies comprises) et les images
    enregistrées chaque minute par gex/replay.py (`frames`), déjà mises à
    l'échelle affichée et filtrées par la checklist des niveaux — le
    navigateur n'a plus qu'à les rejouer. Transposition (`unit`) au ratio
    ACTUEL, comme la heatmap en direct."""
    from . import replay
    levels_shown = (levels_shown if levels_shown is not None
                    else ["zero_gamma", "call_wall", "put_support"])
    current = replay._session_day(time.time() if now is None else now)
    session = day or current
    base = heatmap_spec(symbol, lang, day if day and day != current else None,
                        window, unit, levels_shown)
    sym = symbol if symbol in replay.SYMBOLS else None
    raw = replay.load(sym, session) if sym else []
    if sym:
        # heures sans image enregistrée (avant la mise en place du replay, ou
        # séance passée) : images reconstruites depuis les chaînes sauvegardées
        first = raw[0]["t"] if raw else float("inf")
        raw = [f for f in replay.from_snapshots(sym, session, window) if f["t"] < first] + raw
    xf, _, _ = _transform_for(symbol, unit)
    conv = lambda v: float(xf(np.array([v]))[0])  # noqa: E731
    frames = []
    for f in raw:
        lv = {**f, "walls": [tuple(w) for w in f.get("walls") or ()]}
        items = heatmap_items(lv, levels_shown, conv, lang)
        frames.append({
            "t": f["t"],
            "lines": [{"series": 0, "price": float(it["y"]), "color": it["color"],
                       "title": it["label"], "style": _LW_DASH.get(it.get("dash"), 2),
                       "axisLabel": True} for it in items],
            "profile": [{"price": conv(k), "oi": o, "vol": v} for k, o, v in f["profile"]]})
    return {"symbol": symbol, "session": session, "base": base, "frames": frames,
            "message": None if frames else t(lang, "replay_empty")}


def _session_range(day: str) -> list:
    """Bornes de la séance américaine (9h30-16h15 ET), en heure locale."""
    bounds = pd.Series([pd.Timestamp(f"{day} 09:30"), pd.Timestamp(f"{day} 16:15")])
    return list(to_local(bounds))


def _chain_for_day(symbol: str, day: str) -> tuple[pd.DataFrame | None, float | None]:
    """Chaîne de référence d'une séance et son spot.

    Pour la journée en cours on prend l'état vivant, plus frais que le dernier
    snapshot persisté ; pour une séance passée, le dernier snapshot du jour.
    """
    # Séance passée comme séance en cours : dxFeed s'il a laissé des
    # snapshots, CBOE sinon — la même règle partout, y compris pour relire
    # l'historique.
    if day != datetime.now(ET).strftime("%Y-%m-%d"):
        rt = scheduler_native_key(symbol)
        alt = store.load_last_snapshot(rt, day)
        if alt is not None and not alt.empty and "spot" in alt.columns:
            return alt, float(alt["spot"].iloc[0])
    if day == datetime.now(ET).strftime("%Y-%m-%d"):
        st = chain_state(symbol)
        with STATE.lock:
            df, snap = st.enriched, st.snapshot
        if df is not None and snap is not None:
            return df, snap.spot
    df = store.load_last_snapshot(symbol, day)
    if df is None or df.empty:
        return None, None
    spot = float(df["spot"].iloc[0]) if "spot" in df.columns else None
    return df, spot


def _futures_overlay(symbol: str, day: str) -> pd.DataFrame | None:
    """Bougies d'un future NQ/ES pour la heatmap, sur la séance CME : la
    séance EN COURS (depuis 18h00 ET la veille, bougie live comprise) si `day`
    est aujourd'hui ; sinon de 18h00 la veille de `day` à 17h00 ce jour-là."""
    today = datetime.now(ET).strftime("%Y-%m-%d")
    cols = ["timestamp", "open", "high", "low", "close"]
    if day == today:
        bars, used = futures_session_bars(symbol, _futures_last_price(symbol))
        if not bars.empty and used == today:
            return bars.sort_values("timestamp")[cols].reset_index(drop=True)
    d0 = pd.Timestamp(day)
    start, end = d0 - pd.Timedelta(hours=6), d0 + pd.Timedelta(hours=17)
    parts = [store.load_prices(symbol, x) for x in ((d0 - pd.Timedelta(days=1)).strftime("%Y-%m-%d"), day)]
    parts = [p for p in parts if not p.empty]
    if not parts:
        return None
    px = pd.concat(parts, ignore_index=True)
    ts = pd.to_datetime(px["timestamp"])
    px = px[(ts >= start) & (ts < end)]
    return px.sort_values("timestamp")[cols].reset_index(drop=True) if not px.empty else None


def _price_overlay(symbol: str, day: str) -> pd.DataFrame | None:
    """Parcours du prix pour le heatmap : bougies 1 min (open/high/low/close),
    à défaut les spots des snapshots (plus grossiers, une seule valeur par
    pull — open=high=low=close, pas de vraies bougies possibles avec ça)."""
    px = store.load_prices(symbol, day)
    if not px.empty:
        return px.sort_values("timestamp")[["timestamp", "open", "high", "low", "close"]]
    h = store.load_history(symbol)
    if h.empty:
        return None
    hts = pd.to_datetime(h["timestamp"])
    sel = h[hts.dt.strftime("%Y-%m-%d") == day].sort_values("timestamp")
    if sel.empty:
        return None
    out = sel[["timestamp", "spot"]].rename(columns={"spot": "close"})
    out["open"] = out["high"] = out["low"] = out["close"]
    return out


def gamma_flow_fig(symbol: str, lang: str, day: str | None = None,
                   series: list[str] | None = None) -> go.Figure:
    """Gamma échangé cumulé sur la séance, calls contre puts.

    L'équivalent d'un CVD appliqué au gamma : chaque pas de temps ajoute le
    gamma des contrats qui se sont traités, compté positif sur les calls et
    négatif sur les puts. La divergence entre les deux courbes montre de quel
    côté afflue le flux — un décrochage des puts signale un marché qui se
    charge en gamma déstabilisant, terrain d'un retournement.

    Même limite que le flux delta : le sens taker n'est pas observable dans ce
    feed. On mesure l'activité pondérée par le gamma, pas un flux signé.
    """
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    flows, src = flow_source(symbol, day, ("net_gamma_calls", "net_gamma_puts"))
    signe = src == "dxfeed"
    title = guided(t(lang, "gflow_title_signed" if signe else "gflow_title"), "gflow")
    col_c, col_p = ("net_gamma_calls", "net_gamma_puts") if signe else ("gflow_calls", "gflow_puts")
    if flows.empty or col_c not in flows.columns:
        # colonnes absentes = journée collectée avant l'ajout de cette mesure
        return empty_fig(t(lang, "no_flow_day", day=day), title)
    series = series if series is not None else ["calls", "puts", "net"]
    ts = to_local(flows["timestamp"])
    calls = np.cumsum(flows[col_c].fillna(0.0).to_numpy()) / 1e9
    puts = np.cumsum(flows[col_p].fillna(0.0).to_numpy()) / 1e9
    net = calls + puts

    fig = go.Figure()
    for key, y, name, color in (("calls", calls, t(lang, "legend_gcalls"), C["pos"]),
                                ("puts", puts, t(lang, "legend_gputs"), C["neg"])):
        if key not in series:
            continue
        fig.add_scatter(x=ts, y=y, mode="lines", name=name,
                        line=dict(color=color, width=1.5),
                        hovertemplate=f"%{{x|%H:%M}}<br>{name}: %{{y:+.2f}} $Bn<extra></extra>")
    if "net" in series:
        fig.add_scatter(x=ts, y=net, mode="lines", name=t(lang, "legend_gnet"),
                        line=dict(color=C["ink"], width=2),
                        hovertemplate=f"%{{x|%H:%M}}<br>{t(lang, 'legend_gnet')}: %{{y:+.2f}} $Bn<extra></extra>")
    lay = with_legend(base_layout(title, height=320))
    lay["yaxis"]["title"] = dict(text=t(lang, "axis_gflow_bn"),
                                 font=dict(color=C["muted"]))
    fig.update_layout(**lay)
    fig.add_hline(y=0, line_color=C["axis"], line_width=1)
    return fig


def tape_day(symbol: str, day: str) -> pd.DataFrame:
    """Barres 1 min du flux OPRA d'une journée : le disque (barres achevées,
    vidé toutes les 30 s) plus, pour la journée en cours, les barres encore en
    mémoire et la minute EN COURS (TAPE.live_rows). C'est ce qui rend les
    graphiques de flux vivants à la seconde au lieu d'attendre le flush."""
    from .flowtape import TAPE
    disk = store.load_tape(symbol, day)
    live = pd.DataFrame(TAPE.live_rows(symbol))
    if not live.empty:
        live = live[pd.to_datetime(live["timestamp"]).dt.strftime("%Y-%m-%d") == day]
    if not live.empty:
        # la minute en cours (et celles en attente de flush) écrasent le disque
        disk = live if disk.empty else pd.concat([disk, live], ignore_index=True)
    if disk.empty:
        return disk
    return (disk.drop_duplicates(subset="timestamp", keep="last")
            .sort_values("timestamp").reset_index(drop=True))


def flow_source(symbol: str, day: str, dx_cols: tuple[str, ...]):
    """(données, source) pour les graphiques de flux, selon UNE règle unique :
    dxFeed s'il est disponible, CBOE sinon.

    C'est la même règle que `chain_state` applique aux chaînes, et elle vaut
    pour tout ce qui s'affiche — sinon l'abonnement temps réel ne sert à rien.
    `tape/` porte le flux réellement SIGNÉ (côté agresseur donné par la
    source) ; `flows/` le proxy Δvolume×δ calculé sur CBOE, non signé et
    délayé de 15 min.

    `dx_cols` : les colonnes dont l'appelant a BESOIN côté dxFeed. Le choix se
    fait sur leur présence, pas sur la seule existence du fichier — une
    journée collectée avant l'ajout d'une mesure a bien un fichier `tape/`,
    mais sans la colonne. Sans ce test, le graphique recevait le tableau
    dxFeed puis y cherchait des colonnes CBOE, et s'affichait VIDE (constaté
    sur les captures du guide, sur le gamma échangé du 2026-07-29).

    ⚠️ Les deux ne couvrent PAS le même périmètre : le proxy CBOE porte sur
    toute la chaîne, le flux signé sur la fenêtre souscrite par flowtape
    (±1,5 %, 2 échéances). Les amplitudes ne sont donc pas comparables d'une
    source à l'autre — d'où la source rendue avec les données, pour que le
    titre du graphique le dise au lieu de le laisser deviner.
    """
    tape = tape_day(symbol, day)
    if not tape.empty and all(c in tape.columns for c in dx_cols):
        return tape, "dxfeed"
    return store.load_flows(symbol, day), "cboe"


def _fmt_notional(v) -> str:
    """Notionnel en $ / k$ / M$ selon l'ordre de grandeur, sans jamais afficher
    « 0 k$ » : un petit ticket vaut quelques centaines de dollars, pas zéro."""
    if not v:
        return "—"
    if v >= 1e6:
        return f"{v / 1e6:.1f} M$"
    if v >= 1e3:
        return f"{v / 1e3:.0f} k$"
    return f"{v:.0f} $"


def tape_table(symbol: str, lang: str, min_size: float = 0.0,
               include_combos: bool = True) -> html.Div:
    """Tableau des dernières transactions du sous-jacent, les plus récentes en
    haut (cf. flowtape.recent_prints).

    Le côté agresseur colore la ligne : vert = acheteur, rouge = vendeur —
    la même sémantique que partout dans le tableau. Les jambes de combos sont
    grisées et signalées, jamais fondues dans le flux directionnel.
    """
    from .flowtape import TAPE

    rows = TAPE.recent_prints(symbol, min_size=min_size,
                              include_combos=include_combos, limit=60)
    if not rows:
        etat, _ = TAPE.status()
        msg = (t(lang, "tape_empty_off") if etat == "off"
               else t(lang, "tape_empty_wait"))
        return html.Div(msg, className="hint")

    entete = [t(lang, k) for k in ("tape_col_time", "tape_col_contract",
                                   "tape_col_side", "tape_col_size",
                                   "tape_col_price", "tape_col_notional")]
    trs = [html.Tr([html.Th(h) for h in entete])]
    for r in rows:
        achat = r["side"] == "BUY"
        vente = r["side"] == "SELL"
        couleur = C["pos"] if achat else C["neg"] if vente else C["muted"]
        contrat = (f"{int(r['strike'])}{r['type']}"
                   if r["strike"] is not None and r["type"] else "—")
        side_txt = ("ACHAT" if achat else "VENTE" if vente else "?")
        # heure locale de la machine (= celle de l'utilisateur, l'appli tourne
        # chez lui), cohérente avec to_local() utilisé sur tous les graphes.
        # r["t"] est un epoch absolu, donc la conversion de fuseau est exacte.
        heure = datetime.fromtimestamp(r["t"], tz=LOCAL_TZ).strftime("%H:%M:%S")
        notio = _fmt_notional(r["notional"])
        prix = f"{r['price']:.2f}" if r["price"] is not None else "—"
        style = {"color": couleur}
        if r["combo"]:
            style = {"color": C["muted"], "opacity": "0.65"}
        trs.append(html.Tr([
            html.Td(heure, className="tape-td tape-mono"),
            html.Td([contrat, html.Span(" ⛓", title=t(lang, "tape_combo"))]
                    if r["combo"] else contrat, className="tape-td"),
            html.Td(side_txt, className="tape-td", style={"color": couleur,
                                                          "fontWeight": "600"}),
            html.Td(f"{int(r['size'])}", className="tape-td tape-mono tape-num"),
            html.Td(prix, className="tape-td tape-mono tape-num"),
            html.Td(notio, className="tape-td tape-mono tape-num"),
        ], style=style))
    return html.Table(trs, className="tape-table")


def tape_fig(symbol: str, lang: str, day: str | None = None,
             series: list[str] | None = None) -> go.Figure:
    """Order flow SIGNÉ cumulé sur la séance (cf. gex/flowtape.py).

    À ne pas confondre avec `flow_fig` / `gamma_flow_fig` juste au-dessus :
    ceux-là mesurent une activité pondérée, sans savoir qui a agressé le
    carnet. Ici le côté vient de la source (`aggressorSide`), donc la courbe
    dit réellement si les preneurs de liquidité ont acheté ou vendu.

    Monte = les agresseurs achètent net, descend = ils vendent net. Les
    jambes de combos sont exclues du net (elles ne sont pas directionnelles)
    et les prints sont pondérés par leur taille, jamais comptés à l'unité.
    """
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    tape = tape_day(symbol, day)
    title = guided(t(lang, "tape_title"), "tape")
    if tape.empty:
        return empty_fig(t(lang, "no_tape_day", day=day), title)
    series = series if series is not None else ["net", "calls", "puts"]
    tape = tape.sort_values("timestamp")
    ts = to_local(tape["timestamp"])
    # Courbe pondérée par le DELTA, pas par le nombre de contrats : c'est ce
    # qui en fait une mesure d'impact de couverture (cf. gex/flowtape.py).
    # Les journées collectées avant l'ajout de cette colonne retombent sur le
    # décompte de contrats plutôt que d'afficher une courbe plate.
    # Cumul remis à zéro à l'open US (9h30 ET) : le pré-marché se cumule à part,
    # la séance repart de 0 (deux segments, la courbe saute à l'ouverture).
    apres_open = (tape["timestamp"] >= pd.Timestamp(f"{day} 09:30")).to_numpy()

    def cum(col: str) -> np.ndarray:
        v = tape[col].fillna(0.0).to_numpy()
        out = np.cumsum(np.where(apres_open, 0.0, v))
        out[apres_open] = np.cumsum(v[apres_open])
        return out

    if "net_delta" in tape.columns:
        net = cum("net_delta") / 1e6
        unit, axis = t(lang, "unit_musd"), t(lang, "axis_tape_delta")
    else:
        net = cum("net_contracts")
        unit, axis = t(lang, "unit_contracts"), t(lang, "axis_tape")
    calls = cum("net_calls")
    puts = cum("net_puts")

    fig = go.Figure()
    if "net" in series:
        fig.add_scatter(x=ts, y=net, mode="lines", name=t(lang, "legend_tape_net"),
                        line=dict(color=C["ink"], width=2.2),
                        hovertemplate=(f"%{{x|%H:%M}}<br>{t(lang, 'legend_tape_net')}:"
                                       f" %{{y:+,.1f}} {unit}<extra></extra>"))
    # calls et puts restent en CONTRATS, sur leur propre axe : mélanger deux
    # unités sur une même échelle donnerait une lecture fausse
    for key, y, name, color in (
        ("calls", calls, t(lang, "legend_tape_calls"), C["pos"]),
        ("puts", puts, t(lang, "legend_tape_puts"), C["neg"]),
    ):
        if key not in series:
            continue
        fig.add_scatter(x=ts, y=y, mode="lines", name=name, yaxis="y2",
                        line=dict(color=color, width=1.3, dash="dot"),
                        hovertemplate=(f"%{{x|%H:%M}}<br>{name}: %{{y:+,.0f}}"
                                       f" {t(lang, 'unit_contracts')}<extra></extra>"))
    lay = with_legend(base_layout(title, height=340))
    lay["yaxis"]["title"] = dict(text=axis, font=dict(color=C["muted"]))
    # marge droite élargie : sans elle le titre du second axe se dessine
    # PAR-DESSUS les courbes (constaté sur les captures du guide)
    lay["margin"]["r"] = 64
    lay["yaxis2"] = dict(overlaying="y", side="right", showgrid=False,
                         zeroline=False, tickfont=dict(color=C["muted"]),
                         title=dict(text=t(lang, "axis_tape"),
                                    font=dict(color=C["muted"]), standoff=8))
    fig.update_layout(**lay)
    fig.add_hline(y=0, line_color=C["axis"], line_width=1)
    return fig


HEDGE_COLS = ("hedge_call_buy", "hedge_put_sell", "hedge_put_buy", "hedge_call_sell")
LIVE_WINDOW_S = 300        # mode live : 5 min glissantes, une barre par seconde


def hedge_frame(symbol: str, day: str, window_min: int = 15) -> pd.DataFrame:
    """Barres 1 min de couverture dealers du jour : disque + minute en cours
    (mémoire). Les journées écrites avant l'ajout des colonnes `hedge_*` donnent
    des zéros plutôt qu'une erreur. `window_min` = 0 : toute la séance."""
    disk = tape_day(symbol, day)
    if disk.empty:
        return disk
    df = disk.copy()
    for c in HEDGE_COLS:
        if c not in df.columns:
            df[c] = 0.0
        df[c] = df[c].fillna(0.0)
    # Reset à l'open US (9h30 ET = 15h30 Paris) : une fois la séance ouverte,
    # ni la fenêtre glissante ni le cumul ne remontent avant l'ouverture. Avant
    # l'open, on garde tout le pré-marché du jour.
    start = None
    if window_min:
        start = df["timestamp"].max() - pd.Timedelta(minutes=window_min)
    open_ts = pd.Timestamp(f"{day} 09:30")
    if (df["timestamp"] >= open_ts).any():
        start = open_ts if start is None else max(start, open_ts)
    if start is not None:
        df = df[df["timestamp"] >= start]
    return df.reset_index(drop=True)


def _hedge_series(symbol: str, window_min: int, day: str):
    """Calcul partagé par `hedge_fig` (Plotly, /scalpv1) et
    `scalp_v2_hedge_data` (JSON, /scalp v2 Lightweight Charts) — même
    donnée, deux rendus. Renvoie `(ts, cats, cum, live, xrange)` ou `None`
    si rien à montrer (cf. docstring de `hedge_fig` pour le détail des
    modes live/fenêtre)."""
    live = window_min < 0          # mode « live » : un point PAR PRINT, fenêtre glissante
    now = time.time()
    if live:
        from .flowtape import TAPE
        pts = TAPE.live_points(symbol, LIVE_WINDOW_S, now)
        if not pts:
            return None
        x0 = now - LIVE_WINDOW_S
        # départ à 0 au bord gauche, un point par print, prolongé jusqu'à
        # « maintenant » : les courbes défilent même sans nouveau print
        epochs = [x0] + [p[0] for p in pts] + [now]
        cats = []
        for k in range(len(HEDGE_COLS)):
            v = np.array([p[1] if p[2] == k else 0.0 for p in pts]) / 1e6
            c = np.concatenate([[0.0], np.cumsum(v)])
            cats.append(np.append(c, c[-1]))
        ts = (pd.to_datetime(epochs, unit="s", utc=True)
              .tz_convert(LOCAL_TZ).tz_localize(None))
        xrange = [ts[0], ts[-1]]
    else:
        df = hedge_frame(symbol, day, window_min)
        if df.empty or not any(df[c].abs().sum() > 0 for c in HEDGE_COLS):
            return None
        ts = to_local(df["timestamp"])
        cats = [np.cumsum(df[c].to_numpy()) / 1e6 for c in HEDGE_COLS]
        xrange = None
    return ts, cats, sum(cats), live, xrange


def hedge_fig(symbol: str, lang: str, window_min: int = 15,
              day: str | None = None) -> go.Figure:
    """Pression de couverture des dealers sur le sous-jacent, en direct.

    Courbe BLANCHE = net cumulé (M$ de sous-jacent que les dealers doivent
    acheter au-dessus de zéro, vendre en dessous). Quatre courbes de couleur =
    le cumul de chaque catégorie : calls achetés (bleu) et puts vendus (bleu
    clair) poussent à l'achat ; puts achetés (rouge) et calls vendus (rose)
    poussent à la vente.

    Mode live (`window_min` < 0) : un point PAR PRINT sur 5 min glissantes, remise
    à zéro au bord gauche. Autres fenêtres : une marche par minute. Lecture de
    flux, pas un signal : on ne sait pas si le dealer ouvre ou ferme, ni à quel
    rythme il se couvre."""
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    title = t(lang, "hedge_title")
    res = _hedge_series(symbol, window_min, day)
    if res is None:
        return empty_fig(t(lang, "hedge_empty"), title)
    ts, cats, cum, live, xrange = res
    total = float(cum[-1])
    verdict = t(lang, "hedge_buy" if total >= 0 else "hedge_sell")
    lab = (f"live {LIVE_WINDOW_S // 60} min" if live else
           f"{window_min} min" if window_min else t(lang, "hedge_session"))
    hfmt = "%H:%M:%S" if live else "%H:%M"
    fig = go.Figure()
    # 4 courbes de cumul par catégorie (mêmes couleurs que les anciennes barres)
    # + la courbe BLANCHE du net ; toutes en marches : un print = un cran
    spec = (("hedge_leg_call_buy", C["pos"]), ("hedge_leg_put_sell", "#8dbbf0"),
            ("hedge_leg_put_buy", C["neg"]), ("hedge_leg_call_sell", "#f0a3a3"))
    for (key, color), y in zip(spec, cats):
        fig.add_scatter(x=ts, y=y, mode="lines", name=t(lang, key),
                        line=dict(color=color, width=1.4, shape="hv"),
                        hovertemplate=(f"%{{x|{hfmt}}}<br>{t(lang, key)}: "
                                       f"%{{y:+.1f}} $M<extra></extra>"))
    fig.add_scatter(x=ts, y=cum, mode="lines", name=t(lang, "hedge_cum"),
                    line=dict(color=C["ink"], width=2.6, shape="hv"),
                    hovertemplate=(f"%{{x|{hfmt}}}<br>{t(lang, 'hedge_cum')}: "
                                   f"%{{y:+.1f}} $M<extra></extra>"))
    lay = with_legend(base_layout(
        f"{title} — {lab} : {total:+.0f} $M → {verdict}", height=340))
    # 5 entrées de légende assez longues : sur une largeur étroite (page /scalp),
    # Plotly les passe sur DEUX lignes plutôt qu'une, et la marge par défaut
    # (pensée pour une seule ligne) laisse la seconde chevaucher le haut des
    # courbes. Marge fixe, pas un réglage utilisateur : le graphe est reconstruit
    # à chaque cycle (2 s), rien de manuel ne survivrait de toute façon.
    lay["margin"]["t"] += 26
    lay["legend"]["y"] = 1.22
    lay["yaxis"]["title"] = dict(text=t(lang, "hedge_axis_cum"),
                                 font=dict(color=C["muted"]))
    if xrange:
        lay["xaxis"]["range"] = xrange
    # horodatage à la SECONDE sur l'axe en live (sinon la minute)
    lay["xaxis"]["tickformat"] = "%H:%M:%S" if live else "%H:%M"
    fig.update_layout(**lay)
    fig.add_hline(y=0, line_color=C["axis"], line_width=1)
    return fig


_HEDGE_FIG_CACHE: dict[tuple, tuple[float, go.Figure]] = {}
HEDGE_FIG_CACHE_S = 2.0


def cached_hedge_fig(symbol: str, lang: str, window_min: int = 15,
                     day: str | None = None) -> go.Figure:
    """`hedge_fig`, mis en cache quelques secondes (2026-10-05, urgence
    serveur en fin d'après-midi — 1ère séance sous charge réelle prolongée).

    `hedge_fig` est recalculée en entier (go.Figure complète, 5 traces) à
    CHAQUE cycle de `tape-tick` (1s), PAR ONGLET, dans `refresh_scalp` — en
    mode Live, `_hedge_series` fait en plus une somme cumulée sur toute la
    fenêtre glissante de prints (`TAPE.live_points`), qui grossit
    mécaniquement avec le nombre de prints déjà vus dans la séance. Jamais
    un problème en tests (week-end, séance calme, volume quasi nul) ; sous
    le vrai volume d'une séance qui avance, ce recalcul répété devient assez
    coûteux pour saturer le pool de threads avec plusieurs onglets ouverts
    — repéré en direct (bandeau qui ne répond plus). 2s de cache (même
    ordre de grandeur que `_load_prices_cached`) : largement sous la
    perception humaine pour un graphique de ce type, qui absorbe le
    recalcul répété entre onglets ET entre cycles rapprochés du même
    onglet."""
    key = (symbol, lang, window_min, day)
    now = time.time()
    hit = _HEDGE_FIG_CACHE.get(key)
    if hit and now - hit[0] < HEDGE_FIG_CACHE_S:
        return hit[1]
    fig = hedge_fig(symbol, lang, window_min, day)
    _HEDGE_FIG_CACHE[key] = (now, fig)
    return fig


def scalp_v2_hedge_data(symbol: str, window_min: int, day: str) -> dict:
    """Même donnée que `hedge_fig` (via `_hedge_series`, partagée — pas de
    second calcul), en JSON pour les LineSeries Lightweight Charts de
    `/scalp` v2. `/scalpv1` continue d'utiliser `hedge_fig` (Plotly)
    inchangée."""
    res = _hedge_series(symbol, window_min, day)
    if res is None:
        return {"series": []}
    ts, cats, cum, live, xrange = res
    # ts est naïf en heure LOCALE (cf. to_local/le bloc live de
    # _hedge_series) — reconverti en epoch UTC pour Lightweight Charts, qui
    # affiche déjà dans le fuseau du NAVIGATEUR (même logique que les
    # bougies de scalp_v2_chart_data).
    epoch = _epoch_seconds(pd.Series(ts).dt.tz_localize(LOCAL_TZ)).to_numpy()
    spec = (("Calls achetés", "#3987e5"), ("Puts vendus", "#8dbbf0"),
            ("Puts achetés", "#e66767"), ("Calls vendus", "#f0a3a3"))
    series = [{"name": name, "color": color,
              "points": [{"time": int(e), "value": float(v)} for e, v in zip(epoch, y)]}
             for (name, color), y in zip(spec, cats)]
    series.append({"name": "Net cumulé", "color": "#ffffff", "width": 3,
                   "points": [{"time": int(e), "value": float(v)} for e, v in zip(epoch, cum)]})
    return {"series": series}


# --- Page « Scalp » ---------------------------------------------------------
# Un seul écran pour le scalping contrarien sur rejet : spot et extension, échelle
# de niveaux avec distances, courbe de couverture live, gros prints. Les niveaux
# et le régime se recalculent au plus toutes les 10 s (ils bougent avec les pulls,
# pas avec chaque print) ; le spot, l'échelle et les graphes suivent le rythme du
# tape (2 s).
_SCALP_CACHE: dict[str, tuple[float, dict]] = {}
SCALP_CACHE_S = 10.0

# --- Journal du bandeau (cf. gex/scalp.py should_log_signal) -----------------
# Dernier (state, direction) VU pour chaque symbole, pour ne journaliser qu'une
# transition (cf. docstring de should_log_signal) — un seul process dashboard,
# donc un dict de module suffit même avec plusieurs onglets ouverts.
_SCALP_SIGNAL_SEEN: dict[str, tuple[str, int]] = {}
# Dernière alerte réellement ÉCRITE par symbole : (state, direction, epoch) —
# le garde-fou anti-flapping (cf. scalp.should_log_signal cooldown_s).
_SCALP_SIGNAL_LAST_LOGGED: dict[str, tuple[str, int, float]] = {}
_JOURNAL_CONN = None
_JOURNAL_LOCK = threading.Lock()


def _journal():
    """Connexion (partagée, créée au premier besoin) vers le même journal
    SQLite que le bot Discord (`data/journal/journal.sqlite`, WAL — accès
    concurrent sûr). None si indisponible (le bandeau continue de fonctionner
    sans, seul le journal en est privé)."""
    global _JOURNAL_CONN
    if _JOURNAL_CONN is not None:
        return _JOURNAL_CONN
    try:
        import sys
        root = Path(__file__).resolve().parent.parent
        sys.path.insert(0, str(root / "discord_bot"))
        import journal
        _JOURNAL_CONN = journal.connect(SETTINGS.data_dir / "journal" / "journal.sqlite")
    except Exception:  # noqa: BLE001 — le journal ne doit jamais casser la page
        log.exception("Journal des signaux /scalp indisponible")
        _JOURNAL_CONN = False
    return _JOURNAL_CONN or None


def log_scalp_signal(symbol: str, a: dict, spot: float, move: float | None,
                     net: float, gross: float, basis: str = "fenetre_5min") -> None:
    """Journalise une TRANSITION vers un état-signal (cf. scalp.should_log_signal)
    — jamais à chaque cycle. Étanche : toute erreur reste locale à cette fonction.

    `basis` : quelle mesure de mouvement a produit `a` — `"fenetre_5min"`
    (`/scalpv1`, `scalp_inputs`) ou `"swing_v60"` (`/scalp` v2,
    `scalp_inputs_swing`). Clé de dédup/cooldown PAR (symbole, basis), pas
    juste par symbole : les deux moteurs peuvent tourner en même temps (deux
    onglets, un sur chaque page) et ne doivent jamais se marcher dessus — sans
    ça, une transition vue par l'un réinitialiserait le cooldown de l'autre.
    `basis` est aussi écrit en base (cf. journal.py) pour ne jamais remélanger
    deux méthodologies dans une même colonne sans distinction, comme ça a été
    le cas par accident avec le bug spot=30040 (cf. mémoire du projet
    audit-bug-spot-amplification-30040)."""
    key = (symbol, basis)
    prev = _SCALP_SIGNAL_SEEN.get(key)
    state, direction = a["state"], a["direction"]
    _SCALP_SIGNAL_SEEN[key] = (state, direction)
    now_epoch = time.time()
    if not scalp.should_log_signal(prev, state, direction,
                                   _SCALP_SIGNAL_LAST_LOGGED.get(key), now_epoch):
        return
    conn = _journal()
    if conn is None:
        return
    try:
        import journal
        now = datetime.now(LOCAL_TZ)
        with _JOURNAL_LOCK:
            journal.record_scalp_signal(
                conn, date=now.date().isoformat(), ts=now.isoformat(), symbol=symbol,
                state=state, tone=a["tone"], direction=direction, title=a["title"],
                spot=spot, move_pts=move, net_musd=net, gross_musd=gross, basis=basis)
        _SCALP_SIGNAL_LAST_LOGGED[key] = (state, direction, now_epoch)
    except Exception:  # noqa: BLE001 — ne doit jamais casser le bandeau
        log.exception("Écriture du signal /scalp échouée (%s, %s, %s)", symbol, state, basis)


# Salves d'absorption déjà journalisées par symbole (leur `ts` = fin de salve),
# pour ne pas réécrire la même ligne à chaque cycle où elle reste dans la
# fenêtre glissante (cf. scalp_absorption_recent, relue toutes les 2 s).
_ABSORB_LOGGED: dict[str, deque] = {}
ABSORB_LOGGED_KEEP = 200


def log_absorption_levels(symbol: str, recent: list[dict]) -> None:
    """Journalise les salves d'absorption NOUVELLES de `recent` (cf.
    scalp_absorption_recent) — pour les croiser après coup avec les signaux du
    bandeau (même base, mêmes conventions date/ts/symbol/price)."""
    if not recent:
        return
    seen = _ABSORB_LOGGED.setdefault(symbol, deque(maxlen=ABSORB_LOGGED_KEEP))
    nouvelles = [a for a in recent if a["ts"] not in seen]
    if not nouvelles:
        return
    conn = _journal()
    for a in nouvelles:
        seen.append(a["ts"])                # marqué vu même si l'écriture échoue
        if conn is None:
            continue
        try:
            import journal
            ts = datetime.fromtimestamp(a["ts"], tz=LOCAL_TZ)
            hvl = a.get("hvl") or {}
            with _JOURNAL_LOCK:
                journal.record_absorption(
                    conn, date=ts.date().isoformat(), ts=ts.isoformat(), symbol=symbol,
                    side=a["side"], price=a["price"], ratio=a.get("ratio"),
                    total=a.get("total"), n_prints=a.get("n_prints"),
                    hvl_price=hvl.get("price"), hvl_delta=hvl.get("delta"),
                    hvl_side=hvl.get("side"))
        except Exception:  # noqa: BLE001 — ne doit jamais casser le bandeau
            log.exception("Écriture de l'absorption /scalp échouée (%s, %.2f)",
                          symbol, a["price"])


def scalp_context(symbol: str) -> dict | None:
    """Niveaux, régime, VIX et ouverture de séance, mis en cache 10 s."""
    now = time.time()
    hit = _SCALP_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_CACHE_S:
        return hit[1]
    st = chain_state(symbol)
    with STATE.lock:
        df, snap, summary = st.enriched, st.snapshot, st.summary
    if df is None or snap is None:
        return None
    ref = ref_spot(symbol, snap.spot)
    side_px = side_spot(symbol, snap.spot)
    res = metrics.compute_levels(df, ref, side_px, bucket="Tout")
    levels = res["levels"]
    walls = []
    if not levels.empty:
        labels = wall_labels(levels)
        walls = [(labels[lv.strike], lv.strike, lv.gex) for lv in levels.itertuples()]
    # mêmes niveaux limités au 0DTE (réglage « Échéances » du graphique /scalp,
    # 2026-10-16) ; le bandeau et l'échelle restent sur toutes les échéances
    keys0, walls0 = {}, []
    try:
        r0 = metrics.compute_levels(df, ref, side_px, bucket="0DTE")
        keys0 = r0["keys"]
        if not r0["levels"].empty:
            lab0 = wall_labels(r0["levels"])
            walls0 = [(lab0[lv.strike], lv.strike, lv.gex) for lv in r0["levels"].itertuples()]
    except Exception:  # noqa: BLE001 — pas de 0DTE (week-end, chaîne partielle)
        keys0, walls0 = {}, []
    hist = store.load_history(symbol)
    rd = None
    if summary is not None:
        rd = digest.symbol_reading(summary.net_gex, summary.net_dex,
                                   hist["net_gex"] if not hist.empty and "net_gex" in hist else None)
    # ouverture de la séance EN COURS : RTH 9h30, ou ETH 18h00 pour les
    # futures après la réouverture Globex (fichier de la veille avant minuit)
    start = scalp.session_start(datetime.now(ET), symbol in ("NQ", "ES"))
    open_ = None
    for d in sorted({start.date(), datetime.now(ET).date()}):
        bars = store.load_prices(symbol, d.strftime("%Y-%m-%d"))
        if bars.empty:
            continue
        cur = bars[pd.to_datetime(bars["timestamp"]) >= pd.Timestamp(start)]
        if not cur.empty:
            open_ = float(cur["open"].iloc[0])
            break
    ctx = {"snap_spot": snap.spot,
           "zg": summary.zero_gamma if summary else None,
           "hvl": metrics.zero_gamma(df, snap.spot, weight_col="volume"),
           "keys": res["keys"], "walls": walls, "keys_0dte": keys0, "walls_0dte": walls0,
           # flip / HVL 0DTE : flux distant (levels:<SYM>) seulement, /scalp ne les lit pas
           "flips_0dte": _bucket_flips(df, snap.spot, "0DTE"),
           "zeros": {"": _bucket_zero(df, "Tout"), "_0dte": _bucket_zero(df, "0DTE")},
           "gamma": rd["gamma"] if rd else None,
           "open": open_, "vix": digest._current_vix(),
           "gex0": summary.net_gex_0dte if summary else None,
           "em": _expected_move_pts(symbol, res["keys"])}
    _SCALP_CACHE[symbol] = (now, ctx)
    return ctx


def _expected_move_pts(symbol: str, keys: dict) -> float | None:
    """Mouvement attendu en points : straddle de l'échéance proche (1D Min /
    Max), sinon 0,5 × la médiane des étendues des 10 séances précédentes —
    même définition que le backtest (gex/edge_report.py)."""
    hi, lo = keys.get("d1_max"), keys.get("d1_min")
    if hi is not None and lo is not None and hi > lo:
        return (hi - lo) / 2
    return _realized_em(symbol)


_REALIZED_EM: dict[str, tuple[str, float | None]] = {}


def _realized_em(symbol: str) -> float | None:
    today = datetime.now(ET).strftime("%Y-%m-%d")
    hit = _REALIZED_EM.get(symbol)
    if hit and hit[0] == today:
        return hit[1]
    ranges = []
    for day in [d for d in store.price_days(symbol) if d < today][-10:]:
        bars = store.load_prices(symbol, day)
        if bars.empty:
            continue
        ts = pd.to_datetime(bars["timestamp"])
        rth = bars[(ts.dt.hour * 60 + ts.dt.minute >= 570) & (ts.dt.hour < 16)]
        if not rth.empty:
            ranges.append(float(rth["high"].max() - rth["low"].min()))
    em = 0.5 * float(np.median(ranges)) if ranges else None
    _REALIZED_EM[symbol] = (today, em)
    return em


_EDGE_PARAMS: dict[str, tuple[float, object, bool, str]] = {}


def _edge_params(symbol: str):
    """(paramètres, validés ?, période de test) — ceux du rapport
    scripts/edge_report.py s'ils sont VALIDÉS hors échantillon, sinon les
    défauts. Relu au plus toutes les 60 s."""
    from . import edge, edge_report
    now = time.time()
    hit = _EDGE_PARAMS.get(symbol)
    if hit and now - hit[0] < 60:
        return hit[1], hit[2], hit[3]
    path = edge_report.params_path(symbol)
    p, ok = edge.load_params(path)
    validated, days = False, ""
    if ok:
        try:
            meta = json.loads(path.read_text(encoding="utf-8"))
            validated, days = bool(meta.get("validated")), meta.get("test_days", "")
        except (OSError, ValueError):
            pass
    if not validated:
        p = edge.EdgeParams()
    _EDGE_PARAMS[symbol] = (now, p, validated, days)
    return p, validated, days


def _absorption_events(symbol: str, relaxed: bool = False) -> list[dict]:
    """Absorptions de la séance (calcul planifié) + fenêtre live, sans doublon.
    Aux seuils par défaut (iceberg.MIN_TOTAL / MIN_RATIO), sauf `relaxed` :
    détection élargie pour le graphique, filtrée par les réglages /scalp."""
    from . import iceberg as ib
    try:
        events = scalp_absorptions(symbol, _scalp_day_ticks(symbol, sides_only=False))
        if not relaxed:
            events = [e for e in events if e["total"] >= ib._min_total(symbol)
                      and (e.get("ratio") or 0) >= ib.MIN_RATIO]
    except Exception:  # noqa: BLE001 — un indicateur raté ne casse rien
        log.exception("Absorptions de séance indisponibles (%s)", symbol)
        events = []
    try:
        live = scalp_absorption_recent(symbol) or []
    except Exception:  # noqa: BLE001
        live = []
    seen, merged = set(), []
    for e in list(events) + [{"ts": a["ts"], "price": a["price"], "side": a["side"],
                              "total": a["total"], "ratio": a.get("ratio"),
                              "n_prints": a.get("n_prints")} for a in live]:
        key = (round(float(e["ts"]), 3), e["price"], e["side"])
        if key not in seen:
            seen.add(key)
            merged.append(e)
    return merged


def scalp_edge_reading(symbol: str, ctx: dict, spot: float,
                       net: float | None, gross: float | None) -> dict:
    """Lecture normalisée de /scalp v2 (cf. gex/edge.py), avec les seuils
    validés par le rapport s'il y en a."""
    from . import edge
    p, validated, days = _edge_params(symbol)
    r = edge.reading(spot, ctx.get("open"), ctx.get("em"), ctx.get("zg"), ctx.get("gex0"),
                     _absorption_events(symbol), time.time(), net, gross, p)
    r.update(validated=validated, test_days=days, params=p)
    return r


def scalp_edge_line(r: dict, lang: str) -> html.Div:
    zone = t(lang, f"sc_zone_{r['zone']}")
    if r["ext_em"] is None:
        txt, cls = t(lang, "sc_edge_na"), "na"
    elif r["setup"] == "fade" and "flux" in r["confirmations"]:
        # couverture des dealers à contre-sens du mouvement : le frein est
        # actif quelle que soit la zone — dit en clair (demande du 09/10)
        rest = [c for c in r["confirmations"] if c != "flux"]
        side = t(lang, "sc_edge_side_up" if r["fade_dir"] > 0 else "sc_edge_side_down")
        txt = [t(lang, "sc_edge_fade_head", side=side, ext=_sc_fmt(r["ext_em"], 2)),
               html.B(t(lang, "sc_edge_brake_on"), className="sc-edge-brake"),
               t(lang, "sc_edge_brake_tail", zone=zone)
               + "".join(" · " + t(lang, f"sc_conf_{c}") for c in rest)]
        cls = "fade"
    elif r["setup"] == "fade":
        conf = ", ".join(t(lang, f"sc_conf_{c}") for c in r["confirmations"])
        side = t(lang, "sc_edge_side_up" if r["fade_dir"] > 0 else "sc_edge_side_down")
        txt, cls = t(lang, "sc_edge_fade", side=side, ext=_sc_fmt(r["ext_em"], 2),
                     zone=zone, conf=conf), "fade"
    elif r["setup"] == "avoid":
        key = "sc_edge_avoid_flow" if r.get("veto") == "flux" else "sc_edge_avoid"
        txt, cls = t(lang, key, ext=_sc_fmt(r["ext_em"], 2)), "avoid"
    elif r["excess_dir"]:
        txt, cls = t(lang, "sc_edge_watch", ext=_sc_fmt(r["ext_em"], 2), zone=zone), "watch"
    else:
        txt, cls = t(lang, "sc_edge_none", ext=_sc_fmt(r["ext_em"], 2), zone=zone), "none"
    status = (t(lang, "sc_edge_validated", days=r["test_days"]) if r["validated"]
              else t(lang, "sc_edge_unvalidated"))
    title = (t(lang, "sc_edge_tooltip", em=f"{r['em']:.1f}",
               dflip=_sc_fmt(r["dist_flip_em"], 2) if r["dist_flip_em"] is not None else "—")
             if r.get("em") else "")
    return html.Div([html.Span(txt, className="sc-edge-text"),
                     html.Span(status, className="sc-edge-status"
                               + (" sc-edge-ok" if r["validated"] else ""))],
                    className=f"sc-edge sc-edge-{cls}", title=title)


_EDGE_SEEN: dict[str, tuple[str, int]] = {}
_EDGE_LAST_LOGGED: dict[str, tuple[str, int, float]] = {}


def log_scalp_setup(symbol: str, r: dict, spot: float) -> None:
    """Journalise une TRANSITION vers « rejet » ou « à éviter » — jamais à
    chaque cycle, et pas de nouvelle ligne si la même lecture revient moins
    de 2 min après sa dernière écriture (même garde que les signaux)."""
    from . import edge
    key = (r["setup"], r["fade_dir"])
    prev = _EDGE_SEEN.get(symbol)
    _EDGE_SEEN[symbol] = key
    now_epoch = time.time()
    if r["setup"] not in ("fade", "avoid") or prev == key:
        return
    last = _EDGE_LAST_LOGGED.get(symbol)
    if last and last[:2] == key and now_epoch - last[2] < scalp.SIGNAL_COOLDOWN_S:
        return
    _EDGE_LAST_LOGGED[symbol] = (*key, now_epoch)
    conn = _journal()
    if conn is None:
        return
    try:
        import journal
        now = datetime.now(LOCAL_TZ)
        with _JOURNAL_LOCK:
            journal.record_scalp_setup(
                conn, date=now.date().isoformat(), ts=now.isoformat(), symbol=symbol,
                setup=r["setup"], fade_dir=r["fade_dir"], spot=spot, ext_em=r["ext_em"],
                zone=r["zone"], dist_flip_em=r["dist_flip_em"], em=r["em"],
                confirmations=",".join(r["confirmations"]),
                params_version=edge.PARAMS_VERSION, validated=r["validated"])
    except Exception:  # noqa: BLE001 — ne doit jamais casser le bandeau
        log.exception("Écriture du setup /scalp échouée (%s)", symbol)


def _sc_fmt(v: float, dec: int = 0) -> str:
    return f"{v:+,.{dec}f}".replace("-", "−")


def scalp_absorption(symbol: str) -> dict | None:
    """Salve d'absorption fraîche pour `symbol` ("NQ"/"ES"), ou None — même
    logique double-mode que `_futures_last_price` (gex/api.py) : mode séparé, lit
    le miroir RemoteTape (déjà relayé depuis TickCapture, cf. capturebus) ; mode
    autonome, lit TickCapture directement dans ce process."""
    from . import flowtape
    from .capturebus import remote_url
    if remote_url():
        return flowtape.TAPE.absorption(symbol)
    from .tickcapture import CAPTURE
    return CAPTURE.absorption_now(symbol)


def scalp_second_test(symbol: str) -> dict | None:
    """Second test d'excès en cours d'affichage (cf. gex/secondtest.py) — même
    logique double-mode que `scalp_absorption_recent`."""
    from . import flowtape
    from .capturebus import remote_url
    if remote_url():
        getter = getattr(flowtape.TAPE, "second_test", None)
        return getter(symbol) if getter else None
    from .tickcapture import CAPTURE
    return CAPTURE.second_test(symbol)


def scalp_second_test_line(ev: dict, zone: str | None, lang: str) -> html.Div:
    """Ligne d'avertissement du bandeau : ce que l'étude d'un an dit de ce
    second test (zone /scalp × durée de la réaction)."""
    from . import secondtest
    zone_k = {"accelerateur": "accélérateur"}.get(zone or "", zone or "")
    a = secondtest.assess(ev, zone_k, datetime.now(ET).date())
    head = t(lang, "sc_st_head", sens=t(lang, f"sc_st_{ev['sens']}"),
             cls=t(lang, f"sc_st_{a['duree_class']}"), duree=ev["duree_s"],
             zone=t(lang, f"sc_zone_{zone or 'inconnu'}"))
    if a["expiry_week"]:
        parts, risk = [head, " — ", t(lang, "sc_st_expiry")], "inconnu"
    elif a["risk"] == "inconnu":
        parts, risk = [head, " — ", t(lang, "sc_st_nozone")], "inconnu"
    else:
        risk = a["risk"]
        row = a["row"]
        tail = (t(lang, "sc_st_stats", c100=row["cont100_pct"], c50=row["cont50_pct"],
                  p90=row["cont_p90"], n=row["n"]) if row else " — " + t(lang, "sc_st_nostats"))
        parts = [html.Span(t(lang, f"sc_st_risk_{risk}"), className="sc-st-risk"),
                 " · ", head, tail]
    return html.Div(parts, className=f"sc-second sc-risk-{risk}", title=t(lang, "sc_st_tip"))


def scalp_absorption_recent(symbol: str) -> list[dict]:
    """Derniers niveaux d'absorption détectés pour `symbol` (jusqu'à 3, le plus
    récent d'abord) — même logique double-mode que `scalp_absorption`."""
    from . import flowtape
    from .capturebus import remote_url
    if remote_url():
        return flowtape.TAPE.absorption_recent(symbol)
    from .tickcapture import CAPTURE
    return CAPTURE.absorption_recent(symbol)


def _absorb_line(symbol: str, a: dict, active: bool, lang: str) -> html.Div:
    cote = t(lang, "sc_absorb_support" if a["side"] == "SELL" else "sc_absorb_resistance")
    ratio = a.get("ratio")
    age = max(0.0, time.time() - a["ts"])
    age_txt = (t(lang, "sc_absorb_age_s", n=age) if age < 90
              else t(lang, "sc_absorb_age_min", n=age / 60))
    hvl = a.get("hvl")
    # Confirmation par le volume profile de séance (cf. gex/iceberg.py::hvl_near) :
    # ce niveau concentre aussi beaucoup de volume ET un delta marqué depuis
    # l'ouverture — un HVL avec delta fort réagit souvent (tape reading).
    hvl_txt = (t(lang, "sc_absorb_hvl_confirmed" if hvl and hvl["side"] == a["side"]
                else "sc_absorb_hvl") if hvl else "")
    txt = (f"🧊 {cote} {a['price']:,.2f} ({ratio:.0f}x{'' if ratio and ratio < 100 else '+'})"
          f"{hvl_txt} — {age_txt}")
    title = t(lang, "sc_absorb_tooltip", n=a["n_prints"], total=a["total"])
    if hvl:
        title += t(lang, "sc_absorb_tooltip_hvl", price=hvl["price"], vol=hvl["vol"],
                  delta=hvl["delta"])
    return html.Div(txt, className="sc-absorb-row" + (" sc-absorb-active" if active else "")
                    + (" sc-absorb-hvl" if hvl else ""), title=title)


def scalp_absorb_panel(symbol: str, recent: list[dict], fresh: dict | None,
                       lang: str) -> html.Div:
    """Zone d'absorption AFFICHÉE EN PERMANENCE (jamais masquée) : les derniers
    niveaux détectés sur la fenêtre glissante (cf. TickCapture.absorption_recent),
    la plus récente en tête ; elle clignote tant qu'elle est encore fraîche
    (cf. gex/iceberg.py). Vide -> message neutre, pas une zone qui disparaît."""
    fresh_ts = fresh["ts"] if fresh else None
    body = ([_absorb_line(symbol, a, a["ts"] == fresh_ts, lang) for a in recent] if recent
           else [html.Div(t(lang, "sc_absorb_empty"), className="sc-absorb-empty")])
    return html.Div([html.Div(t(lang, "sc_absorb_title"), className="sc-absorb-title"),
                     *body], id="sc-absorb", className="sc-absorb")


def scalp_head(symbol: str, lang: str, ctx: dict, spot: float) -> html.Div:
    ext = scalp.extension_pts(spot, ctx["open"])
    code, etat = scalp.session_state(datetime.now(ET), lang)
    zg = ctx["zg"]
    chips = [html.Span(etat, className=f"sc-chip sc-state-{code}")]
    if ctx["gamma"]:
        neg = "Négatif" in ctx["gamma"]
        chips.append(html.Span(digest.gamma_label(lang, ctx["gamma"]),
                               className="sc-chip " + ("sc-neg" if neg else "sc-pos")))
    if zg is not None:
        chips.append(html.Span(f"{_sc_fmt(spot - zg)} pts / Flip {zg:.0f}", className="sc-chip"))
    vix = ctx["vix"]
    if vix is not None:
        g = digest.vix_grade(vix)
        note = (t(lang, "sc_vix_high_note") if vix > digest.VIX_SEUIL
                else t(lang, "sc_vix_low_note") if vix < digest.VIX_BAS else "")
        chips.append(html.Span(f"VIX {vix:.1f} {digest.vix_grade_label(lang, g['label'])}{note}",
                               className="sc-chip"))
    vx = _vxn_display()
    if vx is not None:
        txt = (t(lang, "sc_vxn_calc", v=f"{vx['value']:.1f}") if vx["source"] == "calc"
               else t(lang, "sc_vxn_close", v=f"{vx['value']:.1f}", d=_vxn_date(vx["asof"])))
        chips.append(html.Span(txt, className="sc-chip"))
    ext_txt = (t(lang, "sc_since_open", pts=_sc_fmt(ext)) if ext is not None else "")
    return html.Div([
        html.Div([html.Span(f"{spot:,.2f}", id="sc-live-price", className="sc-spot"),
                  html.Span(symbol, className="sc-sym"),
                  html.Span(ext_txt, className="sc-ext " + (
                      "sc-pos" if (ext or 0) >= 0 else "sc-neg"))], className="sc-spotrow"),
        html.Div(chips, className="sc-chips"),
    ])


_SC_KIND_COLOR = {"cw": "cw", "ps": "ps", "zg": "zg", "hvl": "hvl", "d1": "d1", "gex": "lvl",
                  "mp": "muted", "zcum": "zcum"}


def rung_color(r) -> str:
    """Couleur d'un niveau de l'échelle : un mur GEX à GEX net NÉGATIF (puts
    dominants, dealers courts gamma : le prix l'amplifie plutôt qu'il n'y
    réagit) se distingue du positif (2026-11-04, demande de l'utilisateur)."""
    if r.kind == "gex" and r.gex is not None and r.gex < 0:
        return C["lvlneg"]
    return C[_SC_KIND_COLOR[r.kind]]


def rung_title(r) -> str:
    """Étiquette d'un niveau sur le graphique : les murs GEX portent leur
    signe et leur taille, comme le palier de gauche (« GEX2 +3.1 Bn »)."""
    if r.kind == "gex" and r.gex is not None:
        return f"{r.name} {r.gex / 1e9:+.1f} Bn".replace("-", "−")
    return r.name


def is_scalp_path(path: str | None) -> bool:
    """True pour `/scalp` (v2, en construction) ET `/scalpv1` (page actuelle,
    gelée) — les deux affichent aujourd'hui le même rendu, cf. commentaire du
    clientside_callback `scalp-page` dans `register_callbacks`. Dispatch
    explicite plutôt que l'accident que `"/scalpv1".startswith("/scalp")` soit
    vrai : le jour où `/scalp` a un contenu propre, le branchement se fait
    précisément ici."""
    p = path or "/"
    return p == "/scalp" or p.startswith("/scalp/") or p == "/scalpv1" or p.startswith("/scalpv1/")


def is_scalp_v2_page(path: str | None) -> bool:
    """`/scalp` (page v2), pas `/scalpv1`."""
    p = path or "/"
    return p == "/scalp" or p.startswith("/scalp/")


def scalp_inputs(symbol: str, spot: float) -> tuple[float | None, float, float]:
    """(mouvement sur 5 min en points, flux net M$, flux brut M$) pour le bandeau.

    Le mouvement compare le spot live au dernier cours connu il y a >= 5 min
    (bougies 1 min du jour, écrites par le process capture). None si le jour n'a
    pas de bougie assez ancienne (hors séance, flux coupé)."""
    from .flowtape import TAPE
    move = None
    day = datetime.now(ET).strftime("%Y-%m-%d")
    bars = _load_prices_cached(symbol, day)
    if not bars.empty:
        cible = pd.Timestamp(datetime.now(ET).replace(tzinfo=None)) - pd.Timedelta(seconds=scalp.WINDOW_S)
        ts = pd.to_datetime(bars["timestamp"])
        vieux = bars[ts <= cible]
        recent = pd.Timestamp(datetime.now(ET).replace(tzinfo=None)) - ts.iloc[-1] < pd.Timedelta(minutes=10)
        if not vieux.empty and recent:
            move = float(spot) - float(vieux["close"].iloc[-1])
    pts = TAPE.live_points(symbol, scalp.WINDOW_S)
    net = sum(p[1] for p in pts) / 1e6
    gross = sum(abs(p[1]) for p in pts) / 1e6
    return move, net, gross


def scalp_inputs_swing(symbol: str, spot: float) -> tuple[float | None, float, float]:
    """Variante swing-ancrée de `scalp_inputs`, pour `/scalp` v2 UNIQUEMENT —
    même calcul de flux (`TAPE.live_points`, inchangé), seul le mouvement
    change de base : dernier pivot zigzag confirmé plutôt que la bougie d'il
    y a 5 min (cf. gex/bars.py::swing_move). Validé le 2026-10-03 sur le cas
    réel du 30/09 (cf. mémoire du projet roadmap-scalp-v2) : la fenêtre fixe
    annonçait "sans soutien" en pleine poussée et "soutenu" pile au sommet —
    la lecture swing donnait une structure cohérente aux deux moments.
    N'EST PAS câblée sur `/scalpv1`, qui garde `scalp_inputs` sans y toucher."""
    from .flowtape import TAPE
    from .tickcapture import _session_day
    move = None
    day = _session_day(time.time())
    ticks = store.load_ticks(symbol, day)
    if not ticks.empty:
        ticks = ticks[ticks["side"].isin(("BUY", "SELL"))].sort_values("ts", kind="stable")
        recent_ticks = ticks[ticks["ts"] >= time.time() - 90 * 60]
        if not recent_ticks.empty:
            move = swing_move(recent_ticks, spot, bar_volume=60.0,
                              min_move=scalp.move_threshold(symbol) * 0.6)
    pts = TAPE.live_points(symbol, scalp.WINDOW_S)
    net = sum(p[1] for p in pts) / 1e6
    gross = sum(abs(p[1]) for p in pts) / 1e6
    return move, net, gross


def scalp_flow_context(symbol: str) -> tuple[float | None, bool]:
    """(âge en s de la dernière transaction d'options gardée en mémoire par le
    tape — 10 min, cf. FlowTape.SECONDS_KEPT — ou None, hors séance cash ?) :
    seulement pour le texte du bandeau quand le flux est trop faible."""
    from .flowtape import TAPE, FlowTape
    now = time.time()
    pts = TAPE.live_points(symbol, FlowTape.SECONDS_KEPT, now=now)
    age = (now - pts[-1][0]) if pts else None
    return age, scalp.session_state(datetime.now(ET))[0] in ("pre", "closed")


def scalp_banner(symbol: str, ctx: dict, spot: float, lang: str,
                 absorb: dict | None = None, *, swing: bool = False,
                 edge: bool = False) -> html.Div:
    """`swing=True` (réservé à `/scalp` v2, cf. `refresh_scalp`) : mouvement
    ancré-structure (`scalp_inputs_swing`) au lieu de la fenêtre fixe 5 min —
    `/scalpv1` appelle toujours cette fonction avec `swing=False` (défaut),
    comportement strictement inchangé."""
    basis = "swing_v60" if swing else "fenetre_5min"
    move, net, gross = (scalp_inputs_swing if swing else scalp_inputs)(symbol, spot)
    zg = ctx.get("zg")
    neg = bool(ctx.get("gamma")) and "Négatif" in ctx["gamma"]
    age, hors_seance = scalp_flow_context(symbol)
    a = scalp.assess(symbol, move, net, gross, neg, (zg - spot) if zg is not None else None, lang,
                     swing=swing, last_print_age_s=age, hors_seance=hors_seance)
    log_scalp_signal(symbol, a, spot, move, net, gross, basis=basis)
    recent = scalp_absorption_recent(symbol)
    log_absorption_levels(symbol, recent)
    voyants = [html.Span(f"{'●' if on else '○'} {t(lang, f'sc_light_{name}')}",
                         className="sc-light" + (" on" if on else ""))
               for name, on in a["lights"].items()]
    main = [html.Div(a["title"], className="sc-banner-title"),
            html.Div(a["detail"], className="sc-banner-detail"),
            html.Div(voyants, className="sc-lights")]
    if edge:
        # page /scalp (pas /scalpv1), quelle que soit la version du bandeau :
        # lecture normalisée (excès en mouvement attendu depuis l'ouverture,
        # zone de régime, confirmations d'épuisement), cf. gex/edge.py
        try:
            er = scalp_edge_reading(symbol, ctx, spot, net, gross)
            log_scalp_setup(symbol, er, spot)
            main.append(scalp_edge_line(er, lang))
            ev = scalp_second_test(symbol) if symbol == "NQ" else None
            if ev:
                main.append(scalp_second_test_line(ev, er.get("zone"), lang))
        except Exception:  # noqa: BLE001 — la lecture ne doit jamais casser le bandeau
            log.exception("Lecture normalisée /scalp v2 indisponible (%s)", symbol)
    return html.Div([
        html.Div(main, className="sc-banner-main"),
        # à droite du bandeau (passe en dessous si la place manque) : la place
        # vide de la bannière était l'endroit naturel plutôt qu'un bloc de plus
        html.Div(scalp_absorb_panel(symbol, recent, absorb, lang), className="sc-banner-side"),
    ], className=f"sc-banner sc-tone-{a['tone']}")


def scalp_ladder(symbol: str, ctx: dict, spot: float, lang: str = "fr") -> html.Div:
    rungs = scalp.build_ladder(symbol, spot, ctx["zg"], ctx["hvl"], ctx["keys"], ctx["walls"])
    if not rungs:
        return html.Div("Niveaux indisponibles", className="hint")
    haut, bas = scalp.nearest(rungs)
    rows, spot_placed = [], False
    spot_row = html.Div([html.Span("SPOT", className="sc-name"),
                         html.Span(f"{spot:,.2f}", className="sc-price"),
                         html.Span("", className="sc-dist")], className="sc-row sc-spot-row")
    for r in rungs:
        if not spot_placed and r.price < spot:
            rows.append(spot_row)
            spot_placed = True
        color = rung_color(r)
        cls = "sc-row" + (" sc-near" if r.near else "")
        if r is haut or r is bas:
            cls += " sc-next"
        gex = (f" {r.gex / 1e9:+.1f}".replace("-", "−") + " Bn") if r.gex is not None else ""
        tip = {"cw": "lvl_tip_call_wall", "ps": "lvl_tip_put_support",
               "gex": "lvl_tip_gex_wall_short"}.get(r.kind)
        rows.append(html.Div([
            html.Span([html.Span("", className="sc-dot", style={"background": color}),
                       r.name, html.Span(gex, className="sc-gex")], className="sc-name",
                      title=t(lang, tip) if tip else None),
            html.Span(f"{r.price:,.0f}", className="sc-price"),
            html.Span(_sc_fmt(r.dist), className="sc-dist " + ("sc-pos" if r.dist >= 0 else "sc-neg")),
        ], className=cls))
    if not spot_placed:
        rows.append(spot_row)
    return html.Div(rows, className="sc-rows")



_LIVE_BARS: dict[str, dict[datetime, dict]] = {}
LIVE_BARS_KEEP_MIN = 5     # de quoi couvrir le retard de flush_prices (vidé toutes les 30 s)


def futures_session_bars(symbol: str, spot: float | None) -> tuple[pd.DataFrame, str]:
    """(bougies 1 min de la séance CME EN COURS, jour de fichier utilisé) d'un
    future NQ/ES : depuis l'ouverture Globex de 18h00 ET (fichier de la veille
    avant minuit compris), plus la ou les bougies en cours reconstruites à
    partir de `spot` (prix vivant vu par ce process). Repli sur la dernière
    journée enregistrée s'il n'y a rien aujourd'hui. Partagé par le graphique
    /scalp et la heatmap de la page principale."""
    today_cal = datetime.now(ET).strftime("%Y-%m-%d")
    used_day = today_cal
    bars = _load_prices_cached(symbol, today_cal)
    if bars.empty:
        days = store.price_days(symbol)
        if days:
            used_day = days[-1]
            bars = _load_prices_cached(symbol, used_day)
    if bars.empty:
        return bars, used_day
    if used_day == today_cal:
        # Séance CME, pas date calendaire ET (2026-10-05) : la séance en
        # cours a commencé la veille (calendaire) à 18h ET = 00h Paris,
        # bien avant minuit ET où bascule le fichier "aujourd'hui" (cf.
        # commentaire au-dessus sur la convention de stockage). Sans ce
        # complément, "depuis l'ouverture" démarrait à minuit ET (6h
        # Paris) au lieu de 18h ET la veille (0h Paris) — repéré en
        # direct juste après le retrait de la troncature par défaut.
        now_et = datetime.now(ET)
        session_start = now_et.replace(hour=18, minute=0, second=0, microsecond=0)
        if now_et.hour < 18:
            # avant 18h ET : la séance en cours a débordé sur la veille
            # (calendaire) — préfixer le morceau manquant.
            session_start -= timedelta(days=1)
            prev_bars = _load_prices_cached(symbol, session_start.strftime("%Y-%m-%d"))
            if not prev_bars.empty:
                prev_bars = prev_bars[pd.to_datetime(prev_bars["timestamp"])
                                     >= session_start.replace(tzinfo=None)]
                if not prev_bars.empty:
                    bars = pd.concat([prev_bars, bars], ignore_index=True)
        else:
            # à/après 18h ET : le fichier "aujourd'hui" contient encore
            # la fin de la séance PRÉCÉDENTE (00h-17h ET) — la retirer,
            # sinon "depuis l'ouverture" montre deux séances à la suite.
            bars = bars[pd.to_datetime(bars["timestamp"])
                       >= session_start.replace(tzinfo=None)]
    # Bougie(s) en cours (2026-10-05) : sans ça, ce graphique n'affiche
    # jamais rien de moins de 1-2 min (le temps que flush_prices écrive la
    # minute achevée) — repéré en direct ("on dirait qu'il attend la
    # clôture de bougie pour la dessiner"). Même mécanisme que
    # `scalp_price_fig` (Plotly, /scalpv1) : `_update_live_bar` tient à
    # jour les quelques dernières minutes à partir du spot vu par CE
    # process, on ne complète que ce qui manque après le dernier point du
    # disque. Seulement si on affiche la séance EN COURS — un repli sur un
    # jour passé (`used_day != today_cal`) n'a pas de bougie "live" à ajouter.
    if used_day == today_cal and spot:
        live_bars = _update_live_bar(symbol, spot, datetime.now(ET))
        last_ts = bars["timestamp"].iloc[-1] if not bars.empty else None
        manquantes = sorted(m for m in live_bars if last_ts is None or m > last_ts)
        if manquantes:
            bars = pd.concat([bars, pd.DataFrame([
                {"timestamp": m, **live_bars[m]} for m in manquantes])], ignore_index=True)
    return bars, used_day


def _update_live_bar(symbol: str, spot: float, now_et: datetime) -> dict[datetime, dict]:
    """Bougies 1 min reconstruites à partir des échantillons de spot vus par CE
    process (un par cycle du callback /scalp, toutes les 2 s — cf. dcc.Interval
    "tape-tick") : pas de vraies données tick ici, le dashboard est séparé de la
    capture (cf. gex/capturebus.py).

    ⚠️ On garde les quelques DERNIÈRES minutes, pas seulement celle en cours : la
    minute qui vient de se terminer n'est pas encore forcément sur disque
    (flush_prices ne vide que toutes les 30 s) alors que la nôtre a déjà basculé
    sur la suivante — la jeter immédiatement créait un trou d'une bougie entre
    la dernière écrite et la nouvelle minute en cours (constaté le 2026-09-30).
    Le disque reste la source de vérité dès qu'il rattrape : cf. scalp_price_fig,
    qui ne complète que les minutes manquantes après le dernier point du disque."""
    minute = now_et.replace(second=0, microsecond=0, tzinfo=None)
    bars = _LIVE_BARS.setdefault(symbol, {})
    cur = bars.get(minute)
    if cur is None:
        bars[minute] = {"open": spot, "high": spot, "low": spot, "close": spot}
    else:
        cur["high"] = max(cur["high"], spot)
        cur["low"] = min(cur["low"], spot)
        cur["close"] = spot
    cutoff = minute - timedelta(minutes=LIVE_BARS_KEEP_MIN)
    for m in [m for m in bars if m < cutoff]:
        del bars[m]
    return bars


_PRICES_CACHE: dict[tuple[str, str], tuple[float, pd.DataFrame]] = {}
PRICES_CACHE_S = 2.0


def _load_prices_cached(symbol: str, day: str) -> pd.DataFrame:
    """`store.load_prices`, mis en cache quelques secondes.

    ⚠️ Sans ce cache, un lecteur toutes les 250 ms (cf. dcc.Interval
    "tape-tick") entre en collision avec l'écriture atomique périodique du
    process capture (os.replace, qui exige un accès exclusif sous Windows) —
    constaté le 2026-10-01 : échec de flush NQ quasi continu pendant ~30 min
    (`gex.store` : « verrouillé par un autre processus », PID du dashboard).
    2 s suffit largement (une bougie ne change qu'une fois par minute, ou par
    cycle de rendu pour la minute en cours via _update_live_bar) et retombe
    le risque de collision à une fraction de celui à 250 ms."""
    key = (symbol, day)
    now = time.time()
    hit = _PRICES_CACHE.get(key)
    if hit and now - hit[0] < PRICES_CACHE_S:
        return hit[1]
    bars = store.load_prices(symbol, day)
    _PRICES_CACHE[key] = (now, bars)
    return bars


def scalp_price_fig(symbol: str, ctx: dict, spot: float, minutes: int = 180) -> go.Figure:
    """Sous-jacent en bougies 1 min (les `minutes` dernières) avec les niveaux de
    l'échelle en lignes horizontales. Lit les bougies ACHEVÉES écrites par le
    process capture, et complète tout ce qui manque encore après la dernière —
    la minute en cours, et la précédente si le disque n'a pas encore rattrapé
    son retard de flush (cf. _update_live_bar) — sans ça, le graphe ne montre
    jamais rien de moins de 1-2 min, voire un trou d'une bougie au changement
    de minute. Hors séance, retombe sur le dernier jour disponible (sans
    bougie live, ce jour-là n'est plus "en cours")."""
    title = f"{symbol} · bougies 1 min"
    today = datetime.now(ET).strftime("%Y-%m-%d")
    day = today
    bars = _load_prices_cached(symbol, day)
    if bars.empty:
        days = store.price_days(symbol)
        if days:
            day = days[-1]
            bars = _load_prices_cached(symbol, day)
            title += f" · dernier jour disponible ({day})"
            # hors séance : on montre la séance US (jusqu'à la clôture 16h ET), pas la nuit
            bars = bars[pd.to_datetime(bars["timestamp"]) <= pd.Timestamp(f"{day} 16:00")]
    if bars.empty:
        return empty_fig("Pas de bougies disponibles.", title)
    ts = pd.to_datetime(bars["timestamp"])
    bars = bars[ts >= ts.iloc[-1] - pd.Timedelta(minutes=minutes)]
    if day == today:
        live_bars = _update_live_bar(symbol, spot, datetime.now(ET))
        last_ts = bars["timestamp"].iloc[-1] if not bars.empty else None
        manquantes = sorted(m for m in live_bars if last_ts is None or m > last_ts)
        if manquantes:
            bars = pd.concat([bars, pd.DataFrame([
                {"timestamp": m, **live_bars[m]} for m in manquantes])], ignore_index=True)
    x = to_local(bars["timestamp"])
    fig = go.Figure(go.Candlestick(
        x=x, open=bars["open"], high=bars["high"], low=bars["low"], close=bars["close"],
        increasing_line_color=C["pos"], decreasing_line_color=C["neg"],
        increasing_fillcolor=C["pos"], decreasing_fillcolor=C["neg"], name=symbol))
    lo, hi = float(bars["low"].min()), float(bars["high"].max())
    pad = max(2 * scalp.near_threshold(symbol) * 4, 0.5 * (hi - lo))
    for r in scalp.build_ladder(symbol, spot, ctx["zg"], ctx["hvl"], ctx["keys"], ctx["walls"]):
        if lo - pad <= r.price <= hi + pad:
            fig.add_hline(y=r.price, line_color=C[_SC_KIND_COLOR[r.kind]], line_width=1,
                          line_dash="dash" if r.kind in ("zg", "cw", "ps") else "dot",
                          annotation_text=f"{r.name} {r.price:,.0f}", annotation_position="right",
                          annotation_font=dict(size=10, color=C[_SC_KIND_COLOR[r.kind]]))
    lay = base_layout(title, height=360)
    lay["margin"]["r"] = 96
    lay["xaxis"]["rangeslider"] = dict(visible=False)
    lay["yaxis"]["range"] = [lo - pad * 0.4, hi + pad * 0.4]
    fig.update_layout(**lay)
    return fig


def _scalp_live_spot(symbol: str, ctx: dict) -> float:
    """Dernier prix RÉELLEMENT échangé (jamais le milieu bid/ask, qui peut
    tomber entre deux pas de cotation — cf. gex/rtquote.py Tick.price).

    ⚠️ Jusqu'au 2026-10-03, cette ligne lisait QUOTES.last() (flux Quote
    CONFLATÉ, un appel API par cycle) avec repli sur ctx["snap_spot"]
    (snapshot d'options périmé) si QUOTES.last() renvoyait une valeur fausse
    — sous charge (tape-tick à 250ms, cf. passation 2026-10-01), ce repli se
    déclenchait pendant que snap_spot lui-même était figé, journalisant un
    spot à des centaines de points du marché réel (cf. mémoire du projet
    audit-bug-spot-amplification-30040 : 46 signaux amplification pollués,
    spot=30040 immobile pendant des heures). `_futures_last_price`
    (gex/api.py) est la source tick-accurate déjà utilisée pour la
    résolution des outcomes (gex/scheduler.py::resolve_scalp_signals) — même
    source ici, cohérence entre ce qui déclenche un signal et ce qui le
    résout. Factorisée le 2026-10-03 (soir) : utilisée par `refresh_scalp`
    ET `refresh_scalp_lw`, un seul endroit à corriger si ça change encore."""
    raw = _futures_last_price(symbol)
    if raw is None:
        raw = QUOTES.last(symbol) if credentials_present() else None
    raw = float(raw) if raw else float(ctx["snap_spot"])
    return scalp.round_to_tick(symbol, raw)


# SPX/NDX/QQQ/SPY/NQ/ES uniquement — exactement les familles citées dans la
# demande d'origine (roadmap /scalp v2, piste "niveaux combinés"), pas les
# constituants individuels (NVDA, SMH…) qui en gonfleraient le bruit.
_CONFLUENCE_FAMILIES = ("SPX", "NDX", "QQQ", "SPY", "NQ", "ES")


# Cache séparé de _SCALP_CACHE (même principe, 10s) — AJOUTÉ le 2026-10-03
# (soir) après avoir cassé /scalp en live : boucler sur 6 familles (STATE.lock
# + metrics.zero_gamma x2 par famille) à CHAQUE cycle de tape-tick (1s) a
# saturé le serveur mono-thread (CPU cumulé très supérieur au temps écoulé,
# bandeau resté vide plusieurs dizaines de secondes). Ces niveaux ne
# bougent pas à la seconde près, un cache de 10s est largement suffisant.
_CONFLUENCE_CACHE: dict[str, tuple[float, list[dict]]] = {}
# niveaux transposés AVANT regroupement (réglages /scalp : le navigateur
# regroupe selon l'écart, le minimum de niveaux et les indices choisis)
_CONFLUENCE_LEVELS_CACHE: dict[str, tuple[float, dict]] = {}
_ORDER_FLOW_CACHE: dict[str, tuple[float, list[dict]]] = {}
SCALP_HEAVY_CACHE_S = 10.0


def scalp_confluence_zones(symbol: str) -> list[dict]:
    """Zones où des niveaux de familles DIFFÉRENTES (SPX/NDX/QQQ/NQ/ES)
    tombent proches une fois transposés sur l'échelle de `symbol` — cf.
    gex/confluence.py (cluster_levels) pour la mécanique, gex/scales.py
    (déjà utilisée ailleurs dans ce fichier pour l'échelle d'affichage) pour
    la transposition : même infrastructure, pas une conversion réinventée.

    Renvoie [] si `gex/confluence.py` ne s'importe pas (cf. l'import
    défensif en tête de fichier) ou si `symbol` n'est pas NQ/ES
    (seules familles pour lesquelles `cluster_levels` a un seuil défini).
    Ne garde que les zones d'au moins 2 niveaux : un niveau seul n'est pas
    une confluence, juste un niveau — cf. docstring de confluence.py."""
    if INDICATORS_REMOTE:
        return _remote_value(_CONFLUENCE_CACHE, symbol, [])
    if _confluence is None or not _confluence.supported(symbol):
        return []
    now = time.time()
    hit = _CONFLUENCE_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_HEAVY_CACHE_S:
        return hit[1]
    combined: dict[str, float] = {}
    for src in _CONFLUENCE_FAMILIES:
        st = chain_state(src)
        with STATE.lock:
            df, snap = st.enriched, st.snapshot
        if df is None or snap is None:
            continue
        own_levels = _confluence.collect_levels(df, snap.spot)
        if not own_levels:
            continue
        if src == symbol:
            for name, price in own_levels.items():
                combined[f"{src}:{name}"] = price
            continue
        xf, _ratio, mode = _transform_for(src, symbol)
        if mode == "native":
            continue  # transposition impossible (spot cible absent) -> écarté plutôt que faux
        for name, price in own_levels.items():
            combined[f"{src}:{name}"] = xf(price)
    _CONFLUENCE_LEVELS_CACHE[symbol] = (now, {
        "gap": _confluence.CLUSTER_POINTS[symbol],
        "levels": [{"name": k, "family": k.split(":", 1)[0], "price": float(v)}
                   for k, v in sorted(combined.items(), key=lambda kv: kv[1])]})
    zones = _confluence.cluster_levels(combined, symbol)
    # Vérifié en live le 2026-10-03 : avec 6 familles, le chaînage de
    # cluster_levels (documenté dans confluence.py — une grappe dense peut
    # s'étendre bien au-delà du seuil si les niveaux s'enchaînent de proche
    # en proche) a produit une zone "Confluence x58" large de PLUSIEURS
    # CENTAINES de points — techniquement une vraie grappe chaînée, mais
    # inutilisable affichée comme UN niveau (elle ne dit plus "ici",
    # seulement "quelque part dans cette fourchette"). Plafond à 3x le seuil
    # de clustering du symbole : filtre d'AFFICHAGE seulement, ne touche pas
    # à cluster_levels ni à ses seuils (le chantier de l'utilisateur).
    max_width = _confluence.CLUSTER_POINTS[symbol] * 3
    kept = [{"price": (z.low + z.high) / 2, "width": z.width, "n": len(z),
            "names": sorted(z.levels.keys())}
           for z in zones if len(z) >= 2 and z.width <= max_width]
    # Classées CL1 (confluence la plus forte) à CL10 — demande explicite de
    # l'utilisateur, remplace l'étiquette brute "Confluence x{n}" : un rang
    # relatif (1 = plus de familles convergentes) se lit plus vite qu'un
    # décompte, et plafonne l'affichage à 10 zones (les plus fortes) plutôt
    # que toutes celles qui dépassent le seuil minimal de 2.
    kept.sort(key=lambda z: -z["n"])
    out = [dict(z, rank=i + 1) for i, z in enumerate(kept[:10])]
    _CONFLUENCE_CACHE[symbol] = (now, out)
    return out


HVL_VOL_RATIO_FLOOR = 1.5        # contre iceberg.HVL_MIN_VOL_RATIO = 3
HVL_DELTA_FLOOR = 0.15           # contre iceberg.HVL_MIN_DELTA_FRACTION = 0.35


def scalp_confluence_levels(symbol: str) -> dict | None:
    """Niveaux transposés de toutes les familles (avant regroupement) et
    écart par défaut, pour le regroupement réglable côté navigateur ; calculés
    avec les zones (`scalp_confluence_zones`), même cache, même cadence."""
    if not INDICATORS_REMOTE and symbol not in _CONFLUENCE_LEVELS_CACHE:
        scalp_confluence_zones(symbol)
    return _remote_value(_CONFLUENCE_LEVELS_CACHE, symbol, None)


def scalp_order_flow_zones(symbol: str, day_ticks: pd.DataFrame) -> list[dict]:
    """Zones HVL (volume élevé + delta net marqué) de la séance — footprint
    simplifié, cf. gex/iceberg.py::hvl_levels pour la définition exacte et
    les seuils (HVL_MIN_VOL_RATIO/HVL_MIN_DELTA_FRACTION). Seuils laissés TELS
    QUELS : diagnostiqués trop stricts le 2026-10-03 (0/257 confirmations sur
    3 jours, cf. mémoire du projet roadmap-scalp-v2), mais recalibrer cette
    méthodologie est le chantier de l'utilisateur (piste 3, absorption), pas
    le mien — affiche fidèlement ce que la fonction renvoie aujourd'hui,
    même si ça reste souvent vide.

    Construction du volume profile VECTORISÉE (groupby pandas), PAS une
    boucle Python ligne à ligne sur des centaines de milliers de ticks —
    c'est exactement le genre de travail CPU synchrone par cycle qui a
    saturé le serveur 1-thread Werkzeug le 2026-10-01 (cf. passation).

    Mis en cache 10s (cf. _ORDER_FLOW_CACHE) : même `groupby().apply()`
    vectorisé reste un travail non négligeable sur une séance pleine (des
    centaines de milliers de ticks, potentiellement des milliers de paliers
    de prix) — inutile de le refaire à chaque cycle de 1s."""
    if INDICATORS_REMOTE:
        return _remote_value(_ORDER_FLOW_CACHE, symbol, [])
    if day_ticks.empty:
        return []
    now = time.time()
    hit = _ORDER_FLOW_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_HEAVY_CACHE_S:
        return hit[1]
    from . import iceberg as ib
    # Entièrement vectorisé — ni .map(lambda) ni .groupby().apply(lambda),
    # tous les deux en réalité un appel Python PAR LIGNE/PAR GROUPE malgré
    # l'air "vectorisé". Sur une vraie séance (repli historique ajouté ce
    # soir, des centaines de milliers de ticks), ça a fait exploser le
    # temps CPU et bloqué tout /scalp derrière le thread unique Werkzeug —
    # constaté en live le 2026-10-03, pas une supposition.
    bucket_size = ib._vp_bucket(symbol)
    bucket_key = (day_ticks["price"] / bucket_size).round() * bucket_size
    g = pd.DataFrame({
        "vol": day_ticks["volume"],
        "ask_vol": day_ticks["volume"].where(day_ticks["side"] == "BUY", 0),
        "bid_vol": day_ticks["volume"].where(day_ticks["side"] == "SELL", 0),
        "_bucket": bucket_key,
    }).groupby("_bucket").sum()
    levels = {float(price): {"vol": float(row["vol"]), "ask_vol": float(row["ask_vol"]),
                             "bid_vol": float(row["bid_vol"])}
             for price, row in g.iterrows()}
    # Seuils ÉLARGIS (2026-10-16) : le graphique filtre selon les réglages
    # /scalp (défaut = iceberg.HVL_MIN_VOL_RATIO / HVL_MIN_DELTA_FRACTION) ;
    # chaque zone porte son multiple de la médiane et sa part de delta.
    actifs = sorted(v["vol"] for v in levels.values() if v["vol"] > 0)
    med = actifs[len(actifs) // 2] if actifs else 0.0
    out = [{"price": h["price"], "vol": h["vol"], "side": h["side"],
            "vol_ratio": round(h["vol"] / med, 2) if med else None,
            "delta_frac": round(abs(h["delta"]) / h["vol"], 3) if h["vol"] else None}
          for h in ib.hvl_levels(levels, min_vol_ratio=HVL_VOL_RATIO_FLOOR,
                                 min_delta_fraction=HVL_DELTA_FLOOR)]
    _ORDER_FLOW_CACHE[symbol] = (now, out)
    return out


_ABSORPTIONS_CACHE: dict[str, tuple[float, list[dict]]] = {}
# planchers de la détection élargie (cf. scalp_absorptions)
ABSORB_RATIO_FLOOR = 2.0          # contre iceberg.MIN_RATIO = 4
ABSORB_TOTAL_FLOOR = 0.5          # × iceberg.MIN_TOTAL (40 NQ / 100 ES)


def scalp_absorptions(symbol: str, raw_ticks: pd.DataFrame) -> list[dict]:
    """Toutes les absorptions de la séance (cf. gex.iceberg.detect_absorptions,
    mêmes règles que la fenêtre glissante de TickCapture mais sur la séance
    entière) — pour les marquer sur le graphique. `raw_ticks` : ticks BRUTS
    (un côté indéterminé coupe une salve). Calculé par le moteur planifié,
    mis en cache 10 s ; vectorisé, ~0,2 s pour un million de ticks."""
    if INDICATORS_REMOTE:
        return _remote_value(_ABSORPTIONS_CACHE, symbol, [])
    now = time.time()
    hit = _ABSORPTIONS_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_HEAVY_CACHE_S:
        return hit[1]
    from . import iceberg as ib
    # Détection ÉLARGIE (moitié des seuils de volume et de ratio) : le
    # graphique filtre ensuite selon les réglages /scalp (2026-10-16) ; la
    # lecture du bandeau (_absorption_events) refiltre aux seuils par défaut.
    flags = ib.detect_absorptions(raw_ticks, symbol, min_ratio=ABSORB_RATIO_FLOOR,
                                  min_total=ib._min_total(symbol) * ABSORB_TOTAL_FLOOR)
    out = [{"ts": float(r.end_ts), "price": float(r.price), "side": r.side,
            "total": float(r.total_size), "ratio": round(float(r.ratio), 1),
            "n_prints": int(r.n_prints)} for r in flags.itertuples()]
    _ABSORPTIONS_CACHE[symbol] = (now, out)
    return out


def _absorption_marks(symbol: str, candle_times: list[int]) -> list[dict]:
    """Absorptions de la séance + celles de la fenêtre live (plus fraîches que
    le dernier calcul planifié), rattachées à la bougie qui les contient —
    Lightweight Charts ne place un marqueur que sur le temps d'une bougie."""
    if not candle_times:
        return []
    merged = _absorption_events(symbol, relaxed=True)
    times = np.asarray(sorted(candle_times))
    out = []
    for e in merged:
        i = int(np.searchsorted(times, e["ts"], side="right")) - 1
        if i >= 0:
            out.append(dict(e, time=int(times[i])))
    return sorted(out, key=lambda e: e["time"])


_GEX_PROFILE_CACHE: dict[str, tuple[float, list[dict]]] = {}


def scalp_gex_profile(symbol: str, spot: float, window: float = 0.04) -> list[dict]:
    """Profil de GEX par strike (pondéré open interest ET volume du jour),
    même calcul que `heatmap_fig` — porté sur `/scalp` v2 : c'était la seule
    vraie fonctionnalité de la page heatmap qui n'avait pas déjà un
    équivalent sur le nouveau graphique (niveaux/confluence/order-flow y
    sont déjà). Réutilise `_chain_for_day` et
    `metrics.gex_by_strike_weighted` tels quels plutôt que de recalculer
    quoi que ce soit — même source de vérité que la heatmap, jamais deux
    formules pour le même nombre.

    L'open interest décrit le positionnement installé, le volume du jour ce
    qui se traite et se couvre maintenant — un strike lourd en volume mais
    absent en open interest prend de l'importance en séance sans figurer
    dans la structure de la veille. D'où les DEUX séries plutôt qu'une.

    Mis en cache 10s (cf. _GEX_PROFILE_CACHE, même principe que
    confluence/order-flow) : lit la chaîne enrichie complète à chaque appel,
    pas gratuit à chaque cycle de 1s."""
    now = time.time()
    if INDICATORS_REMOTE:
        return _remote_value(_GEX_PROFILE_CACHE, symbol, [])
    hit = _GEX_PROFILE_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_HEAVY_CACHE_S:
        return hit[1]
    today = datetime.now(ET).strftime("%Y-%m-%d")
    df, chain_spot = _chain_for_day(symbol, today)
    if df is None or df.empty or not chain_spot:
        return []
    lo, hi = spot * (1 - window), spot * (1 + window)
    sel = df[df["strike"].between(lo, hi)]
    if sel.empty:
        return []
    oi = metrics.gex_by_strike_weighted(sel, spot, "open_interest") / 1e9
    vol = metrics.gex_by_strike_weighted(sel, spot, "volume") / 1e9
    strikes = sorted(set(oi.index) | set(vol.index))
    out = [{"price": float(k), "oi": float(oi.get(k, 0.0)), "vol": float(vol.get(k, 0.0))}
          for k in strikes]
    _GEX_PROFILE_CACHE[symbol] = (now, out)
    return out


_ORDERFLOW_PROFILE_CACHE: dict[str, tuple[float, dict]] = {}
VALUE_AREA_PCT = 0.70  # convention standard (≈1 écart-type) du volume profile

# Palier DÉDIÉ au profil de volume par jambe (leg profile + zones HVN/LVN non
# testées), découplé de `ib._vp_bucket` (5pts, pensé pour la détection
# HVL/absorption — un autre chantier, cf. passation). Demande explicite de
# l'utilisateur, prix NQ/ES avançant par 0.25 : "on a des trucs tous les 5
# points mini" après avoir vu le profil — trop grossier pour être lisible à
# l'échelle d'une jambe de swing (quelques dizaines de points).
ORDERFLOW_VP_BUCKET = {"NQ": 1.0, "ES": 1.0}
DEFAULT_ORDERFLOW_VP_BUCKET = 1.0


def _orderflow_vp_bucket(symbol: str) -> float:
    return ORDERFLOW_VP_BUCKET.get(symbol.upper(), DEFAULT_ORDERFLOW_VP_BUCKET)


def _volume_profile(leg_ticks: pd.DataFrame, symbol: str) -> dict | None:
    """Profil de volume par palier de prix sur un intervalle de ticks donné —
    paliers/colonnes selon `_orderflow_vp_bucket` (1pt par défaut, PAS
    `ib._vp_bucket` qui sert la détection HVL/absorption, un chantier
    séparé). Ajoute POC (palier le plus traité) et la zone de valeur à 70 %
    (VAH/VAL) : depuis le POC, on étend d'un palier à la fois du côté
    (haut ou bas) le plus volumineux jusqu'à couvrir VALUE_AREA_PCT du volume
    total — définition standard du volume profile, pas une invention maison."""
    if leg_ticks.empty:
        return None
    bucket_size = _orderflow_vp_bucket(symbol)
    bucket_key = (leg_ticks["price"] / bucket_size).round() * bucket_size
    g = pd.DataFrame({
        "vol": leg_ticks["volume"],
        "buy": leg_ticks["volume"].where(leg_ticks["side"] == "BUY", 0),
        "sell": leg_ticks["volume"].where(leg_ticks["side"] == "SELL", 0),
        "_bucket": bucket_key,
    }).groupby("_bucket").sum()
    if g.empty or g["vol"].sum() <= 0:
        return None
    sorted_idx = list(g.index.sort_values())
    poc_price = float(g["vol"].idxmax())
    poc_pos = sorted_idx.index(poc_price)
    lo_pos = hi_pos = poc_pos
    total = float(g["vol"].sum())
    covered = float(g.loc[poc_price, "vol"])
    target = total * VALUE_AREA_PCT
    while covered < target and (lo_pos > 0 or hi_pos < len(sorted_idx) - 1):
        vol_below = float(g.loc[sorted_idx[lo_pos - 1], "vol"]) if lo_pos > 0 else -1.0
        vol_above = float(g.loc[sorted_idx[hi_pos + 1], "vol"]) if hi_pos < len(sorted_idx) - 1 else -1.0
        if vol_above >= vol_below:
            hi_pos += 1
            covered += vol_above
        else:
            lo_pos -= 1
            covered += vol_below
    buckets = [{"price": float(p), "vol": float(r["vol"]), "buy": float(r["buy"]),
               "sell": float(r["sell"])} for p, r in g.iterrows()]
    return {"poc": poc_price, "vah": float(sorted_idx[hi_pos]), "val": float(sorted_idx[lo_pos]),
           "buckets": buckets}


def _leg_poc_lvn(kidx: np.ndarray, vols: np.ndarray, size: float) -> tuple[float, float] | None:
    """(POC, palier le moins traité) d'une jambe, à partir des paliers entiers
    de ses ticks — mêmes résultats que `_volume_profile` (égalités tranchées
    au premier prix croissant), sans groupby pandas par jambe."""
    if len(kidx) == 0:
        return None
    base = int(kidx.min())
    per = np.bincount(kidx - base, weights=vols)
    present = np.bincount(kidx - base) > 0
    if per.sum() <= 0:
        return None
    poc = int(np.argmax(per))
    lvn = int(np.argmin(np.where(present, per, np.inf)))
    return float((base + poc) * size), float((base + lvn) * size)


def _scalp_swing_legs(day_ticks: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Pivots swing CONFIRMÉS (cf. gex/bars.py::zigzag), même moteur que le
    bandeau (bar_volume=60, min_move=`scalp.move_threshold * 0.6`) — factorisé
    pour être appelé soit sur une fenêtre récente (jambes courantes, rapide),
    soit sur la séance ENTIÈRE (recherche de zones non testées, plus lent,
    cf. docstrings des deux appelants ci-dessous)."""
    if day_ticks.empty:
        return pd.DataFrame(columns=["ts", "price", "kind"])
    bars = volume_bars(day_ticks, bar_volume=60.0)
    if len(bars) < 5:
        return pd.DataFrame(columns=["ts", "price", "kind"])
    swings = zigzag(bars, min_move=scalp.move_threshold(symbol) * 0.6, wicks=True)
    return swings[~swings["kind"].str.endswith("?")].reset_index(drop=True)


def scalp_orderflow_profile(symbol: str, day_ticks: pd.DataFrame) -> dict:
    """Profils de volume ancrés sur les DEUX dernières jambes de swing (la en
    cours ET la dernière confirmée, pas que celle qui se dessine — sinon le
    contexte d'un retracement se perd, précision explicite de l'utilisateur)
    — remplace/complète `scalp_order_flow_zones`.

    Fenêtré à 90 min AVANT volume_bars (même convention que
    `scalp_inputs_swing`) : les deux jambes gardées sont par construction
    récentes, pas besoin de scanner toute la séance pour les trouver — et
    volume_bars (qui itère les ticks un par un) prenait jusqu'à 6s pour ES
    sur une séance entière (500k-1,4M ticks), bien trop lent pour un moteur
    planifié toutes les 8s (mesuré en direct le 2026-10-04).

    `untested` (zones HVN/LVN non revisitées) vient d'une fonction SÉPARÉE
    (`scalp_orderflow_untested`, plus bas) qui scanne la séance COMPLÈTE en
    arrière-plan, pas limitée à 90 min — demande explicite de l'utilisateur
    après avoir vu la fenêtre : "il peut tourner sur la plage complète en
    arrière-plan mais afficher d'abord 90 min". Les deux parties ont des
    coûts et des fraîcheurs différents, d'où deux fonctions et deux caches
    plutôt qu'un seul calcul qui devrait choisir entre rapide et complet.

    Mis en cache 10s (cf. _ORDERFLOW_PROFILE_CACHE)."""
    empty = {"legs": [], "untested": []}
    if INDICATORS_REMOTE:
        return _remote_value(_ORDERFLOW_PROFILE_CACHE, symbol, {"legs": [], "untested": []})
    if day_ticks.empty:
        return empty
    now = time.time()
    hit = _ORDERFLOW_PROFILE_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_HEAVY_CACHE_S:
        return hit[1]
    last_ts_all = float(day_ticks["ts"].iloc[-1])
    anchor = last_ts_all if last_ts_all < time.time() - 3600 else time.time()
    recent_ticks = day_ticks[day_ticks["ts"] >= anchor - 90 * 60]
    confirmed = _scalp_swing_legs(recent_ticks, symbol)
    legs = []
    if not confirmed.empty:
        last_ts = float(confirmed.iloc[-1]["ts"])
        now_ts = float(recent_ticks["ts"].iloc[-1])
        # (t0, t1, en_cours) : la jambe en cours (dernier pivot confirmé ->
        # maintenant) d'abord, puis l'avant-dernière -> dernière si elle existe.
        bounds = [(last_ts, now_ts, True)]
        if len(confirmed) >= 2:
            bounds.append((float(confirmed.iloc[-2]["ts"]), last_ts, False))
        for t0, t1, is_current in bounds:
            leg_ticks = recent_ticks[(recent_ticks["ts"] >= t0) & (recent_ticks["ts"] <= t1)]
            prof = _volume_profile(leg_ticks, symbol)
            if prof:
                prof.update(t0=int(t0), t1=int(t1), current=is_current)
                legs.append(prof)
    out = {"legs": legs, "untested": scalp_orderflow_untested(symbol, day_ticks),
          # Largeur du palier : un HVN/LVN est une ZONE (ce palier de prix),
          # pas un tick exact — demande explicite de l'utilisateur, affichée
          # côté client comme une bande plutôt qu'une ligne fine.
          "bucket_size": _orderflow_vp_bucket(symbol)}
    _ORDERFLOW_PROFILE_CACHE[symbol] = (now, out)
    return out


_ORDERFLOW_UNTESTED_CACHE: dict[str, tuple[float, list[dict]]] = {}
SCALP_FULLSCAN_CACHE_S = 60.0  # bien plus large que SCALP_HEAVY_CACHE_S (10s)
SCALP_UNTESTED_MAX = 20  # zones HVN/LVN affichées, les plus récentes (cf. docstring)
SCALP_UNTESTED_RAW_MAX = 60  # nœuds bruts envoyés, fusionnés en zones à l'affichage


def scalp_orderflow_untested(symbol: str, day_ticks: pd.DataFrame) -> list[dict]:
    """Zones HVN/LVN (High/Low Volume Node) non revisitées — scanne la
    séance ENTIÈRE (pas une fenêtre de 90 min comme `scalp_orderflow_profile`
    ci-dessus) : demande explicite de l'utilisateur après avoir vu la
    fenêtre de 90 min, "il peut tourner sur la plage complète en arrière-
    plan mais afficher d'abord 90 min" — ces zones anciennes n'ont aucune
    raison d'être bornées aux deux dernières jambes, seul le coût de calcul
    (volume_bars sur toute la séance, jusqu'à 6-8s pour ES) le justifiait.

    Mis en cache SCALP_FULLSCAN_CACHE_S (60s, pas 10s) : appelé à chaque
    cycle du moteur planifié (8s) comme tout le reste, mais ne recalcule
    pour de vrai qu'une fois sur ~7-8 cycles — le reste du temps, simple
    lecture de cache, exactement comme les autres indicateurs. Un TTL plus
    large qu'un calcul plus lent, pas une exception à la règle."""
    if INDICATORS_REMOTE:
        return _remote_value(_ORDERFLOW_UNTESTED_CACHE, symbol, [])
    if day_ticks.empty:
        return []
    now = time.time()
    hit = _ORDERFLOW_UNTESTED_CACHE.get(symbol)
    if hit and now - hit[0] < SCALP_FULLSCAN_CACHE_S:
        return hit[1]
    confirmed = _scalp_swing_legs(day_ticks, symbol)
    if len(confirmed) < 3:
        out: list[dict] = []
        _ORDERFLOW_UNTESTED_CACHE[symbol] = (now, out)
        return out
    last_ts = float(confirmed.iloc[-1]["ts"])
    touched_since = day_ticks[day_ticks["ts"] >= last_ts]
    lo_touched = float(touched_since["price"].min()) if not touched_since.empty else None
    hi_touched = float(touched_since["price"].max()) if not touched_since.empty else None
    # POC (= HVN) et palier le moins traité (= LVN) de CHAQUE jambe antérieure
    # à la dernière confirmée — plus de plafond à 4 jambes maintenant que ce
    # scan tourne à part, en arrière-plan, sur son propre cache 60s.
    untested = []
    # tranches par recherche dichotomique sur les horodatages triés : chaque
    # jambe coûte O(log N), au lieu d'un filtre sur toute la séance (O(N) par
    # jambe, donc quadratique au fil de la journée)
    sorted_ticks = day_ticks.sort_values("ts", kind="stable")
    tss = sorted_ticks["ts"].to_numpy()
    piv = confirmed["ts"].to_numpy(dtype=float)
    # palier de chaque tick calculé une fois (même arrondi que _volume_profile)
    size = _orderflow_vp_bucket(symbol)
    kidx = np.round(sorted_ticks["price"].to_numpy(dtype=float) / size).astype(np.int64)
    vols = sorted_ticks["volume"].to_numpy(dtype=float)
    for i in range(0, len(confirmed) - 2):
        t0, t1 = float(piv[i]), float(piv[i + 1])
        lo = int(np.searchsorted(tss, t0, side="left"))
        hi = int(np.searchsorted(tss, t1, side="right"))
        nodes = _leg_poc_lvn(kidx[lo:hi], vols[lo:hi], size)
        if nodes is None:
            continue
        for price, kind in zip(nodes, ("hvn", "lvn")):
            revisited = (lo_touched is not None and lo_touched <= price <= hi_touched)
            if not revisited:
                untested.append({"price": price, "kind": kind})
    # Déduplique par PRIX SEUL (pas (prix, nature)) EN PARTANT DE LA FIN —
    # bug vu en direct le 2026-10-04 : dédupliquer par (prix, nature)
    # laissait passer "HVN non testé" ET "LVN non testé" EMPILÉS au même
    # prix (le POC d'une jambe peut coïncider avec le palier le moins
    # traité d'une jambe voisine) — contradictoire à l'affichage, le même
    # prix ne peut pas être À LA FOIS le plus et le moins traité pour
    # qui regarde le graphique. Entre deux occurrences du même prix, on
    # garde la plus RÉCENTE (construit en ordre chronologique, dédupliqué
    # en sens inverse).
    #
    # (Jusqu'au 2026-10-16 : espacement minimum de 2 paliers entre deux nœuds
    # gardés, contre l'« escalier » de paliers adjacents en consolidation, et
    # plafond à SCALP_UNTESTED_MAX — ces deux règles s'appliquent maintenant
    # APRÈS fusion, côté affichage.)
    # (2026-10-16) Plus de filtre d'espacement minimum ici : les nœuds proches
    # sont désormais FUSIONNÉS en zones à l'affichage (réglage « fusion
    # HVN/LVN » de /scalp, cf. mergeUntested dans le script du graphique) au
    # lieu de ne garder que le plus récent. Plafond relevé d'autant
    # (SCALP_UNTESTED_RAW_MAX nœuds bruts, les plus récents).
    seen_price: set[float] = set()
    out = []
    for u in reversed(untested):
        price = u["price"]
        if price in seen_price:
            continue
        seen_price.add(price)
        out.append(u)
        if len(out) >= SCALP_UNTESTED_RAW_MAX:
            break
    _ORDERFLOW_UNTESTED_CACHE[symbol] = (now, out)
    return out


# Processus web en mode MOTEUR séparé (cf. gex/livestate.py) : les indicateurs
# /scalp sont calculés par le moteur et publiés ; ici on ne fait que les lire,
# sans jamais les recalculer, quel que soit leur âge.
INDICATORS_REMOTE = False
_INDICATOR_CACHES = {
    "confluence": "_CONFLUENCE_CACHE", "order_flow": "_ORDER_FLOW_CACHE",
    "gex_profile": "_GEX_PROFILE_CACHE", "orderflow_profile": "_ORDERFLOW_PROFILE_CACHE",
    "untested": "_ORDERFLOW_UNTESTED_CACHE", "absorptions": "_ABSORPTIONS_CACHE",
    "confluence_levels": "_CONFLUENCE_LEVELS_CACHE",
}


def _remote_value(cache: dict, symbol: str, default):
    hit = cache.get(symbol)
    return hit[1] if hit else default


def export_scalp_indicators(symbol: str) -> dict:
    """Caches d'indicateurs déjà calculés pour `symbol`, à publier."""
    out = {}
    for name, var in _INDICATOR_CACHES.items():
        hit = globals()[var].get(symbol)
        if hit:
            out[name] = hit[1]
    return out


def import_scalp_indicators(name: str, payload: dict) -> None:
    """Gestionnaire du miroir : `scalp-<SYM>.json` -> caches locaux."""
    symbol = name.split("-", 1)[1]
    now = time.time()
    for key, value in (payload.get("data") or {}).items():
        var = _INDICATOR_CACHES.get(key)
        if var:
            globals()[var][symbol] = (now, value)


def publish_scalp_indicators() -> None:
    from . import livestate
    for symbol in SCALP_SCHED_SYMBOLS:
        try:
            livestate.publish_json(f"scalp-{symbol}", export_scalp_indicators(symbol))
        except Exception:  # noqa: BLE001
            log.exception("Publication des indicateurs /scalp échouée (%s)", symbol)


# Moteur planifié des indicateurs /scalp (2026-10-04) — demande explicite de
# l'utilisateur : "plutôt que les recalculer par graphique, un moteur qui les
# calcule et remplit un fichier de données qui est ensuite envoyé à tous les
# onglets qui le demande". Jusqu'ici, scalp_context/scalp_confluence_zones/
# scalp_order_flow_zones/scalp_gex_profile/scalp_orderflow_profile étaient
# tous mis en cache 10s mais calculés PARESSEUSEMENT — le premier onglet (de
# potentiellement 15 traders sur le même symbole) à arriver après expiration
# du cache payait le calcul. Ici, un calcul planifié en continu, qu'un onglet
# soit ouvert ou non : les requêtes ne font plus jamais que LIRE un cache
# déjà chaud.
SCALP_SCHED_SYMBOLS = ("NQ", "ES")  # les deux seuls symboles de /scalp
SCALP_INDICATORS_EVERY_S = 20         # cadence du moteur d'indicateurs /scalp


PUBLISH_INDICATORS = False


def _refresh_scalp_indicators() -> None:
    """Rafraîchit en bloc les caches de /scalp v2 pour chaque symbole
    scalpé. Chaque étape isolée dans son propre try/except : un calcul raté
    pour un symbole/indicateur ne doit ni bloquer les autres ni faire
    planter le scheduler lui-même (qui tournerait alors en silence, sans
    qu'on s'en aperçoive avant longtemps — bien pire qu'une erreur visible
    une fois dans les logs)."""
    for symbol in SCALP_SCHED_SYMBOLS:
        ctx = None
        try:
            ctx = scalp_context(symbol)
        except Exception:  # noqa: BLE001
            log.exception("Rafraîchissement planifié scalp_context échoué (%s)", symbol)
        day_ticks = pd.DataFrame()
        try:
            day_ticks = _scalp_day_ticks(symbol)
        except Exception:  # noqa: BLE001
            log.exception("Rafraîchissement planifié ticks du jour échoué (%s)", symbol)
        try:
            scalp_order_flow_zones(symbol, day_ticks)
            scalp_orderflow_profile(symbol, day_ticks)
        except Exception:  # noqa: BLE001
            log.exception("Rafraîchissement planifié order-flow échoué (%s)", symbol)
        try:
            scalp_absorptions(symbol, _scalp_day_ticks(symbol, sides_only=False))
        except Exception:  # noqa: BLE001
            log.exception("Rafraîchissement planifié absorptions échoué (%s)", symbol)
        try:
            scalp_confluence_zones(symbol)
        except Exception:  # noqa: BLE001
            log.exception("Rafraîchissement planifié confluence échoué (%s)", symbol)
        if ctx is not None:
            try:
                spot = _scalp_live_spot(symbol, ctx)
                scalp_gex_profile(symbol, spot)
            except Exception:  # noqa: BLE001
                log.exception("Rafraîchissement planifié profil gamma échoué (%s)", symbol)
    if PUBLISH_INDICATORS:
        publish_scalp_indicators()


def scalp_indicators_channel(symbol: str, lang: str, swing: bool) -> broadcast.Channel:
    """Canal du flux /scalp-indicators-stream, partagé par les serveurs WSGI
    et asynchrone (cf. gex/asgi.py) : un seul producteur par clé."""
    # Canal partagé par (symbole, langue, swing) — cf. gex/broadcast.py : le
    # bandeau est calculé UNE fois par seconde pour tous les onglets
    # abonnés, poussé seulement quand il change (signature spot +
    # absorption), au lieu d'une boucle de calcul par connexion. Un cycle
    # de calcul raté ne ferme jamais le flux (géré par le canal) ; une
    # erreur d'écriture libère la connexion (générateur arrêté).
    def factory():
        last = {"banner_sig": None}

        def produce():
            ctx = scalp_context(symbol)
            if ctx is None:
                return None
            spot = _scalp_live_spot(symbol, ctx)
            absorb = scalp_absorption(symbol)
            banner_sig = (round(spot, 2), json.dumps(absorb, sort_keys=True, default=str))
            if banner_sig == last["banner_sig"]:
                return None
            last["banner_sig"] = banner_sig
            # `default=` rappelle to_plotly_json() sur chaque composant Dash
            # imbriqué (le niveau supérieur seul ne suffit pas)
            snap = {"banner": scalp_banner(symbol, ctx, spot, lang, absorb, swing=swing,
                                           edge=True)}
            return ("data: " + json.dumps(
                snap, default=lambda o: getattr(o, "to_plotly_json", lambda: str(o))())
                + "\n\n")
        return produce

    return broadcast.channel(("scalp-ind", symbol, lang, swing), factory, 1.0)


def swing_param(raw) -> float | None:
    """Seuil du swing H/L choisi dans les réglages /scalp (points), borné et
    arrondi au quart de point ; None = défaut du bandeau."""
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return None
    if not v > 0:
        return None
    return round(min(max(v, 0.25), 1000.0) * 4) / 4


def scalp_chart_channel(symbol: str, tf: str, swing: float | None = None) -> broadcast.Channel:
    """Canal du flux /chart-stream (cf. scalp_indicators_channel) ; un canal
    par (symbole, tf, seuil de swing)."""
    # Canal partagé par (symbole, tf). Pré-filtre conservé : les bougies et
    # niveaux ne changent pas sans que le spot bouge, sinon revérification
    # toutes les 5 s ; poussé seulement si la signature change.
    def factory():
        last = {"sig": None, "spot": None, "check": 0.0}

        def produce():
            ctx = scalp_context(symbol)
            if ctx is None:
                return None
            spot = _scalp_live_spot(symbol, ctx)
            now_mono = time.monotonic()
            if spot == last["spot"] and now_mono - last["check"] < 5.0:
                return None
            last["spot"], last["check"] = spot, now_mono
            data = scalp_v2_chart_data(symbol, ctx, spot, tf=tf, swing_pts=swing)
            candles = data.get("candles") or []
            markers = data.get("markers") or []
            tail = candles[-1] if candles else None
            sig = (len(candles), len(markers), len(data.get("absorptions") or []),
                   tail and (tail["time"], tail["close"]))
            if sig == last["sig"]:
                return None
            last["sig"] = sig
            return f"data: {json.dumps(data)}\n\n"
        return produce

    return broadcast.channel(("scalp-chart", symbol, tf, swing), factory, 1.0)


SCALP_PANELS = ("head", "ladder", "prints", "hedge", "price")
# bloc -> case « Masquer… » de Personnalisation qui le coupe
SCALP_PANEL_HIDE = {"ladder": "hide_ladder", "prints": "hide_tape",
                    "hedge": "hide_hedge_chart", "price": "hide_price_chart"}


def scalp_panels_snapshot(symbol: str, lang: str, window: int, min_size: float,
                          v1: bool, hide: frozenset) -> dict[str, str]:
    """Blocs de la page scalp hors bandeau et graphique principal, chacun
    sérialisé en JSON : composants Dash (en-tête, niveaux, gros prints) et
    descriptions Lightweight Charts (couverture des dealers, et prix sur
    /scalpv1 seulement — cf. gex/lwspec.py). Les blocs masqués par
    l'utilisateur ne sont pas calculés."""
    from plotly.utils import PlotlyJSONEncoder
    from . import lwspec

    def enc(o) -> str:
        return json.dumps(o, cls=PlotlyJSONEncoder)

    want = {b for b in SCALP_PANELS if SCALP_PANEL_HIDE.get(b) not in hide}
    if not v1:
        want.discard("price")              # /scalp : graphique LW (chart-stream)
    out: dict[str, str] = {}
    sctx = scalp_context(symbol)
    if v1 and sctx is not None:
        # /scalpv1 n'a pas le flux d'indicateurs : son bandeau (V1, sans
        # lecture normalisée) passe par ce flux-ci
        spot = _scalp_live_spot(symbol, sctx)
        out["banner"] = enc(scalp_banner(symbol, sctx, spot, lang, scalp_absorption(symbol),
                                         swing=False, edge=False))
    if "hedge" in want:
        spec = lwspec.fig_to_spec(cached_hedge_fig(symbol, lang, window), height=300)
        spec["key"] = f"scalp-{symbol}-{window}"
        spec["follow"] = True          # se recentre seul sur ses courbes
        out["hedge"] = enc(spec)
    if "prints" in want:
        out["prints"] = enc(tape_table(symbol, lang, min_size=min_size, include_combos=False))
    if sctx is None:
        wait = enc(html.Div(t(lang, "waiting_native"), className="hint"))
        out["head"] = wait
        if "ladder" in want:
            out["ladder"] = wait
        return out
    spot = _scalp_live_spot(symbol, sctx)
    out["head"] = enc(scalp_head(symbol, lang, sctx, spot))
    if "ladder" in want:
        out["ladder"] = enc(scalp_ladder(symbol, sctx, spot, lang))
    if "price" in want:
        spec = lwspec.fig_to_spec(scalp_price_fig(symbol, sctx, spot))
        spec["key"] = f"scalp-price-{symbol}"
        out["price"] = enc(spec)
    return out


def scalp_panels_channel(symbol: str, lang: str, window: int, min_size: float,
                         v1: bool, hide: frozenset) -> broadcast.Channel:
    """Canal du flux /scalp-stream (même principe que les deux canaux
    ci-dessus) : un calcul par seconde pour tous les onglets aux mêmes
    réglages, poussé seulement si un bloc a changé. Le message porte TOUS
    les blocs (un nouvel abonné reçoit un état complet) et une signature par
    bloc : le navigateur ne remplace que ceux dont la signature a changé."""
    def factory():
        last = {"sig": None}

        def produce():
            blocks = scalp_panels_snapshot(symbol, lang, window, min_size, v1, hide)
            sig = {k: format(hash(v) & 0xFFFFFFFF, "x") for k, v in blocks.items()}
            if sig == last["sig"]:
                return None
            last["sig"] = sig
            body = ",".join(f'"{k}":{v}' for k, v in blocks.items())
            return f'data: {{"sig":{json.dumps(sig)},"blocks":{{{body}}}}}\n\n'
        return produce

    return broadcast.channel(("scalp-panels", symbol, lang, window, min_size, v1,
                              tuple(sorted(hide))), factory, 1.0)


def scalp_panels_params(args) -> tuple:
    """(lang, window, min_size, v1, hide) depuis la requête du flux."""
    def num(name, default, cast):
        try:
            return cast(args.get(name, default))
        except (TypeError, ValueError):
            return default
    hide = frozenset(h for h in (args.get("hide") or "").split(",")
                     if h in SCALP_PANEL_HIDE.values())
    return (args.get("lang", "fr"), num("window", -1, int), num("min", 0.0, float),
            args.get("v1") == "1", hide)


# --- Graphiques Lightweight Charts poussés en SSE ---------------------------
# Nom -> (constructeur de la description, cadence de recalcul en s). Les
# constructeurs réutilisent les figures existantes (cf. gex/lwspec.py) : même
# calcul que les PNG du bot. Un canal par (graphique, paramètres), partagé par
# tous les onglets, poussé seulement quand la description change.
def _lw_list(v: str | None) -> list[str]:
    return [x for x in (v or "").split(",") if x]


def _lw_hedge(a: dict) -> dict:
    from . import lwspec
    try:
        window = int(a.get("window", 15))
    except ValueError:
        window = 15
    return lwspec.fig_to_spec(cached_hedge_fig(a["symbol"], a["lang"], window),
                              height=int(a.get("h") or 340))


def _lw_fig(builder):
    def build(a: dict) -> dict:
        from . import lwspec
        return lwspec.fig_to_spec(builder(a))
    return build


LW_CHARTS = {
    # flux OPRA : minute en cours comprise (tape_day), d'où la cadence de 2 s
    "flow": (_lw_fig(lambda a: flow_fig(a["symbol"], a["lang"], a.get("day") or None)), 2.0),
    "gflow": (_lw_fig(lambda a: gamma_flow_fig(a["symbol"], a["lang"], a.get("day") or None,
                                               _lw_list(a.get("series")))), 2.0),
    "tape": (_lw_fig(lambda a: tape_fig(a["symbol"], a["lang"], a.get("day") or None,
                                        _lw_list(a.get("series")))), 2.0),
    "history": (_lw_fig(lambda a: history_fig(a["symbol"], a["lang"])), 30.0),
    "spotzg": (_lw_fig(lambda a: spot_zg_fig(a["symbol"], a["lang"])), 30.0),
    "hedge": (_lw_hedge, 1.0),
    "heatmap": (lambda a: heatmap_spec(
        a["symbol"], a["lang"], a.get("day") or None,
        float(a.get("window") or 0.04), a.get("unit") or None,
        _lw_list(a.get("levels")) if "levels" in a else None), 2.0),
    # pas un graphique : la version de la chaîne affichée (cf. dcc.Store
    # « chain-ver »), poussée à chaque changement
    "chainver": (lambda a: {"v": chain_version(a["symbol"])}, 1.0),
}
LW_ARGS = ("symbol", "lang", "day", "series", "window", "unit", "levels", "h")


def chain_version(symbol: str) -> str:
    """Identifiant de la chaîne affichée pour `symbol` : change à chaque
    réévaluation OPRA (gex/livechain.py) ou nouveau pull CBOE."""
    st = chain_state(symbol)
    with STATE.lock:
        snap, df = st.snapshot, st.enriched
    if snap is None or df is None:
        return "none"
    return f"{snap.feed_timestamp}|{id(df)}"


def lw_params(args) -> tuple | None:
    """Paramètres d'un flux de graphique, filtrés (clé du canal partagé)."""
    a = {k: str(args.get(k)) for k in LW_ARGS if args.get(k) is not None}
    if a.get("symbol") not in UNDERLYINGS:
        return None
    a.setdefault("lang", "fr")
    return tuple(sorted(a.items()))


LW_MULTI_MAX = 12


def lw_multi_channels(raw: str | None) -> dict[str, broadcast.Channel]:
    """Canaux d'un flux multiplexé : `raw` = JSON [{"id", "name", "args"}].
    Entrées invalides ignorées ; au plus LW_MULTI_MAX graphiques."""
    try:
        items = json.loads(raw or "[]")
    except ValueError:
        return {}
    out: dict[str, broadcast.Channel] = {}
    for it in items[:LW_MULTI_MAX] if isinstance(items, list) else ():
        if not isinstance(it, dict):
            continue
        name, tag = it.get("name"), it.get("id")
        params = lw_params(it.get("args") or {})
        if name in LW_CHARTS and isinstance(tag, str) and params is not None:
            out[tag] = lw_channel(name, params)
    return out


def lw_channel(name: str, params: tuple) -> broadcast.Channel:
    builder, interval = LW_CHARTS[name]

    def factory():
        last = {"j": None}

        def produce():
            j = json.dumps(builder(dict(params)), default=float)
            if j == last["j"]:
                return None
            last["j"] = j
            return f"data: {j}\n\n"
        return produce

    return broadcast.channel(("lw", name, params), factory, interval)


def _scalp_as_of(symbol: str) -> str | None:
    """Heure UTC de la dernière salve de la chaîne, pour repérer des niveaux périmés."""
    st = chain_state(symbol)
    with STATE.lock:
        snap = st.snapshot
    if snap is None:
        return None
    at = snap.fetched_at
    at = at.replace(tzinfo=UTC) if at.tzinfo is None else at.astimezone(UTC)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


# Notionnel de l'open interest joint aux flux de niveaux (tuile Options de
# Squirrel X) : même définition que /api/v1/<symbole>/levels, cf.
# metrics.notional_by_strike. Par sous-jacent, refait à l'arrivée d'une chaîne.
NOTIONAL_KINDS = ("gex", "cw", "ps")          # les niveaux qui SONT des strikes
_FEED_NOTIONAL: dict[str, tuple[tuple, dict]] = {}


def _feed_notional(underlying: str) -> dict | None:
    """{"": notionnel par strike toutes échéances, "_0dte": échéance la plus
    proche}, dans la monnaie de `underlying`. None sans chaîne."""
    st = chain_state(underlying)
    with STATE.lock:
        df, snap = getattr(st, "enriched", None), getattr(st, "snapshot", None)
    if df is None or snap is None or df.empty:
        return None
    today = datetime.now(ET).date()
    key = (snap.fetched_at, today)
    hit = _FEED_NOTIONAL.get(underlying)
    if hit and hit[0] == key:
        return hit[1]
    tables = {}
    for suffix, bucket in (("", "Tout"), ("_0dte", "0DTE")):
        try:
            sub = metrics.select_bucket(df, bucket, today)
        except Exception:  # noqa: BLE001 — pas de 0DTE (week-end, chaîne partielle)
            sub = df.iloc[0:0]
        tables[suffix] = metrics.notional_by_strike(sub, snap.spot)
    _FEED_NOTIONAL[underlying] = (key, tables)
    return tables


def _notional_row(row: dict, kind: str, strike: float, table) -> dict:
    """Ajoute le notionnel à un niveau qui est un strike ; rien pour un Gamma
    Flip, un HVL ou une borne, ni pour un strike absent de la chaîne."""
    if table is not None and kind in NOTIONAL_KINDS and strike in table.index:
        row.update({c: float(v) for c, v in table.loc[strike].items()})
    return row


def _trough(r) -> dict:
    """`trough` sur un Zéro Gamma qui est le point bas du cumul ; absent sinon."""
    return {"trough": True} if r.trough else {}


def _notional_totals(tables: dict | None) -> dict:
    return {f"{c}_total{suffix}": float(t[c].sum())
            for suffix, t in (tables or {}).items() for c in t.columns}


def _chain_contract(symbol: str) -> str | None:
    """Contrat dans lequel sont les strikes de la chaîne NQ / ES affichée, None
    pour un sous-jacent cash (cf. contracts.chain_contract)."""
    if symbol not in ("NQ", "ES"):
        return None
    st = chain_state(symbol)
    with STATE.lock:
        df = getattr(st, "enriched", None)
    return contracts.chain_contract(df)


def scalp_feed_levels(symbol: str) -> dict | None:
    """Niveaux du graphique /scalp pour un indicateur distant, sans le spot."""
    ctx = scalp_context(symbol)
    if ctx is None:
        return None
    notio = _feed_notional(symbol)

    zeros = ctx.get("zeros") or {}

    def ladder(keys, walls, suffix, zg, hvl):
        # `dist` et `near` dépendent du spot et ne sont pas envoyés.
        table = notio[suffix] if notio else None
        return [_notional_row({"name": r.name, "price": r.price, "color": rung_color(r),
                               "kind": r.kind, "gex": r.gex, **_trough(r)},
                              r.kind, r.price, table)
                for r in _with_remote_levels(symbol, ctx["snap_spot"], keys, zeros.get(suffix, (None, False)),
                                             scalp.build_ladder(symbol, ctx["snap_spot"], zg, hvl,
                                                                keys, walls))]
    return {"symbol": symbol, "as_of": _scalp_as_of(symbol),
            **contracts.feed_fields(symbol, _chain_contract(symbol)),
            "levels": ladder(ctx["keys"], ctx["walls"], "", ctx["zg"], ctx["hvl"]),
            "levels_0dte": ladder(ctx.get("keys_0dte") or {}, ctx.get("walls_0dte") or [], "_0dte",
                                  *ctx.get("flips_0dte", (None, None))),
            **_notional_totals(notio)}


def scalp_feed_profile(symbol: str) -> dict | None:
    """Profil par strike du graphique /scalp pour un indicateur distant."""
    ctx = scalp_context(symbol)
    if ctx is None:
        return None
    profile = scalp_gex_profile(symbol, _scalp_live_spot(symbol, ctx))
    if not profile:
        return None
    return {"symbol": symbol, "as_of": _scalp_as_of(symbol),
            **contracts.feed_fields(symbol, _chain_contract(symbol)), "profile": profile}


SCALP_FEED_BUILDERS = {"levels": scalp_feed_levels, "profile": scalp_feed_profile}
SCALP_FEED_INTERVAL_S = 2.0


def scalp_feed_channel(kind: str, symbol: str) -> broadcast.Channel:
    builder = SCALP_FEED_BUILDERS[kind]

    def factory():
        last = {"j": None}

        def produce():
            content = builder(symbol)
            if content is None:
                return None
            # allow_nan=False : un NaN rendrait l'événement illisible côté client.
            j = json.dumps(content, allow_nan=False)
            if j == last["j"]:
                return None
            last["j"] = j
            return f"data: {j}\n\n"
        return produce

    return broadcast.channel(("scalp-feed", kind, symbol), factory, SCALP_FEED_INTERVAL_S)


def scalp_feed_channels(products: str | None) -> dict[str, broadcast.Channel]:
    """Canaux du flux /api/v1/ticks/stream, partagés par tous les clients. Par défaut
    NQ et ES ; un produit sans /scalp (MNQ, CL...) est ignoré."""
    wanted = SCALP_SCHED_SYMBOLS if products is None else products.split(",")
    return {f"{kind}:{symbol}": scalp_feed_channel(kind, symbol)
            for symbol in wanted if symbol in SCALP_SCHED_SYMBOLS
            for kind in SCALP_FEED_BUILDERS}


# Options liées : niveaux des sous-jacents cash d'un future, pour Squirrel X.
# Le premier de chaque paire porte le plus de gamma (mesuré du 04 au 10/11/2026).
LINKED_UNDERLYINGS = {"NQ": ("QQQ", "NDX"), "ES": ("SPX", "SPY")}
# Un message lié toutes les 15 s au plus : la conversion suit le basis, les
# niveaux eux-mêmes ne bougent qu'à l'arrivée d'une chaîne.
LINKED_FEED_INTERVAL_S = 15.0
# Durée de vie minimale du calcul des niveaux d'un sous-jacent. Le zero gamma
# (deux fois par sous-jacent) est le calcul qui a saturé le serveur les 03 et
# 05/10/2026 : jamais par client, jamais plus souvent que ceci.
LINKED_NATIVE_TTL_S = 60.0
_LINKED_NATIVE: dict[str, tuple[float, object, dict]] = {}
_LINKED_FLIPS: dict[str, tuple] = {}   # (fetched_at, hvl, flips 0DTE)


def _bucket_flips(df: pd.DataFrame, spot: float, bucket: str) -> tuple[float | None, float | None]:
    """(flip, HVL) d'un périmètre d'échéances, comme ses murs. Pour les flux
    distants : le sélecteur 0DTE de Squirrel X montrait le flip toutes
    échéances (08/12/2026)."""
    try:
        sub = metrics.select_bucket(df, bucket, datetime.now(ET).date())
        if sub.empty:
            return None, None
        return (metrics.zero_gamma(sub, spot),
                metrics.zero_gamma(sub, spot, weight_col="volume"))
    except Exception:  # noqa: BLE001 — chaîne partielle : pas de flip plutôt qu'un faux
        return None, None


def _bucket_zero(df: pd.DataFrame, bucket: str) -> tuple[float | None, bool]:
    """(Zéro Gamma du cumul par strike, replié sur le point bas ?) d'un périmètre,
    pour les flux distants."""
    try:
        return metrics.cumulative_zero_info(
            metrics.select_bucket(df, bucket, datetime.now(ET).date()))
    except Exception:  # noqa: BLE001 — chaîne partielle : rien plutôt qu'un faux
        return None, False


def _with_remote_levels(symbol: str, spot: float, keys: dict | None,
                        zero: tuple[float | None, bool], rungs: list) -> list:
    """Ajoute à une échelle des flux distants les niveaux que /scalp n'affiche
    pas : max pain (échéance la plus proche) et Zéro Gamma du cumul."""
    extra = (("Max Pain", (keys or {}).get("max_pain"), "mp", False),
             ("Zéro Gamma", zero[0], "zcum", zero[1]))
    rungs = rungs + [scalp.Rung(name, float(px), kind, None, float(px) - spot,
                                abs(float(px) - spot) <= scalp.near_threshold(symbol), trough)
                     for name, px, kind, trough in extra if px is not None]
    return sorted(rungs, key=lambda r: (-r.price, r.name))


def _linked_native(underlying: str) -> dict | None:
    """Échelle de niveaux d'un sous-jacent cash dans SON prix (strikes natifs),
    recalculée à l'arrivée d'une chaîne et au plus toutes les `LINKED_NATIVE_TTL_S`."""
    st = chain_state(underlying)
    with STATE.lock:
        df, snap, summary = st.enriched, st.snapshot, st.summary
    if df is None or snap is None:
        return None
    now = time.time()
    hit = _LINKED_NATIVE.get(underlying)
    # Recalcul au plus toutes les TTL secondes, même sans nouvelle chaîne : la
    # nuit, le côté des murs suit le future (side_spot, 09/12/2026). Les flips,
    # coûteux et indépendants du côté, ne se recalculent qu'à une chaîne neuve.
    if hit and now - hit[0] < LINKED_NATIVE_TTL_S:
        return hit[2]
    ref = ref_spot(underlying, snap.spot)
    side_px = side_spot(underlying, snap.spot)
    fl = _LINKED_FLIPS.get(underlying)
    if fl is None or fl[0] != snap.fetched_at:
        fl = (snap.fetched_at, metrics.zero_gamma(df, snap.spot, weight_col="volume"),
              _bucket_flips(df, snap.spot, "0DTE"))
        _LINKED_FLIPS[underlying] = fl
    zg = summary.zero_gamma if summary else None
    hvl = fl[1]

    def ladder(bucket):
        try:
            res = metrics.compute_levels(df, ref, side_px, bucket=bucket)
        except Exception:  # noqa: BLE001 — pas de 0DTE (week-end, chaîne partielle)
            return []
        walls = []
        if not res["levels"].empty:
            labels = wall_labels(res["levels"])
            walls = [(labels[lv.strike], lv.strike, lv.gex) for lv in res["levels"].itertuples()]
        b_zg, b_hvl = (zg, hvl) if bucket == "Tout" else fl[2]
        return _with_remote_levels(underlying, snap.spot, res["keys"], _bucket_zero(df, bucket),
                                   scalp.build_ladder(underlying, snap.spot, b_zg, b_hvl,
                                                      res["keys"], walls))
    native = {"as_of": _scalp_as_of(underlying), "levels": ladder("Tout"), "levels_0dte": ladder("0DTE")}
    _LINKED_NATIVE[underlying] = (now, snap.fetched_at, native)
    return native


def scalp_feed_linked(symbol: str, underlying: str) -> dict | None:
    """Niveaux de `underlying` (QQQ, NDX, SPX, SPY) pour le graphique du future
    `symbol` : chaque ligne porte son `strike` natif et son `price` en points du
    future. Conversion par `gex/scales.py` : décalage du basis pour l'indice de
    ce future (exact), ratio des prix pour l'ETF (approximation, à lire comme une
    zone). Marché cash fermé, le basis est le dernier mesuré en séance,
    figé : cf. `_transform_for`. None si la conversion est impossible,
    plutôt que des prix faux."""
    native = _linked_native(underlying)
    if native is None:
        return None
    xf, ratio, mode = _transform_for(underlying, symbol)
    if mode == "native":
        return None
    live = market_is_open() or (mode == "ratio" and etf_live_ratio(underlying, symbol) is not None)
    source = scales.scale_by_key(symbol).source
    frozen = None if live else _closed_basis(UNDERLYINGS.get(source))

    notio = _feed_notional(underlying)      # monnaie du sous-jacent, non convertie

    def rows(rungs, suffix):
        table = notio[suffix] if notio else None
        return [_notional_row({"name": r.name, "strike": round(r.price, 4),
                               "price": scalp.round_to_tick(symbol, xf(r.price)),
                               "color": rung_color(r), "kind": r.kind, "gex": r.gex,
                               **_trough(r)},
                              r.kind, r.price, table) for r in rungs]
    out = {"symbol": symbol, "underlying": underlying, "as_of": native["as_of"], "mode": mode,
           # le future suivi par le flux de prix : c'est lui qui a servi à convertir
           **contracts.feed_fields(symbol, contracts.short_symbol(QUOTES.stream_of(symbol))),
           # heure de mesure de la conversion : maintenant si le cash cote, sinon
           # celle de la chaîne de l'indice dont vient le basis figé
           "basis_as_of": (datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if live
                           else frozen[1].astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if frozen
                           else _scalp_as_of(source)),
           "basis_live": live,
           "levels": rows(native["levels"], ""), "levels_0dte": rows(native["levels_0dte"], "_0dte"),
           **_notional_totals(notio)}
    if mode == "basis":
        out["basis"] = round(xf(0.0), 2)
    else:
        out["ratio"] = round(ratio, 6)
    return out


# Grille complète des strikes (linked=full) : lourde (des centaines de lignes),
# donc refaite au plus toutes les 5 min. L'open interest ne change qu'une fois
# par jour ; seul le gamma glisse avec le prix.
LINKED_STRIKES_TTL_S = 300.0
LINKED_STRIKES_INTERVAL_S = 60.0
# dex : dollars de delta des dealers, -delta × OI × multiplicateur × spot (cf.
# metrics.py) — dealers supposés vendeurs des calls ET des puts, convention du DEX
# total de Gex, différente de celle du gex de la même grille. Colonnes ajoutées en
# fin de liste le 19/12/2026 : le client lit par nom de colonne.
STRIKES_COLUMNS = ["strike", "call_oi", "put_oi", "gex", "call_oi_0dte", "put_oi_0dte",
                   "gex_0dte", "dex", "dex_0dte"]
_LINKED_STRIKES: dict[str, tuple[float, dict]] = {}


def scalp_feed_strikes(symbol: str, underlying: str) -> dict | None:
    """Tous les strikes de `underlying` portant de l'open interest : OI des calls
    et des puts et GEX net ($ par 1 % de mouvement, dealers longs calls et courts
    puts), toutes échéances puis échéance la plus proche (0DTE). Strikes NATIFS :
    la conversion vers le future est celle du message `levels:` de la même paire
    (`mode`, `basis` ou `ratio`), que le client applique lui-même — l'inclure ici
    ferait renvoyer toute la grille à chaque variation du basis."""
    now = time.time()
    hit = _LINKED_STRIKES.get(underlying)
    if hit is None or now - hit[0] >= LINKED_STRIKES_TTL_S:
        st = chain_state(underlying)
        with STATE.lock:
            df, snap = st.enriched, st.snapshot
        if df is None or snap is None or df.empty:
            return None

        def per_strike(d):
            calls = d["type"] == "C"
            return pd.DataFrame({
                "call_oi": d["open_interest"].where(calls, 0.0).groupby(d["strike"]).sum(),
                "put_oi": d["open_interest"].where(~calls, 0.0).groupby(d["strike"]).sum(),
                "gex": d["gex"].groupby(d["strike"]).sum(),
                "dex": d["dex"].groupby(d["strike"]).sum()})
        near = df["expiry"].min()
        grid = per_strike(df).join(per_strike(df[df["expiry"] == near]).add_suffix("_0dte")).fillna(0.0)
        grid = grid[(grid["call_oi"] + grid["put_oi"]) > 0].round(0).astype("int64")
        grid = grid[STRIKES_COLUMNS[1:]]
        hit = (now, {"as_of": _scalp_as_of(underlying), "expiry_0dte": str(near)[:10],
                     "columns": STRIKES_COLUMNS,
                     "rows": [[float(k), *map(int, r)] for k, r in zip(grid.index, grid.to_numpy())]})
        _LINKED_STRIKES[underlying] = hit
    return {"symbol": symbol, "underlying": underlying, **hit[1]}


def _linked_channel(key: str, builder, symbol: str, underlying: str, interval: float) -> broadcast.Channel:
    def factory():
        last = {"j": None}

        def produce():
            content = builder(symbol, underlying)
            if content is None:
                return None
            j = json.dumps(content, allow_nan=False)
            if j == last["j"]:
                return None
            last["j"] = j
            return f"data: {j}\n\n"
        return produce
    return broadcast.channel((key, symbol, underlying), factory, interval)


def scalp_linked_channel(symbol: str, underlying: str) -> broadcast.Channel:
    return _linked_channel("scalp-linked", scalp_feed_linked, symbol, underlying, LINKED_FEED_INTERVAL_S)


def scalp_strikes_channel(symbol: str, underlying: str) -> broadcast.Channel:
    return _linked_channel("scalp-strikes", scalp_feed_strikes, symbol, underlying,
                           LINKED_STRIKES_INTERVAL_S)


def scalp_linked_channels(products: str | None, cash: str | None,
                          full: bool = False) -> dict[str, broadcast.Channel]:
    """Canaux `levels:<FUTURE>:<SOUS-JACENT>` : tous les sous-jacents des futures
    de `products`, et le sous-jacent de chaque graphique cash de `cash`. Avec
    `full`, la grille `strikes:<FUTURE>:<SOUS-JACENT>` des mêmes paires en plus."""
    futures = [] if products is None and cash is not None else (
        SCALP_SCHED_SYMBOLS if products is None else products.split(","))
    wanted = {(f, u) for f in futures for u in LINKED_UNDERLYINGS.get(f, ())}
    asked = (cash or "").split(",")
    wanted |= {(f, u) for f, us in LINKED_UNDERLYINGS.items() for u in us if u in asked}
    chs = {f"levels:{f}:{u}": scalp_linked_channel(f, u) for f, u in sorted(wanted)}
    if full:
        chs.update({f"strikes:{f}:{u}": scalp_strikes_channel(f, u) for f, u in sorted(wanted)})
    return chs


_SCALP_INDICATOR_SCHED = None


def start_scalp_indicator_scheduler() -> None:
    """Démarre le moteur ci-dessus — appelé UNE fois depuis `gex/run.py`
    (jamais depuis `create_app()` : les tests construisent l'app à répétition
    sans jamais vouloir de vrai travail de fond, exactement pourquoi
    `gex/scheduler.py::start_scheduler` est déjà séparé de `create_app()`
    aujourd'hui — même principe ici, pas une nouvelle règle).

    Scheduler DÉDIÉ, distinct de celui de `gex/scheduler.py` (qui pilote
    l'ingestion critique — chaînes d'options, flush des fichiers) : une
    lenteur ou une erreur ici ne doit jamais retarder ces tâches-là, et
    inversement. Intervalle (8s) sous le TTL des caches (10s, cf.
    SCALP_CACHE_S/SCALP_HEAVY_CACHE_S) : jamais trouvé expiré par une
    requête, toujours rafraîchi juste avant."""
    global _SCALP_INDICATOR_SCHED
    if _SCALP_INDICATOR_SCHED is not None:
        return
    from apscheduler.schedulers.background import BackgroundScheduler
    sched = BackgroundScheduler(timezone="America/New_York")
    # Intervalle relevé 8s->20s (2026-10-05, nuit des 4 pannes) : mesuré en
    # régime stable (caches chauds), un cycle NQ+ES prend 0,2-1,2s — large
    # marge sous l'ancien budget de 8s. MAIS le tout premier cycle après
    # chaque redémarrage (caches froids) prend 14-15s, et sous charge réelle
    # (beaucoup de threads waitress actifs se contentant le GIL), ce même
    # cycle peut ralentir bien au-delà de sa durée isolée — un budget trop
    # serré (8s) transforme alors un ralentissement ponctuel en dépassements
    # en cascade (job jamais fini avant le suivant, pression CPU qui
    # s'auto-entretient). 20s laisse une vraie marge sans dégrader la
    # fraîcheur perçue (les caches eux-mêmes restent à 10s/60s).
    # Relevé 20s->60s en urgence le 2026-10-05 (~10h ET, lundi, première
    # vraie séance depuis ces 20s) : le job sautait son propre cycle en
    # boucle ("maximum number of running instances reached") — il traite
    # `_scalp_day_ticks` (TOUS les ticks bruts de la séance en cours, pas
    # une fenêtre) pour NQ et ES, et sous le vrai volume d'une séance active
    # (vs quasi rien le week-end précédent, jamais testé sous charge réelle)
    # un seul passage dépasse déjà 20s. Tant qu'il ne finit jamais, il
    # retient le GIL en continu et ralentit TOUT le reste du serveur, pas
    # seulement /scalp (cause probable du ralentissement général observé ce
    # matin, pas seulement tape-tick). 60s laisse une vraie marge ; si ça
    # continue à sauter, le vrai problème est algorithmique (groupby sur
    # l'historique complet plutôt qu'une fenêtre) et mérite une session
    # dédiée, pas un nouveau réglage d'urgence.
    # next_run_time décalé de 20s : évite que ce job tombe pile au même
    # instant que flush_ticks/flush_optprints (aussi 60s, gex/scheduler.py)
    # et pull_all — repéré en direct le 2026-10-05, des pics de charge
    # ponctuels coïncidant avec plusieurs jobs 60s qui dérivent en phase.
    # Redescendu à 20 s le 2026-10-08 : le passage complet est désormais
    # linéaire (volume_bars, zones non testées et absorptions vectorisés :
    # 2,6 s à froid pour NQ + ES à 600 000 ticks chacun, mesuré le 2026-10-08,
    # contre >20 s le 05) et tourne dans le processus moteur en mode GEX_ENGINE. max_instances/coalesce gardent la sécurité :
    # un cycle trop long saute le suivant au lieu de s'empiler.
    sched.add_job(_refresh_scalp_indicators, "interval", seconds=SCALP_INDICATORS_EVERY_S,
                 max_instances=1, coalesce=True,
                 next_run_time=datetime.now(ET) + timedelta(seconds=20))
    # Replay de la heatmap (gex/replay.py) : une image par minute de ce que
    # la heatmap affiche, pour NQ/ES/SPX/NDX — dans CE processus, celui qui
    # tient les chaînes (moteur, sinon dashboard). Décalé de 35 s pour ne pas
    # tomber avec les jobs à la minute.
    from . import replay
    sched.add_job(replay.record_all, "interval", seconds=replay.FRAME_EVERY_S,
                  max_instances=1, coalesce=True,
                  next_run_time=datetime.now(ET) + timedelta(seconds=35))
    sched.start()
    _SCALP_INDICATOR_SCHED = sched


# Sélecteur de TF (/scalp v2, demandé explicitement le 2026-10-03 après
# avoir découvert que les barres-volume espacent le temps de façon
# irrégulière, déroutant face à un graphique "1 min" classique) : un préfixe
# "t" = minutes (bougies classiques, ré-échantillonnées depuis les bougies
# 1 min déjà captées) ou "v" = volume (barres-volume, base du swing validé
# le 2026-10-03, cf. gex/bars.py). Pivots swing (zigzag) calculés sur les
# DEUX familles depuis le 2026-10-05 (demande explicite) — même moteur,
# même seuil (move_threshold*0.6), seul le découpage des barres change.
CHART_TF_OPTIONS = [
    {"label": "1 min", "value": "t1"}, {"label": "5 min", "value": "t5"},
    {"label": "10 min", "value": "t10"}, {"label": "15 min", "value": "t15"},
    {"label": "1h", "value": "t60"}, {"label": "4h", "value": "t240"},
    {"label": "6 vol", "value": "v6"}, {"label": "60 vol", "value": "v60"},
    {"label": "600 vol", "value": "v600"},
]
CHART_TF_DEFAULT = "t1"  # 1 min par défaut, familier — pas le même usage que
# le bar_volume=60 du bandeau (scalp_inputs_swing), qui reste fixe en
# interne quel que soit le TF choisi ici pour l'affichage.


def _resample_price_bars(df: pd.DataFrame, minutes: int) -> pd.DataFrame:
    """Bougies `df` (1 min, colonnes timestamp/open/high/low/close, naïves
    en heure ET — cf. to_local) ré-échantillonnées à `minutes`."""
    idx = pd.to_datetime(df["timestamp"])
    out = (df.set_index(idx)[["open", "high", "low", "close"]]
          .resample(f"{minutes}min").agg(
              {"open": "first", "high": "max", "low": "min", "close": "last"})
          .dropna().reset_index(names="timestamp"))
    return out


def _scalp_day_ticks(symbol: str, sides_only: bool = True) -> pd.DataFrame:
    """Ticks BUY/SELL de la séance en cours, repli sur le dernier jour
    disponible si elle est encore vide (nuit, week-end) — factorisé le
    2026-10-04 : utilisé par `scalp_v2_chart_data` ET par le moteur planifié
    `_refresh_scalp_indicators` ci-dessous, jamais deux copies de cette
    logique de repli qui pourraient diverger."""
    from .tickcapture import _session_day
    day = _session_day(time.time())
    day_ticks = _ticks_cached(symbol, day, sides_only)
    if day_ticks.empty:
        # Repli : séance en cours encore vide — dernier jour avec des ticks,
        # même principe que `scalp_price_fig` pour les bougies Plotly.
        days = store.tick_days(symbol)
        if days:
            day_ticks = _ticks_cached(symbol, days[-1], sides_only)
    return day_ticks


_TICKS_CACHE: dict[tuple[str, str, bool], tuple[tuple, pd.DataFrame]] = {}
_TICKS_LOCK = threading.Lock()


def _ticks_cached(symbol: str, day: str, sides_only: bool = True) -> pd.DataFrame:
    """Ticks d'un jour (BUY/SELL seulement par défaut ; bruts avec
    `sides_only=False`, pour la détection d'absorption où un côté indéterminé
    coupe une salve), relus seulement quand le fichier change (le process
    capture le réécrit ~1 fois/min) : tous les appelants partagent UNE
    lecture par écriture au lieu d'une par appel. Lecture seule."""
    path = store.SETTINGS.data_dir / "ticks" / symbol / f"{day}.parquet"
    try:
        st = path.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        sig = None                 # pas de fichier : lecture directe, sans cache
    def load():
        df = store.load_ticks(symbol, day)
        if sides_only and not df.empty:
            df = df[df["side"].isin(("BUY", "SELL"))]
        return df
    if sig is None:
        return load()
    with _TICKS_LOCK:
        hit = _TICKS_CACHE.get((symbol, day, sides_only))
        if hit and hit[0] == sig:
            return hit[1]
        df = load()
        _TICKS_CACHE[(symbol, day, sides_only)] = (sig, df)
        return df


def _scalp_indicator_snapshot(symbol: str, ctx: dict, spot: float,
                              day_ticks: pd.DataFrame) -> dict:
    """Niveaux/confluence/order-flow/profils — la partie de
    `scalp_v2_chart_data` PARTAGÉE entre tous les onglets ouverts sur ce
    symbole (contrairement aux bougies, qui dépendent du choix de TF
    propre à chaque onglet). Factorisée le 2026-10-04 : utilisée par
    `scalp_v2_chart_data` ET par le flux SSE
    `/api/v1/<symbol>/scalp-indicators-stream` — un seul assemblage, jamais
    deux copies qui pourraient diverger. `day_ticks` passé par l'appelant
    (pas recalculé ici) : les deux appelants en ont de toute façon besoin
    pour autre chose (bougies volume, boucle SSE), pas la peine de lire
    `store.load_ticks` deux fois pour le même instant."""
    def ladder(keys, walls):
        return [{"name": rung_title(r), "price": r.price, "color": rung_color(r),
                 "kind": r.kind, "gex": r.gex}
                for r in scalp.build_ladder(symbol, spot, ctx["zg"], ctx["hvl"], keys, walls)]
    levels = ladder(ctx["keys"], ctx["walls"])
    levels_0dte = ladder(ctx.get("keys_0dte") or {}, ctx.get("walls_0dte") or [])
    confluence = scalp_confluence_zones(symbol)
    try:
        confluence_levels = scalp_confluence_levels(symbol)
    except Exception:  # noqa: BLE001
        confluence_levels = None
    try:
        gex_profile = scalp_gex_profile(symbol, spot)
    except Exception:  # noqa: BLE001 — un profil raté ne doit jamais casser le graphique
        log.exception("Profil gamma /scalp v2 indisponible (%s)", symbol)
        gex_profile = []
    order_flow = scalp_order_flow_zones(symbol, day_ticks)
    try:
        orderflow_profile = scalp_orderflow_profile(symbol, day_ticks)
    except Exception:  # noqa: BLE001 — un profil raté ne doit jamais casser le graphique
        log.exception("Profil order-flow par jambe /scalp v2 indisponible (%s)", symbol)
        orderflow_profile = {"legs": [], "untested": []}
    return {"levels": levels, "levels_0dte": levels_0dte, "confluence": confluence,
            "confluence_levels": confluence_levels,
            "order_flow": order_flow, "gex_profile": gex_profile,
            "orderflow_profile": orderflow_profile}


def scalp_v2_chart_data(symbol: str, ctx: dict, spot: float,
                        tf: str = CHART_TF_DEFAULT, lookback_min: int | None = None,
                        swing_pts: float | None = None) -> dict:
    """Bougies (volume OU temps, cf. `tf`) + pivots swing (base volume
    seulement) + niveaux (GEX/HVL/Flip/murs) pour le graphique TradingView
    Lightweight Charts de `/scalp` v2 — remplace `scalp_price_fig` (Plotly,
    bougies 1 min) SEULEMENT sur la nouvelle page, `/scalpv1` continue
    d'utiliser cette dernière inchangée.

    `ctx`/`spot` : mêmes objets que `scalp_price_fig` (pas de second calcul
    de ladder) — `levels`/`confluence`/`order_flow` renvoyés même sans
    bougies (le graphique peut afficher les niveaux avant d'avoir des
    données), et restent calculés sur les ticks bruts quelle que soit `tf`
    (structure de séance, pas le choix d'affichage)."""
    from .tickcapture import _session_day
    day = _session_day(time.time())
    day_ticks = _scalp_day_ticks(symbol)
    snap = _scalp_indicator_snapshot(symbol, ctx, spot, day_ticks)
    levels, confluence = snap["levels"], snap["confluence"]
    levels_0dte = snap.get("levels_0dte") or []
    confluence_levels = snap.get("confluence_levels")
    order_flow, gex_profile = snap["order_flow"], snap["gex_profile"]
    orderflow_profile = snap["orderflow_profile"]
    empty = {"candles": [], "markers": [], "absorptions": [], "levels": levels,
            "levels_0dte": levels_0dte, "confluence": confluence,
            "confluence_levels": confluence_levels,
            "order_flow": order_flow, "gex_profile": gex_profile,
            "orderflow_profile": orderflow_profile, "symbol": symbol}

    kind, size = tf[0], int(tf[1:])
    # Swing H/L du graphique : sur les MÈCHES (plus hauts / plus bas, cf.
    # bars.zigzag) ; seuil réglable dans les réglages /scalp, défaut = celui
    # du bandeau (move_threshold × 0,6 : 15 pts NQ, 3,6 pts ES)
    swing_pts = float(swing_pts) if swing_pts and swing_pts > 0 \
        else scalp.move_threshold(symbol) * 0.6

    if kind == "t":
        # Indépendant de day_ticks à dessein : les bougies 1 min déjà
        # captées (store.load_prices) sont une source À PART, avec son
        # propre repli (store.price_days, même pattern que scalp_price_fig)
        # — ne doit JAMAIS dépendre de la présence de ticks bruts du jour.
        # Bug vérifié le 2026-10-03 : la version précédente retournait vide
        # dès que day_ticks était vide, même avec des bougies disponibles.
        # `_load_prices_cached` (pas `store.load_prices` brut) : à la cadence
        # de tape-tick (500 ms), lire le disque sans cache collisionne avec
        # l'écriture atomique du process capture (cf. commentaire sur
        # `_load_prices_cached`).
        #
        # ⚠️ `store.append_prices`/`load_prices` range les bougies par DATE
        # CALENDAIRE ET simple (`f"{ts:%Y-%m-%d}"`, cf. gex/store.py) — PAS la
        # convention séance CME (+6h) de `day` (`_session_day`, utilisée plus
        # bas pour les ticks). Entre 18h et minuit ET, `day` pointe déjà sur
        # la date calendaire de DEMAIN, alors que les bougies du jour sont
        # encore sous la date d'AUJOURD'HUI — comparer `used_day == day`
        # échouait donc TOUJOURS sur cette plage horaire, désactivant la
        # bougie live en permanence (bug introduit le 2026-10-05, repéré en
        # direct quelques minutes après : "ça attend la clôture de bougie").
        # `today_cal` (date calendaire ET directe, même convention que
        # `scalp_price_fig`/le stockage) est la bonne référence ici.
        bars, used_day = futures_session_bars(symbol, spot)
        if bars.empty:
            return empty
        if size > 1:
            bars = _resample_price_bars(bars, size)
        # Plus de troncature par défaut depuis le 2026-10-05 (demande
        # explicite, "figé à l'open de la journée") — `bars` contient déjà
        # TOUTE la séance chargée par `_load_prices_cached` (+ la bougie
        # live), donc ne rien couper revient à démarrer la vue à l'ouverture
        # plutôt qu'une fenêtre glissante. `lookback_min` explicite (passé
        # par un futur appelant qui en aurait besoin) continue de tronquer
        # normalement — seul le défaut (None) change de comportement.
        if lookback_min:
            bars = bars.tail(max(lookback_min // size, 1))
        if bars.empty:
            return empty
        epoch = _epoch_seconds(pd.Series(to_local(bars["timestamp"])).dt.tz_localize(LOCAL_TZ))
        candles = [{"time": int(e), "open": float(r.open), "high": float(r.high),
                    "low": float(r.low), "close": float(r.close)}
                  for e, r in zip(epoch, bars.itertuples())]
        # Swing H/L étendu aux bougies-temps (2026-10-05) — même moteur
        # (gex/bars.py::zigzag), même seuil (move_threshold*0.6) que les
        # barres-volume. Brièvement reverté la même nuit après deux pannes
        # serveur, puis restauré : la cause réelle identifiée est
        # _refresh_scalp_indicators tournant sans marge sur un budget de 8s
        # trop serré sous charge (cf. start_scalp_indicator_scheduler,
        # intervalle relevé à 20s) — testé isolément sur t1/t5/t10/t15/t60/
        # t240, aucun blocage, rien ici n'explique les pannes.
        markers = []
        if len(bars) >= 5:
            zz_bars = bars.reset_index(drop=True).copy()
            zz_bars["ts_close"] = epoch.to_numpy()
            swings = zigzag(zz_bars, min_move=swing_pts, wicks=True)
            confirmed = swings[~swings["kind"].str.endswith("?")]
            markers = [{"time": int(r.ts), "price": r.price, "kind": r.kind}
                      for r in confirmed.itertuples()]
        return {"candles": candles, "markers": markers,
                "absorptions": _absorption_marks(symbol, [c["time"] for c in candles]),
                "levels": levels, "levels_0dte": levels_0dte,
                "confluence": confluence, "confluence_levels": confluence_levels,
                "order_flow": order_flow,
                "gex_profile": gex_profile, "orderflow_profile": orderflow_profile,
                "symbol": symbol}

    # kind == "v" : barres-volume, base du swing (gex/bars.py, validé le 2026-10-03)
    if day_ticks.empty:
        return empty
    ticks = day_ticks.sort_values("ts", kind="stable")
    # En repli sur un jour passé, "maintenant" n'a aucun sens pour la
    # fenêtre glissante — on prend les dernières `lookback_min` minutes DE
    # CETTE séance plutôt que de tout filtrer à vide.
    last_ts = float(ticks["ts"].iloc[-1])
    anchor = last_ts if last_ts < time.time() - 3600 else time.time()
    # Plus de troncature par défaut depuis le 2026-10-05 (demande explicite,
    # "figé à l'open de la journée", même principe que la branche
    # bougies-temps ci-dessus) — `day_ticks` est déjà borné à la séance en
    # cours (cf. `_scalp_day_ticks`), ne rien couper ici revient à démarrer
    # la vue à l'ouverture. `lookback_min` explicite continue de tronquer.
    if lookback_min:
        cutoff = anchor - lookback_min * 60
        ticks = ticks[ticks["ts"] >= cutoff]
    if ticks.empty:
        return empty
    bars_df = volume_bars(ticks, bar_volume=float(size))
    if bars_df.empty:
        return empty
    candles = [{"time": int(r.ts_open), "open": r.open, "high": r.high,
                "low": r.low, "close": r.close} for r in bars_df.itertuples()]
    markers = []
    if len(bars_df) >= 5:
        # horodatés à l'OUVERTURE de la barre, comme les bougies affichées
        # (sinon le marqueur ne tombe sur aucune bougie)
        swings = zigzag(bars_df, min_move=swing_pts, ts_col="ts_open", wicks=True)
        confirmed = swings[~swings["kind"].str.endswith("?")]
        markers = [{"time": int(r.ts), "price": r.price, "kind": r.kind}
                   for r in confirmed.itertuples()]
    return {"candles": candles, "markers": markers,
            "absorptions": _absorption_marks(symbol, [c["time"] for c in candles]),
            "levels": levels, "levels_0dte": levels_0dte, "confluence": confluence,
            "confluence_levels": confluence_levels,
            "order_flow": order_flow, "gex_profile": gex_profile,
            "orderflow_profile": orderflow_profile, "symbol": symbol}


def flow_fig(symbol: str, lang: str, day: str | None = None) -> go.Figure:
    day = day or datetime.now(ET).strftime("%Y-%m-%d")
    flows, src = flow_source(symbol, day, ("net_delta",))
    signe = src == "dxfeed"
    title = guided(t(lang, "flow_title_signed" if signe else "flow_title"), "flow")
    col = "net_delta" if signe else "flow_total"
    if flows.empty or col not in flows.columns:
        return empty_fig(t(lang, "no_flow_day", day=day), title)
    ts = to_local(flows["timestamp"])
    vals = flows[col].fillna(0.0).to_numpy() / 1e6
    cum = np.cumsum(vals)
    fig = go.Figure()
    fig.add_bar(x=ts, y=vals, name=t(lang, "legend_flow"),
                marker=dict(color=np.where(vals >= 0, C["pos"], C["neg"]), line=dict(width=0)),
                hovertemplate=f"%{{x|%H:%M}}<br>{t(lang, 'hover_flow')}: %{{y:.1f}} $M<extra></extra>")
    fig.add_scatter(x=ts, y=cum, mode="lines", name=t(lang, "legend_cum"), yaxis="y2",
                    line=dict(color=C["ink2"], width=2),
                    hovertemplate=f"%{{x|%H:%M}}<br>{t(lang, 'hover_cum')}: %{{y:.1f}} $M<extra></extra>")
    lay = base_layout(title, height=300)
    # deux panneaux empilés partageant l'axe temps (pas de double axe trompeur)
    lay["yaxis"] = dict(domain=[0.55, 1.0], gridcolor=C["grid"], zerolinecolor=C["axis"],
                        title=dict(text=t(lang, "axis_m_per_min"), font=dict(color=C["muted"])),
                        tickfont=dict(color=C["muted"]))
    lay["yaxis2"] = dict(domain=[0.0, 0.45], gridcolor=C["grid"], zerolinecolor=C["axis"],
                         title=dict(text=t(lang, "axis_cum_m"), font=dict(color=C["muted"])),
                         tickfont=dict(color=C["muted"]))
    lay["height"] = 380
    fig.update_layout(**lay)
    return fig


def history_fig(symbol: str, lang: str) -> go.Figure:
    title = guided(t(lang, "hist_title"), "history")
    hist = store.load_history(symbol)
    if hist.empty or len(hist) < 2:
        return empty_fig(t(lang, "not_enough_history"), title)
    ts = to_local(hist["timestamp"])
    fig = go.Figure()
    fig.add_scatter(x=ts, y=hist["net_gex"] / 1e9, mode="lines", name="GEX",
                    line=dict(color=C["cat"][0], width=2),
                    hovertemplate="%{x|%d/%m %H:%M}<br>GEX: %{y:.1f} $Bn<extra></extra>")
    lay = base_layout(title, height=300)
    lay["margin"]["t"] = 62
    fig.update_layout(**lay)
    fig.update_xaxes(**time_range_selector(), range=default_window(ts))
    return fig


def spot_zg_fig(symbol: str, lang: str) -> go.Figure:
    title = guided(t(lang, "spotzg_title"), "spot_zg")
    hist = store.load_history(symbol)
    if hist.empty or len(hist) < 2:
        return empty_fig(t(lang, "not_enough_history"), title)
    ts = to_local(hist["timestamp"])
    fig = go.Figure()
    fig.add_scatter(x=ts, y=hist["spot"], mode="lines", name=t(lang, "legend_spot"),
                    line=dict(color=C["cat"][0], width=2),
                    hovertemplate="%{x|%d/%m %H:%M}<br>Spot: %{y:.0f}<extra></extra>")
    fig.add_scatter(x=ts, y=hist["zero_gamma"], mode="lines", name=t(lang, "legend_zg"),
                    line=dict(color=C["zg"], width=2, dash="dash"),
                    hovertemplate="%{x|%d/%m %H:%M}<br>Gamma Flip: %{y:.0f}<extra></extra>")
    lay = base_layout(title, height=300)
    lay = with_legend(lay)
    fig.update_layout(**lay)
    fig.update_xaxes(**time_range_selector(), range=default_window(ts))
    return fig


def smile_fig(df: pd.DataFrame, spot: float, lang: str) -> go.Figure:
    title = guided(t(lang, "smile_title"), "smile")
    d = df[(df["iv"] > 0.01) & (df["open_interest"] > 0)
           & df["strike"].between(spot * 0.85, spot * 1.15)]
    # IV OTM : puts sous le spot, calls au-dessus (le smile standard)
    otm = d[((d["type"] == "P") & (d["strike"] <= spot)) | ((d["type"] == "C") & (d["strike"] > spot))]
    expiries = sorted(otm["expiry"].unique())[:4]
    if not expiries:
        return empty_fig(t(lang, "no_iv"), title)
    fig = go.Figure()
    for i, exp in enumerate(expiries):
        e = otm[otm["expiry"] == exp].sort_values("strike")
        smoothed = e.groupby("strike")["iv"].mean()
        fig.add_scatter(x=smoothed.index, y=smoothed * 100, mode="lines",
                        name=str(exp), line=dict(color=C["cat"][i % 4], width=2),
                        hovertemplate=f"{exp}<br>{t(lang, 'hover_strike')} %{{x}}<br>IV: %{{y:.1f}}%<extra></extra>")
    lay = base_layout(title, height=300)
    lay = with_legend(lay)
    fig.update_layout(**lay)
    fig.add_vline(x=spot, line_color=C["spot"], line_dash="dot", line_width=1)
    fig.update_yaxes(title_text=t(lang, "axis_iv"), title_font=dict(color=C["muted"]))
    return fig


def profile_fig(df: pd.DataFrame, spot: float, zg: float | None, lang: str,
                window: float, xf=None) -> go.Figure:
    """Courbe de GEX net en fonction d'un spot hypothétique."""
    xf = xf or (lambda v: v)
    title = guided(t(lang, "profile_title"), "profile")
    res = metrics.gamma_profile(df, spot, range_pct=window, steps=201)
    if res is None:
        return empty_fig(t(lang, "no_data_window"), title)
    grid, prof = res
    x = xf(grid)
    y = prof / 1e9
    fig = go.Figure()
    # deux traces pour colorer par polarité sans trompe-l'œil sur l'axe
    fig.add_scatter(x=x, y=np.where(y >= 0, y, np.nan), mode="lines",
                    line=dict(color=C["pos"], width=2), name="GEX +",
                    hovertemplate="%{x:.0f}<br>%{y:.1f} $Bn<extra></extra>")
    fig.add_scatter(x=x, y=np.where(y < 0, y, np.nan), mode="lines",
                    line=dict(color=C["neg"], width=2), name="GEX −",
                    hovertemplate="%{x:.0f}<br>%{y:.1f} $Bn<extra></extra>")
    fig.update_layout(**base_layout(title, height=420))
    fig.update_xaxes(title_text=t(lang, "profile_axis"), title_font=dict(color=C["muted"]))
    fig.update_yaxes(title_text="$Bn / 1%", title_font=dict(color=C["muted"]))
    fig.add_hline(y=0, line_color=C["axis"], line_width=1)
    # Lignes verticales : étiquettes tournées pour courir LE LONG de la ligne.
    # À l'horizontale, elles débordent latéralement et se chevauchent dès que
    # le spot et le flip sont proches — ce qui est le cas le plus fréquent.
    fig.add_vline(x=xf(spot), line_color=C["spot"], line_dash="dot", line_width=1,
                  annotation_text=f"Spot {xf(spot):.0f}",
                  annotation_font=dict(color=C["ink"], size=10),
                  annotation_position="top left", annotation_textangle=-90,
                  annotation_xshift=-2)
    if zg is not None:
        fig.add_vline(x=xf(zg), line_color=C["zg"], line_dash="dash", line_width=1,
                      annotation_text=f"Gamma Flip {xf(zg):.0f}",
                      annotation_font=dict(color=C["zg"], size=10),
                      annotation_position="top right", annotation_textangle=-90,
                      annotation_xshift=2)
        # fourchette du flip si le smile suit le spot (sticky moneyness)
        zg_m = metrics.zero_gamma_info(df, spot, sticky="moneyness")["level"]
        if zg_m is not None and abs(zg_m - zg) > 1e-9:
            lo, hi = sorted((xf(zg), xf(zg_m)))
            fig.add_vrect(x0=lo, x1=hi, fillcolor=C["zg"], opacity=0.12, line_width=0,
                          annotation_text=t(lang, "zg_band", v=f"{xf(zg_m):.0f}"),
                          annotation_font=dict(color=C["zg"], size=9),
                          annotation_position="bottom left")
    return fig


def profile_by_expiry_fig(df: pd.DataFrame, spot: float, lang: str,
                          window: float, xf=None) -> go.Figure:
    """Profil décomposé par bucket d'échéance : ce que pèse le 0DTE seul."""
    title = guided(t(lang, "profile_by_exp"), "profile")
    xf = xf or (lambda v: v)
    today = datetime.now(ET).date()
    fig = go.Figure()
    drawn = 0
    # décomposition en paliers : la vue pondérée n'en est pas un
    for i, bucket in enumerate(b for b in EXPIRY_BUCKETS if b != "Pondéré"):
        sub = metrics.select_bucket(df, bucket, today)
        res = metrics.gamma_profile(sub, spot, range_pct=window, steps=201)
        if res is None:
            continue
        grid, prof = res
        fig.add_scatter(x=xf(grid), y=prof / 1e9, mode="lines",
                        name=t(lang, BUCKET_KEYS[bucket]),
                        line=dict(color=C["cat"][i % 4], width=2),
                        hovertemplate="%{x:.0f}<br>%{y:.1f} $Bn<extra></extra>")
        drawn += 1
    if drawn == 0:
        return empty_fig(t(lang, "no_data_window"), title)
    lay = base_layout(title, height=340)
    lay = with_legend(lay)
    fig.update_layout(**lay)
    fig.add_hline(y=0, line_color=C["axis"], line_width=1)
    fig.add_vline(x=xf(spot), line_color=C["spot"], line_dash="dot", line_width=1)
    fig.update_xaxes(title_text=t(lang, "profile_axis"), title_font=dict(color=C["muted"]))
    return fig


def second_order_fig(df: pd.DataFrame, spot: float, col: str, title: str,
                     window: float, xf=None) -> go.Figure:
    """Exposition vanna (vex) ou charm (cex) par strike."""
    xf = xf or (lambda v: v)
    lo, hi = spot * (1 - window), spot * (1 + window)
    d = df[df["strike"].between(lo, hi)]
    if d.empty:
        return empty_fig("—", title)
    agg = d.groupby("strike")[col].sum() / 1e6
    strikes = xf(agg.index.to_numpy())
    vals = agg.to_numpy()
    fig = go.Figure(go.Bar(
        y=strikes, x=vals, orientation="h",
        width=_bar_width(agg.index.to_numpy()),
        marker=dict(color=np.where(vals >= 0, C["pos"], C["neg"]), line=dict(width=0)),
        hovertemplate="%{y}<br>%{x:.1f} $M<extra></extra>",
    ))
    fig.update_layout(**base_layout(title, height=460))
    fig.add_hline(y=xf(spot), line_color=C["spot"], line_dash="dot", line_width=1,
                  annotation_text=f"Spot {xf(spot):.0f}", annotation_font_color=C["ink"],
                  annotation_position="top right")
    fig.update_xaxes(title_text="$M", title_font=dict(color=C["muted"]))
    return fig


def oi_change_fig(chg: pd.DataFrame, spot: float, lang: str, prev_day: str,
                  window: float, xf=None) -> go.Figure:
    """Variation d'OI par strike, calls et puts distingués (identité, pas polarité)."""
    title = guided(t(lang, "pos_title", day=prev_day), "pos")
    xf = xf or (lambda v: v)
    if chg.empty:
        return empty_fig(t(lang, "pos_no_prev"), title)
    lo, hi = spot * (1 - window), spot * (1 + window)
    d = chg[chg["strike"].between(lo, hi)]
    if d.empty:
        return empty_fig(t(lang, "no_data_window"), title)
    if (d["d_call"].abs().sum() + d["d_put"].abs().sum()) == 0:
        # même séance des deux côtés : l'OI n'est publié qu'une fois par jour
        return empty_fig(t(lang, "pos_no_change"), title)
    strikes = xf(d["strike"].to_numpy())
    w = _bar_width(d["strike"].to_numpy()) / 2
    fig = go.Figure()
    fig.add_bar(y=strikes, x=d["d_call"] / 1000, orientation="h", width=w,
                name=t(lang, "legend_calls"),
                marker=dict(color=C["cat"][0], line=dict(width=0)),
                hovertemplate="%{y}<br>Calls %{x:+.1f}k<extra></extra>")
    fig.add_bar(y=strikes, x=d["d_put"] / 1000, orientation="h", width=w,
                name=t(lang, "legend_puts"),
                marker=dict(color=C["cat"][1], line=dict(width=0)),
                hovertemplate="%{y}<br>Puts %{x:+.1f}k<extra></extra>")
    lay = base_layout(title, height=520)
    lay = with_legend(lay)
    lay["barmode"] = "group"
    fig.update_layout(**lay)
    fig.add_hline(y=xf(spot), line_color=C["spot"], line_dash="dot", line_width=1,
                  annotation_text=f"Spot {xf(spot):.0f}", annotation_font_color=C["ink"],
                  annotation_position="top right")
    fig.update_xaxes(title_text="Δ OI (milliers de contrats)", title_font=dict(color=C["muted"]))
    return fig


def _closed_basis(u) -> tuple[float, datetime] | None:
    """(écart, heure) à appliquer à l'indice `u` marché cash fermé, ou None."""
    if u is None or not u.future:
        return None
    return contracts.index_basis(u.key, contracts.short_symbol(QUOTES.stream_of(u.future)))


def _transform_for(symbol: str, scale_key: str | None):
    """Fonction de transposition des prix vers l'échelle demandée.

    Lit les spots et basis de TOUS les sous-jacents collectés : transposer
    SPX vers NQ suppose de connaître le spot NDX et son basis.
    """
    spots, bases = {}, {}
    for key in UNDERLYINGS:
        st = STATE.get(key)
        with STATE.lock:
            summ = st.summary
        if summ is not None:
            spots[key] = summ.spot
            bases[key] = summ.basis

    # Basis mesuré sur les deux prix réels — mais SEULEMENT quand l'indice et
    # son future cotent ensemble.
    #
    # Hors séance l'indice est figé à sa clôture pendant que le future continue
    # : leur écart n'est alors plus un basis, il absorbe tout le mouvement
    # overnight du future. L'appliquer ferait dériver TOUS les niveaux
    # transposés avec lui — un gap de 330 points sur NQ décalerait les murs
    # d'autant, alors qu'ils décrivent des positions arrêtées la veille.
    #
    # Marché fermé, on garde donc le dernier basis mesuré en séance
    # (cf. contracts.index_basis), à défaut celui de parité call-put du dernier
    # pull : un vrai coût de portage, stable.
    #
    # Les sous-jacents SANS future (QQQ, SPY) prennent eux aussi leur prix temps
    # réel en séance : le spot de leur chaîne CBOE est différé, et le marier au
    # future du moment décalait tous leurs niveaux transposés du mouvement fait
    # pendant ce retard (82 points sur NQ le 16/11/2026).
    if market_is_open():
        for u in UNDERLYINGS.values():
            idx = QUOTES.price(u.key)
            if not u.future:
                if idx:
                    spots[u.key] = idx
                continue
            fut = QUOTES.price(u.future)
            if idx and fut:
                spots[u.key] = idx
                bases[u.key] = fut - idx

    else:
        # SPX / NDX : dernier écart mesuré en séance, ramené au contrat affiché
        for u in UNDERLYINGS.values():
            hit = _closed_basis(u)
            if hit is not None:
                bases[u.key] = hit[0]
        # Hors séance cash, un ETF (QQQ, SPY) cote quand même (23/5 depuis le
        # 06/12/2026) alors que l'indice reste figé : le ratio « NDX figé +
        # basis » / « QQQ du moment » portait tout le mouvement de nuit du QQQ
        # (75 pts sur NQ le 08/12). Les deux prix live, pris au même instant.
        live = etf_live_ratio(symbol, scale_key)
        if live is not None:
            return (lambda x: x * live), live, "ratio"

    target = scales.scale_by_key(scale_key) if scale_key else None
    return scales.transform(symbol, target, spots, bases)


ETF_QUOTE_FRESH_S = 120.0


def _fresh_price(key: str) -> float | None:
    """Prix dxFeed de `key` s'il a été mis à jour il y a moins de ETF_QUOTE_FRESH_S."""
    with QUOTES.lock:
        t = QUOTES.ticks.get(key)
        if t is None or not t.ts or time.time() - t.ts > ETF_QUOTE_FRESH_S:
            return None
        return t.price


def etf_live_ratio(symbol: str, scale_key: str | None) -> float | None:
    """Ratio future / ETF sur deux cotations temps réel simultanées, quand
    l'ETF cote hors séance cash (séance 23/5 en semaine) ; None sinon, et
    toujours None pour un indice (sa base figée hors séance est voulue)."""
    u = UNDERLYINGS.get(symbol)
    if u is None or u.future or not store.is_equity(symbol) or not scale_key:
        return None
    target = scales.scale_by_key(scale_key)
    if target is None or not target.is_future:
        return None
    if datetime.strptime(store.equity_session_day(datetime.now(ET)), "%Y-%m-%d").weekday() >= 5:
        return None
    etf, fut = _fresh_price(symbol), _fresh_price(target.key)
    if not etf or not fut:
        return None
    return fut / etf


def _scale_note(lang: str, symbol: str, scale_key: str | None,
                ratio: float, mode: str) -> str | None:
    """Mention affichée au-dessus des niveaux quand ils sont transposés.

    La transposition croisée (SP <-> ND) est signalée séparément : son ratio
    dérive dans le temps, les niveaux ne sont qu'un repère instantané.
    """
    if mode == "native":
        return None
    target = scales.scale_by_key(scale_key)
    if target is None:
        return None
    if mode == "basis":
        return t(lang, "scale_basis", scale=target.label)
    key = "scale_cross" if target.cross_family(symbol) else "scale_ratio"
    return t(lang, key, scale=target.label, ratio=f"{ratio:.4f}")


def callbacks_fingerprint(app) -> str:
    """Empreinte des signatures de callbacks (sorties, entrées, états) :
    change dès qu'un callback est ajouté, retiré ou change d'entrées."""
    import hashlib
    sig = sorted(
        (out, [(i["id"], i["property"]) for i in cb.get("inputs", [])],
         [(i["id"], i["property"]) for i in cb.get("state", [])])
        for out, cb in app.callback_map.items())
    return hashlib.sha1(json.dumps(sig, default=str).encode()).hexdigest()[:12]


def card(label: str, value: str, sub: str = "", accent: str | None = None) -> html.Div:
    """Tuile d'indicateur : liseré coloré à gauche quand la valeur porte un signe."""
    return html.Div(
        [
            html.Div(label, className="stat-label"),
            html.Div(value, className="stat-value",
                     style={"color": accent} if accent else None),
            html.Div(sub, className="stat-sub"),
        ],
        className="stat",
        style={"--accent-bar": accent} if accent else None,
    )


def ref_spot(symbol: str, fallback: float) -> float:
    """Spot auquel évaluer les murs de gamma : la clôture de la veille.

    L'open interest lu le matin décrit les positions arrêtées à cette clôture.
    L'évaluer au spot courant ferait glisser les murs avec le prix — ils
    désigneraient alors l'endroit où est le marché, pas une zone de couverture.
    """
    close = store.previous_close_spot(symbol)
    if not close:
        return fallback
    # le roll peut être connu avant que la chaîne affichée ne soit convertie
    return contracts.in_contract(symbol, close, _chain_contract(symbol))


# Future qui donne le prix de nuit d'un sous-jacent (côté des murs hors séance).
NIGHT_FUTURE = {"NQ": "NQ", "QQQ": "NQ", "NDX": "NQ", "ES": "ES", "SPX": "ES", "SPY": "ES"}


def night_spot(symbol: str) -> float | None:
    """Prix de `symbol` hors séance cash, dans SES unités : le future en direct
    (NQ, ES) ; pour un ETF, sa cotation 23/5 si elle est fraîche ; sinon le
    future ramené dans les unités du sous-jacent par la conversion du graphique
    (basis figé pour l'indice, ratio pour l'ETF). None si rien d'exploitable."""
    fut = NIGHT_FUTURE.get(symbol)
    if fut is None:
        return None
    if store.is_equity(symbol):
        px = _fresh_price(symbol)
        if px:
            return px
    # dernier prix connu du future, même ancien : le week-end ou pendant la
    # pause CME, celui de vendredi / 17:00 vaut mieux que la clôture cash
    f = QUOTES.price(fut)
    if not f:
        return None
    if symbol == fut:
        return contracts.in_contract(symbol, f, _chain_contract(symbol))
    xf, ratio, mode = _transform_for(symbol, fut)
    if mode == "basis":
        return f - xf(0.0)
    if mode == "ratio" and ratio:
        return f / ratio
    return None


def side_spot(symbol: str, spot: float) -> float:
    """Spot qui décide du CÔTÉ des murs (résistance au-dessus, support en dessous).

    En séance cash : le spot courant. Hors séance : le prix de nuit
    (`night_spot`, demande du 09/12/2026 : Squirrel X affiche les niveaux 23/24,
    un Put Support resté au-dessus d'un NQ descendu la nuit n'avait plus de
    sens). À défaut, le dernier spot relevé en séance (clôture du jour). La
    MAGNITUDE des murs reste à la clôture (`ref_spot`)."""
    if market_is_open():
        return spot
    return night_spot(symbol) or store.last_session_spot(symbol) or ref_spot(symbol, spot)


def live_spot(symbol: str, fallback: float) -> tuple[float, bool]:
    """Spot temps réel si le flux le fournit, sinon celui de la chaîne CBOE.

    Renvoie (prix, vient_du_temps_réel) pour que l'affichage puisse le dire.
    """
    px = QUOTES.price(symbol)
    return (px, True) if px else (fallback, False)


def pc_gauge(symbol: str, lang: str) -> html.Div:
    """Jauge visuelle calls vs puts, sur l'open interest — même donnée que la
    tuile "P/C Open Interest", juste plus lisible d'un coup d'œil qu'un
    ratio brut. part_calls = 1/(1+pc_oi) : dérivable directement du ratio
    déjà stocké (pc_oi = OI puts / OI calls), aucun nouveau calcul requis."""
    st = chain_state(symbol)
    with STATE.lock:
        s = st.summary
    if s is None or not s.pc_oi or s.pc_oi <= 0:
        return html.Div(style={"display": "none"})
    call_share = 1.0 / (1.0 + s.pc_oi)
    put_share = 1.0 - call_share
    return html.Div([
        html.Div([
            html.Span(t(lang, "pc_gauge_calls", pct=f"{call_share * 100:.0f}"),
                     style={"color": C["pos"]}),
            html.Span(t(lang, "pc_gauge_puts", pct=f"{put_share * 100:.0f}"),
                     style={"color": C["neg"]}),
        ], className="pc-gauge-labels"),
        html.Div([
            html.Div(style={"width": f"{call_share * 100:.2f}%"},
                     className="pc-gauge-fill pc-gauge-calls"),
            html.Div(style={"width": f"{put_share * 100:.2f}%"},
                     className="pc-gauge-fill pc-gauge-puts"),
        ], className="pc-gauge-track"),
    ], className="pc-gauge")


_REGIME_SEVERITY_COLOR = {"info": "hvl", "warning": "zg", "danger": "neg"}


def regime_banner(symbol: str, lang: str) -> html.Div:
    """Cadre de lecture croisée Gamma/Delta (cf. metrics.regime_read) :
    mécanique de couverture des dealers, jamais un point d'entrée."""
    st = chain_state(symbol)
    with STATE.lock:
        s = st.summary
    if s is None or s.zero_gamma is None:
        return html.Div(style={"display": "none"})
    # EXACTEMENT le même texte que le bot (digest.symbol_reading), pour que le
    # bandeau et les posts Discord disent la même chose. Traduit selon la langue.
    hist = store.load_history(symbol)
    netgex_hist = hist["net_gex"] if not hist.empty and "net_gex" in hist else None
    rd = digest.symbol_reading(s.net_gex, s.net_dex, netgex_hist, lang=lang)
    key = ("neg" if rd["gamma"] == "Fort Gamma Négatif"
           else "zg" if rd["gamma"] == "Gamma Négatif" else "ok")
    color = C[key]
    # « \n → … » (ligne de lecture du risque) rendue sur une seconde ligne.
    text_children = []
    for i, ligne in enumerate(rd["text"].split("\n")):
        if i:
            text_children.append(html.Br())
        text_children.append(ligne)
    return html.Div(
        [
            html.Div(t(lang, "regime_label"), className="regime-label",
                     style={"color": color}),
            html.Div(text_children, className="regime-text"),
            html.Div(t(lang, "regime_disclaimer"), className="regime-disclaimer"),
        ],
        className="regime-banner",
        style={"--accent-bar": color},
    )


NATIVE_STALE_S = 600


def chain_state(symbol: str):
    """État de chaîne à AFFICHER pour un sous-jacent.

    Quand un compte courtier est configuré, SPX et NDX ont une chaîne native
    dxFeed sans les 15 min de retard de CBOE (cf. gex/idxopt.py) : c'est elle
    qui porte les niveaux, les tuiles et les graphes de structure, réévaluée
    au spot temps réel entre deux salves (gex/livechain.py). La chaîne CBOE
    continue de tourner en parallèle à 60 s, en secours.

    Repli sur CBOE si le natif est absent ou dormant depuis plus de
    `NATIVE_STALE_S` : une donnée délayée mais vivante vaut mieux qu'une
    donnée fraîche figée il y a une heure.
    """
    if symbol in idxopt.NATIVE_INDEX and credentials_present():
        native = STATE.get(scheduler_native_key(symbol))
        with STATE.lock:
            s, ts = native.summary, native.last_feed_ts
        if s is not None and ts is not None:
            age = (datetime.now(ET).replace(tzinfo=None) - ts).total_seconds()
            # CBOE coupé (cf. config.Settings.cboe_enabled) : sa chaîne est figée
            # au 19/11/2026, jamais un repli. Le natif reste servi même ancien
            # (constaté le 03/12 : NDX servi aux niveaux liés avec la chaîne du 19/11).
            if 0 <= age < NATIVE_STALE_S or not SETTINGS.cboe_enabled:
                return livechain.view(scheduler_native_key(symbol), symbol, native,
                                      STATE.lock)
    st = STATE.get(symbol)
    # NQ/ES : la chaîne native (CME via dxFeed) est rangée sous le symbole
    # lui-même ; réévaluée au spot live comme les indices (cf. gex/livechain.py)
    return livechain.view(symbol, symbol, st, STATE.lock)


def _book_card(symbol: str, df, spot: float, lang: str) -> list:
    """Tuile du GEX sur book estimé (OI + flux signé du jour, cf. positioning),
    seulement quand des prints existent pour ce sous-jacent."""
    if df is None or df.empty:
        return []
    from . import positioning
    flow = positioning.daily_taker_flow(symbol, datetime.now(ET).date())
    if flow.empty:
        return []
    b = positioning.book_summary(df, flow, spot)
    v = b["net_gex_book"]
    return [card(t(lang, "card_gex_book"), f"{v / 1e9:+.1f} $Bn",
                 t(lang, "card_gex_book_sub", cov=f"{b['flow_coverage']:.0%}"),
                 accent=C["pos"] if v >= 0 else C["neg"])]


def build_cards(symbol: str, lang: str, xf=None, scale: str | None = None) -> list:
    st = chain_state(symbol)
    with STATE.lock:
        s = st.summary
        df = st.enriched
        err = STATE.last_error
    if s is None:
        delayed = PUBLIC_QUOTES.price(symbol) if symbol in ("NQ", "ES") else None
        if symbol in ("NQ", "ES") and not credentials_present():
            # sans compte, aucune collecte n'est en cours ni ne le sera jamais
            # — "collecte en cours" mentirait par optimisme. Si un spot
            # délayé existe, la tuile suivante l'affiche ; sinon la personne
            # a déjà vu pourquoi via l'overlay (native_notice).
            wait = t(lang, "native_no_chain_delayed" if delayed else "native_no_chain")
        else:
            wait = t(lang, "waiting_native" if symbol in ("NQ", "ES") else "waiting_short")
        cards = [card(t(lang, "card_status"), "…", err or wait)]
        if delayed:
            cards.append(card(t(lang, "card_spot_delayed"), f"{delayed:,.2f}",
                              t(lang, "card_spot_delayed_sub"), accent=C["muted"]))
        return cards
    xf = xf or (lambda v: v)

    # Le GEX net dépend surtout du spot : l'open interest ne bouge qu'une fois
    # par jour et l'IV lentement, tandis que le gamma de chaque contrat suit le
    # spot en continu. Un déplacement de 0,4 % change le GEX net de moitié —
    # avec un spot vieux de 15 min, la lecture du régime est fausse en séance.
    # On recalcule donc au spot temps réel quand il est disponible.
    spot, is_live = live_spot(symbol, s.spot)
    net_gex = s.net_gex
    if is_live and df is not None:
        recomputed = metrics.net_gex_at(df, spot)
        if recomputed is not None:
            net_gex = recomputed

    zg_txt = f"{xf(s.zero_gamma):.0f}" if s.zero_gamma else "n/a"
    zg_sub = ""
    if s.zero_gamma is None and df is not None and \
            metrics.zero_gamma_info(df, s.spot)["status"] == "no_flip":
        zg_sub = t(lang, "card_zg_none")
    if s.zero_gamma:
        d = spot - s.zero_gamma  # écart natif, non transposé
        zg_sub = t(lang, "card_zg_sub", sign="+" if d >= 0 else "",
                   pts=f"{d:.0f}", reg="+" if d >= 0 else "-")
    gex_color = C["pos"] if net_gex >= 0 else C["neg"]
    feed_local = s.timestamp.replace(tzinfo=ET).astimezone(LOCAL_TZ)
    fut_px = QUOTES.price(scale) if scale and scale not in UNDERLYINGS else None
    display_spot = fut_px if fut_px else xf(spot)
    spot_sub = (t(lang, "card_spot_live") if is_live else
                t(lang, "card_feed", local=f"{feed_local:%H:%M:%S}",
                  et=f"{s.timestamp:%H:%M}"))
    return [
        # En échelle future, on affiche le prix RÉEL du future plutôt que le
        # spot indice transposé : hors séance, l'indice est figé et aucune
        # conversion ne peut restituer le mouvement overnight du future.
        card(t(lang, "card_spot_rt") if is_live else t(lang, "card_spot"),
             f"{display_spot:,.0f}", spot_sub,
             accent=C["ok"] if is_live else None),
        card(t(lang, "card_net_gex"), f"{net_gex / 1e9:+.1f} $Bn",
             t(lang, "stabilizing") if net_gex >= 0 else t(lang, "destabilizing"),
             accent=gex_color),
        card(t(lang, "card_net_dex"), f"{s.net_dex / 1e9:+.1f} $Bn",
             t(lang, "dex_long") if s.net_dex >= 0 else t(lang, "dex_short"),
             accent=C["pos"] if s.net_dex >= 0 else C["neg"]),
        card(t(lang, "card_zero_gamma"), zg_txt, zg_sub, accent=C["zg"]),
        *_book_card(symbol, df, s.spot, lang),
        card(t(lang, "card_gex_0dte"), f"{s.net_gex_0dte / 1e9:+.1f} $Bn"),
        card(t(lang, "card_pc_oi"), f"{s.pc_oi:.2f}"),
        card(t(lang, "card_pc_vol"), f"{s.pc_volume:.2f}"),
        *_vxn_card(symbol, lang),
    ]


def _vxn_display() -> dict | None:
    """VXN à afficher (cf. gex/vxn.latest) ; None s'il n'y a rien, ou si la
    lecture échoue — une tuile manquante ne doit jamais casser la page."""
    try:
        from . import vxn
        v = vxn.latest()
    except Exception:  # noqa: BLE001
        log.exception("VXN : lecture impossible")
        return None
    return v if v.get("available") and "value" in v else None


def _vxn_date(asof: str) -> str:
    return f"{asof[8:10]}/{asof[5:7]}"


def _vxn_card(symbol: str, lang: str) -> list:
    """Tuile VXN, pour les sous-jacents de la famille Nasdaq seulement : c'est
    leur vol implicite (le VIX, lui, est celle du S&P 500)."""
    u = UNDERLYINGS.get(symbol)
    if u is None or u.family != "ND":
        return []
    vx = _vxn_display()
    if vx is None:
        return []
    if vx["source"] == "calc":
        sub = t(lang, "card_vxn_calc", hhmm=vx["asof"][11:16])
    else:
        sub = t(lang, "card_vxn_close", d=_vxn_date(vx["asof"]))
    return [card(t(lang, "card_vxn"), f"{vx['value']:.1f}", sub)]


# --- Export d'un graphique en image (pour le bot Discord, etc.) -----------
# Chaque graphique du dashboard doit pouvoir sortir en PNG à la demande, pas
# seulement la heatmap : un ami qui demande « la courbe du Delta de NQ » doit
# la recevoir comme n'importe quel autre. D'où ce dispatch unique par nom.
CHART_NAMES = ("gex", "dex", "heatmap", "flow", "gflow", "tape", "history",
               "spotzg", "smile", "profile", "profile_exp", "vanna", "charm", "oi")


def _figure_for(symbol: str, name: str, lang: str = "fr", bucket: str = "Tout",
                window: float | None = None, scale: str | None = None) -> go.Figure | None:
    """Reconstruit un graphique hors du contexte Dash. `bucket` (échéance :
    0DTE / Semaine / Mois / Tout), `window` (concentration, ex. 0.02) et `scale`
    (échelle d'affichage, ex. NQ pour transposer NDX en prix NQ) sont réglables
    — sinon défauts (Tout, 4 %, échelle native). Renvoie None si le nom est
    inconnu ou si les données manquent."""
    if name not in CHART_NAMES:
        return None
    if bucket not in BUCKET_KEYS:
        bucket = "Tout"
    win = window if window is not None else 0.04    # défaut concentration ±4 %
    today = datetime.now(ET).strftime("%Y-%m-%d")
    today_d = datetime.now(ET).date()
    # Échelle : native par défaut ; sinon transpose les prix vers `scale`
    # (ex. GEX du NDX affiché en prix NQ), comme le sélecteur du dashboard.
    xf, _, _ = _transform_for(symbol, (scale or symbol).upper())

    # Graphiques qui lisent le disque directement (jour + réglages par défaut).
    if name == "heatmap":
        return heatmap_fig(symbol, lang, today, win, xf, symbol, None)
    if name == "flow":
        return flow_fig(symbol, lang, today)
    if name == "gflow":
        return gamma_flow_fig(symbol, lang, today)
    if name == "tape":
        return tape_fig(symbol, lang, today)
    if name == "history":
        return history_fig(symbol, lang)
    if name == "spotzg":
        return spot_zg_fig(symbol, lang)

    # Graphiques qui ont besoin de la chaîne enrichie courante.
    st = chain_state(symbol)
    with STATE.lock:
        df, snap = st.enriched, st.snapshot
    if df is None or snap is None:
        return None
    spot = snap.spot
    zg = metrics.zero_gamma(df, spot)
    sel = metrics.select_bucket(df, bucket, today_d)
    b_lbl = t(lang, BUCKET_KEYS[bucket])
    # Mêmes murs que le dashboard : structural = clôture veille (magnitude),
    # live = spot courant en séance (côté), périmètre = bucket affiché.
    structural = ref_spot(symbol, spot)
    live = side_spot(symbol, spot)

    if name == "gex":
        res = metrics.compute_levels(df, structural, live, bucket=bucket, today=today_d)
        hvl = metrics.zero_gamma(df, spot, weight_col="volume")
        return exposure_fig(sel, spot, zg, "gex",
                            t(lang, "gex_title", bucket=b_lbl), lang,
                            levels=res["levels"], hvl=hvl, xf=xf, keys=res["keys"], window=win)
    if name == "dex":
        res = metrics.compute_levels(df, structural, live, bucket=bucket, today=today_d)
        hvl = metrics.zero_gamma(df, spot, weight_col="volume")
        return exposure_fig(sel, spot, zg, "dex",
                            t(lang, "dex_title", bucket=b_lbl), lang,
                            hvl=hvl, xf=xf, keys=res["keys"], level_set="regime", window=win)
    if name == "smile":
        return smile_fig(sel, spot, lang)
    if name == "profile":
        return profile_fig(df, spot, zg, lang, window or 0.08, xf)
    if name == "profile_exp":
        return profile_by_expiry_fig(df, spot, lang, window or 0.08, xf)
    if name in ("vanna", "charm"):
        sec = metrics.add_second_order(sel, spot)
        col = "vex" if name == "vanna" else "cex"
        title = t(lang, "vex_title" if name == "vanna" else "cex_title")
        return second_order_fig(sec, spot, col, title, win, xf)
    if name == "oi":
        prev = store.load_previous_snapshot(symbol, today)
        if prev is None:
            return None
        prev_day, prev_df = prev
        chg = metrics.oi_change(prev_df, df)
        return oi_change_fig(chg, spot, lang, prev_day, win, xf)
    return None


def chart_png(symbol: str, name: str, lang: str = "fr", bucket: str = "Tout",
              window: float | None = None, scale: str | None = None) -> bytes | None:
    """PNG d'un graphique, ou None si indisponible. `bucket`/`window`/`scale`
    réglables (échéance, concentration, échelle d'affichage). Fond opaque (le
    thème sombre a un fond transparent par défaut, illisible dans Discord)."""
    fig = _figure_for(symbol, name, lang, bucket, window, scale)
    if fig is None:
        return None
    fig.update_layout(paper_bgcolor=C["surface"], plot_bgcolor=C["surface"])
    # Round-trip via l'encodeur JSON de Plotly : kaleido sérialise avec orjson,
    # qui refuse les Timestamp pandas présents dans les bornes d'axe (heatmap,
    # history fixent un `range` en Timestamps). L'encodeur Plotly les convertit
    # proprement en chaînes ISO ; from_json reconstruit une figure sérialisable.
    import plotly.io as pio
    fig = pio.from_json(pio.to_json(fig))
    return fig.to_image(format="png", width=1100, height=620, scale=2)


def create_app() -> Dash:
    # assets/ vit dans le package (gex/assets) pour survivre à un pip install ;
    # Dash les sert dans tous les cas sous /assets.
    app = Dash(__name__, title="GEX Dashboard", update_title=None,
               assets_folder=str(Path(__file__).resolve().parent / "assets"))
    # Le ticker de prix (cf. plus bas) cible "sc-live-price", qui n'existe que
    # dans le sous-arbre RENVOYÉ par refresh_scalp — absent de app.layout au
    # démarrage. Sans ceci, Dash refuse l'enregistrement du callback.
    app.config.suppress_callback_exceptions = True
    enabled = targets()

    # Log d'accès TEMPORAIRE (2026-10-05, ~10h ET lundi) — diagnostic de la
    # saturation de connexions en pleine heure de marché (200 ESTABLISHED,
    # file d'attente waitress à 70+ tâches). Aucun log d'accès HTTP
    # n'existait avant ce soir, impossible de savoir QUOI tapait le serveur
    # en continu. Un seul INFO par requête (méthode, chemin, IP distante) —
    # à retirer une fois la cause identifiée, pas fait pour tourner en
    # continu (volume).
    @app.server.before_request
    def _log_access():
        from flask import request
        log.info("ACCESS %s %s depuis %s", request.method, request.path,
                 request.headers.get("X-Forwarded-For", request.remote_addr))

    def ctl(label_id, control):
        """Contrôle étiqueté : la légende dit ce que le segment pilote."""
        return html.Div([html.Span(id=label_id, className="ctl-label"), control],
                        className="ctl")

    app.layout = html.Div([
        # l'URL choisit la page : « / » = vue complète, « /scalp » = mode scalping
        # (NQ et ES seulement). Même application, mêmes callbacks : la page ne fait
        # que masquer / montrer des blocs (cf. classe body.scalp-page dans style.css).
        dcc.Location(id="url", refresh=False),
        # bandeau + superposition : NQ/ES sans identifiants dxFeed (cf.
        # native_notice_content) — vides par défaut, peuplés par le callback
        # native_notice sur changement de symbole.
        html.Div(id="native-banner", className="native-banner", style={"display": "none"}),
        # ------------------------------------------------------ barre haute
        html.Div([
            html.Div([
                html.Div([
                    html.Div("Γ", className="brand-mark"),
                    html.Span(id="app-title"),
                    html.Span(id="brand-sub", className="brand-sub"),
                ], className="brand"),
                html.Div([
                    dcc.RadioItems(
                        id="symbol", className="seg",
                        options=[{"label": u.label, "value": u.key} for u in enabled],
                        value=enabled[0].key, inline=True),
                    dcc.RadioItems(id="unit", className="seg", inline=True),
                    dcc.RadioItems(
                        id="lang", className="seg",
                        options=[{"label": l.upper(), "value": l} for l in LANGS],
                        value="fr", inline=True),
                    dcc.Link("⚡ Mode scalping", id="scalp-link", href="/scalp",
                             className="linkbtn scalp-link"),
                    dcc.Link("🔔 Mode MOC", id="moc-link", href="/moc",
                             className="linkbtn moc-link"),
                    dcc.Link("← Vue complète", id="full-link", href="/",
                             className="linkbtn full-link"),
                    # page statique servie depuis assets/ (nouvel onglet)
                    html.A(id="faq-link", className="linkbtn", href="/assets/faq.html",
                           target="_blank", children="FAQ"),
                    # état du flux temps réel : masqué tant qu'aucun identifiant
                    # n'est configuré (cas de l'installation par défaut)
                    html.Div([html.Span(className="rt-dot"),
                              html.Span(id="rt-label")],
                             id="rt-badge", className="rt-badge",
                             style={"display": "none"}),
                    # Personnalisation /scalp — repliée en menu déroulant
                    # (2026-10-04, demande explicite : le panneau ouvert en
                    # permanence en haut de page prenait trop de place).
                    # Visible seulement sur /scalp et /scalpv1 (même CSS que
                    # scalp-link : body.scalp-page), à côté de l'indicateur
                    # dxFeed. Le panneau .sc-controls lui-même n'a pas bougé
                    # de place dans l'arbre (toujours dans le contenu de
                    # /scalp) — seule sa CSS change, position fixed +
                    # display piloté par cette bascule plutôt que toujours
                    # ouvert.
                    html.Button("⚙", id="sc-controls-toggle", className="linkbtn sc-controls-gear",
                                title="Personnalisation de l'affichage"),
                    # Connexion courtier : lien direct vers la route OAuth
                    # (cf. gex/tt_web.py). Masqué une fois connecté — un bouton
                    # « Connecter » affiché en permanence ferait douter de
                    # l'état réel de la connexion.
                    html.A(id="tt-connect", className="linkbtn",
                           href="/oauth/start", children="Connecter tastytrade",
                           style={"display": "none"}),
                ], style={"display": "flex", "gap": "10px", "flexWrap": "wrap",
                          "alignItems": "center"}),
            ], className="topbar-row"),
            html.Div([
                ctl("lbl-bucket", dcc.RadioItems(id="bucket", className="seg",
                                                 value="Tout", inline=True)),
                ctl("lbl-window", dcc.RadioItems(
                    id="window", className="seg",
                    options=[{"label": "±2%", "value": 0.02},
                             {"label": "±4%", "value": 0.04},
                             {"label": "±10%", "value": 0.10}],
                    value=0.04, inline=True)),
                dcc.Checklist(id="majors", className="check", value=[], inline=True),
            ], className="toolbar"),
        ], className="topbar"),

        # ---------------------------------------------------------- contenu
        html.Div([
            html.Div(id="cards", className="cards"),
            html.Div(id="pc-gauge"),
            html.Div(id="regime-banner"),
            html.Div([
                html.Div(id="levels", className="chips"),
                # copie des niveaux au format de l'indicateur TradingView
                # (cf. tv_levels_string) — la chaîne suit l'échelle affichée
                dcc.Clipboard(id="tv-copy", className="tv-copy"),
            ], className="levels-row"),
            dcc.Tabs(id="tab", value="main", className="tabbar", children=[
                dcc.Tab(value=v, label="", id=f"tabh-{v}",
                        className="tab-item", selected_className="tab-item--selected")
                for v in TABS
            ]),

            html.Div(id="pane-main", children=[
                html.Div([
                    dcc.Graph(config=GRAPH_CONFIG, id="gex-strike"),
                    dcc.Graph(config=GRAPH_CONFIG, id="dex-strike"),
                ], className="row", style={"marginBottom": "12px"}),
                html.Div([
                    html.Span(id="flow-day-label", className="ctl-label"),
                    dcc.Dropdown(id="flow-day", clearable=False,
                                 style={"width": "160px"}),
                    html.Button(id="flow-today", n_clicks=0, className="btn"),
                ], className="daybar"),
                html.Div(id="flow", className="lw-chart", style={"marginBottom": "12px"}),
                html.Div([
                    html.Span(id="lbl-gflow-series", className="ctl-label"),
                    dcc.Checklist(id="gflow-series", className="check", inline=True,
                                 value=["calls", "puts", "net"]),
                ], className="daybar"),
                html.Div(id="gflow", className="lw-chart", style={"marginBottom": "12px"}),
                # Order flow SIGNÉ : placé juste après les deux proxys non
                # signés, pour que la différence saute aux yeux plutôt que de
                # se deviner. Le bandeau porte la provenance et la licence.
                html.Div([
                    html.Span(id="lbl-tape-series", className="ctl-label"),
                    dcc.Checklist(id="tape-series", className="check", inline=True,
                                 value=["net", "calls", "puts"]),
                ], className="daybar"),
                html.Div(id="tape", className="lw-chart"),
                html.Div(id="tape-note", className="hint",
                         style={"marginBottom": "12px"}),
                html.Div([
                    html.Div(id="gex-history", className="lw-chart"),
                    html.Div(id="spot-zg", className="lw-chart"),
                    dcc.Graph(config=GRAPH_CONFIG, id="smile"),
                ], className="row"),
            ]),

            mocpage.layout(),

            html.Div(id="pane-scalp", children=[
                # Disposition verticale (/scalp v2 seulement) : demande de Noé
                # (Discord, 01/10) — "pouvoir avoir les graphiques verticalement
                # plutôt que horizontalement". HORS de .sc-grid à dessein : un
                # enfant sans zone déclarée dans grid-template-areas se
                # positionne n'importe où/invisible, pas un simple bloc avant la
                # grille. Toujours dans le DOM, masqué par CSS hors
                # body.scalp-v2-page (même pattern que .scalp-link/.full-link) ;
                # état persisté en localStorage côté client, aucun état serveur.
                # Panneau "Personnalisation" — refondu le 2026-10-03 (soir) :
                # la première version (une ligne discrète sous la nav) était
                # restée invisible à l'usage réel. Carte à part entière,
                # avec un titre, pour qu'elle se remarque comme n'importe
                # quelle autre carte de la page.
                html.Div([
                    html.Div("⚙ Personnalisation de l'affichage", className="sc-controls-title"),
                    html.Div([
                        html.Button("↕ Disposition verticale", id="sc-layout-toggle",
                                   className="sc-layout-toggle", n_clicks=0),
                        # Ergonomie/concentration (/scalp v2 seulement) — piste
                        # d'origine : "masquage de graphiques/tape, mode mots-clés
                        # uniquement, pour des utilisateurs ayant des soucis de
                        # concentration". Chaque option toggle une classe body,
                        # cf. style.css ; persisté en localStorage (gex-scalp-ergo).
                        dcc.Checklist(
                            id="sc-ergo-options", className="sc-ergo-options",
                            # Tout visible par défaut (2026-10-08) : la mesure
                            # d'urgence du 06 masquait tout sauf le bandeau. Une
                            # préférence enregistrée reste respectée, sauf si c'est
                            # exactement ce défaut d'urgence (cf. callback de
                            # restauration plus bas).
                            value=[],
                            options=[
                                {"label": "Masquer niveaux", "value": "hide_ladder"},
                                {"label": "Masquer graphique prix", "value": "hide_price_chart"},
                                {"label": "Masquer couverture dealers", "value": "hide_hedge_chart"},
                                {"label": "Masquer tape", "value": "hide_tape"},
                                {"label": "Mode mots-clés", "value": "keywords_only"},
                            ],
                        ),
                    ], className="sc-controls-row"),
                    # Widgets déplaçables/redimensionnables (2026-10-04) —
                    # remplace les dropdowns "Ordre" 1-4 (CSS `order` pur) par
                    # un vrai glisser-déposer. Rendu possible SANS le risque de
                    # désync React/Dash qu'on redoutait en septembre (cf. git
                    # blame) : GridStack.js (gex/assets/gridstack-all.js,
                    # vendu comme Lightweight Charts) gère lui-même le
                    # sous-arbre DOM de la grille APRÈS son init — exactement
                    # le même principe que le chart LW, que Dash ne redessine
                    # jamais après coup. Dash garde la main sur le CONTENU de
                    # chaque widget (scalp-ladder, scalp-banner, etc. via
                    # leurs Output habituels), jamais sur sa position/taille.
                    html.Span("Glisser l'en-tête d'un bloc pour le déplacer, "
                             "le coin pour le redimensionner.",
                             className="sc-order-hint"),
                ], className="sc-controls"),
                html.Div([
                    html.Div([
                        html.Div(id="scalp-banner", className="sc-bannerbox"),
                        # Bascule V1 (fenêtre fixe 5 min) / V2 (swing H/L
                        # 60V) du CALCUL du bandeau — demande explicite :
                        # "un petit bouton commutateur à côté de l'indicateur
                        # permettant d'avoir le calcul de la V1 ou de la V2".
                        # dcc.Store persisté (storage_type="local", même
                        # principe que les préférences d'indicateurs) : sa
                        # valeur atteint directement refresh_scalp côté
                        # Python (le calcul lui-même change de fonction,
                        # scalp_inputs vs scalp_inputs_swing — contrairement
                        # aux bascules d'indicateurs du graphique, purement
                        # client-side). Uniquement sur /scalp : /scalpv1
                        # garde swing=False forcé quoi que vaille ce store,
                        # cf. garde dans refresh_scalp.
                        #
                        # Défaut V1 (2026-10-05, retour utilisateur après
                        # retours de testeurs en live : "V1 était la plus
                        # juste") — V2 reste disponible, mais seulement pour
                        # qui l'active explicitement via ce bouton.
                        dcc.Store(id="scalp-banner-version", storage_type="local", data="v1"),
                        html.Button("V1", id="scalp-banner-version-toggle",
                                    className="sc-draw-btn sc-ind-btn sc-banner-version-btn",
                                    title="Bandeau : V1 (fenêtre fixe 5 min, comme /scalpv1) — cliquer pour "
                                          "basculer en V2 (swing H/L 60V)"),
                    ], className="sc-bannerbox-wrap"),
                    html.Div(id="scalp-head", className="sc-head"),
                ], className="sc-fixed-top"),
                # Widgets déplaçables/redimensionnables (GridStack.js, cf.
                # commentaire plus haut sur sc-controls). `data-gs-id`
                # seulement ici (Dash n'autorise en HTML que les attributs
                # data-*/aria-*, pas gs-x/y/w/h bruts — GridStack, lui, ne
                # lit QUE gs-x/y/w/h sans préfixe) : le clientside_callback
                # d'init copie data-gs-id -> gs-id puis pose les positions
                # par défaut via grid.load(), pas des attributs HTML.
                html.Div([
                    html.Div([html.Div([
                        html.Span("⠿ Niveaux", className="sc-widget-handle"),
                        html.Div([html.Div("Niveaux · distance au spot (pts)", className="sc-title"),
                                  html.Div(id="scalp-ladder")], className="sc-card sc-ladder"),
                    ], className="grid-stack-item-content"),
                    ], className="grid-stack-item",
                       **{"data-gs-id": "ladder"}),
                    html.Div([html.Div([
                        html.Span("⠿ Graphique", className="sc-widget-handle"),
                        html.Div([html.Div(id="scalp-price", className="lw-chart")],
                                 id="scalp-price-card", className="sc-card sc-underlying"),
                        # Carte v2 (Lightweight Charts) : masquée par défaut
                        # (CSS), affichée seulement sur /scalp EXACT (pas
                        # /scalpv1) — cf. classe body.scalp-v2-page dans
                        # style.css, distincte de body.scalp-page (partagée
                        # par les deux). /scalpv1 ne charge jamais cette
                        # carte, garde scalp-price inchangée.
                        html.Div([
                            # Sélecteur de TF — demandé explicitement le
                            # 2026-10-03 ("donner la possibilité de choisir sa
                            # TF"). Change UNIQUEMENT l'affichage ; le bandeau
                            # (scalp_inputs_swing) reste fixé à bar_volume=60
                            # en interne, quel que soit le choix ici.
                            dcc.Dropdown(id="scalp-chart-tf", className="sc-tf-dd",
                                        clearable=False, searchable=False,
                                        options=CHART_TF_OPTIONS, value=CHART_TF_DEFAULT),
                            # Outils de dessin — moteur extrait d'OpenCharts
                            # (MIT, github.com/dylanpersonguy/OpenCharts) sous
                            # forme de primitive Lightweight Charts, compilé
                            # en bundle vendu dans
                            # gex/assets/gex-drawing-tools.js (cf.
                            # tools/drawing-tools-src/). Tracés persistés en
                            # localStorage par symbole, pas de dialogue de
                            # style pour l'instant (couleur/épaisseur par
                            # défaut seulement) — amélioration possible plus
                            # tard.
                            html.Div([
                                html.Button("⬚", title="Sélection (Échap)", id="scalp-draw-tool-none",
                                            className="sc-draw-btn sc-draw-active", **{"data-tool": "none"}),
                                html.Button("／", title="Tendance (Alt+T)", className="sc-draw-btn",
                                            **{"data-tool": "trendline"}),
                                html.Button("—", title="Horizontale (Alt+H)", className="sc-draw-btn",
                                            **{"data-tool": "horizontal"}),
                                html.Button("¦", title="Verticale", className="sc-draw-btn",
                                            **{"data-tool": "vertical"}),
                                html.Button("↗", title="Rayon", className="sc-draw-btn",
                                            **{"data-tool": "ray"}),
                                html.Button("⇉", title="Canal parallèle", className="sc-draw-btn",
                                            **{"data-tool": "channel"}),
                                html.Button("▭", title="Rectangle (Alt+R)", className="sc-draw-btn",
                                            **{"data-tool": "rectangle"}),
                                html.Button("◯", title="Ellipse", className="sc-draw-btn",
                                            **{"data-tool": "ellipse"}),
                                html.Button("Fib", title="Fibonacci (Alt+F)", className="sc-draw-btn",
                                            **{"data-tool": "fibonacci"}),
                                html.Button("T", title="Texte", className="sc-draw-btn",
                                            **{"data-tool": "text"}),
                                html.Button("🧲", title="Aimant (accroche OHLC)", id="scalp-draw-magnet",
                                            className="sc-draw-btn"),
                                html.Button("↶", title="Annuler (Ctrl+Z)", id="scalp-draw-undo",
                                            className="sc-draw-btn"),
                                html.Button("↷", title="Rétablir (Ctrl+Y)", id="scalp-draw-redo",
                                            className="sc-draw-btn"),
                                html.Button("🗑", title="Tout effacer", id="scalp-draw-clear",
                                            className="sc-draw-btn"),
                                # Recentrage (2026-10-05, demande explicite) :
                                # changer de symbole (NQ <-> ES, échelles de
                                # prix très différentes) laisse le zoom/pan
                                # d'avant en place (fitContent() n'est rappelé
                                # qu'au tout premier chargement, cf. plus bas,
                                # pour ne jamais écraser un zoom manuel) — sans
                                # ce bouton, il fallait défiler à la main pour
                                # retrouver le dernier prix après un switch.
                                html.Button("⌖", title="Recentrer sur le dernier prix",
                                           id="scalp-chart-recenter", className="sc-draw-btn"),
                            ], id="scalp-draw-toolbar", className="sc-draw-toolbar"),
                            # Indicateurs du graphique (2026-10-04) —
                            # demande explicite de l'utilisateur : "il faut
                            # pouvoir choisir ce qu'on affiche ... tu dois
                            # être réglable comme des indicateurs". Chaque
                            # bouton bascule UNE couche (niveaux GEX/HVL/
                            # Flip/murs, confluence multi-familles,
                            # order-flow HVL, profil de GEX par strike porté
                            # de la page heatmap, pivots swing H/L) — état
                            # partagé window._gexIndicators, persisté en
                            # localStorage, câblé dans le clientside_callback
                            # juste après le rendu du graphique.
                            html.Div([
                                # Désactivés 2026-10-06 (mesure d'urgence, "décoche tt par
                                # défaut pour tt le monde") : plus de "sc-draw-active" par
                                # défaut — cohérent avec le chart-stream lui-même coupé
                                # (cf. clientside_callback chart-stream) ; rien à afficher
                                # tant que ce n'est pas réactivé.
                                html.Button("Niveaux GEX", id="scalp-ind-levels-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les niveaux GEX/HVL/Flip/murs"),
                                html.Button("Confluence", id="scalp-ind-confluence-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les zones de confluence multi-familles"),
                                html.Button("Order flow", id="scalp-ind-orderflow-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les zones HVL order-flow"),
                                html.Button("Σ Profil gamma", id="scalp-gexprofile-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer le profil de GEX par strike "
                                                  "(open interest + volume du jour)"),
                                html.Button("Swing H/L", id="scalp-ind-markers-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les pivots swing high/low"),
                                html.Button("Profil volume", id="scalp-ind-ofprofile-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer le profil de volume des 2 "
                                                  "dernières jambes de swing (POC/VAH/VAL)"),
                                html.Button("HVN/LVN", id="scalp-ind-untested-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les zones HVN/LVN non "
                                                  "testées (indépendant du profil de volume "
                                                  "par jambe ci-dessus)"),
                                html.Button("Absorptions", id="scalp-ind-absorb-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Afficher/masquer les absorptions de la "
                                                  "séance (rond sous la bougie : vendeurs "
                                                  "absorbés au bid = support ; au-dessus : "
                                                  "acheteurs absorbés à l'ask = résistance)"),
                                html.Button("Expected move", id="scalp-ind-em-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Cadre d'amplitude de l'open US et mouvement "
                                                  "attendu du jour (vol implicite et straddle)"),
                                html.Button("⚙ Réglages", id="scalp-settings-toggle",
                                            className="sc-draw-btn sc-ind-btn",
                                            title="Réglages fins des indicateurs du graphique"),
                            ], className="sc-ind-toolbar"),
                            html.Div(id="scalp-em-info", className="sc-em-info",
                                     style={"display": "none"}),
                            # Réglages fins (2026-10-16) : cf. callbacks « scalp-settings »
                            html.Div([
                                html.Label(["Swing H/L (pts) ",
                                            dcc.Input(id="scalp-set-swing", type="number", min=0.25,
                                                      step=0.25, debounce=True,
                                                      placeholder="défaut : 15 NQ / 3,6 ES",
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Retracement minimum, de mèche à mèche, pour "
                                                 "confirmer un sommet ou un creux"),
                                html.Label(["Fusion HVN/LVN (pts) ",
                                            dcc.Input(id="scalp-set-merge", type="number", min=0,
                                                      step=0.25, value=2, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Nœuds de même nature à moins de cet écart "
                                                 "fusionnés en une zone (0 : aucune fusion)"),
                                html.Span("Niveaux GEX :", className="sc-set-lbl"),
                                dcc.Checklist(id="scalp-set-levels", inline=True, className="check",
                                              persistence=True, persistence_type="local",
                                              value=["zg", "hvl", "cw", "ps", "d1", "gex"],
                                              options=[{"label": "Flip", "value": "zg"},
                                                       {"label": "HVL", "value": "hvl"},
                                                       {"label": "Call Wall", "value": "cw"},
                                                       {"label": "Put Support", "value": "ps"},
                                                       {"label": "1D Min/Max", "value": "d1"},
                                                       {"label": "Murs GEX", "value": "gex"}]),
                                html.Span("Murs GEX :", className="sc-set-lbl"),
                                dcc.Checklist(id="scalp-set-gex-signs", inline=True,
                                              className="check", persistence=True,
                                              persistence_type="local",
                                              value=["pos", "neg"],
                                              options=[{"label": "+ positifs (violet)",
                                                        "value": "pos"},
                                                       {"label": "− négatifs (rose)",
                                                        "value": "neg"}]),
                                html.Span("Échéances :", className="sc-set-lbl"),
                                dcc.RadioItems(id="scalp-set-expiry", inline=True, className="check",
                                               persistence=True, persistence_type="local",
                                               value="all",
                                               options=[{"label": "Toutes", "value": "all"},
                                                        {"label": "0DTE", "value": "0dte"}]),
                                html.Label(["Absorptions : volume min ",
                                            dcc.Input(id="scalp-set-abs-total", type="number", min=0,
                                                      step=5, debounce=True,
                                                      placeholder="40 NQ / 100 ES",
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Volume minimum de la salve (contrats). Sous la "
                                                 "moitié du défaut, rien n'est détecté."),
                                html.Label(["ratio min ",
                                            dcc.Input(id="scalp-set-abs-ratio", type="number", min=2,
                                                      step=0.5, value=4, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Salve ≥ N × la taille affichée avant elle "
                                                 "(défaut 4, minimum 2)"),
                                html.Label(["Order flow HVL : × médiane ",
                                            dcc.Input(id="scalp-set-hvl-ratio", type="number",
                                                      min=1.5, step=0.5, value=3, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Volume du palier ≥ N × la médiane des paliers "
                                                 "actifs (défaut 3, minimum 1,5)"),
                                html.Label(["delta min (%) ",
                                            dcc.Input(id="scalp-set-hvl-delta", type="number",
                                                      min=15, max=100, step=5, value=35,
                                                      debounce=True, persistence=True,
                                                      persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Delta net ≥ N % du volume du palier "
                                                 "(défaut 35, minimum 15)"),
                                html.Span("Confluence :", className="sc-set-lbl"),
                                html.Label(["écart (pts) ",
                                            dcc.Input(id="scalp-set-conf-gap", type="number",
                                                      min=1, step=1, debounce=True,
                                                      placeholder="50 NQ / 15 ES",
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="Deux niveaux voisins à au plus cet écart "
                                                 "forment une même zone (de proche en proche)"),
                                html.Label(["min. niveaux ",
                                            dcc.Input(id="scalp-set-conf-min", type="number",
                                                      min=2, step=1, value=2, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")]),
                                dcc.Checklist(id="scalp-set-conf-fams", inline=True,
                                              className="check", persistence=True,
                                              persistence_type="local",
                                              value=["SPX", "NDX", "QQQ", "SPY", "NQ", "ES"],
                                              options=[{"label": k, "value": k}
                                                       for k in ("SPX", "NDX", "QQQ", "SPY",
                                                                 "NQ", "ES")]),
                                html.Span("Cadre open US :", className="sc-set-lbl"),
                                html.Label(["fenêtre (NY) ",
                                            dcc.Input(id="scalp-set-of-window", type="text",
                                                      value="0930-1030", debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num",
                                                      style={"width": "90px"})],
                                           title="Fenêtre mesurée, heure de New York "
                                                 "(0930-1030 = 15h30-16h30 à Paris)"),
                                html.Label(["séances ",
                                            dcc.Input(id="scalp-set-of-n", type="number", min=1,
                                                      max=500, step=1, value=60, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")]),
                                dcc.RadioItems(id="scalp-set-of-mode", inline=True, className="check",
                                               persistence=True, persistence_type="local",
                                               value="center",
                                               options=[{"label": "centré sur l'open",
                                                         "value": "center"},
                                                        {"label": "extensions moyennes haut/bas",
                                                         "value": "ext"}]),
                                dcc.Checklist(id="scalp-set-of-opts", inline=True, className="check",
                                              persistence=True, persistence_type="local",
                                              value=["fill", "ext50", "ext100", "base", "ivem",
                                                     "stem"],
                                              options=[{"label": "remplir", "value": "fill"},
                                                       {"label": "ext. 50 %", "value": "ext50"},
                                                       {"label": "ext. 100 %", "value": "ext100"},
                                                       {"label": "jusqu'à 16h00",
                                                        "value": "extend"},
                                                       {"label": "ajusté par la vol implicite",
                                                        "value": "ivadj"},
                                                       {"label": "EM vol implicite",
                                                        "value": "ivem"},
                                                       {"label": "EM straddle", "value": "stem"},
                                                       {"label": "prix de départ",
                                                        "value": "base"}]),
                                html.Label(["départ EM ",
                                            dcc.Dropdown(id="scalp-set-em-anchor", clearable=False,
                                                         persistence=True,
                                                         persistence_type="local",
                                                         value="close", searchable=False,
                                                         style={"width": "200px"},
                                                         options=[{"label": "clôture de la veille (16h00 NY)",
                                                                   "value": "close"},
                                                                  {"label": "ouverture Globex (18h00 NY)",
                                                                   "value": "globex"},
                                                                  {"label": "minuit NY",
                                                                   "value": "midnight"},
                                                                  {"label": "open 9h30 NY",
                                                                   "value": "open"}])]),
                                html.Label(["σ × ",
                                            dcc.Input(id="scalp-set-em-mult", type="number",
                                                      min=0.1, step=0.25, value=1, debounce=True,
                                                      persistence=True, persistence_type="local",
                                                      className="sc-set-num")],
                                           title="1 = ±1σ ; 0,5 = demi-mouvement attendu"),
                                html.Span(id="scalp-settings-sink", style={"display": "none"}),
                            ], id="scalp-settings-panel", className="sc-settings",
                               style={"display": "none"}),
                            html.Div(id="scalp-lw-chart", className="sc-lw-chart"),
                        ], id="scalp-lw-card", className="sc-card sc-underlying"),
                        dcc.Store(id="scalp-lw-data"),
                    ], className="grid-stack-item-content"),
                    ], className="grid-stack-item",
                       **{"data-gs-id": "chart"}),
                    html.Div([html.Div([
                        html.Span("⠿ Gros prints", className="sc-widget-handle"),
                        html.Div([
                            html.Div([html.Span("Gros prints", className="sc-title"),
                                      dcc.RadioItems(id="scalp-min", className="seg", inline=True,
                                                     value=5,
                                                     options=[{"label": "Tout", "value": 0},
                                                              {"label": "≥ 5", "value": 5},
                                                              {"label": "≥ 20", "value": 20}])],
                                     className="sc-cardhead"),
                            html.Div(id="scalp-prints"),
                        ], className="sc-card sc-prints"),
                    ], className="grid-stack-item-content"),
                    ], className="grid-stack-item",
                       **{"data-gs-id": "prints"}),
                    html.Div([html.Div([
                        html.Span("⠿ Couverture des dealers", className="sc-widget-handle"),
                        html.Div([
                            html.Div([html.Span("Couverture des dealers", className="sc-title"),
                                      dcc.RadioItems(id="scalp-window", className="seg", inline=True,
                                                     value=-1,
                                                     options=[{"label": "● Live 5 min", "value": -1},
                                                              {"label": "15 min", "value": 15},
                                                              {"label": "30 min", "value": 30}])],
                                     className="sc-cardhead"),
                            html.Div([html.Div(id="scalp-hedge", className="lw-chart")],
                                     id="scalp-hedge-card"),
                        ], className="sc-card sc-hedge"),
                    ], className="grid-stack-item-content"),
                    ], className="grid-stack-item",
                       **{"data-gs-id": "hedge"}),
                ], className="sc-gridstack grid-stack"),
            ]),

            html.Div(id="pane-profile", children=[
                html.Div(id="profile-hint", className="hint"),
                dcc.Graph(config=GRAPH_CONFIG, id="profile", style={"marginBottom": "12px"}),
                dcc.Graph(config=GRAPH_CONFIG, id="profile-exp"),
            ]),

            html.Div(id="pane-greeks2", children=[
                html.Div(id="g2-hint", className="hint"),
                html.Div(id="g2-cards", className="cards"),
                html.Div([
                    dcc.Graph(config=GRAPH_CONFIG, id="vex"),
                    dcc.Graph(config=GRAPH_CONFIG, id="cex"),
                ], className="row"),
            ]),

            html.Div(id="pane-heat", children=[
                html.Div(id="heat-hint", className="hint"),
                html.Div([
                    # sélecteur propre : les jours disponibles sont ceux des
                    # snapshots de chaîne, pas ceux des fichiers de flux
                    html.Span(id="heat-day-label", className="ctl-label"),
                    dcc.Dropdown(id="heat-day", className="dash-dropdown",
                                 clearable=False, style={"width": "180px"}),
                    html.Span(id="heat-levels-label", className="ctl-label"),
                    dcc.Checklist(id="heat-levels", className="check", inline=True,
                                 value=["zero_gamma", "call_wall", "put_support"]),
                ], className="ctl", style={"flexWrap": "wrap"}),
                # Replay de la séance du jour (gex/replay.py + assets/gex-replay.js) :
                # commandes lues directement par le script, pas de callback Dash
                html.Div([
                    html.Button("▶ Replay", id="heat-replay-play", className="lw-btn",
                                title="Rejouer la séance du jour (depuis l'ouverture Globex)"),
                    html.Select(id="heat-replay-speed", className="heat-replay-speed",
                                title="Vitesse (×60 : une minute de séance par seconde)",
                                children=[html.Option(f"×{v}", value=str(v), selected=v == 60)
                                          for v in (1, 10, 30, 60, 120, 300)]),
                    dcc.Input(id="heat-replay-pos", type="range", min=0, max=1000, step=1,
                              value=0, className="heat-replay-pos", debounce=False),
                    html.Span(id="heat-replay-time", className="ctl-label"),
                    html.Button("● Direct", id="heat-replay-live", className="lw-btn",
                                title="Revenir au direct"),
                ], className="ctl heat-replay"),
                html.Div(id="heatmap", className="lw-chart"),
            ]),

            html.Div(id="pane-pos", children=[
                html.Div(id="pos-hint", className="hint"),
                dcc.Graph(config=GRAPH_CONFIG, id="oi-change"),
            ]),

            html.Div(id="pane-tape", children=[
                html.Div(id="tape-hint", className="hint"),
                # Pression de couverture des dealers : rafraîchie comme le
                # tableau (toutes les 2 s), minute en cours comprise.
                html.Div([
                    dcc.RadioItems(id="hedge-window", className="seg", inline=True,
                                   value=15,
                                   options=[{"label": "● Live 1 s", "value": -1},
                                            {"label": "5 min", "value": 5},
                                            {"label": "15 min", "value": 15},
                                            {"label": "30 min", "value": 30},
                                            {"label": "Σ", "value": 0}]),
                ], className="daybar"),
                html.Div(id="hedge-graph", className="lw-chart", style={"marginBottom": "12px"}),
                html.Div([
                    html.Span(id="lbl-tape-size", className="ctl-label"),
                    dcc.RadioItems(id="tape-min-size", className="seg", inline=True,
                                   value=0),
                    dcc.Checklist(id="tape-combos", className="check", inline=True,
                                  value=["combos"]),
                ], className="daybar"),
                # Tableau reconstruit à chaque tick — pas un dcc.Graph : une
                # liste de transactions se lit comme un tableau, pas un tracé.
                html.Div(id="tape-table"),
            ]),

            # Réactivé 2026-10-06 : la mesure d'urgence ("tt sauf le bandeau")
            # ne concerne QUE /scalp, pas le dashboard principal (demande
            # explicite de l'utilisateur, "j'ai pas dit qu'il fallait
            # désactiver la page principale") — tick redevient normal.
            dcc.Interval(id="tick", interval=SETTINGS.flow_interval_s * 1000),
            # Heatmap, flux, gamma flow, tape, historique GEX, spot vs zero
            # gamma, couverture des dealers : graphiques Lightweight Charts en
            # flux poussé (SSE, /api/v1/lw/<nom>), cf. callback « lw-streams ».
            html.Div(id="lw-stream-sink", style={"display": "none"}),
            # Version de la chaîne affichée, poussée par le flux « chainver » :
            # chaque changement (réévaluation OPRA au spot live toutes les ~2 s,
            # ou nouveau pull CBOE chaque minute) relance les graphiques par
            # strike, niveaux et tuiles — à la place du tick de 60 s.
            dcc.Store(id="chain-ver", data=""),
            # 250 ms MESURÉ et ÉCARTÉ le 2026-10-01 : à l'époque le serveur de
            # dev Werkzeug (MONO-THREAD) saturait à ce rythme — curl direct sur
            # /api/v1/NQ/last (lecture triviale en mémoire) à 2-6 s au lieu de
            # <0.3 s. Essayé à 250 ms à nouveau le 2026-10-05 (serveur devenu
            # waitress multi-thread depuis, caches `_load_prices_cached`/
            # `SCALP_CACHE_S`/`SCALP_HEAVY_CACHE_S` absorbant les deux causes
            # de 2026-10-01) : latence par requête restée bonne (11-37 ms),
            # MAIS CPU mesuré à ~194% d'un cœur en continu pour un usage léger
            # — le coût fixe par requête (routage Flask, regroupement Dash,
            # sérialisation JSON, lookup des caches eux-mêmes) × 6 Outputs ×
            # 4 Hz s'additionne même quand chaque cache est un hit. Retombé à
            # 500 ms cette nuit-là (compromis mesuré) — mais TOUT CE
            # BENCHMARK a été fait un week-end, marché quasi vide, trafic
            # solo. Remonté à 1000 ms le 2026-10-05 (~10h ET, lundi, PREMIÈRE
            # vraie séance depuis ces changements) : 1-2 onglets /scalp
            # réels ont suffi à saturer le serveur (200+ ESTABLISHED, file
            # d'attente waitress 70+, scheduler qui saute ses cycles) —
            # chaque calcul (confluence/order-flow/tape) coûte sans doute
            # bien plus cher sur du vrai volume d'options que sur les
            # données quasi vides d'hier soir, et 5 callbacks à 2 Hz par
            # onglet ne pardonne pas l'écart. Ne pas redescendre sous 1000 ms
            # sans re-mesurer SOUS CHARGE DE MARCHÉ RÉELLE, pas un test solo
            # hors séance — la leçon de cette nuit ne s'est pas généralisée.
            # Onglet Tape de la page principale : rafraîchi à la seconde, et
            # seulement quand il est ouvert (cf. callback qui pilote
            # `disabled`). Les pages scalp, elles, sont en flux poussé (SSE).
            dcc.Interval(id="tape-tab-tick", interval=1000, disabled=True),
            # Ticker de prix /scalp : vrai flux poussé (EventSource, cf.
            # clientside_callback plus bas), aucun sondage — donc pas de dcc.Interval
            # ici. Cible inerte requise par Dash pour un callback JS sans Output
            # visible : jamais affichée, jamais lue.
            html.Div(id="scalp-stream-sink", style={"display": "none"}),
            # le voyant du flux a son propre rythme : une déconnexion doit se
            # voir tout de suite, pas au prochain pull (60 s)
            dcc.Interval(id="rt-tick", interval=5000),
            # Mesure d'urgence 2026-10-06 : "emergency-ready" reste False les
            # 5 premières secondes après le montage — toutes les grosses
            # fonctions d'affichage (refresh/refresh_profile/.../refresh_scalp)
            # le lisent en State et sortent immédiatement tant qu'il est
            # False. Raison : les callbacks de "boot" (apply_lang,
            # update_flow_days, heat_days, détection de langue…) assignent
            # leurs Output (unit/bucket/flow-day/lang…) au montage — ce sont
            # de VRAIS changements de valeur (None -> valeur réelle), donc un
            # `ctx.triggered_id is None` ne suffisait pas à les distinguer
            # d'un clic utilisateur authentique (repéré en direct, 2026-10-06
            # : les cartes de la page principale se recalculaient quand même
            # au chargement malgré prevent_initial_call). Passé ces 5 s, tout
            # redevient réactif normalement pour une vraie interaction.
            dcc.Store(id="emergency-ready", data=False),
            # cible inerte du contrôle de version (cf. callback « build »)
            html.Div(id="build-sink", style={"display": "none"}),
            dcc.Store(id="lang-boot", data=0),
            dcc.Store(id="sc-layout-boot", data=0),
            dcc.Store(id="sc-ergo-boot", data=0),
            dcc.Store(id="sc-grid-boot", data=0),
            html.Div(id="footer", className="footer"),
        ], className="page"),
        dcc.Store(id="native-alt"),  # "NDX" ou "SPY" : cible du bouton OK
        html.Div(id="native-overlay", className="native-overlay", style={"display": "none"}),
    ])

    def _chip(children, accent, title=None):
        return html.Span(children, className="chip", style={"--chip-accent": accent},
                         title=title)

    def levels_strip(levels: pd.DataFrame | None, lang: str,
                     hvl: float | None = None, zg: float | None = None,
                     xf=None, scale_note: str | None = None,
                     keys: dict | None = None) -> list:
        if levels is None or levels.empty:
            return [html.Span(t(lang, "levels_unavailable"),
                              style={"color": C["muted"], "fontSize": "12px"})]
        exp = levels["expiry"].iloc[0]
        labels = wall_labels(levels)
        xf = xf or (lambda v: v)
        items = [html.Span(t(lang, "levels_prefix", exp=f"{exp:%d/%m}"),
                           style={"color": C["muted"], "fontSize": "12px", "marginRight": "4px"})]
        if scale_note:
            items.append(html.Span(scale_note, className="scale-note"))
        if zg is not None:
            items.append(_chip([html.B("Gamma Flip ", style={"color": C["zg"]}),
                                f"{xf(zg):.0f}"], C["zg"]))
        if hvl is not None:
            items.append(_chip([html.B("HVL ", style={"color": C["hvl"]}),
                                f"{xf(hvl):.0f}"], C["hvl"]))
        # niveaux directionnels (support/résistance) et bornes de move attendu
        # info-bulle : ce que mesure chaque niveau (concentration call / put,
        # ou GEX net pour GEX1-5)
        tips = {"call_wall": t(lang, "lvl_tip_call_wall"),
                "put_support": t(lang, "lvl_tip_put_support")}
        for key, color, label in (("call_wall", C["cw"], "Call Wall"),
                                  ("put_support", C["ps"], "Put Support"),
                                  ("d1_min", C["d1"], "1D Min"),
                                  ("d1_max", C["d1"], "1D Max")):
            v = (keys or {}).get(key)
            if v is not None:
                items.append(_chip([html.B(f"{label} ", style={"color": color}),
                                    f"{xf(v):.0f}"], color, title=tips.get(key)))
        for lv in levels.itertuples():
            side = t(lang, "side_call") if lv.gex > 0 else t(lang, "side_put")
            tip = (t(lang, "lvl_tip_gex_wall", calls=f"{lv.gex_calls / 1e9:+.1f}",
                     puts=f"{lv.gex_puts / 1e9:+.1f}", gross=f"{lv.gex_gross / 1e9:.1f}")
                   if hasattr(lv, "gex_gross") else t(lang, "lvl_tip_gex_wall_short"))
            items.append(_chip(
                [html.B(f"{labels[lv.strike]} ", style={"color": C["lvl"]}),
                 f"{xf(lv.strike):.0f} ",
                 html.Span(f"({lv.gex / 1e9:+.1f} $Bn {side})",
                           style={"color": C["ink2"], "fontSize": "11px"})],
                "rgba(255,255,255,0.10)", title=tip,
            ))
        return items

    # Page /moc : ses propres callbacks (cf. gex/mocpage.py)
    mocpage.register(app)

    # L'onglet Tape de la page principale n'est rafraîchi que lorsqu'il est
    # ouvert : aucune requête périodique depuis une autre page (scalp, moc)
    # ou un autre onglet.
    app.clientside_callback(
        """
        function(path, tab) {
            const p = path || '/';
            const other = p.startsWith('/scalp') || p.startsWith('/moc');
            return other || tab !== 'tape';
        }
        """,
        Output("tape-tab-tick", "disabled"),
        Input("url", "pathname"), Input("tab", "value"),
    )

    # « lw-streams » : graphiques Lightweight Charts de la page principale
    # (LW_CHARTS), tous sur UNE connexion SSE multiplexée (/api/v1/lw-multi,
    # cf. GexLW.streams). Un graphique n'y figure que si son onglet est
    # affiché ; changer un réglage rouvre la connexion (même liste = rien à
    # faire). Hors page principale : tout fermé.
    app.clientside_callback(
        """
        function(path, tab, symbol, lang, unit, win, flowDay, gflow, tapeSeries,
                 heatDay, heatLevels, hedgeWin) {
            const G = window.GexLW;
            if (!G) return window.dash_clientside.no_update;
            const p = path || '/';
            const main = !(p.startsWith('/scalp') || p.startsWith('/moc'));
            const list = [];
            const add = (id, name, on, extra) => {
                if (!main || !on || !symbol) return;
                list.push({id: id, name: name,
                           args: Object.assign({symbol: symbol, lang: lang || 'fr'}, extra)});
            };
            const day = flowDay || '';
            const onMain = tab === 'main';
            add('flow', 'flow', onMain, {day: day});
            add('gflow', 'gflow', onMain, {day: day, series: (gflow || []).join(',')});
            add('tape', 'tape', onMain, {day: day, series: (tapeSeries || []).join(',')});
            add('gex-history', 'history', onMain, {});
            add('spot-zg', 'spotzg', onMain, {});
            add('heatmap', 'heatmap', tab === 'heat', {
                day: heatDay || '', window: String(win || 0.04), unit: unit || '',
                levels: (heatLevels || []).join(',')});
            // réglages transmis au replay de la heatmap (gex-replay.js)
            if (window.GexReplay) window.GexReplay.context({
                symbol: symbol || '', lang: lang || 'fr', window: String(win || 0.04),
                day: heatDay || '',
                unit: unit || '', levels: (heatLevels || []).join(',')});
            add('hedge-graph', 'hedge', tab === 'tape',
                {window: String(hedgeWin == null ? 15 : hedgeWin)});
            // version de la chaîne -> dcc.Store « chain-ver » : relance les
            // graphiques par strike, niveaux et tuiles à chaque changement
            add('chain-ver', 'chainver', true, {});
            if (list.length) list[list.length - 1].onData = function(m) {
                window.dash_clientside.set_props('chain-ver', {data: m.v});
            };
            G.streams(list);
            return '';
        }
        """,
        Output("lw-stream-sink", "children"),
        Input("url", "pathname"), Input("tab", "value"), Input("symbol", "value"),
        Input("lang", "value"), Input("unit", "value"), Input("window", "value"),
        Input("flow-day", "value"), Input("gflow-series", "value"),
        Input("tape-series", "value"), Input("heat-day", "value"),
        Input("heat-levels", "value"), Input("hedge-window", "value"),
    )

    # "emergency-ready" (mesure d'urgence 2026-10-06, cf. commentaire sur le
    # Store dans le layout) : bascule à True au premier tick de "rt-tick"
    # (~5 s après le montage), jamais avant — laisse le temps à tous les
    # callbacks de "boot" (apply_lang, update_flow_days, heat_days, langue)
    # de finir de se propager avant que les grosses fonctions d'affichage
    # n'acceptent de calculer quoi que ce soit.
    app.clientside_callback(
        "function(n) { return (n || 0) >= 1; }",
        Output("emergency-ready", "data"),
        Input("rt-tick", "n_intervals"),
    )

    # Détection de la langue du navigateur au chargement ; un choix manuel
    # (bouton FR/EN) est mémorisé dans localStorage et prime sur la détection.
    app.clientside_callback(
        """
        function(_) {
            const saved = window.localStorage.getItem('gex-lang');
            if (saved === 'fr' || saved === 'en') return saved;
            const nav = (navigator.language || 'en').slice(0, 2).toLowerCase();
            return nav === 'fr' ? 'fr' : 'en';
        }
        """,
        Output("lang", "value"),
        Input("lang-boot", "data"),
    )
    # Page /scalp : classe sur <body> qui masque le reste du dashboard (cf. style.css)
    #
    # /scalp et /scalpv1 partagent AUJOURD'HUI le même rendu (le chantier v2 n'a
    # pas encore de contenu propre à afficher) — mais `is_scalp_path` distingue
    # déjà les deux explicitement plutôt que de compter sur l'accident que
    # "/scalpv1".startswith("/scalp") est vrai en Python/JS. Le jour où /scalp
    # diverge (nouveaux composants v2), le branchement se fait ICI, sans devoir
    # d'abord défaire un couplage implicite. /scalpv1 ne doit JAMAIS être touché
    # par ce qui est ajouté pour /scalp (cf. mémoire du projet
    # roadmap-scalp-v2 : la page actuelle doit rester vivable pendant tout le
    # chantier, appréciée des scalpeurs testeurs).
    app.clientside_callback(
        """
        function(path) {
            const p = path || '/';
            const isScalpV2 = p === '/scalp' || p.startsWith('/scalp/');
            const isScalpV1 = p === '/scalpv1' || p.startsWith('/scalpv1/');
            document.body.classList.toggle('scalp-page', isScalpV2 || isScalpV1);
            document.body.classList.toggle('scalp-v2-page', isScalpV2);
            document.body.classList.toggle('moc-page', p === '/moc' || p.startsWith('/moc/'));
            return window.dash_clientside.no_update;
        }
        """,
        Output("url", "hash"),
        Input("url", "pathname"),
    )

    # Menu déroulant "⚙ Personnalisation" (2026-10-04) — clic sur l'icône
    # bascule l'ouverture, clic en dehors du panneau (ou sur l'icône, pour
    # refermer) la referme. Listener posé UNE fois (window._gexControlsWired)
    # — ce callback se redéclenche à chaque clic sur l'icône, inutile
    # d'empiler un nouveau listener document à chaque fois.
    app.clientside_callback(
        """
        function(n_clicks) {
            if (!n_clicks) { return window.dash_clientside.no_update; }
            document.body.classList.toggle('sc-controls-open');
            if (!window._gexControlsWired) {
                window._gexControlsWired = true;
                document.addEventListener('click', function(e) {
                    if (!document.body.classList.contains('sc-controls-open')) return;
                    const panel = document.querySelector('.sc-controls');
                    const gear = document.getElementById('sc-controls-toggle');
                    if (panel && (panel.contains(e.target) || (gear && gear.contains(e.target)))) return;
                    document.body.classList.remove('sc-controls-open');
                });
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("sc-controls-toggle", "title", allow_duplicate=True),
        Input("sc-controls-toggle", "n_clicks"),
        prevent_initial_call=True,
    )

    # Rendu du graphique Lightweight Charts (/scalp v2 uniquement) — crée le
    # chart UNE fois (cf. window._gexLwChart, persiste entre les cycles) puis
    # ne fait plus que `setData`/`setMarkers` dessus, jamais `createChart` à
    # nouveau : recréer détruirait le zoom utilisateur à chaque rafraîchissement
    # (exactement le problème que la migration Plotly->Lightweight Charts est
    # censée régler, cf. mémoire du projet chantier-scalp-sse-integral).
    #
    # ⚠️ Piège vérifié le 2026-10-03 (prototype hors Dash) : `createChart` sur
    # un conteneur dont la taille CSS n'est pas encore stable au montage fige
    # le canvas interne à largeur 0, SANS AUCUNE ERREUR JS — d'où le
    # `width`/`height` explicites ci-dessous plutôt qu'un simple 100%/100vh.
    app.clientside_callback(
        """
        function(data) {
            const container = document.getElementById('scalp-lw-chart');
            if (!container || !data || !window.LightweightCharts) {
                return window.dash_clientside.no_update;
            }

            // ── Outils de dessin (moteur extrait d'OpenCharts, MIT —
            // github.com/dylanpersonguy/OpenCharts — compilé en bundle
            // vanilla dans gex/assets/gex-drawing-tools.js, cf.
            // tools/drawing-tools-src/). Tracés persistés en localStorage,
            // un jeu par symbole. Pas de dialogue de style pour l'instant
            // (couleur/épaisseur par défaut) — amélioration possible plus
            // tard, pas demandée pour cette première passe.
            function drawStorageKey(symbol) { return 'gex-scalp-draw-' + symbol; }

            function loadDrawings(symbol) {
                try {
                    const raw = window.localStorage.getItem(drawStorageKey(symbol));
                    return raw ? JSON.parse(raw) : [];
                } catch (e) { return []; }
            }

            function saveDrawings(symbol, list) {
                try {
                    window.localStorage.setItem(drawStorageKey(symbol), JSON.stringify(list));
                } catch (e) { /* quota / navigation privée : tant pis, pas bloquant */ }
            }

            function sortByZ(list) {
                return list.slice().sort(function(a, b) { return (a.zIndex || 0) - (b.zIndex || 0); });
            }

            function drawState() {
                const g = window._gexDraw;
                return g.bySymbol[g.symbol];
            }

            // Appliers "primitifs" : mutent l'état + localStorage + repoussent
            // vers le manager, SANS toucher à l'historique annuler/rétablir
            // (undo/redo s'appuient dessus pour rejouer une opération sans
            // créer une nouvelle entrée d'historique).
            function applyAdd(d) {
                const st = drawState();
                st.drawings = sortByZ(st.drawings.concat([d]));
                saveDrawings(window._gexDraw.symbol, st.drawings);
                window._gexDraw.manager.setDrawings(st.drawings);
            }
            function applyUpdate(d) {
                const st = drawState();
                st.drawings = sortByZ(st.drawings.map(function(x) { return x.id === d.id ? d : x; }));
                saveDrawings(window._gexDraw.symbol, st.drawings);
                window._gexDraw.manager.setDrawings(st.drawings);
            }
            function applyRemove(id) {
                const st = drawState();
                st.drawings = st.drawings.filter(function(x) { return x.id !== id; });
                saveDrawings(window._gexDraw.symbol, st.drawings);
                window._gexDraw.manager.setDrawings(st.drawings);
            }

            function pushHistory(op) {
                const st = drawState();
                st.undo.push(op);
                if (st.undo.length > 100) st.undo.shift();
                st.redo = [];
            }

            function undo() {
                const st = drawState();
                const op = st.undo.pop();
                if (!op) return;
                if (op.kind === 'add') applyRemove(op.drawing.id);
                else if (op.kind === 'update') applyUpdate(op.before);
                else if (op.kind === 'remove') applyAdd(op.drawing);
                else for (const d of op.drawings) applyAdd(d);
                st.redo.push(op);
            }

            function redo() {
                const st = drawState();
                const op = st.redo.pop();
                if (!op) return;
                if (op.kind === 'add') applyAdd(op.drawing);
                else if (op.kind === 'update') applyUpdate(op.after);
                else if (op.kind === 'remove') applyRemove(op.drawing.id);
                else for (const d of op.drawings) applyRemove(d.id);
                st.undo.push(op);
            }

            function clearAll() {
                const st = drawState();
                if (st.drawings.length > 0) pushHistory({ kind: 'clear', drawings: st.drawings });
                st.drawings = [];
                saveDrawings(window._gexDraw.symbol, st.drawings);
                window._gexDraw.manager.setDrawings(st.drawings);
            }

            function setActiveToolUI(tool) {
                const toolbar = document.getElementById('scalp-draw-toolbar');
                if (!toolbar) return;
                toolbar.querySelectorAll('[data-tool]').forEach(function(btn) {
                    btn.classList.toggle('sc-draw-active', btn.getAttribute('data-tool') === tool);
                });
            }

            function switchDrawSymbol(symbol) {
                const g = window._gexDraw;
                if (!g.bySymbol[symbol]) {
                    g.bySymbol[symbol] = { drawings: sortByZ(loadDrawings(symbol)), undo: [], redo: [] };
                }
                g.symbol = symbol;
                g.manager.setDrawings(g.bySymbol[symbol].drawings);
            }

            function setupDrawingTools(chart, series, container) {
                if (!window.GexDrawingTools) return;  // bundle absent (build pas lancé) : chart marche sans
                window._gexDraw = { bySymbol: {}, manager: null, symbol: null, magnet: 'none' };
                const manager = new window.GexDrawingTools.DrawingToolsManager({
                    chart: chart, series: series, container: container,
                    intervalSec: 60, timeframe: 'scalp',
                    callbacks: {
                        onAdd: function(d) { pushHistory({ kind: 'add', drawing: d }); applyAdd(d); },
                        onUpdate: function(d) {
                            const before = drawState().drawings.find(function(x) { return x.id === d.id; });
                            if (before) pushHistory({ kind: 'update', before: before, after: d });
                            applyUpdate(d);
                        },
                        onRemove: function(id) {
                            const drawing = drawState().drawings.find(function(x) { return x.id === id; });
                            if (drawing) pushHistory({ kind: 'remove', drawing: drawing });
                            applyRemove(id);
                        },
                        onToolFinished: function() { setActiveToolUI('none'); },
                        onSelectTool: function(tool) { manager.setTool(tool); setActiveToolUI(tool); },
                        onUndo: function() { undo(); },
                        onRedo: function() { redo(); },
                    },
                });
                window._gexDraw.manager = manager;

                const toolbar = document.getElementById('scalp-draw-toolbar');
                if (toolbar && !toolbar.dataset.wired) {
                    toolbar.dataset.wired = '1';
                    toolbar.addEventListener('click', function(e) {
                        const btn = e.target.closest('[data-tool]');
                        if (!btn) return;
                        const tool = btn.getAttribute('data-tool');
                        manager.setTool(tool);
                        setActiveToolUI(tool);
                    });
                    const magnetBtn = document.getElementById('scalp-draw-magnet');
                    if (magnetBtn) magnetBtn.addEventListener('click', function() {
                        const g = window._gexDraw;
                        g.magnet = g.magnet === 'none' ? 'weak' : 'none';
                        manager.setMagnetMode(g.magnet);
                        magnetBtn.classList.toggle('sc-draw-active', g.magnet !== 'none');
                    });
                    const undoBtn = document.getElementById('scalp-draw-undo');
                    if (undoBtn) undoBtn.addEventListener('click', undo);
                    const redoBtn = document.getElementById('scalp-draw-redo');
                    if (redoBtn) redoBtn.addEventListener('click', redo);
                    const clearBtn = document.getElementById('scalp-draw-clear');
                    if (clearBtn) clearBtn.addEventListener('click', function() {
                        if (window.confirm('Effacer tous les tracés de ce symbole ?')) clearAll();
                    });
                }
            }
            if (!window._gexLwChart || window._gexLwChart.container !== container) {
                container.innerHTML = '';
                const chart = LightweightCharts.createChart(container, {
                    width: container.clientWidth, height: container.clientHeight,
                    layout: { background: { color: 'transparent' }, textColor: '#cfd3da' },
                    grid: { vertLines: { color: '#1e222a' }, horzLines: { color: '#1e222a' } },
                    // Lightweight Charts n'utilise PAS le fuseau du navigateur
                    // par défaut malgré ce que laissait croire sa doc — il
                    // formate les UTCTimestamp en UTC pur sauf formateur
                    // explicite. Bug réel vérifié en direct le 2026-10-04
                    // (axe/étiquettes affichés en UTC, pas en heure locale).
                    // `new Date(t*1000).toLocaleTimeString()` sans option
                    // `timeZone` explicite utilise le fuseau LOCAL du
                    // navigateur — cohérent avec le reste du dashboard
                    // (to_local() côté Python) sans dépendre d'un fuseau
                    // serveur codé en dur (Europe/Paris), utile si un
                    // scalpeur ouvre la page depuis un autre fuseau.
                    timeScale: {
                        timeVisible: true, secondsVisible: true,
                        tickMarkFormatter: (t, type) => {
                            const d = new Date(t * 1000);
                            return type <= 2
                                ? d.toLocaleDateString([], { day: '2-digit', month: '2-digit' })
                                : d.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
                        },
                    },
                    localization: {
                        timeFormatter: (t) => new Date(t * 1000).toLocaleTimeString(),
                    },
                });
                // API v5 : addSeries(type, options) ; les marqueurs passent
                // par un plugin dédié (createSeriesMarkers), créé une fois.
                const series = chart.addSeries(LightweightCharts.CandlestickSeries, {
                    upColor: '#199e70', downColor: '#e66767', borderVisible: false,
                    wickUpColor: '#199e70', wickDownColor: '#e66767',
                });
                const seriesMarkers = LightweightCharts.createSeriesMarkers(series, []);
                // ResizeObserver sur le CONTENEUR, pas juste window.resize —
                // la taille du conteneur change aussi sans redimensionner la
                // fenêtre : masquer un bloc voisin (cases "Masquer..."),
                // changer l'ordre des blocs, ou basculer la disposition
                // verticale, bougent tous la taille du conteneur sans
                // déclencher d'évènement 'resize' sur window. Constaté en
                // direct le 2026-10-04 : le graphique restait à sa taille
                // de création dans ces cas. Garde 0×0 : un conteneur
                // temporairement masqué (display:none) rapporte une taille
                // nulle — un resize à 0 fige le canvas interne de la lib de
                // façon permanente (piège déjà documenté pour createChart).
                const onResize = () => {
                    const w = container.clientWidth, h = container.clientHeight;
                    if (w > 0 && h > 0) chart.resize(w, h);
                };
                window.addEventListener('resize', onResize);
                new ResizeObserver(onResize).observe(container);
                // Profil de GEX par strike (porté de la page heatmap,
                // 2026-10-04, cf. gex/assets/gex-profile-overlay.js) —
                // primitive attachée UNE fois comme les outils de dessin,
                // seule setData() change ensuite à chaque cycle.
                let profile = null;
                if (window.GexProfilePrimitive) {
                    profile = new window.GexProfilePrimitive();
                    series.attachPrimitive(profile);
                }
                // Profil de volume par jambe de swing (2026-10-04, cf.
                // gex/assets/gex-orderflow-profile.js) — même principe
                // d'attachement unique que le profil gamma.
                let ofProfile = null;
                if (window.OrderFlowProfilePrimitive) {
                    ofProfile = new window.OrderFlowProfilePrimitive();
                    series.attachPrimitive(ofProfile);
                }
                window._gexLwChart = { container: container, chart: chart, series: series,
                                       markers: seriesMarkers,
                                       priceLines: [], fitted: false, profile: profile,
                                       ofProfile: ofProfile, lastData: null };
                // Indicateurs du graphique (2026-10-04) — niveaux GEX/HVL/
                // Flip/murs, confluence, order-flow, profil gamma par
                // strike (porté de la page heatmap), profil de volume par
                // jambe de swing et pivots swing H/L : chacun
                // individuellement basculable (demande explicite de
                // l'utilisateur, "il faut pouvoir choisir ce qu'on affiche
                // ... tu dois être réglable comme des indicateurs"), état
                // persisté en localStorage, appliqué par applyIndicators()
                // ci-dessous — appelée ici ET par les boutons de bascule
                // (callbacks séparés plus bas), jamais dupliquée.
                let indicators = { levels: true, confluence: true, order_flow: true,
                                   gex_profile: true, markers: true, orderflow_profile: true,
                                   orderflow_untested: true, absorptions: true,
                                   expected_move: true };
                try {
                    const saved = JSON.parse(window.localStorage.getItem('gex-scalp-indicators') || 'null');
                    if (saved) indicators = Object.assign(indicators, saved);
                } catch (e) { /* valeurs par défaut */ }
                window._gexIndicators = indicators;
                // Les boutons sont rendus actifs par défaut côté Python
                // (valeur initiale avant tout chargement) — resynchronise
                // leur classe visuelle sur la préférence réellement chargée
                // (localStorage), pour ne jamais afficher un bouton "actif"
                // dont l'indicateur correspondant est en fait masqué.
                [["scalp-ind-levels-toggle", "levels"], ["scalp-ind-confluence-toggle", "confluence"],
                 ["scalp-ind-orderflow-toggle", "order_flow"],
                 ["scalp-gexprofile-toggle", "gex_profile"],
                 ["scalp-ind-markers-toggle", "markers"],
                 ["scalp-ind-ofprofile-toggle", "orderflow_profile"],
                 ["scalp-ind-untested-toggle", "orderflow_untested"],
                 ["scalp-ind-absorb-toggle", "absorptions"],
                 ["scalp-ind-em-toggle", "expected_move"]].forEach(function(pair) {
                    const btn = document.getElementById(pair[0]);
                    if (btn) btn.classList.toggle('sc-draw-active', indicators[pair[1]]);
                });
                window._gexLwChart.applyIndicators = function() {
                    const st = window._gexLwChart;
                    const d = st.lastData;
                    if (!d) return;
                    const ind = window._gexIndicators;
                    for (const pl of st.priceLines) { st.series.removePriceLine(pl); }
                    // réglages fins (panneau ⚙) : catégories de niveaux GEX affichées
                    const gs = window._gexSettings || {};
                    const kinds = gs.levelKinds;
                    const levelSrc = (gs.expiry === '0dte' && d.levels_0dte) ? d.levels_0dte : d.levels;
                    const signs = gs.gexSigns;      // murs GEX : '+' positifs, '-' négatifs
                    const simpleLines = ind.levels ? (levelSrc || []).filter(function(lv) {
                        if (kinds && lv.kind && !kinds.includes(lv.kind)) return false;
                        if (signs && lv.kind === 'gex' && lv.gex != null) {
                            return signs.includes(lv.gex > 0 ? 'pos' : 'neg');
                        }
                        return true;
                    }).map(function(lv) {
                        return st.series.createPriceLine({
                            price: lv.price, color: lv.color, lineWidth: 1,
                            lineStyle: LightweightCharts.LineStyle.Dashed,
                            axisLabelVisible: true, title: lv.name,
                        });
                    }) : [];
                    // Confluence multi-familles (SPX/NDX/QQQ/NQ/ES transposés
                    // sur cette échelle, cf. scalp_confluence_zones) —
                    // classées CL1 (plus de familles convergentes) à CL10,
                    // demande explicite : "On va les nommer CL1 à 10 (1
                    // étant celui ayant le plus de confluence) avec des
                    // lignes pas trop forte". Ligne fine (1px, pas 2) pour
                    // toutes, opacité dégressive selon le rang (CL1 la plus
                    // visible, CL10 la plus discrète) plutôt qu'un aplat
                    // uniforme — la force relative se lit d'un coup d'œil
                    // sans que rien ne crie sur le graphique.
                    // regroupement réglable (panneau ⚙, assets/gex-confluence.js)
                    // sur les niveaux transposés ; repli : zones du serveur
                    const cl = d.confluence_levels;
                    const cg = (gs.confGap > 0) ? gs.confGap : (cl && cl.gap);
                    const confZones = (cl && cl.levels && window.GexClusterConfluence && cg)
                        ? window.GexClusterConfluence(cl.levels, cg, gs.confMin || 2,
                                                       gs.confFamilies, 10)
                        : (d.confluence || []);
                    const confluenceLines = ind.confluence ? confZones.map(function(z) {
                        const alpha = Math.max(0.3, 0.9 - (z.rank - 1) * (0.6 / 9));
                        return st.series.createPriceLine({
                            price: z.price, color: 'rgba(201, 133, 0, ' + alpha + ')', lineWidth: 1,
                            lineStyle: LightweightCharts.LineStyle.Solid,
                            axisLabelVisible: true, title: 'CL' + z.rank,
                        });
                    }) : [];
                    // Zones order flow (HVL volume profil, cf.
                    // scalp_order_flow_zones) : ligne pointillée cyan,
                    // étiquette volume+côté — distincte des niveaux GEX/HVL
                    // simples (tirets) et de la confluence (pleine dorée).
                    // seuils réglables (panneau ⚙) : le serveur envoie une
                    // détection élargie, filtrée ici (défauts = seuils d'origine)
                    const hvlR = (gs.hvlRatio === undefined) ? 3 : gs.hvlRatio;
                    const hvlD = (gs.hvlDelta === undefined) ? 0.35 : gs.hvlDelta;
                    const flowLines = ind.order_flow ? (d.order_flow || []).filter(function(h) {
                        return (h.vol_ratio == null || h.vol_ratio >= hvlR)
                            && (h.delta_frac == null || h.delta_frac >= hvlD);
                    }).map(function(h) {
                        return st.series.createPriceLine({
                            price: h.price, color: '#3987e5', lineWidth: 1,
                            lineStyle: LightweightCharts.LineStyle.Dotted,
                            axisLabelVisible: true,
                            title: 'HVL ' + (h.side === 'BUY' ? '↑' : '↓') + ' ' + Math.round(h.vol),
                        });
                    }) : [];
                    // Zones HVN/LVN non revisitées (High/Low Volume Node,
                    // terminologie standard du volume profile — PAS le 'HVL'
                    // ci-dessus, concept différent) : rendues par
                    // ofProfile.setUntested() plus bas (bande semi-
                    // transparente sur la largeur du palier, PAS une ligne
                    // fine — demande explicite de l'utilisateur, "en général
                    // c'est une zone pas un prix fixe").
                    st.priceLines = simpleLines.concat(confluenceLines, flowLines);
                    const swingMarks = ind.markers ? (d.markers || []).map(function(m) {
                        const isHigh = m.kind.startsWith('H');
                        return {
                            time: m.time, position: isHigh ? 'aboveBar' : 'belowBar',
                            color: isHigh ? '#e66767' : '#199e70',
                            shape: isHigh ? 'arrowDown' : 'arrowUp',
                            text: m.kind + ' ' + Math.round(m.price),
                        };
                    }) : [];
                    // Absorptions (cf. gex/iceberg.py::detect_absorptions) :
                    // vendeurs absorbés au bid (le niveau tient) = support,
                    // rond sous la bougie ; acheteurs absorbés à l'ask =
                    // résistance, rond au-dessus. Texte : prix, volume
                    // absorbé et multiple de la taille affichée.
                    const absDefault = d.symbol === 'ES' ? 100 : 40;
                    const absT = (gs.absTotal == null) ? absDefault : gs.absTotal;
                    const absR = (gs.absRatio === undefined) ? 4 : gs.absRatio;
                    const absorbMarks = ind.absorptions ? (d.absorptions || []).filter(function(a) {
                        return a.total >= absT && (a.ratio == null || a.ratio >= absR);
                    }).map(function(a) {
                        const support = a.side === 'SELL';
                        return {
                            time: a.time, position: support ? 'belowBar' : 'aboveBar',
                            color: support ? '#14b8a6' : '#f59e0b', shape: 'circle',
                            text: 'Abs ' + a.price + ' · ' + Math.round(a.total)
                                  + (a.ratio ? ' ×' + a.ratio : ''),
                        };
                    }) : [];
                    // Lightweight Charts exige des marqueurs triés par temps
                    st.markers.setMarkers(swingMarks.concat(absorbMarks).sort(function(x, y) {
                        return x.time - y.time;
                    }));
                    if (st.profile) {
                        st.profile.setVisible(ind.gex_profile);
                        st.profile.setData(d.gex_profile || []);
                    }
                    if (st.ofProfile) {
                        st.ofProfile.setVisible(ind.orderflow_profile);
                        st.ofProfile.setUntestedVisible(ind.orderflow_untested);
                        st.ofProfile.setData(((d.orderflow_profile || {}).legs) || []);
                        // nœuds proches de même nature fusionnés en zones
                        // (réglage « Fusion HVN/LVN », 2 pts par défaut)
                        const rawNodes = ((d.orderflow_profile || {}).untested) || [];
                        const gap = (gs.mergePts === undefined) ? 2 : gs.mergePts;
                        const zones = window.GexMergeUntested
                            ? window.GexMergeUntested(rawNodes, gap, 20) : rawNodes;
                        st.ofProfile.setUntested(zones, (d.orderflow_profile || {}).bucket_size);
                    }
                    // Cadre de l'open US + mouvement attendu (assets/gex-openframe.js)
                    if (window.GexOpenFrame) {
                        try { window.GexOpenFrame.update(st, d, gs, ind.expected_move); }
                        catch (e) { /* un indicateur raté ne casse pas le graphique */ }
                    }
                };
                setupDrawingTools(chart, series, container);
            }
            const state = window._gexLwChart;
            // Outils de dessin : tracés persistés par symbole (localStorage),
            // indépendants du chart/series qui restent stables — seul le jeu
            // de tracés affiché change quand le symbole change.
            if (window._gexDraw && window._gexDraw.manager && data.symbol
                    && window._gexDraw.symbol !== data.symbol) {
                switchDrawSymbol(data.symbol);
            }
            // Déduplique les barres au même timestamp entier (activité dense) :
            // Lightweight Charts exige un temps strictement croissant.
            const byTime = new Map();
            for (const c of (data.candles || [])) byTime.set(c.time, c);
            const candles = Array.from(byTime.values()).sort(function(a, b) { return a.time - b.time; });
            state.series.setData(candles);
            // fitContent() UNE SEULE FOIS (premier chargement de données) —
            // le rappeler à chaque rafraîchissement (chaque cycle ~1s)
            // écrase le zoom/pan de l'utilisateur en permanence, exactement
            // le défaut que la migration depuis Plotly devait régler.
            // setData() seul préserve déjà la vue courante, c'est tout le
            // principe de Lightweight Charts. Signalé en direct le
            // 2026-10-03 : "pénible de zoomer et se faire dézoomer".
            // Changement de symbole : recadrage complet (axe des prix
            // déverrouillé s'il avait été déplacé à la main, comme le bouton
            // « recentrer ») — sinon la vue restait sur les prix de l'autre
            // sous-jacent (signalé le 2026-10-09).
            if (data.symbol && state.symbol !== data.symbol) {
                if (state.symbol !== undefined) state.fitted = false;
                state.symbol = data.symbol;
            }
            if (candles.length && !state.fitted) {
                state.series.priceScale().applyOptions({autoScale: true});
                state.chart.timeScale().fitContent();
                state.fitted = true;
            }
            state.lastData = data;
            state.applyIndicators();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-lw-chart", "title"),
        Input("scalp-lw-data", "data"),
    )

    # Graphique /scalp v2 : flux SSE poussé (2026-10-05, remplace le poll
    # tape-tick côté serveur, cf. commentaire sur la route Flask
    # `/api/v1/<symbol>/chart-stream`). `set_props` réinjecte le payload
    # reçu dans le Store `scalp-lw-data` ci-dessus — déclenche la même
    # fonction de rendu que le Store seul déclenchait avant, inchangée.
    # Même structure de reconnexion (délai croissant borné) que les deux
    # autres flux SSE de la page. Reconnecte aussi au changement de `tf`
    # (la route ne gère qu'un seul tf par connexion).
    app.clientside_callback(
        """
        function(symbol, path, tf, ergo, swing) {
            if (window._scChartStream) { window._scChartStream.close(); window._scChartStream = null; }
            if (window._scChartStreamTimer) { clearTimeout(window._scChartStreamTimer); window._scChartStreamTimer = null; }
            // Réactivé 2026-10-08 : la mesure d'urgence du 06 coupait ce flux
            // parce que chaque connexion recalculait le graphique ; il passe
            // désormais par un canal partagé (un calcul par symbole/tf, cf.
            // gex/broadcast.py). Il ne se connecte que si le graphique est
            // VISIBLE (case « Masquer graphique prix » décochée, masqué par
            // défaut) : rien n'est calculé pour un graphique caché.
            ergo = ergo || [];
            if (ergo.includes('hide_price_chart') || ergo.includes('keywords_only')) {
                window._scChartStreamToken = null;
                return window.dash_clientside.no_update;
            }
            if ((path || '/') !== '/scalp' || !['NQ', 'ES'].includes(symbol)) {
                return window.dash_clientside.no_update;
            }
            const token = {};
            window._scChartStreamToken = token;
            const state = {delay: 3000};
            const connect = function() {
                const qtf = encodeURIComponent(tf || '');
                // seuil du swing H/L (réglages /scalp) : vide = défaut du bandeau
                const qsw = (swing && Number(swing) > 0) ? `&swing=${encodeURIComponent(swing)}` : '';
                const es = new EventSource(`/api/v1/${symbol}/chart-stream?tf=${qtf}${qsw}`);
                window._scChartStream = es;
                es.onmessage = function(ev) {
                    state.delay = 3000;
                    let data;
                    try { data = JSON.parse(ev.data); } catch (e) { return; }
                    window.dash_clientside.set_props('scalp-lw-data', {data: data});
                };
                es.onerror = function() {
                    es.close();
                    // cf. commentaire détaillé sur le flux prix (gex/api.py) :
                    // le 2e test (es courant ?) évite des chaînes de
                    // reconnexion orphelines après plusieurs échecs rapprochés.
                    if (window._scChartStreamToken !== token || window._scChartStream !== es) return;
                    window._scChartStreamTimer = setTimeout(connect, state.delay + Math.random() * 2000);
                    state.delay = Math.min(state.delay * 2, 30000);
                };
            };
            connect();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-lw-chart", "title", allow_duplicate=True),
        Input("symbol", "value"),
        Input("url", "pathname"),
        Input("scalp-chart-tf", "value"),
        Input("sc-ergo-options", "value"),
        Input("scalp-set-swing", "value"),
        prevent_initial_call="initial_duplicate",
    )

    # Réglages fins du graphique /scalp (2026-10-16, demande de l'utilisateur) :
    # panneau ⚙ ouvert/fermé, puis fusion HVN/LVN et filtre des niveaux GEX
    # appliqués côté navigateur (applyIndicators) ; le seuil du swing, lui,
    # rouvre le flux du graphique (callback ci-dessus). Valeurs persistées
    # par le navigateur (persistence locale des composants).
    app.clientside_callback(
        """
        function(n, style) {
            const open = (n || 0) % 2 === 1;
            return Object.assign({}, style || {}, {display: open ? 'flex' : 'none'});
        }
        """,
        Output("scalp-settings-panel", "style"),
        Input("scalp-settings-toggle", "n_clicks"),
        State("scalp-settings-panel", "style"),
    )
    app.clientside_callback(
        """
        function(merge, levels, expiry, absTotal, absRatio, hvlRatio, hvlDelta,
                 ofWindow, ofN, ofMode, ofOpts, emAnchor, emMult,
                 confGap, confMin, confFams, gexSigns) {
            const num = function(v, dflt) {
                return (v === null || v === undefined || v === '' || isNaN(Number(v)))
                    ? dflt : Number(v);
            };
            window._gexSettings = {
                mergePts: num(merge, 2),
                levelKinds: levels || ['zg', 'hvl', 'cw', 'ps', 'd1', 'gex'],
                expiry: expiry || 'all',
                absTotal: num(absTotal, null),          // null : défaut du symbole
                absRatio: num(absRatio, 4),
                hvlRatio: num(hvlRatio, 3),
                hvlDelta: num(hvlDelta, 35) / 100,
            };
            window._gexSettings.gexSigns = gexSigns || ['pos', 'neg'];
            window._gexSettings.confGap = num(confGap, null);
            window._gexSettings.confMin = Math.max(2, Math.round(num(confMin, 2)));
            window._gexSettings.confFamilies = confFams || null;
            const o = ofOpts || [];
            window._gexSettings.of = {
                window: (ofWindow && /^\\d{4}-\\d{4}$/.test(ofWindow)) ? ofWindow : '0930-1030',
                n: Math.max(1, Math.min(500, Math.round(num(ofN, 60)))),
                mode: ofMode || 'center',
                fill: o.includes('fill'), ext50: o.includes('ext50'), ext100: o.includes('ext100'),
                extend: o.includes('extend'), ivadj: o.includes('ivadj'),
                ivEm: o.includes('ivem'), straddleEm: o.includes('stem'), base: o.includes('base'),
                anchor: emAnchor || 'close', mult: num(emMult, 1),
            };
            const st = window._gexLwChart;
            if (st && st.applyIndicators) st.applyIndicators();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-settings-sink", "children"),
        Input("scalp-set-merge", "value"),
        Input("scalp-set-levels", "value"),
        Input("scalp-set-expiry", "value"),
        Input("scalp-set-abs-total", "value"),
        Input("scalp-set-abs-ratio", "value"),
        Input("scalp-set-hvl-ratio", "value"),
        Input("scalp-set-hvl-delta", "value"),
        Input("scalp-set-of-window", "value"),
        Input("scalp-set-of-n", "value"),
        Input("scalp-set-of-mode", "value"),
        Input("scalp-set-of-opts", "value"),
        Input("scalp-set-em-anchor", "value"),
        Input("scalp-set-em-mult", "value"),
        Input("scalp-set-conf-gap", "value"),
        Input("scalp-set-conf-min", "value"),
        Input("scalp-set-conf-fams", "value"),
        Input("scalp-set-gex-signs", "value"),
    )

    # Bascule V1/V2 du bandeau (cf. commentaire sur scalp-banner-version dans
    # le layout) — DEUX callbacks, contrairement aux bascules d'indicateurs
    # ci-dessous : celles-ci sont purement client-side (elles ne font que
    # cacher/montrer une couche déjà dessinée), celle-ci doit changer quelle
    # FONCTION PYTHON calcule le bandeau (scalp_inputs vs
    # scalp_inputs_swing) — le clic doit donc atteindre le serveur via le
    # Store, pas juste togglé une classe CSS.
    app.clientside_callback(
        """
        function(n_clicks, current) {
            if (!n_clicks) { return window.dash_clientside.no_update; }
            return current === 'v1' ? 'v2' : 'v1';
        }
        """,
        Output("scalp-banner-version", "data"),
        Input("scalp-banner-version-toggle", "n_clicks"),
        State("scalp-banner-version", "data"),
        prevent_initial_call=True,
    )
    app.clientside_callback(
        """
        function(version) {
            const btn = document.getElementById('scalp-banner-version-toggle');
            if (!btn) { return window.dash_clientside.no_update; }
            const v = (version === 'v1') ? 'v1' : 'v2';
            btn.textContent = v.toUpperCase();
            btn.title = v === 'v2'
                ? 'Bandeau : V2 (swing H/L 60V) — cliquer pour basculer en V1 (fenêtre fixe 5 min, comme /scalpv1)'
                : 'Bandeau : V1 (fenêtre fixe 5 min, comme /scalpv1) — cliquer pour basculer en V2 (swing H/L 60V)';
            btn.classList.toggle('sc-draw-active', v === 'v2');
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-banner-version-toggle", "title", allow_duplicate=True),
        Input("scalp-banner-version", "data"),
        prevent_initial_call="initial_duplicate",
    )

    # Boutons de bascule des indicateurs (sc-ind-toolbar) — chacun flip son
    # propre flag dans window._gexIndicators, persiste, puis ré-applique
    # IMMÉDIATEMENT sur les dernières données reçues (state.lastData) sans
    # attendre le prochain cycle de rafraîchissement (~1s) : le retour
    # visuel au clic doit être instantané.
    for _ind_key, _ind_btn_id in (
        ("levels", "scalp-ind-levels-toggle"),
        ("confluence", "scalp-ind-confluence-toggle"),
        ("order_flow", "scalp-ind-orderflow-toggle"),
        ("gex_profile", "scalp-gexprofile-toggle"),
        ("markers", "scalp-ind-markers-toggle"),
        ("orderflow_profile", "scalp-ind-ofprofile-toggle"),
        ("orderflow_untested", "scalp-ind-untested-toggle"),
        ("absorptions", "scalp-ind-absorb-toggle"),
        ("expected_move", "scalp-ind-em-toggle"),
    ):
        app.clientside_callback(
            """
            function(n_clicks) {
                if (!n_clicks) { return window.dash_clientside.no_update; }
                const key = '""" + _ind_key + """';
                const btn = document.getElementById('""" + _ind_btn_id + """');
                window._gexIndicators = window._gexIndicators || {};
                const next = !window._gexIndicators[key];
                window._gexIndicators[key] = next;
                if (btn) btn.classList.toggle('sc-draw-active', next);
                try {
                    window.localStorage.setItem('gex-scalp-indicators',
                        JSON.stringify(window._gexIndicators));
                } catch (e) { /* tant pis, pas bloquant */ }
                if (window._gexLwChart && window._gexLwChart.applyIndicators) {
                    window._gexLwChart.applyIndicators();
                }
                return window.dash_clientside.no_update;
            }
            """,
            Output(_ind_btn_id, "title", allow_duplicate=True),
            Input(_ind_btn_id, "n_clicks"),
            prevent_initial_call=True,
        )

    # Recentrage sur le dernier prix (2026-10-05, demande explicite) —
    # re-déclenche exactement ce que fait fitContent() au tout premier
    # chargement (cf. commentaire sur le bouton dans le layout) : axe des
    # prix ET axe du temps repartent sur la vue complète des données déjà
    # chargées. `priceScale().applyOptions({autoScale:true})` d'abord : si
    # l'utilisateur a fait glisser l'axe des prix à la main, Lightweight
    # Charts le "verrouille" (autoScale coupé) et fitContent() seul ne le
    # redébloque pas.
    app.clientside_callback(
        """
        function(n_clicks) {
            if (!n_clicks) return window.dash_clientside.no_update;
            const st = window._gexLwChart;
            if (st && st.chart && st.series) {
                st.series.priceScale().applyOptions({autoScale: true});
                st.chart.timeScale().fitContent();
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-chart-recenter", "title", allow_duplicate=True),
        Input("scalp-chart-recenter", "n_clicks"),
        prevent_initial_call=True,
    )


    @app.callback(
        Output("symbol", "value", allow_duplicate=True),
        Input("url", "pathname"),
        State("symbol", "value"),
        prevent_initial_call="initial_duplicate",
    )
    def scalp_symbol(path, symbol):
        """Sur /scalp ou /scalpv1, seuls NQ et ES existent : un autre
        sous-jacent retombe sur NQ."""
        if (is_scalp_path(path) or mocpage.is_moc_path(path)) and symbol not in ("NQ", "ES"):
            return "NQ"
        raise PreventUpdate

    app.clientside_callback(
        "function(l) { window.localStorage.setItem('gex-lang', l); return window.dash_clientside.no_update; }",
        Output("lang-boot", "data"),
        Input("lang", "value"),
        prevent_initial_call=True,
    )

    # Disposition verticale /scalp v2 (cf. .sc-layout-toggle, style.css) :
    # restaure la préférence au chargement — serveur si identifié (Cloudflare
    # Access, cf. /api/v1/prefs), sinon localStorage (2026-10-04, piste 7
    # roadmap-scalp-v2). `window._gexPrefsReady` : UNE SEULE requête serveur
    # par page, partagée par les 3 préférences ci-dessous (idempotent —
    # `||=` ne relance pas le fetch si une autre de ces callbacks l'a déjà
    # déclenché, peu importe l'ordre d'exécution des callbacks Dash).
    app.clientside_callback(
        """
        async function(_) {
            window._gexPrefsReady = window._gexPrefsReady || fetch('/api/v1/prefs')
                .then(r => r.json())
                .then(d => { window._gexUserEmail = d.email; return d; })
                .catch(() => ({ email: null, prefs: {} }));
            const data = await window._gexPrefsReady;
            const fromServer = data.prefs['scalp-layout'];
            const vertical = fromServer != null ? fromServer === 'vertical'
                : window.localStorage.getItem('gex-scalp-layout') === 'vertical';
            if (vertical) document.body.classList.add('sc-layout-vertical');
            if (fromServer != null) window.localStorage.setItem('gex-scalp-layout', fromServer);
            return window.dash_clientside.no_update;
        }
        """,
        Output("sc-layout-toggle", "title"),
        Input("sc-layout-boot", "data"),
    )
    # Bascule au clic + persiste (localStorage TOUJOURS, serveur SI identifié)
    # — lit l'état actuel sur <body> plutôt que de suivre n_clicks
    # (pair/impair), robuste à un rechargement entre-temps. Répercute aussi
    # sur GridStack (colonne unique) si la grille existe déjà — sinon
    # grid-init la lira elle-même sur <body> à sa propre création (ordre des
    # deux callbacks non garanti au chargement, cf. commentaire plus bas).
    app.clientside_callback(
        """
        function(n_clicks) {
            if (!n_clicks) { return window.dash_clientside.no_update; }
            const vertical = document.body.classList.toggle('sc-layout-vertical');
            const value = vertical ? 'vertical' : 'horizontal';
            window.localStorage.setItem('gex-scalp-layout', value);
            if (window._gexGrid) window._gexGrid.column(vertical ? 1 : 12);
            if (window._gexUserEmail) {
                fetch('/api/v1/prefs', { method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ key: 'scalp-layout', value: value }) }).catch(() => {});
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("sc-layout-toggle", "title", allow_duplicate=True),
        Input("sc-layout-toggle", "n_clicks"),
        prevent_initial_call=True,
    )

    # Ergonomie/concentration /scalp v2 : restaure au chargement (serveur si
    # identifié, sinon localStorage — même principe que la disposition
    # verticale ci-dessus)...
    app.clientside_callback(
        """
        async function(_) {
            window._gexPrefsReady = window._gexPrefsReady || fetch('/api/v1/prefs')
                .then(r => r.json())
                .then(d => { window._gexUserEmail = d.email; return d; })
                .catch(() => ({ email: null, prefs: {} }));
            const data = await window._gexPrefsReady;
            let saved = data.prefs['scalp-ergo'];
            // Tout visible par défaut (2026-10-08). La mesure d'urgence du 06
            // masquait tout sauf le bandeau, et ce défaut a été ENREGISTRÉ
            // comme préférence de chaque visiteur (localStorage + serveur) :
            // une préférence identique à ce masque d'urgence est donc remise
            // à zéro une fois par navigateur (marqueur gex-scalp-ergo-v2) ;
            // tout autre choix de l'utilisateur est respecté.
            const EMERGENCY = ["hide_hedge_chart", "hide_ladder", "hide_price_chart", "hide_tape"];
            if (saved == null) {
                try {
                    const raw = window.localStorage.getItem('gex-scalp-ergo');
                    saved = raw == null ? [] : JSON.parse(raw);
                } catch (e) { saved = []; }
            }
            let migrated = false;
            try { migrated = window.localStorage.getItem('gex-scalp-ergo-v2') === '1'; } catch (e) {}
            if (!migrated) {
                const same = Array.isArray(saved) && saved.length === EMERGENCY.length
                    && saved.slice().sort().every((v, i) => v === EMERGENCY[i]);
                if (same) saved = [];
                try { window.localStorage.setItem('gex-scalp-ergo-v2', '1'); } catch (e) {}
            }
            try { window.localStorage.setItem('gex-scalp-ergo', JSON.stringify(saved)); } catch (e) {}
            return saved;
        }
        """,
        Output("sc-ergo-options", "value"),
        Input("sc-ergo-boot", "data"),
    )
    # ...applique les classes body + masque/affiche les 4 WIDGETS GridStack
    # concernés via grid.removeWidget()/addWidget() (jamais display:none sur
    # un .grid-stack-item — ça laisserait un trou dans la grille, cf.
    # commentaire sur .sc-gridstack dans style.css) + persiste à chaque
    # changement. `window._gexGridVisible`/`window._gexHiddenWidgets` :
    # état partagé avec grid-init (plus bas) pour les deux ordres de
    # chargement possibles (grille créée avant ou après ce callback).
    app.clientside_callback(
        """
        function(values) {
            values = values || [];
            const hideFlag = {
                ladder: values.includes('hide_ladder'),
                chart: values.includes('hide_price_chart'),
                hedge: values.includes('hide_hedge_chart'),
                prints: values.includes('hide_tape'),
            };
            const keywordsOnly = values.includes('keywords_only');
            document.body.classList.toggle('sc-keywords-only', keywordsOnly);
            const hiddenIds = Object.keys(hideFlag).filter(
                id => hideFlag[id] || keywordsOnly);
            window._gexHiddenWidgets = hiddenIds;
            const grid = window._gexGrid;
            if (grid) {
                window._gexGridVisible = window._gexGridVisible
                    || { ladder: true, chart: true, hedge: true, prints: true };
                Object.keys(hideFlag).forEach(function(id) {
                    const el = window._gexGridWidgets && window._gexGridWidgets[id];
                    if (!el) return;
                    const shouldShow = !(hideFlag[id] || keywordsOnly);
                    if (shouldShow !== window._gexGridVisible[id]) {
                        // GridStack v11+ : addWidget() ne prend plus un
                        // HTMLElement déjà existant (il crée un NOUVEL
                        // élément) — makeWidget() re-rattache l'élément
                        // déjà présent dans le DOM, exactement notre cas
                        // (bug vu en direct le 2026-10-04, warning console).
                        if (shouldShow) {
                            grid.makeWidget(el);
                            el.style.display = '';
                        } else {
                            grid.removeWidget(el, false);
                            // removeWidget(el, false) détache le widget de
                            // GridStack (ne gère plus sa position/taille)
                            // mais NE LE CACHE PAS visuellement — l'élément
                            // reste dans le DOM à sa dernière position tant
                            // que rien ne lui met display:none (bug repéré
                            // en direct le 2026-10-05 : les cases "Masquer…"
                            // se cochaient, l'état interne changeait bien,
                            // mais rien ne disparaissait à l'écran).
                            el.style.display = 'none';
                        }
                        window._gexGridVisible[id] = shouldShow;
                    }
                });
            }
            window.localStorage.setItem('gex-scalp-ergo', JSON.stringify(values));
            if (window._gexUserEmail) {
                fetch('/api/v1/prefs', { method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ key: 'scalp-ergo', value: values }) }).catch(() => {});
            }
            return window.dash_clientside.no_update;
        }
        """,
        Output("sc-ergo-options", "title"),
        Input("sc-ergo-options", "value"),
    )

    # Widgets déplaçables/redimensionnables (GridStack.js, 2026-10-04) —
    # remplace les anciens dropdowns "Ordre" 1-4. Crée la grille UNE fois
    # (window._gexGrid, persiste entre les cycles comme window._gexLwChart),
    # applique la disposition sauvegardée (serveur si identifié, sinon
    # localStorage), puis persiste à chaque glisser/redimensionner
    # (évènement 'change' de GridStack, pas en continu pendant le geste).
    app.clientside_callback(
        """
        async function(_) {
            if (!window.GridStack) return window.dash_clientside.no_update;
            const el = document.querySelector('.sc-gridstack');
            if (!el || window._gexGrid) return window.dash_clientside.no_update;
            // GridStack lit gs-x/y/w/h SANS préfixe sur chaque
            // .grid-stack-item au moment de l'init — Dash, côté Python,
            // n'autorise que data-gs-id (data-* seulement) sur ces
            // conteneurs, d'où la traduction ici + la position par défaut
            // (première visite, avant toute disposition sauvegardée).
            const DEFAULTS = {
                ladder: { x: 0, y: 0, w: 4, h: 6 }, chart: { x: 4, y: 0, w: 8, h: 6 },
                prints: { x: 0, y: 6, w: 4, h: 5 }, hedge: { x: 4, y: 6, w: 8, h: 5 },
            };
            el.querySelectorAll('.grid-stack-item').forEach(function(item) {
                const id = item.getAttribute('data-gs-id');
                item.setAttribute('gs-id', id);
                const d = DEFAULTS[id];
                if (d) {
                    item.setAttribute('gs-x', d.x); item.setAttribute('gs-y', d.y);
                    item.setAttribute('gs-w', d.w); item.setAttribute('gs-h', d.h);
                }
            });
            const vertical = document.body.classList.contains('sc-layout-vertical');
            const grid = GridStack.init({
                cellHeight: 70, margin: 8, float: true,
                handle: '.sc-widget-handle', oneColumnSize: 900,
                column: vertical ? 1 : 12,
            }, el);
            window._gexGrid = grid;
            window._gexGridWidgets = {};
            el.querySelectorAll('.grid-stack-item').forEach(function(item) {
                window._gexGridWidgets[item.getAttribute('gs-id')] = item;
            });
            // Masquage déjà demandé (cases à cocher) avant que la grille existe ?
            window._gexGridVisible = window._gexGridVisible
                || { ladder: true, chart: true, hedge: true, prints: true };
            (window._gexHiddenWidgets || []).forEach(function(id) {
                const w = window._gexGridWidgets[id];
                if (w && window._gexGridVisible[id]) {
                    grid.removeWidget(w, false);
                    w.style.display = 'none';  // cf. commentaire sur le callback sc-ergo-options
                    window._gexGridVisible[id] = false;
                }
            });
            // Disposition sauvegardée (positions/tailles des 4 widgets).
            window._gexPrefsReady = window._gexPrefsReady || fetch('/api/v1/prefs')
                .then(r => r.json())
                .then(d => { window._gexUserEmail = d.email; return d; })
                .catch(() => ({ email: null, prefs: {} }));
            const data = await window._gexPrefsReady;
            let layout = data.prefs['scalp-grid'];
            if (layout == null) {
                try { layout = JSON.parse(window.localStorage.getItem('gex-scalp-grid') || 'null'); }
                catch (e) { layout = null; }
            } else {
                window.localStorage.setItem('gex-scalp-grid', JSON.stringify(layout));
            }
            if (layout) grid.load(layout);
            grid.on('change', function() {
                const saved = grid.save(false);
                window.localStorage.setItem('gex-scalp-grid', JSON.stringify(saved));
                if (window._gexUserEmail) {
                    fetch('/api/v1/prefs', { method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ key: 'scalp-grid', value: saved }) }).catch(function() {});
                }
            });
            return window.dash_clientside.no_update;
        }
        """,
        Output("sc-layout-toggle", "title", allow_duplicate=True),
        Input("sc-grid-boot", "data"),
        prevent_initial_call="initial_duplicate",
    )

    # Ticker de prix /scalp : REÇOIT, AFFICHE, rien d'autre ne se met à jour, et
    # rien n'interroge personne — EventSource (Server-Sent Events) ouvre une
    # connexion UNE FOIS, le serveur écrit dessus dès qu'un nouveau prix arrive
    # (cf. gex/api.py `_last_trade_stream`, alimenté depuis TickCapture via
    # capturebus). Pas de dcc.Interval, pas de fetch répété : un vrai flux
    # poussé jusqu'au navigateur, tick-accurate. N'ouvre une connexion que sur
    # /scalp, et seulement pour NQ/ES ; ferme proprement l'ancienne avant d'en
    # ouvrir une nouvelle pour ne jamais en accumuler (changement de symbole,
    # de page, ou rechargement du bloc Python qui réinitialise le span).
    app.clientside_callback(
        """
        function(symbol, path) {
            if (window._scStream) { window._scStream.close(); window._scStream = null; }
            if (window._scStreamTimer) { clearTimeout(window._scStreamTimer); window._scStreamTimer = null; }
            if (!(path || '/').startsWith('/scalp') || !['NQ', 'ES'].includes(symbol)) {
                return window.dash_clientside.no_update;
            }
            // Le navigateur reconnecte un EventSource tout seul par défaut (spec
            // SSE), sans limite de tentatives, dès que le flux se ferme pour
            // n'importe quelle raison (channel_timeout waitress atteint sous
            // contention, erreur réseau passagère...). Sous charge serveur, ça
            // peut amplifier une coupure ponctuelle en rafale de connexions qui
            // aggrave la contention à l'origine de la coupure (cf. passation
            // fuite de threads 2026-10-05). On reprend la main : fermeture
            // explicite + reconnexion à délai croissant borné (3s -> 30s max),
            // annulée si ce flux a été remplacé entre-temps (changement de
            // symbole/page, qui invalide `token`).
            const token = {};
            window._scStreamToken = token;
            const state = {delay: 3000};
            const connect = function() {
                const es = new EventSource(`/api/v1/${symbol}/stream`);
                window._scStream = es;
                es.onmessage = function(ev) {
                    state.delay = 3000;  // flux à nouveau sain : on revient au délai de base
                    const el = document.getElementById('sc-live-price');
                    if (!el) return;
                    const px = parseFloat(ev.data);
                    if (isNaN(px)) return;
                    // même format que le rendu Python (f"{spot:,.2f}") : virgule des
                    // milliers, point décimal — sinon le format alterne visuellement
                    // entre les deux sources (JS vs Python), un clignotement de plus.
                    el.textContent = px.toLocaleString('en-US',
                        {minimumFractionDigits: 2, maximumFractionDigits: 2});
                };
                es.onerror = function() {
                    es.close();
                    // remplacé depuis (changement de symbole/page) OU cet `es`
                    // n'est déjà plus le flux courant (une reconnexion plus
                    // récente a pris le relais) — sans ce 2e test, plusieurs
                    // chaînes de reconnexion orphelines peuvent se chevaucher
                    // indéfiniment après plusieurs échecs rapprochés (ex.
                    // plusieurs redémarrages serveur de suite), chacune
                    // ouvrant sa propre connexion sans jamais s'annuler — bug
                    // trouvé en direct le 2026-10-05 (70+ connexions pour 3
                    // utilisateurs réels après une série de redémarrages).
                    if (window._scStreamToken !== token || window._scStream !== es) return;
                    window._scStreamTimer = setTimeout(connect, state.delay + Math.random() * 2000);
                    state.delay = Math.min(state.delay * 2, 30000);
                };
            };
            connect();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-stream-sink", "className"),
        Input("symbol", "value"),
        Input("url", "pathname"),
    )

    # Flux SSE des indicateurs /scalp v2 (2026-10-04) — demande explicite :
    # "un moteur qui les calcule et remplit un fichier de données qui est
    # ensuite envoyé à tous les onglets qui le demande". Même principe que
    # le ticker de prix ci-dessus : une connexion EventSource, le serveur
    # pousse dès que le moteur planifié (_refresh_scalp_indicators,
    # gex/app.py) a rafraîchi le cache — plus jamais de polling ~1s par
    # onglet pour niveaux/confluence/order-flow/profils (PARTAGÉS entre
    # tous les traders sur ce symbole). Les bougies (par TF, propres à
    # chaque onglet) restent sur le canal Dash existant, pas concernées ici.
    # Scopé à /scalp EXACT (pas /scalpv1) : window._gexLwChart/
    # applyIndicators n'existent que là.
    app.clientside_callback(
        """
        function(symbol, path, lang, bannerVersion) {
            if (window._scIndStream) { window._scIndStream.close(); window._scIndStream = null; }
            if (window._scIndStreamTimer) { clearTimeout(window._scIndStreamTimer); window._scIndStreamTimer = null; }
            const isScalpV2 = (path || '/') === '/scalp' || (path || '/').startsWith('/scalp/');
            if (!isScalpV2 || !['NQ', 'ES'].includes(symbol)) {
                return window.dash_clientside.no_update;
            }
            // Même garde-fou que le ticker de prix ci-dessus : reconnexion à
            // délai croissant borné plutôt que la reconnexion native illimitée
            // du navigateur, pour ne pas amplifier une coupure sous contention.
            const token = {};
            window._scIndStreamToken = token;
            const state = {delay: 3000};
            // swing=True seulement en V2 (même règle que refresh_scalp côté Python)
            const swing = (bannerVersion || 'v2') !== 'v1' ? '1' : '0';
            const connect = function() {
                const es = new EventSource(
                    `/api/v1/${symbol}/scalp-indicators-stream?lang=${lang || 'fr'}&swing=${swing}`);
                window._scIndStream = es;
                es.onmessage = function(ev) {
                    state.delay = 3000;
                    let snap;
                    try { snap = JSON.parse(ev.data); } catch (e) { return; }
                    // Mesure d'urgence 2026-10-05 : le bandeau (scalp-banner)
                    // est poussé par CE flux (aucun sondage à la seconde,
                    // cf. refresh_scalp) plutôt que recalculé par Dash.
                    if (snap.banner) {
                        window.dash_clientside.set_props('scalp-banner', {children: snap.banner});
                    }
                    const st = window._gexLwChart;
                    if (!st) return;  // graphique pas encore créé : le prochain cycle Dash suffira
                    st.lastData = Object.assign({}, st.lastData, snap);
                    st.applyIndicators();
                };
                es.onerror = function() {
                    es.close();
                    // cf. commentaire détaillé sur le flux prix (gex/api.py) :
                    // le 2e test (es courant ?) évite des chaînes de
                    // reconnexion orphelines après plusieurs échecs rapprochés.
                    if (window._scIndStreamToken !== token || window._scIndStream !== es) return;
                    window._scIndStreamTimer = setTimeout(connect, state.delay + Math.random() * 2000);
                    state.delay = Math.min(state.delay * 2, 30000);
                };
            };
            connect();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-stream-sink", "className", allow_duplicate=True),
        Input("symbol", "value"),
        Input("url", "pathname"),
        Input("lang", "value"),
        Input("scalp-banner-version", "data"),
        prevent_initial_call="initial_duplicate",
    )

    @app.callback(
        [Output("bucket", "options"), Output("majors", "options"),
         Output("flow-day-label", "children"), Output("flow-today", "children"),
         Output("footer", "children"), Output("unit", "options"),
         Output("app-title", "children"),
         Output("lbl-bucket", "children"), Output("lbl-window", "children"),
         Output("unit", "value"),
         Output("lbl-gflow-series", "children"), Output("gflow-series", "options"),
         Output("lbl-tape-series", "children"), Output("tape-series", "options"),
         Output("tape-note", "children"),
         Output("heat-levels-label", "children"), Output("heat-levels", "options"),
         Output("tape-hint", "children"), Output("lbl-tape-size", "children"),
         Output("tape-min-size", "options"), Output("tape-combos", "options")],
        [Input("lang", "value"), Input("symbol", "value")],
    )
    def apply_lang(lang, symbol):
        bucket_opts = [{"label": t(lang, BUCKET_KEYS[b]), "value": b} for b in EXPIRY_BUCKETS]
        majors_opts = [{"label": t(lang, "majors_only"), "value": "on"}]
        gflow_series_opts = [{"label": t(lang, "legend_gcalls"), "value": "calls"},
                             {"label": t(lang, "legend_gputs"), "value": "puts"},
                             {"label": t(lang, "legend_gnet"), "value": "net"}]
        tape_series_opts = [{"label": t(lang, "legend_tape_net"), "value": "net"},
                            {"label": t(lang, "legend_tape_calls"), "value": "calls"},
                            {"label": t(lang, "legend_tape_puts"), "value": "puts"}]
        heat_levels_opts = [{"label": "Gamma Flip", "value": "zero_gamma"},
                           {"label": "HVL", "value": "hvl"},
                           {"label": t(lang, "heat_lvl_call_wall"), "value": "call_wall"},
                           {"label": t(lang, "heat_lvl_put_support"), "value": "put_support"},
                           {"label": "1D Min/Max", "value": "d1"},
                           {"label": t(lang, "heat_levels_gex_walls"), "value": "gex_walls"}]
        # échelles : le sous-jacent natif, puis les deux futures (la
        # transposition croisée SPX→NQ est le cas d'usage visé). Pour NQ/ES
        # eux-mêmes (chaîne native, pas transposée), la question ne se pose
        # pas : ce sont déjà les futures, un seul choix a du sens.
        if symbol in ("NQ", "ES"):
            opts = [{"label": t(lang, "unit_futures"), "value": symbol}]
        else:
            native_label = (t(lang, "unit_index")
                            if UNDERLYINGS[symbol].future else symbol)
            opts = [{"label": native_label, "value": symbol},
                    {"label": "ES", "value": "ES"},
                    {"label": "NQ", "value": "NQ"}]
        # seuils de taille : Tout, puis des paliers qui isolent progressivement
        # les blocs. En contrats — la même unité que la colonne « taille ».
        tape_size_opts = [{"label": t(lang, "tape_size_all"), "value": 0},
                          {"label": "≥ 10", "value": 10},
                          {"label": "≥ 50", "value": 50},
                          {"label": "≥ 100", "value": 100}]
        tape_combos_opts = [{"label": t(lang, "tape_show_combos"), "value": "combos"}]
        return (bucket_opts, majors_opts, t(lang, "flow_day_label"),
                t(lang, "last_session"), t(lang, "footer_rt" if credentials_present() else "footer"), opts,
                t(lang, "app_title"),
                t(lang, "lbl_expiry"), t(lang, "lbl_window"), symbol,
                t(lang, "gflow_series_label"), gflow_series_opts,
                t(lang, "tape_series_label"), tape_series_opts,
                t(lang, "tape_note"),
                t(lang, "heat_levels_label"), heat_levels_opts,
                t(lang, "tape_hint"), t(lang, "tape_size_label"),
                tape_size_opts, tape_combos_opts)

    @app.callback(
        [Output("brand-sub", "children"), Output("rt-badge", "style"),
         Output("rt-badge", "className"), Output("rt-badge", "title"),
         Output("rt-label", "children"),
         Output("tt-connect", "style"), Output("tt-connect", "children"),
         Output("tt-connect", "title")],
        [Input("rt-tick", "n_intervals"), Input("lang", "value")],
    )
    def rt_status(_, lang):
        """Provenance du spot affiché, et pastille d'état du flux temps réel.

        Le badge reste masqué sur une installation sans identifiants courtier :
        inutile d'exposer un voyant rouge permanent pour une fonction que
        l'utilisateur n'a pas demandée.
        """
        # Bouton de connexion : proposé tant que le compte n'est pas
        # utilisable, caché dès qu'il l'est.
        etat_tt, detail_tt = connection_status()
        if etat_tt == "connecte":
            bouton = ({"display": "none"}, "", "")
        elif etat_tt == "deconnecte":
            bouton = ({}, t(lang, "tt_connect"), detail_tt)
        else:
            # identifiants d'application absents : rien à autoriser encore,
            # on affiche l'info sans lien cliquable trompeur
            bouton = ({"display": "none"}, "", detail_tt)

        state, detail = QUOTES.status(market_open=market_is_open())
        if state == "off":
            return (t(lang, "brand_sub"), {"display": "none"},
                    "rt-badge", "", "", *bouton)
        key = {"connected": "rt_connected", "degraded": "rt_degraded"}.get(
            state, "rt_disconnected")
        tip = t(lang, key) + (f" ({detail})" if detail else "")
        # le sous-titre ne promet le temps réel que si le flux le tient
        sub = t(lang, "brand_sub_rt" if state == "connected" else "brand_sub")
        return (sub, {}, f"rt-badge rt-{state}", tip, "dxFeed", *bouton)

    @app.callback(
        [Output("native-banner", "children"), Output("native-banner", "style"),
         Output("native-overlay", "children"), Output("native-overlay", "style"),
         Output("native-alt", "data")],
        [Input("symbol", "value"), Input("lang", "value")],
    )
    def native_notice(symbol, lang):
        """NQ/ES n'existent QUE via dxFeed (pas de repli CBOE pour des options
        sur futures) : sans identifiants, STATE ne sera JAMAIS peuplé pour ces
        deux-là — contrairement à un pull CBOE en échec, qui finit par
        aboutir. Le message doit donc dire "il manque des identifiants", pas
        laisser croire à une collecte en cours qui n'arrivera jamais.

        Exception : si le repli public (PUBLIC_QUOTES) donne déjà un spot
        délayé pour ce symbole, il y a quelque chose à montrer — pas la peine
        de rediriger vers l'alternative transposée (NDX/SPY), la tuile spot
        délayé de build_cards suffit."""
        hidden = {"display": "none"}
        if symbol not in ("NQ", "ES") or credentials_present() or PUBLIC_QUOTES.price(symbol):
            return None, hidden, None, hidden, None
        alt = "NDX" if symbol == "NQ" else "SPY"
        banner = [
            html.Span(t(lang, "native_banner", sym=symbol)),
            html.A(t(lang, "native_more_info"), href="/assets/faq.html#realtime",
                  target="_blank"),
        ]
        overlay = html.Div([
            html.H3(t(lang, "native_overlay_title", sym=symbol)),
            html.P(t(lang, "native_overlay_body", sym=symbol, alt=alt)),
            html.A(t(lang, "native_overlay_link"), href="/assets/faq.html#realtime",
                  target="_blank", style={"display": "block", "marginBottom": "14px"}),
            html.Button(t(lang, "native_overlay_ok", alt=alt),
                       id="native-overlay-ok", n_clicks=0, className="btn"),
        ], className="native-overlay-card")
        return banner, {}, overlay, {}, alt

    @app.callback(
        Output("symbol", "value"),
        Input("native-overlay-ok", "n_clicks"),
        State("native-alt", "data"),
        prevent_initial_call=True,
    )
    def native_overlay_dismiss(n_clicks, alt):
        if not n_clicks or not alt:
            raise PreventUpdate
        return alt

    @app.callback(
        [Output("cards", "children"), Output("regime-banner", "children"),
         Output("pc-gauge", "children")],
        [Input("rt-tick", "n_intervals"), Input("symbol", "value"),
         Input("lang", "value"), Input("unit", "value"), Input("chain-ver", "data")],
        State("url", "pathname"),
    )
    @broadcast.shared(ttl=2.0, skip=(0,))
    def refresh_cards(_, symbol, lang, unit, ver=None, path=None):
        """Tuiles au rythme du flux (5 s) et non des pulls (60 s).

        Le GEX net y est recalculé au spot courant : c'est la valeur qui dit
        si le marché est amorti ou amplifié, et elle se périme en quelques
        minutes. Le recalcul porte sur un seul point de spot, donc son coût
        est négligeable devant la grille de 161 points du Gamma Flip.
        """
        p = path or "/"
        if p.startswith("/scalp") or p.startswith("/moc"):
            raise PreventUpdate            # tuiles masquées sur ces pages
        xf, _, _ = _transform_for(symbol, unit)
        return (build_cards(symbol, lang, xf, scale=unit), regime_banner(symbol, lang),
                pc_gauge(symbol, lang))

    @app.callback(
        [Output("levels", "children"), Output("gex-strike", "figure"),
         Output("dex-strike", "figure"),
         Output("smile", "figure"), Output("tv-copy", "content"),
         Output("tv-copy", "title")],
        [Input("chain-ver", "data"), Input("symbol", "value"),
         Input("bucket", "value"), Input("window", "value"),
         Input("majors", "value"),
         Input("lang", "value"), Input("unit", "value")],
    )
    # recalcul à chaque nouvelle version de la chaîne (cf. « chain-ver ») ; la
    # version fait partie de la clé : un calcul par version pour tous les onglets
    @broadcast.shared(ttl=10.0, skip=())
    def refresh(_, symbol, bucket, window, majors, lang, unit):
        # Flux, gamma flow, tape, historique GEX et spot vs zero gamma : graphiques
        # Lightweight Charts poussés en SSE (LW_CHARTS, cf. lw-streams plus bas).
        st = chain_state(symbol)
        with STATE.lock:
            df = st.enriched
            snap = st.snapshot
            summary = st.summary
        bucket_label = t(lang, BUCKET_KEYS[bucket])
        if df is None or snap is None:
            wait = t(lang, "waiting_native" if symbol in ("NQ", "ES") else "waiting_first_pull")
            return (
                levels_strip(None, lang),

                empty_fig(wait, guided(t(lang, "gex_title", bucket=bucket_label), "gex_strike")),
                empty_fig(wait, guided(t(lang, "dex_title", bucket=bucket_label), "dex_strike")),
                empty_fig(wait, t(lang, "smile_title")),
                "", t(lang, "tv_copy_title", scale=unit),
            )
        today = datetime.now(ET).date()
        sel = metrics.select_bucket(df, bucket, today)
        zg = summary.zero_gamma if summary else None

        # uirevision : tant que la révision ne change pas, Plotly conserve le
        # zoom/pan de l'utilisateur à travers les refresh de dcc.Interval.
        def _pin(fig, rev):
            fig.update_layout(uirevision=rev)
            return fig

        # transposition vers l'échelle d'affichage (voir gex/scales.py)
        xf, ratio, mode = _transform_for(symbol, unit)
        note = _scale_note(lang, symbol, unit, ratio, mode)
        rev = f"{symbol}-{bucket}-{window}-{unit}"
        ref = ref_spot(symbol, snap.spot)
        # Le côté où chercher résistance et support suit le prix, la nuit
        # compris (cf. side_spot, 09/12/2026).
        side_px = side_spot(symbol, snap.spot)
        # Source UNIQUE des niveaux (cf. metrics.compute_levels) : murs classés au
        # spot structurel (clôture veille), côté au spot live, périmètre = bucket.
        _res = metrics.compute_levels(df, ref, side_px, bucket=bucket)
        levels = _res["levels"]
        if majors and not levels.empty:
            # ne garde que les murs pesant au moins 25 % du plus fort
            levels = levels[levels["gex"].abs() >= 0.25 * levels["gex"].abs().max()]
        hvl = metrics.zero_gamma(df, snap.spot, weight_col="volume")
        keys = _res["keys"]
        return (
            levels_strip(levels, lang, hvl, zg, xf, note, keys),
            _pin(exposure_fig(sel, snap.spot, zg, "gex",
                              guided(t(lang, "gex_title", bucket=bucket_label), "gex_strike"), lang,
                              levels=levels, hvl=hvl, window=window, xf=xf,
                              keys=keys), rev),
            _pin(exposure_fig(sel, snap.spot, zg, "dex",
                              guided(t(lang, "dex_title", bucket=bucket_label), "dex_strike"), lang,
                              hvl=hvl, window=window, xf=xf, keys=keys,
                              level_set="regime"), rev),
            _pin(smile_fig(sel, snap.spot, lang), rev),
            tv_levels_string(levels, hvl, zg, keys, xf),
            t(lang, "tv_copy_title", scale=unit),
        )

    @app.callback(
        [Output(f"pane-{v}", "style") for v in TABS] +
        [Output(f"tabh-{v}", "label") for v in TABS],
        [Input("tab", "value"), Input("lang", "value")],
    )
    def switch_tab(tab, lang):
        styles = [{"display": "block"} if v == tab else {"display": "none"} for v in TABS]
        labels = [t(lang, f"tab_{v}") for v in TABS]
        return styles + labels

    @app.callback(
        [Output("profile", "figure"), Output("profile-exp", "figure"),
         Output("profile-hint", "children")],
        [Input("chain-ver", "data"), Input("tab", "value"), Input("symbol", "value"),
         Input("window", "value"), Input("lang", "value"), Input("unit", "value")],
    )
    @broadcast.shared(ttl=10.0, skip=())
    def refresh_profile(_, tab, symbol, window, lang, unit):
        if tab != "profile":   # onglet masqué : rien à recalculer
            raise PreventUpdate
        st = chain_state(symbol)
        with STATE.lock:
            df, snap, summary = st.enriched, st.snapshot, st.summary
        if df is None or snap is None:
            e = empty_fig(t(lang, "waiting_first_pull"), t(lang, "profile_title"))
            return e, e, t(lang, "profile_hint")
        xf, _, _ = _transform_for(symbol, unit)
        zg = summary.zero_gamma if summary else None
        # fenêtre élargie : la courbe n'a d'intérêt que si elle montre le flip
        w = max(window, 0.06)
        return (profile_fig(df, snap.spot, zg, lang, w, xf),
                profile_by_expiry_fig(df, snap.spot, lang, w, xf),
                t(lang, "profile_hint"))

    @app.callback(
        [Output("vex", "figure"), Output("cex", "figure"),
         Output("g2-cards", "children"), Output("g2-hint", "children")],
        [Input("chain-ver", "data"), Input("tab", "value"), Input("symbol", "value"),
         Input("bucket", "value"), Input("window", "value"),
         Input("lang", "value"), Input("unit", "value")],
    )
    @broadcast.shared(ttl=10.0, skip=())
    def refresh_greeks2(_, tab, symbol, bucket, window, lang, unit):
        if tab != "greeks2":
            raise PreventUpdate
        st = chain_state(symbol)
        with STATE.lock:
            df, snap, summary = st.enriched, st.snapshot, st.summary
        if df is None or snap is None:
            e = empty_fig(t(lang, "waiting_first_pull"))
            return e, e, [], t(lang, "vex_hint")
        xf, _, _ = _transform_for(symbol, unit)
        today = datetime.now(ET).date()
        sel = metrics.add_second_order(metrics.select_bucket(df, bucket, today), snap.spot)
        cards = [
            card(t(lang, "vex_card"), f"{sel['vex'].sum() / 1e9:+.2f} $Bn",
                 t(lang, "vex_title").split("(")[-1].rstrip(")")),
            card(t(lang, "cex_card"), f"{sel['cex'].sum() / 1e9:+.2f} $Bn",
                 t(lang, "cex_title").split("(")[-1].rstrip(")")),
        ]
        return (second_order_fig(sel, snap.spot, "vex", guided(t(lang, "vex_title"), "vex"), window, xf),
                second_order_fig(sel, snap.spot, "cex", guided(t(lang, "cex_title"), "cex"), window, xf),
                cards, t(lang, "vex_hint"))

    @app.callback(
        [Output("heat-day", "options"), Output("heat-day", "value"),
         Output("heat-day-label", "children")],
        [Input("symbol", "value"), Input("lang", "value"), Input("tab", "value")],
        State("heat-day", "value"),
    )
    def heat_days(symbol, lang, tab, current):
        days = store.snapshot_days(symbol)
        today = datetime.now(ET).strftime("%Y-%m-%d")
        # "Aujourd'hui" n'a pas forcément de snapshot écrit sur disque (pull
        # complet seulement 2x/jour en semaine + dimanche soir, cf.
        # start_scheduler) — pourtant `_chain_for_day` bascule déjà sur
        # l'état vivant (STATE, mis à jour en continu) pour ce jour-là, plus
        # frais que n'importe quel snapshot. Sans l'ajouter ici, le
        # sélecteur ne le proposait jamais et retombait sur le dernier
        # snapshot ÉCRIT (ex. vendredi un dimanche soir), alors que les
        # données elles-mêmes étaient déjà à jour partout ailleurs sur le
        # dashboard (demande explicite de l'utilisateur, 2026-10-05 :
        # "c'est une heatmap pas une photo figée").
        if today not in days:
            days = sorted(days + [today])
        opts = [{"label": d, "value": d} for d in reversed(days)]
        # conserve le choix de l'utilisateur s'il reste valide après un
        # changement de sous-jacent, sinon bascule sur AUJOURD'HUI (toujours
        # valide désormais, et le plus frais) plutôt que le dernier snapshot
        value = current if current in days else today
        return opts, value, t(lang, "heat_day_label")

    # Heatmap : graphique Lightweight Charts (bougies + profil de gamma par
    # strike, comme /scalp v2) poussé en SSE — cf. heatmap_spec et lw-streams.
    @app.callback(Output("heat-hint", "children"), Input("lang", "value"))
    def heat_hint(lang):
        return t(lang, "heat_hint")

    @app.callback(
        [Output("oi-change", "figure"), Output("pos-hint", "children")],
        [Input("tick", "n_intervals"), Input("tab", "value"), Input("symbol", "value"),
         Input("window", "value"), Input("lang", "value"), Input("unit", "value")],
    )
    @broadcast.shared(ttl=10.0, skip=(0,))
    def refresh_positioning(_, tab, symbol, window, lang, unit):
        if tab != "pos":
            raise PreventUpdate
        st = chain_state(symbol)
        with STATE.lock:
            df, snap, summary = st.enriched, st.snapshot, st.summary
        if df is None or snap is None:
            return empty_fig(t(lang, "waiting_first_pull")), t(lang, "pos_hint")
        xf, _, _ = _transform_for(symbol, unit)
        today = datetime.now(ET).strftime("%Y-%m-%d")
        prev = store.load_previous_snapshot(symbol, today)
        if prev is None:
            return (empty_fig(t(lang, "pos_no_prev"), t(lang, "pos_title", day="—")),
                    t(lang, "pos_hint"))
        prev_day, prev_df = prev
        chg = metrics.oi_change(prev_df, df)
        return (oi_change_fig(chg, snap.spot, lang, prev_day, window, xf),
                t(lang, "pos_hint"))

    # Page scalp en temps réel PAR FLUX POUSSÉ (2026-10-08) : plus aucun
    # sondage à la seconde. Ce callback ne fait que le PREMIER rendu du
    # bandeau (chargement, changement de symbole/langue/version) ; ensuite :
    # - bandeau /scalp : flux /scalp-indicators-stream ;
    # - graphique /scalp : flux /chart-stream ;
    # - en-tête, niveaux, gros prints, couverture des dealers (et bandeau +
    #   prix Plotly sur /scalpv1) : flux /scalp-stream (scalp_panels_channel).
    @app.callback(
        Output("scalp-banner", "children"),
        [Input("url", "pathname"), Input("symbol", "value"), Input("lang", "value"),
         Input("scalp-banner-version", "data")],
    )
    @broadcast.shared(ttl=1.0, skip=())
    def refresh_scalp(path, symbol, lang, banner_version):
        if not is_scalp_path(path) or symbol not in ("NQ", "ES"):
            raise PreventUpdate
        sctx = scalp_context(symbol)
        if sctx is None:
            return html.Div(t(lang, "waiting_native"), className="hint")
        spot = _scalp_live_spot(symbol, sctx)
        absorb = scalp_absorption(symbol)
        # swing=True SEULEMENT sur /scalp exact : /scalpv1 ne doit jamais le
        # recevoir, quoi que vaille le store scalp-banner-version
        is_v2_banner = (path or "/") == "/scalp" and (banner_version or "v2") != "v1"
        return scalp_banner(symbol, sctx, spot, lang, absorb, swing=is_v2_banner,
                            edge=is_scalp_v2_page(path))

    # Flux des blocs (cf. commentaire ci-dessus) : une connexion par onglet,
    # rouverte quand un réglage change ; seuls les blocs dont la signature a
    # changé sont remplacés (pas de clignotement des blocs immobiles).
    app.clientside_callback(
        """
        function(symbol, path, lang, window_, minSize, ergo) {
            if (window._scPanels) { window._scPanels.close(); window._scPanels = null; }
            if (window._scPanelsTimer) { clearTimeout(window._scPanelsTimer); window._scPanelsTimer = null; }
            const p = path || '/';
            const v1 = p === '/scalpv1' || p.startsWith('/scalpv1/');
            const v2 = p === '/scalp' || p.startsWith('/scalp/');
            if (!(v1 || v2) || !['NQ', 'ES'].includes(symbol)) {
                return window.dash_clientside.no_update;
            }
            const hide = (ergo || []).filter(h => h.startsWith('hide_')).sort().join(',');
            const qs = new URLSearchParams({lang: lang || 'fr',
                window: window_ == null ? -1 : window_, min: minSize || 0,
                v1: v1 ? '1' : '0', hide: hide});
            const target = {head: ['scalp-head', 'children'], ladder: ['scalp-ladder', 'children'],
                            prints: ['scalp-prints', 'children'], banner: ['scalp-banner', 'children']};
            // graphiques Lightweight Charts (description, cf. gex/lwspec.py)
            const charts = {hedge: 'scalp-hedge', price: 'scalp-price'};
            const token = {};
            window._scPanelsToken = token;
            window._scPanelsSig = {};
            const state = {delay: 3000};
            const connect = function() {
                const es = new EventSource(`/api/v1/${symbol}/scalp-stream?${qs}`);
                window._scPanels = es;
                es.onmessage = function(ev) {
                    state.delay = 3000;
                    let m;
                    try { m = JSON.parse(ev.data); } catch (e) { return; }
                    const seen = window._scPanelsSig;
                    Object.keys(m.blocks || {}).forEach(function(k) {
                        if (!(target[k] || charts[k]) || seen[k] === m.sig[k]) return;
                        seen[k] = m.sig[k];
                        if (charts[k]) {
                            if (window.GexLW) window.GexLW.render(charts[k], m.blocks[k]);
                            return;
                        }
                        const prop = {};
                        prop[target[k][1]] = m.blocks[k];
                        window.dash_clientside.set_props(target[k][0], prop);
                    });
                };
                es.onerror = function() {
                    es.close();
                    if (window._scPanelsToken !== token || window._scPanels !== es) return;
                    window._scPanelsTimer = setTimeout(connect, state.delay + Math.random() * 2000);
                    state.delay = Math.min(state.delay * 2, 30000);
                };
            };
            connect();
            return window.dash_clientside.no_update;
        }
        """,
        Output("scalp-stream-sink", "title"),
        Input("symbol", "value"), Input("url", "pathname"), Input("lang", "value"),
        Input("scalp-window", "value"), Input("scalp-min", "value"),
        Input("sc-ergo-options", "value"),
    )

    # scalp-lw-data : migré du poll tape-tick vers un flux SSE poussé
    # (2026-10-05, ~10h ET lundi, urgence serveur en pleine séance — demande
    # explicite "on passe en SSE, pas de discussion"). L'ancien callback
    # (Input tape-tick) faisait une requête HTTP complète par onglet à
    # chaque cycle ; sous charge réelle ça s'ajoutait aux 4 autres
    # callbacks partageant tape-tick pour saturer le pool de threads
    # (200+ ESTABLISHED, file d'attente waitress 70+). La route Flask
    # `/api/v1/<symbol>/chart-stream` ci-dessous pousse les données,
    # `window.dash_clientside.set_props` (Dash 4.4+) réinjecte le payload
    # reçu dans le même Store `scalp-lw-data` — la grosse fonction cliente
    # qui construit/alimente le graphique (chart init, outils de dessin,
    # indicateurs) n'a PAS bougé, elle continue de réagir au même Store,
    # juste alimenté autrement.
    #
    # Couverture des dealers (scalp-hedge) : graphique Lightweight Charts
    # générique (gex-lw.js) alimenté par le flux /scalp-stream, sur /scalp
    # comme sur /scalpv1. L'ancienne carte LW dédiée (scalp-lw-hedge, qui
    # clignotait en Live en octobre) est supprimée.

    @app.callback(
        Output("tape-table", "children"),
        [Input("tape-tab-tick", "n_intervals"), Input("tab", "value"),
         Input("symbol", "value"), Input("tape-min-size", "value"),
         Input("tape-combos", "value"), Input("lang", "value")],
    )
    @broadcast.shared(ttl=1.0, skip=(0,))
    def refresh_tape(_, tab, symbol, min_size, combos, lang):
        # ne se recalcule que lorsque l'onglet est ouvert : inutile de
        # reconstruire 60 lignes toutes les 2 s en arrière-plan
        if tab != "tape":
            raise PreventUpdate
        return tape_table(symbol, lang, min_size=float(min_size or 0),
                          include_combos=bool(combos))

    @app.callback(
        [Output("flow-day", "options"), Output("flow-day", "value")],
        [Input("symbol", "value"), Input("tick", "n_intervals")],
        State("flow-day", "value"),
    )
    @broadcast.shared(ttl=10.0, skip=(1,))
    def update_flow_days(symbol, _, current):
        days = available_flow_days(symbol)
        opts = [{"label": d, "value": d} for d in days]
        # sur un tick, ne pas écraser la sélection de l'utilisateur ;
        # sur changement de sous-jacent (ou sélection invalide), dernier jour
        if ctx.triggered_id == "tick" and current in days:
            return opts, current
        return opts, (days[-1] if days else None)

    @app.callback(
        Output("flow-day", "value", allow_duplicate=True),
        Input("flow-today", "n_clicks"),
        State("symbol", "value"),
        prevent_initial_call=True,
    )
    def back_to_today(_, symbol):
        today = datetime.now(ET).strftime("%Y-%m-%d")
        days = available_flow_days(symbol)
        # le jour courant s'il a des flux, sinon le plus récent disponible
        return today if today in days else (days[-1] if days else None)

    register_api(app)

    # Version des callbacks : un onglet resté ouvert pendant une mise à jour
    # envoie l'ANCIENNE liste d'entrées de callbacks, que le serveur ne sait
    # plus lire (IndexError dans Dash, blocs figés). La page compare chaque
    # minute cette empreinte à celle de son chargement et se recharge seule si
    # elle a changé. Un simple redémarrage sans changement de code ne
    # recharge rien (même empreinte).
    @app.server.route("/api/v1/build")
    def _build_id():
        from flask import jsonify
        return jsonify({"build": callbacks_fingerprint(app)})

    app.clientside_callback(
        """
        function(n) {
            if (!n || n % 12 !== 1) { return window.dash_clientside.no_update; }
            fetch('/api/v1/build', {cache: 'no-store'}).then(r => r.json()).then(d => {
                if (!window._gexBuild) { window._gexBuild = d.build; return; }
                if (d.build && d.build !== window._gexBuild) { window.location.reload(); }
            }).catch(() => {});
            return window.dash_clientside.no_update;
        }
        """,
        Output("build-sink", "title"),
        Input("rt-tick", "n_intervals"),
    )
    register_oauth(app)

    @app.server.route("/api/v1/<symbol>/chart/<name>.png")
    def _chart_png(symbol, name):
        """Graphique en PNG à la demande — n'importe lequel, pas juste la
        heatmap (cf. chart_png / CHART_NAMES). Consommé par le bot Discord."""
        from flask import Response, request
        lang = request.args.get("lang", "fr")
        bucket = request.args.get("bucket", "Tout")
        window = request.args.get("window", type=float)   # ex. 0.02, sinon défaut
        scale = request.args.get("scale")                 # échelle d'affichage
        try:
            png = chart_png(symbol.upper(), name.lower(), lang, bucket, window, scale)
        except Exception:  # noqa: BLE001 — un rendu qui échoue ne doit pas 500 salement
            log.exception("Rendu PNG %s/%s", symbol, name)
            png = None
        if png is None:
            return Response(f"graphique indisponible : {name}", status=404)
        # Pas d'en-tête de cache avant ce correctif (2026-10-04) : un graphique
        # qui change en continu avec le marché ne doit JAMAIS être mis en
        # cache (navigateur ou intermédiaire) — sans quoi une requête
        # ultérieure identique (mêmes lang/bucket/window/scale) rafraîchirait
        # silencieusement une image périmée au lieu du graphique réel.
        return Response(png, mimetype="image/png",
                        headers={"Cache-Control": "no-store, max-age=0"})

    # Préférences /scalp par utilisateur (2026-10-04, piste 7 roadmap-scalp-v2)
    # — identité = l'en-tête Cloudflare Access (code à usage unique par
    # e-mail, confirmé en production le même jour). Sans cet en-tête (accès
    # local direct, hors Cloudflare), les deux routes répondent "pas
    # d'identité" sans erreur — le client retombe silencieusement sur le
    # localStorage seul, comportement inchangé pour qui n'est pas identifié.
    @app.server.route("/api/v1/prefs", methods=["GET"])
    def _prefs_get():
        from flask import jsonify, request
        email = request.headers.get("Cf-Access-Authenticated-User-Email")
        if not email:
            return jsonify({"email": None, "prefs": {}})
        conn = _journal()
        if conn is None:
            return jsonify({"email": email, "prefs": {}})
        with _JOURNAL_LOCK:
            import journal
            prefs = journal.get_user_prefs(conn, email)
        return jsonify({"email": email, "prefs": prefs})

    @app.server.route("/api/v1/prefs", methods=["POST"])
    def _prefs_set():
        from flask import jsonify, request
        email = request.headers.get("Cf-Access-Authenticated-User-Email")
        if not email:
            return jsonify({"ok": False, "reason": "no-identity"}), 200
        body = request.get_json(silent=True) or {}
        key, value = body.get("key"), body.get("value")
        if not key:
            return jsonify({"ok": False, "reason": "missing-key"}), 400
        conn = _journal()
        if conn is None:
            return jsonify({"ok": False, "reason": "journal-unavailable"}), 200
        try:
            with _JOURNAL_LOCK:
                import journal
                journal.set_user_pref(conn, email, key, value)
        except Exception:  # noqa: BLE001 — une préférence ratée ne doit jamais 500
            log.exception("Écriture préférence /scalp échouée (%s, %s)", email, key)
            return jsonify({"ok": False, "reason": "write-failed"}), 200
        return jsonify({"ok": True})

    # Flux SSE des indicateurs /scalp v2 (2026-10-04) — pousse
    # levels/confluence/order_flow/gex_profile/orderflow_profile dès que le
    # moteur planifié (_refresh_scalp_indicators) les a rafraîchis, plutôt
    # que chaque onglet les redemande en boucle (demande explicite de
    # l'utilisateur, cf. commentaire sur _refresh_scalp_indicators).
    # N'APPELLE JAMAIS les calculs directement — ne fait que relire les
    # fonctions, qui lisent elles-mêmes leur cache en premier (déjà chaud
    # grâce au moteur planifié) : ce flux ne recalcule donc rien, il ne fait
    # que repousser ce qui existe déjà vers le client, dès que ça change
    # (signature = les horodatages des 4 caches lourds, pas le contenu —
    # bien moins cher à comparer).
    @app.server.route("/api/v1/<symbol>/scalp-indicators-stream")
    def _scalp_indicators_stream(symbol):
        from flask import Response, request
        symbol = symbol.upper()
        if symbol not in SCALP_SCHED_SYMBOLS:
            return Response("symbole non couvert (NQ/ES seulement)", status=404)
        lang = request.args.get("lang", "fr")
        swing = request.args.get("swing") == "1"

        ch = scalp_indicators_channel(symbol, lang, swing)
        return Response(broadcast.sse_events(ch), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # Graphique /scalp v2 (bougies + niveaux + indicateurs) — flux poussé,
    # remplace le poll tape-tick de `refresh_scalp_lw` (2026-10-05, urgence
    # serveur en pleine séance). `tf` passé en query param : chaque
    # changement de timeframe côté client ferme ce flux et en rouvre un avec
    # le nouveau `tf` (même principe que symbole/page sur les deux flux
    # ci-dessus) — le serveur ne gère donc qu'UN SEUL tf par connexion,
    # jamais un mélange.
    @app.server.route("/api/v1/lw/<name>")
    def _lw_stream(name):
        from flask import Response, request
        params = lw_params(request.args)
        if name not in LW_CHARTS or params is None:
            return Response("graphique ou symbole inconnu", status=404)
        return Response(broadcast.sse_events(lw_channel(name, params)),
                        mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    # Cadre d'amplitude de l'open US + mouvement attendu (gex/openframe.py,
    # portage du Pine de l'utilisateur) : ingrédients pour le graphique
    # /scalp, les lignes sont construites par assets/gex-openframe.js
    @app.server.route("/api/v1/<symbol>/open-frame")
    def _open_frame(symbol):
        from flask import jsonify, request
        from . import openframe
        symbol = symbol.upper()
        if symbol not in SCALP_SCHED_SYMBOLS:
            return jsonify({"error": "symbole non couvert (NQ/ES seulement)"}), 404
        a = request.args
        ctx = scalp_context(symbol) or {}
        try:
            n = int(a.get("n") or 60)
        except ValueError:
            n = 60
        return jsonify(openframe.compute(symbol, a.get("window"), n, a.get("anchor") or "close",
                                         straddle_em=ctx.get("em")))

    @app.server.route("/api/v1/heatmap-replay")
    def _heatmap_replay():
        from flask import jsonify, request
        a = request.args
        symbol = a.get("symbol")
        if symbol not in UNDERLYINGS:
            return jsonify({"error": "symbole inconnu"}), 404
        day = a.get("day") or None
        if day and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
            day = None
        return jsonify(heatmap_replay(symbol, a.get("lang") or "fr",
                                      float(a.get("window") or 0.04), a.get("unit") or None,
                                      _lw_list(a.get("levels")) if "levels" in a else None,
                                      day=day))

    @app.server.route("/api/v1/lw-multi")
    def _lw_multi_stream():
        from flask import Response, request
        chs = lw_multi_channels(request.args.get("q"))
        if not chs:
            return Response("aucun graphique valide", status=404)
        return Response(broadcast.multi_events(chs), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.server.route("/api/v1/<symbol>/scalp-stream")
    def _scalp_panels_stream(symbol):
        from flask import Response, request
        symbol = symbol.upper()
        if symbol not in SCALP_SCHED_SYMBOLS:
            return Response("symbole non couvert (NQ/ES seulement)", status=404)
        ch = scalp_panels_channel(symbol, *scalp_panels_params(request.args))
        return Response(broadcast.sse_events(ch), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.server.route("/api/v1/<symbol>/chart-stream")
    def _scalp_chart_stream(symbol):
        from flask import Response, request
        symbol = symbol.upper()
        if symbol not in SCALP_SCHED_SYMBOLS:
            return Response("symbole non couvert (NQ/ES seulement)", status=404)
        tf = request.args.get("tf") or CHART_TF_DEFAULT

        ch = scalp_chart_channel(symbol, tf, swing_param(request.args.get("swing")))
        return Response(broadcast.sse_events(ch), mimetype="text/event-stream",
                        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return app
