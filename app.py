"""Página para subir videos y ver el informe de "señales de IA".

En tu Mac:      .venv/bin/python app.py   y luego  http://localhost:5055
En un servidor: gunicorn -w 1 --threads 8 --timeout 0 -b 0.0.0.0:$PORT app:app

Variables de entorno (en .env o en el panel del servidor):
  ANTHROPIC_API_KEY   clave de Claude (obligatoria)
  CLAVE_EQUIPO        contraseña que comparte el equipo; si está vacía no se pide
  SECRET_KEY          texto largo al azar para firmar las sesiones
  DATA_DIR            carpeta donde se guardan videos e informes (disco persistente)
  MAX_SIMULTANEOS     cuántos videos se analizan a la vez (1 por defecto)
  MAX_SUBIDA_MB       tamaño máximo de video (1024 por defecto)
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import uuid
from pathlib import Path

from flask import Flask, abort, jsonify, redirect, request, send_from_directory, session, url_for

import analizar

analizar.cargar_env()

BASE = Path(__file__).resolve().parent
TRABAJOS = Path(os.environ.get("DATA_DIR") or BASE / "trabajos")
TRABAJOS.mkdir(parents=True, exist_ok=True)
EXTENSIONES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}
CLAVE_EQUIPO = os.environ.get("CLAVE_EQUIPO", "")

app = Flask(__name__, static_folder=None)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_SUBIDA_MB", "1024")) * 1024 * 1024
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("COOKIE_SEGURA", "1" if os.environ.get("RENDER") else "0") == "1"
app.config["PERMANENT_SESSION_LIFETIME"] = 60 * 60 * 24 * 30

estado: dict[str, dict] = {}
turnos = threading.Semaphore(int(os.environ.get("MAX_SIMULTANEOS", "1")))
fila_espera: list[str] = []
candado = threading.Lock()


def carpeta(id_: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{12}", id_):
        abort(404)
    return TRABAJOS / id_


def trabajar(id_: str, video: Path, contexto: str) -> None:
    def avisar(msg: str) -> None:
        estado[id_]["paso"] = msg

    with candado:
        fila_espera.append(id_)
    try:
        with turnos:
            with candado:
                fila_espera.remove(id_)
            analizar.analizar(video, carpeta(id_), contexto, avisar)
            estado[id_]["listo"] = True
    except Exception as e:  # se muestra en la página
        estado[id_]["error"] = str(e) or e.__class__.__name__
        (carpeta(id_) / "error.txt").write_text(estado[id_]["error"] + "\n\n" + traceback.format_exc())
    finally:
        with candado:
            if id_ in fila_espera:
                fila_espera.remove(id_)


# ---------------------------------------------------------------- acceso

@app.before_request
def pedir_clave():
    if not CLAVE_EQUIPO or request.endpoint in ("entrar", "salud"):
        return None
    if not session.get("nombre"):
        if request.path.startswith("/api/"):
            abort(401)
        return redirect(url_for("entrar", sig=request.path))
    return None


@app.route("/entrar", methods=["GET", "POST"])
def entrar():
    error = ""
    if request.method == "POST":
        nombre = request.form.get("nombre", "").strip()[:60]
        clave = request.form.get("clave", "")
        if nombre and hmac.compare_digest(clave.encode(), CLAVE_EQUIPO.encode()):
            session.permanent = True
            session["nombre"] = nombre
            sig = request.args.get("sig", "/")
            return redirect(sig if sig.startswith("/") and not sig.startswith("//") else "/")
        error = '<p class="error">Nombre o clave incorrectos.</p>'
        time.sleep(1)
    return pagina(ENTRAR.replace("{{error}}", error))


@app.get("/salir")
def salir():
    session.clear()
    return redirect(url_for("entrar"))


@app.get("/salud")
def salud():
    return "ok"


def pagina(cuerpo: str) -> str:
    quien = ""
    if CLAVE_EQUIPO and session.get("nombre"):
        quien = f'<span class="quien">{esc(session["nombre"])} · <a href="/salir">salir</a></span>'
    return PAGINA.replace("{{usuario}}", quien).replace("{{cuerpo}}", cuerpo)


def meta(id_: str) -> dict:
    f = carpeta(id_) / "meta.json"
    return json.loads(f.read_text()) if f.exists() else {}


@app.get("/")
def inicio():
    filas = []
    for d in sorted(TRABAJOS.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
        if not (d / "meta.json").exists():
            continue
        m = json.loads((d / "meta.json").read_text())
        puntaje = ""
        if (d / "informe.json").exists():
            puntaje = json.loads((d / "informe.json").read_text())["informe"].get("puntaje_ia", "")
        filas.append(
            f'<a class="fila" href="/v/{d.name}"><span>{esc(m.get("nombre", d.name))}</span>'
            f'<span class="fecha">{esc(m.get("por", ""))} · {esc(m.get("fecha", ""))}</span>'
            f'<span class="pt">{puntaje if puntaje != "" else "—"}</span></a>'
        )
    lista = "".join(filas) or '<p class="vacio">Todavía no hay videos analizados.</p>'
    return pagina(SUBIR.replace("{{lista}}", lista))


@app.post("/subir")
def subir():
    f = request.files.get("video")
    if not f or not f.filename:
        return redirect(url_for("inicio"))
    ext = Path(f.filename).suffix.lower()
    if ext not in EXTENSIONES:
        return pagina(f'<p class="error">Formato no soportado: {esc(ext)}</p><a href="/">Volver</a>'), 400
    id_ = uuid.uuid4().hex[:12]
    d = carpeta(id_)
    d.mkdir()
    video = d / f"video{ext}"
    f.save(video)
    contexto = request.form.get("contexto", "")
    (d / "meta.json").write_text(json.dumps({
        "nombre": f.filename, "video": video.name, "contexto": contexto,
        "fecha": time.strftime("%Y-%m-%d %H:%M"), "por": session.get("nombre", ""),
    }, ensure_ascii=False))
    estado[id_] = {"paso": "En cola", "listo": False, "error": None}
    threading.Thread(target=trabajar, args=(id_, video, contexto), daemon=True).start()
    return redirect(url_for("ver", id_=id_))


@app.get("/v/<id_>")
def ver(id_):
    if not carpeta(id_).exists():
        abort(404)
    return pagina(INFORME.replace("{{id}}", id_))


@app.post("/borrar/<id_>")
def borrar(id_):
    d = carpeta(id_)
    if d.exists() and not (id_ in estado and not estado[id_]["listo"] and not estado[id_]["error"]):
        shutil.rmtree(d)
        estado.pop(id_, None)
    return redirect(url_for("inicio"))


@app.get("/api/<id_>")
def api(id_):
    d = carpeta(id_)
    if not d.exists():
        abort(404)
    m = meta(id_)
    if (d / "informe.json").exists():
        return jsonify({"listo": True, "meta": m, **json.loads((d / "informe.json").read_text())})
    st = estado.get(id_)
    if st is None:  # el servidor se reinició a mitad del análisis
        err = d / "error.txt"
        msg = err.read_text().split("\n\n")[0] if err.exists() else "El análisis se interrumpió (el servidor se reinició). Sube el video de nuevo."
        return jsonify({"listo": False, "meta": m, "error": msg})
    paso = st["paso"]
    with candado:
        if id_ in fila_espera:
            antes = fila_espera.index(id_)
            paso = "En cola: esperando que termine otro análisis" + (f" ({antes} más en la fila antes)" if antes else "")
    return jsonify({"listo": False, "meta": m, "paso": paso, "error": st["error"]})


@app.get("/archivo/<id_>/<path:nombre>")
def archivo(id_, nombre):
    return send_from_directory(carpeta(id_), nombre)


def esc(s: str) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))


# ---------------------------------------------------------------- HTML

PAGINA = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Detector de IA en video</title>
<style>
:root{--bg:#f6f5f2;--tx:#1c1b19;--mu:#6d6a64;--li:#e3e0da;--ca:#fff;--al:#c2412d;--me:#c98a12;--ba:#5f7d5a;--ac:#1c1b19}
*{box-sizing:border-box}body{margin:0;font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;background:var(--bg);color:var(--tx)}
header{padding:20px 32px;border-bottom:1px solid var(--li);display:flex;align-items:baseline;gap:12px}
header a{color:inherit;text-decoration:none;font-weight:650;font-size:17px}header span{color:var(--mu);font-size:13px}
header .quien{margin-left:auto}header .quien a{font-size:13px;font-weight:500;color:var(--mu)}
.entrar{max-width:360px;margin:60px auto}.entrar input{width:100%;padding:10px 12px;border:1px solid var(--li);border-radius:8px;font:inherit;margin-top:6px}
.entrar label{display:block;margin-top:14px;font-size:13px;color:var(--mu)}
.borrar{background:none;color:var(--mu);border:1px solid var(--li);font-weight:500;font-size:13px;padding:6px 12px}
main{max-width:1180px;margin:0 auto;padding:28px 32px 80px}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.06em;color:var(--mu);margin:32px 0 10px;font-weight:600}
.caja{background:var(--ca);border:1px solid var(--li);border-radius:12px;padding:22px}
.drop{display:block;border:2px dashed var(--li);border-radius:12px;padding:36px;text-align:center;cursor:pointer;background:var(--ca)}
.drop.sobre{border-color:var(--tx)}.drop b{display:block;font-size:17px;margin-bottom:4px}.drop small{color:var(--mu)}
textarea{width:100%;min-height:70px;margin-top:14px;padding:10px 12px;border:1px solid var(--li);border-radius:8px;font:inherit;resize:vertical}
button{margin-top:14px;background:var(--ac);color:#fff;border:0;border-radius:8px;padding:11px 20px;font:inherit;font-weight:600;cursor:pointer}
button:disabled{opacity:.4;cursor:default}
.fila{display:grid;grid-template-columns:1fr auto 48px;gap:16px;padding:11px 14px;border-bottom:1px solid var(--li);color:inherit;text-decoration:none;background:var(--ca)}
.fila:first-child{border-radius:10px 10px 0 0}.fila:last-child{border-radius:0 0 10px 10px;border-bottom:0}.fila:hover{background:#fbfaf8}
.fecha{color:var(--mu);font-size:13px}.pt{text-align:right;font-variant-numeric:tabular-nums;font-weight:650}
.lista{border:1px solid var(--li);border-radius:10px}.vacio{color:var(--mu)}
.error{color:var(--al)}
.grid{display:grid;grid-template-columns:minmax(0,5fr) minmax(0,7fr);gap:28px;align-items:start}
.lado{position:sticky;top:20px}video{width:100%;border-radius:10px;background:#000;max-height:70vh}
.puntaje{display:flex;gap:18px;align-items:center;margin-top:16px}
.num{font-size:44px;font-weight:700;line-height:1;font-variant-numeric:tabular-nums}
.barra{height:8px;border-radius:4px;background:var(--li);overflow:hidden;margin-top:6px;width:180px}.barra i{display:block;height:100%}
.ver{font-weight:600;font-size:16px}.mu{color:var(--mu);font-size:13px}
ol.prio{margin:0;padding-left:20px}ol.prio li{margin:4px 0}
.hall{display:grid;grid-template-columns:120px 1fr;gap:14px;padding:16px 0;border-top:1px solid var(--li)}
.hall:first-child{border-top:0;padding-top:0}
.hall img{width:120px;border-radius:6px;cursor:pointer;display:block}
.tags{display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:6px}
.t{font-size:12px;padding:2px 8px;border-radius:20px;background:#efece6}
.t.alta{background:#f6dcd6;color:var(--al)}.t.media{background:#f7ebcf;color:#8a5d06}.t.baja{background:#e2ebdf;color:var(--ba)}
.tiempo{font-size:12px;font-variant-numeric:tabular-nums;border:1px solid var(--li);border-radius:20px;padding:1px 8px;cursor:pointer;background:var(--ca)}
.tiempo:hover{border-color:var(--tx)}
.hall p{margin:4px 0}.hall .sug{background:#f4f2ee;border-radius:8px;padding:8px 10px;margin-top:8px}
.filtros{display:flex;gap:6px;flex-wrap:wrap;margin-bottom:14px}.filtros button{margin:0;padding:5px 12px;font-size:13px;background:var(--ca);color:var(--tx);border:1px solid var(--li);font-weight:500}
.filtros button.on{background:var(--tx);color:#fff;border-color:var(--tx)}
.met{display:grid;grid-template-columns:repeat(3,1fr);gap:10px;margin-top:10px}.met div{background:#f4f2ee;border-radius:8px;padding:8px 10px}.met b{display:block;font-size:18px}
details{margin-top:10px}summary{cursor:pointer;color:var(--mu)}.trans p{margin:3px 0;font-size:14px}
.cargando{display:flex;gap:12px;align-items:center}.giro{width:18px;height:18px;border:2px solid var(--li);border-top-color:var(--tx);border-radius:50%;animation:g 1s linear infinite}
@keyframes g{to{transform:rotate(360deg)}}
@media(max-width:860px){.grid{grid-template-columns:1fr}.lado{position:static}}
</style></head><body>
<header><a href="/">Detector de IA en video</a><span>feedback para edición</span>{{usuario}}</header>
<main>{{cuerpo}}</main></body></html>"""

