"""PP - Prime Pagine: le prime pagine dei quotidiani, da giornalone.it.

Note oneste sulle fonti, verificate il 26 dicembre 2026:
- La pagina di ogni testata dichiara la vera data dell'edizione
  (alt="Prima Pagina <nome> GG/MM/AAAA"): usiamo quella, mai la data
  di consultazione.
- L'og:image e' quadrata 800x800 e taglia il fondo della pagina.
  La stessa immagine in versione /t/...@2x.webp e' 600x800 e mostra
  la pagina quasi intera, fondo compreso: usiamo quella.
  L'immagine grande 1200px della pagina (/g/...-wmcover.webp)
  risponde 410 e non e' raggiungibile dal server.
- Mostriamo solo le ultime edizioni disponibili dalla fonte, con la
  loro vera data sotto ogni testata.
- In prima posizione il Matteo Times: ultima edizione e miniatura
  (prima pagina intera) da matteo-times.pages.dev/dati.js, data vera
  dallo slug dell'edizione.
"""

import hashlib
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from flask import Flask, Response, jsonify, render_template, request

app = Flask(__name__)

FUSO = ZoneInfo("Europe/Rome")
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    )
}
# 10 minuti, come il riscaldamento del mattino (ogni 10 minuti dalle
# 04:35): ogni visita del bot trova la copia appena scaduta, la fa
# aggiornare in sottofondo e le edizioni nuove sono pronte per chi
# apre il sito dopo, senza far aspettare nessuno.
DURATA_CACHE = 10 * 60
# Se un aggiornamento fallisce, si riprova dopo 2 minuti, non a ogni visita.
RITARDO_RIPROVA = 2 * 60
TIMEOUT = (5, 15)

# chiave, nome, pagina fonte, categorie (multiple: il filtro le usa tutte)
TESTATE = [
    ("matteotimes", "Matteo Times", "https://matteo-times.pages.dev/dati.js", ("nazionale",)),
    ("libero", "Libero", "https://www.giornalone.it/prima-pagina-libero/", ("nazionale",)),
    ("laverita", "La Verità", "https://www.giornalone.it/prima-pagina-la-verita/", ("nazionale",)),
    ("repubblica", "La Repubblica", "https://www.giornalone.it/prima-pagina-la-repubblica/", ("nazionale",)),
    ("corriere", "Corriere della Sera", "https://www.giornalone.it/prima-pagina-corriere-della-sera/", ("nazionale",)),
    ("ilgiornale", "Il Giornale", "https://www.giornalone.it/prima-pagina-il-giornale/", ("nazionale",)),
    ("manifesto", "Il Manifesto", "https://www.giornalone.it/prima-pagina-il-manifesto/", ("nazionale",)),
    ("avvenire", "Avvenire", "https://www.giornalone.it/prima-pagina-avvenire/", ("nazionale",)),
    ("fattoquotidiano", "Il Fatto Quotidiano", "https://www.giornalone.it/prima-pagina-il-fatto-quotidiano/", ("nazionale",)),
    ("stampa", "La Stampa", "https://www.giornalone.it/prima-pagina-la-stampa/", ("nazionale",)),
    ("domani", "Domani", "https://www.giornalone.it/prima-pagina-domani/", ("nazionale",)),
    ("sole24ore", "Il Sole 24 Ore", "https://www.giornalone.it/prima-pagina-il-sole-24-ore/", ("nazionale", "economia")),
    ("gazzettasport", "La Gazzetta dello Sport", "https://www.giornalone.it/prima-pagina-la-gazzetta-dello-sport/", ("nazionale", "sport")),
    ("corrieresport", "Corriere dello Sport", "https://www.giornalone.it/prima-pagina-corriere-dello-sport/", ("nazionale", "sport")),
    ("tuttosport", "Tuttosport", "https://www.giornalone.it/prima-pagina-tuttosport/", ("nazionale", "sport")),
    ("quotidianolecce", "Nuovo Quotidiano di Puglia (Lecce)", "https://www.giornalone.it/prima-pagina-quotidiano-di-puglia/", ("regionale",)),
    ("gazzettamezzogiorno", "La Gazzetta del Mezzogiorno", "https://www.giornalone.it/prima-pagina-la-gazzetta-del-mezzogiorno/", ("regionale",)),
    ("corrieremezzo", "Corriere del Mezzogiorno (Puglia)", "https://www.giornalone.it/prima-pagina-corriere-del-mezzogiorno-puglia/", ("regionale",)),
]
PER_CHIAVE = {t[0]: t for t in TESTATE}

