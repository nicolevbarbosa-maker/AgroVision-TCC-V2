# AgroVision 2.0 · Guia de início

Este guia leva o projeto do zero até a bancada funcionando: onde fica cada parte, o que instalar,
o que configurar, como conectar a NodeMCU (ESP8266), a webcam e a mesa pneumática e como subir o
sistema. No fim há uma lista de problemas comuns e como resolver cada um.

Tudo foi pensado para **Windows**, num único notebook que roda a API FastAPI, a Visão Computacional
(OpenCV + TensorFlow/Keras), o banco MySQL e o frontend web.

---

## 1. Estrutura do projeto

```text
AgroVision-TCC-V2/
├── app/
│   ├── controller/
│   │   ├── main.py                      API REST (FastAPI), streaming MJPEG e geração do ortomosaico
│   │   ├── servico_ia.py                Visão Computacional, inferência Keras, controle serial (ESP) e tiles
│   │   ├── keras_model.h5               modelo neural treinado (Árvore, Erva Daninha, Solo Limpo)
│   │   └── labels.txt                   rótulos das classes do modelo Keras
│   ├── model/
│   │   ├── database.py                  conexão MySQL e consultas do histórico
│   │   └── ia/                          cópia de respaldo do modelo neural
│   └── view/
│       ├── index.html                   dashboard principal de monitoramento e controle
│       ├── style.css                    estilos do dashboard
│       ├── script.js                    lógica de interface, gráficos, telemetria e modal do mosaico
│       ├── login.html / login.css       tela de autenticação
│       ├── permissao.html               controle de permissões
│       ├── maquete_base.jpg             imagem de referência georreferenciada com os 9 alvos (GCPs)
│       ├── logo.png / login-fundo.png   identidade visual
│       └── agrovision_tiles_4x4/        tiles capturados na varredura, ortomosaico_limpo.jpg e ortomosaico_detectado.jpg
├── docs/
│   ├── exemplos/                        imagens de referência e testes
│   ├── MER_BANCO_DE_DADOS.txt           modelagem entidade-relacionamento do MySQL
│   ├── Link Excel.txt                   link da planilha auxiliar de métricas
│   └── Retro e Review 29-09-2026.txt    registros de acompanhamento do TCC
├── scripts/
│   ├── setup_banco.py                   criação automática do banco de dados e tabelas no MySQL
│   └── teste_mosaico.py                 teste isolado da costura e geração do ortomosaico
├── .env.example                         modelo de variáveis de ambiente
├── .gitignore
├── Link_Excel
└── README.md
```

### Como as partes conversam

1. O usuário clica em **Iniciar Mapeamento** no dashboard (`index.html`), que envia `POST /mapeamento/iniciar` para a API **FastAPI** (`main.py`).
2. A API limpa os tiles antigos em `app/view/agrovision_tiles_4x4/` e ativa a flag `mapeamento_ativo = True`.
3. O serviço **`servico_ia.py`** detecta o início da varredura e envia comandos via **porta serial USB (PySerial)** para a **NodeMCU (ESP8266)**.
4. A **ESP8266** aciona o bloco de válvulas pneumáticas para movimentar a mesa cartesiana XY em grade de **4 linhas × 3 colunas (12 setores)**.
5. Durante todo o trajeto, a **webcam USB** captura os quadros da maquete:
   - O modelo **TensorFlow/Keras** (`keras_model.h5`) classifica cada quadro em tempo real (**Árvore**, **Erva Daninha** ou **Solo Limpo**);
   - Os quadros são enviados via `POST /upload-frame` para exibição ao vivo no dashboard (`/video_feed` MJPEG);
   - Cada leitura de setor é gravada no **MySQL** (`POST /salvar-analise`) e cada recorte de quadrante é enviado para `POST /salvar-tile`.
6. Ao final da varredura, o usuário clica em **Gerar Mosaico** (`GET /gerar-mosaico`):
   - O OpenCV alinha os 12 tiles sobre `maquete_base.jpg` usando os **9 alvos fotogramétricos (GCPs)** via `cv2.matchTemplate` e filtragem espectral **HSV/RGB**;
   - Em seguida, executa segmentação morfológica e **inferência em lote (batch)** com o `keras_model.h5`, desenhando caixas laranjas sobre cada foco de erva daninha e salvando `ortomosaico_limpo.jpg` e `ortomosaico_detectado.jpg`.

---

## 2. O que instalar no PC (uma vez)

| Programa | Para quê | Observação |
|---|---|---|
| **Python 3.12** (64 bits) | backend FastAPI, OpenCV, Keras e Serial | Marque "Add Python to PATH"; use `py -3.12` se houver outra versão instalada |
| **MySQL 8** (ou MariaDB / XAMPP) | banco de dados relacional | Anote a senha do usuário `root` e deixe o serviço rodando |
| **Driver USB-Serial (CH340 / CP2102)** | comunicação com a NodeMCU (ESP8266) | Necessário para o Windows reconhecer a porta `COM` |
| **Arduino IDE 2** | gravar o firmware da NodeMCU (opcional, já gravado) | Com o pacote **esp8266 by ESP8266 Community** |
| **VS Code + Extensão Live Server** | servir os arquivos estáticos de `app/view/` | Roda na porta `5500` ou `5501` |

---

## 3. Banco de dados (MySQL)

Certifique-se de que o serviço **MySQL80** (em `services.msc` ou XAMPP) está **Em execução** antes de subir a API.

Para criar o banco e a tabela `historico` automaticamente, execute a partir da raiz do projeto:

```powershell
py -3.12 scripts/setup_banco.py
```

Se precisar criar ou resetar o banco manualmente no MySQL Workbench ou terminal:

