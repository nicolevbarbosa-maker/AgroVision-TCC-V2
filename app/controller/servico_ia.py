import os
import time
import threading
import requests
import cv2
import numpy as np
import serial

# Silencia avisos do OpenCV e TensorFlow
os.environ["OPENCV_LOG_LEVEL"] = "ERROR"
os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"

import tf_keras as keras

class CustomDepthwiseConv2D(keras.layers.DepthwiseConv2D):
    def __init__(self, *args, **kwargs):
        kwargs.pop('groups', None)
        super().__init__(*args, **kwargs)

BASE_URL = "http://127.0.0.1:8000"
API_URL = f"{BASE_URL}/salvar-analise"
LIVE_IA_URL = f"{BASE_URL}/salvar-analise-live"
MOSAICO_URL = f"{BASE_URL}/gerar-mosaico"
TILE_URL = f"{BASE_URL}/salvar-tile"
STATUS_URL = f"{BASE_URL}/mapeamento/status"
PARAR_URL = f"{BASE_URL}/mapeamento/parar"

# --- CONFIGURAÇÃO DA MESA PNEUMÁTICA ---
PORTA_SERIAL = "COM6"
BAUD_RATE = 115200
esp_serial = None

try:
    esp_serial = serial.Serial(PORTA_SERIAL, BAUD_RATE, timeout=5)
    time.sleep(2.0)  # Aguarda o boot da NodeMCU ao abrir a Serial
    print(f"🔌 [Hardware] Conectado à mesa pneumática na {PORTA_SERIAL}!")
except Exception as e:
    print(f"⚠️ [Hardware] Mesa não conectada na {PORTA_SERIAL} (rodando em modo simulação): {e}")

def enviar_comando_mesa(cmd: str):
    """Envia um comando de 1 caractere para a NodeMCU e aguarda confirmação."""
    if esp_serial and esp_serial.is_open:
        try:
            esp_serial.reset_input_buffer()
            esp_serial.write(cmd.encode('utf-8'))
            resposta = esp_serial.readline().decode('utf-8', errors='ignore').strip()
            if resposta:
                print(f"⚙️ [Mesa] Comando '{cmd}' -> {resposta}")
        except Exception as e:
            print(f"⚠️ [Mesa] Falha na comunicação serial: {e}")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MODEL_PATH = os.path.join(BASE_DIR, "keras_model.h5")
LABELS_PATH = os.path.join(BASE_DIR, "labels.txt")

frame_atual = None
frame_sequencia = 0
lock_frame = threading.Lock()
fps_real = 0
modelo_carregado = False
model = None
class_names = []

try:
    if os.path.exists(MODEL_PATH) and os.path.exists(LABELS_PATH):
        with open(LABELS_PATH, "r", encoding="utf-8") as f:
            class_names = [line.strip().split(' ', 1)[-1] for line in f.readlines() if line.strip()]
        
        model = keras.models.load_model(MODEL_PATH, compile=False, custom_objects={'DepthwiseConv2D': CustomDepthwiseConv2D})
        modelo_carregado = True
        print(f"🧠 [IA] Modelo Keras (.h5) carregado! Classes encontradas: {class_names}")
    else:
        print("⚠️ [IA] Arquivos do modelo não encontrados.")
except Exception as e:
    print(f"⚠️ [IA] Erro ao carregar modelo: {e}")

def classificar_frame(frame):
    """Classifica a imagem mantendo os nomes EXATOS do Teachable Machine."""
    if frame is None or not modelo_carregado:
        return "Solo Limpo", "OK", 0.99

    frame_rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
    h, w = frame_rgb.shape[:2]
    lado = min(h, w)
    y0, x0 = (h - lado) // 2, (w - lado) // 2
    frame_crop = frame_rgb[y0:y0 + lado, x0:x0 + lado]

    img_resized = cv2.resize(frame_crop, (224, 224), interpolation=cv2.INTER_AREA)
    img_array = np.asarray(img_resized, dtype=np.float32).reshape(1, 224, 224, 3)
    img_normalized = (img_array / 127.5) - 1.0

    prediction = model.predict(img_normalized, verbose=0)
    index = int(np.argmax(prediction))
    label_exata = class_names[index] if index < len(class_names) else "Desconhecido"
    confianca = float(prediction[0][index])

    label_lower = label_exata.lower()

    if "erva" in label_lower or "daninha" in label_lower:
        status = "CRÍTICO"
    else:
        status = "OK"

    return label_exata, status, round(confianca, 2)

