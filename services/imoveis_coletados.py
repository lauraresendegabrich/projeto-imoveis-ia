"""
Todos os imoveis coletados (CAIXA e leiloeiros) para a pagina "Todos os imoveis".

Le o arquivo unico que o scraper-imoveis monta depois de cada coleta
(`python main.py --montar-interface --gravar`): S3 `interface/imoveis.parquet`, um
imovel por linha, com os repetidos entre sites ja juntos (coluna `tambem_em`).
So leitura: nada aqui grava no S3 nem no banco.

Aqui ficam a leitura, os filtros, a ordem e a ligacao com os imoveis ja avaliados
(vw_leiloes no Neon) pelo numero da CAIXA ou pelo link. As contas da avaliacao
continuam em services/leilao.py e services/leiloes_ativos.py.

Teste e uso local: IMOVEIS_INTERFACE_ARQUIVO=<caminho do parquet> le o arquivo do
disco em vez do S3.
"""
from __future__ import annotations

import io
import json
import os
import re
from datetime import datetime, timedelta

import pandas as pd
from dotenv import load_dotenv

load_dotenv()

BUCKET_PADRAO = "scraper-imoveis-data"
CHAVE_S3 = "interface/imoveis.parquet"
FUSO = "America/Sao_Paulo"

ORDENS = ["Encerra antes", "Maior desconto", "Menor valor", "Maior valor"]
TIPOS = {"apartamento": "Apartamento", "casa": "Casa", "terreno": "Terreno", "comercial": "Comercial",
         "rural": "Rural", "garagem": "Garagem", "outro": "Outro"}
SEM_TIPO = "Sem tipo"


def ler_arquivo() -> pd.DataFrame:
    """O arquivo da interface, do disco (IMOVEIS_INTERFACE_ARQUIVO) ou do S3, ja preparado."""
    local = os.getenv("IMOVEIS_INTERFACE_ARQUIVO", "").strip()
    if local:
        return preparar(pd.read_parquet(local))
    import boto3
    s3 = boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-2"))
    objeto = s3.get_object(Bucket=os.getenv("S3_BUCKET_IMOVEIS", BUCKET_PADRAO), Key=CHAVE_S3)
    return preparar(pd.read_parquet(io.BytesIO(objeto["Body"].read())))


# --- Preparo -----------------------------------------------------------------------

def _data(valor):
    """Texto ISO (com ou sem fuso, os sites misturam) -> datetime de Brasilia sem fuso."""
    if valor is None or (not isinstance(valor, str) and pd.isna(valor)) or valor == "":
        return None
    try:
        t = pd.Timestamp(valor)
    except (ValueError, TypeError):
        return None
    if pd.isna(t):
        return None
    return (t.tz_convert(FUSO).tz_localize(None) if t.tzinfo else t).to_pydatetime()


def chave_caixa(numero) -> str | None:
    """So os digitos, sem zeros a esquerda: "855552271653-1" e "8555522716531" batem."""
    if numero is None or numero is pd.NA or (isinstance(numero, float) and pd.isna(numero)):
        return None
    digitos = re.sub(r"\D", "", str(numero)).lstrip("0")
    return digitos or None


def preparar(df: pd.DataFrame, agora: datetime | None = None) -> pd.DataFrame:
    """
    Colunas que a pagina usa a mais:
    - `proxima_data`: a primeira data (1o leilao, 2o leilao ou encerramento) que ainda
      nao passou; sem nenhuma futura, a ultima (o card mostra "encerrado").
    - `chave_caixa`, `busca` (texto em minusculas para a busca) e `tipo_rotulo`.
    """
    agora = agora or datetime.now()
    df = df.copy()
    datas = df[["data_1", "data_2", "data_encerramento"]].map(_data)

    def proxima(linha):
        validas = sorted(d for d in linha if d is not None and not pd.isna(d))
        futuras = [d for d in validas if d >= agora]
        return futuras[0] if futuras else (validas[-1] if validas else None)

    df["proxima_data"] = pd.to_datetime(datas.apply(proxima, axis=1), errors="coerce")
    df = etapa_de_hoje(df, datas, agora)
    df["chave_caixa"] = df["numero_imovel_caixa"].astype(object).map(chave_caixa).astype(object)
    df["tipo_rotulo"] = df["tipo"].map(lambda t: TIPOS.get(t, SEM_TIPO) if isinstance(t, str) else SEM_TIPO)
    texto = df[["cidade", "bairro", "endereco", "uf", "titulo", "numero_imovel_caixa", "site", "cep"]]
    df["busca"] = texto.fillna("").astype(str).agg(" ".join, axis=1).str.lower()
    return df


