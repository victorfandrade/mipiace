# O projeto, do começo

Este arquivo é para quem abre o repositório pela primeira vez. Ele explica o
que o sistema faz, como as partes se encaixam e onde mexer para cada tipo de
mudança. Não pressupõe que você conheça FastAPI, React ou agentes de IA — só
que saiba programar um pouco.

Os outros dois documentos da raiz têm papéis diferentes: o `README.md` é a porta
de entrada curta, e o `DEPLOY.md` é o manual de colocar no ar. Este aqui é o que
explica **por quê**.

---

## 1. O que o sistema faz

Uma gelateria (ou açaiteria, ou doceria — ver §13) atende os clientes pelo
**WhatsApp**. O cliente manda mensagem como manda para qualquer pessoa: "boa
noite, queria um pote de 500 de pistache e morango, entrega na Rua das Flores
123". Um agente de IA entende, monta o pedido, calcula o valor, manda o Pix e
avisa quando o pagamento cai.

Do outro lado existe um **painel** onde o lojista:

- **Produção** — acompanha os pedidos num quadro (Kanban) e arrasta conforme
  vão saindo;
- **Produtos** — edita o cardápio, que é o que mais muda: os sabores do dia;
- **Conversas** — lê os atendimentos e assume a conversa quando quiser;
- **Dashboard** — vê números do que vendeu.

**O que o sistema NÃO é:** não é um PDV, não é uma loja online, não tem
carrinho clicável. O canal é a conversa. O painel existe para o lojista, não
para o cliente.

---

## 2. Arquitetura, em uma tela

```
    WhatsApp
       │
       ▼
  Evolution API  (gateway não-oficial; um QR code pareia o número da loja)
       │  webhook
       ▼
  ┌─────────────────────────── BACKEND (FastAPI) ────────────────────────────┐
  │                                                                          │
  │   api.py       ──►  submit()  ──►  handle_inbound()                      │
  │   (valida e         (junta os       (orquestra o turno)                  │
  │    responde 200)     balões)             │                               │
  │                                          ▼                               │
  │                              ┌────────────────────────┐                  │
  │                              │  OpenAILLMClient       │  A IA lê a       │
  │                              │  "o que ele quis?"     │  mensagem e      │
  │                              └───────────┬────────────┘  devolve         │
  │                                          │               OPERAÇÕES       │
  │                                          ▼                               │
  │                              ┌────────────────────────┐                  │
  │                              │  apply()               │  O código        │
  │                              │  valida e aplica       │  confere contra  │
  │                              │  contra o CATÁLOGO     │  o que existe    │
  │                              └───────────┬────────────┘                  │
  │                                          ▼                               │
  │                              ┌────────────────────────┐                  │
  │                              │  run() / _next_step()  │  O que o bot     │
  │                              │  conduz o turno        │  fala agora      │
  │                              └───────────┬────────────┘                  │
  │                                          ▼                               │
  │                         textos.py (o texto)  ──► WhatsApp               │
  │                                                                          │
  │   Postgres  ◄── conversas, pedidos, catálogo, pagamentos                 │
  └──────────────────────────────────────────────────────────────────────────┘
       ▲
       │  HTTP + X-API-Key
  FRONTEND (React) — Produção, Produtos, Conversas, Dashboard
```

Os nomes dentro do quadro (menos `api.py` e `textos.py`) são funções e
classes do pacote `back/app/agente/`, um módulo por etapa (a lista está na §4).

**A frase que governa o projeto inteiro:**

> A IA tem liberdade total para interpretar linguagem natural e decidir **qual
> operação** o cliente quer. Ela nunca tem autoridade para inventar produto,
> preço, taxa ou disponibilidade, nem para cobrar. Ela traduz; o backend valida
> contra o catálogo real e aplica.

Tudo que parece estranho no código costuma ser consequência disso.

---

## 3. Estrutura de pastas

