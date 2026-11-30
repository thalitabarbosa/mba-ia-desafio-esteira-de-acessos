"""O workflow da esteira de acessos, em Google ADK 2.

Grafo:

    START → preparar_leitura → leitor_pedido (LlmAgent) → conferir_pedido
        conferir_pedido --perguntar-->   perguntar_rh (RequestInput) → registrar_resposta → preparar_leitura
        conferir_pedido --reler-->       preparar_leitura
        conferir_pedido --admissao-->    aplicar_politica
            aplicar_politica → (conceder_email, conceder_github, conceder_chat, conceder_nuvem, pedir_aprovacao)
            pedir_aprovacao (RequestInput ao gestor) → aplicar_decisao
            (conceder_email, conceder_github, conceder_chat, conceder_nuvem, aplicar_decisao)
                → juntar_admissao (JoinNode) → concluir_admissao
        conferir_pedido --desligamento--> planejar_revogacao
            planejar_revogacao → (revogar_email, revogar_github, revogar_chat, revogar_nuvem)
                → juntar_desligamento (JoinNode) → concluir_desligamento

Só `leitor_pedido` usa o modelo. Todos os outros nós são código determinístico.
"""

import asyncio
import unicodedata
from typing import Any

from google.adk.agents.context import Context
from google.adk.events import Event, RequestInput
from google.adk.workflow import JoinNode, RetryConfig, Workflow, node

from esteira import auditoria, diretorio, politica
from esteira.agente import criar_leitor
from esteira.sistemas import Sistemas

MAX_RELEITURAS = 2

# Um nó de sistema só é repetido inteiro se a própria insistência por chamada
# esgotar; como toda operação revalida o estado antes de escrever, repetir o
# nó também não duplica nada.
REPETIR_NO = RetryConfig(max_attempts=3, initial_delay=2.0, max_delay=10.0, jitter=0.0)


def _normalizar(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto.strip().casefold())
    return "".join(c for c in decomposto if not unicodedata.combining(c)).replace(" ", "-")


# --------------------------------------------------------------------------
# Leitura e conferência do pedido
# --------------------------------------------------------------------------


async def preparar_leitura(ctx: Context) -> str:
    """Monta o texto que o agente lê: pedido, conversa com o RH e a referência do diretório (MCP)."""
    times, cargos = await asyncio.gather(diretorio.listar_times(), diretorio.listar_cargos())
    partes = [f"Pedido do RH:\n{ctx.state['texto']}"]
    conversa = ctx.state.get("conversa", [])
    if conversa:
        partes.append("Perguntas feitas ao RH e respostas, da mais antiga para a mais recente:")
        partes += [f"- Pergunta: {c['pergunta']}\n  Resposta: {c['resposta']}" for c in conversa]
    partes.append(
        "Referência do diretório (ids válidos):\n"
        + "Times: " + ", ".join(f"{t['id']} ({t['nome']})" for t in times) + "\n"
        + "Cargos: " + ", ".join(f"{c['id']} ({c['nome']})" for c in cargos["cargos"]) + "\n"
        + "Níveis: " + ", ".join(cargos["niveis"])
    )
    return "\n\n".join(partes)


