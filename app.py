import os
import re
import hmac
import html
import json
import time
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

import requests
import yt_dlp
import markdown
import streamlit as st
from supabase import create_client
from google import genai
from google.genai import types

st.set_page_config(
    page_title="VER4” — Evaluación Clínica Preventiva",
    page_icon="🩺",
    layout="wide",
)

BUCKET = "ver4-archivos"

HABILIDAD_POR_DEFECTO = """
Genera la Ficha Clínica de Salida de Medicina Preventiva, Belleza y Salud Integral (VER4),
lista para que el médico tratante revise, contraste y dé el visto bueno.
Incluye: resumen de hallazgos, análisis antropométrico/signos vitales/bioquímica,
evaluación de hábitos/sueño/estrés/entorno social, hallazgos visuales descriptivos (si hay fotos),
alertas y propuesta de plan preventivo y seguimiento para validación médica.
""".strip()

# ==========================================================
# UTILIDADES
# ==========================================================
def get_secret(nombre, default=""):
    try:
        return str(st.secrets.get(nombre, default)).strip()
    except Exception:
        return default

def limpiar_nombre(nombre):
    base, ext = os.path.splitext(nombre)
    base = unicodedata.normalize("NFKD", base).encode("ascii", "ignore").decode("ascii")
    base = re.sub(r"[^a-zA-Z0-9_-]+", "_", base).strip("_") or "archivo"
    ext = re.sub(r"[^a-zA-Z0-9.]+", "", ext.lower())
    return f"{base}{ext}"

def mime_por_nombre(nombre):
    n = nombre.lower()
    if n.endswith(".pdf"):
        return "application/pdf"
    if n.endswith(".png"):
        return "image/png"
    return "image/jpeg"

def ext_por_nombre(nombre):
    _, ext = os.path.splitext(nombre.lower())
    return ext if ext in (".pdf", ".jpg", ".jpeg", ".png") else ".bin"

def limpiar_dni(dni):
    return re.sub(r"\s+", "", dni or "").strip()

def formatear_fecha(iso_str):
    if not iso_str:
        return "-"
    try:
        dt = datetime.fromisoformat(str(iso_str).replace("Z", "+00:00"))
        return dt.strftime("%d/%m/%Y %H:%M")
    except Exception:
        return str(iso_str)[:16]

def generar_html_imprimible(codigo, fecha_str, estado, md_texto, medico="", notas=""):
    cuerpo = markdown.markdown(
        html.escape(md_texto or "", quote=False),
        extensions=["tables"],
    )
    bloque_medico = ""
    if medico or notas or estado:
        bloque_medico = f"""
        <div class="firma">
            <h3>Validación del Médico Tratante</h3>
            <p><strong>Estado:</strong> {html.escape(estado or "")}</p>
            <p><strong>Médico:</strong> {html.escape(medico or "Pendiente")}</p>
            <p><strong>Observaciones médicas:</strong> {html.escape(notas or "Sin observaciones aún.")}</p>
        </div>
        """
    return f"""<!DOCTYPE html>
<html lang="es">
<head>
<meta charset="utf-8">
<title>Informe {html.escape(codigo)}</title>
<style>
  body {{ font-family: Arial, sans-serif; color: #1f2937; max-width: 900px; margin: 28px auto; padding: 0 20px; line-height: 1.5; }}
  .header {{ border-bottom: 3px solid #0f766e; padding-bottom: 12px; margin-bottom: 20px; }}
  .header h1 {{ color: #0f766e; margin: 0; font-size: 22px; }}
  .meta {{ font-size: 13px; color: #4b5563; margin-top: 6px; }}
  h2, h3 {{ color: #0f766e; margin-top: 22px; }}
  table {{ width: 100%; border-collapse: collapse; margin: 14px 0; font-size: 13px; }}
  th, td {{ border: 1px solid #cbd5e1; padding: 8px; text-align: left; vertical-align: top; }}
  th {{ background: #e6f4f1; }}
  .firma {{ margin-top: 30px; padding: 14px; border: 1px solid #0f766e; background: #f0fdfa; border-radius: 6px; }}
  @media print {{ .no-print {{ display: none; }} }}
</style>
</head>
<body>
  <div class="no-print" style="margin-bottom:16px;">
    <button onclick="window.print()" style="padding:8px 16px;background:#0f766e;color:#fff;border:none;border-radius:4px;cursor:pointer;">
      Imprimir / Guardar como PDF
    </button>
  </div>
  <div class="header">
    <h1>VER4” — Medicina Preventiva, Belleza & Salud Integral</h1>
    <div class="meta">
      <strong>Código de paciente:</strong> {html.escape(codigo)} &nbsp;|&nbsp;
      <strong>Fecha:</strong> {html.escape(fecha_str)} &nbsp;|&nbsp;
      <strong>Estado:</strong> {html.escape(estado or "Pendiente de revisión")}
    </div>
  </div>
  {cuerpo}
  {bloque_medico}
</body>
</html>"""

