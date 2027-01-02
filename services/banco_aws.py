"""
Banco na AWS: DynamoDB + S3, no lugar do PostgreSQL (Neon)
==========================================================

Liga com BANCO=aws (.env ou st.secrets). Sem isso, tudo continua no Neon.

Onde fica cada coisa:
  - DynamoDB, tabela DYNAMO_TABELA (padrao "imoveis-ia"), um item por imovel de leilao
    (pk = "IMOVEL#<banco>#<codigo>"): as colunas de imoveis_leilao, a situacao manual
    e, em `ultima`, o resumo da ultima avaliacao (o que a view vw_leiloes trazia da
    tabela execucoes).
  - S3, avaliacoes/registros/<id_execucao>.json.gz: a linha inteira da execucao e os
    comparaveis (o que as tabelas execucoes e comparaveis guardavam).
  - S3, avaliacoes/<id_execucao>.json.gz: o resultado completo (services/resultado_s3.py).

Mesmas regras do banco antigo (services/banco.py e db/schema.sql):
  - Avaliar de novo nao apaga o que a avaliacao nova nao trouxe; modalidade nova troca
    todos os campos da modalidade, mesmo vazios; a situacao manual nao muda.
  - A lista (listar) refaz a conta das views: etapa atual, encerramento, valor minimo
    atual, encerrado, ativo e etapa_mudou.
Nenhuma conta, decisao ou texto da avaliacao muda aqui.

Custo: DynamoDB sob demanda (paga por operacao, sem custo fixo) e S3.
"""
from __future__ import annotations

import gzip
import json
import logging
import math
import os
from datetime import date, datetime, timezone
from decimal import Decimal

logger = logging.getLogger(__name__)

URL_AWS = "aws://dynamodb"          # o que obter_database_url devolve com BANCO=aws
TABELA_PADRAO = "imoveis-ia"
PREFIXO_REGISTROS = "avaliacoes/registros/"
MODALIDADE_SFI = "Leilão SFI"
TENTATIVAS_GRAVACAO = 4             # gravacoes ao mesmo tempo no mesmo imovel

# Mesmas listas de services/banco.py (importadas la para nao divergir).
CAMPOS_DATA = {"data_1_leilao", "data_2_leilao", "data_encerramento", "data_hora", "data_leilao",
               "criado_em", "atualizado_em", "avaliado_em"}
CAMPOS_ULTIMA = ("id_execucao", "data_hora", "decisao", "roi", "lance_maximo", "lance_limite_descarte",
                 "liquidez", "etapa_avaliada")


def eh_aws(database_url: str | None) -> bool:
    return bool(database_url) and str(database_url).startswith("aws://")


def nome_tabela() -> str:
    return os.getenv("DYNAMO_TABELA", "").strip() or TABELA_PADRAO


def _regiao() -> str:
    return os.getenv("AWS_REGION", "us-east-2")


def _tabela():
    import boto3
    return boto3.resource("dynamodb", region_name=_regiao()).Table(nome_tabela())


def _s3():
    from services import resultado_s3
    return resultado_s3._cliente()


def chave_imovel(banco: str, codigo: str) -> str:
    return f"IMOVEL#{banco}#{codigo}"


def id_imovel(banco: str, codigo: str) -> str:
    """O "id" do imovel nas telas (era o BIGSERIAL do Postgres)."""
    return f"{banco}-{codigo}"


def _chave_do_id(id_: str) -> str:
    banco, _, codigo = str(id_).partition("-")
    return chave_imovel(banco, codigo)


# --- Conversao de valores ----------------------------------------------------------

def para_dynamo(valor):
    """Python -> DynamoDB: float/int em Decimal, datas em texto ISO, NaN em None."""
    if valor is None or isinstance(valor, (bool, str)):
        return valor
    if isinstance(valor, float):
        return Decimal(repr(valor)) if math.isfinite(valor) else None
    if isinstance(valor, int):
        return Decimal(valor)
    if isinstance(valor, Decimal):
        return valor if valor.is_finite() else None
    if isinstance(valor, (datetime, date)):
        return valor.isoformat()
    if isinstance(valor, dict):
        return {str(k): para_dynamo(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple, set)):
        return [para_dynamo(v) for v in valor]
    if hasattr(valor, "item"):       # numpy
        return para_dynamo(valor.item())
    return str(valor)


def _data(texto):
    """Texto ISO -> date (so a data) ou datetime (com ou sem fuso, como foi gravado)."""
    if not isinstance(texto, str) or not texto:
        return texto
    try:
        return date.fromisoformat(texto) if len(texto) == 10 else datetime.fromisoformat(texto)
    except ValueError:
        return texto


