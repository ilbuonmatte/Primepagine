"""PP - Prime Pagine: le prime pagine dei quotidiani.

Note oneste sulle fonti, verificate il 29 dicembre 2026:
- La data vera dell'edizione viene sempre da giornalone.it
  (alt="Prima Pagina <nome> GG/MM/AAAA" sulla pagina di ogni testata),
  mai dalla data di consultazione. Mostriamo solo le ultime edizioni
  disponibili, con la loro vera data sotto ogni testata.
- L'immagine giornalone /t/...@2x.webp e' 600x800 (rapporto 0,750):
  la pagina vera ha rapporto 0,635-0,692, quindi il fondo e' tagliato
  del 6-14% in quasi tutte le testate, e in retina si vede sfocata.
  Nessuna variante giornalone e' meglio (/g/ risponde 410, @3x 404,
  la share 800x800 taglia ancora di piu').
- Per questo, dopo aver scaricato giornalone (data vera + immagine di
  riserva), proviamo una fonte "upgrade" con la pagina intera e piu'
  grande, usando la data giornalone per gli URL datati. L'upgrade si
  accetta solo se validato: immagine vera, rapporto larghezza/altezza
  <= 0,74 (pagina intera, fondo compreso), larghezza sufficiente e
  data coerente dove verificabile (data nell'URL, oppure Last-Modified
  dello stesso giorno o della sera prima per gli URL fissi). Se
  l'upgrade fallisce o non passa la validazione, resta giornalone:
  mai un'immagine di data non verificata.
- Upgrade: Gazzetta dello Sport, Il Manifesto, Il Fatto Quotidiano e
  La Stampa da URL datati delle testate; Corriere della Sera, Corriere
  dello Sport e Tuttosport da URL fissi con controllo Last-Modified;
  La Repubblica e Il Sole 24 Ore scoperti dalla pagina copertine di
  gialloscuro.it (per il Sole la data e' nell'URL e deve coincidere;
  per la Repubblica l'URL non porta data, quindi si accetta solo con
  edizione di oggi/ieri e Last-Modified coerente: rischio residuo che
  la copertina scoperta sia di un'edizione diversa se la fonte resta
  indietro, mitigato da quei due controlli).
- Restano su giornalone, senza alternativa verificata: Libero,
  La Verita', Il Giornale, Avvenire, Domani e le tre pugliesi.
- In prima posizione il Matteo Times: ultima edizione e miniatura
  (prima pagina intera) da matteo-times.pages.dev/dati.js, data vera
  dallo slug dell'edizione.
"""

import base64
import hashlib
import html as html_mod
import re
import struct
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import requests
from flask import Flask, Response, jsonify, render_template, request

from logo_png import ICONE_PNG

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
# Gli upgrade sono un miglioramento, mai un blocco: timeout brevi e in
# caso di errore si tiene l'immagine giornalone gia' scaricata.
TIMEOUT_UPGRADE = (3, 8)
# Il timeout di lettura di requests e' tra un blocco e l'altro, non
# totale: una fonte che gocciola puo' tenere occupato un thread per
# minuti. Per questo ogni scaricamento ha anche una scadenza totale
# e un tetto di byte (vedi _get). Le immagini vere stanno sotto i
# 650 KB; 3 MB e' gia' un margine largo e limita la memoria cache
# (una sola copia per testata, 18 testate).
MAX_BYTE_HTML = 1_500_000
MAX_BYTE_IMMAGINE = 3_000_000
# Mai 18 aggiornamenti insieme: alla scadenza della cache tutte le
# testate scadono nello stesso momento e il 30 dicembre 2026 il
# server gratuito (poca CPU, un solo worker) e' rimasto irraggiungibile
# per circa un'ora due volte. Al massimo 4 scaricamenti alla volta;
# gli altri aspettano in coda, chi visita usa la copia in cache.
MAX_AGGIORNAMENTI_SIMULTANEI = 4
# Pagina intera: rapporto larghezza/altezza da quotidiano vero.
RAPPORTO_MAX_INTERA = 0.74
LARGHEZZA_MIN_UPGRADE = 650
# Eccezione Corriere della Sera: intera ma 549px, comunque meglio dei
# 600px col fondo tagliato di giornalone.
LARGHEZZA_MIN_CORRIERE = 520
# La pagina copertine di gialloscuro.it si scarica una volta sola e si
# riusa per qualche minuto (serve a Repubblica e Sole 24 Ore).
DURATA_CACHE_GIALLOSCURO = 5 * 60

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
# Pool unico e limitato per gli aggiornamenti in sottofondo: le
# richieste oltre le 4 simultanee restano in coda, non aprono altri
# thread ne' altre connessioni verso le fonti.
_pool_aggiornamenti = ThreadPoolExecutor(
    max_workers=MAX_AGGIORNAMENTI_SIMULTANEI,
    thread_name_prefix="pp-aggiornamento",
)