# ==========================================================
# CONFIGURACIÓN Y CONEXIONES
# ==========================================================
GEMINI_KEY = get_secret("GEMINI_API_KEY")
SB_URL = get_secret("SUPABASE_URL")
SB_KEY = get_secret("SUPABASE_KEY")
APP_PASS = get_secret("APP_PASSWORD")
DOC_PASS = get_secret("DOCTOR_PASSWORD")

faltantes = [
    k for k, v in [
        ("GEMINI_API_KEY", GEMINI_KEY),
        ("SUPABASE_URL", SB_URL),
        ("SUPABASE_KEY", SB_KEY),
        ("APP_PASSWORD", APP_PASS),
    ] if not v
]
if faltantes:
    st.error(f"Faltan llaves en Streamlit Secrets: {', '.join(faltantes)}")
    st.stop()

@st.cache_resource
def init_supabase(url, key):
    return create_client(url, key)

@st.cache_resource
def init_gemini(key):
    return genai.Client(api_key=key)

sb = init_supabase(SB_URL, SB_KEY)
client = init_gemini(GEMINI_KEY)

# ==========================================================
# LOGIN
# ==========================================================
if "rol" not in st.session_state:
    st.session_state["rol"] = None

if not st.session_state["rol"]:
    st.title("🩺 VER4” — Sistema de Evaluación Clínica Preventiva")
    st.caption("Acceso privado para técnicos, profesionales de enfermería y médicos validadores.")
    with st.form("login_form"):
        pwd = st.text_input("Contraseña de acceso", type="password")
        entrar = st.form_submit_button("Ingresar")
        if entrar:
            if DOC_PASS and hmac.compare_digest(pwd, DOC_PASS):
                st.session_state["rol"] = "Médico Validador"
                st.rerun()
            elif hmac.compare_digest(pwd, APP_PASS):
                st.session_state["rol"] = "Técnico / Administrador"
                st.rerun()
            else:
                st.error("Contraseña incorrecta.")
    st.stop()

# ==========================================================
# FUNCIONES DE SUPABASE
# ==========================================================
def subir_storage(ruta, data_bytes, mime):
    sb.storage.from_(BUCKET).upload(
        path=ruta,
        file=data_bytes,
        file_options={"content-type": mime, "upsert": "true"},
    )

def descargar_storage(ruta):
    return sb.storage.from_(BUCKET).download(ruta)

def eliminar_storage(ruta):
    try:
        sb.storage.from_(BUCKET).remove([ruta])
    except Exception:
        pass

def listar_conocimiento(tipo=None, solo_activos=True):
    q = sb.table("conocimiento").select("*")
    if tipo:
        q = q.eq("tipo", tipo)
    if solo_activos:
        q = q.eq("activo", True)
    return q.order("creado_en", desc=False).execute().data or []

def buscar_paciente_por_dni(dni):
    res = sb.table("pacientes").select("*").eq("dni", limpiar_dni(dni)).execute().data
    return res[0] if res else None

def listar_pacientes(filtro=""):
    datos = sb.table("pacientes").select("*").order("creado_en", desc=True).execute().data or []
    f = (filtro or "").strip().lower()
    if not f:
        return datos
    return [
        p for p in datos
        if f in (p.get("dni") or "").lower()
        or f in (p.get("nombre") or "").lower()
        or f in (p.get("codigo_interno") or "").lower()
    ]

# ==========================================================
# MOTOR GEMINI + 4 AGENTES
# ==========================================================
def prioridad_modelo(nombre):
    n = nombre.lower()
    if n == "gemini-flash-latest":
        return (0, 0.0, 0, n)
    m = re.search(r"gemini-(\d+(?:\.\d+)?)", n)
    ver = float(m.group(1)) if m else 0.0
    if "flash" in n and "lite" not in n:
        grupo = 1
    elif "pro" in n:
        grupo = 2
    elif "lite" in n:
        grupo = 3
    else:
        grupo = 4
    es_estable = 0 if ("preview" not in n and "exp" not in n) else 1
    return (grupo, -ver, es_estable, n)

def obtener_modelo_activo():
    if st.session_state.get("modelo_activo"):
        return st.session_state["modelo_activo"]
    excluidos = (
        "tts", "imagen", "veo", "embed", "aqa", "audio", "live",
        "robotics", "computer-use", "lyria", "banana", "transcribe",
        "whisper", "-image", "customtools", "deep-research",
    )
    candidatos = []
    try:
        for mod in client.models.list():
            nombre = (getattr(mod, "name", "") or "").replace("models/", "")
            acciones = (
                getattr(mod, "supported_actions", None)
                or getattr(mod, "supported_generation_methods", None)
                or []
            )
            if not nombre.lower().startswith("gemini-"):
                continue
            if any(x in nombre.lower() for x in excluidos):
                continue
            if acciones and not any("generatecontent" in str(a).lower() for a in acciones):
                continue
            candidatos.append(nombre)
    except Exception:
        pass

    candidatos = sorted(set(candidatos), key=prioridad_modelo)
    for r in [
        "gemini-flash-latest", "gemini-2.5-flash-lite", "gemini-3-flash-preview",
        "gemini-2.5-flash", "gemini-2.0-flash", "gemini-pro-latest",
    ]:
        if r not in candidatos:
            candidatos.append(r)

    errores = []
    for nombre in candidatos:
        try:
            resp = client.models.generate_content(model=nombre, contents="OK")
            if resp and resp.text:
                st.session_state["modelo_activo"] = nombre
                return nombre
        except Exception as e:
            errores.append(f"{nombre}: {str(e)[:80]}")
    raise RuntimeError("No hay ningún modelo de Gemini activo:\n" + "\n".join(errores[:6]))

