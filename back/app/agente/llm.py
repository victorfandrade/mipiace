"""Os clientes de LLM: o contrato, a fábrica, o da OpenAI e o falso.

`OpenAILLMClient` é o de produção; `FakeLLMClient` roda sem rede, por
palavras-chave, e é o que o FAKE_MODE e a maior parte dos testes usam.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Sequence
from functools import lru_cache
from typing import Any, Protocol

from pydantic import BaseModel

from app.agente.plano import (
    _QUANTIDADE_MAXIMA_POR_OPERACAO,
    QUESTION_TOPICS,
    Action,
    Address,
    AgentPlan,
    Operation,
)
from app.agente.prompt import TOOL_NAME, build_system_blocks, tool_schema
from app.agente.resolvedor import (
    MatchStatus,
    _tem,
    resolve_complement,
    resolve_product,
    split_queries,
)
from app.configuracao import Settings, get_settings
from app.dominio import CatalogSnapshot, normalize

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Cliente de LLM: o contrato e a fábrica
# ---------------------------------------------------------------------------


class Fala(BaseModel):
    """Uma fala do histórico recente da conversa."""

    role: str  # "cliente" | "agente"
    content: str


class LLMClient(Protocol):
    """Implementado por OpenAILLMClient e FakeLLMClient."""

    name: str

    async def interpret(
        self,
        *,
        catalog: CatalogSnapshot,
        history: Sequence[Fala],
        message: str,
        situation: str = "",
    ) -> AgentPlan:
        """Traduz a mensagem do cliente em operações sobre o pedido.

        `situation` é o retrato do pedido agora (o que está no carrinho, que
        sabores faltam, se há um resumo aguardando confirmação). É o que
        permite resolver "esse mesmo", "o segundo" e "1 e 3" sem obrigar o
        cliente a repetir nomes.
        """
        ...


@lru_cache
def get_llm_client() -> LLMClient:
    """Cliente de LLM do processo (cacheado: o SDK reaproveita a conexão)."""
    settings = get_settings()

    if not settings.fake_mode and settings.openai_api_key:
        return OpenAILLMClient(settings)

    if not settings.fake_mode:
        logger.warning(
            "FAKE_MODE=false mas OPENAI_API_KEY não está configurada; "
            "usando o LLM falso."
        )

    return FakeLLMClient()


# ---------------------------------------------------------------------------
# Cliente de LLM: OpenAI de verdade
# ---------------------------------------------------------------------------


def _function_tool() -> dict[str, Any]:
    """Converte o schema da tool (`input_schema`) para o formato OpenAI."""
    schema = tool_schema()
    return {
        "type": "function",
        "function": {
            "name": schema["name"],
            "description": schema["description"],
            "parameters": schema["input_schema"],
            # Structured outputs: a OpenAI passa a GARANTIR o formato. Sem
            # isto o modelo devolvia operação sem `action` e o pedido virava
            # "não entendi".
            "strict": True,
        },
    }


def _system_text(catalog: CatalogSnapshot, situation: str) -> str:
    """OpenAI recebe uma única mensagem de sistema; junta os blocos em um."""
    return "\n\n".join(
        block["text"] for block in build_system_blocks(catalog, situation)
    )


class OpenAILLMClient:
    """Implementa `LLMClient` chamando a API de Chat Completions da OpenAI."""

    name = "openai"

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self._settings = settings or get_settings()
        self._client = client  # injetável em teste
        self._tool = _function_tool()

    # -- infraestrutura ----------------------------------------------------

    def _ensure_client(self) -> Any:
        if self._client is None:
            from openai import AsyncOpenAI  # noqa: PLC0415 (import tardio)

            if not self._settings.openai_api_key:
                raise RuntimeError("OPENAI_API_KEY não configurada")
            self._client = AsyncOpenAI(
                api_key=self._settings.openai_api_key,
                timeout=self._settings.llm_timeout_seconds,
                # O próprio SDK tenta de novo com backoff exponencial em erro
                # passageiro (timeout, 429, 5xx) — não precisamos reescrever
                # esse laço, só dizer quantas vezes vale a pena tentar.
                max_retries=self._settings.llm_max_retries,
            )
        return self._client

    @staticmethod
    def _messages(
        system_text: str, history: Sequence[Fala], message: str
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_text}]
        for turn in history[-8:]:
            role = "user" if turn.role == "cliente" else "assistant"
            messages.append({"role": role, "content": turn.content})
        messages.append({"role": "user", "content": message})
        return messages

    # -- contrato ----------------------------------------------------------

    async def interpret(
        self,
        *,
        catalog: CatalogSnapshot,
        history: Sequence[Fala],
        message: str,
        situation: str = "",
    ) -> AgentPlan:
        inicio = time.monotonic()
        # `max_completion_tokens`, e não `max_tokens`: o segundo está obsoleto e
        # modelos de raciocínio o recusam; o primeiro vale para todos.
        extra: dict[str, Any] = {}
        if self._settings.openai_reasoning_effort:
            extra["reasoning_effort"] = self._settings.openai_reasoning_effort
        try:
            client = self._ensure_client()
            response = await client.chat.completions.create(
                model=self._settings.openai_model,
                max_completion_tokens=self._settings.llm_max_tokens,
                messages=self._messages(
                    _system_text(catalog, situation), history, message
                ),
                tools=[self._tool],
                tool_choice={"type": "function", "function": {"name": TOOL_NAME}},
                **extra,
            )
        except Exception:
            # Timeout, rate limit, chave inválida: a conversa continua viva.
            logger.exception("falha ao chamar o LLM; plano vazio")
            return AgentPlan(model=self._settings.openai_model, llm_unavailable=True)
        finally:
            logger.info("LLM (%s) respondeu em %.2fs", self._settings.openai_model, time.monotonic() - inicio)

        return self._to_plan(response)

    # -- parsing -----------------------------------------------------------

    def _to_plan(self, response: Any) -> AgentPlan:
        usage = self._usage(response)
        model = getattr(response, "model", self._settings.openai_model)

        payload = self._tool_input(response)
        if payload is None:
            logger.warning(
                "resposta do LLM sem tool call: %r", getattr(response, "id", None)
            )
            return AgentPlan(model=model, usage=usage, malformed=True)

        try:
            operations = [
                self._operation(raw)
                for raw in (payload.get("operations") or [])
                if isinstance(raw, dict)
            ]
            plan = AgentPlan(
                operations=operations,
                confidence=float(payload.get("confidence") or 0.0),
                customer_name=payload.get("customer_name") or None,
            )
        except Exception:
            logger.exception("input da tool fora do contrato: %r", payload)
            return AgentPlan(model=model, usage=usage, malformed=True)

        plan.model = model
        plan.usage = usage
        return plan

    @classmethod
    def _operation(cls, raw: dict[str, Any]) -> Operation:
        return Operation(
            action=cls._action(raw.get("action")),
            item_index=cls._positive(raw.get("item_index")),
            product_name=raw.get("product_name") or None,
            quantity=cls._positive(raw.get("quantity")),
            add_flavors=cls._names(raw.get("add_flavors")),
            remove_flavors=cls._names(raw.get("remove_flavors")),
            fulfillment=cls._fulfillment(raw.get("fulfillment")),
            payment_method=cls._payment_method(raw.get("payment_method")),
            address=cls._address(raw.get("address")),
            question_topic=cls._topic(raw.get("question_topic")),
            question_text=raw.get("question_text") or None,
            raw_text=raw.get("raw_text") or None,
            clarification=raw.get("clarification") or None,
        )

    @staticmethod
    def _tool_input(response: Any) -> dict[str, Any] | None:
        choices = getattr(response, "choices", None) or []
        if not choices:
            return None
        message = getattr(choices[0], "message", None)
        tool_calls = getattr(message, "tool_calls", None) or []
        for call in tool_calls:
            function = getattr(call, "function", None)
            if getattr(function, "name", None) != TOOL_NAME:
                continue
            raw_args = getattr(function, "arguments", None)
            if not raw_args:
                continue
            try:
                payload = json.loads(raw_args)
            except json.JSONDecodeError:
                logger.warning("arguments da tool não são JSON válido: %r", raw_args)
                return None
            return payload if isinstance(payload, dict) else None
        return None

    @staticmethod
    def _action(raw: Any) -> Action:
        try:
            return Action(str(raw))
        except ValueError:
            logger.warning("ação fora do enum: %r", raw)
            return Action.NO_ACTION

    @staticmethod
    def _names(raw: Any) -> list[str]:
        if not isinstance(raw, list):
            return []
        return [str(name).strip() for name in raw if str(name).strip()]

    @staticmethod
    def _positive(raw: Any) -> int | None:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None
        if value <= 0:
            return None
        # Teto de sanidade, não regra de negócio: a loja não tem um máximo de
        # potes por pedido, mas sem isto "quero 900000 potes" virava item de
        # carrinho com preço "correto" porém sem sentido, capaz de travar a
        # geração do Pix.
        return min(value, _QUANTIDADE_MAXIMA_POR_OPERACAO)

    @staticmethod
    def _fulfillment(raw: Any) -> str | None:
        """Só "entrega" ou "retirada" passam; o resto é ruído do modelo."""
        value = str(raw).strip().lower() if raw else ""
        return value if value in {"entrega", "retirada"} else None

    @staticmethod
    def _payment_method(raw: Any) -> str | None:
        """Só "cartao" ou "dinheiro" passam; Pix é o padrão e nunca precisa vir daqui."""
        value = str(raw).strip().lower() if raw else ""
        return value if value in {"cartao", "dinheiro"} else None

    @staticmethod
    def _topic(raw: Any) -> str | None:
        value = str(raw).strip().lower() if raw else ""
        if not value:
            return None
        return value if value in QUESTION_TOPICS else "outro"

    @staticmethod
    def _address(raw: Any) -> Address | None:
        if not isinstance(raw, dict):
            return None
        address = Address(**{k: v for k, v in raw.items() if v})
        return address if address.model_dump(exclude_none=True) else None

    @staticmethod
    def _usage(response: Any) -> dict[str, Any] | None:
        """Tokens gastos, inclusive os de cache automático da OpenAI."""
        usage = getattr(response, "usage", None)
        if usage is None:
            return None
        data = {
            "input_tokens": getattr(usage, "prompt_tokens", None),
            "output_tokens": getattr(usage, "completion_tokens", None),
        }
        details = getattr(usage, "prompt_tokens_details", None)
        cached = getattr(details, "cached_tokens", None) if details else None
        if cached:
            data["cache_read_input_tokens"] = cached
        return {k: v for k, v in data.items() if v is not None}


# ---------------------------------------------------------------------------
# Cliente de LLM: o falso, para rodar sem chave
# ---------------------------------------------------------------------------

_SAUDACOES = ("oi", "ola", "bom dia", "boa tarde", "boa noite", "opa", "eai", "e ai")
_CARDAPIO = ("cardapio", "menu", "opcoes", "que sabores", "quais sabores")
_CARRINHO = ("carrinho", "meu pedido", "o que eu pedi")
_TOTAL = ("total", "quanto deu", "quanto ficou", "quanto fica no total")
_HUMANO = ("atendente", "humano", "pessoa", "alguem do time")
_CANCELAR = ("cancela", "cancelar", "desisto", "deixa pra la")
_FECHAR = ("fechar", "finalizar", "so isso", "pode mandar", "ta certo", "e isso")
_CONFIRMA = ("sim", "isso", "confirmo", "confirmar", "certo", "perfeito", "pode ser")
_NEGA = ("nao", "nao quero", "chega")
_RETIRADA = ("retirada", "retirar", "buscar", "passo ai", "vou ai")
_ENTREGA = ("entrega", "entregar", "delivery", "manda aqui", "em casa")
_REMOVER = ("tira", "tirar", "remove", "remover", "apaga", "apagar", "sem o")
_PERGUNTA = ("?", "quanto custa", "voces tem", "vcs tem", "tem ", "que horas", "aceita")
#: Marcas de correção — o cliente está consertando o que já pediu.
_CORRIGE = ("na verdade", "muda", "mudar", "troca", "trocar", "queria", "era pra ser")


class FakeLLMClient:
    """Implementa `LLMClient` sem rede."""

    name = "fake"

    async def interpret(
        self,
        *,
        catalog: CatalogSnapshot,
        history: Sequence[Fala] = (),
        message: str,
        situation: str = "",
    ) -> AgentPlan:
        texto = normalize(message)
        ops: list[Operation] = []

        if not texto.strip():
            return AgentPlan(operations=[Operation(action=Action.NO_ACTION)])

        # Ordem importa: o que é comando explícito vem antes do que é pedido.
        if _tem(texto, _HUMANO):
            return self._plan([Operation(action=Action.REQUEST_HUMAN)])
        if _tem(texto, _CANCELAR):
            return self._plan([Operation(action=Action.CANCEL_ORDER)])

        endereco = self._address(message)
        if endereco is not None:
            ops.append(Operation(action=Action.UPDATE_ADDRESS, address=endereco))

        if _tem(texto, _RETIRADA):
            ops.append(Operation(action=Action.SET_FULFILLMENT, fulfillment="retirada"))
        elif _tem(texto, _ENTREGA) and "quanto" not in texto:
            ops.append(Operation(action=Action.SET_FULFILLMENT, fulfillment="entrega"))

        if _tem(texto, _REMOVER):
            ops.append(self._remove(texto, catalog))

        troca = self._swap(message, catalog)
        if troca is not None:
            ops.append(troca)

        if not ops or not any(
            op.action in {Action.REMOVE_ITEM, Action.UPDATE_ITEM} for op in ops
        ):
            item = self._item(message, texto, catalog, situation)
            if item is not None:
                ops.append(item)

        if _tem(texto, _CARDAPIO):
            ops.append(Operation(action=Action.SHOW_MENU))
        if _tem(texto, _CARRINHO):
            ops.append(Operation(action=Action.SHOW_CART))
        if _tem(texto, _TOTAL):
            ops.append(Operation(action=Action.SHOW_TOTAL))

        if _tem(texto, _FECHAR):
            ops.append(Operation(action=Action.CLOSE_ORDER))
        elif not ops and _tem(texto, _CONFIRMA):
            ops.append(
                Operation(action=Action.CONFIRM_ORDER)
                if "resumo final" in situation.lower()
                or "esperando o cliente confirmar" in situation.lower()
                else Operation(action=Action.CLOSE_ORDER)
            )
        elif not ops and _tem(texto, _NEGA):
            ops.append(Operation(action=Action.CLOSE_ORDER))

        if not ops and _tem(texto, _SAUDACOES):
            ops.append(Operation(action=Action.NO_ACTION))

        if not ops and "?" in message:
            ops.append(
                Operation(
                    action=Action.ANSWER_QUESTION,
                    question_topic="outro",
                    question_text=message,
                )
            )

        if not ops:
            ops.append(Operation(action=Action.NO_ACTION))

        return self._plan(ops)

    # -- pedaços -----------------------------------------------------------

    @staticmethod
    def _plan(ops: list[Operation]) -> AgentPlan:
        # `usage` zerado, e não ausente: o painel e o teste de auditoria
        # esperam a mesma forma que a OpenAI devolve.
        return AgentPlan(
            operations=ops,
            confidence=0.9,
            model="fake",
            usage={"input_tokens": 0, "output_tokens": 0},
        )

    @staticmethod
    def _address(message: str) -> Address | None:
        """"Rua X, 123, Bairro" — o formato que as pessoas mandam."""
        if not re.search(r"\d", message):
            return None
        partes = [p.strip() for p in message.split(",") if p.strip()]
        if len(partes) < 2:
            return None
        rua = partes[0]
        if not re.match(r"^(rua|av|avenida|travessa|alameda|r\.)", normalize(rua)):
            return None
        numero = next((p for p in partes[1:] if re.fullmatch(r"\d+[a-zA-Z]?", p)), None)
        bairro = next(
            (p for p in partes[1:] if not re.fullmatch(r"\d+[a-zA-Z]?", p)), None
        )
        return Address(rua=rua, numero=numero, bairro=bairro)

    @staticmethod
    def _remove(texto: str, catalog: CatalogSnapshot) -> Operation:
        indice = None
        numeros = re.findall(r"\d+", texto)
        if numeros:
            indice = int(numeros[0])
        ordinais = {"primeiro": 1, "segundo": 2, "terceiro": 3, "ultimo": 99}
        for palavra, valor in ordinais.items():
            if palavra in texto:
                indice = valor
                break

        sabores: list[str] = []
        for pedaco in split_queries(texto):
            for produto in catalog.available_products:
                for grupo in produto.groups:
                    match = resolve_complement(pedaco, grupo)
                    if match.ok and match.complement.name not in sabores:
                        sabores.append(match.complement.name)
        if sabores:
            return Operation(action=Action.REMOVE_ITEM, remove_flavors=sabores)
        return Operation(action=Action.REMOVE_ITEM, item_index=indice)

    @staticmethod
    def _swap(message: str, catalog: CatalogSnapshot) -> Operation | None:
        """"troca X por Y" — a operação que antes virava item novo."""
        texto = normalize(message)
        match = re.search(r"troca(?:r)?\s+(?:o\s+|a\s+)?(.+?)\s+por\s+(.+)", texto)
        if not match:
            return None
        antigo, novo = match.group(1).strip(), match.group(2).strip()

        def nome_de_sabor(query: str) -> str | None:
            for produto in catalog.available_products:
                for grupo in produto.groups:
                    achado = resolve_complement(query, grupo)
                    if achado.ok:
                        return achado.complement.name
            return None

        sai, entra = nome_de_sabor(antigo), nome_de_sabor(novo)
        if sai or entra:
            return Operation(
                action=Action.UPDATE_ITEM,
                remove_flavors=[sai] if sai else [],
                add_flavors=[entra] if entra else [],
            )

        produto = resolve_product(novo, catalog)
        if produto.ok:
            return Operation(action=Action.REPLACE_ITEM, product_name=produto.product.name)
        return None

    @staticmethod
    def _item(
        message: str, texto: str, catalog: CatalogSnapshot, situation: str
    ) -> Operation | None:
        """Produto e/ou sabores citados na mensagem."""
        montando = "em montagem" in normalize(situation)
        corrigindo = _tem(texto, _CORRIGE)

        # Sabores primeiro: durante a montagem é o que o cliente costuma dizer.
        sabores: list[str] = []
        grupos = [
            g
            for p in catalog.available_products
            for g in p.groups
            if g.available_complements
        ]
        for pedaco in split_queries(message):
            for grupo in grupos:
                achado = resolve_complement(pedaco, grupo)
                if achado.ok and achado.complement.name not in sabores:
                    sabores.append(achado.complement.name)
                    break

        produto = resolve_product(message, catalog)
        if produto.ok:
            # "na verdade eu queria o de 240ml" no meio da montagem é TROCAR o
            # tamanho do item que está aberto, não começar outro pote.
            action = (
                Action.REPLACE_ITEM if (montando and corrigindo) else Action.ADD_ITEM
            )
            return Operation(
                action=action,
                product_name=produto.product.name,
                add_flavors=sabores,
                quantity=FakeLLMClient._quantity(texto),
            )
        if produto.status is MatchStatus.AMBIGUOUS:
            return Operation(
                action=Action.ASK_CLARIFICATION,
                clarification="Qual tamanho você quer?",
            )

        if sabores:
            action = Action.UPDATE_ITEM if montando else Action.ADD_ITEM
            return Operation(action=action, add_flavors=sabores)

        if produto.status is MatchStatus.UNAVAILABLE:
            return Operation(action=Action.ADD_ITEM, raw_text=message)

        if _tem(texto, _PERGUNTA):
            return Operation(
                action=Action.ANSWER_QUESTION,
                question_topic="disponibilidade",
                question_text=message,
                raw_text=message,
            )
        return None

    @staticmethod
    def _quantity(texto: str) -> int | None:
        match = re.search(r"\b(\d+)\s*(x|potes?|cascoes?|unidades?)\b", texto)
        if match:
            return int(match.group(1))
        for palavra, valor in {"dois": 2, "duas": 2, "tres": 3}.items():
            if f"{palavra} " in texto:
                return valor
        return None
