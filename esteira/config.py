"""Configuração lida do ambiente (.env)."""

import os
from pathlib import Path

from dotenv import load_dotenv

RAIZ = Path(__file__).resolve().parent.parent
load_dotenv(RAIZ / ".env")

# Lista separada por vírgulas: o primeiro é o principal, os demais são reservas para 429/5xx.
MODELO = os.environ.get("ESTEIRA_MODELO", "gemini-3-flash-preview,gemini-3.1-flash-lite,gemini-2.5-flash")
SISTEMAS_URL = os.environ.get("NIMBUS_SISTEMAS_URL", "http://localhost:8100")
DIRETORIO_URL = os.environ.get("NIMBUS_DIRETORIO_URL", "http://localhost:8765/mcp")
API_PORTA = int(os.environ.get("ESTEIRA_PORTA", "8000"))

CAMINHO_POLITICA = RAIZ / "dados" / "politica.json"
PASTA_VAR = RAIZ / "var"
BANCO_SESSOES = PASTA_VAR / "esteira-sessoes.db"
BANCO_AUDITORIA = PASTA_VAR / "esteira-auditoria.db"

NOME_APP = "esteira_acessos"
USUARIO = "rh"
