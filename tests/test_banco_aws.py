"""
Banco na AWS (services/banco_aws.py): gravacao, lista (as contas das views), situacao
manual, avaliacao completa e o interruptor BANCO=aws. Sem rede: DynamoDB e S3 simulados.

    .venv/Scripts/python.exe -m tests.test_banco_aws
"""
import copy
import gzip
import io
import json
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)

from botocore.exceptions import ClientError

import services.banco
from services import banco_aws, detalhe_leilao, leiloes_ativos, resultado_s3

AGORA = datetime(2027, 1, 2, 12, 0)                    # Brasilia, sem fuso
AGORA_UTC = datetime(2027, 1, 2, 15, 0, tzinfo=timezone.utc)


def _falha():
    return ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "PutItem")


def _sem_float(valor, caminho="item"):
    """O DynamoDB de verdade recusa float: numero tem de ir como Decimal."""
    assert not isinstance(valor, float), f"float em {caminho}"
    if isinstance(valor, dict):
        for k, v in valor.items():
            _sem_float(v, f"{caminho}.{k}")
    if isinstance(valor, list):
        for i, v in enumerate(valor):
            _sem_float(v, f"{caminho}[{i}]")


class TabelaFalsa:
    def __init__(self, por_pagina=2):
        self.itens, self.por_pagina, self.antes_de_gravar = {}, por_pagina, None

    def get_item(self, Key, ConsistentRead=False):
        item = self.itens.get(Key["pk"])
        return {"Item": copy.deepcopy(item)} if item else {}

    def put_item(self, Item, ConditionExpression=None, ExpressionAttributeValues=None):
        _sem_float(Item)
        if self.antes_de_gravar:
            self.antes_de_gravar(self)
        atual = self.itens.get(Item["pk"])
        if ConditionExpression == "attribute_not_exists(pk)" and atual:
            raise _falha()
        if ConditionExpression == "versao = :v" and (not atual or atual.get("versao") != ExpressionAttributeValues[":v"]):
            raise _falha()
        self.itens[Item["pk"]] = copy.deepcopy(Item)

    def update_item(self, Key, ConditionExpression, UpdateExpression, ExpressionAttributeValues):
        if Key["pk"] not in self.itens:
            raise _falha()
        self.itens[Key["pk"]]["situacao"] = ExpressionAttributeValues[":s"]
        self.itens[Key["pk"]]["atualizado_em"] = ExpressionAttributeValues[":a"]

    def scan(self, ExclusiveStartKey=None):
        chaves = sorted(self.itens)
        inicio = chaves.index(ExclusiveStartKey["pk"]) + 1 if ExclusiveStartKey else 0
        pagina = chaves[inicio:inicio + self.por_pagina]
        resposta = {"Items": [copy.deepcopy(self.itens[k]) for k in pagina]}
        if inicio + self.por_pagina < len(chaves):
            resposta["LastEvaluatedKey"] = {"pk": pagina[-1]}
        return resposta


class S3Falso:
    def __init__(self):
        self.arquivos = {}

    def put_object(self, Bucket, Key, Body, **extra):
        self.arquivos[(Bucket, Key)] = Body

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.arquivos[(Bucket, Key)])}


def imovel(**extra):
    base = {"banco": "CAIXA", "codigo": "8555522716531", "numero_imovel": "855552271653-1",
            "link": "https://cx/8555522716531", "modalidade": "Leilão SFI",
            "data_1_leilao": datetime(2027, 1, 10, 10, 0), "valor_minimo_1": 224000.0,
            "data_2_leilao": datetime(2027, 1, 20, 10, 0), "valor_minimo_2": 180000.0,
            "valor_minimo": None, "data_encerramento": None, "valor_avaliacao": 224000.0,
            "tipo": "apartamento", "endereco": "Av. Jose Leite, 911", "bairro": "Caji", "cidade": "Lauro de Freitas",
            "uf": "BA", "edital": "ED 1/2027", "numero_item": "12", "leiloeiro": "Fulano", "matricula": "999",
            "averbacao_leiloes_negativos": "Não se aplica", "gravame": False, "gravame_texto": None,
            "formas_pagamento": ["Recursos próprios", "FGTS"], "regras_despesas": "Condomínio por conta do comprador"}
    base.update(extra)
    return base


