"""Genera el paquete .zip de la app de Teams.

Uso: python empaquetar.py https://usuario.github.io/repo/
"""
import json
import sys
import uuid
import zipfile
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image, ImageDraw

AQUI = Path(__file__).parent
SALIDA = AQUI / "paquete"
# Id fijo para que volver a cargar el paquete actualice la misma app en Teams
APP_ID = "6f1c2b7e-3d4a-4e8b-9c51-2a7d0e4f9b13"


def iconos():
    # Ícono a color 192x192: hexágono blanco sobre degradado azul
    color = Image.new("RGB", (192, 192))
    d = ImageDraw.Draw(color)
    for y in range(192):
        t = y / 191
        d.line([(0, y), (191, y)], fill=(int(11 + t * 10), int(61 + t * 40), int(145 + t * 47)))
    hexagono = lambda cx, cy, r: [(cx + r * c, cy + r * s) for c, s in
                                  [(0, -1), (.866, -.5), (.866, .5), (0, 1), (-.866, .5), (-.866, -.5)]]
    d.polygon(hexagono(96, 96, 62), outline="white", width=10)
    d.rectangle([70, 80, 122, 112], outline="white", width=6)
    color.save(SALIDA / "color.png")

    # Ícono de contorno 32x32: blanco sobre transparente
    contorno = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
    d = ImageDraw.Draw(contorno)
    d.polygon(hexagono(16, 16, 13), outline=(255, 255, 255, 255), width=2)
    d.rectangle([11, 13, 21, 19], outline=(255, 255, 255, 255), width=1)
    contorno.save(SALIDA / "outline.png")


def manifiesto(base):
    dominio = urlparse(base).netloc
    return {
        "$schema": "https://developer.microsoft.com/en-us/json-schemas/teams/v1.17/MicrosoftTeams.schema.json",
        "manifestVersion": "1.17",
        "version": "0.3.0",
        "id": APP_ID,
        "developer": {
            "name": "Prueba interna",
            "websiteUrl": base,
            "privacyUrl": base,
            "termsOfUseUrl": base,
        },
        "name": {"short": "Pantallas", "full": "Pantallas compartidas"},
        "description": {
            "short": "Varias personas comparten pantalla a la vez y eliges cuál ver.",
            "full": "Sala donde varias personas comparten su pantalla al mismo tiempo. Eliges cuál ver con un clic y puedes pedir control remoto con permiso de la otra persona.",
        },
        "icons": {"color": "color.png", "outline": "outline.png"},
        "accentColor": "#0B3D91",
        "staticTabs": [{
            "entityId": "pantallas",
            "name": "Pantallas",
            "contentUrl": base + "index.html",
            "websiteUrl": base + "index.html",
            "scopes": ["personal"],
        }],
        "configurableTabs": [{
            "configurationUrl": base + "config.html",
            "canUpdateConfiguration": False,
            "scopes": ["groupChat", "team"],
            "context": ["meetingSidePanel", "meetingStage", "meetingChatTab",
                        "meetingDetailsTab", "privateChatTab", "channelTab"],
        }],
        "permissions": ["identity"],
        "devicePermissions": ["media"],
        "validDomains": [dominio],
    }


def main():
    if len(sys.argv) != 2 or not sys.argv[1].startswith("https://"):
        sys.exit("Uso: python empaquetar.py https://.../  (la URL debe ser https)")
    base = sys.argv[1].rstrip("/") + "/"
    SALIDA.mkdir(exist_ok=True)
    iconos()
    completo = manifiesto(base)

    # Versión sencilla: formato 1.16, sin permisos opcionales, solo lo indispensable para reuniones
    sencillo = json.loads(json.dumps(completo))
    sencillo["$schema"] = "https://developer.microsoft.com/en-us/json-schemas/teams/v1.16/MicrosoftTeams.schema.json"
    sencillo["manifestVersion"] = "1.16"
    sencillo["version"] = "0.3.1"
    sencillo.pop("devicePermissions", None)
    sencillo.pop("permissions", None)
    sencillo["configurableTabs"][0]["context"] = ["meetingSidePanel", "meetingStage", "meetingChatTab", "channelTab", "privateChatTab"]

    for nombre_zip, m in (("pantallas-teams.zip", completo), ("pantallas-teams-sencillo.zip", sencillo)):
        # ASCII y saltos de línea LF: evita problemas de codificación en el validador de Teams
        (SALIDA / "manifest.json").write_bytes(json.dumps(m, indent=2, ensure_ascii=True).encode("ascii"))
        zip_ruta = AQUI / nombre_zip
        with zipfile.ZipFile(zip_ruta, "w", zipfile.ZIP_DEFLATED) as z:
            for nombre in ("manifest.json", "color.png", "outline.png"):
                z.write(SALIDA / nombre, nombre)
        print(f"Listo: {zip_ruta}")


if __name__ == "__main__":
    main()