async def conferir_pedido(ctx: Context, node_input: Any) -> Event:
    """Confere no diretório (MCP) tudo que o agente extraiu e decide a rota.

    Nada é criado antes daqui: se faltar dado ou o dado não existir, o fluxo
    vai para `perguntar_rh` sem inventar valor.
    """
    pedido_id = ctx.state["pedido_id"]
    extraido = node_input if isinstance(node_input, dict) else None
    auditoria.registrar(pedido_id, "pedido_extraido", {"saida_do_agente": extraido})

    if extraido is None:  # resposta vazia do modelo: relê algumas vezes antes de perguntar
        releituras = ctx.state.get("releituras", 0)
        if releituras < MAX_RELEITURAS:
            ctx.state["releituras"] = releituras + 1
            return Event(output={"releitura": releituras + 1}, route="reler")
        extraido = {}
    ctx.state["releituras"] = 0
    ctx.state["pedido_extraido"] = extraido

    problemas: list[str] = []
    pessoa = (extraido.get("pessoa") or "").strip()
    tipo = extraido.get("tipo")
    if not pessoa:
        problemas.append("Qual é o nome completo da pessoa?")
    elif len(pessoa.split()) < 2:
        problemas.append(f"Qual é o nome completo (com sobrenome) de {pessoa}?")
    if tipo not in ("admissao", "desligamento"):
        problemas.append("O pedido é de admissão ou de desligamento?")

    estruturado: dict[str, Any] = {"tipo": tipo, "pessoa": pessoa}
    if tipo == "desligamento" and not problemas:
        colaborador = await diretorio.consultar_colaborador(pessoa)
        if colaborador is None or colaborador.get("situacao") != "ativo":
            problemas.append(
                f"Não encontrei {pessoa} entre os colaboradores ativos do diretório. "
                "Qual é o nome completo ou o e-mail corporativo da pessoa?"
            )
        else:
            estruturado.update(pessoa=colaborador["nome"], email=colaborador["email"])

    if tipo == "admissao":
        problemas += await _conferir_admissao(extraido, pessoa or "a pessoa", estruturado)

    if problemas:
        pergunta = " ".join(problemas)
        ctx.state["pergunta_aberta"] = pergunta
        auditoria.registrar(pedido_id, "pedido_incompleto", {"extraido": extraido, "pergunta": pergunta})
        return Event(output={"pergunta": pergunta, "extraido": extraido}, route="perguntar")

    ctx.state["pedido"] = estruturado
    auditoria.registrar(pedido_id, "pedido_estruturado", estruturado)
    return Event(output=estruturado, route=tipo)


async def _conferir_admissao(extraido: dict[str, Any], pessoa: str, estruturado: dict[str, Any]) -> list[str]:
    problemas: list[str] = []
    time_dito, cargo_dito, nivel_dito = extraido.get("time"), extraido.get("cargo"), extraido.get("nivel")
    times, cargos = await asyncio.gather(diretorio.listar_times(), diretorio.listar_cargos())
    nomes_times = ", ".join(t["nome"] for t in times)

    if not time_dito:
        problemas.append(f"Qual é o time de {pessoa}? Times existentes: {nomes_times}.")
    else:
        time = await diretorio.consultar_time(time_dito)
        if time is None:
            problemas.append(
                f"O time \"{time_dito}\" não existe no diretório. Qual é o time de {pessoa}? "
                f"Times existentes: {nomes_times}."
            )
        else:
            estruturado["time"] = time["id"]

    nomes_cargos = ", ".join(c["nome"] for c in cargos["cargos"])
    if not cargo_dito:
        problemas.append(f"Qual é o cargo de {pessoa}? Cargos existentes: {nomes_cargos}.")
    else:
        alvo = _normalizar(cargo_dito)
        cargo = next((c for c in cargos["cargos"] if alvo in (_normalizar(c["id"]), _normalizar(c["nome"]))), None)
        if cargo is None:
            problemas.append(f"O cargo \"{cargo_dito}\" não existe no diretório. Qual é o cargo de {pessoa}? "
                             f"Cargos existentes: {nomes_cargos}.")
        else:
            estruturado["cargo"] = cargo["id"]

    niveis = cargos["niveis"]
    if not nivel_dito:
        problemas.append(f"Qual é o nível de {pessoa} ({', '.join(niveis)})?")
    elif _normalizar(nivel_dito) not in niveis:
        problemas.append(f"O nível \"{nivel_dito}\" não existe no diretório. Qual é o nível de {pessoa} "
                         f"({', '.join(niveis)})?")
    else:
        estruturado["nivel"] = _normalizar(nivel_dito)
    return problemas


def perguntar_rh(ctx: Context, node_input: dict[str, Any]) -> RequestInput:
    """Pausa o fluxo e pergunta ao RH. A resposta vira a saída deste nó."""
    return RequestInput(
        message=node_input["pergunta"],
        payload={"tipo": "dado_faltante", "mensagem": node_input["pergunta"]},
    )


def registrar_resposta(ctx: Context, node_input: Any) -> dict[str, Any]:
    """Guarda pergunta e resposta na conversa; o agente relê tudo na volta do laço."""
    texto = node_input.get("texto") if isinstance(node_input, dict) else str(node_input)
    pergunta = ctx.state.get("pergunta_aberta") or ""
    conversa = list(ctx.state.get("conversa", []))
    conversa.append({"pergunta": pergunta, "resposta": texto})
    ctx.state["conversa"] = conversa
    return {"conversa": conversa}