```
back/                  o backend (Python, FastAPI)
  app/
    agente/            o agente de WhatsApp — o coração do produto (17 módulos)
    textos.py          TUDO que o cliente lê no WhatsApp
    api.py             as rotas HTTP que o painel consome
    esquemas.py        o contrato de dados entre backend e painel
    servicos.py        o que fala com o banco e com o Mercado Pago
    banco.py           as tabelas, a conexão e a criação inicial
    dominio.py         carrinho, cardápio e enums — objetos puros
    configuracao.py    configuração, log e a chave de API
    main.py            monta o app; no fim, a conversa pelo terminal
  db/                  schema.sql, seed.sql e as migrações
  tests/               a suíte inteira, incluindo os evals do agente
front/                 o painel (React + Vite + TypeScript)
  src/
    pagina-*.tsx       uma por tela, com os componentes dela dentro
    ui.tsx             as pecinhas de interface (shadcn)
    comuns.tsx         moldura, cabeçalho, estados de carregando/erro
    dados.ts           os hooks que buscam e gravam (react-query)
    api.ts             o único lugar que faz fetch
    formato.ts         dinheiro, data, status, conversões
    tipos.ts           os tipos que espelham o backend
supabase/              um .sql que a imagem do Postgres espera no boot
```

Três convenções que ajudam a se achar:

- **A seta aponta para um lado só.** `agente/` e `api.py` chamam
  `servicos.py`; `servicos.py` não chama nenhum dos dois. Abaixo de todos,
  `dominio.py` e `configuracao.py` não chamam ninguém.
- **As rotas não tocam no SQLAlchemy.** Elas chamam `servicos.py` e são elas
  que decidem a transação (`await session.commit()`).
- **Nomes em português, menos onde é contrato.** Ficaram em inglês os nomes
  que algo de fora lê: colunas do banco, campos do JSON da API, variáveis de
  ambiente e os campos que a LLM preenche. Traduzir esses quebraria o banco,
  o painel, o deploy ou o comportamento do modelo.

---

## 4. Arquivo por arquivo

### `back/app/` — oito arquivos e o pacote do agente

| Arquivo | Linhas | O que tem dentro |
|---|---|---|
| `agente/` | ~6.200 | O agente inteiro, em 17 módulos — a tabela logo abaixo. Quem chama de fora usa só o que o `__init__.py` exporta: `handle_inbound`, `handle_outbound_echo`, `notify_payment_approved`. |
| `textos.py` | ~850 | Toda frase que o cliente lê. Funções puras: entra dado, sai texto. **É o arquivo que se abre para mudar o que o bot fala** — nenhuma lógica mora aqui. |
| `api.py` | ~930 | As 39 rotas HTTP e as dependências delas. Sete routers com nome próprio (`rotas_produtos`, `rotas_pedidos`, `rotas_saude`…), que o `main.py` liga. |
| `esquemas.py` | ~530 | Os schemas Pydantic de entrada e saída. **Os nomes dos campos aqui são as chaves do JSON** que o painel lê. Ficam separados das rotas porque os serviços também os montam. |
| `servicos.py` | ~1.860 | Catálogo, pedidos, pagamentos, clientes, conversas, métricas, preços e o provedor de Pix — nessa ordem, que é a ordem das dependências. |
| `banco.py` | ~720 | As 14 tabelas (SQLAlchemy), a conexão e o `init_db`. **O nome do atributo é o nome da coluna**: não há nome explícito em `mapped_column`. |
| `dominio.py` | ~280 | Carrinho, cardápio e enums. Não importa nada do projeto — dá para usar num teste sem banco. A conta do pedido mora aqui, e é uma só. |
| `configuracao.py` | ~285 | `Settings` (todo segredo vem do ambiente), o log e a checagem da chave de API. Os nomes dos campos viram as variáveis de ambiente. |
| `main.py` | ~315 | Monta o FastAPI, o CORS, os cabeçalhos de segurança e o tratamento de erro; liga os sete routers. No fim, a conversa pelo terminal (`python -m app.main`). |

### `back/app/agente/` — dezessete módulos

Estão na ordem das dependências: cada módulo só importa dos que vêm antes dele
na tabela. Para mexer numa função, abra o módulo dela — não é preciso ler o
pacote inteiro.

