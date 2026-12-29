"""
Resultado completo no S3 (services/resultado_s3.py), a gravacao em segundo plano
(services/banco.py) e a leitura na avaliacao completa (services/detalhe_leilao.py).
Sem rede: S3 e banco simulados.

    .venv/Scripts/python.exe -m tests.test_resultado_s3
"""
import gzip
import io
import json
import logging
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, ".")
logging.disable(logging.CRITICAL)

from services import banco, detalhe_leilao, resultado_s3

COMPLETO = {"versao": 1, "resultado": {"preco_estimado": {"status_avaliacao": "ok"}, "texto": "ação"},
            "tela": {"cidade": "Goiânia"}}


class S3Falso:
    def __init__(self, erro=None):
        self.arquivos, self.erro = {}, erro

    def put_object(self, Bucket, Key, Body, **extra):
        if self.erro:
            raise self.erro
        self.arquivos[(Bucket, Key)] = (Body, extra)

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.arquivos[(Bucket, Key)][0])}


def test_guarda_compactado_e_le_de_volta():
    s3 = S3Falso()
    ref = resultado_s3.guardar("abc-123", COMPLETO, s3)
    assert ref["versao"] == 1 and ref["s3"]["chave"] == "avaliacoes/abc-123.json.gz"
    assert ref["s3"]["bucket"] == "scraper-imoveis-data" and "resultado" not in ref
    corpo, extra = s3.arquivos[("scraper-imoveis-data", "avaliacoes/abc-123.json.gz")]
    assert json.loads(gzip.decompress(corpo)) == COMPLETO and extra["ContentEncoding"] == "gzip"
    assert ref["s3"]["bytes"] == len(corpo)
    assert resultado_s3.eh_referencia(ref) and not resultado_s3.eh_referencia(COMPLETO)
    assert resultado_s3.ler(ref, s3) == COMPLETO


def test_troca_pela_referencia_sem_mexer_na_original():
    s3 = S3Falso()
    execucao = {"id_execucao": "e1", "valor_mercado": 1.0, "resultado_completo": COMPLETO}
    nova = resultado_s3.trocar_por_referencia(execucao, s3)
    assert resultado_s3.eh_referencia(nova["resultado_completo"]) and nova["valor_mercado"] == 1.0
    assert execucao["resultado_completo"] is COMPLETO   # a da sessao continua igual


def test_falha_no_s3_deixa_tudo_no_neon_como_antes():
    execucao = {"id_execucao": "e1", "resultado_completo": COMPLETO}
    assert resultado_s3.trocar_por_referencia(execucao, S3Falso(erro=ConnectionError("fora do ar"))) is execucao


def test_desligado_sem_resultado_ou_ja_referencia_nao_envia():
    s3 = S3Falso()
    os.environ["RESULTADO_NO_S3"] = "0"
    try:
        e = {"id_execucao": "e1", "resultado_completo": COMPLETO}
        assert resultado_s3.trocar_por_referencia(e, s3) is e
    finally:
        os.environ.pop("RESULTADO_NO_S3")
    for completo in (None, {"versao": 1, "s3": {"bucket": "b", "chave": "k"}}):
        e = {"id_execucao": "e1", "resultado_completo": completo}
        assert resultado_s3.trocar_por_referencia(e, s3) is e
    assert s3.arquivos == {}


def test_gravacao_em_segundo_plano_manda_a_referencia_para_o_banco():
    s3 = S3Falso()
    gravados = []
    originais = (banco.gravar_execucao, banco.obter_database_url, resultado_s3._cliente)
    banco.gravar_execucao = lambda e, c, url: gravados.append((e, c, url)) or True
    banco.obter_database_url = lambda: "postgresql://falso"
    resultado_s3._cliente = lambda: s3
    try:
        execucao = {"id_execucao": "e9", "resultado_completo": COMPLETO}
        banco.gravar_em_segundo_plano(execucao, [{"preco": 1}]).join(10)
    finally:
        banco.gravar_execucao, banco.obter_database_url, resultado_s3._cliente = originais
    (e, comparaveis, url), = gravados
    assert e["resultado_completo"]["s3"]["chave"] == "avaliacoes/e9.json.gz" and comparaveis == [{"preco": 1}]
    assert ("scraper-imoveis-data", "avaliacoes/e9.json.gz") in s3.arquivos


def test_sem_banco_nao_envia_ao_s3():
    s3 = S3Falso()
    originais = (banco.obter_database_url, resultado_s3._cliente)
    banco.obter_database_url = lambda: ""
    resultado_s3._cliente = lambda: s3
    try:
        banco.gravar_em_segundo_plano({"id_execucao": "e1", "resultado_completo": COMPLETO}, []).join(10)
    finally:
        banco.obter_database_url, resultado_s3._cliente = originais
    assert s3.arquivos == {}


class _Cursor:
    def __init__(self, tabelas):
        self.tabelas, self.ultima, self.description = tabelas, None, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        for nome, linhas in self.tabelas.items():
            if f"FROM {nome}" in sql:
                self.ultima = linhas
                self.description = [SimpleNamespace(name=c) for c in (linhas[0] if linhas else {"id": 0})]
                return
        self.ultima = None

    def fetchone(self):
        return tuple(self.ultima[0].values()) if self.ultima else None

    def fetchall(self):
        return [tuple(l.values()) for l in self.ultima or []]


class _Conexao(_Cursor):
    def cursor(self):
        return _Cursor(self.tabelas)


def _carregar(execucao, s3):
    originais = (detalhe_leilao._conectar, resultado_s3._cliente)
    detalhe_leilao._conectar = lambda url: _Conexao({"execucoes": [execucao], "imoveis_leilao": [],
                                                     "comparaveis": []})
    resultado_s3._cliente = lambda: s3
    try:
        return detalhe_leilao.carregar_detalhe("postgresql://falso", execucao["id_execucao"], None)
    finally:
        detalhe_leilao._conectar, resultado_s3._cliente = originais


def test_avaliacao_completa_le_do_s3_e_as_antigas_do_banco():
    s3 = S3Falso()
    ref = resultado_s3.guardar("e5", COMPLETO, s3)
    novo = _carregar({"id_execucao": "e5", "resultado_completo": ref}, s3)
    assert novo["execucao"]["resultado_completo"] == COMPLETO
    antigo = _carregar({"id_execucao": "e4", "resultado_completo": COMPLETO}, S3Falso())
    assert antigo["execucao"]["resultado_completo"] == COMPLETO
    # A tela fica igual nos dois casos.
    assert detalhe_leilao.montar_detalhe(novo)["resultado"]["texto"] == "ação"
    assert detalhe_leilao.montar_detalhe(novo)["tela"] == detalhe_leilao.montar_detalhe(antigo)["tela"]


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
