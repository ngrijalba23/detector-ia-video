# Detector de IA en video

Sube un video y recibe un informe para el editor: qué partes se sienten "hechas con IA"
o en piloto automático (guion, voz, imagen, edición, música, subtítulos), en qué segundo,
por qué, y qué cambiar.

## Cómo se ve

Subes el video (y si quieres, contexto: marca, tipo de pieza):

![Pantalla para subir videos](docs/inicio.png)

A los pocos minutos sale el informe: un puntaje de 0 a 100 de qué tan "hecho con IA" se
siente, las 3 cosas a cambiar primero, y cada hallazgo con su segundo exacto, el cuadro
del video, por qué suena a IA y qué hacer. Al hacer clic en un tiempo, el video salta ahí.

![Informe de ejemplo](docs/informe.png)

*Este informe es un ejemplo ilustrativo hecho con un video de prueba (placas de color y
una voz sintética con un guion lleno de clichés), no un cliente real.*

## Cómo funciona por dentro

1. **ffmpeg** mide el video: cortes de escena, ritmo del montaje, pausas del audio.
2. Saca **un cuadro por plano** (hasta 40).
3. **Whisper** transcribe la voz en el servidor (no se manda a terceros).
4. **Claude** (Opus 5.5) revisa cuadros + transcripción + métricas contra la lista
   `senales_ia.md` y devuelve el informe.

Lo que Claude **no** puede hacer: ver el movimiento (solo cuadros sueltos) ni oír el audio
(juzga la voz por la transcripción y las pausas). El informe lo marca como "a revisar".

## Para el equipo

Entra a la dirección del servidor, escribe tu nombre y la clave del equipo. Arrastra el
video, agrega contexto si quieres (marca, tipo de pieza) y espera el informe (2–5 min).
Todos ven el historial de videos analizados y quién subió cada uno. Si hay otro video
analizándose, el tuyo espera su turno.

## Publicarlo en Render (una sola vez)

Necesitas: una cuenta de GitHub, una cuenta en https://render.com con tarjeta, y una
clave de API de Claude de https://console.anthropic.com (Settings → API keys).

1. Sube esta carpeta a un repositorio **privado** de GitHub.
2. En Render: **New + → Blueprint**, elige el repositorio. Render lee `render.yaml`.
3. Render pide dos valores:
   - `ANTHROPIC_API_KEY`: la clave de Claude.
   - `CLAVE_EQUIPO`: la contraseña que vas a compartir con el equipo.
4. **Apply**. La primera construcción tarda ~10 min (instala ffmpeg y descarga el
   modelo de transcripción). Al final Render da una dirección tipo
   `https://detector-ia-video.onrender.com`: esa es la que compartes.

Para actualizar (por ejemplo, después de editar `senales_ia.md`): sube el cambio a
GitHub y Render vuelve a publicar solo.

### Costos aproximados

- Render: plan Standard (2 GB de RAM) ~US$25/mes + disco de 20 GB ~US$5/mes.
- Claude: ~US$0,30–0,60 por video de un minuto. Puedes poner un límite de gasto
  mensual en console.anthropic.com → Limits.
- Los videos quedan guardados en el disco. Borra los que ya no sirvan desde el
  botón "Borrar análisis" para no llenar los 20 GB.

### Cambiar la clave del equipo

Render → el servicio → Environment → `CLAVE_EQUIPO` → guardar. Quien ya había
entrado sigue dentro hasta que se cierre su sesión; para sacar a todos, cambia
también `SECRET_KEY`.

## Ajustar qué busca

Edita `senales_ia.md`: es la lista de señales que revisa Claude. Agrega lo que el
equipo vaya viendo (ej. "transición de CapCut X", "frase Y de la marca").

## Usarlo en tu Mac (sin servidor)

1. Copia `.env.example` como `.env` y pega la clave en `ANTHROPIC_API_KEY=`.
2. Doble clic en `abrir.command` → se abre http://localhost:5055.

Por línea de comandos: `.venv/bin/python analizar.py ruta/al/video.mp4`
