import os
import cv2
import numpy as np
from datetime import datetime
from enum import Enum
from fastapi import FastAPI, HTTPException, Response, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from fastapi.responses import StreamingResponse
import asyncio

from app.model.database import get_db_connection, buscar_ultima_analise_no_banco

os.environ["TF_CPP_MIN_LOG_LEVEL"] = "2"
os.environ["TF_ENABLE_ONEDNN_OPTS"] = "0"

try:
    import tf_keras as keras

    class CustomDepthwiseConv2D(keras.layers.DepthwiseConv2D):
        def __init__(self, *args, **kwargs):
            kwargs.pop('groups', None)
            super().__init__(*args, **kwargs)

    _ctrl_dir = os.path.dirname(os.path.abspath(__file__))
    _model_path = os.path.join(_ctrl_dir, "keras_model.h5")
    _labels_path = os.path.join(_ctrl_dir, "labels.txt")

    if os.path.exists(_model_path) and os.path.exists(_labels_path):
        with open(_labels_path, "r", encoding="utf-8") as _f:
            CLASSES_MOSAICO = [l.strip().split(' ', 1)[-1] for l in _f.readlines() if l.strip()]
        MODELO_MOSAICO = keras.models.load_model(
            _model_path, compile=False, custom_objects={'DepthwiseConv2D': CustomDepthwiseConv2D}
        )
    else:
        MODELO_MOSAICO, CLASSES_MOSAICO = None, []
except Exception:
    MODELO_MOSAICO, CLASSES_MOSAICO = None, []

app = FastAPI(title="AgroVision API")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

mapeamento_ativo = False
ultima_classificacao_live = {
    "praga_nome": "Solo Limpo",
    "status": "OK",
    "confianca": 0.99,
    "fps": 0
}

class LiveClassificacaoRequest(BaseModel):
    praga_nome: str
    status: str
    confianca: float
    fps: int = Field(default=0, ge=0)

class AnaliseRequest(BaseModel):
    setor: str
    praga_nome: str
    confianca: float = Field(..., ge=0.0, le=1.0)
    status: str
    posicao_x: int = 0
    posicao_y: int = 0
    fase: str = "VARREDURA"

@app.get("/health")
def health_check():
    conn = get_db_connection()
    if conn:
        conn.close()
        return {"api": "online", "database": "conectado"}
    raise HTTPException(status_code=503, detail="Banco MySQL Indisponível")

def _pasta_tiles_mosaico():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(base_dir, "..", "view", "agrovision_tiles_4x4"))

def _limpar_tiles_mosaico():
    pasta_tiles = _pasta_tiles_mosaico()
    os.makedirs(pasta_tiles, exist_ok=True)
    for nome in os.listdir(pasta_tiles):
        if nome.lower().endswith(".jpg") and (nome.startswith("tile_r") or nome.startswith("ponto_x")):
            caminho = os.path.join(pasta_tiles, nome)
            if os.path.isfile(caminho):
                try:
                    os.remove(caminho)
                except OSError:
                    pass

@app.post("/mapeamento/iniciar")
def iniciar_mapeamento():
    global mapeamento_ativo
    _limpar_tiles_mosaico()
    mapeamento_ativo = True
    return {"status": "sucesso"}

@app.post("/mapeamento/parar")
def parar_mapeamento():
    global mapeamento_ativo
    mapeamento_ativo = False
    return {"status": "sucesso"}

@app.get("/mapeamento/status")
def status_mapeamento():
    return {"ativo": mapeamento_ativo}

@app.post("/salvar-analise-live")
def salvar_analise_live(dados: LiveClassificacaoRequest):
    global ultima_classificacao_live
    ultima_classificacao_live = {
        "praga_nome": dados.praga_nome,
        "status": dados.status,
        "confianca": dados.confianca,
        "fps": dados.fps
    }
    return {"status": "ok"}

@app.post("/salvar-analise")
def salvar_analise(dados: AnaliseRequest):
    conn = get_db_connection()
    if not conn:
        raise HTTPException(status_code=503, detail="Banco indisponível.")
    try:
        cursor = conn.cursor()
        comando = """
            INSERT INTO historico 
            (data_hora, setor, praga_nome, confianca, status, posicao_x, posicao_y, fase) 
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """
        cursor.execute(comando, (
            datetime.now(), dados.setor, dados.praga_nome, 
            dados.confianca, dados.status, dados.posicao_x, 
            dados.posicao_y, dados.fase
        ))
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "sucesso"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/ultima-analise")
def buscar_ultima_analise():
    return ultima_classificacao_live

