"""
Bot Telegram "offerte GPU": cerca annunci nuovi su Subito.it ed eBay.it
e li manda su Telegram se il prezzo è sotto la soglia impostata.
Pensato per girare una volta ogni N minuti (GitHub Actions / cron).
"""
import json
import os
import re
import sys
import time
from pathlib import Path

import requests
from bs4 import BeautifulSoup

# ------------------------------------------------------------------
# CONFIGURAZIONE: modifica qui modelli e prezzi massimi (in euro)
# ------------------------------------------------------------------
MODELLI = {
    # nome mostrato : (regex sul titolo, prezzo massimo €, query di ricerca)
    "RTX 5060 Ti": (r"5060\s*-?\s*ti", 380, "rtx 5060 ti"),
    "RTX 5060":    (r"5060(?!\s*-?\s*ti)", 260, "rtx 5060"),
    "RTX 4070":    (r"4070(?!\s*-?\s*(ti|super))", 420, "rtx 4070"),
    "RTX 4060":    (r"4060(?!\s*-?\s*ti)", 220, "rtx 4060"),
    "RTX 3070":    (r"3070(?!\s*-?\s*ti)", 230, "rtx 3070"),
    "RTX 3060 Ti": (r"3060\s*-?\s*ti", 200, "rtx 3060 ti"),
    "RTX 3060":    (r"3060(?!\s*-?\s*ti)", 170, "rtx 3060"),
}
PREZZO_MINIMO = 60  # sotto questa cifra quasi sempre è spam / "cerco" / pezzi

# Parole che scartano l'annuncio
ESCLUDI = re.compile(
    r"\b(cerco|compro|scambio|permuto|rott[ao]|guast[ao]|non\s+funzionante|"
    r"difettos[ao]|ricambi|portatile|notebook|laptop|pc\s+completo|"
    r"pc\s+gaming|computer|fisso|waterblock|backplate|scatola|box\s+vuot[ao]|"
    r"staffa|bracket|ventol[ae])\b",
    re.I,
)

SEEN_FILE = Path(__file__).with_name("seen.json")
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/131.0 Safari/537.36",
    "Accept-Language": "it-IT,it;q=0.9",
}

TOKEN = os.environ.get("TELEGRAM_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")


# ------------------------------------------------------------------
def parse_prezzo(testo):
    if testo is None:
        return None
    if isinstance(testo, (int, float)):
        return float(testo)
    t = str(testo).replace("\xa0", " ")
    m = re.search(r"(\d{1,3}(?:[.\s]\d{3})*|\d+)(?:,(\d{1,2}))?", t)
    if not m:
        return None
    intero = re.sub(r"[.\s]", "", m.group(1))
    return float(f"{intero}.{m.group(2) or '0'}")


def classifica(titolo):
    """Ritorna (nome_modello, prezzo_max) o None."""
    if ESCLUDI.search(titolo):
        return None
    t = titolo.lower()
    for nome, (regex, pmax, _q) in MODELLI.items():
        if re.search(r"(?<!\d)" + regex, t):
            return nome, pmax
    return None


# ------------------------------------------------------------------
def cerca_subito(query):
    url = "https://hades.subito.it/v1/search/items"
    params = {"q": query, "t": "s", "qso": "false", "sort": "datedesc",
              "lim": 30, "start": 0}
    h = dict(HEADERS, **{"X-Subito-Channel": "web"})
    r = requests.get(url, params=params, headers=h, timeout=20)
    r.raise_for_status()
    risultati = []
    for ad in r.json().get("ads", []):
        prezzo = None
        for f in ad.get("features", []):
            if f.get("uri") == "/price":
                vals = f.get("values") or [{}]
                prezzo = parse_prezzo(vals[0].get("key"))
        luogo = ""
        geo = ad.get("geo") or {}
        if geo.get("town"):
            luogo = geo["town"].get("value", "")
        risultati.append({
            "id": "subito:" + str(ad.get("urn", "")),
            "titolo": ad.get("subject", ""),
            "prezzo": prezzo,
            "link": (ad.get("urls") or {}).get("default", ""),
            "fonte": "Subito",
            "extra": luogo,
        })
    return risultati


def cerca_ebay(query, prezzo_max):
    url = "https://www.ebay.it/sch/i.html"
    params = {"_nkw": query, "_sop": "10",          # più recenti
              "LH_PrefLoc": "1",                     # solo Italia
              "_udhi": int(prezzo_max), "_ipg": 60}
    r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    risultati = []
    # eBay usa sia il vecchio layout (s-item) sia il nuovo (s-card)
    for it in soup.select("li.s-item, li.s-card"):
        a = it.select_one("a.s-item__link, a.su-link, a[href*='/itm/']")
        tit = it.select_one(".s-item__title, .s-card__title")
        pr = it.select_one(".s-item__price, .s-card__price")
        if not (a and tit and pr):
            continue
        link = a["href"].split("?")[0]
        m = re.search(r"/itm/(\d+)", link)
        if not m:
            continue
        titolo = tit.get_text(" ", strip=True).replace("Nuova inserzione", "").strip()
        risultati.append({
            "id": "ebay:" + m.group(1),
            "titolo": titolo,
            "prezzo": parse_prezzo(pr.get_text(" ", strip=True)),
            "link": link,
            "fonte": "eBay",
            "extra": "",
        })
    return risultati


# ------------------------------------------------------------------
def telegram(testo):
    if not TOKEN or not CHAT_ID:
        print("[telegram non configurato]\n" + testo)
        return
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": CHAT_ID, "text": testo, "parse_mode": "HTML",
              "disable_web_page_preview": "false"},
        timeout=20,
    )
    if not r.ok:
        print("Errore Telegram:", r.text)
    time.sleep(1)  # evita il rate limit


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ------------------------------------------------------------------
def main():
    primo_avvio = not SEEN_FILE.exists()
    seen = set(json.loads(SEEN_FILE.read_text())) if not primo_avvio else set()

    trovati = {}
    for nome, (_rx, pmax, query) in MODELLI.items():
        for fonte in (lambda: cerca_subito(query), lambda: cerca_ebay(query, pmax)):
            try:
                for ann in fonte():
                    trovati[ann["id"]] = ann
            except Exception as e:  # una fonte giù non deve fermare le altre
                print(f"Errore ricerca '{query}': {e}", file=sys.stderr)
            time.sleep(2)

    nuovi = []
    for ann in trovati.values():
        if ann["id"] in seen:
            continue
        seen.add(ann["id"])
        cl = classifica(ann["titolo"])
        p = ann["prezzo"]
        if not cl or p is None or p < PREZZO_MINIMO or p > cl[1]:
            continue
        nuovi.append((cl[0], ann))

    if primo_avvio:
        telegram(f"✅ Bot offerte GPU attivo.\nAnnunci già presenti memorizzati: "
                 f"{len(seen)}.\nDa ora ti avviso solo per quelli nuovi.")
    else:
        nuovi.sort(key=lambda x: x[1]["prezzo"])
        for modello, a in nuovi[:20]:
            extra = f" · {esc(a['extra'])}" if a["extra"] else ""
            telegram(
                f"🔥 <b>{modello}</b> a <b>{a['prezzo']:.0f} €</b>\n"
                f"{esc(a['titolo'])}\n"
                f"{a['fonte']}{extra}\n{a['link']}"
            )

    # tieni il file leggero: ultimi 5000 id
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-5000:]))
    print(f"Controllati {len(trovati)} annunci, nuove offerte: {len(nuovi)}")


if __name__ == "__main__":
    main()
