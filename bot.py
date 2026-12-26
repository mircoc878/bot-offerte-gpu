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

import base64
import hashlib

import requests
from cryptography.fernet import Fernet, InvalidToken
from bs4 import BeautifulSoup

# ------------------------------------------------------------------
# CONFIGURAZIONE: modifica qui modelli e prezzi massimi (in euro)
# ------------------------------------------------------------------
PREZZO_MAX = 400  # prezzo massimo per tutti i modelli (€)

MODELLI = {
    # nome mostrato : (regex sul titolo, prezzo massimo €, query di ricerca)
    "RTX 5060 Ti": (r"5060\s*-?\s*ti", PREZZO_MAX, "rtx 5060 ti"),
    "RTX 5060":    (r"5060(?!\s*-?\s*ti)", PREZZO_MAX, "rtx 5060"),
    "RTX 4070":    (r"4070(?!\s*-?\s*(ti|super))", PREZZO_MAX, "rtx 4070"),
    "RTX 4060":    (r"4060(?!\s*-?\s*ti)", PREZZO_MAX, "rtx 4060"),
    "RTX 3070":    (r"3070(?!\s*-?\s*ti)", PREZZO_MAX, "rtx 3070"),
    "RTX 3060 Ti": (r"3060\s*-?\s*ti", PREZZO_MAX, "rtx 3060 ti"),
    "RTX 3060":    (r"3060(?!\s*-?\s*ti)", PREZZO_MAX, "rtx 3060"),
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
    m = re.search(r"(\d{1,3}(?:[.\s]\d{3})+(?!\d)|\d+)(?:,(\d{1,2}))?", t)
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
                prezzo = parse_prezzo(vals[0].get("key") or vals[0].get("value"))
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


def _prezzo_ebay(el):
    """Prezzo da un elemento eBay, ignorando quelli barrati e gli intervalli."""
    if el is None:
        return None
    for s in el.select("s, .STRIKETHROUGH, .s-item__trending-price"):
        s.decompose()
    t = el.get_text(" ", strip=True)
    if re.search(r"\d\s*(a|to|-)\s*(EUR|€)?\s*\d", t, re.I):
        return None  # "EUR 50 a EUR 300": inserzione con varianti, inaffidabile
    return parse_prezzo(t)


def cerca_ebay(query, prezzo_max):
    url = "https://www.ebay.it/sch/i.html"
    params = {"_nkw": query, "_sop": "10",          # più recenti
              "LH_PrefLoc": "1",                     # solo Italia
              "LH_BIN": "1",                         # solo "Compralo Subito", niente aste
              "_udhi": int(prezzo_max), "_ipg": 60}
    r = requests.get(url, params=params, headers=HEADERS, timeout=20)
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "html.parser")
    risultati = []
    for it in soup.select("li.s-item, li.s-card"):
        a = it.select_one("a.s-item__link, a.su-link, a[href*='/itm/']")
        tit = it.select_one(".s-item__title, .s-card__title")
        if not (a and tit):
            continue
        link = a["href"].split("?")[0]
        m = re.search(r"/itm/(\d+)", link)
        if not m or m.group(1) == "123456":  # segnaposto "Shop on eBay"
            continue
        testo_item = it.get_text(" ", strip=True).lower()
        if "offerta" in testo_item and "compralo subito" not in testo_item \
                and re.search(r"\d+\s+offert[ae]", testo_item):
            continue  # asta
        prezzo = _prezzo_ebay(it.select_one(".s-item__price, .s-card__price"))
        if prezzo is None:
            continue
        sped = 0.0
        sp = it.select_one(".s-item__shipping, .s-item__logisticsCost")
        if sp is None:
            sp = next((x for x in it.select(".s-card__attribute-row, span")
                       if "spedizione" in x.get_text().lower()), None)
        if sp is not None:
            st = sp.get_text(" ", strip=True).lower()
            if "gratis" not in st and "gratuit" not in st:
                sped = parse_prezzo(st) or 0.0
        titolo = tit.get_text(" ", strip=True)
        titolo = re.sub(r"^(Nuova inserzione|Nuovo annuncio)\s*", "", titolo).strip()
        risultati.append({
            "id": "ebay:" + m.group(1),
            "titolo": titolo,
            "prezzo": prezzo + sped,
            "prezzo_base": prezzo,
            "sped": sped,
            "link": link,
            "fonte": "eBay",
            "extra": "",
        })
    return risultati


