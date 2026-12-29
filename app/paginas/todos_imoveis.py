"""
Pagina "Todos os imoveis": todos os imoveis coletados (CAIXA e leiloeiros) com venda
aberta, do arquivo que o scraper-imoveis monta depois de cada coleta
(services/imoveis_coletados.py). Um imovel anunciado em varios sites aparece uma vez,
com a lista "Tambem anunciado em".

Cards em grade de 3, 24 por pagina, com foto. Menu lateral com as abas Filtros e
Calculadora, como em "Leiloes ativos". Os imoveis que ja tem avaliacao mostram a
resposta e o botao "Ver avaliacao completa", que abre a avaliacao na pagina
"Leiloes ativos". "Ver detalhes" mostra tudo o que a coleta tem do imovel.

So leitura e aparencia: nenhuma conta da avaliacao mora aqui.
"""
import hashlib
import sys
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from app.calculadora import mostrar_calculadora, pedir_simulacao
from app.estilo import aplicar_estilo, cores_decisao, esc, esconder_menu_lateral, html_capa, html_topo_pagina, reais
from services import imoveis_coletados as ic
from services import leiloes_ativos
from services.banco import obter_database_url
from services.leilao import agora_brasilia, texto_percentual

POR_PAGINA = 24
CHAVE_DETALHE = "imovel_coletado"          # id do imovel aberto em "Ver detalhes"
CHAVE_PAGINA = "pagina_todos"
CHAVE_ASSINATURA = "assinatura_filtros_todos"
CHAVE_ATALHO = "atalho_todos"
CHAVE_ABA = "aba_lateral_todos"
CHAVE_IR_AVALIACAO = "ir_para_avaliacao"
ABA_FILTROS, ABA_CALCULADORA = "Filtros", "Calculadora"
PRAZOS = {"Qualquer data": None, "Até 3 dias": 3, "Até 7 dias": 7, "Até 15 dias": 15, "Até 30 dias": 30}
FONTES = ["CAIXA", "Leiloeiro"]


@st.cache_data(ttl=3600, show_spinner="Carregando os imóveis coletados...")
def carregar_imoveis() -> pd.DataFrame:
    return ic.ler_arquivo()


@st.cache_data(ttl=60, show_spinner=False)
def carregar_avaliados(database_url: str) -> list[dict]:
    return [leiloes_ativos.preparar_linha(l) for l in leiloes_ativos.listar_leiloes(database_url, True)]


def manter_campos_do_menu() -> None:
    """Guarda filtros e calculadora ao trocar de aba (o Streamlit apaga campo nao desenhado)."""
    for chave in list(st.session_state.keys()):
        if isinstance(chave, str) and chave.startswith(("calc_", "filtro_todos_")):
            st.session_state[chave] = st.session_state[chave]


def abrir(id_imovel: str) -> None:
    st.session_state[CHAVE_DETALHE] = id_imovel


def fechar() -> None:
    st.session_state.pop(CHAVE_DETALHE, None)


def abrir_avaliacao(avaliado: dict) -> None:
    """A avaliacao completa mora na pagina "Leiloes ativos" (a mesma tela de la)."""
    st.session_state["detalhe_leilao"] = {"id_execucao": avaliado["ultima_execucao"], "id_imovel": avaliado["id"]}
    st.session_state[CHAVE_IR_AVALIACAO] = True


def simular(imovel: dict, avaliado: dict | None) -> None:
    venda = avaliado.get("liquidez") if avaliado and avaliado.get("roi") is not None else None
    pedir_simulacao({
        "id": f"coletado:{imovel['id']}", "arrematacao": float(imovel["valor_minimo_atual"] or 0),
        "venda": float(venda or 0), "modalidade": imovel.get("modalidade"),
        "rotulo": " · ".join(x for x in (imovel.get("tipo_rotulo"), imovel.get("cidade"),
                                         "liquidez da avaliação" if venda else "digite a venda") if x),
    }, True)
    st.session_state[CHAVE_ABA] = ABA_CALCULADORA


def trocar_atalho(id_atalho: str) -> None:
    atual = st.session_state.get(CHAVE_ATALHO)
    st.session_state[CHAVE_ATALHO] = None if (atual == id_atalho or id_atalho == "todos") else id_atalho


def mudar_pagina(delta: int) -> None:
    st.session_state[CHAVE_PAGINA] = st.session_state.get(CHAVE_PAGINA, 1) + delta


