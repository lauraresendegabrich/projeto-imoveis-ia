"""
Testes da busca de anuncios na web (services/busca_web.py) e da regra "so em Oportunidade"
do pipeline. Sem rede: buscadores, leitura das paginas e IA sao trocados por funcoes falsas.

    .venv/Scripts/python.exe -m tests.test_busca_web
"""
import sys

sys.path.insert(0, ".")

import services.busca_web as bw
import services.pipeline as pipeline
from services.leilao import DECISAO_MARGEM_APERTADA, DECISAO_OPORTUNIDADE

ALVO = {"propertyType": "Casas", "cidade": "Cambé", "estado": "PR", "bairro": "Jardim do Café 2",
        "bedrooms": 2, "area": 72.9, "area_terreno": 126}

# Pagina de lista com duas casas: o preco de uma fica longe da area da outra.
LISTA = ("Imobiliaria Matriz - casas a venda em Cambe\n"
         "Casa 2 quartos Jardim do Cafe 2\nR$ 350.000\n69 m² de area construida, terreno 125 m²\n"
         + "texto qualquer " * 60 +
         "\nCasa 3 quartos Centro\nR$ 520.000\n140 m²\n")


def anuncio(**c):
    base = {"tipo": "casa", "finalidade": "venda", "preco": 350000, "area_construida": 69, "area_terreno": 125,
            "quartos": 2, "bairro": "Jardim do Café 2", "cidade": "Cambé", "trecho": "R$ 350.000"}
    base.update(c)
    return base


def test_consultas_tem_a_cidade_inteira():
    q = bw.consultas(ALVO)
    assert len(q) == 3
    assert q[0] == "casa à venda 2 quartos Jardim do Café 2 Cambé PR"
    assert "imobiliária" in q[1] and "Jardim" not in q[1]


def test_sites_fora_da_busca():
    assert not bw._site_aceito("https://www.vivareal.com.br/imovel/x")
    assert not bw._site_aceito("https://www.facebook.com/imobiliaria")
    assert not bw._site_aceito("https://venda-imoveis.caixa.gov.br/x")
    assert not bw._site_aceito("https://www.megaleiloes.com.br/x")
    assert bw._site_aceito("https://www.imoveismatriz.com.br/imovel/123")


def test_preco_escrito_de_varios_jeitos():
    assert bw.posicoes_preco(350000, "Valor R$ 350.000,00")
    assert bw.posicoes_preco(350000, "por apenas 350 mil")
    assert bw.posicoes_preco(350000, "preco:350000")
    assert not bw.posicoes_preco(350000, "R$ 1.350.000")


def test_lista_preco_e_area_perto_um_do_outro():
    # Casa 1: preco e area juntos -> prova encontrada.
    assert bw.trecho_do_anuncio(350000, 69, LISTA, lista=True)
    # Preco da casa 1 com a area da casa 2 (Guaiba/Pelotas, 05/12/2026): longe -> recusa.
    assert bw.trecho_do_anuncio(350000, 140, LISTA, lista=True) is None
    # Pagina de um anuncio so: basta estar escrito.
    assert bw.trecho_do_anuncio(350000, 140, LISTA, lista=False)
    # Numero que nao esta na pagina: recusa sempre.
    assert bw.trecho_do_anuncio(360000, 69, LISTA, lista=False) is None


def test_anuncio_bom_entra_no_formato_do_agente1():
    motivo, n = bw.avaliar_anuncio(anuncio(), LISTA, "https://www.imoveismatriz.com.br/casas", True, ALVO, [])
    assert motivo == "", motivo
    assert n["area_terreno"] == 125
    im = bw.montar_anuncio(n, "https://www.imoveismatriz.com.br/casas", 2, ALVO, "Google")
    assert im["origem_busca"] == "web" and im["propertyType"] == "Casas"
    assert im["price"] == 350000 and im["area"] == 69 and im["neighborhood"] == "Jardim do Café 2"
    assert im["url"].endswith("#web-2") and im["source"] == "imoveismatriz.com.br"
    assert im["pricePerSqm"] == round(350000 / 69, 2)


