"""O agente que lê o pedido do RH. Ele só extrai; não decide acesso nenhum."""

from typing import Literal

from google.adk.agents import LlmAgent
from google.genai import types
from pydantic import BaseModel, Field

from esteira.config import MODELO
from esteira.modelo import criar_modelo


class PedidoExtraido(BaseModel):
    """Saída estruturada do agente: o que o texto diz, sem inventar nada."""

    tipo: Literal["admissao", "desligamento"] | None = Field(
        default=None, description="admissao ou desligamento; null se o texto não deixar claro"
    )
    pessoa: str | None = Field(default=None, description="nome completo da pessoa, como escrito")
    time: str | None = Field(default=None, description="id do time da referência, ou o nome como escrito se não estiver lá")
    cargo: str | None = Field(default=None, description="id do cargo da referência, ou o cargo como escrito")
    nivel: str | None = Field(default=None, description="id do nível da referência, ou o nível como escrito")


INSTRUCAO = """\
Você lê pedidos do RH da Nimbus, escritos em português, e devolve os dados do pedido em JSON.

Campos:
- tipo: "admissao" (entrada, contratação) ou "desligamento" (saída, demissão, último dia).
- pessoa: o nome completo da pessoa, exatamente como escrito (com acentos).
- time, cargo, nivel: só na admissão; no desligamento devolva null nesses três.

Você recebe junto do pedido uma referência com os ids válidos de times, cargos e níveis.
- Se o texto citar um time, cargo ou nível que corresponde a um item da referência, devolva o id dele.
  Considere variações de gênero e acento: "engenheira de software" é "engenheiro-de-software",
  "plena" é "pleno", "sênior" é "senior", "júnior" é "junior", "time de Dados" é "dados".
- Se o texto citar um time, cargo ou nível que NÃO está na referência, devolva o valor exatamente
  como escrito (por exemplo "Jurídico"). Nunca troque por outro item parecido da referência.
- Se o dado não aparece no texto, devolva null. Nunca invente nem deduza um valor que não foi dito.
- Datas de início ou de último dia não importam.

O pedido pode vir seguido de perguntas feitas ao RH e das respostas. Use as respostas para
completar ou corrigir o pedido; se duas respostas falarem do mesmo dado, vale a mais recente.
"""


def criar_leitor() -> LlmAgent:
    return LlmAgent(
        name="leitor_pedido",
        model=criar_modelo(MODELO),
        description="Transforma o pedido do RH em um pedido estruturado.",
        instruction=INSTRUCAO,
        output_schema=PedidoExtraido,
        include_contents="none",
        generate_content_config=types.GenerateContentConfig(temperature=0),
    )
