"""Quem mexe na conversa fora de um turno respeita o cadeado do telefone.

O aviso de Pix pago e o lembrete de Pix pendente leem e gravam a conversa
inteira. Sem o cadeado, um turno do cliente em andamento — que leu o estado
antes — salvava por cima e desfazia o que eles gravaram.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from app.agente import orquestracao as agente
from app.agente.agrupador import _lock_for
from app.agente.sessao import ConversationSession
from app.dominio import ConversationState as S


def _conversa(phone: str) -> ConversationSession:
    return ConversationSession(
        id=uuid4(), phone=phone, channel="whatsapp", state=S.AGUARDANDO_PAGAMENTO
    )


@pytest.mark.asyncio
async def test_aviso_de_pagamento_espera_o_turno_em_andamento(monkeypatch) -> None:
    phone = "5511900000001"
    order_id = uuid4()
    leituras: list[str] = []
    avisos: list[str] = []

    async def _find(db, oid):
        leituras.append("leu")
        return _conversa(phone)

    async def _notify_locked(db, conversation, oid):
        avisos.append("avisou")

    monkeypatch.setattr(agente, "find_by_active_order", _find)
    monkeypatch.setattr(agente, "_notify_payment_locked", _notify_locked)

    async with _lock_for(phone):
        tarefa = asyncio.create_task(agente.notify_payment_approved(None, order_id))
        await asyncio.sleep(0.05)
        assert avisos == [], "não pode gravar enquanto o turno do cliente roda"

    await tarefa
    assert avisos == ["avisou"]
    assert len(leituras) == 2, "relê a conversa depois de pegar o cadeado"


class _Resultado:
    def __init__(self, rows) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Db:
    def __init__(self, phone: str) -> None:
        self.phone = phone
        self.commits = 0
        self.rollbacks = 0

    async def execute(self, statement, params=None):
        return _Resultado([(self.phone, "whatsapp")])

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1


@pytest.mark.asyncio
async def test_erro_num_lembrete_nao_derruba_os_outros(monkeypatch) -> None:
    """Cada conversa tem a sua transação: uma falha faz rollback só dela."""
    db = _Db("5511900000002")
    chamadas: list[str] = []

    monkeypatch.setattr(agente, "_row_to_session", lambda row: _conversa(row[0]))

    async def _remind(db_, conversation):
        chamadas.append(conversation.phone)
        raise RuntimeError("banco caiu no meio")

    monkeypatch.setattr(agente, "_maybe_remind_pending_pix", _remind)

    await agente.send_pending_pix_reminders(db)

    assert chamadas == ["5511900000002"]
    assert db.rollbacks == 1