def cerca_vinted(query, prezzo_max):
    sess = requests.Session()
    sess.headers.update(HEADERS)
    sess.get("https://www.vinted.it/", timeout=20)  # prende il cookie di sessione
    r = sess.get("https://www.vinted.it/api/v2/catalog/items",
                 params={"search_text": query, "order": "newest_first",
                         "price_to": int(prezzo_max), "currency": "EUR",
                         "per_page": 48, "page": 1},
                 headers={"Accept": "application/json"}, timeout=20)
    r.raise_for_status()
    risultati = []
    for it in r.json().get("items", []):
        p = it.get("price")
        if isinstance(p, dict):
            p = p.get("amount")
        risultati.append({
            "id": "vinted:" + str(it.get("id")),
            "titolo": it.get("title", ""),
            "prezzo": parse_prezzo(str(p).replace(".", ",")) if p is not None else None,
            "link": it.get("url") or f"https://www.vinted.it/items/{it.get('id')}",
            "fonte": "Vinted",
            "extra": "",
        })
    return risultati


def cerca_amazon(query, prezzo_max):
    r = requests.get("https://www.amazon.it/s",
                     params={"k": "scheda video " + query, "i": "computers",
                             "rh": f"p_36:-{int(prezzo_max) * 100}"},
                     headers=HEADERS, timeout=20)
    r.raise_for_status()
    if "captcha" in r.text.lower()[:20000]:
        raise RuntimeError("Amazon ha chiesto il captcha, salto questo giro")
    soup = BeautifulSoup(r.text, "html.parser")
    risultati = []
    for it in soup.select('div[data-component-type="s-search-result"][data-asin]'):
        asin = it.get("data-asin")
        h2 = it.select_one("h2")
        pr = it.select_one(".a-price:not(.a-text-price) .a-offscreen")
        if not (asin and h2 and pr):
            continue
        titolo = h2.get("aria-label") or h2.get_text(" ", strip=True)
        prezzo = parse_prezzo(pr.get_text(strip=True))
        if prezzo is None:
            continue
        risultati.append({
            # il prezzo nell'id: se cala, l'offerta viene segnalata di nuovo
            "id": f"amazon:{asin}:{int(prezzo)}",
            "titolo": titolo,
            "prezzo": prezzo,
            "link": f"https://www.amazon.it/dp/{asin}",
            "fonte": "Amazon",
            "extra": "nuovo",
        })
    return risultati


# ------------------------------------------------------------------
# ------------------------------------------------------------------
# Iscritti: chi scrive /start al bot riceve le offerte, /stop per uscire.
# La lista è salvata cifrata (chiave = token del bot), quindi nel
# repository pubblico non si leggono gli ID.
ISCRITTI_FILE = Path(__file__).with_name("iscritti.enc")
ISCRIZIONI_APERTE = False  # False = nessun nuovo iscritto accettato


def _fernet():
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(TOKEN.encode()).digest()))


def carica_iscritti():
    if not ISCRITTI_FILE.exists() or not TOKEN:
        return {"ids": [], "offset": 0}
    try:
        return json.loads(_fernet().decrypt(ISCRITTI_FILE.read_bytes()))
    except (InvalidToken, ValueError):
        return {"ids": [], "offset": 0}


def salva_iscritti(dati):
    ISCRITTI_FILE.write_bytes(_fernet().encrypt(json.dumps(dati).encode()))


def _invia(cid, testo):
    r = requests.post(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage",
        data={"chat_id": cid, "text": testo, "parse_mode": "HTML",
              "disable_web_page_preview": "false"},
        timeout=20,
    )
    if not r.ok:
        print("Errore Telegram:", r.text[:200])
    time.sleep(1)  # evita il rate limit


