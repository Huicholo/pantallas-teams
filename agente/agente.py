"""Agente de control remoto para Windows.

Corre en la computadora de quien comparte. La página de la sala le pasa los clics
y teclas de quien tiene permiso de controlar, y el agente los ejecuta.

Solo escucha en 127.0.0.1 y solo acepta conexiones de los orígenes permitidos.
Cerrar esta ventana corta el control al instante.

Además dibuja encima del escritorio las anotaciones, el láser y los cursores con
nombre de quienes ven tu pantalla. Esa capa no sale en la captura (Windows la
excluye), así que los demás no la ven doble. También pasa el portapapeles entre
computadoras y guarda en Descargas los archivos que te manda quien te controla.

Dentro de Teams el navegador no puede capturar la pantalla, así que el agente la
captura y le manda a la página cada cuadro en JPEG; la página lo convierte en video.

Uso: python agente.py [--origen https://tu-sitio/]
"""
import argparse
import hashlib
import urllib.request
import asyncio
import base64
import concurrent.futures
import ctypes
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import io
import tkinter as tk
from ctypes import wintypes

from PIL import Image, ImageDraw, ImageGrab
from websockets.asyncio.server import serve

PUERTO = 47820
VERSION = 3  # sube con cada release "agente-vN" en GitHub
REPO = "Huicholo/pantallas-teams"
ORIGENES = ["https://huicholo.github.io", "http://localhost:8765", "http://127.0.0.1:8765"]

user32 = ctypes.WinDLL("user32", use_last_error=True)
try:
    ctypes.windll.shcore.SetProcessDpiAwareness(2)  # coordenadas en pixeles reales
except Exception:
    user32.SetProcessDPIAware()

# ---------- SendInput ----------
ULONG_PTR = ctypes.c_size_t


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG), ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ULONG_PTR)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wintypes.DWORD), ("wParamL", wintypes.WORD), ("wParamH", wintypes.WORD)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _U)]


MOUSE, TECLADO = 0, 1
M_MOVE, M_ABS, M_VIRTUAL, M_WHEEL = 0x0001, 0x8000, 0x4000, 0x0800
M_BOTON = {"izq": (0x0002, 0x0004), "der": (0x0008, 0x0010), "medio": (0x0020, 0x0040)}
K_EXT, K_UP, K_UNICODE = 0x0001, 0x0002, 0x0004

VK = {
    "Enter": 0x0D, "Backspace": 0x08, "Tab": 0x09, "Escape": 0x1B, "Shift": 0x10,
    "Control": 0x11, "Alt": 0x12, "AltGraph": 0xA5, "Meta": 0x5B, "CapsLock": 0x14,
    "ArrowLeft": 0x25, "ArrowUp": 0x26, "ArrowRight": 0x27, "ArrowDown": 0x28,
    "Delete": 0x2E, "Insert": 0x2D, "Home": 0x24, "End": 0x23, "PageUp": 0x21, "PageDown": 0x22,
    **{f"F{i}": 0x6F + i for i in range(1, 13)},
}
EXTENDIDAS = {0x25, 0x26, 0x27, 0x28, 0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x5B, 0xA5}


def enviar(*entradas):
    arr = (INPUT * len(entradas))(*entradas)
    user32.SendInput(len(entradas), arr, ctypes.sizeof(INPUT))


def raton(flags, dx=0, dy=0, data=0):
    i = INPUT(type=MOUSE)
    i.u.mi = MOUSEINPUT(dx, dy, data & 0xFFFFFFFF, flags, 0, 0)
    return i


def tecla(vk=0, scan=0, flags=0):
    i = INPUT(type=TECLADO)
    i.u.ki = KEYBDINPUT(vk, scan, flags, 0, 0)
    return i


# ---------- Monitores ----------
class RECT(ctypes.Structure):
    _fields_ = [("left", wintypes.LONG), ("top", wintypes.LONG), ("right", wintypes.LONG), ("bottom", wintypes.LONG)]


def monitores():
    lista = []
    Proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC, ctypes.POINTER(RECT), wintypes.LPARAM)

    def cb(_h, _dc, r, _p):
        x = r.contents
        lista.append((x.left, x.top, x.right - x.left, x.bottom - x.top))
        return True

    user32.EnumDisplayMonitors(None, None, Proc(cb), 0)
    # La principal (la que empieza en 0,0) primero
    lista.sort(key=lambda m: (m[0] != 0 or m[1] != 0))
    return lista


cola = queue.Queue()  # mensajes del servidor para la capa (hilo principal)


