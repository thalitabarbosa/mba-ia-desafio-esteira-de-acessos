"""Plugin de auditoria: registra na trilha as saídas dos nós e as pausas do workflow.

Observação: o enunciado avisa que a saída de um agente pode não chegar ao
plugin como saída de nó. No ADK 2.15.1 ela chega (etapa `saida_no` com
`leitor_pedido`), mas a trilha não depende disso: o nó de código
`conferir_pedido` grava o que o agente extraiu (`pedido_extraido`) e o pedido
já conferido no diretório (`pedido_estruturado`) direto na trilha.
"""

from typing import Any

from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event
from google.adk.plugins.base_plugin import BasePlugin

from esteira import auditoria

# Nós cuja saída vale guardar na trilha (os de sistema já gravam cada chamada).
NOS_AUDITADOS = {"leitor_pedido", "aplicar_decisao", "juntar_admissao", "juntar_desligamento"}


class AuditoriaPlugin(BasePlugin):
    def __init__(self) -> None:
        super().__init__(name="auditoria")

    async def on_event_callback(self, *, invocation_context: InvocationContext, event: Event) -> Event | None:
        pedido_id = invocation_context.session.id
        for chamada in event.get_function_calls():
            if chamada.name == "adk_request_input":
                args: dict[str, Any] = dict(chamada.args or {})
                auditoria.registrar(
                    pedido_id,
                    "pendencia_aberta",
                    {"id": chamada.id, "mensagem": args.get("message"), "dados": args.get("payload")},
                )
        if event.output is not None:
            caminho = event.node_info.path or ""
            no = caminho.rsplit("/", 1)[-1].split("@", 1)[0]
            if no in NOS_AUDITADOS:
                auditoria.registrar(pedido_id, "saida_no", {"no": no, "saida": event.output})
        return None