class _RispostaLimitata:
    """Risposta gia' scaricata entro scadenza e tetto di byte."""

    def __init__(self, content, headers):
        self.content = content
        self.headers = headers

    @property
    def text(self):
        return self.content.decode("utf-8", errors="replace")

    def raise_for_status(self):
        return None


def _get(sessione, url, headers, timeout, max_bytes):
    """GET con scadenza totale vera e tetto di byte.

    requests con timeout=(connessione, lettura) puo' restare appeso
    molto oltre se la fonte manda un blocco ogni tanto: qui dopo
    connessione+lettura+5 secondi si chiude comunque, e oltre
    max_bytes si interrompe. Solleva in caso di errore HTTP.
    """
    scadenza = time.monotonic() + timeout[0] + timeout[1] + 5
    with sessione.get(url, headers=headers, timeout=timeout,
                      stream=True) as resp:
        resp.raise_for_status()
        blocchi = []
        totale = 0
        for blocco in resp.iter_content(chunk_size=65536):
            if time.monotonic() > scadenza:
                raise TimeoutError(f"Scadenza totale superata: {url}")
            totale += len(blocco)
            if totale > max_bytes:
                raise ValueError(f"Risposta troppo grande ({totale} byte): {url}")
            blocchi.append(blocco)
        return _RispostaLimitata(b"".join(blocchi), resp.headers)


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


def _dimensioni_immagine(dati: bytes):
    """(larghezza, altezza) dai byte di JPEG/PNG/WebP/GIF, o None.

    Parser leggero sugli header, niente dipendenze nuove: ci serve
    solo per validare che l'upgrade sia davvero la pagina intera.
    """
    try:
        if dati[:8] == b"\x89PNG\r\n\x1a\n" and dati[12:16] == b"IHDR":
            return struct.unpack(">II", dati[16:24])
        if dati[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", dati[6:10])
        if dati[:4] == b"RIFF" and dati[8:12] == b"WEBP":
            tipo = dati[12:16]
            if tipo == b"VP8X":
                larghezza = int.from_bytes(dati[24:27], "little") + 1
                altezza = int.from_bytes(dati[27:30], "little") + 1
                return larghezza, altezza
            if tipo == b"VP8L":
                bit = int.from_bytes(dati[21:25], "little")
                return (bit & 0x3FFF) + 1, ((bit >> 14) & 0x3FFF) + 1
            if tipo == b"VP8 ":
                larghezza = struct.unpack("<H", dati[26:28])[0] & 0x3FFF
                altezza = struct.unpack("<H", dati[28:30])[0] & 0x3FFF
                return larghezza, altezza
            return None
        if dati[:2] == b"\xff\xd8":  # JPEG: cerca un marcatore SOF
            i = 2
            while i + 9 < len(dati):
                if dati[i] != 0xFF:
                    i += 1
                    continue
                marcatore = dati[i + 1]
                if marcatore in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                                 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    altezza, larghezza = struct.unpack(">HH", dati[i + 5:i + 9])
                    return larghezza, altezza
                if marcatore in (0xD8, 0x01) or 0xD0 <= marcatore <= 0xD7:
                    i += 2
                    continue
                lunghezza = struct.unpack(">H", dati[i + 2:i + 4])[0]
                if lunghezza < 2:
                    return None
                i += 2 + lunghezza
            return None
    except Exception:
        return None
    return None


def _data_last_modified(resp):
    """Data (Europe/Rome) dell'header Last-Modified, o None."""
    valore = resp.headers.get("Last-Modified")
    if not valore:
        return None
    try:
        momento = parsedate_to_datetime(valore)
    except Exception:
        return None
    if momento is None:
        return None
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=ZoneInfo("UTC"))
    return momento.astimezone(FUSO).date()


def _valida_upgrade(resp, larghezza_minima=LARGHEZZA_MIN_UPGRADE):
    """True solo se e' un'immagine vera, pagina intera e abbastanza grande."""
    if not resp.headers.get("Content-Type", "").startswith("image/"):
        return False
    dimensioni = _dimensioni_immagine(resp.content)
    if not dimensioni:
        return False
    larghezza, altezza = dimensioni
    if larghezza < larghezza_minima or altezza <= 0:
        return False
    return larghezza / altezza <= RAPPORTO_MAX_INTERA


