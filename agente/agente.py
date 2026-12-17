"""Agente "Central de Salas": host MCP por dentro, servidor A2A por fora.

Por fora: Agent Card em /.well-known/agent-card.json e endpoint JSON-RPC A2A v1.0
em /a2a (SendMessage, GetTask), via a2a-sdk.

Por dentro: cliente MCP oficial (SDK `mcp` v2, revisao 2026-07-28) falando
Streamable HTTP com o servidor-mcp. Sem LLM: o pedido chega em formato fixo e o
agente so traduz protocolo. Regra de sala (conflito, politica, alternativas) e
decisao do servidor MCP.

A ponte: quando o tools/call volta `input_required`, a Task vai para
TASK_STATE_INPUT_REQUIRED e o requestState fica guardado no agente, ligado ao id
da Task. Na continuacao, o agente repete o tools/call (id JSON-RPC novo, gerado
pelo cliente) com inputResponses e o requestState ecoado sem modificacao.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import socket
import sys
from dataclasses import dataclass
from typing import Any

import uvicorn
from a2a.helpers.proto_helpers import new_task_from_user_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.context import ServerCallContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import DefaultServerCallContextBuilder, create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore, TaskUpdater
from a2a.utils.constants import VERSION_HEADER
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentProvider,
    AgentSkill,
    Message,
    Part,
    Role,
    TaskState,
)
from mcp.client import Client
from mcp.shared.exceptions import MCPError
from mcp_types import (
    CallToolResult,
    ElicitResult,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
)
from starlette.applications import Starlette
from starlette.requests import Request

# ---------------------------------------------------------------------------
# Configuracao
# ---------------------------------------------------------------------------

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORT", "7300"))
URL_PUBLICA = os.environ.get("AGENTE_URL", f"http://{HOST}:{PORTA}").rstrip("/")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")
PROTOCOLO_MCP = "2026-07-28"
TOOL_RESERVA = "reservar_sala"
RESOURCE_POLITICA = "politica://uso"

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("agente")
for _ruidoso in ("httpx", "httpx2"):
    logging.getLogger(_ruidoso).setLevel(logging.WARNING)

# ---------------------------------------------------------------------------
# Trace context (W3C traceparent): o trace-id do cliente A2A atravessa a ponte
# ---------------------------------------------------------------------------

_TRACEPARENT = re.compile(r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


@dataclass(frozen=True)
class Trace:
    trace_id: str
    flags: str = "01"

    @classmethod
    def do_header(cls, valor: str | None) -> Trace | None:
        m = _TRACEPARENT.match((valor or "").strip().lower())
        if not m or m.group(2) == "0" * 32:
            return None
        return cls(trace_id=m.group(2), flags=m.group(4))

    @classmethod
    def novo(cls) -> Trace:
        return cls(trace_id=secrets.token_hex(16))

    def filho(self) -> str:
        """Mesmo trace-id, span-id novo para cada request MCP."""
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-{self.flags}"


# ---------------------------------------------------------------------------
# Host MCP
# ---------------------------------------------------------------------------


async def _sem_callback_de_elicitation(*_: Any, **__: Any) -> ElicitResult:
    """Nunca deve rodar: o agente usa `allow_input_required=True` e devolve a
    pergunta ao cliente A2A. Existe so para o cliente MCP declarar a capability
    de elicitation em form mode. Se algo chamar, recusa em vez de inventar resposta."""
    log.error("callback de elicitation chamado: o input_required deveria ter subido para a Task")
    return ElicitResult(action="cancel")


class HostMCP:
    """Um cliente MCP vivo (normal e recomendado); nenhum estado de protocolo entre chamadas.

    Cada request carrega `_meta` completo (protocolVersion, clientCapabilities com
    elicitation form, traceparent) e os headers espelhados (MCP-Protocol-Version,
    Mcp-Method, Mcp-Name), tudo emitido pelo transporte do SDK.
    """

    def __init__(self, url: str) -> None:
        self._client = Client(
            url,
            mode=PROTOCOLO_MCP,  # versao fixada: sem probe, sem handshake, sem sessao
            client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
            elicitation_callback=_sem_callback_de_elicitation,
            cache=None,  # toda descoberta vai ao servidor, sem resposta reaproveitada
        )
        self._tools: dict[str, Any] | None = None
        self._lock = asyncio.Lock()

    async def __aenter__(self) -> HostMCP:
        await self._client.__aenter__()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self._client.__aexit__(*exc)

    @staticmethod
    def _meta(trace: Trace) -> dict[str, Any]:
        return {"traceparent": trace.filho()}

    async def ferramentas(self, trace: Trace) -> dict[str, Any]:
        """Descoberta em runtime: tools/list antes da primeira chamada de tool."""
        async with self._lock:
            if self._tools is None:
                resultado = await self._client.session.list_tools(params=PaginatedRequestParams(_meta=self._meta(trace)))
                self._tools = {t.name: t for t in resultado.tools}
                log.info("tools descobertas via tools/list: %s", sorted(self._tools))
            return self._tools

    async def versao_politica(self, trace: Trace) -> str:
        """Le o resource politica://uso e extrai a versao da primeira linha."""
        resultado = await self._client.session.read_resource(RESOURCE_POLITICA, meta=self._meta(trace))
        texto = getattr(resultado.contents[0], "text", "") or ""
        primeira = texto.splitlines()[0] if texto else ""
        chave, _, valor = primeira.partition(":")
        if chave.strip() != "versao" or not valor.strip():
            raise RuntimeError(f"politica sem versao declarada na primeira linha: {primeira!r}")
        return valor.strip()

    async def chamar(
        self,
        nome: str,
        argumentos: dict[str, Any],
        trace: Trace,
        *,
        input_responses: dict[str, ElicitResult] | None = None,
        request_state: str | None = None,
    ) -> CallToolResult | InputRequiredResult:
        """tools/call cru: `input_required` volta para quem chamou, sem driver automatico.

        Cada chamada e um request novo, e o cliente atribui um id JSON-RPC novo a
        cada um, entao o retry nunca reaproveita o id do request inicial.
        """
        return await self._client.session.call_tool(
            nome,
            argumentos,
            meta=self._meta(trace),
            input_responses=input_responses,
            request_state=request_state,
            allow_input_required=True,
        )