SUBIR = """
<form class="caja" action="/subir" method="post" enctype="multipart/form-data" id="f">
  <label class="drop" id="drop"><b>Arrastra un video aquí</b><small id="nom">o haz clic para elegirlo (mp4, mov, webm)</small>
  <input type="file" name="video" accept="video/*" hidden id="inp"></label>
  <textarea name="contexto" placeholder="Contexto opcional: marca, tipo de pieza, a quién va dirigido, qué debería sentirse…"></textarea>
  <button id="btn" disabled>Analizar video</button>
</form>
<h2>Videos analizados</h2><div class="lista">{{lista}}</div>
<script>
const d=document.getElementById('drop'),i=document.getElementById('inp'),b=document.getElementById('btn'),n=document.getElementById('nom');
const listo=()=>{if(i.files.length){n.textContent=i.files[0].name;b.disabled=false}};
i.onchange=listo;
['dragover','dragenter'].forEach(e=>d.addEventListener(e,x=>{x.preventDefault();d.classList.add('sobre')}));
['dragleave','drop'].forEach(e=>d.addEventListener(e,()=>d.classList.remove('sobre')));
d.addEventListener('drop',x=>{x.preventDefault();i.files=x.dataTransfer.files;listo()});
document.getElementById('f').onsubmit=()=>{b.disabled=true;b.textContent='Subiendo…'};
</script>"""