def etapa_de_hoje(df: pd.DataFrame, datas: pd.DataFrame, agora: datetime) -> pd.DataFrame:
    """
    A etapa e o valor minimo de HOJE, pelas datas: o arquivo guarda a etapa do dia da
    coleta, e o 1o leilao pode ter passado desde entao. Com o 1o leilao passado e o 2o
    por vir, vale o 2o (o valor minimo do 2o e o desconto refeito). Sem as duas datas,
    fica o que o site informou.
    """
    df = df.copy()
    for coluna in ("valor_minimo_2", "valor_minimo_atual", "valor_avaliacao", "desconto_pct"):
        df[coluna] = pd.to_numeric(df[coluna], errors="coerce").astype("float64")
    d1 = pd.to_datetime(datas["data_1"], errors="coerce")
    d2 = pd.to_datetime(datas["data_2"], errors="coerce")
    passou_1 = d1.notna() & (d1 < agora)
    vem_2 = d2.notna() & (d2 >= agora)
    segunda = passou_1 & vem_2
    df["praca_atual"] = df["praca_atual"].astype("Int64")
    df.loc[segunda, "praca_atual"] = 2
    df.loc[d1.notna() & (d1 >= agora), "praca_atual"] = 1
    troca = segunda & (df["valor_minimo_2"] > 0)
    if troca.any():
        df["valor_minimo_atual"] = df["valor_minimo_atual"].mask(troca, df["valor_minimo_2"])
        com_avaliacao = troca & (df["valor_avaliacao"] > 0)
        novo = ((1 - df["valor_minimo_atual"] / df["valor_avaliacao"]) * 100).round(1)
        df["desconto_pct"] = df["desconto_pct"].mask(com_avaliacao, novo)
    return df


# --- Ligacao com as avaliacoes -----------------------------------------------------

def outros_anuncios(valor) -> list[dict]:
    """A lista "tambem anunciado em" ({site, url}) guardada como JSON."""
    if not isinstance(valor, str) or not valor:
        return []
    try:
        lista = json.loads(valor)
    except ValueError:
        return []
    return [x for x in lista if isinstance(x, dict) and x.get("url")]


def ligar_avaliacoes(df: pd.DataFrame, avaliados: list[dict]) -> dict[str, dict]:
    """
    id do imovel coletado -> linha de vw_leiloes ja preparada (preparar_linha), para os
    imoveis que ja tem avaliacao. Liga pelo numero da CAIXA e, nos de leiloeiro, pelo
    link do lote (o do proprio card ou um dos "tambem anunciado em").
    """
    por_numero, por_link = {}, {}
    for linha in avaliados:
        if not linha.get("ultima_execucao"):
            continue
        for numero in (linha.get("codigo"), linha.get("numero_imovel")):
            chave = chave_caixa(numero)
            if chave:
                por_numero.setdefault(chave, linha)
        if isinstance(linha.get("link"), str) and linha["link"]:
            por_link.setdefault(_link(linha["link"]), linha)
    if not por_numero and not por_link:
        return {}
    ligados = {}
    for id_, numero, url, outros in zip(df["id"], df["chave_caixa"], df["url"], df["tambem_em"]):
        # Vazio pode vir como None, NaN ou pd.NA (depende da versao do pandas): so texto vale.
        achado = por_numero.get(numero) if isinstance(numero, str) and numero else None
        if achado is None and por_link:
            for link in [url] + [x["url"] for x in outros_anuncios(outros)]:
                achado = por_link.get(_link(link)) if isinstance(link, str) and link else None
                if achado:
                    break
        if achado:
            ligados[id_] = achado
    return ligados


