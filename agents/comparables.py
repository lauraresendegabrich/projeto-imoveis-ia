"""
Agente 2 - Identificador de Imoveis Comparaveis
=================================================

RESPONSABILIDADE:
    Recebe os imoveis coletados pelo Agente 1 e identifica quais sao
    realmente comparaveis. Primeiro executa uma pre-classificacao
    deterministica em Python, depois calcula score numerico para ordenar
    os sobreviventes e, por fim, usa LLM para o julgamento final de TODOS
    os candidatos que passaram pela pre-classificacao, processados em lotes.
    Depois valida geograficamente com imagem
    de satelite.

ENTRADA:
    - data/imoveis_completos_ag1.json (saida do Agente 1; fallback para imoveis_coletados_ag1.json)
    - imovel_alvo (dict com tipo, area, cidade e demais caracteristicas)
    - run_id opcional para isolar arquivos de uma avaliacao

SAIDA:
    - data/[run_id]/imoveis_comparaveis_ag2.json (pre-classificacao + ranking + clusters)
    - data/[run_id]/zona_homogenea_ag2.json (confirmados + nao verificados + terrenos + coordenadas alvo)
    - data/[run_id]/satelite_zona_homogenea_ag2.png (imagem com marcador)
    Sem run_id, mantem os caminhos legados diretamente em data/.

FLUXO COMPLETO:
===============

  ETAPA 1 — SEPARACAO DE TERRENOS
  ────────────────────────────────
    Terrenos (propertyType == "Terrenos") sao separados e nao entram
    na pre-classificacao/ranking/LLM de imoveis construidos.

  ETAPA 2 — ESTATISTICAS + PRE-CLASSIFICACAO (sem LLM)
  ─────────────────────────────────────────────────────
    Calcula, sobre os candidatos construidos:
      - media da area construida
      - media da area de terreno SOMENTE quando o alvo e casa/sobrado

    A media e descritiva. O corte usa a area REAL do imovel alvo.

    Regra eliminatoria de area (LIMITE_AREA_PRE_CLASSIFICACAO = 0.30):
      - area construida: diferenca > 30% em relacao ao alvo -> incompatível
      - area de terreno: diferenca > 30% em relacao ao alvo -> incompatível
        (aplicada para casas quando alvo e candidato possuem o dado)

    Relaxamento adaptativo:
      Se o limite de 30% deixar menos que MIN_ELEGIVEIS_PRE_CLASSIFICACAO (8)
      candidatos elegiveis, a pre-classificacao e refeita com um limite mais
      generoso (LIMITE_AREA_PRE_CLASSIFICACAO_RELAXADO = 0.45), para nao
      estrangular a amostra em bairros com poucos anuncios comparaveis.

    Caracteristicas objetivas comparadas:
      - piscina
      - churrasqueira
      - area/espaco gourmet
      - quintal/area externa
      - varanda/sacada
      - elevador
      - portaria
      - academia
      - salao de festas
      - playground
      - armarios/moveis planejados

    A caracteristica so elimina quando existe divergencia EXPLICITA:
      alvo=sim e candidato=nao, ou alvo=nao e candidato=sim.
    Campo nao informado = desconhecido e NAO elimina.

  ETAPA 3 — SCORE NUMERICO (sem LLM)
  ──────────────────────────────────
    Score 0.0-1.0 por distancia relativa:
      - area (m²):    30%
      - quartos:      25%
      - preco/m²:     20%
      - banheiros:    15%
      - vagas:        10%

    Formula: similaridade = 1 - |alvo - cand| / max(alvo, cand)
    O score serve para ordenar/priorizar os candidatos e NAO e enviado
    no prompt da LLM, evitando vies de ancoragem.

  ETAPA 4 — CLUSTERING VIA LLM
  ─────────────────────────────
    Somente candidatos que passaram pela pre-classificacao podem chegar
    a LLM. Sao priorizados pelo score numerico.

    Processamento:
      - TODOS os candidatos que passaram pela pre-classificacao vao para a LLM
      - processamento em lotes de ate 15 candidatos
      - nao existe limite total de candidatos para a LLM
      - o score numerico serve apenas para ordenar a sequencia dos lotes

    Cadeia de fallback (clustering), ORDEM_COMPARAVEIS no .env (services/ia.py):
      1. Groq (GROQ_API_KEY, depois GROQ_API_KEY_2) — GROQ_MODELO_TEXTO_GRANDE
      2. Gemini — GEMINI_MODELO
      3. NVIDIA — NVIDIA_MODELO_TEXTO
      4. Z.AI — ZAI_MODELO_TEXTO
      5. Toda resposta e validada integralmente antes de ser aceita.
      6. Erro 429: por minuto ate 30 s espera e tenta 1x; por dia, proxima IA.
      7. Se NENHUM candidato for julgado por LLM, usa top TOP_N_FALLBACK_PYTHON (20)
         do ranking Python como fallback.

    A LLM recebe somente candidatos sem incompatibilidade objetiva detectada
    e realiza o julgamento final de comparabilidade.

  ETAPA 5 — ZONA HOMOGENEA
  ─────────────────────────
    Geocodificacao do alvo, imagem de satelite (hybrid) e analise visual da zona
    por LLM de visao (ORDEM_ZONA: Gemini -> Groq -> NVIDIA), que
    escolhe um raio livre (limitado por sanidade a RAIO_MINIMO/MAXIMO_SEGURANCA:
    100..3000 m). Cada comparavel e classificado por distancia Haversine:
    na_zona / fora_zona / zona_nao_verificada (geocodificado so por bairro).

    Fallback de amostra escassa (Opcao B):
      Se menos de MIN_CONFIRMADOS_ZONA (5) comparaveis forem confirmados na zona,
      os imoveis "zona_nao_verificada" sao anexados aos confirmados com
      incluido_por_fallback_zona=True e confianca baixa, para nao deixar os
      Agentes 3 e 5 sem amostra. Terrenos seguem a mesma regra: com menos de 5
      terrenos confirmados, os terrenos "zona_nao_verificada" sao anexados.

QUEM USA A SAIDA:
─────────────────
    Agente 3 -> zona_homogenea_ag2.json (Cluster A na_zona/fallback -> analisa fotos)
    Agente 4 -> zona_homogenea_ag2.json (coordenadas_alvo -> busca POIs)
    Agente 5 -> zona_homogenea_ag2.json (comparaveis_confirmados + terrenos -> preco)
    Interface -> satelite_zona_homogenea_ag2.png
"""

import os
import threading
import re
import json
import logging
import unicodedata
from typing import Optional

from dotenv import load_dotenv

from agents import identidade
from services import ia

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

DATA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "data"))
os.makedirs(DATA_DIR, exist_ok=True)

RAIO_FALLBACK_METROS = 500
TOP_N_FALLBACK_PYTHON = 20

# Pre-classificacao de area (Agente 2).
# Limite padrao: candidato incompativel quando a area difere mais que isto do alvo.
LIMITE_AREA_PRE_CLASSIFICACAO = 0.30
AREA_MINIMA_ANUNCIO = 10.0  # m2; igual ao AREA_MINIMA_VALIDA do Agente 5
# Relaxamento adaptativo: se o limite padrao deixar menos elegiveis que este minimo,
# a pre-classificacao e refeita com um limite mais generoso (abaixo) para nao
# estrangular a amostra em bairros com poucos anuncios comparaveis.
MIN_ELEGIVEIS_PRE_CLASSIFICACAO = 8
LIMITE_AREA_PRE_CLASSIFICACAO_RELAXADO = 0.45
# Casa: com pelo menos este numero de terrenos coletados, a area do terreno NAO elimina
# na pre-classificacao. O Agente 5 separa o terreno (MIN_AMOSTRAS_CONFIAVEL terrenos na
# zona) e desconta o lote de cada comparavel, entao o tamanho do lote ja e corrigido na
# conta. Com menos terrenos o Agente 5 usa o m2 total da casa e o lote parecido continua
# exigido. Antes (ate out/2026) o terreno eliminava sempre: em Palhoca, Maceio e
# Alvorada do Sul, casas de area parecida caiam so pelo tamanho do lote.
MIN_TERRENOS_TERRENO_NAO_ELIMINA = 5

# Faixa de area usada nas medias do resumo da pre-classificacao (so estatistica).
AREA_MIN_ESTATISTICA_M2 = 10
AREA_MAX_ESTATISTICA_M2 = 10_000

# Zona homogenea: minimo de comparaveis confirmados (na_zona) desejado.
# Se a validacao geografica confirmar menos que isto, os imoveis "zona_nao_verificada"
# (geocodificados por bairro fora do raio, sem posicao propria) sao anexados como
# fallback de baixa confianca, para nao deixar o Agente 3/5 sem amostra (Opcao B).
MIN_CONFIRMADOS_ZONA = 5   # igual ao minimo do Agente 5 (MIN_AMOSTRAS_CONFIAVEL); era 3

# Barreira de sanidade para o raio livre escolhido pela LLM de visao.
# A LLM continua livre para escolher qualquer valor (437, 615, 882, 1340...),
# mas valores absurdos por erro de geracao sao limitados a esta faixa.
RAIO_MINIMO_SEGURANCA = 100
RAIO_MAXIMO_SEGURANCA = 3000


def _sanitizar_run_id(run_id: str | None) -> str | None:
    """Normaliza run_id para uso seguro em nome de diretorio."""
    if not run_id:
        return None
    seguro = re.sub(r"[^a-zA-Z0-9_.-]", "_", str(run_id).strip())[:80]
    return seguro or None


def _obter_data_dir(run_id: str | None = None) -> str:
    """Retorna diretorio da execucao; sem run_id mantem compatibilidade legada."""
    run_id = _sanitizar_run_id(run_id)
    pasta = os.path.join(DATA_DIR, f"run_{run_id}") if run_id else DATA_DIR
    os.makedirs(pasta, exist_ok=True)
    return pasta


def _salvar_json_atomico(dados, caminho: str) -> None:
    """Grava JSON sem deixar arquivo parcial se o processo for interrompido."""
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    temporario = f"{caminho}.tmp"
    with open(temporario, "w", encoding="utf-8") as f:
        json.dump(dados, f, ensure_ascii=False, indent=2, default=str)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporario, caminho)


def _salvar_bytes_atomico(dados: bytes, caminho: str) -> None:
    """Grava bytes de forma atomica."""
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    temporario = f"{caminho}.tmp"
    with open(temporario, "wb") as f:
        f.write(dados)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temporario, caminho)


# =============================================================================
# BLOCO 1 - ESTATISTICAS E PRE-CLASSIFICACAO DETERMINISTICA
# =============================================================================

CARACTERISTICAS_PRE_CLASSIFICACAO = {
    "piscina": {
        "positivos": ["piscina"],
        "negativos": ["sem piscina", "nao possui piscina", "nao tem piscina", "não possui piscina", "não tem piscina"],
    },
    "churrasqueira": {
        "positivos": ["churrasqueira"],
        "negativos": ["sem churrasqueira", "nao possui churrasqueira", "nao tem churrasqueira", "não possui churrasqueira", "não tem churrasqueira"],
    },
    "area_gourmet": {
        "positivos": ["area gourmet", "espaco gourmet", "varanda gourmet", "área gourmet", "espaço gourmet"],
        "negativos": [
            "sem area gourmet", "sem espaco gourmet", "sem varanda gourmet",
            "nao possui area gourmet", "nao possui espaco gourmet", "nao tem area gourmet", "nao tem espaco gourmet",
            "não possui área gourmet", "não possui espaço gourmet", "não tem área gourmet", "não tem espaço gourmet",
        ],
    },
    "quintal_area_externa": {
        "positivos": ["quintal", "area externa", "área externa"],
        "negativos": [
            "sem quintal", "sem area externa", "nao possui quintal", "nao tem quintal",
            "nao possui area externa", "nao tem area externa", "não possui quintal", "não tem quintal",
            "não possui área externa", "não tem área externa",
        ],
    },
    "varanda": {
        "positivos": ["varanda", "sacada"],
        "negativos": [
            "sem varanda", "sem sacada", "nao possui varanda", "nao tem varanda",
            "nao possui sacada", "nao tem sacada", "não possui varanda", "não tem varanda",
            "não possui sacada", "não tem sacada",
        ],
    },
    "elevador": {
        "positivos": ["elevador"],
        "negativos": ["sem elevador", "nao possui elevador", "nao tem elevador", "não possui elevador", "não tem elevador"],
    },
    "portaria": {
        "positivos": ["portaria", "porteiro"],
        "negativos": [
            "sem portaria", "sem porteiro", "nao possui portaria", "nao tem portaria",
            "nao possui porteiro", "nao tem porteiro", "não possui portaria", "não tem portaria",
            "não possui porteiro", "não tem porteiro",
        ],
    },
    "academia": {
        "positivos": ["academia", "fitness"],
        "negativos": ["sem academia", "nao possui academia", "nao tem academia", "não possui academia", "não tem academia"],
    },
    "salao_festas": {
        "positivos": ["salao de festas", "salão de festas"],
        "negativos": [
            "sem salao de festas", "nao possui salao de festas", "nao tem salao de festas",
            "sem salão de festas", "não possui salão de festas", "não tem salão de festas",
        ],
    },
    "playground": {
        "positivos": ["playground", "parquinho"],
        "negativos": [
            "sem playground", "sem parquinho", "nao possui playground", "nao tem playground",
            "nao possui parquinho", "nao tem parquinho", "não possui playground", "não tem playground",
        ],
    },
    "armarios_planejados": {
        "positivos": [
            "armarios planejados", "armário planejado", "armários planejados",
            "moveis planejados", "móveis planejados", "cozinha planejada",
        ],
        "negativos": [
            "sem armarios planejados", "sem moveis planejados", "sem móveis planejados",
            "nao possui armarios planejados", "nao tem armarios planejados",
            "não possui armários planejados", "não tem armários planejados",
        ],
    },
}


def _normalizar_texto(valor) -> str:
    """Converte valor em texto minusculo, sem acentos e com espacos normalizados."""
    if valor is None:
        return ""
    if isinstance(valor, (dict, list, tuple, set)):
        try:
            valor = json.dumps(valor, ensure_ascii=False)
        except Exception:
            valor = str(valor)
    texto = str(valor).lower()
    texto = unicodedata.normalize("NFKD", texto)
    texto = "".join(c for c in texto if not unicodedata.combining(c))
    texto = re.sub(r"\s+", " ", texto)
    return texto.strip()


def _para_float(valor) -> float | None:
    """Converte numeros ou strings numericas para float; retorna None para ausentes/invalidos."""
    if valor is None or isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        numero = float(valor)
        return numero if numero > 0 else None

    texto = str(valor).strip()
    if not texto:
        return None

    texto = re.sub(r"[^0-9,.-]", "", texto)
    if not texto:
        return None

    # Formatos BR: 1.234,56 -> 1234.56; 123,45 -> 123.45
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    else:
        # Se houver varios pontos, trata como separador de milhar.
        if texto.count(".") > 1:
            texto = texto.replace(".", "")

    try:
        numero = float(texto)
        return numero if numero > 0 else None
    except (ValueError, TypeError):
        return None


def _coordenada(valor) -> float | None:
    """Latitude/longitude (negativas no Brasil; _para_float descarta negativos)."""
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    return numero if numero == numero and numero != 0 else None


def _obter_area_construida(imovel: dict) -> float | None:
    """Busca a melhor chave disponivel para area construida/privativa."""
    for chave in ("area", "area_construida", "usableArea", "usable_area", "builtArea", "built_area"):
        numero = _para_float(imovel.get(chave))
        if numero is not None:
            return numero
    return None


def _obter_area_terreno(imovel: dict) -> float | None:
    """Busca a melhor chave disponivel para area de terreno/lote."""
    for chave in ("area_terreno", "lotArea", "lot_area", "landArea", "land_area"):
        numero = _para_float(imovel.get(chave))
        if numero is not None:
            return numero
    return None


def _eh_casa(imovel: dict) -> bool:
    """Detecta tipos residenciais do grupo casa/sobrado sem confundir com apartamento/terreno."""
    tipo = _normalizar_texto(imovel.get("propertyType") or imovel.get("tipo") or "")
    if _eh_terreno(imovel):
        return False
    if any(x in tipo for x in ("apartamento", "apartment", "flat", "cobertura")):
        return False
    return any(x in tipo for x in ("casa", "house", "sobrado", "village"))


def _eh_terreno(imovel: dict) -> bool:
    """Detecta terreno/lote mesmo quando a origem usa nomenclaturas diferentes."""
    tipo = _normalizar_texto(imovel.get("propertyType") or imovel.get("tipo") or "")
    if not tipo:
        return False
    tipo_tokens = tipo.replace("_", " ").replace("-", " ")
    return bool(re.search(r"\b(terreno|terrenos|lote|lotes|land|lot|allotment)\b", tipo_tokens))


def _obter_numero_endereco(imovel: dict) -> str:
    """Busca numero do endereco em chaves comuns sem inventar valor."""
    for chave in ("number", "numero", "streetNumber", "street_number", "addressNumber", "numero_endereco"):
        valor = imovel.get(chave)
        if valor not in (None, ""):
            return str(valor).strip()
    return ""


def _numero_endereco_ou_descricao(imovel: dict) -> str:
    """
    Numero do endereco: primeiro o campo estruturado; se vazio, tenta extrair do
    titulo/descricao/rua (ex.: 'RUA ANTONIO TORRES PENEDO, N. 1020' -> '1020').
    Muitos anuncios trazem o numero apenas no texto, nao no campo dedicado.
    """
    num = _obter_numero_endereco(imovel)
    if num:
        return num
    # Formato dos portais na coluna rua: "Rua Espirito Santo, 1059".
    m = re.search(r",\s*(\d{1,6})\b", str(imovel.get("street") or imovel.get("rua") or ""))
    if m:
        return m.group(1)
    texto = " ".join([
        str(imovel.get("street") or imovel.get("rua") or ""),
        str(imovel.get("title") or imovel.get("titulo") or ""),
        str(imovel.get("description") or imovel.get("descricao") or ""),
    ])
    # Padroes: "N. 1020", "nº 1020", "n 1020", "numero 1020", ", 1020"
    m = re.search(r"\bn[º°o.]?\s*(\d{1,6})\b", texto, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"numero\s*(\d{1,6})\b", texto, flags=re.IGNORECASE)
    if m:
        return m.group(1)
    return ""


def _extrair_unidade(imovel: dict) -> str:
    """
    Identificador da UNIDADE dentro de um predio (apto/bloco), para distinguir
    uma unidade da outra no mesmo endereco. Le primeiro campos estruturados
    (unidade/apartamento/apto/bloco/unit) e, se vazios, extrai do titulo/descricao
    por regex (ex.: 'Apto 52', 'apartamento 52', 'unidade 52', 'bloco B').
    Retorna string normalizada tipo 'apto52' / 'blocob' / 'apto52-blocob', ou ''.
    """
    # 1. Campos estruturados
    apto = ""
    for chave in ("unidade", "apartamento", "apto", "unit", "unitNumber", "numero_apartamento"):
        valor = imovel.get(chave)
        if valor not in (None, ""):
            apto = re.sub(r"\D", "", str(valor))  # so digitos
            if apto:
                break
    bloco = ""
    for chave in ("bloco", "block", "torre", "tower"):
        valor = imovel.get(chave)
        if valor not in (None, ""):
            bloco = _normalizar_texto(str(valor)).replace(" ", "")
            if bloco:
                break

    # 2. Regex no texto quando faltar campo estruturado
    if not apto or not bloco:
        texto = " ".join([
            str(imovel.get("title") or imovel.get("titulo") or ""),
            str(imovel.get("description") or imovel.get("descricao") or ""),
        ])
        if not apto:
            m = re.search(r"\b(?:apto|ap|apartamento|unidade|unid)\.?\s*n?[º°o.]?\s*(\d{1,5})\b",
                          texto, flags=re.IGNORECASE)
            if m:
                apto = m.group(1)
        if not bloco:
            m = re.search(r"\b(?:bloco|bl|torre)\.?\s*([a-z0-9]{1,3})\b", texto, flags=re.IGNORECASE)
            if m:
                bloco = _normalizar_texto(m.group(1))

    partes = []
    if apto:
        partes.append(f"apto{apto}")
    if bloco:
        partes.append(f"bloco{bloco}")
    return "-".join(partes)


# ---------------------------------------------------------------- provas do proprio anuncio
# Sinais identificadores da checagem "e o anuncio do proprio imovel?", alem de preco +
# descricao e rua + numero (decisao da usuaria, 20/10/2026; caso de Palhoca):
#   link do anuncio informado no formulario > foto em comum > codigo da imobiliaria.

# Portais do mesmo grupo usam o mesmo id de anuncio (VivaReal e ZAP).
FAMILIA_PORTAL = {
    "vivareal": "grupozap", "zapimoveis": "grupozap", "zap": "grupozap",
    "chavesnamao": "chavesnamao", "imovelweb": "imovelweb", "lugarcerto": "lugarcerto",
}
_PADROES_LINK = (
    ("grupozap", r"(?:vivareal|zapimoveis)\.com\.br/.*?id-(\d+)"),
    ("chavesnamao", r"chavesnamao\.com\.br/.*?/id-(\d+)"),
    ("imovelweb", r"imovelweb\.com\.br/.*?-(\d{6,})\.html"),
    ("lugarcerto", r"lugarcerto\.com\.br/.*?(\d{5,})(?:\D*)$"),
)


def _id_do_link(link) -> tuple[str, str] | None:
    """('grupozap', '2903862416') a partir do link de um anuncio; None se nao reconhecer."""
    url = str(link or "").strip().lower().split("?")[0].split("#")[0]
    for familia, padrao in _PADROES_LINK:
        m = re.search(padrao, url)
        if m:
            return familia, m.group(1)
    return None


def _ids_do_anuncio(anuncio: dict) -> set:
    """Ids do anuncio (portal + listing_id, e o que se extrai do proprio link)."""
    ids = set()
    familia = FAMILIA_PORTAL.get(identidade.portal(anuncio))
    lid = str(anuncio.get("listing_id") or "").strip()
    if familia and lid:
        ids.add((familia, lid))
    pelo_link = _id_do_link(anuncio.get("url"))
    if pelo_link:
        ids.add(pelo_link)
    return ids