class Estado:
    def __init__(self):
        self.monitor = monitores()[0]
        self.presionadas = set()
        self.botones = set()
        self.archivos = {}
        self.ultimo_clip = None
        self.remoto = None
        self.guardado = None
        self.capturando = False
        self.en_camino = 0
        self.fps = 15
        self.ancho = 1920
        self.jpeg = 70

    def usar_monitor(self, i):
        mons = monitores()
        self.monitor = mons[i] if 0 <= i < len(mons) else mons[0]
        cola.put(("monitor", self.monitor))
        print(f"Compartiendo pantalla {self.monitor[2]}x{self.monitor[3]} desde el agente")

    def elegir_monitor(self, w, h):
        mons = monitores()
        for m in mons:
            if abs(m[2] - w) <= 2 and abs(m[3] - h) <= 2:
                self.monitor = m
                break
        else:
            self.monitor = mons[0]
        cola.put(("monitor", self.monitor))
        print(f"Pantalla compartida: {self.monitor[2]}x{self.monitor[3]} en ({self.monitor[0]},{self.monitor[1]})")

    def mover(self, x, y):
        mx, my, mw, mh = self.monitor
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        px = mx + min(max(x, 0.0), 1.0) * (mw - 1)
        py = my + min(max(y, 0.0), 1.0) * (mh - 1)
        self.remoto = (int(px), int(py))
        # El mouse remoto no mueve tu cursor: solo se dibuja con su nombre.
        # Solo mientras arrastra (botón presionado) el cursor es suyo.
        if self.botones:
            self.poner_cursor(*self.remoto)

    def poner_cursor(self, px, py):
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        ax = int((px - vx) * 65535 / max(vw - 1, 1))
        ay = int((py - vy) * 65535 / max(vh - 1, 1))
        enviar(raton(M_MOVE | M_ABS | M_VIRTUAL, ax, ay))

    def tomar_cursor(self):
        """Guarda dónde está tu cursor y lo lleva al punto del mouse remoto."""
        if self.guardado is None:
            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            self.guardado = (pt.x, pt.y)
        if self.remoto:
            self.poner_cursor(*self.remoto)

    def devolver_cursor(self):
        if self.guardado is not None and not self.botones:
            user32.SetCursorPos(*self.guardado)
            self.guardado = None

    def boton(self, b, abajo):
        if b not in M_BOTON:
            return
        if abajo:
            self.tomar_cursor()
        elif self.remoto:
            self.poner_cursor(*self.remoto)
        enviar(raton(M_BOTON[b][0 if abajo else 1]))
        (self.botones.add if abajo else self.botones.discard)(b)
        if not abajo:
            time.sleep(0.01)
            self.devolver_cursor()

    def rueda(self, dy):
        dy = max(-10, min(10, int(dy)))
        # La rueda va a la ventana que está bajo el cursor
        self.tomar_cursor()
        enviar(raton(M_WHEEL, data=-dy * 120))
        time.sleep(0.01)
        self.devolver_cursor()

    def tecla(self, k, abajo):
        if k in VK:
            vk = VK[k]
        elif len(k) == 1:
            r = user32.VkKeyScanW(ord(k))
            if r == -1:
                return
            vk = r & 0xFF
        else:
            return
        flags = (0 if abajo else K_UP) | (K_EXT if vk in EXTENDIDAS else 0)
        enviar(tecla(vk=vk, flags=flags))
        (self.presionadas.add if abajo else self.presionadas.discard)(vk)

    def texto(self, s):
        for ch in s[:20]:
            if ch == "\r" or ch == "\n":
                enviar(tecla(vk=0x0D), tecla(vk=0x0D, flags=K_UP))
                continue
            datos = ch.encode("utf-16-le")
            for i in range(0, len(datos), 2):
                code = int.from_bytes(datos[i:i + 2], "little")
                enviar(tecla(scan=code, flags=K_UNICODE), tecla(scan=code, flags=K_UNICODE | K_UP))

    def archivo(self, m):
        fid = str(m.get("id", ""))[:20]
        i, n = int(m["i"]), int(m["n"])
        if i == 0:
            ruta = ruta_unica(nombre_seguro(str(m.get("nombre", "archivo"))))
            self.archivos[fid] = {"f": open(ruta, "wb"), "ruta": ruta, "tam": 0}
            print(f"Recibiendo {os.path.basename(ruta)}")
        a = self.archivos.get(fid)
        if not a:
            return None
        datos = base64.b64decode(m.get("b64", ""))
        a["tam"] += len(datos)
        if a["tam"] > MAX_ARCHIVO:
            self.cerrar_archivo(fid, borrar=True)
            return {"t": "archivoError", "id": fid, "motivo": "pasa de 200 MB"}
        a["f"].write(datos)
        if i >= n - 1:
            self.cerrar_archivo(fid)
            print(f"Guardado en {a['ruta']}")
            subprocess.Popen(f'explorer /select,"{a["ruta"]}"')
            return {"t": "archivoListo", "id": fid, "nombre": os.path.basename(a["ruta"])}
        return None

    def cerrar_archivo(self, fid, borrar=False):
        a = self.archivos.pop(fid, None)
        if not a:
            return
        a["f"].close()
        if borrar:
            try:
                os.remove(a["ruta"])
            except OSError:
                pass

    def soltar(self):
        for vk in list(self.presionadas):
            enviar(tecla(vk=vk, flags=K_UP | (K_EXT if vk in EXTENDIDAS else 0)))
        for b in list(self.botones):
            enviar(raton(M_BOTON[b][1]))
        self.presionadas.clear()
        self.botones.clear()
        self.devolver_cursor()


