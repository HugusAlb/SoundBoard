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

RPG_CONFIG_FILE     = Path.home() / ".soundboard" / "rpg.json"
rpg_bank:           dict[int, dict]  = {}
rpg_active_ids:     set[int]         = set()
rpg_loading_ids:    set[int]         = set()
rpg_knob_vols:      dict[int, float] = {}
rpg_playback_queue: Queue            = Queue()
rpg_learn_id:       int | None       = None
_RPG_FADE_RATE    = 1.0 / (MIXER_SR * 2.0)   # 2 s para fade completo
_rpg_cc_learning:   bool      = False
_rpg_cc_result:     list | None = None
_rpg_note_learning: bool      = False
_rpg_note_result:   int | None  = None
_rpg_key_learning:  bool      = False
_rpg_key_result:    str | None  = None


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


def carregar_rpg_config() -> None:
    if not RPG_CONFIG_FILE.exists():
        return
    with open(RPG_CONFIG_FILE, encoding="utf-8") as f:
        dados = json.load(f)
    rpg_bank.clear()
    for chave, valor in dados.items():
        rpg_bank[int(chave)] = valor


def salvar_rpg_config() -> None:
    RPG_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(RPG_CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({str(k): v for k, v in rpg_bank.items()}, f, indent=2, ensure_ascii=False)


# ── Engine de áudio (sounddevice) ─────────────────────────────────────────────

LFO_FREQ = 5.0  # Hz — velocidade do vibrato


class ActiveSound:
    __slots__ = ("audio", "base_vol", "pos", "name")

    def __init__(self, audio: np.ndarray, base_vol: float, name: str = "") -> None:
        self.audio    = audio
        self.base_vol = base_vol
        self.pos      = 0.0
        self.name     = name


class RpgActiveSound:
    __slots__ = ("audio", "base_vol", "pos", "name", "rpg_id", "loop",
                 "fade_vol", "fade_target")

    def __init__(self, audio: np.ndarray, base_vol: float, name: str,
                 rpg_id: int, loop: bool = True) -> None:
        self.audio       = audio
        self.base_vol    = base_vol
        self.pos         = 0.0
        self.name        = name
        self.rpg_id      = rpg_id
        self.loop        = loop
        self.fade_vol    = 0.0   # começa silencioso → fade-in
        self.fade_target = 1.0   # sobe para 1.0


active_sounds: list[ActiveSound] = []
active_sounds_lock = threading.Lock()

rpg_sounds: list[RpgActiveSound] = []
rpg_sounds_lock = threading.Lock()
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

    with rpg_sounds_lock:
        for snd in rpg_sounds:
            # Sincroniza volume do knob (atualizado pelo MIDI callback via rpg_knob_vols)
            kv = rpg_knob_vols.get(snd.rpg_id)
            if kv is not None:
                snd.base_vol = kv

            step = frames * _RPG_FADE_RATE
            if snd.fade_vol < snd.fade_target:
                snd.fade_vol = min(snd.fade_vol + step, snd.fade_target)
            else:
                snd.fade_vol = max(snd.fade_vol - step, snd.fade_target)

            eff_vol = snd.base_vol * snd.fade_vol
            if eff_vol <= 0.0:
                continue

            n       = len(snd.audio)
            src_pos = np.arange(frames, dtype=np.float64) + snd.pos
            if snd.loop:
                src_pos = src_pos % n
            max_idx = n - 1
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

            mix += chunk * eff_vol

            if snd.loop:
                snd.pos = (snd.pos + frames) % n
            else:
                snd.pos += frames

        rpg_sounds[:] = [
            s for s in rpg_sounds
            if not (s.fade_vol <= 0.0 and s.fade_target <= 0.0)
            and (s.loop or s.pos < len(s.audio))
        ]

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


# ── Reprodução RPG ────────────────────────────────────────────────────────────

def rpg_tocar(rpg_id: int) -> None:
    """Inicia um som RPG com fade-in."""
    if rpg_bank.get(rpg_id) is None:
        return
    rpg_active_ids.add(rpg_id)
    rpg_loading_ids.add(rpg_id)
    rpg_playback_queue.put(rpg_id)


def rpg_parar(rpg_id: int) -> None:
    """Para um som RPG com fade-out."""
    rpg_active_ids.discard(rpg_id)
    with rpg_sounds_lock:
        for snd in rpg_sounds:
            if snd.rpg_id == rpg_id:
                snd.fade_target = 0.0


def rpg_playback_worker() -> None:
    while True:
        try:
            rpg_id = rpg_playback_queue.get(timeout=0.5)
        except Empty:
            continue
        try:
            entry = rpg_bank.get(rpg_id)
            if entry is None or rpg_id not in rpg_active_ids:
                continue
            audio = _preparar_audio(entry["arquivo"])
            vol   = rpg_knob_vols.get(rpg_id, entry["volume"])
            snd   = RpgActiveSound(
                audio=audio, base_vol=vol, name=entry["nome"],
                rpg_id=rpg_id, loop=entry.get("loop", True),
            )
            if rpg_id not in rpg_active_ids:
                continue  # parado enquanto carregava
            with rpg_sounds_lock:
                rpg_sounds.append(snd)
        except Exception as e:
            print(f"[RPG ERRO] Falha ao carregar som {rpg_id}: {e}")
        finally:
            rpg_loading_ids.discard(rpg_id)
            rpg_playback_queue.task_done()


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
            arquivo, base_vol, nome = playback_queue.get(timeout=0.5)
        except Empty:
            continue
        try:
            audio = _preparar_audio(arquivo)
            with active_sounds_lock:
                active_sounds.append(ActiveSound(audio, base_vol, nome))
        except Exception as e:
            print(f"[ERRO] Falha ao carregar '{arquivo}': {e}")
        finally:
            playback_queue.task_done()


def tocar_nota(nota: int) -> None:
    entrada = sound_bank.get(nota)
    if entrada is None:
        return
    playback_queue.put((entrada["arquivo"], entrada["volume"], entrada["nome"]))
    _flash_queue.put(nota)


# ── MIDI ──────────────────────────────────────────────────────────────────────

midi_in: rtmidi.MidiIn | None = None


def midi_callback(message, _) -> None:
    global master_volume, cc_volume_master, midi_learn_ativo
    global midi_stop_all, midi_learn_stop_ativo
    global joystick_cc001, joystick_pitch_bend
    global rpg_learn_id, _rpg_cc_learning, _rpg_cc_result
    global _rpg_note_learning, _rpg_note_result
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
        if _rpg_note_learning:
            _rpg_note_result   = byte1
            _rpg_note_learning = False
            return
        if midi_stop_all and (status, byte1) == midi_stop_all:
            parar_todos()
            return
        for rid, entry in rpg_bank.items():
            if entry.get("nota_midi") == byte1:
                if rid in rpg_active_ids:
                    rpg_parar(rid)
                else:
                    rpg_tocar(rid)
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
        if rpg_learn_id is not None:
            rpg_bank[rpg_learn_id]["cc_knob"] = [status, byte1]
            rpg_learn_id = None
            salvar_rpg_config()
            return
        if _rpg_cc_learning:
            _rpg_cc_result = [status, byte1]
            _rpg_cc_learning = False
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
        for rid, entry in rpg_bank.items():
            ck = entry.get("cc_knob")
            if ck and ck[0] == status and ck[1] == byte1:
                vol = byte2 / 127.0
                rpg_knob_vols[rid] = vol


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

        tk.Label(self, text="Tecla (0–9):", **lk).grid(row=4, column=0, sticky="e", **pad)
        self._tecla_cb = ttk.Combobox(self, values=["—", "0", "1", "2", "3", "4",
                                                     "5", "6", "7", "8", "9"],
                                       width=4, state="readonly", style="Dark.TCombobox")
        self._tecla_cb.set("—")
        self._tecla_cb.grid(row=4, column=1, sticky="w", **pad)

        frame_btn = tk.Frame(self, bg=BG)
        frame_btn.grid(row=5, column=0, columnspan=3, pady=8)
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
        v = self._tecla_cb.get()
        self.resultado = {"nota": nota, "nome": nome, "arquivo": arquivo, "volume": volume,
                          "tecla_num": int(v) if v.isdigit() else None}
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

        tk.Label(self, text="Tecla (0–9):", **lk).grid(row=3, column=0, sticky="e", **pad)
        self._tecla_cb = ttk.Combobox(self, values=["—", "0", "1", "2", "3", "4",
                                                     "5", "6", "7", "8", "9"],
                                       width=4, state="readonly", style="Dark.TCombobox")
        cur = self._entrada.get("tecla_num")
        self._tecla_cb.set(str(cur) if cur is not None else "—")
        self._tecla_cb.grid(row=3, column=1, sticky="w", **pad)

        frame_btn = tk.Frame(self, bg=BG)
        frame_btn.grid(row=4, column=0, columnspan=2, pady=8)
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
        v = self._tecla_cb.get()
        self.resultado = {"nota": nota, "nome": nome, "volume": volume,
                          "tecla_num": int(v) if v.isdigit() else None}
        self.destroy()


# ── Diálogo: Som RPG ─────────────────────────────────────────────────────────

class DialogRpgSom(tk.Toplevel):
    def __init__(self, parent: tk.Misc, dados: dict | None = None) -> None:
        super().__init__(parent)
        self.title("Editar Som RPG" if dados else "Adicionar Som RPG")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.grab_set()
        self.resultado: dict | None = None
        self._dados = dados or {}
        self._build()

    def _build(self) -> None:
        pad = {"padx": 10, "pady": 5}
        lk  = dict(bg=BG, fg=FG)
        ek  = dict(bg=PAD_N, fg=FG, insertbackground=FG, relief="flat")

        # Nome
        tk.Label(self, text="Nome:", **lk).grid(row=0, column=0, sticky="e", **pad)
        self._nome = tk.Entry(self, width=26, **ek)
        self._nome.insert(0, self._dados.get("nome", ""))
        self._nome.grid(row=0, column=1, columnspan=2, sticky="ew", **pad)

        # Arquivo
        tk.Label(self, text="Arquivo:", **lk).grid(row=1, column=0, sticky="e", **pad)
        self._arquivo = tk.Entry(self, width=26, **ek)
        self._arquivo.insert(0, self._dados.get("arquivo", ""))
        self._arquivo.grid(row=1, column=1, sticky="ew", **pad)
        tk.Button(self, text="…", width=3, command=self._browse,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).grid(row=1, column=2, **pad)

        # Volume
        tk.Label(self, text="Volume (0–1):", **lk).grid(row=2, column=0, sticky="e", **pad)
        self._volume = tk.Entry(self, width=8, **ek)
        self._volume.insert(0, str(self._dados.get("volume", "1.0")))
        self._volume.grid(row=2, column=1, sticky="w", **pad)

        # Loop
        self._loop_var = tk.BooleanVar(value=self._dados.get("loop", True))
        tk.Checkbutton(self, text="Loop (repetir continuamente)", variable=self._loop_var,
                       bg=BG, fg=FG, selectcolor=PAD_N, activebackground=BG,
                       activeforeground=FG, relief="flat"
                       ).grid(row=3, column=0, columnspan=3, sticky="w", padx=10, pady=2)

        # Nota MIDI de ativação
        nm = self._dados.get("nota_midi")
        self._nota_midi: int | None = nm
        tk.Label(self, text="Nota MIDI:", **lk).grid(row=4, column=0, sticky="e", **pad)
        self._lbl_nota_midi = tk.Label(
            self,
            text=str(nm) if nm is not None else "nenhuma",
            bg=PAD_N, fg=GREEN if nm is not None else FG_DIM,
            width=12, anchor="w", relief="flat", padx=4,
        )
        self._lbl_nota_midi.grid(row=4, column=1, sticky="w", **pad)
        self._btn_nota_midi = tk.Button(
            self, text="Aprender", command=self._aprender_nota_midi,
            bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat", width=9,
        )
        self._btn_nota_midi.grid(row=4, column=2, **pad)

        # Knob MIDI (volume)
        ck = self._dados.get("cc_knob")
        self._cc_knob: list | None = list(ck) if ck else None
        tk.Label(self, text="Knob MIDI:", **lk).grid(row=5, column=0, sticky="e", **pad)
        self._lbl_knob = tk.Label(
            self,
            text=f"CC{self._cc_knob[1]}" if self._cc_knob else "nenhum",
            bg=PAD_N, fg=GREEN if self._cc_knob else FG_DIM,
            width=12, anchor="w", relief="flat", padx=4,
        )
        self._lbl_knob.grid(row=5, column=1, sticky="w", **pad)
        self._btn_knob = tk.Button(self, text="Aprender", command=self._aprender_knob_midi,
                                    bg=PAD_N, fg=FG, activebackground=PAD_H,
                                    relief="flat", width=9)
        self._btn_knob.grid(row=5, column=2, **pad)

        # Tecla do teclado
        tk_val = self._dados.get("tecla")
        self._tecla: str | None = tk_val
        tk.Label(self, text="Tecla:", **lk).grid(row=6, column=0, sticky="e", **pad)
        self._lbl_tecla = tk.Label(
            self,
            text=self._fmt_tecla(tk_val) if tk_val else "nenhuma",
            bg=PAD_N, fg=GREEN if tk_val else FG_DIM,
            width=12, anchor="w", relief="flat", padx=4,
        )
        self._lbl_tecla.grid(row=6, column=1, sticky="w", **pad)
        self._btn_tecla = tk.Button(
            self, text="Aprender", command=self._aprender_tecla,
            bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat", width=9,
        )
        self._btn_tecla.grid(row=6, column=2, **pad)

        # Botões OK/Cancelar
        frame_btn = tk.Frame(self, bg=BG)
        frame_btn.grid(row=7, column=0, columnspan=3, pady=8)
        tk.Button(frame_btn, text="Cancelar", width=10, command=self.destroy,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)
        tk.Button(frame_btn, text="Salvar" if self._dados else "Adicionar",
                  width=10, command=self._confirmar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=6)

    # ── Tecla do teclado ──────────────────────────────────────────────────────

    _KEY_MODS_DLG = {"Shift_L", "Shift_R", "Control_L", "Control_R",
                     "Alt_L", "Alt_R", "Super_L", "Super_R", "Caps_Lock", "Num_Lock"}

    @staticmethod
    def _fmt_tecla(sym: str) -> str:
        if sym and sym.startswith("KP_"):
            return "NUM " + sym[3:]
        return sym or "nenhuma"

    def _aprender_tecla(self) -> None:
        self._btn_tecla.config(text="Pressione…", fg=ORANGE)
        self._key_listener = self.bind("<KeyPress>", self._capturar_tecla, add=True)

    def _capturar_tecla(self, event: tk.Event) -> None:
        if event.keysym in self._KEY_MODS_DLG:
            return
        self.unbind("<KeyPress>", self._key_listener)
        self._tecla = event.keysym
        self._lbl_tecla.config(text=self._fmt_tecla(self._tecla), fg=GREEN)
        self._btn_tecla.config(text="Aprender", fg=FG)

    # ── Nota MIDI ─────────────────────────────────────────────────────────────

    def _aprender_nota_midi(self) -> None:
        global _rpg_note_learning, _rpg_note_result
        if midi_in is None:
            messagebox.showwarning("MIDI", "Conecte o MIDI antes de aprender.", parent=self)
            return
        _rpg_note_learning = True
        _rpg_note_result   = None
        self._btn_nota_midi.config(text="Pressione…", fg=ORANGE)
        self._poll_nota_midi_learn()

    def _poll_nota_midi_learn(self) -> None:
        global _rpg_note_learning, _rpg_note_result
        if not self.winfo_exists():
            _rpg_note_learning = False
            return
        if _rpg_note_result is not None:
            self._nota_midi     = _rpg_note_result
            _rpg_note_result    = None
            _rpg_note_learning  = False
            self._lbl_nota_midi.config(text=str(self._nota_midi), fg=GREEN)
            self._btn_nota_midi.config(text="Aprender", fg=FG)
            return
        if _rpg_note_learning:
            self.after(100, self._poll_nota_midi_learn)

    # ── Knob MIDI ─────────────────────────────────────────────────────────────

    def _aprender_knob_midi(self) -> None:
        global _rpg_cc_learning, _rpg_cc_result
        if midi_in is None:
            messagebox.showwarning("MIDI", "Conecte o MIDI antes de aprender.", parent=self)
            return
        _rpg_cc_learning = True
        _rpg_cc_result   = None
        self._btn_knob.config(text="Gire o knob…", fg=ORANGE)
        self._poll_knob_learn()

    def _poll_knob_learn(self) -> None:
        global _rpg_cc_learning, _rpg_cc_result
        if not self.winfo_exists():
            _rpg_cc_learning = False
            return
        if _rpg_cc_result is not None:
            self._cc_knob    = list(_rpg_cc_result)
            _rpg_cc_result   = None
            _rpg_cc_learning = False
            self._btn_knob.config(text=f"CC{self._cc_knob[1]}", fg=GREEN)
            self._lbl_knob.config(text=f"CC{self._cc_knob[1]}", fg=GREEN)
            return
        if _rpg_cc_learning:
            self.after(100, self._poll_knob_learn)

    def destroy(self) -> None:
        global _rpg_cc_learning, _rpg_note_learning, _rpg_key_learning
        _rpg_cc_learning   = False
        _rpg_note_learning = False
        _rpg_key_learning  = False
        super().destroy()

    # ── Arquivo ───────────────────────────────────────────────────────────────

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
        self.resultado = {
            "nome":      nome,
            "arquivo":   arquivo,
            "volume":    volume,
            "loop":      self._loop_var.get(),
            "nota_midi": self._nota_midi,
            "cc_knob":   self._cc_knob,
            "tecla":     self._tecla,
        }
        self.destroy()


# ── Diálogo: Cortar Áudio ────────────────────────────────────────────────────

class DialogTrimAudio(tk.Toplevel):
    _CW = 560
    _CH = 100

    def __init__(self, parent: tk.Misc, arquivo: str) -> None:
        super().__init__(parent)
        self.title("Cortar Áudio")
        self.resizable(False, False)
        self.configure(bg=BG)
        self.grab_set()
        self.resultado: str | None = None
        self._arquivo = arquivo
        try:
            self._audio, self._sr = _ler_audio(arquivo)
        except Exception as exc:
            messagebox.showerror("Erro", f"Não foi possível carregar:\n{exc}", parent=self)
            self.after(1, self.destroy)
            return
        self._dur   = len(self._audio) / self._sr
        self._start = 0.0
        self._end   = self._dur
        self._drag  = None
        self._build()

    def _build(self) -> None:
        lk = dict(bg=BG, fg=FG)
        ek = dict(bg=PAD_N, fg=FG, insertbackground=FG, relief="flat", width=8)

        tk.Label(self, text=Path(self._arquivo).name,
                 bg=BG, fg=FG_DIM, font=("TkDefaultFont", 8)
                 ).pack(padx=12, pady=(10, 2))

        self._cv = tk.Canvas(self, bg=BAR_BG, width=self._CW, height=self._CH,
                              highlightthickness=0, cursor="sb_h_double_arrow")
        self._cv.pack(padx=12, pady=(2, 6))
        self._cv.bind("<ButtonPress-1>",   self._on_press)
        self._cv.bind("<B1-Motion>",       self._on_drag)
        self._cv.bind("<ButtonRelease-1>", self._on_release)

        self._render_waveform()
        self._redraw_markers()

        row_t = tk.Frame(self, bg=BG)
        row_t.pack(fill="x", padx=12, pady=4)
        tk.Label(row_t, text="Início (s):", **lk).pack(side="left")
        self._e_start = tk.Entry(row_t, **ek)
        self._e_start.pack(side="left", padx=(4, 14))
        self._e_start.bind("<Return>",   lambda _e: self._apply_entries())
        self._e_start.bind("<FocusOut>", lambda _e: self._apply_entries())
        tk.Label(row_t, text="Fim (s):", **lk).pack(side="left")
        self._e_end = tk.Entry(row_t, **ek)
        self._e_end.pack(side="left", padx=(4, 14))
        self._e_end.bind("<Return>",   lambda _e: self._apply_entries())
        self._e_end.bind("<FocusOut>", lambda _e: self._apply_entries())
        self._lbl_dur = tk.Label(row_t, bg=BG, fg=FG_DIM, font=("TkDefaultFont", 8))
        self._lbl_dur.pack(side="left")

        row_b = tk.Frame(self, bg=BG)
        row_b.pack(pady=(4, 12))
        tk.Button(row_b, text="Cancelar", width=10, command=self.destroy,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=5)
        tk.Button(row_b, text="▶ Preview", width=11, command=self._preview,
                  bg=PAD_N, fg=FG, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=5)
        tk.Button(row_b, text="✂ Salvar corte", width=14, command=self._salvar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H, relief="flat"
                  ).pack(side="left", padx=5)

        self._update_entries()

    def _render_waveform(self) -> None:
        W, H  = self._CW, self._CH
        mono  = self._audio.mean(axis=1)
        n     = len(mono)
        block = max(1, n // W)
        mid   = H // 2
        pts_t, pts_b = [], []
        for i in range(W):
            s, e = i * block, min((i + 1) * block, n)
            pk   = float(np.max(np.abs(mono[s:e]))) if e > s else 0.0
            h    = max(1, int(pk * mid))
            pts_t.append((i, mid - h))
            pts_b.append((i, mid + h))
        flat = [c for pt in pts_t + list(reversed(pts_b)) for c in pt]
        if len(flat) >= 4:
            self._cv.create_polygon(flat, fill=BAR_FG, outline="", tags="wave")
        self._cv.create_rectangle(0, 0, 0, H, fill=PAD_H, outline="", tags="sel")
        self._cv.create_line(0, 0, 0, H, fill=RED, width=2, tags="ms")
        self._cv.create_line(W, 0, W, H, fill=RED, width=2, tags="me")
        self._cv.tag_raise("wave")
        self._cv.tag_raise("ms")
        self._cv.tag_raise("me")

    def _t2x(self, t: float) -> int:
        return int(t / max(self._dur, 1e-9) * self._CW)

    def _x2t(self, x: int) -> float:
        return max(0.0, min(self._dur, x / self._CW * self._dur))

    def _redraw_markers(self) -> None:
        xs, xe = self._t2x(self._start), self._t2x(self._end)
        self._cv.coords("sel", xs, 0, xe, self._CH)
        self._cv.coords("ms",  xs, 0, xs, self._CH)
        self._cv.coords("me",  xe, 0, xe, self._CH)

    def _update_entries(self) -> None:
        self._e_start.delete(0, tk.END)
        self._e_start.insert(0, f"{self._start:.3f}")
        self._e_end.delete(0, tk.END)
        self._e_end.insert(0, f"{self._end:.3f}")
        self._lbl_dur.config(text=f"Duração: {self._end - self._start:.2f}s")

    def _apply_entries(self) -> None:
        try:
            s = max(0.0, float(self._e_start.get()))
            e = min(self._dur, float(self._e_end.get()))
            if s < e:
                self._start, self._end = s, e
        except ValueError:
            pass
        self._redraw_markers()
        self._update_entries()

    def _on_press(self, ev: tk.Event) -> None:
        xs, xe = self._t2x(self._start), self._t2x(self._end)
        self._drag = "start" if abs(ev.x - xs) <= abs(ev.x - xe) else "end"

    def _on_drag(self, ev: tk.Event) -> None:
        t = self._x2t(ev.x)
        if self._drag == "start":
            self._start = min(t, self._end - 0.01)
        else:
            self._end = max(t, self._start + 0.01)
        self._redraw_markers()
        self._update_entries()

    def _on_release(self, _ev: tk.Event) -> None:
        self._drag = None

    def _preview(self) -> None:
        s = int(self._start * self._sr)
        e = int(self._end   * self._sr)
        chunk = self._audio[s:e]
        if len(chunk) == 0:
            return
        if self._sr != MIXER_SR:
            frac  = Fraction(MIXER_SR, self._sr).limit_denominator(200)
            chunk = np.stack(
                [sp_signal.resample_poly(chunk[:, i], frac.numerator, frac.denominator)
                 for i in range(2)], axis=1)
        with active_sounds_lock:
            active_sounds.append(ActiveSound(
                np.ascontiguousarray(chunk, dtype=np.float32), 1.0, "[preview]"))

    def _salvar(self) -> None:
        s = int(self._start * self._sr)
        e = int(self._end   * self._sr)
        chunk = self._audio[s:e]
        if len(chunk) == 0:
            messagebox.showwarning("Aviso", "Seleção vazia.", parent=self)
            return
        p     = Path(self._arquivo)
        saida = p.parent / (p.stem + "_cortado" + p.suffix)
        try:
            sf.write(str(saida), chunk, self._sr)
            self.resultado = str(saida)
            self.destroy()
        except Exception as exc:
            messagebox.showerror("Erro", f"Falha ao salvar:\n{exc}", parent=self)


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

WIN_W, WIN_H   = 960, 700
_QUEUE_MAX_ROWS = 5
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
        self.bind("<KeyPress>", self._on_rpg_key)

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

        tab_rpg = tk.Frame(nb, bg=BG2)
        nb.add(tab_rpg, text="RPG")
        self._build_rpg(tab_rpg)

        left = tk.Frame(self, bg=BG)
        left.pack(side="left", fill="both", expand=True, padx=(10, 4), pady=10)

        pads_area = tk.Frame(left, bg=BG)
        pads_area.pack(side="top", fill="both", expand=True)

        self._cv = tk.Canvas(pads_area, bg=BG, highlightthickness=0)
        vbar = tk.Scrollbar(pads_area, orient="vertical", command=self._cv.yview,
                             bg=BG2, troughcolor=BG, activebackground=PAD_H)
        self._inner = tk.Frame(self._cv, bg=BG)
        self._inner_win = self._cv.create_window((0, 0), window=self._inner, anchor="nw")

        self._cv.configure(yscrollcommand=vbar.set)
        self._cv.pack(side="left", fill="both", expand=True)
        vbar.pack(side="right", fill="y")

        self._build_queue_panel(left)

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

    # ── Teclas de teclado ─────────────────────────────────────────────────────

    _KEY_MODS = {"Shift_L", "Shift_R", "Control_L", "Control_R",
                 "Alt_L", "Alt_R", "Super_L", "Super_R", "Caps_Lock", "Num_Lock"}

    @staticmethod
    def _keysym_to_digit(keysym: str) -> int | None:
        if len(keysym) == 1 and keysym.isdigit():
            return int(keysym)
        if keysym.startswith("KP_") and len(keysym) == 4 and keysym[3].isdigit():
            return int(keysym[3])
        return None

    def _on_rpg_key(self, event: tk.Event) -> None:
        global _rpg_key_learning, _rpg_key_result
        key = event.keysym
        if key in self._KEY_MODS:
            return

        # Modo aprendizado de tecla: captura e sai
        if _rpg_key_learning:
            _rpg_key_result   = key
            _rpg_key_learning = False
            return

        # Não aciona RPG se o foco está num campo de texto
        focused = self.focus_get()
        if isinstance(focused, (tk.Entry, tk.Spinbox, tk.Text)):
            return

        for rpg_id, entry in rpg_bank.items():
            if entry.get("tecla") == key:
                self._rpg_toggle(rpg_id)

        digit = self._keysym_to_digit(key)
        if digit is not None:
            for nota, entry in sound_bank.items():
                if entry.get("tecla_num") == digit:
                    tocar_nota(nota)

    # ── Aba RPG ───────────────────────────────────────────────────────────────

    def _build_rpg(self, p: tk.Frame) -> None:
        def sep():
            tk.Frame(p, bg=FG_DIM, height=1).pack(fill="x", padx=8, pady=6)

        def slabel(text: str):
            tk.Label(p, text=text, bg=BG2, fg=FG_DIM,
                     font=("TkDefaultFont", 7)).pack(anchor="w", padx=10, pady=(6, 0))

        slabel("SONS AMBIENTE")
        tk.Button(p, text="＋  Adicionar Som", command=self._rpg_adicionar,
                  bg=PAD_N, fg=GREEN, activebackground=PAD_H,
                  relief="flat", cursor="hand2", font=("TkDefaultFont", 9, "bold")
                  ).pack(fill="x", padx=10, pady=(4, 4), ipady=4)

        sep()

        slabel("LISTA  (clique p/ tocar / parar)")
        list_outer = tk.Frame(p, bg=BG2)
        list_outer.pack(fill="both", expand=True, padx=6, pady=(2, 6))

        cv = tk.Canvas(list_outer, bg=BG2, highlightthickness=0)
        sb = tk.Scrollbar(list_outer, orient="vertical", command=cv.yview,
                           bg=BG2, troughcolor=BG, activebackground=PAD_H)
        self._rpg_inner = tk.Frame(cv, bg=BG2)
        self._rpg_inner_win = cv.create_window((0, 0), window=self._rpg_inner, anchor="nw")
        cv.configure(yscrollcommand=sb.set)
        cv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._rpg_inner.bind("<Configure>", lambda _: cv.configure(
            scrollregion=cv.bbox("all")))
        cv.bind("<Configure>", lambda e: cv.itemconfig(
            self._rpg_inner_win, width=e.width))

        self._rpg_btn_widgets: dict[int, tk.Button] = {}
        self._rebuild_rpg_buttons()

    def _rebuild_rpg_buttons(self) -> None:
        for w in self._rpg_inner.winfo_children():
            w.destroy()
        self._rpg_btn_widgets.clear()
        for rpg_id, entry in sorted(rpg_bank.items()):
            self._rpg_create_btn(rpg_id, entry)

    def _rpg_create_btn(self, rpg_id: int, entry: dict) -> None:
        active = rpg_id in rpg_active_ids
        btn = tk.Button(
            self._rpg_inner,
            text=f"{'●' if active else '○'}  {entry['nome']}",
            command=lambda i=rpg_id: self._rpg_toggle(i),
            bg="#2d4a3e" if active else PAD_N,
            fg=GREEN if active else FG,
            activebackground=PAD_H, relief="flat", cursor="hand2",
            font=("TkDefaultFont", 9), anchor="w", justify="left",
        )
        btn.pack(fill="x", pady=2, padx=2, ipady=5)
        btn.bind("<Button-3>", lambda ev, i=rpg_id: self._rpg_context(i, ev))
        self._rpg_btn_widgets[rpg_id] = btn

    def _rpg_toggle(self, rpg_id: int) -> None:
        if rpg_id in rpg_active_ids:
            rpg_parar(rpg_id)
        else:
            rpg_tocar(rpg_id)

    def _rpg_context(self, rpg_id: int, event) -> None:
        entry     = rpg_bank.get(rpg_id, {})
        cc        = entry.get("cc_knob")
        knob_lbl  = f"Knob atual: CC{cc[1]}" if cc else "Aprender Knob MIDI"
        menu = tk.Menu(self, tearoff=0, bg=BG2, fg=FG,
                       activebackground=PAD_H, activeforeground=FG, bd=0)
        menu.add_command(label="Editar",       command=lambda: self._rpg_editar(rpg_id))
        menu.add_command(label="Cortar áudio", command=lambda: self._rpg_cortar(rpg_id))
        menu.add_command(label=knob_lbl,       command=lambda: self._rpg_aprender_knob(rpg_id))
        if cc:
            menu.add_command(label="Esquecer Knob",
                             command=lambda: self._rpg_esquecer_knob(rpg_id))
        menu.add_separator()
        menu.add_command(label="Remover", command=lambda: self._rpg_remover(rpg_id))
        menu.tk_popup(event.x_root, event.y_root)

    def _rpg_cortar(self, rpg_id: int) -> None:
        entry = rpg_bank.get(rpg_id)
        if entry is None:
            return
        dlg = DialogTrimAudio(self, entry["arquivo"])
        self.wait_window(dlg)
        if dlg.resultado:
            rpg_bank[rpg_id]["arquivo"] = dlg.resultado
            salvar_rpg_config()

    def _rpg_aprender_knob(self, rpg_id: int) -> None:
        global rpg_learn_id
        if midi_in is None:
            messagebox.showwarning("MIDI", "Conecte o MIDI antes de aprender.", parent=self)
            return
        rpg_learn_id = rpg_id

    def _rpg_esquecer_knob(self, rpg_id: int) -> None:
        if rpg_id in rpg_bank:
            rpg_bank[rpg_id]["cc_knob"] = None
            salvar_rpg_config()

    def _rpg_adicionar(self) -> None:
        dlg = DialogRpgSom(self)
        self.wait_window(dlg)
        if dlg.resultado is None:
            return
        new_id = max(rpg_bank.keys(), default=-1) + 1
        rpg_bank[new_id] = dlg.resultado
        salvar_rpg_config()
        self._rpg_create_btn(new_id, dlg.resultado)

    def _rpg_editar(self, rpg_id: int) -> None:
        entry = rpg_bank.get(rpg_id)
        if entry is None:
            return
        dlg = DialogRpgSom(self, dados=entry)
        self.wait_window(dlg)
        if dlg.resultado is None:
            return
        rpg_bank[rpg_id] = dlg.resultado
        salvar_rpg_config()
        self._rebuild_rpg_buttons()

    def _rpg_remover(self, rpg_id: int) -> None:
        nome = rpg_bank.get(rpg_id, {}).get("nome", "?")
        if not messagebox.askyesno("Confirmar", f"Remover '{nome}'?", parent=self):
            return
        rpg_parar(rpg_id)
        rpg_bank.pop(rpg_id, None)
        rpg_knob_vols.pop(rpg_id, None)
        salvar_rpg_config()
        self._rebuild_rpg_buttons()

    def _rpg_poll_buttons(self) -> None:
        # Sincroniza active_ids para sons não-loop que terminaram naturalmente
        with rpg_sounds_lock:
            live_ids = {s.rpg_id for s in rpg_sounds if s.fade_target > 0.0}
        stale = rpg_active_ids - live_ids - rpg_loading_ids
        rpg_active_ids.difference_update(stale)

        for rpg_id, btn in self._rpg_btn_widgets.items():
            active      = rpg_id in rpg_active_ids
            is_learning = (rpg_learn_id == rpg_id)
            entry       = rpg_bank.get(rpg_id, {})
            indicator   = "◌" if is_learning else ("●" if active else "○")
            btn.config(
                text=f"{indicator}  {entry.get('nome', '')}",
                bg="#2d4a3e" if active else (PAD_H if is_learning else PAD_N),
                fg=GREEN if active else (ORANGE if is_learning else FG),
            )

    # ── Fontes de áudio Discord ───────────────────────────────────────────────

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
        menu.add_command(label="Editar",       command=lambda: self._editar_nota(nota))
        menu.add_command(label="Cortar áudio", command=lambda: self._cortar_pad(nota))
        menu.add_command(label="Remover",      command=lambda: self._remover_nota(nota))
        menu.tk_popup(event.x_root, event.y_root)

    def _cortar_pad(self, nota: int) -> None:
        entry = sound_bank.get(nota)
        if entry is None:
            return
        dlg = DialogTrimAudio(self, entry["arquivo"])
        self.wait_window(dlg)
        if dlg.resultado:
            sound_bank[nota]["arquivo"] = dlg.resultado
            salvar_config()

    def _flash_pad(self, nota: int) -> None:
        btn = self._pad_buttons.get(nota)
        if btn:
            btn.config(bg=PAD_FL, fg=BG)
            self.after(180, lambda: btn.config(bg=PAD_N, fg=FG)
                       if nota in self._pad_buttons else None)

    # ── Fila de reprodução ────────────────────────────────────────────────────

    def _build_queue_panel(self, parent: tk.Frame) -> None:
        tk.Frame(parent, bg=FG_DIM, height=1).pack(fill="x")

        hdr = tk.Frame(parent, bg=BG)
        hdr.pack(fill="x", padx=10, pady=(4, 2))
        tk.Label(hdr, text="EM REPRODUÇÃO", bg=BG, fg=FG_DIM,
                 font=("TkDefaultFont", 7)).pack(side="left")
        self._lbl_queue_count = tk.Label(hdr, text="nenhum", bg=BG, fg=FG_DIM,
                                          font=("TkDefaultFont", 7))
        self._lbl_queue_count.pack(side="right")

        container = tk.Frame(parent, bg=BG)
        container.pack(fill="x", padx=10, pady=(0, 6))

        self._queue_rows: list[tuple[tk.Frame, tk.Label, tk.Canvas, tk.Label]] = []
        for _ in range(_QUEUE_MAX_ROWS):
            row = tk.Frame(container, bg=BG)
            name_lbl = tk.Label(row, text="", bg=BG, fg=FG,
                                font=("TkDefaultFont", 8), width=22, anchor="w")
            name_lbl.pack(side="left")
            bar = tk.Canvas(row, bg=BAR_BG, height=8, highlightthickness=0)
            bar.pack(side="left", fill="x", expand=True, padx=(4, 4))
            bar.create_rectangle(0, 0, 0, 8, fill=BAR_FG, outline="", tags="fill")
            pct_lbl = tk.Label(row, text="", bg=BG, fg=FG_DIM,
                               font=("TkDefaultFont", 7), width=5, anchor="e")
            pct_lbl.pack(side="left")
            self._queue_rows.append((row, name_lbl, bar, pct_lbl))

    def _update_queue(self) -> None:
        with active_sounds_lock:
            snapshot = [(s.name, s.pos, len(s.audio), BAR_FG)
                        for s in active_sounds]

        with rpg_sounds_lock:
            for s in rpg_sounds:
                if s.fade_vol > 0.0 or s.fade_target > 0.0:
                    color = ORANGE if s.fade_target <= 0.0 else GREEN
                    snapshot.append((s.name, s.pos, len(s.audio), color))

        total = len(snapshot)
        self._lbl_queue_count.config(
            text=(f"{total} son{'s' if total != 1 else ''}" if total else "nenhum")
        )

        visible = min(total, _QUEUE_MAX_ROWS)
        for i, (row, name_lbl, bar, pct_lbl) in enumerate(self._queue_rows):
            if i < visible:
                name, pos, length, color = snapshot[i]
                ratio = min(pos / max(length, 1), 1.0)
                name_lbl.config(text=(name[:22] if name else "—"))
                w = bar.winfo_width()
                if w > 1:
                    bar.coords("fill", 0, 0, int(w * ratio), 8)
                bar.itemconfig("fill", fill=color)
                pct_lbl.config(text=f"{int(ratio * 100)}%")
                row.pack(fill="x", pady=1)
            else:
                row.pack_forget()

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

        self._rpg_poll_buttons()
        self._update_queue()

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
        sound_bank[r["nota"]] = {"nome": r["nome"], "arquivo": r["arquivo"],
                                  "volume": r["volume"], "tecla_num": r["tecla_num"]}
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
        sound_bank[r["nota"]] = {"nome": r["nome"], "arquivo": arquivo,
                                  "volume": r["volume"], "tecla_num": r["tecla_num"]}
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
    carregar_rpg_config()
    iniciar_mixer()
    threading.Thread(target=playback_worker, daemon=True).start()
    threading.Thread(target=rpg_playback_worker, daemon=True).start()
    app = SoundboardApp()
    app.mainloop()


if __name__ == "__main__":
    main()
