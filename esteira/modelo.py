"""Gemini com modelos de reserva.

No plano gratuito a cota é diária e por modelo (20 requisições/dia em alguns
modelos). `ESTEIRA_MODELO` aceita uma lista separada por vírgulas: se o modelo
da vez responder 429 (cota) ou 5xx (sobrecarga), a mesma requisição vai para o
próximo da lista, em vez de derrubar o pedido.

Cada modelo tem a sua própria instância de `Gemini` (e o seu cliente HTTP):
reaproveitar a mesma instância depois de um 429 deixava a chamada seguinte
presa no ADK 2.15.1.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator

from google.adk.models.base_llm import BaseLlm
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import errors, types
from pydantic import Field, PrivateAttr

log = logging.getLogger("esteira.modelo")

# Um modelo que não responde nesse tempo é trocado pelo próximo da lista.
LIMITE_POR_MODELO_S = 45


def _vale_trocar(erro: Exception) -> bool:
    codigo = getattr(erro, "code", None) or 0
    return isinstance(erro, errors.APIError) and (codigo == 429 or codigo >= 500)


class GeminiComReserva(BaseLlm):
    reservas: list[str] = Field(default_factory=list)
    _instancias: dict[str, Gemini] = PrivateAttr(default_factory=dict)

    def _gemini(self, nome: str) -> Gemini:
        if nome not in self._instancias:
            self._instancias[nome] = Gemini(model=nome)
        return self._instancias[nome]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False
    ) -> AsyncGenerator[LlmResponse, None]:
        modelos = [self.model, *self.reservas]
        for posicao, nome in enumerate(modelos):
            pedido = llm_request.model_copy(deep=True)
            pedido.model = nome
            if nome.startswith("gemini-3") and pedido.config is not None:
                # Extração simples: raciocínio baixo derruba a latência de dezenas de segundos para ~1 s.
                pedido.config.thinking_config = types.ThinkingConfig(thinking_level="low")
            try:
                async with asyncio.timeout(LIMITE_POR_MODELO_S):
                    respostas = [r async for r in self._gemini(nome).generate_content_async(pedido, stream)]
            except Exception as erro:
                if posicao == len(modelos) - 1 or not (_vale_trocar(erro) or isinstance(erro, TimeoutError)):
                    raise
                log.warning("modelo %s falhou (%r); tentando %s", nome, getattr(erro, "code", erro), modelos[posicao + 1])
                continue
            for resposta in respostas:
                yield resposta
            return


def criar_modelo(lista: str) -> GeminiComReserva:
    nomes = [n.strip() for n in lista.split(",") if n.strip()]
    return GeminiComReserva(model=nomes[0], reservas=nomes[1:])