def bytes_a_parte_gemini(raw_bytes, nombre_archivo, temporales_gemini):
    mime = mime_por_nombre(nombre_archivo)
    if len(raw_bytes) <= 15 * 1024 * 1024:
        return types.Part.from_bytes(data=raw_bytes, mime_type=mime)
    with tempfile.NamedTemporaryFile(delete=False, suffix=ext_por_nombre(nombre_archivo)) as tmp:
        tmp.write(raw_bytes)
        tmp_path = tmp.name
    try:
        f = client.files.upload(file=tmp_path)
        while getattr(f.state, "name", "") == "PROCESSING":
            time.sleep(2)
            f = client.files.get(name=f.name)
        temporales_gemini.append(f.name)
        return f
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

def generar_texto(modelo, contents, temp=0.1, usar_busqueda=False, json_mode=False):
    kwargs = {"temperature": temp}
    if json_mode:
        kwargs["response_mime_type"] = "application/json"
    if usar_busqueda:
        kwargs["tools"] = [types.Tool(google_search=types.GoogleSearch())]
    try:
        return client.models.generate_content(
            model=modelo,
            contents=contents,
            config=types.GenerateContentConfig(**kwargs),
        ).text or ""
    except Exception:
        if usar_busqueda:
            kwargs.pop("tools", None)
            return client.models.generate_content(
                model=modelo,
                contents=contents,
                config=types.GenerateContentConfig(**kwargs),
            ).text or ""
        raise

def obtener_transcripcion(video_id):
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
        if hasattr(YouTubeTranscriptApi, "get_transcript"):
            data = YouTubeTranscriptApi.get_transcript(video_id, languages=["es", "en"])
            return " ".join(x["text"] for x in data)[:7000]
        data = YouTubeTranscriptApi().fetch(video_id, languages=["es", "en"])
        return " ".join(getattr(x, "text", str(x)) for x in data)[:7000]
    except Exception:
        return None

def buscar_youtube(queries, max_por_query=2):
    videos = {}
    ydl_opts = {"quiet": True, "extract_flat": True, "skip_download": True, "no_warnings": True}
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        for q in queries:
            try:
                info = ydl.extract_info(f"ytsearch{max_por_query}:{q}", download=False)
                for entry in (info.get("entries") or []):
                    vid = entry.get("id")
                    if vid and vid not in videos:
                        videos[vid] = {
                            "titulo": entry.get("title", ""),
                            "canal": entry.get("uploader") or entry.get("channel", ""),
                            "url": f"https://www.youtube.com/watch?v={vid}",
                            "transcripcion": obtener_transcripcion(vid),
                        }
            except Exception:
                continue
    return list(videos.values())

def buscar_pubmed(query, retmax=5):
    try:
        r = requests.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            params={"db": "pubmed", "term": query, "retmax": retmax, "retmode": "json", "sort": "relevance"},
            timeout=15,
        )
        ids = r.json().get("esearchresult", {}).get("idlist", [])
        if not ids:
            return "No se encontraron estudios en PubMed para esta consulta."
        r2 = requests.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            params={"db": "pubmed", "id": ",".join(ids), "retmode": "xml"},
            timeout=20,
        )
        root = ET.fromstring(r2.content)
        articulos = []
        for art in root.findall(".//PubmedArticle"):
            pmid = art.findtext(".//PMID") or ""
            titulo_el = art.find(".//ArticleTitle")
            titulo = "".join(titulo_el.itertext()) if titulo_el is not None else ""
            anio = (
                art.findtext(".//Journal/JournalIssue/PubDate/Year")
                or art.findtext(".//Journal/JournalIssue/PubDate/MedlineDate")
                or ""
            )
            journal = art.findtext(".//Journal/Title") or ""
            abstract = " ".join("".join(ab.itertext()) for ab in art.findall(".//Abstract/AbstractText"))
            articulos.append(f"PMID: {pmid} | {anio} | {journal}\nTítulo: {titulo}\nResumen: {abstract[:1200]}")
        return "\n\n---\n\n".join(articulos)
    except Exception as e:
        return f"No se pudo consultar PubMed: {e}"

