# Esteira de acessos da Nimbus

Um pedido do RH em texto livre vira exatamente os acessos que a política prevê, criados uma única vez, com aprovação do gestor para o que é sensível. Feito com **Google ADK 2.15.1** (versão fixada no [`pyproject.toml`](pyproject.toml)) e Gemini.

> O modelo lê o pedido, a política decide o acesso e o código garante que ele aconteça uma vez só.

## Arquitetura

```
POST /pedidos ──► FastAPI (esteira/api.py) ──► Runner do ADK ──► Workflow "esteira_acessos"
                         │                         │
                         │                         ├── sessão em SQLite (var/esteira-sessoes.db)
                         │                         └── AuditoriaPlugin (esteira/plugin.py)
                         └── pedidos + trilha em SQLite (var/esteira-auditoria.db)

Workflow (esteira/workflow.py)
─────────────────────────────
START → preparar_leitura → leitor_pedido (LlmAgent) → conferir_pedido
          ▲                                              │
          │       ┌──────────── "perguntar" ─────────────┤
          │       ▼                                      │
          └─ registrar_resposta ◄─ perguntar_rh          │   (RequestInput ao RH)
             ("reler" volta direto a preparar_leitura)   │
                                                         ├── "admissao" ──► aplicar_politica
                                                         │      ├─► conceder_email  ─┐
                                                         │      ├─► conceder_github ─┤
                                                         │      ├─► conceder_chat   ─┼─► juntar_admissao (JoinNode) → concluir_admissao
                                                         │      ├─► conceder_nuvem  ─┤
                                                         │      └─► pedir_aprovacao → aplicar_decisao ─┘   (RequestInput ao gestor)
                                                         │
                                                         └── "desligamento" ──► planejar_revogacao
                                                                ├─► revogar_email  ─┐
                                                                ├─► revogar_github ─┼─► juntar_desligamento (JoinNode) → concluir_desligamento
                                                                ├─► revogar_chat   ─┤
                                                                └─► revogar_nuvem  ─┘
```

### Nós e agentes

| Nó | Tipo | O que faz e por quê |
|---|---|---|
| `preparar_leitura` | código | Junta o texto do RH, as perguntas e respostas já trocadas e a referência de times, cargos e níveis buscada **no servidor MCP** (`listar_times`, `listar_cargos`). Dar os ids válidos ao agente reduz troca de cargo e nível sem dar a ele poder de decisão. |
| `leitor_pedido` | `LlmAgent` (Gemini) | O único nó com modelo. Devolve `PedidoExtraido` via `output_schema` (tipo, pessoa, time, cargo, nível). `include_contents="none"` e temperatura 0: lê só o que `preparar_leitura` montou. Não tem ferramentas, então não há o problema de resposta vazia depois de chamar ferramenta. |
| `conferir_pedido` | código | Confere tudo no diretório pelo MCP (`consultar_time`, `listar_cargos`, `consultar_colaborador`). Se falta dado ou ele não existe, roteia para `perguntar`; se o modelo devolveu vazio, roteia para `reler` (até 2 vezes). Só com tudo conferido roteia para `admissao` ou `desligamento`. Grava na trilha o que o agente extraiu e o pedido estruturado. |
| `perguntar_rh` | código + `RequestInput` | Pausa o fluxo com a pergunta. A resposta do RH vira a saída do nó (`rerun_on_resume=False`). |
| `registrar_resposta` | código | Acrescenta pergunta e resposta à conversa e volta para `preparar_leitura`, fechando o laço. Nada é criado enquanto o laço não termina. |
| `aplicar_politica` | código | Calcula a lista de acessos a partir de `dados/politica.json` e gera o e-mail. |
| `conceder_*` (4) | código | Um nó por sistema, ramos paralelos do grafo. Cada um cria os acessos **não sensíveis** do seu sistema com operações idempotentes. |
| `pedir_aprovacao` | código + `RequestInput` | Se o perfil tem sensíveis, busca o gestor do time no MCP e pausa **só este ramo**; os quatro `conceder_*` seguem até o fim. Sem sensíveis, segue direto. |
| `aplicar_decisao` | código | Com `{"aprovado": true}` cria os sensíveis; com `false` registra a recusa e termina sem erro. |
| `juntar_admissao` / `juntar_desligamento` | `JoinNode` | Esperam todos os ramos; o pedido só conclui quando os quatro sistemas (e a aprovação) terminam. |
| `planejar_revogacao` | código | Lista o que revogar: a conta de e-mail e todos os times do GitHub e canais que aparecem na política, inclusive os sensíveis. |
| `revogar_*` (4) | código | Um nó por sistema, em paralelo. Revogam só o que é da pessoa e insistem até concluir. |
| `concluir_*` | código | Resumem o resultado e marcam o pedido como concluído na sessão. |

