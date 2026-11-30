"""API da esteira de acessos (FastAPI + Runner do ADK).

Cada pedido é uma sessão do ADK guardada em SQLite (`var/esteira-sessoes.db`),
com o id da sessão igual ao `pedido_id`. Uma chamada roda o workflow até ele
concluir ou pausar esperando uma resposta humana (`RequestInput`). A resposta
volta ao workflow como `FunctionResponse` com o id da pendência, que é o
`interrupt_id` do `RequestInput` — o mesmo mecanismo que o `adk web` usa.
Como a sessão está no disco, a retomada funciona depois de reiniciar a API.
"""

import asyncio
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from google.adk.apps import App
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.genai import types
from pydantic import BaseModel

from esteira import auditoria
from esteira.config import BANCO_SESSOES, NOME_APP, USUARIO
from esteira.plugin import AuditoriaPlugin
from esteira.workflow import criar_workflow

log = logging.getLogger("esteira.api")

NOME_PEDIDO_ENTRADA = "adk_request_input"


class NovoPedido(BaseModel):
    texto: str


class Resposta(BaseModel):
    pendencia_id: str
    resposta: dict[str, Any]


class Esteira:
    def __init__(self) -> None:
        BANCO_SESSOES.parent.mkdir(parents=True, exist_ok=True)
        self.sessoes = SqliteSessionService(str(BANCO_SESSOES))
        app = App(name=NOME_APP, root_agent=criar_workflow(), plugins=[AuditoriaPlugin()])
        self.runner = Runner(app=app, session_service=self.sessoes)
        # O avaliador manda um pedido por vez; a trava garante que uma resposta
        # repetida ao mesmo tempo não rode o workflow duas vezes.
        self.trava = asyncio.Lock()

    async def abrir(self, texto: str) -> dict[str, Any]:
        pedido_id = str(uuid.uuid4())
        async with self.trava:
            await self.sessoes.create_session(
                app_name=NOME_APP,
                user_id=USUARIO,
                session_id=pedido_id,
                state={"pedido_id": pedido_id, "texto": texto, "conversa": []},
            )
            dados = {"pedido_id": pedido_id, "texto": texto, "situacao": "em_andamento", "pendencia": None}
            auditoria.salvar_pedido(pedido_id, dados)
            auditoria.registrar(pedido_id, "pedido_recebido", {"texto": texto})
            mensagem = types.Content(role="user", parts=[types.Part(text=texto)])
            return await self._executar(dados, mensagem)

    async def responder(self, pedido_id: str, corpo: Resposta) -> dict[str, Any]:
        async with self.trava:
            dados = auditoria.carregar_pedido(pedido_id)
            if dados is None:
                raise HTTPException(404, "pedido não encontrado")
            pendencia = dados.get("pendencia")
            if pendencia is None or pendencia["id"] != corpo.pendencia_id:
                raise HTTPException(409, "não existe pendência com esse id nesse pedido")

            resposta = _validar_resposta(pendencia["tipo"], corpo.resposta)
            etapa = "decisao_gestor" if pendencia["tipo"] == "aprovacao" else "resposta_rh"
            detalhe: dict[str, Any] = {"pendencia_id": pendencia["id"], "pergunta": pendencia["mensagem"], **resposta}
            if pendencia["tipo"] == "aprovacao":
                detalhe["gestor"] = pendencia.get("gestor")
            auditoria.registrar(pedido_id, etapa, detalhe)

            # Fecha a pendência antes de retomar: a mesma resposta de novo recebe 409.
            dados["pendencia"] = None
            dados["situacao"] = "em_andamento"
            auditoria.salvar_pedido(pedido_id, dados)

            parte = types.Part(
                function_response=types.FunctionResponse(
                    id=pendencia["id"], name=NOME_PEDIDO_ENTRADA, response=resposta
                )
            )
            return await self._executar(dados, types.Content(role="user", parts=[parte]))

    async def _executar(self, dados: dict[str, Any], mensagem: types.Content) -> dict[str, Any]:
        pedido_id = dados["pedido_id"]
        pendencias: list[dict[str, Any]] = []
        erro: str | None = None
        try:
            async for evento in self.runner.run_async(user_id=USUARIO, session_id=pedido_id, new_message=mensagem):
                for chamada in evento.get_function_calls():
                    if chamada.name == NOME_PEDIDO_ENTRADA:
                        payload = dict((chamada.args or {}).get("payload") or {})
                        pendencias.append({"id": chamada.id, **payload})
                if evento.error_code or evento.error_message:
                    erro = f"{evento.error_code}: {evento.error_message}"
        except Exception as exc:  # noqa: BLE001 - qualquer falha vira situacao "falhou" na API
            log.exception("workflow falhou no pedido %s", pedido_id)
            erro = f"{type(exc).__name__}: {exc}"

        sessao = await self.sessoes.get_session(app_name=NOME_APP, user_id=USUARIO, session_id=pedido_id)
        estado = dict(sessao.state) if sessao else {}

        if pendencias:
            dados["situacao"], dados["pendencia"] = "aguardando_resposta", pendencias[-1]
        elif estado.get("concluido"):
            dados["situacao"], dados["pendencia"] = "concluido", None
        else:
            dados["situacao"], dados["pendencia"] = "falhou", None
            auditoria.registrar(pedido_id, "erro", {"mensagem": erro or "workflow terminou sem concluir"})

        dados["pedido"] = estado.get("pedido") or estado.get("pedido_extraido")
        dados["acessos"] = _acessos(estado)
        if dados["situacao"] != "aguardando_resposta":
            auditoria.registrar(pedido_id, "situacao", {"situacao": dados["situacao"], "acessos": dados["acessos"]})
        auditoria.salvar_pedido(pedido_id, dados)
        return visao(dados)