# --- Textos ------------------------------------------------------------------------

def _verdade(valor) -> bool:
    """Sim/nao do arquivo (True, False ou vazio)."""
    return _tem(valor) and bool(valor)


def _tem(valor) -> bool:
    return valor is not None and not (isinstance(valor, float) and pd.isna(valor)) and valor is not pd.NA \
        and not (isinstance(valor, str) and not valor.strip())


def texto_data(imovel: dict, agora: datetime) -> str:
    data = imovel.get("proxima_data")
    if not _tem(data) or pd.isna(data):
        return "Sem data de encerramento"
    quando = data.strftime("%d/%m/%Y %H:%M")
    if data < agora:
        return f"Última data: {quando} (já passou)"
    dias = (data - agora).days
    falta = "hoje" if dias == 0 else ("amanhã" if dias == 1 else f"em {dias} dias")
    return f"Próxima data: {quando} · {falta}"


def texto_etapa(imovel: dict) -> str:
    etapa = imovel.get("praca_atual")
    return f"{int(etapa)}º leilão" if _tem(etapa) and int(etapa) > 0 else ""


def texto_area(imovel: dict) -> str:
    area = imovel.get("area")
    return f"{float(area):,.0f} m²".replace(",", ".") if _tem(area) and float(area) > 0 else ""


def selos(imovel: dict, avaliado: dict | None) -> str:
    partes = []
    if _verdade(imovel.get("aceita_financiamento")):
        partes.append('<span class="vt-bom">Financiamento</span>')
    if _verdade(imovel.get("aceita_fgts")):
        partes.append('<span class="vt-bom">FGTS</span>')
    if imovel.get("ocupacao") == "Desocupado":
        partes.append('<span class="vt-bom">Desocupado</span>')
    elif imovel.get("ocupacao") == "Ocupado":
        partes.append('<span class="vt-ruim">Ocupado</span>')
    if _verdade(imovel.get("gravame")):
        partes.append('<span class="vt-ruim">Penhora/gravame</span>')
    qtd = imovel.get("qtd_anuncios")
    if _tem(qtd) and int(qtd) > 1:
        partes.append(f'<span>Em {int(qtd)} sites</span>')
    return f'<div class="vt-selos">{"".join(partes)}</div>' if partes else ""


def html_avaliacao(avaliado: dict | None) -> str:
    if not avaliado:
        return ('<div class="vt-resposta" style="background:#ECECEC;color:#4A4A4A">'
                '<span>Ainda não avaliado.</span></div>')
    fundo, cor, icone = cores_decisao(avaliado.get("decisao"))
    roi = (f'<span class="vt-roi">ROI {esc(texto_percentual(avaliado["roi"]))}</span>'
           if avaliado.get("roi") is not None else "")
    return (f'<div class="vt-resposta" style="background:{fundo};color:{cor}"><div class="vt-topo">'
            f'<span class="vt-dec">{icone} {esc(avaliado.get("decisao"))}</span>{roi}</div></div>')


def desconto_inteiro(imovel: dict) -> int | None:
    d = imovel.get("desconto_pct")
    return round(float(d)) if _tem(d) else None


def html_card(imovel: dict, agora: datetime) -> str:
    foto = (ic.fotos(imovel.get("fotos"), 1) or [None])[0]
    rotulo_mod = (imovel.get("modalidade_padronizada") or imovel.get("modalidade") or "").capitalize()
    sub = " · ".join(esc(x) for x in (imovel.get("tipo_rotulo"), texto_area(imovel), imovel.get("bairro")) if x)
    cidade = "/".join(x for x in (imovel.get("cidade"), imovel.get("uf")) if _tem(x))
    origem = " · ".join(esc(x) for x in (imovel.get("site"), texto_etapa(imovel)) if x)
    minimo = reais(imovel["valor_minimo_atual"]) if _tem(imovel.get("valor_minimo_atual")) else "—"
    avaliacao = (f'<span class="vt-sub" style="text-align:right">Avaliação<br>'
                 f'<s>{esc(reais(imovel["valor_avaliacao"]))}</s></span>'
                 if _tem(imovel.get("valor_avaliacao")) else "")
    return (html_capa(foto, rotulo_mod, desconto_inteiro(imovel))
            + f'<p class="vt-sub">{sub}</p><p class="vt-titulo">{esc(cidade) or "Cidade não informada"}</p>'
            + f'<p class="vt-sub">{origem}</p>'
            + '<div class="vt-linha"><div><p class="vt-sub">Valor mínimo</p>'
            + f'<div class="vt-valor">{minimo}</div></div>{avaliacao}</div>'
            + f'<p class="vt-sub">{esc(texto_data(imovel, agora))}</p>')


