#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
RADAR MARCHÉS — veille économique, politique et marchés, actualisée chaque heure.

Ce que fait le script, à chaque cycle :
  1. Récupère le calendrier économique du jour (annonces, consensus, valeur précédente).
  2. Lit des flux d'actualités (économie, politique, géopolitique, énergie, forex).
  3. Récupère les cours (or, pétrole, forex, indices, actions, taux, crypto) via Yahoo Finance.
  4. Calcule les corrélations réelles sur 30 jours entre les actifs.
  5. Fait analyser le tout par Claude (si ANTHROPIC_API_KEY est défini) : synthèse concise,
     impact de chaque information sur chaque actif, liens entre actifs, points à surveiller.
     Sans clé, un moteur de règles (mots-clés) produit une version simplifiée.
  6. Génère un document HTML de type magazine :
        radar_latest.html / radar_latest.pdf   -> toujours la dernière édition
        archives/radar_AAAA-MM-JJ_HHh.html/.pdf -> une archive par heure

Installation :
    pip install requests feedparser yfinance pandas anthropic playwright
    playwright install chromium        # une seule fois, pour la génération du PDF

Utilisation :
    export ANTHROPIC_API_KEY="sk-ant-..."     (Windows : set ANTHROPIC_API_KEY=...)
    python radar_marches.py            # tourne en boucle, une édition par heure
    python radar_marches.py --once     # une seule édition puis arrêt

