"""Sobe a API em http://localhost:8000 (`uv run esteira-api` ou `uv run python -m esteira`)."""

import logging

import uvicorn

from esteira.config import API_PORTA


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    print(f"Esteira de acessos em http://localhost:{API_PORTA}")
    uvicorn.run("esteira.api:app", host="127.0.0.1", port=API_PORTA)


if __name__ == "__main__":
    main()
