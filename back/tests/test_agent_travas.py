"""As travas determinísticas, testadas direto — sem plano e sem conversa.

Cada uma existe porque o modelo, em algum momento, devolveu um plano que não
correspondia à fala do cliente. Os evals (`eval_cases.py`) provam o efeito
delas numa conversa; aqui fica a tabela de frases de cada uma, que é o que se
consulta antes de mexer numa lista de palavras.
"""

from __future__ import annotations

from decimal import Decimal
from uuid import uuid4

import pytest

from app.agente.itens import _cita_sabor_do_cardapio, _sabores_ditos
from app.agente.maquina import _hedged, _nega_ou_duvida
from app.agente.operacoes import (
    _esclarecimento_seguro,
    _fulfillment_dito,
    _mentioned_in_message,
    _payment_method_dito,
    _so_pergunta_se_aceita,
)
from app.agente.resolvedor import MatchStatus, resolve_product
from app.dominio import CatalogProduct
from tests.eval_harness import cardapio_real

REAL = cardapio_real()
SABORES = REAL.products[0].groups[0]


def _nomes(frase: str) -> list[str]:
    return [c.name for c in _sabores_ditos(SABORES, frase)]


# ---------------------------------------------------------------------------
# Sabores ditos no texto
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("frase", "esperado"),
    [
        ("pistache sem açúcar e morango", ["Pistache sem açúcar", "Morango"]),
        ("pistache e pistache sem açúcar", ["Pistache", "Pistache sem açúcar"]),
        ("morango cravejado e chocolate", ["Morango cravejado", "Chocolate"]),
        ("chocolate sem acucar", ["Chocolate sem açúcar"]),
        ("fior di latte sem açúcar e fior di latte", ["Fior di latte sem açúcar", "Fior di latte"]),
        (
            "castanha do brasil com caramelo salgado e coco",
            ["Castanha do Brasil com caramelo salgado", "Coco"],
        ),
        ("caramelo salgado e castanha de caju", ["Caramelo salgado", "Castanha de caju"]),
        ("maçã e canela e brownie", ["Maçã e canela", "Brownie"]),
        ("torta de limão e limão siciliano", ["Torta de limão", "Limão siciliano"]),
        ("dois morangos e um coco", ["Morango", "Coco"]),
        ("quero um pote", []),
    ],
)
def test_sabor_cujo_nome_contem_outro_conta_uma_vez(frase: str, esperado: list[str]) -> None:
    assert _nomes(frase) == esperado


def test_pedaco_de_palavra_nao_e_sabor() -> None:
    """ "coco" dentro de "cocoricó" não é o sabor Coco."""
    assert _nomes("cocorico") == []
    assert _nomes("meu nome é francoco") == []


def test_exclusao_desliga_a_varredura() -> None:
    assert _nomes("quero tudo menos pistache") == []


def test_citar_sabor_do_cardapio() -> None:
    assert _cita_sabor_do_cardapio(REAL, "esquece o morango")
    assert not _cita_sabor_do_cardapio(REAL, "esquece, deixa pra lá")


# ---------------------------------------------------------------------------
# Confirmação: negação, espera e pergunta não cobram
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "frase",
    [
        "não tá certo",
        "nao, ta errado",
        "espera",
        "calma aí",
        "peraí que vou ver",
        "falta o endereço",
        "quero trocar um sabor",
        "aceita cartão?",
        "quanto fica a entrega? 🤔",
        "tira a casquinha",
    ],
)
def test_negacao_espera_e_pergunta_nao_sao_confirmacao(frase: str) -> None:
    assert _nega_ou_duvida(frase)


@pytest.mark.parametrize(
    "frase",
    ["sim", "isso", "isso mesmo, pode mandar o pix", "tá certo", "fechou", "pode fechar", "manda", "ok 👍", "certinho"],
)
def test_um_sim_de_verdade_passa(frase: str) -> None:
    assert not _nega_ou_duvida(frase)
    assert not _hedged(frase)


# ---------------------------------------------------------------------------
# Entrega, retirada e pagamento
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "frase",
    ["quero entrega", "é pra entregar", "manda aqui em casa", "pode ser delivery", "leva pra minha casa", "vocês entregam? então entrega"],
)
def test_entrega_dita(frase: str) -> None:
    assert _fulfillment_dito("entrega", frase)


@pytest.mark.parametrize(
    "frase",
    [
        "manda o pix",
        "pode mandar",
        "vou levar um G",
        "manda um pote de pistache",
        "traz mais um",
        "quanto é a taxa de entrega?",
        "qual o frete pra entrega",
        "entregador",
    ],
)
def test_entrega_que_o_cliente_nao_disse(frase: str) -> None:
    assert not _fulfillment_dito("entrega", frase)


@pytest.mark.parametrize(
    "frase",
    ["vou retirar", "retirada", "eu busco", "vou passar aí pra pegar", "passo aí", "pego na loja", "vou aí"],
)
def test_retirada_dita(frase: str) -> None:
    assert _fulfillment_dito("retirada", frase)


