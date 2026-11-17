"""A máquina: um turno de conversa do começo ao fim.

`run` aplica o plano da IA e decide o que o bot fala agora; é aqui que
ficam as travas de confirmação e a escada de "não entendi".
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from app import textos as r
from app.agente.estados import _go
from app.agente.fechamento import (
    _abandon_pending_order,
    address_of,
    final_summary,
    fulfillment_of,
    missing_address_fields,
    place_order,
)
from app.agente.humano import _pix_ainda_pendente, cancel, human_on_the_line, resume_from_human
from app.agente.itens import (
    AWAITING_CONFIRM,
    CLOSING,
    LAST_OFFER,
    Turno,
    _cancelamento_claro,
    _sabores_sem_dono,
    adopt_legacy_draft,
    open_group,
    pending_index,
    product_of,
    revalidar_carrinho,
)
from app.agente.operacoes import apply, menu, pending_order_status
from app.agente.plano import Action, Address, Operation
from app.agente.resolvedor import _tem
from app.dominio import CartItem, FulfillmentType, normalize
from app.dominio import ConversationState as S

if TYPE_CHECKING:
    from app.agente.fechamento import AgentDeps
    from app.agente.plano import AgentPlan
    from app.agente.sessao import ConversationSession

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# A máquina: um turno de conversa do começo ao fim
# ---------------------------------------------------------------------------


#: O que o cliente diz quando quer o bot de volta. É uma lista curta e ela não
#: obriga ninguém a falar assim: qualquer operação de pedido também traz a
#: conversa de volta. Ela existe para "deixa pra lá, continua você" — que não
#: é operação nenhuma e, sem isto, virava outra mensagem de espera.
_VOLTAR_PRO_BOT = (
    "deixa pra la",
    "deixa quieto",
    "continua voce",
    "continua vc",
    "pode continuar",
    "segue voce",
    "segue vc",
    "nao precisa",
    "esquece",
    "pode ser com voce",
    "pode ser com vc",
    "com voce mesmo",
    "com vc mesmo",
    "voce mesmo",
    "vc mesmo",
)


def _quer_o_bot_de_volta(text: str) -> bool:
    limpo = normalize(text)
    return any(termo in limpo for termo in _VOLTAR_PRO_BOT)


async def _handoff_turn(
    deps: AgentDeps, session: ConversationSession, plan: AgentPlan, text: str
) -> list[str] | None:
    """Em atendimento humano o bot não conduz o pedido — mas não emudece.

    Devolve `None` quando o cliente mostrou que quer seguir com o bot: aí a
    conversa volta e o turno é processado normalmente, sem obrigar o cliente a
    repetir o que acabou de pedir.

    Ficar mudo era o defeito mais caro do agente: quem pedia atendente (ou
    caía lá por engano) não recebia mais nada, nem "estou chamando alguém",
    nem resposta a "cancela". Aqui ele continua ouvindo: avisa que está
    aguardando, aceita cancelamento e volta a atender se o cliente pedir.
    """
    # A fala do cliente vem antes do palpite do modelo. "deixa pra lá, continua
    # vc mesmo" dispensa o ATENDENTE, não o pedido — e o modelo devolvia
    # cancel_order para essa frase. Em conversa real o cliente perdeu o pedido
    # inteiro assim, e ao reclamar ("eu não mandei cancelar nada") ouviu de
    # novo "cancelei o pedido". Quem pede o bot de volta sem dizer "cancela"
    # não está cancelando.
    #
    # Regressão encontrada em simulação de conversa real: a condição aqui
    # chegou a ser `_cancelamento_claro(text) or not _quer_o_bot_de_volta(text)`
    # — ou seja, bastava a fala NÃO bater com a lista curta de "quero o bot de
    # volta" para o cancelamento ser aceito, mesmo sem nenhuma palavra de
    # cancelamento. "deixa, quero falar com o pistache e morango no pote
    # grande mesmo" (claramente um pedido novo, não desistência) não bate com
    # `_VOLTAR_PRO_BOT` ao pé da letra, e o modelo as vezes devolve
    # `cancel_order` sozinho para essa frase — o pedido era cancelado de
    # verdade, sem o cliente ter pedido isso. Confiar só em `_cancelamento_claro`
    # é mais conservador: na pior hipótese (fala ambígua, nem cancela nem bate
    # com a lista de volta) o turno cai no aviso de "ainda aguardando", nunca
    # apaga um pedido que ninguém pediu para apagar.
    cancelou_mesmo = plan.has(Action.CANCEL_ORDER) and _cancelamento_claro(text)
    if cancelou_mesmo:
        return await cancel(deps, session)

    # Qualquer operação que MEXE no pedido significa "quero seguir por aqui
    # mesmo". show_cart/show_total/show_menu ficaram de fora de propósito:
    # perguntar "o que eu pedi mesmo?" enquanto espera um atendente é só
    # curiosidade, não um pedido para dispensar a pessoa que foi chamada — um
    # cliente simulado perguntou isso e o bot tirou ele do atendimento humano
    # sozinho, sem o cliente ter pedido.
    quer_o_bot = any(
        action
        in {
            Action.ADD_ITEM,
            Action.UPDATE_ITEM,
            Action.REPLACE_ITEM,
            Action.REMOVE_ITEM,
            Action.UPDATE_QUANTITY,
            Action.DUPLICATE_ITEM,
            Action.SET_FULFILLMENT,
            Action.UPDATE_ADDRESS,
            Action.CLOSE_ORDER,
            Action.CONFIRM_ORDER,
        }
        for action in plan.actions
    )
    quer_voltar_pela_fala = _quer_o_bot_de_volta(text)
    if quer_o_bot or quer_voltar_pela_fala:
        resume_from_human(session)
        if quer_voltar_pela_fala:
            # "pode continuar comigo mesmo, sem esperar atendente" é um sinal
            # determinístico (a fala, não o modelo) de que o cliente quer
            # DISPENSAR o humano. O modelo às vezes devolve request_human na
            # MESMA mensagem (confunde "atender" com "atendente") — sem isto,
            # o turno seguia normalmente e esse request_human jogava a
            # conversa de volta para o atendimento humano no mesmo turno em
            # que o cliente pediu para sair dele.
            # `cancel_order` sai pelo mesmo motivo do `request_human`: a frase
            # que dispensa o atendente ("deixa pra lá") faz o modelo achar que
            # o cliente desistiu do pedido.
            descartar = {Action.REQUEST_HUMAN}
            if not _cancelamento_claro(text):
                descartar.add(Action.CANCEL_ORDER)
            plan.operations = [
                op for op in plan.operations if op.action not in descartar
            ]
        return None  # o turno segue normalmente; quem chama põe o aviso

    # Avisa que está esperando — mas uma vez a cada tanto, não a cada mensagem.
    #
    # O "a cada tanto" era só promessa: o slot `handoff_avisado` era gravado uma
    # vez e nunca mais limpo, então a partir da TERCEIRA mensagem o turno
    # devolvia lista vazia para sempre. Três clientes simulados bateram nisso —
    # "alooo? tem alguém aí?" ficou sem resposta nenhuma. Era exatamente o que
    # esta função existe para impedir.
    #
    # Agora o silêncio é limitado no tempo: o aviso longo sai de novo depois de
    # `_MINUTOS_ENTRE_AVISOS`, e no intervalo sai um reconhecimento curto. O
    # cliente nunca fala com o vazio.
    ultimo = session.slots.get("handoff_avisado_em")
    agora = datetime.now(timezone.utc)
    if isinstance(ultimo, str):
        try:
            desde = (agora - datetime.fromisoformat(ultimo)).total_seconds() / 60
        except ValueError:
            desde = float("inf")
    else:
        desde = float("inf")

    if desde >= _MINUTOS_ENTRE_AVISOS:
        session.slots["handoff_avisado_em"] = agora.isoformat()
        return [r.ainda_esperando_atendente()]
    return [r.ainda_esperando_atendente_curto()]


#: Operações que mexem no pedido. Enquanto houver Pix pendente elas ficam
#: bloqueadas — cancelar, perguntar e pedir gente seguem valendo.
#: Operações que ALTERAM os itens do pedido. Fechar e confirmar ficam de fora:
#: elas encerram o pedido, não o modificam — e a diferença importa na trava da
#: confirmação, que precisa saber se o cliente ainda estava mexendo em algo.
_EDITAM_OS_ITENS = frozenset(
    {
        Action.ADD_ITEM,
        Action.UPDATE_ITEM,
        Action.REPLACE_ITEM,
        Action.REMOVE_ITEM,
        Action.UPDATE_QUANTITY,
        Action.DUPLICATE_ITEM,
    }
)

#: Ações que podem receber sabor vindo da varredura do texto cru em
#: `_flavors_into`. Ver `Turno.varios_itens_no_plano`: mais de uma destas na
#: mesma mensagem é o sinal de que há mais de um item na frase.
_RECEBEM_SABORES_DO_TEXTO = frozenset(
    {
        Action.ADD_ITEM,
        Action.UPDATE_ITEM,
        Action.REPLACE_ITEM,
        Action.DUPLICATE_ITEM,
    }
)

_MEXEM_NO_PEDIDO = _EDITAM_OS_ITENS | frozenset(
    {Action.CLOSE_ORDER, Action.CONFIRM_ORDER}
)

#: As mesmas ações de `_EDITAM_OS_ITENS`, mais trocar entrega/retirada e forma
#: de pagamento: junto com os itens, elas pesam no total (a taxa de R$5) ou em
#: COMO ele é cobrado (Pix vs. cartão/dinheiro na entrega), e por isso também
#: não podem ficar pendentes quando o cliente confirma NA MESMA mensagem. Sem
#: isto, "muda pra entrega e fecha o pedido" cobrava com a forma de
#: recebimento ANTIGA — `place_order` rodava antes de `set_fulfillment`/
#: `set_payment_method` serem aplicados, porque o gate de confirmação só
#: olhava para operações de item.
_ADIAM_A_COBRANCA = _EDITAM_OS_ITENS | frozenset(
    {Action.SET_FULFILLMENT, Action.SET_PAYMENT_METHOD}
)


#: De quanto em quanto tempo o aviso longo de "estou aguardando alguém" se
#: repete. No intervalo o bot responde curto — mas responde.
_MINUTOS_ENTRE_AVISOS = 3.0


#: Respostas mornas. A lista é curta e existe por um motivo só: impedir que
#: uma quase-confirmação vire cobrança. Não é o cliente que precisa falar
#: assim — é o sistema que se recusa a cobrar sem um sim claro.
_MORNAS = (
    "pode ser",
    "acho que sim",
    "acho que e isso",
    "talvez",
    "tanto faz",
    "sei la",
    "vamo ver",
    "deve ser",
)


def _hedged(text: str) -> bool:
    """A resposta é morna o bastante para NÃO virar cobrança?

    Olha cada pedaço da frase, e não só o começo. Antes a checagem era
    `limpo == m or limpo.startswith(m + " ")`, e bastava uma vírgula para
    furar: "acho que sim, pode ser" — duas respostas mornas emendadas — passava
    direto e gerava Pix. Foi o que dois testes de conversa encontraram.

    Na dúvida, morna: o custo de errar para este lado é uma pergunta a mais; o
    custo de errar para o outro é cobrar quem não concordou.
    """
    limpo = normalize(text).strip(" .!?")
    pedacos = [p.strip(" .!?") for p in re.split(r"[,;]| e | mas ", limpo)]
    return any(
        pedaco == m or pedaco.startswith(m + " ")
        for pedaco in pedacos
        if pedaco
        for m in _MORNAS
    )


#: O que o cliente diz quando o resumo NÃO está certo, ou quando ele ainda
#: não decidiu. Mesma função de `_MORNAS`: não é para entender a fala, é para
#: o sistema se recusar a cobrar quando ela aponta para o lado contrário.
_NEGAM = (
    "nao", "errado", "errada", "erro", "espera", "espere", "calma", "pera",
    "perai", "mudar", "muda", "trocar", "troca", "tira", "tirar", "falta", "faltou",
)


def _nega_ou_duvida(text: str) -> bool:
    """A resposta ao resumo final é uma negação, uma espera ou uma pergunta?

    `_hedged` barrava só a resposta morna. "não tá certo", "espera" e "aceita
    cartão?" passavam: se o modelo classificasse qualquer uma como confirmação
    — e ele já fez isso com uma reclamação, que virou um Pix de R$ 165 —, a
    cobrança saía.

    Errar para este lado custa uma pergunta a mais ("não precisa mudar nada,
    pode mandar" também cai aqui). Errar para o outro é cobrar quem disse não.
    """
    return _tem(normalize(text), _NEGAM) or _termina_em_pergunta(text)


#: Um "?" seguido só de espaço/emoji até o fim — não de mais texto.
_RE_TERMINA_EM_PERGUNTA = re.compile(r"\?[^\w]*$")


def _termina_em_pergunta(texto: str) -> bool:
    """A fala terminou em pergunta, mesmo com emoji depois do "?".

    `texto.endswith("?")` sozinho nunca batia aqui: quase toda fala do bot
    termina com um emoji depois da pontuação ("...retirada? 🛵🏠"), então a
    checagem simples deixava passar uma segunda pergunta emendada na mesma
    resposta — duas perguntas seguidas, que é exatamente o que esta função
    existe para impedir (ver uso em `_next_step`).
    """
    return bool(_RE_TERMINA_EM_PERGUNTA.search(texto.strip()))


# ---------------------------------------------------------------------------
# Situação (o que a IA recebe junto com a mensagem)
# ---------------------------------------------------------------------------

def describe_situation(deps: AgentDeps, session: ConversationSession) -> str:
    """Retrato do pedido agora, em português, para o modelo.

    A lista é UMA só e numerada como o cliente a vê — item completo e item em
    montagem no mesmo lugar. É isto que deixa "esse mesmo", "o segundo", "tira
    o médio" e "1 e 3" serem resolvidos sem obrigar o cliente a repetir nomes.
    """
    linhas: list[str] = []

    if session.cart.is_empty:
        linhas.append("Pedido vazio — o cliente ainda não escolheu nada.")
    else:
        linhas.append("Itens do pedido (use ESTES números em item_index):")
        faltando: list[str] = []
        for i, item in enumerate(session.cart.items, start=1):
            sabores = (
                f" ({', '.join(c.name for c in item.complements)})"
                if item.complements
                else ""
            )
            group = open_group(deps, item)
            if group is None:
                linhas.append(f"{i}. {item.quantity}x {item.product_name}{sabores} — completo")
                continue
            escolhidos = [c.name for c in item.complements if c.group_id == group.id]
            faltam = max(group.min_choices - len(escolhidos), 0)
            linhas.append(
                f"{i}. {item.quantity}x {item.product_name}{sabores} — EM MONTAGEM, "
                f"falta{'m' if faltam != 1 else ''} {faltam} de {group.min_choices} sabores"
            )
            disponiveis = [
                c.name for c in group.available_complements if c.name not in escolhidos
            ]
            faltando.append(
                f"Sabores que ainda cabem no item {i}: " + ", ".join(disponiveis)
            )
        linhas += faltando

    kind = fulfillment_of(session)
    if kind is not None:
        linhas.append(f"Forma de entrega já definida: {kind.value}.")

    endereco = address_of(session)
    if endereco:
        ausentes = missing_address_fields(endereco)
        linhas.append(
            f"Endereço incompleto, falta: {', '.join(ausentes)}."
            if ausentes
            else "Endereço completo."
        )

    if session.slots.get(AWAITING_CONFIRM):
        linhas.append(
            "ATENÇÃO: acabamos de mostrar o RESUMO FINAL com o total e estamos "
            "esperando o cliente confirmar. Um sim claro aqui é confirm_order."
        )
    elif session.slots.get(CLOSING):
        linhas.append("O cliente já disse que quer fechar o pedido.")

    ultima = session.slots.get(LAST_OFFER)
    if ultima:
        linhas.append(
            "Última lista de opções mostrada a ele: " + ", ".join(ultima)
        )

    return "\n".join(linhas) or "Conversa começando, nada pedido ainda."


# ---------------------------------------------------------------------------
# O turno
# ---------------------------------------------------------------------------

#: "apto 91", "bloco B", "casa 2", "fundos" — o que não é rua nem bairro.
_RE_COMPLEMENTO = re.compile(
    r"\b((?:apto?|apartamento|ap|bloco|bl|casa|cs|fundos|qd|quadra|lote)"
    r"\b[\s.\-º°]*\w*)",
    re.IGNORECASE,
)
_RE_NUMERO = re.compile(r"\b(\d{1,6})\b")

#: Sem uma destas a frase não é endereço. É o que impede "quero 2 potes" de
#: virar rua="quero", numero="2", bairro="potes" quando o bot está esperando
#: o endereço e o modelo devolve um plano vazio.
_RE_LOGRADOURO = re.compile(
    r"\b(rua|r\.|av|av\.|avenida|travessa|tv\.|alameda|al\.|estrada|rodovia|"
    r"rod\.|praca|praça|largo|viela|servidao|servidão|quadra|qd)\b",
    re.IGNORECASE,
)

#: "aqui no", "ali na", "lá no", "aí no" antes do bairro — jeito de falar, não
#: parte do nome ("aqui no Jardim Clodoaldo" tem que virar só "Jardim
#: Clodoaldo"). Sem isto o enfeite falado entrava no bairro salvo.
_RE_ENFEITE_DE_LUGAR = re.compile(
    r"^(?:aqui|ali|l[aá]|a[ií])\s+(?:mesmo\s+)?(?:no|na|em)?\s*",
    re.IGNORECASE,
)


def _endereco_do_texto(mensagem: str) -> Address | None:
    """Lê o endereço direto da frase, quando o modelo não o enxergou.

    Só é chamado quando o bot ACABOU de pedir o endereço e o plano voltou sem
    nenhum — aí a mensagem é, quase por definição, a resposta a essa pergunta.
    Existe porque o modelo só reconhecia o endereço no formato do exemplo que
    o próprio bot mostra ("Rua das Flores, 123, Centro"): em conversa real,
    "rua das laranjeiras 45 bairro santa rita" foi recusado três vezes
    seguidas e o cliente não teve como concluir o pedido.

    Descrever o formato livre no prompt foi tentado e não mudou nada — por
    isso a leitura aqui é determinística. E conservadora: exige um nome de
    logradouro E um número, senão desiste e deixa o fluxo normal perguntar de
    novo. Preencher errado é pior do que perguntar mais uma vez.

    A rua começa exatamente na palavra do logradouro ("rua", "avenida", ...),
    nunca no início da frase. É o que impede um enfeite falado antes dela —
    "cara, é avenida Guaporé, 4202" transcrito com ruído (áudio real: um
    "cara," virou "Carena," na transcrição) — de grudar no nome da rua. Ler
    do início da frase até o número, como este código fazia antes, aceitava
    qualquer coisa dita ali como se fosse endereço.
    """
    texto = mensagem.strip()
    logradouro = _RE_LOGRADOURO.search(texto)
    if not logradouro:
        return None

    numero = _RE_NUMERO.search(texto, logradouro.end())
    if not numero:
        return None

    rua = texto[logradouro.start() : numero.start()].strip(" ,.-")
    resto = texto[numero.end():].strip(" ,.-")
    if not rua:
        return None

    # "apto 91 bloco B" são dois pedaços; tira todos, não só o primeiro.
    pedacos = [m.group(1).strip(" ,.-") for m in _RE_COMPLEMENTO.finditer(resto)]
    complemento = " ".join(pedacos) if pedacos else None
    resto = _RE_COMPLEMENTO.sub(" ", resto).strip(" ,.-")

    # "bairro santa rita" / "b. centro" — a palavra é dica, não exigência.
    # "aqui no santa rita" — o enfeite de lugar sai antes de olhar pra isso.
    resto = _RE_ENFEITE_DE_LUGAR.sub("", resto).strip(" ,.-")
    bairro = re.sub(r"^(?:bairro|b\.)\s*", "", resto, flags=re.IGNORECASE)
    bairro = bairro.strip(" ,.-")
    # Sobrou mais de um pedaço separado por vírgula: o bairro é o último.
    if "," in bairro:
        bairro = bairro.split(",")[-1].strip(" ,.-")

    return Address(
        rua=rua or None,
        numero=numero.group(1),
        bairro=bairro or None,
        complemento=complemento or None,
    )

#: Frases em que o cliente diz QUANTOS de um item já pedido ele quer. São
#: propositalmente estreitas: errar para mais aqui muda o valor cobrado, então
#: só entra o que não tem outra leitura. "quero 2 sabores" não casa com
#: nenhuma delas.
_RE_QUANTIDADE = (
    re.compile(r"\bmuda\w*\s+(?:a\s+)?quantidade.*?\b(?:pra|para)\s+(\d{1,2})\b"),
    re.compile(r"\b(?:sao|são|eh|é|era)\s+(\d{1,2})\s+\w*\s*(?:n[aã]o|e n[aã]o)\b"),
    re.compile(r"\b(?:quero|queria|coloca|poe|põe|bota)\s+(\d{1,2})\s+dess[ae]s?\b"),
    re.compile(r"\bna verdade\s+(?:sao|são|quero|queria)\s+(\d{1,2})\b"),
)


def _quantidade_dita(mensagem: str) -> int | None:
    """Quantos itens o cliente disse que quer, quando o modelo não percebeu.

    O modelo classifica "são 2 potes não 1" como pedido de esclarecimento e
    "muda a quantidade do item 1 pra 2" como pergunta — em conversa real o
    cliente tentou as duas formas e o pedido continuou com 1. Descrever isso
    na lista de ações do prompt foi tentado e não mudou o comportamento.
    """
    limpo = normalize(mensagem)
    for padrao in _RE_QUANTIDADE:
        achado = padrao.search(limpo)
        if achado:
            valor = int(achado.group(1))
            if 1 <= valor <= 20:
                return valor
    return None


#: Sinais claros de frustração com o ATENDIMENTO — não com o produto. "não
#: gostei do sabor" é feedback; "atendimento péssimo" é o cliente perdendo a
#: paciência com o bot. Lista curta e conservadora de propósito: o custo de
#: um falso positivo (oferecer gente sem precisar) é baixo, mas uma lista
#: ampla demais ia oferecer atendente para qualquer reclamação de produto.
_SINAIS_FRUSTRACAO = (
    "atendimento pessimo", "atendimento horrivel", "que absurdo",
    "isso e um absurdo", "quero cancelar tudo", "vou reclamar",
    "va reclamar", "nunca mais compro", "nunca mais peco", "que saco",
    "ridiculo isso", "falar com um humano", "quero falar com gente de verdade",
)


def _frustracao_no_texto(mensagem: str) -> bool:
    """O texto cru decide — mesma lógica de `_assunto`, aplicada à paciência.

    Oferece atendente no mesmo turno em vez de gastar as três rodadas da
    escada de reparo progressivo com um cliente que já está claramente
    impaciente com o bot.
    """
    texto = normalize(mensagem)
    return any(sinal in texto for sinal in _SINAIS_FRUSTRACAO)


def _esperando_endereco(session: ConversationSession) -> bool:
    return (
        fulfillment_of(session) is FulfillmentType.ENTREGA
        and bool(missing_address_fields(address_of(session)))
    )


async def run(
    deps: AgentDeps,
    session: ConversationSession,
    plan: AgentPlan,
    text: str,
) -> list[str]:
    """Aplica o plano da IA e devolve o que o bot vai falar."""
    adopt_legacy_draft(deps, session)

    # O bot pediu o endereço e o modelo não viu endereço nenhum na resposta:
    # lê da frase antes de responder "não entendi" a quem respondeu direito.
    if _esperando_endereco(session) and not plan.has(Action.UPDATE_ADDRESS):
        lido = _endereco_do_texto(text)
        if lido is not None:
            plan.operations.append(
                Operation(action=Action.UPDATE_ADDRESS, address=lido)
            )

    # Mesma ideia para a quantidade: "são 2 potes não 1" com um item no
    # carrinho e um plano que não mexe em nada é o cliente corrigindo quantos
    # ele quer, e o bot respondia "qual tamanho você quer?".
    if not session.cart.is_empty and not plan.has_any(_EDITAM_OS_ITENS):
        quantos = _quantidade_dita(text)
        if quantos is not None:
            plan.operations.append(
                Operation(action=Action.UPDATE_QUANTITY, quantity=quantos)
            )

    # Frustração clara com o atendimento: oferece gente já neste turno, sem
    # esperar as três rodadas da escada. Já em handoff isso seria redundante
    # (o cliente já está esperando alguém).
    if (
        not session.handoff
        and session.state is not S.ATENDIMENTO_HUMANO
        and not plan.has(Action.REQUEST_HUMAN)
        and _frustracao_no_texto(text)
    ):
        plan.operations.append(Operation(action=Action.REQUEST_HUMAN))

    voltou_do_humano = False
    if session.handoff or session.state is S.ATENDIMENTO_HUMANO:
        if human_on_the_line(session):
            resposta = await _handoff_turn(deps, session, plan, text)
            if resposta is not None:
                return resposta
            voltou_do_humano = True
        else:
            logger.info("handoff sem resposta humana; o bot reassume a conversa")
            resume_from_human(session)

    if session.state in {S.CONCLUIDO, S.CANCELADO}:
        # Mensagem nova depois de um pedido fechado abre um ciclo limpo.
        _go(session, S.CONVERSANDO)
        session.slots = {k: v for k, v in session.slots.items() if k == "customer_name"}
        session.cart.items.clear()
        session.active_order_id = None

    if session.state is S.AGUARDANDO_PAGAMENTO and plan.has_any(_MEXEM_NO_PEDIDO):
        # Com Pix emitido, o carrinho está vazio (`place_order` o esvaziou) e
        # mexer nele montaria um SEGUNDO pedido por baixo do primeiro: o bot
        # dizia "Seu pedido: R$ 9,00" para quem tinha um Pix de R$ 73,00
        # aberto. Um cliente simulado caiu exatamente nisso.
        #
        # A garantia é da máquina de estados: pagamento pendente congela o
        # pedido. Perguntar, cancelar e chamar gente continuam funcionando.
        if await _pix_ainda_pendente(deps, session):
            return [r.pedido_aguardando_pagamento()]
        # Mas se o Pix daquele pedido já morreu (expirou sozinho, ou foi
        # cancelado no provedor) não há mais nada para congelar: travar um
        # pedido novo atrás de uma cobrança que não existe mais só confundia o
        # cliente sem necessidade. Cancela o pedido de verdade (para não ficar
        # "novo" parado no Kanban para sempre) e libera a conversa do zero,
        # deixando o resto do turno tratar o que o cliente pediu.
        await cancel(deps, session)
        _go(session, S.CONVERSANDO)

    if plan.customer_name and "customer_name" not in session.slots:
        session.slots["customer_name"] = plan.customer_name

    primeira_vez = not session.slots.get("ja_falamos")
    session.slots["ja_falamos"] = True

    # O cardápio pode ter mudado desde que os itens entraram (sabor esgotado,
    # preço novo, produto apagado). Se mudou, o resumo que está na tela já não
    # é o que seria cobrado: ele sai, e o "sim" desta mensagem não cobra.
    avisos_do_cardapio = revalidar_carrinho(deps, session)
    if avisos_do_cardapio:
        session.slots.pop(AWAITING_CONFIRM, None)
        if session.state is S.CONFIRMANDO_PEDIDO:
            _go(session, S.CONVERSANDO)

    turn = Turno()
    if avisos_do_cardapio:
        turn.say(*avisos_do_cardapio)
        turn.changed = True
    turn.cart_no_inicio_do_turno = list(session.cart.items)
    # "um M de frutas vermelhas, um G de chocolate e um GG de morango" tem TRÊS
    # itens na mesma frase. `_flavors_into` varrendo o texto inteiro atrás de
    # sabores do grupo juntava os três sabores em cada um dos três potes —
    # achado em conversa real, o cliente viu os três potes saírem com a mesma
    # mistura de sabores que não pediu. Com mais de um item em jogo, a
    # varredura de texto cru fica desligada; só com um item ela continua
    # recuperando o que o modelo às vezes derruba de uma lista sem vírgula.
    turn.varios_itens_no_plano = (
        sum(1 for op in plan.operations if op.action in _RECEBEM_SABORES_DO_TEXTO) > 1
    )

    # A confirmação é a única operação que mexe em dinheiro: ela sai da fila e
    # só vale se houver um resumo na tela esperando resposta.
    #
    # close_order conta como confirmação NESTE ponto específico: com o resumo
    # já na tela, "fechou mano, pode mandar" e "tá certo isso, manda" saem do
    # modelo como close_order, não confirm_order — e sem isto o bot só
    # reexibia o mesmo resumo, obrigando o cliente a repetir a confirmação de
    # um jeito mais formal. A trava da resposta morna (`_hedged`) continua
    # valendo do mesmo jeito para os dois casos.
    # ...mas quem ainda está corrigindo o pedido NÃO está confirmando. Se o
    # mesmo plano traz uma alteração junto do fechamento, o cliente estava
    # mexendo em algo — e alterar e confirmar na mesma frase é contradição.
    # Achado em conversa real, no pior jeito possível: "nao ta certo nao, voce
    # nao mudou nada. no item 2 troca brownie por coco" saiu do modelo como
    # update_item + close_order, e o bot respondeu emitindo um Pix de R$ 165.
    # Uma reclamação virou cobrança. Aqui a alteração é aplicada e o resumo
    # volta para a tela; cobrar espera o próximo turno.
    quer_confirmar = (
        session.slots.get(AWAITING_CONFIRM)
        and (plan.has(Action.CONFIRM_ORDER) or plan.has(Action.CLOSE_ORDER))
        and not any(action in _ADIAM_A_COBRANCA for action in plan.actions)
    )
    if quer_confirmar and _nega_ou_duvida(text):
        # Não é um sim. A confirmação sai do plano; o que mais houver nele
        # (uma pergunta, por exemplo) segue e é respondido normalmente.
        logger.info("confirmação descartada: %r nega, espera ou pergunta", text)
        plan.operations = [
            op for op in plan.operations
            if op.action not in (Action.CONFIRM_ORDER, Action.CLOSE_ORDER)
        ]
        quer_confirmar = False
        if not plan.operations:
            return [r.nao_fechei_ainda()]
    if quer_confirmar:
        if _hedged(text):
            # "pode ser", "acho que sim": o modelo classifica isso como
            # confirmação, mas não é um sim. Cobrança não se faz com
            # quase-certeza — o cliente responde uma vez mais, e aí sim.
            return [r.confirmar_de_novo()]
        if pending_index(deps, session) is None:
            session.slots.pop(AWAITING_CONFIRM, None)
            return await place_order(deps, session)

    for index, op in enumerate(plan.operations):
        if op.action in (Action.CLOSE_ORDER, Action.CONFIRM_ORDER) and _hedged(text):
            # Mesma trava da confirmação final, só que mais cedo: "sei lá,
            # pode ser" respondendo "quer mais alguma coisa ou já posso
            # fechar?" não pode empurrar o pedido para a etapa de fechar
            # (pedir endereço, forma de entrega) sem um "sim" de verdade.
            continue

        await apply(deps, session, op, turn, text)
        if turn.finished is not None:
            havia_mais_operacoes = index + 1 < len(plan.operations)
            if op.action is Action.CANCEL_ORDER and havia_mais_operacoes:
                # "cancela isso... ah deixa, na verdade quero sim, bota um
                # pote de X" — cancelar é de verdade, mas não pode engolir
                # em silêncio o pedido novo que o cliente emendou na MESMA
                # mensagem. O cancelamento em si já respondeu (turn.finished
                # some do carrinho); o resto do plano continua sobre uma
                # conversa livre para recomeçar.
                turn.say(*turn.finished)
                turn.finished = None
                _go(session, S.CONVERSANDO)
                continue
            # Prepend turn.notes: uma operação ANTERIOR no mesmo plano pode
            # já ter confirmado algo (removeu item, respondeu pergunta) antes
            # de uma operação seguinte terminar o turno (chamar atendente,
            # cancelar) — sem isto essa confirmação sumia da resposta, e o
            # cliente não sabia se a primeira parte do pedido realmente
            # aconteceu.
            return turn.notes + turn.finished

    if turn.changed and session.slots.get("pending_order_id"):
        # O pedido que ficou esperando o Pix (falhou ao gerar, cliente ainda
        # não tinha tentado de novo) não corresponde mais ao carrinho depois
        # desta edição — reaproveitá-lo na próxima confirmação cobraria os
        # itens ANTIGOS, descartando a edição em silêncio.
        await _abandon_pending_order(deps, session)

    if turn.varios_itens_no_plano:
        perdidos = _sabores_sem_dono(turn, text)
        if perdidos:
            afetados: list[CartItem] = []
            vistos = set()
            for _group, item, _aplicados in turn.sabores_atribuidos_no_turno:
                if id(item) not in vistos:
                    vistos.add(id(item))
                    afetados.append(item)
            turn.say(r.sabores_a_confirmar(afetados, perdidos))
            turn.sabor_a_esclarecer = True

    replies = await _next_step(deps, session, plan, turn, primeira_vez=primeira_vez)
    if voltou_do_humano and replies:
        replies = [r.voltou_do_atendente()] + replies
    if primeira_vez and replies:
        # Bom dia uma vez só, no começo da conversa — como gente faz. Quem já
        # pagou um pedido antes ouve uma saudação mais calorosa, sem citar o
        # pedido anterior (não há como saber se é o que ele quer de novo).
        nome = session.slots.get("customer_name")
        ja_e_cliente = bool(nome) and deps.returning_customer is not None and await deps.returning_customer()
        abertura = r.saudacao_retorno(nome) if ja_e_cliente else r.saudacao()
        replies = [abertura] + replies
    return [reply for reply in replies if reply]


async def _next_step(
    deps: AgentDeps,
    session: ConversationSession,
    plan: AgentPlan,
    turn: Turno,
    *,
    primeira_vez: bool = False,
) -> list[str]:
    """Depois de aplicar tudo: o que o bot fala agora.

    Uma pergunta por turno, sempre a do ponto em que o pedido está. É aqui que
    "pergunta não derruba o fluxo" acontece: se o turno só respondeu algo, o
    bot devolve o cliente exatamente para onde ele estava.
    """
    # 1. O turno só respondeu algo (pergunta, cardápio, carrinho): devolve o
    #    cliente para onde ele estava, com a retomada CURTA — repetir a lista
    #    inteira de sabores a cada dúvida é o que cansava o WhatsApp.
    if turn.answered and not turn.changed:
        session.fail_count = 0
        # Se a própria resposta já terminou em pergunta, não emendar outra:
        # duas perguntas seguidas soam como formulário.
        if turn.notes and _termina_em_pergunta(turn.notes[-1]):
            return turn.notes
        ja_mostrou = any("*Seu pedido*" in nota for nota in turn.notes)
        retomada = _resume_prompt(deps, session, carrinho_na_tela=ja_mostrou)
        return turn.notes + ([retomada] if retomada else [])

    # 1b. Mais de um item veio na mesma mensagem e sobrou sabor dito pelo
    #     cliente sem item certo — ver `_sabores_sem_dono`. Pergunta de qual
    #     item é, em vez de adivinhar (ou pior, repetir em todo mundo).
    if turn.sabor_a_esclarecer:
        session.fail_count = 0
        return turn.notes

    # 2. Tem item em montagem: falta escolher sabor. Vale mesmo que ele tenha
    #    pedido para fechar — não se fecha pedido pela metade.
    index = pending_index(deps, session)
    if index is not None:
        item = session.cart.items[index]
        group = open_group(deps, item)
        product = product_of(deps, item)
        if product is not None and group is not None:
            session.fail_count = 0
            session.slots[LAST_OFFER] = [c.name for c in group.available_complements]
            escolhidos = [c.name for c in item.complements if c.group_id == group.id]
            pergunta = r.perguntar_sabores(
                product,
                group,
                escolhidos,
                posicao=index + 1 if len(session.cart.items) > 1 else None,
            )
            # Ele já pediu para fechar: explica o que está segurando, senão a
            # mesma pergunta repetida parece o bot ignorando o "pode fechar".
            if session.slots.get(CLOSING):
                return turn.notes + [r.falta_para_fechar(product), pergunta]
            return turn.notes + [pergunta]

    # 3. Fechando o pedido.
    if session.slots.get(CLOSING) and not session.cart.is_empty:
        session.fail_count = 0
        return turn.notes + await _checkout_step(deps, session)

    # 4. Mexeu no pedido: confirma e pergunta se quer mais. Carrinho ficou
    #    vazio (tirou tudo) não repete o cardápio inteiro — a lista completa
    #    é só para quem PEDE pra ver (show_menu) ou pra quem chega sem saber
    #    o que tem (passo 5, na primeira mensagem); aqui um convite curto
    #    já basta.
    if turn.changed:
        session.fail_count = 0
        session.slots.pop(AWAITING_CONFIRM, None)
        if session.cart.is_empty:
            return turn.notes + [r.perguntar_o_que_quer()]
        # Escolheu entrega mas ainda não disse o endereço: pergunta agora,
        # não só lá na frente ao fechar. É o mesmo ponto cego do sabor
        # pendente (passo 2) — falta um dado, então é dele que se fala.
        if fulfillment_of(session) is FulfillmentType.ENTREGA:
            faltando = missing_address_fields(address_of(session))
            if faltando:
                return turn.notes + [r.perguntar_endereco(faltando)]
        return turn.notes + [r.perguntar_se_quer_mais(session.cart)]

    # 5. Cumprimento, agradecimento, conversa fiada: abre o atendimento em vez
    #    de dizer "não entendi" a quem só disse oi. O cardápio inteiro só sai
    #    na PRIMEIRA mensagem da conversa — ajuda quem chega sem saber o que
    #    tem — ou quando o cliente pede de propósito (show_menu); mandar a
    #    lista toda de novo a cada "oi" mais tarde é spam. Com um Pix já
    #    emitido e ainda pendente, fala do pedido em aberto em vez de
    #    qualquer uma das duas coisas.
    if (plan.has(Action.NO_ACTION) or turn.ruido) and session.cart.is_empty:
        session.fail_count = 0
        if session.active_order_id is not None:
            return turn.notes + [await pending_order_status(deps, session)]
        if primeira_vez:
            return turn.notes + [menu(deps, session)]
        return turn.notes + [r.perguntar_o_que_quer()]

    # 5b. Mesma conversa fiada, mas com item no carrinho ("você ainda está
    # aí?", "kkkk", um elogio qualquer): o modelo acerta NO_ACTION — não é
    # "não entendi" nenhum, é o cliente só conversando. Sem este passo isso
    # caía no fallback de reparo progressivo (gastando uma tentativa da
    # escada) por uma mensagem que o sistema já entendeu perfeitamente.
    if (plan.has(Action.NO_ACTION) or turn.ruido) and not session.cart.is_empty:
        session.fail_count = 0
        retomada = _resume_prompt(deps, session)
        return turn.notes + [r.ainda_por_aqui()] + ([retomada] if retomada else [])

    # 6. Nada aconteceu mesmo: reparo progressivo, sem cardápio na cara dele.
    return _fallback(deps, session, plan)


async def _checkout_step(deps: AgentDeps, session: ConversationSession) -> list[str]:
    """Entrega ou retirada → endereço → resumo. Nada disso cobra nada."""
    kind = fulfillment_of(session)
    if kind is None:
        return [r.perguntar_entrega_ou_retirada()]

    if kind is FulfillmentType.ENTREGA:
        endereco = address_of(session)
        if not endereco and deps.saved_address is not None:
            salvo = await deps.saved_address()
            if salvo and not missing_address_fields(salvo):
                session.slots["address"] = salvo
        faltando = missing_address_fields(address_of(session))
        if faltando:
            return [r.perguntar_endereco(faltando)]

    _go(session, S.CONFIRMANDO_PEDIDO)
    session.slots[AWAITING_CONFIRM] = True
    return [final_summary(deps, session)]


def _resume_prompt(
    deps: AgentDeps,
    session: ConversationSession,
    *,
    carrinho_na_tela: bool = False,
) -> str | None:
    """A pergunta do ponto em que o pedido está, para retomar depois de uma dúvida.

    `carrinho_na_tela` evita o resumo em duplicata: quem pediu "me mostra o
    carrinho" acabou de recebê-lo, e repetir a lista inteira logo abaixo para
    emendar a pergunta é exatamente o tipo de resposta que parece robô.
    """
    if session.cart.is_empty and session.active_order_id is not None:
        # Carrinho vazio aqui não é "nada pedido ainda" — é o Pix já emitido.
        # `pending_order_status` (chamado por quem pergunta sobre o pedido
        # pago) já disse tudo que importa; emendar "o que você vai querer
        # hoje?" depois soa como se o pedido pago tivesse sido esquecido.
        return None
    index = pending_index(deps, session)
    if index is not None:
        item = session.cart.items[index]
        group = open_group(deps, item)
        product = product_of(deps, item)
        if product is not None and group is not None:
            escolhidos = [c.name for c in item.complements if c.group_id == group.id]
            return r.retomar_sabores(product, group, escolhidos)
    if session.slots.get(AWAITING_CONFIRM):
        return r.perguntar_confirmacao_curta()
    if session.slots.get(CLOSING) and fulfillment_of(session) is None:
        return r.perguntar_entrega_ou_retirada()
    if not session.cart.is_empty:
        return (
            r.perguntar_se_quer_mais_curto(session.id)
            if carrinho_na_tela
            else r.perguntar_se_quer_mais(session.cart)
        )
    return r.perguntar_o_que_quer()


def _fallback(
    deps: AgentDeps, session: ConversationSession, plan: AgentPlan
) -> list[str]:
    """Reparo progressivo: reformula, depois oferece gente — nunca cala.

    Antes, a terceira mensagem não entendida jogava o cliente no atendimento
    humano (e no silêncio). Três perguntas banais bastavam.
    """
    session.fail_count += 1
    logger.info("fallback (não entendi) para %s, tentativa %s", session.phone, session.fail_count)
    retomada = _resume_prompt(deps, session)

    # Sistema fora do ar é um problema nosso, não do cliente que "não se fez
    # entender" — mentir isso com "não peguei essa" esconde o que de fato
    # aconteceu e faz o cliente reformular algo que já estava claro.
    primeira, segunda = (
        (r.instabilidade, r.instabilidade_de_novo)
        if plan.llm_unavailable
        else (r.nao_entendi, r.nao_entendi_de_novo)
    )

    if session.fail_count == 1:
        return [primeira(session.id), *([retomada] if retomada else [])]
    if session.fail_count == 2:
        return [segunda(session.id), *([retomada] if retomada else [])]

    session.fail_count = 0
    return [r.oferecer_atendente(), *([retomada] if retomada else [])]


#: Nome pelo qual a orquestração chama `run`.
run_machine = run
