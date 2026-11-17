"""Os itens do pedido: o turno, o alvo de cada operação, nomes e sabores.

Tudo que as operações precisam para descobrir EM QUE item mexer e COM
QUE sabor — e as âncoras que exigem um sinal na fala do cliente antes de
uma ação destrutiva.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app import textos as r
from app.agente.plano import Action
from app.agente.resolvedor import MatchStatus, _tem, resolve_product
from app.dominio import (
    CartComplement,
    CartItem,
    CatalogGroup,
    CatalogProduct,
    CatalogSnapshot,
    normalize,
)

if TYPE_CHECKING:
    from app.agente.fechamento import AgentDeps
    from app.agente.plano import Operation
    from app.agente.sessao import ConversationSession

# ---------------------------------------------------------------------------
# As operações: o que cada intenção faz com o pedido
# ---------------------------------------------------------------------------


#: Slots usados pelo executor.
CLOSING = "closing"                    # o cliente já disse que quer fechar
AWAITING_CONFIRM = "awaiting_confirm"  # resumo final na tela, esperando "sim"
LAST_OFFER = "last_offer"              # a última lista numerada que mostramos
LEGACY_DRAFT = "draft"                 # conversas antigas (ver `adopt_legacy_draft`)
CARDAPIO_MOSTRADO = "cardapio_mostrado"  # o cardápio inteiro já saiu nesta conversa


@dataclass
class Turno:
    """O que aconteceu neste turno, para compor UMA resposta no fim.

    Sem isto o bot responde uma mensagem por operação e vira metralhadora:
    "Tirei o X." / "Adicionei o Y." / "Anotei entrega." / "Qual o endereço?".
    """

    notes: list[str] = field(default_factory=list)   # o que o bot confirma/responde
    changed: bool = False                            # mexeu no pedido?
    answered: bool = False                           # respondeu pergunta?
    finished: list[str] | None = None                # resposta final (Pix, cancelamento)
    #: Sabores do último item REMOVIDO neste turno — ver `_op_add_item`. Troca
    #: de tamanho às vezes chega como remove_item + add_item (em vez de
    #: replace_item), e sem isto o sabor que não coube no tamanho novo era
    #: descartado sem o cliente nunca ser avisado de qual sumiu.
    sabores_removidos: list[str] = field(default_factory=list)
    #: O carrinho como estava ANTES da primeira operação deste turno. Um plano
    #: com mais de uma operação por `item_index` (ex.: duas remoções, "tira o
    #: primeiro, tira o primeiro de novo") não pode resolver a segunda contra
    #: o carrinho já encolhido pela primeira — o número que o cliente viu era
    #: sobre ESTA lista, não sobre a lista depois de mexida. Ver `_target`.
    cart_no_inicio_do_turno: list[CartItem] | None = None
    #: Mais de um item sendo criado/mexido na MESMA mensagem — ver `_flavors_into`.
    #: Com só um item em jogo, varrer o texto inteiro atrás de sabores esquecidos
    #: pelo modelo é seguro. Com mais de um, a mesma varredura pega sabores que
    #: eram de OUTRO item da frase; melhor confiar só no que o modelo separou.
    varios_itens_no_plano: bool = False
    #: (grupo, item, sabores aplicados a ELE) — um registro por item tocado
    #: neste turno, só preenchido quando `varios_itens_no_plano` é True. É a
    #: matéria-prima de `_sabores_sem_dono`: em vez de espalhar no item errado
    #: um sabor que sobrou no texto (o acidente que a trava acima evita),
    #: pergunta de qual item ele é.
    sabores_atribuidos_no_turno: list[tuple[CatalogGroup, CartItem, set[str]]] = field(
        default_factory=list
    )
    #: `_sabores_sem_dono` achou sabor dito sem item certo — ver `_next_step`.
    sabor_a_esclarecer: bool = False
    #: Uma trava descartou uma operação que o modelo inventou para uma fala que
    #: não pedia nada ("obrigado" voltando como add_item do que já estava no
    #: carrinho). O sistema ENTENDEU a fala — só não havia o que fazer. Sem
    #: isto o turno caía no "não peguei essa" e gastava um degrau da escada.
    ruido: bool = False

    def say(self, *texts: str) -> None:
        """Acrescenta falas, sem repetir a mesma no mesmo turno.

        O modelo às vezes reparte uma frase em várias operações (um
        `update_address` por campo do endereço), e o cliente recebia
        "Endereço anotado" três vezes seguidas.
        """
        for texto in texts:
            if texto and texto not in self.notes:
                self.notes.append(texto)


# ---------------------------------------------------------------------------
# Itens do pedido (completos e em montagem, na mesma lista)
# ---------------------------------------------------------------------------

def product_of(deps: AgentDeps, item: CartItem) -> CatalogProduct | None:
    return deps.catalog.product_by_id(item.product_id)


def open_group(deps: AgentDeps, item: CartItem) -> CatalogGroup | None:
    """O grupo obrigatório deste item que ainda não fechou, se houver."""
    product = product_of(deps, item)
    if product is None:
        return None
    for group in product.required_groups:
        escolhidos = [c for c in item.complements if c.group_id == group.id]
        if len(escolhidos) < group.min_choices:
            return group
    return None


def _is_complete(deps: AgentDeps, item: CartItem) -> bool:
    return open_group(deps, item) is None


def pending_index(deps: AgentDeps, session: ConversationSession) -> int | None:
    """O primeiro item que ainda está sendo montado."""
    for i, item in enumerate(session.cart.items):
        if not _is_complete(deps, item):
            return i
    return None


def _pending(deps: AgentDeps, session: ConversationSession) -> CartItem | None:
    i = pending_index(deps, session)
    return session.cart.items[i] if i is not None else None


def revalidar_carrinho(deps: AgentDeps, session: ConversationSession) -> list[str]:
    """Confere o carrinho contra o cardápio DESTE turno e devolve os avisos.

    O carrinho guarda nome, preço e sabores de quando o item entrou, e a
    conversa vive até `SESSION_TTL_MINUTES`. Sem esta conferência, um sabor
    marcado como esgotado no meio da conversa era vendido mesmo assim, o preço
    cobrado era o antigo, e um produto apagado do cardápio fazia o fechamento
    estourar no banco (chave estrangeira) e o cliente ficar sem resposta.

    O que acabou sai do carrinho; preço mudado é atualizado. Qualquer mudança
    gera aviso — e quem chama tira o resumo da tela, para o cliente confirmar
    de novo o valor que vai pagar.
    """
    avisos: list[str] = []
    mantidos: list[CartItem] = []
    for item in session.cart.items:
        product = product_of(deps, item)
        if product is None or not product.is_available:
            avisos.append(r.item_acabou_no_meio(item.product_name))
            continue

        disponiveis = {
            c.id: c for g in product.groups for c in g.complements if c.is_available
        }
        acabaram = [c.name for c in item.complements if c.id not in disponiveis]
        if acabaram:
            item.complements = [c for c in item.complements if c.id in disponiveis]
            avisos.append(r.sabores_acabaram_no_meio(acabaram, item.product_name))

        preco_mudou = item.unit_base_price != product.base_price
        item.unit_base_price = product.base_price
        for complemento in item.complements:
            atual = disponiveis[complemento.id].extra_price
            if complemento.extra_price != atual:
                complemento.extra_price = atual
                preco_mudou = True
        if preco_mudou:
            avisos.append(r.preco_atualizado(item.product_name))
        mantidos.append(item)

    session.cart.items[:] = mantidos
    return avisos


def _new_item(
    session: ConversationSession, product: CatalogProduct, quantity: int = 1
) -> CartItem:
    item = CartItem(
        product_id=product.id,
        product_name=product.name,
        unit_base_price=product.base_price,
        quantity=max(1, quantity),
    )
    session.cart.items.append(item)
    return item


def adopt_legacy_draft(deps: AgentDeps, session: ConversationSession) -> None:
    """Conversa aberta na versão anterior: traz o rascunho para o carrinho.

    Sem isto, quem estava no meio de um pedido quando o sistema subiu perderia
    o item em montagem — o pior momento possível para perder alguma coisa.
    """
    draft = session.slots.pop(LEGACY_DRAFT, None)
    if not isinstance(draft, dict):
        return
    product = deps.catalog.product_by_id(UUID(draft["product_id"]))
    if product is None:
        return
    item = _new_item(session, product, int(draft.get("quantity", 1)))
    for f in draft.get("flavors", []):
        try:
            item.complements.append(
                CartComplement(
                    id=UUID(f["id"]),
                    group_id=UUID(f["group_id"]),
                    name=f["name"],
                    extra_price=Decimal(f["extra_price"]),
                )
            )
        except (KeyError, ValueError):  # rascunho estranho: melhor perder o sabor
            continue


# ---------------------------------------------------------------------------
# Alvo (qual item a operação atinge)
# ---------------------------------------------------------------------------

#: Quando há dois itens do mesmo produto no carrinho e o cliente aponta qual
#: pelo número de ordem em vez de pelo número da lista ("tira o pistache do
#: PRIMEIRO pote"), isto resolve o empate por aquilo que ele disse em vez de
#: sempre cair no último. Só entra em jogo com mais de um item igual — não
#: exige nada do cliente, só aproveita o sinal quando ele está lá.
_ORDINAIS = {
    "primeiro": 0, "primeira": 0, "1o": 0, "1º": 0,
    "segundo": 1, "segunda": 1, "2o": 1, "2º": 1,
    "terceiro": 2, "terceira": 2, "3o": 2, "3º": 2,
    "ultimo": -1, "ultima": -1,
}


def _achado_por_ordinal(mensagem: str, achados: list[int]) -> int | None:
    if len(achados) < 2 or not mensagem:
        return None
    limpo = normalize(mensagem)
    for termo, posicao in _ORDINAIS.items():
        if termo in limpo.split() and -len(achados) <= posicao < len(achados):
            return achados[posicao]
    return None


def _target(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    mensagem: str = "",
    *,
    turn: Turno | None = None,
) -> int | None:
    """Índice do item que a operação atinge, ou None quando não dá para saber.

    A ordem importa e cada degrau tem uma história:

    1. o número que a IA mandou, que é o mesmo que o cliente viu na tela;
    2. o produto que ele nomeou, se estiver no pedido;
    3. o item em montagem — é dele que o cliente está falando quando não diz
       qual;
    4. o único item do pedido.

    O degrau que não existe é o perigoso: quando o cliente **nomeia** um
    produto que não está no pedido, não se chuta o item que está. Era assim
    que "tira o médio" removia o pote grande.
    """
    itens = session.cart.items
    if not itens:
        return None

    if op.item_index is not None:
        # O número é sobre o carrinho que o cliente VIU, não sobre o carrinho
        # já mexido por uma operação anterior deste mesmo turno — ver
        # `Turno.cart_no_inicio_do_turno`.
        referencia = (
            turn.cart_no_inicio_do_turno
            if turn is not None and turn.cart_no_inicio_do_turno is not None
            else itens
        )
        if 1 <= op.item_index <= len(referencia):
            alvo = referencia[op.item_index - 1]
            for i, item in enumerate(itens):
                if item is alvo:
                    return i
            # O item que esse número apontava já saiu do carrinho NESTE
            # turno (uma operação anterior do mesmo plano removeu) — não
            # existe mais o que renumerar sozinho para ele.
            return None
        # Índice fora da lista com um item só: ele quis dizer esse.
        return 0 if len(itens) == 1 else None

    if op.product_name:
        alvo = normalize(op.product_name)
        achados = [i for i, item in enumerate(itens) if normalize(item.product_name) == alvo]
        if achados:
            por_ordinal = _achado_por_ordinal(mensagem, achados)
            if por_ordinal is not None:
                return por_ordinal
            # Dois iguais no pedido, sem o cliente apontar qual: mexe no
            # último, como gente espera.
            return achados[-1]
        if deps.catalog.product_by_name(op.product_name) is not None:
            return None

    pendente = pending_index(deps, session)
    if pendente is not None:
        return pendente
    if len(itens) == 1:
        return 0
    return None


def _group_of(deps: AgentDeps, item: CartItem) -> CatalogGroup | None:
    """O grupo de sabores do item — o aberto, ou o primeiro que ele tem."""
    aberto = open_group(deps, item)
    if aberto is not None:
        return aberto
    product = product_of(deps, item)
    if product is None:
        return None
    return product.required_groups[0] if product.required_groups else None


# ---------------------------------------------------------------------------
# Resolução de nomes (a IA propõe, o catálogo decide)
# ---------------------------------------------------------------------------

def _sem_sabores(catalog: CatalogSnapshot, texto: str) -> str:
    """Tira os nomes de sabor da frase, para sobrar só o que fala do produto.

    "quero um G com pistache chocolate e brownie" chegava ao resolvedor como
    "g pistache chocolate brownie" e não casava com nada — o cliente pedia do
    jeito mais natural possível e ouvia "não peguei essa". Sem os sabores,
    sobra "g", que o resolvedor acerta.
    """
    limpo = normalize(texto)
    nomes = {
        normalize(c.name)
        for p in catalog.products
        for g in p.groups
        for c in g.complements
    }
    for nome in sorted(nomes, key=len, reverse=True):
        limpo = limpo.replace(nome, " ")
    return " ".join(limpo.split())


def _find_product(
    deps: AgentDeps, op: Operation, mensagem: str = ""
) -> tuple[CatalogProduct | None, str | None]:
    """Produto da operação, ou o motivo de não ter dado.

    Devolve `(produto, problema)`. O nome vem da IA, mas quem diz se existe,
    se está disponível e se é ambíguo é o catálogo.
    """
    nome = (op.product_name or "").strip()
    if nome:
        product = deps.catalog.product_by_name(nome)
        if product is not None:
            if not product.is_available:
                return None, r.produto_esgotado(product.name)
            return product, None

    texto = (op.raw_text or op.product_name or "").strip()
    if not texto:
        # O modelo não nomeou produto nenhum: a frase do cliente é o que resta.
        # Só vale se o catálogo reconhecer com certeza (ver abaixo) — senão o
        # comportamento é o de antes, e não uma resposta pior.
        if mensagem:
            tentativa = resolve_product(_sem_sabores(deps.catalog, mensagem), deps.catalog)
            if tentativa.ok:
                return tentativa.product, None
        return None, None

    match = resolve_product(_sem_sabores(deps.catalog, texto), deps.catalog)
    if match.ok:
        return match.product, None
    if match.status is MatchStatus.AMBIGUOUS:
        return None, r.produto_ambiguo(match.candidates)
    if match.status is MatchStatus.UNAVAILABLE:
        nome_ = match.candidates[0].name if match.candidates else texto
        return None, r.produto_esgotado(nome_)
    return None, r.produto_inexistente(texto)


def _find_flavors(
    group: CatalogGroup, nomes: Sequence[str]
) -> tuple[list[Any], list[str]]:
    """Casa nomes de sabor com o grupo. Devolve (achados, problemas)."""
    achados, problemas = [], []
    for nome in nomes:
        alvo = normalize(nome)
        escolha = next(
            (c for c in group.complements if normalize(c.name) == alvo), None
        )
        if escolha is None:
            problemas.append(r.complemento_inexistente(nome, group))
            continue
        if not escolha.is_available:
            problemas.append(r.complemento_esgotado(escolha.name))
            continue
        achados.append(escolha)
    return achados, problemas


def _apply_flavors(
    item: CartItem,
    group: CatalogGroup,
    *,
    add: Sequence[Any],
    remove_names: Sequence[str],
    turn: Turno,
) -> None:
    """Tira e põe sabores no MESMO item, respeitando o máximo e sem repetir."""
    atuais = item.complements
    repetidos: list[str] = []
    mexeu = False

    # O modelo às vezes devolve em remove_flavors um sabor que o cliente
    # acabou de PEDIR ("no médio bota coco e banoffe" com o banoffe já lá).
    # Tirar e pôr o mesmo sabor no mesmo turno nunca é o que ele quis.
    pedidos = {normalize(c.name) for c in add}
    remove_names = [n for n in remove_names if normalize(n) not in pedidos]

    # Remoções primeiro: é o que faz "troca X por Y" caber no mesmo item.
    for nome in remove_names:
        alvo = normalize(nome)
        for atual in list(atuais):
            if normalize(atual.name) == alvo:
                atuais.remove(atual)
                turn.say(r.sabor_removido(atual.name))
                turn.changed = True
                mexeu = True
                break

    for escolha in add:
        if len(atuais) >= group.max_choices:
            turn.say(r.grupo_cheio(group))
            break
        if any(c.id == escolha.id for c in atuais):
            # Sabor não se repete no mesmo pote. O modelo costuma REPETIR os
            # já escolhidos junto com o novo ("troca morango por chocolate"
            # volta com Pistache também): aí a repetição é só ruído e some.
            # Só vira aviso quando foi o cliente que pediu duas vezes.
            repetidos.append(escolha.name)
            continue
        atuais.append(
            CartComplement(
                id=escolha.id,
                group_id=escolha.group_id,
                name=escolha.name,
                extra_price=escolha.extra_price,
            )
        )
        turn.changed = True
        mexeu = True

    if repetidos and not mexeu:
        turn.say(r.sabor_repetido(repetidos[0]))


#: Palavras que indicam EXCLUSÃO numa lista de sabores. Com uma delas na
#: mensagem, a varredura do catálogo (`_sabores_ditos`) desliga: "quero tudo
#: menos pistache" cita pistache, e varrer o texto o adicionaria.
_EXCLUINDO = ("menos ", "exceto", "tirando", "nao quero", "sem ser", "fora o")


def _sabores_ditos(group: CatalogGroup, mensagem: str) -> list[Any]:
    """Sabores DESTE grupo que aparecem no texto do cliente, na ordem falada.

    Existe porque o modelo perde itens de uma lista escrita sem vírgula:
    "pistache chocolate e brownie" volta como `["Brownie"]` — só o último. A
    instrução no prompt não resolveu, e o cliente não vê o que sumiu; ele
    acha que pediu três sabores e o pedido sai com um.

    O catálogo é justamente o que existe para contradizer o modelo (mesma
    ideia de `_disse_isso` para endereço). Aqui ele recupera o que o modelo
    deixou cair, sem inventar nada: só entra sabor que está escrito na
    mensagem E existe no grupo.
    """
    limpo = normalize(mensagem)
    if not limpo or any(marca in limpo for marca in _EXCLUINDO):
        return []
    # Do nome mais longo para o mais curto, e cada trecho da frase só conta
    # uma vez. O cardápio tem "Pistache" e "Pistache sem açúcar", "Caramelo
    # salgado" e "Castanha do Brasil com caramelo salgado": procurando cada
    # nome solto, quem pedia "pistache sem açúcar e morango" recebia os DOIS
    # pistaches e o morango era recusado por falta de espaço — um cliente que
    # pede sem açúcar levando o sabor com açúcar.
    ocupados: list[tuple[int, int]] = []
    achados = []
    por_tamanho = sorted(group.complements, key=lambda c: len(normalize(c.name)), reverse=True)
    for complemento in por_tamanho:
        nome = normalize(complemento.name)
        if not nome:
            continue
        # Palavra inteira (com plural simples): "coco" não casa em "cocoricó".
        for achado in re.finditer(rf"(?<!\w){re.escape(nome)}s?(?!\w)", limpo):
            inicio, fim = achado.span()
            if any(inicio < b and a < fim for a, b in ocupados):
                continue
            ocupados.append((inicio, fim))
            achados.append((inicio, complemento))
            break
    return [c for _, c in sorted(achados, key=lambda par: par[0])]


def _cita_sabor_do_cardapio(catalog: CatalogSnapshot, mensagem: str) -> bool:
    """A fala cita algum sabor que existe no cardápio?"""
    return any(
        _sabores_ditos(group, mensagem) for product in catalog.products for group in product.groups
    )


def _flavors_into(
    deps: AgentDeps, item: CartItem, op: Operation, turn: Turno, mensagem: str = ""
) -> None:
    """Aplica os sabores da operação no item, no grupo certo."""
    if not (op.add_flavors or op.remove_flavors):
        return
    group = _group_of(deps, item)
    if group is None:
        if op.add_flavors:
            turn.say(r.item_sem_sabores(item.product_name))
            turn.answered = True
        return
    achados, problemas = _find_flavors(group, op.add_flavors)

    if turn.varios_itens_no_plano:
        turn.sabores_atribuidos_no_turno.append(
            (group, item, {normalize(c.name) for c in achados})
        )

    # O modelo acertou o sabor, mas pode ter perdido o resto da lista. Se o
    # texto do cliente cita MAIS sabores deste grupo do que ele devolveu, o
    # texto manda — tirando os que o próprio plano pediu para remover. Mas só
    # com UM item em jogo: com mais de um, os sabores "a mais" encontrados no
    # texto inteiro costumam ser de OUTRO item da mesma frase (ver
    # `Turno.varios_itens_no_plano`), e usá-los aqui mistura os pedidos.
    if achados and mensagem and not turn.varios_itens_no_plano:
        removendo = {normalize(n) for n in op.remove_flavors}
        # Só os DISPONÍVEIS: `_find_flavors` acabou de recusar o esgotado (e de
        # avisar o cliente), e esta varredura o punha de volta no pote — o bot
        # dizia "Maracujá acabou hoje" e vendia Maracujá na mesma resposta.
        pelo_texto = [
            c for c in _sabores_ditos(group, mensagem)
            if c.is_available and normalize(c.name) not in removendo
        ]
        if len(pelo_texto) > len(achados):
            achados = pelo_texto
    antes = len(turn.notes)
    turn.say(*problemas)
    _apply_flavors(item, group, add=achados, remove_names=op.remove_flavors, turn=turn)
    if not turn.changed and len(turn.notes) > antes:
        # Sabor repetido, grupo já cheio, sabor que não existe: _apply_flavors
        # e _find_flavors já explicaram o problema sem mudar nada no item. Sem
        # marcar `answered`, o turno caía no fallback genérico de "não
        # entendi" — que APAGA a explicação real e ainda soma uma falha por
        # algo que o sistema entendeu perfeitamente.
        turn.answered = True


def _sabores_sem_dono(turn: Turno, mensagem: str) -> list[str]:
    """Sabores que o cliente disse nesta mensagem mas não caíram em NENHUM item.

    Só tem o que examinar quando `varios_itens_no_plano` é True (é o único caso
    em que `_flavors_into` preenche `sabores_atribuidos_no_turno`). Antes desta
    checagem, o sabor que sobrava nessas mensagens era espalhado por TODOS os
    itens do turno (o próprio bug que `varios_itens_no_plano` existe para
    evitar, só que pelo lado do texto): aqui ele só é apontado, nunca aplicado.

    Só é ambiguidade de verdade com DUAS OU MAIS instâncias de item COM GRUPO
    DE SABOR no turno — é o "qual dos dois potes" real. Com uma só, um nome
    de sabor válido que ficou sem dono quase sempre é modificador de OUTRO
    produto da mesma frase que não tem grupo de sabor nenhum ("uma casquinha
    de chocolate" — a casquinha não escolhe sabor, e "Chocolate" só por
    coincidência existe no cardápio do pote). Achado em conversa real: "pote
    grande de pistache e morango e uma casquinha de chocolate" perguntava
    "chocolate é de qual item?" sem nenhuma ambiguidade de verdade — só havia
    UM item com grupo de sabor no turno, a casquinha não entra nesta lista
    (`_flavors_into` só adiciona aqui quando o item tem grupo).
    """
    if not mensagem or len(turn.sabores_atribuidos_no_turno) < 2:
        return []
    grupos: dict[Any, CatalogGroup] = {}
    aplicados_por_grupo: dict[Any, set[str]] = {}
    for group, _item, aplicados in turn.sabores_atribuidos_no_turno:
        grupos[group.id] = group
        aplicados_por_grupo.setdefault(group.id, set()).update(aplicados)

    faltando: list[str] = []
    for group_id, group in grupos.items():
        aplicados = aplicados_por_grupo[group_id]
        faltando.extend(
            c.name for c in _sabores_ditos(group, mensagem)
            if normalize(c.name) not in aplicados
        )
    return faltando


#: ---------------------------------------------------------------------------
#: A FALA DO CLIENTE MANDA
#: ---------------------------------------------------------------------------
#: As ações abaixo destroem pedido ou cobram, e nenhuma delas tem catálogo que
#: possa contradizer o modelo — se ele erra a classificação, o estrago é real e
#: o cliente só descobre depois. Por isso cada uma exige um sinal na FALA do
#: cliente, e não só no plano que a IA devolveu.
#:
#: A regra nasceu remendo a remendo, uma trava por bug encontrado em produção
#: (endereço inventado, entrega marcada sozinha, confirmação morna virando Pix,
#: "deixa pra lá" apagando o pedido). `test_ancoragem_das_acoes_destrutivas`
#: existe para que a próxima ação destrutiva não repita o ciclo: se ela entrar
#: em `_EXIGEM_FALA_DO_CLIENTE` sem trava, o teste quebra.
_EXIGEM_FALA_DO_CLIENTE = frozenset(
    {
        Action.CANCEL_ORDER,
        Action.REMOVE_ITEM,
        Action.CLOSE_ORDER,
        Action.CONFIRM_ORDER,
        Action.SET_FULFILLMENT,
        Action.SET_PAYMENT_METHOD,
        Action.UPDATE_ADDRESS,
    }
)

#: Cancelamento sem margem para outra leitura.
_CANCELAMENTO_CLARO = (
    "cancel", "desist", "anul", "nao quero mais", "nao vou querer",
    "esquece o pedido", "deixa o pedido", "nao precisa mais",
)

#: Tudo o que conta como desistir. Inclui as formas ambíguas ("deixa pra lá"),
#: que no meio de um pedido são desistência de verdade — mas que em
#: atendimento humano costumam ser sobre o ATENDENTE, não sobre a compra. Por
#: isso o handoff usa `_cancelamento_claro`, mais estrito, e a conversa normal
#: usa esta lista.
_SINAIS_CANCELAR = _CANCELAMENTO_CLARO + (
    "deixa pra la", "deixa pra lá", "deixa quieto", "deixa pra proxima",
    "melhor nao", "esquece",
)

#: O que o cliente escreve quando quer tirar alguma coisa do pedido.
_SINAIS_REMOVER = (
    "tira", "tirar", "remove", "remover", "retira", "apaga", "exclui",
    "nao quero", "sem o ", "sem a ", "troca", "trocar", "substitui", "cancela o",
)


def _cancelamento_dito(text: str) -> bool:
    limpo = normalize(text)
    return any(sinal in limpo for sinal in _SINAIS_CANCELAR)


def _cancelamento_claro(text: str) -> bool:
    limpo = normalize(text)
    return any(sinal in limpo for sinal in _CANCELAMENTO_CLARO)


def _remocao_dita(text: str) -> bool:
    """"vou retirar" não é "tira isso": por substring solta, "retirar" e

    "tirar" batiam com "tira"/"retira" da lista — e todo cliente que ia
    buscar o pedido na loja ("vou retirar") acionava sinal de remoção por
    coincidência de letras. Mesma lição que `_tem` já documenta para a lista
    de palavras do LLM falso; aqui ela valia só pra aquele caminho, não para
    o executor de verdade. `_tem` casa por palavra inteira.
    """
    limpo = normalize(text)
    return _tem(limpo, _SINAIS_REMOVER)
