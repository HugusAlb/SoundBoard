# SoundBoard

Soundboard com suporte a MIDI, sons ambiente para RPG, roteamento Discord e editor de áudio embutido. Desenvolvido em Python com Tkinter + sounddevice.

## Funcionalidades

### Pads de som (aba principal)
- Botões disparados por **nota MIDI** ou clique
- Suporte a múltiplos sons simultâneos com mixer em tempo real
- **Vibrato** via CC001 e **variação de velocidade** via Pitch Bend
- Flash visual no pad ao acionar
- Fila de reprodução com barra de progresso por som

### Sons RPG (aba RPG)
- Sons ambiente com **loop contínuo** e fade-in/fade-out suave (2 s)
- Ativação/parada por **nota MIDI aprendida** (botão "Aprender")
- Controle de volume individual por **knob MIDI** (CC)
- Sons não-loop reproduzidos uma vez e removidos automaticamente
- Indicador visual na lista (● ativo, ○ parado, ◌ aprendendo knob)
- Sons RPG aparecem na fila de reprodução: barra **verde** (tocando) ou **laranja** (fade-out)

### MIDI
- Conexão com qualquer porta MIDI do sistema; reconexão automática por nome ao reiniciar
- **Volume master** via CC aprendível ("Aprender knob")
- **Parada total** (stop all) via nota ou CC aprendível
- Joystick: CC001 → vibrato (LFO 5 Hz, profundidade até ±8%), Pitch Bend → velocidade de reprodução (0.5× – 2×)

### Roteamento Discord (Linux — PipeWire/PulseAudio)
- Cria sink virtual `sb_discord` + source virtual `sb_discord_mic`
- Combine-sink envia áudio para os alto-falantes reais **e** para o Discord simultaneamente
- Loopback do microfone físico direto para o canal Discord (sem feedback nos alto-falantes)
- Selecione `Soundboard_Mic` como microfone no Discord

### Editor de áudio (corte)
- Acessível via clique direito nos pads e nos sons RPG → **"Cortar áudio"**
- Visualização da **forma de onda** completa
- Dois marcadores vermelhos **arrastáveis** para definir início e fim do corte
- Campos de tempo em segundos editáveis manualmente
- **▶ Preview** — toca a seleção pelo mixer sem sair do diálogo
- **✂ Salvar corte** — salva `nome_cortado.ext` na mesma pasta e atualiza a referência automaticamente

## Dependências

```
pip install sounddevice soundfile scipy numpy python-rtmidi pydub
```

## Execução

```bash
python soundboard.py
```

## Arquivos de configuração

Salvos em `~/.soundboard/`:

| Arquivo | Conteúdo |
|---|---|
| `config.json` | Mapeamento nota MIDI → arquivo/volume dos pads |
| `settings.json` | Porta MIDI, CC volume master, CC/nota stop-all |
| `rpg.json` | Sons RPG: arquivo, volume, loop, nota MIDI de ativação, knob CC |

## Estrutura do código

```
soundboard.py
├── Globals / constantes
├── Persistência          — carregar/salvar config, settings, rpg
├── Engine de áudio       — callback sounddevice, ActiveSound, RpgActiveSound
├── Reprodução RPG        — rpg_tocar / rpg_parar / worker
├── MIDI                  — midi_callback, conectar, auto-reconectar
├── Roteamento Discord    — pactl load/unload módulos PulseAudio
├── Diálogos Tk
│   ├── DialogAdicionarSom
│   ├── DialogEditarSom
│   ├── DialogRpgSom      — nome, arquivo, volume, loop, nota MIDI, knob CC
│   ├── DialogTrimAudio   — waveform, marcadores, preview, salvar corte
│   └── DialogMidi
└── SoundboardApp (janela principal)
    ├── Aba Controles     — MIDI, volume master, stop-all, vibrato, velocidade
    ├── Aba Discord
    └── Aba RPG
```
