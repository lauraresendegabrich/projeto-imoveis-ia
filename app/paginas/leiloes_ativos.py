"""
Pagina "Leiloes ativos": imoveis de leilao avaliados (vw_leiloes_ativos), do
encerramento mais proximo ao mais distante, com cronometro, a resposta no valor
minimo da etapa atual e a mudanca manual da situacao (vendido, retirado...).

Visual: cards em grade de 3, atalhos no topo (filtram ao clicar) e o menu lateral com
duas abas, Filtros e Calculadora; o botao "Simular" de um card abre a calculadora ja
preenchida. Os textos e as contas sao os de services/leilao.py: aqui so a aparencia.

"Ver avaliacao completa" (em cada card) troca a lista pela mesma tela de quando a
avaliacao acaba de rodar, com o resultado gravado no banco (services/detalhe_leilao.py).
"""
import sys
from datetime import timedelta, timezone
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.calculadora import mostrar_calculadora, pedir_simulacao, sugestao_da_avaliacao
from app.cronometro import mostrar_cronometro
from app.estilo import cores_decisao, aplicar_estilo, esconder_menu_lateral, esc, html_foto, html_topo_pagina, reais
from app.resultado_tela import fmt_brl, mostrar_avaliacao_leilao, mostrar_resultado
from services import detalhe_leilao, leiloes_ativos
from services.banco import obter_database_url
from services.registro_execucao import ROTULOS_STATUS_ZONA, ROTULOS_TIPO_COMPARAVEL, excel_resultado
from services.leilao import (
    DECISAO_DESCARTAR, DECISAO_MARGEM_APERTADA, DECISAO_OPORTUNIDADE, DECISAO_SEM_ESTIMATIVA, MODALIDADES_CAIXA,
    ORIGEM_CAIXA, SITUACAO_ATIVO, SITUACOES_LEILAO, agora_brasilia, texto_cabecalho, texto_lance_descarte,
    link_caixa, texto_lance_maximo, texto_percentual, titulo_estimativa_2o_leilao,
)

SEM_AVALIACAO = "Sem avaliação"
DECISOES = [DECISAO_OPORTUNIDADE, DECISAO_MARGEM_APERTADA, DECISAO_DESCARTAR, DECISAO_SEM_ESTIMATIVA, SEM_AVALIACAO]
ENCERRA_EM_BREVE_DIAS = 7
CHAVE_DETALHE = "detalhe_leilao"     # {id_execucao, id_imovel} do card aberto
FUSO_BRASILIA = timezone(timedelta(hours=-3))
ABA_FILTROS, ABA_CALCULADORA = "Filtros", "Calculadora"
CHAVE_ABA = "aba_lateral"
CHAVE_ATALHO = "atalho_leiloes"
ORDENS = ["Encerra antes", "Maior ROI", "Maior desconto", "Menor valor"]


def brl(valor) -> str:
    """R$ 1.234.567 (o $ escapado: no markdown do Streamlit vira formula)."""
    return "R\\$ " + f"{float(valor):,.0f}".replace(",", ".")


@st.cache_data(ttl=60, show_spinner=False)
def carregar(database_url: str, incluir_inativos: bool) -> list[dict]:
    return leiloes_ativos.listar_leiloes(database_url, incluir_inativos)


@st.cache_data(ttl=300, show_spinner="Carregando a avaliação...")
def carregar_detalhe(database_url: str, id_execucao: str, id_imovel: int) -> dict:
    return detalhe_leilao.carregar_detalhe(database_url, id_execucao, id_imovel)


def abrir_detalhe(id_execucao: str, id_imovel: int) -> None:
    st.session_state[CHAVE_DETALHE] = {"id_execucao": id_execucao, "id_imovel": id_imovel}


def fechar_detalhe() -> None:
    st.session_state.pop(CHAVE_DETALHE, None)


def simular(sugestao: dict) -> None:
    """Botao "Simular": preenche a calculadora e abre a aba dela no menu lateral."""
    pedir_simulacao(sugestao, True)
    st.session_state[CHAVE_ABA] = ABA_CALCULADORA


