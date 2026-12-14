"""Analiza un video y devuelve un informe de cosas que se sienten "hechas con IA".

Pasos:
  1. ffprobe: duración, resolución, audio.
  2. ffmpeg: detecta cortes de escena y mide el ritmo del montaje.
  3. ffmpeg: saca un cuadro por plano (máx. MAX_CUADROS).
  4. ffmpeg: mide pausas en el audio.
  5. Whisper (local): transcribe la voz con tiempos.
  6. Claude: revisa cuadros + transcripción + métricas contra senales_ia.md.

Uso por línea de comandos:
  .venv/bin/python analizar.py ruta/al/video.mp4 [carpeta_salida]
"""

from __future__ import annotations

import base64
import json
import os
import re
import statistics
import subprocess
import sys
from pathlib import Path

import anthropic

BASE = Path(__file__).resolve().parent
MODELO = os.environ.get("MODELO_CLAUDE", "claude-opus-5-5")
MODELO_WHISPER = os.environ.get("WHISPER_MODEL", "small")
# idioma de la voz: "es" por defecto; "auto" para que Whisper lo adivine
IDIOMA = os.environ.get("IDIOMA_VOZ", "es")
MAX_CUADROS = int(os.environ.get("MAX_CUADROS", "40"))
UMBRAL_CORTE = float(os.environ.get("UMBRAL_CORTE", "0.3"))


def cargar_env() -> None:
    """Lee un archivo .env simple (CLAVE=valor) junto a este script."""
    env = BASE / ".env"
    if not env.exists():
        return
    for linea in env.read_text().splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        k, v = linea.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True)


# ---------------------------------------------------------------- medición

def info_video(path: Path) -> dict:
    r = run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)])
    if r.returncode != 0:
        raise RuntimeError(f"No pude leer el video: {r.stderr.strip()[:300]}")
    data = json.loads(r.stdout)
    video = next((s for s in data["streams"] if s.get("codec_type") == "video"), None)
    if video is None:
        raise RuntimeError("El archivo no tiene pista de video.")
    tiene_audio = any(s.get("codec_type") == "audio" for s in data["streams"])
    return {
        "duracion": float(data["format"].get("duration") or video.get("duration") or 0),
        "ancho": int(video.get("width", 0)),
        "alto": int(video.get("height", 0)),
        "tiene_audio": tiene_audio,
    }


def detectar_cortes(path: Path, umbral: float) -> list[float]:
    r = run([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
        "-vf", f"select='gt(scene,{umbral})',showinfo", "-an", "-f", "null", "-",
    ])
    tiempos = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", r.stderr)]
    # ignora cortes a menos de 0.25 s del anterior (flashes de una transición)
    limpios: list[float] = []
    for t in tiempos:
        if not limpios or t - limpios[-1] > 0.25:
            limpios.append(round(t, 2))
    return limpios


def planos_desde_cortes(cortes: list[float], duracion: float) -> list[tuple[float, float]]:
    bordes = [0.0] + [c for c in cortes if 0 < c < duracion] + [duracion]
    return [(bordes[i], bordes[i + 1]) for i in range(len(bordes) - 1) if bordes[i + 1] - bordes[i] > 0.05]


def metricas_montaje(planos: list[tuple[float, float]], duracion: float) -> dict:
    largos = [b - a for a, b in planos]
    if not largos:
        return {}
    media = statistics.mean(largos)
    desv = statistics.pstdev(largos) if len(largos) > 1 else 0.0
    return {
        "numero_de_planos": len(largos),
        "cortes_por_minuto": round(len(largos) / (duracion / 60), 1) if duracion else 0,
        "plano_promedio_seg": round(media, 2),
        "plano_mas_corto_seg": round(min(largos), 2),
        "plano_mas_largo_seg": round(max(largos), 2),
        # coeficiente de variación: cerca de 0 = todos los planos duran lo mismo (ritmo de plantilla)
        "variacion_ritmo": round(desv / media, 2) if media else 0,
    }


def tiempos_de_cuadros(planos: list[tuple[float, float]], duracion: float) -> list[float]:
    medios = [round((a + b) / 2, 2) for a, b in planos]
    # si hay pocos cortes (planos largos), agrega muestras cada cierto tiempo
    minimo = min(MAX_CUADROS, max(8, int(duracion / 3)))
    if len(medios) < minimo and duracion > 0:
        paso = duracion / minimo
        extra = [round(paso * (i + 0.5), 2) for i in range(minimo)]
        medios = sorted(set(medios + extra))
    if len(medios) > MAX_CUADROS:
        paso = len(medios) / MAX_CUADROS
        medios = [medios[int(i * paso)] for i in range(MAX_CUADROS)]
    return medios


def extraer_cuadros(path: Path, tiempos: list[float], carpeta: Path) -> list[dict]:
    carpeta.mkdir(parents=True, exist_ok=True)
    cuadros = []
    for i, t in enumerate(tiempos):
        salida = carpeta / f"cuadro_{i:03d}.jpg"
        r = run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", str(t), "-i", str(path),
            "-frames:v", "1", "-vf", "scale='min(768,iw)':-2", "-q:v", "4", str(salida),
        ])
        if r.returncode == 0 and salida.exists():
            cuadros.append({"t": t, "archivo": salida.name})
    return cuadros


