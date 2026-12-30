import asyncio
import re
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime
from importlib.metadata import version
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response, status
from fastapi.responses import JSONResponse, PlainTextResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from junos_exporter.cluster import (
    UNREACHABLE_HEADER,
    Cluster,
    RateLimiter,
    ScrapeCache,
)
from junos_exporter.config import Config, Query, QueryField, logger
from junos_exporter.connector import ConnecterBuilder, Connector, closing
from junos_exporter.errors import (
    DeviceError,
    ExporterError,
    ForwardTimeoutError,
    RpcError,
    UnreachableError,
)
from junos_exporter.exporter import Exporter, ExporterBuilder
from junos_exporter.parser import Parser

ARG = re.compile(r"args\[(.+)\]")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    config = Config()
    app.state.timeout = config.timeout
    app.state.probes = config.probes
    queries = {name: (query, Parser(query)) for name, query in config.queries.items()}
    app.state.queries = {
        name: {query: queries[query] for query in module.queries}
        for name, module in config.modules.items()
    }
    app.state.exporter = ExporterBuilder(config)
    app.state.connector = ConnecterBuilder(config)
    app.state.cluster = Cluster(config)
    app.state.cache = (
        ScrapeCache(config.probe_cache_ttl)
        if config.peers or config.probe_cache_ttl
        else None
    )
    app.state.query_limiter = RateLimiter(config.query_rate_limit)
    yield
    await app.state.cluster.client.aclose()
    if closing:
        await asyncio.wait(closing)


app = FastAPI(
    title="junos-exporter", version=version("junos-exporter"), lifespan=lifespan
)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> PlainTextResponse:
    return PlainTextResponse(content=str(exc.detail), status_code=exc.status_code)


@app.exception_handler(ExporterError)
@app.exception_handler(DeviceError)
@app.exception_handler(RpcError)
async def error_handler(request: Request, exc: Exception) -> PlainTextResponse:
    return PlainTextResponse(
        content=str(exc), status_code=status.HTTP_500_INTERNAL_SERVER_ERROR
    )


def get_connector(target: str, credential: str = "default") -> Connector:
    return app.state.connector.build(target, credential)


@app.get("/probe", tags=["exporter"], response_class=PlainTextResponse)
async def probe(
    request: Request,
    target: str,
    connector: Annotated[Connector, Depends(get_connector)],
    credential: str = "default",
    module: str = "default",
) -> Response:
    deadline = asyncio.get_running_loop().time() + app.state.timeout
    exporter: Exporter = app.state.exporter.build(module)
    cluster: Cluster = app.state.cluster
    cache: ScrapeCache | None = app.state.cache
    try:
        forwarded = await cluster.forward(request, "/probe", target, deadline)
        if forwarded is not None:
            return forwarded
        try:
            if cache is None:
                return PlainTextResponse(await scrape(exporter, connector, deadline))
            return PlainTextResponse(
                await cache.get(
                    (target, module, credential),
                    lambda: scrape(exporter, connector, deadline),
                )
            )
        except UnreachableError:
            forwarded = await cluster.forward(
                request, "/probe", target, deadline, after_self=True
            )
            if forwarded is not None:
                return forwarded
            return PlainTextResponse(exporter.down(), headers={UNREACHABLE_HEADER: "1"})
    except ForwardTimeoutError:
        return PlainTextResponse(exporter.down())


async def scrape(exporter: Exporter, connector: Connector, deadline: float) -> str:
    try:
        async with connector.session(deadline):
            return await exporter.collect(connector)
    except TimeoutError:
        logger.error(
            f"Request timeout(Target: {connector.target}, Timeout: {app.state.timeout})"
        )
        return exporter.down()
    except UnreachableError:
        raise
    except DeviceError:
        return exporter.down()


def resolve_args(query: Query, given: dict[str, str]) -> dict[str, str | bool]:
    args: dict[str, str | bool] = {}
    for name, key in query.arg_names.items():
        default = query.args[key]
        value = given.get(name, default)
        if value is None:
            raise ValueError(f"args({name}) is required")
        if isinstance(default, bool) and isinstance(value, str):
            if value not in ("true", "false"):
                raise ValueError(f"args({name}) must be true or false")
            value = value == "true"
        if value != "":
            args[key] = value
    return args


def to_fields(record: dict[str, str], fields: list[QueryField]) -> dict[str, str]:
    result = {}
    for field in fields:
        result[field.name] = ""
        if field.key not in record:
            continue
        value = record[field.key]
        if field.regex is not None:
            match = field.regex.match(value)
            if match is None:
                continue
            value = match.group(1) if field.regex.groups else match.group()
        if field.value_transform is not None:
            value = field.value_transform.get(
                value, field.value_transform.get("_", value)
            )
        result[field.name] = value
    return result


