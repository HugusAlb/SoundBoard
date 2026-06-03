import json
import os
import re
import subprocess
import sys
import threading
import tkinter as tk
from fractions import Fraction
from tkinter import filedialog, messagebox, ttk
from pathlib import Path
from queue import Queue, Empty

_IS_WINDOWS = sys.platform == "win32"

import numpy as np
import rtmidi
import sounddevice as sd
import soundfile as sf
from scipy import signal as sp_signal

MIDI_NOTE_ON_CH1  = 144
MIDI_NOTE_ON_CH10 = 153
MIXER_SR   = 44100
BLOCK_SIZE = 512
CONFIG_FILE   = Path.home() / ".soundboard" / "config.json"
SETTINGS_FILE = Path.home() / ".soundboard" / "settings.json"

sound_bank: dict[int, dict] = {}
playback_queue: Queue = Queue()
_flash_queue:   Queue = Queue()
master_volume: float = 1.0

cc_volume_master: tuple[int, int] | None = None
midi_learn_ativo: bool = False
midi_stop_all: tuple[int, int] | None = None
midi_learn_stop_ativo: bool = False
midi_porta_nome: str | None = None

joystick_cc001: int = 0
joystick_pitch_bend: int = 8192

DISCORD_SINK_NAME    = "sb_discord"
DISCORD_SOURCE_NAME  = "sb_discord_mic"
DISCORD_COMBINE_NAME = "sb_combine"
_discord_modulos: list[int] = []
_discord_ativo: bool = False
_discord_sink_real: str | None = None  # alto-falante real salvo ao ativar


# ── Persistência ──────────────────────────────────────────────────────────────

def carregar_config() -> None:
    if not CONFIG_FILE.exists():
        return
    with open(CONFIG_FILE, encoding="utf-8") as f:
        dados = json.load(f)
    sound_bank.clear()
    for chave, valor in dados.items():
        sound_bank[int(chave)] = valor


def salvar_config() -> None:
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in sound_bank.items()}, f, indent=2, ensure_ascii=False)


def carregar_settings() -> None:
    global cc_volume_master, midi_stop_all, midi_porta_nome
    if not SETTINGS_FILE.exists():
        return
    with open(SETTINGS_FILE, encoding="utf-8") as f:
        s = json.load(f)
    if s.get("cc_volume_master") is not None:
        cc_volume_master = tuple(s["cc_volume_master"])
    if s.get("midi_stop_all") is not None:
        midi_stop_all = tuple(s["midi_stop_all"])
    midi_porta_nome = s.get("midi_porta_nome")


def salvar_settings() -> None:
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
        json.dump({
            "cc_volume_master": list(cc_volume_master) if cc_volume_master else None,
            "midi_stop_all":    list(midi_stop_all)    if midi_stop_all    else None,
            "midi_porta_nome":  midi_porta_nome,
        }, f, indent=2)


# ── Engine de áudio (sounddevice) ─────────────────────────────────────────────

LFO_FREQ = 5.0  # Hz — velocidade do vibrato


class ActiveSound:
    __slots__ = ("audio", "base_vol", "pos")

    def __init__(self, audio: np.ndarray, base_vol: float) -> None:
        self.audio    = audio
        self.base_vol = base_vol
        self.pos      = 0.0


active_sounds: list[ActiveSound] = []
active_sounds_lock = threading.Lock()
_sd_stream: sd.OutputStream | None = None
_lfo_phase: float = 0.0  # fase acumulada do LFO (radianos)


def _audio_callback(outdata: np.ndarray, frames: int, _time, _status) -> None:
    global _lfo_phase
    mix = np.zeros((frames, 2), dtype=np.float32)

    pb          = joystick_pitch_bend
    base_rate   = (0.5 + pb / 8192.0 * 0.5) if pb <= 8192 else (1.0 + (pb - 8192) / 8191.0)
    lfo_depth   = joystick_cc001 / 127.0 * 0.08   # 0 = sem vibrato, 127 = ±8% de pitch
    lfo_inc     = 2.0 * np.pi * LFO_FREQ / MIXER_SR

    # Taxa instântanea por sample: base_rate modulada pelo LFO
    phases        = _lfo_phase + np.arange(frames, dtype=np.float64) * lfo_inc
    instant_rates = base_rate * (1.0 + lfo_depth * np.sin(phases))

    # Offsets de posição cumulativos dentro do bloco (começa em 0)
    t_out = np.empty(frames, dtype=np.float64)
    t_out[0] = 0.0
    t_out[1:] = np.cumsum(instant_rates[:-1])

    _lfo_phase = (phases[-1] + lfo_inc) % (2.0 * np.pi)

    with active_sounds_lock:
        for snd in active_sounds:
            src_pos = t_out + snd.pos
            max_idx = len(snd.audio) - 1
            valid   = src_pos <= max_idx

            if not valid.any():
                continue

            clamped = np.clip(src_pos, 0, max_idx)
            idx_lo  = clamped.astype(np.int64)
            idx_hi  = np.minimum(idx_lo + 1, max_idx)
            frac    = (clamped - idx_lo).astype(np.float32)

            chunk = np.zeros((frames, 2), dtype=np.float32)
            for ch in range(2):
                lo = snd.audio[idx_lo, ch]
                hi = snd.audio[idx_hi, ch]
                chunk[:, ch] = lo + frac * (hi - lo)
            chunk[~valid] = 0.0

            mix     += chunk * snd.base_vol
            snd.pos += np.sum(instant_rates)

        active_sounds[:] = [s for s in active_sounds if s.pos < len(s.audio)]

    outdata[:] = np.clip(mix * master_volume, -1.0, 1.0)