def mostrar_card(imovel: dict, avaliado: dict | None, agora: datetime) -> None:
    chave = hashlib.md5(imovel["id"].encode()).hexdigest()[:12]
    with st.container(key=f"card_ti_{chave}"):
        st.html(html_card(imovel, agora) + selos(imovel, avaliado))
        st.html(html_avaliacao(avaliado))
        st.button("Ver detalhes", key=f"ver_{chave}", on_click=abrir, args=(imovel["id"],),
                  type="primary", width="stretch")
        if avaliado:
            st.button("Ver avaliação completa", key=f"avaliacao_{chave}", on_click=abrir_avaliacao,
                      args=(avaliado,), width="stretch")
        col_sim, col_site = st.columns(2)
        with col_sim:
            st.button("Simular", key=f"simular_{chave}", on_click=simular, args=(imovel, avaliado),
                      width="stretch", disabled=not _tem(imovel.get("valor_minimo_atual")))
        with col_site:
            if _tem(imovel.get("url")):
                st.link_button("Ver no site ↗", imovel["url"], width="stretch")


# --- Detalhes ----------------------------------------------------------------------

def ficha(itens: list[tuple[str, object]]) -> str:
    linhas = "".join(f"<dt>{esc(rotulo)}</dt><dd>{esc(valor)}</dd>" for rotulo, valor in itens if _tem(valor))
    return f'<dl class="vt-ficha">{linhas}</dl>' if linhas else ""


def _sim_nao(valor) -> str | None:
    return ("Sim" if valor else "Não") if _tem(valor) else None


def _reais_ou_nada(valor) -> str | None:
    return reais(valor) if _tem(valor) else None


