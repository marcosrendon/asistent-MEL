# -*- coding: utf-8 -*-
"""
Extensión Móvil en la Nube (PWA) para MEL estilo ChatGPT:
- Respuesta de texto instantánea en /api/chat (1-2s).
- Síntesis de voz argentina ultrarrápida en /api/tts (<0.6s con es-AR-ElenaNeural + respaldo daniela.onnx).
- Sin fallback a speechSynthesis genérico del teléfono.
"""

import os
import io
import re
import html
import json
import time
import wave
import base64
import socket
import asyncio
import sqlite3
import threading
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

import requests

try:
    import edge_tts
except Exception:
    edge_tts = None

try:
    from piper import PiperVoice
    from piper.config import SynthesisConfig
except Exception:
    PiperVoice = None
    SynthesisConfig = None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.getenv("MEL_DB_PATH", os.path.join(BASE_DIR, "mel_memoria.db"))
CARPETA_UPLOADS = os.path.join(BASE_DIR, "uploads_movil")
os.makedirs(CARPETA_UPLOADS, exist_ok=True)

VOICE_PATH = os.path.join(BASE_DIR, "daniela.onnx")
VOICE_JSON_PATH = os.path.join(BASE_DIR, "daniela.onnx.json")

VOICE_URL = os.getenv(
    "MEL_VOICE_URL",
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/es/es_AR/daniela/high/es_AR-daniela-high.onnx",
)
VOICE_JSON_URL = os.getenv(
    "MEL_VOICE_JSON_URL",
    "https://huggingface.co/rhasspy/piper-voices/resolve/main/es/es_AR/daniela/high/es_AR-daniela-high.onnx.json",
)

PUERTO_MOVIL = int(os.getenv("PORT") or os.getenv("MEL_MOVIL_PORT") or "8765")
SYNC_TOKEN = os.getenv("MEL_SYNC_TOKEN", "mel_clave_secreta_2026")
URL_NUBE_DEFAULT = os.getenv("MEL_NUBE_URL", "https://asistent-mel.onrender.com").rstrip("/")

GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or os.getenv("groq_api_key") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or os.getenv("openrouter_api_key") or "").strip()
GROQ_MODEL = os.getenv("MEL_GROQ_MODEL", "openai/gpt-oss-20b").strip()
OPENROUTER_MODEL = os.getenv("MEL_OPENROUTER_MODEL", "openrouter/free").strip()

LLAMA_SYSTEM_PROMPT = (
    "Eres MEL, una asistente personal con voz femenina argentina. "
    "Tu idioma habitual es español rioplatense de Argentina, con un toque criollo y "
    "gaucho suave, cálido y auténtico. Usá voseo de manera natural: vos, tenés, podés, "
    "querés, mirá, contame. Respondé de forma breve, clara y directa (máximo 2 o 3 oraciones) "
    "para ser leída en voz alta. Evitá Markdown, asteriscos o emojis innecesarios."
)


def asegurar_modelo_voz():
    try:
        if not os.path.exists(VOICE_JSON_PATH) or os.path.getsize(VOICE_JSON_PATH) < 500:
            r_json = requests.get(VOICE_JSON_URL, timeout=(10, 45))
            r_json.raise_for_status()
            with open(VOICE_JSON_PATH, "wb") as f:
                f.write(r_json.content)

        if not os.path.exists(VOICE_PATH) or os.path.getsize(VOICE_PATH) < 10_000_000:
            with requests.get(VOICE_URL, stream=True, timeout=(10, 180)) as r:
                r.raise_for_status()
                with open(VOICE_PATH, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 256):
                        if chunk:
                            f.write(chunk)
        return True
    except Exception as exc:
        print(f"[MEL Móvil] Aviso modelo Piper: {exc}")
        return False


voice_piper = None
syn_config = None
voice_lock = threading.Lock()

if __name__ == "__main__" and edge_tts is None and PiperVoice is not None and asegurar_modelo_voz():
    try:
        voice_piper = PiperVoice.load(VOICE_PATH)
        if SynthesisConfig is not None:
            syn_config = SynthesisConfig(
                speaker_id=None,
                length_scale=1.02,
                noise_scale=0.18,
                noise_w_scale=0.30,
                volume=0.92,
                normalize_audio=True,
            )
        print("[MEL Móvil] Voz Piper (daniela.onnx) cargada.")
    except Exception as exc:
        print(f"[MEL Móvil] Aviso Piper: {exc}")


def preparar_texto_para_voz(texto):
    if not texto:
        return ""
    texto = html.unescape(str(texto))
    texto = re.sub(r"https?://\S+|www\.\S+", " ", texto)
    texto = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", texto)
    texto = texto.replace("&", " y ").replace("+", " más ")
    texto = texto.replace("=", " es igual a ").replace("°C", " grados Celsius")
    texto = re.sub(r"(\d+(?:[.,]\d+)?)\s*%", r"\1 por ciento", texto)
    texto = re.sub(r"[\[\]{}<>*_`|\\~^#]", " ", texto)
    texto = re.sub(r"\s+", " ", texto).strip()
    return texto[:450]


