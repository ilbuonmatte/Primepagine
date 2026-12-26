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
- Il parametro ?d=AAAA-MM-GG non restituisce le edizioni passate
  (provato su La Stampa: con 2026-12-23 mostra ancora il 24/12) e il
  pulsante "Edizione precedente" della fonte (POST y=1) resta appeso
  senza rispondere. Per questo l'archivio e' nostro: ogni edizione
  vista viene salvata su disco e resta consultabile per data.
  Su Render il disco puo' non essere persistente: a ogni riavvio o
  nuovo deploy l'archivio puo' ripartire da zero. Non promettiamo
  un archivio di 7 giorni che la fonte non ci lascia mantenere.
"""

import json
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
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
DURATA_CACHE = 30 * 60  # secondi: le prime pagine cambiano una volta al giorno
TIMEOUT = (5, 15)

# chiave, nome, pagina fonte, categorie (multiple: il filtro le usa tutte)
TESTATE = [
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

MESI = {
    "gennaio": 1, "febbraio": 2, "marzo": 3, "aprile": 4, "maggio": 5,
    "giugno": 6, "luglio": 7, "agosto": 8, "settembre": 9, "ottobre": 10,
    "novembre": 11, "dicembre": 12,
}
GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
NOMI_MESI = ["", "gennaio", "febbraio", "marzo", "aprile", "maggio", "giugno",
             "luglio", "agosto", "settembre", "ottobre", "novembre", "dicembre"]

CARTELLA_ARCHIVIO = Path(os.environ.get("PP_ARCHIVIO", Path(__file__).parent / "archivio"))
MAX_DATE_ARCHIVIO = 7

_cache = {}
_lock = threading.Lock()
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


def _salva_in_archivio(chiave: str, data_edizione: date, dati: bytes, content_type: str):
    """Salvataggio proprio, best effort: se il disco non e' scrivibile, pazienza."""
    try:
        cartella = CARTELLA_ARCHIVIO / data_edizione.isoformat()
        cartella.mkdir(parents=True, exist_ok=True)
        estensione = ".webp" if "webp" in content_type else ".jpg"
        percorso = cartella / f"{chiave}{estensione}"
        if not percorso.exists() or percorso.stat().st_size != len(dati):
            percorso.write_bytes(dati)
        indice = cartella / "indice.json"
        voci = {}
        if indice.exists():
            try:
                voci = json.loads(indice.read_text(encoding="utf-8"))
            except Exception:
                voci = {}
        voci[chiave] = {"file": percorso.name, "content_type": content_type}
        indice.write_text(json.dumps(voci), encoding="utf-8")
        # Tieni solo le ultime date, senza toccare altro.
        date_dir = sorted(
            p for p in CARTELLA_ARCHIVIO.iterdir()
            if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)
        )
        for vecchia in date_dir[:-MAX_DATE_ARCHIVIO]:
            shutil.rmtree(vecchia, ignore_errors=True)
    except Exception:
        pass


def date_archivio():
    try:
        return sorted(
            (p.name for p in CARTELLA_ARCHIVIO.iterdir()
             if p.is_dir() and re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.name)),
            reverse=True,
        )
    except Exception:
        return []


def _leggi_archivio(chiave: str, data_iso: str):
    cartella = CARTELLA_ARCHIVIO / data_iso
    indice = cartella / "indice.json"
    if not indice.exists():
        return None
    try:
        voce = json.loads(indice.read_text(encoding="utf-8")).get(chiave)
        if not voce:
            return None
        percorso = cartella / voce["file"]
        return percorso.read_bytes(), voce.get("content_type", "image/webp")
    except Exception:
        return None


def _scarica(chiave: str):
    """Scarica pagina fonte + immagine di una testata. Solleva in caso di errore."""
    _, _, pagina_url, _ = PER_CHIAVE[chiave]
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


def edizione(chiave: str, forza: bool = False):
    """Edizione corrente di una testata, con cache e ripiego sulla copia vecchia."""
    global _ultima_verifica
    ora = time.time()
    with _lock:
        voce = _cache.get(chiave)
    if voce and not forza and ora - voce["ts"] < DURATA_CACHE:
        return voce
    try:
        nuova = _scarica(chiave)
    except Exception:
        if voce:  # meglio l'ultima copia buona che un buco
            return voce
        raise
    with _lock:
        _cache[chiave] = nuova
        _ultima_verifica = datetime.now(FUSO)
    if nuova["data_edizione"]:
        _salva_in_archivio(chiave, nuova["data_edizione"], nuova["bytes"], nuova["content_type"])
    return nuova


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
        {"chiave": c, "nome": n, "categorie": " ".join(cat)}
        for c, n, _, cat in TESTATE
    ]
    return render_template("index.html", giornali=giornali)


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
            "img": f"/img/{chiave}",
        })
    data_principale = max(date_presenti) if date_presenti else None
    data_minima = min(date_presenti) if date_presenti else None
    return jsonify({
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
        "archivio": [
            {"data": d, "data_lunga": data_lunga(date.fromisoformat(d))}
            for d in date_archivio()
        ],
        "giornali": voci,
    })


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
    data_richiesta = request.args.get("data", "")
    if data_richiesta:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", data_richiesta):
            return "Data non valida", 400
        salvata = _leggi_archivio(nome, data_richiesta)
        if salvata is None:
            # Mai spacciare un'altra edizione per la data richiesta.
            return "Edizione non in archivio per questa data", 404
        dati, content_type = salvata
    else:
        try:
            voce = edizione(nome)
        except Exception:
            return "Prima pagina non disponibile in questo momento", 502
        dati, content_type = voce["bytes"], voce["content_type"]
    risposta = Response(dati, mimetype=content_type)
    risposta.headers["Cache-Control"] = "public, max-age=1800"
    return risposta


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