def manter_campos_do_menu() -> None:
    """
    O Streamlit apaga o valor de um campo que nao foi desenhado na rodada (a aba do
    menu lateral que esta fechada). Regravar a chave a cada rodada guarda o valor da
    calculadora e dos filtros ao trocar de aba.
    """
    for chave in list(st.session_state.keys()):
        if isinstance(chave, str) and chave.startswith(("calc_", "filtro_")):
            st.session_state[chave] = st.session_state[chave]


def data_brasilia(momento) -> str:
    """dd/mm/aaaa hh:mm no horario de Brasilia (data_hora do banco vem com fuso)."""
    if momento.tzinfo is not None:
        momento = momento.astimezone(FUSO_BRASILIA)
    return momento.strftime("%d/%m/%Y %H:%M")


def mostrar_registro_antigo(detalhe: dict) -> None:
    """
    Avaliacao sem resultado_completo (anterior a migracao 006): o cartao do leilao, os
    valores e os comparaveis gravados, e o Excel.
    """
    import pandas as pd
    execucao = detalhe["execucao"]
    st.info("Esta avaliação foi feita antes de o sistema guardar a tela completa. Abaixo está o que "
            "ficou gravado; para ver os agentes, o laudo e o resto, avalie o imóvel de novo.")
    mostrar_avaliacao_leilao(detalhe["leilao"])
    confiavel = execucao.get("status_agente5") == "ok"
    col_a, col_b, col_c = st.columns(3)
    col_a.metric("💰 Valor Médio Estimado", fmt_brl(execucao.get("valor_mercado")) if confiavel else "—")
    col_b.metric("⚡ Valor de Liquidez (-10%)", fmt_brl(execucao.get("liquidez")) if confiavel else "—")
    col_c.metric("⏱️ Tempo Estimado de Venda", (execucao.get("tempo_venda") or "?") if confiavel else "—")
    comparaveis = sorted(detalhe["comparaveis"], key=lambda c: (not c.get("entrou_no_calculo"), c.get("tipo") or ""))
    if comparaveis:
        st.markdown(f"**🏘️ Anúncios comparáveis gravados ({len(comparaveis)})**")
        st.markdown(pd.DataFrame([{
            "Tipo": ROTULOS_TIPO_COMPARAVEL.get(c.get("tipo"), c.get("tipo")),
            "No cálculo": "Sim" if c.get("entrou_no_calculo") else "Não",
            "Localização": ROTULOS_STATUS_ZONA.get(c.get("status_zona"), c.get("status_zona") or "-"),
            "Preço": fmt_brl(c["preco"]) if c.get("preco") else "-",
            "Área": f"{c['area']:.0f}m²" if c.get("area") else "-",
            "Rua": c.get("endereco") or "-",
            "Bairro": c.get("bairro") or "-",
            "Anúncio": f"[ver]({c['link']})" if c.get("link") else "-",
        } for c in comparaveis]).to_markdown(index=False), unsafe_allow_html=True)
    st.download_button(
        label="📥 Baixar resultado (Excel)",
        data=excel_resultado(execucao, detalhe["comparaveis"]),
        file_name=f"resultado_{execucao.get('cidade') or ''}_{execucao.get('bairro') or ''}.xlsx".replace(" ", "_"),
        mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        use_container_width=True,
    )


def mostrar_detalhe(database_url: str, escolhido: dict) -> None:
    """A avaliacao completa do card aberto, no lugar da lista."""
    st.button("← Voltar aos leilões", on_click=fechar_detalhe)
    # Abre no topo (o clique foi no meio da lista).
    components.html("<script>try{window.parent.document.querySelector('[data-testid=\"stMain\"]')"
                    ".scrollTo(0,0)}catch(e){}</script>", height=0)
    try:
        dados = carregar_detalhe(database_url, escolhido["id_execucao"], escolhido["id_imovel"])
    except Exception as exc:
        st.error(f"Não foi possível ler a avaliação no banco agora ({type(exc).__name__}). Tente de novo em instantes.")
        return
    detalhe = detalhe_leilao.montar_detalhe(dados)
    if detalhe is None:
        st.warning("Avaliação não encontrada no banco.")
        return
    execucao = detalhe["execucao"]
    endereco = ", ".join(x for x in (execucao.get("endereco"), execucao.get("bairro")) if x)
    cidade = "/".join(x for x in (execucao.get("cidade"), execucao.get("uf")) if x)
    with st.container(key="cabecalho_detalhe"):
        st.subheader(" · ".join(x for x in (endereco, cidade) if x) or "Avaliação")
        if execucao.get("data_hora"):
            st.caption(f"Avaliado em {data_brasilia(execucao['data_hora'])}. O cartão do leilão usa a etapa "
                       f"atual; o resto é o resultado do dia da avaliação.")
    col_resultado, col_lateral = st.columns([7, 3], gap="large")
    with col_lateral:
        mostrar_painel_lateral(detalhe, escolhido)
    with col_resultado:
        if detalhe["resultado"] is not None:
            resultado = detalhe["resultado"]
            mostrar_resultado(resultado, resultado.get("imovel_alvo") or {}, detalhe["tela"] or {})
        else:
            mostrar_registro_antigo(detalhe)