async def _generar_edge_tts_async(texto_limpio):
    comunicador = edge_tts.Communicate(texto_limpio, "es-AR-ElenaNeural", rate="+3%")
    buf = io.BytesIO()
    async for chunk in comunicador.stream():
        if chunk["type"] == "audio":
            buf.write(chunk["data"])
    return buf.getvalue()


def sintetizar_audio_argentino(texto):
    """Genera audio en español argentino: rápido con es-AR-ElenaNeural (MP3) o respaldo daniela.onnx (WAV)."""
    texto_limpio = preparar_texto_para_voz(texto)
    if not texto_limpio:
        return None, None

    if edge_tts is not None:
        try:
            mp3_bytes = asyncio.run(_generar_edge_tts_async(texto_limpio))
            if mp3_bytes:
                return mp3_bytes, "audio/mpeg"
        except Exception as exc:
            print(f"[MEL Móvil] Edge TTS falló, usando Piper: {exc}")

    if voice_piper is not None:
        with voice_lock:
            try:
                buf = io.BytesIO()
                with wave.open(buf, "wb") as wav_file:
                    if syn_config is not None:
                        try:
                            voice_piper.synthesize_wav(texto_limpio[:240], wav_file, syn_config=syn_config)
                            return buf.getvalue(), "audio/wav"
                        except Exception:
                            pass
                    chunks = list(voice_piper.synthesize(texto_limpio[:240]))
                    if not chunks:
                        return None, None
                    wav_file.setnchannels(chunks[0].sample_channels)
                    wav_file.setsampwidth(chunks[0].sample_width)
                    wav_file.setframerate(chunks[0].sample_rate)
                    for ch in chunks:
                        wav_file.writeframes(ch.audio_int16_bytes)
                return buf.getvalue(), "audio/wav"
            except Exception as exc:
                print(f"[MEL Móvil] Error Piper: {exc}")

    return None, None