def test_lote_que_nao_esta_na_pagina_sai_mas_o_anuncio_fica():
    motivo, n = bw.avaliar_anuncio(anuncio(area_terreno=300), LISTA, "https://x.com.br/casas", True, ALVO, [])
    assert motivo == "" and n["area_terreno"] is None


def test_anuncios_recusados():
    url = "https://x.com.br/casas"
    casos = [
        (anuncio(tipo="apartamento"), LISTA, "não é casa"),
        (anuncio(finalidade="aluguel"), LISTA, "aluguel"),
        (anuncio(preco=None), LISTA, "sem preço ou área"),
        (anuncio(area_construida=140), LISTA, "preço e área não estão escritos perto um do outro"),
        (anuncio(cidade="Londrina"), LISTA, "outra cidade"),
        (anuncio(bairro=None), LISTA, "sem bairro (não dá para conferir a distância)"),
        (anuncio(), LISTA.replace("Imobiliaria Matriz", "Leilão judicial"), "leilão"),
    ]
    for an, texto, esperado in casos:
        motivo, n = bw.avaliar_anuncio(an, texto, url, True, ALVO, [])
        assert motivo == esperado and n is None, (esperado, motivo)


def test_anuncio_ja_coletado_nao_entra_de_novo():
    coletados = [{"price": 351000, "area": 70}]   # mesmo imovel vindo da base (Athena)
    motivo, _ = bw.avaliar_anuncio(anuncio(), LISTA, "https://x.com.br", True, ALVO, coletados)
    assert motivo == "já estava entre os anúncios coletados", motivo


def test_resposta_da_ia_validada():
    assert bw.validar_resposta_ia('{"anuncios": [{"tipo": "casa"}]}') == [{"tipo": "casa"}]
    assert bw.validar_resposta_ia('texto ```json {"anuncios": []} ```') == []
    assert bw.validar_resposta_ia("nao sei") is None
    assert bw.validar_resposta_ia('{"outra": 1}') is None


def test_sem_chave_nao_busca():
    original = bw.ia.obter_config
    bw.ia.obter_config = lambda nome, padrao="": ""
    try:
        r = bw.buscar_anuncios_web(ALVO, [])
        assert r["status"] == "sem_chave" and r["anuncios"] == []
    finally:
        bw.ia.obter_config = original


def test_fluxo_completo_com_buscador_falso():
    originais = (bw.tem_buscador, bw.buscar_paginas, bw.ler_pagina, bw.extrair_anuncios, bw.paginas_dos_sites)
    bw.tem_buscador = lambda: True
    # o site da Matriz tem uma pagina de casas a venda em Cambe que o Google nao mostrou
    bw.paginas_dos_sites = lambda paginas, alvo: [{"url": "https://www.imoveismatriz.com.br/venda/casa/cambe",
                                                   "buscador": "site"}]
    bw.buscar_paginas = lambda alvo: {"paginas": [{"url": "https://www.imoveismatriz.com.br/casas", "buscador": "Google"},
                                                  {"url": "https://fora.com.br/x", "buscador": "Exa"}],
                                      "buscadores": {"Serper": 3, "Exa": 3}, "erros": []}
    bw.ler_pagina = lambda url, *_: (LISTA, "comum") if "matriz" in url else ("", None)
    bw.extrair_anuncios = lambda url, texto: ([anuncio(), anuncio(preco=520000, area_construida=140, quartos=3,
                                                                  bairro="Centro")], "gemini")
    try:
        r = bw.buscar_anuncios_web(ALVO, [])
    finally:
        bw.tem_buscador, bw.buscar_paginas, bw.ler_pagina, bw.extrair_anuncios, bw.paginas_dos_sites = originais
    assert r["status"] == "ok", r
    # As duas casas da lista entram aqui (a semelhanca fica com o Agente 2 e a zona).
    assert len(r["anuncios"]) == 2 and all(a["origem_busca"] == "web" for a in r["anuncios"])
    assert r["paginas_encontradas"] == 3 and r["paginas_dos_sites"] == 1 and r["paginas_lidas"] == 2
    # a pagina do site traz as mesmas duas casas: nao contam de novo
    assert r["motivos"] == {"página não abriu": 1, "repetido em outra página da internet": 2}
    gravar = bw.resumo_para_gravar(r)
    assert "anuncios" not in gravar and gravar["qtd_anuncios"] == 2