def ejecutar_4_agentes(codigo_interno, archivos_ficha_bytes, fotos_bytes, notas_extra, historial_previo, barra):
    modelo = obtener_modelo_activo()
    articulos_db = listar_conocimiento("articulo", solo_activos=True)
    guias_db = listar_conocimiento("guia", solo_activos=True)
    habilidad_db = listar_conocimiento("habilidad", solo_activos=True)

    if not articulos_db:
        raise ValueError("Primero sube tu 'articulo_16.pdf' en la pestaña '📚 Biblioteca Fija'.")

    instrucciones_habilidad = (
        habilidad_db[-1].get("contenido_texto") if habilidad_db else HABILIDAD_POR_DEFECTO
    ) or HABILIDAD_POR_DEFECTO

    temporales_gemini = []
    try:
        barra.progress(5, text="Preparando biblioteca fija y archivos...")
        partes_art = [
            bytes_a_parte_gemini(descargar_storage(a["ruta_storage"]), a["titulo"], temporales_gemini)
            for a in articulos_db if a.get("ruta_storage")
        ]
        partes_guias = [
            bytes_a_parte_gemini(descargar_storage(g["ruta_storage"]), g["titulo"], temporales_gemini)
            for g in guias_db if g.get("ruta_storage")
        ]
        partes_ficha = [
            bytes_a_parte_gemini(data, nom, temporales_gemini)
            for nom, data in archivos_ficha_bytes
        ]
        partes_fotos = [
            bytes_a_parte_gemini(data, nom, temporales_gemini)
            for nom, data in fotos_bytes
        ]

        # Paso 0: extracción sin datos personales
        barra.progress(20, text="[0/4] Leyendo Ficha VER4 y fotos (solo con código interno)...")
        prompt_ext = f"""
Lee la Ficha de Evaluación Clínica VER4 adjunta (y fotos corporales/faciales/capilares si existen).
Identifica al caso ÚNICAMENTE como {codigo_interno}. NO transcribas ni incluyas Nombre ni DNI si aparecieran visibles.
Extrae fielmente (marca "En blanco" lo vacío):
1. Edad, sexo, ocupación.
2. Antropometría y signos vitales (talla, peso, IMC calculado si aplica, perímetro abdominal, función cardiopulmonar, PA, FC, FR, VO2max).
3. Hidratación y hábitos dietéticos.
4. Actividad física, exposición solar y sueño.
5. Bienestar psicológico y entorno social.
6. Perfil bioquímico (glucosa, colesterol, hemoglobina, ácido úrico).
7. Antecedentes patológicos, síntomas y medicación/suplementación actual.
8. Plan de acción deseado.
9. Observaciones visuales descriptivas (solo si se adjuntaron fotos; sin diagnóstico definitivo).
Notas adicionales del técnico: {notas_extra or "Ninguna"}
"""
        datos_ficha = generar_texto(modelo, partes_ficha + partes_fotos + [prompt_ext], temp=0.0)

        # Agente 1
        barra.progress(40, text="[1/4] Agente 1: Comparando contra tu artículo base...")
        prompt_a1 = f"""
Eres el Agente 1 (Comparador con el artículo base).
Compara los datos de {codigo_interno} (y fotos si hay) con el artículo PDF adjunto.
Si hay historial de visitas previas, incluye también evolución/cambios relevantes.
Entrega:
1. Coincidencias y hallazgos clave según criterios del artículo (cita sección/idea).
2. Valores fuera de lo óptimo o señales de alarma según el artículo.
3. Datos faltantes en la ficha.
No inventes nada que no esté en los documentos.

DATOS DE LA FICHA ({codigo_interno}):
{datos_ficha}

HISTORIAL PREVIO RESUMIDO:
{historial_previo or "Primera evaluación registrada."}
"""
        res_a1 = generar_texto(modelo, partes_art + partes_fotos + [prompt_a1], temp=0.1)

        # Agente 2
        barra.progress(60, text="[2/4] Agente 2: Revisando tus guías de YouTube + búsqueda médica...")
        plan_prompt = f"""
Con base en esta Ficha VER4 y sabiendo que hay {len(partes_guias)} guías PDF propias de YouTube cargadas,
decide si conviene buscar videos adicionales en YouTube de médicos o canales de salud de máxima calidad.
Responde SOLO en JSON válido:
{{"buscar": true, "queries": ["consulta medica en español 1", "medical guideline protocol query 2"]}}

DATOS DE LA FICHA:
{datos_ficha}
"""
        plan_raw = generar_texto(modelo, partes_guias + [plan_prompt], temp=0.1, json_mode=True)
        try:
            plan_yt = json.loads(re.sub(r"```json|```", "", plan_raw).strip())
            queries_yt = plan_yt.get("queries", [])[:2] if plan_yt.get("buscar", True) else []
        except Exception:
            queries_yt = []

        contexto_yt = "No se necesitaron búsquedas adicionales en YouTube."
        if queries_yt:
            vids = buscar_youtube(queries_yt, max_por_query=2)
            bloques = []
            for v in vids:
                tr = v["transcripcion"] or "(Subtítulos no disponibles desde este servidor; usar título, canal y búsqueda web)."
                bloques.append(f"Título: {v['titulo']}\nCanal: {v['canal']}\nURL: {v['url']}\nTranscripción (extracto): {tr}")
            contexto_yt = "\n\n---\n\n".join(bloques) if bloques else "No se obtuvieron videos."

        prompt_a2 = f"""
Eres el Agente 2 (Revisor de protocolos de YouTube de médicos y profesionales de la salud).
Primero analiza las guías PDF adjuntas (si hay alguna) y luego complementa con los videos de YouTube encontrados abajo.
Prioriza canales médicos/institucionales de máxima calidad; descarta contenido sin respaldo clínico.
Cita siempre la fuente exacta (nombre de guía PDF o Título + Canal + URL).

DATOS DE LA FICHA ({codigo_interno}):
{datos_ficha}

VIDEOS ENCONTRADOS EN YOUTUBE:
{contexto_yt}
"""
        res_a2 = generar_texto(modelo, partes_guias + [prompt_a2], temp=0.1, usar_busqueda=True)

        # Agente 3
        barra.progress(78, text="[3/4] Agente 3: Contrastando con PubMed y guías científicas...")
        q_pubmed = generar_texto(
            modelo,
            f"A partir de los principales hallazgos de esta evaluación preventiva, devuelve UNA sola búsqueda corta en inglés (3 a 6 palabras clave médicas, sin comillas ni explicaciones) para PubMed:\n{datos_ficha}",
            temp=0.0,
        ).strip()
        res_pubmed = buscar_pubmed(q_pubmed, retmax=5)
        prompt_a3 = f"""
Eres el Agente 3 (Auditor de evidencia científica).
Contrasta los hallazgos y el plan deseado de {codigo_interno} usando los estudios reales de PubMed abajo y guías clínicas oficiales (OMS, AHA, ESC, NICE, ADA, MINSA, etc.).
Cada afirmación científica debe llevar su PMID o enlace/guía verificada. Si falta información para concluir algo, dilo.

DATOS DE LA FICHA:
{datos_ficha}

ARTÍCULOS REALES DE PUBMED (consulta: {q_pubmed}):
{res_pubmed}
"""
        res_a3 = generar_texto(modelo, prompt_a3, temp=0.1, usar_busqueda=True)

        # Agente 4
        barra.progress(92, text="[4/4] Agente 4: Verificando todo y armando la Ficha Clínica de Salida...")
        prompt_a4 = f"""
Eres el Agente 4 (Verificador final y redactor de la Ficha Clínica de Salida).
Sigue estas instrucciones de la habilidad configurada por el usuario:
---
{instrucciones_habilidad}
---

Reglas obligatorias:
- Identifica al paciente ÚNICAMENTE como {codigo_interno}. NO incluyas Nombre ni DNI.
- Encabeza como: "PROPUESTA DE EVALUACIÓN CLÍNICA PREVENTIVA — PARA REVISIÓN, CONTRASTE Y VISTO BUENO MÉDICO".
- No presentes nada como diagnóstico definitivo; usa lenguaje de hallazgo/evaluación preliminar a confirmar por el médico.
- Cruza los 3 reportes: marca qué está CONFIRMADO, qué tiene CONTRADICCIÓN o discrepancia y qué requiere REVISIÓN o estudios adicionales.
- Elimina afirmaciones sin respaldo o cita real.
- Incluye una tabla resumen de verificación y, si hubo historial previo, una breve sección de evolución.

DATOS DE LA FICHA ({codigo_interno}):
{datos_ficha}

HISTORIAL PREVIO:
{historial_previo or "Primera evaluación."}

=== REPORTE AGENTE 1 (ARTÍCULO BASE) ===
{res_a1}

=== REPORTE AGENTE 2 (GUÍAS Y YOUTUBE MÉDICO) ===
{res_a2}

=== REPORTE AGENTE 3 (EVIDENCIA CIENTÍFICA) ===
{res_a3}
"""
        res_final = generar_texto(modelo, prompt_a4, temp=0.1)
        barra.progress(100, text="✅ Evaluación completada.")
        return modelo, datos_ficha, res_a1, res_a2, res_a3, res_final
    finally:
        for fname in temporales_gemini:
            try:
                client.files.delete(name=fname)
            except Exception:
                pass