def _codigos_fotos(urls) -> set:
    """
    Codigo de cada foto, sem tamanho nem parametros: o hash de 32 caracteres
    (VivaReal/ZAP .../vr-listing/<hash>/..., Lugar Certo), o numero da imagem do
    ImovelWeb e o codigo da imagem do Chaves na Mao. So casa entre fotos do mesmo
    servico de imagens (VivaReal e ZAP usam o mesmo).
    """
    if isinstance(urls, str):
        urls = urls.split("|")
    codigos = set()
    for url in urls or []:
        u = str(url or "").lower()
        m = re.search(r"/([0-9a-f]{32})(?:/|$|\?|\.)", u)
        if m:
            codigos.add(m.group(1))
            continue
        m = re.search(r"imovelwebcdn\.com/avisos/.*/(\d{6,})\.\w+", u)
        if m:
            codigos.add(f"imovelweb:{m.group(1)}")
            continue
        m = re.search(r"chavesnamao\.com\.br/imn/.*?/imoveis/\d+/(\d+)/.*-([0-9a-f]{6,})-(\d+)\.\w+", u)
        if m:
            codigos.add(f"chavesnamao:{m.group(1)}-{m.group(2)}-{m.group(3)}")
    return codigos


def _fotos_do_anuncio(anuncio: dict) -> set:
    return _codigos_fotos(anuncio.get("images")) | _codigos_fotos(anuncio.get("fotos_urls"))


_PADRAO_CODIGO_IMOBILIARIA = re.compile(
    r"(?:c[oó]d(?:igo)?\.?(?:\s+d[oa]\s+im[oó]vel)?|ref(?:er[eê]ncia)?\.?)\s*[:#.\-–]*\s*([a-z0-9][a-z0-9\-/]{3,})",
    re.IGNORECASE,
)


def _codigos_imobiliaria(texto) -> set:
    """Codigos de referencia citados na descricao ('CODIGO DO IMOVEL : CA0406', 'Ref. AP1234')."""
    codigos = set()
    for m in _PADRAO_CODIGO_IMOBILIARIA.finditer(str(texto or "")):
        codigo = m.group(1).upper().strip("-/")
        if len(codigo) >= 4 and re.search(r"[A-Z]", codigo) and re.search(r"\d", codigo):
            codigos.add(codigo)
    return codigos


# Trechos de rodape que se repetem em todos os anuncios de uma imobiliaria: saem antes
# de comparar descricoes (senao dois anuncios diferentes parecem iguais pelo rodape).
_PADRAO_RODAPE = re.compile(
    r"agende|atendemos|plantao|creci|whats|telefone|\bfone\b|ligue|entre em contato|horario de atendimento"
    r"|\(\d{2}\)\s*\d|\d{4,5}-\d{4}",
)


def _sem_rodape(texto) -> str:
    """Tira os trechos de rodape (agende sua visita, atendemos..., CRECI, telefone, nome da imobiliaria)."""
    partes = re.split(r"<br\s*/?>|\n|\r|(?<=[.!?])\s+", str(texto or ""), flags=re.IGNORECASE)
    mantidas = []
    for parte in partes:
        norm = _normalizar_texto(parte)
        if not norm:
            continue
        if _PADRAO_RODAPE.search(norm):
            continue
        if len(norm) <= 40 and re.search(r"imove|imobiliaria|corretor|negocios", norm):
            continue
        mantidas.append(parte.strip())
    return " ".join(mantidas)


# Continencia de descricoes (checagem do proprio anuncio): o texto mais curto precisa
# ter pelo menos isto para a proporcao de palavras contidas no mais longo valer.
CONTINENCIA_MIN_CARACTERES = 120
CONTINENCIA_MIN_PALAVRAS = 15


def _similaridade_descricao(texto_a: str, texto_b: str) -> float:
    """
    Similaridade textual [0..1] entre duas descricoes, sem LLM.
    Combina SequenceMatcher (ordem/estrutura) com Jaccard de palavras (conteudo),
    ambos sobre texto normalizado (minusculo, sem acento). Retorna 0.0 quando
    algum texto e curto demais para ser distintivo (evita casar descricoes
    genericas do tipo "Casa 3 quartos no Centro").
    """
    # Sem o rodape da imobiliaria (igual em todos os anuncios dela) e sem HTML ("<br>").
    a = _normalizar_texto(_sem_rodape(identidade.sem_html(texto_a)))
    b = _normalizar_texto(_sem_rodape(identidade.sem_html(texto_b)))
    # Texto curto nao e distintivo o suficiente para afirmar "mesmo anuncio".
    if len(a) < 60 or len(b) < 60:
        return 0.0

    ratio = identidade.ratio_simetrico(a, b)

    tokens_a = set(re.findall(r"\w+", a))
    tokens_b = set(re.findall(r"\w+", b))
    if tokens_a and tokens_b:
        jaccard = len(tokens_a & tokens_b) / len(tokens_a | tokens_b)
    else:
        jaccard = 0.0

    # Media ponderada: a estrutura (ratio) pesa um pouco mais que o vocabulario.
    nota = 0.6 * ratio + 0.4 * jaccard

    # Continencia: um texto que e PARTE do outro (ex.: so o inicio da descricao colado
    # no formulario) nao pode dar nota baixa so por ser mais curto. E a proporcao das
    # palavras do texto mais curto que aparecem no mais longo. So vale se o texto curto
    # for distintivo (CONTINENCIA_MIN_CARACTERES e CONTINENCIA_MIN_PALAVRAS), para nao
    # casar textos genericos ou so o rodape padrao de uma imobiliaria.
    curto, tokens_curto, tokens_longo = (a, tokens_a, tokens_b) if len(a) <= len(b) else (b, tokens_b, tokens_a)
    if len(curto) >= CONTINENCIA_MIN_CARACTERES and len(tokens_curto) >= CONTINENCIA_MIN_PALAVRAS:
        continencia = len(tokens_curto & tokens_longo) / len(tokens_curto)
        nota = max(nota, continencia)
    return round(nota, 3)


def _eh_anuncio_do_alvo(imovel_alvo: dict, comparavel: dict) -> tuple[bool, bool, list[str], float]:
    """
    Decide se um comparavel coletado E o proprio anuncio do imovel-alvo, em DOIS
    niveis, para nao contaminar o calculo de preco com o preco pedido:

      - eh_alvo=True  -> IDENTIDADE confirmada. O Ag5 EXCLUI do calculo.
      - possivel_alvo=True -> SUSPEITA (perfil compativel). NAO exclui do calculo;
        so gera alerta de auditoria.

    Retorna (eh_alvo, possivel_alvo, sinais, score). O score existe apenas para
    auditoria/ordenacao — NAO decide sozinho.

    Regras (agents/identidade.py, calibradas em anuncios de venda de BH):

      Vetos absolutos (nem alvo nem suspeito): tipo diferente (casa x apto;
      terreno/comercial nunca), bairro E rua incompativeis.
      Vetos de atributo (impedem so a CONFIRMACAO; ainda pode ser suspeito, pois
      anuncios tem erros de digitacao): quartos diferentes, area > 10% (casa) /
      > 3% (apto); no apto tambem vagas/suites diferentes. Vagas vazias no
      formulario (None) contam como "nao informado"; 0 e "sem vaga".

      Identidade confirmada (sem veto), qualquer um:
        - preco informado pelo usuario identico (<=0,5%) e
            casa: area <=1% E descricao >=0,75
            apto: area <=2% OU descricao >=0,60
          (a descricao so conta se o usuario escreveu uma; a gerada pela
          interface e generica)
        - mesma rua + mesmo numero (apto: tambem a mesma unidade)
        - CASA: coordenadas quase iguais (~30 m) + area <=2%; o alvo so tem
          coordenada aqui quando foi geocodificado por rua+numero (ver
          _geocodificar_alvo_identidade). No apto a coordenada e a do predio e
          vale como rua+numero (so suspeita).
      Sem preco do alvo, so rua+numero(+unidade) e coordenada (casa) confirmam.

      Suspeita (nao exclui): mesmo bairro + area <=2% + (preco identico ou
      proximo, ou comodos iguais); ou, no apto, mesmo predio (rua+numero ou
      coordenada) + area <=2%. "Mesmo bairro" aceita nome parecido, como no resto
      do sistema ("Praia do Sonho" x "Praia Do Sonho Ens Brito"; 20/10/2026).
    """
    sinais: list[str] = []
    score = 0.0
    tem_identificador = False   # ao menos um sinal que prova a identidade do anuncio

    # (0) LINK DO ANUNCIO informado pela usuaria: confirma ate com veto de atributo
    #     (ela afirmou que e este o anuncio do imovel).
    link_alvo = _id_do_link(imovel_alvo.get("link_anuncio"))
    if link_alvo and link_alvo in _ids_do_anuncio(comparavel):
        return (True, False, [f"link_do_anuncio({link_alvo[0]}:{link_alvo[1]})"], 3.0)

    g, motivo = identidade.regra_do_par(imovel_alvo, comparavel)
    if g is None:
        return (False, False, [motivo], 0.0)
    if not identidade.local_compativel(imovel_alvo, comparavel):
        return (False, False, ["veto_local"], 0.0)
    # Vagas do formulario: vazio (None) = nao informado e nao veta; 0 = sem vaga e vale
    # como valor (antes o formulario comecava em 0 e 0 tambem era "nao informado").
    ignorar = () if identidade._campo(imovel_alvo, "parkingSpaces", "vagas") is not None else ("vagas",)
    # Vetos de atributo (area, quartos, vagas, suites) so impedem a CONFIRMACAO:
    # anuncios com erro de digitacao (ex.: 1 vaga em vez de 3, mesmo texto, mesmo
    # preco) ainda podem ser o alvo e precisam ao menos aparecer como suspeitos.
    veto = identidade.motivo_veto(imovel_alvo, comparavel, g, ignorar=ignorar)
    if veto:
        sinais.append(veto)

    area_dif = identidade.dif_relativa(identidade.area(imovel_alvo), identidade.area(comparavel))
    area_compativel = area_dif is not None and area_dif <= 0.02

    # Mesmo bairro com nome parecido (sem acento/maiusculas, um contido no outro ou
    # grafia proxima), como em identidade.local_compativel.
    bairros_alvo, bairros_comp = identidade._bairros(imovel_alvo), identidade._bairros(comparavel)
    mesmo_bairro = any(identidade._nomes_parecidos(x, y) for x in bairros_alvo for y in bairros_comp)

    def _int(v):
        f = _para_float(v)
        return int(f) if f is not None else None
    q_a = _int(imovel_alvo.get("bedrooms") or imovel_alvo.get("quartos"))
    q_c = _int(comparavel.get("bedrooms") or comparavel.get("quartos"))
    b_a = _int(imovel_alvo.get("bathrooms") or imovel_alvo.get("banheiros"))
    b_c = _int(comparavel.get("bathrooms") or comparavel.get("banheiros"))
    # _campo (e nao `or`): 0 vagas e um valor, nao "vazio".
    v_a = _int(identidade._campo(imovel_alvo, "parkingSpaces", "vagas"))
    v_c = _int(identidade._campo(comparavel, "parkingSpaces", "vagas"))
    comodos_iguais = (q_a is not None and q_a == q_c) and (b_a is not None and b_a == b_c) and (v_a is not None and v_a == v_c)

    # =====================================================================
    # (A) SINAIS IDENTIFICADORES — provam o anuncio especifico
    # =====================================================================

    # --- Preco identico (so quando o usuario informou o preco) ---
    preco_dif = identidade.dif_relativa(identidade.preco(imovel_alvo), identidade.preco(comparavel))
    sim_desc = 0.0
    if not imovel_alvo.get("descricao_gerada"):
        sim_desc = _similaridade_descricao(
            imovel_alvo.get("description") or imovel_alvo.get("descricao") or "",
            comparavel.get("description") or comparavel.get("descricao") or "",
        )
    if veto:
        pass   # com veto, nenhum sinal identificador confirma (so perfil, abaixo)
    elif preco_dif is not None and preco_dif <= identidade.PRECO_IDENTICO:
        if g == "apto" and (
            (area_dif is not None and area_dif <= identidade.APTO_AREA) or sim_desc >= identidade.APTO_DESC
        ):
            score += 1.00
            sinais.append(f"apto_preco_identico(area_dif={area_dif}, desc={sim_desc})")
            tem_identificador = True
        elif g == "casa" and (
            area_dif is not None and area_dif <= identidade.CASA_AREA and sim_desc >= identidade.CASA_DESC
        ):
            score += 1.00
            sinais.append(f"casa_preco_area_descricao(area_dif={area_dif}, desc={sim_desc})")
            tem_identificador = True


    # --- Foto em comum (mesmo codigo de foto, ignorando tamanho e parametros) ---
    # Casa: confirma (sem veto). Apto: so suspeita (lancamentos repetem as fotos).
    foto_em_comum = False
    fotos_comuns = _codigos_fotos(imovel_alvo.get("images")) & _fotos_do_anuncio(comparavel)
    if fotos_comuns:
        foto_em_comum = True
        score += 1.00
        sinais.append(f"foto_em_comum({sorted(fotos_comuns)[0]})")
        if g == "casa" and not veto:
            tem_identificador = True

    # --- Codigo de referencia da imobiliaria citado nas duas descricoes ---
    codigos_comuns = (
        _codigos_imobiliaria(imovel_alvo.get("description") or imovel_alvo.get("descricao"))
        & _codigos_imobiliaria(comparavel.get("description") or comparavel.get("descricao"))
    ) if not imovel_alvo.get("descricao_gerada") else set()
    # Codigos como "CA0406" sao sequenciais em cada imobiliaria e se repetem entre
    # imobiliarias: so confirmam com preco igual (<=0,5%) ou area igual (<=2%), sem
    # veto. Sem isso, so suspeita (decisao da usuaria, 21/10/2026).
    codigo_em_comum = False
    if codigos_comuns:
        codigo_em_comum = True
        score += 1.00
        codigo = sorted(codigos_comuns)[0]
        preco_ou_area_iguais = (
            (preco_dif is not None and preco_dif <= 0.005) or (area_dif is not None and area_dif <= 0.02)
        )
        if preco_ou_area_iguais:
            sinais.append(f"codigo_imobiliaria({codigo})")
            if not veto:
                tem_identificador = True
        else:
            sinais.append(f"codigo_imobiliaria({codigo}, sem preço ou área iguais)")

    # --- Rua + numero (+ unidade para apartamento) ---
    rua_alvo = identidade.rua(imovel_alvo)
    if rua_alvo and rua_alvo == identidade.rua(comparavel):
        num_alvo = _numero_endereco_ou_descricao(imovel_alvo)
        num_comp = _numero_endereco_ou_descricao(comparavel)
        if num_alvo and num_alvo == num_comp:
            score += 0.70
            sinais.append("mesma_rua_e_numero")
            if g == "apto":
                # Predio: rua+numero NAO basta (dezenas de unidades). Exige unidade.
                uni_alvo = _extrair_unidade(imovel_alvo)
                uni_comp = _extrair_unidade(comparavel)
                if uni_alvo and uni_alvo == uni_comp:
                    score += 0.40
                    sinais.append(f"mesma_unidade({uni_alvo})")
                    tem_identificador = True
            else:
                tem_identificador = True
        elif g == "casa":
            # So a rua (sem numero) — fraco; nao confirma sozinho.
            score += 0.30
            sinais.append("mesma_rua")

    # --- Coordenadas quase iguais (~30 m) + area compativel ---
    # Do alvo, so a coordenada obtida por rua+numero (ver _geocodificar_alvo_identidade).
    lat_a = _coordenada(imovel_alvo.get("lat_identidade"))
    lon_a = _coordenada(imovel_alvo.get("lon_identidade"))
    lat_c, lon_c = _coordenada(comparavel.get("lat")), _coordenada(comparavel.get("lon"))
    if None not in (lat_a, lon_a, lat_c, lon_c):
        if abs(lat_a - lat_c) <= 0.0003 and abs(lon_a - lon_c) <= 0.0003:
            score += 0.60
            sinais.append("coordenadas_iguais")
            # Apartamento: o geocodificador devolve o ponto do PREDIO, que vale para
            # todas as unidades — equivale a rua+numero e nao confirma (vira suspeita).
            if area_compativel and g == "casa":
                tem_identificador = True

    # =====================================================================
    # (B) SINAIS DE PERFIL — descrevem o produto, geram SUSPEITA (nunca exclusao)
    # =====================================================================
    sinais_perfil: list[str] = []

    if mesmo_bairro:
        score += 0.25
        sinais_perfil.append("mesmo_bairro")

    if area_compativel:
        score += 0.35
        sinais_perfil.append("area_igual")

    if comodos_iguais:
        score += 0.30
        sinais_perfil.append("comodos_iguais")

    if preco_dif is not None:
        if preco_dif <= identidade.PRECO_IDENTICO:
            score += 0.40
            sinais_perfil.append("preco_identico")
        elif preco_dif <= 0.03:
            score += 0.20
            sinais_perfil.append("preco_proximo")

    sinais.extend(sinais_perfil)

    # =====================================================================
    # DECISAO
    # =====================================================================
    eh_alvo = tem_identificador and not veto
    possivel_alvo = False
    if not eh_alvo:
        tem_bairro = "mesmo_bairro" in sinais_perfil
        tem_area = "area_igual" in sinais_perfil
        tem_extra = any(s in sinais_perfil for s in ("preco_identico", "preco_proximo", "comodos_iguais"))
        # Mesmo predio (rua+numero ou coordenada) e mesma area, sem a unidade:
        # pode ser o alvo ou o vizinho de planta igual.
        mesmo_predio = g == "apto" and tem_area and (
            "mesma_rua_e_numero" in sinais or "coordenadas_iguais" in sinais
        )
        # Foto ou codigo da imobiliaria em comum sem confirmar: suspeita.
        possivel_alvo = (tem_bairro and tem_area and tem_extra) or mesmo_predio or foto_em_comum or codigo_em_comum

    return (eh_alvo, possivel_alvo, sinais, round(score, 3))


def _geocodificar_alvo_identidade(imovel_alvo: dict) -> None:
    """
    Coordenada do alvo para o teste de identidade (sinal "coordenadas_iguais").
    So aceita geocodificacao por rua + numero: um ponto de rua ou o centro do
    bairro nao identifica um imovel. Grava em lat_identidade/lon_identidade,
    separado de lat/lon: a interface ja preenche lat/lon do alvo com qualquer
    precisao (sem numero, um ponto qualquer da rua), o que serve para a zona mas
    confirmaria vizinhos da mesma rua como "o anuncio do alvo". Quando o alvo ainda
    nao tem lat/lon, preenche tambem para a zona reaproveitar.
    """
    if _coordenada(imovel_alvo.get("lat_identidade")) is not None:
        return
    rua = imovel_alvo.get("rua") or imovel_alvo.get("street") or ""
    numero = _obter_numero_endereco(imovel_alvo)
    if not rua or not numero:
        logger.info("[Ag2][AutoMatch] alvo sem rua+numero: criterio de coordenadas desligado")
        return
    endereco = ", ".join(str(p).strip() for p in (
        rua, numero,
        imovel_alvo.get("bairro") or imovel_alvo.get("neighborhood"),
        imovel_alvo.get("cidade") or imovel_alvo.get("city"),
        imovel_alvo.get("estado") or imovel_alvo.get("state"),
        "Brasil",
    ) if p and str(p).strip())
    lat, lon = _geocodificar(endereco)
    if lat is None or lon is None:
        logger.info(f"[Ag2][AutoMatch] alvo nao geocodificado por rua+numero ({endereco!r})")
        return
    imovel_alvo["lat_identidade"], imovel_alvo["lon_identidade"] = lat, lon
    if _coordenada(imovel_alvo.get("lat")) is None or _coordenada(imovel_alvo.get("lon")) is None:
        imovel_alvo["lat"], imovel_alvo["lon"] = lat, lon
        imovel_alvo["geocodificacao_nivel"] = "rua_numero"
    logger.info(f"[Ag2][AutoMatch] alvo geocodificado por rua+numero: {lat:.6f}, {lon:.6f}")


# "Provavel anuncio do proprio imovel": suspeito com a mesma rua, area ate 1%, mesmos
# quartos, banheiros e vagas e preco ate 10% diferente. Continua no calculo (nao ha
# prova), mas o aviso fica no topo da tela e nas verificacoes. Decisao da usuaria,
# 21/10/2026 (Sao Paulo: o mesmo imovel anunciado pela Scheid a R$ 750.000 e pela
# Monte Alegre a R$ 700.000, com fotos diferentes; o hash das fotos nao separa).
PROVAVEL_AREA = 0.01
PROVAVEL_PRECO = 0.10


def _provavel_anuncio_do_alvo(imovel_alvo: dict, anuncio: dict) -> bool:
    rua_a, rua_b = identidade.rua(imovel_alvo), identidade.rua(anuncio)
    if not rua_a or not rua_b or not identidade._nomes_parecidos(rua_a, rua_b):
        return False
    area_dif = identidade.dif_relativa(identidade.area(imovel_alvo), identidade.area(anuncio))
    preco_dif = identidade.dif_relativa(identidade.preco(imovel_alvo), identidade.preco(anuncio))
    if area_dif is None or area_dif > PROVAVEL_AREA or preco_dif is None or preco_dif > PROVAVEL_PRECO:
        return False
    for nomes in (("quartos", "bedrooms"), ("banheiros", "bathrooms"), ("vagas", "parkingSpaces")):
        va, vb = identidade._num(identidade._campo(imovel_alvo, *nomes)), identidade._num(identidade._campo(anuncio, *nomes))
        if va is None or vb is None or int(va) != int(vb):
            return False
    return True