| Módulo | Linhas | O que tem dentro |
|---|---|---|
| `plano.py` | ~155 | `Action`, `Operation`, `AgentPlan`: tudo que a LLM pode devolver. |
| `estados.py` | ~95 | Os estados da conversa, a tabela de transições e `advance`, a única porta de mudança de estado. |
| `resolvedor.py` | ~275 | Casa a fala do cliente com o cardápio (`resolve_product`, `resolve_complement`). |
| `faq.py` | ~295 | Responde preço, sabores, pagamento, taxa, prazo, horário e endereço com dado do catálogo ou da configuração. |
| `ritmo.py` | ~100 | O tempo de "digitando..." e o teto de mensagens por minuto (`throttle`). |
| `prompt.py` | ~430 | As instruções da LLM e o schema da ferramenta. **É o arquivo que se abre para mudar o que o modelo é instruído a fazer.** |
| `llm.py` | ~580 | O contrato `LLMClient`, o cliente da OpenAI e o `FakeLLMClient` (sem rede, por palavras-chave). |
| `canais.py` | ~410 | Trava de contatos, `InboundMessage`, `EvolutionAdapter` (WhatsApp de verdade) e `ConsoleAdapter` (memória). |
| `audio.py` | ~165 | Baixa e transcreve a nota de voz. |
| `agrupador.py` | ~150 | Junta os balões seguidos (`submit`) e mantém o cadeado por telefone. |
| `sessao.py` | ~460 | `ConversationSession`, leitura e gravação da conversa, o log de mensagens. |
| `fechamento.py` | ~265 | `AgentDeps`, endereço, forma de entrega e pagamento, e `place_order` — o único lugar que cria pedido e Pix. |
| `itens.py` | ~640 | O `Turno`, em qual item cada operação mexe (`_target`), sabores, e as âncoras que exigem um sinal na fala do cliente. |
| `humano.py` | ~130 | Entrar e sair do atendimento humano; cancelar a conversa junto com o pedido. |
| `operacoes.py` | ~780 | `apply`: o que cada `Action` faz com o pedido. |
| `maquina.py` | ~900 | `run`: um turno do começo ao fim, as travas de confirmação e a escada de "não entendi". |
| `orquestracao.py` | ~435 | `handle_inbound` e os outros pontos de entrada; o lembrete de Pix pendente. |

Os testes importam cada nome do módulo onde ele mora, e os `monkeypatch`
apontam para o módulo que USA a função (quase sempre `orquestracao`) — trocar
no `__init__` do pacote não tem efeito nenhum.

### `front/src/` — quatorze arquivos

| Arquivo | Linhas | O que tem dentro |
|---|---|---|
| `pagina-produtos.tsx` | ~1.560 | A tela de Produtos e os nove diálogos e cartões dela. É a única tela que grava dados: o CRUD do cardápio, que muda todo dia. |
| `pagina-dashboard.tsx` | ~555 | Os números do dia e os gráficos. Só leitura. |
| `pagina-conversas.tsx` | ~400 | O histórico das conversas e o botão que chama um atendente humano. |
| `pagina-producao.tsx` | ~850 | O Kanban dos pedidos, o alerta de pedido pago depois de cancelado e o lançamento manual. |
| `ui.tsx` | ~694 | Botão, card, diálogo, tabela… vieram do shadcn/ui e quase nunca mudam. |
| `comuns.tsx` | ~419 | Moldura da página, cabeçalho com as abas, estados de carregando/erro/vazio, botão de recarregar e a lista que se arrasta. |
| `dados.ts` | ~560 | Os hooks de react-query. As telas não chamam a API direto: chamam um hook daqui. |
| `api.ts` | ~390 | O único lugar do painel que faz `fetch`. Põe a chave no header e traduz erro em mensagem legível. |
| `formato.ts` | ~310 | Dinheiro, data, telefone, rótulos e cores de status, e o que converte a resposta da API. |
| `tipos.ts` | ~330 | Os tipos que espelham `back/app/esquemas.py`, campo por campo. |
| `App.tsx` | ~55 | As rotas do painel e a página 404. |
| `main.tsx` | 8 | O ponto de entrada. |
| `api.test.ts`, `formato.test.ts`, `pagina-producao.test.tsx` | ~440 | Os 44 testes do painel. |

---

## 5. O agente de IA

### Como uma mensagem vira um pedido

