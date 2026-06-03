# Soundboard CLI — Especificações

## Visão geral

Soundboard pelo terminal com suporte a teclado MIDI, reprodução assíncrona e persistência de configuração.

---

## Estruturas de dados

### 1. Dicionário — Banco de sons

Mapeia nota MIDI (int) para os metadados do som (dict).

```python
sound_bank: dict[int, dict] = {
    36: {"nome": "Risada",    "arquivo": "/home/hugo/sons/risada.mp3",    "volume": 1.0},
    37: {"nome": "Suspense",  "arquivo": "/home/hugo/sons/suspense.mp3",  "volume": 0.8},
}
```

**Justificativa:** acesso O(1) por nota MIDI — ideal para o callback MIDI que precisa ser rápido.

---

### 2. Fila — Reprodução assíncrona

```python
from queue import Queue
playback_queue: Queue = Queue()
```

**Justificativa:** desacopla o callback MIDI (produtor) da reprodução de áudio (consumidor). Evita travamentos quando múltiplos pads são acionados em sequência.

**Fluxo:**
```
Pad pressionado → callback MIDI → playback_queue.put(arquivo, volume)
                                         ↓
                              thread worker → pygame.mixer.Sound().play()
```

---

## Módulos necessários

| Módulo         | Uso                              | Instalação                              |
|----------------|----------------------------------|-----------------------------------------|
| `rtmidi`       | Leitura de eventos MIDI          | `pip install python-rtmidi`             |
| `pygame.mixer` | Reprodução de áudio              | `pip install pygame`                    |
| `threading`    | Thread do worker da fila         | stdlib                                  |
| `queue`        | Fila de reprodução               | stdlib                                  |
| `json`         | Persistência da configuração     | stdlib                                  |
| `pathlib`      | Manipulação de caminhos          | stdlib                                  |

---

## Arquitetura de funções

### Persistência
- `carregar_config()` — lê `~/.soundboard/config.json` e popula `sound_bank`
- `salvar_config()` — serializa `sound_bank` para JSON (chaves como string)

### Reprodução
- `playback_worker()` — thread daemon que consome `playback_queue` em loop
- `tocar_nota(nota: int)` — busca nota no `sound_bank` e empurra na fila

### MIDI
- `midi_callback(message, _)` — chamado pelo rtmidi; filtra `status 144` (teclas) e `153` (pads); chama `tocar_nota()`
- `iniciar_midi()` — abre porta USB MIDI; registra o callback

### Interface CLI
- `listar_sons()` — tabela com nota, nome, arquivo e volume
- `adicionar_som()` — input interativo: nota, nome, caminho, volume; valida existência do arquivo
- `remover_som()` — remove entrada do `sound_bank` por nota
- `tocar_manual()` — toca som por nota sem precisar do MIDI
- `menu_principal()` — exibe as opções
- `main()` — inicializa mixer, worker, MIDI e loop do menu

---

## Constantes

```python
MIDI_NOTE_ON_CH1  = 144   # teclas (canal 1)
MIDI_NOTE_ON_CH10 = 153   # pads   (canal 10 — percussão padrão MIDI)
CONFIG_FILE = Path.home() / ".soundboard" / "config.json"
```

---

## Inicialização do mixer

```python
pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=512)
pygame.mixer.set_num_channels(16)  # até 16 sons simultâneos
```

`buffer=512` mantém a latência baixa.

---

## Fluxo principal (main)

1. `carregar_config()`
2. `pygame.mixer.init()`
3. Inicia thread `playback_worker` (daemon)
4. `iniciar_midi()` — conecta o teclado
5. Loop do menu — opções 1–4 e 0 para sair
6. `finally` — fecha porta MIDI, encerra mixer

---

## Roteamento de áudio (Discord)

Para o Discord ouvir o soundboard, aponte o processo Python para um sink combinado no `pavucontrol`:

```bash
pactl load-module module-null-sink sink_name=combined sink_properties=device.description=Combined
pactl load-module module-loopback source=alsa_input.usb-Generalplus_Trust_HS-201-00.mono-fallback sink=combined
```

No **pavucontrol → Reprodução**, selecione `combined` para o processo Python.
No **Discord → Voz e Vídeo**, selecione `Monitor of Combined` como entrada.

---

## Formatos de áudio suportados

`mp3`, `wav`, `ogg` — qualquer formato suportado pelo `pygame.mixer`.