Ceci est un outil d'information, pas un conseil en investissement.
"""

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import pandas as pd
import requests
import yfinance as yf

# --------------------------------------------------------------------------- #
# CONFIGURATION (à adapter)
# --------------------------------------------------------------------------- #
TIMEZONE = "Africa/Casablanca"
OUTPUT_DIR = Path(os.getenv("RADAR_OUTPUT", Path(__file__).parent))
ARCHIVE_DIR = OUTPUT_DIR / "archives"
CLAUDE_MODEL = os.getenv("RADAR_MODEL", "claude-sonnet-5-5")
MAX_HEADLINES = 70           # nombre de titres envoyés à l'analyse
GENERATE_PDF = True         # mettre False pour désactiver le PDF
REFRESH_MINUTE = 2           # minute de l'heure à laquelle l'édition est produite

# Actifs suivis : nom affiché -> (ticker Yahoo, famille)
ASSETS = {
    "Or":              ("GC=F",      "Matières premières"),
    "Argent":          ("SI=F",      "Matières premières"),
    "Pétrole WTI":     ("CL=F",      "Matières premières"),
    "Pétrole Brent":   ("BZ=F",      "Matières premières"),
    "Gaz naturel":     ("NG=F",      "Matières premières"),
    "EUR/USD":         ("EURUSD=X",  "Forex"),
    "GBP/USD":         ("GBPUSD=X",  "Forex"),
    "USD/JPY":         ("USDJPY=X",  "Forex"),
    "USD/MAD":         ("USDMAD=X",  "Forex"),
    "Indice dollar":   ("DX-Y.NYB",  "Forex"),
    "S&P 500":         ("^GSPC",     "Indices"),
    "Nasdaq":          ("^IXIC",     "Indices"),
    "Dow Jones":       ("^DJI",      "Indices"),
    "CAC 40":          ("^FCHI",     "Indices"),
    "DAX":             ("^GDAXI",    "Indices"),
    "Nikkei 225":      ("^N225",     "Indices"),
    "Taux US 10 ans":  ("^TNX",      "Taux & risque"),
    "VIX":             ("^VIX",      "Taux & risque"),
    "Bitcoin":         ("BTC-USD",   "Crypto"),
    "Apple":           ("AAPL",      "Actions"),
    "Microsoft":       ("MSFT",      "Actions"),
    "Nvidia":          ("NVDA",      "Actions"),
    "Tesla":           ("TSLA",      "Actions"),
    "TotalEnergies":   ("TTE.PA",    "Actions"),
}
# Actifs retenus pour la matrice de corrélation
CORR_ASSETS = ["Or", "Pétrole WTI", "Indice dollar", "EUR/USD", "USD/JPY",
               "S&P 500", "Nasdaq", "CAC 40", "Taux US 10 ans", "VIX", "Bitcoin"]
# Bandeau de cotations en haut du document
TICKER_ASSETS = ["Or", "Pétrole Brent", "EUR/USD", "Indice dollar", "S&P 500",
                 "Nasdaq", "CAC 40", "Taux US 10 ans", "VIX", "Bitcoin"]

# Flux d'actualités : (nom, url, catégorie par défaut)
FEEDS = [
    ("BBC Business",   "https://feeds.bbci.co.uk/news/business/rss.xml",           "economie"),
    ("BBC Monde",      "https://feeds.bbci.co.uk/news/world/rss.xml",              "politique"),
    ("CNBC Économie",  "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "economie"),
    ("CNBC Marchés",   "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=15839069", "economie"),
    ("MarketWatch",    "https://feeds.marketwatch.com/marketwatch/topstories/",    "economie"),
    ("FXStreet",       "https://www.fxstreet.com/rss/news",                        "economie"),
    ("OilPrice",       "https://oilprice.com/rss/main",                            "economie"),
    ("Al Jazeera",     "https://www.aljazeera.com/xml/rss/all.xml",                "tensions"),
    ("France 24",      "https://www.france24.com/fr/rss",                          "politique"),
    ("Le Monde Éco",   "https://www.lemonde.fr/economie/rss_full.xml",             "economie"),
    ("Le Monde Intl",  "https://www.lemonde.fr/international/rss_full.xml",        "tensions"),
]
CALENDAR_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
HTTP_HEADERS = {"User-Agent": "Mozilla/5.0 (RadarMarches/1.0)"}

TZ = ZoneInfo(TIMEZONE)


def log(msg):
    print(f"[{dt.datetime.now(TZ):%H:%M:%S}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# 1. COLLECTE
# --------------------------------------------------------------------------- #
def fetch_calendar():
    """Annonces économiques du jour (impact moyen et fort), heure locale."""
    try:
        r = requests.get(CALENDAR_URL, headers=HTTP_HEADERS, timeout=20)
        r.raise_for_status()
        events = r.json()
    except Exception as e:
        log(f"Calendrier indisponible : {e}")
        return []
    today = dt.datetime.now(TZ).date()
    out = []
    for ev in events:
        try:
            when = dt.datetime.fromisoformat(ev["date"]).astimezone(TZ)
        except Exception:
            continue
        if when.date() != today or ev.get("impact") not in ("High", "Medium"):
            continue
        out.append({
            "heure": when.strftime("%H:%M"),
            "devise": ev.get("country", ""),
            "evenement": ev.get("title", ""),
            "impact": "fort" if ev["impact"] == "High" else "moyen",
            "consensus": ev.get("forecast") or "—",
            "precedent": ev.get("previous") or "—",
        })
    return sorted(out, key=lambda x: x["heure"])


def fetch_news():
    """Titres récents, dédoublonnés, des dernières 24 h."""
    seen, items = set(), []
    limit = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=24)
    for name, url, cat in FEEDS:
        try:
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=20)
            feed = feedparser.parse(resp.content)
        except Exception as e:
            log(f"Flux {name} indisponible : {e}")
            continue
        for e in feed.entries[:15]:
            title = re.sub(r"\s+", " ", e.get("title", "")).strip()
            key = re.sub(r"\W+", "", title.lower())[:60]
            if not title or key in seen:
                continue
            published = e.get("published_parsed") or e.get("updated_parsed")
            if published:
                d = dt.datetime(*published[:6], tzinfo=dt.timezone.utc)
                if d < limit:
                    continue
                when = d.astimezone(TZ)
            else:
                when = None
            seen.add(key)
            summary = re.sub(r"<[^>]+>", "", e.get("summary", ""))[:220]
            items.append({"source": name, "categorie": cat, "titre": title,
                          "resume": summary.strip(), "date": when})
    items.sort(key=lambda x: x["date"] or dt.datetime(2000, 1, 1, tzinfo=TZ), reverse=True)
    return items[:MAX_HEADLINES]


def fetch_prices():
    """Cours, variation du jour, et corrélations 30 jours."""
    tickers = [t for t, _ in ASSETS.values()]
    try:
        data = yf.download(tickers, period="3mo", interval="1d",
                           progress=False, auto_adjust=True, group_by="column")["Close"]
    except Exception as e:
        log(f"Cours indisponibles : {e}")
        return {}, None
    inv = {t: n for n, (t, _) in ASSETS.items()}
    quotes = {}
    for t in data.columns:
        s = data[t].dropna()
        if len(s) < 2:
            continue
        last, prev = float(s.iloc[-1]), float(s.iloc[-2])
        quotes[inv[t]] = {"prix": last, "var": (last / prev - 1) * 100,
                          "famille": ASSETS[inv[t]][1],
                          "var_5j": (last / float(s.iloc[-6]) - 1) * 100 if len(s) > 6 else None}
    corr = None
    try:
        sub = data[[ASSETS[n][0] for n in CORR_ASSETS if ASSETS[n][0] in data.columns]]
        sub = sub.rename(columns=inv).pct_change().tail(30)
        corr = sub.corr(min_periods=15)
    except Exception as e:
        log(f"Corrélations impossibles : {e}")
    return quotes, corr


# --------------------------------------------------------------------------- #
# 2. ANALYSE
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = """Tu es le rédacteur en chef d'un radar quotidien des marchés financiers.
Tu reçois : le calendrier économique du jour, des titres d'actualité, les cours et les corrélations à 30 jours.
Tu produis une synthèse CONCISE, factuelle et hiérarchisée, en français.
Règles :
- Ne retiens que ce qui peut bouger les marchés. Regroupe les titres redondants.
- Pour chaque information, indique l'effet probable sur les actifs concernés (sens, force 1 à 3, raison courte).
- Appuie-toi sur les mécanismes économiques (taux -> dollar -> or ; pétrole -> inflation -> taux ; aversion au risque -> VIX, yen, or, indices...) et sur les corrélations fournies.
- N'invente aucun fait absent des données. Si une information est incertaine, dis-le.
- Ce sont des scénarios probables, jamais des certitudes ni des conseils d'investissement.
Réponds UNIQUEMENT par un objet JSON valide, sans texte autour, de ce format :
{
 "une": {"titre": "...", "chapeau": "2 phrases maximum"},
 "ambiance": {"biais": "risk-on|risk-off|neutre", "resume": "3 phrases maximum"},
 "economie":  [ITEM, ...],
 "politique": [ITEM, ...],
 "tensions":  [ITEM, ...],
 "liens_actifs": [{"paire": "Pétrole -> Inflation -> Taux", "relation": "...", "etat": "situation actuelle d'après les données"}],
 "a_surveiller": [{"heure": "HH:MM ou 'Dans la journée'", "evenement": "...", "pourquoi": "..."}]
}
ITEM = {"titre": "...", "resume": "1 à 2 phrases", "importance": 1|2|3,
        "impacts": [{"actif": "Or", "sens": "hausse|baisse|neutre", "force": 1|2|3, "pourquoi": "10 mots maximum"}]}