def _prova_url_upgrade(sessione, url, larghezza_minima=LARGHEZZA_MIN_UPGRADE,
                       data_edizione=None, controllo_last_modified=False,
                       referer=None):
    """Scarica e valida un upgrade; restituisce (bytes, content_type) o None."""
    headers = dict(HEADERS)
    if referer:
        headers["Referer"] = referer
    try:
        resp = _get(sessione, url, headers, TIMEOUT_UPGRADE, MAX_BYTE_IMMAGINE)
        resp.raise_for_status()
    except Exception as e:
        print(f"upgrade non scaricato {url}: {e}", flush=True)
        return None
    if controllo_last_modified:
        # URL fisso senza data: senza un Last-Modified dello stesso
        # giorno o della sera prima non possiamo fidarci che sia
        # l'edizione giusta, quindi si resta su giornalone.
        modificata = _data_last_modified(resp)
        if modificata is None or data_edizione is None:
            return None
        if modificata not in (data_edizione, data_edizione - timedelta(days=1)):
            return None
    if not _valida_upgrade(resp, larghezza_minima):
        print(f"upgrade scartato {url}: {_dimensioni_immagine(resp.content)} "
              f"{resp.headers.get('Content-Type')}", flush=True)
        return None
    content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
    return resp.content, content_type


_cache_gialloscuro = {"ts": 0.0, "copertine": {}}
_lock_gialloscuro = threading.Lock()


def _copertine_gialloscuro(sessione):
    """Mappa nome testata -> URL copertina da gialloscuro.it, con cache breve.

    Una sola fetch riusata da Repubblica e Sole 24 Ore; se fallisce si
    tiene la mappa vuota per la durata della cache, senza riprovare a
    ogni testata.
    """
    with _lock_gialloscuro:
        if time.time() - _cache_gialloscuro["ts"] < DURATA_CACHE_GIALLOSCURO:
            return _cache_gialloscuro["copertine"]
        copertine = {}
        try:
            r = _get(
                sessione,
                "https://www.gialloscuro.it/?gs_vista=copertine&gs_tipo=quotidiani",
                HEADERS, TIMEOUT_UPGRADE, MAX_BYTE_HTML,
            )
            r.raise_for_status()
            for tag in re.findall(r"<img[^>]+>", r.text, re.IGNORECASE):
                alt = re.search(r'alt="Copertina di ([^"]+)"', tag)
                src = re.search(r'\bsrc="([^"]+)"', tag)
                if alt and src:
                    copertine[alt.group(1).strip()] = html_mod.unescape(src.group(1))
        except Exception:
            copertine = {}
        _cache_gialloscuro["ts"] = time.time()
        _cache_gialloscuro["copertine"] = copertine
        return copertine