def extraer_audio(path: Path, salida: Path) -> bool:
    r = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(path),
             "-vn", "-ac", "1", "-ar", "16000", str(salida)])
    return r.returncode == 0 and salida.exists()


def medir_pausas(wav: Path) -> dict:
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav),
             "-af", "silencedetect=n=-35dB:d=0.35", "-f", "null", "-"])
    inicios = [float(x) for x in re.findall(r"silence_start: ([0-9.]+)", r.stderr)]
    duraciones = [float(x) for x in re.findall(r"silence_duration: ([0-9.]+)", r.stderr)]
    return {
        "pausas_de_silencio": len(inicios),
        "silencio_total_seg": round(sum(duraciones), 1),
        "pausas_en_seg": [round(x, 1) for x in inicios[:60]],
    }


def transcribir(wav: Path) -> dict:
    import numpy as np
    from faster_whisper import WhisperModel

    # decodifica con ffmpeg (más confiable que el lector interno de faster-whisper)
    crudo = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(wav), "-f", "f32le", "-ac", "1", "-ar", "16000", "-"],
        capture_output=True, check=True,
    ).stdout
    muestras = np.frombuffer(crudo, dtype=np.float32)

    modelo = WhisperModel(MODELO_WHISPER, device="cpu", compute_type="int8")
    segmentos, info = modelo.transcribe(
        muestras, beam_size=5, vad_filter=True, language=None if IDIOMA == "auto" else IDIOMA
    )
    segs = [{"inicio": round(s.start, 1), "fin": round(s.end, 1), "texto": s.text.strip()} for s in segmentos]
    palabras = sum(len(s["texto"].split()) for s in segs)
    hablado = sum(s["fin"] - s["inicio"] for s in segs)
    return {
        "idioma": info.language,
        "segmentos": segs,
        "palabras": palabras,
        "palabras_por_minuto": round(palabras / (hablado / 60), 0) if hablado else 0,
    }


# ---------------------------------------------------------------- Claude

ESQUEMA = {
    "type": "object",
    "properties": {
        "puntaje_ia": {
            "type": "integer",
            "description": "0 = se siente totalmente humano y propio; 100 = se siente hecho en piloto automático por IA.",
        },
        "veredicto": {"type": "string", "description": "Una frase corta para el editor."},
        "resumen": {"type": "string", "description": "2 a 4 frases: qué delata al video y qué lo salvaría."},
        "lectura_de_metricas": {
            "type": "string",
            "description": "Qué dicen las métricas de ritmo, pausas y palabras por minuto, en palabras simples.",
        },
        "hallazgos": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "categoria": {
                        "type": "string",
                        "enum": ["guion", "voz", "imagen", "edicion", "musica_sonido", "subtitulos_grafica"],
                    },
                    "severidad": {"type": "string", "enum": ["alta", "media", "baja"]},
                    "inicio_seg": {"type": "number"},
                    "fin_seg": {"type": "number"},
                    "evidencia": {
                        "type": "string",
                        "description": "Lo que se ve o se oye, concreto. Cita la frase exacta si es del guion.",
                    },
                    "por_que_suena_a_ia": {"type": "string"},
                    "sugerencia": {
                        "type": "string",
                        "description": "Qué hacer en la edición, concreto y accionable. Si es del guion, propone la reescritura.",
                    },
                },
                "required": ["categoria", "severidad", "inicio_seg", "fin_seg", "evidencia", "por_que_suena_a_ia", "sugerencia"],
                "additionalProperties": False,
            },
        },
        "lo_que_si_funciona": {"type": "array", "items": {"type": "string"}},
        "prioridades": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Las 3 cosas que el editor debería cambiar primero, en orden.",
        },
    },
    "required": ["puntaje_ia", "veredicto", "resumen", "lectura_de_metricas", "hallazgos", "lo_que_si_funciona", "prioridades"],
    "additionalProperties": False,
}


def instrucciones() -> str:
    senales = (BASE / "senales_ia.md").read_text()
    return f"""Eres un director creativo y editor de video senior. Revisas videos de redes y publicidad
antes de que salgan, y tu trabajo es detectar lo que se siente "hecho con IA" o en piloto
automático (plantilla, genérico, sin voz propia) y darle feedback útil al editor.

Recibes: cuadros del video con su segundo exacto, la transcripción con tiempos, y métricas
medidas con ffmpeg (ritmo de cortes, pausas, palabras por minuto).

Reglas:
- Escribe en español neutro, directo, como un colega que respeta al editor. Sin sermones.
- Cada hallazgo debe apoyarse en algo que esté en el material (un cuadro, una frase, una
  métrica). No inventes cosas que no puedes ver: solo ves cuadros sueltos, no el movimiento,
  y no oyes el audio; la voz y la música las juzgas por la transcripción y las métricas, y
  cuando sea una inferencia dilo ("probablemente", "a revisar").
- Las sugerencias deben ser concretas: qué plano cambiar, qué frase reescribir (y cómo),
  qué efecto quitar. Si propones texto nuevo, que suene a persona real.
- No todo lo que usa IA está mal. Señala lo que delata el piloto automático y también lo que
  funciona.
- Ordena los hallazgos por tiempo. Usa severidad alta solo para lo que de verdad hace que el
  público lo descarte como "contenido de IA".

Lista de señales a revisar (del equipo):

{senales}
"""


