"""Juntar balões seguidos antes de pensar, e o cadeado por telefone.

O estado daqui (`_buffers`, `_tasks`, `_phone_locks`) vive na memória do
processo: é por isso que o backend roda com uma instância só.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from app.agente.canais import InboundMessage
from app.configuracao import get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Juntar balões seguidos antes de pensar
# ---------------------------------------------------------------------------


#: Quem processa o turno já agrupado (o webhook passa um que abre sessão de
#: banco própria — a original morre junto com a request).
Handler = Callable[[InboundMessage], Awaitable[None]]


@dataclass
class _Buffer:
    """Mensagens de um telefone esperando o prazo vencer."""

    last: InboundMessage
    texts: list[str] = field(default_factory=list)
    deadline: float = 0.0
    #: ids já somados a `texts` — ver `submit`.
    seen_ids: set[str] = field(default_factory=set)


_buffers: dict[str, _Buffer] = {}
#: Referência forte para as tasks: sem isso o coletor de lixo do asyncio pode
#: recolher uma task em voo e o cliente fica sem resposta.
_tasks: set[asyncio.Task[None]] = set()

#: Um cadeado por telefone: o turno de UM cliente nunca roda duas vezes ao
#: mesmo tempo. Sem isto, uma mensagem que chega depois que a janela de
#: agrupamento fechou mas ANTES do turno anterior terminar (a chamada ao LLM
#: mais a espera do ritmo de envio somam fácil mais que os 3s padrão de
#: `WA_DEBOUNCE_SECONDS`) dispara um SEGUNDO `handle_inbound` sobre a MESMA
#: conversa — os dois leem o mesmo estado do banco, e quem salva por último
#: apaga silenciosamente o que o outro mudou.
_phone_locks: dict[str, asyncio.Lock] = {}
#: Teto de memória, no mesmo espírito do `_last_by_phone` do `Throttle`: o
#: processo fica no ar por meses e atende milhares de números ao longo do tempo.
_MAX_PHONE_LOCKS = 2_000


def _lock_for(phone: str) -> asyncio.Lock:
    """O cadeado deste telefone, criando se for a primeira vez."""
    lock = _phone_locks.get(phone)
    if lock is not None:
        return lock
    if len(_phone_locks) >= _MAX_PHONE_LOCKS:
        # Só descarta cadeados livres — um em uso não pode desaparecer
        # debaixo de quem já está esperando por ele.
        livres = [p for p, cadeado in _phone_locks.items() if not cadeado.locked()]
        for p in livres[: len(_phone_locks) - _MAX_PHONE_LOCKS + 1]:
            del _phone_locks[p]
    lock = asyncio.Lock()
    _phone_locks[phone] = lock
    return lock


def _merged(buffer: _Buffer) -> InboundMessage:
    """Os balões viram um texto só, guardando o id da ÚLTIMA mensagem.

    O id é o que garante idempotência lá em `handle_inbound`; usar o da última faz a
    reentrega de qualquer balão anterior ainda ser reconhecida como nova, mas
    a reentrega do turno inteiro (o caso comum) ser descartada.
    """
    return buffer.last.model_copy(update={"text": "\n".join(buffer.texts)})


async def submit(message: InboundMessage, handler: Handler) -> None:
    """Enfileira a mensagem; o handler roda quando o cliente parar de digitar."""
    window = get_settings().wa_debounce_seconds
    if window <= 0:  # agrupamento desligado: comportamento antigo, turno a turno
        async with _lock_for(message.phone):
            await handler(message)
        return

    buffer = _buffers.get(message.phone)
    if (
        buffer is not None
        and message.provider_message_id
        and message.provider_message_id in buffer.seen_ids
    ):
        # Reentrega do gateway (retry de webhook) de um balão que já está
        # NESTA janela de agrupamento: sem isto o texto entrava de novo no
        # buffer antes do turno rodar, e o LLM lia a mesma frase repetida
        # como se o cliente tivesse dito duas vezes. A reentrega de um balão
        # de um turno ANTERIOR já processado é outro caso — esse é pego pela
        # dedupe de `already_seen` lá no `handle_inbound`.
        return

    if buffer is None:
        buffer = _Buffer(last=message)
        _buffers[message.phone] = buffer
        task = asyncio.create_task(_process_when_idle(message.phone, handler))
        _tasks.add(task)
        task.add_done_callback(_tasks.discard)
    else:
        buffer.last = message

    if message.provider_message_id:
        buffer.seen_ids.add(message.provider_message_id)
    buffer.texts.append(message.text)
    buffer.deadline = time.monotonic() + window


async def _process_when_idle(phone: str, handler: Handler) -> None:
    """Espera o silêncio do cliente e roda o turno uma única vez."""
    while True:
        buffer = _buffers.get(phone)
        if buffer is None:  # ninguém para processar (só acontece em teardown)
            return
        remaining = buffer.deadline - time.monotonic()
        if remaining <= 0:
            break
        await asyncio.sleep(remaining)

    buffer = _buffers.pop(phone, None)
    if buffer is None:
        return

    async with _lock_for(phone):
        try:
            await handler(_merged(buffer))
        except Exception:
            # Um turno com problema não pode derrubar a task nem calar o próximo.
            logger.exception("falha ao processar turno de %s", phone)


async def drain() -> None:
    """Espera tudo que está em voo — usado nos testes e no shutdown."""
    while _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)