def _upgrade(chiave: str, data_edizione, sessione):
    """Prova la fonte con pagina intera per questa testata.

    Restituisce (bytes, content_type, nome_fonte) oppure None: in quel
    caso resta l'immagine giornalone. La data e' sempre quella vera
    dichiarata da giornalone; senza data non si prova nessun upgrade,
    perche' non potremmo verificarne la coerenza.
    """
    if data_edizione is None:
        return None
    d = data_edizione
    aaaa, mm, gg = d.strftime("%Y"), d.strftime("%m"), d.strftime("%d")
    tentativi = []  # (url, larghezza minima, controllo Last-Modified, fonte)
    if chiave == "gazzettasport":
        tentativi.append((
            f"https://images2.gazzettaobjects.it/images/primepagine/"
            f"{aaaa}/{mm}{gg}/gazzettafc_nazionale_web-Big.jpg",
            LARGHEZZA_MIN_UPGRADE, False, "gazzettaobjects"))
    elif chiave == "manifesto":
        mese = NOMI_MESI[d.month]
        for giorno in dict.fromkeys((str(d.day), gg)):
            tentativi.append((
                f"https://ilmanifesto.it/cdn-cgi/image/format=auto,width=1400,"
                f"quality=75/https://static.ilmanifesto.it/{aaaa}/{mm}/"
                f"il_manifesto_del_{giorno}_{mese}_{aaaa}_cover.jpg",
                LARGHEZZA_MIN_UPGRADE, False, "ilmanifesto"))
    elif chiave == "fattoquotidiano":
        ieri = d - timedelta(days=1)  # cartella del giorno prima, data nel nome
        tentativi.append((
            f"https://st.ilfattoquotidiano.it/wp-content/uploads/"
            f"{ieri:%Y}/{ieri:%m}/{ieri:%d}/ilfatto{aaaa}{mm}{gg}-690x1017.jpg",
            LARGHEZZA_MIN_UPGRADE, False, "ilfattoquotidiano"))
    elif chiave == "stampa":
        tentativi.append((
            f"https://www.lastampa.it/edicola/api/cover.php?newspaper=LASTAMPA"
            f"&edition=NAZIONALE&issue={aaaa}{mm}{gg}&width=990&height=1350",
            LARGHEZZA_MIN_UPGRADE, False, "lastampa",
            "https://www.lastampa.it/edicola/"))
    elif chiave == "corriere":
        tentativi.append((
            "https://static2.rcsobjects.it/images/corrierefc_nazionale_web-Big.jpg",
            LARGHEZZA_MIN_CORRIERE, True, "rcsobjects"))
    elif chiave == "corrieresport":
        tentativi.append((
            f"https://cdn.corrieredellosport.it/next/img/edizioni/cds/"
            f"prima-pagina-naz-810x1189.jpg?v={aaaa}{mm}{gg}",
            LARGHEZZA_MIN_UPGRADE, True, "corrieredellosport"))
    elif chiave == "tuttosport":
        tentativi.append((
            f"https://cdn.tuttosport.com/next/img/edizioni/ts/"
            f"prima-pagina-naz-810x1189.jpg?v={aaaa}{mm}{gg}",
            LARGHEZZA_MIN_UPGRADE, True, "tuttosport"))
    elif chiave == "repubblica":
        # L'URL scoperto non porta data: solo edizione di oggi/ieri e
        # Last-Modified coerente (stesso giorno o sera prima).
        if d not in (oggi_roma(), oggi_roma() - timedelta(days=1)):
            return None
        url = _copertine_gialloscuro(sessione).get("la Repubblica")
        if url:
            tentativi.append((url, LARGHEZZA_MIN_UPGRADE, True, "gialloscuro"))
    elif chiave == "sole24ore":
        url = _copertine_gialloscuro(sessione).get("Il Sole 24 Ore")
        # La data deve essere nell'URL e coincidere con l'edizione vera.
        m = re.search(r"/S24/(\d{4})(\d{2})(\d{2})/", url or "")
        if url and m and date(int(m.group(1)), int(m.group(2)),
                              int(m.group(3))) == d:
            tentativi.append((url, LARGHEZZA_MIN_UPGRADE, False, "gialloscuro",
                              "https://www.gialloscuro.it/"))
    for tentativo in tentativi:
        url, larghezza_minima, controllo_lm, fonte = tentativo[:4]
        referer = tentativo[4] if len(tentativo) > 4 else None
        esito = _prova_url_upgrade(
            sessione, url, larghezza_minima=larghezza_minima,
            data_edizione=d, controllo_last_modified=controllo_lm,
            referer=referer)
        if esito:
            return esito[0], esito[1], fonte
    return None


def _scarica_matteo_times(pagina_url: str):
    """Ultima edizione del Matteo Times da dati.js: prima voce dell'elenco."""
    sessione = requests.Session()
    r = _get(sessione, pagina_url, HEADERS, TIMEOUT, MAX_BYTE_HTML)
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
    resp = _get(sessione, urljoin(pagina_url, miniatura), HEADERS, TIMEOUT, MAX_BYTE_IMMAGINE)
    resp.raise_for_status()
    if not resp.headers.get("Content-Type", "").startswith("image/"):
        raise ValueError("La miniatura non e' un'immagine")
    return {
        "bytes": resp.content,
        "content_type": resp.headers.get("Content-Type", "image/jpeg"),
        "data_edizione": date(int(anno), int(mese), int(giorno)),
        "numero": numero,
        "fonte": "matteo-times",
        "ts": time.time(),
    }