def execucao(id_, quando=AGORA_UTC, **extra):
    base = {"id_execucao": id_, "data_hora": quando, "decisao": "Oportunidade", "roi": 0.7123456789,
            "lance_maximo": 300000.0, "lance_limite_descarte": 340000.0, "liquidez": 450000.0,
            "etapa_avaliada": 1, "valor_mercado": 500000.0, "cidade": "Lauro de Freitas",
            "entrada_usuario": {"descricao": "texto digitado", "quartos": 2},
            "resultado_completo": {"versao": 1, "s3": {"bucket": "b", "chave": f"avaliacoes/{id_}.json.gz"}},
            "_imovel_leilao": imovel()}
    base.update(extra)
    return base


COMPARAVEIS = [{"id_execucao": "e1", "tipo": "construcao", "preco": 300000.0, "area": 60.0, "valor_m2": 5000.0,
                "endereco": "Rua A", "bairro": "Caji", "portal": "vivareal", "link": "https://x", "status_zona": "confirmado",
                "entrou_no_calculo": True}]
PK = banco_aws.chave_imovel("CAIXA", "8555522716531")


def _gravar(tabela, s3, e, comparaveis=COMPARAVEIS):
    return banco_aws.gravar(e, comparaveis, tabela=tabela, s3=s3, agora=AGORA_UTC)


# ---------------------------------------------------------------- gravacao
def test_primeira_gravacao_cria_o_imovel_e_o_registro():
    t, s3 = TabelaFalsa(), S3Falso()
    assert _gravar(t, s3, execucao("e1"))
    item = banco_aws.do_dynamo(t.itens[PK])
    assert item["id"] == "CAIXA-8555522716531" and item["situacao"] == "ativo" and item["versao"] == 1
    assert item["data_1_leilao"] == datetime(2027, 1, 10, 10, 0) and item["valor_minimo_1"] == 224000.0
    assert item["formas_pagamento"] == ["Recursos próprios", "FGTS"]
    assert item["ultima"]["id_execucao"] == "e1" and item["ultima"]["decisao"] == "Oportunidade"
    assert item["ultima"]["etapa_avaliada"] == 1 and abs(item["ultima"]["roi"] - 0.7123456789) < 1e-12
    corpo = s3.arquivos[("scraper-imoveis-data", "avaliacoes/registros/e1.json.gz")]
    registro = json.loads(gzip.decompress(corpo))
    assert "_imovel_leilao" not in registro["execucao"] and registro["execucao"]["id_imovel_leilao"] == item["id"]
    assert registro["execucao"]["entrada_usuario"]["descricao"] == "texto digitado"   # nada e cortado
    assert registro["comparaveis"][0]["preco"] == 300000.0


def test_avaliar_de_novo_nao_apaga_nem_muda_a_situacao():
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("e1"))
    assert banco_aws.marcar_situacao("CAIXA-8555522716531", "vendido", tabela=t)
    novo = imovel(edital=None, matricula=None, valor_minimo_2=170000.0)
    _gravar(t, s3, execucao("e2", AGORA_UTC + timedelta(hours=1), decisao="Descartar", _imovel_leilao=novo))
    item = banco_aws.do_dynamo(t.itens[PK])
    assert item["edital"] == "ED 1/2027" and item["matricula"] == "999"      # vazio nao apaga
    assert item["valor_minimo_2"] == 170000.0 and item["situacao"] == "vendido"
    assert item["ultima"]["id_execucao"] == "e2" and item["versao"] == 2