def iniciar_mixer(device=None) -> None:
    global _sd_stream
    _sd_stream = sd.OutputStream(
        samplerate=MIXER_SR, channels=2, dtype="float32",
        blocksize=BLOCK_SIZE, callback=_audio_callback,
        device=device,
    )
    _sd_stream.start()


def parar_mixer() -> None:
    global _sd_stream
    if _sd_stream:
        _sd_stream.stop()
        _sd_stream.close()
        _sd_stream = None


def parar_todos() -> None:
    with active_sounds_lock:
        active_sounds.clear()


# ── Carregamento e pré-processamento de áudio ─────────────────────────────────

def _ler_audio(arquivo: str) -> tuple[np.ndarray, int]:
    try:
        audio, sr = sf.read(arquivo, dtype="float32", always_2d=True)
    except Exception:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(arquivo).set_channels(2).set_sample_width(2)
        sr  = seg.frame_rate
        raw = np.frombuffer(seg.raw_data, dtype=np.int16).astype(np.float32) / 32768.0
        audio = raw.reshape(-1, 2)
    if audio.shape[1] == 1:
        audio = np.repeat(audio, 2, axis=1)
    return audio, sr


def _preparar_audio(arquivo: str) -> np.ndarray:
    """Carrega áudio e reamostras para MIXER_SR. Velocidade é controlada em tempo real no callback."""
    audio, sr = _ler_audio(arquivo)

    if sr != MIXER_SR:
        frac = Fraction(MIXER_SR, sr).limit_denominator(200)
        audio = np.stack(
            [sp_signal.resample_poly(audio[:, i], frac.numerator, frac.denominator) for i in range(2)],
            axis=1,
        )

    return np.ascontiguousarray(audio, dtype=np.float32)


# ── Reprodução ────────────────────────────────────────────────────────────────

def playback_worker() -> None:
    while True:
        try:
            arquivo, base_vol = playback_queue.get(timeout=0.5)
        except Empty:
            continue
        try:
            audio = _preparar_audio(arquivo)
            with active_sounds_lock:
                active_sounds.append(ActiveSound(audio, base_vol))
        except Exception as e:
            print(f"[ERRO] Falha ao carregar '{arquivo}': {e}")
        finally:
            playback_queue.task_done()


def tocar_nota(nota: int) -> None:
    entrada = sound_bank.get(nota)
    if entrada is None:
        return
    playback_queue.put((entrada["arquivo"], entrada["volume"]))
    _flash_queue.put(nota)


# ── MIDI ──────────────────────────────────────────────────────────────────────

midi_in: rtmidi.MidiIn | None = None


def midi_callback(message, _) -> None:
    global master_volume, cc_volume_master, midi_learn_ativo
    global midi_stop_all, midi_learn_stop_ativo
    global joystick_cc001, joystick_pitch_bend
    dados, _ = message
    if len(dados) < 3:
        return
    status, byte1, byte2 = dados[0], dados[1], dados[2]

    # Note On
    if status in (MIDI_NOTE_ON_CH1, MIDI_NOTE_ON_CH10) and byte2 > 0:
        if midi_learn_stop_ativo:
            midi_stop_all         = (status, byte1)
            midi_learn_stop_ativo = False
            salvar_settings()
            return
        if midi_stop_all and (status, byte1) == midi_stop_all:
            parar_todos()
            return
        tocar_nota(byte1)
        return

    # Pitch Bend — velocidade (trigger-time)
    if 0xE0 <= status <= 0xEF:
        joystick_pitch_bend = (byte2 << 7) | byte1
        return

    # Control Change
    if 0xB0 <= status <= 0xBF:
        if byte1 == 1:
            joystick_cc001 = byte2
        if midi_learn_stop_ativo:
            midi_stop_all         = (status, byte1)
            midi_learn_stop_ativo = False
            salvar_settings()
            return
        if midi_learn_ativo:
            cc_volume_master = (status, byte1)
            midi_learn_ativo = False
            salvar_settings()
            return
        if midi_stop_all and (status, byte1) == midi_stop_all:
            parar_todos()
            return
        if cc_volume_master and (status, byte1) == cc_volume_master:
            master_volume = byte2 / 127.0


def listar_portas_midi() -> list[str]:
    tmp   = rtmidi.MidiIn()
    portas = tmp.get_ports()
    del tmp
    return portas


def conectar_midi(indice: int) -> None:
    global midi_in, midi_porta_nome
    if midi_in:
        midi_in.close_port()
    midi_in = rtmidi.MidiIn()
    midi_in.open_port(indice)
    midi_in.set_callback(midi_callback)
    portas = listar_portas_midi()
    if indice < len(portas):
        midi_porta_nome = portas[indice]
    salvar_settings()


def _midi_nome_base(nome: str) -> str:
    """Remove o sufixo numérico ALSA (ex: ' 24:0') do nome da porta."""
    return re.sub(r'\s+\d+:\d+$', '', nome).strip()


def auto_conectar_midi() -> bool:
    if not midi_porta_nome:
        return False
    portas = listar_portas_midi()
    if midi_porta_nome in portas:
        conectar_midi(portas.index(midi_porta_nome))
        return True
    # Porta USB trocada: o número do cliente ALSA muda, mas o nome do dispositivo é o mesmo
    base = _midi_nome_base(midi_porta_nome)
    for i, p in enumerate(portas):
        if _midi_nome_base(p) == base:
            conectar_midi(i)
            return True
    return False


