"""Cliente do diretório da Nimbus, sempre pelo servidor MCP (nunca pelo arquivo).

Cada consulta abre uma sessão MCP streamable-http curta. O diretório é
somente leitura, então repetir uma consulta é seguro e a retentativa é simples.
"""

import asyncio
import json
import logging
from typing import Any

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from esteira.config import DIRETORIO_URL

log = logging.getLogger("esteira.diretorio")


async def _chamar(ferramenta: str, argumentos: dict[str, Any] | None = None) -> dict[str, Any]:
    ultimo_erro: Exception | None = None
    for tentativa in range(1, 6):
        try:
            async with streamablehttp_client(DIRETORIO_URL) as (leitura, escrita, _):
                async with ClientSession(leitura, escrita) as sessao:
                    await sessao.initialize()
                    resultado = await sessao.call_tool(ferramenta, argumentos or {})
            if resultado.isError:
                raise RuntimeError(f"erro do diretório em {ferramenta}: {resultado.content}")
            if resultado.structuredContent is not None:
                dados = resultado.structuredContent
                # FastMCP embrulha retornos não-objeto em {"result": ...}
                return dados.get("result", dados) if set(dados) == {"result"} else dados
            texto = "".join(getattr(c, "text", "") for c in resultado.content)
            return json.loads(texto)
        except Exception as erro:  # noqa: BLE001 - consulta é somente leitura, repetir é seguro
            ultimo_erro = erro
            log.warning("diretório falhou em %s (tentativa %d): %s", ferramenta, tentativa, erro)
            await asyncio.sleep(0.5 * tentativa)
    raise RuntimeError(f"diretório indisponível: {ultimo_erro}")


async def listar_times() -> list[dict[str, Any]]:
    return (await _chamar("listar_times"))["times"]


async def consultar_time(nome_ou_id: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_time", {"nome_ou_id": nome_ou_id})
    return resposta if resposta.get("encontrado") else None


async def listar_cargos() -> dict[str, Any]:
    """Devolve {"cargos": [{"id", "nome"}], "niveis": [...]}."""
    return await _chamar("listar_cargos")


async def consultar_colaborador(nome_ou_email: str) -> dict[str, Any] | None:
    resposta = await _chamar("consultar_colaborador", {"nome_ou_email": nome_ou_email})
    return resposta if resposta.get("encontrado") else None
