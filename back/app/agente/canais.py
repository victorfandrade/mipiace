"""Os canais: telefone, o contrato de mensagem, a Evolution API e o console.

`EvolutionAdapter` fala com o WhatsApp de verdade; `ConsoleAdapter` guarda
as respostas em memória (FAKE_MODE, simulador, CLI e testes).
"""

from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field

from app.agente.ritmo import throttle, typing_delay_ms
from app.configuracao import Settings, get_settings

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# WhatsApp: normalização de telefone e os canais
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Trava de contatos
# ---------------------------------------------------------------------------

def _only_digits(value: str) -> str:
    return "".join(ch for ch in value if ch.isdigit())


def _normalize_br(digits: str) -> str:
    """Põe o mesmo celular brasileiro sempre na mesma forma.

    O WhatsApp entrega o número ora com o nono dígito (5521999990001), ora sem
    (552199990001), e o lojista digita com "+", espaço e traço. A diferença
    fica no MEIO do número, então comparar por sufixo não resolve: o que
    identifica a linha é DDI + DDD + os 8 últimos dígitos. Fora do formato
    brasileiro (12 ou 13 dígitos começando em 55) devolvemos como está, e a
    comparação passa a ser literal — melhor recusar um número exótico do que
    deixar entrar um parecido.
    """
    if digits.startswith("55") and len(digits) in (12, 13):
        return digits[:4] + digits[-8:]
    return digits


def phone_allowed(phone: str, settings: Settings | None = None) -> bool:
    """O agente pode falar com este número?

    Com `ALLOWED_PHONES` vazia a resposta é sempre sim — é o estado normal de
    produção. Preenchida, o sistema vira uma sala fechada: serve para deixar a
    loja no ar e testar pelo WhatsApp de verdade sem risco de atender um
    cliente pela metade.
    """
    settings = settings or get_settings()
    if not settings.allowed_phones:
        return True

    digits = _only_digits(phone)
    if len(digits) < 8:
        return False

    alvo = _normalize_br(digits)
    return any(_normalize_br(a) == alvo for a in settings.allowed_phones)


# ---------------------------------------------------------------------------
# Contrato
# ---------------------------------------------------------------------------

class InboundMessage(BaseModel):
    """Mensagem recebida, já normalizada e independente de canal."""

    phone: str                       # E.164 sem "+": 5511999998888
    text: str
    provider_message_id: str | None = None
    profile_name: str | None = None
    timestamp: datetime | None = None
    #: True quando a própria conta conectada enviou (lojista respondendo pelo
    #: celular, ou eco do que o bot mandou). Não passa pela IA/máquina de
    #: estados — só é registrada no histórico para o painel espelhar o chat.
    from_me: bool = False
    #: "audio" quando esta mensagem é uma nota de voz sem texto ainda — `text`
    #: vem vazio e `resolve_audio_message` o preenche com a transcrição. None
    #: em qualquer outro caso (é a maioria).
    media_type: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)


class ChannelAdapter(Protocol):
    """Implementado por EvolutionAdapter e ConsoleAdapter."""

    name: str

    async def send_text(self, to: str, text: str) -> str | None:
        """Envia texto e devolve o id da mensagem no provedor, se houver."""
        ...

    def parse_webhook(self, payload: dict[str, Any]) -> list[InboundMessage]:
        """Extrai as mensagens de um payload de webhook do provedor."""
        ...


# ---------------------------------------------------------------------------
# WhatsApp de verdade
# ---------------------------------------------------------------------------

