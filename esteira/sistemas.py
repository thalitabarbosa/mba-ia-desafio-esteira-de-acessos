"""Garantia 3: cada acesso acontece uma vez só, mesmo com os sistemas falhando.

Cada sistema da Nimbus lida de um jeito com a chamada repetida, então cada
operação aqui tem a sua própria estratégia para ser idempotente:

- e-mail: `409` na criação e `404` na remoção significam "já está como deveria";
- GitHub: `PUT`/`DELETE` já são idempotentes no próprio sistema;
- chat: consulta antes e usa `Idempotency-Key` determinística por pedido,
  canal e pessoa, então a repetição devolve o registro anterior;
- nuvem: não tem chave de idempotência, então toda tentativa de criar começa
  consultando as atribuições da pessoa. Se o papel já está lá (porque uma
  tentativa anterior gravou e respondeu erro), não cria de novo.

A repetição (`_insistir`) só acontece para erros transitórios (5xx, 408, 429
e falhas de rede), com espera exponencial. Como cada tentativa revalida o
estado antes de escrever, repetir nunca vira duplicado.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from esteira import auditoria
from esteira.config import SISTEMAS_URL

log = logging.getLogger("esteira.sistemas")

TRANSITORIOS = {408, 425, 429, 500, 502, 503, 504}
MAX_TENTATIVAS = 15
ESPERA_INICIAL = 0.4
ESPERA_MAXIMA = 5.0
# Escritas levam ~800 ms; o timeout é folgado para nunca desistir de uma
# escrita que ainda está em andamento e repeti-la por cima.
TIMEOUT = httpx.Timeout(60.0, connect=5.0)


class Transitorio(Exception):
    """Falha que vale repetir."""


class FalhaDefinitiva(Exception):
    """Resposta inesperada ou retentativas esgotadas."""


class Sistemas:
    """Cliente dos quatro sistemas para um pedido; tudo que faz vai para a trilha."""

    def __init__(self, pedido_id: str, cliente: httpx.AsyncClient | None = None) -> None:
        self.pedido_id = pedido_id
        self._cliente = cliente

    async def __aenter__(self) -> "Sistemas":
        if self._cliente is None:
            self._cliente = httpx.AsyncClient(base_url=SISTEMAS_URL, timeout=TIMEOUT)
            self._proprio = True
        return self

    async def __aexit__(self, *_: Any) -> None:
        if getattr(self, "_proprio", False) and self._cliente is not None:
            await self._cliente.aclose()

    # ------------------------------------------------------------------ base

    async def _chamar(self, sistema: str, metodo: str, caminho: str, **kwargs: Any) -> httpx.Response:
        """Uma chamada HTTP. Erro de rede e status transitório viram `Transitorio`."""
        assert self._cliente is not None
        detalhe: dict[str, Any] = {"sistema": sistema, "metodo": metodo, "caminho": caminho}
        if "json" in kwargs:
            detalhe["corpo"] = kwargs["json"]
        if "params" in kwargs:
            detalhe["params"] = kwargs["params"]
        try:
            resposta = await self._cliente.request(metodo, caminho, **kwargs)
        except httpx.HTTPError as erro:
            detalhe["resultado"] = f"erro de rede: {type(erro).__name__}"
            auditoria.registrar(self.pedido_id, "chamada_sistema", detalhe)
            raise Transitorio(detalhe["resultado"]) from erro
        detalhe["status"] = resposta.status_code
        detalhe["resultado"] = _descrever_status(resposta.status_code)
        auditoria.registrar(self.pedido_id, "chamada_sistema", detalhe)
        if resposta.status_code in TRANSITORIOS:
            raise Transitorio(f"{sistema} respondeu {resposta.status_code}")
        return resposta

    async def _insistir(self, descricao: str, tentativa: Callable[[], Awaitable[str]]) -> str:
        """Repete `tentativa` até ela concluir; cada tentativa revalida o estado."""
        espera = ESPERA_INICIAL
        for numero in range(1, MAX_TENTATIVAS + 1):
            try:
                return await tentativa()
            except Transitorio as erro:
                log.warning("%s: tentativa %d falhou (%s)", descricao, numero, erro)
                auditoria.registrar(
                    self.pedido_id,
                    "retentativa",
                    {"operacao": descricao, "tentativa": numero, "motivo": str(erro), "espera_s": espera},
                )
                await asyncio.sleep(espera)
                espera = min(espera * 2, ESPERA_MAXIMA)
        raise FalhaDefinitiva(f"{descricao}: {MAX_TENTATIVAS} tentativas sem sucesso")

    def _resultado(self, sistema: str, recurso: str, acao: str, resultado: str) -> dict[str, str]:
        item = {"sistema": sistema, "recurso": recurso, "acao": acao, "resultado": resultado}
        auditoria.registrar(self.pedido_id, f"acesso_{acao}", item)
        return item

    @staticmethod
    def _inesperado(sistema: str, resposta: httpx.Response) -> FalhaDefinitiva:
        return FalhaDefinitiva(f"{sistema}: resposta inesperada {resposta.status_code} {resposta.text[:200]}")

    # ------------------------------------------------------------- concessão

    async def criar_email(self, email: str) -> dict[str, str]:
        async def tentativa() -> str:
            r = await self._chamar("email", "POST", "/email/contas", json={"email": email})
            if r.status_code == 201:
                return "criado"
            if r.status_code == 409:  # já existe: tentativa anterior gravou e respondeu erro
                return "ja_existia"
            raise self._inesperado("email", r)

        return self._resultado("email", email, "concedido", await self._insistir(f"criar e-mail {email}", tentativa))

    async def adicionar_github(self, time: str, email: str) -> dict[str, str]:
        async def tentativa() -> str:
            r = await self._chamar("github", "PUT", f"/github/times/{time}/membros/{email}")
            if r.status_code == 200:
                return "ja_existia" if r.json().get("ja_era_membro") else "criado"
            raise self._inesperado("github", r)

        return self._resultado("github", time, "concedido", await self._insistir(f"github {time}", tentativa))

    async def adicionar_chat(self, canal: str, email: str) -> dict[str, str]:
        chave = f"{self.pedido_id}:{canal}:{email}"

        async def tentativa() -> str:
            if await self._membro_chat(canal, email):
                return "ja_existia"
            r = await self._chamar(
                "chat",
                "POST",
                f"/chat/canais/{canal}/membros",
                json={"email": email},
                headers={"Idempotency-Key": chave},
            )
            if r.status_code == 201:
                return "criado"
            if r.status_code == 200:  # a chave já tinha sido usada: devolveu o registro anterior
                return "ja_existia"
            raise self._inesperado("chat", r)

        return self._resultado("chat", canal, "concedido", await self._insistir(f"chat {canal}", tentativa))

    async def atribuir_nuvem(self, papel: str, email: str) -> dict[str, str]:
        async def tentativa() -> str:
            # Sem chave de idempotência: consulta antes de cada escrita.
            if any(a["papel"] == papel for a in await self._atribuicoes_nuvem(email)):
                return "ja_existia"
            r = await self._chamar("nuvem", "POST", "/nuvem/papeis", json={"email": email, "papel": papel})
            if r.status_code == 201:
                return "criado"
            raise self._inesperado("nuvem", r)

        return self._resultado("nuvem", papel, "concedido", await self._insistir(f"nuvem {papel}", tentativa))

    # ------------------------------------------------------------- revogação

    async def remover_email(self, email: str) -> dict[str, str]:
        async def tentativa() -> str:
            r = await self._chamar("email", "DELETE", f"/email/contas/{email}")
            if r.status_code == 204:
                return "removido"
            if r.status_code == 404:
                return "nao_existia"
            raise self._inesperado("email", r)

        return self._resultado("email", email, "revogado", await self._insistir(f"remover e-mail {email}", tentativa))

    async def remover_github(self, time: str, email: str) -> dict[str, str] | None:
        async def tentativa() -> str:
            r = await self._chamar("github", "GET", f"/github/times/{time}/membros")
            if email not in r.json().get("membros", []):
                return "nao_existia"
            r = await self._chamar("github", "DELETE", f"/github/times/{time}/membros/{email}")
            if r.status_code == 204:
                return "removido"
            raise self._inesperado("github", r)

        resultado = await self._insistir(f"remover github {time}", tentativa)
        return None if resultado == "nao_existia" else self._resultado("github", time, "revogado", resultado)

    async def remover_chat(self, canal: str, email: str) -> dict[str, str] | None:
        async def tentativa() -> str:
            if not await self._membro_chat(canal, email):
                return "nao_existia"
            r = await self._chamar("chat", "DELETE", f"/chat/canais/{canal}/membros/{email}")
            if r.status_code == 204:
                return "removido"
            raise self._inesperado("chat", r)

        resultado = await self._insistir(f"remover chat {canal}", tentativa)
        return None if resultado == "nao_existia" else self._resultado("chat", canal, "revogado", resultado)

    async def remover_nuvem(self, email: str) -> list[dict[str, str]]:
        """Remove todas as atribuições da pessoa, uma a uma, até a consulta voltar vazia."""
        removidos: list[dict[str, str]] = []

        async def remover(atribuicao: dict[str, Any]) -> None:
            async def tentativa() -> str:
                r = await self._chamar("nuvem", "DELETE", f"/nuvem/papeis/{atribuicao['id']}")
                if r.status_code == 204:
                    return "removido"
                if r.status_code == 404:  # já tinha sido removida (gravou e respondeu erro)
                    return "removido"
                raise self._inesperado("nuvem", r)

            resultado = await self._insistir(f"remover nuvem {atribuicao['papel']}", tentativa)
            removidos.append(self._resultado("nuvem", atribuicao["papel"], "revogado", resultado))

        for _ in range(MAX_TENTATIVAS):
            atribuicoes = await self._insistir(f"listar nuvem {email}", lambda: self._atribuicoes_nuvem(email))
            if not atribuicoes:
                return removidos
            await asyncio.gather(*(remover(a) for a in atribuicoes))
        raise FalhaDefinitiva(f"nuvem: atribuições de {email} não zeraram")

    # --------------------------------------------------------------- leituras

    async def _membro_chat(self, canal: str, email: str) -> bool:
        r = await self._chamar("chat", "GET", f"/chat/canais/{canal}/membros")
        return any(reg["email"] == email for reg in r.json().get("registros", []))

    async def _atribuicoes_nuvem(self, email: str) -> list[dict[str, Any]]:
        r = await self._chamar("nuvem", "GET", "/nuvem/papeis", params={"email": email})
        return [a for a in r.json().get("atribuicoes", []) if a["email"] == email]


def _descrever_status(status: int) -> str:
    if status in TRANSITORIOS:
        return "falha transitória"
    if 200 <= status < 300:
        return "ok"
    return {404: "não encontrado", 409: "já existia"}.get(status, "erro")