def desconectar_midi() -> None:
    global midi_in
    if midi_in:
        midi_in.close_port()
        midi_in = None


# ── Roteamento Discord (PulseAudio / PipeWire) ────────────────────────────────

def listar_fontes_audio() -> list[str]:
    try:
        saida = subprocess.check_output(["pactl", "list", "short", "sources"], text=True)
        return [
            pts[1]
            for linha in saida.strip().splitlines()
            if len(pts := linha.split("\t")) >= 2 and ".monitor" not in pts[1]
        ]
    except Exception:
        return []


def _pactl_load(args: list[str]) -> int | None:
    try:
        return int(subprocess.check_output(["pactl", "load-module"] + args, text=True).strip())
    except Exception:
        return None


def _pactl_unload(mod_id: int) -> None:
    try:
        subprocess.run(["pactl", "unload-module", str(mod_id)],
                       check=True, capture_output=True)
    except Exception:
        pass


def _encontrar_sink_input_processo() -> int | None:
    """Retorna o ID do sink-input PulseAudio do processo atual."""
    try:
        pid = str(os.getpid())
        saida = subprocess.check_output(["pactl", "list", "sink-inputs"], text=True)
        sid = None
        for linha in saida.splitlines():
            linha = linha.strip()
            if linha.startswith("Sink Input #"):
                sid = int(linha.split("#")[1])
            elif f'application.process.id = "{pid}"' in linha:
                return sid
    except Exception:
        pass
    return None


def _sink_padrao() -> str:
    try:
        return subprocess.check_output(["pactl", "get-default-sink"], text=True).strip()
    except Exception:
        return "@DEFAULT_SINK@"


def _mover_sink_input(sid: int, sink: str) -> None:
    try:
        subprocess.run(["pactl", "move-sink-input", str(sid), sink],
                       check=True, capture_output=True)
    except Exception:
        pass


def _encontrar_device_pulse() -> int | None:
    """Retorna o índice sounddevice do device 'pulse' (PulseAudio compat)."""
    for i, d in enumerate(sd.query_devices()):
        if d["name"] == "pulse" and d["max_output_channels"] > 0:
            return i
    return None


def desativar_roteamento_discord() -> None:
    global _discord_modulos, _discord_ativo, _discord_sink_real
    if not _discord_ativo:
        return
    sid = _encontrar_sink_input_processo()
    if sid is not None:
        _mover_sink_input(sid, _discord_sink_real or _sink_padrao())
    _discord_sink_real = None
    parar_mixer()
    iniciar_mixer()          # volta para ALSA default
    for mod_id in reversed(_discord_modulos):
        _pactl_unload(mod_id)
    _discord_modulos.clear()
    _discord_ativo = False


# ── Cores (dark theme) ────────────────────────────────────────────────────────

BG     = "#1e1e2e"
BG2    = "#2a2a3e"
PAD_N  = "#313244"
PAD_H  = "#45475a"
PAD_FL = "#a6e3a1"
FG     = "#cdd6f4"
FG_DIM = "#6c7086"
GREEN  = "#a6e3a1"
RED    = "#f38ba8"
ORANGE = "#fab387"
BAR_BG = "#181825"
BAR_FG = "#89b4fa"


# ── Diálogo: Adicionar Som ────────────────────────────────────────────────────

class DialogAdicionarSom(tk.Toplevel):
    def __init__(self, parent: tk.Misc) -> None:
        super().__init__(parent)
        self.title("Adicionar Som")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.grab_set()
        self.resultado: dict | None = None
        self._build()

    def _build(self) -> None:
        pad = {"padx": 10, "pady": 6}
        lk  = dict(bg=BG, fg=FG)
        ek  = dict(bg=PAD_N, fg=FG, insertbackground=FG, relief="flat")

        tk.Label(self, text="Nota MIDI (0–127):", **lk).grid(row=0, column=0, sticky="e", **pad)
        self._nota = tk.Spinbox(self, from_=0, to=127, width=6,
                                 bg=PAD_N, fg=FG, buttonbackground=PAD_N,
                                 insertbackground=FG, relief="flat")
        self._nota.grid(row=0, column=1, columnspan=2, sticky="w", **pad)

        tk.Label(self, text="Nome:", **lk).grid(row=1, column=0, sticky="e", **pad)
        self._nome = tk.Entry(self, width=28, **ek)
        self._nome.grid(row=1, column=1, columnspan=2, sticky="ew", **pad)

        tk.Label(self, text="Arquivo:", **lk).grid(row=2, column=0, sticky="e", **pad)
        self._arquivo = tk.Entry(self, width=28, **ek)
        self._arquivo.grid(row=2, column=1, sticky="ew", **pad)
        tk.Button(self, text="…", width=3, command=self._browse,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).grid(row=2, column=2, **pad)

        tk.Label(self, text="Volume (0.0–1.0):", **lk).grid(row=3, column=0, sticky="e", **pad)
        self._volume = tk.Entry(self, width=8, **ek)
        self._volume.insert(0, "1.0")
        self._volume.grid(row=3, column=1, sticky="w", **pad)

        frame_btn = tk.Frame(self, bg=BG)
        frame_btn.grid(row=4, column=0, columnspan=3, pady=8)
        tk.Button(frame_btn, text="Cancelar", width=10, command=self.destroy,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)
        tk.Button(frame_btn, text="Adicionar", width=10, command=self._confirmar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)

    def _browse(self) -> None:
        self.grab_release()
        caminho = filedialog.askopenfilename(
            parent=self,
            title="Escolha o arquivo de áudio",
            filetypes=[("Áudio", "*.mp3 *.wav *.ogg"), ("Todos", "*.*")],
        )
        self.grab_set()
        if caminho:
            self._arquivo.delete(0, tk.END)
            self._arquivo.insert(0, caminho)

    def _confirmar(self) -> None:
        try:
            nota = int(self._nota.get())
            if not (0 <= nota <= 127):
                raise ValueError
        except ValueError:
            messagebox.showerror("Erro", "Nota inválida (0–127).", parent=self)
            return
        nome = self._nome.get().strip()
        if not nome:
            messagebox.showerror("Erro", "Informe um nome.", parent=self)
            return
        arquivo = self._arquivo.get().strip()
        if not Path(arquivo).is_file():
            messagebox.showerror("Erro", f"Arquivo não encontrado:\n{arquivo}", parent=self)
            return
        try:
            volume = max(0.0, min(1.0, float(self._volume.get())))
        except ValueError:
            volume = 1.0
        self.resultado = {"nota": nota, "nome": nome, "arquivo": arquivo, "volume": volume}
        self.destroy()