# ==========================================================
# ENCABEZADO Y NAVEGACIÓN
# ==========================================================
col_t, col_u = st.columns([4, 1])
with col_t:
    st.title("🩺 VER4” — Evaluación Clínica Preventiva")
    st.caption(f"Rol activo: **{st.session_state['rol']}** | 🔒 A Gemini solo se envía el código interno (ej. VER4-0001), nunca el DNI ni el nombre.")
with col_u:
    if st.button("Cerrar sesión", use_container_width=True):
        st.session_state["rol"] = None
        st.rerun()

tab_nueva, tab_hist, tab_medico, tab_bib = st.tabs([
    "🧪 Nueva Evaluación",
    "📋 Pacientes e Historial",
    "🩺 Revisión Médica",
    "📚 Biblioteca Fija",
])

# ==========================================================
# TAB 1: NUEVA EVALUACIÓN
# ==========================================================
with tab_nueva:
    st.subheader("1. Identificar paciente (por DNI o nuevo registro)")
    dni_busq = st.text_input("Ingresa el DNI del paciente", key="dni_eval").strip()
    paciente_sel = None

    if dni_busq:
        paciente_sel = buscar_paciente_por_dni(dni_busq)
        if paciente_sel:
            st.success(
                f"Paciente encontrado: **{paciente_sel['nombre']}** | DNI: `{paciente_sel['dni']}` | "
                f"Código interno para IA: **`{paciente_sel['codigo_interno']}`**"
            )
        else:
            st.info("No existe aún. Regístralo aquí abajo para asignarle su código de seguimiento:")
            with st.form("nuevo_pac_form"):
                n_nombre = st.text_input("Nombre completo")
                n_tel = st.text_input("Teléfono / WhatsApp (opcional)")
                n_cons = st.checkbox("El paciente firmó / aceptó consentimiento informado para evaluación, seguimiento y base de datos")
                if st.form_submit_button("Registrar paciente"):
                    if not n_nombre.strip():
                        st.error("Ingresa el nombre del paciente.")
                    elif not n_cons:
                        st.error("Confirma el consentimiento informado antes de registrar.")
                    else:
                        nuevo = sb.table("pacientes").insert({
                            "dni": limpiar_dni(dni_busq),
                            "nombre": n_nombre.strip(),
                            "telefono": n_tel.strip(),
                            "consentimiento": True,
                        }).execute().data[0]
                        st.success(f"Registrado como **{nuevo['codigo_interno']}**.")
                        st.rerun()

    st.divider()
    st.subheader("2. Subir Ficha VER4 llena + fotos opcionales")
    fichas_up = st.file_uploader(
        "Ficha Clínica VER4 llena (PDF o fotos de las páginas)",
        type=["pdf", "jpg", "jpeg", "png"],
        accept_multiple_files=True,
        key="up_ficha",
    )
    fotos_up = st.file_uploader(
        "Fotos corporales, faciales o capilares (opcional)",
        type=["jpg", "jpeg", "png"],
        accept_multiple_files=True,
        key="up_fotos",
    )
    notas_extra = st.text_area("Observaciones rápidas del técnico (opcional)", height=80)

    if st.button("🚀 Ejecutar los 4 Agentes y Guardar en Historia Clínica", type="primary", use_container_width=True):
        if not paciente_sel:
            st.error("Primero busca o registra al paciente por su DNI.")
        elif not fichas_up:
            st.error("Sube al menos un archivo de la Ficha VER4 llena.")
        else:
            barra = st.progress(0, text="Iniciando...")
            try:
                prevs = (
                    sb.table("evaluaciones")
                    .select("fecha, estado_medico, datos_ficha")
                    .eq("paciente_id", paciente_sel["id"])
                    .order("fecha", desc=True)
                    .limit(2)
                    .execute()
                    .data or []
                )
                hist_txt = "\n\n---\n\n".join(
                    f"Visita {formatear_fecha(x['fecha'])} ({x['estado_medico']}):\n{(x.get('datos_ficha') or '')[:1500]}"
                    for x in prevs
                )

                ficha_bytes = [(f.name, f.getvalue()) for f in fichas_up]
                foto_bytes = [(f.name, f.getvalue()) for f in (fotos_up or [])]

                modelo, datos_f, r1, r2, r3, r_final = ejecutar_4_agentes(
                    paciente_sel["codigo_interno"], ficha_bytes, foto_bytes, notas_extra, hist_txt, barra
                )

                # Guardar archivos en Storage privado
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                rutas_guardadas = []
                for nom, raw in ficha_bytes:
                    rp = f"evaluaciones/{paciente_sel['codigo_interno']}/{ts}_ficha_{limpiar_nombre(nom)}"
                    subir_storage(rp, raw, mime_por_nombre(nom))
                    rutas_guardadas.append({"tipo": "ficha", "nombre": nom, "ruta": rp})
                for nom, raw in foto_bytes:
                    rp = f"evaluaciones/{paciente_sel['codigo_interno']}/{ts}_foto_{limpiar_nombre(nom)}"
                    subir_storage(rp, raw, mime_por_nombre(nom))
                    rutas_guardadas.append({"tipo": "foto", "nombre": nom, "ruta": rp})

                # Guardar evaluación en BD
                ev = sb.table("evaluaciones").insert({
                    "paciente_id": paciente_sel["id"],
                    "codigo_interno": paciente_sel["codigo_interno"],
                    "modelo_usado": modelo,
                    "datos_ficha": datos_f,
                    "reporte_a1": r1,
                    "reporte_a2": r2,
                    "reporte_a3": r3,
                    "ficha_salida": r_final,
                    "rutas_archivos": rutas_guardadas,
                    "estado_medico": "Pendiente de revisión",
                }).execute().data[0]

                st.session_state["ultima_eval"] = ev
                st.success(f"Guardado en la historia clínica de **{paciente_sel['codigo_interno']}** (modelo: `{modelo}`).")
            except Exception as e:
                st.error(f"Error al ejecutar: {e}")

    if st.session_state.get("ultima_eval"):
        ev = st.session_state["ultima_eval"]
        st.divider()
        st.subheader(f"Ficha Clínica de Salida — {ev['codigo_interno']}")
        st.markdown(ev["ficha_salida"] or "")
        html_doc = generar_html_imprimible(
            ev["codigo_interno"], formatear_fecha(ev.get("fecha")), ev.get("estado_medico"), ev.get("ficha_salida")
        )
        c1, c2 = st.columns(2)
        c1.download_button(
            "📄 Descargar imprimible (HTML → Guardar como PDF)",
            data=html_doc.encode("utf-8"),
            file_name=f"VER4_{ev['codigo_interno']}.html",
            mime="text/html",
            use_container_width=True,
        )
        c2.download_button(
            "📝 Descargar en texto (.md)",
            data=(ev["ficha_salida"] or "").encode("utf-8"),
            file_name=f"VER4_{ev['codigo_interno']}.md",
            mime="text/markdown",
            use_container_width=True,
        )
        with st.expander("Ver detalle interno de los Agentes 1, 2 y 3"):
            st.markdown("### Agente 1 — Tu artículo base")
            st.markdown(ev.get("reporte_a1") or "")
            st.markdown("### Agente 2 — Guías y YouTube médico")
            st.markdown(ev.get("reporte_a2") or "")
            st.markdown("### Agente 3 — Evidencia científica (PubMed + Guías)")
            st.markdown(ev.get("reporte_a3") or "")