def test_busca_quebrada_nao_derruba_a_avaliacao():
    originais = (bw.tem_buscador, bw.buscar_paginas)
    bw.tem_buscador = lambda: True
    bw.buscar_paginas = lambda alvo: 1 / 0
    try:
        r = bw.buscar_anuncios_web(ALVO, [])
    finally:
        bw.tem_buscador, bw.buscar_paginas = originais
    assert r["status"] == "falhou" and r["erros"]


def test_so_busca_em_oportunidade():
    originais = (pipeline.avaliar_imovel_leilao, bw.tem_buscador)
    bw.tem_buscador = lambda: True
    try:
        ag5 = {"avaliacao_planilha": {"valor_medio_imovel": 500000}}
        pipeline.avaliar_imovel_leilao = lambda r, d: {"decisao": DECISAO_OPORTUNIDADE}
        assert pipeline._deve_buscar_na_web(ag5, {"modalidade": "Venda Online"})
        assert not pipeline._deve_buscar_na_web(ag5, None)          # sem leilao: avaliacao comum
        assert not pipeline._deve_buscar_na_web({}, {"modalidade": "Venda Online"})
        pipeline.avaliar_imovel_leilao = lambda r, d: {"decisao": DECISAO_MARGEM_APERTADA}
        assert not pipeline._deve_buscar_na_web(ag5, {"modalidade": "Venda Online"})
        bw.tem_buscador = lambda: False
        pipeline.avaliar_imovel_leilao = lambda r, d: {"decisao": DECISAO_OPORTUNIDADE}
        assert not pipeline._deve_buscar_na_web(ag5, {"modalidade": "Venda Online"})
    finally:
        pipeline.avaliar_imovel_leilao, bw.tem_buscador = originais


def test_contagem_dos_usados_da_web():
    web = [{"url": "https://a.com.br/casas#web-1"}, {"url": "https://b.com.br/x"}]
    ag5 = {"comparaveis_usados": {"construcao": [{"url": "https://a.com.br/casas#web-1"},
                                                 {"url": "https://www.vivareal.com.br/1"}]}}
    assert pipeline._usados_da_web(ag5, web) == 1


def test_origem_web_so_entra_com_o_circulo_da_zona():
    from agents.comparables import _so_entra_com_circulo
    assert _so_entra_com_circulo({"origem_busca": "web"})
    assert not _so_entra_com_circulo({})


def test_web_do_bairro_do_alvo_conta_na_zona():
    """Santa Maria, 26/12/2026: centro do bairro a 437 m, raio de 400 m; o anuncio do bairro entra."""
    from agents import comparables as ag2
    original = ag2._geocodificar_com_fallback
    # centro do bairro ~437 m ao norte do alvo
    ag2._geocodificar_com_fallback = lambda **k: (-29.6900 + 0.00393, -53.8000, "bairro", "bairro")
    try:
        def classifica(im, bairro_alvo="Dom Antônio Reis"):
            c = ag2._classificar_imovel_na_zona(im, -29.6900, -53.8000, 400, "Santa Maria", "RS")
            return ag2._web_no_bairro_do_alvo(im, c, bairro_alvo)
        web = {"origem_busca": "web", "neighborhood": "DOM ANTONIO REIS"}
        assert classifica(web) == "na_zona" and web["incluido_por_bairro_web"]
        # outro bairro: continua fora
        assert classifica({"origem_busca": "web", "neighborhood": "Centro"}) == "fora_zona"
        # anuncio da base no mesmo bairro: regra de sempre (zona nao verificada)
        assert classifica({"neighborhood": "Dom Antônio Reis"}) == "zona_nao_verificada"
        # rua localizada de verdade fora do raio: vale a distancia medida
        ag2._geocodificar_com_fallback = lambda **k: (-29.6900 + 0.00393, -53.8000, "rua", "rua")
        assert classifica({"origem_busca": "web", "neighborhood": "Dom Antônio Reis",
                           "street": "Rua X"}) == "fora_zona"
    finally:
        ag2._geocodificar_com_fallback = original