def mostrar_painel_lateral(detalhe: dict, escolhido: dict) -> None:
    """
    Coluna da direita da avaliacao completa: o valor minimo da etapa atual, o cronometro,
    o link do site e a calculadora, preenchida com o minimo e a liquidez da avaliacao
    (a mesma sugestao da pagina "Avaliacao de imovel").
    """
    leilao = detalhe.get("leilao")
    imovel = detalhe["execucao"].get("_imovel_leilao") or {}
    url = imovel.get("link") or (link_caixa(imovel.get("numero_imovel"))
                                 if (imovel.get("banco") or ORIGEM_CAIXA) == ORIGEM_CAIXA else None)
    if leilao and leilao.get("valor_minimo"):
        with st.container(key="painel_lance"):
            rotulo = f"Valor mínimo · {leilao['etapa']}º leilão" if leilao.get("etapa") else "Valor mínimo"
            st.html(f'<p class="vt-sub">{esc(texto_cabecalho(leilao))}</p><p class="vt-sub">{rotulo}</p>'
                    f'<div class="vt-valor" style="font-size:30px">{reais(leilao["valor_minimo"])}</div>')
            mostrar_cronometro(leilao)
            if url:
                st.link_button("Ver no site ↗", url, type="primary", width="stretch")
    sugestao = sugestao_da_avaliacao(leilao, escolhido["id_execucao"])
    if sugestao:
        pedir_simulacao(sugestao)
    with st.container(key="painel_calculadora"):
        mostrar_calculadora()


def salvar_situacao(id_imovel: int) -> None:
    """Callback do botao "Salvar": grava a situacao e recarrega a lista."""
    nova = st.session_state[f"situacao_{id_imovel}"]
    try:
        mudou = leiloes_ativos.marcar_situacao(obter_database_url(), id_imovel, nova)
        st.session_state["mensagem_leiloes"] = (
            ("ok", f"Situação alterada para \"{nova}\".") if mudou else ("erro", "Imóvel não encontrado no banco.")
        )
    except Exception as exc:
        st.session_state["mensagem_leiloes"] = ("erro", f"Não foi possível salvar: {type(exc).__name__}.")
    carregar.clear()


# --- Card ---------------------------------------------------------------------------

def desconto(l: dict) -> int | None:
    """Quanto o valor minimo atual esta abaixo da avaliacao, em % (so para o selo)."""
    avaliacao, minimo = l.get("valor_avaliacao"), l.get("valor_minimo_atual")
    if not avaliacao or not minimo:
        return None
    return round((1 - float(minimo) / float(avaliacao)) * 100)