def test_modalidade_nova_troca_todos_os_campos_da_modalidade():
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("e1"))
    direta = imovel(modalidade="Compra Direta", data_1_leilao=None, valor_minimo_1=None, data_2_leilao=None,
                    valor_minimo_2=None, valor_minimo=150000.0, edital=None, numero_item=None, leiloeiro=None,
                    matricula=None)
    _gravar(t, s3, execucao("e2", AGORA_UTC + timedelta(hours=1), _imovel_leilao=direta))
    item = banco_aws.do_dynamo(t.itens[PK])
    assert item["modalidade"] == "Compra Direta" and item["valor_minimo"] == 150000.0
    for campo in ("data_1_leilao", "valor_minimo_1", "data_2_leilao", "valor_minimo_2", "edital", "numero_item",
                  "leiloeiro"):
        assert item[campo] is None, campo
    assert item["matricula"] == "999"    # fora da modalidade: continua


def test_avaliacao_mais_antiga_nao_vira_a_ultima():
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("nova", AGORA_UTC))
    _gravar(t, s3, execucao("antiga", AGORA_UTC - timedelta(days=3)))
    assert banco_aws.do_dynamo(t.itens[PK])["ultima"]["id_execucao"] == "nova"


def test_duas_gravacoes_ao_mesmo_tempo_nao_se_apagam():
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("e1"))
    vezes = []

    def outra_gravacao(tabela):   # muda o imovel entre a leitura e a gravacao, uma vez
        if not vezes:
            vezes.append(1)
            tabela.itens[PK]["versao"] = tabela.itens[PK]["versao"] + 1
            tabela.itens[PK]["leiloeiro"] = "Outro"
    t.antes_de_gravar = outra_gravacao
    assert _gravar(t, s3, execucao("e2", AGORA_UTC + timedelta(hours=1), _imovel_leilao=imovel(leiloeiro=None)))
    item = banco_aws.do_dynamo(t.itens[PK])
    assert item["leiloeiro"] == "Outro" and item["ultima"]["id_execucao"] == "e2" and item["versao"] == 3


def test_falha_na_gravacao_vira_false_sem_quebrar():
    class S3Quebrado(S3Falso):
        def put_object(self, **k):
            raise ConnectionError("fora do ar")
    assert banco_aws.gravar(execucao("e1"), [], tabela=TabelaFalsa(), s3=S3Quebrado()) is False


def test_avaliacao_sem_imovel_de_leilao_grava_so_o_registro():
    t, s3 = TabelaFalsa(), S3Falso()
    assert _gravar(t, s3, execucao("e1", _imovel_leilao=None))
    assert t.itens == {} and ("scraper-imoveis-data", "avaliacoes/registros/e1.json.gz") in s3.arquivos


# ---------------------------------------------------------------- lista (views)
def _linha(**i):
    base = banco_aws.do_dynamo(banco_aws.para_dynamo({"id": "CAIXA-1", "situacao": "ativo", **imovel(), **i}))
    return banco_aws.linha_da_view(base, AGORA)


def test_etapa_e_encerramento_como_a_view():
    l = _linha()
    assert (l["etapa_atual"], l["valor_minimo_atual"], l["encerramento"]) == (1, 224000.0, datetime(2027, 1, 10, 10))
    assert l["ativo"] and not l["encerrado"]
    l = _linha(data_1_leilao=datetime(2026, 12, 30, 10))
    assert (l["etapa_atual"], l["valor_minimo_atual"], l["encerramento"]) == (2, 180000.0, datetime(2027, 1, 20, 10))
    l = _linha(data_1_leilao=datetime(2026, 12, 20), data_2_leilao=datetime(2026, 12, 30))
    assert l["etapa_atual"] == 2 and l["encerrado"] and not l["ativo"]
    l = _linha(data_1_leilao=None, data_2_leilao=None, valor_minimo_1=None)
    assert l["etapa_atual"] == 2 and l["encerramento"] is None and l["ativo"]
    l = _linha(data_1_leilao=None, data_2_leilao=None)
    assert l["etapa_atual"] == 1
    l = _linha(data_1_leilao=datetime(2026, 12, 20), data_2_leilao=None)
    assert l["etapa_atual"] == 1 and l["encerrado"]
    l = _linha(modalidade="Licitação Aberta", valor_minimo=99000.0, data_encerramento=datetime(2027, 1, 5, 10))
    assert (l["etapa_atual"], l["valor_minimo_atual"], l["encerramento"], l["ativo"]) == \
        (None, 99000.0, datetime(2027, 1, 5, 10), True)
    l = _linha(modalidade="Compra Direta", valor_minimo=50000.0)
    assert l["encerramento"] is None and l["ativo"]
    assert not _linha(situacao="vendido")["ativo"]


