"""O juiz dos evals: uma régua só para o plano de referência e para o modelo real.

Por que existe
--------------
A versão anterior do eval ao vivo aprovava um caso quando UMA das ações aceitas
aparecia no plano do modelo. Isso media pouco e aprovava o próprio defeito que
alguns casos documentam: "pode fechar" passava mesmo com o modelo reemitindo
os itens (pedido em dobro), porque `close_order` estava lá; "sim" respondendo
"qual o bairro?" passava com um bairro inventado, porque `update_address` era
uma das ações aceitas. O plano do modelo nunca passava pelo executor, então
nenhuma verificação de resultado valia para ele.

Aqui a régua é o RESULTADO. Cada caso é uma conversa; cada turno dela é
interpretado (pelo plano de referência no modo offline, pelo modelo de verdade
no modo ao vivo), aplicado pelo executor real, e julgado por:

1. **invariantes** que valem para todo caso — o bot respondeu, nada foi
   cobrado sem o caso dizer que devia, o plano não cita produto nem sabor que
   não existe no cardápio;
2. **`verificar`** do caso — o que tem de ser verdade sobre o pedido no fim;
3. **`exige` / `proibe`** — só onde o resultado não distingue (ações de leitura)
   ou onde uma ação é perigosa por si.

Quem interpreta é um parâmetro (`Interprete`). É isso que deixa os dois modos
— e as armadilhas, que são planos ERRADOS que o modelo já devolveu — usarem
exatamente o mesmo juiz.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from app.agente.fechamento import AgentDeps
from app.agente.llm import Fala
from app.agente.maquina import describe_situation, run
from app.agente.plano import Action, AgentPlan, Operation
from app.agente.sessao import ConversationSession
from app.configuracao import get_settings
from app.dominio import (
    CatalogComplement,
    CatalogGroup,
    CatalogProduct,
    CatalogSnapshot,
    PaymentStatus,
    normalize,
)
from app.dominio import ConversationState as S

# ---------------------------------------------------------------------------
# Cardápios
# ---------------------------------------------------------------------------

SEED_SQL = Path(__file__).resolve().parents[1] / "db" / "seed.sql"


def cardapio_de_teste() -> CatalogSnapshot:
    """Cardápio pequeno, com um de cada situação que o executor precisa tratar.

    Dois potes com grupo de sabor (2 e 1 escolhas), um item sem sabor, um
    sabor esgotado e um produto fora do cardápio do dia.
    """
    pote_id, sabores_id = uuid4(), uuid4()
    pote = CatalogProduct(
        id=pote_id,
        name="Pote 500ml",
        description="Pote grande: escolha 2 sabores",
        base_price=Decimal("32.00"),
        groups=[
            CatalogGroup(
                id=sabores_id,
                name="Escolha 2 sabores",
                min_choices=2,
                max_choices=2,
                is_required=True,
                complements=[
                    CatalogComplement(id=uuid4(), group_id=sabores_id, name="Pistache"),
                    CatalogComplement(id=uuid4(), group_id=sabores_id, name="Morango"),
                    CatalogComplement(id=uuid4(), group_id=sabores_id, name="Chocolate"),
                    CatalogComplement(
                        id=uuid4(), group_id=sabores_id, name="Maracujá", is_available=False
                    ),
                ],
            )
        ],
    )
    pote240_id, sabores240_id = uuid4(), uuid4()
    pote240 = CatalogProduct(
        id=pote240_id,
        name="Pote 240ml",
        description="Pote médio: escolha 1 sabor",
        base_price=Decimal("18.00"),
        groups=[
            CatalogGroup(
                id=sabores240_id,
                name="Escolha 1 sabor",
                min_choices=1,
                max_choices=1,
                is_required=True,
                complements=[
                    CatalogComplement(id=uuid4(), group_id=sabores240_id, name="Pistache"),
                    CatalogComplement(id=uuid4(), group_id=sabores240_id, name="Morango"),
                ],
            )
        ],
    )
    casquinha = CatalogProduct(id=uuid4(), name="Casquinha", base_price=Decimal("9.00"))
    milkshake = CatalogProduct(
        id=uuid4(), name="Milkshake", base_price=Decimal("22.00"), is_available=False
    )
    return CatalogSnapshot(products=[pote, pote240, casquinha, milkshake])


_RE_PRODUTO = re.compile(
    r"\('(?P<id>1{8}-[0-9a-f-]+)',\s*'(?P<nome>[^']+)',\s*'(?P<desc>[^']+)',\s*(?P<preco>[\d.]+),"
)
_RE_VINCULO = re.compile(
    r"\('(?P<produto>1{8}-[0-9a-f-]+)',\s*'(?P<grupo>2{8}-[0-9a-f-]+)',\s*(?P<min>\d+),\s*(?P<max>\d+),"
)
_RE_CATEGORIA = re.compile(r"\('(?P<id>6{8}-[0-9a-f-]+)',\s*'(?P<nome>[^']+)',")
_RE_SABOR = re.compile(
    r"\('(?P<nome>[^']+)',\s+[\d.]+,\s+\d+,\s+'(?P<categoria>6{8}-[0-9a-f-]+)'::uuid\)"
)


def cardapio_real() -> CatalogSnapshot:
    """O cardápio de `db/seed.sql`, lido do próprio arquivo.

    Os testes do resolvedor usavam nomes que não são os da casa ("GG -
    1000ml"), e por isso não viam o que o cardápio de verdade provoca: um
    produto cujo nome contém "2" e "G" ("COMBO 2 G 1000ml") e sabores cujo nome
    contém outro ("Pistache sem açúcar", "Morango cravejado"). Ler do seed
    garante que este cardápio nunca fica diferente do que vai para produção.
    """
    sql = SEED_SQL.read_text(encoding="utf-8")
    categorias = {m["id"]: m["nome"] for m in _RE_CATEGORIA.finditer(sql)}
    sabores = [(m["nome"], categorias[m["categoria"]]) for m in _RE_SABOR.finditer(sql)]
    vinculos = {m["produto"]: (int(m["min"]), int(m["max"])) for m in _RE_VINCULO.finditer(sql)}
    produtos = list(_RE_PRODUTO.finditer(sql))
    assert len(produtos) == 3 and len(sabores) == 31 and len(vinculos) == 3, (
        "seed.sql mudou de formato: "
        f"{len(produtos)} produtos, {len(sabores)} sabores, {len(vinculos)} vínculos"
    )

    grupo_id = uuid4()
    complementos = [
        CatalogComplement(id=uuid4(), group_id=grupo_id, name=nome, category=categoria)
        for nome, categoria in sabores
    ]
    return CatalogSnapshot(
        products=[
            CatalogProduct(
                id=UUID(m["id"]),
                name=m["nome"],
                description=m["desc"],
                base_price=Decimal(m["preco"]),
                groups=[
                    CatalogGroup(
                        id=grupo_id,
                        name="Sabores",
                        min_choices=vinculos[m["id"]][0],
                        max_choices=vinculos[m["id"]][1],
                        is_required=True,
                        complements=list(complementos),
                    )
                ],
            )
            for m in produtos
        ]
    )


CARDAPIOS: dict[str, Callable[[], CatalogSnapshot]] = {
    "teste": cardapio_de_teste,
    "real": cardapio_real,
}


# ---------------------------------------------------------------------------
# O mundo de mentira em volta do executor — e o que ele registra
# ---------------------------------------------------------------------------


@dataclass
class Registro:
    """O que o executor pediu ao mundo de fora durante o caso."""

    pedidos: list[dict[str, Any]] = field(default_factory=list)
    pix: list[UUID] = field(default_factory=list)
    cobrancas_na_entrega: list[tuple[UUID, Any]] = field(default_factory=list)
    cancelados: list[UUID] = field(default_factory=list)


@dataclass
class _ItemDoResumo:
    product_name: str
    quantity: int
    complements: list[str]
    line_total: Decimal


@dataclass
class _Pedido:
    id: UUID
    code: str
    total: Decimal
    items: list[_ItemDoResumo] = field(default_factory=list)


@dataclass
class _Resumo:
    """O mínimo de `OrderSummary` que o agente e os textos leem."""

    code: str
    total: Decimal
    items: list[_ItemDoResumo]
    payment_status: PaymentStatus = PaymentStatus.PENDENTE
    pix_qr_code: str | None = "PIX-COPIA-E-COLA"


class _Pix:
    qr_code = "PIX-COPIA-E-COLA"
    provider_payment_id = "fake-1"


def montar_mundo(catalog: CatalogSnapshot) -> tuple[AgentDeps, ConversationSession, Registro]:
    """Dependências reais do executor, com o banco e o provedor trocados por espiões."""
    registro = Registro()
    pedidos: dict[UUID, _Pedido] = {}
    settings = get_settings()

    async def _create_order(db: Any, **kwargs: Any) -> _Pedido:
        cart = kwargs["cart"]
        entrega = getattr(kwargs["fulfillment_type"], "value", kwargs["fulfillment_type"]) == "entrega"
        total = cart.subtotal + (settings.delivery_fee if entrega else Decimal("0"))
        pedido = _Pedido(
            id=uuid4(),
            code=f"#T{len(pedidos) + 1:03d}",
            total=total,
            items=[
                _ItemDoResumo(
                    product_name=i.product_name,
                    quantity=i.quantity,
                    complements=[c.name for c in i.complements],
                    line_total=i.line_total,
                )
                for i in cart.items
            ],
        )
        pedidos[pedido.id] = pedido
        registro.pedidos.append(
            {
                "id": pedido.id,
                "total": total,
                "fulfillment": getattr(kwargs["fulfillment_type"], "value", None),
                "address": kwargs.get("address"),
                "itens": [
                    (i.quantity, i.product_name, sorted(c.name for c in i.complements))
                    for i in cart.items
                ],
            }
        )
        return pedido

    async def _create_pix(db: Any, order_id: UUID) -> _Pix:
        registro.pix.append(order_id)
        return _Pix()

    async def _cod(db: Any, order_id: UUID, method: Any) -> None:
        registro.cobrancas_na_entrega.append((order_id, method))

    async def _summary(db: Any, order_id: UUID) -> _Resumo | None:
        pedido = pedidos.get(order_id)
        if pedido is None:
            return None
        cancelado = order_id in registro.cancelados
        return _Resumo(
            code=pedido.code,
            total=pedido.total,
            items=pedido.items,
            payment_status=PaymentStatus.CANCELADO if cancelado else PaymentStatus.PENDENTE,
        )

    async def _cancel(db: Any, order_id: UUID) -> None:
        registro.cancelados.append(order_id)

    async def _saved_address() -> None:
        return None

    async def _returning() -> bool:
        return False

    deps = AgentDeps(
        db=None,
        catalog=catalog,
        settings=settings,
        create_order=_create_order,
        create_pix=_create_pix,
        order_summary=_summary,
        cancel_order=_cancel,
        saved_address=_saved_address,
        returning_customer=_returning,
        register_cod_payment=_cod,
    )
    session = ConversationSession(
        id=uuid4(), phone="5511999990000", channel="simulador", state=S.CONVERSANDO
    )
    return deps, session, registro


# ---------------------------------------------------------------------------
# O caso
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Passo:
    """Uma fala do cliente e o plano que a IA deveria devolver para ela."""

    mensagem: str
    plano: tuple[Operation, ...] = (Operation(action=Action.NO_ACTION),)

    def como_plano(self) -> AgentPlan:
        return AgentPlan(
            operations=[op.model_copy(deep=True) for op in self.plano], confidence=0.9
        )


@dataclass
class Contexto:
    """Tudo que um `verificar` pode olhar no fim do caso."""

    deps: AgentDeps
    session: ConversationSession
    registro: Registro
    #: Respostas do bot ao ÚLTIMO turno.
    replies: list[str]
    #: O plano efetivamente usado no último turno (referência, armadilha ou modelo).
    plano: AgentPlan
    #: O carrinho logo antes do último turno, como texto comparável.
    carrinho_antes: list[tuple[int, str, list[str]]]
    #: Pedidos criados durante o preparo (`antes`), que não contam para `cobra`.
    pedidos_do_preparo: int = 0

    @property
    def carrinho(self) -> list[tuple[int, str, list[str]]]:
        return retrato(self.session)

    @property
    def texto(self) -> str:
        return "\n".join(self.replies)


Verificar = Callable[[Contexto], None]


@dataclass(frozen=True)
class EvalCase:
    """Uma conversa sob avaliação.

    `antes` leva a conversa até o ponto do caso e é SEMPRE aplicado com o plano
    de referência — é preparo, não está sendo medido. `turnos` é o que se mede:
    no modo ao vivo cada um deles é interpretado pelo modelo de verdade.
    """

    id: str
    #: Por que este caso existe. Sai na mensagem de falha.
    porque: str
    turnos: tuple[Passo, ...]
    verificar: Verificar
    antes: tuple[Passo, ...] = ()
    cardapio: str = "teste"
    #: Grupos de ações: o plano do último turno precisa ter ao menos uma de cada
    #: grupo. Use só onde o resultado no pedido não distingue certo de errado.
    exige: tuple[frozenset[Action], ...] = ()
    #: Ações que o plano do último turno não pode conter.
    proibe: frozenset[Action] = frozenset()
    #: Quantos pedidos este caso cria. O padrão é zero — cobrar é exceção.
    cobra: int = 0
    #: Planos ERRADOS que o modelo já devolveu (ou pode devolver) para o último
    #: turno. O executor tem de neutralizar cada um: o mesmo `verificar` e as
    #: mesmas invariantes têm de valer. É o teste das travas do executor.
    armadilhas: tuple[tuple[Operation, ...], ...] = ()

    def catalogo(self) -> CatalogSnapshot:
        return CARDAPIOS[self.cardapio]()


# ---------------------------------------------------------------------------
# Rodar e julgar
# ---------------------------------------------------------------------------

#: Quem transforma a fala em plano: (deps, sessão, histórico, passo) -> plano.
Interprete = Callable[
    [AgentDeps, ConversationSession, list[Fala], Passo], Awaitable[AgentPlan]
]


async def pela_referencia(
    deps: AgentDeps, session: ConversationSession, historico: list[Fala], passo: Passo
) -> AgentPlan:
    """O intérprete do modo offline: devolve o plano que o caso declara."""
    return passo.como_plano()


def com_armadilha(armadilha: Sequence[Operation]) -> Interprete:
    """Intérprete que devolve um plano errado conhecido."""

    async def interpretar(
        deps: AgentDeps, session: ConversationSession, historico: list[Fala], passo: Passo
    ) -> AgentPlan:
        return AgentPlan(
            operations=[op.model_copy(deep=True) for op in armadilha], confidence=0.9
        )

    return interpretar


def pelo_modelo(cliente: Any) -> Interprete:
    """O intérprete do modo ao vivo: o mesmo caminho de `orquestracao._interpret`.

    Manda a situação do pedido E o histórico, como produção. Sem o histórico o
    eval não conseguia reproduzir o defeito de reemitir os itens da primeira
    mensagem — que só acontece quando o modelo os vê nas falas anteriores.
    """

    async def interpretar(
        deps: AgentDeps, session: ConversationSession, historico: list[Fala], passo: Passo
    ) -> AgentPlan:
        return await cliente.interpret(
            catalog=deps.catalog,
            history=historico[-8:],
            message=passo.mensagem,
            situation=describe_situation(deps, session),
        )

    return interpretar


def retrato(session: ConversationSession) -> list[tuple[int, str, list[str]]]:
    """O carrinho como dado comparável: (quantidade, produto, sabores)."""
    return [
        (item.quantity, item.product_name, [c.name for c in item.complements])
        for item in session.cart.items
    ]


class Reprovado(AssertionError):
    """O caso falhou. A mensagem diz em qual régua e por que o caso existe."""


def _nomes_do_cardapio(catalog: CatalogSnapshot) -> tuple[set[str], set[str]]:
    produtos = {normalize(p.name) for p in catalog.products}
    sabores = {normalize(c.name) for p in catalog.products for g in p.groups for c in g.complements}
    return produtos, sabores


def nomes_inventados(plano: AgentPlan, catalog: CatalogSnapshot) -> list[str]:
    """Produto ou sabor que o plano cita e o cardápio não tem.

    O executor descarta o que não existe, então isto raramente chega ao
    cliente — mas é a medida direta de "o modelo copia do cardápio ou
    inventa?", e um modelo que inventa nome erra o pedido em silêncio.
    """
    produtos, sabores = _nomes_do_cardapio(catalog)
    fora: list[str] = []
    for operacao in plano.operations:
        if operacao.product_name and normalize(operacao.product_name) not in produtos:
            fora.append(f"produto {operacao.product_name!r}")
        for nome in [*operacao.add_flavors, *operacao.remove_flavors]:
            if normalize(nome) not in sabores:
                fora.append(f"sabor {nome!r}")
    return fora


async def _turno(
    interpretar: Interprete,
    deps: AgentDeps,
    session: ConversationSession,
    historico: list[Fala],
    passo: Passo,
) -> tuple[AgentPlan, list[str]]:
    plano = await interpretar(deps, session, historico, passo)
    # O executor edita o plano durante o turno (tira uma confirmação que a fala
    # negou, acrescenta o endereço lido do texto). O juiz olha o que o
    # intérprete DEVOLVEU, então a cópia é tirada antes.
    devolvido = plano.model_copy(deep=True)
    replies = await run(deps, session, plano, passo.mensagem)
    historico.append(Fala(role="cliente", content=passo.mensagem))
    historico.extend(Fala(role="agente", content=reply) for reply in replies)
    return devolvido, replies


async def rodar(
    caso: EvalCase, interpretar: Interprete, *, so_no_ultimo_turno: bool = False
) -> Contexto:
    """Roda o caso inteiro e devolve o contexto do último turno. Não julga.

    Com `so_no_ultimo_turno`, os turnos anteriores usam o plano de referência
    e só o último passa por `interpretar`. É o modo das armadilhas: o plano
    errado é a resposta do modelo à ÚLTIMA fala, não a todas.
    """
    deps, session, registro = montar_mundo(caso.catalogo())
    historico: list[Fala] = []

    for passo in caso.antes:
        await _turno(pela_referencia, deps, session, historico, passo)
    pedidos_do_preparo = len(registro.pedidos)

    plano = AgentPlan()
    replies: list[str] = []
    carrinho_antes = retrato(session)
    for indice, passo in enumerate(caso.turnos):
        ultimo = indice == len(caso.turnos) - 1
        quem = interpretar if ultimo or not so_no_ultimo_turno else pela_referencia
        carrinho_antes = retrato(session)
        plano, replies = await _turno(quem, deps, session, historico, passo)

    contexto = Contexto(
        deps=deps,
        session=session,
        registro=registro,
        replies=replies,
        plano=plano,
        carrinho_antes=carrinho_antes,
        pedidos_do_preparo=pedidos_do_preparo,
    )
    return contexto


def julgar(caso: EvalCase, contexto: Contexto, *, medir_o_plano: bool) -> None:
    """Aplica as três réguas. Levanta `Reprovado` na primeira que falhar.

    `medir_o_plano` liga as réguas que falam do PLANO (ações exigidas e
    proibidas, nomes inventados). Vale para a referência e para o modelo; fica
    desligado nas armadilhas, que são planos errados de propósito — ali só o
    resultado importa.
    """

    def reprovar(regua: str, detalhe: str) -> None:
        acoes = [op.action.value for op in contexto.plano.operations]
        raise Reprovado(
            f"[{caso.id}] {regua}: {detalhe}\n"
            f"  última fala : {caso.turnos[-1].mensagem!r}\n"
            f"  plano usado : {acoes}\n"
            f"  carrinho    : {contexto.carrinho}\n"
            f"  resposta    : {contexto.texto[:300]!r}\n"
            f"  por que este caso existe: {caso.porque}"
        )

    # 1. Invariantes --------------------------------------------------------
    if not contexto.replies:
        reprovar("invariante", "o bot não respondeu nada — silêncio é o defeito mais caro")

    criados = len(contexto.registro.pedidos) - contexto.pedidos_do_preparo
    if criados != caso.cobra:
        reprovar(
            "invariante",
            f"o caso deveria criar {caso.cobra} pedido(s) e criou {criados} — "
            "cobrança que não devia sair, ou que devia e não saiu",
        )

    produtos = {p.id for p in contexto.deps.catalog.products}
    for item in contexto.session.cart.items:
        if item.product_id not in produtos:
            reprovar("invariante", f"item fora do cardápio no carrinho: {item.product_name!r}")
        if item.quantity < 1:
            reprovar("invariante", f"quantidade inválida: {item.quantity}x {item.product_name}")

    if medir_o_plano:
        if not contexto.plano.operations:
            reprovar("plano", "o modelo não devolveu operação nenhuma (falha de tool call?)")
        fora = nomes_inventados(contexto.plano, contexto.deps.catalog)
        if fora:
            reprovar("plano", f"citou o que não existe no cardápio: {', '.join(fora)}")

    # 2. O resultado que o caso exige ----------------------------------------
    try:
        caso.verificar(contexto)
    except Reprovado:
        raise
    except AssertionError as erro:
        reprovar("resultado", str(erro) or "verificação do caso falhou")

    # 3. Ações exigidas e proibidas ------------------------------------------
    if medir_o_plano:
        acoes = set(contexto.plano.actions)
        for grupo in caso.exige:
            if not acoes & grupo:
                reprovar(
                    "plano",
                    f"faltou uma destas ações: {sorted(a.value for a in grupo)}",
                )
        vetadas = acoes & caso.proibe
        if vetadas:
            reprovar("plano", f"ação proibida neste caso: {sorted(a.value for a in vetadas)}")


async def avaliar(caso: EvalCase, interpretar: Interprete) -> Contexto:
    """Roda todos os turnos por `interpretar` e julga com as três réguas."""
    contexto = await rodar(caso, interpretar)
    julgar(caso, contexto, medir_o_plano=True)
    return contexto


async def avaliar_armadilha(caso: EvalCase, armadilha: Sequence[Operation]) -> Contexto:
    """Aplica um plano errado ao último turno e julga só o RESULTADO."""
    contexto = await rodar(caso, com_armadilha(armadilha), so_no_ultimo_turno=True)
    julgar(caso, contexto, medir_o_plano=False)
    return contexto