def html_resposta(l: dict) -> str:
    """Caixa colorida com a resposta, o ROI, os textos de lance e o 2o leilao."""
    if not l.get("ultima_execucao"):
        fundo, cor, _ = cores_decisao(SEM_AVALIACAO)
        return (f'<div class="vt-resposta" style="background:{fundo};color:{cor}">'
                f'<span class="vt-dec">{SEM_AVALIACAO}</span><span>Este imóvel ainda não foi avaliado.</span></div>')
    fundo, cor, icone = cores_decisao(l["decisao"])
    partes = []
    roi = f'<span class="vt-roi">ROI {esc(texto_percentual(l["roi"]))}</span>' if l.get("roi") is not None else ""
    partes.append(f'<div class="vt-topo"><span class="vt-dec">{icone} {esc(l["decisao"])}</span>{roi}</div>')
    if l.get("roi") is not None:
        partes.append(f'<span>ROI pagando o valor mínimo de {esc(reais(l["valor_minimo_atual"]))}</span>')
        partes.append(f'<strong>{esc(texto_lance_maximo(l, reais))}</strong>')
        partes.append(f'<span>{esc(texto_lance_descarte(l, reais))}</span>')
    estimativa = l.get("estimativa_2o_leilao")
    if estimativa:
        partes.append(
            f'<span class="vt-sep"><strong>{esc(titulo_estimativa_2o_leilao(estimativa))}</strong><br>'
            f'{esc(estimativa["decisao"])} · ROI pagando o mínimo de {esc(reais(estimativa["valor_minimo"]))}: '
            f'{esc(texto_percentual(estimativa["roi"]))}<br>{esc(texto_lance_maximo(estimativa, reais))}<br>'
            f'{esc(texto_lance_descarte(estimativa, reais))}</span>')
    if l.get("recalculado"):
        partes.append(f'<span>⚠️ Avaliado no {l["etapa_avaliada"]}º leilão: a resposta foi refeita com o valor '
                      f'do {l["etapa"]}º leilão (mesma liquidez).</span>')
    if l.get("avaliado_em"):
        partes.append(f'<span style="opacity:.85">Avaliado em {l["avaliado_em"].strftime("%d/%m/%Y")}</span>')
    return f'<div class="vt-resposta" style="background:{fundo};color:{cor}">{"".join(partes)}</div>'


def html_cabecalho(l: dict, url: str | None) -> str:
    """Tipo, endereco, cidade, origem, numero e o link do site."""
    endereco = ", ".join(x for x in (l.get("endereco"), l.get("bairro")) if x)
    cidade = "/".join(x for x in (l.get("cidade"), l.get("uf")) if x)
    tipo = (l.get("tipo") or "").capitalize()
    sub = " · ".join(esc(x) for x in (tipo, endereco) if x)
    numero = f" · nº {esc(l['numero_imovel'])}" if l.get("numero_imovel") else ""
    link = f' · <a href="{esc(url)}" target="_blank">ver no site</a>' if url else ""
    return (f'<p class="vt-sub">{sub}</p><p class="vt-titulo">{esc(cidade) or "Cidade não informada"}</p>'
            f'<p class="vt-sub">{esc(texto_cabecalho(l))}{numero}{link}</p>')


def html_valor(l: dict) -> str:
    """Valor minimo da etapa atual em destaque e a avaliacao riscada."""
    rotulo = f"Valor mínimo · {l['etapa']}º leilão" if l.get("etapa") else "Valor mínimo"
    minimo = reais(l["valor_minimo_atual"]) if l.get("valor_minimo_atual") else "—"
    avaliacao = (f'<span class="vt-sub" style="text-align:right">Avaliação<br>'
                 f'<s>{esc(reais(l["valor_avaliacao"]))}</s></span>' if l.get("valor_avaliacao") else "")
    return (f'<div class="vt-linha"><div><p class="vt-sub">{rotulo}</p>'
            f'<div class="vt-valor">{minimo}</div></div>{avaliacao}</div>')