def _marcar_anuncio_do_alvo(imovel_alvo: dict, imoveis: list[dict]) -> int:
    """
    Marca (nao remove) os coletados em dois niveis:
      - eh_anuncio_do_alvo=True: identidade confirmada -> Ag5 EXCLUI do calculo.
      - possivel_anuncio_do_alvo=True: suspeita de perfil -> NAO exclui, so alerta.
    Grava tambem match_alvo_sinais/score para auditoria. Retorna a contagem de
    identidades CONFIRMADAS (as que o Ag5 vai excluir).

    Cada imovel pode representar varios anuncios (o Ag1 junta o mesmo imovel de
    portais diferentes e guarda os absorvidos em `duplicatas`). A regra nao e
    transitiva, entao o alvo e testado contra o representante E contra cada
    anuncio absorvido; se qualquer um for o alvo, o imovel e marcado.
    """
    _geocodificar_alvo_identidade(imovel_alvo)

    confirmados = 0
    suspeitos = 0
    for im in imoveis:
        testes = [(im, None)] + [
            (dup["dados_identidade"], dup)
            for dup in (im.get("duplicatas") or [])
            if dup.get("dados_identidade")
        ]
        melhor = None   # (eh_alvo, possivel_alvo, sinais, score, dup)
        maior = None    # (score, sinais, dup): maior pontuacao do grupo, para a auditoria
        for anuncio, dup in testes:
            eh_alvo, possivel_alvo, sinais, score = _eh_anuncio_do_alvo(imovel_alvo, anuncio)
            if maior is None or score > maior[0]:
                maior = (score, sinais, dup)
            if eh_alvo or (possivel_alvo and melhor is None):
                melhor = (eh_alvo, possivel_alvo, sinais, score, dup)
            if eh_alvo:
                break
        if melhor is None:
            # Auditoria (banco): nem confirmado nem suspeito. Grava a MAIOR pontuacao do
            # grupo (o anuncio que ficou ou um repetido absorvido), com os sinais dele;
            # a regra de confirmado/suspeito nao muda.
            score_maior, sinais_maior, dup_maior = maior
            if dup_maior is not None:
                sinais_maior = sinais_maior + [f"via_duplicata({dup_maior.get('portal')}:{dup_maior.get('listing_id')})"]
            im["checagem_alvo"] = {"resultado": "nao", "score": score_maior, "sinais": sinais_maior}
            continue
        eh_alvo, possivel_alvo, sinais, score, dup = melhor
        if dup is not None:
            sinais = sinais + [f"via_duplicata({dup.get('portal')}:{dup.get('listing_id')})"]
        im["checagem_alvo"] = {
            "resultado": "confirmado" if eh_alvo else "suspeito", "score": score, "sinais": sinais,
        }
        if eh_alvo:
            im["eh_anuncio_do_alvo"] = True
            im["possivel_anuncio_do_alvo"] = False
            im["match_alvo_sinais"] = sinais
            im["match_alvo_score"] = score
            confirmados += 1
            logger.info(
                f"[Ag2][AutoMatch] ANUNCIO DO ALVO confirmado (score={score}, "
                f"sinais={sinais}) | rua={im.get('street') or im.get('rua')} "
                f"| area={_obter_area_construida(im)} | preco={im.get('price')}"
            )
        elif possivel_alvo:
            im["eh_anuncio_do_alvo"] = False
            im["possivel_anuncio_do_alvo"] = True
            im["match_alvo_sinais"] = sinais
            im["match_alvo_score"] = score
            suspeitos += 1
            # Suspeito com o perfil quase todo igual: "provavel" (continua no calculo).
            if any(_provavel_anuncio_do_alvo(imovel_alvo, anuncio) for anuncio, _ in testes):
                im["provavel_anuncio_do_alvo"] = True
                im["checagem_alvo"]["provavel"] = True
                im["checagem_alvo"]["sinais"] = sinais + ["provavel_anuncio_do_alvo"]
            logger.info(
                f"[Ag2][AutoMatch] possivel anuncio do alvo (NAO excluido — perfil "
                f"compativel, identidade nao confirmada) sinais={sinais} "
                f"| area={_obter_area_construida(im)} | preco={im.get('price')}"
            )
    if confirmados:
        logger.info(
            f"[Ag2][AutoMatch] {confirmados} anuncio(s) do proprio alvo CONFIRMADO(s) "
            f"(serao excluidos do calculo de preco)"
        )
    if suspeitos:
        logger.info(
            f"[Ag2][AutoMatch] {suspeitos} anuncio(s) SUSPEITO(s) de ser o alvo "
            f"(mantidos no calculo, sinalizados na auditoria)"
        )
    return confirmados


def _validar_imovel_alvo(imovel_alvo: dict) -> list[str]:
    """Valida dados essenciais e retorna alertas nao bloqueantes."""
    if not isinstance(imovel_alvo, dict):
        raise ValueError("imovel_alvo deve ser um dict")

    tipo = imovel_alvo.get("propertyType") or imovel_alvo.get("tipo")
    if not tipo:
        raise ValueError("Agente 2: tipo do imovel alvo e obrigatorio (propertyType/tipo)")

    if _obter_area_construida(imovel_alvo) is None and not _eh_terreno(imovel_alvo):
        raise ValueError("Agente 2: area construida do imovel alvo e obrigatoria")

    cidade = imovel_alvo.get("city") or imovel_alvo.get("cidade")
    if not cidade:
        raise ValueError("Agente 2: cidade do imovel alvo e obrigatoria")

    alertas = []
    bairro = imovel_alvo.get("neighborhood") or imovel_alvo.get("bairro")
    if not bairro:
        alertas.append("Bairro do imovel alvo nao informado; validacao geografica pode ter menor precisao")
    if _eh_casa(imovel_alvo) and _obter_area_terreno(imovel_alvo) is None:
        alertas.append("Area de terreno do alvo nao informada; comparacao de terreno nao sera eliminatoria")
    return alertas

def _montar_texto_caracteristicas(imovel: dict) -> str:
    """Junta somente campos textuais/amenities usados na extracao objetiva."""
    partes = []
    for chave in ("title", "titulo", "description", "descricao", "amenities"):
        valor = imovel.get(chave)
        if valor not in (None, "", [], {}):
            partes.append(_normalizar_texto(valor))
    return " | ".join(p for p in partes if p)


def _extrair_caracteristicas(imovel: dict) -> dict:
    """
    Retorna True/False/None para cada caracteristica.

    True  = ha evidencia positiva.
    False = ha evidencia explicita de ausencia.
    None  = nao ha informacao suficiente.

    A negacao e verificada antes do termo positivo para evitar que
    "sem piscina" seja interpretado como piscina=True.
    """
    texto = _montar_texto_caracteristicas(imovel)
    resultado = {}

    for nome, regras in CARACTERISTICAS_PRE_CLASSIFICACAO.items():
        negativos = [_normalizar_texto(x) for x in regras["negativos"]]
        positivos = [_normalizar_texto(x) for x in regras["positivos"]]

        if any(termo and termo in texto for termo in negativos):
            resultado[nome] = False
        elif any(termo and termo in texto for termo in positivos):
            resultado[nome] = True
        else:
            resultado[nome] = None

    return resultado


def _calcular_estatisticas_areas(candidatos: list[dict], imovel_alvo: dict) -> dict:
    """
    Calcula medias descritivas ignorando ausentes, zero e valores invalidos.

    A area de terreno e estatistica aplicavel SOMENTE quando o imovel alvo
    pertence ao grupo casa/sobrado. Para apartamento/flat/cobertura,
    media_area_terreno=None e amostras_area_terreno=0.
    """
    # Area digitada errada no portal (Birigui, out/2026: casa com 2,79 milhoes de m2)
    # nao entra na media; o anuncio continua (a pre-classificacao ja o recusa pela area).
    plausivel = lambda a: a is not None and AREA_MIN_ESTATISTICA_M2 <= a <= AREA_MAX_ESTATISTICA_M2
    areas = [a for a in (_obter_area_construida(i) for i in candidatos) if plausivel(a)]

    terreno_aplicavel = _eh_casa(imovel_alvo)
    if terreno_aplicavel:
        terrenos = [a for a in (_obter_area_terreno(i) for i in candidatos) if plausivel(a)]
    else:
        terrenos = []

    return {
        "media_area_construida": round(sum(areas) / len(areas), 2) if areas else None,
        "media_area_terreno": round(sum(terrenos) / len(terrenos), 2) if terrenos else None,
        "amostras_area_construida": len(areas),
        "amostras_area_terreno": len(terrenos),
        "area_terreno_aplicavel": terreno_aplicavel,
    }


# Casa em condominio fechado x casa de rua (Arapiraca, 31/10/2026: uma casa de rua
# popular de leilao teve como comparaveis uma casa no condominio Sierra Arapiraca, de
# R$ 1,1 mi, e outra no Residencial Jardim Alto). Tipologia diferente: portaria,
# seguranca e lazer do condominio. Decisao da usuaria: com o alvo casa de rua, o
# candidato em condominio sai na pre-classificacao. Alvo em condominio: nao se aplica.
FRASES_CONDOMINIO = ("condominio fechado", "casa de condominio", "casa em condominio", "casas em condominio",
                     "dos condominios", "em condominio fechado",
                     # Cianorte (02/11/2026): "Vende-se casa no Condominio Century Park" passava. No
                     # Athena, ~57 mil casas com estas frases e nenhuma das de cima.
                     "casa no condominio", "sobrado no condominio", "localizada no condominio",
                     "localizado no condominio", "situada no condominio", "situado no condominio",
                     "casa condominio", "sobrado condominio")
_NEGACAO_CONDOMINIO = re.compile(
    r"\b(?:sem|nao (?:e|fica|esta|tem|paga|possui) (?:em |de )?)condominio\w*"
    r"|\bvalores? de condominio\w* e iptu|\bcondominio\w*:? sob responsabilidade"
)


def _casa_em_condominio(im: dict) -> bool:
    """Casa em condominio fechado: subtipo do portal, link ou texto (inclui os repetidos juntados)."""
    anuncios = [im] + [d.get("dados_identidade") or {} for d in im.get("duplicatas") or []]
    for a in anuncios:
        if "condomin" in _normalizar_texto(a.get("property_sub_type") or ""):
            return True
        if re.search(r"casa-(?:de|em)-condominio", str(a.get("url") or "").lower()):
            return True
        texto = _normalizar_texto(" ".join(str(a.get(c) or "") for c in (
            "title", "titulo", "description", "descricao", "street", "rua")))
        texto = _NEGACAO_CONDOMINIO.sub(" ", texto)
        if any(f in texto for f in FRASES_CONDOMINIO):
            return True
    return False


def _alvo_em_condominio(alvo: dict) -> bool:
    """
    O alvo e em condominio: marcado no formulario ("Casa em condominio fechado"), ou o
    texto, a rua ou "COND" no endereco da CAIXA dizem.
    """
    if alvo.get("em_condominio"):
        return True
    if _casa_em_condominio(alvo):
        return True
    endereco = _normalizar_texto(" ".join(str(alvo.get(c) or "") for c in ("rua", "street", "bairro", "neighborhood")))
    return bool(re.search(r"\bcond\b|\bcondominio\b", endereco))


def _pre_classificar(
    alvo: dict,
    candidato: dict,
    caracteristicas_alvo: dict | None = None,
    limite_area_pct: float = LIMITE_AREA_PRE_CLASSIFICACAO,
    terreno_elimina: bool = True,
) -> dict:
    """
    Pre-classificacao objetiva e eliminatoria.

    Regras finais combinadas:
      - diferenca de area construida > limite_area_pct em relacao ao alvo -> incompatível;
      - para casas, diferenca de area de terreno > limite_area_pct -> incompatível, so
        com terreno_elimina (sem ele a diferenca fica registrada, sem eliminar; ver
        MIN_TERRENOS_TERRENO_NAO_ELIMINA);
      - divergencia explicita em qualquer caracteristica objetiva -> incompatível;
      - dado ausente/desconhecido nunca elimina.

    O limite de area e parametrizavel para permitir um relaxamento adaptativo
    quando a pre-classificacao rigida deixa poucos elegiveis (ver identificar_comparaveis).
    """
    if caracteristicas_alvo is None:
        caracteristicas_alvo = _extrair_caracteristicas(alvo)
    caracteristicas_candidato = _extrair_caracteristicas(candidato)

    limite_pct_int = round(limite_area_pct * 100)

    motivos = []
    comparacoes_realizadas = 0

    area_alvo = _obter_area_construida(alvo)
    area_cand = _obter_area_construida(candidato)
    diferenca_area_pct = None

    # Anuncio sem area (ou com area de cadastro errado, < 10 m2) nao vai para a IA:
    # o Agente 5 nao calcula R$/m2 sem area, mas a IA o aprovava e a zona o contava
    # para o minimo (Araucaria/South Dakota, nov/2026: 9 de 12 aprovados sem area).
    if area_alvo is not None and (area_cand is None or area_cand < AREA_MINIMA_ANUNCIO):
        comparacoes_realizadas += 1
        motivos.append("anuncio sem area construida (nao entra no calculo do valor)")
    elif area_alvo is not None and area_cand is not None:
        comparacoes_realizadas += 1
        diferenca_area_pct = abs(area_cand - area_alvo) / area_alvo
        if diferenca_area_pct > limite_area_pct:
            motivos.append(
                f"area construida difere {diferenca_area_pct*100:.1f}% do alvo "
                f"({area_cand:.1f}m² vs {area_alvo:.1f}m²; limite {limite_pct_int}%)"
            )

    terreno_aplicavel = _eh_casa(alvo)
    area_terreno_alvo = _obter_area_terreno(alvo) if terreno_aplicavel else None
    area_terreno_cand = _obter_area_terreno(candidato) if terreno_aplicavel else None
    diferenca_terreno_pct = None

    # Area de terreno so existe nesta etapa quando o alvo e casa/sobrado.
    if terreno_aplicavel and area_terreno_alvo is not None and area_terreno_cand is not None:
        comparacoes_realizadas += 1
        diferenca_terreno_pct = abs(area_terreno_cand - area_terreno_alvo) / area_terreno_alvo
        if terreno_elimina and diferenca_terreno_pct > limite_area_pct:
            motivos.append(
                f"area de terreno difere {diferenca_terreno_pct*100:.1f}% do alvo "
                f"({area_terreno_cand:.1f}m² vs {area_terreno_alvo:.1f}m²; limite {limite_pct_int}%)"
            )

    divergencias_caracteristicas = []
    for nome in CARACTERISTICAS_PRE_CLASSIFICACAO:
        valor_alvo = caracteristicas_alvo.get(nome)
        valor_cand = caracteristicas_candidato.get(nome)
        if valor_alvo is not None and valor_cand is not None:
            comparacoes_realizadas += 1
            if valor_alvo != valor_cand:
                divergencias_caracteristicas.append(nome)
                alvo_txt = "sim" if valor_alvo else "nao"
                cand_txt = "sim" if valor_cand else "nao"
                motivos.append(f"{nome} divergente (alvo={alvo_txt}, candidato={cand_txt})")

    condominio_x_rua = (
        _eh_casa(alvo) and _eh_casa(candidato) and not _alvo_em_condominio(alvo) and _casa_em_condominio(candidato)
    )
    if condominio_x_rua:
        comparacoes_realizadas += 1
        motivos.append("casa em condominio fechado (o imovel e casa de rua)")

    incompativel = bool(motivos)
    if incompativel:
        classe = "incompativel"
    elif comparacoes_realizadas == 0:
        classe = "dados_insuficientes"
    else:
        classe = "compativel"

    return {
        "classe": classe,
        "elegivel_llm": not incompativel,
        "enviado_llm": False,
        "motivos_incompatibilidade": motivos,
        "area_construida": {
            "alvo": area_alvo,
            "candidato": area_cand,
            "diferenca_percentual": round(diferenca_area_pct * 100, 2) if diferenca_area_pct is not None else None,
            "limite_percentual": limite_pct_int,
        },
        "area_terreno": {
            "alvo": area_terreno_alvo,
            "candidato": area_terreno_cand,
            "diferenca_percentual": round(diferenca_terreno_pct * 100, 2) if diferenca_terreno_pct is not None else None,
            "limite_percentual": limite_pct_int,
            "aplicavel": terreno_aplicavel,
            "elimina": terreno_aplicavel and terreno_elimina,
        },
        "caracteristicas_alvo": caracteristicas_alvo,
        "caracteristicas_candidato": caracteristicas_candidato,
        "divergencias_caracteristicas": divergencias_caracteristicas,
        "condominio_x_rua": condominio_x_rua,
    }


# =============================================================================
# BLOCO 2 - SIMILARIDADE NUMERICA
# =============================================================================

def _calcular_score_similaridade(alvo: dict, candidato: dict) -> float:
    """
    Score numerico 0..1 usado para ordenar candidatos antes da LLM.

    Corrige dois problemas importantes:
      - normaliza strings numericas antes de comparar;
      - diferencia zero real (ex.: 0 vagas/0 quartos) de dado ausente (None).

    Campos ausentes em apenas um dos lados recebem similaridade 0.5 no peso.
    Quando ambos estao ausentes, o campo e ignorado.
    """
    pesos = {
        "area": 0.30,
        "bedrooms": 0.25,
        "pricePerSqm": 0.20,
        "bathrooms": 0.15,
        "parkingSpaces": 0.10,
    }

    def _numero_score(imovel: dict, campo: str) -> float | None:
        if campo == "area":
            return _obter_area_construida(imovel)
        if campo == "pricePerSqm":
            valor = imovel.get("pricePerSqm")
            if valor in (None, ""):
                # Calcula apenas se houver preco e area validos.
                preco = _para_float(imovel.get("price") or imovel.get("preco"))
                area = _obter_area_construida(imovel)
                if preco is not None and area is not None and area > 0:
                    return preco / area
                return None
            return _para_float(valor)

        valor = imovel.get(campo)
        if valor is None or valor == "" or isinstance(valor, bool):
            return None
        try:
            texto = str(valor).strip().replace(",", ".")
            numero = float(texto)
            # Para quartos/banheiros/vagas, zero e valor valido.
            return numero if numero >= 0 else None
        except (TypeError, ValueError):
            return None

    score_total = 0.0
    peso_total = 0.0

    for campo, peso in pesos.items():
        val_alvo = _numero_score(alvo, campo)
        val_cand = _numero_score(candidato, campo)

        if val_alvo is not None and val_cand is not None:
            # Dois zeros representam igualdade perfeita.
            if val_alvo == 0 and val_cand == 0:
                similaridade = 1.0
            else:
                maximo = max(abs(val_alvo), abs(val_cand))
                if maximo == 0:
                    similaridade = 1.0
                else:
                    distancia = abs(val_alvo - val_cand) / maximo
                    similaridade = max(0.0, 1.0 - distancia)
            score_total += similaridade * peso
            peso_total += peso
        elif val_alvo is not None or val_cand is not None:
            score_total += 0.5 * peso
            peso_total += peso
        # ambos ausentes -> ignora

    if peso_total == 0:
        return 0.0
    return round(score_total / peso_total, 4)

def _formatar_caracteristicas_prompt(imovel: dict) -> str:
    """Formata caracteristicas objetivas extraidas para contexto da LLM."""
    car = _extrair_caracteristicas(imovel)
    partes = []
    for nome, valor in car.items():
        if valor is True:
            partes.append(f"{nome}=sim")
        elif valor is False:
            partes.append(f"{nome}=nao")
        else:
            partes.append(f"{nome}=nao_informado")
    return ", ".join(partes)


def _resumir_descricao(imovel: dict, limite: int = 320) -> str:
    """Retorna descricao curta, limpa e sem quebras para caber nos lotes."""
    valor = imovel.get("description") or imovel.get("descricao") or imovel.get("title") or imovel.get("titulo") or ""
    texto = re.sub(r"\s+", " ", str(valor)).strip()
    if not texto:
        return "nao_informada"
    return texto[:limite] + ("..." if len(texto) > limite else "")

def _tolerancia_comodos(qtd_alvo: float | None) -> int:
    """Diferenca de quartos (ou banheiros) aceita pela IA: 1 ate 4, 2 com 5-6, 3 com 7 ou mais."""
    if qtd_alvo is None or qtd_alvo < 5:
        return 1
    return 2 if qtd_alvo < 7 else 3


