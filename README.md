# 🎤 PalcoLivre — Karaokê Open Source Completo

O **PalcoLivre** é uma plataforma de karaokê **100% gratuita e de código aberto**, construída sobre a base sólida do **PiKaraoke** e turbinada com os melhores recursos de **VS Karaoke 5.0**, **Frank Karaoke**, **PWA Karaoke**, **Karaokeando** e **UltraStar Deluxe**.

---

## ✨ O que o PalcoLivre faz

### 1. Acervo Híbrido (YouTube + Arquivos Locais)
* **YouTube integrado sem chave de API:** Busca inteligente que prioriza versões *karaokê / videokê / instrumental* e baixa/reproduz automaticamente via `yt-dlp`.
* **Arquivos Locais:** Coloque seus `.mp4`, `.mkv`, `.avi`, `.mp3+.cdg` (ou `.zip`) na pasta `musicas/` dentro deste projeto — funciona até offline!
* **Mudança de Tonalidade (Pitch Shift):** Altere o tom da música em semitons (-12 a +12) pelo celular ou Modo Operador.

### 2. Interatividade em Tempo Real pelo Celular (QR Code)
* **Zero instalação de app:** Os convidados escaneiam o QR Code na tela da TV e abrem direto no navegador do celular.
* **Reações ao vivo na TV:** Botões de 1 toque (🔥 👏 ❤️ 🌟 🎤 😂 🤯 🍺 🍅) que sobem flutuando na TV com o nome de quem mandou — e dão bônus na nota!
* **Recados / Comentários na TV:** Envio de mensagens em tempo real para a tela (com opção de **moderação pelo anfitrião** no Modo Operador).
* **Votação da Plateia (1 a 5 estrelas):** Todos na festa votam durante a apresentação e a média da plateia entra na nota final!
* **Playlists Salvas:** Crie playlists (*Churrasco Sertanejo*, *Rock 90s*, etc.) misturando músicas locais e links do YouTube e jogue tudo na fila com 1 clique (normal ou aleatório).
* **Suporte a Duetos:** Marque quando duas pessoas cantarem juntas para salvar o placar em dupla.

### 3. Motor de Pontuação Real por Microfone (Zero Atraso no Bluetooth!)
Inspirado no **Frank Karaoke** + **UltraStar Deluxe**:
* **Filtro Passa-Banda IIR (200–3500 Hz)** para cortar graves da caixa de som e pratos de bateria, focando na voz.
* **Detector de Pitch YIN acelerado via FFT (NumPy):** Roda leve na CPU do notebook, sem precisar de placa de vídeo dedicada.
* **Baseline Adaptativo de Ruído (percentil 25):** Aprende o volume ambiente da caixa de som e só pontua quando alguém está realmente cantando (e tem botão **"Calibrar Ruído Ambiente"** no Modo Operador).
* **Pitch Oracle + UltraStar `.txt`:** Extrai referência de pitch automaticamente em cache via FFmpeg ou lê arquivos de notas UltraStar `.txt` ao lado da música local!
* **5 Modos de Pontuação:**
  1. **Modo Festa (Mic + Plateia):** Combina 70% microfone + 30% votos da plateia + bônus de reações (se não houver microfone ativo, usa os votos da plateia automaticamente!).
  2. **Afinação Precisa:** Precisão tonal nota por nota.
  3. **Contorno Melódico:** Desenho da melodia (subidas e descidas).
  4. **Intervalos Musicais:** Qualidade das transições entre notas.
  5. **Combo / Sequência:** Multiplicador de pontos por notas afinadas seguidas.

### 4. Modo Operador (Duas Telas), Torneio e Modo Foto
* **Modo Operador (`/operator`):** Painel completo no notebook enquanto a TV fica limpa no `/splash` — controle de player, tom, microfone ao vivo, medidor de nota musical, moderação de recados e placar.
* **Placar & Torneio (`/leaderboard`):** Pódio 🥇🥈🥉, melhores notas, média por cantor, detalhamento (Mic + Plateia + Reações) e modo Torneio da festa.
* **Modo Foto (Webcam):** Tire fotos dos cantores direto do Modo Operador com marca d'água da nota e salve na galeria local!

---

## 💿 Instalação (Windows)

1. Baixe **`PalcoLivre-<versão>-setup.exe`** na [última release](https://github.com/HeitorBoracine/PalcoLivre/releases/latest).
2. Execute o instalador. Ele instala só para o seu usuário (não pede senha de administrador), prepara o FFmpeg, o Python e as dependências (precisa de internet, leva alguns minutos) e cria os atalhos **Palco Livre** no Menu Iniciar e na Área de Trabalho.
3. Abra o **Palco Livre**. Suas músicas ficam em `Documentos\PalcoLivre\musicas`.

> O Windows pode mostrar o aviso "O Windows protegeu o computador" (SmartScreen), porque o instalador não é assinado digitalmente. Clique em **Mais informações → Executar assim mesmo**.

## 🚀 Como iniciar (sem instalar, a partir do código)

1. Dê um **duplo clique** em `iniciar_palcolivre.bat` (ou execute `.\iniciar_palcolivre.ps1` no PowerShell).
2. A tela da TV abrirá em `http://localhost:5555/splash` (arraste para a TV via HDMI ou transmita a aba pelo Chrome para o Chromecast).
3. No notebook, abra o **Modo Operador** em `http://localhost:5555/operator`.
4. Os convidados conectam no Wi-Fi e escaneiam o **QR Code** que aparece na TV!

---

## 🎙️ Como ligar seus 2 microfones P10 + Caixa Bluetooth (ZERO atraso!)

> **Importante:** Nunca devolva o áudio do microfone para a caixa via Bluetooth (o Bluetooth causa atraso de ~200ms na voz).

No **PalcoLivre**, a captura de microfone do servidor é **somente para análise e pontuação** (não devolve o som para a caixa):
1. Use um **divisor Y P10** na saída do receptor dos seus 2 microfones:
   * **Ponta 1:** continua plugada direto na **Caixa de Som** (sua voz sai ao vivo com atraso ZERO!).
   * **Ponta 2:** entra numa **plaquinha de som USB (entrada Mic P2)** ligada no notebook.
2. No **Modo Operador** (`/operator`), selecione a placa USB e marque **"Ativar captura de microfone no notebook"**.
3. Pronto! O notebook analisa a voz limpa para dar nota real (solo ou nota da dupla), enquanto a voz continua saindo instantânea na caixa de som!

*(Sem o divisor Y, você ainda pode usar a página `/mic` no navegador do notebook ou contar com a Votação da Plateia + Reações no Modo Festa!)*


---

## 🔄 Atualizações

Na aba **Informações** (como anfitrião), o cartão **Atualizações** mostra a versão instalada e o botão **"Verificar atualizações"**. Ele compara com a última *release* publicada no GitHub:

* **Igual:** você já está na versão mais recente.
* **Mais antiga:** aparece o que mudou e o botão **"Atualizar agora"**, que baixa a nova versão, instala (atualizando as dependências se preciso) e oferece **"Reiniciar agora"**.
* **Mais nova:** é uma versão de desenvolvimento, mais nova que a última publicada.

Suas músicas (`musicas/`), o ambiente `.venv` e suas configurações não são tocados. Os arquivos substituídos ficam salvos em `.update_backup/`.

## 📜 Licença e créditos

O PalcoLivre é um projeto derivado do [PiKaraoke](https://github.com/vicwomg/pikaraoke) (Vic Wong e colaboradores) e é distribuído sob a **GNU GPL v3**, a mesma licença do projeto original. Veja o arquivo [`LICENSE`](LICENSE).