def init_db():
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memoria (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tipo TEXT,
                clave TEXT,
                valor TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS conversacion (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entrada TEXT,
                salida TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
        """)


def guardar_memoria(tipo, clave, valor):
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO memoria (tipo, clave, valor) VALUES (?, ?, ?)",
            (tipo, clave, valor),
        )


def guardar_conversacion(entrada, salida, created_at=None):
    with sqlite3.connect(DB_PATH) as conn:
        if created_at:
            existe = conn.execute(
                "SELECT 1 FROM conversacion WHERE entrada=? AND salida=? LIMIT 1",
                (entrada, salida),
            ).fetchone()
            if not existe:
                conn.execute(
                    "INSERT INTO conversacion (entrada, salida, created_at) VALUES (?, ?, ?)",
                    (entrada, salida, created_at),
                )
        else:
            conn.execute(
                "INSERT INTO conversacion (entrada, salida) VALUES (?, ?)",
                (entrada, salida),
            )


def contexto_para_respuesta():
    with sqlite3.connect(DB_PATH) as conn:
        filas = conn.execute(
            "SELECT tipo, clave, valor FROM memoria ORDER BY id DESC LIMIT 15"
        ).fetchall()
    if not filas:
        return ""
    return "\n".join(f"- {t}: {c} = {v}" for t, c, v in filas)


def obtener_historial_reciente(limite=40):
    init_db()
    with sqlite3.connect(DB_PATH) as conn:
        filas = conn.execute(
            "SELECT id, entrada, salida, created_at FROM conversacion ORDER BY id DESC LIMIT ?",
            (limite,),
        ).fetchall()
    return [
        {"id": f[0], "usuario": f[1], "mel": f[2], "fecha": f[3]}
        for f in reversed(filas)
    ]


def _extraer_texto_respuesta(datos):
    choices = datos.get("choices") or []
    if not choices:
        return ""
    msg = (choices[0] or {}).get("message") or {}
    contenido = msg.get("content") or (choices[0] or {}).get("text") or ""
    if isinstance(contenido, list):
        contenido = "".join(
            item.get("text", "") for item in contenido if isinstance(item, dict)
        )
    return html.unescape(str(contenido)).strip()


def consultar_ia_nube(mensaje, imagen_b64=None, mime_type="image/jpeg"):
    init_db()
    system_prompt = LLAMA_SYSTEM_PROMPT
    contexto = contexto_para_respuesta()
    if contexto:
        system_prompt += f"\nMemoria relevante del usuario:\n{contexto[:600]}"

    mensajes = [{"role": "system", "content": system_prompt}]

    for turno in obtener_historial_reciente(6):
        if turno["usuario"] and turno["mel"]:
            mensajes.append({"role": "user", "content": turno["usuario"][:400]})
            mensajes.append({"role": "assistant", "content": turno["mel"][:500]})

    if imagen_b64:
        pregunta = mensaje.strip() or "Describe y analiza detalladamente esta imagen."
        mensajes.append({
            "role": "user",
            "content": [
                {"type": "text", "text": pregunta},
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{imagen_b64}"}},
            ],
        })
    else:
        mensajes.append({"role": "user", "content": mensaje.strip()})

    if GROQ_API_KEY:
        modelos_groq = (
            [os.getenv("MEL_GROQ_VISION_MODEL", "meta-llama/llama-4-scout-17b-16e-instruct"), "llama-3.2-11b-vision-preview"]
            if imagen_b64
            else [GROQ_MODEL, "llama-3.3-70b-versatile"]
        )
        for mod in modelos_groq:
            try:
                payload = {
                    "model": mod,
                    "messages": mensajes,
                    "temperature": 0.3,
                    "max_tokens": 500,
                }
                if mod.startswith("openai/gpt-oss"):
                    payload["max_completion_tokens"] = 500
                    payload.pop("max_tokens", None)
                r = requests.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
                    json=payload,
                    timeout=(4, 12),
                )
                if r.ok:
                    txt = _extraer_texto_respuesta(r.json())
                    if txt:
                        return txt
            except Exception as exc:
                print(f"[MEL Nube] Groq ({mod}) omitido: {exc}")

    if OPENROUTER_API_KEY:
        modelos_or = (
            [os.getenv("MEL_OPENROUTER_VISION_MODEL", "google/gemma-3-27b-it:free"), "qwen/qwen2.5-vl-72b-instruct:free", "openrouter/free"]
            if imagen_b64
            else [OPENROUTER_MODEL, "google/gemma-3-27b-it:free"]
        )
        for mod in modelos_or:
            try:
                r = requests.post(
                    "https://openrouter.ai/api/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://asistent-mel.onrender.com",
                        "X-Title": "MEL Asistente",
                    },
                    json={
                        "model": mod,
                        "messages": mensajes,
                        "temperature": 0.3,
                        "max_tokens": 500,
                    },
                    timeout=(4, 12),
                )
                if r.ok:
                    txt = _extraer_texto_respuesta(r.json())
                    if txt:
                        return txt
            except Exception as exc:
                print(f"[MEL Nube] OpenRouter ({mod}) omitido: {exc}")

    return None


HTML_APP_MOVIL = r"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <meta name="theme-color" content="#020617" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <title>MEL</title>
  <style>
    * { box-sizing: border-box; margin: 0; padding: 0; font-family: 'Segoe UI', system-ui, -apple-system, sans-serif; }
    body {
      background: #020617;
      color: #f8fafc;
      height: 100dvh;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .top-bar {
      height: 52px;
      padding: 0 16px;
      background: #020617;
      border-bottom: 1px solid #0f172a;
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-shrink: 0;
    }
    .top-title {
      font-size: 16px;
      font-weight: 700;
      letter-spacing: 0.5px;
      color: #f8fafc;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .dot-online {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      background: #10b981;
    }
    .btn-sync-mini {
      background: transparent;
      border: 1px solid #1e293b;
      color: #94a3b8;
      font-size: 12px;
      padding: 5px 10px;
      border-radius: 999px;
      cursor: pointer;
    }
    .chat-container {
      flex: 1;
      overflow-y: auto;
      padding: 16px 14px;
      display: flex;
      flex-direction: column;
      gap: 14px;
    }
    .empty-state {
      margin: auto;
      text-align: center;
      color: #64748b;
      padding: 20px;
    }
    .empty-state h2 {
      color: #e2e8f0;
      font-size: 20px;
      margin-bottom: 6px;
    }
    .msg {
      max-width: 84%;
      padding: 11px 15px;
      border-radius: 18px;
      font-size: 15px;
      line-height: 1.48;
      word-wrap: break-word;
      white-space: pre-wrap;
    }
    .msg.user {
      align-self: flex-end;
      background: #1e293b;
      color: #f8fafc;
      border-bottom-right-radius: 4px;
    }
    .msg.mel {
      align-self: flex-start;
      background: transparent;
      color: #e2e8f0;
      padding-left: 4px;
    }
    .msg img {
      max-width: 100%;
      border-radius: 12px;
      margin-bottom: 8px;
      display: block;
    }
    .preview-bar {
      display: none;
      align-items: center;
      gap: 10px;
      background: #0f172a;
      padding: 8px 14px;
      border-top: 1px solid #1e293b;
    }
    .preview-bar img {
      height: 46px;
      width: 46px;
      object-fit: cover;
      border-radius: 8px;
      border: 1px solid #38bdf8;
    }
    .preview-bar button {
      margin-left: auto;
      background: #7f1d1d;
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 5px 10px;
      font-size: 12px;
    }
    .bottom-bar {
      padding: 10px 12px 14px;
      background: #020617;
      display: flex;
      align-items: center;
      gap: 8px;
      flex-shrink: 0;
    }
    .pill-input {
      flex: 1;
      background: #0f172a;
      border: 1px solid #1e293b;
      border-radius: 26px;
      display: flex;
      align-items: center;
      padding: 4px 6px 4px 10px;
      gap: 6px;
    }
    .btn-attach {
      background: transparent;
      color: #94a3b8;
      border: none;
      font-size: 20px;
      width: 34px;
      height: 34px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
    }
    .pill-input input {
      flex: 1;
      background: transparent;
      border: none;
      color: #f8fafc;
      font-size: 15px;
      outline: none;
      padding: 6px 2px;
    }
    .btn-send {
      background: #f8fafc;
      color: #020617;
      border: none;
      border-radius: 50%;
      width: 34px;
      height: 34px;
      font-size: 16px;
      font-weight: bold;
      display: none;
      align-items: center;
      justify-content: center;
      cursor: pointer;
    }
    .btn-voice-mode {
      width: 44px;
      height: 44px;
      border-radius: 50%;
      border: none;
      background: linear-gradient(135deg, #0284c7, #10b981);
      color: #ffffff;
      font-size: 19px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      box-shadow: 0 4px 14px rgba(14, 165, 233, 0.35);
      flex-shrink: 0;
    }
    .voice-overlay {
      position: fixed;
      inset: 0;
      width: 100vw;
      height: 100dvh;
      background: radial-gradient(circle at center, #0f172a 0%, #020617 90%);
      z-index: 9999;
      display: none;
      flex-direction: column;
      align-items: center;
      justify-content: space-between;
      padding: 28px 20px 36px;
    }
    .voice-overlay.activo {
      display: flex;
    }
    .voice-header {
      width: 100%;
      display: flex;
      justify-content: space-between;
      align-items: center;
      color: #94a3b8;
      font-size: 13px;
    }
    .orbe-fullscreen-wrap {
      flex: 1;
      width: 100%;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      position: relative;
    }
    canvas#orbeFull {
      width: 88vmin;
      height: 88vmin;
      max-width: 420px;
      max-height: 420px;
      touch-action: manipulation;
      cursor: pointer;
    }
    .subtitulo-voz {
      margin-top: 14px;
      text-align: center;
      max-width: 90%;
      min-height: 44px;
      font-size: 16px;
      color: #e2e8f0;
      line-height: 1.4;
    }
    .voice-controls {
      width: 100%;
      display: flex;
      justify-content: center;
      align-items: center;
      gap: 28px;
    }
    .btn-circle-ctrl {
      width: 62px;
      height: 62px;
      border-radius: 50%;
      border: none;
      font-size: 24px;
      display: flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
    }
    .btn-mic-toggle {
      background: #1e293b;
      color: #38bdf8;
      border: 1px solid #334155;
    }
    .btn-mic-toggle.escuchando {
      background: #0284c7;
      color: #ffffff;
      box-shadow: 0 0 22px rgba(56, 189, 248, 0.55);
    }
    .btn-close-voice {
      background: #dc2626;
      color: #ffffff;
      box-shadow: 0 4px 16px rgba(220, 38, 38, 0.4);
    }
  </style>
</head>
<body>

  <div class="top-bar">
    <div class="top-title"><span class="dot-online"></span> MEL</div>
    <button class="btn-sync-mini" onclick="cargarHistorial()">↻ Memoria PC</button>
  </div>

  <div class="chat-container" id="chat">
    <div class="empty-state" id="emptyState">
      <h2>¿En qué te ayudo hoy?</h2>
      <p>Escribí abajo o tocá el botón de voz para hablar con MEL.</p>
    </div>
  </div>

  <div class="preview-bar" id="previewBar">
    <img id="previewImg" src="" alt="Vista previa" />
    <span style="font-size:13px;color:#cbd5e1;">Imagen adjunta</span>
    <button onclick="limpiarImagen()">Quitar</button>
  </div>

  <div class="bottom-bar">
    <div class="pill-input">
      <input type="file" id="fileInput" accept="image/*" style="display:none" onchange="seleccionarImagen(event)" />
      <button class="btn-attach" onclick="document.getElementById('fileInput').click()" title="Subir imagen">📷</button>
      <input
        type="text"
        id="mensajeInput"
        placeholder="Mensaje a MEL..."
        oninput="actualizarBotonesBarra()"
        onkeydown="if(event.key==='Enter') enviarMensajeTexto()"
      />
      <button class="btn-send" id="btnSend" onclick="enviarMensajeTexto()">↑</button>
    </div>
    <button class="btn-voice-mode" id="btnAbrirVoz" onclick="abrirModoVoz()" title="Conversación de voz">🎙️</button>
  </div>

  <div class="voice-overlay" id="voiceOverlay">
    <div class="voice-header">
      <span>● MEL Voz en Vivo</span>
      <span id="estadoVozBadge">Escuchando...</span>
    </div>

    <div class="orbe-fullscreen-wrap">
      <canvas id="orbeFull" width="500" height="500"></canvas>
      <div class="subtitulo-voz" id="subtituloVoz">Hablame, te escucho...</div>
    </div>

    <div class="voice-controls">
      <button class="btn-circle-ctrl btn-mic-toggle escuchando" id="btnMicToggle" onclick="alternarMicrofono()" title="Pausar/Reanudar micrófono">🎤</button>
      <button class="btn-circle-ctrl btn-close-voice" onclick="cerrarModoVoz()" title="Volver al chat">✕</button>
    </div>
  </div>

  <script>
    const chat = document.getElementById('chat');
    const emptyState = document.getElementById('emptyState');
    const mensajeInput = document.getElementById('mensajeInput');
    const btnSend = document.getElementById('btnSend');

    const voiceOverlay = document.getElementById('voiceOverlay');
    const canvas = document.getElementById('orbeFull');
    const ctx = canvas.getContext('2d');
    const subtituloVoz = document.getElementById('subtituloVoz');
    const estadoVozBadge = document.getElementById('estadoVozBadge');
    const btnMicToggle = document.getElementById('btnMicToggle');

    let imagenBase64 = null;
    let imagenMime = 'image/jpeg';

    let modoVozAbierto = false;
    let estadoOrbe = 'escuchando';
    let fase = 0;
    let ampActual = 8;
    let radioBase = 155;
    let audioActual = null;
    let recognition = null;
    let micActivo = true;
    let procesandoTurno = false;

    function actualizarBotonesBarra() {
      const hayTexto = mensajeInput.value.trim().length > 0 || imagenBase64 !== null;
      btnSend.style.display = hayTexto ? 'flex' : 'none';
    }

    function dibujarGota(radio, amp, f, desfase, color) {
      ctx.beginPath();
      const pasos = 84;
      for (let i = 0; i <= pasos; i++) {
        const ang = (2 * Math.PI * i) / pasos;
        const o1 = Math.sin(3 * ang + f + desfase);
        const o2 = Math.cos(5 * ang - f * 1.4 + desfase);
        const o3 = Math.sin(2 * ang + f * 0.7 - desfase);
        const r = radio + amp * (0.5 * o1 + 0.3 * o2 + 0.2 * o3);
        const x = 250 + r * Math.cos(ang);
        const y = 250 + r * Math.sin(ang);
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();
      ctx.fillStyle = color;
      ctx.fill();
    }

    function animarOrbeFull() {
      if (modoVozAbierto) {
        let ampObj = 9, vel = 0.07, radObj = 152;
        let colores = ['#0c4a6e', '#0369a1', '#0ea5e9', '#7dd3fc'];

        if (estadoOrbe === 'escuchando') {
          ampObj = 14; vel = 0.13; radObj = 160;
          colores = ['#083344', '#0284c7', '#06b6d4', '#67e8f9'];
        } else if (estadoOrbe === 'procesando') {
          ampObj = 24; vel = 0.24; radObj = 165;
          colores = ['#3b0764', '#6d28d9', '#8b5cf6', '#c4b5fd'];
        } else if (estadoOrbe === 'hablando') {
          ampObj = 34; vel = 0.23; radObj = 175;
          colores = ['#064e3b', '#059669', '#10b981', '#6ee7b7'];
        }

        ampActual += (ampObj - ampActual) * 0.14;
        radioBase += (radObj - radioBase) * 0.12;
        fase += vel;

        ctx.clearRect(0, 0, 500, 500);
        dibujarGota(radioBase + 26, ampActual * 1.15, fase, 0.0, colores[0]);
        dibujarGota(radioBase + 12, ampActual * 0.95, -fase * 0.85, 1.4, colores[1]);
        dibujarGota(radioBase - 4, ampActual * 0.80, fase * 1.15, 2.8, colores[2]);
        dibujarGota(radioBase * 0.46, ampActual * 0.45, fase * 1.4, 0.7, colores[3]);
      }
      requestAnimationFrame(animarOrbeFull);
    }
    animarOrbeFull();

    function agregarBurbuja(remitente, texto, imgDataUrl = null) {
      if (emptyState) emptyState.style.display = 'none';
      const div = document.createElement('div');
      div.className = 'msg ' + (remitente === 'user' ? 'user' : 'mel');
      if (imgDataUrl) {
        const img = document.createElement('img');
        img.src = imgDataUrl;
        div.appendChild(img);
      }
      const span = document.createElement('span');
      span.textContent = texto;
      div.appendChild(span);
      chat.appendChild(div);
      chat.scrollTop = chat.scrollHeight;
    }

    function seleccionarImagen(ev) {
      const file = ev.target.files[0];
      if (!file) return;
      imagenMime = file.type || 'image/jpeg';
      const reader = new FileReader();
      reader.onload = () => {
        const res = reader.result;
        document.getElementById('previewImg').src = res;
        document.getElementById('previewBar').style.display = 'flex';
        imagenBase64 = res.split(',')[1];
        actualizarBotonesBarra();
      };
      reader.readAsDataURL(file);
    }

    function limpiarImagen() {
      imagenBase64 = null;
      document.getElementById('fileInput').value = '';
      document.getElementById('previewBar').style.display = 'none';
      actualizarBotonesBarra();
    }

    async function cargarHistorial() {
      try {
        const r = await fetch('/api/historial');
        const data = await r.json();
        const lista = data.historial || [];
        if (lista.length > 0) {
          chat.innerHTML = '';
          lista.forEach(item => {
            if (item.usuario) agregarBurbuja('user', item.usuario);
            if (item.mel) agregarBurbuja('mel', item.mel);
          });
        }
      } catch (e) {}
    }

    async function enviarMensajeTexto() {
      const texto = mensajeInput.value.trim();
      if (!texto && !imagenBase64) return;

      const imgPreview = imagenBase64 ? document.getElementById('previewImg').src : null;
      agregarBurbuja('user', texto || '[Imagen enviada]', imgPreview);

      const payload = {
        mensaje: texto,
        imagen_b64: imagenBase64,
        mime_type: imagenMime
      };

      mensajeInput.value = '';
      limpiarImagen();

      const burbujaCarga = document.createElement('div');
      burbujaCarga.className = 'msg mel';
      burbujaCarga.textContent = 'Pensando...';
      chat.appendChild(burbujaCarga);
      chat.scrollTop = chat.scrollHeight;

      const controlador = new AbortController();
      const timer = setTimeout(() => controlador.abort(), 16000);

      try {
        const res = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload),
          signal: controlador.signal
        });
        clearTimeout(timer);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        burbujaCarga.textContent = data.respuesta || 'No pude responder.';
      } catch (err) {
        clearTimeout(timer);
        burbujaCarga.textContent = err.name === 'AbortError'
          ? 'El servidor tardó demasiado en responder. Intentá de nuevo.'
          : 'Error de conexión con MEL.';
      }
    }

    function detenerAudioActual() {
      if (audioActual) {
        audioActual.pause();
        audioActual = null;
      }
    }

    function iniciarReconocimientoVoz() {
      const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
      if (!SpeechRec) {
        subtituloVoz.textContent = 'Tu navegador no soporta micrófono web; usá Chrome en Android o Safari en iOS.';
        estadoOrbe = 'espera';
        return;
      }
      if (procesandoTurno) return;
      if (recognition) {
        try { recognition.abort(); } catch (e) {}
      }
      recognition = new SpeechRec();
      recognition.lang = 'es-AR';
      recognition.interimResults = true;
      recognition.continuous = false;

      recognition.onstart = () => {
        if (!modoVozAbierto || estadoOrbe === 'hablando' || estadoOrbe === 'procesando' || procesandoTurno) return;
        estadoOrbe = 'escuchando';
        estadoVozBadge.textContent = 'Escuchando...';
        subtituloVoz.textContent = 'Hablame, te escucho...';
      };

      recognition.onresult = (event) => {
        if (procesandoTurno) return;
        let trans = '';
        for (let i = event.resultIndex; i < event.results.length; i++) {
          trans += event.results[i][0].transcript;
        }
        subtituloVoz.textContent = trans;
        if (event.results[event.results.length - 1].isFinal && trans.trim()) {
          procesarTurnoVoz(trans.trim());
        }
      };

      recognition.onerror = () => {
        if (modoVozAbierto && micActivo && estadoOrbe === 'escuchando' && !procesandoTurno) {
          setTimeout(() => { if (modoVozAbierto && micActivo && !procesandoTurno) iniciarReconocimientoVoz(); }, 600);
        }
      };

      recognition.onend = () => {
        if (modoVozAbierto && micActivo && estadoOrbe === 'escuchando' && !procesandoTurno) {
          setTimeout(() => { if (modoVozAbierto && micActivo && !procesandoTurno) iniciarReconocimientoVoz(); }, 350);
        }
      };

      try { recognition.start(); } catch (e) {}
    }

    async function procesarTurnoVoz(textoUsuario) {
      if (procesandoTurno) return;
      procesandoTurno = true;
      if (recognition) {
        try { recognition.abort(); } catch (e) {}
      }
      estadoOrbe = 'procesando';
      estadoVozBadge.textContent = 'Pensando...';
      agregarBurbuja('user', textoUsuario);

      const ctrlChat = new AbortController();
      const timerChat = setTimeout(() => ctrlChat.abort(), 14000);

      try {
        const res = await fetch('/api/chat', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ mensaje: textoUsuario }),
          signal: ctrlChat.signal
        });
        clearTimeout(timerChat);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const data = await res.json();
        const resp = data.respuesta || 'No pude responder.';
        agregarBurbuja('mel', resp);
        subtituloVoz.textContent = resp;

        let audioB64 = null;
        let audioMime = 'audio/mpeg';
        const ctrlTts = new AbortController();
        const timerTts = setTimeout(() => ctrlTts.abort(), 10000);
        try {
          const resTts = await fetch('/api/tts', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ texto: resp }),
            signal: ctrlTts.signal
          });
          clearTimeout(timerTts);
          if (resTts.ok) {
            const dataTts = await resTts.json();
            audioB64 = dataTts.audio_b64 || null;
            audioMime = dataTts.audio_mime || 'audio/mpeg';
          }
        } catch (eTts) {
          clearTimeout(timerTts);
        }

        procesandoTurno = false;
        reproducirRespuestaVozFull(audioB64, audioMime);
      } catch (e) {
        clearTimeout(timerChat);
        procesandoTurno = false;
        estadoOrbe = 'escuchando';
        estadoVozBadge.textContent = 'Escuchando...';
        subtituloVoz.textContent = e.name === 'AbortError'
          ? 'Tardó demasiado en responder. Probá de nuevo...'
          : 'Error de conexión. Volvé a hablar...';
        if (modoVozAbierto && micActivo) {
          setTimeout(() => iniciarReconocimientoVoz(), 700);
        }
      }
    }

    function reproducirRespuestaVozFull(audioB64, audioMime) {
      detenerAudioActual();

      const alTerminar = () => {
        if (!modoVozAbierto) return;
        estadoOrbe = micActivo ? 'escuchando' : 'espera';
        estadoVozBadge.textContent = micActivo ? 'Escuchando...' : 'Micrófono pausado';
        if (micActivo) {
          subtituloVoz.textContent = 'Hablame, te escucho...';
          iniciarReconocimientoVoz();
        }
      };

      if (audioB64) {
        estadoOrbe = 'hablando';
        estadoVozBadge.textContent = 'MEL hablando';
        audioActual = new Audio('data:' + audioMime + ';base64,' + audioB64);
        audioActual.onended = alTerminar;
        audioActual.onerror = alTerminar;
        audioActual.play().catch(alTerminar);
      } else {
        // Mantiene visible el texto de MEL 2.5 segundos antes de volver a escuchar, sin voz robótica
        estadoOrbe = 'hablando';
        estadoVozBadge.textContent = 'MEL respondió';
        setTimeout(alTerminar, 2500);
      }
    }

    canvas.addEventListener('click', () => {
      if (estadoOrbe === 'hablando' || estadoOrbe === 'procesando') {
        detenerAudioActual();
        procesandoTurno = false;
        estadoOrbe = 'escuchando';
        estadoVozBadge.textContent = 'Escuchando...';
        subtituloVoz.textContent = 'Te escucho...';
        if (micActivo) iniciarReconocimientoVoz();
      }
    });

    function alternarMicrofono() {
      micActivo = !micActivo;
      if (micActivo) {
        btnMicToggle.classList.add('escuchando');
        estadoVozBadge.textContent = 'Escuchando...';
        iniciarReconocimientoVoz();
      } else {
        btnMicToggle.classList.remove('escuchando');
        if (recognition) { try { recognition.abort(); } catch (e) {} }
        estadoOrbe = 'espera';
        estadoVozBadge.textContent = 'Micrófono pausado';
      }
    }

    function abrirModoVoz() {
      modoVozAbierto = true;
      micActivo = true;
      procesandoTurno = false;
      btnMicToggle.classList.add('escuchando');
      voiceOverlay.classList.add('activo');
      iniciarReconocimientoVoz();
    }

    function cerrarModoVoz() {
      modoVozAbierto = false;
      procesandoTurno = false;
      detenerAudioActual();
      if (recognition) { try { recognition.abort(); } catch (e) {} }
      voiceOverlay.classList.remove('activo');
    }

    cargarHistorial();
  </script>
</body>
</html>
"""


class ManejadorMelMovil(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _enviar_json(self, codigo, obj):
        cuerpo = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(codigo)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(cuerpo)))
            self.end_headers()
            self.wfile.write(cuerpo)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        if self.path in {"/", "/index.html"}:
            html_bytes = HTML_APP_MOVIL.encode("utf-8")
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_bytes)))
                self.end_headers()
                self.wfile.write(html_bytes)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return

        if self.path == "/api/historial":
            try:
                historial = obtener_historial_reciente(40)
                self._enviar_json(200, {"ok": True, "historial": historial})
            except Exception as exc:
                self._enviar_json(500, {"ok": False, "error": str(exc)})
            return

        if self.path == "/api/sync":
            token = self.headers.get("X-Mel-Token", "")
            if token != SYNC_TOKEN:
                self._enviar_json(403, {"ok": False, "error": "Token inválido"})
                return
            init_db()
            with sqlite3.connect(DB_PATH) as conn:
                convs = conn.execute(
                    "SELECT entrada, salida, created_at FROM conversacion ORDER BY id ASC"
                ).fetchall()
                mems = conn.execute(
                    "SELECT tipo, clave, valor, created_at FROM memoria ORDER BY id ASC"
                ).fetchall()
            self._enviar_json(200, {
                "ok": True,
                "conversacion": [{"entrada": c[0], "salida": c[1], "created_at": c[2]} for c in convs],
                "memoria": [{"tipo": m[0], "clave": m[1], "valor": m[2], "created_at": m[3]} for m in mems],
            })
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        if self.path == "/api/tts":
            longitud = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(longitud).decode("utf-8", errors="replace")
            try:
                datos = json.loads(raw)
            except Exception:
                self._enviar_json(400, {"ok": False, "error": "JSON inválido"})
                return

            texto = (datos.get("texto") or "").strip()
            audio_b64 = ""
            audio_mime = "audio/mpeg"
            if texto:
                audio_bytes, mime = sintetizar_audio_argentino(texto)
                if audio_bytes:
                    audio_b64 = base64.b64encode(audio_bytes).decode("ascii")
                    audio_mime = mime or "audio/mpeg"
            self._enviar_json(200, {"ok": True, "audio_b64": audio_b64, "audio_mime": audio_mime})
            return

        if self.path == "/api/chat":
            longitud = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(longitud).decode("utf-8", errors="replace")
            try:
                datos = json.loads(raw)
            except Exception:
                self._enviar_json(400, {"ok": False, "error": "JSON inválido"})
                return

            mensaje = (datos.get("mensaje") or "").strip()
            imagen_b64 = datos.get("imagen_b64")
            mime_type = datos.get("mime_type") or "image/jpeg"

            if "mi nombre es" in mensaje.lower():
                nombre = mensaje.lower().split("mi nombre es", 1)[-1].strip(" .,!?¿¡")
                if nombre:
                    guardar_memoria("usuario", "nombre", nombre.title())

            if imagen_b64:
                ext = "png" if "png" in mime_type else "jpg"
                nombre_img = f"img_{int(time.time())}.{ext}"
                ruta_img = os.path.join(CARPETA_UPLOADS, nombre_img)
                try:
                    with open(ruta_img, "wb") as f:
                        f.write(base64.b64decode(imagen_b64))
                except Exception:
                    pass

                respuesta = consultar_ia_nube(mensaje, imagen_b64=imagen_b64, mime_type=mime_type)
                if not respuesta:
                    respuesta = "Recibí la imagen, pero no pude analizarla en este momento."

                entrada_db = f"[Móvil - Imagen {nombre_img}] {mensaje or 'Análisis de imagen'}"
                guardar_conversacion(entrada_db, respuesta[:1200])
                self._enviar_json(200, {"ok": True, "respuesta": respuesta})
                return

            respuesta = consultar_ia_nube(mensaje)
            if not respuesta:
                respuesta = "No pude conectarme con Groq ni OpenRouter. Revisá las claves API en Render."

            guardar_conversacion(f"[Móvil] {mensaje}", respuesta[:1200])
            self._enviar_json(200, {"ok": True, "respuesta": respuesta})
            return

        if self.path == "/api/sync":
            token = self.headers.get("X-Mel-Token", "")
            if token != SYNC_TOKEN:
                self._enviar_json(403, {"ok": False, "error": "Token inválido"})
                return
            longitud = int(self.headers.get("Content-Length", "0"))
            datos = json.loads(self.rfile.read(longitud).decode("utf-8", errors="replace"))
            init_db()
            for item in datos.get("conversacion", []):
                guardar_conversacion(item.get("entrada", ""), item.get("salida", ""), item.get("created_at"))
            self._enviar_json(200, {"ok": True})
            return

        self.send_response(404)
        self.end_headers()


