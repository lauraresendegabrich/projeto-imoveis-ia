"""
Visual comum das paginas: cores, fontes e o CSS dos cards, selos e atalhos.

So aparencia. Nenhuma regra, conta ou texto calculado mora aqui: os textos vem de
services/leilao.py e as cores da resposta de CORES_DECISAO.

Os blocos com classe propria usam a `key` do container do Streamlit, que vira a classe
CSS `st-key-<key>`: cards (`card_<id>`), atalhos (`atalho_<id>`, `_ativo` quando ligado).
"""
from __future__ import annotations

import html

import streamlit as st

from services.leilao import CORES_DECISAO, DECISAO_SEM_ESTIMATIVA

TINTA = "#0F1B2D"        # texto principal e fundo do topo
AZUL = "#0B5CAD"         # botoes e links
CINZA = "#556274"        # texto secundario (contraste 6:1 no branco)
CINZA_ESCURO = "#3D4A5C"
BORDA = "#E2E6EB"
FUNDO = "#F4F6F8"
LARANJA = "#C2410C"      # so o selo de desconto

_CSS = f"""<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=Space+Grotesk:wght@500;600;700&display=swap');
.stApp, .stApp p, .stApp label, .stApp input, .stApp button, .stApp li {{ font-family: Inter, system-ui, sans-serif; }}
.stApp h1, .stApp h2, .stApp h3, .stApp h4 {{ font-family: 'Space Grotesk', Inter, sans-serif; color: {TINTA}; }}
.block-container {{ max-width: 1400px; padding-top: 4.5rem; }}
[class*="st-key-card_"] {{ background: #FFFFFF; border: 1px solid {BORDA}; border-radius: 12px;
    padding: 0 16px 16px; overflow: hidden; gap: 0.6rem; }}
[class*="st-key-atalho_"] button {{ width: 100%; min-height: 64px; justify-content: flex-start; text-align: left;
    background: #FFFFFF; border: 1px solid {BORDA}; border-radius: 12px; color: {TINTA}; }}
[class*="st-key-atalho_"] button:hover {{ border-color: {AZUL}; color: {AZUL}; }}
[class*="st-key-atalho_"][class*="_ativo"] button {{ background: {AZUL}; border-color: {AZUL}; color: #FFFFFF; }}
[class*="st-key-atalho_"] button p {{ font-size: 15px; font-weight: 600; }}
.vt-foto {{ margin: 0 -16px; height: 56px; background: #DCE3EA; padding: 0 12px;
    display: flex; align-items: center; justify-content: space-between; gap: 8px; }}
.vt-selo {{ font-size: 12px; font-weight: 600; padding: 4px 9px; border-radius: 6px; }}
.vt-sub {{ font-size: 13px; color: {CINZA}; margin: 0; }}
.vt-titulo {{ font-family: 'Space Grotesk', Inter, sans-serif; font-size: 18px; font-weight: 600; margin: 0; color: {TINTA}; }}
.vt-valor {{ font-family: 'Space Grotesk', Inter, sans-serif; font-size: 24px; font-weight: 700; color: {TINTA}; line-height: 1.1; }}
.vt-linha {{ border-top: 1px solid #EEF1F4; padding-top: 10px; display: flex; justify-content: space-between;
    align-items: flex-end; gap: 8px; }}
.vt-alerta {{ font-size: 13px; font-weight: 600; color: #A3261C; background: #FBE4E2; border-radius: 6px; padding: 6px 8px; }}
.vt-resposta {{ border-radius: 10px; padding: 12px; display: flex; flex-direction: column; gap: 6px; font-size: 13px; line-height: 1.4; }}
.vt-resposta .vt-topo {{ display: flex; justify-content: space-between; align-items: center; gap: 8px; }}
.vt-resposta .vt-dec {{ font-size: 15px; font-weight: 700; }}
.vt-resposta .vt-roi {{ font-family: 'Space Grotesk', Inter, sans-serif; font-size: 18px; font-weight: 700; }}
.vt-resposta .vt-sep {{ border-top: 1px solid currentColor; padding-top: 6px; opacity: 0.95; }}
.st-key-painel_lance, .st-key-painel_calculadora, .st-key-cabecalho_detalhe {{ background: #FFFFFF;
    border: 1px solid {BORDA}; border-radius: 12px; padding: 16px; }}
[data-testid="stExpander"] details {{ background: #FFFFFF; border: 1px solid {BORDA}; border-radius: 10px; }}
[data-testid="stExpander"] summary p {{ font-size: 15px; font-weight: 600; }}
[data-testid="stMetric"] {{ background: #FFFFFF; border: 1px solid {BORDA}; border-radius: 10px; padding: 12px 14px; }}
[data-testid="stMetricValue"] {{ font-family: 'Space Grotesk', Inter, sans-serif; font-size: 1.55rem; }}
[data-testid="stMetricValue"] *, [data-testid="stMetricLabel"] * {{ white-space: normal !important;
    overflow: visible !important; text-overflow: clip !important; }}
.stApp table {{ font-size: 14px; }}
.vt-capa {{ margin: 0 -16px; height: 170px; background: #DCE3EA center / cover no-repeat; padding: 10px 12px;
    display: flex; align-items: flex-start; justify-content: space-between; gap: 8px; }}
.vt-selos {{ display: flex; flex-wrap: wrap; gap: 6px; }}
.vt-selos span {{ font-size: 12px; font-weight: 600; padding: 3px 8px; border-radius: 6px; background: #EEF1F4; color: {CINZA_ESCURO}; }}
.vt-selos span.vt-bom {{ background: #E3F4E8; color: #1B6B34; }}
.vt-selos span.vt-ruim {{ background: #FBE4E2; color: #A3261C; }}
.vt-galeria {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(220px, 1fr)); gap: 8px; }}
.vt-galeria a {{ display: block; height: 160px; border-radius: 8px; background: #DCE3EA center / cover no-repeat; }}
.vt-ficha {{ display: grid; grid-template-columns: minmax(140px, auto) 1fr; gap: 6px 16px; font-size: 14px; }}
.vt-ficha dt {{ color: {CINZA}; }} .vt-ficha dd {{ margin: 0; color: {TINTA}; }}
.vt-topo-pagina {{ background: {TINTA}; color: #FFFFFF; border-radius: 14px; padding: 28px 28px 24px; }}
.vt-topo-pagina h1 {{ color: #FFFFFF; font-size: 32px; margin: 0 0 6px; padding: 0; }}
.vt-topo-pagina p {{ color: #C9D3E0; font-size: 16px; margin: 0; }}
</style>"""