def aggiorna_iscritti():
    """Legge i messaggi arrivati al bot e gestisce /start e /stop."""
    if not TOKEN:
        return {"ids": [], "offset": 0}
    dati = carica_iscritti()
    try:
        r = requests.get(f"https://api.telegram.org/bot{TOKEN}/getUpdates",
                         params={"offset": dati["offset"] + 1, "timeout": 0},
                         timeout=20)
        updates = r.json().get("result", [])
    except Exception as e:
        print("Errore getUpdates:", e, file=sys.stderr)
        return dati
    for up in updates:
        dati["offset"] = max(dati["offset"], up["update_id"])
        msg = up.get("message") or {}
        cid = str((msg.get("chat") or {}).get("id", ""))
        testo = (msg.get("text") or "").strip().lower()
        if not cid:
            continue
        if (testo.startswith("/start") and cid not in dati["ids"]
                and cid not in CHAT_ID.split(",")):
            if not ISCRIZIONI_APERTE:
                _invia(cid, "🔒 Questo bot è privato.")
                continue
            dati["ids"].append(cid)
            _invia(cid, "✅ Iscritto! Riceverai le offerte GPU sotto i "
                        f"{PREZZO_MAX} €.\nScrivi /stop per non riceverle più.")
        elif testo.startswith("/stop") and cid in dati["ids"]:
            dati["ids"].remove(cid)
            _invia(cid, "👋 Non riceverai più le offerte. /start per tornare.")
    salva_iscritti(dati)
    print(f"Iscritti extra: {len(dati['ids'])}")
    return dati


DESTINATARI = []


def telegram(testo):
    if not TOKEN or not DESTINATARI:
        print("[telegram non configurato]\n" + testo)
        return
    for cid in DESTINATARI:
        _invia(cid, testo)


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ------------------------------------------------------------------
def main():
    global DESTINATARI
    fissi = [c.strip() for c in CHAT_ID.split(",") if c.strip()]
    DESTINATARI = list(dict.fromkeys(fissi + aggiorna_iscritti()["ids"]))
    primo_avvio = not SEEN_FILE.exists()
    seen = set(json.loads(SEEN_FILE.read_text())) if not primo_avvio else set()

    trovati = {}
    for nome, (_rx, pmax, query) in MODELLI.items():
        fonti = {
            "Subito": lambda: cerca_subito(query),
            "eBay": lambda: cerca_ebay(query, pmax),
            "Vinted": lambda: cerca_vinted(query, pmax),
            "Amazon": lambda: cerca_amazon(query, pmax),
        }
        for nome_fonte, fonte in fonti.items():
            try:
                for ann in fonte():
                    trovati[ann["id"]] = ann
            except Exception as e:  # una fonte giù non deve fermare le altre
                print(f"Errore {nome_fonte} '{query}': {e}", file=sys.stderr)
            time.sleep(1)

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
        telegram(f"✅ Bot offerte GPU attivo.\nAnnunci controllati: {len(seen)}, "
                 f"sotto soglia: {len(nuovi)}.\nTi mando quelli già online, "
                 f"poi solo i nuovi.")
    nuovi.sort(key=lambda x: x[1]["prezzo"])
    if True:
        for modello, a in nuovi[:40 if primo_avvio else 20]:
            extra = f" · {esc(a['extra'])}" if a["extra"] else ""
            dett = (f" ({a['prezzo_base']:.0f} + {a['sped']:.0f} sped.)"
                    if a.get("sped") else "")
            telegram(
                f"🔥 <b>{modello}</b> a <b>{a['prezzo']:.0f} €</b>{dett}\n"
                f"{esc(a['titolo'])}\n"
                f"{a['fonte']}{extra}\n{a['link']}"
            )

    # tieni il file leggero: ultimi 5000 id
    SEEN_FILE.write_text(json.dumps(sorted(seen)[-20000:]))
    print(f"Controllati {len(trovati)} annunci, nuove offerte: {len(nuovi)}")


if __name__ == "__main__":
    # INTERVALLO=300 DURATA=3000 python bot.py
    #   -> un controllo ogni 5 minuti per 50 minuti, poi esce
    intervallo = int(os.environ.get("INTERVALLO", "0"))
    durata = int(os.environ.get("DURATA", "0"))
    if intervallo <= 0:
        main()
    else:
        intervallo = max(intervallo, 30)  # sotto i 30 s i siti ti bloccano
        fine = time.time() + durata if durata > 0 else float("inf")
        while True:
            inizio = time.time()
            try:
                main()
            except Exception as e:
                print("Errore:", e, file=sys.stderr)
            sys.stdout.flush()
            prossimo = inizio + intervallo
            if prossimo >= fine:
                break
            time.sleep(max(0, prossimo - time.time()))