**1. Chega.** A Evolution API chama `POST /webhooks/evolution`. A rota valida o
token, descarta o que não é conversa individual e responde `200` na hora —
webhook lento é reentregue, e reentrega vira pedido duplicado.

**2. Espera o cliente parar de digitar.** Quem pede pelo WhatsApp escreve
picado: "quero um pote" / "G" / "de pistache". o agrupador de balões (`submit`, em `agente/agrupador.py`) segura por
`WA_DEBOUNCE_SECONDS` e junta tudo num texto só. Um cadeado por telefone (no
mesmo módulo) garante que o turno de UM cliente nunca rode duas vezes ao mesmo
tempo — sem isso, uma mensagem que chega enquanto o turno anterior ainda está
salvando o estado dispararia um segundo `handle_inbound` sobre a mesma
conversa, e um dos dois apagaria o que o outro escreveu.

**2b. Nota de voz também vira texto.** Se a mensagem é um áudio
(`audioMessage`), o agente baixa o conteúdo pela Evolution API
(`getBase64FromMediaMessage`) e transcreve com a OpenAI antes de seguir — daí
em diante é um turno normal, como se o cliente tivesse escrito. Áudio longo
demais (`AUDIO_MAX_SECONDS`) ou que não deu para transcrever (Evolution fora
do ar, sem chave da OpenAI) não conta como "não entendi": o bot avisa que não
conseguiu ouvir e pede para o cliente escrever, sem gastar uma chamada de IA
nem consumir o contador de reparo progressivo.

**3. Já vimos essa mensagem?** `session.already_seen()` consulta o id da
mensagem no provedor. Se já foi atendida, o turno para aqui.

**4. Monta o contexto.** O agente carrega a conversa, o cardápio do dia e
escreve a **situação**: o que está no carrinho (numerado como o cliente vê), o
que falta escolher, se há um resumo aguardando confirmação. É a situação que
permite resolver "esse mesmo", "o segundo" e "tira o médio".

**5. A IA traduz.** `OpenAILLMClient` chama a OpenAI obrigando um *tool call*. A
resposta é um `AgentPlan`: uma lista de operações. Uma mensagem pode ter várias
— "tira o primeiro, põe um grande de chocolate e quero entrega" são três.

**6. O código valida e aplica.** `apply()` pega cada operação e confere
contra o catálogo: o produto existe? está disponível? o nome é ambíguo? Só
então mexe no pedido.

**7. O turno decide a resposta.** `_next_step()` olha onde o pedido está e faz
**uma** pergunta — a do ponto em que ele parou.

**8. Sai.** `textos.py` escreve o texto; o ritmo de envio segura a entrega para o
bot não responder em 200 ms nem disparar três mensagens no mesmo segundo.

### Como ele evita os erros que custam caro

| Risco | Como o sistema barra |
|---|---|
| **Corrigir criar item novo** (o cliente paga duas vezes) | `UPDATE_ITEM`/`REMOVE_ITEM`/`REPLACE_ITEM` são operações distintas de `ADD_ITEM`, e o executor as aplica no item existente. É o teste `trocar_sabor` no eval. |
| **A IA inventar produto ou sabor** | `agente/resolvedor.py` e `CatalogSnapshot.product_by_name()`: o que não casa com o catálogo é descartado, e o bot repergunta. |
| **A IA decidir preço** | Ela não vê preço nenhum na saída. A conta é `Cart` em `dominio.py`, sempre. |
| **Cobrar sem confirmação** | O Pix só sai de `CONFIRMANDO_PEDIDO`, e só depois de o cliente ver o resumo. Resposta morna ("pode ser"), negação ("não tá certo"), espera e pergunta não cobram: o bot diz que não fechou e pergunta de novo. |
| **Sabor repetido no mesmo item** | `apply_flavors` recusa o id que já está lá. |
| **Pergunta derrubar o pedido** | `ANSWER_QUESTION` não mexe no carrinho; no fim do turno o bot devolve o cliente ao ponto em que estava. |
| **Mensagem entregue duas vezes** | Índice único em `conversation_messages.provider_message_id`. |
| **A IA inventar o endereço** | `_disse_isso()`: um campo de endereço só entra se aparecer na mensagem do cliente. É o único dado do pedido **sem catálogo** para contradizer o modelo — e ele já preencheu um bairro inventado a partir de um "sim". |
| **"pode fechar" repetir o pedido** | O histórico é contexto, não tarefa: a regra 11 do prompt proíbe reemitir `add_item` do que já está na situação. Um cliente chegou a pagar em dobro por isso. |
| **Cobrar o que já acabou** | `revalidar_carrinho()`: a cada turno o carrinho é conferido contra o cardápio do momento. Sabor esgotado ou produto apagado sai, preço mudado é atualizado — e o resumo que estava na tela perde a validade, então o "sim" daquela mensagem não cobra. |
| **Ficar mudo** | Nenhum caminho devolve lista vazia: há fallback progressivo e, em atendimento humano, o bot continua ouvindo. |