def test_etapa_mudou_e_a_ultima_avaliacao():
    ultima = {"id_execucao": "e1", "data_hora": AGORA_UTC.isoformat(), "decisao": "Oportunidade", "roi": 0.5,
              "lance_maximo": 1.0, "lance_limite_descarte": 2.0, "liquidez": 3.0, "etapa_avaliada": 1}
    l = _linha(ultima=ultima, data_1_leilao=datetime(2026, 12, 30, 10))
    assert l["etapa_mudou"] and l["ultima_execucao"] == "e1" and l["avaliado_em"] == AGORA_UTC
    assert not _linha(ultima=ultima)["etapa_mudou"]
    assert not _linha()["etapa_mudou"] and _linha()["ultima_execucao"] is None


def test_listar_filtra_ordena_e_le_todas_as_paginas():
    t = TabelaFalsa(por_pagina=2)
    casos = {"a": dict(data_1_leilao=datetime(2027, 1, 15)), "b": dict(data_1_leilao=datetime(2027, 1, 3)),
             "c": dict(modalidade="Compra Direta", valor_minimo=1.0), "d": dict(situacao="vendido"),
             "e": dict(data_1_leilao=datetime(2026, 12, 1), data_2_leilao=datetime(2026, 12, 2))}
    for codigo, extra in casos.items():
        item = {**imovel(codigo=codigo), "situacao": "ativo", **extra,
                "pk": banco_aws.chave_imovel("CAIXA", codigo), "id": f"CAIXA-{codigo}", "versao": 1}
        t.itens[item["pk"]] = banco_aws.para_dynamo(item)
    ativos = banco_aws.listar(tabela=t, agora=AGORA)
    assert [l["codigo"] for l in ativos] == ["b", "a", "c"]
    todos = banco_aws.listar(True, tabela=t, agora=AGORA)
    assert [l["codigo"] for l in todos][:3] == ["b", "a", "c"] and set(l["codigo"] for l in todos[3:]) == {"d", "e"}
    # A lista preparada da pagina funciona com essas linhas.
    assert leiloes_ativos.preparar_linha(ativos[0])["etapa"] == 1


def test_marcar_situacao():
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("e1"))
    assert banco_aws.marcar_situacao("CAIXA-8555522716531", "retirado", tabela=t)
    assert t.itens[PK]["situacao"] == "retirado"
    assert banco_aws.marcar_situacao("CAIXA-000", "vendido", tabela=t) is False
    try:
        banco_aws.marcar_situacao("CAIXA-8555522716531", "qualquer", tabela=t)
        assert False, "aceitou situacao invalida"
    except ValueError:
        pass


# ---------------------------------------------------------------- interruptor e avaliacao completa
def _com_aws(t, s3):
    originais = (banco_aws._tabela, banco_aws._s3, resultado_s3._cliente)
    banco_aws._tabela, banco_aws._s3, resultado_s3._cliente = (lambda: t), (lambda: s3), (lambda: s3)
    os.environ["BANCO"] = "aws"
    return lambda: (setattr(banco_aws, "_tabela", originais[0]), setattr(banco_aws, "_s3", originais[1]),
                    setattr(resultado_s3, "_cliente", originais[2]), os.environ.pop("BANCO", None))


