"""
Interface Web — Precificação Imobiliária
=========================================

Arquivo que se roda (e o principal no Streamlit Cloud). Só declara as páginas e o
nome de cada uma no menu; o conteúdo fica em app/paginas/.

COMO RODAR:
    .venv/Scripts/streamlit.exe run app/interface.py
"""
import sys
from pathlib import Path

import streamlit as st

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.estilo import aplicar_estilo  # noqa: E402

aplicar_estilo()   # fontes, cards e caixas iguais nas duas paginas

# Caminhos relativos a este arquivo (o Streamlit resolve a partir do arquivo principal).
st.navigation([
    st.Page("paginas/avaliacao.py", title="Avaliação de imóvel", icon="🏠", default=True),
    st.Page("paginas/leiloes_ativos.py", title="Leilões ativos", icon="🔨"),
    st.Page("paginas/todos_imoveis.py", title="Todos os imóveis", icon="🏘️"),
], position="top").run()