# ---------- Portapapeles ----------
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
CF_UNICODETEXT, GMEM_MOVEABLE = 13, 0x0002


def abrir_portapapeles():
    for _ in range(20):
        if user32.OpenClipboard(None):
            return True
        time.sleep(0.02)
    return False


def poner_portapapeles(texto):
    datos = texto.encode("utf-16-le") + b"\0\0"
    if not abrir_portapapeles():
        return False
    try:
        user32.EmptyClipboard()
        h = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(datos))
        p = kernel32.GlobalLock(h)
        ctypes.memmove(p, datos, len(datos))
        kernel32.GlobalUnlock(h)
        return bool(user32.SetClipboardData(CF_UNICODETEXT, h))
    finally:
        user32.CloseClipboard()


def leer_portapapeles():
    if not abrir_portapapeles():
        return None
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return None
        p = kernel32.GlobalLock(h)
        try:
            return ctypes.wstring_at(p) if p else None
        finally:
            kernel32.GlobalUnlock(h)
    finally:
        user32.CloseClipboard()


# ---------- Archivos recibidos ----------
MAX_ARCHIVO = 200 * 1024 * 1024
RESERVADOS = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)), *(f"LPT{i}" for i in range(1, 10))}


def nombre_seguro(nombre):
    base = nombre.replace("\\", "/").split("/")[-1]
    base = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", base).strip(" .")[:120] or "archivo"
    if base.split(".")[0].upper() in RESERVADOS:
        base = "_" + base
    return base


def ruta_unica(nombre):
    carpeta = os.path.join(os.path.expanduser("~"), "Downloads")
    if not os.path.isdir(carpeta):
        carpeta = os.path.expanduser("~")
    raiz, ext = os.path.splitext(nombre)
    ruta, i = os.path.join(carpeta, nombre), 2
    while os.path.exists(ruta):
        ruta = os.path.join(carpeta, f"{raiz} ({i}){ext}")
        i += 1
    return ruta


# ---------- Capa sobre el escritorio ----------
VIDA_LASER = 0.9
TRANSPARENTE = "#000001"
GWL_EXSTYLE = -20
# Transparente a los clics, en capas, sin botón en la barra de tareas y sin robar el foco
WS_EX_CAPA = 0x00000020 | 0x00080000 | 0x00000080 | 0x08000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011
COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
FLECHA_CURSOR = [(0, 0), (0, 17), (4.5, 13), (8, 20), (10.5, 19), (7, 12), (12.5, 12)]


class Ventana:
    """Ventana sin bordes, transparente, encima de todo y fuera de la captura."""

    def __init__(self, root, alfa=1.0):
        self.top = tk.Toplevel(root)
        self.top.withdraw()
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.top.attributes("-transparentcolor", TRANSPARENTE)
        if alfa < 1:
            self.top.attributes("-alpha", alfa)
        self.lienzo = tk.Canvas(self.top, bg=TRANSPARENTE, highlightthickness=0, bd=0)
        self.lienzo.pack(fill="both", expand=True)
        self.visible = False
        self.geo = None
        self.excluida = None

    def mostrar(self, geo):
        if geo != self.geo:
            self.top.geometry(geo)
            self.geo = geo
        if not self.visible:
            self.top.deiconify()
            self.top.update_idletasks()
            self.visible = True
            self.ajustar_estilo()
        return self.excluida

    def ajustar_estilo(self):
        hwnd = int(self.top.wm_frame(), 16)
        ex = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        user32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | WS_EX_CAPA)
        if self.excluida is None:
            self.excluida = bool(user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))

    def ocultar(self):
        if self.visible:
            self.top.withdraw()
            self.visible = False