def _montar_prompt_clustering(alvo: dict, candidatos: list[dict], terreno_corrigido: bool = False,
                              limite_area_pct: float | None = None) -> str:
    """
    Prompt de comparabilidade sem preco/preco-m2 para evitar circularidade na precificacao.
    Inclui descricao curta e caracteristicas extraidas para dar contexto qualitativo a LLM.
    O score Python tambem nao e enviado, evitando ancoragem.

    terreno_corrigido: o Agente 5 vai separar o terreno (MIN_TERRENOS_TERRENO_NAO_ELIMINA),
    entao o tamanho do lote nao e motivo para rejeitar.

    Sem bairro e rua (out/2026): a localizacao e julgada depois, pela zona homogenea
    (distancia). Com bairro no prompt, a IA recusava candidatos de outro bairro antes
    de o circulo medir a distancia (Itaborai: 18 de 18 recusados por bairro).
    """
    terreno_alvo = _obter_area_terreno(alvo) if _eh_casa(alvo) else None
    alvo_resumo = (
        f"Tipo={alvo.get('propertyType') or alvo.get('tipo') or '?'} "
        f"Area={_obter_area_construida(alvo) or '?'}m2 "
        f"Q={alvo.get('bedrooms', '?')} B={alvo.get('bathrooms', '?')} V={alvo.get('parkingSpaces', '?')}"
    )
    if terreno_alvo is not None:
        alvo_resumo += f" Terreno={terreno_alvo:.0f}m2"

    alvo_car = _formatar_caracteristicas_prompt(alvo)
    alvo_desc = _resumir_descricao(alvo)

    linhas = []
    for idx, c in enumerate(candidatos, 1):
        area_t = _obter_area_terreno(c) if _eh_casa(alvo) else None
        linha = (
            f"[{idx}] Tipo={c.get('propertyType') or c.get('tipo') or '?'} "
            f"Area={_obter_area_construida(c) or '?'}m2 "
            f"Q={c.get('bedrooms', '?')} B={c.get('bathrooms', '?')} V={c.get('parkingSpaces', '?')}"
        )
        if area_t is not None:
            linha += f" Terreno={area_t:.0f}m2"
        linha += f"\n    Caracteristicas: {_formatar_caracteristicas_prompt(c)}"
        linha += f"\n    Descricao: {_resumir_descricao(c)}"
        linhas.append(linha)

    candidatos_texto = "\n".join(linhas)
    criterio_terreno = (
        "3. Banheiros, vagas e caracteristicas estruturais ajudam a diferenciar o padrao. O TAMANHO\n"
        "   DO TERRENO NAO e motivo para rejeitar: o valor do terreno e descontado no calculo.\n"
        "   Nao cite o terreno na justificativa."
        if terreno_corrigido else
        "3. Banheiros, vagas, terreno e caracteristicas estruturais ajudam a diferenciar o padrao."
    )

    # Quartos: tolerancia maior em casa grande (Palhoca, out/2026: alvo de 360 m2 com 8
    # quartos; a IA recusou 31 casas de area parecida com 4 a 6 quartos). O preco segue
    # a area; com muitos quartos, 1 a mais ou a menos pesa pouco.
    quartos_alvo = _para_float(alvo.get("bedrooms"))
    tolerancia = _tolerancia_comodos(quartos_alvo)
    if tolerancia == 1:
        criterio_quartos = (
            "2. Area e numero de quartos sao relevantes, mas uma diferenca de ATE 1 QUARTO\n"
            "   (ex.: alvo com 4 quartos vs candidato com 3 ou 5) NAO e motivo para rejeitar.\n"
            "   Trate ate 1 quarto de diferenca como equivalente quando a area\n"
            "   for compativel. So considere os quartos um problema se a diferenca for de\n"
            "   2 ou mais, ou se vier acompanhada de outras divergencias relevantes."
        )
    else:
        q = int(quartos_alvo)
        criterio_quartos = (
            f"2. A AREA e o criterio principal. O alvo tem {q} quartos (casa grande): uma diferenca de\n"
            f"   ATE {tolerancia} QUARTOS (candidato com {q - tolerancia} a {q + tolerancia}) NAO e motivo para rejeitar\n"
            f"   quando a area for compativel. So considere os quartos um problema se a diferenca\n"
            f"   for maior que {tolerancia}, ou se vier acompanhada de outras divergencias relevantes."
        )

    # Area: o filtro Python ja tirou quem passa do limite. A IA julgava a area de novo, com
    # criterio proprio e variavel (Arapiraca, 31/10/2026: casas a 26-27% da area aceitas
    # numa rodada e recusadas na outra; o valor mudava conforme a rodada).
    if limite_area_pct:
        limite_txt = round(limite_area_pct * 100)
        criterio_quartos += (
            f"\n   Area: todos os candidatos ja estao a ate {limite_txt}% da area construida do alvo (filtro\n"
            f"   objetivo anterior). Diferenca de area dentro desse limite NAO e motivo para B sozinha;\n"
            f"   so pesa junto com outras divergencias relevantes."
        )

    # Banheiros: mesma regra proporcional (Palhoca, out/2026: com a tolerancia de quartos,
    # a IA passou a recusar por banheiros; alvo com 6, casas parecidas com 3 ou 4).
    banheiros_alvo = _para_float(alvo.get("bathrooms"))
    tol_banheiros = _tolerancia_comodos(banheiros_alvo)
    if tol_banheiros > 1:
        b = int(banheiros_alvo)
        criterio_quartos += (
            f"\n   Banheiros: o alvo tem {b}; uma diferenca de ATE {tol_banheiros} BANHEIROS (candidato com\n"
            f"   {b - tol_banheiros} a {b + tol_banheiros}) tambem NAO e motivo para rejeitar quando a area for compativel."
        )

    # Amenidades: o anuncio da CAIXA lista so os comodos ("2 Quartos, Varanda, Area de
    # Servico, Wc, Sala, Cozinha") e a IA lia isso como descricao informativa: em Maceio
    # (out/2026) recusou 31 casas por piscina/salao/playground que o alvo nao "tinha".
    # Amenidade nao_informado no alvo e desconhecida; so a ausencia explicita ("nao") conta.
    car_alvo = _extrair_caracteristicas(alvo)
    ausentes_alvo = [nome for nome, valor in car_alvo.items() if valor is False]
    if ausentes_alvo:
        criterio_amenidades = (
            "5. PADRAO POR AMENIDADES: so contam como diferenca as amenidades que o alvo NAO possui\n"
            f"   explicitamente ({', '.join(ausentes_alvo)}). As marcadas nao_informado no alvo sao\n"
            "   DESCONHECIDAS: a presenca delas no candidato NAO e motivo para B. Mesmo as que contam\n"
            "   so justificam B junto com outras divergencias relevantes (area, quartos, banheiros).\n"
            "   Uma ou duas amenidades isoladas permanecem diferenca secundaria e NAO eliminam."
        )
    else:
        criterio_amenidades = (
            "5. PADRAO POR AMENIDADES: o alvo NAO informa a ausencia de nenhuma amenidade (todas\n"
            "   nao_informado ou presentes). Piscina, churrasqueira, area gourmet, salao, playground,\n"
            "   portaria etc. no candidato NAO sao motivo para B, nem em conjunto: no alvo sao\n"
            "   DESCONHECIDAS, nao evidencia de padrao inferior."
        )

    return f"""Classifique cada candidato como A (comparavel) ou B (nao comparavel) em relacao ao imovel alvo.

Os candidatos ja passaram por uma pre-classificacao Python objetiva de area e divergencias explicitas.
Nao use preco nem valor por m2 como criterio: eles foram deliberadamente removidos para evitar circularidade na avaliacao.
Campo ausente significa DESCONHECIDO, nunca ausencia da caracteristica.

ALVO:
{alvo_resumo}
Caracteristicas: {alvo_car}
Descricao: {alvo_desc}

CANDIDATOS ({len(candidatos)}):
{candidatos_texto}

CRITERIOS DE JULGAMENTO:
1. A localizacao NAO e criterio aqui: ela e avaliada depois, pela zona homogenea.
   Julgue apenas tipo/uso, area, quartos e padrao. Ignore bairro, rua ou regiao que
   aparecam na descricao.
{criterio_quartos}
{criterio_terreno}
4. Use a descricao somente para entender tipologia, padrao e caracteristicas; nao invente dados ausentes.
{criterio_amenidades}
6. Nao rejeite por uma unica diferenca secundaria (incluindo quartos e banheiros dentro da tolerancia do item 2).
   Classifique B apenas quando o CONJUNTO das diferencas tornar o candidato inadequado
   como referencia de mercado.
7. A = referencia suficientemente semelhante para compor a amostra de comparaveis.
8. B = referencia inadequada para a amostra.
9. score_similaridade deve ser INTEIRO de 0 a 100 e refletir sua propria avaliacao, nao um preco.

RETORNE SOMENTE JSON VALIDO, sem markdown e sem texto externo:
{{"classificacao":[{{"id":1,"cluster":"A","score_similaridade":85,"justificativa":"frase objetiva"}}]}}

REGRAS DE SAIDA OBRIGATORIAS:
- Todos os IDs de 1 a {len(candidatos)} devem aparecer EXATAMENTE uma vez.
- Nao omita candidatos.
- Nao repita IDs.
- cluster deve ser somente "A" ou "B".
- score_similaridade deve ser inteiro entre 0 e 100.
- justificativa deve ser texto nao vazio."""

def _obter_secret(nome: str) -> str:
    """
    Busca primeiro nas variaveis de ambiente.
    Se estiver no Streamlit Cloud, tenta st.secrets.
    """
    valor = os.getenv(nome, "")

    if valor:
        return valor

    try:
        import streamlit as st

        if nome in st.secrets:
            return str(st.secrets[nome])

    except Exception:
        pass

    return ""

def _log_resposta_llm(provider: str, resposta: str):
    """Mostra a resposta completa da LLM nos logs."""

    logger.info("")
    logger.info("=" * 80)
    logger.info(f"[DEBUG LLM] PROVIDER: {provider}")
    logger.info(f"[DEBUG LLM] TAMANHO: {len(resposta or '')} caracteres")
    logger.info("-" * 80)
    logger.info(resposta or "<RESPOSTA VAZIA>")
    logger.info("=" * 80)
    logger.info("")

def _chamar_qwen_colab(
    prompt: str,
    imagem_bytes: bytes | None = None,
    max_new_tokens: int = 1600,
) -> str:
    """
    Chama o Qwen3-VL-8B hospedado no Google Colab.

    Se o Colab estiver offline, houver timeout ou qualquer erro,
    retorna "" para permitir o fallback para os outros providers.
    """
    import base64
    import requests

    url = _obter_secret("QWEN_API_URL").rstrip("/")
    api_key = _obter_secret("QWEN_API_KEY")

    if not url or not api_key:
        logger.info("[QWEN] URL/key nao configuradas")
        return ""

    payload = {
        "prompt": prompt,
        "max_new_tokens": max_new_tokens,
    }

    if imagem_bytes:
        # A API nova aceita uma lista. Na zona homogenea o Agente 2 envia
        # somente uma imagem de satelite.
        payload["imagens_base64"] = [
            base64.b64encode(imagem_bytes).decode("utf-8")
        ]

    headers = {
        "Authorization": f"Bearer {api_key}"
    }

    try:
        response = requests.post(
            f"{url}/gerar",
            json=payload,
            headers=headers,

            # 5s para conectar. Read-timeout de 60s: se o Qwen (Colab/T4, lento e
            # instavel) nao responder nesse tempo, desiste rapido e cai pro Groq
            # (que responde em 2-3s). Antes eram 180s, o que travava ate 3 min por
            # lote quando o Qwen estava sobrecarregado.
            timeout=(5, 60),
        )

        if response.status_code != 200:
            logger.warning(
                f"[QWEN] HTTP {response.status_code}: "
                f"{response.text[:300]}"
            )
            return ""

        dados = response.json()

        resposta = str(
            dados.get("resposta") or ""
        ).strip()

        if not resposta:
            logger.warning("[QWEN] Resposta vazia")
            return ""

        num_imagens = dados.get("num_imagens")
        if num_imagens is None:
            num_imagens = 1 if dados.get("usou_imagem", False) else 0

        logger.info(
            f"[QWEN] resposta OK | "
            f"tempo={dados.get('tempo_segundos', '?')}s | "
            f"num_imagens={num_imagens}"
        )

        return resposta

    except requests.Timeout:
        logger.warning(
            "[QWEN] Timeout — seguindo para fallback"
        )
        return ""

    except requests.ConnectionError:
        logger.warning(
            "[QWEN] Colab offline — seguindo para fallback"
        )
        return ""

    except Exception as e:
        logger.warning(
            f"[QWEN] Falhou: {type(e).__name__}: {e}"
        )
        return ""


def _extrair_json_classificacao(texto: str) -> dict | None:
    """Extrai objeto {classificacao:[...]} ou converte array direto para esse formato."""
    if not texto:
        return None
    texto = re.sub(r"```json\s*", "", texto, flags=re.I)
    texto = re.sub(r"```\s*", "", texto)
    texto = texto.strip()
    if "</think>" in texto:
        texto = texto.split("</think>", 1)[1].strip()

    # Primeiro tenta objeto JSON balanceado pelo primeiro/ultimo delimitador.
    inicio = texto.find("{")
    fim = texto.rfind("}")
    if inicio >= 0 and fim > inicio:
        try:
            data = json.loads(texto[inicio:fim + 1])
            if isinstance(data, dict):
                return data
        except Exception:
            pass

    inicio = texto.find("[")
    fim = texto.rfind("]")
    if inicio >= 0 and fim > inicio:
        try:
            data = json.loads(texto[inicio:fim + 1])
            if isinstance(data, list):
                return {"classificacao": data}
        except Exception:
            pass
    return None


def _normalizar_score_llm(valor) -> int | None:
    """Aceita 85, 85.0, '85' ou '85%' e retorna inteiro 0..100."""
    if valor is None or isinstance(valor, bool):
        return None
    try:
        if isinstance(valor, str):
            valor = valor.strip().replace("%", "").replace(",", ".")
        numero = float(valor)
        if not (0 <= numero <= 100):
            return None
        return int(round(numero))
    except (TypeError, ValueError):
        return None


def _validar_classificacao_llm(texto: str, total_esperado: int) -> dict | None:
    """
    Valida integralmente a resposta antes de aceitar um provider.
    Exige IDs 1..N exatamente uma vez, cluster A/B, score 0..100 e justificativa nao vazia.
    """
    data = _extrair_json_classificacao(texto)
    if not data:
        return None
    classificacoes = data.get("classificacao")
    if not isinstance(classificacoes, list) or len(classificacoes) != total_esperado:
        return None

    ids = []
    normalizadas = []
    for item in classificacoes:
        if not isinstance(item, dict):
            return None
        try:
            idx = int(item.get("id"))
        except (TypeError, ValueError):
            return None
        cluster = str(item.get("cluster") or "").strip().upper()
        score = _normalizar_score_llm(item.get("score_similaridade"))
        justificativa = str(item.get("justificativa") or "").strip()
        if cluster not in {"A", "B"} or score is None or not justificativa:
            return None
        ids.append(idx)
        normalizadas.append({
            "id": idx,
            "cluster": cluster,
            "score_similaridade": score,
            "justificativa": justificativa,
        })

    esperados = list(range(1, total_esperado + 1))
    if sorted(ids) != esperados or len(set(ids)) != total_esperado:
        return None

    normalizadas.sort(key=lambda x: x["id"])
    return {"classificacao": normalizadas}


def _resposta_clustering_json_valida(texto: str, total_esperado: int | None = None) -> bool:
    """Compatibilidade: valida estrutura completa quando total e informado."""
    if total_esperado is None:
        data = _extrair_json_classificacao(texto)
        return bool(data and isinstance(data.get("classificacao"), list) and data["classificacao"])
    return _validar_classificacao_llm(texto, total_esperado) is not None

def _chamar_llm(prompt: str, candidatos: list[dict]) -> dict | None:
    """
    Tenta providers em sequencia e SO aceita uma resposta integralmente valida.

    Retorno:
      {"resposta": <json-normalizado>, "provider_llm": ..., "modelo_llm": ..., "conta_llm": ...}
      ou None se todos falharem/retornarem formato invalido.
    """
    import time as t_mod

    tentativas = _tentativas_clustering(prompt)

    for provider, modelo, conta, chamar in tentativas:
        logger.info(f"[Ag2][Clustering] Tentando {provider} / {modelo}...")
        t0 = t_mod.time()
        try:
            resposta = chamar() or ""
        except Exception as e:
            logger.warning(f"[Ag2][Clustering] {provider}/{modelo} falhou: {type(e).__name__}: {e}")
            resposta = ""

        if not resposta:
            logger.info(f"[Ag2][Clustering] {provider}/{modelo} sem resposta — proximo provider")
            continue

        _log_resposta_llm(f"{provider} | {modelo}", resposta)
        validada = _validar_classificacao_llm(resposta, len(candidatos))
        if validada is None:
            logger.warning(
                f"[Ag2][Clustering] {provider}/{modelo} respondeu em {t_mod.time()-t0:.1f}s, "
                "mas a classificacao esta incompleta/invalida — tentando proximo provider"
            )
            continue

        logger.info(f"[Ag2][Clustering] resposta valida: {provider}/{modelo} em {t_mod.time()-t0:.1f}s")
        return {
            "resposta": json.dumps(validada, ensure_ascii=False),
            "provider_llm": provider,
            "modelo_llm": modelo,
            "conta_llm": conta,
        }

    logger.warning("[Ag2][Clustering] Todos os providers falharam ou retornaram JSON invalido")
    return None

def _tentativas_clustering(prompt: str) -> list[tuple]:
    """
    (provider, modelo, conta, chamar) na ordem de ORDEM_COMPARAVEIS (services/ia.py).
    IA sem chave configurada fica de fora.
    """
    tentativas = []
    for nome in ia.ordem("ORDEM_COMPARAVEIS"):
        if nome in ("groq1", "groq2"):
            chave = ia.chave_groq(nome)
            if chave:
                conta = "GROQ_API_KEY_2" if nome == "groq2" else "GROQ_API_KEY"
                tentativas.append(("groq", ia.modelo("GROQ_MODELO_TEXTO_GRANDE"), conta,
                                   lambda c=chave: _chamar_groq(prompt, c)))
        elif nome == "gemini":
            chave = ia.chave_gemini()
            if chave:
                tentativas.append(("gemini", ia.modelo("GEMINI_MODELO"), "GOOGLE_API_KEY_2/GOOGLE_API_KEY",
                                   lambda c=chave: _chamar_gemini(prompt, c)))
        elif nome in ("nvidia", "zai"):
            variavel = ia.PROVEDORES_OPENAI[nome]["chave"]
            if ia.obter_config(variavel):
                tentativas.append((nome, ia.modelo_texto(nome), variavel,
                                   lambda p=nome: _chamar_openai_texto(prompt, p)))
        elif nome == "qwen":
            if _obter_secret("QWEN_API_URL"):
                tentativas.append(("qwen_colab", "Qwen3-VL-8B", "QWEN_API_KEY",
                                   lambda: _chamar_qwen_colab(prompt, max_new_tokens=1600)))
    return tentativas


def _chamar_openai_texto(prompt: str, provedor: str, api_key: str | None = None) -> str:
    """NVIDIA ou Z.AI (modelo de texto do .env), "pensar" desligado. Retorna "" se falhar."""
    nome_modelo = ia.modelo_texto(provedor)
    try:
        texto = ia.com_regra_429(lambda: ia.chamar_openai_compativel(
            provedor, nome_modelo,
            [
                {"role": "system", "content": "Responda SOMENTE com JSON valido, sem markdown, sem texto extra."},
                {"role": "user", "content": prompt},
            ],
            max_tokens=4096, temperature=0.1, timeout_s=30.0 if provedor == "nvidia" else 60.0,
            chave=api_key,
        ), f"Ag2 {provedor}")
        if texto:
            logger.info(f"    [LLM] {provedor} {nome_modelo} respondeu OK")
        return texto
    except Exception as e:
        logger.warning(f"    [LLM] {provedor} {nome_modelo} falhou: {e}")
        return ""


def _chamar_nvidia(prompt: str, api_key: str) -> str:
    """Chama NVIDIA NIM (NVIDIA_MODELO_TEXTO). Timeout 30s, sem retries longos.

    Antes: meta/llama-3.3-70b-instruct (EOL 26/08/2026) e openai/gpt-oss-20b (EOL
    18/11/2026). Hoje o nemotron de texto, com o "pensar" desligado (services/ia.py).
    """
    if not api_key:
        return ""
    return _chamar_openai_texto(prompt, "nvidia", api_key)


def _chamar_groq(prompt: str, api_key: str, model: str | None = None) -> str:
    """Chama Groq com Structured Outputs (JSON Schema strict). Retorna "" se falhar."""
    if not api_key:
        return ""
    model = model or ia.modelo("GROQ_MODELO_TEXTO_GRANDE")
    try:
        from groq import Groq
        # max_retries=0: quem decide repetir e a regra do 429 (services/ia.py).
        client = Groq(api_key=api_key, max_retries=0)

        response = ia.com_regra_429(lambda: client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": prompt}],
            reasoning_effort="low",
            reasoning_format="hidden",
            temperature=0.1,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "classificacao_comparaveis",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "classificacao": {
                                "type": "array",
                                "items": {
                                    "type": "object",
                                    "properties": {
                                        "id": {"type": "integer"},
                                        "cluster": {"type": "string", "enum": ["A", "B"]},
                                        "score_similaridade": {"type": "integer"},
                                        "justificativa": {"type": "string"}
                                    },
                                    "required": ["id", "cluster", "score_similaridade", "justificativa"],
                                    "additionalProperties": False
                                }
                            }
                        },
                        "required": ["classificacao"],
                        "additionalProperties": False
                    }
                }
            },
            max_completion_tokens=2500,
        ), "Ag2 groq")

        texto = response.choices[0].message.content or ""
        if texto:
            logger.info(f"    [LLM] Groq {model} respondeu OK")
        return texto
    except Exception as e:
        logger.warning(f"    [LLM] Groq {model} falhou: {e}")
        return ""


def _chamar_gemini(prompt: str, api_key: str) -> str:
    """Chama Gemini (gemini-3.5-flash-lite) com resposta JSON forcada. Retorna "" se falhar."""
    if not api_key:
        return ""
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)
        response = ia.com_regra_429(lambda: client.models.generate_content(
            model=ia.modelo("GEMINI_MODELO"),
            contents=[types.Content(role="user", parts=[types.Part.from_text(text=prompt)])],
            config=types.GenerateContentConfig(
                temperature=0,
                response_mime_type="application/json",
            ),
        ), "Ag2 gemini")
        logger.info(f"    [LLM] Gemini {ia.modelo('GEMINI_MODELO')} respondeu OK")
        return response.text or ""
    except Exception as e:
        logger.warning(f"    [LLM] Gemini falhou: {e}")
        return ""


def _marcar_sem_julgamento_llm(
    candidatos: list[dict],
    motivo: str,
    classificado_por: str,
    lote_llm: int | None = None,
) -> list[dict]:
    """Marca falha tecnica sem fingir que o candidato foi julgado como nao comparavel."""
    for c in candidatos:
        c["cluster"] = None
        c["status_julgamento"] = "NAO_JULGADO"
        c["ranking_llm"] = None
        c["score_llm"] = None
        c["classificado_por"] = classificado_por
        c["provider_llm"] = None
        c["modelo_llm"] = None
        c["lote_llm"] = lote_llm
        c["justificativa"] = motivo
    return candidatos

def _parsear_resposta_llm(
    resposta: str,
    candidatos: list[dict],
    provider_llm: str,
    modelo_llm: str,
    lote_llm: int,
    conta_llm: str = "",
) -> list[dict]:
    """Aplica uma resposta JA validada e preserva score Python separado do score LLM."""
    data = _validar_classificacao_llm(resposta, len(candidatos))
    if data is None:
        return _marcar_sem_julgamento_llm(
            candidatos,
            "Resposta LLM ficou invalida na etapa de aplicacao",
            "llm_resposta_invalida",
            lote_llm=lote_llm,
        )

    por_id = {item["id"]: item for item in data["classificacao"]}
    for idx, candidato in enumerate(candidatos, 1):
        item = por_id[idx]
        candidato["cluster"] = item["cluster"]
        candidato["status_julgamento"] = "JULGADO_LLM"
        candidato["score_llm"] = round(item["score_similaridade"] / 100.0, 4)
        candidato["justificativa"] = item["justificativa"]
        candidato["classificado_por"] = "llm"
        candidato["provider_llm"] = provider_llm
        candidato["modelo_llm"] = modelo_llm
        candidato["conta_llm"] = conta_llm
        candidato["lote_llm"] = lote_llm
        # score_similaridade permanece como alias legado do score Python.
        if "score_pre_llm" not in candidato:
            candidato["score_pre_llm"] = candidato.get("score_similaridade", 0.0)
    return candidatos

def _fallback_numerico(candidatos: list[dict], top_n: int | None = None) -> list[dict]:
    """
    Fallback deterministico.

    - top_n=None: comportamento manual/usar_llm=False, threshold 0.60.
    - top_n=N: usado SOMENTE quando nenhum provider LLM julgou nenhum candidato;
      promove os N melhores do ranking Python para Cluster A.
    """
    ordenados = sorted(candidatos, key=lambda x: x.get("score_pre_llm", x.get("score_similaridade", 0)), reverse=True)

    if top_n is not None:
        limite = min(max(int(top_n), 0), len(ordenados))
        for ranking, c in enumerate(ordenados, 1):
            score = c.get("score_pre_llm", c.get("score_similaridade", 0)) or 0
            c["ranking_llm"] = None
            c["score_llm"] = None
            c["provider_llm"] = None
            c["modelo_llm"] = None
            c["status_julgamento"] = "FALLBACK_PYTHON"
            c["classificado_por"] = "fallback_python_top20"
            if ranking <= limite:
                c["cluster"] = "A"
                c["justificativa"] = f"Fallback tecnico: top {limite} do ranking Python (score={score:.3f})"
            else:
                c["cluster"] = "B"
                c["justificativa"] = f"Fallback tecnico: fora do top {limite} do ranking Python (score={score:.3f})"
        return ordenados

    THRESHOLD = 0.60
    for ranking, c in enumerate(ordenados, 1):
        score = c.get("score_pre_llm", c.get("score_similaridade", 0)) or 0
        c["ranking_llm"] = ranking
        c["score_llm"] = None
        c["provider_llm"] = None
        c["modelo_llm"] = None
        c["status_julgamento"] = "FALLBACK_PYTHON"
        c["classificado_por"] = "fallback_numerico"
        if score >= THRESHOLD:
            c["cluster"] = "A"
            c["justificativa"] = f"Score Python {score:.2f} >= {THRESHOLD}"
        else:
            c["cluster"] = "B"
            c["justificativa"] = f"Score Python {score:.2f} < {THRESHOLD}"
    return ordenados