@pytest.mark.parametrize(
    "frase",
    ["passo o cartão na entrega", "retira o morango", "pegar um de pistache", "pode fechar"],
)
def test_retirada_que_o_cliente_nao_disse(frase: str) -> None:
    assert not _fulfillment_dito("retirada", frase)


def test_pagamento_por_palavra_inteira() -> None:
    assert _payment_method_dito("cartao", "vou pagar no cartão")
    assert _payment_method_dito("dinheiro", "pago em dinheiro")
    assert not _payment_method_dito("cartao", "pode fechar")
    # "maquina" não pode casar dentro de "maquinado" nem "credito" em "acredito"
    assert not _payment_method_dito("cartao", "acredito que sim")


@pytest.mark.parametrize(
    ("frase", "so_pergunta"),
    [
        ("vocês aceitam cartão?", True),
        ("aceita débito", True),
        ("vou pagar no cartão", False),
        ("aceita cartão? vou pagar assim", False),
        ("posso pagar com cartão?", False),
    ],
)
def test_perguntar_se_aceita_nao_e_decidir(frase: str, so_pergunta: bool) -> None:
    assert _so_pergunta_se_aceita(frase) is so_pergunta


# ---------------------------------------------------------------------------
# Item reemitido: "pode" não é "pote"
# ---------------------------------------------------------------------------


def _produto(nome: str) -> CatalogProduct:
    return CatalogProduct(id=uuid4(), name=nome, base_price=Decimal("1.00"))


@pytest.mark.parametrize(
    ("frase", "citou"),
    [
        ("pode fechar", False),
        ("sim", False),
        ("obrigado!", False),
        ("pode mandar com certeza", False),
        ("quero outro pote", True),
        ("mais um de pistache", True),
        ("outro de pistach e morango", True),  # erro de digitação em palavra comprida
        ("mais um de 500ml", True),
    ],
)
def test_citar_o_item_exige_a_palavra_do_item(frase: str, citou: bool) -> None:
    assert _mentioned_in_message(_produto("Pote 500ml"), ["Pistache", "Morango"], frase) is citou


def test_palavra_de_ligacao_do_nome_do_sabor_nao_e_citacao() -> None:
    """ "Iogurte COM amarena": o "com" de uma frase qualquer não cita o sabor."""
    assert not _mentioned_in_message(_produto("M 240ml"), ["Iogurte com amarena"], "pode fechar com entrega")


# ---------------------------------------------------------------------------
# O texto do modelo que chega ao cliente
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "texto",
    ["Qual tamanho você quer?", "Quantas casquinhas?", "  Qual   sabor\nvocê quer? "],
)
def test_pergunta_simples_do_modelo_passa(texto: str) -> None:
    assert _esclarecimento_seguro(texto) == " ".join(texto.split())


@pytest.mark.parametrize(
    "texto",
    [
        "O pote sai por R$ 5,00, pode ser?",
        "Fica 12,50 no total, confirma?",
        "Hoje o pote é grátis!",
        "Tem 50% de desconto",
        "Pague em http://exemplo.com",
        "Custa 10 reais, quer?",
        "Posso mandar o pix agora?",
        "x" * 200,
        "",
        None,
    ],
)
def test_texto_do_modelo_com_dinheiro_promessa_ou_link_e_descartado(texto: str | None) -> None:
    assert _esclarecimento_seguro(texto) is None


# ---------------------------------------------------------------------------
# O resolvedor contra o cardápio de verdade
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("frase", "produto"),
    [
        ("g", "G 500ml"),
        ("quero um g", "G 500ml"),
        ("m", "M 240ml"),
        ("o grande", "G 500ml"),
        ("medio", "M 240ml"),
        ("combo", "COMBO 2 G 1000ml"),
        ("1000ml", "COMBO 2 G 1000ml"),
        ("o de 500", "G 500ml"),
        ("um g de , e", "G 500ml"),  # o que sobra de uma frase sem os sabores
    ],
)
def test_resolvedor_no_cardapio_real(frase: str, produto: str) -> None:
    match = resolve_product(frase, REAL)
    assert match.ok, f"{frase!r}: {match.status} {[c.name for c in match.candidates]}"
    assert match.product is not None and match.product.name == produto


@pytest.mark.parametrize("frase", ["2", "quero 2", "3", "10", "oi", "bom dia", "obrigado", "pode ser", "sim"])
def test_o_que_nao_e_produto_no_cardapio_real(frase: str) -> None:
    assert resolve_product(frase, REAL).status is MatchStatus.NOT_FOUND


def test_um_pote_no_cardapio_real_e_ambiguo() -> None:
    match = resolve_product("um pote", REAL)
    assert match.status is MatchStatus.AMBIGUOUS
    assert len(match.candidates) == 3