# ---------------------------------------------------------------------------
# Pedido em formato fixo (sem LLM)
# ---------------------------------------------------------------------------

USO = "Pedido invalido. Use: reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
_PEDIDO = re.compile(r"^\s*reservar\s+(?P<resto>.+?)\s*$", re.IGNORECASE | re.DOTALL)
_ESCOLHA = re.compile(r"^\s*escolha\s*=\s*(?P<valor>\S+)\s*$", re.IGNORECASE)
RECUSAR = "recusar"


def interpretar_pedido(texto: str) -> dict[str, str] | None:
    m = _PEDIDO.match(texto)
    if not m:
        return None
    campos: dict[str, str] = {}
    for token in m.group("resto").split():
        chave, sep, valor = token.partition("=")
        if not sep or not chave or not valor:
            return None
        campos[chave] = valor
    return campos


def interpretar_escolha(texto: str) -> str | None:
    m = _ESCOLHA.match(texto)
    return m.group("valor") if m else None


# ---------------------------------------------------------------------------
# Estado da ponte: um pedido MCP interrompido, por Task
# ---------------------------------------------------------------------------


@dataclass
class Pausa:
    """O que o agente guarda enquanto a Task esta em INPUT_REQUIRED.

    `request_state` e opaco: guardado e ecoado byte a byte, nunca aberto nem
    exposto em resposta A2A. `campo` e `opcoes` vem do requestedSchema da
    elicitation (traducao de protocolo, nao regra de dominio).
    """

    tool: str
    argumentos: dict[str, Any]
    chave: str
    campo: str
    opcoes: list[str]
    request_state: str
    trace: Trace
    politica: str

    def linha_alternativas(self) -> str:
        return "alternativas: " + ", ".join(self.opcoes)


PAUSAS: dict[str, Pausa] = {}
"""Pausas indexadas pelo id da Task. Em memoria: nao precisa sobreviver a restart."""


