"""
Pagina "Todos os imoveis" (app/paginas/todos_imoveis.py) e services/imoveis_coletados.py.
Sem rede: o arquivo dos imoveis e inventado (gravado num parquet temporario) e o banco
e simulado. Nenhum teste le o S3 ou o Neon.

    .venv/Scripts/python.exe -m tests.test_todos_imoveis
"""
import json
import logging
import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)

import pandas as pd
import streamlit as st
from streamlit.testing.v1 import AppTest

import services.banco
from services import imoveis_coletados as ic
from services import leiloes_ativos

PAGINA = "app/paginas/todos_imoveis.py"
AGORA = datetime(2026, 12, 29, 12, 0)


def imovel(id_, **extra):
    """Linha do arquivo interface/imoveis.parquet (as colunas que a pagina usa)."""
    base = {
        "id": id_, "fonte": "CAIXA", "site": "CAIXA", "url": f"https://cx/{id_}", "numero_imovel_caixa": None,
        "tipo": "apartamento", "titulo": "Apartamento", "uf": "MG", "cidade": "UBERLANDIA", "bairro": "CENTRO",
        "endereco": "RUA A, 1", "cep": "38400000", "modalidade": "Venda Direta Online",
        "modalidade_padronizada": "venda direta", "praca_atual": None, "data_1": None, "data_2": None,
        "data_encerramento": None, "valor_avaliacao": 200000.0, "valor_minimo_1": None, "valor_minimo_2": None,
        "valor_minimo_atual": 100000.0, "desconto_pct": 50.0, "area": 60.0, "area_privativa": 60.0,
        "area_terreno": None, "quartos": 2.0, "vagas": 1.0, "aceita_financiamento": True, "aceita_fgts": True,
        "ocupacao": "Desocupado", "gravame": False, "gravame_texto": None, "debitos_texto": None,
        "condicoes_pagamento": None, "descricao": "Apartamento de 2 quartos.", "fotos": "https://cx/f1.jpg",
        "qtd_fotos": 1, "url_edital": None, "url_matricula": None, "processo": None, "comarca": None,
        "matricula": None, "leiloeiro": None, "tambem_em": "[]", "qtd_anuncios": 1, "data_coleta": "2026-12-18",
    }
    base.update(extra)
    return base


def tabela(linhas) -> pd.DataFrame:
    df = pd.DataFrame(linhas)
    for c in ("aceita_financiamento", "aceita_fgts", "gravame"):
        df[c] = df[c].astype("boolean")
    for c in ("praca_atual", "qtd_fotos", "qtd_anuncios"):
        df[c] = df[c].astype("Int64")
    return df


# ---------------------------------------------------------------- regras
def test_proxima_data_e_a_primeira_que_nao_passou():
    df = ic.preparar(tabela([
        imovel("a", data_1="2026-12-20T10:00:00", data_2="2027-01-05T10:00:00-03:00"),
        imovel("b", data_1="2026-12-01T10:00:00"),
        imovel("c"),
    ]), AGORA)
    assert df.loc[0, "proxima_data"] == pd.Timestamp("2027-01-05 10:00")
    assert df.loc[1, "proxima_data"] == pd.Timestamp("2026-12-01 10:00")   # so passada: mostra a ultima
    assert pd.isna(df.loc[2, "proxima_data"])


def test_etapa_e_valor_minimo_de_hoje():
    # Coletado no 1o leilao; o 1o ja passou e o 2o vem: vale o 2o, com o desconto refeito.
    df = ic.preparar(tabela([
        imovel("a", praca_atual=1, data_1="2026-12-22T14:00:00", data_2="2026-12-30T14:00:00",
               valor_minimo_1=702751.0, valor_minimo_atual=702751.0, valor_minimo_2=601285.0,
               valor_avaliacao=702751.0, desconto_pct=0.0),
        imovel("b", praca_atual=1, data_1="2027-01-10T14:00:00", data_2="2027-01-20T14:00:00",
               valor_minimo_atual=500.0, valor_minimo_2=300.0),
        imovel("c", praca_atual=3),   # sem datas: fica o que o site informou
    ]), AGORA)
    assert list(df["praca_atual"]) == [2, 1, 3]
    assert list(df["valor_minimo_atual"]) == [601285.0, 500.0, 100000.0]
    assert df.loc[0, "desconto_pct"] == 14.4


def test_ordem_encerra_antes_poe_futuras_depois_sem_data_depois_passadas():
    df = ic.preparar(tabela([
        imovel("passada", data_1="2026-12-01T10:00:00"), imovel("sem_data"),
        imovel("longe", data_1="2027-02-01T10:00:00"), imovel("perto", data_1="2026-12-30T10:00:00"),
    ]), AGORA)
    assert list(ic.ordenar(df, "Encerra antes", AGORA)["id"]) == ["perto", "longe", "sem_data", "passada"]
    assert list(ic.ordenar(df.assign(valor_minimo_atual=[3, 1, 2, None]), "Menor valor")["id"])[:3] == \
        ["sem_data", "longe", "passada"]


