"""Atendimento humano e cancelamento.

Entrar e sair do handoff, cancelar a conversa junto com o pedido real e
conferir se o Pix do pedido atual ainda está pendente.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from uuid import UUID

from app import textos as r
from app.agente.estados import CANCELLABLE_STATES, _go, can_transition
from app.configuracao import get_settings
from app.dominio import ConversationState as S
from app.dominio import PaymentStatus
from app.servicos import InvalidStatusTransition, OrderNotFoundError

if TYPE_CHECKING:
    from app.agente.fechamento import AgentDeps
    from app.agente.sessao import ConversationSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Atendimento humano
# ---------------------------------------------------------------------------

#: Estados que, se ativos antes do handoff, valem a pena recuperar ao voltar.
#: Perder AGUARDANDO_PAGAMENTO ao retomar era o bug: o congelamento do
#: carrinho com Pix pendente (`_MEXEM_NO_PEDIDO` em `maquina.py`) só vale
#: enquanto o estado for esse — se o retorno do handoff jogasse todo mundo
#: para CONVERSANDO, o cliente conseguia abrir um SEGUNDO pedido por baixo do
#: primeiro, ainda não pago, só por ter passado pelo atendimento humano.
_RETOMAVEL_DO_HANDOFF: frozenset[S] = frozenset(
    {S.CONFIRMANDO_PEDIDO, S.AGUARDANDO_PAGAMENTO}
)


def to_human(session: ConversationSession) -> list[str]:
    logger.info("atendimento humano acionado para %s (estava em %s)", session.phone, session.state.value)
    if not can_transition(session.state, S.ATENDIMENTO_HUMANO):
        _go(session, S.CONVERSANDO)
    if session.state is not S.ATENDIMENTO_HUMANO:
        session.slots["pre_handoff_state"] = session.state.value
    _go(session, S.ATENDIMENTO_HUMANO)
    session.handoff = True
    session.touch_handoff()
    return [r.chamou_atendente()]


def human_on_the_line(session: ConversationSession) -> bool:
    """Alguém da loja deu sinal de vida há pouco tempo."""
    if not session.handoff and session.state is not S.ATENDIMENTO_HUMANO:
        return False
    return session.handoff_idle_minutes() < get_settings().handoff_return_minutes


def resume_from_human(session: ConversationSession) -> None:
    session.handoff = False
    session.slots.pop("handoff_since", None)
    session.slots.pop("handoff_avisado_em", None)
    session.fail_count = 0
    pre_handoff = session.slots.pop("pre_handoff_state", None)
    if session.state is S.ATENDIMENTO_HUMANO:
        destino = next(
            (s for s in _RETOMAVEL_DO_HANDOFF if s.value == pre_handoff), S.CONVERSANDO
        )
        _go(session, destino)


async def cancel(deps: AgentDeps, session: ConversationSession) -> list[str]:
    """Cancela a conversa E o pedido real — as duas coisas, não só uma.

    Cancelar só a sessão foi o pior jeito de descobrir isto: o `Order` no
    banco continuava `novo`/pendente com o Pix ainda válido no provedor. Se o
    pagamento chegasse depois (atrasado, ou o cliente pagou sem ver a
    confirmação de cancelamento a tempo), o webhook aprovava normalmente e um
    pedido que a conversa já tratava como morto ia para a cozinha sem
    ninguém perceber.
    """
    if session.state in CANCELLABLE_STATES or session.state is S.ATENDIMENTO_HUMANO:
        if session.state is S.ATENDIMENTO_HUMANO:
            session.handoff = False
        _go(session, S.CANCELADO)

    order_id = session.active_order_id
    if order_id is None:
        pending = session.slots.get("pending_order_id")
        if pending:
            try:
                order_id = UUID(pending)
            except ValueError:
                order_id = None
    if order_id is not None and deps.cancel_order is not None:
        try:
            await deps.cancel_order(deps.db, order_id)
        except (OrderNotFoundError, InvalidStatusTransition):
            # Já saiu do estado em que cancelar faz sentido (cozinha já
            # finalizou, ou já tinha sido cancelado) — a conversa cancela do
            # lado dela mesmo assim; o pedido físico é do Kanban.
            logger.info("cancelamento do pedido %s no banco não se aplicava mais", order_id)
        except Exception:
            logger.exception("não deu para cancelar o pedido %s no banco", order_id)

    session.slots = {}
    session.cart.items.clear()
    session.active_order_id = None
    session.fail_count = 0
    return [r.pedido_cancelado()]


async def _pix_ainda_pendente(deps: AgentDeps, session: ConversationSession) -> bool:
    """A cobrança do pedido atual ainda está pendente de verdade no banco.

    Lê o resumo do pedido — a mesma fonte que o webhook do Mercado Pago
    mantém atualizada — porque a conversa sozinha não tem como saber que um
    Pix expirou ou foi cancelado no provedor sem essa checagem. Falha ao ler
    (ou pedido não encontrado) assume que ainda está pendente: é o lado seguro
    do erro — o pior caso vira "espera mais um pouco", não "perde o pedido".
    """
    if session.active_order_id is None:
        return False
    try:
        summary = await deps.order_summary(deps.db, session.active_order_id)
    except Exception:
        logger.exception("não deu para checar o Pix pendente do pedido %s", session.active_order_id)
        return True
    if summary is None:
        return True
    return summary.payment_status == PaymentStatus.PENDENTE