def llamar_claude(cuadros_dir: Path, cuadros: list[dict], datos: dict, contexto: str) -> dict:
    cliente = anthropic.Anthropic()
    contenido: list[dict] = [{
        "type": "text",
        "text": "Datos medidos del video:\n" + json.dumps(datos, ensure_ascii=False, indent=1)
        + (f"\n\nContexto que dio el equipo: {contexto}" if contexto.strip() else ""),
    }]
    for c in cuadros:
        img = base64.standard_b64encode((cuadros_dir / c["archivo"]).read_bytes()).decode()
        contenido.append({"type": "text", "text": f"Cuadro en el segundo {c['t']}:"})
        contenido.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img}})
    contenido.append({"type": "text", "text": "Revisa el video completo y entrega el informe para el editor."})

    sin_clave = ("Falta la clave de Claude. Crea el archivo .env junto a app.py con la línea "
                 "ANTHROPIC_API_KEY=tu-clave y vuelve a abrir la herramienta.")
    try:
        with cliente.beta.messages.stream(
            model=MODELO,
            max_tokens=32000,
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
            thinking={"type": "adaptive"},
            output_config={"effort": "high", "format": {"type": "json_schema", "schema": ESQUEMA}},
            system=instrucciones(),
            messages=[{"role": "user", "content": contenido}],
        ) as stream:
            respuesta = stream.get_final_message()
    except anthropic.AuthenticationError:
        raise RuntimeError("La clave de Claude no es válida. " + sin_clave) from None
    except anthropic.RateLimitError:
        raise RuntimeError("Claude está recibiendo demasiadas solicitudes. Espera un minuto y vuelve a subir el video.") from None
    except anthropic.APIConnectionError:
        raise RuntimeError("No hay conexión con Claude. Revisa el internet.") from None
    except anthropic.APIStatusError as e:
        raise RuntimeError(f"Claude devolvió un error ({e.status_code}): {e.message}") from None
    except TypeError as e:
        if "authentication" in str(e).lower():
            raise RuntimeError(sin_clave) from None
        raise

    if respuesta.stop_reason == "refusal":
        raise RuntimeError("Claude no quiso analizar este video (rechazo de seguridad).")
    if respuesta.stop_reason == "max_tokens":
        raise RuntimeError("La respuesta de Claude se cortó por largo. Prueba con menos cuadros (MAX_CUADROS).")
    texto = next(b.text for b in respuesta.content if b.type == "text")
    return json.loads(texto)


# ---------------------------------------------------------------- todo junto

def analizar(video: Path, salida: Path, contexto: str = "", avisar=print) -> dict:
    cargar_env()
    salida.mkdir(parents=True, exist_ok=True)

    avisar("Leyendo el video")
    info = info_video(video)

    avisar("Detectando cortes")
    cortes = detectar_cortes(video, UMBRAL_CORTE)
    planos = planos_desde_cortes(cortes, info["duracion"])
    montaje = metricas_montaje(planos, info["duracion"])

    avisar("Sacando cuadros")
    cuadros_dir = salida / "cuadros"
    cuadros = extraer_cuadros(video, tiempos_de_cuadros(planos, info["duracion"]), cuadros_dir)

    audio, transcripcion = {}, {}
    if info["tiene_audio"]:
        wav = salida / "audio.wav"
        if extraer_audio(video, wav):
            avisar("Midiendo pausas del audio")
            audio = medir_pausas(wav)
            avisar("Transcribiendo la voz (puede tardar)")
            transcripcion = transcribir(wav)
            wav.unlink(missing_ok=True)

    datos = {
        "duracion_seg": round(info["duracion"], 1),
        "formato": f"{info['ancho']}x{info['alto']}",
        "montaje": montaje,
        "cortes_en_seg": cortes[:200],
        "audio": audio or "sin audio",
        "transcripcion": transcripcion or "sin voz detectada",
    }
    (salida / "datos.json").write_text(json.dumps(datos, ensure_ascii=False, indent=1))

    avisar("Claude está revisando el video")
    informe = llamar_claude(cuadros_dir, cuadros, datos, contexto)

    resultado = {"datos": datos, "cuadros": cuadros, "informe": informe}
    (salida / "informe.json").write_text(json.dumps(resultado, ensure_ascii=False, indent=1))
    avisar("Listo")
    return resultado


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    v = Path(sys.argv[1])
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else BASE / "trabajos" / v.stem
    r = analizar(v, out)
    print(json.dumps(r["informe"], ensure_ascii=False, indent=1))
