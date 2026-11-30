"""Trilha de auditoria e registro dos pedidos, em SQLite (sobrevive a reinícios).

Duas tabelas:
- `pedidos`: a visão que a API devolve (situação, pendência aberta, pedido
  estruturado e acessos), atualizada a cada execução do workflow;
- `trilha`: eventos em ordem, cada um com horário, etapa e detalhe.
"""

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from esteira.config import BANCO_AUDITORIA

_trava = threading.Lock()
_conexao: sqlite3.Connection | None = None


def _db() -> sqlite3.Connection:
    global _conexao
    if _conexao is None:
        BANCO_AUDITORIA.parent.mkdir(parents=True, exist_ok=True)
        _conexao = sqlite3.connect(BANCO_AUDITORIA, check_same_thread=False, isolation_level=None)
        _conexao.execute("PRAGMA journal_mode=WAL")
        _conexao.execute(
            "CREATE TABLE IF NOT EXISTS pedidos (pedido_id TEXT PRIMARY KEY, dados TEXT NOT NULL)"
        )
        _conexao.execute(
            "CREATE TABLE IF NOT EXISTS trilha (seq INTEGER PRIMARY KEY AUTOINCREMENT,"
            " pedido_id TEXT NOT NULL, horario TEXT NOT NULL, etapa TEXT NOT NULL, detalhe TEXT NOT NULL)"
        )
        _conexao.execute("CREATE INDEX IF NOT EXISTS trilha_pedido ON trilha (pedido_id, seq)")
    return _conexao


def agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def registrar(pedido_id: str, etapa: str, detalhe: Any) -> None:
    """Acrescenta um item à trilha do pedido."""
    with _trava:
        _db().execute(
            "INSERT INTO trilha (pedido_id, horario, etapa, detalhe) VALUES (?, ?, ?, ?)",
            (pedido_id, agora(), etapa, json.dumps(detalhe, ensure_ascii=False, default=str)),
        )


def trilha(pedido_id: str) -> list[dict[str, Any]]:
    with _trava:
        linhas = _db().execute(
            "SELECT horario, etapa, detalhe FROM trilha WHERE pedido_id = ? ORDER BY seq", (pedido_id,)
        ).fetchall()
    return [{"horario": h, "etapa": e, "detalhe": json.loads(d)} for h, e, d in linhas]


def salvar_pedido(pedido_id: str, dados: dict[str, Any]) -> None:
    with _trava:
        _db().execute(
            "INSERT INTO pedidos (pedido_id, dados) VALUES (?, ?)"
            " ON CONFLICT(pedido_id) DO UPDATE SET dados = excluded.dados",
            (pedido_id, json.dumps(dados, ensure_ascii=False, default=str)),
        )


def carregar_pedido(pedido_id: str) -> dict[str, Any] | None:
    with _trava:
        linha = _db().execute("SELECT dados FROM pedidos WHERE pedido_id = ?", (pedido_id,)).fetchone()
    return json.loads(linha[0]) if linha else None
