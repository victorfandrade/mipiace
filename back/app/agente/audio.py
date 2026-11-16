"""Áudio: ouvir a nota de voz do cliente.

Baixa a mídia pela Evolution API e transcreve; qualquer falha vira texto
vazio, nunca uma transcrição inventada.
"""

from __future__ import annotations

import asyncio
import logging
import time
from functools import lru_cache
from typing import TYPE_CHECKING, Any, Protocol

from app.configuracao import Settings, get_settings

if TYPE_CHECKING:
    from app.agente.canais import EvolutionAdapter, InboundMessage

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Áudio: ouvir a nota de voz do cliente
# ---------------------------------------------------------------------------


class AudioTranscriber(Protocol):
    """Implementado por OpenAIAudioTranscriber e FakeAudioTranscriber."""

    name: str

    async def transcribe(self, *, audio: bytes, mimetype: str) -> str | None:
        """O que foi dito no áudio, ou None se não deu para transcrever."""
        ...


class OpenAIAudioTranscriber:
    """Implementa `AudioTranscriber` chamando a API de transcrição da OpenAI."""

    name = "openai"

    def __init__(self, settings: Settings | None = None, client: Any | None = None) -> None:
        self._settings = settings or get_settings()
        self._client = client  # injetável em teste

    def _ensure_client(self) -> Any:
        if self._client is None:
            from openai import AsyncOpenAI  # noqa: PLC0415 (import tardio)

            if not self._settings.openai_api_key:
                raise RuntimeError("OPENAI_API_KEY não configurada")
            self._client = AsyncOpenAI(
                api_key=self._settings.openai_api_key,
                timeout=self._settings.llm_timeout_seconds,
                # Mesmo backoff automático do cliente de chat — ver o
                # comentário em OpenAILLMClient._ensure_client.
                max_retries=self._settings.llm_max_retries,
            )
        return self._client

    async def transcribe(self, *, audio: bytes, mimetype: str) -> str | None:
        """Transcreve o áudio, com uma tentativa extra depois de 1s.

        Mesmo padrão de `EvolutionAdapter.fetch_media_base64`: uma falha
        passageira aqui custaria uma nota de voz inteira sem resposta.
        """
        inicio = time.monotonic()
        response: Any = None
        for tentativa in range(2):
            try:
                client = self._ensure_client()
                response = await client.audio.transcriptions.create(
                    model=self._settings.openai_transcribe_model,
                    # O nome do arquivo é sempre "audio.ogg", e não o que a
                    # Evolution reportou: nota de voz do WhatsApp é ogg/opus, e
                    # a extensão real (.oga) já foi vista sendo rejeitada por
                    # modelos de transcrição mais novos com um 400 que não tem
                    # nada a ver com o conteúdo do áudio.
                    file=("audio.ogg", audio, "audio/ogg"),
                )
                break
            except Exception:
                if tentativa == 0:
                    await asyncio.sleep(1.0)
                    continue
                logger.exception("falha ao transcrever áudio")
                logger.info("transcrição de áudio em %.2fs", time.monotonic() - inicio)
                return None
        logger.info("transcrição de áudio em %.2fs", time.monotonic() - inicio)
        texto = getattr(response, "text", None)
        return texto.strip() if texto else None


class FakeAudioTranscriber:
    """Implementa `AudioTranscriber` sem rede: decodifica os bytes como texto.

    Em FAKE_MODE e nos testes, "gravar um áudio" É escrever a frase e mandar
    os bytes dela — não existe voz de verdade para reconhecer, e não faz
    sentido fingir que existe.
    """

    name = "fake"

    async def transcribe(self, *, audio: bytes, mimetype: str) -> str | None:
        try:
            texto = audio.decode("utf-8").strip()
        except UnicodeDecodeError:
            return None
        return texto or None


@lru_cache
def get_audio_transcriber() -> AudioTranscriber | None:
    """Transcritor do processo, ou None quando não há como ouvir áudio.

    Espelha `get_llm_client`: em FAKE_MODE usa o falso; sem chave em produção
    devolve None — o áudio simplesmente não é ouvido, e quem decide o que
    dizer ao cliente é `handle_inbound`, nunca esta função tentando decodificar
    bytes de voz de verdade como se fossem texto.
    """
    settings = get_settings()
    if settings.fake_mode:
        return FakeAudioTranscriber()
    if settings.openai_api_key:
        return OpenAIAudioTranscriber(settings)
    logger.warning(
        "FAKE_MODE=false mas OPENAI_API_KEY não está configurada; "
        "áudio do cliente não será transcrito."
    )
    return None


async def resolve_audio_message(
    message: InboundMessage,
    *,
    adapter: EvolutionAdapter,
    transcriber: AudioTranscriber | None,
) -> InboundMessage:
    """Baixa e transcreve uma nota de voz; texto vazio quando não foi possível.

    Nunca levanta: Evolution fora do ar, chave da OpenAI ausente, áudio longo
    demais ou corrompido viram texto vazio — e quem decide o que fazer com
    isso é `handle_inbound`. Esta função nunca inventa uma transcrição.
    """
    if transcriber is None:
        return message.model_copy(update={"text": ""})

    audio_message = ((message.raw.get("message") or {}).get("audioMessage")) or {}
    duracao = audio_message.get("seconds")
    limite = get_settings().audio_max_seconds
    if isinstance(duracao, (int, float)) and duracao > limite:
        logger.info(
            "áudio de %ss acima do limite de %ss; não transcrito", duracao, limite
        )
        return message.model_copy(update={"text": ""})

    fetched = await adapter.fetch_media_base64(message.raw.get("key") or {})
    if fetched is None:
        return message.model_copy(update={"text": ""})

    audio, mimetype = fetched
    texto = await transcriber.transcribe(audio=audio, mimetype=mimetype)
    return message.model_copy(update={"text": texto or ""})
