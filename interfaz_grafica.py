"""
=============================================================
 PANEL EDUCATIVO SDR — Laboratorio Interactivo de Radio
=============================================================
Interfaz visual moderna paso a paso con:
  - Audio real de voz humana en español
  - Comparativa AM vs FM visual y auditiva de alto contraste
  - Transmisión en directo por red sobre sockets UDP (Fase 3)
  - Osciloscopio en tiempo real y monitor de datagramas
  - Cifrado acústico por esteganografía musical
  - Telemetría de red RFC 3550 (latencia, jitter, pérdidas)
  - Diseño moderno y estilizado (Dark Slate UI)
"""

import os
import sys

# Añadir vendor al path si existe (numpy, scipy, matplotlib)
_vendor = os.path.join(os.path.dirname(__file__), "vendor")
if os.path.isdir(_vendor) and _vendor not in sys.path:
    sys.path.insert(0, _vendor)

# Añadir carpeta modulos/ al path para protocolo_sdr y modulador_en_linea
_modulos = os.path.join(os.path.dirname(__file__), "modulos")
if _modulos not in sys.path:
    sys.path.insert(0, _modulos)

import numpy as np
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
import wave
import threading
import socket
import struct
import time
import queue
import random

# Activar nitidez HD (HiDPI) en Windows para evitar texto y gráficas borrosas
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def obtener_ip_local():
    """Detecta la dirección IP de la interfaz de red local (Wi-Fi o Ethernet)."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"

import matplotlib
matplotlib.use("TkAgg")
matplotlib.rcParams["font.family"] = "sans-serif"
matplotlib.rcParams["font.sans-serif"] = ["Segoe UI", "DejaVu Sans", "Arial"]
matplotlib.rcParams["axes.edgecolor"] = "#E2E8F0"
matplotlib.rcParams["axes.linewidth"] = 0.8
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
from matplotlib.figure import Figure

from scipy.signal import butter, filtfilt, hilbert

try:
    import sounddevice as sd
    AUDIO_OK = True
except Exception:
    AUDIO_OK = False

# Importar protocolo binario SDR de la Fase 3
from protocolo_sdr import (
    empaquetar, desempaquetar, trocear_señal, cargar_mascara_musical,
    aplicar_mascara, retirar_mascara, MetricasRed,
    SAMPLES_PER_BLOCK, BLOCK_MS, FS, FC_DEFAULT,
    MOD_AM, MOD_FM, MASK_OFF, MASK_ON,
    DEFAULT_IP, DEFAULT_PORT, HEADER_SIZE
)

# Importar moduladores en línea y funciones de la Fase 5
from modulador_en_linea import (
    modular_am_bloque, modular_fm_bloque,
    demodular_am_bloque, demodular_fm_bloque,
    serializar_bloque, deserializar_bloque,
    EstadoFM, calcular_snr,
    FC_AM_DEFAULT, FC_FM_DEFAULT, KA_DEFAULT, KF_DEFAULT
)

# ────────────────────────────────────────────────────────────
# PARÁMETROS GENERALES
# ────────────────────────────────────────────────────────────

FS = 48_000        # 48 kHz
FC = 8_000.0       # Portadora: 8 kHz
KA = 0.90          # Índice AM
KF = 3_500.0       # Desviación FM (3.5 kHz para auténtica ventaja FM)
CORTE_LP = 3_800.0 # Filtro paso-bajo voz general
CORTE_FM = 3_200.0 # Filtro desénfasis FM (elimina siseo triangular de alta frecuencia)

# Condiciones de canal y red configurables en Pestaña 6 (bits 2-3 de m_code SDR5)
F5_RUIDO_OPCIONES = {
    "Sin ruido": (0, None),
    "Leve (22 dB)": (1, 22.0),
    "Medio (15 dB)": (2, 15.0),
    "Fuerte (8 dB)": (3, 8.0),
}
F5_RUIDO_POR_CODE = {0: None, 1: 22.0, 2: 15.0, 3: 8.0}
F5_PERDIDAS_OPCIONES = ("0 % (Ideal)", "Solo #25", "5 % azar", "15 % azar", "Ráfaga (10)")
F5_RED_SIM_OPCIONES = ("Estable", "Jitter Wi-Fi", "Desorden (Seq)", "Jitter + Desorden")


def _inyectar_ruido_bloque_f5(sig: np.ndarray, snr_db: float) -> np.ndarray:
    """Inyecta ruido blanco gaussiano (AWGN) en float32 según la SNR objetivo."""
    pot_sig = max(0.05, float(np.mean(sig ** 2)))
    pot_ruido = pot_sig / (10.0 ** (snr_db / 10.0))
    ruido = np.random.normal(0.0, np.sqrt(pot_ruido), len(sig))
    return (sig + ruido).astype(np.float32)


def _demodular_f5_fm(señal_rx: np.ndarray, fc: float, kf: float, fs: int = FS) -> np.ndarray:
    """Demodula FM con filtro paso-banda IF dinámico centrado en fc y paso-bajo de voz."""
    s_if = señal_rx
    bw = float(kf) + 3800.0
    lo = max(500.0, float(fc) - bw)
    hi = min(fs / 2.0 - 500.0, float(fc) + bw)
    if len(señal_rx) > 30 and lo < hi - 500.0:
        b_bp, a_bp = butter(4, [lo / (fs / 2.0), hi / (fs / 2.0)], btype="band")
        s_if = filtfilt(b_bp, a_bp, señal_rx).astype(np.float32)
    demod = demodular_fm_bloque(s_if, fc=fc, kf=kf, fs=fs)
    if len(demod) > 30:
        b_lp, a_lp = butter(4, CORTE_FM / (fs / 2.0), btype="low")
        demod = filtfilt(b_lp, a_lp, demod).astype(np.float32)
    return demod


def _decodificar_bloque_sdr5(payload_bytes: bytes, mc: int, s_num: int,
                             mascara: np.ndarray, bloque_ref: int,
                             usar_prot: bool = True, idx_llegada: int = 0):
    """Deserializa un bloque SDR5, inyecta AWGN si aplica y retira máscara musical."""
    modo_pkt = "FM" if (mc & 1) else "AM"
    con_mask_pkt = bool(mc & 2)
    snr_pkt = F5_RUIDO_POR_CODE.get((mc >> 2) & 0x03)
    sin_prot_pkt = bool(mc & 16)
    prot_activa = bool(usar_prot and not sin_prot_pkt)
    m_rx_raw = deserializar_bloque(payload_bytes)
    if snr_pkt is not None:
        m_rx_raw = _inyectar_ruido_bloque_f5(m_rx_raw, snr_pkt)
    n_seq_mask = (s_num - 1) if prot_activa else idx_llegada
    if con_mask_pkt and mascara is not None:
        m_rx = retirar_mascara(m_rx_raw, mascara, n_seq=n_seq_mask, bloque=bloque_ref)
    else:
        m_rx = m_rx_raw
    return modo_pkt, con_mask_pkt, snr_pkt, prot_activa, m_rx_raw, m_rx


def _envolver_onda_completa(sig: np.ndarray, fs: int = FS, max_bins: int = 2500):
    """Genera (t_s, y) preservando picos min/max por bloque para dibujar todo el audio rápido y sin pérdida visual."""
    n = len(sig)
    if n == 0:
        return np.array([], dtype=np.float32), np.array([], dtype=np.float32)
    if n <= max_bins * 2:
        return (np.arange(n, dtype=np.float32) / fs), sig
    step = n // max_bins
    usable = max_bins * step
    bloques = sig[:usable].reshape(max_bins, step)
    ymin = bloques.min(axis=1)
    ymax = bloques.max(axis=1)
    t_bins = (np.arange(max_bins, dtype=np.float32) * step + step * 0.5) / fs
    t_env = np.repeat(t_bins, 2)
    y_env = np.empty(max_bins * 2, dtype=np.float32)
    y_env[0::2] = ymin
    y_env[1::2] = ymax
    if usable < n:
        tail = sig[usable:]
        t_tail = np.float32((usable + len(tail) * 0.5) / fs)
        t_env = np.concatenate([t_env, np.array([t_tail, t_tail], dtype=np.float32)])
        y_env = np.concatenate([y_env, np.array([float(tail.min()), float(tail.max())], dtype=np.float32)])
    return t_env, y_env

# Paleta Tema Claro Suave (Notion / Apple / Stripe)
BG_DARK = "#F8FAFC"       # Gris Perla suave (fondo general)
BG_CARD = "#FFFFFF"       # Blanco Puro (tarjetas y gráficas)
BG_INNER = "#F1F5F9"      # Gris muy tenue (cajas internas, consola, KPIs)
BG_CARD_HOVER = "#FFFFFF" # Pestaña activa
BORDER_CARD = "#E2E8F0"   # Borde gris fino
BG_TERMINAL = "#F1F5F9"   # Consola clara legible
TEXT_WHITE = "#0F172A"    # Gris Antracita (títulos y texto principal)
TEXT_SEC = "#475569"      # Gris Pizarra (subtítulos y descripciones)
TEXT_MUTED = "#475569"    # Gris Pizarra

# Acento principal único (Azul Índigo) y semánticos cerrados
ACCENT = "#4F46E5"        # Indigo 600
ACCENT_HOVER = "#4338CA"  # Indigo 700
ACCENT_SOFT = "#4F46E5"   # Indigo 600
COLOR_VOZ = "#4F46E5"     # Curva principal
COLOR_AM = "#4F46E5"      # Curva principal
COLOR_FM = "#4F46E5"      # Curva principal
COLOR_REC = "#059669"     # Verde Esmeralda (éxito / voz recuperada / grabar)
COLOR_ALERT = "#DC2626"   # Rojo Coral (detener / pérdidas / error)
COLOR_PURPLE = "#4F46E5"  # Indigo 600
COLOR_CYAN = "#64748B"    # Gris pizarra para serie secundaria en gráficas
COLOR_PINK = "#475569"    # Gris pizarra para botón neutro

# ────────────────────────────────────────────────────────────
# CARGA DE AUDIO Y PROCESAMIENTO
# ────────────────────────────────────────────────────────────

def cargar_audio_voz():
    ruta = "audio_original.wav"
    if os.path.exists(ruta):
        try:
            with wave.open(ruta, 'rb') as wf:
                n_frames = wf.getnframes()
                ancho = wf.getsampwidth()
                n_canales = wf.getnchannels()
                tasa = wf.getframerate()
                raw_data = wf.readframes(n_frames)

            tipos = {1: np.int8, 2: np.int16, 4: np.int32}
            señal = np.frombuffer(raw_data, dtype=tipos.get(ancho, np.int16)).astype(np.float32)

            if n_canales == 2:
                señal = señal.reshape(-1, 2).mean(axis=1)

            señal /= np.iinfo(tipos.get(ancho, np.int16)).max
            señal -= np.mean(señal)
            pico = np.max(np.abs(señal))
            if pico > 0:
                señal = señal / pico * 0.95

            if tasa != FS:
                from scipy.signal import resample_poly
                import math
                g = math.gcd(int(tasa), int(FS))
                señal = resample_poly(señal, int(FS // g), int(tasa // g))

            return señal.astype(np.float32)
        except Exception as e:
            print(f"[ERROR] No se pudo leer {ruta}: {e}")

    dur = 4.0
    t = np.linspace(0, dur, int(FS * dur), endpoint=False)
    voz_sint = (0.6 * np.sin(2 * np.pi * 220 * t) +
                0.4 * np.sin(2 * np.pi * 440 * t) +
                0.2 * np.sin(2 * np.pi * 880 * t))
    voz_sint -= np.mean(voz_sint)
    return (voz_sint / np.max(np.abs(voz_sint)) * 0.95).astype(np.float32)


def modular_am(señal):
    t = np.arange(len(señal)) / FS
    return ((1.0 + KA * señal) * np.cos(2 * np.pi * FC * t)).astype(np.float32)


def demodular_am(s_am):
    t = np.arange(len(s_am)) / FS
    mezclado = s_am * np.cos(2 * np.pi * FC * t)
    b, a = butter(5, CORTE_LP / (FS / 2), btype='low')
    demod = filtfilt(b, a, mezclado)
    demod -= np.mean(demod)
    umbral = np.percentile(np.abs(demod), 99.8)
    if umbral > 0:
        demod = np.clip(demod / umbral * 0.95, -0.95, 0.95)
    return demod.astype(np.float32)


def modular_fm(señal):
    t = np.arange(len(señal)) / FS
    integral = np.cumsum(señal) / FS
    fase = 2 * np.pi * FC * t + 2 * np.pi * KF * integral
    return np.cos(fase).astype(np.float32)


def demodular_fm(s_fm):
    # Filtro paso-banda IF (regla de Carson alrededor de fc = 8 kHz) para eliminar ruido fuera de banda
    b_bp, a_bp = butter(4, [2000.0 / (FS / 2), 15000.0 / (FS / 2)], btype='band')
    s_fm_filt = filtfilt(b_bp, a_bp, s_fm)

    analitica = hilbert(s_fm_filt)
    fase_inst = np.unwrap(np.angle(analitica))
    freq_inst = np.diff(fase_inst) * FS / (2 * np.pi)
    demod = (freq_inst - FC) / KF
    demod = np.append(demod, 0.0)

    b, a = butter(4, CORTE_FM / (FS / 2), btype='low')
    demod = filtfilt(b, a, demod)
    demod -= np.mean(demod)
    return np.clip(demod, -0.95, 0.95).astype(np.float32)


def simular_ruido_canal(señal, snr_db=18.0):
    pot_sig = np.mean(señal ** 2)
    pot_ruido = pot_sig / (10 ** (snr_db / 10))
    ruido = np.random.normal(0, np.sqrt(pot_ruido), len(señal))
    return (señal + ruido).astype(np.float32)


# ────────────────────────────────────────────────────────────
# APLICACIÓN GUI PRINCIPAL
# ────────────────────────────────────────────────────────────

class SDRModernApp(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("SDR Voice Radio — Laboratorio Visual de Telecomunicaciones")
        self.geometry("1280x760")
        self.minsize(1080, 620)
        self.configure(bg=BG_DARK)

        # Cargar señales base
        self.voz = cargar_audio_voz()
        self.am_mod = modular_am(self.voz)
        self.am_rec = demodular_am(self.am_mod)
        self.fm_mod = modular_fm(self.voz)
        self.fm_rec = demodular_fm(self.fm_mod)

        # Señales para comparativa de ruido
        self.ruido_snr = 18.0
        self.am_canal_ruido = simular_ruido_canal(self.am_mod, self.ruido_snr)
        self.am_rec_ruido = demodular_am(self.am_canal_ruido)
        self.fm_canal_ruido = simular_ruido_canal(self.fm_mod, self.ruido_snr)
        self.fm_rec_ruido = demodular_fm(self.fm_canal_ruido)

        # Cargar máscara musical (mínimo 12.0 s base para alinear Seq entre PCs)
        dur_s = len(self.voz) / FS
        ruta_mascara = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mascara_musical.wav")
        self.mascara = cargar_mascara_musical(duracion_s=max(12.0, dur_s + 2.0), fs=FS, ruta_wav=ruta_mascara)

        # Señales precalculadas para Pestaña 5 (Esteganografía y Espía)
        self.estego_fm = None
        self.estego_mus = None
        self.estego_suma = None
        self.estego_fm_rec = None
        self.estego_voz_rec = None

        # Variables de estado para Fase 5 (Integración AM/FM sobre UDP)
        self.ip_local = obtener_ip_local()
        self.f5_modo_red = tk.StringVar(value="LOCAL")
        self.f5_ip_dest = tk.StringVar(value="192.168.1.")
        self.f5_puerto = tk.IntVar(value=5018)
        self.f5_modo = tk.StringVar(value="FM")
        self.f5_fc = tk.DoubleVar(value=FC_FM_DEFAULT)
        self.f5_param = tk.DoubleVar(value=KF)
        self.f5_ruido_modo = tk.StringVar(value="Sin ruido")
        self.f5_perdidas_modo = tk.StringVar(value="0 % (Ideal)")
        self.f5_red_sim_modo = tk.StringVar(value="Estable")
        self.f5_usar_mascara = tk.BooleanVar(value=False)
        self.f5_usar_proteccion = tk.BooleanVar(value=True)
        self.f5_vista_onda = tk.StringVar(value="Audio completo")
        self.f5_ultimo_con_mascara = False
        self.f5_tam_bloque = tk.IntVar(value=512)
        self.f5_audio_modulado = None
        self.f5_audio_recuperado = None
        self.f5_ultimas_metricas = None
        self.f5_en_curso = False
        self.f5_detener_flag = False
        self.f5_hist_seqs = []
        self.f5_hist_latencia = []
        self.f5_hist_jitter = []

        # Cola thread-safe para eventos de la red
        self.cola_eventos = queue.Queue()

        self._active_scroll_canvas = None
        self.bind_all("<MouseWheel>", self._on_global_mousewheel)

        self._configurar_estilos()
        self._construir_ui()
        self.after(20, self._verificar_cola_eventos)

    def _on_global_mousewheel(self, event):
        sc = self._active_scroll_canvas
        if sc is not None and sc.winfo_exists() and sc.winfo_ismapped():
            bbox = sc.bbox("all")
            if bbox and bbox[3] > sc.winfo_height():
                sc.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _verificar_cola_eventos(self):
        while not self.cola_eventos.empty():
            try:
                evento, datos = self.cola_eventos.get_nowait()
                if evento == "F5_PAQUETE":
                    self._notificar_f5_paquete(*datos)
                elif evento == "F5_LOG":
                    self._log_f5(*datos)
                elif evento == "F5_TX_FIN":
                    self._finalizar_f5_tx(*datos)
                elif evento == "F5_FIN":
                    self._finalizar_f5(*datos)
                elif evento == "F5_CANCEL":
                    self._cancelar_f5()
                elif evento == "F5_ERROR":
                    self._error_f5(*datos)
                elif evento == "VOZ_GRABADA":
                    self._on_voz_actualizada(*datos)
                elif evento == "VOZ_ERROR":
                    self._on_voz_error(*datos)
                elif evento == "RX_LOG":
                    self._rx_log(*datos)
                elif evento == "RX_PKT":
                    self._rx_notificar_pkt(*datos)
                elif evento == "RX_FIN":
                    self._rx_finalizar(*datos)
                elif evento == "RX_CANCEL":
                    self._rx_cancelar()
                elif evento == "RX_ERROR":
                    self._rx_error(*datos)
            except queue.Empty:
                break
        self.after(20, self._verificar_cola_eventos)

    def _configurar_estilos(self):
        style = ttk.Style(self)
        style.theme_use("clam")

        style.configure("TNotebook", background=BG_DARK, borderwidth=0, tabmargins=[4, 6, 4, 0])
        style.configure("TNotebook.Tab", background=BG_DARK, foreground=TEXT_SEC,
                        padding=[16, 9], font=("Segoe UI", 9, "bold"), borderwidth=0)
        style.map("TNotebook.Tab",
                  background=[("selected", BG_CARD), ("active", "#EFF6FF")],
                  foreground=[("selected", ACCENT), ("active", TEXT_WHITE)])

        style.configure("TFrame", background=BG_DARK)
        style.configure("Card.TFrame", background=BG_CARD, relief="flat")

        style.configure("TEntry", fieldbackground=BG_CARD, foreground=TEXT_WHITE,
                        bordercolor=BORDER_CARD, lightcolor=ACCENT, padding=[6, 4])
        style.configure("TSpinbox", fieldbackground=BG_CARD, foreground=TEXT_WHITE,
                        bordercolor=BORDER_CARD, arrowsize=12)

        style.configure("Horizontal.TProgressbar", troughcolor=BG_INNER, background=ACCENT,
                        borderwidth=0, thickness=6)

        # Botones cerrados al esquema de color (Índigo acción, Esmeralda éxito/grabar, Coral detener, Neutro suave)
        for nombre, bg, fg, act in [
            ("Modern.TButton", ACCENT, "white", ACCENT_HOVER),
            ("AM.TButton", ACCENT, "white", ACCENT_HOVER),
            ("FM.TButton", ACCENT, "white", ACCENT_HOVER),
            ("Purple.TButton", ACCENT, "white", ACCENT_HOVER),
            ("Green.TButton", COLOR_REC, "white", "#047857"),
            ("Stop.TButton", COLOR_ALERT, "white", "#B91C1C"),
            ("Blue.TButton", BG_INNER, TEXT_WHITE, "#E2E8F0"),
            ("Pink.TButton", BG_INNER, TEXT_WHITE, "#E2E8F0"),
        ]:
            style.configure(nombre, font=("Segoe UI", 9, "bold"), padding=[14, 8],
                            background=bg, foreground=fg, borderwidth=0, focusthickness=0)
            style.map(nombre,
                      background=[("active", act), ("disabled", "#E2E8F0")],
                      foreground=[("disabled", "#94A3B8")])

    def _crear_tarjeta(self, parent, titulo: str, acento: str = ACCENT_SOFT, pady: int = 6,
                       estado: str = None, title_size: int = 9, inner_pad: tuple = (14, 12), hdr_pady: int = 8):
        """Crea una tarjeta con esquinas redondeadas (border-radius) estilo Tailwind/Linear sin bordes duros."""
        canvas = tk.Canvas(parent, bg=BG_DARK, highlightthickness=0, bd=0)
        canvas.pack(fill=tk.X, pady=pady)

        inner = tk.Frame(canvas, bg=BG_CARD, padx=inner_pad[0], pady=inner_pad[1])
        win_id = canvas.create_window((1, 1), window=inner, anchor="nw")

        def _dibujar_fondo(event=None):
            w = canvas.winfo_width()
            h = inner.winfo_reqheight() + 2
            if w < 10:
                return
            canvas.configure(height=h)
            canvas.itemconfig(win_id, width=w - 2)
            canvas.delete("bg_round")
            r = 12
            x1, y1, x2, y2 = 1, 1, w - 1, h - 1
            pts = [
                x1+r, y1, x2-r, y1, x2, y1, x2, y1+r,
                x2, y2-r, x2, y2, x2-r, y2, x1+r, y2,
                x1, y2, x1, y2-r, x1, y1+r, x1, y1
            ]
            canvas.create_polygon(pts, smooth=True, fill=BG_CARD, outline=BORDER_CARD, width=1, tags="bg_round")
            canvas.tag_lower("bg_round")

        canvas.bind("<Configure>", _dibujar_fondo)
        inner.bind("<Configure>", _dibujar_fondo)

        hdr = tk.Frame(inner, bg=BG_CARD)
        hdr.pack(fill=tk.X, pady=(0, hdr_pady))
        tk.Label(hdr, text=titulo, font=("Segoe UI", title_size, "bold"), fg=TEXT_WHITE, bg=BG_CARD).pack(side=tk.LEFT)
        if estado:
            tk.Label(hdr, text=estado, font=("Segoe UI", 8), fg=acento, bg=BG_CARD).pack(side=tk.RIGHT)
        return inner

    def _auto_wrap(self, lbl, pad: int = 36, min_w: int = 240):
        """Ajusta dinámicamente wraplength al ancho real del contenedor del label."""
        def _on_cfg(e):
            if not lbl.winfo_exists():
                return
            nuevo_w = max(min_w, e.width - pad)
            try:
                actual = int(lbl.cget("wraplength") or 0)
            except Exception:
                actual = 0
            if abs(actual - nuevo_w) > 4:
                lbl.configure(wraplength=nuevo_w)
        lbl.master.bind("<Configure>", _on_cfg, add="+")
        return lbl

    def _conectar_scroll_canvas(self, cont, sc_canvas, sb, inner, win_id):
        """Configura scroll vertical automático, barra visible si hay desbordamiento y foco de rueda."""
        def _actualizar_scroll():
            if not sc_canvas.winfo_exists():
                return
            bbox = sc_canvas.bbox("all")
            if not bbox:
                return
            sc_canvas.configure(scrollregion=bbox)
            h_cont = bbox[3] - bbox[1]
            h_vis = sc_canvas.winfo_height()
            if h_vis > 10 and h_cont > h_vis + 2:
                if not sb.winfo_ismapped():
                    sb.pack(side=tk.RIGHT, fill=tk.Y, before=sc_canvas)
            else:
                if sb.winfo_ismapped():
                    sb.pack_forget()
                sc_canvas.yview_moveto(0.0)

        def _on_c_cfg(e):
            sc_canvas.itemconfig(win_id, width=e.width)
            _actualizar_scroll()

        inner.bind("<Configure>", lambda e: _actualizar_scroll())
        sc_canvas.bind("<Configure>", _on_c_cfg)
        for w in (cont, sc_canvas, inner):
            w.bind("<Enter>", lambda e, c=sc_canvas: setattr(self, "_active_scroll_canvas", c), add="+")

    def _crear_panel_izq_scroll(self, paned, width=455, pad=(10, 6)):
        """Crea un panel izquierdo con barra vertical si desborda y scroll por rueda del ratón."""
        cont = tk.Frame(paned, bg=BG_DARK, width=width)
        paned.add(cont, minsize=width - 20)

        sb = ttk.Scrollbar(cont, orient=tk.VERTICAL)
        sc_canvas = tk.Canvas(cont, bg=BG_DARK, highlightthickness=0, bd=0, yscrollcommand=sb.set)
        sb.configure(command=sc_canvas.yview)
        sc_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        izq = tk.Frame(sc_canvas, bg=BG_DARK, padx=pad[0], pady=pad[1])
        win = sc_canvas.create_window((0, 0), window=izq, anchor="nw")
        self._conectar_scroll_canvas(cont, sc_canvas, sb, izq, win)
        return izq

    def _estilizar_eje(self, ax):
        """Aplica tema claro blanco puro (#FFFFFF) con rejilla muy tenue (#E2E8F0)."""
        ax.set_facecolor(BG_CARD)
        ax.tick_params(colors=TEXT_SEC, labelsize=8)
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        ax.spines["left"].set_color(BORDER_CARD)
        ax.spines["bottom"].set_color(BORDER_CARD)
        ax.grid(True, color=BORDER_CARD, linestyle="-", alpha=0.8)

    def _construir_ui(self):
        # Variables del Launcher inicial
        self.launcher_puerto = tk.IntVar(value=5018)
        self.launcher_tab_rx = tk.StringVar(value="TAB5")

        # Dos contenedores principales: Launcher, Laboratorio (Emisor/Local) y Receptor dedicado
        self.frame_launcher = tk.Frame(self, bg=BG_DARK)
        self.frame_lab = tk.Frame(self, bg=BG_DARK)
        self.frame_receptor = tk.Frame(self, bg=BG_DARK)

        self._construir_launcher()
        self._construir_laboratorio()
        self._construir_receptor()

        # Mostrar primero la pantalla de bienvenida
        self.frame_launcher.pack(fill=tk.BOTH, expand=True)

    def _construir_launcher(self):
        centro = tk.Frame(self.frame_launcher, bg=BG_DARK)
        centro.place(relx=0.5, rely=0.5, anchor="center")

        tk.Label(
            centro, text="SDR Voice Radio — Laboratorio de Redes",
            font=("Segoe UI", 20, "bold"), fg=TEXT_WHITE, bg=BG_DARK
        ).pack(pady=(0, 24))

        cols = tk.Frame(centro, bg=BG_DARK)
        cols.pack()
        cols.grid_columnconfigure(0, minsize=410)
        cols.grid_columnconfigure(1, minsize=410)

        # ── OPCIÓN A: Modo Emisor / Laboratorio Local ──
        col_a = tk.Frame(cols, bg=BG_DARK)
        col_a.grid(row=0, column=0, padx=14, sticky="nsew")

        card_a = self._crear_tarjeta(col_a, "Opción A · Modo Emisor / Laboratorio Local", pady=0)
        tk.Label(
            card_a,
            text="Prepara una señal de voz para modular o transmitir",
            font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=340, justify="left"
        ).pack(anchor="w", pady=(0, 12))

        ttk.Button(card_a, text="● Grabar voz nueva (4s)", style="Green.TButton",
                   command=self._launcher_grabar_voz).pack(fill=tk.X, pady=(0, 8))

        ttk.Button(card_a, text="Cargar archivo .wav", style="Blue.TButton",
                   command=self._launcher_cargar_wav).pack(fill=tk.X, pady=(0, 8))

        ttk.Button(card_a, text="Usar audio de ejemplo", style="Blue.TButton",
                   command=self._launcher_usar_ejemplo).pack(fill=tk.X, pady=(0, 12))

        pill_a = tk.Frame(card_a, bg=BG_INNER, padx=10, pady=8)
        pill_a.pack(fill=tk.X, pady=(0, 14))
        self.lbl_launcher_audio = tk.Label(
            pill_a, text="Selecciona una fuente de audio para continuar",
            font=("Segoe UI", 8, "bold"), fg=TEXT_SEC, bg=BG_INNER, wraplength=320, justify="left"
        )
        self.lbl_launcher_audio.pack(anchor="w")

        self.btn_entrar_lab = ttk.Button(
            card_a, text="Entrar al Laboratorio  ›", style="Modern.TButton",
            command=self._entrar_laboratorio, state=tk.DISABLED
        )
        self.btn_entrar_lab.pack(fill=tk.X)

        # ── OPCIÓN B: Modo Receptor en Red ──
        col_b = tk.Frame(cols, bg=BG_DARK)
        col_b.grid(row=0, column=1, padx=14, sticky="nsew")

        card_b = self._crear_tarjeta(col_b, "Opción B · Modo Receptor en Red", pady=0)

        ip_pill = tk.Frame(card_b, bg=BG_INNER, padx=12, pady=12)
        ip_pill.pack(fill=tk.X, pady=(4, 14))
        tk.Label(
            ip_pill, text=f"IP Local: {self.ip_local}",
            font=("Segoe UI", 14, "bold"), fg=COLOR_REC, bg=BG_INNER
        ).pack(anchor="center")

        self.btn_rx_bruto = tk.Button(
            card_b, text="Modo Transporte Bruto (UDP : 5005)",
            command=lambda: self._sel_modo_receptor_launcher("TAB4", 5005),
            font=("Segoe UI", 9, "bold"), pady=10, cursor="hand2", relief="flat", bd=0
        )
        self.btn_rx_bruto.pack(fill=tk.X, pady=(0, 8))

        self.btn_rx_radio = tk.Button(
            card_b, text="Modo Radio AM / FM (UDP : 5018)",
            command=lambda: self._sel_modo_receptor_launcher("TAB5", 5018),
            font=("Segoe UI", 9, "bold"), pady=10, cursor="hand2", relief="flat", bd=0
        )
        self.btn_rx_radio.pack(fill=tk.X, pady=(0, 16))

        self._sel_modo_receptor_launcher(self.launcher_tab_rx.get(), int(self.launcher_puerto.get()))

        ttk.Button(
            card_b, text="Iniciar como Receptor  ›", style="Modern.TButton",
            command=self._iniciar_como_receptor
        ).pack(fill=tk.X)

    def _sel_modo_receptor_launcher(self, tab_val: str, puerto: int):
        self.launcher_tab_rx.set(tab_val)
        self.launcher_puerto.set(puerto)
        for btn, activo in (
            (self.btn_rx_bruto, puerto == 5005),
            (self.btn_rx_radio, puerto == 5018),
        ):
            if activo:
                btn.config(
                    bg="#EEF2FF", fg=ACCENT,
                    activebackground="#E0E7FF", activeforeground=ACCENT,
                    highlightbackground=ACCENT, highlightthickness=2
                )
            else:
                btn.config(
                    bg=BG_INNER, fg=TEXT_WHITE,
                    activebackground=BORDER_CARD, activeforeground=TEXT_WHITE,
                    highlightbackground=BORDER_CARD, highlightthickness=1
                )

    def _launcher_grabar_voz(self):
        self.lbl_launcher_audio.config(text="● Grabando desde el micrófono (4s)...", fg=ACCENT)
        self._iniciar_grabacion_voz()

    def _launcher_cargar_wav(self):
        ruta = filedialog.askopenfilename(
            title="Seleccionar archivo de audio WAV",
            filetypes=[("Archivos WAV", "*.wav"), ("Todos los archivos", "*.*")]
        )
        if not ruta:
            return
        try:
            with wave.open(ruta, "rb") as wf:
                n_frames = wf.getnframes()
                ancho = wf.getsampwidth()
                n_canales = wf.getnchannels()
                tasa = wf.getframerate()
                raw_data = wf.readframes(n_frames)
            tipos = {1: np.int8, 2: np.int16, 4: np.int32}
            señal = np.frombuffer(raw_data, dtype=tipos.get(ancho, np.int16)).astype(np.float32)
            if n_canales == 2:
                señal = señal.reshape(-1, 2).mean(axis=1)
            señal /= np.iinfo(tipos.get(ancho, np.int16)).max
            if tasa != FS and len(señal) > 1:
                dur = len(señal) / tasa
                x_old = np.linspace(0, dur, len(señal))
                x_new = np.linspace(0, dur, int(dur * FS))
                señal = np.interp(x_new, x_old, señal).astype(np.float32)
            señal -= np.mean(señal)
            pico = np.max(np.abs(señal))
            if pico > 0:
                señal = señal / pico * 0.95
            nombre = os.path.basename(ruta)
            self._on_voz_actualizada(señal, nombre)
        except Exception as e:
            messagebox.showerror("Error al cargar WAV", f"No se pudo leer el archivo:\n{e}")

    def _launcher_usar_ejemplo(self):
        self._restaurar_voz_original()

    def _entrar_laboratorio(self):
        self.frame_launcher.pack_forget()
        self.frame_receptor.pack_forget()
        self.frame_lab.pack(fill=tk.BOTH, expand=True)

    def _ir_a_inicio(self):
        self.parar_audio()
        self._detener_receptor_dedicado()
        self.frame_lab.pack_forget()
        self.frame_receptor.pack_forget()
        self.frame_launcher.pack(fill=tk.BOTH, expand=True)

    def _iniciar_como_receptor(self):
        puerto = int(self.launcher_puerto.get())
        self.rx_puerto.set(puerto)
        self.frame_launcher.pack_forget()
        self.frame_lab.pack_forget()
        self.frame_receptor.pack(fill=tk.BOTH, expand=True)
        self.after(150, self._iniciar_receptor_dedicado)

    # ────────────────────────────────────────────────────────────
    # VISTA DEDICADA DE RECEPTOR EN RED (OPCIÓN B)
    # ────────────────────────────────────────────────────────────
    def _construir_receptor(self):
        self.rx_puerto = tk.IntVar(value=5005)
        self.rx_en_curso = False
        self.rx_detener_flag = False
        self.rx_audio_recuperado = None
        self.rx_audio_espia = None

        # Header limpio de Receptor
        header = tk.Frame(self.frame_receptor, bg=BG_CARD, height=64, padx=20)
        header.pack(fill=tk.X, side=tk.TOP)
        tk.Frame(self.frame_receptor, bg=BORDER_CARD, height=1).pack(fill=tk.X, side=tk.TOP)

        titulo_box = tk.Frame(header, bg=BG_CARD)
        titulo_box.pack(side=tk.LEFT, pady=10)
        tk.Label(titulo_box, text="Modo Receptor — Escucha en Red UDP",
                 font=("Segoe UI", 12, "bold"), fg=TEXT_WHITE, bg=BG_CARD).pack(anchor="w")
        tk.Label(titulo_box, text="Detecta automáticamente paquetes de Fase 4 (con máscara) o Fase 5 (AM/FM)",
                 font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD).pack(anchor="w", pady=(2, 0))

        f_hdr = tk.Frame(header, bg=BG_CARD)
        f_hdr.pack(side=tk.RIGHT, pady=12)
        ttk.Button(f_hdr, text="← Inicio / Cambiar modo", style="Blue.TButton",
                   command=self._ir_a_inicio).pack(side=tk.LEFT, padx=(0, 8))
        ttk.Button(f_hdr, text="■ Detener audio", style="Stop.TButton",
                   command=self.parar_audio).pack(side=tk.LEFT)

        paned = tk.PanedWindow(self.frame_receptor, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, padx=14, pady=10)

        izq = self._crear_panel_izq_scroll(paned, width=445)

        # Paso 1: Conexión de escucha
        c1 = self._crear_tarjeta(izq, "Paso 1 · Conexión de escucha", estado="Red UDP", pady=5)
        ip_box = tk.Frame(c1, bg=BG_INNER, padx=10, pady=8)
        ip_box.pack(fill=tk.X, pady=(0, 8))
        tk.Label(ip_box, text=f"Tu IP local: {self.ip_local}", font=("Segoe UI", 10, "bold"),
                 fg=COLOR_REC, bg=BG_INNER).pack(anchor="w")
        tk.Label(ip_box, text="Introduce esta IP en el equipo emisor.",
                 font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_INNER).pack(anchor="w")

        f_p = tk.Frame(c1, bg=BG_CARD)
        f_p.pack(fill=tk.X, pady=(0, 10))
        tk.Label(f_p, text="Puerto de escucha:", font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD).pack(side=tk.LEFT)
        ttk.Entry(f_p, textvariable=self.rx_puerto, width=8).pack(side=tk.LEFT, padx=(8, 12))
        self.lbl_rx_estado = tk.Label(f_p, text="○ En espera", font=("Segoe UI", 8, "bold"),
                                      fg=TEXT_SEC, bg=BG_CARD)
        self.lbl_rx_estado.pack(side=tk.RIGHT)

        f_btns = tk.Frame(c1, bg=BG_CARD)
        f_btns.pack(fill=tk.X)
        self.btn_rx_iniciar = ttk.Button(f_btns, text="▶ Ponerse a la escucha", style="Modern.TButton",
                                         command=self._iniciar_receptor_dedicado)
        self.btn_rx_iniciar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.btn_rx_detener = ttk.Button(f_btns, text="■ Detener", style="Stop.TButton",
                                         command=self._detener_receptor_dedicado, state=tk.DISABLED)
        self.btn_rx_detener.pack(side=tk.RIGHT)

        # Paso 2: Paquetes recibidos
        c2 = self._crear_tarjeta(izq, "Paso 2 · Paquetes recibidos", estado="En vivo", pady=5)
        self.rx_prog = ttk.Progressbar(c2, orient=tk.HORIZONTAL, mode="determinate")
        self.rx_prog.pack(fill=tk.X, pady=(0, 8))

        self.rx_terminal = tk.Text(c2, height=6, bg=BG_TERMINAL, fg=TEXT_WHITE,
                                   font=("Consolas", 8), bd=0, padx=8, pady=6, wrap=tk.NONE)
        self.rx_terminal.pack(fill=tk.X, pady=(0, 8))
        self.rx_terminal.insert(tk.END, "[Receptor] Listo para escuchar paquetes UDP...\n")
        self.rx_terminal.config(state=tk.DISABLED)

        f_grid = tk.Frame(c2, bg=BG_CARD)
        f_grid.pack(fill=tk.X)
        for titulo, attr in [
            ("PROTOCOLO", "lbl_rx_kpi_modo"),
            ("BLOQUES", "lbl_rx_kpi_pkts"),
            ("PÉRDIDAS", "lbl_rx_kpi_perd"),
            ("JITTER", "lbl_rx_kpi_jit"),
        ]:
            box = tk.Frame(f_grid, bg=BG_INNER, padx=6, pady=6)
            box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=2)
            tk.Label(box, text=titulo, font=("Segoe UI", 6, "bold"), fg=TEXT_SEC, bg=BG_INNER).pack()
            lbl = tk.Label(box, text="--", font=("Segoe UI", 8, "bold"), fg=TEXT_WHITE, bg=BG_INNER)
            lbl.pack()
            setattr(self, attr, lbl)

        # Paso 3: Reproducir audio recibido
        c3 = self._crear_tarjeta(izq, "Paso 3 · Escuchar audio recibido", estado="Resultado", pady=5)
        f_play = tk.Frame(c3, bg=BG_CARD)
        f_play.pack(fill=tk.X)
        self.btn_rx_play = ttk.Button(f_play, text="▶ Escuchar voz recuperada", style="Green.TButton",
                                      command=self._rx_reproducir_voz, state=tk.DISABLED)
        self.btn_rx_play.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        self.btn_rx_espia = ttk.Button(f_play, text="Espía (sin clave)", style="Blue.TButton",
                                       command=self._rx_reproducir_espia, state=tk.DISABLED)
        self.btn_rx_espia.pack(side=tk.RIGHT)

        # Panel Derecho: Gráficas de audio recibido
        der = tk.Frame(paned, bg=BG_DARK, padx=10, pady=10)
        paned.add(der, minsize=500)
        self.fig_rx = Figure(figsize=(7, 5), dpi=120, facecolor=BG_CARD)
        self.canvas_rx = FigureCanvasTkAgg(self.fig_rx, master=der)
        self.canvas_rx.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_rx.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._plot_rx_inicial()

    def _plot_rx_inicial(self):
        self.fig_rx.clf()
        ax = self.fig_rx.add_subplot(1, 1, 1)
        self._estilizar_eje(ax)
        ax.text(0.5, 0.5, "Esperando señal de voz desde otro ordenador...\n\nCuando lleguen los paquetes, aquí verás la onda y el espectro recuperado.",
                ha="center", va="center", fontsize=10, color=TEXT_SEC)
        ax.tick_params(left=False, bottom=False, labelleft=False, labelbottom=False)
        self.fig_rx.tight_layout(pad=2.0)
        self.canvas_rx.draw()

    def _iniciar_receptor_dedicado(self):
        if self.rx_en_curso:
            return
        self.rx_en_curso = True
        self.rx_detener_flag = False
        puerto = int(self.rx_puerto.get())

        self.btn_rx_iniciar.config(state=tk.DISABLED)
        self.btn_rx_detener.config(state=tk.NORMAL)
        self.btn_rx_play.config(state=tk.DISABLED)
        self.btn_rx_espia.config(state=tk.DISABLED)
        self.lbl_rx_estado.config(text=f"● Escuchando :{puerto}", fg=ACCENT)
        self.rx_prog["value"] = 0

        self.rx_terminal.config(state=tk.NORMAL)
        self.rx_terminal.delete("1.0", tk.END)
        self.rx_terminal.insert(tk.END, f"[Receptor] Escuchando en 0.0.0.0:{puerto} (IP: {self.ip_local})\n")
        self.rx_terminal.config(state=tk.DISABLED)
        self._plot_rx_inicial()

        threading.Thread(target=self._hilo_receptor_dedicado, args=(puerto,), daemon=True).start()

    def _detener_receptor_dedicado(self):
        if self.rx_en_curso:
            self.rx_detener_flag = True

    def _rx_log(self, msg):
        self.rx_terminal.config(state=tk.NORMAL)
        self.rx_terminal.insert(tk.END, msg + "\n")
        self.rx_terminal.see(tk.END)
        self.rx_terminal.config(state=tk.DISABLED)

    def _rx_notificar_pkt(self, n_rx, total_est, proto_txt, jitter_ms, log_txt):
        self.rx_prog["value"] = min(100.0, (n_rx / max(1, total_est)) * 100)
        self.lbl_rx_kpi_modo.config(text=proto_txt)
        self.lbl_rx_kpi_pkts.config(text=f"{n_rx}/{total_est}")
        self.lbl_rx_kpi_perd.config(text="0")
        self.lbl_rx_kpi_jit.config(text=f"{jitter_ms:.2f} ms")
        if log_txt:
            self._rx_log(log_txt)

    def _rx_finalizar(self, audio_rec, audio_espia, proto_txt, recibidos, esperados, jitter_ms):
        self.rx_en_curso = False
        self.rx_audio_recuperado = audio_rec
        self.rx_audio_espia = audio_espia
        self.btn_rx_iniciar.config(state=tk.NORMAL)
        self.btn_rx_detener.config(state=tk.DISABLED)
        self.btn_rx_play.config(state=tk.NORMAL)
        if audio_espia is not None:
            self.btn_rx_espia.config(state=tk.NORMAL)
        self.lbl_rx_estado.config(text="● Audio recibido", fg=COLOR_REC)
        perd = max(0, esperados - recibidos)
        self.lbl_rx_kpi_pkts.config(text=f"{recibidos}/{esperados}")
        self.lbl_rx_kpi_perd.config(text=f"{perd}", fg=COLOR_ALERT if perd > 0 else COLOR_REC)
        self._rx_log(f"[OK] Recepción completada ({recibidos}/{esperados} bloques, {proto_txt}).")

        # Dibujar forma de onda y espectro del audio recibido
        self.fig_rx.clf()
        ax1 = self.fig_rx.add_subplot(2, 1, 1)
        ax2 = self.fig_rx.add_subplot(2, 1, 2)
        self._estilizar_eje(ax1)
        self._estilizar_eje(ax2)

        n_win = min(len(audio_rec), int(0.040 * FS))
        peak_idx = int(np.argmax(np.abs(audio_rec)))
        i0 = max(0, min(peak_idx - n_win // 3, len(audio_rec) - n_win))
        i1 = i0 + n_win
        t_ms = (np.arange(i0, i1) / FS) * 1000
        ax1.plot(t_ms, audio_rec[i0:i1], color=COLOR_REC, lw=1.2)
        ax1.set_title(f"Voz recibida por red ({proto_txt})", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left", pad=8)
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_SEC, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_SEC, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)

        N = len(audio_rec)
        mags = 20 * np.log10(np.abs(np.fft.rfft(audio_rec)) / max(1, N) + 1e-12)
        freqs = np.fft.rfftfreq(N, 1 / FS) / 1000
        ax2.plot(freqs, mags, color=ACCENT, lw=1.0)
        ax2.set_title("Espectro de frecuencias recibido (0 - 8 kHz)", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left", pad=8)
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_SEC, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_SEC, fontsize=8)
        ax2.set_xlim(0, 8)

        self.fig_rx.tight_layout(pad=2.0)
        self.canvas_rx.draw()

    def _rx_cancelar(self):
        self.rx_en_curso = False
        self.btn_rx_iniciar.config(state=tk.NORMAL)
        self.btn_rx_detener.config(state=tk.DISABLED)
        self.lbl_rx_estado.config(text="○ Detenido", fg=TEXT_SEC)
        self._rx_log("[Receptor] Escucha detenida.")

    def _rx_error(self, err):
        self.rx_en_curso = False
        self.btn_rx_iniciar.config(state=tk.NORMAL)
        self.btn_rx_detener.config(state=tk.DISABLED)
        self.lbl_rx_estado.config(text="● Error", fg=COLOR_ALERT)
        self._rx_log(f"[Error] {err}")

    def _rx_reproducir_voz(self):
        if self.rx_audio_recuperado is not None:
            self.reproducir_audio(self.rx_audio_recuperado)

    def _preparar_audio_espia(self, sig):
        """Filtra la portadora aguda (>4,5 kHz) solo para la escucha por altavoces del espía."""
        if len(sig) > 30:
            b, a = butter(4, 4500.0 / (FS / 2.0), btype="low")
            return np.clip(filtfilt(b, a, sig), -1.0, 1.0).astype(np.float32)
        return sig

    def _rx_reproducir_espia(self):
        if self.rx_audio_espia is not None:
            self._rx_log("[Espía] Reproduciendo tráfico sin clave: solo se oye 'All I Want for Christmas Is You'.")
            self.reproducir_audio(self._preparar_audio_espia(self.rx_audio_espia))

    def _hilo_receptor_dedicado(self, puerto: int):
        HDR5_FMT = "!4sIIdBffH"
        HDR5_SIZE = struct.calcsize(HDR5_FMT)
        sock = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
            sock.bind(("0.0.0.0", puerto))
            sock.settimeout(0.25)

            proto = None
            bloques_rx = {}
            raw_espia = []
            ultimo_t = None
            total_est = 601
            modo_5 = "FM"
            con_mask_5 = False
            snr_canal_5 = None
            prot_5 = True
            bloque_f5 = 512
            fc_5 = FC_FM_DEFAULT
            param_5 = KF
            jitter = 0.0
            prev_rx = 0.0
            prev_tx = 0.0
            max_seq_visto = 0
            reordenados = 0
            raw_espia_dict = {}
            bloques_llegada = []

            while not self.rx_detener_flag:
                try:
                    data, addr = sock.recvfrom(4096)
                    t_rx = time.time()

                    if len(data) >= HDR5_SIZE and data[:4] == b"SDR5":
                        mag, s_num, t_tot, ts, mc, f_c, p_val, pay_len = struct.unpack(HDR5_FMT, data[:HDR5_SIZE])
                        if mc == 99:
                            break
                        proto = "F5"
                        fc_5, param_5, total_est = f_c, p_val, t_tot
                        if s_num < max_seq_visto:
                            reordenados += 1
                        max_seq_visto = max(max_seq_visto, s_num)
                        if s_num < t_tot:
                            bloque_f5 = max(1, pay_len // 2)
                        modo_5, con_mask_5, snr_pkt, prot_5, muestras_raw, muestras = _decodificar_bloque_sdr5(
                            data[HDR5_SIZE:HDR5_SIZE + pay_len], mc, s_num, self.mascara, bloque_f5,
                            usar_prot=True, idx_llegada=len(bloques_llegada)
                        )
                        if snr_pkt is not None:
                            snr_canal_5 = snr_pkt
                        if ultimo_t is None:
                            etq_log = f"{modo_5}+Mask" if con_mask_5 else modo_5
                            if not prot_5:
                                etq_log += " (Sin Seq/PLC)"
                            self.cola_eventos.put(("RX_LOG", (f"[RX] Flujo Fase 5 ({etq_log}) desde {addr[0]}:{addr[1]}",)))
                        ultimo_t = t_rx
                        if prev_rx > 0 and ts > 0:
                            jitter += (abs((t_rx - prev_rx) - (ts - prev_tx)) - jitter) / 16.0
                        prev_rx, prev_tx = t_rx, ts
                        if con_mask_5:
                            raw_espia_dict[s_num] = muestras_raw
                        bloques_llegada.append(muestras)
                        bloques_rx[s_num] = muestras
                        n_rx = len(bloques_rx)
                        etq_pkt = f"F5 {modo_5}+Mask" if con_mask_5 else f"F5 {modo_5}"
                        log_txt = f"[RX-{etq_pkt}] Bloque #{s_num:03d}/{total_est} ({len(data)}B)" if (n_rx == 1 or n_rx % 25 == 0) else None
                        self.cola_eventos.put(("RX_PKT", (n_rx, total_est, etq_pkt, jitter * 1000.0, log_txt)))
                    else:
                        pkt = desempaquetar(data)
                        if pkt["seq"] == 0xFFFFFFFF:
                            break
                        proto = "F4"
                        if ultimo_t is None:
                            self.cola_eventos.put(("RX_LOG", (f"[RX] Flujo Fase 4 (UDP) desde {addr[0]}:{addr[1]}",)))
                        ultimo_t = t_rx
                        ts = pkt["timestamp"]
                        if prev_rx > 0 and ts > 0:
                            jitter += (abs((t_rx - prev_rx) - (ts - prev_tx)) - jitter) / 16.0
                        prev_rx, prev_tx = t_rx, ts
                        if pkt["mask"] == MASK_ON:
                            raw_espia.append(pkt["muestras"])
                            muestras = retirar_mascara(pkt["muestras"], self.mascara, n_seq=pkt["seq"], bloque=SAMPLES_PER_BLOCK)
                        else:
                            muestras = pkt["muestras"]
                        bloques_rx[pkt["seq"]] = muestras
                        n_rx = len(bloques_rx)
                        log_txt = f"[RX-UDP] Paquete #{pkt['seq']:03d} ({len(data)}B)" if (n_rx == 1 or n_rx % 25 == 0) else None
                        self.cola_eventos.put(("RX_PKT", (n_rx, max(641, n_rx), "F4 UDP", jitter * 1000.0, log_txt)))
                except socket.timeout:
                    if ultimo_t is not None and (time.time() - ultimo_t) > 1.8:
                        break
                    continue
                except ValueError:
                    continue

            if self.rx_detener_flag or not bloques_rx:
                self.cola_eventos.put(("RX_CANCEL", ()))
                return

            seq_min, seq_max = min(bloques_rx.keys()), max(bloques_rx.keys())
            esperados = max(total_est, seq_max - seq_min + 1) if proto == "F5" else (seq_max - seq_min + 1)
            if proto == "F5" and not prot_5:
                señal_rx = np.concatenate(bloques_llegada)
            else:
                partes = []
                for s in range(seq_min, seq_max + 1):
                    if s in bloques_rx:
                        partes.append(bloques_rx[s])
                    else:
                        partes.append(partes[-1] * 0.5 if partes else np.zeros(bloque_f5 if proto == "F5" else 512, dtype=np.float32))
                señal_rx = np.concatenate(partes)

            if proto == "F5":
                if modo_5 == "AM":
                    audio_rec, _ = demodular_am_bloque(señal_rx, fc=fc_5, ka=param_5, fs=FS, sample_offset=0)
                else:
                    audio_rec = _demodular_f5_fm(señal_rx, fc=fc_5, kf=param_5, fs=FS)
                espia_sig = np.concatenate([raw_espia_dict[s] for s in sorted(raw_espia_dict.keys())]) if raw_espia_dict else None
                extras = []
                if espia_sig is not None:
                    extras.append("Máscara")
                if snr_canal_5 is not None:
                    extras.append(f"Ruido {snr_canal_5:.0f} dB")
                if not prot_5:
                    extras.append("Sin Seq/PLC")
                proto_lbl = f"Fase 5 ({modo_5} + {' + '.join(extras)})" if extras else f"Fase 5 ({modo_5})"
                if reordenados > 0:
                    pref_r = "Sin corregir (SIN Seq/PLC)" if not prot_5 else "Reordenados por Seq"
                    self.cola_eventos.put(("RX_LOG", (f"[RX] {pref_r}: {reordenados} bloques fuera de orden.",)))
            else:
                audio_rec = demodular_fm(señal_rx)
                espia_sig = np.concatenate(raw_espia) if raw_espia else None
                proto_lbl = "Fase 4 (UDP + Máscara)" if espia_sig is not None else "Fase 4 (UDP)"

            self.cola_eventos.put(("RX_FIN", (audio_rec, espia_sig, proto_lbl, len(bloques_rx), esperados, jitter * 1000.0)))
        except Exception as e:
            self.cola_eventos.put(("RX_ERROR", (f"{type(e).__name__}: {e}",)))
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

    def _construir_laboratorio(self):
        # Header superior limpio
        header = tk.Frame(self.frame_lab, bg=BG_CARD, height=64, padx=20)
        header.pack(fill=tk.X, side=tk.TOP)
        tk.Frame(self.frame_lab, bg=BORDER_CARD, height=1).pack(fill=tk.X, side=tk.TOP)

        titulo_box = tk.Frame(header, bg=BG_CARD)
        titulo_box.pack(side=tk.LEFT, pady=10)

        tk.Label(titulo_box, text="SDR Voice Radio — Laboratorio de Redes",
                 font=("Segoe UI", 12, "bold"), fg=TEXT_WHITE, bg=BG_CARD).pack(anchor="w")
        dur_s = len(self.voz) / FS
        self.lbl_header_sub = tk.Label(
            titulo_box,
            text=f"Audio activo: audio_original.wav ({dur_s:.1f} s a 48 kHz)  •  Portadora fc = 8 kHz  •  UDP",
            font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD
        )
        self.lbl_header_sub.pack(anchor="w", pady=(2, 0))

        f_hdr_btns = tk.Frame(header, bg=BG_CARD)
        f_hdr_btns.pack(side=tk.RIGHT, pady=12)

        ttk.Button(f_hdr_btns, text="← Inicio / Cambiar modo", style="Blue.TButton",
                   command=self._ir_a_inicio).pack(side=tk.LEFT, padx=(0, 8))

        self.btn_grabar_voz = ttk.Button(f_hdr_btns, text="● Grabar voz (4s)", style="Green.TButton",
                                         command=self._iniciar_grabacion_voz)
        self.btn_grabar_voz.pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(f_hdr_btns, text="↺ Audio original", style="Blue.TButton",
                   command=self._restaurar_voz_original).pack(side=tk.LEFT, padx=(0, 8))

        ttk.Button(f_hdr_btns, text="■ Detener audio", style="Stop.TButton",
                   command=self.parar_audio).pack(side=tk.LEFT)

        # Notebook con las 5 pestañas claras
        self.notebook = ttk.Notebook(self.frame_lab)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=14, pady=10)

        self.tab_am = ttk.Frame(self.notebook)
        self.tab_fm = ttk.Frame(self.notebook)
        self.tab_ruido = ttk.Frame(self.notebook)
        self.tab_red = ttk.Frame(self.notebook)
        self.tab_fase5 = ttk.Frame(self.notebook)
        self.tab_proto = ttk.Frame(self.notebook)

        self.notebook.add(self.tab_am, text="  1. Modulación AM  ")
        self.notebook.add(self.tab_fm, text="  2. Modulación FM  ")
        self.notebook.add(self.tab_ruido, text="  3. AM vs FM (Ruido)  ")
        self.notebook.add(self.tab_proto, text="  4. Protocolo y Capas  ")
        self.notebook.add(self.tab_red, text="  5. Esteganografía y Espía  ")
        self.notebook.add(self.tab_fase5, text="  6. Radio AM/FM en Red  ")

        self._crear_tab_am()
        self._crear_tab_fm()
        self._crear_tab_ruido()
        self._crear_tab_protocolo()
        self._crear_tab_red()
        self._crear_tab_fase5()

    # ────────────────────────────────────────────────────────────
    # PESTAÑA 1: AM PASO A PASO
    # ────────────────────────────────────────────────────────────
    def _crear_tab_am(self):
        paned = tk.PanedWindow(self.tab_am, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, pady=5)

        izq = self._crear_panel_izq_scroll(paned, width=445)

        tk.Label(izq, text="Cadena de Audio AM", font=("Segoe UI", 12, "bold"),
                 fg=TEXT_WHITE, bg=BG_DARK).pack(anchor="w", pady=(0, 10))

        # Paso 1
        card1 = self._crear_tarjeta(izq, "Paso 1 · Voz original", acento=COLOR_VOZ, pady=4)
        tk.Label(card1, text="Voz en frecuencias bajas (0 a 4 kHz). Escucha cómo suena la persona hablando.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card1, text="▶ 1. Escuchar Voz Original", style="Modern.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_am, self.fig_am, self.voz,
                       "Paso 1: Voz Original (Bajas Frecuencias 0-4 kHz)",
                       COLOR_VOZ, self.lbl_badge_am, self.lbl_desc_am,
                       "Estado: Voz Humana Natural", COLOR_VOZ,
                       "Escuchas a la persona hablando en su frecuencia normal. En la gráfica inferior ves que toda la energía está concentrada por debajo de los 4 kHz.",
                       self.voz
                   )).pack(fill=tk.X)

        # Paso 2
        card2 = self._crear_tarjeta(izq, "Paso 2 · Modulación AM", acento=COLOR_AM, pady=4)
        tk.Label(card2, text="Modulación de amplitud sobre portadora digital de 8.000 Hz. La envolvente de la portadora reproduce la forma de onda de la voz.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card2, text="▶ 2. Escuchar Señal AM Modulada", style="AM.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_am, self.fig_am, self.am_mod,
                       "Paso 2: Señal AM Modulada (Viajando a 8.000 Hz)",
                       COLOR_AM, self.lbl_badge_am, self.lbl_desc_am,
                       "Nota: Pitido Portadora a 8.000 Hz", COLOR_AM,
                       "¡Escuchas un pitido agudo! No suena a voz humana porque la información está escondida en la envolvente (amplitud) a 8 kHz. Así viaja la radio.",
                       self.am_mod
                   )).pack(fill=tk.X)

        # Paso 3
        card3 = self._crear_tarjeta(izq, "Paso 3 · Voz recuperada", acento=COLOR_REC, pady=4)
        tk.Label(card3, text="El receptor multiplica por 8 kHz y filtra el residuo agudo para rescatar la voz.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card3, text="▶ 3. Escuchar Voz Recuperada", style="Green.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_am, self.fig_am, self.am_rec,
                       "Paso 3: Voz Recuperada por el Receptor AM",
                       COLOR_REC, self.lbl_badge_am, self.lbl_desc_am,
                       "Completado: Voz Rescatada y Limpia", COLOR_REC,
                       "El receptor eliminó la portadora de 8 kHz y el filtro paso-bajo dejó pasar únicamente la voz. ¡Vuelves a entender a la persona con total claridad!",
                       self.am_rec
                   )).pack(fill=tk.X)

        # Caja info
        info_box = tk.Frame(izq, bg=BG_DARK, padx=10, pady=10)
        info_box.pack(fill=tk.X, pady=(15, 0))
        self.lbl_badge_am = tk.Label(info_box, text="Paso 1 · Selecciona una acción", font=("Segoe UI", 9, "bold"),
                                     fg=COLOR_VOZ, bg=BG_DARK)
        self.lbl_badge_am.pack(anchor="w")
        self.lbl_desc_am = tk.Label(info_box, text="Haz clic en los tres botones para ver y escuchar cómo la voz se transforma para viajar por el aire y se reconstruye en el receptor.",
                                    font=("Segoe UI", 8), fg=TEXT_MUTED, bg=BG_DARK, wraplength=310, justify="left")
        self.lbl_desc_am.pack(anchor="w", pady=(4, 0))

        # Panel derecho: Canvas
        der = tk.Frame(paned, bg=BG_DARK, padx=10, pady=10)
        paned.add(der, minsize=500)

        self.fig_am = Figure(figsize=(7, 5), dpi=120, facecolor=BG_CARD)
        self.canvas_am = FigureCanvasTkAgg(self.fig_am, master=der)
        self.canvas_am.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_am.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._configurar_toolbar(self.canvas_am, der)

        self.mostrar_grafica(self.canvas_am, self.fig_am, self.voz, "Paso 1: Voz Original (Bajas Frecuencias)", COLOR_VOZ)

    # ────────────────────────────────────────────────────────────
    # PESTAÑA 2: FM PASO A PASO
    # ────────────────────────────────────────────────────────────
    def _crear_tab_fm(self):
        paned = tk.PanedWindow(self.tab_fm, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, pady=5)

        izq = self._crear_panel_izq_scroll(paned, width=445)

        tk.Label(izq, text="Cadena de Audio FM", font=("Segoe UI", 12, "bold"),
                 fg=TEXT_WHITE, bg=BG_DARK).pack(anchor="w", pady=(0, 10))

        # Paso 1
        card1 = self._crear_tarjeta(izq, "Paso 1 · Voz original", acento=COLOR_VOZ, pady=4)
        tk.Label(card1, text="Voz en banda base (0 a 4 kHz). Esta es la señal moduladora que viaja en la frecuencia.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card1, text="▶ 1. Escuchar Voz Original", style="Modern.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_fm, self.fig_fm, self.voz,
                       "Paso 1: Voz Original (Banda Base 0-4 kHz)",
                       COLOR_VOZ, self.lbl_badge_fm, self.lbl_desc_fm,
                       "Estado: Voz Humana Natural", COLOR_VOZ,
                       "La voz humana original. Observa en la gráfica inferior que el ancho de banda ocupa estrictamente hasta los 4 kHz.",
                       self.voz
                   )).pack(fill=tk.X)

        # Paso 2
        card2 = self._crear_tarjeta(izq, "Paso 2 · Modulación FM", acento=COLOR_FM, pady=4)
        tk.Label(card2, text="La amplitud es constante (inmune al ruido). La voz hace que la onda se comprima y se expanda.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card2, text="▶ 2. Escuchar Señal FM Modulada", style="FM.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_fm, self.fig_fm, self.fm_mod,
                       "Paso 2: Señal FM Modulada (8.000 Hz ± 3.500 Hz)",
                       COLOR_FM, self.lbl_badge_fm, self.lbl_desc_fm,
                       "Nota: Sonido Sintético Modulado", COLOR_FM,
                       "Escuchas cómo el tono oscila rápidamente. En FM la información va en la velocidad de vibración, no en el volumen. ¡Por eso es inmune a las interferencias!",
                       self.fm_mod
                   )).pack(fill=tk.X)

        # Paso 3
        card3 = self._crear_tarjeta(izq, "Paso 3 · Voz recuperada", acento=COLOR_REC, pady=4)
        tk.Label(card3, text="El receptor mide los giros de fase instántaneos (Hilbert) y rescata la voz original limpia.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=320, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card3, text="▶ 3. Escuchar Voz Recuperada FM", style="Green.TButton",
                   command=lambda: self.mostrar_y_reproducir(
                       self.canvas_fm, self.fig_fm, self.fm_rec,
                       "Paso 3: Voz Recuperada por el Receptor FM",
                       COLOR_REC, self.lbl_badge_fm, self.lbl_desc_fm,
                       "Completado: Voz FM Rescatada a la Perfección", COLOR_REC,
                       "¡El receptor FM extrajo la variación de frecuencia y aplicó el desénfasis! La voz suena con un timbre cálido, limpio y sin siseos molestos.",
                       self.fm_rec
                   )).pack(fill=tk.X)

        info_box = tk.Frame(izq, bg=BG_DARK, padx=10, pady=10)
        info_box.pack(fill=tk.X, pady=(15, 0))
        self.lbl_badge_fm = tk.Label(info_box, text="Paso 1 · Selecciona una acción", font=("Segoe UI", 9, "bold"),
                                     fg=COLOR_VOZ, bg=BG_DARK)
        self.lbl_badge_fm.pack(anchor="w")
        self.lbl_desc_fm = tk.Label(info_box, text="FM mantiene la amplitud fija en 1.0 y varía la frecuencia. Esto permite eliminar cualquier ruido electromagnético cortando los picos.",
                                    font=("Segoe UI", 8), fg=TEXT_MUTED, bg=BG_DARK, wraplength=310, justify="left")
        self.lbl_desc_fm.pack(anchor="w", pady=(4, 0))

        der = tk.Frame(paned, bg=BG_DARK, padx=10, pady=10)
        paned.add(der, minsize=500)

        self.fig_fm = Figure(figsize=(7, 5), dpi=120, facecolor=BG_CARD)
        self.canvas_fm = FigureCanvasTkAgg(self.fig_fm, master=der)
        self.canvas_fm.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_fm.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._configurar_toolbar(self.canvas_fm, der)

        self.mostrar_grafica(self.canvas_fm, self.fig_fm, self.voz, "Paso 1: Voz Original (Banda Base)", COLOR_VOZ)

    # ────────────────────────────────────────────────────────────
    # PESTAÑA 3: COMPARATIVA CON RUIDO
    # ────────────────────────────────────────────────────────────
    def _crear_tab_ruido(self):
        paned = tk.PanedWindow(self.tab_ruido, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, pady=5)

        izq = self._crear_panel_izq_scroll(paned, width=445)

        tk.Label(izq, text="Prueba de Canal Ruidoso", font=("Segoe UI", 12, "bold"),
                 fg=TEXT_WHITE, bg=BG_DARK).pack(anchor="w")
        tk.Label(izq, text="Inyectamos el mismo ruido electromagnético de radio a ambas señales. ¡Compara cómo suena cada una!",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=350, justify="left").pack(anchor="w", pady=(4, 12))

        # Tarjeta AM
        card_am = self._crear_tarjeta(izq, "Paso 1 · Recepción AM con ruido", acento=COLOR_AM, pady=4)
        tk.Label(card_am, text="AM guarda la voz en la amplitud. Como el ruido modifica la amplitud, se oye un siseo constante.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=340, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card_am, text="▶ Escuchar AM con ruido", style="AM.TButton",
                   command=self._accion_am_ruido).pack(fill=tk.X)

        # Tarjeta FM
        card_fm = self._crear_tarjeta(izq, "Paso 2 · Recepción FM con ruido", acento=COLOR_FM, pady=4)
        tk.Label(card_fm, text="FM guarda la voz en la frecuencia. El limitador del receptor corta el ruido de amplitud y la voz suena limpia.",
                 font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=340, justify="left").pack(anchor="w", pady=(0, 6))
        ttk.Button(card_fm, text="▶ Escuchar FM con ruido", style="FM.TButton",
                   command=self._accion_fm_ruido).pack(fill=tk.X)

        # Resumen explicativo
        resumen_box = tk.Frame(izq, bg=BG_DARK, padx=12, pady=12)
        resumen_box.pack(fill=tk.X, pady=(15, 0))
        self.lbl_titulo_resumen = tk.Label(resumen_box, text="Por qué elegir FM",
                                           font=("Segoe UI", 9, "bold"), fg="#4F46E5", bg=BG_DARK)
        self.lbl_titulo_resumen.pack(anchor="w")
        self.lbl_texto_resumen = tk.Label(
            resumen_box,
            text="Pulsa en los botones para escuchar y ver la diferencia.\n\n"
                 "• En AM escucharás la voz tapada por ruido.\n"
                 "• En FM la voz sigue sonando clara y nítida.\n\n"
                 "Por este motivo, para la Fase 3 transmitimos la radio FM paquetizada por sockets UDP.",
            font=("Segoe UI", 8), fg=TEXT_WHITE, bg=BG_DARK, wraplength=330, justify="left"
        )
        self.lbl_texto_resumen.pack(anchor="w", pady=(5, 0))

        der = tk.Frame(paned, bg=BG_DARK, padx=10, pady=10)
        paned.add(der, minsize=500)

        self.fig_ruido = Figure(figsize=(7, 5), dpi=120, facecolor=BG_CARD)
        self.canvas_ruido = FigureCanvasTkAgg(self.fig_ruido, master=der)
        self.canvas_ruido.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_ruido.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        self._configurar_toolbar(self.canvas_ruido, der)

        self._plot_ruido_inicial()

    def _accion_am_ruido(self):
        self._plot_comparativa_ruido_grafica(self.am_rec_ruido, "AM Recuperada con Ruido (Voz degradada con siseo)", COLOR_AM)
        self.reproducir_audio(self.am_rec_ruido)

    def _accion_fm_ruido(self):
        self._plot_comparativa_ruido_grafica(self.fm_rec_ruido, "FM Recuperada con Ruido (Voz limpia y nítida)", COLOR_FM)
        self.reproducir_audio(self.fm_rec_ruido)

    # ────────────────────────────────────────────────────────────
    # ────────────────────────────────────────────────────────────
    # PESTAÑA 5: ESTEGANOGRAFÍA MUSICAL Y AUDITORÍA ESPÍA (FASE 4)
    # ────────────────────────────────────────────────────────────
    def _crear_tab_red(self):
        paned = tk.PanedWindow(self.tab_red, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, pady=5)

        izq = self._crear_panel_izq_scroll(paned, width=445, pad=(14, 8))

        tk.Label(
            izq, text="Esteganografía Musical (Emisor vs Espía)",
            font=("Segoe UI", 12, "bold"), fg=TEXT_WHITE, bg=BG_DARK
        ).pack(anchor="w", pady=(0, 8))

        # Paso 1: Ingredientes separados (FM 8 kHz + Música 0-4 kHz)
        c1 = self._crear_tarjeta(izq, " Paso 1 · Ingredientes (FM + Música) ", acento=COLOR_VOZ,
                                 pady=6, title_size=9, inner_pad=(14, 9), hdr_pady=5)
        tk.Label(
            c1,
            text="Bandas separadas: voz FM a 8 kHz y villancico en 0–4 kHz.",
            font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=395, justify="left"
        ).pack(anchor="w", pady=(0, 7))
        f_ing = tk.Frame(c1, bg=BG_CARD)
        f_ing.pack(fill=tk.X)
        ttk.Button(f_ing, text="▶ 1a. FM (8 kHz)", style="Blue.TButton",
                   command=self._estego_ver_fm).pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 6))
        ttk.Button(f_ing, text="▶ 1b. Música clave", style="Purple.TButton",
                   command=self._estego_ver_mascara).pack(side=tk.LEFT, fill=tk.X, expand=True)

        # Paso 2: Operación SUMA y Espía
        c2 = self._crear_tarjeta(izq, " Paso 2 · Operación SUMA (+) y Espía ", acento=COLOR_ALERT,
                                 pady=6, title_size=9, inner_pad=(14, 9), hdr_pady=5)
        tk.Label(
            c2,
            text="Emisor: y = 0,5·FM + 0,5·Música[Seq] (Espía solo oye música).",
            font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=395, justify="left"
        ).pack(anchor="w", pady=(0, 7))
        ttk.Button(c2, text="▶ 2. Ver SUMA y escuchar Espía", style="Pink.TButton",
                   command=self._estego_ver_suma).pack(fill=tk.X)

        # Paso 3: Operación RESTA y Voz recuperada
        c3 = self._crear_tarjeta(izq, " Paso 3 · Operación RESTA (−) y Voz ", acento=COLOR_REC,
                                 pady=6, title_size=9, inner_pad=(14, 9), hdr_pady=5)
        tk.Label(
            c3,
            text="Receptor: FM = 2·y − Música[Seq] → voz original intacta.",
            font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_CARD, wraplength=395, justify="left"
        ).pack(anchor="w", pady=(0, 7))
        ttk.Button(c3, text="▶ 3. Ver RESTA y escuchar Voz recuperada", style="Green.TButton",
                   command=self._estego_ver_resta).pack(fill=tk.X)

        # Píldora limpia de estado en 1 línea
        pill_estego = tk.Frame(izq, bg=BG_INNER, padx=10, pady=6)
        pill_estego.pack(fill=tk.X, pady=(8, 0))
        self.lbl_badge_estego = tk.Label(
            pill_estego, text="Paso 2 · Señal camuflada en red (Espía oye música)",
            font=("Segoe UI", 9, "bold"), fg=COLOR_ALERT, bg=BG_INNER
        )
        self.lbl_badge_estego.pack(anchor="w")

        # Panel Derecho: 2 gráficas amplias (Tiempo arriba + FFT abajo)
        der = tk.Frame(paned, bg=BG_DARK, padx=12, pady=10)
        paned.add(der, minsize=500)

        self.fig_red = Figure(figsize=(7.0, 4.8), dpi=105, facecolor=BG_CARD)
        self.canvas_red = FigureCanvasTkAgg(self.fig_red, master=der)
        self.canvas_red.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_red.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self._configurar_toolbar(self.canvas_red, der)

        self._preparar_estego()
        self._estego_graficar_suma()

    def _preparar_estego(self):
        """Precalcula paso a paso la suma y cancelación esteganográfica por bloques UDP."""
        if self.fm_mod is None or self.mascara is None:
            return
        n_total = len(self.fm_mod)
        bloques = trocear_señal(self.fm_mod, SAMPLES_PER_BLOCK)
        n_mus = len(self.mascara)
        mus_frags = []
        suma_frags = []
        rec_frags = []
        for i, b in enumerate(bloques):
            ini = (i * SAMPLES_PER_BLOCK) % n_mus
            fin = ini + len(b)
            if fin <= n_mus:
                m_b = self.mascara[ini:fin]
            else:
                m_b = np.concatenate([self.mascara[ini:], self.mascara[:fin - n_mus]])
            s_sum = aplicar_mascara(b, self.mascara, n_seq=i, bloque=SAMPLES_PER_BLOCK)
            s_rec = retirar_mascara(s_sum, self.mascara, n_seq=i, bloque=SAMPLES_PER_BLOCK)
            mus_frags.append(m_b)
            suma_frags.append(s_sum)
            rec_frags.append(s_rec)

        self.estego_fm = self.fm_mod.astype(np.float32)
        self.estego_mus = np.concatenate(mus_frags)[:n_total].astype(np.float32)
        self.estego_suma = np.concatenate(suma_frags)[:n_total].astype(np.float32)
        self.estego_fm_rec = np.concatenate(rec_frags)[:n_total].astype(np.float32)
        self.estego_voz_rec = demodular_fm(self.estego_fm_rec)

    def _get_estego_slice(self, n_ms: float = 5.0):
        """Ventana temporal centrada en la zona de máxima voz activa."""
        i0, i1 = self._get_f5_voiced_slice()
        n_w = min(len(self.voz), max(1, int(round(n_ms / 1000.0 * FS))))
        mid = (i0 + i1) // 2
        s0 = max(0, min(mid - n_w // 2, len(self.voz) - n_w))
        return s0, s0 + n_w

    @staticmethod
    def _estego_fft_db(sig):
        n_pts = len(sig)
        mags = 20 * np.log10(np.abs(np.fft.rfft(sig)) / max(1, n_pts) + 1e-12)
        freqs = np.fft.rfftfreq(n_pts, 1.0 / FS) / 1000.0
        return freqs, mags

    def _estego_dibujar_bandas_fft(self, ax, top_db: float, bot_db: float):
        ax.axvspan(0.0, 4.5, color="#EDE9FE", alpha=0.55, zorder=0)
        ax.axvspan(5.0, 12.2, color="#E0E7FF", alpha=0.45, zorder=0)
        ax.axvline(4.5, color="#7C3AED", linestyle="--", lw=0.95, alpha=0.8)
        ax.axvline(8.0, color=COLOR_VOZ, linestyle=":", lw=1.05, alpha=0.85)
        y_lbl = top_db - 0.04 * (top_db - bot_db)
        ax.text(2.25, y_lbl, "Banda Espía\n(Música 0–4,5 kHz)",
                color="#6D28D9", fontsize=7.5, fontweight="bold", ha="center", va="top")
        ax.text(8.3, y_lbl, "Banda oculta\n(Voz FM ~8 kHz)",
                color=COLOR_VOZ, fontsize=7.5, fontweight="bold", ha="center", va="top")
        ax.set_xlim(0.0, 16.0)
        ax.set_ylim(bot_db, top_db)

    def _estego_ver_fm(self):
        if self.estego_fm is None:
            self._preparar_estego()
        self.fig_red.clf()
        ax1 = self.fig_red.add_subplot(2, 1, 1)
        ax2 = self.fig_red.add_subplot(2, 1, 2)
        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        s0, s1 = self._get_estego_slice(5.0)
        t_ms = np.arange(s0, s1) / FS * 1000.0
        ax1.plot(t_ms, self.estego_fm[s0:s1], color=COLOR_VOZ, lw=1.3, label="Portadora FM (8 kHz)")
        ax1.set_title("Paso 1a · Portadora FM original (zoom 5 ms)", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        freqs, mags = self._estego_fft_db(self.estego_fm)
        m16 = freqs <= 16.0
        y_max = float(np.max(mags[m16]))
        top_db = max(y_max + 22.0, -5.0)
        bot_db = max(y_max - 85.0, -115.0)
        ax2.plot(freqs[m16], mags[m16], color=COLOR_VOZ, lw=1.0, label="FM en banda alta")
        self._estego_dibujar_bandas_fft(ax2, top_db, bot_db)
        ax2.set_title("Espectro FFT (0–16 kHz): Toda la energía viaja centrada en 8 kHz",
                      fontsize=9, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        self.lbl_badge_estego.config(text="Paso 1a · Portadora FM sin camuflar (8 kHz)", fg=COLOR_VOZ)
        self.fig_red.tight_layout(pad=1.4, h_pad=2.0)
        self.canvas_red.draw()
        self.reproducir_audio(self.estego_fm)

    def _estego_ver_mascara(self):
        if self.estego_mus is None:
            self._preparar_estego()
        self.fig_red.clf()
        ax1 = self.fig_red.add_subplot(2, 1, 1)
        ax2 = self.fig_red.add_subplot(2, 1, 2)
        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        s0, s1 = self._get_estego_slice(20.0)
        t_ms = np.arange(s0, s1) / FS * 1000.0
        ax1.plot(t_ms, self.estego_mus[s0:s1], color="#7C3AED", lw=1.3, label="Villancico clave")
        ax1.set_title("Paso 1b · Máscara musical clave (ventana 20 ms)", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        freqs, mags = self._estego_fft_db(self.estego_mus)
        m16 = freqs <= 16.0
        y_max = float(np.max(mags[m16]))
        top_db = max(y_max + 22.0, -5.0)
        bot_db = max(y_max - 85.0, -115.0)
        ax2.plot(freqs[m16], mags[m16], color="#7C3AED", lw=1.0, label="Música clave (0–4 kHz)")
        self._estego_dibujar_bandas_fft(ax2, top_db, bot_db)
        ax2.set_title("Espectro FFT (0–16 kHz): Armónicos navideños confinados por debajo de 4 kHz",
                      fontsize=9, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        self.lbl_badge_estego.config(text="Paso 1b · Máscara musical clave (0–4 kHz)", fg="#7C3AED")
        self.fig_red.tight_layout(pad=1.4, h_pad=2.0)
        self.canvas_red.draw()
        self.reproducir_audio(self.estego_mus)

    def _estego_graficar_suma(self):
        if self.estego_suma is None:
            self._preparar_estego()
        self.fig_red.clf()
        ax1 = self.fig_red.add_subplot(2, 1, 1)
        ax2 = self.fig_red.add_subplot(2, 1, 2)
        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        s0, s1 = self._get_estego_slice(5.0)
        t_ms = np.arange(s0, s1) / FS * 1000.0
        ax1.plot(t_ms, self.estego_suma[s0:s1], color=COLOR_ALERT, lw=1.15, label="y[n] = 0,5·FM + 0,5·Música")
        ax1.plot(t_ms, 0.5 * self.estego_mus[s0:s1], color="#7C3AED", lw=2.0, linestyle="--", label="0,5 · Música (onda guía)")
        ax1.set_title("Paso 2 · Operación SUMA (+) en zoom de 5 ms: FM zigzaguea montada sobre la música",
                      fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        freqs, mags = self._estego_fft_db(self.estego_suma)
        m16 = freqs <= 16.0
        y_max = float(np.max(mags[m16]))
        top_db = max(y_max + 22.0, -5.0)
        bot_db = max(y_max - 85.0, -115.0)
        ax2.plot(freqs[m16], mags[m16], color=COLOR_ALERT, lw=1.0, label="Mezcla y[n] en red")
        self._estego_dibujar_bandas_fft(ax2, top_db, bot_db)
        ax2.set_title("Espectro FFT (0–16 kHz): Conviven música audible (Espía) y voz FM oculta",
                      fontsize=9, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        if hasattr(self, "lbl_badge_estego"):
            self.lbl_badge_estego.config(text="Paso 2 · Operación SUMA (+): Señal camuflada (Espía oye música)", fg=COLOR_ALERT)
        self.fig_red.tight_layout(pad=1.4, h_pad=2.0)
        self.canvas_red.draw()

    def _estego_ver_suma(self):
        self._estego_graficar_suma()
        self.reproducir_audio(self._preparar_audio_espia(self.estego_suma))

    def _estego_ver_resta(self):
        if self.estego_fm_rec is None:
            self._preparar_estego()
        self.fig_red.clf()
        ax1 = self.fig_red.add_subplot(2, 1, 1)
        ax2 = self.fig_red.add_subplot(2, 1, 2)
        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        s0, s1 = self._get_estego_slice(30.0)
        t_ms = np.arange(s0, s1) / FS * 1000.0
        err_max = float(np.max(np.abs(self.estego_fm - self.estego_fm_rec)))

        ax1.plot(t_ms, self.voz[s0:s1], color=COLOR_VOZ, alpha=0.45, lw=2.0, label="Voz original")
        ax1.plot(t_ms, self.estego_voz_rec[s0:s1], color=COLOR_REC, lw=1.15, label="Voz recuperada tras restar música")
        ax1.set_title("Paso 3 · Operación RESTA (−) en tiempo (30 ms): Voz original vs recuperada",
                      fontsize=9.5, fontweight="bold", color=COLOR_REC, loc="left")
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        freqs_s, mags_s = self._estego_fft_db(self.estego_suma)
        freqs_r, mags_r = self._estego_fft_db(self.estego_fm_rec)
        m16 = freqs_r <= 16.0
        y_max = float(max(np.max(mags_s[m16]), np.max(mags_r[m16])))
        top_db = max(y_max + 22.0, -5.0)
        bot_db = max(y_max - 85.0, -115.0)

        ax2.plot(freqs_s[m16], mags_s[m16], color=COLOR_ALERT, alpha=0.32, lw=0.85, label="Antes (y[n] con música)")
        ax2.plot(freqs_r[m16], mags_r[m16], color=COLOR_REC, lw=1.1, label=f"Tras restar (error FM = {err_max:.1e})")
        self._estego_dibujar_bandas_fft(ax2, top_db, bot_db)
        ax2.set_title("Espectro FFT (0–16 kHz): Al restar Música[Seq] desaparecen los picos de 0–4,5 kHz",
                      fontsize=9, fontweight="bold", color=TEXT_WHITE, loc="left")
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7.5)

        self.lbl_badge_estego.config(text=f"Paso 3 · Operación RESTA (−): Voz limpia recuperada (error FM {err_max:.1e})", fg=COLOR_REC)
        self.fig_red.tight_layout(pad=1.4, h_pad=2.0)
        self.canvas_red.draw()
        self.reproducir_audio(self.estego_voz_rec)

    # ────────────────────────────────────────────────────────────
    # RENDERIZADO DE GRÁFICAS OSCURAS Y ELEGANTES
    # ────────────────────────────────────────────────────────────
    def mostrar_y_reproducir(self, canvas, fig, señal, titulo, color, lbl_b, lbl_d, txt_b, col_b, txt_d, sig_play):
        lbl_b.config(text=txt_b, fg=col_b)
        lbl_d.config(text=txt_d)
        self.mostrar_grafica(canvas, fig, señal, titulo, color)
        self.reproducir_audio(sig_play)

    def mostrar_grafica(self, canvas, fig, señal, titulo, color):
        fig.clf()
        ax1 = fig.add_subplot(2, 1, 1)
        ax2 = fig.add_subplot(2, 1, 2)

        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")

        # 1. Gráfica Temporal (5 ms en FM modulada para ver compresión/estiramiento, 10 ms en el resto)
        tiene_voz = hasattr(self, "voz") and self.voz is not None and len(self.voz) == len(señal)
        es_am_mod = hasattr(self, "am_mod") and señal is self.am_mod and tiene_voz
        es_fm_mod = hasattr(self, "fm_mod") and señal is self.fm_mod and tiene_voz
        dur_win_ms = 5 if es_fm_mod else 10
        n_muestras_plot = min(len(señal), int((dur_win_ms / 1000.0) * FS))
        if len(señal) > n_muestras_plot:
            ref = self.voz if tiene_voz else señal
            peak_idx = int(np.argmax(np.abs(ref)))
            start = max(0, min(peak_idx - n_muestras_plot // 2, len(señal) - n_muestras_plot))
        else:
            start = 0
        end = start + n_muestras_plot
        t_ms = np.arange(start, end) / FS * 1000
        seg = señal[start:end]
        if es_am_mod:
            ax1.plot(t_ms, seg, color=color, lw=0.9, alpha=0.85, label="Señal AM (8 kHz)")
            env = 1.0 + KA * self.voz[start:end]
            ax1.plot(t_ms, env, color=COLOR_ALERT, lw=1.5, linestyle="--", label="Envolvente (voz)")
            ax1.plot(t_ms, -env, color=COLOR_ALERT, lw=1.5, linestyle="--")
            ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7)
        elif es_fm_mod:
            ax1.plot(t_ms, seg, color=color, lw=1.0, alpha=0.80, label="Señal FM (amplitud cte.)")
            ax1.plot(t_ms, self.voz[start:end], color=COLOR_ALERT, lw=1.8, linestyle="--", label="Voz (controla frecuencia)")
            ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7)
        else:
            ax1.plot(t_ms, seg, color=color, lw=1.2)
        self._estilizar_eje(ax1)
        self._estilizar_eje(ax2)
        pico_seg = max(1.0, float(np.max(np.abs(seg)))) if len(seg) else 1.0
        ax1.set_title(f"{titulo} ({dur_win_ms} ms)", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left", pad=8)
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud" if pico_seg > 1.05 else "Amplitud [-1, 1]", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-pico_seg * 1.12, pico_seg * 1.12)
        ax1.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        # 2. Gráfica Espectro FFT
        N = len(señal)
        mags = 20 * np.log10(np.abs(np.fft.rfft(señal)) / N + 1e-12)
        freqs = np.fft.rfftfreq(N, 1 / FS) / 1000
        ax2.plot(freqs, mags, color=color, lw=0.9)
        ax2.axvline(4.0, color="#64748b", linestyle=":", label="4 kHz (límite voz)")
        ax2.axvline(FC / 1000, color="#DC2626", linestyle="--", label=f"Portadora fc={FC/1000:.0f} kHz")
        ax2.set_title("Espectro de frecuencias (FFT)", fontsize=9.5, fontweight="bold", color=TEXT_WHITE, loc="left", pad=8)
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.set_xlim(0, FS / 2 / 1000)
        ax2.legend(loc="lower right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7)
        ax2.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        fig.tight_layout(pad=2.0)
        canvas.draw()

    def _plot_ruido_inicial(self):
        self.fig_ruido.clf()
        ax = self.fig_ruido.add_subplot(1, 1, 1)
        self._estilizar_eje(ax)
        for spine in ax.spines.values():
            spine.set_color("#E2E8F0")
        ax.text(0.5, 0.5, "Pulsa en 'Escuchar AM con Ruido' o 'Escuchar FM con Ruido'\npara ver la comparación gráfica y auditiva en tiempo real.",
                ha="center", va="center", fontsize=11, color=TEXT_MUTED)
        ax.tick_params(left=False, bottom=False, labelleft=False, labelbottom=False)
        self.canvas_ruido.draw()

    def _plot_comparativa_ruido_grafica(self, sig_recup, titulo, color):
        self.fig_ruido.clf()
        ax1 = self.fig_ruido.add_subplot(2, 1, 1)
        ax2 = self.fig_ruido.add_subplot(2, 1, 2)

        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")

        n_p = min(len(self.voz), int(0.040 * FS))
        t_ms = np.arange(n_p) / FS * 1000

        ax1.plot(t_ms, self.voz[:n_p], color=COLOR_VOZ, alpha=0.45, lw=1.5, label="Voz Original Limpia")
        ax1.plot(t_ms, sig_recup[:n_p], color=color, lw=1.1, label=titulo)
        ax1.set_title(f"{titulo} — Señal en el Tiempo", fontsize=10, fontweight="bold", color=TEXT_WHITE)
        ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.2, 1.2)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD, labelcolor=TEXT_WHITE, fontsize=7)
        ax1.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        N = len(sig_recup)
        mags = 20 * np.log10(np.abs(np.fft.rfft(sig_recup)) / N + 1e-12)
        freqs = np.fft.rfftfreq(N, 1 / FS) / 1000
        ax2.plot(freqs, mags, color=color, lw=0.9)
        ax2.set_title("Espectro de Frecuencias (FFT)", fontsize=10, fontweight="bold", color=TEXT_WHITE)
        ax2.set_xlabel("Frecuencia (kHz)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Magnitud (dB)", color=TEXT_MUTED, fontsize=8)
        ax2.set_xlim(0, 8)
        ax2.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        self.fig_ruido.tight_layout(pad=2.0)
        self.canvas_ruido.draw()

    # ────────────────────────────────────────────────────────────
    # PESTAÑA 5: INTEGRACIÓN AM/FM SOBRE UDP (FASE 5)
    # ────────────────────────────────────────────────────────────
    def _get_f5_voiced_slice(self):
        """Devuelve (inicio, fin) de una ventana de 40 ms donde realmente haya voz activa."""
        n_win = min(len(self.voz), int(0.040 * FS))
        if len(self.voz) <= n_win:
            return 0, len(self.voz)
        peak_idx = int(np.argmax(np.abs(self.voz)))
        start = max(0, min(peak_idx - n_win // 3, len(self.voz) - n_win))
        return start, start + n_win

    def _crear_tab_fase5(self):
        paned = tk.PanedWindow(self.tab_fase5, orient=tk.HORIZONTAL, bg=BG_DARK, bd=0, sashwidth=4)
        paned.pack(fill=tk.BOTH, expand=True, pady=4)

        izq = self._crear_panel_izq_scroll(paned, width=455, pad=(10, 4))

        tk.Label(izq, text="Fase 5: Radio AM/FM en Vivo por Red UDP", font=("Segoe UI", 11, "bold"),
                 fg=TEXT_WHITE, bg=BG_DARK).pack(anchor="w", pady=(0, 3))

        # Tarjeta 0: Modo de Red (Local vs PC a PC)
        card_red = self._crear_tarjeta(izq, " Paso 1 · Conexión de red ", acento="#4F46E5",
                                       pady=3, title_size=9, inner_pad=(12, 6), hdr_pady=4)

        f_roles = tk.Frame(card_red, bg=BG_CARD)
        f_roles.pack(fill=tk.X, pady=(0, 4))

        for txt, val, col in [
            ("Local (1 PC)", "LOCAL", TEXT_WHITE),
            ("Emisor", "EMISOR", "#475569"),
            ("Receptor", "RECEPTOR", COLOR_REC),
        ]:
            tk.Radiobutton(
                f_roles, text=txt, variable=self.f5_modo_red, value=val,
                command=self._on_f5_red_change, font=("Segoe UI", 8, "bold"),
                fg=col, bg=BG_CARD, selectcolor=BG_CARD, activebackground=BG_CARD, activeforeground=TEXT_WHITE
            ).pack(side=tk.LEFT, padx=(0, 6))

        self.f5_net_info = tk.Frame(card_red, bg=BG_DARK, padx=8, pady=5)
        self.f5_net_info.pack(fill=tk.X, pady=(3, 0))

        # Tarjeta 1: Controles del Modulador SDR y condiciones de canal/red
        card_ctrl = self._crear_tarjeta(izq, " Paso 2 · Modulación y envío ", acento=COLOR_AM,
                                        pady=3, title_size=9, inner_pad=(12, 6), hdr_pady=4)

        f_modos = tk.Frame(card_ctrl, bg=BG_CARD)
        f_modos.pack(fill=tk.X, pady=(0, 3))

        tk.Radiobutton(f_modos, text="FM (Frecuencia)", variable=self.f5_modo, value="FM",
                       command=self._on_f5_modo_change, font=("Segoe UI", 8, "bold"),
                       fg=COLOR_FM, bg=BG_CARD, selectcolor=BG_CARD, activebackground=BG_CARD, activeforeground=TEXT_WHITE).pack(side=tk.LEFT, padx=(0, 8))
        tk.Radiobutton(f_modos, text="AM (Amplitud)", variable=self.f5_modo, value="AM",
                       command=self._on_f5_modo_change, font=("Segoe UI", 8, "bold"),
                       fg=COLOR_AM, bg=BG_CARD, selectcolor=BG_CARD, activebackground=BG_CARD, activeforeground=TEXT_WHITE).pack(side=tk.LEFT)
        tk.Checkbutton(
            f_modos, text="Máscara musical",
            variable=self.f5_usar_mascara, font=("Segoe UI", 8, "bold"),
            fg="#7C3AED", bg=BG_CARD, selectcolor=BG_CARD,
            activebackground=BG_CARD, activeforeground="#7C3AED"
        ).pack(side=tk.RIGHT)

        f_params = tk.Frame(card_ctrl, bg=BG_CARD)
        f_params.pack(fill=tk.X, pady=(2, 3))

        tk.Label(f_params, text="Portadora fc (Hz):", font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD).pack(side=tk.LEFT)
        self.f5_fc_spin = ttk.Spinbox(f_params, from_=2000, to=18000, increment=500, textvariable=self.f5_fc, width=7)
        self.f5_fc_spin.pack(side=tk.LEFT, padx=(4, 10))

        self.f5_param_lbl = tk.Label(f_params, text="kf (Hz):", font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD)
        self.f5_param_lbl.pack(side=tk.LEFT)
        self.f5_param_spin = ttk.Spinbox(f_params, from_=0.1, to=8000, increment=100, textvariable=self.f5_param, width=7)
        self.f5_param_spin.pack(side=tk.LEFT, padx=(4, 0))

        f_sim1 = tk.Frame(card_ctrl, bg=BG_CARD)
        f_sim1.pack(fill=tk.X, pady=(0, 3))
        tk.Label(f_sim1, text="Ruido RF:", font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD).pack(side=tk.LEFT)
        ttk.Combobox(
            f_sim1, textvariable=self.f5_ruido_modo, values=list(F5_RUIDO_OPCIONES.keys()),
            state="readonly", width=13, font=("Segoe UI", 8)
        ).pack(side=tk.LEFT, padx=(4, 8))
        tk.Label(f_sim1, text="Pérdidas:", font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD).pack(side=tk.LEFT)
        ttk.Combobox(
            f_sim1, textvariable=self.f5_perdidas_modo, values=F5_PERDIDAS_OPCIONES,
            state="readonly", width=12, font=("Segoe UI", 8)
        ).pack(side=tk.LEFT, padx=(4, 0))

        f_sim2 = tk.Frame(card_ctrl, bg=BG_CARD)
        f_sim2.pack(fill=tk.X, pady=(0, 4))
        tk.Label(f_sim2, text="Red UDP:", font=("Segoe UI", 8), fg=TEXT_SEC, bg=BG_CARD).pack(side=tk.LEFT)
        ttk.Combobox(
            f_sim2, textvariable=self.f5_red_sim_modo, values=F5_RED_SIM_OPCIONES,
            state="readonly", width=15, font=("Segoe UI", 8)
        ).pack(side=tk.LEFT, padx=(4, 6))
        tk.Checkbutton(
            f_sim2, text="Protección Seq + PLC",
            variable=self.f5_usar_proteccion, font=("Segoe UI", 8, "bold"),
            fg=COLOR_REC, bg=BG_CARD, selectcolor=BG_CARD,
            activebackground=BG_CARD, activeforeground=COLOR_REC
        ).pack(side=tk.RIGHT)

        f_btns = tk.Frame(card_ctrl, bg=BG_CARD)
        f_btns.pack(fill=tk.X, pady=(1, 0))

        self.btn_f5_iniciar = ttk.Button(f_btns, text="▶ Transmitir y demodular", style="Purple.TButton",
                                         command=self._iniciar_f5)
        self.btn_f5_iniciar.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 5))

        self.btn_f5_detener = ttk.Button(f_btns, text="■ Detener", style="Stop.TButton",
                                         command=self._detener_f5, state=tk.DISABLED)
        self.btn_f5_detener.pack(side=tk.RIGHT)

        # Tarjeta 2 (fusionada con Resumen): Paso 3 · Registro y métricas
        card_feed = self._crear_tarjeta(izq, " Paso 3 · Registro y métricas ", acento="#4F46E5",
                                        pady=3, title_size=9, inner_pad=(12, 6), hdr_pady=4)

        self.f5_terminal = tk.Text(card_feed, height=3, bg=BG_TERMINAL, fg="#4F46E5",
                                   font=("Consolas", 8), bd=0, padx=6, pady=4, wrap=tk.NONE)
        self.f5_terminal.pack(fill=tk.BOTH, expand=True, pady=(0, 4))
        self.f5_terminal.insert(tk.END, "[SDR-F5] Elige modo de red y pulsa el botón para iniciar...\n")
        self.f5_terminal.config(state=tk.DISABLED)

        self.f5_prog = ttk.Progressbar(card_feed, orient=tk.HORIZONTAL, mode="determinate")
        self.f5_prog.pack(fill=tk.X, pady=(0, 4))

        f_grid = tk.Frame(card_feed, bg=BG_CARD)
        f_grid.pack(fill=tk.X)

        for col, (titulo, attr) in enumerate([
            ("MODO", "lbl_f5_kpi_modo"),
            ("BLOQUES", "lbl_f5_kpi_pkts"),
            ("PÉRDIDAS", "lbl_f5_kpi_perd"),
            ("JITTER", "lbl_f5_kpi_jit"),
            ("SNR", "lbl_f5_kpi_snr")
        ]):
            f_grid.grid_columnconfigure(col, weight=1, uniform="f5kpi5")
            box = tk.Frame(f_grid, bg=BG_INNER, padx=3, pady=4)
            box.grid(row=0, column=col, sticky="nsew", padx=2)
            tk.Label(box, text=titulo, font=("Segoe UI", 7, "bold"), fg=TEXT_MUTED, bg=BG_INNER).pack()
            lbl = tk.Label(box, text="--", font=("Segoe UI", 8, "bold"), fg=TEXT_WHITE, bg=BG_INNER)
            lbl.pack(pady=(1, 0))
            setattr(self, attr, lbl)

        self._on_f5_red_change()

        # Panel Derecho: Selector de vista, Barra fija inferior Paso 4 + Canvas Matplotlib (2 subplots)
        der = tk.Frame(paned, bg=BG_DARK, padx=10, pady=6)
        paned.add(der, minsize=500)
        self.f5_panel_der = der

        bar_f5_audio = tk.Frame(der, bg=BG_CARD, highlightbackground=BORDER_CARD, highlightthickness=1, padx=12, pady=6)
        bar_f5_audio.pack(side=tk.BOTTOM, fill=tk.X, pady=(6, 0))
        self.bar_f5_audio = bar_f5_audio

        tk.Label(bar_f5_audio, text="Paso 4 · Escuchar resultado:", font=("Segoe UI", 9, "bold"),
                 fg=TEXT_WHITE, bg=BG_CARD).pack(side=tk.LEFT, padx=(0, 10))

        f_play_btns = tk.Frame(bar_f5_audio, bg=BG_CARD)
        f_play_btns.pack(side=tk.RIGHT, fill=tk.X, expand=True)

        self.btn_f5_play_orig = ttk.Button(f_play_btns, text="▶ 1. Original", style="Blue.TButton",
                                           command=self._reproducir_f5_orig)
        self.btn_f5_play_orig.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)

        self.btn_f5_play_mod = ttk.Button(f_play_btns, text="▶ 2. En red", style="Pink.TButton",
                                          command=self._reproducir_f5_mod, state=tk.DISABLED)
        self.btn_f5_play_mod.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)

        self.btn_f5_play_rec = ttk.Button(f_play_btns, text="▶ 3. Recuperada", style="Green.TButton",
                                          command=self._reproducir_f5_rec, state=tk.DISABLED)
        self.btn_f5_play_rec.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=4)

        f_vista_f5 = tk.Frame(der, bg=BG_DARK)
        f_vista_f5.pack(side=tk.TOP, fill=tk.X, pady=(0, 4))
        tk.Label(f_vista_f5, text="Vista onda (Gráfica 1):", font=("Segoe UI", 8, "bold"),
                 fg=TEXT_SEC, bg=BG_DARK).pack(side=tk.LEFT, padx=(2, 8))
        for txt_v, val_v in [("Audio completo", "Audio completo"), ("Zoom 40 ms", "Zoom 40 ms")]:
            tk.Radiobutton(
                f_vista_f5, text=txt_v, variable=self.f5_vista_onda, value=val_v,
                command=self._on_f5_vista_change, font=("Segoe UI", 8, "bold"),
                fg=TEXT_WHITE, bg=BG_DARK, selectcolor=BG_CARD,
                activebackground=BG_DARK, activeforeground=ACCENT
            ).pack(side=tk.LEFT, padx=(0, 8))

        self.fig_f5 = Figure(figsize=(6.8, 3.0), dpi=105, facecolor=BG_CARD)
        self.canvas_f5 = FigureCanvasTkAgg(self.fig_f5, master=der)
        self.canvas_f5.get_tk_widget().configure(highlightthickness=0, bd=0)
        self.canvas_f5.get_tk_widget().pack(side=tk.TOP, fill=tk.BOTH, expand=True)
        self._configurar_toolbar(self.canvas_f5, der)

        self._plot_f5_inicial()

    def _on_f5_red_change(self):
        for w in self.f5_net_info.winfo_children():
            w.destroy()
        rol = self.f5_modo_red.get()
        if rol == "LOCAL":
            tk.Label(self.f5_net_info, text="Bucle local (127.0.0.1:5018) para pruebas en un equipo.",
                     font=("Segoe UI", 8), fg=TEXT_MUTED, bg=BG_DARK).pack(anchor="w")
            self.btn_f5_iniciar.config(text="▶ Transmitir y demodular")
        elif rol == "EMISOR":
            f_row = tk.Frame(self.f5_net_info, bg=BG_DARK)
            f_row.pack(fill=tk.X)
            tk.Label(f_row, text="IP Destino:", font=("Segoe UI", 8, "bold"), fg="#475569", bg=BG_DARK).pack(side=tk.LEFT)
            ttk.Entry(f_row, textvariable=self.f5_ip_dest, width=16).pack(side=tk.LEFT, padx=(4, 10))
            tk.Label(f_row, text="Puerto:", font=("Segoe UI", 8), fg=TEXT_MUTED, bg=BG_DARK).pack(side=tk.LEFT)
            ttk.Entry(f_row, textvariable=self.f5_puerto, width=6).pack(side=tk.LEFT, padx=(4, 0))
            self.btn_f5_iniciar.config(text="▶ Enviar audio a IP")
        else:
            tk.Label(self.f5_net_info,
                     text=f"Tu IP local: {self.ip_local}  |  PUERTO: {self.f5_puerto.get()}",
                     font=("Segoe UI", 8, "bold"), fg=COLOR_REC, bg=BG_DARK).pack(anchor="w")
            tk.Label(self.f5_net_info,
                     text="Introduce esta IP en el equipo emisor.",
                     font=("Segoe UI", 7), fg=TEXT_MUTED, bg=BG_DARK).pack(anchor="w")
            self.btn_f5_iniciar.config(text="● Escuchar en red")

    def _on_f5_vista_change(self):
        if self.f5_ultimas_metricas is not None and self.f5_audio_recuperado is not None:
            self._dibujar_graficas_f5()
        elif not self.f5_en_curso:
            self._plot_f5_inicial()

    def _plot_f5_inicial(self):
        self.fig_f5.clf()
        self.ax_f5_tiempo = self.fig_f5.add_subplot(2, 1, 1)
        self.ax_f5_red = self.fig_f5.add_subplot(2, 1, 2)

        for ax in (self.ax_f5_tiempo, self.ax_f5_red):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        # Subplot 1: Onda completa o ventana de 40 ms con voz activa
        if self.f5_vista_onda.get() == "Audio completo":
            t_s, y_v = _envolver_onda_completa(self.voz, FS)
            self.ax_f5_tiempo.plot(t_s, y_v, color=COLOR_VOZ, alpha=0.80, lw=0.95, label="Voz Original")
            self.ax_f5_tiempo.set_title("1. Forma de Onda (Audio completo): Voz Original vs Recuperada",
                                        fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5)
            self.ax_f5_tiempo.set_xlabel("Tiempo (s)", color=TEXT_MUTED, fontsize=8)
            self.ax_f5_tiempo.set_xlim(0, len(self.voz) / FS)
        else:
            i0, i1 = self._get_f5_voiced_slice()
            t_ms = (np.arange(i0, i1) / FS) * 1000
            self.ax_f5_tiempo.plot(t_ms, self.voz[i0:i1], color=COLOR_VOZ, alpha=0.85, lw=1.3, label="Voz Original")
            self.ax_f5_tiempo.set_title("1. Forma de Onda (Zoom 40 ms): Voz Original vs Recuperada",
                                        fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5)
            self.ax_f5_tiempo.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)

        self.ax_f5_tiempo.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        self.ax_f5_tiempo.set_ylim(-1.15, 1.15)
        self.ax_f5_tiempo.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD,
                                 labelcolor=TEXT_WHITE, fontsize=7.5, framealpha=0.92)

        # Subplot 2: Telemetría de Red UDP por paquete (Seq)
        max_seq_est = max(10, len(self.voz) // max(1, int(self.f5_tam_bloque.get())))
        self.line_f5_retardo, = self.ax_f5_red.plot([], [], color="#64748B", lw=0.8, alpha=0.6,
                                                    marker=".", markersize=2.5, label="Retardo (ms)")
        self.line_f5_jitter, = self.ax_f5_red.plot([], [], color=ACCENT, lw=1.6, label="Jitter RFC 3550 (ms)")
        self.txt_f5_red_hint = self.ax_f5_red.text(
            0.5, 0.5, "Pulsa el botón para medir retardo, jitter, pérdidas y reordenados por paquete (Seq)",
            transform=self.ax_f5_red.transAxes, color=TEXT_MUTED, fontsize=8, ha="center", va="center"
        )
        self.ax_f5_red.set_title("2. Telemetría de Red UDP — Retardo y Jitter RFC 3550 por paquete (Seq)",
                                 fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5)
        self.ax_f5_red.set_xlabel("Número de Secuencia del Paquete (Seq)", color=TEXT_MUTED, fontsize=8)
        self.ax_f5_red.set_ylabel("Milisegundos (ms)", color=TEXT_MUTED, fontsize=8)
        self.ax_f5_red.set_xlim(1, max_seq_est)
        self.ax_f5_red.set_ylim(0, 10)
        self.ax_f5_red.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD,
                              labelcolor=TEXT_WHITE, fontsize=7.5, framealpha=0.92)

        self.fig_f5.tight_layout(pad=1.1, h_pad=1.6)
        self.canvas_f5.draw()

    def _on_f5_modo_change(self):
        modo = self.f5_modo.get().upper()
        if modo == "AM":
            self.f5_fc.set(FC_AM_DEFAULT)
            self.f5_param.set(KA_DEFAULT)
            self.f5_param_lbl.config(text="ka (0-1):")
            self.f5_param_spin.config(from_=0.1, to=1.0, increment=0.05)
        else:
            self.f5_fc.set(FC_FM_DEFAULT)
            self.f5_param.set(KF)
            self.f5_param_lbl.config(text="kf (Hz):")
            self.f5_param_spin.config(from_=100, to=8000, increment=200)
        self._plot_f5_inicial()

    def _iniciar_f5(self):
        if self.f5_en_curso:
            return
        self.f5_en_curso = True
        self.f5_detener_flag = False

        self.btn_f5_iniciar.config(state=tk.DISABLED)
        self.btn_f5_detener.config(state=tk.NORMAL)
        self.btn_f5_play_mod.config(text="▶ 2. En red", state=tk.DISABLED)
        self.btn_f5_play_rec.config(state=tk.DISABLED)

        self.f5_terminal.config(state=tk.NORMAL)
        self.f5_terminal.delete("1.0", tk.END)
        rol = self.f5_modo_red.get()
        modo = self.f5_modo.get().upper()
        fc = self.f5_fc.get()
        param = self.f5_param.get()
        ruido_modo = self.f5_ruido_modo.get()
        perdidas_modo = self.f5_perdidas_modo.get()
        red_sim_modo = self.f5_red_sim_modo.get()
        usar_mascara = bool(self.f5_usar_mascara.get())
        usar_prot = bool(self.f5_usar_proteccion.get())
        etq_mask = " + Máscara" if usar_mascara else ""
        etq_prot = "" if usar_prot else " | SIN Seq/PLC"
        p_name = "ka" if modo == "AM" else "kf"

        if rol == "LOCAL":
            self.f5_terminal.insert(
                tk.END,
                f"[F5-LOCAL] {modo}{etq_mask} fc={fc:.0f} Hz {p_name}={param} | Ruido={ruido_modo} | Pérd={perdidas_modo} | Red={red_sim_modo}{etq_prot}\n"
            )
        elif rol == "EMISOR":
            ip_d = self.f5_ip_dest.get().strip()
            puerto = int(self.f5_puerto.get())
            self.f5_terminal.insert(
                tk.END,
                f"[F5-EMISOR] {modo}{etq_mask} -> {ip_d}:{puerto} | Ruido={ruido_modo} | Pérd={perdidas_modo} | Red={red_sim_modo}{etq_prot}\n"
            )
        else:
            puerto = int(self.f5_puerto.get())
            self.f5_terminal.insert(tk.END, f"[F5-RECEPTOR] Escuchando en 0.0.0.0:{puerto} (Tu IP: {self.ip_local})\n")
            self.f5_terminal.insert(tk.END, f"              Esperando paquetes del equipo emisor... (Pulsa Detener para cancelar)\n")
        self.f5_terminal.config(state=tk.DISABLED)

        self.f5_hist_seqs.clear()
        self.f5_hist_latencia.clear()
        self.f5_hist_jitter.clear()
        self.f5_ultimas_metricas = None
        self.f5_prog["value"] = 0

        self._plot_f5_inicial()

        cfg = {
            "rol": rol,
            "modo": modo,
            "fc": float(fc),
            "param": float(param),
            "ruido_modo": ruido_modo,
            "perdidas_modo": perdidas_modo,
            "red_sim_modo": red_sim_modo,
            "usar_mascara": usar_mascara,
            "usar_proteccion": usar_prot,
            "tam_bloque": int(self.f5_tam_bloque.get()),
            "puerto": int(self.f5_puerto.get()),
            "ip_dest": self.f5_ip_dest.get().strip(),
        }
        threading.Thread(target=self._hilo_f5, args=(cfg,), daemon=True).start()

    def _detener_f5(self):
        if self.f5_en_curso:
            self.f5_detener_flag = True
            self._log_f5("[F5] Deteniendo...")

    def _log_f5(self, texto):
        self.f5_terminal.config(state=tk.NORMAL)
        self.f5_terminal.insert(tk.END, texto + "\n")
        self.f5_terminal.see(tk.END)
        self.f5_terminal.config(state=tk.DISABLED)

    def _error_f5(self, err_msg):
        self.f5_en_curso = False
        self.btn_f5_iniciar.config(state=tk.NORMAL)
        self.btn_f5_detener.config(state=tk.DISABLED)
        self._log_f5(f"[ERROR] {err_msg}")

    def _finalizar_f5_tx(self, total_pkts, ip_dest, puerto):
        self.f5_en_curso = False
        self.btn_f5_iniciar.config(state=tk.NORMAL)
        self.btn_f5_detener.config(state=tk.DISABLED)
        self.btn_f5_play_mod.config(
            text="▶ 2. En red (Espía)" if self.f5_ultimo_con_mascara else "▶ 2. En red",
            state=tk.NORMAL
        )
        self._log_f5(f"[F5-EMISOR] ¡Envío completado! {total_pkts} bloques enviados a {ip_dest}:{puerto}.")

    def _hilo_f5(self, cfg):
        HDR_FMT = "!4sIIdBffH"
        HDR_SIZE = struct.calcsize(HDR_FMT)  # 31 bytes

        sock_tx = None
        sock_rx = None

        try:
            rol = cfg["rol"]
            modo = cfg["modo"]
            fc = cfg["fc"]
            param = cfg["param"]
            ruido_modo = cfg.get("ruido_modo", "Sin ruido")
            perdidas_modo = cfg.get("perdidas_modo", "0 % (Ideal)")
            red_sim_modo = cfg.get("red_sim_modo", "Estable")
            ruido_code, snr_canal_cfg = F5_RUIDO_OPCIONES.get(ruido_modo, (0, None))
            sim_jitter = red_sim_modo in ("Jitter Wi-Fi", "Jitter + Desorden")
            sim_desorden = red_sim_modo in ("Desorden (Seq)", "Jitter + Desorden")
            usar_mascara = bool(cfg.get("usar_mascara", False))
            usar_prot_cfg = bool(cfg.get("usar_proteccion", True))
            tam_bloque = cfg["tam_bloque"]
            puerto = cfg["puerto"]

            bloques = [self.voz[i:i + tam_bloque] for i in range(0, len(self.voz), tam_bloque)]
            total_bloques = len(bloques)

            seqs_perdidas = set()
            if perdidas_modo == "Solo #25" and total_bloques >= 25:
                seqs_perdidas.add(25)
            elif perdidas_modo in ("5 % azar", "15 % azar"):
                prob = 0.05 if perdidas_modo == "5 % azar" else 0.15
                candidatos = [s for s in range(2, total_bloques + 1) if random.random() < prob]
                if not candidatos and total_bloques > 5:
                    candidatos = [random.randint(2, total_bloques)]
                seqs_perdidas.update(candidatos)
            elif perdidas_modo == "Ráfaga (10)":
                if total_bloques > 12:
                    peak_seq = max(2, min(total_bloques - 11, int(np.argmax(np.abs(self.voz))) // tam_bloque + 1))
                    seqs_perdidas.update(range(peak_seq, peak_seq + 10))
                elif total_bloques > 2:
                    seqs_perdidas.update(range(2, min(total_bloques + 1, 12)))

            estado_fm = EstadoFM()
            offset_am_tx = 0

            paquetes_modulados = []
            bloques_recibidos = {}
            bloques_raw_rx = {}
            bloques_llegada = []
            con_mask_rx = usar_mascara
            snr_canal_rx = snr_canal_cfg
            prot_activa_rx = usar_prot_cfg
            bloque_f5 = tam_bloque
            jitter = 0.0
            prev_rx = 0.0
            prev_tx = 0.0
            max_seq_visto = 0
            reordenados = 0
            tele_seqs = []
            tele_ret = []
            tele_jit = []
            seqs_reordenados = []

            if rol in ("LOCAL", "RECEPTOR"):
                sock_rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock_rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock_rx.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1024 * 1024)
                bind_ip = "127.0.0.1" if rol == "LOCAL" else "0.0.0.0"
                try:
                    sock_rx.bind((bind_ip, puerto))
                except Exception:
                    puerto = puerto + 1
                    sock_rx.bind((bind_ip, puerto))
                sock_rx.settimeout(0.25)

            if rol in ("LOCAL", "EMISOR"):
                sock_tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                ip_dest = "127.0.0.1" if rol == "LOCAL" else cfg["ip_dest"]
                buf_desorden = []
                m_code = (
                    (1 if modo == "FM" else 0)
                    | (2 if usar_mascara else 0)
                    | ((ruido_code & 0x03) << 2)
                    | (0 if usar_prot_cfg else 16)
                )

                def _recibir_local_uno():
                    nonlocal jitter, prev_rx, prev_tx, max_seq_visto, reordenados, con_mask_rx, snr_canal_rx, prot_activa_rx
                    data, _ = sock_rx.recvfrom(4096)
                    t_rx = time.time()
                    _, s_num, _, ts, mc_rx, _, _, pay_len = struct.unpack(HDR_FMT, data[:HDR_SIZE])
                    es_reordenado = s_num < max_seq_visto
                    max_seq_visto = max(max_seq_visto, s_num)
                    _, con_mask_pkt, snr_pkt, prot_pkt, m_rx_raw, m_rx = _decodificar_bloque_sdr5(
                        data[HDR_SIZE:HDR_SIZE + pay_len], mc_rx, s_num, self.mascara, tam_bloque,
                        usar_prot=usar_prot_cfg, idx_llegada=len(bloques_llegada)
                    )
                    con_mask_rx = con_mask_pkt
                    prot_activa_rx = prot_pkt
                    if snr_pkt is not None:
                        snr_canal_rx = snr_pkt
                    retardo_ms = max(0.02, (t_rx - ts) * 1000.0)
                    if prev_rx > 0 and ts > 0:
                        d = abs((t_rx - prev_rx) - (ts - prev_tx))
                        jitter += (d - jitter) / 16.0
                    prev_rx = t_rx
                    prev_tx = ts
                    jit_ms = jitter * 1000.0
                    tele_seqs.append(s_num)
                    tele_ret.append(retardo_ms)
                    tele_jit.append(jit_ms)
                    if es_reordenado:
                        reordenados += 1
                        seqs_reordenados.append((s_num, retardo_ms))
                    bloques_llegada.append(m_rx)
                    bloques_raw_rx[s_num] = m_rx_raw
                    bloques_recibidos[s_num] = m_rx
                    modo_lbl = f"{modo}+Mask" if con_mask_pkt else modo
                    log_line = (s_num == 1) or (s_num % 25 == 0) or (s_num == total_bloques)
                    self.cola_eventos.put(("F5_PAQUETE", (
                        s_num, total_bloques, modo_lbl, retardo_ms, jit_ms, len(data), log_line
                    )))

                def _emitir_envios(envios_lote):
                    for i_e, (pkt_bytes, s_env, pkt_len) in enumerate(envios_lote):
                        sock_tx.sendto(pkt_bytes, (ip_dest, puerto))
                        if rol != "LOCAL":
                            modo_lbl = f"{modo}+Mask" if usar_mascara else modo
                            log_line = (s_env == 1) or (s_env % 25 == 0) or (s_env == total_bloques)
                            self.cola_eventos.put(("F5_PAQUETE", (
                                s_env, total_bloques, modo_lbl, 0.0, 0.0, pkt_len, log_line
                            )))
                            if len(envios_lote) > 1 and i_e < len(envios_lote) - 1:
                                time.sleep(0.002)
                    if rol == "LOCAL":
                        for _ in range(len(envios_lote)):
                            try:
                                _recibir_local_uno()
                            except socket.timeout:
                                pass

                for idx, bloque in enumerate(bloques):
                    if self.f5_detener_flag:
                        break

                    seq = idx + 1

                    if modo == "AM":
                        bloque_mod, offset_am_tx = modular_am_bloque(
                            bloque, fc=fc, ka=param, fs=FS, sample_offset=offset_am_tx
                        )
                    else:
                        bloque_mod, estado_fm = modular_fm_bloque(
                            bloque, fc=fc, kf=param, fs=FS, estado=estado_fm
                        )

                    if usar_mascara and self.mascara is not None:
                        bloque_tx = aplicar_mascara(bloque_mod, self.mascara, n_seq=idx, bloque=tam_bloque)
                    else:
                        bloque_tx = bloque_mod

                    paquetes_modulados.append(bloque_tx)
                    payload = serializar_bloque(bloque_tx)

                    if seq in seqs_perdidas:
                        if rol == "LOCAL":
                            time.sleep(0.001)
                        elif sim_jitter:
                            time.sleep(0.002)
                        else:
                            time.sleep(0.010)
                        continue

                    if sim_jitter:
                        t_tx = time.time()
                        time.sleep(random.uniform(0.014, 0.032) if random.random() < 0.25 else 0.001)
                    else:
                        if rol == "EMISOR":
                            time.sleep(0.010)
                        else:
                            time.sleep(0.002)
                        t_tx = time.time()

                    datagrama = struct.pack(
                        HDR_FMT, b"SDR5", seq, total_bloques, t_tx, m_code, fc, param, len(payload)
                    ) + payload

                    if sim_desorden:
                        buf_desorden.append((datagrama, seq, len(datagrama)))
                        if len(buf_desorden) == 6:
                            envios = [buf_desorden[p] for p in (3, 0, 5, 1, 4, 2)]
                            buf_desorden.clear()
                        else:
                            envios = []
                    else:
                        envios = [(datagrama, seq, len(datagrama))]

                    if envios:
                        _emitir_envios(envios)

                if buf_desorden and not self.f5_detener_flag:
                    rest = list(reversed(buf_desorden)) if len(buf_desorden) >= 2 else buf_desorden
                    _emitir_envios(rest)

                # Enviar marcador de fin en modo EMISOR
                if rol == "EMISOR" and not self.f5_detener_flag:
                    eof_pkt = struct.pack(HDR_FMT, b"SDR5", 0, total_bloques, time.time(), 99, fc, param, 0)
                    for _ in range(3):
                        sock_tx.sendto(eof_pkt, (ip_dest, puerto))
                        time.sleep(0.02)
                    self.f5_ultimo_con_mascara = usar_mascara
                    self.f5_audio_modulado = np.concatenate(paquetes_modulados) if paquetes_modulados else None
                    self.cola_eventos.put(("F5_TX_FIN", (total_bloques, ip_dest, puerto)))
                    return

            elif rol == "RECEPTOR":
                ultimo_paquete_t = None
                total_esp_rx = total_bloques
                modo_rx = modo
                con_mask_rx = False
                snr_canal_rx = None
                fc_rx = fc
                param_rx = param

                while not self.f5_detener_flag:
                    try:
                        data, addr = sock_rx.recvfrom(4096)
                        if len(data) < HDR_SIZE:
                            continue
                        mag, s_num, t_tot, ts, mc, f_c, p_val, pay_len = struct.unpack(HDR_FMT, data[:HDR_SIZE])
                        if mag != b"SDR5":
                            continue
                        if mc == 99:
                            # Fin de transmisión
                            break

                        t_rx = time.time()
                        es_reordenado = s_num < max_seq_visto
                        max_seq_visto = max(max_seq_visto, s_num)
                        if s_num < t_tot:
                            bloque_f5 = max(1, pay_len // 2)
                        modo_rx, con_mask_pkt, snr_pkt, prot_pkt, m_rx_raw, m_rx = _decodificar_bloque_sdr5(
                            data[HDR_SIZE:HDR_SIZE + pay_len], mc, s_num, self.mascara, bloque_f5,
                            usar_prot=usar_prot_cfg, idx_llegada=len(bloques_llegada)
                        )
                        con_mask_rx = con_mask_pkt
                        prot_activa_rx = prot_pkt
                        if snr_pkt is not None:
                            snr_canal_rx = snr_pkt
                        fc_rx = f_c
                        param_rx = p_val
                        total_esp_rx = t_tot
                        modo_lbl = f"{modo_rx}+Mask" if con_mask_pkt else modo_rx

                        if ultimo_paquete_t is None:
                            self.cola_eventos.put(("F5_LOG", (f"[RX] ¡Recibiendo flujo {modo_lbl} desde {addr[0]}:{addr[1]}!",)))
                        ultimo_paquete_t = t_rx

                        retardo_ms = max(0.02, abs(t_rx - ts) * 1000.0)
                        if retardo_ms > 5000:
                            retardo_ms = 1.5  # relojes no sincronizados entre PCs
                        if prev_rx > 0 and ts > 0:
                            d = abs((t_rx - prev_rx) - (ts - prev_tx))
                            jitter += (d - jitter) / 16.0
                        prev_rx = t_rx
                        prev_tx = ts
                        jit_ms = jitter * 1000.0
                        tele_seqs.append(s_num)
                        tele_ret.append(retardo_ms)
                        tele_jit.append(jit_ms)
                        if es_reordenado:
                            reordenados += 1
                            seqs_reordenados.append((s_num, retardo_ms))

                        bloques_llegada.append(m_rx)
                        bloques_raw_rx[s_num] = m_rx_raw
                        bloques_recibidos[s_num] = m_rx
                        n_rx = len(bloques_recibidos)
                        log_line = (n_rx == 1) or (n_rx % 25 == 0) or (s_num == total_esp_rx)
                        self.cola_eventos.put(("F5_PAQUETE", (
                            s_num, total_esp_rx, modo_lbl, retardo_ms, jit_ms, len(data), log_line
                        )))
                    except socket.timeout:
                        if ultimo_paquete_t is not None and (time.time() - ultimo_paquete_t) > 1.8:
                            break
                        continue

                modo = modo_rx
                fc = fc_rx
                param = param_rx

            if self.f5_detener_flag:
                self.cola_eventos.put(("F5_CANCEL", ()))
                return

            if bloques_recibidos:
                seq_min = min(bloques_recibidos.keys())
                total_hdr = total_bloques if rol in ("LOCAL", "EMISOR") else total_esp_rx
                seq_max = max(max(bloques_recibidos.keys()), total_hdr)
                total_esp = seq_max - seq_min + 1
                if prot_activa_rx:
                    señal_mod_partes = []
                    for s in range(seq_min, seq_max + 1):
                        if s in bloques_recibidos:
                            b_rx = bloques_recibidos[s]
                        else:
                            # PLC sobre la señal modulada recibida (repetición atenuada del último bloque)
                            b_rx = señal_mod_partes[-1] * 0.5 if señal_mod_partes else np.zeros(bloque_f5, dtype=np.float32)
                        señal_mod_partes.append(b_rx)
                    señal_modulada_rx = np.concatenate(señal_mod_partes)
                else:
                    señal_modulada_rx = np.concatenate(bloques_llegada)

                if bloques_raw_rx:
                    señal_modulada = np.concatenate([bloques_raw_rx[s] for s in sorted(bloques_raw_rx.keys())])
                else:
                    señal_modulada = np.concatenate(paquetes_modulados)

                # Demodulación continua del flujo reensamblado (evita clics y siseos en bordes de bloque)
                if modo == "AM":
                    audio_recuperado, _ = demodular_am_bloque(
                        señal_modulada_rx, fc=fc, ka=param, fs=FS, sample_offset=0
                    )
                else:
                    audio_recuperado = _demodular_f5_fm(
                        señal_modulada_rx, fc=fc, kf=param, fs=FS
                    )

                snr_info = calcular_snr(self.voz, audio_recuperado)

                seqs_perdidos = [s for s in range(seq_min, seq_max + 1) if s not in bloques_recibidos]
                metricas = {
                    "modo": modo,
                    "con_mascara": con_mask_rx,
                    "snr_canal_db": snr_canal_rx,
                    "reordenados": reordenados,
                    "proteccion": prot_activa_rx,
                    "seq_min": seq_min,
                    "seq_max": seq_max,
                    "tele_seqs": tele_seqs,
                    "tele_ret": tele_ret,
                    "tele_jit": tele_jit,
                    "seqs_perdidos": seqs_perdidos,
                    "seqs_reordenados": seqs_reordenados,
                    "esperados": total_esp,
                    "recibidos": len(bloques_recibidos),
                    "perdidos": total_esp - len(bloques_recibidos),
                    "jitter_ms": jitter * 1000.0,
                    "snr_db": snr_info["SNR_dB"]
                }
                self.cola_eventos.put(("F5_FIN", (señal_modulada, audio_recuperado, metricas)))
            else:
                self.cola_eventos.put(("F5_CANCEL", ()))

        except Exception as e:
            self.cola_eventos.put(("F5_ERROR", (f"{type(e).__name__}: {e}",)))
        finally:
            if sock_tx is not None:
                try:
                    sock_tx.close()
                except Exception:
                    pass
            if sock_rx is not None:
                try:
                    sock_rx.close()
                except Exception:
                    pass

    def _notificar_f5_paquete(self, num_pkt, total_pkts, modo, retardo_ms, jitter_ms, tam_bytes, log_line):
        pct = min(100.0, (num_pkt / max(1, total_pkts)) * 100)
        self.f5_prog["value"] = pct

        self.f5_hist_seqs.append(num_pkt)
        self.f5_hist_latencia.append(retardo_ms)
        self.f5_hist_jitter.append(jitter_ms)

        if log_line:
            msg = f"[{modo}] #{num_pkt:03d}/{total_pkts} | {tam_bytes}B | Ret:{retardo_ms:.2f}ms | Jit:{jitter_ms:.2f}ms\n"
            self.f5_terminal.config(state=tk.NORMAL)
            self.f5_terminal.insert(tk.END, msg)
            self.f5_terminal.see(tk.END)
            self.f5_terminal.config(state=tk.DISABLED)

            self.lbl_f5_kpi_modo.config(text=modo, fg=COLOR_FM if modo.startswith("FM") else COLOR_AM)
            self.lbl_f5_kpi_pkts.config(text=f"{len(self.f5_hist_seqs)}/{total_pkts}")
            self.lbl_f5_kpi_perd.config(text="0.0%", fg=COLOR_REC)
            self.lbl_f5_kpi_jit.config(text=f"{jitter_ms:.2f} ms")

    def _finalizar_f5(self, señal_modulada, audio_recuperado, metricas):
        con_mask = bool(metricas.get("con_mascara", False))
        snr_canal_db = metricas.get("snr_canal_db", None)
        reordenados = int(metricas.get("reordenados", 0))
        prot_on = bool(metricas.get("proteccion", True))
        self.f5_ultimo_con_mascara = con_mask
        self.f5_en_curso = False
        self.btn_f5_iniciar.config(state=tk.NORMAL)
        self.btn_f5_detener.config(state=tk.DISABLED)
        self.btn_f5_play_mod.config(
            text="▶ 2. En red (Espía)" if con_mask else "▶ 2. En red",
            state=tk.NORMAL
        )
        self.btn_f5_play_rec.config(state=tk.NORMAL)

        self.f5_audio_modulado = señal_modulada
        self.f5_audio_recuperado = audio_recuperado

        modo = metricas.get("modo", self.f5_modo.get().upper())
        perd = metricas["perdidos"]
        snr_db = metricas["snr_db"]

        self.lbl_f5_kpi_pkts.config(text=f"{metricas['recibidos']}/{metricas['esperados']}")
        self.lbl_f5_kpi_perd.config(
            text=f"{perd} ({perd/metricas['esperados']*100:.1f}%)" if perd > 0 else "0.0%",
            fg="#475569" if perd > 0 else COLOR_REC
        )
        self.lbl_f5_kpi_jit.config(text=f"{metricas['jitter_ms']:.2f} ms")
        self.lbl_f5_kpi_snr.config(text=f"{snr_db:+.1f} dB", fg=COLOR_REC if snr_db > 5 else "#475569")

        detalles = []
        if con_mask:
            detalles.append("Máscara")
        if snr_canal_db is not None:
            detalles.append(f"Ruido {snr_canal_db:.0f} dB")
        if not prot_on:
            detalles.append("Sin Seq/PLC")
        if reordenados > 0:
            detalles.append(f"{'Sin reordenar' if not prot_on else 'Reordenados'}: {reordenados}")
        etq_ok = f" ({', '.join(detalles)})" if detalles else ""
        self.f5_terminal.config(state=tk.NORMAL)
        self.f5_terminal.insert(
            tk.END,
            f"[F5-ÉXITO] {metricas['recibidos']}/{metricas['esperados']} bloq{etq_ok} | Jit:{metricas['jitter_ms']:.2f}ms | SNR:{snr_db:+.1f} dB\n"
        )
        self.f5_terminal.see(tk.END)
        self.f5_terminal.config(state=tk.DISABLED)

        self.f5_ultimas_metricas = metricas
        self._dibujar_graficas_f5()

    def _dibujar_graficas_f5(self):
        if self.f5_ultimas_metricas is None or self.f5_audio_recuperado is None:
            return
        metricas = self.f5_ultimas_metricas
        audio_recuperado = self.f5_audio_recuperado
        con_mask = bool(metricas.get("con_mascara", False))
        snr_canal_db = metricas.get("snr_canal_db", None)
        reordenados = int(metricas.get("reordenados", 0))
        prot_on = bool(metricas.get("proteccion", True))
        modo = metricas.get("modo", self.f5_modo.get().upper())
        perd = metricas["perdidos"]
        snr_db = metricas["snr_db"]

        # Actualizar gráficas (Opción A: Voz recuperada + Telemetría de red UDP por Seq)
        self.fig_f5.clf()
        ax1 = self.fig_f5.add_subplot(2, 1, 1)
        ax2 = self.fig_f5.add_subplot(2, 1, 2)

        for ax in (ax1, ax2):
            self._estilizar_eje(ax)
            ax.tick_params(colors=TEXT_MUTED, labelsize=8)
            for spine in ax.spines.values():
                spine.set_color("#E2E8F0")
            ax.grid(True, color="#E2E8F0", linestyle="--", alpha=0.7)

        etq_canal = []
        if con_mask:
            etq_canal.append("Máscara")
        if snr_canal_db is not None:
            etq_canal.append(f"Ruido {snr_canal_db:.0f} dB")
        if not prot_on:
            etq_canal.append("Sin Seq/PLC")
        suf_sig = f" ({' + '.join(etq_canal)})" if etq_canal else ""
        lbl_rec = f"Voz {modo} Recuperada (SNR {snr_db:+.1f} dB)"

        # 1. Comparativa temporal (Audio completo o Zoom 40 ms)
        if self.f5_vista_onda.get() == "Audio completo":
            t_orig_s, y_orig_s = _envolver_onda_completa(self.voz, FS)
            t_rec_s, y_rec_s = _envolver_onda_completa(audio_recuperado, FS)
            ax1.plot(t_orig_s, y_orig_s, color=COLOR_VOZ, alpha=0.50, lw=1.0, label="Voz Original")
            ax1.plot(t_rec_s, y_rec_s, color=COLOR_REC if prot_on else COLOR_ALERT,
                     alpha=0.82, lw=0.85, label=lbl_rec)
            ax1.set_xlim(0, max(len(self.voz), len(audio_recuperado)) / FS)
            ax1.set_title(f"1. Forma de Onda (Audio completo): Original vs {modo} Recuperada{suf_sig}",
                          fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5)
            ax1.set_xlabel("Tiempo (s)", color=TEXT_MUTED, fontsize=8)
        else:
            i0, i1 = self._get_f5_voiced_slice()
            t_ms = (np.arange(i0, i1) / FS) * 1000
            ax1.plot(t_ms, self.voz[i0:i1], color=COLOR_VOZ, alpha=0.50, lw=1.7, label="Voz Original")
            i1_rec = min(i1, len(audio_recuperado))
            if i1_rec > i0:
                t_rec_ms = (np.arange(i0, i1_rec) / FS) * 1000
                ax1.plot(t_rec_ms, audio_recuperado[i0:i1_rec],
                         color=COLOR_REC if prot_on else COLOR_ALERT, lw=1.15, label=lbl_rec)
            else:
                ax1.plot([], [], color=COLOR_REC if prot_on else COLOR_ALERT, lw=1.15, label=lbl_rec)
            ax1.set_title(f"1. Forma de Onda (Zoom 40 ms): Original vs {modo} Recuperada{suf_sig}",
                          fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5)
            ax1.set_xlabel("Tiempo (ms)", color=TEXT_MUTED, fontsize=8)

        ax1.set_ylabel("Amplitud", color=TEXT_MUTED, fontsize=8)
        ax1.set_ylim(-1.15, 1.15)
        ax1.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD,
                   labelcolor=TEXT_WHITE, fontsize=7.5, framealpha=0.92)

        # 2. Telemetría de Red UDP por Seq (Retardo, Jitter, Pérdidas y Reordenados)
        tele_seqs = metricas.get("tele_seqs", [])
        tele_ret = metricas.get("tele_ret", [])
        tele_jit = metricas.get("tele_jit", [])
        seqs_perdidos = metricas.get("seqs_perdidos", [])
        seqs_reordenados = metricas.get("seqs_reordenados", [])
        seq_min = int(metricas.get("seq_min", 1))
        seq_max = int(metricas.get("seq_max", max(tele_seqs or [1])))

        if tele_seqs:
            idx_ord = np.argsort(tele_seqs)
            xs = np.asarray(tele_seqs)[idx_ord]
            ys_ret = np.asarray(tele_ret)[idx_ord]
            ys_jit = np.asarray(tele_jit)[idx_ord]
            ax2.plot(xs, ys_ret, color="#64748B", lw=0.85, alpha=0.6, marker=".", markersize=2.5, label="Retardo (ms)")
            ax2.plot(xs, ys_jit, color=ACCENT, lw=1.6, label="Jitter RFC 3550 (ms)")
            max_val = max(float(np.max(ys_ret)), float(np.max(ys_jit)))
        else:
            max_val = 1.0

        y_top = max(5.0, max_val * 1.48)
        ax2.set_xlim(seq_min, max(seq_max, seq_min + 1))
        ax2.set_ylim(0, y_top)

        if seqs_perdidos:
            lbl_perd = f"Perdidos / PLC ({len(seqs_perdidos)})" if prot_on else f"Perdidos sin PLC ({len(seqs_perdidos)})"
            ax2.vlines(seqs_perdidos, 0, y_top * 0.72, colors=COLOR_ALERT, alpha=0.35, lw=1.4)
            ax2.scatter(seqs_perdidos, [y_top * 0.72] * len(seqs_perdidos), color=COLOR_ALERT,
                        marker="x", s=28, linewidths=1.4, zorder=5, label=lbl_perd)

        if seqs_reordenados:
            lbl_reo = f"Reordenados por Seq ({len(seqs_reordenados)})" if prot_on else f"Desordenados SIN corregir ({len(seqs_reordenados)})"
            ax2.scatter([s for s, _ in seqs_reordenados], [r for _, r in seqs_reordenados],
                        color="#D97706", marker="D", s=20, zorder=6, label=lbl_reo)

        tit_red = "2. Telemetría de Red UDP" if prot_on else "2. Telemetría de Red UDP (SIN Seq/PLC)"
        lbl_reo_tit = "Reordenados" if prot_on else "Sin reordenar"
        ax2.set_title(
            f"{tit_red} — Jitter: {metricas['jitter_ms']:.2f} ms | Pérdidas: {perd} | {lbl_reo_tit}: {reordenados}",
            fontsize=9.5, fontweight="bold", color=TEXT_WHITE, pad=5
        )
        ax2.set_xlabel("Número de Secuencia del Paquete (Seq)", color=TEXT_MUTED, fontsize=8)
        ax2.set_ylabel("Milisegundos (ms)", color=TEXT_MUTED, fontsize=8)
        ax2.legend(loc="upper right", facecolor=BG_CARD, edgecolor=BORDER_CARD,
                   labelcolor=TEXT_WHITE, fontsize=7.5, framealpha=0.92)

        self.fig_f5.tight_layout(pad=1.1, h_pad=1.6)
        self.canvas_f5.draw()

    def _cancelar_f5(self):
        self.f5_en_curso = False
        self.btn_f5_iniciar.config(state=tk.NORMAL)
        self.btn_f5_detener.config(state=tk.DISABLED)
        self.f5_terminal.config(state=tk.NORMAL)
        self.f5_terminal.insert(tk.END, "[F5-DETENIDO] Proceso detenido.\n")
        self.f5_terminal.see(tk.END)
        self.f5_terminal.config(state=tk.DISABLED)

    def _reproducir_f5_orig(self):
        self.reproducir_audio(self.voz)

    def _reproducir_f5_mod(self):
        if self.f5_audio_modulado is not None:
            if self.f5_ultimo_con_mascara:
                self.reproducir_audio(self._preparar_audio_espia(self.f5_audio_modulado))
            else:
                self.reproducir_audio(self.f5_audio_modulado)

    def _reproducir_f5_rec(self):
        if self.f5_audio_recuperado is not None:
            self.reproducir_audio(self.f5_audio_recuperado)

    def _iniciar_grabacion_voz(self):
        if not AUDIO_OK:
            messagebox.showerror("Error de audio", "No se detectó sounddevice para grabar desde el micrófono.")
            return
        self.btn_grabar_voz.config(text="● Grabando (4s)...", state=tk.DISABLED)
        self.lbl_header_sub.config(text="● Micrófono activo — habla durante 4 segundos...", fg="#475569")
        threading.Thread(target=self._hilo_grabar_voz, daemon=True).start()

    def _hilo_grabar_voz(self):
        try:
            dur_s = 4.0
            grab = sd.rec(int(dur_s * FS), samplerate=FS, channels=1, dtype='float32')
            sd.wait()
            voz = grab.flatten().astype(np.float32)
            voz -= np.mean(voz)
            pico = np.max(np.abs(voz))
            if pico > 1e-4:
                voz = voz / pico * 0.95
            self.cola_eventos.put(("VOZ_GRABADA", (voz, "Grabación en vivo")))
        except Exception as e:
            self.cola_eventos.put(("VOZ_ERROR", (f"{type(e).__name__}: {e}",)))

    def _on_voz_actualizada(self, nueva_voz, origen):
        self.voz = nueva_voz
        self.am_mod = modular_am(self.voz)
        self.am_rec = demodular_am(self.am_mod)
        self.fm_mod = modular_fm(self.voz)
        self.fm_rec = demodular_fm(self.fm_mod)
        self.am_canal_ruido = simular_ruido_canal(self.am_mod, self.ruido_snr)
        self.am_rec_ruido = demodular_am(self.am_canal_ruido)
        self.fm_canal_ruido = simular_ruido_canal(self.fm_mod, self.ruido_snr)
        self.fm_rec_ruido = demodular_fm(self.fm_canal_ruido)

        dur_s = len(self.voz) / FS
        ruta_mascara = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mascara_musical.wav")
        self.mascara = cargar_mascara_musical(duracion_s=max(12.0, dur_s + 2.0), fs=FS, ruta_wav=ruta_mascara)

        self.btn_grabar_voz.config(text="● Grabar voz (4s)", state=tk.NORMAL)
        self.lbl_header_sub.config(
            text=f"Audio activo: {origen} ({dur_s:.1f} s a 48 kHz) — Listo para modular y enviar por UDP",
            fg=COLOR_REC if "Grabación" in origen else TEXT_SEC
        )
        if hasattr(self, "lbl_launcher_audio"):
            self.lbl_launcher_audio.config(
                text=f"● Audio listo: {origen} ({dur_s:.1f} s)",
                fg=COLOR_REC
            )
            self.btn_entrar_lab.config(state=tk.NORMAL)
        self._preparar_estego()
        if hasattr(self, "fig_red"):
            self._estego_graficar_suma()
        self.f5_ultimas_metricas = None
        self._plot_f5_inicial()

    def _on_voz_error(self, err):
        self.btn_grabar_voz.config(text="● Grabar voz (4s)", state=tk.NORMAL)
        self.lbl_header_sub.config(text=f"Error de micrófono: {err}", fg="#DC2626")

    def _restaurar_voz_original(self):
        voz = cargar_audio_voz()
        self._on_voz_actualizada(voz, "audio_original.wav")

    # ────────────────────────────────────────────────────────────
    # PESTAÑA 4: ARQUITECTURA DE RED Y PROTOCOLO PROPIO (VISUAL)
    # ────────────────────────────────────────────────────────────
    def _crear_tab_protocolo(self):
        sb = ttk.Scrollbar(self.tab_proto, orient=tk.VERTICAL)
        sc_canvas = tk.Canvas(self.tab_proto, bg=BG_DARK, highlightthickness=0, bd=0, yscrollcommand=sb.set)
        sb.configure(command=sc_canvas.yview)
        sc_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        cont = tk.Frame(sc_canvas, bg=BG_DARK, padx=28, pady=20)
        win = sc_canvas.create_window((0, 0), window=cont, anchor="nw")
        self._conectar_scroll_canvas(self.tab_proto, sc_canvas, sb, cont, win)

        self.proto_capa_sel = tk.StringVar(value="CAPA4")

        tk.Label(
            cont, text="Arquitectura de Red y Protocolo Propio (Pila TCP/IP)",
            font=("Segoe UI", 16, "bold"), fg=TEXT_WHITE, bg=BG_DARK
        ).pack(anchor="w", pady=(2, 16))

        # Layout 2 columnas amplias: Izquierda Pila TCP/IP (vertical), Derecha Explicación Técnica
        f_main = tk.Frame(cont, bg=BG_DARK)
        f_main.pack(fill=tk.BOTH, expand=True)
        f_main.grid_columnconfigure(0, minsize=480, weight=2)
        f_main.grid_columnconfigure(1, weight=3)

        f_izq = tk.Frame(f_main, bg=BG_DARK)
        f_izq.grid(row=0, column=0, sticky="nsew", padx=(0, 22))

        c_pila = self._crear_tarjeta(
            f_izq, "Pila de Protocolos (Encapsulación)", acento=ACCENT,
            pady=0, title_size=11, inner_pad=(18, 16), hdr_pady=12
        )

        capas_pila = [
            ("CAPA4", "Capa 4 · Aplicación", "1.055 B", "#4F46E5", [
                ("SDR5: 31 B", "#4F46E5"), ("Audio int16: 1.024 B", "#059669"),
            ]),
            ("CAPA3", "Capa 3 · Transporte (UDP)", "1.063 B", "#059669", [
                ("UDP: 8 B", "#475569"), ("SDR5: 31 B", "#4F46E5"), ("Audio: 1.024 B", "#059669"),
            ]),
            ("CAPA2", "Capa 2 · Red (IPv4)", "1.083 B", "#475569", [
                ("IP: 20 B", "#64748B"), ("UDP: 8 B", "#475569"), ("SDR5: 31 B", "#4F46E5"), ("Audio: 1.024 B", "#059669"),
            ]),
            ("CAPA1", "Capa 1 · Enlace y Física", "MTU 1.500 B", "#0F172A", [
                ("20B", "#64748B"), ("8B", "#475569"), ("31B", "#4F46E5"), ("1.024 B", "#059669"), ("+417 B libre", "#0F172A"),
            ]),
        ]
        self.proto_pila_items = {}
        for idx, (cid, tit, total_txt, col, bloques_bar) in enumerate(capas_pila):
            row_f = tk.Frame(c_pila, bg=BG_INNER, highlightbackground=BORDER_CARD,
                             highlightthickness=1, padx=14, pady=16, cursor="hand2")
            row_f.pack(fill=tk.X)

            bar = tk.Frame(row_f, bg=col, width=6)
            bar.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 12))

            txt_f = tk.Frame(row_f, bg=BG_INNER, cursor="hand2")
            txt_f.pack(side=tk.LEFT, fill=tk.X, expand=True)

            top_f = tk.Frame(txt_f, bg=BG_INNER, cursor="hand2")
            top_f.pack(fill=tk.X)
            lbl_t = tk.Label(top_f, text=tit, font=("Segoe UI", 11, "bold"), fg=TEXT_WHITE, bg=BG_INNER, cursor="hand2")
            lbl_t.pack(side=tk.LEFT)
            lbl_tot = tk.Label(top_f, text=total_txt, font=("Consolas", 10, "bold"),
                               fg=col, bg=BG_CARD, padx=8, pady=2, cursor="hand2")
            lbl_tot.pack(side=tk.RIGHT)

            bar_f = tk.Frame(txt_f, bg=BG_INNER, cursor="hand2")
            bar_f.pack(fill=tk.X, pady=(9, 0))
            click_widgets = [row_f, bar, txt_f, top_f, lbl_t, lbl_tot, bar_f]
            for b_txt, b_col in bloques_bar:
                pill = tk.Label(bar_f, text=b_txt, font=("Consolas", 9, "bold"),
                                fg="white", bg=b_col, padx=7, pady=4, cursor="hand2")
                pill.pack(side=tk.LEFT, padx=(0, 5))
                click_widgets.append(pill)

            self.proto_pila_items[cid] = (row_f, txt_f, top_f, bar_f, lbl_t, col)
            for w_click in click_widgets:
                w_click.bind("<Button-1>", lambda e, c=cid: self._mostrar_capa_proto(c))

            if idx < len(capas_pila) - 1:
                tk.Label(c_pila, text="⬇", font=("Segoe UI", 13, "bold"),
                         fg=TEXT_MUTED, bg=BG_CARD).pack(pady=6)

        # Columna Derecha: Panel de Explicación Técnica
        self.f_capa_contenido = tk.Frame(f_main, bg=BG_DARK)
        self.f_capa_contenido.grid(row=0, column=1, sticky="nsew")

        # Seleccionar por defecto Capa 4 · Aplicación
        self._mostrar_capa_proto("CAPA4")

    def _mostrar_capa_proto(self, capa_id: str):
        self.proto_capa_sel.set(capa_id)
        for cid, (row_f, txt_f, top_f, bar_f, lbl_t, col) in self.proto_pila_items.items():
            activo = (cid == capa_id)
            bg_box = "#EEF2FF" if activo else BG_INNER
            row_f.config(
                bg=bg_box,
                highlightbackground=col if activo else BORDER_CARD,
                highlightthickness=2 if activo else 1
            )
            txt_f.config(bg=bg_box)
            top_f.config(bg=bg_box)
            bar_f.config(bg=bg_box)
            lbl_t.config(bg=bg_box, fg=col if activo else TEXT_WHITE)

        for w in self.f_capa_contenido.winfo_children():
            w.destroy()

        if capa_id == "CAPA4":
            self._render_capa_aplicacion(self.f_capa_contenido)
        elif capa_id == "CAPA3":
            self._render_capa_transporte(self.f_capa_contenido)
        elif capa_id == "CAPA2":
            self._render_capa_red(self.f_capa_contenido)
        else:
            self._render_capa_enlace_fisica(self.f_capa_contenido)

    def _render_capa_aplicacion(self, parent):
        # Bloque 1: Optimización de carga
        c_opt = self._crear_tarjeta(
            parent, "Capa 4 · Aplicación — Optimización de carga", acento=COLOR_REC,
            pady=0, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        f_flujo = tk.Frame(c_opt, bg=BG_CARD)
        f_flujo.pack(fill=tk.X, pady=(2, 12))
        for idx, (tit_b, sub_b, col_b) in enumerate([
            ("Voz float32", "512 muestras · 2.048 B", "#0F172A"),
            ("Cuantización int16", "512 muestras · 1.024 B", "#059669"),
            ("Ahorro 50% BW", "~768 kbps sin pérdida audible", "#4F46E5"),
        ]):
            box = tk.Frame(f_flujo, bg=BG_INNER, highlightbackground=col_b, highlightthickness=1.5, padx=14, pady=12)
            box.pack(side=tk.LEFT, fill=tk.X, expand=True)
            tk.Label(box, text=tit_b, font=("Segoe UI", 11, "bold"), fg=col_b, bg=BG_INNER).pack(anchor="w")
            tk.Label(box, text=sub_b, font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_INNER).pack(anchor="w", pady=(2, 0))
            if idx < 2:
                tk.Label(f_flujo, text=" ➔ ", font=("Segoe UI", 13, "bold"), fg=ACCENT, bg=BG_CARD).pack(side=tk.LEFT, padx=4)

        lbl_opt = tk.Label(
            c_opt,
            text="Conversión float32 ➔ int16 (512 muestras = 1.024 B), reduciendo el ancho de banda al 50% (~768 kbps) sin pérdida audible.",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_opt.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_opt)

        # Bloque 2: Cabecera binaria (struct.pack Big-Endian '!')
        c_hdr = self._crear_tarjeta(
            parent, "Cabecera binaria (struct.pack Big-Endian '!') — 31 B", acento=ACCENT,
            pady=14, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        campos = [
            ("Magic", "4 B", "#4F46E5",
             "'SDR5' / 'SDR1' / 'SDRM'. Filtra y descarta tráfico ajeno al instante."),
            ("Seq", "4 B", "#4338CA",
             "Número de bloque (1, 2, 3...) para reordenación y detección de pérdidas."),
            ("Timestamp", "8 B", "#475569",
             "Marca temporal (double) para cálculo de retardo y jitter."),
            ("Config & Flags", "15 B", "#059669",
             "Autoconfiguración Zero-Config (AM/FM, fc, ka/kf, flag mask de esteganografía y m_code=99 fin de emisión)."),
        ]
        f_grid = tk.Frame(c_hdr, bg=BG_CARD)
        f_grid.pack(fill=tk.BOTH, expand=True, pady=(4, 2))
        f_grid.grid_columnconfigure(0, weight=1, uniform="h2")
        f_grid.grid_columnconfigure(1, weight=1, uniform="h2")

        for idx, (nombre, tam, col, desc) in enumerate(campos):
            r, c_col = divmod(idx, 2)
            cell = tk.Frame(f_grid, bg=BG_INNER, highlightbackground=BORDER_CARD, highlightthickness=1, padx=14, pady=12)
            pad_x = (0, 7) if c_col == 0 else (7, 0)
            cell.grid(row=r, column=c_col, sticky="nsew", padx=pad_x, pady=(0, 12))

            top = tk.Frame(cell, bg=BG_INNER)
            top.pack(fill=tk.X)
            tk.Label(top, text=nombre, font=("Segoe UI", 11, "bold"), fg=col, bg=BG_INNER).pack(side=tk.LEFT)
            tk.Label(top, text=tam, font=("Consolas", 10, "bold"), fg="white", bg=col, padx=8, pady=2).pack(side=tk.RIGHT)

            lbl_d = tk.Label(
                cell, text=desc, font=("Segoe UI", 10), fg=TEXT_WHITE, bg=BG_INNER, justify="left"
            )
            lbl_d.pack(anchor="w", fill=tk.X, pady=(8, 0))
            self._auto_wrap(lbl_d, pad=28, min_w=200)

    def _render_capa_transporte(self, parent):
        # 1. UDP vs TCP
        k1 = self._crear_tarjeta(
            parent, "Capa 3 · Transporte — UDP (SOCK_DGRAM) vs TCP", acento=COLOR_REC,
            pady=0, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        tk.Label(k1, text="● Baja latencia · Cero Head-of-Line Blocking", font=("Segoe UI", 11, "bold"),
                 fg=COLOR_REC, bg=BG_CARD).pack(anchor="w", pady=(0, 6))
        lbl_k1 = tk.Label(
            k1,
            text="Sin conexión ni esperas por ACK para evitar bloqueos por retransmisión (Head-of-Line Blocking) en voz en tiempo real.",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_k1.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_k1)

        # 2. Recuperación ante pérdidas (PLC) y Jitter
        k2 = self._crear_tarjeta(
            parent, "Recuperación ante pérdidas (PLC) y Jitter", acento=COLOR_AM,
            pady=14, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        f_plc = tk.Frame(k2, bg=BG_CARD)
        f_plc.pack(fill=tk.X, pady=(4, 12))
        for idx, (tit_b, sub_b, col_b) in enumerate([
            ("Bloque #14", "Recibido OK", COLOR_REC),
            ("Bloque #15 Perdido ➔ Repite #14 atenuado", "Packet Loss Concealment (PLC)", COLOR_AM),
            ("Bloque #16", "Recibido OK", COLOR_REC),
        ]):
            b = tk.Frame(f_plc, bg=BG_INNER, highlightbackground=col_b, highlightthickness=1.5, padx=14, pady=12)
            b.pack(side=tk.LEFT, fill=tk.X, expand=True)
            tk.Label(b, text=tit_b, font=("Consolas", 10, "bold"), fg=col_b, bg=BG_INNER).pack(anchor="w")
            tk.Label(b, text=sub_b, font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_INNER).pack(anchor="w", pady=(2, 0))
            if idx < 2:
                tk.Label(f_plc, text=" ➔ ", font=("Segoe UI", 13, "bold"), fg=ACCENT, bg=BG_CARD).pack(side=tk.LEFT, padx=4)

        lbl_k2 = tk.Label(
            k2,
            text="● Cálculo continuo de Jitter (RFC 3550) en ms a partir de las marcas temporales.",
            font=("Segoe UI", 11, "bold"), fg=TEXT_WHITE, bg=BG_CARD, justify="left"
        )
        lbl_k2.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_k2)

        # 3. Control de Flujo
        k3 = self._crear_tarjeta(
            parent, "Control de Flujo y Socket", acento=ACCENT,
            pady=0, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        tk.Label(k3, text="● Pacing: 10 ms/paquete   |   SO_RCVBUF = 1 MB", font=("Segoe UI", 11, "bold"),
                 fg=ACCENT, bg=BG_CARD).pack(anchor="w", pady=(0, 6))
        lbl_k3 = tk.Label(
            k3,
            text="Pacing de 10 ms/paquete (evita ráfagas en Wi-Fi/Tailscale) + búfer de recepción ampliado (SO_RCVBUF = 1 MB).",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_k3.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_k3)

    def _render_capa_red(self, parent):
        # 1. Direccionamiento PC a PC
        b1 = self._crear_tarjeta(
            parent, "Capa 2 · Red — Direccionamiento PC a PC (IPv4)", acento=ACCENT,
            pady=0, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        pill1 = tk.Frame(b1, bg=BG_INNER, padx=16, pady=14)
        pill1.pack(fill=tk.X, pady=(2, 12))
        tk.Label(pill1, text=f"IP Real Detectada: {self.ip_local}  (obtener_ip_local)", font=("Segoe UI", 11, "bold"),
                 fg=COLOR_REC, bg=BG_INNER).pack(anchor="w")
        tk.Label(pill1, text="Socket abierto en 0.0.0.0:5005 / 0.0.0.0:5018 (Wi-Fi / Tailscale)", font=("Consolas", 10, "bold"),
                 fg=ACCENT, bg=BG_INNER).pack(anchor="w", pady=(4, 0))

        lbl_b1 = tk.Label(
            b1,
            text="Detección automática de la IP real (obtener_ip_local(), filtrando adaptadores virtuales como VMware) y socket abierto en 0.0.0.0:5005 / 5018 para recibir por Wi-Fi o túnel Tailscale.",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_b1.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_b1)

        # 2. Paquetización sin Fragmentación
        b2 = self._crear_tarjeta(
            parent, "Paquetización sin Fragmentación IP", acento=COLOR_REC,
            pady=14, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        f_esq = tk.Frame(b2, bg=BG_INNER, padx=16, pady=14)
        f_esq.pack(fill=tk.X, pady=(2, 12))
        tk.Label(
            f_esq,
            text="[ Cabecera IP: 20 B ] + [ UDP: 8 B ] + [ SDR5: 31 B ] + [ Audio: 1.024 B ] = 1.083 B",
            font=("Consolas", 10, "bold"), fg=TEXT_WHITE, bg=BG_INNER
        ).pack(anchor="w")
        tk.Label(
            f_esq,
            text="● 1 bloque = 1 paquete (datagrama IP íntegro < 1.500 B MTU)",
            font=("Segoe UI", 11, "bold"), fg=COLOR_REC, bg=BG_INNER
        ).pack(anchor="w", pady=(6, 0))

        lbl_b2 = tk.Label(
            b2,
            text="Cada bloque de audio (1.083 B con cabecera IP de 20 B) viaja íntegro en un único datagrama IP (1 bloque = 1 paquete), evitando el reensamblado en destino.",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_b2.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_b2)

    def _render_capa_enlace_fisica(self, parent):
        # 1. Límite físico MTU (1.500 B)
        c_mtu = self._crear_tarjeta(
            parent, "Capa 1 · Enlace y Física — Límite físico MTU (1.500 B)", acento=COLOR_REC,
            pady=0, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        self.canvas_mtu = tk.Canvas(c_mtu, bg=BG_CARD, height=156, highlightthickness=0, bd=0)
        self.canvas_mtu.pack(fill=tk.X, pady=(4, 8))
        self.canvas_mtu.bind("<Configure>", lambda e: self._dibujar_barra_mtu())

        self.lbl_mtu_resumen = tk.Label(
            c_mtu,
            text="Encapsulación completa dentro de la trama Ethernet / Wi-Fi 802.11 (1.083 B totales) con 417 B de margen libre.",
            font=("Segoe UI", 10, "bold"), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        self.lbl_mtu_resumen.pack(anchor="w", fill=tk.X)
        self._auto_wrap(self.lbl_mtu_resumen)

        # 2. Capa Física SDR (Simulada en Software)
        c_sdr = self._crear_tarjeta(
            parent, "Capa Física SDR (Simulada en Software)", acento=COLOR_AM,
            pady=14, title_size=11, inner_pad=(22, 18), hdr_pady=12
        )
        f_phy_cards = tk.Frame(c_sdr, bg=BG_CARD)
        f_phy_cards.pack(fill=tk.X, pady=(2, 12))
        for idx, (tit_p, sub_p, col_p) in enumerate([
            ("Muestreo 48 kHz", "Criterio de Nyquist (fs > 2·fmax)", "#4F46E5"),
            ("Modulación Digital", "Portadora AM / FM analógica", COLOR_AM),
            ("Canal Simulado", "Inyección de ruido AWGN", "#475569"),
        ]):
            p_box = tk.Frame(f_phy_cards, bg=BG_INNER, highlightbackground=col_p, highlightthickness=1.5, padx=12, pady=10)
            p_box.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8) if idx < 2 else (0, 0))
            tk.Label(p_box, text=tit_p, font=("Segoe UI", 10, "bold"), fg=col_p, bg=BG_INNER).pack(anchor="w")
            tk.Label(p_box, text=sub_p, font=("Segoe UI", 9), fg=TEXT_SEC, bg=BG_INNER).pack(anchor="w", pady=(2, 0))

        tk.Label(c_sdr, text="● Muestreo 48 kHz (Nyquist fs > 2·fmax) · Modulación AM/FM · Canal AWGN",
                 font=("Segoe UI", 11, "bold"), fg=COLOR_AM, bg=BG_CARD).pack(anchor="w", pady=(0, 6))
        lbl_sdr = tk.Label(
            c_sdr,
            text="Todo el procesado previo de señal —muestreo a 48 kHz respetando el criterio de Nyquist (fs > 2·fmax), modulación/demodulación analógica AM y FM sobre portadora digital y canal AWGN— representa conceptualmente la Capa Física de radio transportada sobre la red IP.",
            font=("Segoe UI", 10), fg=TEXT_SEC, bg=BG_CARD, justify="left"
        )
        lbl_sdr.pack(anchor="w", fill=tk.X)
        self._auto_wrap(lbl_sdr)

    def _dibujar_barra_mtu(self):
        c = self.canvas_mtu
        c.delete("all")
        w = c.winfo_width()
        if w < 220:
            return

        hdr_sdr, pay_b = 31, 1024
        cab_total = 20 + 8 + hdr_sdr
        total = cab_total + pay_b
        max_escala = 1620.0
        pad_l, pad_r = 12, 16
        usable_w = w - pad_l - pad_r

        def x_de(b):
            return pad_l + (b / max_escala) * usable_w

        y1, y2 = 44, 100
        x_mtu = x_de(1500)
        c.create_rectangle(pad_l, y1, x_mtu, y2, fill=BG_INNER, outline=BORDER_CARD, width=1.5)

        # Etiquetas cortas (20B, 8B, 31B) con ancho mínimo secuencial sin solapamiento
        hdr_specs = [
            ("20B", "#64748B", 48),
            ("8B", "#475569", 42),
            ("31B", ACCENT, 52),
        ]
        x_cur = pad_l
        for txt, col, min_w in hdr_specs:
            xa = x_cur
            xb = xa + min_w
            c.create_rectangle(xa, y1, xb, y2, fill=col, outline=BG_CARD, width=2)
            c.create_text((xa + xb) / 2, (y1 + y2) / 2, text=txt,
                          font=("Segoe UI", 10, "bold"), fill="white")
            x_cur = xb

        c.create_line(pad_l, 32, x_cur, 32, fill=ACCENT, width=2)
        c.create_line(pad_l, 32, pad_l, 38, fill=ACCENT, width=2)
        c.create_line(x_cur, 32, x_cur, 38, fill=ACCENT, width=2)
        c.create_text((pad_l + x_cur) / 2, 18, text=f"Cabeceras: {cab_total} B",
                      font=("Segoe UI", 10, "bold"), fill=ACCENT)

        x_pay_end = max(x_cur + 220, x_de(total))
        x_pay_end = min(x_pay_end, x_mtu - 36)
        c.create_rectangle(x_cur, y1, x_pay_end, y2, fill=COLOR_REC, outline=BG_CARD, width=2)
        c.create_text((x_cur + x_pay_end) / 2, (y1 + y2) / 2,
                      text="1024B Audio",
                      font=("Segoe UI", 11, "bold"), fill="white")

        c.create_line(x_mtu, 22, x_mtu, 120, fill=COLOR_ALERT, width=2.5, dash=(5, 3))
        c.create_text(x_mtu - 6, 14, text="Límite MTU = 1.500 B", anchor="ne",
                      font=("Segoe UI", 10, "bold"), fill=COLOR_ALERT)
        c.create_text(x_pay_end, 122, text=f"Total: {total} B (Margen libre: 417 B)", anchor="e",
                      font=("Segoe UI", 10, "bold"), fill=COLOR_REC)

    def _configurar_toolbar(self, canvas, parent):
        # Barra de herramientas oculta para mantener estética limpia y moderna
        pass

    def reproducir_audio(self, sig):
        if not AUDIO_OK:
            return
        sd.stop()
        sd.play(sig, FS)

    def parar_audio(self):
        if AUDIO_OK:
            sd.stop()


if __name__ == "__main__":
    app = SDRModernApp()
    app.mainloop()
