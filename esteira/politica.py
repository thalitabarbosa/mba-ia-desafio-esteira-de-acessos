"""Garantia 1: a lista de acessos sai da política, aplicada em código.

Nada aqui depende do modelo. O agente só entrega time e nível já conferidos
no diretório; daqui em diante, quem decide o que a pessoa recebe é
`dados/politica.json`.
"""

import json
import unicodedata
from dataclasses import asdict, dataclass
from functools import cache
from typing import Any

from esteira.config import CAMINHO_POLITICA

SISTEMAS = ("email", "github", "chat", "nuvem")

# Chave da política para cada sistema que recebe uma lista de recursos.
CHAVE_POR_SISTEMA = {"github": "times_github", "chat": "canais", "nuvem": "papeis_nuvem"}


@dataclass(frozen=True)
class Acesso:
    sistema: str  # email, github, chat ou nuvem
    recurso: str  # endereço de e-mail, time do GitHub, canal ou papel na nuvem
    sensivel: bool = False

    def como_dict(self) -> dict[str, Any]:
        return asdict(self)


@cache
def carregar_politica() -> dict[str, Any]:
    with CAMINHO_POLITICA.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


def _sem_acento(texto: str) -> str:
    decomposto = unicodedata.normalize("NFKD", texto)
    return "".join(c for c in decomposto if not unicodedata.combining(c))


def email_corporativo(nome_completo: str) -> str:
    """Regra 3: primeiro nome e último sobrenome, minúsculas, sem acentos, com ponto."""
    partes = [p for p in _sem_acento(nome_completo).lower().split() if p.isalpha() or "-" in p]
    if len(partes) < 2:
        raise ValueError(f"nome sem sobrenome: {nome_completo!r}")
    return f"{partes[0]}.{partes[-1]}@nimbus.dev"


def acessos_da_admissao(email: str, time: str, nivel: str) -> list[Acesso]:
    """Regra 1: soma de `todos`, do bloco do time e do bloco do nível, sem repetir."""
    politica = carregar_politica()
    if time not in politica["por_time"] or nivel not in politica["por_nivel"]:
        raise ValueError(f"time ou nível fora da política: {time}, {nivel}")
    camadas = (politica.get("todos", {}), politica["por_time"][time], politica["por_nivel"][nivel])
    sensiveis = politica.get("sensiveis", {})

    acessos: list[Acesso] = []
    if any(camada.get("email", False) for camada in camadas):
        acessos.append(Acesso("email", email))
    for sistema, chave in CHAVE_POR_SISTEMA.items():
        recursos = dict.fromkeys(r for camada in camadas for r in camada.get(chave, []))
        for recurso in recursos:
            acessos.append(Acesso(sistema, recurso, recurso in sensiveis.get(chave, [])))
    return acessos


def recursos_conhecidos(sistema: str) -> list[str]:
    """Todos os times ou canais que aparecem em qualquer bloco da política (para revogar)."""
    politica = carregar_politica()
    chave = CHAVE_POR_SISTEMA[sistema]
    blocos = [politica.get("todos", {}), *politica["por_time"].values(), *politica["por_nivel"].values()]
    blocos.append(politica.get("sensiveis", {}))
    return list(dict.fromkeys(r for bloco in blocos for r in bloco.get(chave, [])))
