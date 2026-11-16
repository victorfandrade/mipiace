"""Fechamento: dependências do agente, endereço, pedido e cobrança.

`place_order` é o único lugar que cria pedido e gera Pix.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

from app import textos as r
from app.agente.estados import advance
from app.agente.sessao import get_saved_address, has_paid_order
from app.configuracao import Settings, get_settings
from app.dominio import CatalogSnapshot, FulfillmentType, OrderChannel, OrderStatus, PaymentMethod
from app.dominio import ConversationState as S
from app.servicos import (
    create_order_from_cart,
    create_pix_for_order,
    get_order_summary,
    register_cod_payment,
    update_order_status,
)

if TYPE_CHECKING:
    from app.agente.sessao import ConversationSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Fechamento: endereço, pedido e Pix
# ---------------------------------------------------------------------------


CreateOrder = Callable[..., Awaitable[Any]]
CreatePix = Callable[..., Awaitable[Any]]
RegisterCodPayment = Callable[..., Awaitable[Any]]
OrderSummaryFn = Callable[..., Awaitable[Any]]
CancelOrderFn = Callable[[Any, UUID], Awaitable[Any]]


@dataclass(slots=True)
class AgentDeps:
    """Tudo que o agente consome de fora — injetado para poder testar sem banco."""

    db: Any
    catalog: CatalogSnapshot
    settings: Settings
    create_order: CreateOrder
    create_pix: CreatePix
    order_summary: OrderSummaryFn
    cancel_order: CancelOrderFn | None = None
    saved_address: Callable[[], Awaitable[dict[str, Any] | None]] | None = None
    returning_customer: Callable[[], Awaitable[bool]] | None = None
    #: Cartão/dinheiro cobrados na entrega — `None` só em teste que não usa
    #: esse caminho; em produção `build_deps` sempre preenche.
    register_cod_payment: RegisterCodPayment | None = None
    channel: OrderChannel = OrderChannel.WHATSAPP


async def build_deps(
    db: Any,
    catalog: CatalogSnapshot,
    *,
    phone: str | None = None,
    channel: OrderChannel = OrderChannel.WHATSAPP,
) -> AgentDeps:
    """Monta as dependências reais do agente."""

    async def _saved_address() -> dict[str, Any] | None:
        if phone is None:
            return None
        return await get_saved_address(db, phone)

    async def _returning_customer() -> bool:
        if phone is None:
            return False
        return await has_paid_order(db, phone)

    async def _cancel_order(db: Any, order_id: UUID) -> Any:
        return await update_order_status(db, order_id, OrderStatus.CANCELADO)

    return AgentDeps(
        db=db,
        catalog=catalog,
        settings=get_settings(),
        create_order=create_order_from_cart,
        create_pix=create_pix_for_order,
        order_summary=get_order_summary,
        cancel_order=_cancel_order,
        saved_address=_saved_address,
        returning_customer=_returning_customer,
        register_cod_payment=register_cod_payment,
        channel=channel,
    )


# ---------------------------------------------------------------------------
# Endereço
# ---------------------------------------------------------------------------

def address_of(session: ConversationSession) -> dict[str, Any]:
    address = session.slots.get("address")
    return dict(address) if isinstance(address, dict) else {}


def missing_address_fields(address: dict[str, Any]) -> list[str]:
    return [f for f in ("rua", "numero", "bairro") if not (address.get(f) or "").strip()]


#: Slot onde fica a escolha do cliente: "entrega" ou "retirada".
FULFILLMENT_SLOT = "fulfillment"


def fulfillment_of(session: ConversationSession) -> FulfillmentType | None:
    """O que o cliente escolheu, ou None se ainda não foi perguntado."""
    raw = session.slots.get(FULFILLMENT_SLOT)
    if raw in (FulfillmentType.RETIRADA, FulfillmentType.RETIRADA.value):
        return FulfillmentType.RETIRADA
    if raw in (FulfillmentType.ENTREGA, FulfillmentType.ENTREGA.value):
        return FulfillmentType.ENTREGA
    return None


def set_fulfillment(session: ConversationSession, kind: FulfillmentType) -> None:
    session.slots[FULFILLMENT_SLOT] = kind.value


#: Slot onde fica a escolha do cliente: "cartao" ou "dinheiro". Ausente = Pix,
#: o padrão — por isso não há valor "pix" guardado aqui, só a exceção.
PAYMENT_METHOD_SLOT = "payment_method"


def payment_method_of(session: ConversationSession) -> PaymentMethod:
    """Pix é o padrão: só volta cartão/dinheiro quando o cliente decidiu isso."""
    raw = session.slots.get(PAYMENT_METHOD_SLOT)
    if raw in (PaymentMethod.CARTAO, PaymentMethod.CARTAO.value):
        return PaymentMethod.CARTAO
    if raw in (PaymentMethod.DINHEIRO, PaymentMethod.DINHEIRO.value):
        return PaymentMethod.DINHEIRO
    return PaymentMethod.PIX


def set_payment_method(session: ConversationSession, method: PaymentMethod) -> None:
    session.slots[PAYMENT_METHOD_SLOT] = method.value


def final_summary(deps: AgentDeps, session: ConversationSession) -> str:
    return r.resumo_final(
        session.cart,
        delivery_fee=deps.settings.delivery_fee,
        address=address_of(session),
        is_pickup=fulfillment_of(session) is FulfillmentType.RETIRADA,
        payment_method=payment_method_of(session),
    )


# ---------------------------------------------------------------------------
# Do carrinho ao Pix
# ---------------------------------------------------------------------------

async def _abandon_pending_order(deps: AgentDeps, session: ConversationSession) -> None:
    """Descarta um pedido que ficou esperando o Pix e já não bate com o carrinho.

    Sem isto, `place_order` reaproveitava esse `pending_order_id` na próxima
    tentativa e gerava o Pix para os itens/total de ANTES da edição — o
    cliente pagava um valor que não correspondia ao que tinha acabado de
    pedir. O pedido abandonado é cancelado no banco (melhor esforço) para não
    ficar como um pedido "novo" órfão na fila da cozinha.
    """
    pending = session.slots.pop("pending_order_id", None)
    if not pending or deps.cancel_order is None:
        return
    try:
        await deps.cancel_order(deps.db, UUID(pending))
    except Exception:
        logger.exception("não deu para cancelar o pedido pendente %s", pending)


async def place_order(deps: AgentDeps, session: ConversationSession) -> list[str]:
    """Cria o pedido e cobra — Pix por aqui, ou cartão/dinheiro na entrega.

    Guarda o id do pedido em `pending_order_id` assim que ele é criado: se a
    cobrança falhar depois (provedor fora do ar, token ausente) e o cliente
    mandar "sim" de novo, reaproveitamos o mesmo pedido em vez de duplicar a
    compra.

    Cartão e dinheiro não têm Pix pra esperar — o pedido já nasce confirmado
    e vai direto pra cozinha (`status=PREPARANDO`), igual ao lançamento
    manual do painel quando o agente está fora do ar.
    """
    pending_id = session.slots.get("pending_order_id")
    kind = fulfillment_of(session) or FulfillmentType.ENTREGA
    method = payment_method_of(session)
    try:
        if pending_id:
            summary = await deps.order_summary(deps.db, UUID(pending_id))
        else:
            summary = None

        if summary is not None:
            order_id, order_code, order_total = UUID(pending_id), summary.code, summary.total
        else:
            extra = {"status": OrderStatus.PREPARANDO} if method is not PaymentMethod.PIX else {}
            order = await deps.create_order(
                deps.db,
                cart=session.cart,
                phone=session.phone,
                customer_name=session.slots.get("customer_name"),
                fulfillment_type=kind,
                # Retirada não tem endereço: mandar um dict vazio criaria uma
                # linha em `addresses` sem rua nem número.
                address=address_of(session) if kind is FulfillmentType.ENTREGA else None,
                channel=deps.channel,
                notes=session.slots.get("notes"),
                **extra,
            )
            order_id, order_code, order_total = order.id, order.code, order.total
            session.slots["pending_order_id"] = str(order_id)

        if method is PaymentMethod.PIX:
            charge = await deps.create_pix(deps.db, order_id)
        else:
            await deps.register_cod_payment(deps.db, order_id, method)
    except Exception:
        logger.exception("falha ao criar pedido/cobrança para %s", session.phone)
        return [r.pix_falhou()]

    session.active_order_id = order_id
    session.cart.items.clear()
    session.slots.pop("pending_order_id", None)
    # "draft" é de conversas abertas na versão anterior do executor; some junto
    # para a próxima conversa desse cliente começar limpa.
    session.slots.pop("draft", None)
    session.slots.pop("closing", None)
    session.slots.pop("awaiting_confirm", None)
    session.fail_count = 0

    if method is PaymentMethod.PIX:
        advance(session, S.AGUARDANDO_PAGAMENTO)
        return r.mensagem_do_pix(
            order_code=order_code,
            total=order_total,
            qr_code=charge.qr_code,
            expires_minutes=deps.settings.pix_expiration_minutes,
        )

    advance(session, S.CONCLUIDO)
    return [
        r.pedido_confirmado_pagamento_na_entrega(
            order_code=order_code,
            total=order_total,
            method=method,
            is_pickup=kind is FulfillmentType.RETIRADA,
        )
    ]