```sql
DROP DATABASE IF EXISTS agrovision;
CREATE DATABASE agrovision CHARACTER SET utf8mb4;
```

*(Depois rode `py -3.12 scripts/setup_banco.py` novamente para recriar as tabelas.)*

---

## 4. Configuração do ambiente (`.env`)

Na raiz do projeto, crie o arquivo `.env` a partir do modelo:

```powershell
copy .env.example .env
```

Abra o `.env` e preencha as credenciais do seu MySQL local:

| Variável | O que colocar | Exemplo |
|---|---|---|
| `DB_HOST` | endereço do servidor MySQL | `localhost` |
| `DB_USER` | usuário do banco | `root` |
| `DB_PASSWORD` | senha do MySQL configurada no PC | `sua_senha` |
| `DB_NAME` | nome do banco de dados | `agrovision` |
| `DB_PORT` | porta padrão do MySQL | `3306` |

**Nunca envie o `.env` para o GitHub.** Ele já está listado no `.gitignore`.

---

## 5. Hardware e Maquete Física

### 5.1 Conexões USB no Notebook
1. **NodeMCU (ESP8266):** conecte o cabo micro-USB na porta USB do notebook.
   - Abra o **Gerenciador de Dispositivos** (`Win + X`) > **Portas (COM e LPT)** e confirme a porta atribuída (padrão configurada no projeto: `COM6`).
   - Se o Windows atribuir outro número (ex.: `COM3` ou `COM4`), atualize a constante da porta serial no início de `app/controller/servico_ia.py`.
2. **Webcam USB:** conecte a câmera fixada no suporte superior da mesa cartesiana.
   - Se o notebook tiver webcam integrada (`índice 0`), a webcam USB externa geralmente assume o `índice 1`.

### 5.2 Alimentação Pneumática e GCPs
1. Ligue a fonte de alimentação das válvulas solenoides / compressor pneumático da mesa XY.
2. Verifique se os **9 discos brancos circulares (GCPs — Ground Control Points)** estão firmes nos 4 cantos, nas 4 bordas médias e no centro exato da maquete.
3. Caso altere a posição das plantas na maquete física, tire uma nova foto superior perpendicular (sem cabos na frente), recorte nas bordas internas da caixa e substitua `app/view/maquete_base.jpg`.

---

## 6. Ordem para ligar tudo no dia da apresentação

### Passo 1 — Conferir MySQL e Hardware
1. Confirme em **Serviços (`services.msc`)** que o **MySQL** está rodando.
2. Conecte os cabos USB da **NodeMCU** e da **webcam** e ligue a alimentação pneumática da mesa.

### Passo 2 — Subir a API FastAPI (Terminal 1)
Abra o terminal na raiz do projeto (`AgroVision-TCC-V2`) e execute:

```powershell
py -3.12 -m uvicorn app.controller.main:app --reload
```

Teste rápido no navegador: acesse `http://127.0.0.1:8000/health`. Deve retornar:
```json
{"api": "online", "database": "conectado"}
```

### Passo 3 — Subir o Serviço de IA, Câmera e Serial (Terminal 2)
Abra um segundo terminal na raiz do projeto e execute:

```powershell
py -3.12 app/controller/servico_ia.py
```

Aguarde no terminal a confirmação de carregamento do `keras_model.h5`, abertura da câmera e conexão serial com a ESP.

### Passo 4 — Abrir o Dashboard Web
1. No VS Code, clique com o botão direito em `app/view/index.html` > **Open with Live Server** (abrirá em `http://127.0.0.1:5500/app/view/index.html` ou porta `5501`).
2. Confirme que o vídeo ao vivo da maquete aparece no quadro principal.
3. Clique em **Iniciar Mapeamento** para executar a varredura dos 12 setores e, ao finalizar, clique em **Gerar Mosaico** para visualizar e baixar o ortomosaico com as detecções.

---

## 7. Problemas comuns e soluções

| Sintoma | Causa | Solução |
|---|---|---|
| `GET /health` retorna erro 503 (`Banco MySQL Indisponível`) | Serviço do MySQL parado ou senha incorreta no `.env` | Inicie o MySQL em `services.msc` e confira `DB_PASSWORD` no `.env` |
| `SerialException: could not open port 'COM6'` | Porta USB mudou ou Arduino Serial Monitor está aberto | Feche qualquer monitor serial, veja a porta atual no Gerenciador de Dispositivos e ajuste em `servico_ia.py` |
| Vídeo ao vivo abre a câmera do notebook em vez da mesa | Índice da câmera (`0` vs `1`) invertido | Altere o índice do `cv2.VideoCapture(...)` em `servico_ia.py` |
| Erro de `DepthwiseConv2D` ou `groups` ao carregar `keras_model.h5` | Incompatibilidade entre versão do Keras do Teachable Machine e TF local | Mantenha `tf_keras` instalado e a classe `CustomDepthwiseConv2D` já configurada em `main.py` e `servico_ia.py` |
| Ortomosaico desalinhado ou com fundo duplicado | `maquete_base.jpg` desatualizada ou alvos brancos (GCPs) deslocados | Reposicione os 9 discos brancos nos pontos da grade e atualize `app/view/maquete_base.jpg` com foto tirada de cima |
| Quadradinhos não marcam ervas daninhas no mosaico | Iluminação muito estourada ou muito escura alterando o canal HSV | Garanta iluminação uniforme na maquete e confira a faixa HSV `(24, 45, 55)` a `(85, 255, 255)` em `detectar_pragas_no_mosaico()` no `main.py` |
| Comando `python` abre Python 3.14 e dá erro de bibliotecas | Múltiplas versões do Python instaladas no Windows | Execute sempre explicitamente com `py -3.12` |