class Capa:
    def __init__(self, dibujar=True):
        self.root = tk.Tk()
        self.root.withdraw()
        self.dibujar = dibujar
        self.ocupado = False
        self.monitor = monitores()[0]
        self.escena = None
        self.recibida = 0.0
        self.animando = False
        self.pendiente = False
        # El resaltador va en su propia ventana semitransparente, debajo de la otra
        self.marca = Ventana(self.root, alfa=0.4)
        self.trazo = Ventana(self.root)
        self.fuente_nombre = ("Segoe UI", -14, "bold")
        self.peticion = None
        self.root.after(30, self.revisar)
        self.root.after(2000, self.encima)

    def revisar(self):
        try:
            while True:
                tipo, dato = cola.get_nowait()
                if tipo == "ocupado":
                    self.ocupado = True
                    self.root.destroy()
                    return
                if tipo == "peticion":
                    self.mostrar_peticion(*dato)
                    continue
                if tipo == "peticionCerrar":
                    self.cerrar_peticion()
                    continue
                if tipo == "monitor":
                    self.monitor = dato
                elif tipo == "escena":
                    self.escena = dato
                    self.recibida = r = time.monotonic()
                    if dato and dato.get("cursores"):
                        # Si nada cambia en 5 s, repintar para quitar los cursores
                        self.root.after(5100, lambda r=r: self.recibida == r and self.marcar())
                self.pendiente = True
        except queue.Empty:
            pass
        if self.pendiente or self.animando:
            self.pendiente = False
            try:
                self.pintar()
            except (TypeError, ValueError, KeyError, IndexError, tk.TclError) as e:
                print("Escena ignorada:", e)
        self.root.after(30, self.revisar)

    def mostrar_peticion(self, nombre, responder):
        """Ventana de Windows encima de todo: alguien pide controlar tu pantalla."""
        self.cerrar_peticion()
        w = tk.Toplevel(self.root)
        w.title("Multipantalla")
        w.attributes("-topmost", True)
        w.resizable(False, False)
        w.configure(bg="#0b2a4a")
        azul, claro = "#1e6fd9", "#e8f1fc"
        tk.Label(w, text=f"{nombre} pide controlar tu pantalla", bg="#0b2a4a", fg="white",
                 font=("Segoe UI", 13, "bold"), padx=24, pady=18).pack()
        fila = tk.Frame(w, bg="#0b2a4a", padx=24, pady=0)
        fila.pack(pady=(0, 18))

        def contestar(ok):
            if self.peticion is w:
                self.peticion = None
                print(f"Control {'permitido' if ok else 'negado'} a {nombre}")
                responder(ok)
            w.destroy()

        tk.Button(fila, text="Permitir", command=lambda: contestar(True), bg=azul, fg="white", activebackground=azul,
                  relief="flat", font=("Segoe UI", 11, "bold"), padx=18, pady=6).pack(side="left", padx=6)
        tk.Button(fila, text="Negar", command=lambda: contestar(False), bg=claro, fg="#0b2a4a",
                  relief="flat", font=("Segoe UI", 11), padx=18, pady=6).pack(side="left", padx=6)
        w.protocol("WM_DELETE_WINDOW", lambda: contestar(False))
        w.update_idletasks()
        mx, my, mw, mh = monitores()[0]
        w.geometry(f"+{mx + (mw - w.winfo_width()) // 2}+{my + mh // 3}")
        try:
            user32.SetWindowDisplayAffinity(int(w.wm_frame(), 16), WDA_EXCLUDEFROMCAPTURE)
        except (ValueError, tk.TclError):
            pass
        w.lift()
        w.focus_force()
        try:
            import winsound
            winsound.MessageBeep(0x40)
        except (ImportError, RuntimeError):
            pass
        self.peticion = w

    def cerrar_peticion(self):
        if self.peticion is not None:
            try:
                self.peticion.destroy()
            except tk.TclError:
                pass
            self.peticion = None

    def marcar(self):
        self.pendiente = True

    def encima(self):
        for v in (self.marca, self.trazo):
            if v.visible:
                v.top.attributes("-topmost", True)
        if self.trazo.visible:
            self.trazo.top.lift()
        self.root.after(2000, self.encima)

    def pintar(self):
        e = self.escena if self.dibujar else None
        trazos = (e or {}).get("trazos") or []
        # El láser se apaga solo y los cursores quietos desaparecen, aunque la página no mande nada
        pasado = time.monotonic() - self.recibida
        cursores = ((e or {}).get("cursores") or []) if pasado < 5 else []
        extra = pasado / VIDA_LASER
        laser = []
        for rastro in ((e or {}).get("laser") or [])[:10]:
            vivos = [(q[0], q[1], float(q[2]) + extra) for q in rastro[:80] if float(q[2]) + extra < 1]
            if vivos:
                laser.append(vivos)
        self.animando = bool(laser)
        mx, my, mw, mh = self.monitor
        geo = f"{mw}x{mh}+{mx}+{my}"
        self.marca.lienzo.delete("all")
        self.trazo.lienzo.delete("all")
        hay_marca = any(t.get("h") == "marcador" for t in trazos[:500])
        hay_trazo = bool(cursores or laser) or any(t.get("h") != "marcador" for t in trazos[:500])
        for v, hay in ((self.marca, hay_marca), (self.trazo, hay_trazo)):
            if not hay:
                v.ocultar()
            elif v.mostrar(geo) is False:
                # Windows viejo: no se puede excluir de la captura; mejor no dibujar
                v.ocultar()
                if self.dibujar:
                    print("Este Windows no permite ocultar la capa de la captura; no se dibuja en el escritorio.")
                self.dibujar = False
                return
        if self.trazo.visible:
            self.trazo.top.lift()
        lw = max(2, mh * 0.004)
        for t in trazos[:500]:
            self.dibujar_trazo(t, mw, mh, lw)
        for rastro in laser:
            self.dibujar_laser(rastro, mw, mh)
        for c in cursores[:30]:
            self.dibujar_cursor(c, mw, mh)

    def dibujar_trazo(self, t, mw, mh, lw):
        h = t.get("h")
        c = str(t.get("c", "#e53935"))
        c = c if COLOR.match(c) and c.lower() != TRANSPARENTE else "#e53935"
        pts = [(float(q[0]) * mw, float(q[1]) * mh) for q in (t.get("pts") or [])[:3000]]
        if not pts:
            return
        L = self.trazo.lienzo
        redondo = dict(capstyle="round", joinstyle="round")
        if h == "marcador":
            ancho = max(8, mh * 0.025)
            if len(pts) == 1:
                x, y = pts[0]
                self.marca.lienzo.create_oval(x - ancho / 2, y - ancho / 2, x + ancho / 2, y + ancho / 2, fill=c, outline="")
            else:
                self.marca.lienzo.create_line(*[v for q in pts for v in q], fill=c, width=ancho, **redondo)
        elif h in ("lapiz", "linea"):
            if len(pts) == 1:
                x, y = pts[0]
                L.create_oval(x - lw / 2, y - lw / 2, x + lw / 2, y + lw / 2, fill=c, outline="")
            else:
                L.create_line(*[v for q in pts for v in q], fill=c, width=lw, **redondo)
        elif h == "flecha" and len(pts) > 1:
            largo = max(10, mh * 0.025)
            L.create_line(*pts[0], *pts[1], fill=c, width=lw, arrow="last",
                          arrowshape=(largo, largo, largo * 0.45), **redondo)
        elif h == "rect" and len(pts) > 1:
            L.create_rectangle(*pts[0], *pts[1], outline=c, width=lw)
        elif h == "circulo" and len(pts) > 1:
            L.create_oval(*pts[0], *pts[1], outline=c, width=lw)
        elif h == "texto":
            s = str(t.get("s", ""))[:200]
            tam = int(max(14, mh * 0.045))
            fuente = ("Segoe UI", -tam, "bold")
            borde = "#ffffff" if c.lower() == "#111111" else "#111111"
            x, y = pts[0]
            d = max(1, tam // 14)
            for dx, dy in ((-d, 0), (d, 0), (0, -d), (0, d), (-d, -d), (d, d), (-d, d), (d, -d)):
                L.create_text(x + dx, y + dy, text=s, anchor="nw", fill=borde, font=fuente)
            L.create_text(x, y, text=s, anchor="nw", fill=c, font=fuente)

    def dibujar_laser(self, rastro, mw, mh):
        L = self.trazo.lienzo
        pts = [(float(q[0]) * mw, float(q[1]) * mh, float(q[2])) for q in rastro[:80]]
        base = max(2, mh * 0.008)
        for (x1, y1, _), (x2, y2, a) in zip(pts, pts[1:]):
            if a < 0.85:
                L.create_line(x1, y1, x2, y2, fill="#ff1744", width=base * (1 - a * 0.7), capstyle="round")
        if pts and pts[-1][2] < 0.35:
            x, y, _ = pts[-1]
            r = max(5, mh * 0.009)
            L.create_oval(x - r, y - r, x + r, y + r, fill="#ff1744", outline="#ffffff", width=2)

    def dibujar_cursor(self, cur, mw, mh):
        L = self.trazo.lienzo
        c = str(cur.get("c", "#1e88e5"))
        c = c if COLOR.match(c) and c.lower() != TRANSPARENTE else "#1e88e5"
        x, y = float(cur["x"]) * mw, float(cur["y"]) * mh
        k = 1.3
        L.create_polygon(*[v for px, py in FLECHA_CURSOR for v in (x + px * k, y + py * k)], fill=c, outline="#ffffff", width=1.5)
        nombre = str(cur.get("n", ""))[:40]
        texto = L.create_text(x + 24, y + 36, text=nombre, anchor="w", fill="#ffffff", font=self.fuente_nombre)
        x1, y1, x2, y2 = L.bbox(texto)
        fondo = L.create_rectangle(x1 - 7, y1 - 3, x2 + 7, y2 + 3, fill=c, outline=c)
        L.tag_lower(fondo, texto)


# ---------- Captura de pantalla (para compartir dentro de Teams) ----------
class CURSORINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("flags", wintypes.DWORD), ("hCursor", wintypes.HANDLE), ("pt", wintypes.POINT)]