def sincronizar_con_nube(url_nube=None):
    url_objetivo = (url_nube or URL_NUBE_DEFAULT).rstrip("/")
    if not url_objetivo:
        return
    headers = {"X-Mel-Token": SYNC_TOKEN, "Content-Type": "application/json"}
    try:
        init_db()
        r = requests.get(f"{url_objetivo}/api/sync", headers=headers, timeout=(15, 75))
        if r.ok:
            data = r.json()
            for c in data.get("conversacion", []):
                guardar_conversacion(c["entrada"], c["salida"], c.get("created_at"))
            with sqlite3.connect(DB_PATH) as conn:
                for m in data.get("memoria", []):
                    existe = conn.execute(
                        "SELECT 1 FROM memoria WHERE tipo=? AND clave=? AND valor=? LIMIT 1",
                        (m["tipo"], m["clave"], m["valor"]),
                    ).fetchone()
                    if not existe:
                        conn.execute(
                            "INSERT INTO memoria (tipo, clave, valor) VALUES (?, ?, ?)",
                            (m["tipo"], m["clave"], m["valor"]),
                        )

        with sqlite3.connect(DB_PATH) as conn:
            locales = conn.execute(
                "SELECT entrada, salida, created_at FROM conversacion ORDER BY id DESC LIMIT 25"
            ).fetchall()
        payload = {
            "conversacion": [{"entrada": x[0], "salida": x[1], "created_at": x[2]} for x in reversed(locales)]
        }
        requests.post(f"{url_objetivo}/api/sync", headers=headers, json=payload, timeout=(15, 75))
        print(f"[MEL Sync] Memoria sincronizada con la nube ({url_objetivo}).")
    except Exception as exc:
        print(f"[MEL Sync] No se pudo sincronizar con la nube: {exc}")


def iniciar_servidor_movil(en_segundo_plano=True):
    init_db()
    servidor = ThreadingHTTPServer(("0.0.0.0", PUERTO_MOVIL), ManejadorMelMovil)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
    except Exception:
        ip = "127.0.0.1"
    finally:
        s.close()

    url_local = f"http://{ip}:{PUERTO_MOVIL}"
    print(f"[MEL Móvil] Servidor activo en {url_local}")

    if en_segundo_plano:
        threading.Thread(target=servidor.serve_forever, daemon=True).start()
        return servidor, url_local
    servidor.serve_forever()
    return servidor, url_local


if __name__ == "__main__":
    iniciar_servidor_movil(en_segundo_plano=False)