def test_filtros():
    df = ic.preparar(tabela([
        imovel("a"),
        imovel("b", fonte="Leiloeiro", tipo="casa", uf="SP", cidade="Campinas", aceita_financiamento=False,
               ocupacao="Ocupado", desconto_pct=10.0, valor_minimo_atual=500000.0),
        imovel("c", tipo=None, bairro="Jardim Europa", data_1="2026-12-31T10:00:00"),
    ]), AGORA)
    ids = lambda **k: list(ic.filtrar(df, agora=AGORA, **k)["id"])
    assert ids(fontes=["Leiloeiro"]) == ["b"] and ids(tipos=["Casa"]) == ["b"] and ids(tipos=["Sem tipo"]) == ["c"]
    assert ids(cidades=["CAMPINAS"]) == ["b"] and ids(ufs=["MG"]) == ["a", "c"]
    assert ids(busca="jardim europa") == ["c"] and ids(busca="uberlandia rua") == ["a", "c"]
    assert ids(valor_min=200000) == ["b"] and ids(valor_max=200000) == ["a", "c"] and ids(desconto_min=40) == ["a", "c"]
    assert ids(financiamento=True) == ["a", "c"] and ids(desocupado=True) == ["a", "c"]
    assert ids(dias=7) == ["c"] and ids(ids={"a"}) == ["a"]


def test_pagina_corrige_o_numero():
    df = pd.DataFrame({"id": range(50)})
    linhas, numero, total = ic.pagina(df, 9, 24)
    assert (numero, total, list(linhas["id"])) == (3, 3, [48, 49])
    assert ic.pagina(df.iloc[:0], 2, 24)[1:] == (1, 1)


def test_liga_avaliacao_pelo_numero_da_caixa_e_pelo_link():
    df = ic.preparar(tabela([
        imovel("caixa:8555522716531", numero_imovel_caixa="8555522716531"),
        imovel("lei:x", fonte="Leiloeiro", url="https://site.com/lote/1",
               tambem_em=json.dumps([{"site": "outro.com", "url": "https://www.outro.com/lote/9/"}])),
        imovel("lei:y", fonte="Leiloeiro", url="https://site.com/lote/2"),
        imovel("lei:z", fonte="Leiloeiro", url=None, tambem_em=None),   # link vazio nao quebra a ligacao
    ]), AGORA)
    avaliados = [
        {"id": 1, "codigo": None, "numero_imovel": "855552271653-1", "link": None, "ultima_execucao": "e1"},
        {"id": 2, "codigo": None, "numero_imovel": None, "link": "http://outro.com/lote/9", "ultima_execucao": "e2"},
        {"id": 3, "codigo": None, "numero_imovel": None, "link": "https://site.com/lote/2", "ultima_execucao": None},
    ]
    ligados = ic.ligar_avaliacoes(df, avaliados)
    assert {k: v["id"] for k, v in ligados.items()} == {"caixa:8555522716531": 1, "lei:x": 2}


def test_ligacao_aceita_vazios_do_tipo_texto_do_pandas():
    # Em outras versoes do pandas o vazio de uma coluna de texto vem como pd.NA
    # ("boolean value of NA is ambiguous" num if): nao pode quebrar a ligacao.
    df = ic.preparar(tabela([
        imovel("caixa:8555522716531", numero_imovel_caixa="8555522716531"),
        imovel("lei:z", fonte="Leiloeiro", url="https://site.com/lote/3"),
    ]), AGORA)
    for coluna in ("chave_caixa", "url", "tambem_em", "numero_imovel_caixa"):
        df[coluna] = df[coluna].astype("string")
    assert df["chave_caixa"].isna().sum() == 1 and df.loc[1, "chave_caixa"] is pd.NA
    avaliados = [{"id": 1, "codigo": "8555522716531", "numero_imovel": None, "link": None, "ultima_execucao": "e1"},
                 {"id": 2, "codigo": None, "numero_imovel": None, "link": "https://site.com/lote/3",
                  "ultima_execucao": "e2"}]
    assert {k: v["id"] for k, v in ic.ligar_avaliacoes(df, avaliados).items()} == {"caixa:8555522716531": 1,
                                                                                   "lei:z": 2}
    bruto = tabela([imovel("a", numero_imovel_caixa=None)]).astype({"numero_imovel_caixa": "string"})
    assert ic.preparar(bruto, AGORA).loc[0, "chave_caixa"] is None


def test_fotos_e_outros_anuncios():
    assert ic.fotos("https://a/1.jpg | https://a/2.jpg | lixo", 1) == ["https://a/1.jpg"]
    assert ic.outros_anuncios("nao e json") == [] and ic.outros_anuncios(None) == []