def posicion_cursor():
    ci = CURSORINFO(cbSize=ctypes.sizeof(CURSORINFO))
    if user32.GetCursorInfo(ctypes.byref(ci)) and ci.flags & 1:
        return ci.pt.x, ci.pt.y
    return None


def flecha(d, x, y, k):
    pts = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
    d.polygon([(x + px * k, y + py * k) for px, py in pts], fill="white", outline="black", width=max(1, round(k)))


class Captura:
    """Captura con DXGI (rápida, solo cuando la pantalla cambia); si no se puede, con GDI."""

    def __init__(self):
        self.camaras = {}
        self.ultimo = None      # (monitor, imagen PIL a tamaño real)
        self.cursor = None
        self.enviado = 0.0

    def camara(self, monitor):
        if monitor in self.camaras:
            return self.camaras[monitor]
        cam = None
        try:
            import dxcam
            for dev in range(4):
                for out in range(8):
                    try:
                        c = dxcam.create(device_idx=dev, output_idx=out, output_color="BGRA")
                    except Exception as e:
                        if out == 0 and dev == 0:
                            print("DXGI no disponible:", repr(e))
                        break
                    d = c._output.desc.DesktopCoordinates
                    if (d.left, d.top) == (monitor[0], monitor[1]):
                        cam = c
                        break
                if cam:
                    break
        except Exception as e:
            import traceback
            traceback.print_exc()
            print("Sin DXGI, uso captura GDI:", repr(e))
        print("Captura rápida (DXGI)" if cam else "Captura compatible (GDI)")
        self.camaras[monitor] = cam
        return cam

    def imagen(self, monitor):
        """Devuelve la imagen actual del monitor, o None si nada cambió."""
        cam = self.camara(monitor)
        if cam is not None:
            try:
                f = cam.grab()
            except Exception as e:
                print("DXGI falló, uso GDI:", e)
                self.camaras[monitor] = cam = None
                f = None
            if f is not None:
                return Image.frombuffer("RGB", (f.shape[1], f.shape[0]), f.tobytes(), "raw", "BGRX")
            if cam is not None:
                return None
        mx, my, mw, mh = monitor
        return ImageGrab.grab(bbox=(mx, my, mx + mw, my + mh), all_screens=True)

    def cuadro(self, monitor, ancho, calidad):
        """JPEG del monitor con el puntero, o None si no hay nada nuevo que mandar."""
        img = self.imagen(monitor)
        p = posicion_cursor()
        ahora = time.monotonic()
        if img is None:
            if not self.ultimo or self.ultimo[0] != monitor:
                return None
            # Sin cambios en pantalla: solo reenviar si se movió el puntero o pasó 1 s
            if p == self.cursor and ahora - self.enviado < 1.0:
                return None
            img = self.ultimo[1]
        else:
            self.ultimo = (monitor, img)
        self.cursor = p
        self.enviado = ahora
        mx, my, mw, mh = monitor
        k = 1.0
        if mw > ancho:
            k = ancho / mw
            img = img.resize((ancho, round(mh * k)), Image.BILINEAR)
        else:
            img = img.copy()
        if p and mx <= p[0] < mx + mw and my <= p[1] < my + mh:
            flecha(ImageDraw.Draw(img), (p[0] - mx) * k, (p[1] - my) * k, max(1.0, 1.4 * k))
        b = io.BytesIO()
        img.save(b, "JPEG", quality=calidad)
        return b.getvalue()