@app.get(
    "/query",
    tags=["query"],
    openapi_extra={
        "parameters": [
            {
                "name": "args",
                "in": "query",
                "required": False,
                "style": "deepObject",
                "explode": True,
                "schema": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
                "description": 'Query args. e.g. {"interface_name": "ge-0/0/0"} is sent as args[interface_name]=ge-0/0/0. Booleans are "true" or "false".',
            }
        ]
    },
)
async def query(
    request: Request,
    target: str,
    queries: str,
    credential: str = "default",
    module: str = "default",
) -> Response:
    deadline = asyncio.get_running_loop().time() + app.state.timeout

    def error(status_code: int, errors: dict[str, str]) -> JSONResponse:
        return JSONResponse(
            {"target": target, "errors": errors}, status_code=status_code
        )

    if module not in app.state.queries:
        logger.error(f"Module is not defined(Module: {module})")
        return error(
            status.HTTP_400_BAD_REQUEST,
            {"_request": f"Module is not defined(Module: {module})"},
        )
    defined: dict[str, tuple[Query, Parser]] = app.state.queries[module]
    names = list(dict.fromkeys(n for n in queries.split(",") if n))
    given = {
        m[1]: v for k, v in request.query_params.items() if (m := ARG.fullmatch(k))
    }

    errors: dict[str, str] = {}
    if not names:
        errors["_request"] = "queries is empty"
    known = {k for n in names if n in defined for k in defined[n][0].arg_names}
    if unknown := sorted(given.keys() - known):
        errors["_request"] = f"args({', '.join(unknown)}) is not defined in the queries"
    resolved = {}
    for name in names:
        if name not in defined:
            errors[name] = f"query is not defined in the module({module})"
            continue
        try:
            resolved[name] = resolve_args(defined[name][0], given)
        except ValueError as e:
            errors[name] = str(e)
    if errors:
        return error(status.HTTP_400_BAD_REQUEST, errors)

    try:
        connector: Connector = app.state.connector.build(target, credential)
    except ExporterError as e:
        return error(status.HTTP_400_BAD_REQUEST, {"_request": str(e)})

    try:
        forwarded = await app.state.cluster.forward(request, "/query", target, deadline)
    except ForwardTimeoutError as e:
        return error(status.HTTP_504_GATEWAY_TIMEOUT, {"_target": str(e)})
    if forwarded is not None:
        return forwarded

    if retry_after := app.state.query_limiter.acquire(target):
        logger.warning(
            f"Query rate limit exceeded(Target: {target}, Retry-After: {retry_after})"
        )
        response = error(
            status.HTTP_429_TOO_MANY_REQUESTS,
            {"_target": f"Query rate limit exceeded(Retry-After: {retry_after})"},
        )
        response.headers["Retry-After"] = str(retry_after)
        return response

    invalid: list[str] = []

    async def run() -> dict[str, list[dict[str, str]]]:
        results = {}
        for name in names:
            query, parser = defined[name]
            try:
                reply = await connector.get(
                    name, query.model_copy(update={"args": resolved[name]})
                )
            except RpcError as e:
                logger.error(
                    f"Could not get rpc reply(Target: {connector.target}, Query: {name}, RpcError: {e})"
                )
                errors[name] = str(e)
                continue
            if errors:
                continue
            try:
                records = parser.parse(reply)
            except ValueError as e:
                logger.error(
                    f"Could not parse rpc reply(Target: {connector.target}, Query: {name}, Error: {e})"
                )
                errors[name] = str(e)
                invalid.append(name)
                continue
            fields = (to_fields(r, query.fields) for r in records)
            results[name] = [r for r in fields if any(r.values())]
        return results

    collected_at = datetime.now().astimezone().isoformat(timespec="seconds")
    try:
        async with connector.session(deadline):
            results = await run()
    except TimeoutError:
        logger.error(
            f"Request timeout(Target: {connector.target}, Timeout: {app.state.timeout})"
        )
        return error(
            status.HTTP_504_GATEWAY_TIMEOUT,
            {"_target": f"Request timeout(Timeout: {app.state.timeout})"},
        )
    except UnreachableError as e:
        try:
            forwarded = await app.state.cluster.forward(
                request, "/query", target, deadline, after_self=True
            )
        except ForwardTimeoutError as timeout:
            return error(status.HTTP_504_GATEWAY_TIMEOUT, {"_target": str(timeout)})
        if forwarded is not None:
            return forwarded
        response = error(status.HTTP_502_BAD_GATEWAY, {"_target": str(e)})
        response.headers[UNREACHABLE_HEADER] = "1"
        return response
    except DeviceError as e:
        return error(status.HTTP_502_BAD_GATEWAY, {"_target": str(e)})
    if invalid:
        return error(status.HTTP_500_INTERNAL_SERVER_ERROR, errors)
    if errors:
        return error(status.HTTP_502_BAD_GATEWAY, errors)

    return JSONResponse(
        {"target": target, "collected_at": collected_at, "queries": results}
    )