# Siti ufficiali, verificati il 27 dicembre 2026 dai collegamenti
# "sito ufficiale" sulle pagine fonte (Corriere del Mezzogiorno Puglia:
# bari.corriere.it, edizione locale ufficiale).
SITI_UFFICIALI = {
    "matteotimes": "https://matteo-times.pages.dev/",
    "libero": "https://www.liberoquotidiano.it",
    "laverita": "https://www.laverita.info",
    "repubblica": "https://www.repubblica.it",
    "corriere": "https://www.corriere.it",
    "ilgiornale": "https://www.ilgiornale.it",
    "manifesto": "https://www.ilmanifesto.it",
    "avvenire": "https://www.avvenire.it",
    "fattoquotidiano": "https://www.ilfattoquotidiano.it",
    "stampa": "https://www.lastampa.it",
    "domani": "https://www.editorialedomani.it",
    "sole24ore": "https://www.ilsole24ore.com",
    "gazzettasport": "https://www.gazzetta.it",
    "corrieresport": "https://www.corrieredellosport.it",
    "tuttosport": "https://www.tuttosport.com",
    "quotidianolecce": "https://www.quotidianodipuglia.it",
    "gazzettamezzogiorno": "https://www.lagazzettadelmezzogiorno.it",
    "corrieremezzo": "https://bari.corriere.it",
}

MESI = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5,
    "giugno": 6, "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10,
    "novembre": 11, "dicembre": 12,
}
GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
NOMI_MESI = ["", "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
             "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"]

_cache = {}
_lock = threading.Lock()
_in_aggiornamento = set()  # chiavi con aggiornamento in sottofondo in corso
_lock_primo_carico = {}  # un lock per testata: niente scaricamenti doppi a freddo
_ultima_verifica = None


def oggi_roma() -> date:
    return datetime.now(FUSO).date()


def data_lunga(d: date) -> str:
    return f"{GIORNI[d.weekday()]} {d.day} {NOMI_MESI[d.month]} {d.year}"


def _data_da_html(html: str):
    """Vera data dell'edizione dichiarata dalla fonte, o None."""
    m = re.search(r'alt="Prima Pagina [^"]*?(\d{2})/(\d{2})/(\d{4})"', html)
    if m:
        g, me, a = (int(x) for x in m.groups())
        return date(a, me, g)
    m = re.search(
        r"Prima Pagina di (?:oggi, |ieri, )?(?:\w+ )?(\d{1,2}) (\w+) (\d{4})",
        html, re.IGNORECASE,
    )
    if m and m.group(2).lower() in MESI:
        return date(int(m.group(3)), MESI[m.group(2).lower()], int(m.group(1)))
    m = re.search(r"img\.giornalone\.it/share/(\d{4})/(\d{2})/(\d{2})/", html)
    if m:
        a, me, g = (int(x) for x in m.groups())
        return date(a, me, g)
    return None


def _url_immagine(html: str, pagina_url: str):
    """URL della prima pagina quasi intera (600x800), non del quadrato 800x800."""
    m = re.search(
        r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        html, re.IGNORECASE,
    )
    if not m:
        m = re.search(
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
            html, re.IGNORECASE,
        )
    if m:
        url = urljoin(pagina_url, m.group(1))
        # .../share/AAAA/MM/GG/nome.webp -> .../t/AAAA/MM/GG/nome@2x.webp
        intera = re.sub(r"/share/", "/t/", url)
        intera = re.sub(r"(\.webp)(\?.*)?$", r"@2x\1", intera)
        return intera, url
    m = re.search(r'<img[^>]+src=["\']([^"\']*img\.giornalone\.it/t/[^"\']+)["\']', html)
    if m:
        return urljoin(pagina_url, m.group(1)), None
    raise ValueError("Immagine non trovata nella pagina fonte")