def test_interruptor_manda_tudo_para_a_aws():
    t, s3 = TabelaFalsa(), S3Falso()
    restaurar = _com_aws(t, s3)
    try:
        url = services.banco.obter_database_url()
        assert url == banco_aws.URL_AWS
        assert services.banco.gravar_execucao(execucao("e1"), COMPARAVEIS, url) is True
        assert [l["id"] for l in leiloes_ativos.listar_leiloes(url, True)] == ["CAIXA-8555522716531"]
        assert leiloes_ativos.marcar_situacao(url, "CAIXA-8555522716531", "suspenso")
    finally:
        restaurar()
    assert services.banco.obter_database_url() != banco_aws.URL_AWS   # sem BANCO=aws, volta ao Neon


def test_avaliacao_completa_le_registro_e_resultado_do_s3():
    t, s3 = TabelaFalsa(), S3Falso()
    completo = {"versao": 1, "resultado": {"preco_estimado": {"status_avaliacao": "ok", "avaliacao_confiavel": True,
                                                              "avaliacao_planilha": {"valor_liquidez": 450000.0}}},
                "tela": {"cidade": "Lauro de Freitas"}}
    restaurar = _com_aws(t, s3)
    try:
        ref = resultado_s3.guardar("e1", completo)
        services.banco.gravar_execucao(execucao("e1", resultado_completo=ref), COMPARAVEIS, banco_aws.URL_AWS)
        dados = detalhe_leilao.carregar_detalhe(banco_aws.URL_AWS, "e1", "CAIXA-8555522716531")
    finally:
        restaurar()
    assert dados["execucao"]["resultado_completo"] == completo
    assert dados["execucao"]["data_hora"] == AGORA_UTC and dados["comparaveis"][0]["portal"] == "vivareal"
    assert dados["imovel"]["data_1_leilao"] == datetime(2027, 1, 10, 10) and "ultima" not in dados["imovel"]
    detalhe = detalhe_leilao.montar_detalhe(dados, AGORA)
    assert detalhe["tela"] == {"cidade": "Lauro de Freitas"} and detalhe["leilao"]["etapa"] == 1


def test_avaliacao_que_nao_existe_devolve_vazio():
    dados = banco_aws.carregar_detalhe("nao-existe", None, tabela=TabelaFalsa(), s3=S3Falso())
    assert dados == {"execucao": None, "imovel": None, "comparaveis": []}
    assert detalhe_leilao.montar_detalhe(dados) is None


def test_pagina_leiloes_ativos_com_banco_aws():
    from streamlit.testing.v1 import AppTest
    import streamlit as st
    t, s3 = TabelaFalsa(), S3Falso()
    _gravar(t, s3, execucao("e1", _imovel_leilao=imovel(data_1_leilao=datetime.now() + timedelta(days=5),
                                                        data_2_leilao=datetime.now() + timedelta(days=15))))
    restaurar = _com_aws(t, s3)
    st.cache_data.clear()
    try:
        at = AppTest.from_file("app/paginas/leiloes_ativos.py", default_timeout=60).run()
        assert not at.exception, [e.value for e in at.exception]
        texto = " ".join(e.proto.body for e in at.get("html"))
        assert "Lauro de Freitas" in texto and "Oportunidade" in texto
        at.selectbox(key="situacao_CAIXA-8555522716531").set_value("vendido").run()
        at.button(key="salvar_CAIXA-8555522716531").click().run()
        assert t.itens[PK]["situacao"] == "vendido"
    finally:
        restaurar()


if __name__ == "__main__":
    testes = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    falhas = 0
    for nome, fn in testes:
        try:
            fn()
            print(f"OK    {nome}")
        except AssertionError as e:
            falhas += 1
            print(f"FALHA {nome}: {e}")
        except Exception as e:
            falhas += 1
            print(f"ERRO  {nome}: {type(e).__name__}: {e}")
    print(f"\n{len(testes) - falhas}/{len(testes)} testes passaram")
    sys.exit(1 if falhas else 0)