def mostrar_detalhes(imovel: dict, avaliado: dict | None, agora: datetime) -> None:
    st.button("← Voltar à lista", on_click=fechar)
    components.html("<script>try{window.parent.document.querySelector('[data-testid=\"stMain\"]')"
                    ".scrollTo(0,0)}catch(e){}</script>", height=0)
    cidade = "/".join(x for x in (imovel.get("cidade"), imovel.get("uf")) if _tem(x))
    endereco = imovel.get("endereco") if _tem(imovel.get("endereco")) else ""
    # O endereco de muitos sites ja traz o bairro e a cidade: so acrescenta o que falta.
    extras = [x for x in (imovel.get("bairro"), cidade) if _tem(x) and str(x).lower() not in endereco.lower()]
    coleta = ic._data(imovel.get("data_coleta"))
    with st.container(key="cabecalho_detalhe"):
        st.subheader(" · ".join(x for x in (imovel.get("tipo_rotulo"), ", ".join([endereco] + extras).strip(", "))
                                if x))
        st.caption(" · ".join(x for x in (imovel.get("site"), imovel.get("modalidade"),
                                          f"coletado em {coleta:%d/%m/%Y}" if coleta else None) if x))
    col_info, col_lateral = st.columns([7, 3], gap="large")
    with col_lateral:
        with st.container(key="painel_lance"):
            rotulo = " · ".join(x for x in ("Valor mínimo", texto_etapa(imovel)) if x)
            minimo = reais(imovel["valor_minimo_atual"]) if _tem(imovel.get("valor_minimo_atual")) else "—"
            st.html(f'<p class="vt-sub">{rotulo}</p><div class="vt-valor" style="font-size:30px">{minimo}</div>'
                    f'<p class="vt-sub">{esc(texto_data(imovel, agora))}</p>' + selos(imovel, avaliado))
            if _tem(imovel.get("url")):
                st.link_button("Ver no site ↗", imovel["url"], type="primary", width="stretch")
        st.html(html_avaliacao(avaliado))
        if avaliado:
            st.button("Ver avaliação completa", key="avaliacao_detalhe", on_click=abrir_avaliacao,
                      args=(avaliado,), width="stretch", type="primary")
        if _tem(imovel.get("valor_minimo_atual")):
            venda = avaliado.get("liquidez") if avaliado and avaliado.get("roi") is not None else None
            pedir_simulacao({"id": f"coletado:{imovel['id']}", "arrematacao": float(imovel["valor_minimo_atual"]),
                             "venda": float(venda or 0), "modalidade": imovel.get("modalidade"),
                             "rotulo": "valor mínimo deste imóvel" + (" e a liquidez da avaliação" if venda
                                                                       else "; digite a venda")})
        with st.container(key="painel_calculadora"):
            mostrar_calculadora()
    with col_info:
        lista_fotos = ic.fotos(imovel.get("fotos"))
        if lista_fotos:
            st.html('<div class="vt-galeria">' + "".join(
                f'<a href="{esc(f)}" target="_blank" style="background-image:url(&quot;{esc(f)}&quot;)"></a>'
                for f in lista_fotos) + "</div>")
        st.markdown("#### Valores e etapas")
        st.html(ficha([
            ("Valor mínimo atual", _reais_ou_nada(imovel.get("valor_minimo_atual"))),
            ("Avaliação", _reais_ou_nada(imovel.get("valor_avaliacao"))),
            ("Desconto", f"{float(imovel['desconto_pct']):.1f}%".replace(".", ",")
             if _tem(imovel.get("desconto_pct")) else None),
            ("1º leilão", " · ".join(x for x in (_reais_ou_nada(imovel.get("valor_minimo_1")),
                                                ic._data(imovel.get("data_1")) and
                                                ic._data(imovel.get("data_1")).strftime("%d/%m/%Y %H:%M")) if x)),
            ("2º leilão", " · ".join(x for x in (_reais_ou_nada(imovel.get("valor_minimo_2")),
                                                ic._data(imovel.get("data_2")) and
                                                ic._data(imovel.get("data_2")).strftime("%d/%m/%Y %H:%M")) if x)),
            ("Encerramento", ic._data(imovel.get("data_encerramento")).strftime("%d/%m/%Y %H:%M")
             if ic._data(imovel.get("data_encerramento")) else None),
            ("Modalidade", imovel.get("modalidade")),
            ("Aceita financiamento", _sim_nao(imovel.get("aceita_financiamento"))),
            ("Aceita FGTS", _sim_nao(imovel.get("aceita_fgts"))),
            ("Condições de pagamento", imovel.get("condicoes_pagamento")),
        ]))
        st.markdown("#### Imóvel")
        st.html(ficha([
            ("Tipo", imovel.get("tipo_rotulo")), ("Título no site", imovel.get("titulo")),
            ("Endereço", imovel.get("endereco")), ("Bairro", imovel.get("bairro")), ("Cidade", cidade),
            ("CEP", imovel.get("cep")), ("Área", texto_area(imovel)),
            ("Área privativa", f"{float(imovel['area_privativa']):,.0f} m²".replace(",", ".")
             if _tem(imovel.get("area_privativa")) else None),
            ("Área do terreno", f"{float(imovel['area_terreno']):,.0f} m²".replace(",", ".")
             if _tem(imovel.get("area_terreno")) else None),
            ("Quartos", int(imovel["quartos"]) if _tem(imovel.get("quartos")) else None),
            ("Vagas", int(imovel["vagas"]) if _tem(imovel.get("vagas")) else None),
            ("Ocupação", imovel.get("ocupacao")),
        ]))
        st.markdown("#### Situação jurídica e documentos")
        st.html(ficha([
            ("Gravame / penhora", imovel.get("gravame_texto") or _sim_nao(imovel.get("gravame"))),
            ("Débitos", imovel.get("debitos_texto")), ("Processo", imovel.get("processo")),
            ("Comarca", imovel.get("comarca")), ("Matrícula", imovel.get("matricula")),
            ("Leiloeiro", imovel.get("leiloeiro")), ("Nº do imóvel na CAIXA", imovel.get("numero_imovel_caixa")),
        ]))
        links = [(r, imovel.get(c)) for r, c in (("Edital", "url_edital"), ("Matrícula", "url_matricula"))
                 if _tem(imovel.get(c))]
        if links:
            st.markdown(" · ".join(f"[{r} ↗]({u})" for r, u in links))
        if _tem(imovel.get("descricao")):
            st.markdown("#### Descrição no site")
            st.html(f'<p style="font-size:14px;white-space:pre-wrap">{esc(imovel["descricao"])}</p>')
        outros = ic.outros_anuncios(imovel.get("tambem_em"))
        if outros:
            st.markdown(f"#### Também anunciado em ({len(outros)})")
            st.markdown("\n".join(f"- [{x.get('site') or x['url']}]({x['url']})" for x in outros))