def _scarica_matteo_times(pagina_url: str):
    """Ultima edizione del Matteo Times da dati.js: prima voce dell'elenco."""
    sessione = requests.Session()
    r = sessione.get(pagina_url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    # Prima voce EDIZIONI: numero, slug (data vera) e miniatura.
    m = re.search(
        r'numero:\s*"([^"]+)".*?slug:\s*"(\d{4})-(\d{2})-(\d{2})".*?'
        r'miniatura:\s*"([^"]+)"',
        r.text, re.DOTALL,
    )
    if not m:
        raise ValueError("Ultima edizione non trovata in dati.js")
    numero, anno, mese, giorno, miniatura = m.groups()
    resp = sessione.get(urljoin(pagina_url, miniatura), headers=HEADERS, timeout=TIMEOUT)
    resp.raise_for_status()
    if not resp.headers.get("Content-Type", "").startswith("image/"):
        raise ValueError("La miniatura non e' un'immagine")
    return {
        "bytes": resp.content,
        "content_type": resp.headers.get("Content-Type", "image/jpeg"),
        "data_edizione": date(int(anno), int(mese), int(giorno)),
        "numero": numero,
        "ts": time.time(),
    }


def _scarica(chiave: str):
    """Scarica pagina fonte + immagine di una testata. Solleva in caso di errore."""
    _, _, pagina_url, _ = PER_CHIAVE[chiave]
    if chiave == "matteotimes":
        return _scarica_matteo_times(pagina_url)
    sessione = requests.Session()
    r = sessione.get(pagina_url, headers=HEADERS, timeout=TIMEOUT)
    r.raise_for_status()
    data_edizione = _data_da_html(r.text)
    url_intera, url_riserva = _url_immagine(r.text, pagina_url)
    ultimo_errore = None
    for url in (url_intera, url_riserva):
        if not url:
            continue
        try:
            resp = sessione.get(url, headers=HEADERS, timeout=TIMEOUT)
            resp.raise_for_status()
            if not resp.headers.get("Content-Type", "").startswith("image/"):
                raise ValueError("La fonte non ha restituito un'immagine")
            return {
                "bytes": resp.content,
                "content_type": resp.headers.get("Content-Type", "image/webp"),
                "data_edizione": data_edizione,
                "ts": time.time(),
            }
        except Exception as e:  # prova la riserva, poi arrendersi per questa testata
            ultimo_errore = e
    raise ultimo_errore or ValueError("Immagine non scaricabile")


def _registra(chiave: str, nuova: dict):
    global _ultima_verifica
    nuova["etag"] = hashlib.sha256(nuova["bytes"]).hexdigest()[:16]
    with _lock:
        _cache[chiave] = nuova
        _ultima_verifica = datetime.now(FUSO)
    return nuova


def _aggiorna_in_sottofondo(chiave: str):
    """Un solo aggiornamento per testata; chi visita non aspetta."""
    with _lock:
        if chiave in _in_aggiornamento:
            return
        _in_aggiornamento.add(chiave)

    def lavoro():
        try:
            _registra(chiave, _scarica(chiave))
        except Exception:
            # Resta l'ultima copia buona, con la sua vera data; la
            # prossima riprova tra RITARDO_RIPROVA, non subito.
            with _lock:
                voce = _cache.get(chiave)
                if voce:
                    voce["ts"] = time.time() - DURATA_CACHE + RITARDO_RIPROVA
        finally:
            with _lock:
                _in_aggiornamento.discard(chiave)

    threading.Thread(target=lavoro, daemon=True).start()


def edizione(chiave: str, forza: bool = False):
    """Edizione di una testata.

    Con una copia in cache, anche scaduta, la si serve subito (con la
    sua vera data) e l'aggiornamento parte in sottofondo una volta
    sola: il visitatore non aspetta la ricarica delle fonti. Solo a
    cache vuota si scarica aspettando, una volta per testata anche
    con visite simultanee.
    """
    ora = time.time()
    with _lock:
        voce = _cache.get(chiave)
    if voce and not forza:
        if ora - voce["ts"] >= DURATA_CACHE:
            _aggiorna_in_sottofondo(chiave)
        return voce
    with _lock:
        lock = _lock_primo_carico.setdefault(chiave, threading.Lock())
    with lock:
        with _lock:
            voce = _cache.get(chiave)
        if voce and not forza:
            return voce
        try:
            return _registra(chiave, _scarica(chiave))
        except Exception:
            if voce:  # meglio l'ultima copia buona che un buco
                return voce
            raise


def tutte_le_edizioni():
    """Tutte le testate in parallelo; un errore non fa cadere le altre."""
    risultati = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        futuri = {pool.submit(edizione, t[0]): t[0] for t in TESTATE}
        for futuro, chiave in futuri.items():
            try:
                risultati[chiave] = futuro.result()
            except Exception:
                risultati[chiave] = None
    return risultati


@app.route("/")
def home():
    giornali = [
        {"chiave": c, "nome": n, "categorie": " ".join(cat),
         "sito": SITI_UFFICIALI.get(c)}
        for c, n, _, cat in TESTATE
    ]
    return render_template("index.html", giornali=giornali,
                           versione=oggi_roma().strftime("%Y%m%d"))


@app.route("/api/dati")
def api_dati():
    edizioni = tutte_le_edizioni()
    oggi = oggi_roma()
    voci = []
    date_presenti = []
    for chiave, nome, _, categorie in TESTATE:
        voce = edizioni.get(chiave)
        data_ed = voce["data_edizione"] if voce else None
        if data_ed:
            date_presenti.append(data_ed)
        voci.append({
            "chiave": chiave,
            "nome": nome,
            "categorie": list(categorie),
            "disponibile": voce is not None,
            "data_edizione": data_ed.isoformat() if data_ed else None,
            "data_edizione_lunga": data_lunga(data_ed) if data_ed else None,
            "numero": voce.get("numero") if voce else None,
            "img": f"/img/{chiave}" + (f"?v={data_ed.isoformat()}" if data_ed else ""),
        })
    data_principale = max(date_presenti) if date_presenti else None
    data_minima = min(date_presenti) if date_presenti else None
    risposta = jsonify({
        "oggi": oggi.isoformat(),
        "oggi_lunga": data_lunga(oggi),
        "data_principale": data_principale.isoformat() if data_principale else None,
        "data_principale_lunga": data_lunga(data_principale) if data_principale else None,
        "data_minima": data_minima.isoformat() if data_minima else None,
        "data_minima_lunga": data_lunga(data_minima) if data_minima else None,
        "di_oggi": bool(date_presenti) and all(d == oggi for d in date_presenti),
        "quante_di_oggi": sum(1 for d in date_presenti if d == oggi),
        "quante_con_data": len(date_presenti),
        "ultima_verifica": (
            _ultima_verifica.strftime("%d/%m/%Y alle %H:%M") if _ultima_verifica else None
        ),
        "giornali": voci,
    })
    # Breve: le date restano quelle vere verificate; il browser puo'
    # riusare la risposta un minuto e aggiornarla in sottofondo.
    risposta.headers["Cache-Control"] = (
        "public, max-age=60, stale-while-revalidate=600"
    )
    return risposta


@app.route("/aggiornamenti")
def aggiornamenti():
    """Compatibilita': ora restituisce la vera data dell'edizione, non la consultazione."""
    edizioni = tutte_le_edizioni()
    return jsonify({
        chiave: (
            edizioni[chiave]["data_edizione"].isoformat()
            if edizioni.get(chiave) and edizioni[chiave]["data_edizione"] else None
        )
        for chiave, _, _, _ in TESTATE
    })


@app.route("/img/<nome>")
def img(nome):
    if nome not in PER_CHIAVE:
        return "Giornale non trovato", 404
    try:
        voce = edizione(nome)
    except Exception:
        return "Prima pagina non disponibile in questo momento", 502
    etag = voce.get("etag")
    # URL con ?v=<data edizione>: quella edizione non cambia, cache
    # lunga. Senza versione (link condivisi): cache breve.
    if request.args.get("v"):
        cache_control = "public, max-age=3600, stale-while-revalidate=86400"
    else:
        cache_control = "public, max-age=600, stale-while-revalidate=3600"
    if etag and request.headers.get("If-None-Match", "").strip('"') == etag:
        risposta = Response(status=304)
    else:
        risposta = Response(voce["bytes"], mimetype=voce["content_type"])
    risposta.headers["Cache-Control"] = cache_control
    if etag:
        risposta.headers["ETag"] = f'"{etag}"'
    return risposta


def _riscalda():
    """All'avvio del server scarica gia' le testate in sottofondo."""
    try:
        tutte_le_edizioni()
    except Exception:
        pass


threading.Thread(target=_riscalda, daemon=True).start()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