# ---------------------------------------------------------------- pagina
def _pagina(linhas, avaliados=None, url=""):
    st.cache_data.clear()
    pasta = tempfile.mkdtemp()
    arquivo = str(Path(pasta) / "imoveis.parquet")
    tabela(linhas).to_parquet(arquivo, index=False)
    os.environ["IMOVEIS_INTERFACE_ARQUIVO"] = arquivo
    original_url, original_listar = services.banco.obter_database_url, leiloes_ativos.listar_leiloes
    services.banco.obter_database_url = lambda: url
    leiloes_ativos.listar_leiloes = lambda u, incluir_inativos=False: list(avaliados or [])
    at = AppTest.from_file(PAGINA, default_timeout=60)
    at._restaurar = lambda: (setattr(services.banco, "obter_database_url", original_url),
                             setattr(leiloes_ativos, "listar_leiloes", original_listar),
                             os.environ.pop("IMOVEIS_INTERFACE_ARQUIVO", None))
    return at


def _html(at) -> str:
    return " ".join([e.proto.body for e in at.get("html")] + [m.value for m in at.markdown])


def _cards(at) -> int:
    return sum('class="vt-capa"' in e.proto.body for e in at.get("html"))


def test_pagina_mostra_24_por_vez_e_troca_de_pagina():
    at = _pagina([imovel(f"caixa:{i}", cidade=f"CIDADE {i:02d}") for i in range(30)])
    try:
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        assert _cards(at) == 24 and "página 1 de 2" in _html(at)
        at.button(key="pagina_proxima").click().run()
        assert _cards(at) == 6 and "página 2 de 2" in _html(at)
        # Filtro novo volta para a pagina 1.
        at.text_input(key="filtro_todos_busca").input("cidade 05").run()
        assert _cards(at) == 1 and "página 1 de 1" in _html(at)
    finally:
        at._restaurar()


def test_card_tem_foto_selos_e_sem_avaliacao():
    at = _pagina([imovel("caixa:1", gravame=True, qtd_anuncios=3)])
    try:
        at.run()
        texto = _html(at)
        assert 'background-image:url(&quot;https://cx/f1.jpg&quot;)' in texto and "-50%" in texto
        for selo in ("Financiamento", "FGTS", "Desocupado", "Penhora/gravame", "Em 3 sites", "Ainda não avaliado"):
            assert selo in texto, selo
        assert [b.label for b in at.button if b.label == "Ver avaliação completa"] == []
    finally:
        at._restaurar()


def test_imovel_avaliado_mostra_a_resposta_e_o_botao():
    avaliado = {"id": 7, "banco": "CAIXA", "codigo": "8555522716531", "numero_imovel": "855552271653-1",
                "link": None, "ultima_execucao": "abc", "decisao": "Oportunidade", "lance_maximo": 300000.0,
                "liquidez": 450000.0, "valor_minimo_atual": 224000.0, "etapa_atual": 1, "etapa_mudou": False,
                "encerrado": False, "valor_minimo_2": None, "ativo": True}
    at = _pagina([imovel("caixa:8555522716531", numero_imovel_caixa="8555522716531"), imovel("caixa:2")],
                 avaliados=[avaliado], url="postgresql://falso")
    try:
        at.run()
        assert not at.exception, [e.value for e in at.exception]
        texto = _html(at)
        assert "Oportunidade" in texto and "ROI" in texto and "Ainda não avaliado" in texto
        assert [b.label for b in at.button].count("Ver avaliação completa") == 1
        assert "**1** · Já avaliados" in [b.label for b in at.button]
    finally:
        at._restaurar()


def test_simular_preenche_a_calculadora():
    at = _pagina([imovel("caixa:1")])
    try:
        at.run()
        [b for b in at.button if b.label == "Simular"][0].click().run()
        assert at.session_state["calc_arrematacao"] == 100000.0
        assert at.session_state["aba_lateral_todos"] == "Calculadora"
    finally:
        at._restaurar()


def test_detalhes_mostram_tudo_e_voltam():
    outros = json.dumps([{"site": "outro.com", "url": "https://outro.com/lote/9"}])
    at = _pagina([imovel("caixa:1", tambem_em=outros, qtd_anuncios=2, url_edital="https://cx/edital.pdf",
                         processo="0001234-56.2026", fotos="https://cx/f1.jpg | https://cx/f2.jpg")])
    try:
        at.run()
        [b for b in at.button if b.label == "Ver detalhes"][0].click().run()
        assert not at.exception, [e.value for e in at.exception]
        texto = _html(at)
        for trecho in ("Valores e etapas", "0001234-56.2026", "Edital ↗", "Também anunciado em (1)", "outro.com",
                       "Apartamento de 2 quartos.", "https://cx/f2.jpg", "Simular investimento"):
            assert trecho in texto, trecho
        assert at.session_state["calc_arrematacao"] == 100000.0
        at.button[0].click().run()   # "← Voltar à lista"
        assert _cards(at) == 1
    finally:
        at._restaurar()


def test_sem_arquivo_mostra_erro_sem_quebrar():
    at = _pagina([imovel("caixa:1")])
    os.environ["IMOVEIS_INTERFACE_ARQUIVO"] = str(Path(tempfile.mkdtemp()) / "nao_existe.parquet")
    try:
        at.run()
        assert not at.exception and at.error and "--montar-interface" in at.error[0].value
    finally:
        at._restaurar()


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
