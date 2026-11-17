"""Eval ao vivo: o modelo real produz o pedido certo?

    cd back && FAKE_MODE=false pytest -m eval

Fica **fora da execução padrão** (`addopts = -m 'not eval'` no pyproject):
chama a OpenAI, gasta token e depende de rede. Precisa de `OPENAI_API_KEY` e de
`FAKE_MODE=false`; sem isso os casos são pulados com o motivo explícito.

É o único teste que cobre `agente/prompt.py` e o `OpenAILLMClient`.

O que ele mede
--------------
Cada caso de `eval_cases.py` é uma conversa. Todo turno dela vai para o modelo
com a situação do pedido e o histórico — exatamente o que produção manda — e o
plano que volta é aplicado pelo executor de verdade. O veredito é o RESULTADO:
o pedido ficou como o cliente quis? cobrou só quando devia? citou algo que não
existe no cardápio? (as três réguas estão em `eval_harness.julgar`).

Não compara o plano campo a campo de propósito: o modelo tem liberdade
legítima de expressar a mesma intenção de mais de um jeito.

Modelo de linguagem não é determinístico
----------------------------------------
Um caso que passa uma vez pode falhar na seguinte. Para medir isso:

    EVAL_REPETICOES=5 pytest -m eval          # cada caso roda 5 vezes
    EVAL_MINIMO=0.8  ...                      # aprova com 80% de acerto (padrão: 1.0)
    EVAL_CASOS=real_,confirmar pytest -m eval # só os casos cujo id contém um dos trechos

No fim sai um resumo e o arquivo `back/.eval/ultimo.json` (modelo, acerto por
caso, tokens). Guarde-o ao trocar de modelo ou mexer no prompt: é a única
forma de saber se a mudança melhorou ou piorou.

Falha aqui não é necessariamente bug de código: costuma ser o prompt. O jeito
de consertar é mexer em `agente/prompt.py` e rodar de novo. Se o modelo insiste
num plano errado que causa dano, o plano vira uma `armadilha` do caso e a
trava vai para o executor — onde ela vale sempre, não só quando o modelo acerta.
"""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime, timezone
from importlib.util import find_spec
from pathlib import Path
from typing import Any

import pytest

from app.agente.llm import OpenAILLMClient
from app.configuracao import get_settings
from tests.eval_cases import CASES
from tests.eval_harness import EvalCase, Reprovado, julgar, pelo_modelo, rodar

pytestmark = pytest.mark.eval

REPETICOES = max(1, int(os.environ.get("EVAL_REPETICOES", "1")))
MINIMO = float(os.environ.get("EVAL_MINIMO", "1.0"))
_FILTRO = [t.strip() for t in os.environ.get("EVAL_CASOS", "").split(",") if t.strip()]
SELECIONADOS = [c for c in CASES if not _FILTRO or any(t in c.id for t in _FILTRO)]
RELATORIO = Path(__file__).resolve().parents[1] / ".eval" / "ultimo.json"

_resultados: dict[str, dict[str, Any]] = {}


def _motivo_para_pular() -> str | None:
    """Lê as `Settings`, e não `os.environ`: a chave costuma vir do `.env`."""
    settings = get_settings()
    if find_spec("openai") is None:
        return "SDK da OpenAI ausente (pip install openai)"
    if not settings.openai_api_key:
        return "OPENAI_API_KEY não configurada (.env ou ambiente)"
    if settings.fake_mode:
        return "FAKE_MODE=true: o LLM falso não mede nada sobre o prompt"
    return None


@pytest.fixture(scope="module", autouse=True)
def _relatorio() -> Iterator[None]:
    yield
    if not _resultados:
        return
    total = sum(r["tentativas"] for r in _resultados.values())
    certos = sum(r["acertos"] for r in _resultados.values())
    dados = {
        "quando": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "modelo": get_settings().openai_model,
        "repeticoes": REPETICOES,
        "acerto_geral": round(certos / total, 4) if total else None,
        "tokens_entrada": sum(r["tokens_entrada"] for r in _resultados.values()),
        "tokens_saida": sum(r["tokens_saida"] for r in _resultados.values()),
        "casos": _resultados,
    }
    RELATORIO.parent.mkdir(exist_ok=True)
    RELATORIO.write_text(json.dumps(dados, ensure_ascii=False, indent=2), encoding="utf-8")
    falhos = sorted(i for i, r in _resultados.items() if r["acertos"] < r["tentativas"])
    print(
        f"\n\nEVAL {dados['modelo']}: {certos}/{total} "
        f"({dados['acerto_geral']:.0%}) — relatório em {RELATORIO}"
    )
    if falhos:
        print("casos com falha: " + ", ".join(falhos))


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", SELECIONADOS, ids=lambda c: c.id)
async def test_o_modelo_produz_o_pedido_certo(caso: EvalCase) -> None:
    motivo = _motivo_para_pular()
    if motivo:
        pytest.skip(motivo)

    interpretar = pelo_modelo(OpenAILLMClient())
    registro = _resultados.setdefault(
        caso.id,
        {"tentativas": 0, "acertos": 0, "tokens_entrada": 0, "tokens_saida": 0, "falhas": []},
    )
    for _ in range(REPETICOES):
        registro["tentativas"] += 1
        contexto = await rodar(caso, interpretar)
        uso = contexto.plano.usage or {}
        registro["tokens_entrada"] += int(uso.get("input_tokens") or 0)
        registro["tokens_saida"] += int(uso.get("output_tokens") or 0)
        if contexto.plano.llm_unavailable:
            # Falha de infraestrutura não é falha de entendimento: interrompe com o
            # motivo certo em vez de aparecer como dezenas de casos reprovados.
            pytest.fail(f"{caso.id}: a chamada à OpenAI falhou (rede, chave ou limite)")
        try:
            julgar(caso, contexto, medir_o_plano=True)
        except Reprovado as erro:
            registro["falhas"].append(str(erro))
        else:
            registro["acertos"] += 1

    taxa = registro["acertos"] / registro["tentativas"]
    assert taxa >= MINIMO, (
        f"{caso.id}: {registro['acertos']}/{registro['tentativas']} "
        f"(mínimo {MINIMO:.0%})\n\n" + "\n\n".join(registro["falhas"][:3])
    )
