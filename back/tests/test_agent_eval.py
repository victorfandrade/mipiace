"""Eval offline: o plano de referência e as armadilhas, pelo mesmo juiz do eval ao vivo.

Roda sempre, sem rede e sem token. Ver `eval_cases.py` e `eval_harness.py`.
"""

from __future__ import annotations

import pytest

from app.agente.plano import Action, AgentPlan, Operation
from tests.eval_cases import CASES
from tests.eval_harness import (
    CARDAPIOS,
    EvalCase,
    Interprete,
    Reprovado,
    avaliar,
    avaliar_armadilha,
    nomes_inventados,
    pela_referencia,
)

ARMADILHAS = [
    pytest.param(caso, i, id=f"{caso.id}#{i}")
    for caso in CASES
    for i in range(len(caso.armadilhas))
]


@pytest.mark.asyncio
@pytest.mark.parametrize("caso", CASES, ids=lambda c: c.id)
async def test_o_plano_de_referencia_produz_o_pedido_certo(caso: EvalCase) -> None:
    await avaliar(caso, pela_referencia)


@pytest.mark.asyncio
@pytest.mark.parametrize(("caso", "indice"), ARMADILHAS)
async def test_o_executor_segura_o_plano_errado(caso: EvalCase, indice: int) -> None:
    """Um plano errado que o modelo já devolveu não pode mudar o resultado."""
    await avaliar_armadilha(caso, caso.armadilhas[indice])


def test_os_ids_sao_unicos() -> None:
    ids = [c.id for c in CASES]
    assert len(ids) == len(set(ids)), "id repetido esconde um caso do relatório"


def test_todo_caso_tem_um_porque() -> None:
    assert not [c.id for c in CASES if not c.porque.strip()]


def test_toda_acao_aparece_em_algum_plano_de_referencia() -> None:
    """Ação sem caso é ação que o prompt pode quebrar sem ninguém ver."""
    usadas = {op.action for c in CASES for p in (*c.antes, *c.turnos) for op in p.plano}
    assert not set(Action) - usadas, f"sem caso: {sorted(a.value for a in set(Action) - usadas)}"


def test_todo_caso_usa_um_cardapio_que_existe() -> None:
    assert not [c.id for c in CASES if c.cardapio not in CARDAPIOS]


def test_o_plano_de_referencia_so_cita_o_que_existe_no_cardapio() -> None:
    """Um caso com nome errado mediria o modelo contra uma resposta impossível."""
    errados = {}
    for caso in CASES:
        catalogo = caso.catalogo()
        for passo in (*caso.antes, *caso.turnos):
            fora = nomes_inventados(passo.como_plano(), catalogo)
            if fora:
                errados[caso.id] = fora
    assert not errados


# ---------------------------------------------------------------------------
# O juiz reprova o que tem de reprovar
# ---------------------------------------------------------------------------
# Um eval que nunca falha não mede nada. A versão anterior aprovava "pode
# fechar" com os itens reemitidos e "sim" com um bairro inventado, porque só
# conferia se uma ação aceita aparecia no plano. Estes testes travam o juiz:
# cada um entrega um plano ruim e exige a reprovação.


def _caso(case_id: str) -> EvalCase:
    return next(c for c in CASES if c.id == case_id)


def _sempre(*operacoes: Operation) -> Interprete:
    async def interpretar(deps, session, historico, passo) -> AgentPlan:
        return AgentPlan(operations=[o.model_copy(deep=True) for o in operacoes], confidence=0.9)

    return interpretar


@pytest.mark.asyncio
async def test_juiz_reprova_plano_vazio() -> None:
    with pytest.raises(Reprovado, match="não devolveu operação nenhuma"):
        await avaliar(_caso("ver_carrinho"), _sempre())


@pytest.mark.asyncio
async def test_juiz_reprova_nome_inventado() -> None:
    plano = Operation(action=Action.ADD_ITEM, product_name="Pote Gigante", add_flavors=["Flocos"])
    with pytest.raises(Reprovado, match="não existe no cardápio"):
        await avaliar(_caso("produto_inventado"), _sempre(plano))


@pytest.mark.asyncio
async def test_juiz_reprova_resultado_errado_mesmo_com_a_acao_certa() -> None:
    """A ação é a esperada (update_item) — e o pedido fica errado."""
    plano = Operation(action=Action.UPDATE_ITEM, remove_flavors=["Pistache"], add_flavors=["Chocolate"])
    with pytest.raises(Reprovado, match="resultado"):
        await avaliar(_caso("trocar_sabor"), _sempre(plano))


@pytest.mark.asyncio
async def test_juiz_reprova_cobranca_que_nao_devia_sair() -> None:
    """O caso é uma resposta morna... trocada por uma fala que confirma de verdade."""
    caso = _caso("resposta_morna_nao_cobra")
    sim = EvalCase(
        id=caso.id, porque=caso.porque, antes=caso.antes, verificar=lambda c: None,
        turnos=(caso.turnos[0].__class__("sim", caso.turnos[0].plano),),
    )
    with pytest.raises(Reprovado, match="deveria criar 0 pedido"):
        await avaliar(sim, _sempre(Operation(action=Action.CONFIRM_ORDER)))


@pytest.mark.asyncio
async def test_juiz_reprova_cobranca_que_devia_sair_e_nao_saiu() -> None:
    with pytest.raises(Reprovado, match="deveria criar 1 pedido"):
        await avaliar(_caso("confirmar_com_sim_seco"), _sempre(Operation(action=Action.NO_ACTION)))


@pytest.mark.asyncio
async def test_juiz_reprova_acao_proibida() -> None:
    with pytest.raises(Reprovado, match="ação proibida"):
        await avaliar(
            _caso("saudacao"),
            _sempre(Operation(action=Action.NO_ACTION), Operation(action=Action.CLOSE_ORDER)),
        )


@pytest.mark.asyncio
async def test_juiz_reprova_acao_exigida_ausente() -> None:
    with pytest.raises(Reprovado, match="faltou uma destas ações"):
        await avaliar(_caso("ver_cardapio"), _sempre(Operation(action=Action.NO_ACTION)))


@pytest.mark.asyncio
async def test_juiz_reprova_pedido_mexido_por_uma_pergunta() -> None:
    plano = Operation(action=Action.ADD_ITEM, product_name="Casquinha")
    with pytest.raises(Reprovado):
        await avaliar(_caso("quanto_ficou"), _sempre(Operation(action=Action.SHOW_TOTAL), plano))