def capturar_e_transmitir_video():
    """Lê a webcam e mede os frames recebidos sem bloquear no upload HTTP."""
    global frame_atual, frame_sequencia, fps_real

    cap = cv2.VideoCapture(0)
    if not cap.isOpened():
        fps_real = 0
        print("❌ Erro ao abrir a webcam.")
        cap.release()
        return

    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    contagem = 0
    inicio_janela = time.perf_counter()

    try:
        while True:
            ret, frame = cap.read()
            agora = time.perf_counter()


            if ret and frame is not None:
                h, w = frame.shape[:2]
                lado = int(min(h, w) * 0.65)
                y0, x0 = (h - lado) // 2, (w - lado) // 2
                frame_zoom = frame[y0:y0 + lado, x0:x0 + lado]

                with lock_frame:
                    frame_atual = frame_zoom.copy()
                    frame_sequencia += 1
                contagem += 1

            decorrido = agora - inicio_janela
            if decorrido >= 1.0:
                fps_real = int(round(contagem / decorrido))
                contagem = 0
                inicio_janela = agora

            if not ret or frame is None:
                time.sleep(0.005)   
    finally:
        cap.release()

def enviar_frames_para_api():
    """Envia o frame mais recente em uma thread separada da captura da webcam."""
    ultima_sequencia_enviada = -1

    while True:
        with lock_frame:
            sequencia = frame_sequencia
            frame = frame_atual.copy() if frame_atual is not None else None

        if frame is None or sequencia == ultima_sequencia_enviada:
            time.sleep(0.005)
            continue

        try:
            sucesso, buffer = cv2.imencode(
                ".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 82]
            )
            if sucesso:
                requests.post(
                    f"{BASE_URL}/upload-frame",
                    files={"file": ("frame.jpg", buffer.tobytes(), "image/jpeg")},
                    timeout=0.5
                )
        except Exception:
            time.sleep(0.05)
        finally:
            ultima_sequencia_enviada = sequencia

def loop_ia_tempo_real():
    """Roda a predição da IA em tempo real em segundo plano."""
    while True:
        with lock_frame:
            frame_copia = frame_atual.copy() if frame_atual is not None else None

        if frame_copia is not None:
            praga_exata, status, confianca = classificar_frame(frame_copia)
            try:
                requests.post(LIVE_IA_URL, json={
                    "praga_nome": praga_exata,
                    "status": status,
                    "confianca": confianca,
                    "fps": fps_real
                }, timeout=0.1)
            except Exception:
                pass

        time.sleep(0.15)

def verificar_mapeamento_ativo():
    try:
        res = requests.get(STATUS_URL, timeout=1)
        if res.status_code == 200:
            return res.json().get("ativo", False)
    except Exception:
        pass
    return False

def desligar_mapeamento_no_backend():
    try:
        requests.post(PARAR_URL, timeout=1)
    except Exception:
        pass