def identificar_comparaveis(
    imovel_alvo: dict,
    imoveis_coletados: Optional[list[dict]] = None,
    arquivo_entrada: str = "imoveis_completos_ag1.json",
    arquivo_saida: str = "imoveis_comparaveis_ag2.json",
    usar_llm: bool = True,
    run_id: str | None = None,
    id_execucao: str | None = None,
) -> dict:
    """
    Identifica comparaveis com pre-classificacao + score Python + julgamento LLM validado.

    Parametros
    ----------
    imovel_alvo : dict
        Imovel de referencia (tipo, area, cidade e demais caracteristicas).
    imoveis_coletados : list[dict], opcional
        Saida do Agente 1. Se None, carrega de `arquivo_entrada`
        (fallback para imoveis_coletados_ag1.json).
    arquivo_entrada / arquivo_saida : str
        Nomes dos JSONs de entrada/saida (relativos ao diretorio da execucao).
    usar_llm : bool
        Se False, usa apenas o ranking Python (sem clustering por LLM).
    run_id : str | None
        Isola os arquivos da avaliacao em data/run_<run_id>/; sem run_id
        mantem os caminhos legados em data/.
    id_execucao : str | None
        Gravado no JSON de saida; os Agentes 3/4/5 so aceitam o arquivo desta
        avaliacao (ver agents/execucao.py).

    Retorna
    -------
    dict com: comparaveis (Cluster A + B ranqueados), terrenos (separados),
    resumo (totais e metodo). A zona homogenea e gerada por
    `analisar_zona_homogenea`, chamada separadamente pelo orquestrador.
    """
    logger.info("=" * 60)
    logger.info("AGENTE 2: IDENTIFICADOR DE COMPARAVEIS")
    logger.info("=" * 60)

    alertas_entrada = _validar_imovel_alvo(imovel_alvo)
    run_dir = _obter_data_dir(run_id)

    # 1. Carrega dados
    if imoveis_coletados is None:
        # Com run_id, JAMAIS buscar arquivo global: isso quebraria o isolamento entre
        # avaliacoes (poderia carregar dados de uma execucao anterior). Sem run_id,
        # usa os caminhos legados diretamente em data/.
        if _sanitizar_run_id(run_id):
            candidatos_caminho = [
                os.path.join(run_dir, arquivo_entrada),
                os.path.join(run_dir, "imoveis_coletados_ag1.json"),
            ]
        else:
            candidatos_caminho = [
                os.path.join(DATA_DIR, arquivo_entrada),
                os.path.join(DATA_DIR, "imoveis_coletados_ag1.json"),
            ]
        caminho = next((p for p in candidatos_caminho if os.path.exists(p)), None)
        if not caminho:
            logger.error("Nenhum arquivo de imoveis encontrado")
            return {
                "status": "erro_sem_entrada",
                "run_id": _sanitizar_run_id(run_id),
                "imovel_alvo": imovel_alvo,
                "comparaveis": [],
                "terrenos": [],
                "alertas": alertas_entrada + ["Nenhum arquivo do Agente 1 encontrado"],
                "resumo": {},
            }
        try:
            with open(caminho, "r", encoding="utf-8") as f:
                imoveis_coletados = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise RuntimeError(f"Agente 2: falha ao ler entrada {caminho}: {e}") from e
        logger.info(f"Carregados: {len(imoveis_coletados)} imoveis de {caminho}")

    imoveis_coletados = list(imoveis_coletados or [])

    # 1b. Marca o proprio anuncio do alvo (se ele estiver entre os coletados).
    # Nao remove: apenas sinaliza eh_anuncio_do_alvo=True para que o Ag5 o exclua
    # do calculo de preco (evita ancoragem no preco pedido), enquanto ele ainda
    # aparece nos comparaveis/interface. Deteccao conservadora, sem LLM.
    total_marcados_alvo = _marcar_anuncio_do_alvo(imovel_alvo, imoveis_coletados)

    # 2. Separa terrenos de forma robusta
    terrenos = [i for i in imoveis_coletados if _eh_terreno(i)]
    filtrados = [i for i in imoveis_coletados if not _eh_terreno(i)]
    logger.info(f"[Ag2][PreClassificacao] construidos={len(filtrados)} | terrenos_separados={len(terrenos)}")

    # 3. Estatisticas / referencia
    estatisticas_areas = _calcular_estatisticas_areas(filtrados, imovel_alvo)
    area_alvo = _obter_area_construida(imovel_alvo)
    terreno_alvo = _obter_area_terreno(imovel_alvo) if _eh_casa(imovel_alvo) else None
    caracteristicas_alvo = _extrair_caracteristicas(imovel_alvo)
    terreno_elimina = len(terrenos) < MIN_TERRENOS_TERRENO_NAO_ELIMINA
    if _eh_casa(imovel_alvo):
        logger.info(
            f"[Ag2][PreClassificacao] {len(terrenos)} terrenos coletados: area do terreno "
            + ("elimina (o Agente 5 nao vai separar o terreno)" if terreno_elimina
               else "nao elimina (o Agente 5 separa o terreno)")
        )

    # 4. Pre-classificacao (com relaxamento adaptativo do limite de area).
    #
    # Primeiro roda com o limite padrao (30%). Se sobrarem poucos elegiveis, um
    # corte rigido pode estar estrangulando a amostra em bairros com poucos
    # anuncios; nesse caso refaz a pre-classificacao com um limite mais generoso
    # (45%). As caracteristicas eliminatorias continuam valendo em ambos os casos.
    def _rodar_pre_classificacao(limite_area_pct: float):
        aprovados = []
        reprovados = []
        for im in filtrados:
            pre = _pre_classificar(
                imovel_alvo, im,
                caracteristicas_alvo=caracteristicas_alvo,
                limite_area_pct=limite_area_pct,
                terreno_elimina=terreno_elimina,
            )
            im["pre_classificacao"] = pre
            if pre["elegivel_llm"]:
                aprovados.append(im)
            else:
                reprovados.append(im)
        return aprovados, reprovados

    limite_area_usado = LIMITE_AREA_PRE_CLASSIFICACAO
    elegiveis, incompativeis_pre = _rodar_pre_classificacao(limite_area_usado)

    if len(elegiveis) < MIN_ELEGIVEIS_PRE_CLASSIFICACAO and len(filtrados) > len(elegiveis):
        logger.info(
            f"[Ag2][PreClassificacao] apenas {len(elegiveis)} elegiveis com limite "
            f"{round(LIMITE_AREA_PRE_CLASSIFICACAO*100)}%; relaxando para "
            f"{round(LIMITE_AREA_PRE_CLASSIFICACAO_RELAXADO*100)}% (minimo desejado="
            f"{MIN_ELEGIVEIS_PRE_CLASSIFICACAO})"
        )
        limite_area_usado = LIMITE_AREA_PRE_CLASSIFICACAO_RELAXADO
        elegiveis, incompativeis_pre = _rodar_pre_classificacao(limite_area_usado)
        logger.info(
            f"[Ag2][PreClassificacao] apos relaxamento: elegiveis={len(elegiveis)} | "
            f"reprovados={len(incompativeis_pre)}"
        )

    # Anota os reprovados com os campos padrao de descarte.
    for im in incompativeis_pre:
        pre = im.get("pre_classificacao") or {}
        im["cluster"] = "B"
        im["status_julgamento"] = "REPROVADO_PRE_CLASSIFICACAO"
        im["ranking_llm"] = None
        im["score_llm"] = None
        im["classificado_por"] = "python_pre_classificacao"
        im["provider_llm"] = None
        im["modelo_llm"] = None
        motivos = pre.get("motivos_incompatibilidade") or []
        im["justificativa"] = "Pre-classificacao: " + "; ".join(motivos)

    # 4b. Detalhamento auditavel dos reprovados: quantos cairam por cada motivo
    # e quais caracteristicas mais eliminaram. Um imovel pode ter mais de um motivo.
    logger.info(
        f"[Ag2][PreClassificacao] limite_area={round(limite_area_usado*100)}% | "
        f"area_alvo={area_alvo}m2 | terreno_alvo={terreno_alvo}m2 | "
        f"elegiveis={len(elegiveis)} | reprovados={len(incompativeis_pre)}"
    )
    if incompativeis_pre:
        por_area = por_terreno = por_caracteristica = 0
        contagem_caracteristicas: dict[str, int] = {}
        for im in incompativeis_pre:
            pre = im.get("pre_classificacao") or {}
            dif_area = (pre.get("area_construida") or {}).get("diferenca_percentual")
            lim_area = (pre.get("area_construida") or {}).get("limite_percentual")
            dif_terr = (pre.get("area_terreno") or {}).get("diferenca_percentual")
            lim_terr = (pre.get("area_terreno") or {}).get("limite_percentual")
            terreno_eliminou = (pre.get("area_terreno") or {}).get("elimina", True)
            divergencias = pre.get("divergencias_caracteristicas") or []
            if dif_area is not None and lim_area is not None and dif_area > lim_area:
                por_area += 1
            if terreno_eliminou and dif_terr is not None and lim_terr is not None and dif_terr > lim_terr:
                por_terreno += 1
            if divergencias:
                por_caracteristica += 1
                for nome in divergencias:
                    contagem_caracteristicas[nome] = contagem_caracteristicas.get(nome, 0) + 1
        logger.info(
            f"[Ag2][PreClassificacao] motivos da reprovacao (podem se sobrepor): "
            f"area_construida>{round(limite_area_usado*100)}%={por_area} | "
            f"area_terreno>{round(limite_area_usado*100)}%={por_terreno} | "
            f"caracteristica_divergente={por_caracteristica}"
        )
        if contagem_caracteristicas:
            top = sorted(contagem_caracteristicas.items(), key=lambda kv: kv[1], reverse=True)
            detalhe = " | ".join(f"{nome}={qtd}" for nome, qtd in top)
            logger.info(f"[Ag2][PreClassificacao] caracteristicas que mais eliminaram: {detalhe}")
        # Amostra dos primeiros reprovados com a justificativa completa, para auditoria.
        for im in incompativeis_pre[:5]:
            ident = im.get("listing_id") or im.get("id") or im.get("url") or "?"
            motivos_txt = "; ".join((im.get("pre_classificacao") or {}).get("motivos_incompatibilidade") or [])
            logger.info(f"  [reprovado] id={ident} | {motivos_txt}")
        if len(incompativeis_pre) > 5:
            logger.info(f"  [reprovado] ... e mais {len(incompativeis_pre) - 5} imovel(is)")

    # 5. Score Python robusto; preserva campo legado e novo campo auditavel.
    for im in filtrados:
        score = _calcular_score_similaridade(imovel_alvo, im)
        im["score_pre_llm"] = score
        im["score_similaridade"] = score  # alias legado

    elegiveis.sort(key=lambda x: x.get("score_pre_llm", 0), reverse=True)
    for ranking_pre, im in enumerate(elegiveis, 1):
        im["ranking_pre_llm"] = ranking_pre

    # 15 por chamada: medido contra 8 em 24/11/2026 (docs/PENDENCIAS.md, Resolvido).
    # Mudar o tamanho muda um pouco quem a IA classifica como A.
    TAMANHO_LOTE = 15
    llm_tentados = 0
    llm_classificados = 0
    llm_nao_julgados = 0
    classificados_elegiveis = []

    # 6. LLM
    if usar_llm and elegiveis:
        import time as t_ag2
        for im in elegiveis:
            im["pre_classificacao"]["enviado_llm"] = True

        lotes = [elegiveis[i:i + TAMANHO_LOTE] for i in range(0, len(elegiveis), TAMANHO_LOTE)]
        logger.info(f"[Ag2][Clustering] {len(elegiveis)} elegiveis em {len(lotes)} lote(s)")

        for num_lote, lote in enumerate(lotes, 1):
            llm_tentados += len(lote)
            prompt = _montar_prompt_clustering(imovel_alvo, lote,
                                               terreno_corrigido=_eh_casa(imovel_alvo) and not terreno_elimina,
                                               limite_area_pct=limite_area_usado)
            retorno_llm = _chamar_llm(prompt, lote)
            if retorno_llm:
                lote = _parsear_resposta_llm(
                    retorno_llm["resposta"], lote,
                    provider_llm=retorno_llm["provider_llm"],
                    modelo_llm=retorno_llm["modelo_llm"],
                    conta_llm=retorno_llm.get("conta_llm", ""),
                    lote_llm=num_lote,
                )
                llm_classificados += len(lote)
            else:
                lote = _marcar_sem_julgamento_llm(
                    lote,
                    "Nenhum provider retornou classificacao completa e valida",
                    "llm_indisponivel",
                    lote_llm=num_lote,
                )
                llm_nao_julgados += len(lote)
            classificados_elegiveis.extend(lote)
            if num_lote < len(lotes):
                t_ag2.sleep(3)

        # Se TODOS os julgamentos LLM falharam, top 20 do Python vira fallback.
        if llm_classificados == 0 and elegiveis:
            logger.warning(
                f"[Ag2][Fallback] Nenhum candidato foi julgado por LLM; usando top {TOP_N_FALLBACK_PYTHON} do ranking Python"
            )
            classificados_elegiveis = _fallback_numerico(elegiveis, top_n=TOP_N_FALLBACK_PYTHON)
            llm_nao_julgados = len(elegiveis)
    elif usar_llm:
        classificados_elegiveis = []
    else:
        classificados_elegiveis = _fallback_numerico(elegiveis)

    # Ranking LLM apenas para candidatos realmente julgados pela LLM.
    julgados = [c for c in classificados_elegiveis if c.get("status_julgamento") == "JULGADO_LLM"]
    julgados.sort(key=lambda x: (x.get("score_llm") if x.get("score_llm") is not None else -1), reverse=True)
    for ranking, c in enumerate(julgados, 1):
        c["ranking_llm"] = ranking

    todos_construidos = classificados_elegiveis + incompativeis_pre
    cluster_a = sorted(
        [c for c in todos_construidos if c.get("cluster") == "A"],
        key=lambda x: (
            0 if x.get("ranking_llm") is not None else 1,
            x.get("ranking_llm") or x.get("ranking_pre_llm") or 999999,
        ),
    )
    cluster_b = [c for c in todos_construidos if c.get("cluster") == "B"]
    nao_julgados = [c for c in todos_construidos if c.get("cluster") is None]

    for t in terrenos:
        t["cluster"] = "terreno"
        t["status_julgamento"] = "SEPARADO_TIPO"
        t["ranking_llm"] = None
        t["classificado_por"] = "separacao_tipo"
        t["justificativa"] = "Terreno separado do ranking de imoveis construidos"

    resultado_final = cluster_a + cluster_b + nao_julgados + terrenos

    resumo_pre = {
        "total_construidos": len(filtrados),
        "elegiveis_apos_pre_classificacao": len(elegiveis),
        "incompativeis_pre_classificacao": len(incompativeis_pre),
        "regra_area_percentual": round(limite_area_usado * 100),
        "regra_area_percentual_padrao": round(LIMITE_AREA_PRE_CLASSIFICACAO * 100),
        "relaxamento_area_acionado": limite_area_usado != LIMITE_AREA_PRE_CLASSIFICACAO,
        # Casa: area do terreno eliminou? (nao, com MIN_TERRENOS_TERRENO_NAO_ELIMINA terrenos)
        "terreno_elimina": _eh_casa(imovel_alvo) and terreno_elimina,
        "caracteristicas_eliminatorias": list(CARACTERISTICAS_PRE_CLASSIFICACAO.keys()),
        "estatisticas_areas": estatisticas_areas,
        "referencia_alvo": {"area_construida": area_alvo, "area_terreno": terreno_alvo},
        "caracteristicas_alvo": caracteristicas_alvo,
    }

    resumo = {
        "total_analisados": len(filtrados),
        "cluster_a": len(cluster_a),
        "cluster_b": len(cluster_b),
        "nao_julgados": len(nao_julgados),
        "terrenos_separados": len(terrenos),
        "anuncios_do_alvo_marcados": total_marcados_alvo,
        "llm_tentados": llm_tentados,
        "llm_classificados": llm_classificados,
        "llm_nao_julgados": llm_nao_julgados,
        "fallback_python_top20_acionado": bool(usar_llm and elegiveis and llm_classificados == 0),
        "metodo": "pre_classificacao_python + score_python + clustering_llm_validado" if usar_llm else "pre_classificacao_python + score_python",
        "pre_classificacao": resumo_pre,
    }

    status = "ok"
    if not cluster_a and elegiveis:
        status = "alerta_sem_cluster_a"
    if not filtrados and not terrenos:
        status = "erro_sem_candidatos"

    saida = {
        "status": status,
        "run_id": _sanitizar_run_id(run_id),
        "id_execucao": id_execucao,
        "imovel_alvo": imovel_alvo,
        "comparaveis": resultado_final,
        "cluster_a": cluster_a,
        "cluster_b": cluster_b,
        "nao_julgados": nao_julgados,
        "terrenos": terrenos,
        "estatisticas_areas": estatisticas_areas,
        "pre_classificacao": resumo_pre,
        "alertas": alertas_entrada,
        "resumo": resumo,
    }

    # Resumo final auditavel (mesmo padrao do Agente 1): consolida numeros e status.
    logger.info("=" * 55)
    logger.info(f"[Ag2] RESULTADO FINAL: status={status}")
    logger.info(f"[Ag2]   Construidos analisados : {len(filtrados)}")
    logger.info(f"[Ag2]   Elegiveis pos-pre-class: {len(elegiveis)} | reprovados_pre: {len(incompativeis_pre)}")
    logger.info(f"[Ag2]   Cluster A (comparaveis): {len(cluster_a)}")
    logger.info(f"[Ag2]   Cluster B (descartados): {len(cluster_b)}")
    logger.info(f"[Ag2]   Nao julgados (falha LLM): {len(nao_julgados)}")
    logger.info(f"[Ag2]   Terrenos separados     : {len(terrenos)}")
    logger.info(f"[Ag2]   LLM: tentados={llm_tentados} | classificados={llm_classificados} | nao_julgados={llm_nao_julgados}")
    if resumo["fallback_python_top20_acionado"]:
        logger.info(f"[Ag2]   [!] Fallback Python top {TOP_N_FALLBACK_PYTHON} acionado (nenhum julgamento LLM)")
    logger.info("=" * 55)

    caminho_saida = os.path.join(run_dir, arquivo_saida)
    _salvar_json_atomico(saida, caminho_saida)
    saida["arquivo_saida"] = caminho_saida
    logger.info(f"Salvo em: {caminho_saida}")
    return saida

LARGURA_IMAGEM_GRAVADA = 800


def _imagem_para_gravar(png: bytes | None) -> str | None:
    """
    Imagem de satelite da zona em JPEG reduzido (largura ate LARGURA_IMAGEM_GRAVADA), em
    base64, para ir junto do resultado no banco (~100 KB; o PNG tem ~1,1 MB). Antes so o
    caminho do arquivo era gravado: em outra maquina a imagem nao aparecia, e na mesma
    aparecia a da ultima avaliacao (Cambe, 02/11/2026).
    """
    if not png:
        return None
    try:
        import base64
        import io
        from PIL import Image
        img = Image.open(io.BytesIO(png)).convert("RGB")
        if img.width > LARGURA_IMAGEM_GRAVADA:
            img = img.resize((LARGURA_IMAGEM_GRAVADA, round(img.height * LARGURA_IMAGEM_GRAVADA / img.width)))
        saida = io.BytesIO()
        img.save(saida, format="JPEG", quality=75, optimize=True)
        return base64.b64encode(saida.getvalue()).decode("ascii")
    except Exception as e:
        logger.warning(f"[Ag2][Zona] imagem nao convertida para gravar: {type(e).__name__}: {e}")
        return None


def _obter_imagem_satelite(endereco: str, lat: float = None, lon: float = None, zoom: int = 16) -> bytes:
    """
    Gera imagem de satelite via Google Maps Static API.
    Usa maptype=hybrid (satelite + nomes de ruas) com scale=2 (alta resolucao)
    e marcador vermelho no imovel alvo.
    Retorna bytes da imagem PNG (1280x1280 pixels efetivos).
    Gasta 1 chamada das 10.000/mes gratis.
    """
    maps_key = os.getenv("GOOGLE_MAPS_KEY", "")
    if not maps_key:
        logger.warning("GOOGLE_MAPS_KEY nao configurada")
        return b""

    import requests

    # Usa coordenadas se disponiveis, senao endereco textual
    center = f"{lat},{lon}" if lat and lon else endereco

    params = {
        "center": center,
        "zoom": zoom,
        "size": "640x640",
        "scale": 2,  # Alta resolucao (1280x1280 efetivo)
        "maptype": "hybrid",  # Satelite + nomes de ruas
        "markers": f"color:red|{center}",  # Marcador no alvo
        "key": maps_key,
    }
    try:
        r = requests.get(
            "https://maps.googleapis.com/maps/api/staticmap",
            params=params,
            timeout=15,
        )
        if r.status_code == 200 and "image" in r.headers.get("content-type", ""):
            return r.content
        else:
            logger.warning(f"Maps Static API erro: {r.status_code}")
            return b""
    except Exception as e:
        logger.warning(f"Maps Static API falhou: {e}")
        return b""


