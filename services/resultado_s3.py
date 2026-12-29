"""
Resultado completo de cada avaliacao guardado no S3
==================================================

O resultado dos 5 agentes que a tela "Ver avaliacao completa" usa
(detalhe_leilao.resultado_para_gravar) e grande demais para o Neon gratuito quando
forem milhares de avaliacoes. Ele vai para o S3, compactado:

    s3://<bucket>/avaliacoes/<id_execucao>.json.gz

e a coluna execucoes.resultado_completo, que ja existe, guarda so a referencia:

    {"versao": 1, "s3": {"bucket": ..., "chave": ..., "bytes": ..., "bytes_json": ...}}

Sem coluna nova, sem migracao. Avaliacoes antigas continuam com o resultado inteiro
na coluna e sao lidas como antes. Nada aqui muda conta, decisao ou texto.

Regras:
  - So na gravacao em segundo plano (services/banco.gravar_em_segundo_plano).
  - Se o envio ao S3 falhar, o resultado fica inteiro na coluna, como antes: a
    avaliacao nunca deixa de ser gravada por causa do S3.
  - RESULTADO_NO_S3=0 desliga (tudo volta a ir para o Neon).
  - Bucket: S3_BUCKET_IMOVEIS, ou o mesmo da coleta (scraper-imoveis-data).
"""
from __future__ import annotations

import gzip
import json
import logging
import os

logger = logging.getLogger(__name__)

BUCKET_PADRAO = "scraper-imoveis-data"
PREFIXO = "avaliacoes/"


def ativo() -> bool:
    return os.getenv("RESULTADO_NO_S3", "1").strip().lower() not in ("0", "false", "nao", "não", "")


def bucket() -> str:
    return os.getenv("S3_BUCKET_IMOVEIS", "").strip() or BUCKET_PADRAO


def chave(id_execucao: str) -> str:
    return f"{PREFIXO}{id_execucao}.json.gz"


def _cliente():
    import boto3
    return boto3.client("s3", region_name=os.getenv("AWS_REGION", "us-east-2"))


def eh_referencia(completo) -> bool:
    """True se a coluna guarda so o endereco do arquivo no S3."""
    return isinstance(completo, dict) and isinstance(completo.get("s3"), dict) and "resultado" not in completo


def guardar(id_execucao: str, completo: dict, cliente=None) -> dict:
    """Envia o resultado compactado e devolve a referencia para a coluna. Erro sobe."""
    texto = json.dumps(completo, ensure_ascii=False).encode("utf-8")
    corpo = gzip.compress(texto)
    destino, k = bucket(), chave(id_execucao)
    (cliente or _cliente()).put_object(Bucket=destino, Key=k, Body=corpo, ContentType="application/json",
                                       ContentEncoding="gzip")
    return {"versao": completo.get("versao"),
            "s3": {"bucket": destino, "chave": k, "bytes": len(corpo), "bytes_json": len(texto)}}


def ler(referencia: dict, cliente=None) -> dict:
    """O resultado completo ({versao, resultado, tela}) a partir da referencia. Erro sobe."""
    s3 = referencia["s3"]
    objeto = (cliente or _cliente()).get_object(Bucket=s3["bucket"], Key=s3["chave"])
    corpo = objeto["Body"].read()
    try:
        corpo = gzip.decompress(corpo)
    except OSError:
        pass   # alguns clientes ja devolvem descompactado (ContentEncoding gzip)
    return json.loads(corpo.decode("utf-8"))


def trocar_por_referencia(execucao: dict, cliente=None) -> dict:
    """
    Copia da execucao com o resultado completo no S3 e so a referencia na coluna.
    Desligado, sem resultado ou com falha no S3: a execucao como veio (resultado no Neon).
    """
    completo = execucao.get("resultado_completo")
    if not ativo() or not completo or eh_referencia(completo):
        return execucao
    try:
        referencia = guardar(str(execucao["id_execucao"]), completo, cliente)
    except Exception as exc:
        logger.warning(f"[S3] resultado completo nao enviado ({type(exc).__name__}: {exc}); "
                       "fica no Neon, como antes")
        return execucao
    logger.info(f"[S3] resultado completo em {referencia['s3']['chave']} "
                f"({referencia['s3']['bytes'] // 1024} KB compactado)")
    return {**execucao, "resultado_completo": referencia}
