"""Servidor MCP "central-de-salas" (Streamable HTTP, revisao 2026-07-28).

Expoe tres tools (listar_salas, consultar_disponibilidade, reservar_sala) e o
resource politica://uso. A tool de reserva implementa o ciclo de MRTR: quando o
intervalo conflita, devolve `InputRequiredResult` com uma elicitation em form
mode e um `requestState` que o `RequestStateBoundary` do SDK sela (AES-256-GCM,
chave de REQUEST_STATE_SECRET, expiracao e amarracao aos argumentos).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import sys
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any

import uvicorn
from mcp_types import (
    INVALID_PARAMS,
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)
from pydantic import BaseModel

from mcp.server.context import CallNext, HandlerResult, ServerRequestContext
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.request_state import RequestStateSecurity
from mcp.shared.exceptions import MCPError

# ---------------------------------------------------------------------------
# Configuracao
# ---------------------------------------------------------------------------

RAIZ = Path(__file__).resolve().parent.parent
DADOS = Path(os.environ.get("DADOS_DIR", RAIZ / "dados"))
PORTA = int(os.environ.get("MCP_PORT", "7301"))
HOST = os.environ.get("MCP_HOST", "127.0.0.1")
# Validade do requestState: 10 minutos (o enunciado pede entre 5 e 30).
REQUEST_STATE_TTL = float(os.environ.get("REQUEST_STATE_TTL", "600"))

logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("central-de-salas")


def _segredo() -> str:
    """A chave de integridade vem SO do ambiente. Sem fallback no codigo."""
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(segredo.encode()) < 32:
        sys.exit(
            "REQUEST_STATE_SECRET ausente ou curto (minimo 32 bytes). Gere com:\n"
            '  python -c "import secrets; print(secrets.token_hex(32))"'
        )
    return segredo


# ---------------------------------------------------------------------------
# Dominio (deliberadamente simples: tudo em memoria)
# ---------------------------------------------------------------------------

FUSO = timezone(timedelta(hours=-3))
ABERTURA, FECHAMENTO = time(8, 0), time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAX_ALTERNATIVAS = 3

SALAS: list[dict[str, Any]] = json.loads((DADOS / "salas.json").read_text(encoding="utf-8"))
SALAS_POR_ID = {s["id"]: s for s in SALAS}
RESERVAS: list[dict[str, Any]] = json.loads((DADOS / "reservas.json").read_text(encoding="utf-8"))
POLITICA_TEXTO = (DADOS / "politica-de-uso.md").read_text(encoding="utf-8")
POLITICA_VERSAO = POLITICA_TEXTO.splitlines()[0].split(":", 1)[1].strip()

ERRO_SALA = "Sala inexistente: {}"
ERRO_JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
ERRO_DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"
ERRO_INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
ERRO_SEM_ALTERNATIVA = "Sem alternativas disponiveis no intervalo"


def _instante(valor: str) -> datetime:
    try:
        dt = datetime.fromisoformat(valor)
    except ValueError:
        raise ToolError(f"Data/hora invalida: {valor}") from None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=FUSO)
    return dt


def validar(sala: str, inicio: str, fim: str) -> tuple[datetime, datetime]:
    """Aplica as validacoes de sala e de politica. Levanta ToolError (isError: true)."""
    if sala not in SALAS_POR_ID:
        raise ToolError(ERRO_SALA.format(sala))
    ini, fi = _instante(inicio), _instante(fim)
    if fi <= ini:
        raise ToolError(ERRO_INTERVALO)
    ini_local, fim_local = ini.astimezone(FUSO), fi.astimezone(FUSO)
    abertura = datetime.combine(ini_local.date(), ABERTURA, tzinfo=FUSO)
    fechamento = datetime.combine(ini_local.date(), FECHAMENTO, tzinfo=FUSO)
    if ini_local < abertura or fim_local > fechamento:
        raise ToolError(ERRO_JANELA)
    if fi - ini > DURACAO_MAXIMA:
        raise ToolError(ERRO_DURACAO)
    return ini, fi


def conflitos(sala: str, ini: datetime, fi: datetime) -> list[dict[str, Any]]:
    return [
        r
        for r in RESERVAS
        if r["sala"] == sala and _instante(r["inicio"]) < fi and ini < _instante(r["fim"])
    ]


def alternativas(sala: str, ini: datetime, fi: datetime) -> list[str]:
    """Salas livres com capacidade >= a pedida, ate 3, por (capacidade, id)."""
    capacidade = SALAS_POR_ID[sala]["capacidade"]
    candidatas = [
        s
        for s in SALAS
        if s["id"] != sala and s["capacidade"] >= capacidade and not conflitos(s["id"], ini, fi)
    ]
    candidatas.sort(key=lambda s: (s["capacidade"], s["id"]))
    return [s["id"] for s in candidatas[:MAX_ALTERNATIVAS]]


def criar_reserva(sala: str, inicio: str, fim: str, responsavel: str) -> dict[str, Any]:
    proximo = max((int(r["id"].split("-")[1]) for r in RESERVAS), default=0) + 1
    reserva = {"id": f"res-{proximo:04d}", "sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
    RESERVAS.append(reserva)
    log.info("reserva criada %s", json.dumps(reserva, ensure_ascii=False))
    return reserva


# ---------------------------------------------------------------------------
# Schemas de saida (viram outputSchema; structuredContent e validado contra eles)
# ---------------------------------------------------------------------------


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


# ---------------------------------------------------------------------------
# Servidor MCP
# ---------------------------------------------------------------------------

mcp = MCPServer(
    name="central-de-salas",
    version="1.0.0",
    # Utilitario do SDK: sela o requestState com AES-256-GCM (integridade +
    # confidencialidade), carimba exp = agora + ttl e amarra o token ao metodo,
    # a tool e ao digest dos argumentos. Qualquer adulteracao vira -32602.
    request_state_security=RequestStateSecurity(keys=[_segredo()], ttl=REQUEST_STATE_TTL),
)


async def registrar_request(ctx: ServerRequestContext[Any, Any], call_next: CallNext) -> HandlerResult:
    """Middleware de log: metodo, id e traceparent de cada request, no stderr."""
    meta = (ctx.params or {}).get("_meta") or {}
    traceparent = meta.get("traceparent") if isinstance(meta, dict) else None
    alvo = (ctx.params or {}).get("name") or (ctx.params or {}).get("uri") or ""
    caps = meta.get("io.modelcontextprotocol/clientCapabilities") if isinstance(meta, dict) else None
    retry = " retry=sim" if (ctx.params or {}).get("requestState") is not None else ""
    http = getattr(ctx, "request", None)
    cabecalhos = getattr(http, "headers", None) or {}
    espelho = {h: cabecalhos.get(h) for h in ("mcp-protocol-version", "mcp-method", "mcp-name") if cabecalhos.get(h)}
    log.info(
        "request method=%s id=%s name=%s traceparent=%s clientCapabilities=%s headers=%s%s",
        ctx.method,
        ctx.request_id,
        alvo,
        traceparent,
        json.dumps(caps, separators=(",", ":")),
        json.dumps(espelho, separators=(",", ":")),
        retry,
    )
    try:
        resultado = await call_next(ctx)
    except MCPError as e:
        log.info("response id=%s error=%s %s", ctx.request_id, e.error.code, e.error.message)
        raise
    tipo = resultado.get("resultType") if isinstance(resultado, dict) else getattr(resultado, "result_type", None)
    log.info("response id=%s resultType=%s", ctx.request_id, tipo or "complete")
    return resultado


# O log fica do lado de fora de tudo (inclusive do RequestStateBoundary), para
# registrar tambem os requests que serao rejeitados.
mcp.middleware.insert(0, registrar_request)


@mcp.tool(description="Lista todas as salas com capacidade e recursos.")
def listar_salas() -> ListaDeSalas:
    return ListaDeSalas(salas=[SalaOut(**s) for s in SALAS])


@mcp.tool(description="Diz se uma sala esta livre no intervalo, e quais reservas conflitam.")
def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
    ini, fi = validar(sala, inicio, fim)
    encontrados = conflitos(sala, ini, fi)
    return Disponibilidade(
        sala=sala,
        livre=not encontrados,
        conflitos=[ConflitoOut(**{k: r[k] for k in ("id", "inicio", "fim", "responsavel")}) for r in encontrados],
    )


# ---------------------------------------------------------------------------
# reservar_sala e o ciclo de MRTR
# ---------------------------------------------------------------------------

CHAVE_ESCOLHA = "escolha_de_sala"
"""Chave da unica entrada de inputRequests. Atribuida pelo servidor; o cliente a devolve."""

MENSAGEM_ESCOLHA = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."
VERSAO_ESTADO = 1


def _cliente_aceita_form(ctx: Context) -> bool:
    """Capability lida do `_meta` DESTE request (sem sessao, sem inferir de request anterior).

    `elicitation: {form: {}}` declara form mode. Um `elicitation: {}` sem modos e a
    forma anterior a existencia de modos e conta como form; `{url: {}}` sozinho nao.
    """
    caps = ctx.client_capabilities
    elicitation = caps.elicitation if caps is not None else None
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


def _perguntar(ctx: Context, pedido: dict[str, str], ini: datetime, fi: datetime) -> InputRequiredResult:
    """Termina a resposta pedindo informacao: nao existe canal de volta no transporte stateless.

    O requestState carrega tudo o que o retry precisa (o pedido original e as
    alternativas oferecidas). O servidor nao guarda nada entre as rodadas; o
    RequestStateBoundary do SDK sela este texto antes de ele sair.
    """
    opcoes = alternativas(pedido["sala"], ini, fi)
    if not opcoes:
        raise ToolError(ERRO_SEM_ALTERNATIVA)
    if not _cliente_aceita_form(ctx):
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message=f"Client did not declare the form elicitation capability required by {CHAVE_ESCOLHA!r}",
            data={"requiredCapabilities": {"elicitation": {"form": {}}}},
        )
    schema = {
        "type": "object",
        "properties": {
            "sala": {"type": "string", "title": "Sala", "description": "Sala alternativa escolhida", "enum": opcoes}
        },
        "required": ["sala"],
    }
    estado = {"v": VERSAO_ESTADO, "pedido": pedido, "opcoes": opcoes}
    return InputRequiredResult(
        input_requests={
            CHAVE_ESCOLHA: ElicitRequest(params=ElicitRequestFormParams(message=MENSAGEM_ESCOLHA, requested_schema=schema))
        },
        request_state=json.dumps(estado, separators=(",", ":"), ensure_ascii=False),
    )


def _estado_selado(texto: str) -> dict[str, Any]:
    """O texto ja chega verificado e aberto pelo RequestStateBoundary (integridade,
    expiracao, metodo, tool e digest dos argumentos). Aqui so se checa a forma."""
    try:
        estado = json.loads(texto)
        pedido, opcoes = estado["pedido"], estado["opcoes"]
        if estado.get("v") != VERSAO_ESTADO or not isinstance(pedido, dict) or not isinstance(opcoes, list):
            raise ValueError
        return estado
    except (ValueError, KeyError, TypeError):
        raise MCPError(code=INVALID_PARAMS, message="Invalid or expired requestState") from None


def _concluir(pedido: dict[str, str], sala: str) -> ReservaOut:
    reserva = criar_reserva(sala, pedido["inicio"], pedido["fim"], pedido["responsavel"])
    return ReservaOut(
        reserva=reserva["id"],
        reservado=True,
        sala=sala,
        inicio=pedido["inicio"],
        fim=pedido["fim"],
        responsavel=pedido["responsavel"],
        politica=POLITICA_VERSAO,
    )


@mcp.tool(description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.")
def reservar_sala(sala: str, inicio: str, fim: str, responsavel: str, ctx: Context) -> ReservaOut | InputRequiredResult:
    if ctx.request_state is None:
        # Rodada inicial.
        pedido = {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel}
        ini, fi = validar(sala, inicio, fim)
        if not conflitos(sala, ini, fi):
            return _concluir(pedido, sala)
        return _perguntar(ctx, pedido, ini, fi)

    # Retry: o pedido e reconstruido do requestState, nunca dos argumentos reenviados.
    # (O boundary ja recusa argumentos que divergem do digest selado; usar os
    # valores selados e a segunda trava.)
    estado = _estado_selado(ctx.request_state)
    pedido = estado["pedido"]
    resposta = (ctx.input_responses or {}).get(CHAVE_ESCOLHA)
    if not isinstance(resposta, ElicitResult):
        raise MCPError(code=INVALID_PARAMS, message=f"inputResponses sem resposta de elicitation para {CHAVE_ESCOLHA!r}")
    if resposta.action in ("decline", "cancel"):
        # Recusa nao e erro: conclui sem reservar.
        return ReservaOut(reservado=False, motivo="recusado" if resposta.action == "decline" else "cancelado")
    escolhida = (resposta.content or {}).get("sala")
    if escolhida not in estado["opcoes"]:
        raise MCPError(code=INVALID_PARAMS, message="A sala escolhida nao esta entre as alternativas oferecidas")
    ini, fi = validar(escolhida, pedido["inicio"], pedido["fim"])
    if conflitos(escolhida, ini, fi):
        # A alternativa foi ocupada entre as rodadas: pergunta de novo, com a lista atual.
        return _perguntar(ctx, pedido, *validar(pedido["sala"], pedido["inicio"], pedido["fim"]))
    return _concluir(pedido, escolhida)


@mcp.resource("politica://uso", name="politica-de-uso", description="Politica de uso das salas.", mime_type="text/markdown")
def politica_de_uso() -> str:
    return POLITICA_TEXTO


def _sockets(host: str, porta: int) -> list[socket.socket]:
    """Escuta em 127.0.0.1 e, se possivel, em ::1: `localhost` no Windows tenta IPv6 primeiro."""
    enderecos = [(socket.AF_INET, "127.0.0.1" if host == "localhost" else host)]
    if host in ("127.0.0.1", "localhost") and socket.has_ipv6:
        enderecos.append((socket.AF_INET6, "::1"))
    abertos = []
    for familia, endereco in enderecos:
        try:
            s = socket.socket(familia, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((endereco, porta))
            abertos.append(s)
        except OSError:
            if not abertos:
                raise
    return abertos


def main() -> None:
    app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, host=HOST)
    log.info("central-de-salas ouvindo em http://%s:%d/mcp (politica %s)", HOST, PORTA, POLITICA_VERSAO)
    servidor = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    servidor.run(sockets=_sockets(HOST, PORTA))


if __name__ == "__main__":
    main()