# --------------------------------------------------------------------------
# Admissão
# --------------------------------------------------------------------------


def aplicar_politica(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Garantia 1: os acessos saem de `dados/politica.json`, em código."""
    email = politica.email_corporativo(node_input["pessoa"])
    acessos = politica.acessos_da_admissao(email, node_input["time"], node_input["nivel"])
    plano = {
        "email": email,
        "time": node_input["time"],
        "acessos": [a.como_dict() for a in acessos],
    }
    ctx.state["plano"] = plano
    auditoria.registrar(ctx.state["pedido_id"], "acessos_calculados", plano)
    return plano


def _do_sistema(plano: dict[str, Any], sistema: str, sensivel: bool = False) -> list[str]:
    return [a["recurso"] for a in plano["acessos"] if a["sistema"] == sistema and a["sensivel"] == sensivel]


async def _conceder(ctx: Context, plano: dict[str, Any], sistema: str) -> list[dict[str, str]]:
    email = plano["email"]
    recursos = _do_sistema(plano, sistema)
    async with Sistemas(ctx.state["pedido_id"]) as s:
        operacao = {
            "email": lambda r: s.criar_email(email),
            "github": lambda r: s.adicionar_github(r, email),
            "chat": lambda r: s.adicionar_chat(r, email),
            "nuvem": lambda r: s.atribuir_nuvem(r, email),
        }[sistema]
        resultados = list(await asyncio.gather(*(operacao(r) for r in recursos)))
    ctx.state[f"criados_{sistema}"] = resultados
    return resultados


@node(retry_config=REPETIR_NO)
async def conceder_email(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _conceder(ctx, node_input, "email")


@node(retry_config=REPETIR_NO)
async def conceder_github(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _conceder(ctx, node_input, "github")


@node(retry_config=REPETIR_NO)
async def conceder_chat(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _conceder(ctx, node_input, "chat")


@node(retry_config=REPETIR_NO)
async def conceder_nuvem(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _conceder(ctx, node_input, "nuvem")


async def pedir_aprovacao(ctx: Context, node_input: dict[str, Any]) -> Any:
    """Garantia 2: sensíveis esperam o gestor do time. Só este ramo pausa; os irmãos seguem."""
    sensiveis = [a for a in node_input["acessos"] if a["sensivel"]]
    if not sensiveis:
        return {"necessaria": False}
    time = await diretorio.consultar_time(node_input["time"])
    if time is None:
        raise RuntimeError(f"time {node_input['time']} sumiu do diretório")
    gestor = time["gestor"]
    lista = ", ".join(f"{a['sistema']}: {a['recurso']}" for a in sensiveis)
    pendencia = {
        "tipo": "aprovacao",
        "mensagem": f"{gestor['nome']}, aprova os acessos sensíveis de {ctx.state['pedido']['pessoa']} ({lista})?",
        "gestor": gestor,
        "time": time["id"],
        "acessos_sensiveis": [{"sistema": a["sistema"], "recurso": a["recurso"]} for a in sensiveis],
    }
    ctx.state["aprovacao"] = {"gestor": gestor, "acessos_sensiveis": pendencia["acessos_sensiveis"]}
    return RequestInput(message=pendencia["mensagem"], payload=pendencia)


@node(retry_config=REPETIR_NO)
async def aplicar_decisao(ctx: Context, node_input: Any) -> list[dict[str, str]]:
    """Cria os sensíveis só com `aprovado: true`. Recusa conclui sem eles e sem erro."""
    if isinstance(node_input, dict) and node_input.get("necessaria") is False:
        return []
    aprovado = isinstance(node_input, dict) and node_input.get("aprovado") is True
    plano = ctx.state["plano"]
    gestor = ctx.state.get("aprovacao", {}).get("gestor")
    ctx.state["decisao_gestor"] = {"gestor": gestor, "aprovado": aprovado}
    if not aprovado:
        ctx.state["sensiveis_recusados"] = ctx.state.get("aprovacao", {}).get("acessos_sensiveis", [])
        return []
    email = plano["email"]
    async with Sistemas(ctx.state["pedido_id"]) as s:
        tarefas = [s.adicionar_github(r, email) for r in _do_sistema(plano, "github", sensivel=True)]
        tarefas += [s.adicionar_chat(r, email) for r in _do_sistema(plano, "chat", sensivel=True)]
        tarefas += [s.atribuir_nuvem(r, email) for r in _do_sistema(plano, "nuvem", sensivel=True)]
        resultados = list(await asyncio.gather(*tarefas))
    ctx.state["criados_sensiveis"] = resultados
    return resultados


def concluir_admissao(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    criados = [item for resultados in node_input.values() for item in (resultados or [])]
    resumo = {"criados": criados, "sensiveis_recusados": ctx.state.get("sensiveis_recusados", [])}
    ctx.state["concluido"] = True
    auditoria.registrar(ctx.state["pedido_id"], "admissao_concluida", resumo)
    return resumo


# --------------------------------------------------------------------------
# Desligamento
# --------------------------------------------------------------------------


def planejar_revogacao(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    """Garantia 5: tudo que a política conhece, inclusive os sensíveis."""
    plano = {
        "email": node_input["email"],
        "times_github": politica.recursos_conhecidos("github"),
        "canais": politica.recursos_conhecidos("chat"),
    }
    ctx.state["plano"] = plano
    auditoria.registrar(ctx.state["pedido_id"], "revogacao_planejada", plano)
    return plano


async def _revogar(ctx: Context, plano: dict[str, Any], sistema: str) -> list[dict[str, str]]:
    email = plano["email"]
    async with Sistemas(ctx.state["pedido_id"]) as s:
        if sistema == "email":
            resultados = [await s.remover_email(email)]
        elif sistema == "github":
            resultados = await asyncio.gather(*(s.remover_github(t, email) for t in plano["times_github"]))
        elif sistema == "chat":
            resultados = await asyncio.gather(*(s.remover_chat(c, email) for c in plano["canais"]))
        else:
            resultados = await s.remover_nuvem(email)
    revogados = [r for r in resultados if r is not None and r["resultado"] != "nao_existia"]
    ctx.state[f"revogados_{sistema}"] = revogados
    return revogados


@node(retry_config=REPETIR_NO)
async def revogar_email(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _revogar(ctx, node_input, "email")


@node(retry_config=REPETIR_NO)
async def revogar_github(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _revogar(ctx, node_input, "github")


@node(retry_config=REPETIR_NO)
async def revogar_chat(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _revogar(ctx, node_input, "chat")


@node(retry_config=REPETIR_NO)
async def revogar_nuvem(ctx: Context, node_input: dict[str, Any]) -> list[dict[str, str]]:
    return await _revogar(ctx, node_input, "nuvem")


def concluir_desligamento(ctx: Context, node_input: dict[str, Any]) -> dict[str, Any]:
    revogados = [item for resultados in node_input.values() for item in (resultados or [])]
    resumo = {"revogados": revogados}
    ctx.state["concluido"] = True
    auditoria.registrar(ctx.state["pedido_id"], "desligamento_concluido", resumo)
    return resumo


# --------------------------------------------------------------------------
# Grafo
# --------------------------------------------------------------------------


def criar_workflow() -> Workflow:
    leitor = criar_leitor()
    juntar_admissao = JoinNode(name="juntar_admissao")
    juntar_desligamento = JoinNode(name="juntar_desligamento")
    return Workflow(
        name="esteira_acessos",
        edges=[
            ("START", preparar_leitura, leitor, conferir_pedido),
            (
                conferir_pedido,
                {
                    "perguntar": perguntar_rh,
                    "reler": preparar_leitura,
                    "admissao": aplicar_politica,
                    "desligamento": planejar_revogacao,
                },
            ),
            (perguntar_rh, registrar_resposta, preparar_leitura),
            # Admissão: quatro sistemas em paralelo + o ramo da aprovação.
            (aplicar_politica, (conceder_email, conceder_github, conceder_chat, conceder_nuvem, pedir_aprovacao)),
            (pedir_aprovacao, aplicar_decisao),
            (
                (conceder_email, conceder_github, conceder_chat, conceder_nuvem, aplicar_decisao),
                juntar_admissao,
                concluir_admissao,
            ),
            # Desligamento: quatro sistemas em paralelo.
            (planejar_revogacao, (revogar_email, revogar_github, revogar_chat, revogar_nuvem)),
            ((revogar_email, revogar_github, revogar_chat, revogar_nuvem), juntar_desligamento, concluir_desligamento),
        ],
    )