def _analisar_zona_homogenea(imagem_bytes: bytes, endereco_alvo: str) -> dict:
    """
    Analisa visualmente a zona. IAs de visao na ordem de ORDEM_ZONA (services/ia.py;
    padrao: Gemini -> Groq (1a chave) -> NVIDIA). Se nenhuma responder: raio
    RAIO_FALLBACK_METROS.
    """
    import base64
    import time as t_zona

    fallback = {
        "raio_metros": RAIO_FALLBACK_METROS,
        "raio_sugerido_metros": RAIO_FALLBACK_METROS,
        "descricao_zona_homogenea": "Analise visual nao disponivel; raio fallback aplicado",
        "confianca": "baixa",
        "provider_visao": "fallback",
    }

    def _chave(nome: str) -> str:
        if nome in ("groq1", "groq2"):
            return ia.chave_groq(nome)
        if nome == "gemini":
            # A zona usa a GOOGLE_API_KEY (as outras tarefas preferem a _2).
            return ia.obter_config("GOOGLE_API_KEY") or ia.obter_config("GOOGLE_API_KEY_2")
        if nome in ia.PROVEDORES_OPENAI:
            return ia.obter_config(ia.PROVEDORES_OPENAI[nome]["chave"])
        if nome == "qwen":
            return "ok" if (_obter_secret("QWEN_API_URL") and _obter_secret("QWEN_API_KEY")) else ""
        return ""

    ordem = [(nome, _chave(nome)) for nome in ia.ordem("ORDEM_ZONA")]
    ordem = [(nome, chave) for nome, chave in ordem if chave]
    if not ordem:
        logger.warning("Nenhum provider de visao configurado — usando raio fallback")
        return fallback

    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(imagem_bytes))
        buffer = io.BytesIO()
        img.save(buffer, format="JPEG", quality=85)
        imagem_comprimida = buffer.getvalue()
        img_b64 = base64.b64encode(imagem_comprimida).decode("utf-8")
        img_mime = "image/jpeg"
    except Exception:
        img_b64 = base64.b64encode(imagem_bytes).decode("utf-8")
        img_mime = "image/png"

    prompt = f"""Analise a imagem de satelite centrada no imovel alvo (marcador vermelho).
Endereco: {endereco_alvo}

Defina uma ZONA HOMOGENEA usando SOMENTE elementos visiveis.
Nao use conhecimento externo, preco, renda ou perfil socioeconomico.

ANALISE:
1. Padrao construtivo aparente.
2. Homogeneidade visual.
3. Densidade urbana.
4. Existencia e proximidade de transicoes visuais relevantes.
5. Escolha LIVREMENTE um raio em metros que melhor represente a area visualmente homogenea.
   Nao escolha a partir de uma lista fixa. Use um numero inteiro e justifique visualmente.

RESPONDA SOMENTE JSON:
{{
  "padrao_construtivo": "...",
  "homogeneidade_visual": "alta | media | baixa | indefinida",
  "densidade_urbana": "baixa | media | alta | indefinida",
  "transicao_visual": "...",
  "raio_sugerido_metros": 650,
  "justificativa_raio": "...",
  "descricao_zona_homogenea": "...",
  "confianca": "alta | media | baixa"
}}"""

    for nome, chave in ordem:
        t0 = t_zona.time()
        resultado = None
        if nome == "qwen":
            resposta = _chamar_qwen_colab(prompt=prompt, imagem_bytes=imagem_bytes, max_new_tokens=1024)
            if resposta:
                _log_resposta_llm("Qwen3-VL-8B Colab - Zona Homogenea", resposta)
                resultado = _parsear_json_zona(resposta)
        elif nome == "gemini":
            resultado = _chamar_gemini_visao(prompt, imagem_bytes, chave)
        elif nome in ("groq1", "groq2"):
            resultado = _chamar_groq_visao(prompt, img_b64, img_mime, chave)
        elif nome in ia.PROVEDORES_OPENAI:
            resultado = _chamar_openai_visao(prompt, img_b64, img_mime, nome, chave)
        if resultado:
            resultado["provider_visao"] = "qwen_colab" if nome == "qwen" else ia.provedor_de(nome)
            resultado["modelo_visao"] = ia.modelo_visao(nome)
            logger.info(f"[Ag2][Zona] {nome} em {t_zona.time()-t0:.1f}s")
            return resultado

    return fallback

def _chamar_nvidia_visao(prompt: str, img_b64: str, img_mime: str, api_key: str) -> dict | None:
    """Chama NVIDIA NIM (NVIDIA_MODELO_VISAO) para analise visual."""
    return _chamar_openai_visao(prompt, img_b64, img_mime, "nvidia", api_key)


def _chamar_openai_visao(prompt: str, img_b64: str, img_mime: str, provedor: str,
                         api_key: str | None = None) -> dict | None:
    """NVIDIA ou Z.AI com a imagem de satelite (modelo de visao do .env).

    NVIDIA antes: google/gemma-4-31b-it e meta/llama-3.2-11b-vision-instruct, ambos
    desativados. Hoje o nemotron de visao, com o "pensar" desligado. Timeout 60s:
    com a imagem de satelite ele leva ~25s (24/11/2026), e 30s cortava a resposta.
    """
    nome_modelo = ia.modelo_visao(provedor)
    try:
        texto = ia.com_regra_429(lambda: ia.chamar_openai_compativel(
            provedor, nome_modelo,
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{img_mime};base64,{img_b64}"}
                        }
                    ]
                }
            ],
            max_tokens=1024, temperature=0.1, timeout_s=60.0, chave=api_key,
        ), f"Ag2 zona {provedor}")
        logger.info(f"{provedor} ({nome_modelo}) respondeu ({len(texto)} chars)")

        return _validar_zona_llm(texto)

    except Exception as e:
        logger.warning(f"    [LLM] {provedor} visao falhou: {e}")
        return None


def _chamar_groq_visao(prompt: str, img_b64: str, img_mime: str, api_key: str) -> dict | None:
    """Chama Groq (qwen3.8-27b) com imagem para zona homogenea. Retorna dict ou None.

    O qwen3.6-27b foi descontinuado (decommission 14/09/2026); qwen3.8-27b e o
    substituto oficial do Groq e tambem aceita imagem.
    """
    try:
        from groq import Groq
        client = Groq(api_key=api_key, max_retries=0)

        response = ia.com_regra_429(lambda: client.chat.completions.create(
            model=ia.modelo("GROQ_MODELO_VISAO"),
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{img_mime};base64,{img_b64}"}
                        }
                    ]
                }
            ],
            temperature=0,
            max_completion_tokens=1024,
            # JSON Schema Mode: o qwen3.8-27b suporta oficialmente e garante a
            # estrutura completa da zona, reduzindo respostas incompletas.
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "zona_homogenea",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "padrao_construtivo": {"type": "string"},
                            "homogeneidade_visual": {"type": "string"},
                            "densidade_urbana": {"type": "string"},
                            "transicao_visual": {"type": "string"},
                            "raio_sugerido_metros": {"type": "integer"},
                            "justificativa_raio": {"type": "string"},
                            "descricao_zona_homogenea": {"type": "string"},
                            "confianca": {"type": "string"},
                        },
                        "required": list(CAMPOS_OBRIGATORIOS_ZONA),
                        "additionalProperties": False,
                    },
                },
            },
        ), "Ag2 zona groq")

        texto = response.choices[0].message.content or ""
        logger.info(f"Groq Vision ({ia.modelo('GROQ_MODELO_VISAO')}) respondeu ({len(texto)} chars)")

        return _validar_zona_llm(texto)

    except Exception as e:
        logger.warning(f"    [LLM] Groq Vision falhou: {e}")
        return None


def _chamar_gemini_visao(prompt: str, imagem_bytes: bytes, api_key: str) -> dict | None:
    """Chama Gemini (gemini-3.5-flash-lite) com imagem e response_mime_type JSON. Retorna dict ou None."""
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)

        # Envia imagem como bytes inline
        parts = [
            types.Part.from_text(text=prompt),
            types.Part.from_bytes(data=imagem_bytes, mime_type="image/png"),
        ]

        response = ia.com_regra_429(lambda: client.models.generate_content(
            model=ia.modelo("GEMINI_MODELO"),
            contents=[types.Content(role="user", parts=parts)],
            config=types.GenerateContentConfig(
                temperature=0,
                response_mime_type="application/json",
            ),
        ), "Ag2 zona gemini")
        texto = response.text or ""
        logger.info(f"Gemini visao respondeu ({len(texto)} chars)")

        return _validar_zona_llm(texto)

    except Exception as e:
        logger.warning(f"    [LLM] Gemini visao falhou: {e}")
        return None


def _parsear_json_zona(texto: str) -> dict | None:
    """Parseia zona e converte raio numerico/string para inteiro sem lista fixa."""
    if not texto:
        return None
    if "</think>" in texto:
        texto = texto.split("</think>", 1)[1].strip()
    texto = re.sub(r"```json\s*", "", texto, flags=re.I)
    texto = re.sub(r"```\s*", "", texto).strip()

    inicio = texto.find("{")
    if inicio < 0:
        return None
    # Balanceamento que IGNORA chaves dentro de strings JSON. Sem isso, um valor
    # como "confianca": "}" (lixo gerado por alguns modelos) fecharia o objeto no
    # lugar errado e produziria JSON invalido.
    nivel = 0
    fim = -1
    em_string = False
    escape = False
    for i in range(inicio, len(texto)):
        ch = texto[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            em_string = not em_string
            continue
        if em_string:
            continue
        if ch == "{":
            nivel += 1
        elif ch == "}":
            nivel -= 1
            if nivel == 0:
                fim = i
                break
    if fim <= inicio:
        return None

    try:
        resultado = json.loads(texto[inicio:fim + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(resultado, dict):
        return None
    if not any(k in resultado for k in ("raio_sugerido_metros", "raio_metros", "padrao_construtivo")):
        return None

    raio_raw = resultado.get("raio_sugerido_metros", resultado.get("raio_metros"))
    if raio_raw is None:
        raio = RAIO_FALLBACK_METROS
    else:
        try:
            if isinstance(raio_raw, str):
                m = re.search(r"-?\d+(?:[.,]\d+)?", raio_raw)
                if not m:
                    raise ValueError("raio sem numero")
                raio_raw = m.group(0).replace(",", ".")
            raio = int(round(float(raio_raw)))
        except (TypeError, ValueError):
            raio = RAIO_FALLBACK_METROS

    # A LLM escolhe livremente o raio; aplicamos apenas uma barreira de sanidade
    # para evitar valores absurdos por erro de geracao (ex.: 50000m).
    if raio <= 0:
        raio = RAIO_FALLBACK_METROS
    elif raio < RAIO_MINIMO_SEGURANCA:
        logger.info(f"[Ag2][Zona] raio {raio}m abaixo do minimo; ajustado para {RAIO_MINIMO_SEGURANCA}m")
        raio = RAIO_MINIMO_SEGURANCA
    elif raio > RAIO_MAXIMO_SEGURANCA:
        logger.info(f"[Ag2][Zona] raio {raio}m acima do maximo; ajustado para {RAIO_MAXIMO_SEGURANCA}m")
        raio = RAIO_MAXIMO_SEGURANCA
    resultado["raio_metros"] = raio
    resultado["raio_sugerido_metros"] = raio
    return resultado


# Campos obrigatorios da resposta de visao da zona homogenea.
CAMPOS_OBRIGATORIOS_ZONA = (
    "padrao_construtivo",
    "homogeneidade_visual",
    "densidade_urbana",
    "transicao_visual",
    "raio_sugerido_metros",
    "justificativa_raio",
    "descricao_zona_homogenea",
    "confianca",
)


def _validar_zona_llm(texto: str) -> dict | None:
    """
    Validacao rigorosa da resposta de visao (mesmo rigor do clustering).

    So aceita quando a resposta traz TODOS os campos obrigatorios preenchidos.
    Se qualquer campo faltar/vier vazio, retorna None para o roteador tentar o
    proximo provider, em vez de aceitar uma resposta incompleta e completar com
    defaults (que mascarava falhas do provider).
    """
    dados = _parsear_json_zona(texto)
    if not dados:
        return None
    for campo in CAMPOS_OBRIGATORIOS_ZONA:
        valor = dados.get(campo)
        if valor is None:
            logger.info(f"[Ag2][Zona] resposta incompleta: campo '{campo}' ausente — proximo provider")
            return None
        # Campos textuais nao podem vir vazios; raio ja foi normalizado para int > 0.
        if isinstance(valor, str) and not valor.strip():
            logger.info(f"[Ag2][Zona] resposta incompleta: campo '{campo}' vazio — proximo provider")
            return None
    return dados

# Resultados com precisao de cidade/municipio (ou maior) nao localizam um imovel:
# o Nominatim e o Google devolvem o centro da cidade quando nao acham a rua, e esse
# ponto era aceito como "endereco completo" (Itaborai, out/2026).
TIPOS_IMPRECISOS_NOMINATIM = {
    "city", "town", "village", "municipality", "county", "state", "administrative", "country",
}
# Anuncio com coordenada a menos disto do centro da cidade: provavel coordenada
# generica do portal (o centro da cidade), nao a posicao do imovel.
RAIO_CENTRO_CIDADE_SUSPEITO_M = 300
# Mesma coordenada (4 casas decimais) em pelo menos esta quantidade de anuncios, de
# bairros diferentes: coordenada generica, nao a posicao de cada imovel.
MIN_ANUNCIOS_COORDENADA_REPETIDA = 3


def _motivo_impreciso_nominatim(item: dict) -> str | None:
    for campo in ("addresstype", "type"):
        valor = str(item.get(campo) or "").lower()
        if valor in TIPOS_IMPRECISOS_NOMINATIM:
            return f"{campo}={valor}"
    return None


def _bairro_google(item: dict) -> str | None:
    """Bairro devolvido pelo Google (sublocality / sublocality_level_1 / neighborhood)."""
    for componente in item.get("address_components") or []:
        tipos = set(componente.get("types") or [])
        if tipos & {"sublocality", "sublocality_level_1", "neighborhood"}:
            return componente.get("long_name") or componente.get("short_name")
    return None


def _motivo_parcial_outro_bairro(item: dict, bairro_esperado: str | None) -> str | None:
    """
    Google com partial_match cujo bairro difere do informado (ou sem bairro): costuma
    ser uma rua com o mesmo nome em outro bairro (Itaborai, 19/10/2026: 17 km do lugar
    certo). Sem partial_match, ou sem bairro informado para comparar, nao recusa.
    """
    if not item.get("partial_match") or not _normalizar_texto(bairro_esperado or ""):
        return None
    devolvido = _bairro_google(item)
    # O Google as vezes completa o nome entre parenteses: "Praia do Sonho (Ens Brito)"
    # para "Praia do Sonho" (Palhoca, 29/10/2026). O nome sem o parentese conta, dos
    # dois lados: a CAIXA escreve "VILA IMPERIAL (BARRO VERMELHO)" e o Google devolve
    # "Vila Imperial" (Gravatai, 03/11/2026: o alvo caiu no centro do bairro, a 3,9 km).
    def _nomes(texto):
        return {_normalizar_texto(texto), _normalizar_texto(re.sub(r"\s*\(.*?\)\s*", " ", texto))}
    if devolvido and _nomes(bairro_esperado) & _nomes(devolvido):
        return None
    return f"partial_match com bairro diferente (informado={bairro_esperado!r}, devolvido={devolvido!r})"


def _motivo_impreciso_google(item: dict) -> str | None:
    tipos = [str(t) for t in (item.get("types") or [])]
    imprecisos = [t for t in tipos if t in ("locality", "country") or t.startswith("administrative_area_level_")]
    if imprecisos:
        return f"types={','.join(imprecisos)}"
    tipo_local = (item.get("geometry") or {}).get("location_type")
    if tipo_local == "APPROXIMATE" and item.get("partial_match"):
        return "location_type=APPROXIMATE com partial_match"
    return None


# Nivel real do resultado (o que o servico achou, nao o que foi pesquisado).
NIVEL_NOMINATIM = {
    "house": "rua_numero", "building": "rua_numero",
    "road": "rua",
    "suburb": "bairro", "neighbourhood": "bairro", "quarter": "bairro", "city_district": "bairro",
    "district": "bairro", "borough": "bairro", "hamlet": "bairro", "residential": "bairro",
}


def _nivel_nominatim(item: dict) -> str | None:
    # class=highway e uma via, mesmo com addresstype=residential (rua residencial no
    # OSM). Palhoca, out/2026: a Avenida Caravelas saia como "bairro".
    if str(item.get("class") or "").lower() == "highway":
        return "rua"
    return NIVEL_NOMINATIM.get(str(item.get("addresstype") or "").lower())


def _nivel_google(item: dict) -> str | None:
    tipos = set(item.get("types") or [])
    if tipos & {"street_address", "premise", "subpremise"}:
        return "rua_numero"
    if tipos & {"route", "intersection"}:
        return "rua"
    if any(t.startswith("sublocality") for t in tipos) or tipos & {"neighborhood", "postal_code"}:
        return "bairro"
    return None


# ---------------------------------------------------------------- TomTom
# Ultima tentativa de cada geocodificacao (Nominatim -> Google -> TomTom), so quando os
# dois primeiros falham ou sao recusados por imprecisao. Decisao da usuaria, 17/10/2026.
# Aceita nivel rua (Point Address, Address Range, Street) e bairro (Geography de
# subdivisao do municipio); recusa cidade/estado e resultado de outra cidade.
LIMITE_TOMTOM_POR_AVALIACAO = 200
TIPOS_TOMTOM_RUA = {"Point Address": "rua_numero", "Address Range": "rua", "Street": "rua", "Cross Street": "rua"}
ENTIDADES_TOMTOM_BAIRRO = {"MunicipalitySubdivision", "Neighbourhood"}
_TOMTOM = {"chamadas": 0, "localizados": 0, "limite_avisado": False}
_TOMTOM_LOCK = threading.Lock()


def reiniciar_contagem_tomtom() -> None:
    """Zera a contagem de chamadas da TomTom (uma vez por avaliacao, na tela)."""
    with _TOMTOM_LOCK:
        _TOMTOM.update(chamadas=0, localizados=0, limite_avisado=False)


def contagem_tomtom() -> dict:
    """Chamadas feitas e localizacoes aceitas da TomTom nesta avaliacao."""
    with _TOMTOM_LOCK:
        return {"chamadas": _TOMTOM["chamadas"], "localizados": _TOMTOM["localizados"]}


def _mesma_cidade_tomtom(endereco: dict, cidade_esperada: str | None) -> bool:
    """O resultado e da cidade pesquisada? Sem cidade esperada ou sem municipio, nao veta."""
    alvo = _normalizar_texto(cidade_esperada or "")
    if not alvo:
        return True
    municipios = [m for m in (endereco.get("municipality"), endereco.get("localName")) if m]
    if not municipios:
        return True
    for m in municipios:
        for parte in str(m).split(","):
            parte = _normalizar_texto(parte)
            if parte and (parte == alvo or parte in alvo or alvo in parte):
                return True
    return False


def _outra_rua_tomtom(item: dict, rua_esperada: str | None) -> str | None:
    """
    Nome da rua devolvida quando NAO e a pesquisada (resultado de nivel rua). Palhoca,
    29/10/2026: pesquisada a Avenida Caravelas, a TomTom devolveu a "Estrada Geral Praia
    do Sonho" (type=Street, confianca 0,52), a 2,1 km. Sem rua esperada ou sem nome
    devolvido, nao veta. Cross Street traz as duas ruas ("A & B"): basta uma bater.
    """
    from agents.collector import _mesma_rua
    nome = (item.get("address") or {}).get("streetName")
    if not rua_esperada or not nome:
        return None
    if any(_mesma_rua(parte, rua_esperada) for parte in re.split(r"\s*[&/]\s*", str(nome))):
        return None
    return str(nome)


def _geocodificar_tomtom(endereco: str, cidade_esperada: str | None = None, rua_esperada: str | None = None) -> tuple:
    """
    (lat, lon, nivel) pela TomTom ou (None, None, None). Sem chave, pula sem erro;
    erro, limite (429) ou tempo esgotado: registra no log e devolve "nao achou".
    Resultado de nivel rua com outra rua que nao a pesquisada e recusado.
    """
    import requests
    from urllib.parse import quote

    chave = os.getenv("TOMTOM_API_KEY", "")
    if not chave:
        return None, None, None
    with _TOMTOM_LOCK:
        if _TOMTOM["chamadas"] >= LIMITE_TOMTOM_POR_AVALIACAO:
            if not _TOMTOM["limite_avisado"]:
                _TOMTOM["limite_avisado"] = True
                logger.warning(
                    f"[Geo] TomTom: limite de {LIMITE_TOMTOM_POR_AVALIACAO} chamadas nesta avaliacao "
                    f"atingido; os demais enderecos ficam sem a TomTom"
                )
            return None, None, None
        _TOMTOM["chamadas"] += 1
    try:
        r = requests.get(
            f"https://api.tomtom.com/search/2/geocode/{quote(str(endereco))}.json",
            params={"key": chave, "countrySet": "BR", "limit": 1, "language": "pt-BR"},
            timeout=10,
        )
    except Exception as e:
        logger.warning(f"[Geo] TomTom: falha na chamada ({type(e).__name__}) para {endereco!r}")
        return None, None, None
    if r.status_code == 429:
        logger.warning(f"[Geo] TomTom: limite de uso estourado (HTTP 429) para {endereco!r}")
        return None, None, None
    if r.status_code != 200:
        logger.warning(f"[Geo] TomTom: HTTP {r.status_code} para {endereco!r}")
        return None, None, None
    try:
        resultados = r.json().get("results") or []
    except Exception:
        logger.warning(f"[Geo] TomTom: resposta invalida para {endereco!r}")
        return None, None, None
    if not resultados:
        logger.info(f"[Geo] TomTom: nada encontrado para {endereco!r}")
        return None, None, None

    item = resultados[0]
    tipo = item.get("type")
    entidade = item.get("entityType")
    if tipo in TIPOS_TOMTOM_RUA:
        nivel = TIPOS_TOMTOM_RUA[tipo]
    elif tipo == "Geography" and entidade in ENTIDADES_TOMTOM_BAIRRO:
        nivel = "bairro"
    else:
        logger.info(f"[Geo] TomTom: type={tipo} entityType={entidade} | nivel=cidade ou maior | recusado | {endereco!r}")
        return None, None, None
    if not _mesma_cidade_tomtom(item.get("address") or {}, cidade_esperada):
        logger.info(
            f"[Geo] TomTom: type={tipo} | nivel={nivel} | recusado (outra cidade: "
            f"{(item.get('address') or {}).get('municipality')!r}) | {endereco!r}"
        )
        return None, None, None
    outra_rua = _outra_rua_tomtom(item, rua_esperada) if tipo in TIPOS_TOMTOM_RUA else None
    if outra_rua:
        logger.info(
            f"[Geo] TomTom: type={tipo} | nivel={nivel} | recusado (outra rua: {outra_rua!r}, "
            f"pesquisada {rua_esperada!r}) | {endereco!r}"
        )
        return None, None, None
    pos = item.get("position") or {}
    try:
        lat, lon = float(pos["lat"]), float(pos["lon"])
    except (KeyError, TypeError, ValueError):
        return None, None, None
    with _TOMTOM_LOCK:
        _TOMTOM["localizados"] += 1
    logger.info(f"[Geo] TomTom: type={tipo} | nivel={nivel} | aceito | {endereco!r}")
    return lat, lon, nivel


def _geocodificar(endereco: str, aceitar_cidade: bool = False) -> tuple:
    """(lat, lon) de _geocodificar_detalhado, para quem nao precisa do nivel."""
    lat, lon, _ = _geocodificar_detalhado(endereco, aceitar_cidade=aceitar_cidade)
    return lat, lon


def _geocodificar_detalhado(
    endereco: str,
    aceitar_cidade: bool = False,
    cidade_esperada: str | None = None,
    bairro_esperado: str | None = None,
    rua_esperada: str | None = None,
) -> tuple:
    """
    Geocodifica uma tentativa: Nominatim, Google e, por ultimo, TomTom. Retorna
    (lat, lon, nivel_real), onde nivel_real e rua_numero / rua / bairro conforme o
    que o servico achou (None quando o servico nao informa).

    Recusa resultados com precisao de cidade/municipio (o centro da cidade nao e a
    posicao do imovel) e devolve (None, None, None), para _geocodificar_com_fallback
    seguir para a proxima tentativa. aceitar_cidade=True so para o centro da cidade.
    """
    import requests
    if not endereco or not str(endereco).strip():
        return None, None, None

    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": endereco, "format": "json", "limit": 1, "countrycodes": "br"},
            headers={"User-Agent": "ProjetoImoveisIA/1.0"},
            timeout=10,
        )
        if r.status_code == 200 and r.json():
            data = r.json()[0]
            motivo = None if aceitar_cidade else _motivo_impreciso_nominatim(data)
            if motivo:
                logger.info(f"[Geo] Nominatim recusado ({motivo}, precisao de cidade) para {endereco!r}")
            else:
                return float(data["lat"]), float(data["lon"]), _nivel_nominatim(data)
        elif r.status_code != 200:
            # Antes so ia para o debug: em Palhoca (29/10/2026) o Nominatim nao respondeu
            # e o alvo foi para a TomTom sem nenhum registro do porque.
            logger.info(f"[Geo] Nominatim indisponivel (HTTP {r.status_code}) para {endereco!r}")
    except Exception as e:
        logger.info(f"[Geo] Nominatim falhou ({type(e).__name__}) para {endereco!r}")

    maps_key = os.getenv("GOOGLE_MAPS_KEY", "")
    if maps_key:
        try:
            r = requests.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": endereco, "key": maps_key, "region": "br"},
                timeout=10,
            )
            if r.status_code == 200:
                results = r.json().get("results", [])
                if results:
                    motivo = None if aceitar_cidade else (
                        _motivo_impreciso_google(results[0])
                        or _motivo_parcial_outro_bairro(results[0], bairro_esperado)
                    )
                    if motivo and motivo.startswith("partial_match com bairro"):
                        logger.info(f"[Geo] Google recusado: {motivo} | {endereco!r}")
                    elif motivo:
                        logger.info(f"[Geo] Google recusado ({motivo}) para {endereco!r}")
                    else:
                        loc = results[0]["geometry"]["location"]
                        return float(loc["lat"]), float(loc["lng"]), _nivel_google(results[0])
        except Exception as e:
            logger.debug(f"Google Geocoding falhou para {endereco!r}: {e}")

    # Ultima tentativa: TomTom (nunca para o centro da cidade).
    if not aceitar_cidade:
        return _geocodificar_tomtom(endereco, cidade_esperada, rua_esperada)
    return None, None, None


def _centros_da_cidade(cidade: str, estado: str) -> list[tuple]:
    """
    Centro da cidade segundo o Nominatim E segundo o Google (podem ficar a km um do
    outro; em Itaborai, 2,7 km). Os portais gravam um ou outro como coordenada
    generica, entao os dois servem de referencia.
    """
    import requests
    if not cidade:
        return []
    endereco = ", ".join(p for p in (cidade, estado, "Brasil") if p)
    centros = []
    try:
        r = requests.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": endereco, "format": "json", "limit": 1, "countrycodes": "br"},
            headers={"User-Agent": "ProjetoImoveisIA/1.0"},
            timeout=10,
        )
        if r.status_code == 200 and r.json():
            centros.append((float(r.json()[0]["lat"]), float(r.json()[0]["lon"])))
    except Exception as e:
        logger.debug(f"Nominatim (centro da cidade) falhou: {e}")
    maps_key = os.getenv("GOOGLE_MAPS_KEY", "")
    if maps_key:
        try:
            r = requests.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": endereco, "key": maps_key, "region": "br"},
                timeout=10,
            )
            resultados = r.json().get("results", []) if r.status_code == 200 else []
            if resultados:
                loc = resultados[0]["geometry"]["location"]
                centros.append((float(loc["lat"]), float(loc["lng"])))
        except Exception as e:
            logger.debug(f"Google (centro da cidade) falhou: {e}")
    return centros