def _texto_do_resultado(resultado: CallToolResult) -> str:
    return " ".join(getattr(c, "text", "") for c in resultado.content if getattr(c, "text", None)).strip()


def _pergunta(resultado: InputRequiredResult) -> tuple[str, str, list[str]]:
    """Extrai (chave, campo, opcoes) da unica elicitation form do input_required."""
    pedidos = resultado.input_requests or {}
    if len(pedidos) != 1:
        raise RuntimeError(f"esperava uma unica pergunta em inputRequests, vieram {len(pedidos)}")
    chave, pedido = next(iter(pedidos.items()))
    dump = pedido.model_dump(by_alias=True, mode="json", exclude_none=True)
    params_dump = dump.get("params") or {}
    if dump.get("method") != "elicitation/create" or params_dump.get("mode", "form") != "form":
        raise RuntimeError(f"pergunta nao suportada: {dump.get('method')} mode={params_dump.get('mode')}")
    propriedades = (params_dump.get("requestedSchema") or {}).get("properties") or {}
    if len(propriedades) != 1:
        raise RuntimeError("requestedSchema deveria ter uma unica propriedade")
    campo, schema = next(iter(propriedades.items()))
    opcoes = list(schema.get("enum") or ([schema["const"]] if "const" in schema else []))
    if not opcoes:
        raise RuntimeError("requestedSchema sem enum de alternativas")
    return chave, campo, [str(o) for o in opcoes]


# ---------------------------------------------------------------------------
# Executor A2A: onde a ponte acontece
# ---------------------------------------------------------------------------