Por que assim: o grafo deixa explícito o que é determinístico (todo nó de código) e o que não é (só `leitor_pedido`). Laço, rotas e paralelismo ficam no grafo, e não dentro de um agente, para que a ordem e as garantias não dependam do modelo.

### API

[`esteira/api.py`](esteira/api.py) segue o contrato do enunciado. Cada pedido é uma sessão do ADK com `session_id = pedido_id`, guardada pelo `SqliteSessionService`. A chamada roda o `Runner` até o workflow concluir ou pausar. A pendência devolvida tem como `id` o `interrupt_id` do `RequestInput`. A resposta volta ao workflow como um `FunctionResponse` (`name="adk_request_input"`, `id=interrupt_id`), que é como um cliente fora do `adk web` responde a uma pausa.

| Rota | Retorno |
|---|---|
| `POST /pedidos` `{"texto": ...}` | `201` + pedido |
| `POST /pedidos/{id}/respostas` `{"pendencia_id", "resposta"}` | `200` + pedido; `409` se não há pendência aberta com esse id; `422` se a resposta não tem o formato do tipo (`{"texto"}` ou `{"aprovado": bool}`) |
| `GET /pedidos/{id}` | `200` + pedido |
| `GET /pedidos/{id}/trilha` | `200` + lista `{horario, etapa, detalhe}` |

Todas respondem `404` para pedido inexistente. O objeto do pedido tem `pedido_id`, `situacao` (`aguardando_resposta`, `concluido` ou `falhou`), `pendencia`, `pedido` e `acessos` (`criados` e `revogados`, cada item com `sistema`, `recurso` e `resultado`). A pendência de aprovação traz também `gestor` (`id`, `nome`, `email`), `time` e `acessos_sensiveis`.

### Arquivos

| Arquivo | Papel |
|---|---|
| [`esteira/agente.py`](esteira/agente.py) | `LlmAgent` e o schema `PedidoExtraido` |
| [`esteira/modelo.py`](esteira/modelo.py) | Gemini com modelos de reserva (429/5xx/lentidão) |
| [`esteira/workflow.py`](esteira/workflow.py) | Nós e grafo |
| [`esteira/politica.py`](esteira/politica.py) | Política aplicada em código e regra do e-mail |
| [`esteira/diretorio.py`](esteira/diretorio.py) | Cliente MCP do diretório |
| [`esteira/sistemas.py`](esteira/sistemas.py) | Cliente idempotente dos quatro sistemas, com retentativa |
| [`esteira/auditoria.py`](esteira/auditoria.py) | Pedidos e trilha em SQLite |
| [`esteira/plugin.py`](esteira/plugin.py) | Plugin do ADK que grava saídas de nós e pausas na trilha |
| [`esteira/api.py`](esteira/api.py) | API FastAPI e execução pelo `Runner` |

O código não importa nada de `nimbus/` e não lê `dados/diretorio.json`. O diretório só é acessado pelo MCP em [`esteira/diretorio.py`](esteira/diretorio.py).

## Garantias

### 1. Quem decide acesso é a política