def _scarica(chiave: str):
    """Scarica pagina fonte + immagine di una testata. Solleva in caso di errore."""
    _, _, pagina_url, _ = PER_CHIAVE[chiave]
    if chiave == "matteotimes":
        return _scarica_matteo_times(pagina_url)
    sessione = requests.Session()
    r = _get(sessione, pagina_url, HEADERS, TIMEOUT, MAX_BYTE_HTML)
    r.raise_for_status()
    data_edizione = _data_da_html(r.text)
    url_intera, url_riserva = _url_immagine(r.text, pagina_url)
    ultimo_errore = None
    for url in (url_intera, url_riserva):
        if not url:
            continue
        try:
            resp = _get(sessione, url, HEADERS, TIMEOUT, MAX_BYTE_IMMAGINE)
            resp.raise_for_status()
            if not resp.headers.get("Content-Type", "").startswith("image/"):
                raise ValueError("La fonte non ha restituito un'immagine")
            voce = {
                "bytes": resp.content,
                "content_type": resp.headers.get(
                    "Content-Type", "image/webp").split(";")[0].strip(),
                "data_edizione": data_edizione,
                "fonte": "giornalone",
                "ts": time.time(),
            }
            # Upgrade pagina intera, se disponibile e validato: la
            # data resta quella vera di giornalone, e in caso di
            # qualsiasi problema resta l'immagine giornalone.
            try:
                esito = _upgrade(chiave, data_edizione, sessione)
            except Exception:
                esito = None
            if esito:
                voce["bytes"], voce["content_type"], voce["fonte"] = esito
            return voce
        except Exception as e:  # prova la riserva, poi arrendersi per questa testata
            ultimo_errore = e
    raise ultimo_errore or ValueError("Immagine non scaricabile")


def _registra(chiave: str, nuova: dict):
    global _ultima_verifica
    nuova["etag"] = hashlib.sha256(nuova["bytes"]).hexdigest()[:16]
    nuova["dimensioni"] = _dimensioni_immagine(nuova["bytes"])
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

    # Nel pool limitato, non un thread nuovo per testata: al massimo
    # MAX_AGGIORNAMENTI_SIMULTANEI scaricamenti alla volta.
    _pool_aggiornamenti.submit(lavoro)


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
    """Tutte le testate; un errore non fa cadere le altre.

    Con la cache piena (anche scaduta) si risponde subito dalla
    copia, senza pool: edizione() fa partire l'aggiornamento in
    sottofondo limitato e restituisce la copia. Solo le testate
    senza copia si scaricano aspettando, al massimo 4 alla volta e
    con una scadenza complessiva: oltre, quella testata risulta non
    disponibile per questa risposta invece di bloccare /api/dati.
    """
    risultati = {}
    mancanti = []
    for chiave, *_ in TESTATE:
        with _lock:
            in_cache = chiave in _cache
        if in_cache:
            risultati[chiave] = edizione(chiave)
        else:
            mancanti.append(chiave)
    if mancanti:
        scadenza = time.monotonic() + 30
        pool = ThreadPoolExecutor(max_workers=MAX_AGGIORNAMENTI_SIMULTANEI)
        futuri = {pool.submit(edizione, c): c for c in mancanti}
        for futuro, chiave in futuri.items():
            try:
                risultati[chiave] = futuro.result(
                    timeout=max(0.1, scadenza - time.monotonic()))
            except Exception:
                risultati[chiave] = None
        # Senza aspettare: uno scaricamento lento finisce in
        # sottofondo e riempie la cache per la visita dopo.
        pool.shutdown(wait=False)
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


@app.route("/icona-<int:dimensione>.png")
def icona(dimensione):
    """Icona app PNG del logo, incorporata in base64 in logo_png.py
    perche la pubblicazione accetta solo file di testo."""
    codificata = ICONE_PNG.get(dimensione)
    if codificata is None:
        return "Icona non trovata", 404
    dati = base64.b64decode(codificata)
    etag = hashlib.sha256(dati).hexdigest()[:16]
    if request.headers.get("If-None-Match", "").strip('"') == etag:
        risposta = Response(status=304)
    else:
        risposta = Response(dati, mimetype="image/png")
    risposta.headers["Cache-Control"] = "public, max-age=86400, stale-while-revalidate=604800"
    risposta.headers["ETag"] = f'"{etag}"'
    return risposta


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
            "fonte": voce.get("fonte") if voce else None,
            "larghezza": voce["dimensioni"][0] if voce and voce.get("dimensioni") else None,
            "altezza": voce["dimensioni"][1] if voce and voce.get("dimensioni") else None,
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


@app.after_request
def _intestazioni(risposta):
    risposta.headers.setdefault("X-Content-Type-Options", "nosniff")
    risposta.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.path == "/":
        # La pagina deve aggiornarsi subito dopo una pubblicazione,
        # anche nell'app installata: niente copia vecchia.
        risposta.headers["Cache-Control"] = "no-cache"
    return risposta


threading.Thread(target=_riscalda, daemon=True).start()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
