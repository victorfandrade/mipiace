"""O agente de WhatsApp inteiro: da mensagem do cliente à resposta.

O desenho, que vale para qualquer mudança aqui: **a LLM traduz, a máquina de
estados garante, o backend calcula**. A LLM tem liberdade total para
interpretar o que o cliente quis dizer e devolver isso como operações
estruturadas; ela nunca inventa produto, preço, taxa ou disponibilidade, e
nunca executa uma cobrança. Quem valida é a máquina; quem faz conta é o
backend.

    mensagem -> LLM (interpreta) -> operações -> máquina (valida)
             -> serviços (calculam) -> resposta

Os módulos, na ordem das dependências (cada um só importa dos que vêm antes):

    plano         o que a LLM pode devolver (Action, Operation, AgentPlan)
    estados       estados da conversa e transições permitidas
    resolvedor    casar a fala do cliente com o cardápio
    faq           perguntas que o cardápio não responde sozinho
    ritmo         "digitando..." e o teto de envio
    prompt        instruções e o contrato da ferramenta
    llm           o cliente da OpenAI e o falso
    canais        telefone, Evolution API e console
    audio         transcrição de nota de voz
    agrupador     junta balões seguidos; cadeado por telefone
    sessao        a conversa no banco e o log de mensagens
    fechamento    dependências, endereço, pedido e cobrança
    itens         o turno, o alvo das operações, sabores e âncoras
    humano        atendimento humano e cancelamento
    operacoes     o que cada intenção faz com o pedido
    maquina       um turno do começo ao fim
    orquestracao  o que o mundo externo chama

Quem está FORA do pacote (rotas, `main.py`) importa daqui, e só os nomes
abaixo. Quem está dentro, e os testes, importam do módulo onde o nome mora —
é o que mantém `monkeypatch` apontando para o lugar em que a função é usada.

O que o cliente lê não está aqui — está em `textos.py`.
"""

from app.agente.agrupador import drain, submit
from app.agente.canais import EvolutionAdapter, InboundMessage, phone_allowed
from app.agente.orquestracao import (
    handle_inbound,
    handle_outbound_echo,
    notify_payment_approved,
    send_pending_pix_reminders,
    settings_snapshot,
)
from app.agente.sessao import load_or_create, reset_session

__all__ = [
    "EvolutionAdapter",
    "InboundMessage",
    "drain",
    "handle_inbound",
    "handle_outbound_echo",
    "load_or_create",
    "notify_payment_approved",
    "phone_allowed",
    "reset_session",
    "send_pending_pix_reminders",
    "settings_snapshot",
    "submit",
]