def do_dynamo(valor, chave: str | None = None):
    """DynamoDB -> Python: Decimal em float (ou int), datas conhecidas em datetime."""
    if isinstance(valor, Decimal):
        return int(valor) if valor == valor.to_integral_value() and chave in ("etapa_avaliada", "versao") \
            else float(valor)
    if isinstance(valor, dict):
        return {k: do_dynamo(v, k) for k, v in valor.items()}
    if isinstance(valor, list):
        return [do_dynamo(v) for v in valor]
    if chave in CAMPOS_DATA:
        return _data(valor)
    return valor


def _json(valor):
    """Para o JSON do registro: datas em ISO, Decimal/numpy em numero, NaN em None."""
    if isinstance(valor, float):
        return valor if math.isfinite(valor) else None
    if isinstance(valor, dict):
        return {str(k): _json(v) for k, v in valor.items()}
    if isinstance(valor, (list, tuple, set)):
        return [_json(v) for v in valor]
    if isinstance(valor, (datetime, date)):
        return valor.isoformat()
    if isinstance(valor, Decimal):
        return _json(float(valor))
    if hasattr(valor, "item") and not isinstance(valor, (str, bytes)):
        return _json(valor.item())
    if valor is None or isinstance(valor, (bool, int, str)):
        return valor
    return str(valor)


# --- Gravacao ----------------------------------------------------------------------

def juntar_imovel(antigo: dict | None, novo: dict, colunas, colunas_da_modalidade, agora: datetime) -> dict:
    """
    O mesmo do ON CONFLICT de services/banco.sql_gravar_imovel_leilao: mesma modalidade,
    campo vazio na avaliacao nova fica com o valor antigo; modalidade nova, os campos da
    modalidade vem todos da nova. A situacao manual e o criado_em nao mudam.
    """
    if not antigo:
        item = {c: novo.get(c) for c in colunas}
        item.update(situacao="ativo", criado_em=agora, atualizado_em=agora)
        return item
    item = dict(antigo)
    mudou_modalidade = novo.get("modalidade") != antigo.get("modalidade")
    for c in colunas:
        if c in ("banco", "codigo"):
            continue
        if c in colunas_da_modalidade and mudou_modalidade:
            item[c] = novo.get(c)
        elif novo.get(c) is not None:
            item[c] = novo.get(c)
    item["atualizado_em"] = agora
    return item


def _resumo(execucao: dict) -> dict:
    return {c: execucao.get(c) for c in CAMPOS_ULTIMA}


def _quando(valor) -> datetime | None:
    """data_hora (texto ISO ou datetime) -> datetime com fuso (sem fuso = UTC)."""
    valor = _data(valor) if isinstance(valor, str) else valor
    if not isinstance(valor, datetime):
        return None
    return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)


def _mais_nova(nova: dict, atual: dict | None) -> bool:
    """A avaliacao nova passa a ser a "ultima" se nao for mais antiga que a gravada."""
    antes, agora_ = _quando((atual or {}).get("data_hora")), _quando(nova.get("data_hora"))
    return antes is None or (agora_ is not None and agora_ >= antes)


def gravar(execucao: dict, comparaveis: list[dict], tabela=None, s3=None, agora: datetime | None = None) -> bool:
    """
    Mesma entrada de services/banco.gravar_execucao. Grava o registro no S3 e depois o
    imovel (com o resumo da avaliacao) no DynamoDB. Nunca levanta excecao.
    """
    from services.banco import COLUNAS_DA_MODALIDADE, COLUNAS_IMOVEIS_LEILAO
    from services import resultado_s3
    agora = agora or datetime.now(timezone.utc)
    id_execucao = execucao.get("id_execucao")
    try:
        execucao = dict(execucao)
        imovel = execucao.pop("_imovel_leilao", None)
        execucao.setdefault("data_hora", agora)
        if imovel:
            execucao["id_imovel_leilao"] = id_imovel(imovel["banco"], imovel["codigo"])
        registro = {"execucao": _json(execucao), "comparaveis": _json(comparaveis or [])}
        corpo = gzip.compress(json.dumps(registro, ensure_ascii=False).encode("utf-8"))
        (s3 or _s3()).put_object(Bucket=resultado_s3.bucket(), Key=f"{PREFIXO_REGISTROS}{id_execucao}.json.gz",
                                 Body=corpo, ContentType="application/json", ContentEncoding="gzip")
        if imovel:
            _gravar_imovel(tabela or _tabela(), imovel, _json(_resumo(execucao)), COLUNAS_IMOVEIS_LEILAO,
                           COLUNAS_DA_MODALIDADE, agora)
        logger.info(f"[Banco AWS] avaliacao {id_execucao} gravada ({len(comparaveis or [])} comparaveis)")
        return True
    except Exception as exc:
        logger.warning(f"[Banco AWS] nao foi possivel gravar a avaliacao {id_execucao}: {type(exc).__name__}: {exc}")
        return False