def mostrar_imovel(l: dict) -> None:
    with st.container(key=f"card_{l['id']}"):
        # Registro sem link (texto colado da CAIXA): monta pelo numero do imovel.
        url = l.get("link") or (link_caixa(l.get("numero_imovel")) if (l.get("banco") or ORIGEM_CAIXA) == ORIGEM_CAIXA else None)
        st.html(html_foto(l.get("modalidade"), desconto(l)) + html_cabecalho(l, url) + html_valor(l))
        if l.get("encerramento"):
            mostrar_cronometro(l)
        else:
            st.html('<p class="vt-sub">Compra Direta: sem data de encerramento (a primeira proposta vence).</p>')
        if l.get("gravame"):
            st.html(f'<div class="vt-alerta">⚠️ {esc(l.get("gravame_texto") or "Gravame/penhora averbada na matrícula.")}</div>')
        if not l.get("ativo"):
            st.html(f'<p class="vt-sub">Situação: {esc(l.get("situacao"))}'
                    + (" · prazo encerrado" if l.get("encerrado") else "") + "</p>")
        st.html(html_resposta(l))
        if l.get("ultima_execucao"):
            st.button("Ver avaliação completa", key=f"detalhe_{l['id']}", on_click=abrir_detalhe,
                      args=(l["ultima_execucao"], l["id"]), width="stretch", type="primary")
            # Calculadora do menu lateral com o minimo da etapa atual e a liquidez.
            if l.get("roi") is not None:
                st.button("Simular na calculadora", key=f"simular_{l['id']}", on_click=simular,
                          width="stretch", args=({
                              "id": f"{l['id']}:{l.get('etapa')}", "arrematacao": l["valor_minimo_atual"],
                              "venda": l["liquidez"], "modalidade": l.get("modalidade"),
                              "rotulo": " · ".join(x for x in (texto_cabecalho(l), l.get("cidade")) if x),
                          },))
        col_sit, col_botao = st.columns([3, 2], vertical_alignment="bottom")
        with col_sit:
            st.selectbox("Situação", SITUACOES_LEILAO, key=f"situacao_{l['id']}",
                         index=SITUACOES_LEILAO.index(l.get("situacao") or SITUACAO_ATIVO))
        with col_botao:
            st.button("Salvar", key=f"salvar_{l['id']}", on_click=salvar_situacao, args=(l["id"],),
                      width="stretch")


# --- Lista: atalhos, filtros e ordem ---------------------------------------------------

def encerra_em_breve(l: dict, agora) -> bool:
    return bool(l.get("encerramento") and not l.get("encerrado")
                and l["encerramento"] - agora <= timedelta(days=ENCERRA_EM_BREVE_DIAS))


def atalhos(agora) -> list[tuple[str, str, callable]]:
    """(id, rotulo, filtro) dos atalhos do topo: os mesmos numeros de antes."""
    return [
        ("todos", "Imóveis", lambda l: True),
        ("oportunidades", "Oportunidades", lambda l: l.get("decisao") == DECISAO_OPORTUNIDADE),
        ("em_breve", f"Encerram em até {ENCERRA_EM_BREVE_DIAS} dias", lambda l: encerra_em_breve(l, agora)),
        ("sem_avaliacao", "Ainda não avaliados", lambda l: not l.get("ultima_execucao")),
    ]


def trocar_atalho(id_atalho: str) -> None:
    atual = st.session_state.get(CHAVE_ATALHO)
    st.session_state[CHAVE_ATALHO] = None if (atual == id_atalho or id_atalho == "todos") else id_atalho


def buscar(linhas: list[dict], texto: str) -> list[dict]:
    """Busca por cidade, bairro, endereco ou numero do imovel (sem diferenciar maiusculas)."""
    texto = (texto or "").strip().lower()
    if not texto:
        return linhas
    campos = ("endereco", "bairro", "cidade", "uf", "numero_imovel")
    return [l for l in linhas if any(texto in str(l.get(c) or "").lower() for c in campos)]


def ordenar(linhas: list[dict], ordem: str) -> list[dict]:
    """A view ja vem do encerramento mais proximo ao mais distante ("Encerra antes")."""
    if ordem == "Maior ROI":
        return sorted(linhas, key=lambda l: l.get("roi") if l.get("roi") is not None else float("-inf"), reverse=True)
    if ordem == "Maior desconto":
        return sorted(linhas, key=lambda l: desconto(l) if desconto(l) is not None else -1, reverse=True)
    if ordem == "Menor valor":
        return sorted(linhas, key=lambda l: l.get("valor_minimo_atual") or float("inf"))
    return linhas


st.set_page_config(page_title="Leilões ativos", page_icon="🔨", layout="wide", initial_sidebar_state="expanded")
aplicar_estilo()
manter_campos_do_menu()

mensagem = st.session_state.pop("mensagem_leiloes", None)

database_url = obter_database_url()
if not database_url:
    with st.sidebar:
        mostrar_calculadora()
    st.html(html_topo_pagina("Leilões ativos", "Imóveis de leilão avaliados."))
    st.warning("Banco não configurado (DATABASE_URL): não há leilões para mostrar.")
    st.stop()