def _coordenadas_repetidas(imoveis: list[dict]) -> set:
    """
    Coordenadas (4 casas decimais) que vem prontas do portal e se repetem em
    MIN_ANUNCIOS_COORDENADA_REPETIDA ou mais anuncios, de bairros diferentes.
    """
    grupos: dict[tuple, list[str]] = {}
    for im in imoveis:
        lat = im.get("lat") if im.get("lat") is not None else im.get("latitude")
        lon = im.get("lon") if im.get("lon") is not None else im.get("longitude")
        try:
            chave = (round(float(lat), 4), round(float(lon), 4))
        except (TypeError, ValueError):
            continue
        grupos.setdefault(chave, []).append(_normalizar_texto(im.get("neighborhood") or im.get("bairro") or ""))
    return {
        chave for chave, bairros in grupos.items()
        if len(bairros) >= MIN_ANUNCIOS_COORDENADA_REPETIDA and len(set(bairros)) >= 2
    }


def _inferir_componentes_endereco(endereco: str, cidade: str = "", estado: str = "") -> dict:
    """Tenta aproveitar componentes do endereco textual apenas para fallbacks, sem exigir formato fixo."""
    partes = [p.strip() for p in str(endereco or "").split(",") if p.strip()]
    numero = next((p for p in partes if re.fullmatch(r"\d+[A-Za-z]?", p)), "")
    rua = partes[0] if partes else ""
    bairro = ""
    cidade_norm = _normalizar_texto(cidade)
    for i, p in enumerate(partes):
        if cidade_norm and _normalizar_texto(p) == cidade_norm and i > 0:
            anterior = partes[i - 1]
            if anterior != numero and _normalizar_texto(anterior) != _normalizar_texto(rua):
                bairro = anterior
            break
    return {"rua": rua, "numero": numero, "bairro": bairro}


def _geocodificar_com_fallback(
    *,
    endereco_principal: str = "",
    rua: str = "",
    numero: str = "",
    bairro: str = "",
    cidade: str = "",
    estado: str = "",
    permitir_cidade: bool = False,
) -> tuple[float | None, float | None, str | None, str | None]:
    """
    Tenta do mais preciso ao menos preciso.
    Retorna (lat, lon, nivel, endereco_usado).
    niveis: endereco_completo, rua_numero, rua, bairro, cidade.
    """
    import time
    tentativas = []

    def add(nivel: str, partes: list[str]):
        endereco = ", ".join(str(p).strip() for p in partes if p not in (None, "") and str(p).strip())
        if endereco and endereco not in [x[1] for x in tentativas]:
            tentativas.append((nivel, endereco))

    add("endereco_completo", [endereco_principal])
    if rua and numero:
        add("rua_numero", [rua, numero, bairro, cidade, estado, "Brasil"])
    if rua:
        add("rua", [rua, bairro, cidade, estado, "Brasil"])
    if bairro:
        add("bairro", [bairro, cidade, estado, "Brasil"])
    if permitir_cidade and cidade:
        add("cidade", [cidade, estado, "Brasil"])

    for idx, (nivel, endereco) in enumerate(tentativas):
        # A rua so e conferida nas tentativas que a pesquisam (nao na do bairro).
        lat, lon, nivel_real = _geocodificar_detalhado(
            endereco, cidade_esperada=cidade, bairro_esperado=bairro,
            rua_esperada=rua if nivel in ("endereco_completo", "rua_numero", "rua") else None,
        )
        if lat is not None and lon is not None:
            # Grava o nivel do que foi ACHADO (ex.: endereco completo pesquisado mas
            # so o bairro encontrado -> "bairro"); sem essa informacao, o pesquisado.
            if nivel_real and nivel_real != nivel:
                logger.info(f"[Geo] pesquisado como {nivel}, achado no nivel {nivel_real}: {endereco!r}")
            return lat, lon, nivel_real or nivel, endereco
        if idx < len(tentativas) - 1:
            time.sleep(1.05)
    return None, None, None, None

def _distancia_haversine(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """
    Calcula distancia em metros entre 2 coordenadas usando formula de Haversine.
    Precisao: ~0.5% pra distancias curtas (< 10km).
    """
    import math
    R = 6371000  # raio da Terra em metros
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi/2)**2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda/2)**2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _classificar_por_distancia(distancia_metros: float, raio_zona: int | float = RAIO_FALLBACK_METROS) -> str:
    """Classifica usando exatamente o raio escolhido/normalizado, sem minimo artificial de 400m."""
    try:
        raio = float(raio_zona)
    except (TypeError, ValueError):
        raio = float(RAIO_FALLBACK_METROS)
    if raio <= 0:
        raio = float(RAIO_FALLBACK_METROS)
    return "na_zona" if distancia_metros <= raio else "fora_zona"

# Anuncios trazidos de fora da rua/bairro pelo Agente 1 (busca por proximidade):
# so entram no calculo se o circulo da zona confirmar a distancia. Sem posicao
# confirmada contam como fora_zona, para nunca entrarem pelo fallback de
# "zona nao verificada" (nem pelo socorro do Agente 5, que tambem os ignora).
# "web" (26/12/2026): anuncios de imobiliarias achados na internet (services/busca_web.py)
# quase nunca trazem rua; so o bairro. Entram como os de fora do bairro, exceto os do
# bairro do alvo sem posicao real (_web_no_bairro_do_alvo).
ORIGENS_SO_COM_CIRCULO = {"proximidade", "cidade", "web"}


def _so_entra_com_circulo(im: dict) -> bool:
    return im.get("origem_busca") in ORIGENS_SO_COM_CIRCULO


# Ampliacao do raio (decisao da usuaria, 17/10/2026): com menos de
# MIN_CONFIRMADOS_ZONA confirmados no raio da IA de visao, o raio cresce x1,5 por
# passo ate ter o minimo ou chegar a RAIO_PROXIMIDADE_M (o mesmo raio da busca por
# proximidade do Agente 1, que traz os anuncios ate essa distancia). Sem chamar a IA
# nem geocodificar de novo: usa a distancia ja calculada. Casas/aptos e terrenos
# sao ampliados separadamente (cada grupo precisa de 5).
from agents.collector import RAIO_PROXIMIDADE_M, _mesmo_bairro  # noqa: E402
FATOR_AMPLIACAO_RAIO = 1.5

# Zona estendida no mesmo bairro (decisao da usuaria, 29/10/2026): se mesmo depois
# da ampliacao faltarem confirmados, entram os do MESMO BAIRRO do alvo ate este
# raio, com a mesma ampliacao x1,5 por passo. Ficam marcados (incluido_por_mesmo_bairro)
# e contam como fora da zona confirmada (completaram a amostra). Maceio, out/2026: o
# alvo na borda do bairro, 48 casas parecidas no proprio bairro a 1-3 km, 4 na zona.
RAIO_MESMO_BAIRRO_M = 2500

# Coordenada do portal a mais disto do alvo nao e da mesma cidade: erro do portal.
DISTANCIA_COORDENADA_IMPOSSIVEL_M = 50_000


def _distancia_exata(im: dict) -> float | None:
    """
    Distancia que pode ser usada para ampliar o raio: medida da posicao do proprio
    anuncio. Nunca a do centro do bairro (geocodificacao so por bairro) nem a de uma
    coordenada generica (centro da cidade ou repetida em varios bairros).
    """
    dist = im.get("distancia_metros")
    if dist is None or im.get("geocodificacao_nivel") == "bairro" or im.get("motivo_zona_nao_verificada"):
        return None
    try:
        return float(dist)
    except (TypeError, ValueError):
        return None


def _conta_para_o_minimo(lista: list[dict]) -> int:
    """
    Quantos contam para o minimo de MIN_CONFIRMADOS_ZONA: o anuncio do proprio imovel
    (confirmado ou suspeito) nao conta, nem o anuncio sem preco ou area (_usavel_no_calculo). O confirmado sai sempre no Agente 5, e o
    suspeito sai se a pessoa responder na tela que e o dela. Palhoca, 29/10/2026: com o
    suspeito, a zona de 450 m tinha 5 e nao ampliou; sem ele, sobravam 4 e o resultado
    ficava sem estimativa, com casas parecidas a 600 m.
    """
    return sum(1 for im in lista if not (im.get("eh_anuncio_do_alvo") or im.get("possivel_anuncio_do_alvo"))
               and _usavel_no_calculo(im))


def _usavel_no_calculo(im: dict) -> bool:
    """
    Tem preco e area, que o Agente 5 precisa para o R$/m2. Arapiraca, 31/10/2026: um
    anuncio sem area completou os 5 da zona de 900 m, o raio parou de crescer e o
    calculo ficou com 4, com 3 casas de rua a 966-1.336 m.
    """
    preco = _para_float(im.get("price") or im.get("preco"))
    area = _obter_area_construida(im) if not _eh_terreno(im) else (_obter_area_terreno(im) or _obter_area_construida(im))
    return bool(preco and preco > 0 and area and area > 0)


def _ampliar_raio(
    confirmados: list[dict],
    fora: list[dict],
    raio_ia: float,
    limite: float = RAIO_PROXIMIDADE_M,
    minimo: int = MIN_CONFIRMADOS_ZONA,
) -> tuple[list[dict], list[dict], float]:
    """
    Amplia o raio em passos de FATOR_AMPLIACAO_RAIO ate `minimo` confirmados ou `limite`.
    Retorna (confirmados, fora, raio_final). Os promovidos saem de `fora`, viram
    na_zona e ficam marcados com incluido_por_ampliacao_raio=True.
    Raio da IA ja igual ou maior que o limite: nao amplia. O anuncio do proprio imovel
    nao conta para o minimo (_conta_para_o_minimo).
    """
    raio = float(raio_ia)
    if _conta_para_o_minimo(confirmados) >= minimo or raio >= limite:
        return confirmados, fora, raio_ia
    confirmados, fora = list(confirmados), list(fora)
    while _conta_para_o_minimo(confirmados) < minimo and raio < limite:
        raio = min(raio * FATOR_AMPLIACAO_RAIO, float(limite))
        entram = [im for im in fora if (_distancia_exata(im) or float("inf")) <= raio]
        for im in entram:
            im["classificacao_zona"] = "na_zona"
            im["incluido_por_ampliacao_raio"] = True
        confirmados += entram
        ids_entram = {id(im) for im in entram}
        fora = [im for im in fora if id(im) not in ids_entram]
    return confirmados, fora, int(round(raio))


def _completar_mesmo_bairro(
    confirmados: list[dict],
    fora: list[dict],
    raio_atual: float,
    bairro_alvo: str,
    limite: float = RAIO_MESMO_BAIRRO_M,
    minimo: int = MIN_CONFIRMADOS_ZONA,
) -> tuple[list[dict], list[dict], float]:
    """
    Com menos de `minimo` confirmados, pega de `fora` os anuncios do mesmo bairro do
    alvo com distancia medida da propria posicao (_distancia_exata), crescendo o raio
    x FATOR_AMPLIACAO_RAIO ate o minimo ou `limite`. Retorna (entram, fora, raio).
    Os que entram ficam com incluido_por_mesmo_bairro e incluido_por_fallback_zona
    (nao contam como confirmados na zona) e confianca baixa.
    """
    raio = float(raio_atual)
    if _conta_para_o_minimo(confirmados) >= minimo or not bairro_alvo or raio >= limite:
        return [], fora, raio_atual
    candidatos = [
        im for im in fora
        if _distancia_exata(im) is not None
        and _mesmo_bairro(im.get("neighborhood") or im.get("bairro"), bairro_alvo)
    ]
    entram: list[dict] = []
    while candidatos and _conta_para_o_minimo(confirmados + entram) < minimo and raio < limite:
        raio = min(raio * FATOR_AMPLIACAO_RAIO, float(limite))
        entram = [im for im in candidatos if _distancia_exata(im) <= raio]
    if not entram:
        return [], fora, raio_atual
    for im in entram:
        im["incluido_por_mesmo_bairro"] = True
        im["incluido_por_fallback_zona"] = True
        im["confianca_zona"] = "baixa"
    ids = {id(im) for im in entram}
    return entram, [im for im in fora if id(im) not in ids], int(round(raio))


# Anuncio da internet no bairro do alvo (decisao da usuaria, 26/12/2026): imobiliaria
# local quase nunca escreve a rua (Santa Maria, 26/12/2026: das paginas da Canciani so
# aparece o endereco do escritorio; dos 61 anuncios da web, so 1 tinha rua e era o
# proprio imovel da CAIXA). Sem rua, o anuncio fica no centro do bairro, que pode cair
# fora do raio (437 m contra 400 m) e nenhum entrava. Quando a posicao real e
# desconhecida e o bairro e o mesmo do alvo, conta como na_zona. Com rua localizada
# de verdade, vale a distancia medida.
NIVEIS_SEM_POSICAO_REAL = {None, "bairro"}


def _web_no_bairro_do_alvo(im: dict, classificacao: str, bairro_alvo: str) -> str:
    if (im.get("origem_busca") != "web" or classificacao == "na_zona" or not bairro_alvo
            or not (im.get("geocodificacao_nivel") in NIVEIS_SEM_POSICAO_REAL
                    or im.get("motivo_zona_nao_verificada"))
            or not _mesmo_bairro(im.get("neighborhood") or im.get("bairro"), bairro_alvo)):
        return classificacao
    im["classificacao_zona"] = "na_zona"
    im["incluido_por_bairro_web"] = True
    im["confianca_zona"] = "baixa"
    return "na_zona"


def _classificar_imovel_na_zona(
    im: dict,
    lat_alvo: float,
    lon_alvo: float,
    raio: float,
    cidade: str,
    estado: str,
    centros_cidade: list | None = None,
    coords_repetidas: set | None = None,
) -> str:
    """
    Geocodifica um imovel (reusa lat/lon do Athena quando existem) e classifica
    em na_zona / fora_zona / zona_nao_verificada, gravando os campos no proprio dict.
    Retorna a classificacao. Usada tanto para comparaveis quanto para terrenos.
    """
    rua = im.get("street") or im.get("rua") or ""
    bairro = im.get("neighborhood") or im.get("bairro") or ""
    numero = _obter_numero_endereco(im)
    lat_existente = im.get("lat") if im.get("lat") is not None else im.get("latitude")
    lon_existente = im.get("lon") if im.get("lon") is not None else im.get("longitude")

    lat = lon = None
    nivel = None
    endereco_usado = None
    if lat_existente is not None and lon_existente is not None:
        try:
            lat, lon = float(lat_existente), float(lon_existente)
            nivel = "coordenadas_athena"
            endereco_usado = "lat/lon existentes"
        except (TypeError, ValueError):
            lat = lon = None
        # Coordenada do portal longe demais para ser da mesma cidade (Maceio, out/2026:
        # dois anuncios a 3.945 km, em outro estado): e erro do portal. Descarta e
        # localiza pelo endereco, como um anuncio sem coordenada.
        if lat is not None and _distancia_haversine(lat_alvo, lon_alvo, lat, lon) > DISTANCIA_COORDENADA_IMPOSSIVEL_M:
            logger.info(
                f"[Ag2][Zona] coordenada do portal a {_distancia_haversine(lat_alvo, lon_alvo, lat, lon) / 1000:.0f} km "
                f"do alvo descartada: {str(im.get('url') or '')[:60]}"
            )
            im["coordenada_portal_descartada"] = {"lat": lat, "lon": lon}
            lat = lon = None

    if lat is None or lon is None:
        lat, lon, nivel, endereco_usado = _geocodificar_com_fallback(
            rua=rua,
            numero=numero,
            bairro=bairro,
            cidade=cidade or im.get("city") or im.get("cidade") or "",
            estado=estado or im.get("state") or im.get("estado") or "",
            permitir_cidade=False,
        )

    if lat is None or lon is None:
        im["distancia_metros"] = None
        im["coordenadas"] = None
        im["geocodificacao_nivel"] = None
        im["endereco_geocodificado"] = None
        classificacao = "fora_zona" if _so_entra_com_circulo(im) else "zona_nao_verificada"
        im["classificacao_zona"] = classificacao
        return classificacao

    dist = _distancia_haversine(lat_alvo, lon_alvo, lat, lon)
    im["distancia_metros"] = round(dist)
    im["coordenadas"] = {"lat": lat, "lon": lon}
    im["geocodificacao_nivel"] = nivel
    im["endereco_geocodificado"] = endereco_usado
    im["confianca_geocodificacao"] = "baixa" if nivel == "bairro" else "alta"

    # Coordenada generica (centro da cidade ou repetida em varios bairros): a
    # posicao real e desconhecida, entao nunca confirma na_zona. So vale para a
    # coordenada que veio pronta do portal: a da nossa geocodificacao ja passou pela
    # checagem de precisao e nao e rebaixada (ex.: imovel de verdade no Centro).
    motivo_generica = None
    for centro in (centros_cidade or []) if nivel == "coordenadas_athena" else []:
        dist_centro = _distancia_haversine(centro[0], centro[1], lat, lon)
        if dist_centro < RAIO_CENTRO_CIDADE_SUSPEITO_M:
            motivo_generica = f"a {dist_centro:.0f} m do centro da cidade"
            break
    if (not motivo_generica and nivel == "coordenadas_athena" and coords_repetidas
            and (round(lat, 4), round(lon, 4)) in coords_repetidas):
        motivo_generica = "mesma coordenada em varios anuncios de bairros diferentes"
    if motivo_generica:
        classificacao = "fora_zona" if _so_entra_com_circulo(im) else "zona_nao_verificada"
        im["classificacao_zona"] = classificacao
        im["confianca_geocodificacao"] = "baixa"
        im["motivo_zona_nao_verificada"] = f"coordenada generica ({motivo_generica})"
        logger.info(
            f"[Ag2][Zona] coordenada generica ({motivo_generica}): "
            f"{im.get('neighborhood') or im.get('bairro') or '?'} | {str(im.get('url') or '')[:60]} "
            f"-> {classificacao}"
        )
        return classificacao

    # A geocodificacao no nivel bairro usa o centroide do bairro como aproximacao
    # da posicao do imovel (nao ha rua/coordenada propria). A regra:
    #   - se o centroide do bairro cai DENTRO do raio da zona, aceitamos como
    #     na_zona (o bairro em si pertence a zona homogenea do alvo);
    #   - se cai FORA do raio, nao afirmamos que o imovel esta fora (a posicao
    #     real e desconhecida): marcamos zona_nao_verificada, categoria que nao
    #     descarta o imovel e permite recupera-lo depois via fallback (Opcao B).
    classificacao = _classificar_por_distancia(dist, raio)
    if nivel == "bairro" and classificacao == "fora_zona" and not _so_entra_com_circulo(im):
        classificacao = "zona_nao_verificada"
    im["classificacao_zona"] = classificacao
    return classificacao