captura = Captura()
# DXGI tiene que usarse siempre desde el mismo hilo
hilo_captura = concurrent.futures.ThreadPoolExecutor(max_workers=1)


async def transmitir(ws, estado):
    """Manda cuadros mientras la página los vaya pidiendo (máximo 2 en camino)."""
    loop = asyncio.get_running_loop()
    while estado.capturando:
        inicio = time.monotonic()
        if estado.en_camino < 2:
            try:
                datos = await loop.run_in_executor(hilo_captura, captura.cuadro, estado.monitor, estado.ancho, estado.jpeg)
            except OSError as e:
                print("No se pudo capturar:", e)
                await asyncio.sleep(0.5)
                continue
            if not estado.capturando:
                break
            if datos:
                estado.en_camino += 1
                await ws.send(datos)
        await asyncio.sleep(max(0.005, 1 / estado.fps - (time.monotonic() - inicio)))


def atender(estado, m):
    t = m.get("t")
    if t == "mover":
        estado.mover(float(m["x"]), float(m["y"]))
    elif t == "boton":
        estado.boton(m.get("b"), bool(m.get("abajo")))
    elif t == "rueda":
        estado.rueda(m.get("dy", 0))
    elif t == "tecla":
        estado.tecla(str(m.get("k", "")), bool(m.get("abajo")))
    elif t == "texto":
        estado.texto(str(m.get("s", "")))
    elif t == "pantalla":
        estado.elegir_monitor(int(m["w"]), int(m["h"]))
    elif t == "soltar":
        estado.soltar()
    elif t == "portapapeles":
        texto = str(m.get("s", ""))[:100000]
        if poner_portapapeles(texto):
            estado.ultimo_clip = texto
    elif t == "escena":
        cola.put(("escena", None if m.get("vacia") else m))