def _gravar_imovel(tabela, imovel: dict, resumo: dict, colunas, colunas_da_modalidade, agora: datetime) -> None:
    """Le, junta e grava com trava otimista (campo versao): duas gravacoes no mesmo imovel nao se apagam."""
    from botocore.exceptions import ClientError
    pk = chave_imovel(imovel["banco"], imovel["codigo"])
    for tentativa in range(TENTATIVAS_GRAVACAO):
        antigo_item = tabela.get_item(Key={"pk": pk}, ConsistentRead=True).get("Item")
        antigo = do_dynamo(antigo_item) if antigo_item else None
        item = juntar_imovel(antigo, imovel, colunas, colunas_da_modalidade, agora)
        if _mais_nova(resumo, (antigo or {}).get("ultima")):
            item["ultima"] = resumo
        versao = (antigo or {}).get("versao") or 0
        item.update(pk=pk, id=id_imovel(imovel["banco"], imovel["codigo"]), versao=versao + 1)
        try:
            if antigo_item:
                tabela.put_item(Item=para_dynamo(item), ConditionExpression="versao = :v",
                                ExpressionAttributeValues={":v": Decimal(versao)})
            else:
                tabela.put_item(Item=para_dynamo(item), ConditionExpression="attribute_not_exists(pk)")
            return
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
            logger.info(f"[Banco AWS] {pk} mudou durante a gravacao; tentando de novo ({tentativa + 1})")
    raise RuntimeError(f"{pk}: gravacao concorrente, desisti depois de {TENTATIVAS_GRAVACAO} tentativas")


# --- Lista (o que as views vw_leiloes / vw_leiloes_ativos faziam) --------------------

def _sem_fuso(d):
    if isinstance(d, datetime):
        return d.replace(tzinfo=None) if d.tzinfo else d
    if isinstance(d, date):
        return datetime.combine(d, datetime.max.time())
    return None


def linha_da_view(item: dict, agora: datetime) -> dict:
    """
    Item do imovel -> a linha que vw_leiloes devolvia (mais os valores e datas das duas
    etapas, como o SELECT da lista). Mesma regra CASE da view (db/schema.sql).
    `agora`: hora de Brasilia sem fuso (services/leilao.agora_brasilia).
    """
    i = item
    d1, d2 = _sem_fuso(i.get("data_1_leilao")), _sem_fuso(i.get("data_2_leilao"))
    if i.get("modalidade") != MODALIDADE_SFI:
        etapa = None
    elif d1 is not None and agora <= d1:
        etapa = 1
    elif d2 is not None and agora <= d2:
        etapa = 2
    elif d1 is None and d2 is None:
        etapa = 1 if (i.get("valor_minimo_1") is not None or i.get("valor_minimo_2") is None) else 2
    elif d2 is not None:
        etapa = 2
    else:
        etapa = 1
    encerramento = {1: d1, 2: d2}.get(etapa, _sem_fuso(i.get("data_encerramento")))
    valor_minimo_atual = {1: i.get("valor_minimo_1"), 2: i.get("valor_minimo_2")}.get(etapa, i.get("valor_minimo"))
    encerrado = encerramento is not None and agora > encerramento
    u = i.get("ultima") or {}
    ultima = u.get("id_execucao")
    return {
        "id": i.get("id"), "banco": i.get("banco"), "codigo": i.get("codigo"),
        "numero_imovel": i.get("numero_imovel"), "link": i.get("link"), "modalidade": i.get("modalidade"),
        "tipo": i.get("tipo"), "endereco": i.get("endereco"), "bairro": i.get("bairro"),
        "cidade": i.get("cidade"), "uf": i.get("uf"),
        "etapa_atual": etapa, "encerramento": encerramento, "valor_minimo_atual": valor_minimo_atual,
        "valor_avaliacao": i.get("valor_avaliacao"), "encerrado": encerrado,
        "ativo": (i.get("situacao") or "ativo") == "ativo" and not encerrado,
        "situacao": i.get("situacao") or "ativo", "gravame": i.get("gravame"),
        "gravame_texto": i.get("gravame_texto"), "averbacao_leiloes_negativos": i.get("averbacao_leiloes_negativos"),
        "ultima_execucao": ultima, "avaliado_em": u.get("data_hora") if ultima else None,
        "decisao": u.get("decisao"), "roi": u.get("roi"), "lance_maximo": u.get("lance_maximo"),
        "lance_limite_descarte": u.get("lance_limite_descarte"), "liquidez": u.get("liquidez"),
        "etapa_avaliada": u.get("etapa_avaliada"),
        "etapa_mudou": bool(ultima) and etapa != u.get("etapa_avaliada"),
        "valor_minimo_1": i.get("valor_minimo_1"), "data_1_leilao": i.get("data_1_leilao"),
        "valor_minimo_2": i.get("valor_minimo_2"), "data_2_leilao": i.get("data_2_leilao"),
    }