### Quando a IA falha

`OpenAILLMClient` **nunca levanta exceção**: timeout, rate limit, chave errada ou
resposta sem tool call viram um plano vazio. O executor então cai no fallback de
`_fallback()`, que é progressivo: primeiro reformula, depois reformula de outro
jeito, e só na terceira oferece chamar uma pessoa. Nunca joga o cardápio inteiro
na cara do cliente.

### Atendimento humano

Pedir atendente **não desliga o bot**. Em handoff ele para de conduzir o pedido,
mas continua ouvindo: avisa uma vez que está aguardando, aceita cancelamento e
volta a atender assim que o cliente mostrar que quer seguir — qualquer operação
de pedido já basta. Se ninguém da loja responder em `HANDOFF_RETURN_MINUTES`, o
bot reassume, porque escalar para humano só ajuda se houver humano.

---

## 6. A máquina de estados

São seis estados, e cada um carrega uma **garantia** — não uma etapa da
conversa:

```
CONVERSANDO ──► CONFIRMANDO_PEDIDO ──► AGUARDANDO_PAGAMENTO ──► CONCLUIDO
     │                  │                       │
     └──────────► ATENDIMENTO_HUMANO            └──► CANCELADO
```

| Estado | O que ele garante |
|---|---|
| `CONVERSANDO` | Montando o pedido. **O diálogo inteiro acontece aqui.** |
| `CONFIRMANDO_PEDIDO` | O cliente viu o resumo com o total. É o único lugar de onde se pode cobrar. |
| `AGUARDANDO_PAGAMENTO` | Pix emitido. Só o webhook do provedor tira daqui. |
| `CONCLUIDO` / `CANCELADO` | Fim de ciclo. Mensagem nova recomeça limpo. |
| `ATENDIMENTO_HUMANO` | O bot não conduz o pedido. |

**Por que tão poucos.** Eram dez, um por etapa do diálogo (saudação, escolhendo
produto, personalizando item, revisando carrinho, coletando endereço). Na
prática a etapa já está nos dados — tem item incompleto? falta endereço? — e ter
as duas coisas fazia o agente brigar consigo mesmo: o cliente falava de sabor
num estado que só aceitava produto e ouvia "não entendi".

Nenhum estado significa "esperando o cliente escrever a palavra X". Se você se
pegar querendo criar um `AGUARDANDO_SIM`, o desenho está sendo desfeito.

---

## 7. O banco

Quatorze tabelas, mais a `schema_migrations` de controle. As que importam:

```
products ──┐
           ├─< product_groups >── complement_groups ──< complements
           │   (a regra de escolha       (a lista            │
           │    DESTE produto)            compartilhada)     │
           │                                                 ▼
           │                                    complement_categories
customers ──< addresses
          └──< orders ──< order_items ──< order_item_complements
                    └──< payments
conversations ──< conversation_messages
webhook_events
```

**O ponto não óbvio: o grupo de complementos é compartilhado.** Uma lista
"Sabores" com 31 itens serve ao pote de 240 ml, ao de 500 ml e ao combo; o que
muda por produto é **quantos** o cliente escolhe, e isso mora em
`product_groups`. É o modelo do Anota Aí e do iFood.

Antes cada produto tinha o seu grupo, então os 31 sabores viravam 93 linhas.
Marcar "pistache acabou" — que é *a* tarefa diária do painel — custava três
cliques, e os três podiam divergir: quem pedia o pote médio via pistache, quem
pedia o grande não via. Se você for mexer no catálogo, é a primeira coisa a
entender.

