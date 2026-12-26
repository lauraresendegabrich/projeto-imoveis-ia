"""
Busca de anuncios de imobiliarias locais na web (Proposta 2 do professor)
========================================================================

Quando a avaliacao de um imovel da CAIXA sai "Oportunidade", o pipeline chama
`buscar_anuncios_web`: busca na internet anuncios do mesmo tipo de imovel no bairro e na
cidade, fora dos portais que ja estao na base (Athena). Os anuncios aprovados aqui voltam
para o Agente 2 como se tivessem sido coletados, com origem_busca="web": passam pela
mesma pre-classificacao e pela IA de comparaveis, e so entram no calculo se o circulo da
zona confirmar a distancia (como os de "proximidade" e "cidade").

Decisoes (usuaria e professor, 03/12/2026 e 26/12/2026):
  - so roda quando a decisao sai "Oportunidade"; os anuncios entram na conta e o valor e
    a decisao sao refeitos (a decisao nova vale, mesmo que caia);
  - anuncios sem a area do terreno tambem entram (sem lote o Agente 5 usa preco/area);
  - paginas com lista de anuncios valem, desde que o preco e a area de cada anuncio
    aparecam escritos perto um do outro na pagina (teste de 26/12/2026: so com paginas de
    um anuncio entraram 3 anuncios em 4 imoveis; com a lista e a checagem, 133).

Buscadores (teste de 26/12/2026 em Cambe, Santa Maria, Pelotas e Santo Angelo):
  - Google pelo SerpApi; se falhar ou acabar a cota, pelo Serper; se os dois falharem, Tavily
    (SerpApi primeiro porque renova 250 buscas por mes; os 2.500 creditos do Serper sao de
    uma vez so e ficam de reserva; decisao da usuaria, 26/12/2026);
  - Exa junto, porque acha imobiliarias que o Google nao mostra (quase nao repete);
  - o Apify achou o mesmo que o Google, mas levava ~7 minutos por imovel: ficou de fora.
Leitura da pagina: leitor comum (gratis); se vier vazia (site feito em JavaScript ou
bloqueio), o Jina Reader, gratis e sem chave (26/12/2026: abriu 10 de 11 paginas que o
comum nao abriu em Cambe e Santa Maria; antes era o leitor do Serper, que gastava 2
creditos por pagina; troca decidida pela usuaria). Se o Jina tambem falhar, o leitor do
Serper, no maximo MAX_PAGINAS_SERPER por avaliacao (decisao da usuaria, 26/12/2026).

A IA so copia numeros da pagina: o numero que ela devolve so vale se estiver escrito no
texto (Guaiba e Pelotas, 05/12/2026: com lista de anuncios, a IA misturou o preco de um
anuncio com a area de outro e dois leiloes entraram; dai a checagem "perto um do outro").
Nenhuma chave, falha de buscador ou de IA quebra a avaliacao: volta status "falhou" ou
"sem_chave" e o pipeline segue com o resultado de antes.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import requests

from services import ia

logger = logging.getLogger("busca_web")

# ── Constantes (um lugar so) ────────────────────────────────────────────────
RESULTADOS_POR_BUSCA = 10        # links pedidos a cada buscador por consulta
MAX_PAGINAS_GOOGLE = 12          # paginas do Google lidas por imovel
MAX_PAGINAS_EXA = 12             # paginas do Exa lidas por imovel
# Abrir o site de cada imobiliaria achada (decisao da usuaria, 26/12/2026): Cambe, o link da
# Dedique no Google dava "pagina nao encontrada", mas a pagina inicial do site tinha "casas a
# venda em Cambe" por bairro (+18 anuncios aprovados em Cambe, +3 em Santa Maria).
MAX_SITES_ABERTOS = 10           # paginas iniciais abertas por imovel
LINKS_POR_SITE = 2               # paginas de venda seguidas em cada site
JANELA_PRECO_AREA = 400          # caracteres: preco e area do mesmo anuncio ficam perto
MIN_TEXTO_PAGINA = 300           # menos que isso: pagina vazia (JavaScript ou bloqueio)
MAX_TEXTO_IA = 45000             # caracteres da pagina mandados a IA (Gemini)
MAX_TEXTO_IA_GROQ = 12000        # Groq gratis: 8.000 tokens por minuto no gpt-oss-120b (26/12/2026)
MAX_ANUNCIOS_POR_PAGINA = 30
TEMPO_MAX_S = 240                # passou disso, para de ler paginas e usa o que ja leu
LEITURAS_PARALELAS = 8
IA_PARALELAS = 3
TIMEOUT_BUSCA_S = 40
TIMEOUT_PAGINA_S = 25
# Jina Reader sem chave: limite de ~20 pedidos por minuto; poucas leituras ao mesmo tempo.
JINA_PARALELAS = 3
TIMEOUT_JINA_S = 60
# Leitor do Serper (2 creditos por pagina, creditos de uma vez so): ultimo recurso.
MAX_PAGINAS_SERPER = 3
# Diferenca maxima para considerar o mesmo anuncio de um ja coletado (preco e area).
TOLERANCIA_PRECO_REPETIDO = 0.005
TOLERANCIA_AREA_REPETIDO = 0.05

ORIGEM_WEB = "web"

# Portais que ja estao na base (Athena): o que vier deles ja foi coletado.
PORTAIS_DA_BASE = ("vivareal.com.br", "chavesnamao.com.br", "imovelweb.com.br", "lugarcerto.com.br")
# Sites que pedem login ou nao trazem anuncio legivel.
SITES_SEM_ANUNCIO = ("facebook.com", "instagram.com", "tiktok.com", "youtube.com", "linkedin.com",
                     "olx.com.br", "twitter.com", "x.com", "pinterest.com", "wikipedia.org")
# Portais de leilao: os anuncios deles nunca sao preco de mercado.
SITES_DE_LEILAO = ("caixa.gov.br", "leilao", "leiloes", "leiloeiro", "zukerman", "megaleiloes",
                   "superbid", "sold.com.br", "resale.com.br")

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0 Safari/537.36", "Accept-Language": "pt-BR,pt;q=0.9"}

PALAVRA_TIPO = {"Casas": "casa", "Apartamentos": "apartamento"}


# ─────────────────────────────────────────────────────────────────────────────
# Consultas e buscadores
# ─────────────────────────────────────────────────────────────────────────────

def consultas(imovel_alvo: dict) -> list[str]:
    """
    As 3 buscas do imovel. A da cidade inteira e necessaria: em Cambe (05/12/2026) as
    imobiliarias da planilha do professor (Matriz e Dedique) so apareceram buscando a cidade.
    """
    tipo = PALAVRA_TIPO.get(imovel_alvo.get("propertyType"), "casa")
    cidade, uf, bairro = imovel_alvo.get("cidade") or "", imovel_alvo.get("estado") or "", imovel_alvo.get("bairro") or ""
    quartos = imovel_alvo.get("bedrooms")
    q = f"{quartos} quartos " if quartos else ""
    plural = "apartamentos" if tipo == "apartamento" else "casas"
    return [f"{tipo} à venda {q}{bairro} {cidade} {uf}".replace("  ", " ").strip(),
            f"{tipo} à venda {cidade} {uf} imobiliária",
            f"imobiliária {cidade} {uf} {plural} à venda"]


def _buscar_serper(consulta: str) -> list[str]:
    chave = ia.obter_config("SERPER_API_KEY")
    if not chave:
        raise RuntimeError("SERPER_API_KEY nao configurada")
    r = requests.post("https://google.serper.dev/search", timeout=TIMEOUT_BUSCA_S, headers={"X-API-KEY": chave},
                      json={"q": consulta, "gl": "br", "hl": "pt-br", "num": RESULTADOS_POR_BUSCA})
    r.raise_for_status()
    return [x.get("link") for x in r.json().get("organic", []) if x.get("link")]


def _buscar_serpapi(consulta: str) -> list[str]:
    chave = ia.obter_config("SERPAPI_API_KEY")
    if not chave:
        raise RuntimeError("SERPAPI_API_KEY nao configurada")
    r = requests.get("https://serpapi.com/search.json", timeout=TIMEOUT_BUSCA_S,
                     params={"engine": "google", "q": consulta, "gl": "br", "hl": "pt-br",
                             "num": RESULTADOS_POR_BUSCA, "api_key": chave})
    r.raise_for_status()
    return [x.get("link") for x in r.json().get("organic_results", []) if x.get("link")]


def _buscar_tavily(consulta: str) -> list[str]:
    chave = ia.obter_config("TAVILY_API_KEY")
    if not chave:
        raise RuntimeError("TAVILY_API_KEY nao configurada")
    r = requests.post("https://api.tavily.com/search", timeout=TIMEOUT_BUSCA_S,
                      headers={"Authorization": f"Bearer {chave}"},
                      json={"query": consulta, "max_results": RESULTADOS_POR_BUSCA, "search_depth": "basic",
                            "country": "brazil", "exclude_domains": list(PORTAIS_DA_BASE)})
    r.raise_for_status()
    return [x.get("url") for x in r.json().get("results", []) if x.get("url")]


def _buscar_exa(consulta: str) -> list[str]:
    chave = ia.obter_config("EXA_API_KEY")
    if not chave:
        raise RuntimeError("EXA_API_KEY nao configurada")
    r = requests.post("https://api.exa.ai/search", timeout=TIMEOUT_BUSCA_S, headers={"x-api-key": chave},
                      json={"query": consulta, "numResults": RESULTADOS_POR_BUSCA, "type": "auto",
                            "userLocation": "BR", "excludeDomains": list(PORTAIS_DA_BASE)})
    r.raise_for_status()
    return [x.get("url") for x in r.json().get("results", []) if x.get("url")]


# Ordem do grupo "Google": o primeiro que responder vale para a consulta. SerpApi antes
# do Serper para gastar primeiro a cota que renova todo mes (usuaria, 26/12/2026).
BUSCADORES_GOOGLE = (("SerpApi", _buscar_serpapi), ("Serper", _buscar_serper), ("Tavily", _buscar_tavily))


def _sem_segredo(texto) -> str:
    """Mensagem de erro sem chaves (o SerpApi leva a chave na URL)."""
    return re.sub(r"(api_key|token|key)=[^&\s]+", r"\1=***", str(texto))[:160]


def _buscar_grupo_google(consulta: str, erros: list[str]) -> tuple[list[str], str | None]:
    for nome, buscar in BUSCADORES_GOOGLE:
        try:
            return buscar(consulta), nome
        except Exception as e:
            erros.append(f"{nome}: {_sem_segredo(e)}")
    return [], None


def _site_aceito(url: str) -> bool:
    dominio = urlparse(url or "").netloc.lower()
    if not dominio:
        return False
    return not any(s in dominio for s in PORTAIS_DA_BASE + SITES_SEM_ANUNCIO + SITES_DE_LEILAO)


def buscar_paginas(imovel_alvo: dict) -> dict:
    """
    {"paginas": [{"url", "buscador"}], "buscadores": {...}, "erros": [...]}: ate
    MAX_PAGINAS_GOOGLE do grupo Google e MAX_PAGINAS_EXA do Exa, sem repetir.
    """
    erros: list[str] = []
    google, exa, usados = [], [], {}
    for consulta in consultas(imovel_alvo):
        links, nome = _buscar_grupo_google(consulta, erros)
        if nome:
            usados[nome] = usados.get(nome, 0) + 1
        google += links
        try:
            exa += _buscar_exa(consulta)
            usados["Exa"] = usados.get("Exa", 0) + 1
        except Exception as e:
            erros.append(f"Exa: {_sem_segredo(e)}")
    paginas, vistos = [], set()
    for lista, limite, rotulo in ((google, MAX_PAGINAS_GOOGLE, "Google"), (exa, MAX_PAGINAS_EXA, "Exa")):
        n = 0
        for url in lista:
            chave = url.split("#")[0].rstrip("/")
            if n >= limite or chave in vistos or not _site_aceito(url):
                continue
            vistos.add(chave)
            paginas.append({"url": url, "buscador": rotulo})
            n += 1
    return {"paginas": paginas, "buscadores": usados, "erros": erros}


def _slug(texto) -> str:
    return re.sub(r"[^a-z0-9]+", "-", _norm(texto)).strip("-")


_RE_VENDA = re.compile(r"(venda|comprar|vender)")
_RE_ALUGUEL = re.compile(r"(locacao|alugar|aluguel|temporada)")


def links_de_venda(conteudo_html: str, raiz: str, imovel_alvo: dict) -> list[str]:
    """
    Links do proprio site para a lista de imoveis a venda do tipo do alvo NA CIDADE do alvo
    (o nome da cidade no endereco do link; os do bairro vem primeiro). Sem aluguel e sem
    pagina de um imovel so. No teste de 26/12/2026, metade dos links sem a cidade eram de
    Curitiba, Vitoria e Campinas e nenhum anuncio deles servia.
    """
    dominio = urlparse(raiz).netloc
    tipo = PALAVRA_TIPO.get(imovel_alvo.get("propertyType"), "casa")
    cidade, bairro = _slug(imovel_alvo.get("cidade")), _slug(imovel_alvo.get("bairro"))
    if not cidade:
        return []
    candidatos = {}
    for m in re.finditer(r'href=["\']([^"\'#]+)["\']', conteudo_html or ""):
        url = urljoin(raiz, html.unescape(m.group(1)))
        partes = urlparse(url)
        caminho = _slug(partes.path + " " + partes.query)
        if (partes.netloc != dominio or tipo not in caminho or cidade not in caminho
                or not _RE_VENDA.search(caminho) or _RE_ALUGUEL.search(caminho)
                or "/imovel/" in partes.path.lower()):
            continue
        nota = (2 if bairro and bairro in caminho else 0) - len(caminho) / 1000
        candidatos[url.rstrip("/")] = max(nota, candidatos.get(url.rstrip("/"), -99))
    return [u for u, _ in sorted(candidatos.items(), key=lambda x: -x[1])][:LINKS_POR_SITE]


def paginas_dos_sites(paginas: list[dict], imovel_alvo: dict) -> list[dict]:
    """Abre a pagina inicial de cada site achado e devolve as paginas de venda que ainda nao estao na lista."""
    raizes = []
    for p in paginas:
        partes = urlparse(p["url"])
        raiz = f"{partes.scheme}://{partes.netloc}/"
        if raiz not in raizes:
            raizes.append(raiz)
    raizes = raizes[:MAX_SITES_ABERTOS]

    def _abrir(raiz):
        try:
            r = requests.get(raiz, headers=UA, timeout=TIMEOUT_PAGINA_S)
            return links_de_venda(r.text, r.url or raiz, imovel_alvo) if r.status_code == 200 else []
        except Exception:
            return []

    with ThreadPoolExecutor(LEITURAS_PARALELAS) as ex:
        achados = list(ex.map(_abrir, raizes))
    vistos = {p["url"].split("#")[0].rstrip("/") for p in paginas}
    novas = []
    for links in achados:
        for url in links:
            if url not in vistos and _site_aceito(url):
                vistos.add(url)
                novas.append({"url": url, "buscador": "site"})
    return novas


# ─────────────────────────────────────────────────────────────────────────────
# Leitura da pagina
# ─────────────────────────────────────────────────────────────────────────────

class _Texto(HTMLParser):
    """Texto visivel do HTML (mais os dados estruturados ld+json, que trazem preco e area)."""

    def __init__(self):
        super().__init__()
        self.partes, self.pular, self.ld = [], 0, False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style", "noscript", "svg"):
            self.pular += 1
            self.ld = tag == "script" and dict(attrs).get("type") == "application/ld+json"
        elif tag in ("br", "p", "div", "li", "tr", "h1", "h2", "h3", "h4", "section", "article"):
            self.partes.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style", "noscript", "svg") and self.pular:
            self.pular -= 1
            self.ld = False

    def handle_data(self, dado):
        if not self.pular or self.ld:
            self.partes.append(dado)


def _limpar(texto: str | None) -> str:
    texto = re.sub(r"[ \t\r\f\v]+", " ", texto or "")
    return re.sub(r"\s*\n\s*", "\n", texto).strip()


def texto_do_html(conteudo: str) -> str:
    leitor = _Texto()
    leitor.feed(conteudo or "")
    return _limpar(html.unescape(" ".join(leitor.partes)))


def _ler_comum(url: str) -> str:
    try:
        r = requests.get(url, headers=UA, timeout=TIMEOUT_PAGINA_S)
        if r.status_code != 200:
            return ""
        if not r.encoding or r.encoding.lower() == "iso-8859-1":
            r.encoding = r.apparent_encoding
        return texto_do_html(r.text)
    except Exception:
        return ""


_SEMAFORO_JINA = threading.Semaphore(JINA_PARALELAS)


def _ler_jina(url: str) -> str:
    """Jina Reader (r.jina.ai): abre a pagina num navegador e devolve o texto. Gratis, sem chave."""
    try:
        with _SEMAFORO_JINA:
            r = requests.get("https://r.jina.ai/" + url, timeout=TIMEOUT_JINA_S,
                             headers={"X-Return-Format": "text"})
        return _limpar(r.text) if r.ok else ""
    except Exception:
        return ""


def _ler_serper(url: str) -> str:
    chave = ia.obter_config("SERPER_API_KEY")
    if not chave:
        return ""
    try:
        r = requests.post("https://scrape.serper.dev", timeout=TIMEOUT_PAGINA_S * 2, headers={"X-API-KEY": chave},
                          json={"url": url})
        return _limpar(r.json().get("text")) if r.ok else ""
    except Exception:
        return ""


class CotaSerper:
    """Quantas paginas o leitor do Serper ainda pode abrir nesta avaliacao."""

    def __init__(self, maximo: int = MAX_PAGINAS_SERPER):
        self.restam, self._trava = maximo, threading.Lock()

    def pegar(self) -> bool:
        with self._trava:
            if self.restam <= 0:
                return False
            self.restam -= 1
            return True


def _tem_anuncio(texto: str) -> bool:
    """
    A leitura so vale se trouxe texto e algum preco. Dedique (Cambe, 26/12/2026): o Jina
    trouxe 966 caracteres do menu e nenhum preco (os anuncios carregam depois); sem esta
    checagem, a pagina contava como lida e o proximo leitor nem era tentado.
    """
    return len(texto) >= MIN_TEXTO_PAGINA and "R$" in texto


def ler_pagina(url: str, cota_serper: CotaSerper | None = None) -> tuple[str, str | None]:
    """
    (texto, leitor): leitor comum; se vier vazia, o Jina; se o Jina falhar e ainda houver
    cota, o Serper. ("", None) sem texto.
    """
    texto = _ler_comum(url)
    if _tem_anuncio(texto):
        return texto, "comum"
    texto = _ler_jina(url)
    if _tem_anuncio(texto):
        return texto, "Jina"
    if cota_serper is not None and cota_serper.pegar():
        texto = _ler_serper(url)
        if _tem_anuncio(texto):
            return texto, "Serper"
    return "", None


# ─────────────────────────────────────────────────────────────────────────────
# IA: le os anuncios da pagina (so copia; os numeros sao conferidos depois)
# ─────────────────────────────────────────────────────────────────────────────

PROMPT = """Voce le o texto de uma pagina de imobiliaria ou portal. Liste os anuncios de imoveis que aparecem nela.
Regras: copie os numeros exatamente como estao no texto; se um dado nao estiver escrito, use null. Nunca estime.
Para cada anuncio devolva:
{"tipo": "casa|apartamento|terreno|comercial|outro", "finalidade": "venda|aluguel|desconhecida",
 "preco": numero em reais ou null, "area_construida": m2 ou null, "area_terreno": m2 ou null, "quartos": inteiro ou null,
 "rua": nome da rua (sem o numero) se estiver escrito, ou null, "bairro": texto ou null, "cidade": texto ou null,
 "trecho": ate 200 caracteres copiados do texto onde aparece o preco}
