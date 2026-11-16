"""Perguntas que o cardápio não responde sozinho.

Preço, sabores, pagamento, taxa, prazo, horário e endereço — sempre com
dado do catálogo ou da configuração, nunca com texto do modelo.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

from app import textos as r
from app.dominio import Cart, CatalogSnapshot, normalize

# ---------------------------------------------------------------------------
# Perguntas que o cardápio não responde
# ---------------------------------------------------------------------------

#: Palavras que identificam o assunto sem margem para dúvida. É o contrário de
#: depender de palavra-chave para ENTENDER o cliente: aqui a IA já entendeu que
#: é uma pergunta, e isto só conserta a etiqueta errada que ela colou nela.
_PISTAS = {
    "pagamento": (
        "pagamento", "pagar", "pix", "cartao", "credito", "debito",
        "dinheiro", "especie", "maquininha", "vale refeicao", "vr",
    ),
    "taxa_entrega": ("taxa", "frete", "entrega custa", "cobra pra entregar"),
    "prazo": ("demora", "quanto tempo", "prazo", "chega que horas", "leva quanto"),
    "horario": ("horario", "que horas", "abre", "fecha", "aberto", "funciona ate"),
    "endereco_loja": ("onde fica", "endereco da loja", "endereco de voces", "fica onde"),
    "area_entrega": ("entregam em", "entrega em", "atendem o", "chega no bairro"),
    # Preço e sabores estavam faltando, e eram as duas perguntas mais comuns:
    # em conversa real "quanto tá o gelato aí?" e "vocês têm algum sabor sem
    # lactose?" foram respondidas com "não sei" — com o catálogo na mão.
    "preco": (
        "quanto custa", "quanto ta", "quanto sai", "qual o preco", "qual o valor",
        "precos", "tabela de preco", "quais tamanhos", "que tamanhos",
        "quais os tamanhos", "tamanhos tem", "quais os potes", "que potes",
        "tamanhos de pote",
    ),
    "sabores": (
        "quais sabores", "que sabores", "quais os sabores", "sabores tem",
        "sabores de hoje", "lista de sabores", "sem lactose", "com lactose",
        "tem sabor", "quais opcoes de sabor", "intoleran", "alergi",
    ),
}


def _assunto(topic: str | None, texto: str) -> str | None:
    """O assunto da pergunta: o texto tem a palavra final sobre o palpite da IA."""
    for assunto, pistas in _PISTAS.items():
        if any(pista in texto for pista in pistas):
            return assunto
    return topic


def answer(
    *,
    topic: str | None,
    question: str,
    raw_text: str | None,
    catalog: CatalogSnapshot,
    settings: Any,
    cart: Cart | None = None,
) -> str:
    """Resposta para a pergunta do cliente. Nunca devolve vazio."""
    texto = normalize(f"{question or ''} {raw_text or ''}")
    assunto = _assunto(topic, texto)

    if assunto == "pagamento":
        return _pagamento()

    if assunto == "taxa_entrega":
        taxa: Decimal = settings.delivery_fee
        return (
            f"A taxa de entrega é *{r.em_reais(taxa)}*, fixa para toda a região que "
            "atendemos.\nSe preferir retirar na loja, não tem taxa. 🛵🏠"
        )

    if assunto == "preco":
        return _precos(catalog, texto)

    if assunto == "sabores":
        return _sabores(catalog, texto)

    if assunto in {"restricao", "disponibilidade"} and _parece_produto_ou_sabor(
        raw_text or question
    ):
        return _tem_isso(catalog, raw_text or question)

    if assunto == "prazo":
        prazo = _config(settings, "store_delivery_estimate")
        if prazo:
            return (
                f"A entrega costuma levar *{prazo}* depois que o Pix cai. 🛵\n"
                "Nos dias de movimento pode variar um pouco."
            )
        return (
            "Assim que o Pix cai a gente já começa a montar. 🍨\n"
            "O tempo exato depende do movimento — se quiser, eu chamo alguém do "
            "time pra te dar uma previsão certinha."
        )

    if assunto == "horario":
        return _configurado_ou_nao(_config(settings, "store_hours"), "horario",
                                   "A gente atende *{}*. 😊")

    if assunto == "endereco_loja":
        return _configurado_ou_nao(_config(settings, "store_address"), "endereco_loja",
                                   "A loja fica em *{}*. 📍")

    if assunto == "area_entrega":
        return _configurado_ou_nao(_config(settings, "store_delivery_area"), "area_entrega",
                                   "A gente entrega em *{}*. 🛵")

    return (
        "Essa eu não sei responder com certeza. 🙈 "
        "Quer que eu chame alguém do time pra te ajudar?"
    )


def _config(settings: Any, campo: str) -> str:
    return (getattr(settings, campo, None) or "").strip()


def _configurado_ou_nao(valor: str, topic: str, molde: str) -> str:
    return molde.format(valor) if valor else _nao_sei(topic)


def _pagamento() -> str:
    """As três formas que o sistema aceita de verdade."""
    return (
        "Aceitamos *Pix*, *cartão* ou *dinheiro*. 💳💵\n"
        "No Pix o código já sai pronto pra copiar e colar quando você fechar. "
        "Cartão e dinheiro são cobrados na entrega (ou na retirada, se for "
        "buscar na loja) — só me avisar qual você prefere."
    )


def _nao_sei(topic: str) -> str:
    assunto = {
        "horario": "do horário",
        "area_entrega": "se entregamos nessa região",
        "endereco_loja": "do endereço da loja",
    }.get(topic, "disso")
    return (
        f"{assunto.capitalize()} eu não tenho certeza pra te falar. 🙈\n"
        "Quer que eu chame alguém do time pra confirmar?"
    )


def _sabores(catalog: CatalogSnapshot, texto: str) -> str:
    """Sabores de hoje, do catálogo — filtrando por categoria quando o cliente cita uma.

    "tem algo sem lactose?" devolve só os sem lactose. A categoria vem do
    cadastro do lojista, não de lista fixa no código: numa outra loja as
    categorias seriam outras.
    """
    vistos: dict[str, Any] = {}
    for produto in catalog.available_products:
        for grupo in produto.groups:
            for complemento in grupo.available_complements:
                vistos.setdefault(normalize(complemento.name), complemento)
    todos = list(vistos.values())

    categorias = {
        normalize(c.category): c.category for c in todos if c.category
    }

    def da_categoria(chave: str) -> list[Any]:
        return [c for c in todos if c.category and normalize(c.category) == chave]

    for chave, nome in categorias.items():
        if chave and chave in texto:
            return r.lista_de_sabores(da_categoria(chave), f"Sabores {nome.lower()}")

    # "sou intolerante a lactose" quer a categoria "Sem lactose" sem citá-la
    # pelo nome. Procura uma categoria "sem X" cujo X apareça na frase.
    restricao = any(m in texto for m in ("intoleran", "alergi", "nao posso", "nao pode"))
    if restricao:
        for chave, nome in categorias.items():
            if chave.startswith("sem ") and chave[4:].strip() and chave[4:].strip() in texto:
                return r.lista_de_sabores(da_categoria(chave), f"Sabores {nome.lower()}")
        # Restrição que o catálogo não sabe responder (alergia a castanha, por
        # exemplo). Devolver a lista inteira aqui soaria como "pode comer
        # tudo" — e é exatamente o tipo de garantia que o sistema não tem.
        return _nao_sei("restricao")

    return r.lista_de_sabores(todos)


def _precos(catalog: CatalogSnapshot, texto: str) -> str:
    """Preço vem do catálogo, sempre. A IA nunca diz valor."""
    produtos = catalog.available_products
    if not produtos:
        return "Hoje estamos sem itens disponíveis. 😔"

    # "quanto custa o maior?" / "e o pequeno?" — se der para identificar um,
    # responde só ele; senão manda a tabela inteira, que é curta.
    if any(p in texto for p in ("maior", "grande", "mais caro")):
        alvo = max(produtos, key=lambda p: p.base_price)
        return f"O *{alvo.name}* sai {r.em_reais(alvo.base_price)}. 😊"
    if any(p in texto for p in ("menor", "pequeno", "mais barato")):
        alvo = min(produtos, key=lambda p: p.base_price)
        return f"O *{alvo.name}* sai {r.em_reais(alvo.base_price)}. 😊"

    linhas = ["Os preços de hoje:"]
    linhas += [f"• *{p.name}* — {r.em_reais(p.base_price)}" for p in produtos]
    return "\n".join(linhas)


def _parece_produto_ou_sabor(texto: str) -> bool:
    """"tem pistache?", "vende açaí?" parecem nome de produto ou sabor.

    "qual o tamanho mais pedido?", "dá pra escolher qualquer sabor?" não são
    — são perguntas abertas que o modelo, sem opção melhor, rotulou como
    "disponibilidade". Tratando a frase inteira como nome de produto,
    `_tem_isso` respondia "não temos QUAL O TAMANHO MAIS PEDIDO no cardápio",
    o que não faz sentido nenhum para quem só queria uma recomendação.
    Frouxo de propósito: só barra o que claramente não é um nome (frase
    longa ou com "?"), sem tentar entender a pergunta em si — isso cai no
    "não sei responder" genérico, honesto em vez de nonsense.
    """
    limpo = (texto or "").strip()
    if not limpo or "?" in limpo:
        return False
    return len(limpo.split()) <= 6


def _tem_isso(catalog: CatalogSnapshot, procurado: str) -> str:
    """"tem sem açúcar?", "tem açaí?", "tem sem lactose?" — a resposta é o cardápio.

    Os sabores mudam todo dia; procurar no catálogo é o único jeito de a
    resposta continuar verdadeira amanhã. A busca por CATEGORIA existe porque
    "tem sabor sem lactose?" não casa com nome nenhum — "Sem lactose" é o nome
    da categoria, e é ela que responde a pergunta.

    A busca por nome (produto e sabor) olha o cardápio INTEIRO, disponível ou
    não — sem isto, perguntar por algo que existe mas está esgotado hoje
    (Milkshake indisponível, Maracujá esgotado) respondia "não temos no
    cardápio", que é diferente de "temos, mas acabou hoje" e engana o cliente
    sobre o que a loja vende de verdade.
    """
    alvo = normalize(procurado or "").strip()
    if not alvo:
        return "Me diz o que você procura que eu vejo se temos hoje. 😊"

    sabores_disponiveis = {
        c.name: c
        for p in catalog.available_products
        for g in p.groups
        for c in g.available_complements
    }
    sabores_todos = {
        c.name: c for p in catalog.products for g in p.groups for c in g.complements
    }

    # 1. Categoria ("sem lactose", "com lactose", "vegano"...).
    categorias: dict[str, list[str]] = {}
    for nome, c in sabores_disponiveis.items():
        if c.category:
            categorias.setdefault(c.category, []).append(nome)
    for categoria, nomes in categorias.items():
        chave = normalize(categoria)
        if chave in alvo or alvo in chave:
            return f"Temos sim! *{categoria}*: " + ", ".join(nomes) + ". 😊"

    # 2. Sabor pelo nome, disponível.
    achados = [nome for nome in sabores_disponiveis if alvo in normalize(nome)]
    if achados:
        if len(achados) == 1:
            return f"Temos sim: *{achados[0]}*. 😊"
        return "Temos sim! Hoje: *" + "*, *".join(achados) + "*. 😊"

    # 3. Produto pelo nome, disponível.
    produtos = [p.name for p in catalog.available_products if alvo in normalize(p.name)]
    if produtos:
        return f"Temos sim: *{', '.join(produtos)}*. 😊"

    # 4. Existe no cardápio, mas está esgotado/indisponível hoje — não é o
    # mesmo que "nunca vendemos isso".
    esgotado = next((nome for nome in sabores_todos if alvo in normalize(nome)), None)
    if esgotado:
        return f"*{esgotado}* a gente tem, mas acabou hoje. 😔\nQuer ver o que tem disponível?"
    produto_esgotado = next(
        (p.name for p in catalog.products if alvo in normalize(p.name)), None
    )
    if produto_esgotado:
        return (
            f"*{produto_esgotado}* está fora do cardápio hoje. 😔\n"
            "Quer ver o que tem disponível?"
        )

    return f'Hoje não temos *{procurado}* no cardápio. 🙈\nQuer ver o que tem?'
