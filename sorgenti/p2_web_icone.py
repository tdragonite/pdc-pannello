# ==========================================================================
# WEB, icona e schermate di avvio disegnate a mano
# ==========================================================================

# --------------------------------------------------------------------------
# Icona dell'app (PNG disegnato a mano: serve a iPhone per la schermata Home)
# --------------------------------------------------------------------------

from p1_nucleo import DATO
import functools
import hashlib
import math
import struct
import zlib


def _liscio(d, bordo):
    """1 dentro, 0 fuori, con bordo morbido (d = distanza dal bordo in pixel)."""
    return max(0.0, min(1.0, 0.5 - d / bordo))


def _png(n, tipo_colore, righe, alto=None):
    """PNG n x alto (quadrato se manca alto) a 8 bit da righe gia' pronte (ciascuna col byte di filtro iniziale); tipo_colore 2 = RGB, 6 = RGBA."""
    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", n, alto or n, 8, tipo_colore, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"".join(righe), 9)) + chunk(b"IEND", b""))


# stessi colori della palette in web/css/00_base.css: fondo, riscaldamento, energia, esterna
_FONDO, _CASA, _EN = (18, 16, 14), (228, 100, 63), (201, 147, 33)
_PUNTO = (47, 158, 116)      # punto al centro
_FONDO_ICONA = (72, 36, 24)  # mattone: con il fondo della pagina l'icona spariva nel menu


def _simbolo(x, y, n, r_anello, spessore, r_punto, bordo):
    """Il simbolo (anello sfumato con un punto verde al centro) nel pixel (x, y) di un quadrato di lato n.
    -> (colore RGB dell'anello, opacita' dell'anello, opacita' del punto)."""
    dx, dy = x + .5 - n / 2, y + .5 - n / 2
    d = math.hypot(dx, dy)
    k = dx / n + .5
    return ([a + (b - a) * k for a, b in zip(_CASA, _EN)],
            _liscio(abs(d - n * r_anello) - n * spessore, bordo), _liscio(d - n * r_punto, bordo))


def _simbolo_trasparente(x, y, n):
    """Il simbolo senza sfondo (favicon e schermate di avvio). -> (colore RGB, opacita')."""
    col, a, p = _simbolo(x, y, n, .37, .075, .13, 1.1)
    if p:
        col = [col[i] * (1 - p) + _PUNTO[i] * p for i in range(3)]
        a = max(a, p)
    return col, a


def png_icona(n=180):
    righe = []
    for y in range(n):
        r = bytearray([0])
        t = y / n
        for x in range(n):
            col = [f + d * t for f, d in zip(_FONDO_ICONA, (20, 15, 9))]
            c2, anello, punto = _simbolo(x, y, n, .27, .055, .095, 1.4)
            col = [col[i] * (1 - anello) + c2[i] * anello for i in range(3)]
            col = [col[i] * (1 - punto) + _PUNTO[i] * punto for i in range(3)]
            r += bytes(int(max(0, min(255, v))) for v in col)
        righe.append(bytes(r))
    return _png(n, 2, righe)


def png_favicon(n=64):
    """Icona della scheda del browser: solo il simbolo (anello e punto), sfondo trasparente e piu' grande di quella della Home."""
    righe = []
    for y in range(n):
        r = bytearray([0])
        for x in range(n):
            col, a = _simbolo_trasparente(x, y, n)
            r += bytes(int(max(0, min(255, v))) for v in col) + bytes([int(a * 255)])
        righe.append(bytes(r))
    return _png(n, 6, righe)


# Schermate di avvio per l'iPhone (apple-touch-startup-image): senza, all'apertura dalla Home si vede un lampo bianco.
# Fondo scuro come la pagina e solo anello e punto al centro; i formati sono i pixel reali dei vari iPhone.
AVVIO_FORMATI = DATO("testi.avvio_formati")
AVVIO_PIXEL = {f"{w * d}x{h * d}": (w * d, h * d) for w, h, d in AVVIO_FORMATI}
AVVIO_LINK = "\n".join(
    f'<link rel="apple-touch-startup-image" media="(device-width: {w}px) and (device-height: {h}px) and (-webkit-device-pixel-ratio: {d}) and (orientation: portrait)" '
    f'href="/avvio/{w * d}x{h * d}.png">' for w, h, d in AVVIO_FORMATI)


def png_avvio(w, h):
    fondo = bytes(_FONDO)
    vuota = b"\x00" + fondo * w
    n = round(w * .28)          # lato del riquadro con anello e punto
    x0, y0 = (w - n) // 2, (h - n) // 2
    righe = [vuota] * h
    for y in range(n):
        r = bytearray(b"\x00" + fondo * x0)
        for x in range(n):
            col, a = _simbolo_trasparente(x, y, n)
            r += bytes(int(max(0, min(255, fondo[i] * (1 - a) + col[i] * a))) for i in range(3))
        r += fondo * (w - x0 - n)
        righe[y0 + y] = bytes(r)
    return _png(w, 2, righe, h)


@functools.cache
def avvio(chiave):
    return png_avvio(*AVVIO_PIXEL[chiave])


@functools.cache
def icona():
    return png_icona()


@functools.cache
def impronta_icona():
    """Numero di serie dell'icona nell'indirizzo: se cambia il disegno, il browser la riscarica."""
    return hashlib.sha256(icona()).hexdigest()[:8]


@functools.cache
def favicon():
    return png_favicon()