Responda so JSON: {"anuncios": [ ... ]} (no maximo %d; lista vazia se nao houver anuncio).

TEXTO DA PAGINA (%s):
%s"""


def _ia_gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types
    cliente = genai.Client(api_key=ia.chave_gemini())
    resposta = cliente.models.generate_content(
        model=ia.modelo("GEMINI_MODELO"), contents=prompt,
        config=types.GenerateContentConfig(temperature=0, response_mime_type="application/json"))
    return resposta.text or ""


def _ia_groq(prompt: str, nome: str) -> str:
    chave = ia.chave_groq(nome)
    if not chave:
        raise RuntimeError(f"{nome}: chave nao configurada")
    r = requests.post("https://api.groq.com/openai/v1/chat/completions", timeout=90,
                      headers={"Authorization": f"Bearer {chave}"},
                      json={"model": ia.modelo_texto(nome, grande=True), "temperature": 0,
                            "response_format": {"type": "json_object"},
                            "messages": [{"role": "user", "content": prompt}]})
    if r.status_code >= 400:
        raise RuntimeError(f"Error code: {r.status_code} - {r.text[:200]}")
    return r.json()["choices"][0]["message"]["content"] or ""


def _ia_texto(nome: str, prompt: str) -> str:
    if nome == "gemini":
        return _ia_gemini(prompt)
    if ia.provedor_de(nome) == "groq":
        return _ia_groq(prompt, nome)
    return ia.chamar_openai_compativel(nome, ia.modelo_texto(nome), [{"role": "user", "content": prompt}],
                                       max_tokens=4000, json_object=True, timeout_s=90)


def validar_resposta_ia(texto: str) -> list[dict] | None:
    """Lista de anuncios da resposta da IA, ou None se a resposta nao for o JSON pedido."""
    try:
        dados = json.loads(texto)
    except (TypeError, ValueError):
        m = re.search(r"\{.*\}", texto or "", re.S)
        if not m:
            return None
        try:
            dados = json.loads(m.group(0))
        except ValueError:
            return None
    if not isinstance(dados, dict) or not isinstance(dados.get("anuncios"), list):
        return None
    return [a for a in dados["anuncios"] if isinstance(a, dict)][:MAX_ANUNCIOS_POR_PAGINA]


def extrair_anuncios(url: str, texto: str) -> tuple[list[dict] | None, str | None]:
    """(anuncios, ia_que_respondeu); (None, None) se nenhuma IA da ORDEM_BUSCA_WEB respondeu."""
    for nome in ia.ordem("ORDEM_BUSCA_WEB"):
        limite = MAX_TEXTO_IA_GROQ if ia.provedor_de(nome) == "groq" else MAX_TEXTO_IA
        prompt = PROMPT % (MAX_ANUNCIOS_POR_PAGINA, url, texto[:limite])
        try:
            resposta = ia.com_regra_429(lambda: _ia_texto(nome, prompt), f"busca web ({nome})")
        except Exception as e:
            logger.info(f"[BuscaWeb] {nome} falhou: {type(e).__name__}: {_sem_segredo(e)[:100]}")
            continue
        anuncios = validar_resposta_ia(resposta)
        if anuncios is not None:
            return anuncios, nome
        logger.info(f"[BuscaWeb] {nome}: resposta fora do formato; proxima IA")
    return None, None


# ─────────────────────────────────────────────────────────────────────────────
# Checagens: numero escrito na pagina, perto um do outro
# ─────────────────────────────────────────────────────────────────────────────

def _numero(valor) -> float | None:
    if valor in (None, "") or isinstance(valor, bool):
        return None
    try:
        n = float(valor) if isinstance(valor, (int, float)) else float(str(valor).replace(",", "."))
    except ValueError:
        return None
    return n if n > 0 else None


def _norm(texto) -> str:
    texto = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", " ", texto).strip()


def posicoes_preco(preco: float, texto: str) -> list[int]:
    """Onde o preco aparece escrito ("350.000", "350000" ou "R$ 350 mil")."""
    v = int(round(preco))
    formas = {f"{v:,}".replace(",", "."), str(v)}
    if v % 1000 == 0:
        formas.add(f"{v // 1000} mil")
    pos = []
    for forma in formas:
        pos += [m.start() for m in re.finditer(rf"(?<![\d.]){re.escape(forma)}(?![\d])", texto)]
    return sorted(set(pos))


def area_escrita(area: float, texto: str) -> bool:
    """A area aparece seguida de m/m²/metros ("72,90 m²", "73m2", "1.200 m²")."""
    if float(area).is_integer():
        formas = {str(int(area)), f"{int(area):,}".replace(",", ".")}
    else:
        formas = {f"{area:.2f}".replace(".", ","), f"{area:.1f}".replace(".", ","), f"{area:.2f}", str(area)}
    return any(re.search(rf"(?<![\d.,]){re.escape(f)}(?:[.,]\d+)?\s*(m|metro)", texto, re.I) for f in formas)


def trecho_do_anuncio(preco: float, area: float, texto: str, lista: bool) -> str | None:
    """
    O pedaco da pagina que prova o anuncio, ou None se a prova falhar:
      - pagina de um anuncio: preco e area escritos em qualquer lugar;
      - pagina de lista: area escrita a ate JANELA_PRECO_AREA caracteres do preco.
    """
    posicoes = posicoes_preco(preco, texto)
    if not posicoes:
        return None
    if not lista:
        return texto if area_escrita(area, texto) else None
    for p in posicoes:
        janela = texto[max(0, p - JANELA_PRECO_AREA): p + JANELA_PRECO_AREA]
        if area_escrita(area, janela):
            return janela
    return None


def _eh_leilao(trecho: str, url: str) -> bool:
    from agents.collector import _eh_leilao as eh_leilao_coletor
    return eh_leilao_coletor({"title": "", "description": trecho, "source": url})


def _ja_coletado(preco: float, area: float, coletados: list[dict]) -> bool:
    for c in coletados:
        p, a = _numero(c.get("price") or c.get("preco")), _numero(c.get("area"))
        if p and a and abs(p - preco) / preco <= TOLERANCIA_PRECO_REPETIDO and abs(a - area) / area <= TOLERANCIA_AREA_REPETIDO:
            return True
    return False


def avaliar_anuncio(anuncio: dict, texto: str, url: str, lista: bool, imovel_alvo: dict,
                    coletados: list[dict]) -> tuple[str, dict | None]:
    """
    (motivo, anuncio_normalizado): motivo "" quando entra. So confere se e um anuncio
    valido e verdadeiro; a semelhanca com o imovel e a distancia ficam com o Agente 2 e a
    zona, como para os outros anuncios.
    """
    tipo_alvo = PALAVRA_TIPO.get(imovel_alvo.get("propertyType"), "casa")
    preco, area, lote = _numero(anuncio.get("preco")), _numero(anuncio.get("area_construida")), _numero(anuncio.get("area_terreno"))
    if (anuncio.get("tipo") or "") != tipo_alvo:
        return f"não é {tipo_alvo}", None
    if anuncio.get("finalidade") == "aluguel":
        return "aluguel", None
    if not preco or not area:
        return "sem preço ou área", None
    trecho = trecho_do_anuncio(preco, area, texto, lista)
    if trecho is None:
        return ("preço e área não estão escritos perto um do outro" if lista
                else "preço ou área não estão escritos na página"), None
    if lote and not area_escrita(lote, trecho):
        lote = None   # lote que a IA nao copiou da pagina: o anuncio entra sem ele
    cidade = anuncio.get("cidade")
    if cidade and _norm(cidade) != _norm(imovel_alvo.get("cidade")):
        return "outra cidade", None
    if not anuncio.get("bairro"):
        return "sem bairro (não dá para conferir a distância)", None
    if _eh_leilao(f"{anuncio.get('trecho') or ''} {trecho[:4000]}", url):
        return "leilão", None
    if _ja_coletado(preco, area, coletados):
        return "já estava entre os anúncios coletados", None
    try:
        quartos = int(anuncio.get("quartos")) if anuncio.get("quartos") not in (None, "") else None
    except (TypeError, ValueError):
        quartos = None
    # Rua so se estiver escrita perto do anuncio: com ela a zona mede a distancia de verdade;
    # sem ela, so o centro do bairro (Santa Maria, 26/12/2026: centro do bairro a 437 m do
    # imovel, raio de 400 m, e nenhum dos 59 anuncios da web entrou).
    rua = str(anuncio.get("rua") or "").strip()
    if rua and _norm(rua) not in _norm(trecho):
        rua = ""
    return "", {"preco": preco, "area": area, "area_terreno": lote, "quartos": quartos, "rua": rua or None,
                "bairro": str(anuncio["bairro"]).strip(), "trecho": str(anuncio.get("trecho") or "")[:200]}


def montar_anuncio(n: dict, url: str, indice: int, imovel_alvo: dict, buscador: str) -> dict:
    """Anuncio no formato dos coletados pelo Agente 1 (o Agente 2 le estes campos)."""
    dominio = urlparse(url).netloc.lower().removeprefix("www.")
    tipo = imovel_alvo.get("propertyType") or "Casas"
    preco_txt = f"R$ {n['preco']:,.0f}".replace(",", ".")
    # O #web-N deixa cada anuncio de uma pagina de lista com link proprio (o navegador ignora).
    link = f"{url.split('#')[0]}#web-{indice}" if indice else url
    return {
        "id": "web:" + hashlib.md5(link.encode()).hexdigest()[:16],
        "title": f"{PALAVRA_TIPO.get(tipo, 'casa').capitalize()} à venda — {n['bairro']} ({dominio})",
        "description": n["trecho"],
        "price": n["preco"],
        "priceFormatted": preco_txt,
        "transactionType": "sale",
        "propertyType": tipo,
        "area": n["area"],
        "area_terreno": n["area_terreno"],
        "bedrooms": n["quartos"],
        "neighborhood": n["bairro"],
        "city": imovel_alvo.get("cidade"),
        "state": imovel_alvo.get("estado"),
        "street": n.get("rua"),
        "images": [],
        "imageCount": 0,
        "url": link,
        "pricePerSqm": round(n["preco"] / n["area"], 2),
        "source": dominio,
        "origem_busca": ORIGEM_WEB,
        "buscador_web": buscador,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Entrada
# ─────────────────────────────────────────────────────────────────────────────

def tem_buscador() -> bool:
    return any(ia.obter_config(v) for v in ("SERPER_API_KEY", "SERPAPI_API_KEY", "TAVILY_API_KEY", "EXA_API_KEY"))


def buscar_anuncios_web(imovel_alvo: dict, imoveis_coletados: list[dict]) -> dict:
    """
    Busca, le e confere os anuncios da web para o imovel. Devolve:
      status: "ok" | "sem_anuncios" | "sem_chave" | "falhou";
      anuncios: no formato do Agente 1 (origem_busca="web"), prontos para o Agente 2;
      paginas_encontradas, paginas_lidas, motivos {motivo: quantos}, buscadores, erros, tempo_s.
    Nunca levanta excecao.
    """
    inicio = time.time()
    resumo = {"status": "falhou", "anuncios": [], "paginas_encontradas": 0, "paginas_lidas": 0,
              "motivos": {}, "buscadores": {}, "erros": [], "tempo_s": 0.0}
    if not tem_buscador():
        resumo["status"] = "sem_chave"
        return resumo
    try:
        busca = buscar_paginas(imovel_alvo)
        resumo["buscadores"], resumo["erros"] = busca["buscadores"], busca["erros"]
        paginas = busca["paginas"]
        if not paginas:
            resumo["status"] = "sem_anuncios" if busca["buscadores"] else "falhou"
            return resumo
        do_site = paginas_dos_sites(paginas, imovel_alvo)
        paginas = paginas + do_site
        resumo["paginas_encontradas"] = len(paginas)
        resumo["paginas_dos_sites"] = len(do_site)

        cota = CotaSerper()
        with ThreadPoolExecutor(LEITURAS_PARALELAS) as ex:
            textos = list(ex.map(lambda p: ler_pagina(p["url"], cota), paginas))

        def _extrair(i):
            if time.time() - inicio > TEMPO_MAX_S or not textos[i][0]:
                return None, None
            return extrair_anuncios(paginas[i]["url"], textos[i][0])

        with ThreadPoolExecutor(IA_PARALELAS) as ex:
            extraidos = list(ex.map(_extrair, range(len(paginas))))

        motivos, aceitos = {}, []
        for pagina, (texto, _leitor), (anuncios, _ia) in zip(paginas, textos, extraidos):
            if not texto:
                motivos["página não abriu"] = motivos.get("página não abriu", 0) + 1
                continue
            if anuncios is None:
                motivos["IA não leu a página"] = motivos.get("IA não leu a página", 0) + 1
                continue
            resumo["paginas_lidas"] += 1
            lista = len(anuncios) > 1
            for i, anuncio in enumerate(anuncios):
                motivo, n = avaliar_anuncio(anuncio, texto, pagina["url"], lista, imovel_alvo, imoveis_coletados)
                if not motivo and _ja_coletado(n["preco"], n["area"], aceitos):
                    motivo = "repetido em outra página da internet"
                if motivo:
                    motivos[motivo] = motivos.get(motivo, 0) + 1
                    continue
                aceitos.append(montar_anuncio(n, pagina["url"], i if lista else 0, imovel_alvo, pagina["buscador"]))
        resumo["motivos"] = motivos
        resumo["anuncios"] = aceitos
        resumo["status"] = "ok" if aceitos else "sem_anuncios"
    except Exception as e:   # nunca derruba a avaliacao
        logger.warning(f"[BuscaWeb] falhou: {type(e).__name__}: {_sem_segredo(e)}")
        resumo["erros"].append(f"{type(e).__name__}: {_sem_segredo(e)}")
        resumo["status"] = "falhou"
    finally:
        resumo["tempo_s"] = round(time.time() - inicio, 1)
    logger.info(f"[BuscaWeb] {resumo['status']}: {len(resumo['anuncios'])} anuncio(s) de "
                f"{resumo['paginas_lidas']}/{resumo['paginas_encontradas']} pagina(s) em {resumo['tempo_s']}s")
    return resumo


def resumo_para_gravar(resumo: dict) -> dict:
    """O resumo sem a lista completa dos anuncios (ela ja vai nos comparaveis)."""
    return {k: v for k, v in resumo.items() if k != "anuncios"} | {"qtd_anuncios": len(resumo.get("anuncios") or [])}