# --- Pagina ------------------------------------------------------------------------

st.set_page_config(page_title="Todos os imóveis", page_icon="🏘️", layout="wide", initial_sidebar_state="expanded")
aplicar_estilo()
manter_campos_do_menu()

if st.session_state.pop(CHAVE_IR_AVALIACAO, False):
    st.switch_page("paginas/leiloes_ativos.py")

try:
    imoveis = carregar_imoveis()
except Exception as exc:
    st.html(html_topo_pagina("Todos os imóveis", "Os imóveis coletados da CAIXA e dos leiloeiros."))
    st.error(f"Não foi possível ler o arquivo dos imóveis coletados agora ({type(exc).__name__}). "
             "Ele é gerado por `python main.py --montar-interface --gravar` no scraper-imoveis.")
    st.stop()

avaliados_por_id: dict[str, dict] = {}
database_url = obter_database_url()
if database_url:
    try:
        avaliados_por_id = ic.ligar_avaliacoes(imoveis, carregar_avaliados(database_url))
    except Exception as exc:
        st.warning(f"Não foi possível ler as avaliações no banco agora ({type(exc).__name__}: {exc}); "
                   "os imóveis aparecem sem a resposta da avaliação.")

agora = agora_brasilia().replace(tzinfo=None)

if st.session_state.get(CHAVE_DETALHE):
    achado = imoveis[imoveis["id"] == st.session_state[CHAVE_DETALHE]]
    if len(achado):
        esconder_menu_lateral()
        imovel = achado.iloc[0].to_dict()
        mostrar_detalhes(imovel, avaliados_por_id.get(imovel["id"]), agora)
        st.stop()
    fechar()

with st.sidebar:
    aba = st.segmented_control("Menu lateral", [ABA_FILTROS, ABA_CALCULADORA], key=CHAVE_ABA,
                               default=ABA_FILTROS, label_visibility="collapsed", width="stretch")
    if aba == ABA_CALCULADORA:
        mostrar_calculadora()
    else:
        st.text_input("Buscar", key="filtro_todos_busca", placeholder="Cidade, bairro, endereço, nº, site")
        st.multiselect("Origem", FONTES, key="filtro_todos_fontes", placeholder="CAIXA e leiloeiros")
        st.multiselect("Tipo", list(ic.TIPOS.values()) + [ic.SEM_TIPO], key="filtro_todos_tipos",
                       placeholder="Todos")
        st.multiselect("UF", sorted(imoveis["uf"].dropna().unique()), key="filtro_todos_ufs", placeholder="Todas")
        ufs_escolhidas = st.session_state.get("filtro_todos_ufs") or []
        base_cidades = imoveis[imoveis["uf"].isin(ufs_escolhidas)] if ufs_escolhidas else imoveis
        st.multiselect("Cidade", sorted(base_cidades["cidade"].dropna().str.upper().unique()),
                       key="filtro_todos_cidades", placeholder="Todas")
        st.multiselect("Modalidade", sorted(imoveis["modalidade_padronizada"].dropna().unique()),
                       key="filtro_todos_modalidades", placeholder="Todas", format_func=str.capitalize)
        col_de, col_ate = st.columns(2)
        col_de.number_input("Valor de (R$)", min_value=0.0, step=10000.0, key="filtro_todos_valor_min")
        col_ate.number_input("até (R$)", min_value=0.0, step=10000.0, key="filtro_todos_valor_max",
                             help="0 = sem limite")
        st.slider("Desconto mínimo sobre a avaliação (%)", 0, 90, step=5, key="filtro_todos_desconto")
        st.selectbox("Próxima data", list(PRAZOS), key="filtro_todos_prazo")
        st.toggle("Aceita financiamento", key="filtro_todos_financiamento")
        st.toggle("Aceita FGTS", key="filtro_todos_fgts")
        st.toggle("Só desocupados", key="filtro_todos_desocupado")


def _f(chave, padrao=None):
    return st.session_state.get(f"filtro_todos_{chave}", padrao)