# ── Diálogo: Editar Som ───────────────────────────────────────────────────────

class DialogEditarSom(tk.Toplevel):
    def __init__(self, parent: tk.Misc, nota_atual: int, entrada: dict) -> None:
        super().__init__(parent)
        self.title("Editar Som")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.grab_set()
        self.resultado: dict | None = None
        self._nota_original = nota_atual
        self._entrada = entrada
        self._build()

    def _build(self) -> None:
        pad = {"padx": 10, "pady": 6}
        lk  = dict(bg=BG, fg=FG)
        ek  = dict(bg=PAD_N, fg=FG, insertbackground=FG, relief="flat")

        tk.Label(self, text="Nota MIDI (0–127):", **lk).grid(row=0, column=0, sticky="e", **pad)
        self._nota = tk.Spinbox(self, from_=0, to=127, width=6,
                                 bg=PAD_N, fg=FG, buttonbackground=PAD_N,
                                 insertbackground=FG, relief="flat")
        self._nota.delete(0, tk.END)
        self._nota.insert(0, str(self._nota_original))
        self._nota.grid(row=0, column=1, sticky="w", **pad)

        tk.Label(self, text="Nome:", **lk).grid(row=1, column=0, sticky="e", **pad)
        self._nome = tk.Entry(self, width=28, **ek)
        self._nome.insert(0, self._entrada["nome"])
        self._nome.grid(row=1, column=1, sticky="ew", **pad)

        tk.Label(self, text="Volume (0.0–1.0):", **lk).grid(row=2, column=0, sticky="e", **pad)
        self._volume = tk.Entry(self, width=8, **ek)
        self._volume.insert(0, str(self._entrada["volume"]))
        self._volume.grid(row=2, column=1, sticky="w", **pad)

        frame_btn = tk.Frame(self, bg=BG)
        frame_btn.grid(row=3, column=0, columnspan=2, pady=8)
        tk.Button(frame_btn, text="Cancelar", width=10, command=self.destroy,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)
        tk.Button(frame_btn, text="Salvar", width=10, command=self._confirmar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)

    def _confirmar(self) -> None:
        try:
            nota = int(self._nota.get())
            if not (0 <= nota <= 127):
                raise ValueError
        except ValueError:
            messagebox.showerror("Erro", "Nota inválida (0–127).", parent=self)
            return
        nome = self._nome.get().strip()
        if not nome:
            messagebox.showerror("Erro", "Informe um nome.", parent=self)
            return
        try:
            volume = max(0.0, min(1.0, float(self._volume.get())))
        except ValueError:
            volume = 1.0
        self.resultado = {"nota": nota, "nome": nome, "volume": volume}
        self.destroy()


# ── Diálogo: Selecionar Porta MIDI ───────────────────────────────────────────

class DialogMidi(tk.Toplevel):
    def __init__(self, parent: tk.Misc, portas: list[str]) -> None:
        super().__init__(parent)
        self.title("Conectar MIDI")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.grab_set()
        self.escolha: int | None = None

        tk.Label(self, text="Porta MIDI:", bg=BG, fg=FG).pack(padx=16, pady=(14, 4))
        self._var = tk.StringVar()
        cb = ttk.Combobox(self, textvariable=self._var, values=portas,
                           state="readonly", width=40, style="Dark.TCombobox")
        cb.pack(padx=16, pady=4)
        if portas:
            cb.current(0)

        frame = tk.Frame(self, bg=BG)
        frame.pack(pady=10)
        tk.Button(frame, text="Cancelar", width=10, command=self.destroy,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)
        tk.Button(frame, text="Conectar", width=10, command=self._confirmar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)

    def _confirmar(self) -> None:
        val    = self._var.get()
        portas = listar_portas_midi()
        if val in portas:
            self.escolha = portas.index(val)
        self.destroy()


# ── Janela Principal ──────────────────────────────────────────────────────────

WIN_W, WIN_H = 960, 580
PAD_COLS     = 4


class SoundboardApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("Soundboard")
        self.resizable(False, False)
        self.geometry(f"{WIN_W}x{WIN_H}")
        self.configure(bg=BG)
        self._pad_buttons: dict[int, tk.Button] = {}
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._fechar)
        if auto_conectar_midi():
            self._lbl_midi.config(text=f"MIDI: {midi_porta_nome}", fg=GREEN)
        self._poll()

    # ── Build ─────────────────────────────────────────────────────────────────

    def _build(self) -> None:
        # right panel first so pack(side="left") fills the remaining space
        right = tk.Frame(self, bg=BG2, width=240)
        right.pack(side="right", fill="y", padx=(4, 10), pady=10)
        right.pack_propagate(False)

        style = ttk.Style(self)
        style.theme_use("default")
        style.configure("Dark.TCombobox",
                         fieldbackground=PAD_N, background=PAD_N,
                         foreground=FG, selectbackground=PAD_H, selectforeground=FG)
        style.configure("TNotebook", background=BG2, borderwidth=0, tabmargins=[0, 2, 0, 0])
        style.configure("TNotebook.Tab",
                        background=BG, foreground=FG_DIM, padding=[12, 5])
        style.map("TNotebook.Tab",
                  background=[("selected", BG2), ("active", PAD_N)],
                  foreground=[("selected", FG), ("active", FG)])

        nb = ttk.Notebook(right)
        nb.pack(fill="both", expand=True)

        tab_ctrl = tk.Frame(nb, bg=BG2)
        nb.add(tab_ctrl, text="Controles")
        self._build_right(tab_ctrl)

        tab_discord = tk.Frame(nb, bg=BG2)
        nb.add(tab_discord, text="Discord")
        self._build_discord(tab_discord)

        left = tk.Frame(self, bg=BG)
        left.pack(side="left", fill="both", expand=True, padx=(10, 4), pady=10)

        self._cv = tk.Canvas(left, bg=BG, highlightthickness=0)
        vbar = tk.Scrollbar(left, orient="vertical", command=self._cv.yview,
                             bg=BG2, troughcolor=BG, activebackground=PAD_H)
        self._inner = tk.Frame(self._cv, bg=BG)
        self._inner_win = self._cv.create_window((0, 0), window=self._inner, anchor="nw")

        self._cv.configure(yscrollcommand=vbar.set)
        self._cv.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        self._inner.bind("<Configure>", lambda _: self._cv.configure(
            scrollregion=self._cv.bbox("all")))
        self._cv.bind("<Configure>", lambda e: self._cv.itemconfig(
            self._inner_win, width=e.width))

        self._rebuild_pads()

    def _build_right(self, p: tk.Frame) -> None:
        def sep():
            tk.Frame(p, bg=FG_DIM, height=1).pack(fill="x", padx=8, pady=6)

        def slabel(text: str):
            tk.Label(p, text=text, bg=BG2, fg=FG_DIM,
                     font=("TkDefaultFont", 7)).pack(anchor="w", padx=10, pady=(6, 0))

        # MIDI status
        self._lbl_midi = tk.Label(p, text="MIDI: desconectado",
                                   fg=RED, bg=BG2, font=("TkDefaultFont", 9, "bold"),
                                   anchor="w", wraplength=210, justify="left")
        self._lbl_midi.pack(fill="x", padx=10, pady=(10, 4))

        row = tk.Frame(p, bg=BG2)
        row.pack(fill="x", padx=10, pady=(0, 2))
        tk.Button(row, text="Conectar", width=8, command=self._conectar_midi,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat", cursor="hand2"
                  ).pack(side="left", padx=(0, 4))
        tk.Button(row, text="Desconectar", width=11, command=self._desconectar_midi,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat", cursor="hand2"
                  ).pack(side="left")

        sep()

        # Volume master
        slabel("VOLUME MASTER")
        self._scale_vol = tk.Scale(
            p, from_=0, to=100, orient="horizontal", resolution=1,
            command=self._on_vol_scale,
            bg=BG2, fg=FG, troughcolor=BAR_BG, activebackground=PAD_H,
            highlightthickness=0, sliderrelief="flat", bd=0, showvalue=False,
        )
        self._scale_vol.pack(fill="x", padx=10, pady=(2, 0))
        self._scale_vol.set(int(master_volume * 100))
        row_v = tk.Frame(p, bg=BG2)
        row_v.pack(fill="x", padx=10, pady=(0, 2))
        self._lbl_vol_pct = tk.Label(row_v, text="100%", bg=BG2, fg=FG,
                                      font=("TkDefaultFont", 9, "bold"), width=5, anchor="w")
        self._lbl_vol_pct.pack(side="left")
        self._btn_learn = tk.Button(row_v, text="Aprender knob", width=14,
                                     command=self._ativar_learn,
                                     bg=PAD_N, fg=FG, activebackground=PAD_H,
                                     relief="flat", cursor="hand2")
        self._btn_learn.pack(side="right")

        sep()

        # Stop all
        slabel("PARADA (STOP ALL)")
        self._lbl_stop = tk.Label(p, text="—", bg=BG2, fg=FG,
                                   font=("TkDefaultFont", 9), anchor="w")
        self._lbl_stop.pack(fill="x", padx=10)
        self._btn_learn_stop = tk.Button(p, text="Aprender parada", width=16,
                                          command=self._ativar_learn_stop,
                                          bg=PAD_N, fg=FG, activebackground=PAD_H,
                                          relief="flat", cursor="hand2")
        self._btn_learn_stop.pack(padx=10, pady=(4, 2), anchor="w")

        sep()

        # Vibrato
        slabel("VIBRATO  (CC001)")
        self._bar_vib = self._make_bar(p, color="#cba6f7")
        self._lbl_vib = tk.Label(p, text="0%", bg=BG2, fg=FG,
                                  font=("TkDefaultFont", 8), anchor="e")
        self._lbl_vib.pack(fill="x", padx=10)

        # Speed
        slabel("VELOCIDADE  (PITCH BEND)")
        self._bar_spd = self._make_bar(p, color="#89dceb")
        self._lbl_spd = tk.Label(p, text="1.00×", bg=BG2, fg=FG,
                                  font=("TkDefaultFont", 8), anchor="e")
        self._lbl_spd.pack(fill="x", padx=10)

        sep()

        tk.Button(p, text="＋  Adicionar Som", command=self._adicionar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H,
                  relief="flat", cursor="hand2", font=("TkDefaultFont", 9, "bold")
                  ).pack(fill="x", padx=10, pady=(0, 6), ipady=5)

    def _build_discord(self, p: tk.Frame) -> None:
        def sep():
            tk.Frame(p, bg=FG_DIM, height=1).pack(fill="x", padx=8, pady=6)

        def slabel(text: str):
            tk.Label(p, text=text, bg=BG2, fg=FG_DIM,
                     font=("TkDefaultFont", 7)).pack(anchor="w", padx=10, pady=(6, 0))

        if _IS_WINDOWS:
            tk.Label(p,
                     text="Roteamento Discord não disponível no Windows.",
                     bg=BG2, fg=ORANGE, font=("TkDefaultFont", 9, "bold"),
                     wraplength=210, justify="left", anchor="w",
                     ).pack(fill="x", padx=10, pady=(14, 4))
            tk.Label(p,
                     text="Para rotear o soundboard no Discord use o\n"
                          "VoiceMeeter Banana (gratuito):\n"
                          "1. Instale o VoiceMeeter Banana\n"
                          "2. Defina como saída de áudio padrão\n"
                          "3. No Discord selecione 'VoiceMeeter Output'\n"
                          "   como microfone",
                     bg=BG2, fg=FG_DIM, font=("TkDefaultFont", 8),
                     wraplength=210, justify="left", anchor="w",
                     ).pack(fill="x", padx=10, pady=4)
            return

        slabel("MICROFONE")
        row = tk.Frame(p, bg=BG2)
        row.pack(fill="x", padx=10, pady=(2, 6))
        self._var_fonte = tk.StringVar()
        self._cb_fonte = ttk.Combobox(row, textvariable=self._var_fonte,
                                       state="readonly", style="Dark.TCombobox")
        self._cb_fonte.pack(side="left", fill="x", expand=True)
        tk.Button(row, text="↺", width=2, command=self._atualizar_fontes,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=(4, 0))
        self._atualizar_fontes()

        sep()

        self._btn_discord = tk.Button(
            p, text="Ativar Roteamento",
            command=self._toggle_discord,
            bg=PAD_N, fg=GREEN, activebackground=PAD_H,
            relief="flat", cursor="hand2", font=("TkDefaultFont", 9, "bold"),
        )
        self._btn_discord.pack(fill="x", padx=10, ipady=5)

        self._lbl_discord = tk.Label(
            p, text="● Desativado", fg=RED, bg=BG2,
            font=("TkDefaultFont", 9, "bold"), anchor="w",
        )
        self._lbl_discord.pack(fill="x", padx=10, pady=(6, 4))

        sep()

        tk.Label(p, text="No Discord → Voz e Vídeo:", bg=BG2, fg=FG_DIM,
                 font=("TkDefaultFont", 8), anchor="w").pack(fill="x", padx=10, pady=(2, 0))
        tk.Label(p,
                 text='✔  MICROFONE → "Soundboard_Mic"',
                 bg=BG2, fg=GREEN, font=("TkDefaultFont", 8, "bold"),
                 justify="left", wraplength=210, anchor="w",
                 ).pack(fill="x", padx=10, pady=(2, 2))
        tk.Label(p,
                 text='✘  Alto-falante → não mudar\n     (manter seus fones/caixas)',
                 bg=BG2, fg=RED, font=("TkDefaultFont", 8),
                 justify="left", wraplength=210, anchor="w",
                 ).pack(fill="x", padx=10, pady=(0, 8))

    def _atualizar_fontes(self) -> None:
        fontes = listar_fontes_audio()
        self._cb_fonte["values"] = fontes
        if fontes and not self._var_fonte.get():
            self._cb_fonte.current(0)

    def _toggle_discord(self) -> None:
        if _discord_ativo:
            self._desativar_discord()
        else:
            self._ativar_discord()

    def _ativar_discord(self) -> None:
        if _IS_WINDOWS:
            messagebox.showinfo("Discord",
                "Roteamento Discord não disponível no Windows.\n"
                "Use o VoiceMeeter Banana como virtual audio cable.")
            return
        fonte = self._var_fonte.get()
        if not fonte:
            messagebox.showwarning("Discord", "Selecione um microfone.")
            return

        pulse_idx = _encontrar_device_pulse()
        if pulse_idx is None:
            messagebox.showerror("Discord",
                "Device 'pulse' não encontrado.\n"
                "Verifique se o PipeWire/PulseAudio está rodando.")
            return

        self._btn_discord.config(state="disabled", text="Ativando…")
        self._lbl_discord.config(text="● Ativando…", fg=ORANGE)

        # Salva o alto-falante real antes de criar qualquer módulo virtual.
        # PipeWire pode trocar o padrão ao criar novos sinks.
        sink_real = _sink_padrao()

        def _restaurar_padrao():
            if _sink_padrao() != sink_real:
                try:
                    subprocess.run(["pactl", "set-default-sink", sink_real],
                                   check=True, capture_output=True)
                except Exception:
                    pass

        # 1. Null-sink: destino interno que Discord captura via monitor
        mod_sink = _pactl_load([
            "module-null-sink",
            f"sink_name={DISCORD_SINK_NAME}",
            "sink_properties=device.description=Soundboard_Discord",
        ])
        if mod_sink is None:
            messagebox.showerror("Discord",
                "Falha ao criar sink virtual.\n"
                "Verifique se o PulseAudio/PipeWire está rodando.")
            self._btn_discord.config(state="normal", text="Ativar Roteamento")
            self._lbl_discord.config(text="● Desativado", fg=RED)
            return
        _discord_modulos.append(mod_sink)
        _restaurar_padrao()

        # 2. Virtual-source: expõe o monitor como microfone real para o Discord
        mod_vsrc = _pactl_load([
            "module-virtual-source",
            f"source_name={DISCORD_SOURCE_NAME}",
            f"master={DISCORD_SINK_NAME}.monitor",
            "source_properties=device.description=Soundboard_Mic",
        ])
        if mod_vsrc is not None:
            _discord_modulos.append(mod_vsrc)

        # 3. Combine-sink: duplica o áudio do app para os alto-falantes reais
        #    E para o null-sink ao mesmo tempo — sem isso o usuário não ouve nada.
        mod_combine = _pactl_load([
            "module-combine-sink",
            f"sink_name={DISCORD_COMBINE_NAME}",
            f"slaves={sink_real},{DISCORD_SINK_NAME}",
            "sink_properties=device.description=Soundboard_Combined",
        ])
        if mod_combine is not None:
            _discord_modulos.append(mod_combine)
        _restaurar_padrao()

        # 4. Loopback do microfone físico direto para o null-sink (não para o combine,
        #    para evitar que o microfone saia nos alto-falantes causando feedback)
        mod_loop = _pactl_load([
            "module-loopback",
            f"source={fonte}",
            f"sink={DISCORD_SINK_NAME}",
            "latency_msec=20",
        ])
        if mod_loop is not None:
            _discord_modulos.append(mod_loop)

        # Salva o sink real globalmente para uso na desativação
        global _discord_sink_real
        _discord_sink_real = sink_real

        # Reinicia o mixer via device 'pulse' para que o stream apareça no pactl
        parar_mixer()
        iniciar_mixer(device=pulse_idx)

        # Aguarda o PipeWire registrar o stream antes de movê-lo
        self.after(400, self._mover_audio_para_discord)

    def _mover_audio_para_discord(self) -> None:
        global _discord_ativo
        sid = _encontrar_sink_input_processo()
        if sid is not None:
            # Move para o combine-sink: áudio vai aos alto-falantes reais E ao sb_discord
            _mover_sink_input(sid, DISCORD_COMBINE_NAME)
        _discord_ativo = True
        self._btn_discord.config(state="normal", text="Desativar Roteamento", fg=RED)
        self._lbl_discord.config(text="● Ativo", fg=GREEN)

    def _desativar_discord(self) -> None:
        desativar_roteamento_discord()
        self._btn_discord.config(text="Ativar Roteamento", fg=GREEN)
        self._lbl_discord.config(text="● Desativado", fg=RED)

    def _make_bar(self, parent: tk.Frame, color: str = BAR_FG) -> tk.Canvas:
        bar = tk.Canvas(parent, bg=BAR_BG, height=12, highlightthickness=0)
        bar.pack(fill="x", padx=10, pady=2)
        bar.create_rectangle(0, 0, 0, 12, fill=color, outline="", tags="fill")
        return bar

    def _set_bar(self, bar: tk.Canvas, ratio: float) -> None:
        w = bar.winfo_width()
        if w > 1:
            bar.coords("fill", 0, 0, int(w * max(0.0, min(1.0, ratio))), 12)

    # ── Pads ──────────────────────────────────────────────────────────────────

    def _rebuild_pads(self) -> None:
        for w in self._inner.winfo_children():
            w.destroy()
        self._pad_buttons.clear()

        for idx, nota in enumerate(sorted(sound_bank)):
            r, c = divmod(idx, PAD_COLS)
            e    = sound_bank[nota]
            btn  = tk.Button(
                self._inner,
                text=f"{e['nome']}\n({nota})",
                command=lambda n=nota: tocar_nota(n),
                bg=PAD_N, fg=FG, activebackground=PAD_H,
                font=("TkDefaultFont", 9), relief="flat", cursor="hand2",
                wraplength=130, justify="center",
            )
            btn.grid(row=r, column=c, padx=5, pady=5, sticky="nsew", ipady=14)
            btn.bind("<Button-3>", lambda ev, n=nota: self._pad_context(n, ev))
            self._pad_buttons[nota] = btn

        for c in range(PAD_COLS):
            self._inner.columnconfigure(c, weight=1, minsize=140)

    def _pad_context(self, nota: int, event) -> None:
        menu = tk.Menu(self, tearoff=0, bg=BG2, fg=FG,
                       activebackground=PAD_H, activeforeground=FG, bd=0)
        menu.add_command(label="Editar",  command=lambda: self._editar_nota(nota))
        menu.add_command(label="Remover", command=lambda: self._remover_nota(nota))
        menu.tk_popup(event.x_root, event.y_root)

    def _flash_pad(self, nota: int) -> None:
        btn = self._pad_buttons.get(nota)
        if btn:
            btn.config(bg=PAD_FL, fg=BG)
            self.after(180, lambda: btn.config(bg=PAD_N, fg=FG)
                       if nota in self._pad_buttons else None)

    # ── Poll (80 ms) ──────────────────────────────────────────────────────────

    def _poll(self) -> None:
        while True:
            try:
                self._flash_pad(_flash_queue.get_nowait())
            except Empty:
                break

        if midi_learn_ativo:
            self._btn_learn.config(text="Girando…", fg=ORANGE)
        else:
            cc_info = f"CC{cc_volume_master[1]}" if cc_volume_master else "sem knob"
            self._btn_learn.config(text=f"Knob: {cc_info}", fg=FG)

        if midi_learn_stop_ativo:
            self._lbl_stop.config(text="aguardando…", fg=ORANGE)
            self._btn_learn_stop.config(text="Pressione a tecla…", fg=ORANGE)
        else:
            self._lbl_stop.config(
                text=f"nota {midi_stop_all[1]}" if midi_stop_all else "—", fg=FG)
            self._btn_learn_stop.config(text="Aprender parada", fg=FG)

        cur_pct = int(master_volume * 100)
        if self._scale_vol.get() != cur_pct:   # sincroniza se MIDI mudou o volume
            self._scale_vol.set(cur_pct)
        self._lbl_vol_pct.config(text=f"{cur_pct}%")

        vib = joystick_cc001 / 127.0
        self._set_bar(self._bar_vib, vib)
        self._lbl_vib.config(text=f"{int(vib * 100)}%")

        pb    = joystick_pitch_bend
        speed = (0.5 + pb / 8192.0 * 0.5) if pb <= 8192 else (1.0 + (pb - 8192) / 8191.0)
        self._set_bar(self._bar_spd, speed - 0.5)
        self._lbl_spd.config(text=f"{speed:.2f}×")

        self.after(80, self._poll)

    # ── Actions ───────────────────────────────────────────────────────────────

    def _ativar_learn(self) -> None:
        global midi_learn_ativo
        if midi_in is None:
            messagebox.showwarning("MIDI", "Conecte o MIDI antes de aprender.")
            return
        midi_learn_ativo = True

    def _ativar_learn_stop(self) -> None:
        global midi_learn_stop_ativo
        if midi_in is None:
            messagebox.showwarning("MIDI", "Conecte o MIDI antes de aprender.")
            return
        midi_learn_stop_ativo = True

    def _on_vol_scale(self, val: str) -> None:
        global master_volume
        master_volume = int(val) / 100.0

    def _adicionar(self) -> None:
        dlg = DialogAdicionarSom(self)
        self.wait_window(dlg)
        if dlg.resultado is None:
            return
        r = dlg.resultado
        sound_bank[r["nota"]] = {"nome": r["nome"], "arquivo": r["arquivo"], "volume": r["volume"]}
        salvar_config()
        self._rebuild_pads()

    def _editar_nota(self, nota: int) -> None:
        dlg = DialogEditarSom(self, nota, sound_bank[nota])
        self.wait_window(dlg)
        if dlg.resultado is None:
            return
        r      = dlg.resultado
        arquivo = sound_bank[nota]["arquivo"]
        if r["nota"] != nota:
            sound_bank.pop(nota)
        sound_bank[r["nota"]] = {"nome": r["nome"], "arquivo": arquivo, "volume": r["volume"]}
        salvar_config()
        self._rebuild_pads()

    def _remover_nota(self, nota: int) -> None:
        nome = sound_bank[nota]["nome"]
        if messagebox.askyesno("Confirmar", f"Remover '{nome}' (nota {nota})?"):
            sound_bank.pop(nota)
            salvar_config()
            self._rebuild_pads()

    def _conectar_midi(self) -> None:
        portas = listar_portas_midi()
        if not portas:
            messagebox.showwarning("MIDI", "Nenhuma porta MIDI encontrada.")
            return
        dlg = DialogMidi(self, portas)
        self.wait_window(dlg)
        if dlg.escolha is None:
            return
        conectar_midi(dlg.escolha)
        self._lbl_midi.config(text=f"MIDI: {portas[dlg.escolha]}", fg=GREEN)

    def _desconectar_midi(self) -> None:
        desconectar_midi()
        self._lbl_midi.config(text="MIDI: desconectado", fg=RED)

    def _fechar(self) -> None:
        if _discord_ativo:
            sid = _encontrar_sink_input_processo()
            if sid is not None:
                _mover_sink_input(sid, _discord_sink_real or _sink_padrao())
            for mod_id in reversed(_discord_modulos):
                _pactl_unload(mod_id)
        desconectar_midi()
        parar_mixer()
        self.destroy()


# ── Main ──────────────────────────────────────────────────────────────────────

def main() -> None:
    carregar_config()
    carregar_settings()
    iniciar_mixer()
    threading.Thread(target=playback_worker, daemon=True).start()
    app = SoundboardApp()
    app.mainloop()


if __name__ == "__main__":
    main()