def _link(url: str) -> str:
    return re.sub(r"^https?://(www\.)?", "", str(url).strip().rstrip("/").lower())


# --- Filtros e ordem ---------------------------------------------------------------

def filtrar(df: pd.DataFrame, busca: str = "", fontes=None, tipos=None, ufs=None, cidades=None, modalidades=None,
            valor_min: float | None = None, valor_max: float | None = None, desconto_min: float | None = None,
            financiamento: bool = False, fgts: bool = False, desocupado: bool = False,
            dias: int | None = None, ids: set | None = None, agora: datetime | None = None) -> pd.DataFrame:
    """Lista vazia, None, 0 ou False = sem aquele filtro. `ids`: so esses (ex.: ja avaliados)."""
    m = pd.Series(True, index=df.index)
    texto = (busca or "").strip().lower()
    if texto:
        for palavra in texto.split():
            m &= df["busca"].str.contains(palavra, regex=False)
    for coluna, aceitos in (("fonte", fontes), ("tipo_rotulo", tipos), ("uf", ufs),
                            ("modalidade_padronizada", modalidades)):
        if aceitos:
            m &= df[coluna].isin(aceitos)
    if cidades:
        m &= df["cidade"].fillna("").str.upper().isin([c.upper() for c in cidades])
    if valor_min:
        m &= df["valor_minimo_atual"] >= valor_min
    if valor_max:
        m &= df["valor_minimo_atual"] <= valor_max
    if desconto_min:
        m &= df["desconto_pct"] >= desconto_min
    if financiamento:
        m &= df["aceita_financiamento"].fillna(False).astype(bool)
    if fgts:
        m &= df["aceita_fgts"].fillna(False).astype(bool)
    if desocupado:
        m &= df["ocupacao"] == "Desocupado"
    if dias:
        agora = agora or datetime.now()
        m &= (df["proxima_data"] >= agora) & (df["proxima_data"] <= agora + timedelta(days=dias))
    if ids is not None:
        m &= df["id"].isin(ids)
    return df[m]


def ordenar(df: pd.DataFrame, ordem: str, agora: datetime | None = None) -> pd.DataFrame:
    """
    "Encerra antes": os que ainda tem data futura, do mais proximo ao mais distante;
    depois os sem data (venda direta) e por ultimo os de data ja passada.
    """
    if ordem == "Maior desconto":
        return df.sort_values("desconto_pct", ascending=False, na_position="last", kind="stable")
    if ordem == "Menor valor":
        return df.sort_values("valor_minimo_atual", ascending=True, na_position="last", kind="stable")
    if ordem == "Maior valor":
        return df.sort_values("valor_minimo_atual", ascending=False, na_position="last", kind="stable")
    agora = agora or datetime.now()
    grupo = df["proxima_data"].map(lambda d: 1 if pd.isna(d) else (0 if d >= agora else 2))
    return df.assign(_g=grupo).sort_values(["_g", "proxima_data"], kind="stable").drop(columns="_g")


def pagina(df: pd.DataFrame, numero: int, por_pagina: int) -> tuple[pd.DataFrame, int, int]:
    """(linhas da pagina, pagina corrigida para 1..total, total de paginas)."""
    total = max(1, -(-len(df) // por_pagina))
    numero = min(max(1, int(numero or 1)), total)
    inicio = (numero - 1) * por_pagina
    return df.iloc[inicio:inicio + por_pagina], numero, total


def fotos(valor, maximo: int | None = None) -> list[str]:
    """Links das fotos (separados por " | ")."""
    lista = [f.strip() for f in str(valor or "").split("|") if f.strip().startswith("http")]
    return lista[:maximo] if maximo else lista