Maximum : 6 items économie, 5 politique, 5 tensions, 6 liens actifs, 6 points à surveiller."""


def build_context(calendar, news, quotes, corr):
    lines = ["# Calendrier du jour"]
    lines += [f"{c['heure']} {c['devise']} {c['evenement']} (impact {c['impact']}, "
              f"consensus {c['consensus']}, précédent {c['precedent']})" for c in calendar] or ["(aucun)"]
    lines.append("\n# Cours (variation jour / 5 jours)")
    for n, q in quotes.items():
        v5 = f"{q['var_5j']:+.1f}%" if q["var_5j"] is not None else "n/a"
        lines.append(f"{n}: {q['prix']:.4g} ({q['var']:+.2f}% / {v5})")
    if corr is not None:
        lines.append("\n# Corrélations 30 jours (rendements quotidiens)")
        for a in corr.index:
            for b in corr.columns:
                if a < b and pd.notna(corr.loc[a, b]) and abs(corr.loc[a, b]) >= 0.4:
                    lines.append(f"{a} / {b}: {corr.loc[a, b]:+.2f}")
    lines.append("\n# Titres d'actualité (source, catégorie, titre)")
    lines += [f"[{n['source']}|{n['categorie']}] {n['titre']}" +
              (f" — {n['resume'][:120]}" if n["resume"] else "") for n in news]
    return "\n".join(lines)


def analyse_with_claude(context):
    import anthropic
    client = anthropic.Anthropic()
    msg = client.messages.create(model=CLAUDE_MODEL, max_tokens=6000, system=SYSTEM_PROMPT,
                                 messages=[{"role": "user", "content": context}])
    text = "".join(b.text for b in msg.content if b.type == "text")
    text = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip()
    return json.loads(text)


# Moteur de secours sans IA : mots-clés -> impacts
RULES = [
    (r"\b(fed|powell|taux directeur|rate (cut|hike)|baisse des taux|hausse des taux|bce|ecb|lagarde)\b",
     [("Indice dollar", "hausse"), ("Or", "baisse"), ("Nasdaq", "baisse")]),
    (r"\b(inflation|cpi|ipc|pce|prix à la consommation)\b",
     [("Taux US 10 ans", "hausse"), ("Or", "neutre"), ("Indice dollar", "hausse")]),
    (r"\b(emploi|payrolls|nfp|chômage|unemployment|jobs)\b",
     [("Indice dollar", "hausse"), ("S&P 500", "neutre"), ("Taux US 10 ans", "hausse")]),
    (r"\b(opep|opec|pétrole|oil|crude|brent|wti)\b",
     [("Pétrole WTI", "hausse"), ("TotalEnergies", "hausse"), ("Taux US 10 ans", "hausse")]),
    (r"\b(guerre|war|missile|attack|attaque|frappe|strike|iran|israël|israel|ukraine|russie|russia|gaza|taïwan|taiwan)\b",
     [("Or", "hausse"), ("Pétrole Brent", "hausse"), ("VIX", "hausse"), ("S&P 500", "baisse")]),
    (r"\b(tariff|droits de douane|sanction|embargo|trade war|guerre commerciale)\b",
     [("Indice dollar", "hausse"), ("S&P 500", "baisse"), ("USD/MAD", "neutre")]),
    (r"\b(élection|election|vote|gouvernement|budget|shutdown|dette|debt)\b",
     [("EUR/USD", "baisse"), ("CAC 40", "baisse")]),
    (r"\b(nvidia|ai|ia|intelligence artificielle|semiconductor|puces)\b",
     [("Nvidia", "hausse"), ("Nasdaq", "hausse")]),
    (r"\b(bitcoin|crypto|etf)\b", [("Bitcoin", "hausse")]),
    (r"\b(yen|boj|japon|japan)\b", [("USD/JPY", "baisse"), ("Nikkei 225", "baisse")]),
]


def analyse_fallback(calendar, news, quotes, corr):
    groups = {"economie": [], "politique": [], "tensions": []}
    for n in news:
        impacts = []
        for pattern, effects in RULES:
            if re.search(pattern, (n["titre"] + " " + n["resume"]).lower()):
                impacts += [{"actif": a, "sens": s, "force": 1, "pourquoi": "règle automatique"}
                            for a, s in effects]
        if not impacts:
            continue
        cat = n["categorie"]
        if any(i["actif"] in ("VIX",) for i in impacts) and re.search(r"war|guerre|missile|attaque|attack", n["titre"].lower()):
            cat = "tensions"
        if len(groups[cat]) < 6:
            groups[cat].append({"titre": n["titre"], "resume": f"Source : {n['source']}",
                                "importance": 2 if len(impacts) > 2 else 1, "impacts": impacts[:4]})
    liens = [
        {"paire": "Dollar ↔ Or", "relation": "Un dollar fort pèse en général sur l'or (corrélation inverse).",
         "etat": _corr_txt(corr, "Indice dollar", "Or")},
        {"paire": "Taux US ↔ Nasdaq", "relation": "Des taux en hausse pénalisent les valeurs de croissance.",
         "etat": _corr_txt(corr, "Taux US 10 ans", "Nasdaq")},
        {"paire": "VIX ↔ S&P 500", "relation": "La volatilité monte quand les actions chutent.",
         "etat": _corr_txt(corr, "VIX", "S&P 500")},
        {"paire": "Pétrole ↔ Inflation ↔ Taux", "relation": "Pétrole cher → inflation → taux plus hauts plus longtemps.",
         "etat": _corr_txt(corr, "Pétrole WTI", "Taux US 10 ans")},
    ]
    movers = sorted(quotes.items(), key=lambda kv: abs(kv[1]["var"]), reverse=True)[:3]
    return {
        "une": {"titre": "Édition automatique (mode sans IA)",
                "chapeau": "Mouvements marquants : " + ", ".join(f"{n} {q['var']:+.1f}%" for n, q in movers)
                + ". Définissez ANTHROPIC_API_KEY pour obtenir l'analyse rédigée."},
        "ambiance": {"biais": _bias(quotes), "resume": "Biais déduit du VIX et des indices actions."},
        "economie": groups["economie"], "politique": groups["politique"], "tensions": groups["tensions"],
        "liens_actifs": liens,
        "a_surveiller": [{"heure": c["heure"], "evenement": f"{c['devise']} {c['evenement']}",
                          "pourquoi": f"Consensus {c['consensus']}"} for c in calendar if c["impact"] == "fort"][:6],
    }


def _corr_txt(corr, a, b):
    try:
        return f"Corrélation 30 j : {corr.loc[a, b]:+.2f}"
    except Exception:
        return "Données insuffisantes"


def _bias(quotes):
    vix, spx = quotes.get("VIX", {}).get("var", 0), quotes.get("S&P 500", {}).get("var", 0)
    return "risk-off" if vix > 5 or spx < -0.8 else "risk-on" if vix < -3 and spx > 0.3 else "neutre"


# --------------------------------------------------------------------------- #
# 3. MISE EN PAGE MAGAZINE
# --------------------------------------------------------------------------- #
CSS = """
:root{--paper:#EEF1F4;--card:#FAFBFC;--ink:#16222E;--mute:#5D6B78;--line:#C9D1D9;
--up:#0B7A62;--down:#B8322A;--warn:#B8741A;--accent:#1D4E89;--serif:Georgia,'Iowan Old Style','Times New Roman',serif;
--sans:system-ui,-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font-family:var(--sans);line-height:1.5;font-size:15px}
.page{max-width:1180px;margin:0 auto;padding:0 24px 48px}
.masthead{padding:28px 0 14px;border-bottom:4px solid var(--ink);display:flex;justify-content:space-between;align-items:flex-end;gap:16px;flex-wrap:wrap}
.masthead h1{font-family:var(--serif);font-size:clamp(44px,8vw,84px);line-height:.95;margin:0;letter-spacing:-.02em;font-weight:700}
.masthead .meta{text-align:right;color:var(--mute);font-size:13px}
.dl{display:inline-block;margin-top:6px;padding:5px 12px;background:var(--ink);color:#fff;text-decoration:none;font-size:13px}
.masthead .meta b{display:block;color:var(--ink);font-size:16px;font-family:var(--serif)}
.ticker{display:flex;overflow-x:auto;border-bottom:1px solid var(--line);background:var(--card)}
.ticker div{padding:10px 16px;border-right:1px solid var(--line);white-space:nowrap;min-width:120px}
.ticker small{display:block;color:var(--mute);font-size:12px}
.ticker strong{font-variant-numeric:tabular-nums}
.up{color:var(--up)}.down{color:var(--down)}.flat{color:var(--mute)}
.hero{display:grid;grid-template-columns:1fr 330px;gap:36px;padding:34px 0 28px;border-bottom:1px solid var(--line)}
.hero h2{font-family:var(--serif);font-size:clamp(28px,4.2vw,46px);line-height:1.08;margin:0 0 14px;font-weight:700}
.hero p.lead{font-family:var(--serif);font-size:19px;color:#2C3A47;margin:0}
.mood{background:var(--ink);color:#F2F5F8;padding:20px;align-self:start}
.mood h3{margin:0 0 6px;font-family:var(--serif);font-size:22px}
.mood .tag{display:inline-block;padding:2px 10px;font-size:13px;font-weight:600;margin-bottom:10px;background:#F2F5F8;color:var(--ink)}
.mood .tag.risk-on{background:#5FD0B1}.mood .tag.risk-off{background:#F0877F}
.mood p{margin:0;font-size:14px;color:#D4DCE4}
h2.sec{font-family:var(--serif);font-size:30px;margin:38px 0 4px}
p.sub{margin:0 0 18px;color:var(--mute);font-size:14px}
.cols{column-count:2;column-gap:36px}
.story{break-inside:avoid;padding:0 0 18px;margin:0 0 18px;border-bottom:1px solid var(--line)}
.story h4{font-family:var(--serif);font-size:19px;line-height:1.25;margin:0 0 6px}
.story p{margin:0 0 8px;color:#2C3A47}
.chips{display:flex;flex-wrap:wrap;gap:6px}
.chip{font-size:12.5px;padding:3px 9px;border:1px solid;background:var(--card);cursor:help}
.chip.hausse{color:var(--up);border-color:var(--up)}.chip.baisse{color:var(--down);border-color:var(--down)}
.chip.neutre{color:var(--mute);border-color:var(--line)}
.imp{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:6px;background:var(--line)}
.imp.i3{background:var(--down)}.imp.i2{background:var(--warn)}
.tension{border-left:6px solid var(--warn);padding-left:14px}.tension.n3{border-color:var(--down)}.tension.n1{border-color:var(--line)}
.two{display:grid;grid-template-columns:1.15fr 1fr;gap:36px}
table{width:100%;border-collapse:collapse;background:var(--card);font-size:14px}
th{text-align:left;font-weight:600;color:var(--mute);font-size:12.5px;padding:8px;border-bottom:2px solid var(--ink)}
td{padding:8px;border-bottom:1px solid var(--line);vertical-align:top}
td.num{font-variant-numeric:tabular-nums;text-align:right}
.badge{font-size:12px;padding:1px 8px;background:var(--line)}.badge.fort{background:var(--down);color:#fff}
.link{background:var(--card);padding:14px 16px;margin-bottom:10px;border-left:4px solid var(--accent)}
.link b{font-family:var(--serif);font-size:16px}.link p{margin:4px 0 0;font-size:14px}.link .st{color:var(--accent);font-size:13px}
.heat td{text-align:center;font-variant-numeric:tabular-nums;font-size:12.5px;padding:6px 4px}
.heat th{text-align:center;font-size:11.5px;padding:6px 2px;border-bottom:1px solid var(--line)}
.heat td:first-child{text-align:left;font-weight:600;font-size:12.5px}
.watch{display:grid;grid-template-columns:repeat(auto-fill,minmax(260px,1fr));gap:12px}
.watch div{background:var(--card);padding:12px 14px;border-top:3px solid var(--ink);font-size:14px}
.watch b{font-family:var(--serif);font-size:17px}
footer{margin-top:44px;padding-top:14px;border-top:4px solid var(--ink);color:var(--mute);font-size:12.5px}
@media(max-width:820px){.hero,.two{grid-template-columns:1fr}.cols{column-count:1}}
@media print{.dl{display:none}body{background:#fff}.ticker{overflow:visible;flex-wrap:wrap}.story,.link{break-inside:avoid}}
"""


def e(x):
    return html.escape(str(x))


def fmt_price(p):
    return f"{p:,.2f}".replace(",", " ") if p < 10000 else f"{p:,.0f}".replace(",", " ")


def cls(v):
    return "up" if v > 0.02 else "down" if v < -0.02 else "flat"


def render_ticker(quotes):
    cells = []
    for n in TICKER_ASSETS:
        q = quotes.get(n)
        if q:
            cells.append(f"<div><small>{e(n)}</small><strong>{fmt_price(q['prix'])}</strong> "
                         f"<span class='{cls(q['var'])}'>{q['var']:+.2f}%</span></div>")
    return "<div class='ticker'>" + "".join(cells) + "</div>"


def render_item(it, kind="eco"):
    imp = int(it.get("importance", 1) or 1)
    chips = "".join(
        f"<span class='chip {e(i.get('sens','neutre'))}' title='{e(i.get('pourquoi',''))}'>"
        f"{'▲' if i.get('sens')=='hausse' else '▼' if i.get('sens')=='baisse' else '●'} "
        f"{e(i.get('actif',''))} {'•' * int(i.get('force', 1) or 1)}</span>"
        for i in it.get("impacts", []))
    extra = f" tension n{imp}" if kind == "tension" else ""
    return (f"<article class='story{extra}'><h4><span class='imp i{imp}' title='Importance {imp}/3'></span>"
            f"{e(it.get('titre',''))}</h4><p>{e(it.get('resume',''))}</p><div class='chips'>{chips}</div></article>")


def render_section(title, subtitle, items, kind="eco"):
    if not items:
        return ""
    items = sorted(items, key=lambda x: -int(x.get("importance", 1) or 1))
    return (f"<h2 class='sec'>{e(title)}</h2><p class='sub'>{e(subtitle)}</p>"
            f"<div class='cols'>{''.join(render_item(i, kind) for i in items)}</div>")


def render_calendar(calendar):
    if not calendar:
        return "<p class='sub'>Aucune annonce majeure au calendrier aujourd'hui.</p>"
    rows = "".join(
        f"<tr><td>{e(c['heure'])}</td><td>{e(c['devise'])}</td><td>{e(c['evenement'])}</td>"
        f"<td><span class='badge {'fort' if c['impact']=='fort' else ''}'>{e(c['impact'])}</span></td>"
        f"<td class='num'>{e(c['consensus'])}</td><td class='num'>{e(c['precedent'])}</td></tr>" for c in calendar)
    return ("<table><tr><th>Heure</th><th>Zone</th><th>Annonce</th><th>Impact</th>"
            f"<th style='text-align:right'>Consensus</th><th style='text-align:right'>Précédent</th></tr>{rows}</table>")


def heat_color(v):
    if pd.isna(v):
        return "transparent"
    a = min(abs(v), 1) * 0.75
    return f"rgba(11,122,98,{a:.2f})" if v > 0 else f"rgba(184,50,42,{a:.2f})"


def render_heatmap(corr):
    if corr is None or corr.empty:
        return ""
    names = list(corr.columns)
    head = "".join(f"<th>{e(n)}</th>" for n in names)
    rows = ""
    for a in names:
        cells = "".join(
            f"<td style='background:{heat_color(corr.loc[a,b])}'>"
            f"{'' if a==b or pd.isna(corr.loc[a,b]) else f'{corr.loc[a,b]:+.2f}'}</td>" for b in names)
        rows += f"<tr><td>{e(a)}</td>{cells}</tr>"
    return (f"<table class='heat'><tr><th></th>{head}</tr>{rows}</table>"
            "<p class='sub' style='margin-top:8px'>Vert : les actifs évoluent dans le même sens. Rouge : sens opposés. "
            "Rendements quotidiens sur 30 jours.</p>")


def render_quotes_table(quotes):
    out = ""
    for fam in dict.fromkeys(f for _, f in ASSETS.values()):
        rows = ""
        for n, q in quotes.items():
            if q["famille"] != fam:
                continue
            v5 = q["var_5j"]
            v5_txt = "" if v5 is None else format(v5, "+.1f") + "%"
            rows += (f"<tr><td>{e(n)}</td><td class='num'>{fmt_price(q['prix'])}</td>"
                     f"<td class='num {cls(q['var'])}'>{q['var']:+.2f}%</td>"
                     f"<td class='num {cls(v5 or 0)}'>{v5_txt}</td></tr>")
        if rows:
            out += (f"<table style='margin-bottom:16px'><tr><th>{e(fam)}</th><th style='text-align:right'>Dernier</th>"
                    f"<th style='text-align:right'>Jour</th><th style='text-align:right'>5 jours</th></tr>{rows}</table>")
    return out


def render_html(analysis, calendar, quotes, corr, now, ai_used):
    une, amb = analysis.get("une", {}), analysis.get("ambiance", {})
    biais = amb.get("biais", "neutre")
    liens = "".join(f"<div class='link'><b>{e(l.get('paire',''))}</b><p>{e(l.get('relation',''))}</p>"
                    f"<p class='st'>{e(l.get('etat',''))}</p></div>" for l in analysis.get("liens_actifs", []))
    watch = "".join(f"<div><b>{e(w.get('heure',''))}</b><br>{e(w.get('evenement',''))}"
                    f"<br><span style='color:var(--mute)'>{e(w.get('pourquoi',''))}</span></div>"
                    for w in analysis.get("a_surveiller", []))
    jours = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]
    mois = ["janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août",
            "septembre", "octobre", "novembre", "décembre"]
    date_txt = f"{jours[now.weekday()]} {now.day} {mois[now.month-1]} {now.year}"
    nxt = (now + dt.timedelta(hours=1)).replace(minute=REFRESH_MINUTE)
    return f"""<!DOCTYPE html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="3600">
<title>Radar marchés — {e(date_txt)} {now:%Hh}</title><style>{CSS}</style></head><body><div class="page">
<header class="masthead"><h1>Radar marchés</h1>
<div class="meta"><b>{e(date_txt)}</b>Édition de {now:%H:%M} (heure de {e(TIMEZONE.split('/')[-1])})<br>
Prochaine mise à jour vers {nxt:%H:%M}<br><a class="dl" href="radar_latest.pdf">Télécharger en PDF</a></div></header>
{render_ticker(quotes)}
<section class="hero"><div><h2>{e(une.get('titre',''))}</h2><p class="lead">{e(une.get('chapeau',''))}</p></div>
<aside class="mood"><h3>Ambiance de marché</h3><span class="tag {e(biais)}">{e(biais)}</span><p>{e(amb.get('resume',''))}</p></aside></section>
{render_section("Économie", "Annonces et publications qui comptent. Chaque pastille indique le sens probable et la force (• à •••) ; survolez-la pour la raison.", analysis.get("economie", []))}
{render_section("Politique", "Décisions, déclarations et échéances politiques qui touchent les marchés.", analysis.get("politique", []))}
{render_section("Tensions et géopolitique", "Conflits, sanctions, risques de rupture d'approvisionnement. La barre colorée indique la gravité.", analysis.get("tensions", []), "tension")}
<div class="two"><div><h2 class="sec">Agenda économique du jour</h2><p class="sub">Heures locales. Impact fort en rouge.</p>{render_calendar(calendar)}</div>
<div><h2 class="sec">À surveiller</h2><p class="sub">Les rendez-vous qui peuvent faire bouger les prix dans les prochaines heures.</p><div class="watch" style="grid-template-columns:1fr">{watch}</div></div></div>
<div class="two"><div><h2 class="sec">Comment les actifs s'influencent</h2><p class="sub">Mécanismes à l'œuvre aujourd'hui.</p>{liens}</div>
<div><h2 class="sec">Matrice des corrélations</h2><p class="sub">Ce que les prix ont réellement fait ensemble ces 30 derniers jours.</p>{render_heatmap(corr)}</div></div>
<h2 class="sec">Tableau des cours</h2><p class="sub">Dernier cours disponible et variations.</p>{render_quotes_table(quotes)}
<footer>Sources : calendrier Forex Factory, flux RSS de presse, Yahoo Finance. Analyse {'rédigée par Claude' if ai_used else 'automatique par règles (sans IA)'}.
Les effets indiqués sont des scénarios probables et non des certitudes. Document d'information, pas un conseil en investissement.</footer>
</div></body></html>"""


# --------------------------------------------------------------------------- #
# 4. BOUCLE PRINCIPALE
# --------------------------------------------------------------------------- #
def make_pdf(html_path, pdf_path):
    """Convertit la page HTML en PDF A4 (via Chromium, rendu identique au navigateur)."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        log("PDF ignoré : installez Playwright (pip install playwright && playwright install chromium).")
        return False
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            page = browser.new_page()
            page.goto(html_path.resolve().as_uri(), wait_until="load")
            page.pdf(path=str(pdf_path), format="A4", print_background=True,
                     margin={"top": "12mm", "bottom": "12mm", "left": "10mm", "right": "10mm"})
            browser.close()
        return True
    except Exception as ex:
        log(f"PDF échoué : {ex}")
        return False


def build_edition():
    now = dt.datetime.now(TZ)
    log("Collecte du calendrier, des actualités et des cours…")
    calendar, news = fetch_calendar(), fetch_news()
    quotes, corr = fetch_prices()
    log(f"{len(calendar)} annonces, {len(news)} titres, {len(quotes)} cours.")
    ai_used = False
    if os.getenv("ANTHROPIC_API_KEY"):
        try:
            log("Analyse par Claude…")
            analysis = analyse_with_claude(build_context(calendar, news, quotes, corr))
            ai_used = True
        except Exception as ex:
            log(f"Analyse IA échouée ({ex}) -> mode règles.")
            analysis = analyse_fallback(calendar, news, quotes, corr)
    else:
        log("ANTHROPIC_API_KEY absent -> mode règles.")
        analysis = analyse_fallback(calendar, news, quotes, corr)
    page = render_html(analysis, calendar, quotes, corr, now, ai_used)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    stamp = f"{now:%Y-%m-%d_%Hh}"
    (OUTPUT_DIR / "radar_latest.html").write_text(page, encoding="utf-8")
    (OUTPUT_DIR / "index.html").write_text(page, encoding="utf-8")   # pour la page web
    (ARCHIVE_DIR / f"radar_{stamp}.html").write_text(
        page.replace('href="radar_latest.pdf"', f'href="radar_{stamp}.pdf"'), encoding="utf-8")
    log(f"Édition publiée : {OUTPUT_DIR / 'radar_latest.html'}")
    if GENERATE_PDF:
        if make_pdf(OUTPUT_DIR / "radar_latest.html", OUTPUT_DIR / "radar_latest.pdf"):
            (ARCHIVE_DIR / f"radar_{stamp}.pdf").write_bytes((OUTPUT_DIR / "radar_latest.pdf").read_bytes())
            log(f"PDF publié : {OUTPUT_DIR / 'radar_latest.pdf'}")
    clean_archives()


def clean_archives(days=3):
    """Supprime les archives de plus de `days` jours."""
    limit = time.time() - days * 86400
    for f in ARCHIVE_DIR.glob("radar_*"):
        if f.stat().st_mtime < limit:
            f.unlink()


def main():
    ap = argparse.ArgumentParser(description="Radar marchés")
    ap.add_argument("--once", action="store_true", help="une seule édition puis arrêt")
    args = ap.parse_args()
    while True:
        try:
            build_edition()
        except Exception as ex:
            log(f"Erreur pendant l'édition : {ex}")
        if args.once:
            break
        now = dt.datetime.now(TZ)
        nxt = (now + dt.timedelta(hours=1)).replace(minute=REFRESH_MINUTE, second=0, microsecond=0)
        log(f"Prochaine édition à {nxt:%H:%M}.")
        time.sleep(max(30, (nxt - now).total_seconds()))


if __name__ == "__main__":
    sys.exit(main())
