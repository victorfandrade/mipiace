"""Estados da conversa e as transições permitidas entre eles.

`advance` é a única porta de mudança de estado.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.dominio import ConversationState as S

if TYPE_CHECKING:
    from app.agente.sessao import ConversationSession

# ---------------------------------------------------------------------------
# Estados da conversa e transições permitidas
# ---------------------------------------------------------------------------

TRANSITIONS: dict[S, set[S]] = {
    S.CONVERSANDO: {
        S.CONVERSANDO,          # o diálogo inteiro acontece aqui
        S.CONFIRMANDO_PEDIDO,
        S.ATENDIMENTO_HUMANO,
        S.CANCELADO,
    },
    S.CONFIRMANDO_PEDIDO: {
        S.AGUARDANDO_PAGAMENTO,  # Pix: único caminho para ESPERAR a cobrança
        S.CONCLUIDO,             # cartão/dinheiro na entrega: não há Pix pra esperar
        S.CONVERSANDO,           # cliente quis mudar algo
        S.CONFIRMANDO_PEDIDO,
        S.ATENDIMENTO_HUMANO,
        S.CANCELADO,
    },
    S.AGUARDANDO_PAGAMENTO: {
        S.CONCLUIDO,             # webhook de pagamento aprovado
        S.AGUARDANDO_PAGAMENTO,  # cliente perguntou algo enquanto paga
        S.CONVERSANDO,           # desistiu do Pix e voltou a montar o pedido
        S.ATENDIMENTO_HUMANO,
        S.CANCELADO,             # Pix expirou ou cliente desistiu
    },
    S.CONCLUIDO: {
        S.CONVERSANDO,           # cliente volta para um novo pedido
        S.ATENDIMENTO_HUMANO,
    },
    S.ATENDIMENTO_HUMANO: {
        S.CONVERSANDO,           # lojista devolve, ou ninguém respondeu a tempo
        S.CANCELADO,
        S.CONFIRMANDO_PEDIDO,    # retomou do handoff com o resumo ainda na tela
        S.AGUARDANDO_PAGAMENTO,  # retomou do handoff com o Pix já emitido e pendente
    },
    S.CANCELADO: {
        S.CONVERSANDO,           # novo pedido depois de cancelar
    },
}

#: Estados a partir dos quais um "quero cancelar" do cliente é aceito.
CANCELLABLE_STATES: frozenset[S] = frozenset(
    {S.CONVERSANDO, S.CONFIRMANDO_PEDIDO, S.AGUARDANDO_PAGAMENTO}
)


class InvalidTransition(RuntimeError):
    """Tentativa de pular uma etapa do fluxo."""

    def __init__(self, origin: S, destination: S) -> None:
        super().__init__(f"Transição inválida: {origin} -> {destination}")
        self.origin = origin
        self.destination = destination


def can_transition(origin: S, destination: S) -> bool:
    return destination in TRANSITIONS.get(origin, set())


def assert_transition(origin: S, destination: S) -> None:
    if not can_transition(origin, destination):
        raise InvalidTransition(origin, destination)


#: Estados que aceitam "entrar de novo" no mesmo estado — repetir a pergunta é
#: parte do fluxo neles. Nos demais, mandar para o estado atual é ruído.
_REENTERABLE: frozenset[S] = frozenset(
    {S.CONVERSANDO, S.CONFIRMANDO_PEDIDO, S.AGUARDANDO_PAGAMENTO}
)


def advance(session: ConversationSession, destination: S) -> None:
    """Única porta de mudança de estado — valida contra a tabela de transições."""
    if session.state == destination and destination not in _REENTERABLE:
        return
    assert_transition(session.state, destination)
    session.state = destination


#: Apelido curto de `advance`, usado pela máquina e pelas operações.
_go = advance
