"""Orquestração: o que o mundo externo chama.

`handle_inbound` (mensagem do cliente), `handle_outbound_echo` (mensagem
que saiu do número da loja), `notify_payment_approved` (webhook do Pix) e
`send_pending_pix_reminders` (laço periódico).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from uuid import UUID

from sqlalchemy import text

from app import textos as r
from app.agente.agrupador import _lock_for
from app.agente.audio import get_audio_transcriber, resolve_audio_message
from app.agente.canais import EvolutionAdapter, get_channel_adapter
from app.agente.estados import assert_transition
from app.agente.fechamento import build_deps
from app.agente.llm import get_llm_client
from app.agente.maquina import describe_situation, run_machine
from app.agente.plano import AgentPlan
from app.agente.sessao import (
    _SELECT,
    _row_to_session,
    already_seen,
    find_by_active_order,
    load_or_create,
    log_message,
    recent_turns,
    save_session,
)
from app.configuracao import get_settings
from app.dominio import CatalogSnapshot, ConversationState, MessageDirection, OrderChannel
from app.dominio import ConversationState as S
from app.servicos import get_catalog_snapshot, get_order_summary, get_pending_payment

if TYPE_CHECKING:
    from app.agente.canais import InboundMessage
    from app.agente.fechamento import AgentDeps
    from app.agente.sessao import ConversationSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Orquestração: quem o mundo externo chama
# ---------------------------------------------------------------------------


_CHANNEL_TO_ORDER_CHANNEL = {
    "whatsapp": OrderChannel.WHATSAPP,
    "console": OrderChannel.SIMULADOR,
    "simulador": OrderChannel.SIMULADOR,
}


# Indireção nomeada: os testes trocam esta função por um catálogo de mentira.
async def _fetch_catalog(db: Any) -> CatalogSnapshot:
    return await get_catalog_snapshot(db)


async def _build_deps(db: Any, catalog: CatalogSnapshot, session: ConversationSession) -> AgentDeps:
    return await build_deps(
        db,
        catalog,
        phone=session.phone,
        channel=_CHANNEL_TO_ORDER_CHANNEL.get(session.channel, OrderChannel.WHATSAPP),
    )


async def handle_inbound(
    session: Any,
    message: InboundMessage,
    *,
    channel_name: str = "whatsapp",
) -> list[str]:
    """Processa uma mensagem recebida e devolve o que o agente respondeu.

    `session` aqui é a sessão do BANCO (AsyncSession) — o estado da conversa
    é carregado dentro. Em atendimento humano o executor decide o que fazer:
    ele para de conduzir o pedido, mas continua ouvindo (ver `maquina.py`).
    """
    if await already_seen(session, message.provider_message_id):
        logger.info(
            "mensagem %s reentregue pelo canal; já foi atendida",
            message.provider_message_id,
        )
        return []

    if message.media_type == "audio" and not message.text:
        message = await resolve_audio_message(
            message,
            adapter=EvolutionAdapter(get_settings()),
            transcriber=get_audio_transcriber(),
        )

    conversation = await load_or_create(session, message.phone, channel_name)
    state_before = conversation.state

    if message.profile_name and "customer_name" not in conversation.slots:
        conversation.slots["customer_name"] = message.profile_name

    if message.media_type == "audio" and not message.text.strip():
        # Não deu para ouvir (Evolution fora do ar, sem chave da OpenAI, áudio
        # longo ou corrompido). Isto não é "não entendi" do cliente — é falha
        # nossa — então não consome o contador de reparo progressivo nem
        # gasta uma chamada de LLM com uma mensagem que sabemos vazia.
        await log_message(
            session,
            conversation_id=conversation.id,
            direction=MessageDirection.ENTRADA,
            content="[áudio não transcrito]",
            state_before=state_before,
            state_after=conversation.state,
            provider_message_id=message.provider_message_id,
        )
        replies = [r.audio_nao_transcrito()]
        await _deliver(session, conversation, replies, channel_name)
        return replies

    catalog = await _fetch_catalog(session)
    deps = await _build_deps(session, catalog, conversation)
    situation = describe_situation(deps, conversation)
    plan = await _interpret(session, conversation, catalog, message.text, situation)
    replies = await run_machine(deps, conversation, plan, message.text)

    await save_session(session, conversation)
    await log_message(
        session,
        conversation_id=conversation.id,
        direction=MessageDirection.ENTRADA,
        content=message.text,
        state_before=state_before,
        state_after=conversation.state,
        detected_intent=_first_action(plan),
        confidence=plan.confidence,
        llm_model=plan.model,
        llm_usage=plan.usage,
        provider_message_id=message.provider_message_id,
    )

    await _deliver(session, conversation, replies, channel_name)
    return replies


async def handle_outbound_echo(
    session: Any, message: InboundMessage, *, channel_name: str = "whatsapp"
) -> None:
    """Registra uma mensagem que SAIU do número da loja sem passar pelo bot.

    Cobre duas origens, ambas com `key.fromMe=true` no Baileys: o eco do que o
    próprio bot mandou (já registrado em `_deliver`, então aqui só bate no
    `ON CONFLICT` e não duplica) e uma resposta que o lojista digitou na mão no
    celular — essa é nova, e é o que faz o painel espelhar a conversa inteira,
    não só o que o bot conduziu. Nunca chama o LLM nem a máquina de estados.
    """
    conversation = await load_or_create(session, message.phone, channel_name)
    await log_message(
        session,
        conversation_id=conversation.id,
        direction=MessageDirection.SAIDA,
        content=message.text,
        state_after=conversation.state,
        provider_message_id=message.provider_message_id,
    )

    if conversation.handoff:
        # Alguém da loja está respondendo pelo celular: o relógio que devolve a
        # conversa ao bot recomeça a cada fala humana. (Em handoff o bot não
        # envia nada, então todo `fromMe` daqui é gente de verdade.)
        conversation.touch_handoff()
        await save_session(session, conversation)


async def _interpret(
    db: Any,
    conversation: ConversationSession,
    catalog: CatalogSnapshot,
    text: str,
    situation: str,
) -> AgentPlan:
    """Chama o LLM; qualquer falha vira plano vazio e o executor repergunta."""
    try:
        history = await recent_turns(db, conversation.id)
    except Exception:
        logger.warning("sem histórico para o LLM", exc_info=True)
        history = []

    try:
        plan = await get_llm_client().interpret(
            catalog=catalog,
            history=history,
            message=text,
            situation=situation,
        )
    except Exception:
        # O cliente real já trata os próprios erros; isto é o cinto de segurança.
        logger.exception("cliente de LLM levantou exceção inesperada")
        return AgentPlan(llm_unavailable=True)

    if plan.malformed:
        # O modelo respondeu, mas sem nada aproveitável (sem tool call, JSON
        # fora do contrato) — diferente de um cliente confuso. Vale uma
        # segunda tentativa, com um empurrão curto, antes de gastar uma
        # rodada da escada de reparo progressivo com isso.
        logger.info("plano malformado para %s; tentando reparo uma vez", conversation.phone)
        reparo = situation + (
            "\n\n[A resposta anterior não gerou nenhuma operação válida. "
            "Confira o cardápio e tente de novo.]"
        )
        try:
            segunda = await get_llm_client().interpret(
                catalog=catalog,
                history=history,
                message=text,
                situation=reparo,
            )
        except Exception:
            logger.exception("cliente de LLM levantou exceção inesperada no reparo")
            return AgentPlan(llm_unavailable=True)
        return segunda

    return plan


def _first_action(plan: AgentPlan) -> str | None:
    """O que vai para o painel na coluna de intenção."""
    return plan.operations[0].action.value if plan.operations else None


async def _deliver(
    db: Any,
    conversation: ConversationSession,
    replies: list[str],
    channel_name: str,
) -> None:
    """Envia pelo canal e registra cada resposta em conversation_messages."""
    adapter = get_channel_adapter(channel_name)
    for reply in replies:
        provider_id = None
        try:
            provider_id = await adapter.send_text(conversation.phone, reply)
        except Exception:
            logger.exception("falha ao enviar resposta por %s", channel_name)
        await log_message(
            db,
            conversation_id=conversation.id,
            direction=MessageDirection.SAIDA,
            content=reply,
            state_after=conversation.state,
            provider_message_id=provider_id,
        )


async def notify_payment_approved(session: Any, order_id: UUID) -> None:
    """Avisa o cliente que o Pix caiu e fecha a conversa.

    Chamada pelo webhook do Mercado Pago. Nunca levanta: um erro aqui não pode
    fazer o provedor reenviar a notificação para sempre.

    Roda sob o mesmo cadeado por telefone dos turnos (`_lock_for`) e relê a
    conversa já dentro dele: sem isso, um turno do cliente em andamento —
    que leu o estado ANTES do pagamento — salvava por cima e devolvia a
    conversa para "aguardando pagamento" depois do Pix já confirmado.
    """
    try:
        conversation = await find_by_active_order(session, order_id)
    except Exception:
        logger.exception("falha ao localizar conversa do pedido %s", order_id)
        return

    if conversation is None:
        logger.info("pagamento aprovado sem conversa associada (pedido %s)", order_id)
        return

    async with _lock_for(conversation.phone):
        try:
            conversation = await find_by_active_order(session, order_id)
        except Exception:
            logger.exception("falha ao reler a conversa do pedido %s", order_id)
            return
        if conversation is None:
            logger.info("conversa do pedido %s mudou de pedido antes do aviso", order_id)
            return
        await _notify_payment_locked(session, conversation, order_id)


async def _notify_payment_locked(
    session: Any, conversation: ConversationSession, order_id: UUID
) -> None:
    code = await _order_code(session, order_id)
    text = r.pagamento_confirmado(code)

    if conversation.state is ConversationState.AGUARDANDO_PAGAMENTO:
        assert_transition(conversation.state, ConversationState.CONCLUIDO)
        conversation.state = ConversationState.CONCLUIDO
    else:
        logger.info(
            "pagamento aprovado com a conversa em %s; só avisando o cliente",
            conversation.state,
        )

    conversation.slots.pop("options", None)
    conversation.fail_count = 0

    try:
        await save_session(session, conversation)
    except Exception:
        logger.exception("falha ao salvar conversa após pagamento")

    if conversation.handoff:
        return  # atendente humano na linha: ele avisa

    await _deliver(session, conversation, [text], conversation.channel)


async def _order_code(db: Any, order_id: UUID) -> str:
    """Código curto do pedido para a mensagem; cai no id se o serviço falhar."""
    try:
        summary = await get_order_summary(db, order_id)
    except Exception:
        logger.warning("não foi possível ler o pedido %s", order_id, exc_info=True)
        summary = None
    return getattr(summary, "code", None) or str(order_id)[:8]


# ---------------------------------------------------------------------------
# Lembrete de Pix pendente
# ---------------------------------------------------------------------------

#: Chave em `slots` com os minutos de lembrete já disparados para o Pix atual.
#: Some sozinha quando `place_order` limpa os slots de um pedido novo, então
#: um segundo Pix do mesmo cliente sempre começa sem lembrete nenhum marcado.
_PIX_REMINDER_SENT_KEY = "pix_reminders_sent"


async def _maybe_remind_pending_pix(db: Any, conversation: ConversationSession) -> None:
    """Manda o lembrete de Pix pendente se o tempo certo já passou.

    A cobrança pendente vem de `payments` (a mesma tabela que o webhook do
    Mercado Pago usa) e não da memória da conversa — só existe lembrete para
    Pix que ainda está mesmo pendente, nunca para um já pago/expirado/cancelado
    que a conversa não teve chance de perceber ainda.
    """
    if conversation.handoff or conversation.active_order_id is None:
        return

    payment = await get_pending_payment(db, conversation.active_order_id)
    if payment is None:
        return

    settings = get_settings()
    created_at = payment.created_at
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    elapsed_minutes = (datetime.now(timezone.utc) - created_at).total_seconds() / 60.0

    already_sent = conversation.slots.get(_PIX_REMINDER_SENT_KEY, [])
    milestone = None
    if (
        elapsed_minutes >= settings.pix_reminder_minutes_2
        and settings.pix_reminder_minutes_2 not in already_sent
    ):
        milestone = settings.pix_reminder_minutes_2
    elif (
        elapsed_minutes >= settings.pix_reminder_minutes_1
        and settings.pix_reminder_minutes_1 not in already_sent
    ):
        milestone = settings.pix_reminder_minutes_1
    if milestone is None:
        return

    minutos_restantes = max(1, round(settings.pix_expiration_minutes - elapsed_minutes))
    order_code = await _order_code(db, conversation.active_order_id)
    replies = r.pix_lembrete(
        order_code=order_code, qr_code=payment.qr_code, minutos_restantes=minutos_restantes
    )

    conversation.slots[_PIX_REMINDER_SENT_KEY] = [*already_sent, milestone]
    await save_session(db, conversation)
    # A marca vai para o banco ANTES de a mensagem sair: se algo falhar depois,
    # o pior caso é um lembrete a menos — e não o mesmo lembrete a cada volta.
    await db.commit()
    await _deliver(db, conversation, replies, conversation.channel)
    await db.commit()


async def send_pending_pix_reminders(db: Any) -> None:
    """Varre as conversas esperando Pix e lembra quem já esperou demais.

    Chamada pelo laço periódico do `main.py`: não há fila nem cron — é uma
    tarefa asyncio dentro do próprio processo do backend, que é só o que este
    tamanho de sistema precisa (uma instância só).

    Cada conversa é tratada sob o cadeado do telefone dela, relida dentro dele
    (um turno em andamento pode ter mudado tudo) e comitada sozinha: antes era
    uma transação para a varredura inteira, e um erro de banco numa conversa
    abortava a transação de todas — o commit final falhava, as marcas de
    lembrete se perdiam e as mensagens, já enviadas, saíam de novo na volta
    seguinte.
    """
    result = await db.execute(
        text("SELECT phone, channel FROM conversations WHERE state = :state AND channel = 'whatsapp'"),
        {"state": S.AGUARDANDO_PAGAMENTO.value},
    )
    alvos = [(row[0], row[1]) for row in result]
    await db.commit()
    for phone, channel in alvos:
        try:
            async with _lock_for(phone):
                fresh = await db.execute(
                    text(_SELECT + " WHERE phone = :phone AND channel = :channel"),
                    {"phone": phone, "channel": channel},
                )
                row = fresh.first()
                if row is None:
                    continue
                conversation = _row_to_session(row)
                if conversation.state is not S.AGUARDANDO_PAGAMENTO:
                    await db.commit()
                    continue
                await _maybe_remind_pending_pix(db, conversation)
                await db.commit()
        except Exception:
            logger.exception("falha ao lembrar Pix pendente de %s", phone)
            await db.rollback()


def settings_snapshot() -> dict[str, Any]:
    """Pequeno diagnóstico usado pela CLI e pelo simulador."""
    settings = get_settings()
    return {
        "fake_mode": settings.fake_mode,
        "llm": get_llm_client().name,
        "model": settings.openai_model,
    }