filtradas = ic.filtrar(
    imoveis, busca=_f("busca", ""), fontes=_f("fontes"), tipos=_f("tipos"), ufs=_f("ufs"), cidades=_f("cidades"),
    modalidades=_f("modalidades"), valor_min=_f("valor_min"), valor_max=_f("valor_max"),
    desconto_min=_f("desconto"), financiamento=_f("financiamento", False), fgts=_f("fgts", False),
    desocupado=_f("desocupado", False), dias=PRAZOS.get(_f("prazo") or "Qualquer data"), agora=agora)

st.html(html_topo_pagina(
    "Todos os imóveis",
    f"{len(imoveis):,} imóveis".replace(",", ".") + " com venda aberta na última coleta, da CAIXA e de "
    "leiloeiros. Um imóvel anunciado em vários sites aparece uma vez só."))

atalhos = [
    ("todos", "Imóveis", None),
    ("em_breve", "Próxima data em até 7 dias", lambda d: ic.filtrar(d, dias=7, agora=agora)),
    ("desconto", "Desconto de 40% ou mais", lambda d: ic.filtrar(d, desconto_min=40)),
    ("avaliados", "Já avaliados", lambda d: ic.filtrar(d, ids=set(avaliados_por_id))),
]
escolhido = st.session_state.get(CHAVE_ATALHO)
for coluna, (id_atalho, rotulo, filtro) in zip(st.columns(4), atalhos):
    ligado = escolhido == id_atalho or (id_atalho == "todos" and not escolhido)
    quantos = len(filtradas) if filtro is None else len(filtro(filtradas))
    with coluna, st.container(key=f"atalho_ti_{id_atalho}" + ("_ativo" if ligado else "")):
        st.button(f"**{quantos:,}** · {rotulo}".replace(",", "."), key=f"botao_atalho_todos_{id_atalho}",
                  on_click=trocar_atalho, args=(id_atalho,), width="stretch")
if escolhido:
    filtradas = dict((i, f) for i, _, f in atalhos)[escolhido](filtradas)

col_total, col_ordem = st.columns([2, 3], vertical_alignment="center")
with col_ordem:
    st.session_state.setdefault("filtro_todos_ordem", ic.ORDENS[0])
    ordem = st.segmented_control("Ordenar por", ic.ORDENS, key="filtro_todos_ordem") or ic.ORDENS[0]
filtradas = ic.ordenar(filtradas, ordem, agora)

# Filtro, atalho ou ordem novos voltam para a pagina 1.
assinatura = repr(sorted((k, repr(v)) for k, v in st.session_state.items()
                         if isinstance(k, str) and k.startswith("filtro_todos_"))) + repr(escolhido)
if st.session_state.get(CHAVE_ASSINATURA) != assinatura:
    st.session_state[CHAVE_ASSINATURA] = assinatura
    st.session_state[CHAVE_PAGINA] = 1
linhas_pagina, numero, total_paginas = ic.pagina(filtradas, st.session_state.get(CHAVE_PAGINA, 1), POR_PAGINA)
st.session_state[CHAVE_PAGINA] = numero

with col_total:
    st.html(f'<p style="margin:0;font-size:15px"><strong>{len(filtradas):,}</strong> '.replace(",", ".")
            + ("imóvel" if len(filtradas) == 1 else "imóveis") + f' · página {numero} de {total_paginas}</p>')

if not len(filtradas):
    st.info("Nenhum imóvel com esses filtros.")
registros = linhas_pagina.to_dict("records")
for inicio in range(0, len(registros), 3):
    for coluna, imovel in zip(st.columns(3, gap="medium"), registros[inicio:inicio + 3]):
        with coluna:
            mostrar_card(imovel, avaliados_por_id.get(imovel["id"]), agora)

if total_paginas > 1:
    col_ant, col_meio, col_prox = st.columns([1, 2, 1], vertical_alignment="center")
    col_ant.button("← Anterior", key="pagina_anterior", on_click=mudar_pagina, args=(-1,),
                   disabled=numero <= 1, width="stretch")
    col_meio.html(f'<p style="text-align:center;margin:0">Página {numero} de {total_paginas}</p>')
    col_prox.button("Próxima →", key="pagina_proxima", on_click=mudar_pagina, args=(1,),
                    disabled=numero >= total_paginas, width="stretch")