Outros detalhes que evitam surpresa:

- **`back/db/schema.sql` é a fonte da verdade**, não `banco.py`. Não existe
  `create_all()` e não há Alembic: mudança de schema vira um arquivo em
  `back/db/migrations/`, aplicado à mão e anotado no `DEPLOY.md`.
- `order_items` e `order_item_complements` guardam **snapshot** do nome e do
  preço. Renomear um sabor não reescreve o histórico de vendas.
- `conversations.cart` é JSONB: o carrinho em construção vive ali até virar
  pedido.
- **Cartão/dinheiro vira pago ao finalizar.** Esses pedidos nascem
  `pendente` (quem cobra é o motoboy ou o balcão) e o Kanban, ao mover para
  *Finalizado*, marca como `pago`. É isso que os faz entrar no dashboard, que
  só conta venda paga. Pix pendente nunca é quitado assim: esse só o
  provedor confirma.
- **Cancelar invalida o Pix.** `update_order_status` cancela no Mercado Pago a
  cobrança pendente do pedido. Se mesmo assim chegar um pagamento (os dois se
  cruzaram), o pedido continua cancelado, fica `pago`, o cliente não recebe
  "confirmado" e o Kanban mostra um alerta no topo para a loja produzir ou
  estornar.
- **As métricas usam o dia da loja** (`STORE_TIMEZONE`, padrão
  `America/Sao_Paulo`), não o do banco, que roda em UTC. A view
  `vw_daily_sales` continua no schema, mas o dashboard não a usa mais.
- `webhook_events` tem `UNIQUE (source, external_id)` — é ela que impede o
  mesmo aviso de pagamento de ser processado duas vezes.

---

## 8. Serviços externos

| Serviço | Para quê | Sem ele |
|---|---|---|
| **Evolution API** | Mandar e receber WhatsApp, e baixar o conteúdo de uma nota de voz recebida. Gateway self-hosted; pareia por QR code, não exige conta comercial aprovada. | Com `FAKE_MODE=true` as mensagens vão para um canal em memória. |
| **OpenAI** | Traduzir a mensagem em operações, e transcrever nota de voz do cliente. | Com `FAKE_MODE=true` entra o `FakeLLMClient`; a transcrição usa `FakeAudioTranscriber`, que só decodifica os bytes recebidos como texto (não reconhece voz de verdade). |
| **Mercado Pago** | Emitir o Pix e avisar quando cai. | Com `FAKE_MODE=true` entra o `FakePaymentProvider`. |

**Com `FAKE_MODE=true` o sistema inteiro roda sem uma única chave.** É assim
que se desenvolve aqui.

Duas notas de produção:

- A Evolution **não assina** o corpo do webhook; a validação é um token na query
  string (`EVOLUTION_WEBHOOK_TOKEN`). Em produção, sem token configurado, o
  webhook é recusado.
- O Mercado Pago assina (`MP_WEBHOOK_SECRET`), mas o segredo é opcional na
  conta. Sem ele a validação é pulada — configure.
- O corpo do webhook de pagamento **nunca** é a fonte da verdade: ele diz qual
  pagamento mudou, e o sistema consulta a API do provedor para saber o status.

---

## 9. O caminho de uma mensagem

```
"queria um pote de 500 de pistache e morango, entrega rua das flores 123"
   │
   ├─ POST /webhooks/evolution ......... valida o token, responde 200
   ├─ inbox.submit() .................... espera 3s por mais balões
   ├─ already_seen(id)? ................. não; segue
   ├─ load_or_create(telefone) .......... a conversa, do banco
   ├─ get_catalog_snapshot() ............ o cardápio de hoje
   ├─ describe_situation() .............. "Pedido vazio — nada escolhido."
   ├─ OpenAI ............................ 3 operações:
   │       add_item(Pote 500ml, [Pistache, Morango])
   │       set_fulfillment(entrega)
   │       update_address(Rua das Flores, 123)
   ├─ apply() × 3 ....................... confere no catálogo e aplica
   ├─ _next_step() ...................... "falta o bairro"
   ├─ save_session() + log_message() .... grava estado e auditoria
   └─ Evolution sendText ................ com "digitando..." proporcional
```