- [`esteira/politica.py` → `acessos_da_admissao`](esteira/politica.py#L51) soma `todos` + `por_time[time]` + `por_nivel[nivel]` de `dados/politica.json`, tira repetidos e marca cada acesso como sensível ou não conforme o bloco `sensiveis`.
- [`esteira/politica.py` → `email_corporativo`](esteira/politica.py#L43) gera o e-mail (primeiro nome + último sobrenome, sem acento, minúsculas).
- [`esteira/workflow.py` → `aplicar_politica`](esteira/workflow.py#L185) é um nó de código que chama essas funções. Os nós `conceder_*` só executam o plano que ele gera.

**Por que não depende do modelo:** o `PedidoExtraido` do agente não tem nenhum campo de acesso. Ele só informa time e nível, e esses valores passam por [`conferir_pedido`](esteira/workflow.py#L67), que os confere no diretório pelo MCP antes de chegarem à política. O modelo não tem como escolher, acrescentar ou remover acesso.

### 2. Nada sensível sem o gestor

- [`esteira/workflow.py` → `pedir_aprovacao`](esteira/workflow.py#L238) separa os acessos sensíveis, busca o gestor do time pelo MCP (`consultar_time`) e devolve um `RequestInput` com `gestor` e `acessos_sensiveis` no `payload`.
- No [grafo](esteira/workflow.py#L355), `pedir_aprovacao` é irmão dos quatro `conceder_*`. A pausa só para o próprio ramo, então os acessos não sensíveis são criados enquanto a decisão não chega.
- [`esteira/workflow.py` → `aplicar_decisao`](esteira/workflow.py#L260) só cria os sensíveis se a resposta for exatamente `{"aprovado": true}`. Uma recusa conclui o pedido sem eles e sem erro.
- Sobrevive a reinício: as sessões ficam no [`SqliteSessionService`](esteira/api.py#L47) e os pedidos e pendências em SQLite ([`esteira/auditoria.py`](esteira/auditoria.py)). Depois de reiniciar a API, o `Runner` reconstrói o workflow a partir dos eventos da sessão e retoma no `aplicar_decisao`, com as saídas dos ramos que já tinham terminado.
- Resposta repetida: [`Esteira.responder`](esteira/api.py#L69) devolve `409` quando o `pendencia_id` não é a pendência aberta. A pendência é fechada [antes de retomar](esteira/api.py#L86), e uma trava serializa as respostas.

**Por que não depende do modelo:** a marcação de sensível vem de `politica.json` e o gestor vem do diretório. A decisão chega pela API, e só um booleano `true` libera os sensíveis.

### 3. Cada acesso acontece uma vez só

[`esteira/sistemas.py`](esteira/sistemas.py) usa uma estratégia por sistema. Toda tentativa começa revalidando o estado, então repetir nunca cria duplicado:

| Sistema | Criação | Remoção |
|---|---|---|
| E-mail | [`criar_email`](esteira/sistemas.py#L116): `409` é sucesso, porque uma tentativa anterior já gravou | [`remover_email`](esteira/sistemas.py#L171): `404` é sucesso |
| GitHub | [`adicionar_github`](esteira/sistemas.py#L127): `PUT` já é idempotente | [`remover_github`](esteira/sistemas.py#L182) |
| Chat | [`adicionar_chat`](esteira/sistemas.py#L136): consulta o canal antes e usa `Idempotency-Key` determinística (`pedido:canal:email`) | [`remover_chat`](esteira/sistemas.py#L195) |
| Nuvem | [`atribuir_nuvem`](esteira/sistemas.py#L157): sem chave de idempotência, então **consulta as atribuições antes de cada POST**. Se `grava_e_falha` gravou e respondeu `504`, a próxima tentativa encontra o papel e não cria de novo | [`remover_nuvem`](esteira/sistemas.py#L207): remove por id até a consulta voltar vazia |

- [`_insistir`](esteira/sistemas.py#L88) repete só erros transitórios (`5xx`, `408`, `429` e erro de rede), com espera exponencial (0,4 s até 5 s, até 15 tentativas). O timeout de escrita é folgado (60 s) para nunca repetir uma escrita que ainda está em andamento.
- Como rede de segurança, os nós de sistema têm [`RetryConfig`](esteira/workflow.py#L37) do ADK. Repetir o nó inteiro também é seguro, porque cada operação revalida o estado.
- Cada chamada (inclusive as que falharam) vai para a trilha com status e resultado ([`_chamar`](esteira/sistemas.py#L67)), além de uma etapa `retentativa` por repetição.

**Por que não depende do modelo:** o modelo não participa do provisionamento. Idempotência e retentativa são código.

### 4. Os quatro sistemas em paralelo

- No [grafo](esteira/workflow.py#L355), `aplicar_politica` abre cinco ramos (`conceder_email`, `conceder_github`, `conceder_chat`, `conceder_nuvem`, `pedir_aprovacao`) que terminam no `JoinNode` `juntar_admissao`. O desligamento faz o mesmo com `revogar_*` e `juntar_desligamento`.
- O `Workflow` do ADK agenda os ramos prontos ao mesmo tempo (`max_concurrency` ilimitado). Dentro de cada sistema, os recursos (canais, papéis) também são tratados em paralelo com `asyncio.gather`.
- No `GET /admin/registro` da admissão da Carla, todas as escritas dos quatro sistemas começam no mesmo instante (cerca de 800 ms cada, com intervalos sobrepostos).

**Por que não depende do modelo:** o paralelismo é estrutural, definido nas arestas do grafo.

### 5. Desligamento não deixa sobra

- [`planejar_revogacao`](esteira/workflow.py#L294) usa [`recursos_conhecidos`](esteira/politica.py#L69): todos os times do GitHub e canais que aparecem em qualquer bloco da política, inclusive `sensiveis`.
- Os [`revogar_*`](esteira/workflow.py#L306) rodam em paralelo. GitHub e chat consultam antes e só removem onde a pessoa está. A nuvem lista as atribuições **da pessoa** e remove por id até a lista ficar vazia. O e-mail é removido pelo endereço que está no diretório (`consultar_colaborador`).
- Com sistema fora do ar, `_insistir` repete até concluir. `404` na remoção conta como sucesso.

**Por que ninguém mais é afetado:** toda remoção é endereçada ao e-mail da pessoa (`/membros/{email}`) ou a ids que vieram da consulta `?email=` filtrada de novo no código. A pessoa a desligar precisa existir como colaborador ativo no diretório, senão o fluxo pergunta ao RH.

### Trilha de auditoria

`GET /pedidos/{id}/trilha` lê [`esteira/auditoria.py`](esteira/auditoria.py) (SQLite, sobrevive a reinício). Etapas registradas:

- `pedido_recebido`: o texto original.
- `pedido_extraido` e `saida_no` de `leitor_pedido`: o que o agente leu.
- `pedido_incompleto` e `pendencia_aberta`: as perguntas ao RH.
- `resposta_rh`: as respostas recebidas.
- `pedido_estruturado`: o pedido conferido no diretório.
- `acessos_calculados` e `revogacao_planejada`: o plano gerado pela política.
- `pendencia_aberta` de aprovação e `decisao_gestor`: a decisão do gestor, com quem decidiu.
- `chamada_sistema`, `retentativa`, `acesso_concedido` e `acesso_revogado`: cada chamada aos sistemas com status e resultado.
- `admissao_concluida`, `desligamento_concluido`, `situacao` e `erro`.

A gravação acontece em dois lugares: no [`AuditoriaPlugin`](esteira/plugin.py) (hook `on_event_callback` do ADK: saídas de nós e pausas) e explicitamente nos nós de código e no cliente dos sistemas. Assim a trilha não depende só do plugin para enxergar a saída do agente.

### Limitações do framework e contornos

- **Responder uma pausa fora do `adk web`:** não há uma API pública de "responder pendência". O contorno é enviar ao `Runner.run_async` uma mensagem com um `FunctionResponse` de `name="adk_request_input"` e `id` igual ao `interrupt_id` do `RequestInput`. O `Runner` encontra a invocação pausada e retoma o nó.
- **Saída do agente no plugin:** o enunciado avisa que ela pode não chegar ao plugin como saída de nó. Na 2.15.1 ela chega, mas para não depender disso o nó de código seguinte grava a extração na trilha.
- **Cota e latência do modelo:** um `429` do Gemini derruba o nó do agente e, com ele, o workflow. [`GeminiComReserva`](esteira/modelo.py) é um `BaseLlm` que tenta os modelos da lista em ordem, cada um com a sua própria instância de `Gemini`. O nó do agente não muda. Se todos falharem, o pedido termina como `falhou` sem ter criado nada, porque o agente roda antes de qualquer acesso.
- **Retentativa e paralelismo:** o projeto das aulas não usa nenhum dos dois. O paralelismo é feito com fan-out em tupla nas arestas mais `JoinNode`, e a retentativa com `RetryConfig` nos nós mais retentativa por chamada em [`sistemas.py`](esteira/sistemas.py). Só o `RetryConfig` não basta: ele repete o nó inteiro, e sem revalidar o estado isso duplicaria acessos na nuvem.

## Como rodar

### Pré-requisitos

- Python 3.12+ e [uv](https://docs.astral.sh/uv/).
- Uma chave do [Google AI Studio](https://aistudio.google.com/apikey).
- Porta `8000` livre (a API escuta em `127.0.0.1:8000`).

### Variáveis do `.env`

Copie o exemplo e preencha a chave:

```bash
cp .env.example .env
```

| Variável | Obrigatória | Padrão | Uso |
|---|---|---|---|
| `GOOGLE_API_KEY` | sim | — | Chave do Google AI Studio |
| `ESTEIRA_MODELO` | não | `gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-2.5-flash` | Modelos do `leitor_pedido`, separados por vírgula. O primeiro é o principal e os outros são reservas (veja [Escolha do modelo](#escolha-do-modelo)) |
| `NIMBUS_SISTEMAS_URL` | não | `http://localhost:8100` | Sistemas simulados |
| `NIMBUS_DIRETORIO_URL` | não | `http://localhost:8765/mcp` | Servidor MCP do diretório |
| `ESTEIRA_PORTA` | não | `8000` | Porta da API |

### Escolha do modelo

O fluxo completo do avaliador faz cerca de 10 chamadas ao modelo, uma por leitura do pedido. Ao medir (novembro de 2026, plano gratuito):

- `gemini-2.5-flash` tem cota de **20 requisições por dia**, que acabou durante o desenvolvimento.
- `gemini-3.5-flash` acertou a extração, mas estava sobrecarregado: de 48 s a mais de 60 s por chamada, com `504`.
- `gemini-3-flash-preview` com `thinking_level=low` acertou todos os casos (inclusive o Rodrigo depois de "Jurídico" e "Dados") em cerca de 1 s.
- `gemini-3.1-flash-lite` também acertou em cerca de 1 s, com `503` ocasionais.

Por isso o padrão é `gemini-3-flash-preview` com reservas, implementado em [`esteira/modelo.py`](esteira/modelo.py). Quando o modelo da vez responde `429` (cota), `5xx` (sobrecarga) ou passa de 45 s, a mesma requisição vai para o próximo da lista, em vez de derrubar o pedido. Nos modelos Gemini 3, o raciocínio fica em `low`, porque a extração é simples e o raciocínio alto custava dezenas de segundos. Se você usar a mesma chave para desenvolver e para validar, troque a ordem da lista para não gastar a cota do modelo principal.

### Subir tudo

Em três terminais, a partir da raiz do projeto:

```bash
uv sync
uv run nimbus-sistemas     # terminal 1: sistemas simulados em http://localhost:8100
uv run nimbus-diretorio    # terminal 2: diretório MCP em http://localhost:8765/mcp
uv run esteira-api         # terminal 3: API em http://localhost:8000
```

`uv run python -m esteira` também sobe a API. Para reiniciar, use Ctrl+C e o mesmo comando: pedidos, pendências e trilhas ficam em `var/esteira-sessoes.db` e `var/esteira-auditoria.db`.

### Exemplo

```bash
curl -s -X POST localhost:8000/pedidos -H 'content-type: application/json' \
  -d '{"texto": "Admissão da Beatriz Nunes, engenheira de software sênior no time de Plataforma."}'
# → situacao "aguardando_resposta", pendencia tipo "aprovacao" com gestor Sofia Arantes

curl -s -X POST localhost:8000/pedidos/<pedido_id>/respostas -H 'content-type: application/json' \
  -d '{"pendencia_id": "<pendencia.id>", "resposta": {"aprovado": true}}'

curl -s localhost:8000/pedidos/<pedido_id>/trilha
uv run nimbus-verificar --pessoa beatriz.nunes@nimbus.dev --time plataforma --cargo engenheiro-de-software --nivel senior
```

Para começar do zero, pare a API, apague `var/esteira-*.db` e chame `POST http://localhost:8100/admin/reset`.
