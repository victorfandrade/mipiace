# Mi Piace — pedidos pelo WhatsApp com agente de IA

O cliente escreve no WhatsApp como escreveria para uma pessoa: "boa noite, queria
um pote de 500 de pistache e morango, entrega na Rua das Flores 123". O agente
entende, monta o pedido, calcula o total e cobra por Pix. O lojista acompanha
tudo por um painel web.

Feito para uma gelateria de verdade, com a identidade da loja em configuração, e
não no código.

> **In English:** a WhatsApp ordering agent for a gelato shop. An LLM turns free
> text and voice notes into structured operations; a FastAPI backend validates
> them against the real catalogue, prices the order and charges through Pix
> (Mercado Pago). A React dashboard runs the kitchen queue, menu, conversations
> and metrics. It runs locally with no API keys (`FAKE_MODE=true`).

**Situação:** desenvolvimento encerrado em novembro de 2026. O repositório fica
como portfólio e não recebe manutenção.

![Quadro de produção: pedidos em preparo, em entrega e finalizados](docs/imagens/producao.png)

| Cardápio | Dashboard |
|---|---|
| ![Tela de produtos e sabores](docs/imagens/produtos.png) | ![Dashboard de vendas](docs/imagens/dashboard.png) |

*Telas com dados fictícios.*

## A ideia central

A IA decide **o que o cliente quis dizer**. Ela não decide produto, preço, taxa
nem cobrança: isso é código, conferido contra o catálogo.

```mermaid
flowchart LR
    C[Cliente no WhatsApp] --> E[Evolution API]
    E -->|webhook| A[FastAPI]
    A --> L[LLM: mensagem vira operações]
    L --> V[Backend valida no catálogo e calcula]
    V --> DB[(Postgres)]
    V --> P[Mercado Pago: Pix]
    V -->|resposta| E
    DB --> R[Painel React]
```

Algumas decisões que saíram disso:

- **Só se cobra a partir de um resumo confirmado.** "Pode ser", "não tá certo" ou
  uma pergunta não geram Pix.
- **O carrinho é reconferido a cada turno.** Sabor esgotado sai, preço alterado é
  atualizado, e a confirmação antiga perde a validade.
- **Mensagem picada vira um turno só.** O sistema junta os balões seguidos e trava
  por telefone, para duas mensagens não disputarem o mesmo carrinho.
- **Se a LLM falha, o cliente não fica no vácuo.** Timeout ou resposta inválida
  viram um pedido de esclarecimento e, na terceira vez, a oferta de um atendente.

O raciocínio completo está em **[PROJECT.md](PROJECT.md)**.

## Tecnologias

| Parte | O que usa |
|---|---|
| Backend | Python, FastAPI, SQLAlchemy assíncrono, Postgres |
| Agente | OpenAI (tool calling e transcrição de áudio), máquina de estados própria |
| Painel | React, TypeScript, Vite, Tailwind, React Query |
| Integrações | Evolution API (WhatsApp), Mercado Pago (Pix) |
| Infra | Docker Compose, Easypanel numa VPS |

## Como rodar

Não precisa de nenhuma chave: com `FAKE_MODE=true`, a LLM e o Mercado Pago são
trocados por versões falsas.

```bash
cp back/.env.example back/.env
docker compose up --build
```

O painel abre em <http://localhost:8080> e a documentação da API em
<http://localhost:8000/docs>. O banco nasce só com o cardápio, sem pedidos.

Com tudo de pé, dá para conversar com o agente pelo terminal, sem WhatsApp:

```bash
docker compose exec backend python -m app.main
```

## Testes

```bash
cd back  && ruff check . && pytest
cd front && npm ci && npm run typecheck && npm run lint && npm test
```

São 595 testes no backend e 44 no painel. Há também 94 casos de avaliação do
agente contra o modelo real (`FAKE_MODE=false pytest -m eval`), que gastam token
e ficam fora da suíte normal. A última versão desses casos não chegou a ser
rodada contra o modelo.

## Limitações conhecidas

- Não há conciliação de Pix: se o webhook do Mercado Pago se perder, o pedido pago
  não é confirmado sozinho.
- A mensagem sai antes do commit no banco, e uma falha de envio não é reenviada.
- Imagens (como o comprovante) e figurinhas são ignoradas sem aviso ao cliente.
- O WhatsApp usa um gateway não oficial, com risco de bloqueio do número.

## Mais

- **[PROJECT.md](PROJECT.md)**: arquitetura, arquivo por arquivo
- **[DEPLOY.md](DEPLOY.md)**: como foi colocado no ar

Desenvolvido por [Victor Andrade](https://github.com/vfandrad), com o Claude Code
como apoio; os commits registram a coautoria.
