"""As operações: o que cada intenção faz com o pedido.

`apply` aplica UMA operação do plano. Nada aqui responde ao cliente
diretamente — só anota no `Turno` o que aconteceu.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from difflib import get_close_matches
from typing import TYPE_CHECKING, Any

from app import textos as r
from app.agente.faq import _pagamento, answer
from app.agente.fechamento import (
    address_of,
    fulfillment_of,
    missing_address_fields,
    payment_method_of,
    set_fulfillment,
    set_payment_method,
)
from app.agente.humano import cancel, to_human
from app.agente.itens import (
    CARDAPIO_MOSTRADO,
    CLOSING,
    LAST_OFFER,
    _apply_flavors,
    _cancelamento_claro,
    _cancelamento_dito,
    _cita_sabor_do_cardapio,
    _find_flavors,
    _find_product,
    _flavors_into,
    _group_of,
    _is_complete,
    _new_item,
    _pending,
    _remocao_dita,
    _sabores_ditos,
    _target,
    pending_index,
)
from app.agente.plano import Action, Operation
from app.agente.resolvedor import _tem
from app.dominio import CartItem, CatalogProduct, FulfillmentType, PaymentMethod, normalize

if TYPE_CHECKING:
    from app.agente.fechamento import AgentDeps
    from app.agente.itens import Turno
    from app.agente.sessao import ConversationSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# As operações
# ---------------------------------------------------------------------------

async def apply(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    """Aplica UMA operação. Nada aqui responde ao cliente diretamente.

    `mensagem` é o texto cru do cliente. O endereço usa para conferir se cada
    campo foi mesmo dito (ver `_merge_address`); os itens usam para a mesma
    checagem contra um defeito parecido — ver `_duplicates_complete_item`.
    """
    action = op.action

    # O modelo costuma pendurar a forma de entrega e o endereço na MESMA
    # operação do item ("quero um pote G, vou retirar"). Lidos só na operação
    # dedicada, eles se perdiam e o bot perguntava de novo lá na frente.
    if op.fulfillment and action is not Action.SET_FULFILLMENT:
        _set_fulfillment(session, op.fulfillment, turn, mensagem)
    if op.payment_method and action is not Action.SET_PAYMENT_METHOD:
        _set_payment_method(session, op.payment_method, turn, mensagem)
    if op.address is not None and action is not Action.UPDATE_ADDRESS:
        _merge_address(session, op.address, turn, mensagem)

    if action is Action.ADD_ITEM:
        _op_add_item(deps, session, op, turn, mensagem)

    elif action in {Action.UPDATE_ITEM, Action.REPLACE_ITEM}:
        _op_update_item(deps, session, op, turn, mensagem)

    elif action is Action.REMOVE_ITEM:
        _op_remove_item(deps, session, op, turn, mensagem)

    elif action is Action.UPDATE_QUANTITY:
        _op_quantity(deps, session, op, turn, mensagem)

    elif action is Action.DUPLICATE_ITEM:
        _op_duplicate(deps, session, op, turn, mensagem)

    elif action is Action.SET_FULFILLMENT:
        _set_fulfillment(session, op.fulfillment, turn, mensagem)

    elif action is Action.SET_PAYMENT_METHOD:
        _set_payment_method(session, op.payment_method, turn, mensagem)

    elif action is Action.UPDATE_ADDRESS:
        _merge_address(session, op.address, turn, mensagem)

    elif action is Action.SHOW_MENU:
        # O cardápio inteiro (tamanhos + os 30 e tantos sabores) já saiu uma
        # vez nesta conversa: repetir tudo de novo a cada "manda o cardápio
        # de novo" é a parede de texto que este arquivo existe para evitar.
        if session.slots.get(CARDAPIO_MOSTRADO):
            turn.say(r.cardapio_ja_mostrado())
        else:
            turn.say(menu(deps, session))
        turn.answered = True

    elif action is Action.SHOW_CART:
        if session.cart.is_empty and session.active_order_id is not None:
            turn.say(await pending_order_status(deps, session))
        else:
            turn.say(
                r.resumo_do_pedido(session.cart, pending=pending_index(deps, session))
                if not session.cart.is_empty
                else r.pedido_vazio()
            )
        turn.answered = True

    elif action is Action.SHOW_TOTAL:
        if session.cart.is_empty and session.active_order_id is not None:
            turn.say(await pending_order_status(deps, session))
        else:
            turn.say(_total_reply(deps, session))
        turn.answered = True

    elif action is Action.ANSWER_QUESTION:
        if op.question_topic == "pagamento" and session.active_order_id is not None:
            # "já caiu o pagamento?" com um Pix pendente é pergunta sobre
            # ESTE pedido, não sobre como se paga em geral. Achado em
            # simulação de conversa real: o FAQ genérico respondia "o
            # pagamento é no Pix, mando o código quando você fechar" para
            # quem JÁ tinha fechado e JÁ tinha o código na mão — uma resposta
            # que ignora a pergunta de verdade.
            turn.say(await pending_order_status(deps, session))
        else:
            turn.say(_answer_question(deps, session, op))
        turn.answered = True

    elif action in (Action.CLOSE_ORDER, Action.CONFIRM_ORDER):
        # confirm_order sem resumo na tela ainda (`AWAITING_CONFIRM`) é o
        # cliente respondendo "sim" a "quer mais alguma coisa ou já posso
        # fechar?" — o modelo tanto devolve close_order quanto confirm_order
        # para essa mesma resposta. Tratar os dois igual aqui evita que um
        # "sim" claro vire "não entendi"; a cobrança em si só acontece depois,
        # com o resumo de verdade na tela (`quer_confirmar`, em `run`).
        if session.cart.is_empty:
            # Não há o que fechar. Marcar "fechando" aqui fazia o bot perguntar
            # "entrega ou retirada?" de um pedido que não existe.
            turn.say(r.pedido_vazio())
            turn.answered = True
        else:
            session.slots[CLOSING] = True

    elif action is Action.CANCEL_ORDER:
        # "esquece o morango" e "melhor não pôr nutella" falam de um SABOR: os
        # sinais fracos de desistência só valem quando a fala não cita nada do
        # cardápio. Com "cancela"/"não quero mais" na frase, vale sempre.
        sem_sinal = not _cancelamento_dito(mensagem) or (
            not _cancelamento_claro(mensagem)
            and _cita_sabor_do_cardapio(deps.catalog, mensagem)
        )
        if mensagem and sem_sinal:
            # O modelo classificou como cancelamento algo que não tem uma
            # palavra de cancelamento na frase. Apagar o pedido por um palpite
            # é o estrago mais caro do sistema — pergunta, não executa.
            logger.info("cancel_order descartado, sem sinal em %r", mensagem)
            turn.say(r.confirmar_cancelamento())
            turn.answered = True
        else:
            turn.finished = await cancel(deps, session)

    elif action is Action.REQUEST_HUMAN:
        turn.finished = to_human(session)

    elif action is Action.ASK_CLARIFICATION:
        turn.say(_esclarecimento_seguro(op.clarification) or r.pedir_para_repetir())
        turn.answered = True

    # CONFIRM_ORDER e NO_ACTION são tratados em `run`: um mexe em dinheiro, o
    # outro é a ausência de operação.


#: O que uma pergunta de esclarecimento não pode conter. `clarification` é o
#: ÚNICO texto escrito pelo modelo que chega ao WhatsApp — todo o resto sai de
#: `textos.py`. Uma pergunta ("qual tamanho?") não precisa de preço, promessa
#: nem link; se trouxer, é o modelo decidindo dinheiro ou repetindo o que o
#: cliente mandou ele dizer, e aí vale a pergunta padrão.
_PROIBIDO_NO_ESCLARECIMENTO = (
    "r$", "%", "http", "www.", "gratis", "gratuit", "desconto", "promo",
    "cortesia", "brinde", "de graca", "reais", "pix",
)
_RE_VALOR = re.compile(r"\d+[.,]\d{2}\b")
_ESCLARECIMENTO_MAX = 160


def _esclarecimento_seguro(texto: str | None) -> str | None:
    """A pergunta do modelo, se for só uma pergunta; senão None."""
    limpo = " ".join((texto or "").split())
    if not limpo:
        return None
    normalizado = normalize(limpo)
    if (
        len(limpo) > _ESCLARECIMENTO_MAX
        or _RE_VALOR.search(normalizado)
        or any(marca in normalizado for marca in _PROIBIDO_NO_ESCLARECIMENTO)
    ):
        logger.info("clarification descartada (não é só uma pergunta): %r", limpo[:200])
        return None
    return limpo


#: Palavras que indicam entrega/retirada de verdade. Não são para ENTENDER a
#: fala do cliente — isso continua sendo trabalho da IA — só para confirmar
#: que ela tem alguma base antes de fixar um dado com peso financeiro
#: (a taxa de R$5) que o catálogo não tem como contradizer.
#
#: "manda", "leva", "traz", "passo" e "pegar" NÃO entram soltos: "manda o pix",
#: "vou levar um G" e "passo o cartão" não dizem como o cliente quer receber, e
#: validavam o palpite do modelo — a taxa de entrega grudava num pedido que
#: podia ser retirada. Entram só acompanhados do lugar ("manda aqui").
_SINAIS_ENTREGA = (
    "entrega", "entregas", "entregar", "entregam", "entregue", "delivery",
    "em casa", "minha casa", "meu endereco", "no endereco",
    "manda aqui", "manda pra ca", "manda pra minha", "manda pro meu", "manda la em",
    "mandar aqui", "mandar pra ca", "leva aqui", "leva pra minha", "leva pra ca",
    "traz aqui", "traz pra ca", "traz pra minha", "trazer aqui",
)
_SINAIS_RETIRADA = (
    "retirada", "retirar", "retiro", "busco", "buscar",
    "vou pegar", "pego ai", "pegar ai", "pra pegar", "pegar na", "pegar la",
    "passo ai", "passo la", "passo na", "passar ai", "passar la", "passar na",
    "vou ai", "na loja", "no local", "no balcao",
)
#: Perguntar o preço da entrega não é escolher entrega.
_PERGUNTA_DA_TAXA = ("quanto", "taxa", "frete")


def _fulfillment_dito(escolha: str, mensagem: str) -> bool:
    """O cliente disse algo sobre como quer receber, ou o modelo inventou?

    fulfillment não tem catálogo para contradizer a IA — mesma classe de
    problema que o endereço (ver `_disse_isso`). Achado em conversa real: o
    modelo marcava "entrega" sem o cliente ter escrito uma palavra sobre
    forma de recebimento, grudando a taxa de R$5 e a exigência de endereço
    num pedido que talvez fosse retirada.
    """
    limpo = normalize(mensagem)
    if escolha == "entrega":
        return _tem(limpo, _SINAIS_ENTREGA) and not _tem(limpo, _PERGUNTA_DA_TAXA)
    return _tem(limpo, _SINAIS_RETIRADA)


def _set_fulfillment(
    session: ConversationSession, escolha: str | None, turn: Turno, mensagem: str = ""
) -> None:
    """Entrega ou retirada — e o bot DIZ que anotou.

    Anotar em silêncio fazia o cliente repetir: ele dizia "quero entrega", via
    o resumo do carrinho de volta e achava que tinha sido ignorado.
    """
    if escolha == "retirada":
        kind = FulfillmentType.RETIRADA
    elif escolha == "entrega":
        kind = FulfillmentType.ENTREGA
    else:
        return
    if mensagem and not _fulfillment_dito(escolha, mensagem):
        logger.info(
            "fulfillment=%s descartado, sem sinal na mensagem %r", escolha, mensagem
        )
        return
    mudou = fulfillment_of(session) is not kind
    set_fulfillment(session, kind)
    if mudou:
        turn.say(r.entrega_anotada(kind))
    turn.changed = True


#: Palavras que indicam que o cliente DECIDIU pagar assim — mesma ideia de
#: `_SINAIS_ENTREGA`/`_SINAIS_RETIRADA`: não são para ENTENDER a fala (isso
#: continua sendo trabalho da IA), só para confirmar que ela tem alguma base
#: antes de fixar um dado financeiro que o catálogo não tem como contradizer.
_SINAIS_CARTAO = ("cartao", "credito", "debito", "maquininha", "maquina")
_SINAIS_DINHEIRO = ("dinheiro", "especie", "em mao", "na mao")


def _payment_method_dito(escolha: str, mensagem: str) -> bool:
    """O cliente disse mesmo que vai pagar assim, ou o modelo inventou?

    Mesma classe de problema que `_fulfillment_dito`: payment_method não tem
    catálogo para contradizer a IA, e cartão/dinheiro mudam como o pedido é
    cobrado (sem Pix, sem esperar o provedor).
    """
    limpo = normalize(mensagem)
    sinais = _SINAIS_CARTAO if escolha == "cartao" else _SINAIS_DINHEIRO
    return _tem(limpo, sinais)


def _so_pergunta_se_aceita(mensagem: str) -> bool:
    """"vocês aceitam cartão?" é pergunta; "vou pagar no cartão" é decisão.

    A palavra "cartão" está nas duas, então a âncora sozinha não distingue —
    e o modelo às vezes devolve a decisão para a pergunta, tirando o Pix de um
    cliente que só quis saber.
    """
    limpo = normalize(mensagem)
    return _tem(limpo, ("aceita", "aceitam", "aceitar", "aceitamos")) and not _tem(
        limpo, ("pagar", "pago", "pagando")
    )


def _set_payment_method(
    session: ConversationSession, escolha: str | None, turn: Turno, mensagem: str = ""
) -> None:
    """Cartão ou dinheiro na entrega/retirada — e o bot DIZ que anotou.

    Pix continua sendo o padrão: esta função só é chamada quando o cliente
    pediu explicitamente outra forma, nunca para "confirmar" Pix.
    """
    if escolha == "cartao":
        method = PaymentMethod.CARTAO
    elif escolha == "dinheiro":
        method = PaymentMethod.DINHEIRO
    else:
        return
    if mensagem and _so_pergunta_se_aceita(mensagem):
        logger.info("payment_method=%s descartado: %r é pergunta", escolha, mensagem)
        turn.say(_pagamento())
        turn.answered = True
        return
    if mensagem and not _payment_method_dito(escolha, mensagem):
        logger.info(
            "payment_method=%s descartado, sem sinal na mensagem %r", escolha, mensagem
        )
        return
    mudou = payment_method_of(session) is not method
    set_payment_method(session, method)
    if mudou:
        turn.say(r.pagamento_anotado(method))
    turn.changed = True


def _disse_isso(valor: str, mensagem: str) -> bool:
    """O cliente realmente escreveu este pedaço de endereço?

    Produto e sabor têm o catálogo para dizer se existem. **Endereço não tem** —
    é texto livre, e por isso é o único campo em que a IA consegue inventar um
    dado sem nada a contradizê-la. E inventou: respondendo "sim" à pergunta
    "qual o bairro?", o modelo preencheu "Jardim América", um bairro que o
    cliente nunca digitou. A entrega iria para o lugar errado.

    A conferência é frouxa de propósito — basta uma palavra do valor aparecer
    na mensagem, e palavra parecida conta (o cliente escreve "flres", o modelo
    normaliza para "Flores"). O que ela barra é o caso que importa: um valor
    que não tem relação nenhuma com o que foi dito.
    """
    limpo = normalize(valor).strip()
    mensagem_limpa = normalize(mensagem)
    if not limpo or not mensagem_limpa:
        return False
    # O valor inteiro aparecendo no texto já resolve — e cobre o nome curto
    # ("Rua X"), que não sobreviveria a uma comparação por palavra.
    if limpo in mensagem_limpa:
        return True
    palavras_msg = [p for p in re.split(r"[^a-z0-9]+", mensagem_limpa) if p]
    palavras_valor = [p for p in limpo.split() if len(p) >= 2]
    if not palavras_valor or not palavras_msg:
        return False
    return any(
        palavra in palavras_msg or get_close_matches(palavra, palavras_msg, n=1, cutoff=0.75)
        for palavra in palavras_valor
    )


def _merge_address(
    session: ConversationSession, address: Any, turn: Turno, mensagem: str = ""
) -> None:
    """Endereço é objeto: o cliente completa em qualquer ordem, em qualquer turno."""
    if address is None:
        return
    endereco = address_of(session)
    salvou = False
    for campo, valor in address.model_dump().items():
        if not valor:
            continue
        if mensagem and not _disse_isso(str(valor), mensagem):
            logger.info(
                "endereço: campo %s=%r descartado, não está na mensagem do cliente",
                campo,
                valor,
            )
            continue
        endereco[campo] = valor
        salvou = True

    if not salvou:
        # Todo campo caiu na checagem: o modelo inventou o endereço inteiro.
        # Marcar "entrega" aqui grudava a taxa de R$ 5 num pedido em que o
        # cliente não falou nem de endereço nem de entrega.
        return

    session.slots["address"] = endereco
    ja_era_entrega = fulfillment_of(session) is FulfillmentType.ENTREGA
    set_fulfillment(session, FulfillmentType.ENTREGA)
    if not missing_address_fields(endereco):
        turn.say(r.endereco_salvo(endereco, novo_para_entrega=not ja_era_entrega))
    turn.changed = True


#: Palavras de nome de sabor que aparecem em qualquer frase ("Doce DE leite",
#: "Iogurte COM amarena"): não provam que o cliente citou o sabor.
_PALAVRAS_DE_LIGACAO = frozenset({"com", "sem", "dos", "das", "para", "por"})


def _duplicates_complete_item(
    session: ConversationSession, product: CatalogProduct, flavor_names: Sequence[str]
) -> bool:
    """Este produto+sabores já é um item COMPLETO e idêntico no carrinho?"""
    alvo = {normalize(n) for n in flavor_names}
    return any(
        item.product_id == product.id and {normalize(c.name) for c in item.complements} == alvo
        for item in session.cart.items
    )


def _mentioned_in_message(
    product: CatalogProduct, flavor_names: Sequence[str], mensagem: str
) -> bool:
    """O cliente citou este produto ou algum destes sabores nesta mensagem?

    Mais estrito que `_disse_isso`, de propósito: lá a semelhança frouxa
    perdoa erro de digitação num endereço; aqui ela fazia "pode fechar" contar
    como citação de "Pote" ("pode" e "pote" têm 75% de semelhança), a trava
    contra item reemitido não segurava e o pedido saía em dobro.
    """
    if not mensagem:
        return False
    palavras = [p for p in re.split(r"[^a-z0-9]+", normalize(mensagem)) if p]

    def citada(palavra: str) -> bool:
        if palavra in palavras:
            return True
        # Erro de digitação só em palavra comprida, e com semelhança alta.
        return len(palavra) >= 5 and bool(get_close_matches(palavra, palavras, n=1, cutoff=0.85))

    def nome_citado(nome: str) -> bool:
        partes = [p for p in re.split(r"[^a-z0-9]+", normalize(nome)) if len(p) >= 3]
        return any(citada(p) for p in partes if p not in _PALAVRAS_DE_LIGACAO)

    return nome_citado(product.name) or any(nome_citado(nome) for nome in flavor_names)


def _op_add_item(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    """Item NOVO no pedido — com uma exceção, que evita item fantasma.

    Se já existe um item EM MONTAGEM do mesmo produto, a operação cai nele. O
    modelo manda `add_item` com frequência para o que é resposta à pergunta
    dos sabores ("pistache e morango" depois de "fechado, G - 500ml!"), e sem
    isto cada resposta dessas criava outro pote vazio: o pedido enchia de
    itens que ninguém pediu e nenhum deles ficava completo.

    Quem quer mesmo um segundo pote igual diz "outro igual" (duplicate_item)
    ou dá a quantidade — e o pote só vira "de verdade" depois de fechado.
    """
    product, problema = _find_product(deps, op, mensagem)
    pendente = _pending(deps, session)

    if product is None:
        # Sem produto identificado, mas com sabores: é resposta à pergunta do
        # item que está aberto.
        if pendente is not None and (op.add_flavors or op.remove_flavors):
            _flavors_into(deps, pendente, op, turn, mensagem)
            if _is_complete(deps, pendente):
                turn.say(r.item_adicionado(pendente))
            return
        if problema:
            turn.say(problema)
            turn.answered = True
        return

    if pendente is not None and pendente.product_id == product.id:
        if op.quantity:
            pendente.quantity = max(1, op.quantity)
            turn.changed = True
        _flavors_into(deps, pendente, op, turn, mensagem)
        if _is_complete(deps, pendente):
            turn.say(r.item_adicionado(pendente))
        return

    # Uma resposta curta ("sim", um pedido de atendente) às vezes faz o
    # modelo devolver add_item RECRIANDO um item que já está completo no
    # carrinho, como se estivesse "confirmando" o que já tinha sido pedido —
    # dobrando o subtotal sem o cliente ter dito nada sobre o item. Só barra
    # quando a mensagem não cita nem o produto nem nenhum dos sabores: quem
    # de fato pede outro igual, cedo ou tarde, nomeia o que quer.
    if _duplicates_complete_item(session, product, op.add_flavors) and not _mentioned_in_message(
        product, op.add_flavors, mensagem
    ):
        logger.info(
            "add_item ignorado: %s %s já está completo no carrinho e não foi citado em %r",
            product.name, op.add_flavors, mensagem,
        )
        turn.ruido = True
        return

    item = _new_item(session, product, op.quantity or 1)
    turn.changed = True
    _flavors_into(deps, item, op, turn, mensagem)
    if _is_complete(deps, item):
        turn.say(r.item_adicionado(item))

    if turn.sabores_removidos:
        # Troca de tamanho ("na verdade quero o pequeno") costuma chegar como
        # remove_item + add_item, não como replace_item — e o modelo às vezes
        # só reaproveita UM dos sabores anteriores, sem nunca dizer qual
        # sumiu. Só avisa quando o produto novo tem grupo de sabor (senão
        # "tira o pote, bota uma casquinha" soaria como se tivesse perdido
        # sabor, quando na verdade o cliente só trocou de produto mesmo).
        grupo = _group_of(deps, item)
        if grupo is not None:
            ficaram = {normalize(c.name) for c in item.complements}
            perdidos = [n for n in turn.sabores_removidos if normalize(n) not in ficaram]
            if perdidos:
                turn.say(r.sabores_perdidos_na_troca(perdidos))
        turn.sabores_removidos = []


def _op_update_item(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    """Mexe num item que já existe — nunca cria um novo."""
    # Trocar o produto (replace) tem prioridade sobre mexer em sabor.
    quer_trocar_produto = op.action is Action.REPLACE_ITEM or (
        op.product_name and not op.add_flavors and not op.remove_flavors
    )
    if quer_trocar_produto:
        product, problema = _find_product(deps, op, mensagem)
        if product is None:
            if problema:
                turn.say(problema)
                turn.answered = True
            return
        # Aqui `product_name` é o produto NOVO, não o alvo: procurar o alvo
        # por ele acharia "o Pote 240ml que ainda não existe no pedido".
        index = _target(
            deps, session, Operation(action=op.action, item_index=op.item_index)
        )
        if index is None:
            if session.cart.is_empty:
                # "na verdade quero o médio" sem nada no pedido: é um item novo.
                _op_add_item(deps, session, op, turn, mensagem)
                return
            turn.say(r.perguntar_qual_item(session.cart))
            turn.answered = True
            return
        antigo = session.cart.items[index]
        if antigo.product_id == product.id:
            _flavors_into(deps, antigo, op, turn, mensagem)
            return
        _replace_product(deps, session, index, product, turn)
        return

    index = _target(deps, session, op, mensagem, turn=turn)
    if index is None:
        turn.say(r.perguntar_qual_item(session.cart))
        turn.answered = True
        return

    item = session.cart.items[index]
    estava_completo = _is_complete(deps, item)
    _flavors_into(deps, item, op, turn, mensagem)
    if turn.changed and estava_completo and _is_complete(deps, item):
        turn.say(r.item_alterado(item))


def _replace_product(
    deps: AgentDeps,
    session: ConversationSession,
    index: int,
    product: CatalogProduct,
    turn: Turno,
) -> None:
    """Troca o produto do item mantendo os sabores que ainda existem nele."""
    antigo = session.cart.items[index]
    novo = CartItem(
        product_id=product.id,
        product_name=product.name,
        unit_base_price=product.base_price,
        quantity=antigo.quantity,
    )
    session.cart.items[index] = novo
    group = _group_of(deps, novo)
    if group is not None and antigo.complements:
        achados, _ = _find_flavors(group, [c.name for c in antigo.complements])
        _apply_flavors(novo, group, add=achados, remove_names=[], turn=turn)
        ficaram = {normalize(c.name) for c in novo.complements}
        perdidos = [c.name for c in antigo.complements if normalize(c.name) not in ficaram]
        if perdidos:
            # O tamanho novo cabe menos sabores que o antigo tinha — dizer
            # qual sumiu é o que falta pro cliente não descobrir sozinho lendo
            # o resumo com atenção.
            turn.say(r.sabores_perdidos_na_troca(perdidos))
    turn.say(r.produto_trocado(antigo.product_name, product.name))
    turn.changed = True


#: Palavras que mostram que o cliente está falando da TAXA, não de um produto.
_FALA_DE_TAXA = ("taxa", "frete", "entrega gratis", "entrega gratuita")


def _fala_de_taxa(mensagem: str) -> bool:
    limpo = normalize(mensagem)
    return any(marca in limpo for marca in _FALA_DE_TAXA)


def _op_remove_item(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    if session.cart.is_empty:
        turn.say(r.pedido_vazio())
        turn.answered = True
        return

    # "tira essa taxa aí vai" não é pedido para apagar produto. Vem antes de
    # resolver o alvo de propósito: com um item só no carrinho o alvo é
    # resolvido sozinho, e o pote sumiria sem ninguém perguntar nada.
    if not op.product_name and op.item_index is None and _fala_de_taxa(mensagem):
        turn.say(
            answer(
                topic="taxa_entrega",
                question=mensagem,
                raw_text=mensagem,
                catalog=deps.catalog,
                settings=deps.settings,
                cart=session.cart,
            )
        )
        turn.answered = True
        return

    # Sem alvo nomeado pelo modelo E sem palavra de remoção na frase, isto não
    # é um pedido para apagar nada: "bom dia" com um remove_item do modelo
    # esvaziava o carrinho. Com `item_index` ou `product_name` o modelo
    # apontou para algo concreto, e aí a remoção segue normalmente.
    #
    # Vale também quando a operação só cita SABORES: "quero os dois de
    # pistache" voltava como remove_item com remove_flavors=["Pistache"], e o
    # sabor que o cliente acabou de PEDIR era tirado do pote.
    sem_alvo = op.item_index is None and not op.product_name
    if sem_alvo and mensagem and not _remocao_dita(mensagem):
        logger.info("remove_item descartado, sem sinal em %r", mensagem)
        turn.ruido = True
        return

    # Número que não existe mais no carrinho (sobra de um turno anterior — o
    # modelo às vezes repete um `item_index` de uma mensagem passada mesmo
    # quando o cliente só disse "pode fechar, vou retirar", sem pedir nada
    # removido). Com um item só no carrinho, `_target` tem uma regra de
    # "chutar esse item" justamente para número fora da faixa — e sem esta
    # guarda ela apagava o único item do pedido numa mensagem que não falava
    # de remover coisa nenhuma. Achado em simulação de conversa real: o
    # pedido inteiro desaparecia bem na hora de fechar.
    numero_nao_existe = (
        op.item_index is not None
        and not (1 <= op.item_index <= len(session.cart.items))
    )
    if numero_nao_existe and mensagem and not _remocao_dita(mensagem):
        logger.info(
            "remove_item descartado: item_index=%s não existe e sem sinal em %r",
            op.item_index, mensagem,
        )
        turn.ruido = True
        return

    index = _target(deps, session, op, mensagem, turn=turn)

    # "tira o pistache" é tirar o sabor, não o item.
    #
    # Esta guarda é a mais importante do módulo: enquanto a operação só citar
    # SABORES — sem número de item e sem nome de produto —, ela não pode
    # apagar item nenhum. O modelo manda remove_item com remove_flavors com
    # alguma frequência (dizer "pistache, morango e pistache" já bastou), e
    # sem isto o cliente perde o pote inteiro por ter repetido um sabor.
    so_fala_de_sabor = bool(op.remove_flavors) and not op.product_name and op.item_index is None
    if op.remove_flavors and index is not None:
        item = session.cart.items[index]
        group = _group_of(deps, item)
        tem_o_sabor = any(
            normalize(c.name) in {normalize(n) for n in op.remove_flavors}
            for c in item.complements
        )
        if group is not None and (tem_o_sabor or so_fala_de_sabor):
            # "tira o brownie e poe coco no lugar" é UMA troca. O `add=[]`
            # fixo daqui jogava fora o sabor novo: o antigo saía, o substituto
            # nunca entrava, e o cliente ficava com o pote faltando sabor sem
            # ninguém avisar. Os sabores passam pelo mesmo caminho do resto
            # (`_flavors_into`), que confere contra o catálogo e ainda recupera
            # o que o modelo tenha deixado cair da lista.
            _flavors_into(deps, item, op, turn, mensagem)
            return
    if so_fala_de_sabor:
        return  # sabor que não está em lugar nenhum: não se apaga o item por isso

    if index is None:
        turn.say(r.perguntar_qual_item(session.cart))
        turn.answered = True
        return

    # "tira o chocolate" num pote que não tem chocolate: o modelo às vezes
    # devolve isso como remove_item num índice puro, sem citar
    # `remove_flavors` — e o item inteiro sumia por um sabor que nunca
    # esteve lá. Palavra de sabor do grupo do item resolvido, que o item não
    # tem, é sinal forte de sabor errado, não de apagar tudo. Achado em
    # simulação de conversa real.
    if not op.remove_flavors and not op.product_name and mensagem:
        item_candidato = session.cart.items[index]
        group = _group_of(deps, item_candidato)
        if group is not None:
            existentes = {normalize(c.name) for c in item_candidato.complements}
            sabor_ausente = next(
                (
                    c for c in _sabores_ditos(group, mensagem)
                    if normalize(c.name) not in existentes
                ),
                None,
            )
            if sabor_ausente is not None:
                turn.say(r.sabor_nao_esta_no_pedido(sabor_ausente.name, item_candidato))
                turn.answered = True
                return

    item = session.cart.items[index]

    # "tira UMA casquinha" com 3 no pedido tira uma, não a linha inteira. O
    # executor ignorava `quantity` e apagava as três — o cliente perdia R$ 18
    # e o bot ainda dizia "Tirei o Casquinha", no singular, escondendo o
    # tamanho do estrago.
    if op.quantity and 0 < op.quantity < item.quantity:
        item.quantity -= op.quantity
        turn.say(r.quantidade_alterada(item))
        turn.changed = True
        return

    removido = session.cart.items.pop(index)
    turn.say(r.item_removido(removido.product_name))
    turn.changed = True
    turn.sabores_removidos = [c.name for c in removido.complements]


def _op_quantity(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    if op.quantity is None:
        return

    index = _target(deps, session, op, mensagem, turn=turn)
    if index is None:
        # "quero 2 cascões" com o cascão fora do pedido é adicionar, não
        # mudar a quantidade do que já está lá — senão o cliente leva dois
        # potes de R$ 50 achando que pediu dois casquinhos.
        if op.product_name and deps.catalog.product_by_name(op.product_name):
            _op_add_item(deps, session, op, turn, mensagem)
            return
        turn.say(r.perguntar_qual_item(session.cart))
        turn.answered = True
        return

    item = session.cart.items[index]
    item.quantity = max(1, op.quantity)
    turn.say(r.quantidade_alterada(item))
    turn.changed = True


def _op_duplicate(
    deps: AgentDeps,
    session: ConversationSession,
    op: Operation,
    turn: Turno,
    mensagem: str = "",
) -> None:
    # "põe também 2 cascões" chega do modelo como duplicate_item com o nome de
    # OUTRO produto. Duplicar aí repetiria o pote de R$ 50 que já estava no
    # carrinho. Quando o nome é de outro item, isto é adicionar, não duplicar.
    if op.product_name:
        alvo = deps.catalog.product_by_name(op.product_name)
        index = _target(
            deps, session, Operation(action=op.action, item_index=op.item_index), turn=turn
        )
        atual = session.cart.items[index] if index is not None else None
        if alvo is not None and (atual is None or alvo.id != atual.product_id):
            _op_add_item(deps, session, op, turn, mensagem)
            return

    if session.cart.is_empty:
        turn.say(r.pedido_vazio())
        turn.answered = True
        return

    # "tira essa taxa aí vai" não é pedido para apagar produto. Vem antes de
    # resolver o alvo de propósito: com um item só no carrinho o alvo é
    # resolvido sozinho, e o pote sumiria sem ninguém perguntar nada.
    if not op.product_name and op.item_index is None and _fala_de_taxa(mensagem):
        turn.say(
            answer(
                topic="taxa_entrega",
                question=mensagem,
                raw_text=mensagem,
                catalog=deps.catalog,
                settings=deps.settings,
                cart=session.cart,
            )
        )
        turn.answered = True
        return

    index = _target(deps, session, op, mensagem, turn=turn)
    if index is None:
        index = len(session.cart.items) - 1
    copia = session.cart.items[index].model_copy(deep=True)
    copia.quantity = op.quantity or 1
    session.cart.items.append(copia)
    turn.say(r.item_adicionado(copia))
    turn.changed = True


# ---------------------------------------------------------------------------
# Respostas que só leem
# ---------------------------------------------------------------------------

def menu(deps: AgentDeps, session: ConversationSession) -> str:
    session.slots[LAST_OFFER] = [p.name for p in deps.catalog.available_products]
    session.slots[CARDAPIO_MOSTRADO] = True
    return r.cardapio(deps.catalog)


async def pending_order_status(deps: AgentDeps, session: ConversationSession) -> str:
    """"qual sabor eu escolhi mesmo?", "quanto vou pagar?" depois do Pix emitido.

    `place_order` esvazia o carrinho ao gerar o Pix — sem isto, qualquer
    pergunta sobre o pedido que o cliente ACABOU de fazer caía na resposta de
    carrinho vazio ("o que você vai querer hoje?"), como se o pedido tivesse
    sumido. O pedido não sumiu: só saiu do carrinho para `active_order_id`.
    """
    if session.active_order_id is None:
        return r.pedido_vazio()
    try:
        summary = await deps.order_summary(deps.db, session.active_order_id)
    except Exception:
        logger.exception("falha ao buscar o pedido %s para responder o cliente", session.active_order_id)
        summary = None
    if summary is None:
        return r.pedido_aguardando_pagamento()
    return r.situacao_do_pedido(summary)


def _total_reply(deps: AgentDeps, session: ConversationSession) -> str:
    if session.cart.is_empty:
        return r.pedido_vazio()
    kind = fulfillment_of(session)
    return r.resposta_do_total(
        session.cart,
        deps.settings.delivery_fee,
        is_pickup=None if kind is None else kind is FulfillmentType.RETIRADA,
        pending=pending_index(deps, session),
    )


def _answer_question(
    deps: AgentDeps, session: ConversationSession, op: Operation
) -> str:
    return answer(
        topic=op.question_topic,
        question=op.question_text or "",
        raw_text=op.raw_text,
        catalog=deps.catalog,
        settings=deps.settings,
        cart=session.cart,
    )