def analisar_zona_homogenea(
    endereco_alvo: str,
    imoveis: list[dict],
    cidade: str = "",
    estado: str = "",
    lat_alvo_precomp: float = None,
    lon_alvo_precomp: float = None,
    bairro_alvo: str = "",
    rua_alvo: str = "",
    numero_alvo: str = "",
    terrenos: Optional[list[dict]] = None,
    run_id: str | None = None,
    id_execucao: str | None = None,
    zona_anterior: dict | None = None,
) -> dict:
    """
    Valida geograficamente os comparaveis.

    zona_anterior: resultado desta funcao na primeira rodada da MESMA avaliacao. Com ele,
    o raio e a imagem de satelite sao os de antes (sem chamar a IA de visao de novo):
    usado quando a busca na web refaz a conta (26/12/2026). A IA escolhe raios diferentes
    a cada rodada e isso muda o valor em 5% a 30% (PENDENCIAS); sem reaproveitar, o valor
    "depois da busca na web" mudaria tambem pelo raio, nao so pelos anuncios novos.

    id_execucao e gravado no JSON (inclusive quando o alvo nao e geocodificado):
    o Agente 5 so aceita a zona desta avaliacao (ver agents/execucao.py).

    Ordem de geocodificacao do candidato quando Athena nao trouxe lat/lon:
      1. rua + numero + bairro + cidade + estado;
      2. rua + bairro + cidade + estado;
      3. bairro + cidade + estado;
      4. se tudo falhar -> zona_nao_verificada (NAO vira fora_zona).

    Para o alvo, tenta endereco completo e fallbacks progressivos. Se nenhuma forma
    geocodificar, nao confirma todos: retorna comparaveis_nao_verificados.
    """
    logger.info("=" * 55)
    logger.info("ZONA HOMOGENEA: Google Maps + LLM Vision")
    logger.info("=" * 55)
    run_dir = _obter_data_dir(run_id)
    imoveis = list(imoveis or [])

    # Garante passagem de terrenos ao Agente 5. Se nao vierem explicitamente,
    # tenta recuperar da saida da mesma execucao.
    if terrenos is None:
        terrenos = []
        caminho_comp = os.path.join(run_dir, "imoveis_comparaveis_ag2.json")
        if os.path.exists(caminho_comp):
            try:
                with open(caminho_comp, "r", encoding="utf-8") as f:
                    terrenos = list((json.load(f) or {}).get("terrenos") or [])
            except Exception as e:
                logger.warning(f"Nao foi possivel recuperar terrenos da saida do Agente 2: {e}")
    else:
        terrenos = list(terrenos or [])

    # Defesa contra dupla contagem: se algum terreno tiver sido misturado na lista
    # `imoveis` (ex.: chamador passando cluster_a + terrenos), APENAS o remove daqui.
    # NAO reanexa em `terrenos`: a lista `terrenos` ja e a fonte canonica (vem do
    # parametro dedicado ou do disco). Reanexar duplicaria os terrenos, pois o mesmo
    # imovel costuma existir como objetos distintos em `comparaveis` e em `terrenos`.
    terrenos_em_imoveis = [im for im in imoveis if im.get("cluster") == "terreno" or _eh_terreno(im)]
    if terrenos_em_imoveis:
        imoveis = [im for im in imoveis if not (im.get("cluster") == "terreno" or _eh_terreno(im))]
        logger.info(
            f"[Ag2][Zona] {len(terrenos_em_imoveis)} terreno(s) removido(s) da lista de "
            f"comparaveis (ja processados na lista dedicada de terrenos)"
        )

    # 1. Geocodificacao do alvo
    nivel_geo_alvo = "coordenadas_precomputadas" if lat_alvo_precomp is not None and lon_alvo_precomp is not None else None
    endereco_geo_alvo = endereco_alvo
    if lat_alvo_precomp is not None and lon_alvo_precomp is not None:
        try:
            lat_alvo, lon_alvo = float(lat_alvo_precomp), float(lon_alvo_precomp)
        except (TypeError, ValueError):
            lat_alvo = lon_alvo = None
    else:
        inferidos = _inferir_componentes_endereco(endereco_alvo, cidade, estado)
        rua_fb = rua_alvo or inferidos["rua"]
        numero_fb = numero_alvo or inferidos["numero"]
        bairro_fb = bairro_alvo or inferidos["bairro"]
        lat_alvo, lon_alvo, nivel_geo_alvo, endereco_geo_alvo = _geocodificar_com_fallback(
            endereco_principal=endereco_alvo,
            rua=rua_fb,
            numero=numero_fb,
            bairro=bairro_fb,
            cidade=cidade,
            estado=estado,
            # cidade isolada e grosseira demais para declarar zona confirmada.
            permitir_cidade=False,
        )

    if lat_alvo is None or lon_alvo is None:
        logger.warning("Nao foi possivel geocodificar o alvo nem pelos fallbacks — zona nao verificada")
        for im in imoveis:
            im["distancia_metros"] = None
            im["classificacao_zona"] = "zona_nao_verificada"
            im["coordenadas"] = None
            im["geocodificacao_nivel"] = None
        resultado = {
            "status": "zona_nao_verificada",
            "run_id": _sanitizar_run_id(run_id),
            "id_execucao": id_execucao,
            "zona_homogenea": {
                "raio_metros": RAIO_FALLBACK_METROS,
                "raio_sugerido_metros": RAIO_FALLBACK_METROS,
                "descricao_zona_homogenea": "Alvo nao geocodificado; nenhuma confirmacao geografica foi feita",
                "confianca": "baixa",
            },
            "comparaveis_confirmados": [],
            "fora_zona": [],
            "comparaveis_nao_verificados": imoveis,
            # Sem alvo geocodificado, nenhum terreno pode ser validado geograficamente.
            "terrenos": [],
            "terrenos_confirmados": [],
            "terrenos_fora_zona": [],
            "terrenos_nao_verificados": terrenos,
            "imagem_satelite": None,
            "coordenadas_alvo": None,
            "geocodificacao_alvo": {"nivel": None, "endereco_usado": None},
        }
        _salvar_json_atomico(resultado, os.path.join(run_dir, "zona_homogenea_ag2.json"))
        return resultado

    logger.info(f"[Ag2][Zona] Alvo {lat_alvo:.6f}, {lon_alvo:.6f} | nivel={nivel_geo_alvo}")

    # 2. Imagem satelite; se falhar, usa o MESMO raio fallback de toda a cadeia.
    imagem = None
    img_path = None
    zona_reaproveitada = (zona_anterior or {}).get("zona_homogenea")
    if zona_reaproveitada:
        zona = dict(zona_reaproveitada)
        img_path = zona_anterior.get("imagem_satelite")
        logger.info(f"[Ag2][Zona] raio da primeira rodada reaproveitado: {zona.get('raio_metros')} m")
    elif (imagem := _obter_imagem_satelite(endereco_alvo, lat=lat_alvo, lon=lon_alvo)):
        img_path = os.path.join(run_dir, "satelite_zona_homogenea_ag2.png")
        _salvar_bytes_atomico(imagem, img_path)
        zona = _analisar_zona_homogenea(imagem, endereco_alvo)
    else:
        logger.warning("Nao gerou imagem de satelite — usando raio fallback unico")
        zona = {
            "raio_metros": RAIO_FALLBACK_METROS,
            "raio_sugerido_metros": RAIO_FALLBACK_METROS,
            "descricao_zona_homogenea": "Imagem de satelite indisponivel; raio fallback aplicado",
            "confianca": "baixa",
            "provider_visao": "fallback_sem_imagem",
        }

    raio_zona = _parsear_json_zona(json.dumps(zona, ensure_ascii=False)) if zona else None
    zona = raio_zona or zona or {}
    raio = zona.get("raio_metros", RAIO_FALLBACK_METROS)

    # Rotulos amigaveis para o nivel de geocodificacao registrado em cada imovel.
    _ROTULO_NIVEL_GEO = {
        "coordenadas_athena": "coord_propria",   # lat/lon veio da fonte, mais preciso
        "endereco_completo": "endereco",
        "rua_numero": "rua+numero",
        "rua": "rua",
        "bairro": "bairro(centroide)",           # aproximacao — mesmo ponto p/ todo o bairro
        "cidade": "cidade(centroide)",
    }

    def _log_classificacao(im: dict, idx: int, total: int, classificacao: str, prefixo: str = ""):
        """Loga a classificacao de um imovel com detalhes de como foi geolocalizado."""
        rotulo = im.get("street") or im.get("rua") or im.get("neighborhood") or im.get("bairro") or "?"
        nivel = im.get("geocodificacao_nivel")
        nivel_txt = _ROTULO_NIVEL_GEO.get(nivel, nivel or "sem_geo")
        confianca = im.get("confianca_geocodificacao") or "?"
        dist = im.get("distancia_metros")
        dist_txt = f"{dist}m" if dist is not None else "dist=?"
        cabec = f"  [{prefixo}{idx}/{total}]"
        if classificacao == "zona_nao_verificada":
            # Mostra a distancia aproximada mesmo quando nao verificado (ajuda a auditar).
            aprox = f" | ~{dist_txt} (centroide)" if dist is not None else ""
            logger.info(
                f"{cabec} zona_nao_verificada | geo={nivel_txt} | conf={confianca}{aprox} | {rotulo}"
            )
        else:
            logger.info(
                f"{cabec} {dist_txt} | {classificacao} | geo={nivel_txt} | conf={confianca} | "
                f"raio={raio}m | {rotulo}"
            )

    # 3a. Referencias para detectar coordenada generica do portal (centro da cidade
    # ou o mesmo ponto em anuncios de varios bairros): esses nunca confirmam na_zona.
    centros_cidade = _centros_da_cidade(cidade, estado)
    if not centros_cidade:
        logger.warning(
            f"[Ag2][Zona] centro da cidade nao obtido (Nominatim e Google) para {cidade!r}/{estado!r}: "
            f"regra dos {RAIO_CENTRO_CIDADE_SUSPEITO_M} m do centro desligada nesta avaliacao"
        )
    coords_repetidas = _coordenadas_repetidas(list(imoveis) + list(terrenos))
    if centros_cidade or coords_repetidas:
        logger.info(
            f"[Ag2][Zona] referencias de coordenada generica: centros_cidade={centros_cidade} | "
            f"coordenadas repetidas em varios bairros={len(coords_repetidas)}"
        )

    tomtom_antes = contagem_tomtom()

    # 3. Geocodifica/classifica candidatos construidos
    logger.info(f"[Ag2][Zona] classificando {len(imoveis)} comparaveis | raio={raio}m")
    confirmados = []
    fora = []
    nao_verificados = []

    for idx, im in enumerate(imoveis, 1):
        classificacao = _classificar_imovel_na_zona(
            im, lat_alvo, lon_alvo, raio, cidade, estado,
            centros_cidade=centros_cidade, coords_repetidas=coords_repetidas,
        )
        classificacao = _web_no_bairro_do_alvo(im, classificacao, bairro_alvo)
        if classificacao == "zona_nao_verificada":
            nao_verificados.append(im)
        elif classificacao == "na_zona":
            confirmados.append(im)
        else:
            fora.append(im)
        _log_classificacao(im, idx, len(imoveis), classificacao)

    # Diagnostico agregado: como os comparaveis foram geolocalizados.
    if imoveis:
        contagem_niveis: dict[str, int] = {}
        for im in imoveis:
            nivel = im.get("geocodificacao_nivel") or "sem_geo"
            contagem_niveis[nivel] = contagem_niveis.get(nivel, 0) + 1
        niveis_txt = " | ".join(
            f"{_ROTULO_NIVEL_GEO.get(n, n)}={q}"
            for n, q in sorted(contagem_niveis.items(), key=lambda kv: kv[1], reverse=True)
        )
        logger.info(f"[Ag2][Zona] geolocalizacao dos comparaveis: {niveis_txt}")
        logger.info(
            f"[Ag2][Zona] comparaveis: na_zona={len(confirmados)} | "
            f"fora_zona={len(fora)} | nao_verificados={len(nao_verificados)}"
        )

    # 3b. Terrenos passam pela MESMA validacao geografica. Terreno influencia
    # diretamente a decomposicao de preco de casas no Agente 5, entao nao pode
    # entrar sem validar distancia. Separa em confirmados/fora/nao_verificados.
    terrenos_confirmados = []
    terrenos_fora_zona = []
    terrenos_nao_verificados = []
    if terrenos:
        logger.info(f"[Ag2][Zona] classificando {len(terrenos)} terreno(s) | raio={raio}m")
    for idx, t in enumerate(terrenos, 1):
        classificacao = _classificar_imovel_na_zona(
            t, lat_alvo, lon_alvo, raio, cidade, estado,
            centros_cidade=centros_cidade, coords_repetidas=coords_repetidas,
        )
        classificacao = _web_no_bairro_do_alvo(t, classificacao, bairro_alvo)
        if classificacao == "zona_nao_verificada":
            terrenos_nao_verificados.append(t)
        elif classificacao == "na_zona":
            terrenos_confirmados.append(t)
        else:
            terrenos_fora_zona.append(t)
        _log_classificacao(t, idx, len(terrenos), classificacao, prefixo="terreno ")

    tomtom_depois = contagem_tomtom()
    tomtom_zona = {
        "localizados": tomtom_depois["localizados"] - tomtom_antes["localizados"],
        "chamadas": tomtom_depois["chamadas"] - tomtom_antes["chamadas"],
    }
    if tomtom_zona["chamadas"]:
        logger.info(
            f"[Geo] TomTom nesta zona: {tomtom_zona['localizados']} anuncio(s) localizado(s) "
            f"em {tomtom_zona['chamadas']} chamada(s)"
        )

    # 3c. Ampliacao do raio (antes do fallback): sem chamar a IA de novo.
    raio_ia = raio
    n_conf_antes, n_terr_antes = len(confirmados), len(terrenos_confirmados)
    confirmados, fora, raio_final = _ampliar_raio(confirmados, fora, raio_ia)
    terrenos_confirmados, terrenos_fora_zona, raio_final_terrenos = (
        _ampliar_raio(terrenos_confirmados, terrenos_fora_zona, raio_ia) if terrenos else
        (terrenos_confirmados, terrenos_fora_zona, raio_ia)
    )
    raio_ampliado = raio_final != raio_ia or raio_final_terrenos != raio_ia
    if raio_ampliado:
        logger.info(
            f"[Ag2][Zona] raio ampliado: {raio_ia}m -> {raio_final}m | confirmados "
            f"{n_conf_antes} -> {len(confirmados)} | terrenos {n_terr_antes} -> "
            f"{len(terrenos_confirmados)} (raio dos terrenos {raio_final_terrenos}m)"
        )

    # 3c2. Zona estendida no mesmo bairro (RAIO_MESMO_BAIRRO_M), se ainda faltar.
    mesmo_bairro, fora, raio_mesmo_bairro = _completar_mesmo_bairro(confirmados, fora, raio_final, bairro_alvo)
    terrenos_mesmo_bairro, terrenos_fora_zona, raio_mesmo_bairro_terrenos = _completar_mesmo_bairro(
        terrenos_confirmados, terrenos_fora_zona, raio_final_terrenos, bairro_alvo)
    if mesmo_bairro or terrenos_mesmo_bairro:
        logger.info(
            f"[Ag2][Zona] mesmo bairro ({bairro_alvo}) ate {raio_mesmo_bairro}m: +{len(mesmo_bairro)} "
            f"comparavel(is), +{len(terrenos_mesmo_bairro)} terreno(s) (confianca baixa)"
        )

    # 3d. Fallback de baixa confianca (Opcao B).
    # Quando poucos comparaveis foram confirmados geograficamente, os imoveis
    # "zona_nao_verificada" (posicao real desconhecida) sao anexados a lista de
    # confirmados para que os Agentes 3/5 tenham amostra suficiente. Eles ficam
    # marcados para que a jusante saiba que entraram por fallback, com confianca baixa.
    fallback_zona_acionado = bool(mesmo_bairro or terrenos_mesmo_bairro)
    confirmados_efetivos = confirmados + mesmo_bairro
    terrenos_efetivos = terrenos_confirmados + terrenos_mesmo_bairro
    if _conta_para_o_minimo(confirmados_efetivos) < MIN_CONFIRMADOS_ZONA and nao_verificados:
        fallback_zona_acionado = True
        logger.info(
            f"[Ag2][Zona] apenas {len(confirmados)} confirmados na zona (minimo desejado="
            f"{MIN_CONFIRMADOS_ZONA}); anexando {len(nao_verificados)} nao_verificados "
            f"como fallback de baixa confianca"
        )
        for im in nao_verificados:
            im["incluido_por_fallback_zona"] = True
            im["confianca_zona"] = "baixa"
        confirmados_efetivos = confirmados_efetivos + nao_verificados
    # Terrenos seguem a mesma politica: com menos de MIN_CONFIRMADOS_ZONA terrenos
    # confirmados, anexa os nao verificados (antes: so quando nenhum era confirmado).
    if len(terrenos_efetivos) < MIN_CONFIRMADOS_ZONA and terrenos_nao_verificados:
        fallback_zona_acionado = True
        logger.info(
            f"[Ag2][Zona] apenas {len(terrenos_confirmados)} terreno(s) confirmado(s) na zona "
            f"(minimo desejado={MIN_CONFIRMADOS_ZONA}); anexando "
            f"{len(terrenos_nao_verificados)} terreno(s) nao_verificado(s) como fallback"
        )
        for t in terrenos_nao_verificados:
            t["incluido_por_fallback_zona"] = True
            t["confianca_zona"] = "baixa"
        terrenos_efetivos = terrenos_efetivos + terrenos_nao_verificados

    status = "ok"
    if nao_verificados:
        status = "ok_com_nao_verificados"
    if not confirmados and imoveis:
        status = "alerta_sem_confirmados" if not nao_verificados else "alerta_zona_inconclusiva"

    # O Agente 5 le os terrenos de comparaveis_confirmados (separa por tipo la dentro).
    # Incluimos os terrenos validados na zona nessa lista para que o Ag5 os utilize
    # no calculo de m2 de terreno, mantendo tambem os campos dedicados abaixo.
    resultado = {
        "status": status,
        "run_id": _sanitizar_run_id(run_id),
        "id_execucao": id_execucao,
        "zona_homogenea": zona,
        "comparaveis_confirmados": confirmados_efetivos + terrenos_efetivos,
        "fora_zona": fora,
        "comparaveis_nao_verificados": nao_verificados,
        # terrenos agora validados geograficamente. "terrenos" aponta para os
        # confirmados (na zona) para o Agente 5 usar so os que sao referencia real;
        # inclui os nao verificados quando ha menos de MIN_CONFIRMADOS_ZONA confirmados.
        "terrenos": terrenos_efetivos,
        "terrenos_confirmados": terrenos_confirmados,
        "terrenos_fora_zona": terrenos_fora_zona,
        "terrenos_nao_verificados": terrenos_nao_verificados,
        "imagem_satelite": img_path,
        # A imagem vai junto do resultado (banco): todos que abrirem a avaliacao veem a
        # mesma. O arquivo em img_path e sobrescrito a cada avaliacao.
        "imagem_satelite_jpeg": (_imagem_para_gravar(imagem) if not zona_reaproveitada
                                 else zona_anterior.get("imagem_satelite_jpeg")),
        "coordenadas_alvo": {"lat": lat_alvo, "lon": lon_alvo},
        "geocodificacao_alvo": {
            "nivel": nivel_geo_alvo,
            "endereco_usado": endereco_geo_alvo,
            "confianca": "baixa" if nivel_geo_alvo == "bairro" else "alta",
        },
        # Raio escolhido pela IA de visao e o usado depois da ampliacao.
        "tomtom_zona": tomtom_zona,
        "raio_ia_m": raio_ia,
        "raio_final_m": raio_final,
        "raio_final_terrenos_m": raio_final_terrenos,
        "ampliacao_raio": {
            "ampliado": raio_ampliado,
            "confirmados_antes": n_conf_antes,
            "confirmados_depois": len(confirmados),
            "terrenos_antes": n_terr_antes,
            "terrenos_depois": len(terrenos_confirmados),
            "limite_m": RAIO_PROXIMIDADE_M,
            "minimo": MIN_CONFIRMADOS_ZONA,
        },
        "mesmo_bairro": {
            "comparaveis": len(mesmo_bairro),
            "terrenos": len(terrenos_mesmo_bairro),
            "raio_m": raio_mesmo_bairro,
            "raio_terrenos_m": raio_mesmo_bairro_terrenos,
            "limite_m": RAIO_MESMO_BAIRRO_M,
        },
        "resumo_zona": {
            "raio_usado_metros": raio_final,
            "raio_ia_metros": raio_ia,
            "raio_terrenos_metros": raio_final_terrenos,
            "confirmados": len(confirmados),
            "fora_zona": len(fora),
            "nao_verificados": len(nao_verificados),
            "terrenos_confirmados": len(terrenos_confirmados),
            "terrenos_fora_zona": len(terrenos_fora_zona),
            "terrenos_nao_verificados": len(terrenos_nao_verificados),
            "fallback_zona_acionado": fallback_zona_acionado,
            "min_confirmados_desejado": MIN_CONFIRMADOS_ZONA,
        },
    }

    caminho_saida = os.path.join(run_dir, "zona_homogenea_ag2.json")
    _salvar_json_atomico(resultado, caminho_saida)
    resultado["arquivo_saida"] = caminho_saida
    logger.info(f"Salvo em: {caminho_saida}")
    return resultado