---

## 10. Como executar

**Com Docker (o caminho normal):**

```bash
cp back/.env.example back/.env      # já vem pronto para rodar sem chave
docker compose up -d
```

- painel: <http://localhost:8080>
- API: <http://localhost:8000/docs>
- banco: `localhost:5432`

O `schema.sql` e o `seed.sql` são aplicados no primeiro boot.

**Sem Docker:**

```bash
cd back
pip install -r requirements.txt
python -m app.banco --seed
uvicorn app.main:app --reload

cd ../front
npm install
npm run dev
```

**Conversar com o agente sem WhatsApp:**

```bash
cd back && python -m app.main
```

---

## 11. Como testar

```bash
cd back
ruff check .        # lint
pytest              # a suíte inteira

cd ../front
npm run typecheck   # tsc --noEmit
npm run lint
npm test
npm run build
```

**Os evals do agente** merecem parágrafo próprio, porque são a parte que
responde "o agente entende linguagem natural — e o pedido sai certo?".

Cada caso é uma conversa com o resultado que ela tem de produzir. São três
arquivos:

- `tests/eval_cases.py` — os casos: o que o cliente digita, o plano que a IA
  deveria devolver, e o que tem de ser verdade sobre o pedido no fim.
- `tests/eval_harness.py` — o juiz. Roda a conversa pelo executor de verdade
  e julga o **resultado**: o pedido ficou como o cliente quis? cobrou só quando
  o caso diz que devia? o plano citou produto ou sabor que não existe? Tem dois
  cardápios: um pequeno de teste e o **real**, lido de `db/seed.sql`.
- `tests/test_agent_eval.py` e `test_agent_eval_live.py` — quem executa.

A mesma lista roda de três jeitos, sempre com o mesmo juiz:

| Modo | Quando | O que prova |
|---|---|---|
| **referência** | sempre, offline | o plano que o modelo DEVERIA devolver produz o pedido certo |
| **armadilhas** | sempre, offline | um plano ERRADO que o modelo já devolveu não muda o resultado — as travas do executor seguram |
| **ao vivo** | sob demanda | o modelo de verdade produz o pedido certo. É o único que mede o prompt |

```bash
cd back && FAKE_MODE=false pytest -m eval          # todos os casos, uma vez
EVAL_REPETICOES=5 EVAL_MINIMO=0.8 pytest -m eval   # 5 vezes cada, aprova com 80%
EVAL_CASOS=real_,confirmar pytest -m eval          # só os ids que contêm esses trechos
```

O ao vivo gasta token e por isso fica fora da execução padrão
(`addopts = -m 'not eval'`). No fim ele grava `back/.eval/ultimo.json` com o
modelo, o acerto por caso e os tokens: **rode e guarde o resultado antes e
depois de trocar de modelo ou mexer no prompt** — é a única forma de saber se a
mudança melhorou ou piorou.

Falha no eval ao vivo **em geral não é bug de código, é o prompt**: o conserto
costuma ser ajustar `agente/prompt.py` e rodar de novo. Mas se o modelo insiste
num plano errado que causa dano (cobra, apaga, inventa), não dependa do prompt:
o plano vira uma `armadilha` do caso e a trava vai para o executor, onde vale
sempre. As tabelas de frases dessas travas estão em `tests/test_agent_travas.py`.

Uma nota sobre a suíte: os testes do executor escrevem o plano da IA à mão, de
propósito — o que está sob teste ali é o executor. É por isso que os evals
existem separados.

---

## 12. Como adicionar uma funcionalidade