def registrar_ponto(x: int, y: int):
    """Captura o frame atual no ponto (x, y), aplica zoom central e registra no MySQL."""
    with lock_frame:
        frame_copia = frame_atual.copy() if frame_atual is not None else None

    if frame_copia is not None:

        try:
            sucesso, tile_buffer = cv2.imencode(
                ".jpg", frame_copia, [cv2.IMWRITE_JPEG_QUALITY, 92]
            )
            if sucesso:
                resposta_tile = requests.post(
                    TILE_URL,
                    data={"x": x, "y": y},
                    files={
                        "file": (
                            f"tile_x{x}_y{y}.jpg",
                            tile_buffer.tobytes(),
                            "image/jpeg"
                        )
                    },
                    timeout=2
                )
                resposta_tile.raise_for_status()
        except Exception as e:
            print(f"⚠️ Erro ao salvar foto do ponto X:{x} Y:{y}: {e}")

    praga_exata, status, confianca = classificar_frame(frame_copia)

    payload = {
        "setor": f"Ponto X:{x} Y:{y}",
        "posicao_x": x,
        "posicao_y": y,
        "praga_nome": praga_exata,
        "confianca": confianca,
        "status": status,
        "fase": "VARREDURA"
    }

    try:
        requests.post(API_URL, json=payload, timeout=2)
        print(f"📍 [Ponto X:{x} Y:{y}] Registrado: {praga_exata} ({int(confianca*100)}%)")
    except Exception as e:
        print(f"⚠️ Erro ao enviar para API: {e}")

def iniciar_servico():
    t_video = threading.Thread(
        target=capturar_e_transmitir_video, daemon=True, name="captura-webcam"
    )
    t_video.start()

    t_upload = threading.Thread(
        target=enviar_frames_para_api, daemon=True, name="upload-video"
    )
    t_upload.start()

    t_ia = threading.Thread(
        target=loop_ia_tempo_real, daemon=True, name="classificacao-ia"
    )
    t_ia.start()

    print("\n🤖 [Serviço IA] Pronto e monitorando as 4 classes do Teachable Machine em tempo real!\n")

    while True:
        while not verificar_mapeamento_ativo():
            time.sleep(0.5)

        print("\n🚀 [Mapeamento Iniciado] Iniciando varredura física em zigue-zague (4x3)...")
        mapeamento_cancelado = False

        # --- ROTA 1: Coluna Y = 0 (Ida: X = 0 -> 1 -> 2 -> 3 em 6 segundos) ---
        enviar_comando_mesa('1')
        time.sleep(0.4)
        for x in range(4):
            if not verificar_mapeamento_ativo():
                mapeamento_cancelado = True
                break
            registrar_ponto(x, 0)
            if x < 3:
                time.sleep(1.55)    

        # --- DESLOCAMENTO LATERAL 1: Vai para o meio (Coluna Y = 1) ---
        if not mapeamento_cancelado:
            enviar_comando_mesa('3')
            time.sleep(0.3)

        # --- ROTA 2: Coluna Y = 1 (Volta: X = 3 -> 2 -> 1 -> 0 em 6 segundos) ---
        if not mapeamento_cancelado:
            enviar_comando_mesa('2')
            time.sleep(0.4)
            for x in [3, 2, 1, 0]:
                if not verificar_mapeamento_ativo():
                    mapeamento_cancelado = True
                    break
                registrar_ponto(x, 1)
                if x > 0:
                    time.sleep(1.55)

        # --- DESLOCAMENTO LATERAL 2: Vai para o extremo (Coluna Y = 2) ---
        if not mapeamento_cancelado:
            enviar_comando_mesa('4')
            time.sleep(0.3)

        # --- ROTA 3: Coluna Y = 2 (Ida: X = 0 -> 1 -> 2 -> 3 em 6 segundos) ---
        if not mapeamento_cancelado:
            enviar_comando_mesa('1')
            time.sleep(0.4)
            for x in range(4):
                if not verificar_mapeamento_ativo():
                    mapeamento_cancelado = True
                    break
                registrar_ponto(x, 2)
                if x < 3:
                    time.sleep(1.55)

        # --- RETORNO AO PONTO DE PARTIDA (Volta X em 6s e lateral inteira em 4s) ---
        enviar_comando_mesa('0')
        time.sleep(6.2)

        if not mapeamento_cancelado:
            print("\n✅ [Mapeamento Concluído] Gerando mosaico...")
            try:
                requests.get(MOSAICO_URL, timeout=5)
            except Exception:
                pass
            desligar_mapeamento_no_backend()
        else:
            print("\n🛑 Mapeamento Interrompido.")

        time.sleep(1.0)

if __name__ == "__main__":
    iniciar_servico()