async def devolver_portapapeles(ws, estado):
    """Tras un Ctrl+C o Ctrl+X remoto, manda lo copiado a quien controla."""
    await asyncio.sleep(0.4)
    texto = leer_portapapeles()
    if texto and texto != estado.ultimo_clip and len(texto) <= 100000:
        estado.ultimo_clip = texto
        await ws.send(json.dumps({"t": "portapapeles", "s": texto}))


conexiones = 0


def revisar_actualizaciones():
    """Mientras está abierto, revisa cada 6 h; solo se reinicia si ninguna sala lo está usando."""
    while True:
        time.sleep(6 * 3600)
        if conexiones == 0 and actualizar():
            os._exit(0)


async def manejar(ws):
    global conexiones
    conexiones += 1
    estado = Estado()
    print(f"Página conectada desde {ws.request.headers.get('Origin')}")
    try:
        async for crudo in ws:
            try:
                m = json.loads(crudo)
                if m.get("t") == "capturar":
                    estado.fps = min(30, max(2, int(m.get("fps", 15))))
                    estado.ancho = min(3840, max(640, int(m.get("ancho", 1920))))
                    estado.jpeg = min(90, max(30, int(m.get("jpeg", 70))))
                    mons = monitores()
                    if "monitor" in m or not estado.capturando:
                        estado.usar_monitor(int(m.get("monitor", 0)))
                    await ws.send(json.dumps({"t": "capturando", "monitor": mons.index(estado.monitor) if estado.monitor in mons else 0,
                                              "monitores": [{"w": x[2], "h": x[3]} for x in mons]}))
                    captura.ultimo = None
                    if not estado.capturando:
                        estado.capturando = True
                        estado.en_camino = 0
                        asyncio.ensure_future(transmitir(ws, estado))
                    continue
                if m.get("t") == "peticion":
                    loop = asyncio.get_running_loop()

                    def responder(ok, pid=m.get("id")):
                        txt = json.dumps({"t": "respuestaPeticion", "id": pid, "ok": ok})
                        loop.call_soon_threadsafe(lambda: asyncio.ensure_future(ws.send(txt)))
                    cola.put(("peticion", (str(m.get("nombre", "Alguien"))[:60], responder)))
                    continue
                if m.get("t") == "peticionCerrar":
                    cola.put(("peticionCerrar", None))
                    continue
                if m.get("t") == "cuadroOk":
                    estado.en_camino = max(0, estado.en_camino - 1)
                    continue
                if m.get("t") == "detener":
                    estado.capturando = False
                    continue
                if m.get("t") == "archivo":
                    resp = estado.archivo(m)
                    if resp:
                        await ws.send(json.dumps(resp))
                    continue
                atender(estado, m)
                if (m.get("t") == "tecla" and m.get("abajo") and str(m.get("k", "")).lower() in ("c", "x")
                        and 0x11 in estado.presionadas):
                    asyncio.ensure_future(devolver_portapapeles(ws, estado))
            except (ValueError, KeyError, TypeError, OSError) as e:
                print("Mensaje ignorado:", e)
    finally:
        conexiones -= 1
        estado.capturando = False
        estado.soltar()
        for fid in list(estado.archivos):
            estado.cerrar_archivo(fid, borrar=True)
        cola.put(("escena", None))
        cola.put(("peticionCerrar", None))
        print("Página desconectada")