| O que você quer | Onde mexer |
|---|---|
| Uma resposta nova do bot | `textos.py` (só texto) |
| Uma operação nova do pedido | em `agente/`: a `Action` em `plano.py`, a descrição dela em `prompt.py`, e o que ela faz em `operacoes.py` — **e um caso em `tests/eval_cases.py`** |
| Responder uma pergunta nova | `agente/faq.py` e o tópico em `QUESTION_TOPICS` (`agente/plano.py`) |
| Um campo novo no produto | `db/schema.sql` + migração, `banco.py`, `esquemas.py`, a seção de catálogo de `servicos.py` e a tela |
| Uma configuração nova | `configuracao.py` **e** `back/.env.example` (há um teste que exige os dois) |
| Uma tela nova | um `front/src/pagina-*.tsx`, usando `Page`/`PageTitle` de `comuns.tsx`, e a rota em `App.tsx` |
| Um endpoint novo | `back/app/api.py`, o schema em `esquemas.py`, e a função em `front/src/api.ts` |

Três regras da casa:

1. **Nenhuma classe do Tailwind pode ser montada por concatenação.** O scanner
   não enxerga string montada em tempo de execução e a classe não vai para o
   CSS. Já aconteceu, e o Kanban ficou sem cor em produção — ver o comentário
   no topo de `front/src/formato.ts`.
2. **Nenhum nome de loja no código.** Ver §13.
3. **Não rode formatador automático** (`ruff format`, `prettier`). O código é
   formatado à mão, com comentários alinhados em coluna, e o formatador desfaz
   isso em dezenas de arquivos sem ganho.

---

## 13. Como atender uma segunda empresa

O sistema é uma plataforma para casas do mesmo nicho — gelateria, açaiteria,
doceria, cafeteria. A Mi Piace é o primeiro caso de uso, não o produto.

**O desenho é um deploy por loja.** Não há `tenant_id` nem tabela de
configuração: uma instância por cliente é mais simples de operar e de entender
do que multi-tenancy, no tamanho deste produto.

Para subir a segunda casa:

**1. A identidade vai no `.env`** (a lista completa está em
`back/.env.example`):

```bash
STORE_NAME=Açaí do Bairro
STORE_EMOJI=🍧
STORE_SEGMENT=açaiteria      # entra no prompt para situar o modelo
STORE_CITY=PORTO VELHO       # o BR Code do Pix carrega este campo
STORE_HOURS=Seg a sáb, 14h às 22h
STORE_ADDRESS=Rua das Palmeiras, 45 — Centro
STORE_DELIVERY_AREA=Centro e Jardim América
STORE_DELIVERY_ESTIMATE=40 a 60 minutos
DELIVERY_FEE=7.00
STORE_TIMEZONE=America/Sao_Paulo   # o "hoje" e as horas do dashboard
```

No painel, o equivalente são `VITE_STORE_NAME` e `VITE_STORE_LOGO_URL` (ver
`front/.env.example`). Eles entram no bundle no **build**.

**2. O cardápio é cadastrado pela tela de Produtos.** Nada de `seed.sql`: o
`back/db/seed.sql` é o cardápio da Mi Piace e só. Crie os produtos, crie um
grupo de opções e reaproveite esse grupo nos produtos que compartilham a mesma
lista — é o que faz "acabou" valer para o cardápio inteiro de uma vez.

**3. As taxonomias também são dado**, não constante: "Sem lactose" numa
gelateria, "Vegetariano" numa hamburgueria. Cadastre em *Categorias de item*.

**4. Os defaults são os da Mi Piace, e isso é proposital.** O que a
generalização trouxe é a OPÇÃO de trocar, não a obrigação de configurar: sem
`.env`, o sistema continua sendo o da casa que ele atende hoje. Deixar os
defaults genéricos foi tentado e deu errado — um deploy sem as variáveis
subiu se apresentando como "Nossa Loja", e configuração esquecida virou perda
de identidade. Trocar a loja é sobrescrever; não é preencher do zero.

**5. O que sobra de específico:** a paleta de cores do painel
(`front/src/index.css`, num bloco de tokens no topo) e o logo em
`front/public/`. Os quatro `STORE_HOURS`/`ADDRESS`/`DELIVERY_*` seguem vazios
por padrão: sem eles o agente **admite que não sabe** em vez de inventar — um
horário inventado numa loja fechada é pior do que "não tenho certeza".

Se você se pegar escrevendo o nome de um cliente dentro de um `.py` ou `.tsx`,
pare: é sinal de que falta um campo de configuração. Há um teste que verifica
isso (`tests/test_config.py::test_a_loja_nao_esta_escrita_no_codigo`).