ENTRAR = """
<form class="caja entrar" method="post">
  <b>Entrar</b>{{error}}
  <label>Tu nombre<input name="nombre" autocomplete="name" required></label>
  <label>Clave del equipo<input name="clave" type="password" autocomplete="current-password" required></label>
  <button>Entrar</button>
</form>"""

INFORME = """
<div id="app"><div class="cargando"><div class="giro"></div><span id="paso">Cargando…</span></div></div>
<script>
const ID="{{id}}";
const CAT={guion:"Guion",voz:"Voz",imagen:"Imagen",edicion:"Edición",musica_sonido:"Música y sonido",subtitulos_grafica:"Subtítulos y gráfica"};
const e=s=>String(s??"").replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}[c]));
const mmss=t=>{t=Math.max(0,+t||0);return Math.floor(t/60)+":"+String(Math.floor(t%60)).padStart(2,"0")};
const color=p=>p>=65?"var(--al)":p>=35?"var(--me)":"var(--ba)";
let filtro="todas";
async function cargar(){
  const r=await fetch("/api/"+ID);const j=await r.json();
  if(j.error){document.getElementById("app").innerHTML='<p class="error">'+e(j.error)+'</p><p><a href="/">Volver</a></p><form method="post" action="/borrar/'+ID+'"><button class="borrar">Borrar este intento</button></form>';return}
  if(!j.listo){document.getElementById("paso").textContent=(j.paso||"Procesando")+"… ("+e(j.meta.nombre)+")";setTimeout(cargar,2000);return}
  pintar(j);
}
function cuadroCercano(cuadros,t){let m=null,d=1e9;for(const c of cuadros){const x=Math.abs(c.t-t);if(x<d){d=x;m=c}}return m}
function pintar(j){
  const inf=j.informe,dat=j.datos,mt=dat.montaje||{},au=typeof dat.audio==="object"?dat.audio:{},tr=typeof dat.transcripcion==="object"?dat.transcripcion:null;
  const cats=[...new Set(inf.hallazgos.map(h=>h.categoria))];
  const hs=inf.hallazgos.filter(h=>filtro==="todas"||h.categoria===filtro).sort((a,b)=>a.inicio_seg-b.inicio_seg);
  document.getElementById("app").innerHTML=`
  <div class="grid"><div class="lado">
    <video id="vid" src="/archivo/${ID}/${e(j.meta.video)}" controls playsinline></video>
    <div class="puntaje"><div><div class="num" style="color:${color(inf.puntaje_ia)}">${e(inf.puntaje_ia)}</div><div class="mu">de 100 en "se siente IA"</div>
    <div class="barra"><i style="width:${Math.min(100,inf.puntaje_ia)}%;background:${color(inf.puntaje_ia)}"></i></div></div>
    <div><div class="ver">${e(inf.veredicto)}</div><div class="mu">${e(j.meta.nombre)}${j.meta.por?" · "+e(j.meta.por):""}</div></div></div>
    <div class="met"><div><b>${e(mt.cortes_por_minuto??"—")}</b><span class="mu">cortes por minuto</span></div>
    <div><b>${e(mt.variacion_ritmo??"—")}</b><span class="mu">variación del ritmo (0 = plantilla)</span></div>
    <div><b>${e(tr?tr.palabras_por_minuto:"—")}</b><span class="mu">palabras por minuto</span></div></div>
  </div><div>
    <div class="caja"><p style="margin-top:0">${e(inf.resumen)}</p><h2 style="margin-top:18px">Cambiar primero</h2>
    <ol class="prio">${inf.prioridades.map(p=>"<li>"+e(p)+"</li>").join("")}</ol></div>
    <h2>Hallazgos (${inf.hallazgos.length})</h2>
    <div class="filtros"><button data-f="todas" class="${filtro==="todas"?"on":""}">Todas</button>${cats.map(c=>`<button data-f="${c}" class="${filtro===c?"on":""}">${CAT[c]||c}</button>`).join("")}</div>
    <div class="caja">${hs.map(h=>{const c=cuadroCercano(j.cuadros,(h.inicio_seg+h.fin_seg)/2);return `
      <div class="hall">${c?`<img src="/archivo/${ID}/cuadros/${c.archivo}" data-t="${h.inicio_seg}" alt="">`:"<div></div>"}
      <div><div class="tags"><span class="tiempo" data-t="${h.inicio_seg}">${mmss(h.inicio_seg)}–${mmss(h.fin_seg)}</span>
      <span class="t">${CAT[h.categoria]||e(h.categoria)}</span><span class="t ${e(h.severidad)}">${e(h.severidad)}</span></div>
      <p><b>${e(h.evidencia)}</b></p><p class="mu">${e(h.por_que_suena_a_ia)}</p><div class="sug">→ ${e(h.sugerencia)}</div></div></div>`}).join("")||'<p class="mu">Nada en esta categoría.</p>'}</div>
    <h2>Lo que sí funciona</h2><div class="caja"><ul style="margin:0;padding-left:20px">${inf.lo_que_si_funciona.map(x=>"<li>"+e(x)+"</li>").join("")}</ul></div>
    <h2>Métricas</h2><div class="caja"><p style="margin-top:0">${e(inf.lectura_de_metricas)}</p>
    <p class="mu">${e(mt.numero_de_planos??0)} planos · promedio ${e(mt.plano_promedio_seg??"—")} s · más corto ${e(mt.plano_mas_corto_seg??"—")} s · más largo ${e(mt.plano_mas_largo_seg??"—")} s · ${e(au.pausas_de_silencio??"—")} pausas de silencio · duración ${mmss(dat.duracion_seg)}</p>
    ${tr?`<details><summary>Transcripción</summary><div class="trans">${tr.segmentos.map(s=>`<p><span class="tiempo" data-t="${s.inicio}">${mmss(s.inicio)}</span> ${e(s.texto)}</p>`).join("")}</div></details>`:""}
    ${j.meta.contexto?`<p class="mu">Contexto dado: ${e(j.meta.contexto)}</p>`:""}</div>
    <form method="post" action="/borrar/${ID}" onsubmit="return confirm('¿Borrar este análisis y su video? No se puede deshacer.')"><button class="borrar">Borrar análisis</button></form>
  </div></div>`;
  document.querySelectorAll("[data-f]").forEach(b=>b.onclick=()=>{const v=document.getElementById("vid");const t=v.currentTime;filtro=b.dataset.f;pintar(j);document.getElementById("vid").currentTime=t});
  document.querySelectorAll("[data-t]").forEach(x=>x.onclick=()=>{const v=document.getElementById("vid");v.currentTime=+x.dataset.t;v.play();window.scrollTo({top:0,behavior:"smooth"})});
}
cargar();
</script>"""


if __name__ == "__main__":
    print("Abre http://localhost:5055 en tu navegador")
    app.run(host="127.0.0.1", port=5055, debug=False, threaded=True)