async def servidor(origenes):
    async with serve(manejar, "127.0.0.1", PUERTO, origins=origenes, max_size=2 ** 21):
        print(f"Agente listo en el puerto {PUERTO}. Orígenes permitidos: {', '.join(origenes)}")
        print("Cierra esta ventana para cortar el control.")
        await asyncio.Future()


def hilo_servidor(origenes):
    try:
        asyncio.run(servidor(origenes))
    except OSError:
        cola.put(("ocupado", None))


# ---------- Actualización automática ----------
def ultima_version():
    """(número, url, tamaño, sha256) del último agente publicado, o None."""
    req = urllib.request.Request(f"https://api.github.com/repos/{REPO}/releases/latest",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "agente-pantallas"})
    with urllib.request.urlopen(req, timeout=8) as r:
        rel = json.load(r)
    m = re.fullmatch(r"agente-v(\d+)", rel.get("tag_name", ""))
    if not m:
        return None
    for a in rel.get("assets", []):
        if a.get("name") == "agente-pantallas.exe":
            url = a.get("browser_download_url", "")
            if not url.startswith(f"https://github.com/{REPO}/releases/download/"):
                return None
            digest = str(a.get("digest") or "")
            return int(m.group(1)), url, int(a.get("size", 0)), digest.removeprefix("sha256:") or None
    return None


def actualizar():
    """Si hay un agente más nuevo, lo descarga, lo verifica, se reemplaza y se reinicia.
    Devuelve True si ya arrancó el nuevo (y este debe cerrarse)."""
    if not getattr(sys, "frozen", False):
        return False
    exe = sys.executable
    viejo, nuevo = exe + ".viejo", exe + ".nuevo"
    for f in (viejo, nuevo):
        try:
            os.remove(f)
        except OSError:
            pass
    try:
        info = ultima_version()
        if not info or info[0] <= VERSION:
            return False
        num, url, tam, sha = info
        print(f"Hay una versión nueva del agente (v{num}). Actualizando...")
        req = urllib.request.Request(url, headers={"User-Agent": "agente-pantallas"})
        h = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=60) as r, open(nuevo, "wb") as f:
            while True:
                trozo = r.read(1 << 16)
                if not trozo:
                    break
                h.update(trozo)
                f.write(trozo)
        if (tam and os.path.getsize(nuevo) != tam) or (sha and h.hexdigest() != sha.lower()):
            raise ValueError("la descarga no coincide con la publicada")
        os.replace(exe, viejo)      # Windows deja renombrar un .exe en uso
        os.replace(nuevo, exe)
        subprocess.Popen([exe] + sys.argv[1:], creationflags=subprocess.CREATE_NEW_CONSOLE)
        print("Listo, se abrió la versión nueva.")
        return True
    except Exception as e:  # sin internet, proxy, permisos: seguir con esta versión
        print("No se pudo buscar actualización:", e)
        try:
            os.remove(nuevo)
        except OSError:
            pass
        if not os.path.exists(exe) and os.path.exists(viejo):
            os.replace(viejo, exe)
        return False


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser()
    ap.add_argument("--origen", action="append", default=[], help="Origen extra permitido, p. ej. https://usuario.github.io")
    ap.add_argument("--sin-capa", action="store_true", help="No dibujar anotaciones sobre el escritorio")
    ap.add_argument("--sin-actualizar", action="store_true", help="No buscar versiones nuevas al abrir")
    ap.add_argument("--probar-captura", action="store_true", help="Medir la captura de pantalla y salir")
    args = ap.parse_args()
    if args.probar_captura:
        m = monitores()[0]
        captura.ultimo = None
        inicio = time.monotonic()
        for _ in range(10):
            captura.cuadro(m, 1920, 72)
            captura.enviado = 0
            captura.cursor = None
        print(f"Captura: {captura.camaras.get(m) and 'DXGI' or 'GDI'}, {round((time.monotonic() - inicio) * 100)} ms por cuadro")
        return
    print(f"Agente de Multipantalla v{VERSION}")
    if not args.sin_actualizar and actualizar():
        return
    origenes = ORIGENES + [o.rstrip("/") for o in args.origen]
    threading.Thread(target=hilo_servidor, args=(origenes,), daemon=True).start()
    if not args.sin_actualizar:
        threading.Thread(target=revisar_actualizaciones, daemon=True).start()
    capa = Capa(dibujar=not args.sin_capa)
    try:
        capa.root.mainloop()
    except KeyboardInterrupt:
        pass
    if capa.ocupado:
        print("Ya hay un agente abierto en esta computadora. Puedes cerrar esta ventana.")
        input()


if __name__ == "__main__":
    main()