class ExecutorDeReserva(AgentExecutor):
    def __init__(self, host: HostMCP) -> None:
        self.host = host

    @staticmethod
    def _trace_do_request(context: RequestContext) -> Trace | None:
        headers = (context.call_context.state or {}).get("headers") or {} if context.call_context else {}
        return Trace.do_header(headers.get("traceparent"))

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        texto = context.get_user_input().strip()
        tarefa = context.current_task

        if tarefa is None:
            # SendMessage sem taskId: Task nova, com id e contextId proprios.
            assert context.message is not None
            tarefa = new_task_from_user_message(context.message)
            await event_queue.enqueue_event(tarefa)  # TASK_STATE_SUBMITTED
            updater = TaskUpdater(event_queue, tarefa.id, tarefa.context_id)
            await updater.start_work()  # TASK_STATE_WORKING
            await self._novo_pedido(updater, texto, self._trace_do_request(context) or Trace.novo())
            return

        updater = TaskUpdater(event_queue, tarefa.id, tarefa.context_id)
        pausa = PAUSAS.get(tarefa.id)
        if tarefa.status.state != TaskState.TASK_STATE_INPUT_REQUIRED or pausa is None:
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, "Task sem pedido pendente para continuar.")
            return
        await self._continuar(updater, tarefa.id, pausa, texto, self._trace_do_request(context))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        tarefa = context.current_task
        if tarefa is not None:
            PAUSAS.pop(tarefa.id, None)
            await TaskUpdater(event_queue, tarefa.id, tarefa.context_id).cancel()

    # -- fluxo -------------------------------------------------------------

    async def _novo_pedido(self, updater: TaskUpdater, texto: str, trace: Trace) -> None:
        campos = interpretar_pedido(texto)
        if campos is None:
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, USO)
            return
        try:
            tools = await self.host.ferramentas(trace)
            tool = tools.get(TOOL_RESERVA)
            if tool is None:
                await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"O servidor MCP nao anuncia a tool {TOOL_RESERVA}.")
                return
            # Os argumentos seguem o inputSchema descoberto, nao uma lista fixa.
            propriedades = set((tool.input_schema or {}).get("properties", {}))
            obrigatorios = set((tool.input_schema or {}).get("required", []))
            faltando = sorted(obrigatorios - set(campos))
            if faltando:
                await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"{USO} (faltando: {', '.join(faltando)})")
                return
            argumentos = {k: v for k, v in campos.items() if k in propriedades}
            politica = await self.host.versao_politica(trace)
            resultado = await self.host.chamar(TOOL_RESERVA, argumentos, trace)
        except MCPError as e:
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"Erro do servidor MCP ({e.error.code}): {e.error.message}")
            return
        except Exception as e:  # rede, servidor fora do ar
            log.exception("falha falando com o servidor MCP")
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"Servidor MCP indisponivel: {type(e).__name__}")
            return
        await self._tratar_resultado(updater, TOOL_RESERVA, argumentos, trace, politica, resultado)

    async def _continuar(self, updater: TaskUpdater, task_id: str, pausa: Pausa, texto: str, trace: Trace | None) -> None:
        escolha = interpretar_escolha(texto)
        if escolha is None or (escolha != RECUSAR and escolha not in pausa.opcoes):
            # Escolha fora do enum: a Task continua pausada, com a mesma lista.
            await self._publicar(updater, TaskState.TASK_STATE_INPUT_REQUIRED, pausa.linha_alternativas())
            return

        await updater.start_work()
        if escolha == RECUSAR:
            resposta = ElicitResult(action="decline")
        else:
            resposta = ElicitResult(action="accept", content={pausa.campo: escolha})
        # Mesmo trace-id da Task; se a continuacao trouxe traceparent, ele manda.
        trace = trace or pausa.trace
        log.info("task=%s trace=%s retomando tools/call com action=%s", task_id, trace.trace_id, resposta.action)
        try:
            # A volta da ponte: mesmo tools/call, id JSON-RPC novo, mesma chave do
            # inputRequests e o requestState ecoado sem modificacao.
            resultado = await self.host.chamar(
                pausa.tool,
                pausa.argumentos,
                trace,
                input_responses={pausa.chave: resposta},
                request_state=pausa.request_state,
            )
        except MCPError as e:
            PAUSAS.pop(task_id, None)
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"Erro do servidor MCP ({e.error.code}): {e.error.message}")
            return
        except Exception as e:  # rede, servidor fora do ar
            PAUSAS.pop(task_id, None)
            log.exception("falha falando com o servidor MCP")
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, f"Servidor MCP indisponivel: {type(e).__name__}")
            return
        PAUSAS.pop(task_id, None)
        await self._tratar_resultado(updater, pausa.tool, pausa.argumentos, trace, pausa.politica, resultado)

    async def _tratar_resultado(
        self,
        updater: TaskUpdater,
        tool: str,
        argumentos: dict[str, Any],
        trace: Trace,
        politica: str,
        resultado: CallToolResult | InputRequiredResult,
    ) -> None:
        if isinstance(resultado, InputRequiredResult):
            # A ida da ponte: input_required do MCP vira TASK_STATE_INPUT_REQUIRED.
            try:
                chave, campo, opcoes = _pergunta(resultado)
            except RuntimeError as e:
                await self._publicar(updater, TaskState.TASK_STATE_FAILED, str(e))
                return
            if not resultado.request_state:
                await self._publicar(updater, TaskState.TASK_STATE_FAILED, "input_required sem requestState")
                return
            pausa = Pausa(tool, argumentos, chave, campo, opcoes, resultado.request_state, trace, politica)
            PAUSAS[updater.task_id] = pausa
            log.info(
                "task=%s trace=%s input_required -> TASK_STATE_INPUT_REQUIRED (chave=%s, opcoes=%s, requestState guardado: %d bytes)",
                updater.task_id, trace.trace_id, chave, opcoes, len(resultado.request_state),
            )
            await self._publicar(updater, TaskState.TASK_STATE_INPUT_REQUIRED, pausa.linha_alternativas())
            return

        if resultado.is_error:
            # Erro de execucao da tool: Task FAILED com a mensagem exata da tool.
            log.info("task=%s isError -> TASK_STATE_FAILED: %s", updater.task_id, _texto_do_resultado(resultado))
            await self._publicar(updater, TaskState.TASK_STATE_FAILED, _texto_do_resultado(resultado) or "Erro na tool")
            return

        dados = resultado.structured_content or {}
        if not dados.get("reservado"):
            motivo = dados.get("motivo") or "recusado"
            await self._publicar(updater, TaskState.TASK_STATE_CANCELED, f"Reserva nao realizada: {motivo}.")
            return

        reserva = {
            "reserva": dados.get("reserva"),
            "sala": dados.get("sala"),
            "inicio": dados.get("inicio"),
            "fim": dados.get("fim"),
            "responsavel": dados.get("responsavel"),
            "politica": politica,  # versao lida do resource politica://uso
        }
        await updater.add_artifact([Part(text=json.dumps(reserva, ensure_ascii=False))], name="reserva")
        await self._publicar(updater, TaskState.TASK_STATE_COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")

    @staticmethod
    async def _publicar(updater: TaskUpdater, estado: TaskState, texto: str) -> None:
        """Publica a mensagem do agente e leva a Task ao `estado`.

        No a2a-sdk a mensagem de status so entra no `history` quando a proxima
        atualizacao de status chega; a do estado final ficaria apenas em
        `status.message`. Para que ela tambem fique no historico da Task (como nos
        exemplos de wire), a mesma mensagem passa por um status WORKING antes do
        estado de destino.
        """
        mensagem: Message = updater.new_agent_message([Part(text=texto)])
        await updater.update_status(TaskState.TASK_STATE_WORKING, message=mensagem)
        await updater.update_status(estado, message=mensagem)


# ---------------------------------------------------------------------------
# Agent Card e app
# ---------------------------------------------------------------------------


def agent_card() -> AgentCard:
    return AgentCard(
        name="Central de Salas",
        description="Reserva salas de reuniao da Hill Valley Tech.",
        provider=AgentProvider(organization="Hill Valley Tech", url="https://hillvalley.example"),
        version="1.0.0",
        supported_interfaces=[AgentInterface(url=f"{URL_PUBLICA}/a2a", protocol_binding="JSONRPC", protocol_version="1.0")],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False, extended_agent_card=False),
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        skills=[
            AgentSkill(
                id="reservar-sala",
                name="Reservar sala",
                description="Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
                tags=["salas", "agenda"],
                input_modes=["text/plain"],
                output_modes=["text/plain"],
                examples=[
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            )
        ],
    )


class ContextoV1(DefaultServerCallContextBuilder):
    """O a2a-sdk interpreta request sem header `A2A-Version` como v0.3 (letra da spec)
    e recusa com -32009. Este agente so anuncia a interface 1.0 no card, entao quem
    o descobriu fala 1.0: na falta do header, assume 1.0. Header presente e respeitado."""

    def build(self, request: Request) -> ServerCallContext:
        contexto = super().build(request)
        headers = contexto.state.setdefault("headers", {})
        if not headers.get(VERSION_HEADER.lower()):
            headers[VERSION_HEADER.lower()] = "1.0"
        return contexto


def _sockets(host: str, porta: int) -> list[socket.socket]:
    """Escuta em 127.0.0.1 e, se possivel, em ::1: `localhost` no Windows tenta IPv6 primeiro."""
    enderecos = [(socket.AF_INET, host)]
    if host in ("127.0.0.1", "localhost") and socket.has_ipv6:
        enderecos.append((socket.AF_INET6, "::1"))
    abertos = []
    for familia, endereco in enderecos:
        try:
            s = socket.socket(familia, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((endereco if endereco != "localhost" else "127.0.0.1", porta))
            abertos.append(s)
        except OSError:
            if not abertos:
                raise
    return abertos


async def main() -> None:
    async with HostMCP(MCP_URL) as host:
        card = agent_card()
        handler = DefaultRequestHandler(agent_executor=ExecutorDeReserva(host), task_store=InMemoryTaskStore(), agent_card=card)
        app = Starlette(routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/a2a", context_builder=ContextoV1())])
        log.info("agente A2A em %s (card em /.well-known/agent-card.json), MCP em %s", URL_PUBLICA, MCP_URL)
        servidor = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        await servidor.serve(sockets=_sockets(HOST, PORTA))


if __name__ == "__main__":
    asyncio.run(main())