def _validar_resposta(tipo: str, resposta: dict[str, Any]) -> dict[str, Any]:
    if tipo == "aprovacao":
        if not isinstance(resposta.get("aprovado"), bool):
            raise HTTPException(422, "a resposta de aprovação é {\"aprovado\": true} ou {\"aprovado\": false}")
        return {"aprovado": resposta["aprovado"]}
    texto = resposta.get("texto")
    if not isinstance(texto, str) or not texto.strip():
        raise HTTPException(422, "a resposta ao RH é {\"texto\": \"...\"}")
    return {"texto": texto.strip()}


def _acessos(estado: dict[str, Any]) -> dict[str, list[dict[str, str]]]:
    def juntar(prefixo: str, chaves: list[str]) -> list[dict[str, str]]:
        itens = [i for c in chaves for i in estado.get(f"{prefixo}_{c}", []) or []]
        return [{"sistema": i["sistema"], "recurso": i["recurso"], "resultado": i["resultado"]} for i in itens]

    return {
        "criados": juntar("criados", ["email", "github", "chat", "nuvem", "sensiveis"]),
        "revogados": juntar("revogados", ["email", "github", "chat", "nuvem"]),
    }


def visao(dados: dict[str, Any]) -> dict[str, Any]:
    return {
        "pedido_id": dados["pedido_id"],
        "situacao": dados["situacao"],
        "pendencia": dados.get("pendencia"),
        "pedido": dados.get("pedido"),
        "acessos": dados.get("acessos") or {"criados": [], "revogados": []},
    }


esteira: Esteira | None = None


@asynccontextmanager
async def ciclo_de_vida(_: FastAPI):
    global esteira
    esteira = Esteira()
    yield


app = FastAPI(title="Esteira de acessos da Nimbus", lifespan=ciclo_de_vida)


@app.post("/pedidos", status_code=201)
async def abrir_pedido(corpo: NovoPedido) -> dict[str, Any]:
    assert esteira is not None
    return await esteira.abrir(corpo.texto)


@app.post("/pedidos/{pedido_id}/respostas")
async def responder_pedido(pedido_id: str, corpo: Resposta) -> dict[str, Any]:
    assert esteira is not None
    return await esteira.responder(pedido_id, corpo)


@app.get("/pedidos/{pedido_id}")
async def consultar_pedido(pedido_id: str) -> dict[str, Any]:
    dados = auditoria.carregar_pedido(pedido_id)
    if dados is None:
        raise HTTPException(404, "pedido não encontrado")
    return visao(dados)


@app.get("/pedidos/{pedido_id}/trilha")
async def consultar_trilha(pedido_id: str) -> list[dict[str, Any]]:
    if auditoria.carregar_pedido(pedido_id) is None:
        raise HTTPException(404, "pedido não encontrado")
    return auditoria.trilha(pedido_id)


@app.exception_handler(HTTPException)
async def erro_http(_, erro: HTTPException) -> JSONResponse:
    return JSONResponse(status_code=erro.status_code, content={"erro": erro.detail})