# ==========================================================
# TAB 2: PACIENTES E HISTORIAL
# ==========================================================
with tab_hist:
    st.subheader("Base de datos e historia clínica de seguimiento")
    filtro = st.text_input("Buscar por DNI, nombre o código VER4")
    pacs = listar_pacientes(filtro)
    if not pacs:
        st.info("Aún no hay pacientes registrados.")
    else:
        opciones = {f"{p['codigo_interno']} — {p['nombre']} (DNI: {p['dni']})": p for p in pacs}
        sel_label = st.selectbox("Selecciona un paciente", list(opciones.keys()))
        p = opciones[sel_label]
        st.caption(f"Teléfono: {p.get('telefono') or '-'} | Registro: {formatear_fecha(p.get('creado_en'))} | Consentimiento: {'✅' if p.get('consentimiento') else '❌'}")

        evs = (
            sb.table("evaluaciones")
            .select("*")
            .eq("paciente_id", p["id"])
            .order("fecha", desc=True)
            .execute()
            .data or []
        )
        if not evs:
            st.info("Este paciente todavía no tiene evaluaciones.")
        for ev in evs:
            titulo_exp = f"{formatear_fecha(ev['fecha'])} — {ev['estado_medico']}"
            with st.expander(titulo_exp):
                st.markdown(ev.get("ficha_salida") or "")
                if ev.get("medico_nombre") or ev.get("notas_medico"):
                    st.info(f"**Médico:** {ev.get('medico_nombre') or '-'}\n\n**Observaciones:** {ev.get('notas_medico') or '-'}")
                html_doc = generar_html_imprimible(
                    ev["codigo_interno"], formatear_fecha(ev.get("fecha")),
                    ev.get("estado_medico"), ev.get("ficha_salida"),
                    ev.get("medico_nombre") or "", ev.get("notas_medico") or "",
                )
                st.download_button(
                    "📄 Descargar informe imprimible",
                    data=html_doc.encode("utf-8"),
                    file_name=f"VER4_{ev['codigo_interno']}_{str(ev['id'])[:6]}.html",
                    mime="text/html",
                    key=f"dl_hist_{ev['id']}",
                )
                archivos = ev.get("rutas_archivos") or []
                fotos = [a for a in archivos if a.get("tipo") == "foto"]
                if fotos:
                    st.markdown("**Fotos clínicas adjuntas:**")
                    cols = st.columns(min(len(fotos), 3))
                    for i, ft in enumerate(fotos):
                        try:
                            cols[i % 3].image(descargar_storage(ft["ruta"]), caption=ft["nombre"], use_container_width=True)
                        except Exception:
                            cols[i % 3].caption(f"(No se pudo cargar {ft['nombre']})")