if st.session_state.get(CHAVE_DETALHE):
    # Avaliacao completa: a calculadora fica na coluna da direita.
    esconder_menu_lateral()
    if mensagem:
        (st.success if mensagem[0] == "ok" else st.error)(mensagem[1])
    mostrar_detalhe(database_url, st.session_state[CHAVE_DETALHE])
    st.stop()

with st.sidebar:
    aba = st.segmented_control("Menu lateral", [ABA_FILTROS, ABA_CALCULADORA], key=CHAVE_ABA,
                               default=ABA_FILTROS, label_visibility="collapsed", width="stretch")
    painel_filtros = st.container()
    if aba == ABA_CALCULADORA:
        mostrar_calculadora()

with painel_filtros:
    if aba != ABA_CALCULADORA:
        busca = st.text_input("Buscar", key="filtro_busca", placeholder="Cidade, bairro, endereço ou nº do imóvel")
        incluir_inativos = st.toggle("Mostrar também os encerrados, vendidos, retirados e suspensos",
                                     key="filtro_inativos")
    else:
        busca = st.session_state.get("filtro_busca", "")
        incluir_inativos = st.session_state.get("filtro_inativos", False)

st.html(html_topo_pagina(
    "Leilões ativos",
    "Imóveis de leilão avaliados, do encerramento mais próximo ao mais distante. A resposta usa o valor "
    "mínimo da etapa atual e a liquidez da última avaliação."))
if mensagem:
    (st.success if mensagem[0] == "ok" else st.error)(mensagem[1])

try:
    linhas = [leiloes_ativos.preparar_linha(l) for l in carregar(database_url, incluir_inativos)]
except Exception as exc:
    st.error(f"Não foi possível ler os leilões no banco agora ({type(exc).__name__}). Tente de novo em instantes.")
    st.stop()

with painel_filtros:
    if aba != ABA_CALCULADORA:
        decisoes = st.multiselect("Resposta", DECISOES, key="filtro_decisoes", placeholder="Todas")
        modalidades = st.multiselect("Modalidade", MODALIDADES_CAIXA, key="filtro_modalidades", placeholder="Todas")
        ufs = st.multiselect("UF", sorted({l["uf"] for l in linhas if l.get("uf")}), key="filtro_ufs",
                             placeholder="Todas")
    else:
        decisoes = st.session_state.get("filtro_decisoes", [])
        modalidades = st.session_state.get("filtro_modalidades", [])
        ufs = st.session_state.get("filtro_ufs", [])
filtradas = buscar(leiloes_ativos.filtrar(linhas, decisoes, modalidades, ufs), busca)

agora = agora_brasilia()
escolhido = st.session_state.get(CHAVE_ATALHO)
colunas_atalho = st.columns(4)
for coluna, (id_atalho, rotulo, filtro) in zip(colunas_atalho, atalhos(agora)):
    ligado = escolhido == id_atalho or (id_atalho == "todos" and not escolhido)
    with coluna, st.container(key=f"atalho_{id_atalho}" + ("_ativo" if ligado else "")):
        st.button(f"**{sum(1 for l in filtradas if filtro(l))}** · {rotulo}", key=f"botao_atalho_{id_atalho}",
                  on_click=trocar_atalho, args=(id_atalho,), width="stretch")
if escolhido:
    filtro_atalho = dict((i, f) for i, _, f in atalhos(agora))[escolhido]
    filtradas = [l for l in filtradas if filtro_atalho(l)]

col_total, col_ordem = st.columns([2, 3], vertical_alignment="center")
with col_total:
    st.html(f'<p style="margin:0;font-size:15px"><strong>{len(filtradas)}</strong> '
            f'{"imóvel" if len(filtradas) == 1 else "imóveis"}</p>')
with col_ordem:
    ordem = st.segmented_control("Ordenar por", ORDENS, key="filtro_ordem", default=ORDENS[0]) or ORDENS[0]
filtradas = ordenar(filtradas, ordem)

if not filtradas:
    st.info("Nenhum leilão para mostrar. Os imóveis aparecem aqui depois de avaliados com a modalidade "
            "e o número do imóvel preenchidos.")
for inicio in range(0, len(filtradas), 3):
    for coluna, linha in zip(st.columns(3, gap="medium"), filtradas[inicio:inicio + 3]):
        with coluna:
            mostrar_imovel(linha)