def test_leitores_em_ordem_e_serper_limitado():
    """Comum -> Jina -> Serper, e o Serper abre no maximo MAX_PAGINAS_SERPER por avaliacao."""
    import services.busca_web as bw
    originais = (bw._ler_comum, bw._ler_jina, bw._ler_serper)
    texto = "R$ " + "x" * bw.MIN_TEXTO_PAGINA
    chamadas = []
    try:
        bw._ler_comum = lambda u: texto if u == "comum" else ""
        bw._ler_jina = lambda u: texto if u == "jina" else ""
        bw._ler_serper = lambda u: chamadas.append(u) or texto
        cota = bw.CotaSerper()
        assert bw.ler_pagina("comum", cota)[1] == "comum"
        assert bw.ler_pagina("jina", cota)[1] == "Jina"
        assert chamadas == []
        leitores = [bw.ler_pagina(f"dificil{i}", cota)[1] for i in range(5)]
        assert leitores == ["Serper"] * bw.MAX_PAGINAS_SERPER + [None] * (5 - bw.MAX_PAGINAS_SERPER)
        assert len(chamadas) == bw.MAX_PAGINAS_SERPER
        assert bw.ler_pagina("dificil", None)[1] is None
        # texto sem nenhum preco (so o menu do site): passa para o proximo leitor
        bw._ler_comum = lambda u: "menu " * bw.MIN_TEXTO_PAGINA
        assert bw.ler_pagina("jina", None)[1] == "Jina"
    finally:
        bw._ler_comum, bw._ler_jina, bw._ler_serper = originais


def test_links_de_venda_do_site():
    """Cambe, 26/12/2026: so venda, do tipo do alvo, na cidade do alvo; o bairro vem primeiro."""
    site = """
      <a href="/venda/casa/pr/cambe/jardim-silvino">Jd Silvino</a>
      <a href="/venda/casa/pr/cambe/jardim-do-cafe-2">Jd do Cafe 2</a>
      <a href="https://www.imobiliariadedique.com.br/venda/casa/pr/cambe">todas</a>
      <a href="/venda/casa/pr/curitiba/batel">outra cidade</a>
      <a href="/locacao/casa/pr/cambe/centro">aluguel</a>
      <a href="/venda/apartamento/pr/cambe/centro">apartamento</a>
      <a href="/imovel/casa-a-venda-em-cambe-691">um imovel so</a>
      <a href="https://outro-site.com.br/venda/casa/cambe">outro site</a>"""
    links = bw.links_de_venda(site, "https://www.imobiliariadedique.com.br/", ALVO)
    assert links[0] == "https://www.imobiliariadedique.com.br/venda/casa/pr/cambe/jardim-do-cafe-2", links
    assert len(links) == bw.LINKS_POR_SITE
    assert all("cambe" in u and "/venda/casa/" in u for u in links)
    assert bw.links_de_venda(site, "https://www.imobiliariadedique.com.br/", {**ALVO, "cidade": ""}) == []


if __name__ == "__main__":
    testes = [(n, f) for n, f in sorted(globals().items()) if n.startswith("test_") and callable(f)]
    falhas = 0
    for nome, fn in testes:
        try:
            fn()
            print(f"OK    {nome}")
        except Exception as e:
            falhas += 1
            print(f"FALHA {nome}: {type(e).__name__}: {e}")
    print(f"\n{len(testes) - falhas}/{len(testes)} testes passaram")
    sys.exit(1 if falhas else 0)