# ==========================================================
# TAB 3: REVISIÓN MÉDICA
# ==========================================================
with tab_medico:
    st.subheader("Panel de contraste y visto bueno médico")
    ver_todos = st.checkbox("Mostrar también casos ya revisados", value=False)
    q = sb.table("evaluaciones").select("*").order("fecha", desc=True)
    if not ver_todos:
        q = q.eq("estado_medico", "Pendiente de revisión")
    casos = q.execute().data or []

    if not casos:
        st.success("No hay casos pendientes de revisión médica.")
    else:
        etiqs = {f"{c['codigo_interno']} | {formatear_fecha(c['fecha'])} | {c['estado_medico']}": c for c in casos}
        chosen = st.selectbox("Selecciona una evaluación", list(etiqs.keys()))
        caso = etiqs[chosen]

        st.markdown(f"### Caso `{caso['codigo_interno']}`")
        st.markdown(caso.get("ficha_salida") or "")

        archivos = caso.get("rutas_archivos") or []
        if archivos:
            with st.expander("Ver ficha de entrada y fotos clínicas adjuntas"):
                for a in archivos:
                    try:
                        raw = descargar_storage(a["ruta"])
                        if a["nombre"].lower().endswith((".jpg", ".jpeg", ".png")):
                            st.image(raw, caption=f"{a['tipo']}: {a['nombre']}", width=420)
                        else:
                            st.download_button(
                                f"Descargar {a['nombre']}",
                                data=raw,
                                file_name=a["nombre"],
                                key=f"med_dl_{caso['id']}_{a['ruta']}",
                            )
                    except Exception:
                        st.caption(f"No se pudo cargar {a['nombre']}")

        with st.expander("Auditar evidencia de los Agentes 1, 2 y 3"):
            st.markdown("#### Agente 1 — Artículo base")
            st.markdown(caso.get("reporte_a1") or "")
            st.markdown("#### Agente 2 — Guías / YouTube médico")
            st.markdown(caso.get("reporte_a2") or "")
            st.markdown("#### Agente 3 — Evidencia científica")
            st.markdown(caso.get("reporte_a3") or "")

        st.divider()
        with st.form("form_val_medico"):
            nuevo_estado = st.selectbox(
                "Dictamen / Estado",
                ["Aprobado / Visto Bueno", "Aprobado con observaciones", "Requiere más estudios / reevaluar"],
            )
            med_nombre = st.text_input("Nombre del médico y CMP", value=caso.get("medico_nombre") or "")
            med_notas = st.text_area("Observaciones, ajustes al diagnóstico o indicaciones", value=caso.get("notas_medico") or "", height=120)
            if st.form_submit_button("Guardar validación médica", type="primary"):
                sb.table("evaluaciones").update({
                    "estado_medico": nuevo_estado,
                    "medico_nombre": med_nombre.strip(),
                    "notas_medico": med_notas.strip(),
                    "validado_en": datetime.now(timezone.utc).isoformat(),
                }).eq("id", caso["id"]).execute()
                st.success("Validación médica guardada.")
                st.rerun()