class EvolutionAdapter:
    """Implementa `ChannelAdapter` para a Evolution API."""

    name = "whatsapp"

    def __init__(
        self, settings: Settings | None = None, client: httpx.AsyncClient | None = None
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client

    @property
    def _send_url(self) -> str:
        base = self._settings.evolution_api_url.rstrip("/")
        instance = self._settings.evolution_instance
        return f"{base}/message/sendText/{instance}"

    async def send_text(self, to: str, text: str) -> str | None:
        """Envia texto e devolve o id da mensagem na Evolution API (ou None se falhou).

        Não sai daqui nada instantâneo: o envio espera a vez no `throttle` e
        chega à Evolution API pedindo "digitando..." por um tempo proporcional
        ao tamanho do texto. O porquê está em `ritmo.py`.
        """
        if not self._settings.evolution_api_key:
            logger.warning(
                "Evolution API não configurada; mensagem não enviada para %s", to
            )
            return None

        # Segundo cadeado da trava de contatos. O primeiro está na entrada do
        # webhook; este existe porque é o que garante que nenhum caminho do
        # sistema — nem o aviso de Pix pago, nem um bug futuro — consiga mandar
        # mensagem para um terceiro enquanto a loja está em teste.
        if not phone_allowed(to, self._settings):
            logger.warning(
                "envio bloqueado: %s fora de ALLOWED_PHONES", to
            )
            return None

        await throttle.acquire(to)
        delay_ms = typing_delay_ms(text)

        payload = {
            "number": to,
            "text": text,
            # A Evolution segura a mensagem por `delay` ms exibindo o status de
            # "digitando..." antes de soltar — é ela que faz a pausa, não nós.
            "delay": delay_ms,
            "presence": "composing",
            # Prévia de link é uma requisição extra feita pelo número e um
            # traço a mais de automação; o bot manda copia-e-cola do Pix, não
            # link clicável.
            "linkPreview": False,
        }
        headers = {
            "apikey": self._settings.evolution_api_key,
            "Content-Type": "application/json; charset=utf-8",
        }
        # A chamada só retorna depois que o delay correu no servidor.
        timeout = delay_ms / 1000 + 20.0

        try:
            if self._client is not None:
                response = await self._client.post(self._send_url, json=payload, headers=headers)
            else:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(self._send_url, json=payload, headers=headers)
            response.raise_for_status()
            data = response.json()
            return (data.get("key") or {}).get("id")
        except httpx.HTTPStatusError as e:
            logger.error(
                "Evolution API erro %s ao enviar para %s: %s",
                e.response.status_code,
                to,
                e.response.text[:200] if e.response.text else "(sem corpo)",
            )
            raise
        except Exception as e:
            logger.exception("falha ao conectar com Evolution API para %s: %s", to, str(e))
            raise

    async def fetch_media_base64(
        self, message_key: dict[str, Any]
    ) -> tuple[bytes, str] | None:
        """Baixa o conteúdo de uma mídia (áudio, por ora) a partir da chave da mensagem.

        A Evolution não manda o arquivo dentro do webhook, só os metadados e a
        chave (`key`) que identifica a mensagem — é essa chave que se devolve
        para pedir o conteúdo. Nunca levanta: Evolution fora do ar não pode
        derrubar o turno, só faz o áudio virar "não consegui ouvir".

        Uma tentativa extra depois de 1s: é uma chamada de rede a mais que a
        Evolution não fazia antes (baixar mídia, e não só mandar texto), e uma
        falha passageira aqui custaria uma nota de voz inteira sem resposta.
        """
        if not self._settings.evolution_api_key:
            logger.warning("Evolution API não configurada; não é possível baixar mídia")
            return None

        base = self._settings.evolution_api_url.rstrip("/")
        url = f"{base}/chat/getBase64FromMediaMessage/{self._settings.evolution_instance}"
        headers = {
            "apikey": self._settings.evolution_api_key,
            "Content-Type": "application/json; charset=utf-8",
        }
        payload = {"message": {"key": message_key}, "convertToMp4": False}

        data: dict[str, Any] | None = None
        for tentativa in range(2):
            try:
                if self._client is not None:
                    response = await self._client.post(url, json=payload, headers=headers)
                else:
                    async with httpx.AsyncClient(timeout=30.0) as client:
                        response = await client.post(url, json=payload, headers=headers)
                response.raise_for_status()
                data = response.json()
                break
            except Exception:
                if tentativa == 0:
                    await asyncio.sleep(1.0)
                    continue
                logger.exception("falha ao baixar mídia da Evolution API")
                return None

        raw_b64 = (data or {}).get("base64")
        if not raw_b64:
            logger.warning("Evolution API não devolveu base64 para a mídia")
            return None
        if raw_b64.startswith("data:") and "," in raw_b64:
            raw_b64 = raw_b64.split(",", 1)[1]  # já visto vir como data URI

        try:
            audio_bytes = base64.b64decode(raw_b64)
        except (ValueError, TypeError):
            logger.warning("base64 inválido devolvido pela Evolution API")
            return None

        mimetype = data.get("mimetype") or "audio/ogg"
        return audio_bytes, mimetype

    # -- webhook -----------------------------------------------------------

    def parse_webhook(self, payload: dict[str, Any]) -> list[InboundMessage]:
        """Extrai mensagens de texto do evento `messages.upsert`; ignora o resto."""
        if payload.get("event") != "messages.upsert":
            return []

        data = payload.get("data")
        entries: list[Any] = data if isinstance(data, list) else [data] if data else []

        messages: list[InboundMessage] = []
        for raw in entries:
            message = self._to_inbound(raw or {})
            if message is not None:
                messages.append(message)
        return messages

    @staticmethod
    def _to_inbound(raw: dict[str, Any]) -> InboundMessage | None:
        key = raw.get("key") or {}
        remote_jid = key.get("remoteJid") or ""

        # Só processamos chat individual (sufixo "@s.whatsapp.net"). O número
        # ficou pareado com o WhatsApp da loja, então grupos (`@g.us`), listas
        # de transmissão/status (`@broadcast`) e canais (`@newsletter`) também
        # chegam como messages.upsert — sem esse filtro, qualquer mensagem de
        # terceiros num grupo viraria "pedido" (ou, no caso de fromMe, entraria
        # no histórico do painel como se fosse uma resposta 1:1).
        if not remote_jid.endswith("@s.whatsapp.net"):
            logger.info("mensagem fora de chat individual ignorada (jid=%s)", remote_jid)
            return None

        # remoteJid pode vir com sufixo de device multi-aparelho ("<numero>:<n>@...");
        # sem remover, o mesmo cliente vira duas conversas diferentes conforme o
        # aparelho usado.
        phone = remote_jid.split("@")[0].split(":")[0]
        if not phone:
            return None

        message_body = raw.get("message") or {}
        text = EvolutionAdapter._text_of(raw)
        media_type = None
        if not text:
            if EvolutionAdapter._is_audio(message_body):
                # Sem texto, mas é uma nota de voz: `resolve_audio_message`
                # baixa e transcreve antes do turno seguir — não se ignora.
                media_type = "audio"
            else:
                logger.info("mensagem sem texto ignorada (jid=%s)", key.get("remoteJid"))
                return None

        return InboundMessage(
            phone=phone,
            text=text or "",
            media_type=media_type,
            provider_message_id=key.get("id"),
            profile_name=raw.get("pushName"),
            timestamp=EvolutionAdapter._timestamp(raw.get("messageTimestamp")),
            # fromMe = eco do bot ou resposta manual do lojista pelo celular.
            # Não descartamos mais: `handle_outbound_echo` trata separado (vira só histórico,
            # nunca aciona IA/máquina de estados) para o painel espelhar o chat
            # inteiro do número da loja, não só o que passou pelo bot.
            from_me=bool(key.get("fromMe")),
            raw=raw,
        )

    @staticmethod
    def _text_of(raw: dict[str, Any]) -> str | None:
        """Texto puro ou a resposta de um botão/lista interativa do Baileys."""
        message = raw.get("message") or {}
        if message.get("conversation"):
            return message["conversation"]

        extended = message.get("extendedTextMessage") or {}
        if extended.get("text"):
            return extended["text"]

        buttons_reply = message.get("buttonsResponseMessage") or {}
        if buttons_reply.get("selectedDisplayText"):
            return buttons_reply["selectedDisplayText"]

        list_reply = message.get("listResponseMessage") or {}
        single_select = list_reply.get("singleSelectReply") or {}
        return list_reply.get("title") or single_select.get("selectedRowId")

    @staticmethod
    def _is_audio(message: dict[str, Any]) -> bool:
        """Nota de voz e áudio enviado como arquivo chegam os dois em `audioMessage`."""
        return bool(message.get("audioMessage"))

    @staticmethod
    def _timestamp(raw: Any) -> datetime | None:
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        except (TypeError, ValueError):
            return None


# ---------------------------------------------------------------------------
# Canal em memória (FAKE_MODE, simulador, CLI e testes)
# ---------------------------------------------------------------------------

class ConsoleAdapter:
    """Implementa `ChannelAdapter` guardando as respostas numa lista."""

    name = "console"

    #: Teto do histórico: em modo falso este adapter é um singleton de processo
    #: e viveria para sempre acumulando mensagens.
    MAX_HISTORY = 500

    def __init__(self, echo: bool = False) -> None:
        #: Todas as respostas enviadas, na ordem: [(telefone, texto), ...]
        self.sent: list[tuple[str, str]] = []
        self._echo = echo

    async def send_text(self, to: str, text: str) -> str | None:
        self.sent.append((to, text))
        if len(self.sent) > self.MAX_HISTORY:
            del self.sent[: -self.MAX_HISTORY]
        if self._echo:
            print(text)
        return None

    def parse_webhook(self, payload: dict[str, Any]) -> list[InboundMessage]:
        """Aceita o formato simples do simulador: {"phone": ..., "text": ...}."""
        phone = payload.get("phone")
        text = payload.get("text")
        if not phone or not text:
            return []
        return [InboundMessage(phone=str(phone), text=str(text), raw=payload)]

    def replies_for(self, phone: str) -> list[str]:
        """Usado pelos testes e pelo simulador para ler o que o bot respondeu."""
        return [text for to, text in self.sent if to == phone]


# ---------------------------------------------------------------------------
# Escolha do canal
# ---------------------------------------------------------------------------

#: Canal em memória compartilhado do processo — o simulador lê daqui.
_console = ConsoleAdapter()


@lru_cache
def get_channel_adapter(channel_name: str = "whatsapp") -> ChannelAdapter:
    """Adapter do canal pedido. Em FAKE_MODE tudo vai para o console."""
    if channel_name == "console" or get_settings().fake_mode:
        return _console

    return EvolutionAdapter(get_settings())
