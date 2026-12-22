"""Agente de control remoto para Windows.

Corre en la computadora de quien comparte. La página de la sala le pasa los clics
y teclas de quien tiene permiso de controlar, y el agente los ejecuta.

Solo escucha en 127.0.0.1 y solo acepta conexiones de los orígenes permitidos.
Cerrar esta ventana corta el control al instante.

Uso: python agente.py [--origen https://tu-sitio/]
"""
import argparse
import asyncio
import ctypes
import json
from ctypes import wintypes

from websockets.asyncio.server import serve

PUERTO = 47820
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


class Estado:
    def __init__(self):
        self.monitor = monitores()[0]
        self.presionadas = set()
        self.botones = set()

    def elegir_monitor(self, w, h):
        mons = monitores()
        for m in mons:
            if abs(m[2] - w) <= 2 and abs(m[3] - h) <= 2:
                self.monitor = m
                break
        else:
            self.monitor = mons[0]
        print(f"Pantalla compartida: {self.monitor[2]}x{self.monitor[3]} en ({self.monitor[0]},{self.monitor[1]})")

    def mover(self, x, y):
        mx, my, mw, mh = self.monitor
        vx, vy = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        vw, vh = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
        px = mx + min(max(x, 0.0), 1.0) * (mw - 1)
        py = my + min(max(y, 0.0), 1.0) * (mh - 1)
        ax = int((px - vx) * 65535 / max(vw - 1, 1))
        ay = int((py - vy) * 65535 / max(vh - 1, 1))
        enviar(raton(M_MOVE | M_ABS | M_VIRTUAL, ax, ay))

    def boton(self, b, abajo):
        if b not in M_BOTON:
            return
        enviar(raton(M_BOTON[b][0 if abajo else 1]))
        (self.botones.add if abajo else self.botones.discard)(b)

    def rueda(self, dy):
        dy = max(-10, min(10, int(dy)))
        enviar(raton(M_WHEEL, data=-dy * 120))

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

    def soltar(self):
        for vk in list(self.presionadas):
            enviar(tecla(vk=vk, flags=K_UP | (K_EXT if vk in EXTENDIDAS else 0)))
        for b in list(self.botones):
            enviar(raton(M_BOTON[b][1]))
        self.presionadas.clear()
        self.botones.clear()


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


async def manejar(ws):
    estado = Estado()
    print(f"Página conectada desde {ws.request.headers.get('Origin')}")
    try:
        async for crudo in ws:
            try:
                atender(estado, json.loads(crudo))
            except (ValueError, KeyError, TypeError) as e:
                print("Mensaje ignorado:", e)
    finally:
        estado.soltar()
        print("Página desconectada")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--origen", action="append", default=[], help="Origen extra permitido, p. ej. https://usuario.github.io")
    args = ap.parse_args()
    origenes = ORIGENES + [o.rstrip("/") for o in args.origen]
    async with serve(manejar, "127.0.0.1", PUERTO, origins=origenes):
        print(f"Agente listo en el puerto {PUERTO}. Orígenes permitidos: {', '.join(origenes)}")
        print("Cierra esta ventana para cortar el control.")
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except OSError:
        print("Ya hay un agente abierto en esta computadora. Puedes cerrar esta ventana.")
        input()