def aplicar_estilo() -> None:
    """Fontes e CSS comuns (chamar no comeco da pagina)."""
    st.html(_CSS)


def esc(texto) -> str:
    """Texto do banco dentro do HTML."""
    return html.escape(str(texto)) if texto is not None else ""


def reais(valor) -> str:
    """R$ 1.234.567 para HTML (sem o escape do markdown)."""
    return "R$ " + f"{float(valor):,.0f}".replace(",", ".")


def html_foto(modalidade: str | None, desconto: int | None) -> str:
    """
    Faixa do topo do card com a modalidade e o desconto sobre a avaliacao. Os imoveis
    do banco ainda nao tem foto: quando tiverem (fase 2), a faixa vira a foto.
    """
    selo_mod = (f'<span class="vt-selo" style="background:{TINTA};color:#FFFFFF">{esc(modalidade)}</span>'
                if modalidade else "<span></span>")
    selo_desc = (f'<span class="vt-selo" style="background:{LARANJA};color:#FFFFFF;font-size:14px">'
                 f'-{desconto}% da avaliação</span>' if desconto and desconto > 0 else "")
    return f'<div class="vt-foto">{selo_mod}{selo_desc}</div>'


def html_capa(foto: str | None, modalidade: str | None, desconto: int | None) -> str:
    """Topo do card com a foto do imovel (fundo cinza quando o site nao deixa abrir) e os selos."""
    selo_mod = (f'<span class="vt-selo" style="background:{TINTA};color:#FFFFFF">{esc(modalidade)}</span>'
                if modalidade else "<span></span>")
    selo_desc = (f'<span class="vt-selo" style="background:{LARANJA};color:#FFFFFF;font-size:14px">'
                 f'-{desconto}%</span>' if desconto and desconto > 0 else "")
    fundo = f' style="background-image:url(&quot;{esc(foto)}&quot;)"' if foto else ""
    return f'<div class="vt-capa"{fundo}>{selo_mod}{selo_desc}</div>'


def html_topo_pagina(titulo: str, subtitulo: str) -> str:
    return f'<div class="vt-topo-pagina"><h1>{esc(titulo)}</h1><p>{esc(subtitulo)}</p></div>'


def cores_decisao(decisao: str | None) -> tuple[str, str, str]:
    """(fundo, texto, icone) da resposta, as mesmas 4 cores de html_decisao."""
    return CORES_DECISAO.get(decisao, CORES_DECISAO[DECISAO_SEM_ESTIMATIVA])


def esconder_menu_lateral() -> None:
    """Esconde o menu lateral vazio (avaliacao completa: a calculadora fica na coluna da direita)."""
    st.html('<style>section[data-testid="stSidebar"], [data-testid="stSidebarCollapsedControl"] '
            '{ display: none; }</style>')