# ==========================================================
# TAB 4: BIBLIOTECA FIJA
# ==========================================================
with tab_bib:
    st.subheader("Conocimiento fijo (lo subes UNA vez y queda para siempre)")
    st.caption("Aquí guardas tu artículo_16.pdf, tus PDFs de guías de YouTube y las instrucciones de tu habilidad de Gemini.")

    c_left, c_right = st.columns(2)
    with c_left:
        st.markdown("#### Subir PDF (Artículo base o Guía de YouTube)")
        tipo_pdf = st.selectbox("¿Qué tipo de documento es?", ["articulo", "guia"])
        pdf_up = st.file_uploader("Selecciona tu PDF", type=["pdf"], key="bib_pdf")
        if st.button("Guardar PDF en biblioteca fija"):
            if not pdf_up:
                st.error("Selecciona primero un PDF.")
            else:
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                ruta = f"biblioteca/{tipo_pdf}_{ts}_{limpiar_nombre(pdf_up.name)}"
                subir_storage(ruta, pdf_up.getvalue(), "application/pdf")
                sb.table("conocimiento").insert({
                    "tipo": tipo_pdf,
                    "titulo": pdf_up.name,
                    "ruta_storage": ruta,
                    "activo": True,
                }).execute()
                st.success(f"Guardado: {pdf_up.name}")
                st.rerun()

    with c_right:
        st.markdown("#### Instrucciones de tu Habilidad (Gem de Gemini)")
        hab_actuales = listar_conocimiento("habilidad", solo_activos=True)
        texto_ini = hab_actuales[-1]["contenido_texto"] if hab_actuales else HABILIDAD_POR_DEFECTO
        nuevo_prompt = st.text_area("Pega aquí las instrucciones exactas de tu habilidad", value=texto_ini, height=200)
        if st.button("Guardar instrucciones de la habilidad"):
            if hab_actuales:
                sb.table("conocimiento").update({"activo": False}).eq("tipo", "habilidad").execute()
            sb.table("conocimiento").insert({
                "tipo": "habilidad",
                "titulo": "Habilidad VER4",
                "contenido_texto": nuevo_prompt.strip(),
                "activo": True,
            }).execute()
            st.success("Instrucciones guardadas para todas las próximas evaluaciones.")
            st.rerun()

    st.divider()
    st.markdown("#### Documentos activos en tu biblioteca")
    items = listar_conocimiento(solo_activos=False)
    if not items:
        st.info("Todavía no hay archivos en tu biblioteca. Sube tu articulo_16.pdf para empezar.")
    for it in items:
        if it["tipo"] == "habilidad" and not it["activo"]:
            continue
        col1, col2, col3 = st.columns([4, 1, 1])
        estado_txt = "Activo" if it["activo"] else "Inactivo"
        col1.write(f"**[{it['tipo'].upper()}]** {it['titulo']} — _{estado_txt}_")
        if col2.button("Activar/Desactivar", key=f"tog_{it['id']}"):
            sb.table("conocimiento").update({"activo": not it["activo"]}).eq("id", it["id"]).execute()
            st.rerun()
        if col3.button("Eliminar", key=f"del_{it['id']}"):
            if it.get("ruta_storage"):
                eliminar_storage(it["ruta_storage"])
            sb.table("conocimiento").delete().eq("id", it["id"]).execute()
            st.rerun()