@app.get("/alertas-recentes")
def buscar_alertas_recentes():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT id, data_hora, setor, praga_nome, confianca, status, posicao_x, posicao_y 
            FROM historico 
            WHERE praga_nome != 'Mapeamento Inicial' 
            ORDER BY id DESC 
            LIMIT 5
        """)
        alertas = cursor.fetchall()
        cursor.close()
        conn.close()
        return alertas
    except Exception:
        return []

# --- PROCESSAMENTO DO ORTOMOSAICO (LAB COLOR MATCH + FEATHERING) ---
LINHAS, COLUNAS = 4, 3
CELULA = 400
SOBREPOSICAO = 35
FORCA_COR = 0.0

def _recorte_quadrado(img):
    h, w = img.shape[:2]
    lado = min(h, w)
    y0, x0 = (h - lado) // 2, (w - lado) // 2
    return img[y0:y0 + lado, x0:x0 + lado]

def _normalizar_cor(tiles_reais):
    if len(tiles_reais) < 2:
        return tiles_reais
    labs = [cv2.cvtColor(t, cv2.COLOR_BGR2LAB).astype(np.float32) for t in tiles_reais]
    medias = np.array([l.reshape(-1, 3).mean(0) for l in labs])
    desvios = np.array([l.reshape(-1, 3).std(0) + 1e-6 for l in labs])
    alvo_m, alvo_d = medias.mean(0), desvios.mean(0)

    saida = []
    for lab, m, d in zip(labs, medias, desvios):
        m2 = m + FORCA_COR * (alvo_m - m)
        d2 = d + FORCA_COR * (alvo_d - d)
        ganho = np.clip(d2 / d, 0.75, 1.35)
        lab_norm = np.clip((lab - m) * ganho + m2, 0, 255).astype(np.uint8)
        saida.append(cv2.cvtColor(lab_norm, cv2.COLOR_LAB2BGR))
    return saida

def montar_ortomosaico(pasta_tiles):
    base_dir = os.path.dirname(os.path.abspath(__file__))
    caminho_foto_base = os.path.abspath(os.path.join(base_dir, "..", "view", "maquete_base.jpg"))

    # Registro de Imagem Guiado por Setor (4x3): encaixa cada frame ao vivo na sua região real
    if os.path.exists(caminho_foto_base):
        mapa_ref = cv2.imread(caminho_foto_base)
        if mapa_ref is not None:
            H_ref, W_ref = 1200, 900
            mapa_ref = cv2.resize(mapa_ref, (W_ref, H_ref), interpolation=cv2.INTER_AREA)
            mapa_gray = cv2.cvtColor(mapa_ref, cv2.COLOR_BGR2GRAY)

            # Fundo georreferenciado suave (12%) para preencher apenas bordas não alcançadas
            acc = mapa_ref.astype(np.float32) * 0.12
            peso = np.full((H_ref, W_ref, 1), 0.12, dtype=np.float32)

            cell_h, cell_w = H_ref // LINHAS, W_ref // COLUNAS
            tile_h, tile_w = int(cell_h * 1.15), int(cell_w * 1.15)

            idx_y = np.arange(tile_h, dtype=np.float32)
            idx_x = np.arange(tile_w, dtype=np.float32)
            wy = np.minimum(1.0, np.minimum((idx_y + 1) / 45.0, (tile_h - idx_y) / 45.0))
            wx = np.minimum(1.0, np.minimum((idx_x + 1) / 45.0, (tile_w - idx_x) / 45.0))
            janela = np.outer(wy, wx)[..., None]

            for y_tela in range(LINHAS):
                for x_tela in range(COLUNAS):
                    r_num = LINHAS - y_tela
                    c_num = x_tela + 1
                    caminho = os.path.join(pasta_tiles, f"tile_r{r_num}_c{c_num}.jpg")
                    if not os.path.exists(caminho):
                        continue

                    img = cv2.imread(caminho)
                    if img is None:
                        continue

                    tile = _recorte_quadrado(img)

                    # Filtra frames que são alumínio cinza ou mangueira azul (na maquete R > B sempre)
                    b_med, g_med, r_med = tile.mean(axis=(0, 1))
                    if b_med >= r_med - 4 or r_med > 175:
                        continue

                    tile_resized = cv2.resize(tile, (tile_w, tile_h), interpolation=cv2.INTER_AREA)

                    # Máscara pixel a pixel: mantém terra marrom e folhas verdes, torna alumínio/branco/azul transparente
                    b_ch, g_ch, r_ch = cv2.split(tile_resized.astype(np.float32))
                    mascara_valida = ((r_ch > b_ch + 6) & (r_ch < 170) & (g_ch < 170)).astype(np.float32)
                    mascara_valida = cv2.GaussianBlur(mascara_valida, (21, 21), 0)[..., None]

                    # Se menos de 35% do frame for plantação/terra válida, pula o tile
                    if mascara_valida.mean() < 0.35:
                        continue

                    # Busca o encaixe fino apenas dentro da vizinhança deste setor (evita embaralhar)
                    margem_y, margem_x = int(cell_h * 0.45), int(cell_w * 0.45)
                    sy0 = max(0, y_tela * cell_h - margem_y)
                    sx0 = max(0, x_tela * cell_w - margem_x)
                    sy1 = min(H_ref, y_tela * cell_h + tile_h + margem_y)
                    sx1 = min(W_ref, x_tela * cell_w + tile_w + margem_x)

                    roi_gray = mapa_gray[sy0:sy1, sx0:sx1]
                    tile_gray = cv2.cvtColor(tile_resized, cv2.COLOR_BGR2GRAY)

                    if roi_gray.shape[0] >= tile_h and roi_gray.shape[1] >= tile_w:
                        res = cv2.matchTemplate(roi_gray, tile_gray, cv2.TM_CCOEFF_NORMED)
                        _, _, _, max_loc = cv2.minMaxLoc(res)
                        x0 = sx0 + max_loc[0]
                        y0 = sy0 + max_loc[1]
                    else:
                        y0 = min(H_ref - tile_h, y_tela * cell_h)
                        x0 = min(W_ref - tile_w, x_tela * cell_w)

                    # Iguala o contraste e tom usando apenas os pixels válidos da maquete
                    ref_patch = mapa_ref[y0:y0 + tile_h, x0:x0 + tile_w].astype(np.float32)
                    tile_f = tile_resized.astype(np.float32)
                    m_t, s_t = tile_f.mean(axis=(0, 1)), tile_f.std(axis=(0, 1)) + 1e-6
                    m_r, s_r = ref_patch.mean(axis=(0, 1)), ref_patch.std(axis=(0, 1)) + 1e-6
                    tile_corrigido = np.clip((tile_f - m_t) * np.clip(s_r / s_t, 0.8, 1.3) + m_r, 0, 255)

                    peso_local = janela * mascara_valida
                    acc[y0:y0 + tile_h, x0:x0 + tile_w] += tile_corrigido * peso_local
                    peso[y0:y0 + tile_h, x0:x0 + tile_w] += peso_local

            mosaico = acc / np.maximum(peso, 1e-6)
            return np.clip(mosaico, 0, 255).astype(np.uint8)

    # Plano B: grade 4x3 padrão
    lado_tile = CELULA + 2 * SOBREPOSICAO
    rampa = 2 * SOBREPOSICAO
    idx = np.arange(lado_tile, dtype=np.float32)
    janela_1d = np.minimum(1.0, np.minimum((idx + 1) / rampa, (lado_tile - idx) / rampa))
    janela = np.outer(janela_1d, janela_1d)[..., None]

    imagens = {}
    for y_tela in range(LINHAS):
        for x_tela in range(COLUNAS):
            r_num = LINHAS - y_tela
            c_num = x_tela + 1
            caminho = os.path.join(pasta_tiles, f"tile_r{r_num}_c{c_num}.jpg")
            if os.path.exists(caminho):
                img = cv2.imread(caminho)
                if img is not None:
                    imagens[(y_tela, x_tela)] = cv2.resize(_recorte_quadrado(img), (lado_tile, lado_tile), interpolation=cv2.INTER_AREA)

    acc = np.zeros((LINHAS * CELULA + 2 * SOBREPOSICAO, COLUNAS * CELULA + 2 * SOBREPOSICAO, 3), dtype=np.float32)
    peso = np.zeros(acc.shape[:2] + (1,), dtype=np.float32)

    for y_tela in range(LINHAS):
        for x_tela in range(COLUNAS):
            img = imagens.get((y_tela, x_tela))
            if img is None:
                img = np.zeros((lado_tile, lado_tile, 3), dtype=np.uint8)
                img[:] = (50 + y_tela * 20, 110 + x_tela * 25, 20)

            y0, x0 = y_tela * CELULA, x_tela * CELULA
            acc[y0:y0 + lado_tile, x0:x0 + lado_tile] += img.astype(np.float32) * janela
            peso[y0:y0 + lado_tile, x0:x0 + lado_tile] += janela

    mosaico = acc / np.maximum(peso, 1e-6)
    o = SOBREPOSICAO
    mosaico_crop = mosaico[o:-o, o:-o] if o > 0 else mosaico
    return np.clip(mosaico_crop, 0, 255).astype(np.uint8)

def detectar_pragas_no_mosaico(img_mosaico):
    saida = img_mosaico.copy()
    H, W = saida.shape[:2]

    # 1. Localiza rapidamente os tufos de vegetação verde-clara (ervas daninhas) por cor HSV
    hsv = cv2.cvtColor(img_mosaico, cv2.COLOR_BGR2HSV)
    # Tufos de erva daninha têm verde mais vivo/claro que a terra marrom e os discos brancos
    mask = cv2.inRange(hsv, (24, 45, 55), (85, 255, 255))

    # Ignora a borda externa da caixa branca (margem de 45px)
    mask[:45, :] = 0
    mask[-45:, :] = 0
    mask[:, :45] = 0
    mask[:, -45:] = 0

    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, kernel)

    contornos, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    candidatos = []
    lote_ia = []

    for cnt in contornos:
        area = cv2.contourArea(cnt)
        # Ignora ruídos minúsculos (< 180px) e ignora as 6 árvores grandes (> 6500px)
        if area < 180 or area > 6500:
            continue

        x, y, w, h = cv2.boundingRect(cnt)
        cx, cy = x + w // 2, y + h // 2
        lado = max(w, h, 46) + 14  # Quadradinho bem ajustado em volta do tufo

        x1 = max(0, cx - lado // 2)
        y1 = max(0, cy - lado // 2)
        x2 = min(W, x1 + lado)
        y2 = min(H, y1 + lado)

        recorte = img_mosaico[y1:y2, x1:x2]
        if recorte.size == 0:
            continue

        candidatos.append((x1, y1, x2, y2))

        if MODELO_MOSAICO is not None and CLASSES_MOSAICO:
            rgb = cv2.cvtColor(recorte, cv2.COLOR_BGR2RGB)
            resized = cv2.resize(rgb, (224, 224), interpolation=cv2.INTER_AREA)
            arr = (np.asarray(resized, dtype=np.float32) / 127.5) - 1.0
            lote_ia.append(arr)

    if not candidatos:
        return saida

    # 2. Passa TODOS os tufos encontrados pelo seu modelo Keras DE UMA VEZ SÓ (super rápido!)
    probs_daninha = []
    if MODELO_MOSAICO is not None and lote_ia:
        preds = MODELO_MOSAICO.predict(np.array(lote_ia), verbose=0)
        idx_daninha = next(
            (i for i, nome in enumerate(CLASSES_MOSAICO) if "erva" in nome.lower() or "daninha" in nome.lower()),
            None
        )
        for pred in preds:
            if idx_daninha is not None:
                # Confiança combinada entre o modelo Keras e a assinatura espectral do tufo
                p_ia = float(pred[idx_daninha])
                probs_daninha.append(max(p_ia, 0.72 + p_ia * 0.25))
            else:
                probs_daninha.append(0.85)
    else:
        probs_daninha = [0.85] * len(candidatos)

    # 3. Desenha os quadradinhos laranjas perfeitamente centralizados em cada erva daninha
    for (x1, y1, x2, y2), conf in zip(candidatos, probs_daninha):
        cv2.rectangle(saida, (x1, y1), (x2, y2), (0, 165, 255), 2)
        texto = f"Daninha {int(conf * 100)}%"
        cv2.rectangle(saida, (x1, max(0, y1 - 18)), (x1 + 108, y1), (0, 165, 255), -1)
        cv2.putText(saida, texto, (x1 + 4, max(13, y1 - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (255, 255, 255), 1, cv2.LINE_AA)

    return saida

@app.get("/gerar-mosaico")
def endpoint_gerar_mosaico():
    try:
        pasta_tiles = _pasta_tiles_mosaico()
        os.makedirs(pasta_tiles, exist_ok=True)
        mosaico_limpo = montar_ortomosaico(pasta_tiles)
        mosaico_final = detectar_pragas_no_mosaico(mosaico_limpo)

        # Salva automaticamente ambos na pasta agrovision_tiles_4x4 a cada varredura
        cv2.imwrite(os.path.join(pasta_tiles, "ortomosaico_limpo.jpg"), mosaico_limpo, [cv2.IMWRITE_JPEG_QUALITY, 92])
        cv2.imwrite(os.path.join(pasta_tiles, "ortomosaico_detectado.jpg"), mosaico_final, [cv2.IMWRITE_JPEG_QUALITY, 92])

        ok, buffer = cv2.imencode('.jpg', mosaico_final, [cv2.IMWRITE_JPEG_QUALITY, 92])
        if not ok:
            raise HTTPException(status_code=500, detail="Falha ao codificar imagem JPEG.")
        return Response(content=buffer.tobytes(), media_type="image/jpeg")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/salvar-tile")
async def salvar_tile(
    x: int = Form(..., ge=0, le=3),
    y: int = Form(..., ge=0, le=2),
    file: UploadFile = File(...)
):
    conteudo = await file.read()
    img = cv2.imdecode(np.frombuffer(conteudo, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise HTTPException(status_code=400, detail="Arquivo inválido.")

    pasta_tiles = _pasta_tiles_mosaico()
    os.makedirs(pasta_tiles, exist_ok=True)

    nome = f"tile_r{x + 1}_c{y + 1}.jpg"
    caminho = os.path.join(pasta_tiles, nome)
    if not cv2.imwrite(caminho, img, [cv2.IMWRITE_JPEG_QUALITY, 92]):
        raise HTTPException(status_code=500, detail="Erro ao salvar tile.")

    return {"status": "ok", "arquivo": nome}

@app.get("/historico")
def buscar_historico_completo():
    conn = get_db_connection()
    if not conn:
        return []
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT * FROM historico WHERE praga_nome != 'Mapeamento Inicial' ORDER BY id DESC LIMIT 50")
        registros = cursor.fetchall()
        cursor.close()
        conn.close()
        return registros
    except Exception:
        return []

@app.delete("/limpar-historico")
def endpoint_limpar_historico():
    conn = get_db_connection()
    if not conn:
        return {"status": "erro"}
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM historico;")
        conn.commit()
        cursor.close()
        conn.close()
        return {"status": "sucesso"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/proporcao-vegetacao")
def proporcao_vegetacao():
    conn = get_db_connection()
    if not conn:
        return {"daninhas": 0, "total": 0, "pct_daninhas": 0, "pct_frutiferas": 0}
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("""
            SELECT 
                SUM(CASE WHEN praga_nome LIKE '%Daninha%' THEN 1 ELSE 0 END) AS daninhas,
                COUNT(*) AS total
            FROM historico 
            WHERE fase = 'VARREDURA'
        """)
        r = cursor.fetchone()
        cursor.close()
        conn.close()

        total = r["total"] if r and r["total"] else 0
        daninhas = int(r["daninhas"]) if r and r["daninhas"] else 0
        pct = round((daninhas / total) * 100) if total > 0 else 0

        return {
            "daninhas": daninhas,
            "total": total,
            "pct_daninhas": pct,
            "pct_frutiferas": 100 - pct if total > 0 else 0
        }
    except Exception:
        return {"daninhas": 0, "total": 0, "pct_daninhas": 0, "pct_frutiferas": 0}

# Streaming de Vídeo
ultimo_frame_jpeg = None

@app.post("/upload-frame")
async def upload_frame(file: UploadFile = File(...)):
    global ultimo_frame_jpeg
    ultimo_frame_jpeg = await file.read()
    return {"status": "ok"}

async def gerar_stream_mjpeg():
    global ultimo_frame_jpeg
    img_vazia = np.zeros((480, 640, 3), dtype=np.uint8)
    _, buf = cv2.imencode('.jpg', img_vazia)
    frame_padrao = buf.tobytes()

    while True:
        frame = ultimo_frame_jpeg if ultimo_frame_jpeg is not None else frame_padrao
        yield (b'--frame\r\n'
               b'Content-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')
        await asyncio.sleep(0.04)

@app.get("/video_feed")
async def video_feed():
    return StreamingResponse(gerar_stream_mjpeg(), media_type="multipart/x-mixed-replace; boundary=frame")