def _ordem(linha: dict):
    enc = linha["encerramento"]
    return (enc is None, enc or datetime.max)


def listar(incluir_inativos: bool = False, tabela=None, agora: datetime | None = None) -> list[dict]:
    """Como SQL_ATIVOS / SQL_TODOS de services/leiloes_ativos.py. Erro sobe."""
    from services.leilao import agora_brasilia
    agora = agora or agora_brasilia()
    tabela = tabela or _tabela()
    itens, pagina = [], {}
    while True:
        resposta = tabela.scan(**pagina)
        itens += [do_dynamo(i) for i in resposta.get("Items", []) if str(i.get("pk", "")).startswith("IMOVEL#")]
        if "LastEvaluatedKey" not in resposta:
            break
        pagina = {"ExclusiveStartKey": resposta["LastEvaluatedKey"]}
    linhas = [linha_da_view(i, agora) for i in itens]
    if incluir_inativos:
        return sorted(linhas, key=lambda l: (not l["ativo"], *_ordem(l)))
    return sorted((l for l in linhas if l["ativo"]), key=_ordem)


def marcar_situacao(id_: str, situacao: str, tabela=None) -> bool:
    """Muda a situacao manual. True se o imovel existe."""
    from botocore.exceptions import ClientError
    from services.leilao import SITUACOES_LEILAO
    if situacao not in SITUACOES_LEILAO:
        raise ValueError(f"situacao invalida: {situacao}")
    try:
        (tabela or _tabela()).update_item(
            Key={"pk": _chave_do_id(id_)}, ConditionExpression="attribute_exists(pk)",
            UpdateExpression="SET situacao = :s, atualizado_em = :a",
            ExpressionAttributeValues={":s": situacao, ":a": datetime.now(timezone.utc).isoformat()})
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


# --- Avaliacao completa ------------------------------------------------------------

def ler_registro(id_execucao: str, s3=None) -> dict | None:
    """{execucao, comparaveis} do S3; None se nao existe."""
    from services import resultado_s3
    cliente = s3 or _s3()
    try:
        objeto = cliente.get_object(Bucket=resultado_s3.bucket(), Key=f"{PREFIXO_REGISTROS}{id_execucao}.json.gz")
    except Exception as exc:
        codigo = getattr(exc, "response", {}).get("Error", {}).get("Code")
        if codigo in ("NoSuchKey", "404") or type(exc).__name__ == "NoSuchKey" or isinstance(exc, KeyError):
            return None
        raise
    corpo = objeto["Body"].read()
    try:
        corpo = gzip.decompress(corpo)
    except OSError:
        pass
    registro = json.loads(corpo.decode("utf-8"))
    registro["execucao"] = {k: _data(v) if k in CAMPOS_DATA else v for k, v in registro["execucao"].items()}
    return registro


def carregar_detalhe(id_execucao: str, id_imovel_: str | None, tabela=None, s3=None) -> dict:
    """Mesmo formato de services/detalhe_leilao.carregar_detalhe. Erro sobe."""
    registro = ler_registro(id_execucao, s3) or {}
    imovel = None
    if id_imovel_ is not None:
        item = (tabela or _tabela()).get_item(Key={"pk": _chave_do_id(id_imovel_)}).get("Item")
        if item:
            imovel = {k: v for k, v in do_dynamo(item).items() if k not in ("pk", "ultima", "versao")}
    return {"execucao": registro.get("execucao"), "imovel": imovel, "comparaveis": registro.get("comparaveis") or []}


# --- Criar a tabela (uma vez, so com autorizacao) -----------------------------------

def criar_tabela(cliente=None) -> str:
    """Tabela sob demanda (sem custo fixo), chave "pk". Devolve o estado."""
    import boto3
    cliente = cliente or boto3.client("dynamodb", region_name=_regiao())
    cliente.create_table(TableName=nome_tabela(), BillingMode="PAY_PER_REQUEST",
                         AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                         KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}])
    cliente.get_waiter("table_exists").wait(TableName=nome_tabela())
    return cliente.describe_table(TableName=nome_tabela())["Table"]["TableStatus"]
