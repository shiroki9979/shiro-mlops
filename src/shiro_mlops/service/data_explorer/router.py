"""HTTP adapter for the trusted-network Data Explorer read surface."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from enum import StrEnum
from inspect import Parameter, Signature, cleandoc
from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BeforeValidator, WithJsonSchema
from sqlalchemy.engine import Engine
from sqlalchemy.exc import SQLAlchemyError

from shiro_mlops.service.data_explorer.access import is_data_explorer_enabled
from shiro_mlops.service.data_explorer.cursor import CursorError
from shiro_mlops.service.data_explorer.dataset_query import DatasetQuery
from shiro_mlops.service.data_explorer.datasets import DATASETS, Dataset
from shiro_mlops.service.data_explorer.datasets.definition import Filter, Flag, OneOf
from shiro_mlops.service.data_explorer.errors import DatabaseUnavailableError, ExplorerQueryError
from shiro_mlops.service.data_explorer.query import MAX_LIMIT
from shiro_mlops.service.data_explorer.schemas import (
    ListEnvelope,
    SeriesResponse,
    StatusResponse,
)
from shiro_mlops.service.data_explorer.series import (
    GROUP_BY_PARAM,
    Agg,
    Bucket,
    SeriesOptions,
    TooManyPointsError,
)

router = APIRouter(tags=["data-explorer"])
logger = logging.getLogger(__name__)


def _empty_reads_as(default: object) -> BeforeValidator:
    """A declared parameter sent empty reads as not given (rest-api.md §5.1), so the type
    validation FastAPI runs on it must see the default instead of an empty string."""
    return BeforeValidator(lambda value: default if value == "" else value)


def _without_empty_values(values: object) -> object:
    """`fields=` arrives as `[""]`; an empty repeat reads as not given, as any empty value does."""
    if not isinstance(values, list):
        return values
    return [value for value in values if value != ""] or None


_EMPTY_DROPPED = BeforeValidator(_without_empty_values)


def _engine(request: Request) -> Engine:
    engine: Engine = request.app.state.repository.engine
    return engine


def _ensure_enabled() -> None:
    if not is_data_explorer_enabled():
        raise HTTPException(status_code=404, detail="Data Explorer is not enabled")


def _query_params(request: Request) -> dict[str, str]:
    """Last value of each query parameter, empty ones included so an undeclared one is still
    rejected; series read `fields` separately as a list."""
    return dict(request.query_params)


@contextmanager
def _explorer_errors() -> Iterator[None]:
    """Map the query layer's refusals to HTTP once for every endpoint."""
    try:
        yield
    except CursorError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except TooManyPointsError as exc:
        suggested = exc.suggested_bucket.value if exc.suggested_bucket else None
        raise HTTPException(
            status_code=422, detail={"message": str(exc), "suggested_bucket": suggested}
        ) from exc
    except ExplorerQueryError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (DatabaseUnavailableError, SQLAlchemyError) as exc:
        _log_persistence_unavailable(exc)
        raise HTTPException(status_code=503, detail="Persistence unavailable") from exc


def _log_persistence_unavailable(exc: Exception) -> None:
    """The response stays fixed because the database error names hosts and SQL; the log
    keeps its type and text on one line, without a traceback. ``DatabaseUnavailableError``
    only wraps the ``SQLAlchemyError`` it was raised from, so that is the one named."""
    cause = exc.__cause__ if isinstance(exc, DatabaseUnavailableError) and exc.__cause__ else exc
    logger.warning(
        "Data Explorer persistence unavailable: %s: %s",
        type(cause).__name__,
        " ".join(str(cause).split()),
    )


_TEXT_REFUSAL: dict[str, Any] = {
    "description": "Refused parameters, named in the text",
    "content": {
        "application/json": {
            "schema": {"type": "object", "properties": {"detail": {"type": "string"}}}
        }
    },
}
"""Documents a list's 422; left out, FastAPI documents its own error array, which no list returns."""


def register_dataset_endpoints(target: APIRouter, datasets: Iterable[Dataset]) -> None:
    """Register each dataset's list and series endpoints on `target`: their paths, descriptions
    and query parameters all come from the declaration, so a filter, field or grouping declared
    there needs no change here. A dataset declaring no series gets only its list."""
    for dataset in datasets:
        target.add_api_route(
            dataset.api_path,
            _list_endpoint(dataset),
            methods=["GET"],
            name=f"list_{dataset.id}",
            description=dataset.list_description,
            response_model=ListEnvelope,
            responses={422: _TEXT_REFUSAL},
        )
        if dataset.series is not None:
            target.add_api_route(
                f"{dataset.api_path}/series",
                _series_endpoint(dataset, dataset.series),
                methods=["GET"],
                name=f"{dataset.id}_series",
                description=cleandoc(dataset.series.description),
                response_model=SeriesResponse,
            )


def _list_endpoint(dataset: Dataset) -> Callable[..., ListEnvelope]:
    def endpoint(request: Request, **declared: object) -> ListEnvelope:
        del declared
        return _run_list(request, dataset)

    _declare_parameters(endpoint, _list_parameters(dataset))
    return endpoint


def _declare_parameters(endpoint: Callable[..., object], query: Iterable[Parameter]) -> None:
    """Set the signature FastAPI validates requests against and documents in OpenAPI."""
    request = Parameter("request", Parameter.POSITIONAL_OR_KEYWORD, annotation=Request)
    signature = Signature([request, *query])
    endpoint.__signature__ = signature  # type: ignore[attr-defined]  # inspect 讀取的選用屬性


def _list_parameters(dataset: Dataset) -> list[Parameter]:
    return [
        _optional("start", str | None),
        _optional("end", str | None),
        *(_optional(item.name, _text_filter_type(item)) for item in dataset.filters),
        _optional("limit", _text_documented_as(type="integer", minimum=1, maximum=MAX_LIMIT)),
        _optional("cursor", str | None),
    ]


def _optional(name: str, annotation: object) -> Parameter:
    return Parameter(name, Parameter.KEYWORD_ONLY, annotation=annotation, default=None)


def _text_filter_type(item: Filter) -> object:
    match item:
        case OneOf(values=values):
            return _text_documented_as(type="string", enum=list(values))
        case Flag():
            return _text_documented_as(type="boolean")
        case _:
            return str | None


def _text_documented_as(**schema: object) -> object:
    """A parameter OpenAPI describes by `schema` but FastAPI passes on as text.

    The query layer validates it instead, so its refusal is a 422 whose `detail` is a string,
    after undeclared parameters are named: every list parameter, and a series' fixed-value
    filters.
    """
    return Annotated[str | None, WithJsonSchema(schema)]


def _run_list(request: Request, dataset: Dataset) -> ListEnvelope:
    _ensure_enabled()
    with _explorer_errors():
        return DatasetQuery(_engine(request)).list(dataset, _query_params(request))


def _series_endpoint(dataset: Dataset, options: SeriesOptions) -> Callable[..., SeriesResponse]:
    def endpoint(
        request: Request,
        bucket: Bucket,
        fields: Sequence[StrEnum] | None = None,
        agg: Agg | None = None,
        **declared: object,
    ) -> SeriesResponse:
        del declared
        return _run_series(request, dataset, fields=fields, bucket=bucket, agg=agg)

    _declare_parameters(endpoint, _series_parameters(dataset, options))
    return endpoint


def _series_parameters(dataset: Dataset, options: SeriesOptions) -> list[Parameter]:
    parameters = [
        _optional("start", str | None),
        _optional("end", str | None),
        *(_series_filter(item) for item in dataset.filters if item.in_series),
    ]
    if not options.count_rows:
        parameters.append(_optional("fields", _fields_type(dataset, options)))
    if options.group_options:
        parameters.append(_group_by(dataset, options))
    parameters.append(_defaulting("bucket", Bucket, Bucket.AUTO))
    if not options.count_rows:
        parameters.append(_defaulting("agg", Agg, Agg.AVG))
    return parameters


def _series_filter(item: Filter) -> Parameter:
    if isinstance(item, Flag):
        return _defaulting(item.name, bool, False)
    return _optional(item.name, _text_filter_type(item))


def _fields_type(dataset: Dataset, options: SeriesOptions) -> object:
    field = _choice_enum(f"{dataset.id}_field", options.fields, options.fields_description)
    return Annotated[list[field] | None, _EMPTY_DROPPED, Query()]  # type: ignore[valid-type]  # 列舉在執行期由宣告產生


def _group_by(dataset: Dataset, options: SeriesOptions) -> Parameter:
    group = _choice_enum(
        f"{dataset.id}_group_by", options.group_options, options.group_by_description
    )
    return _defaulting(GROUP_BY_PARAM, group, group(options.default_group_by))


def _choice_enum(name: str, choices: Iterable[str], description: str) -> type[StrEnum]:
    """The declared `choices` as the enum FastAPI validates against and documents."""
    members = [(value.upper(), value) for value in choices]
    choice = StrEnum(name, members)  # type: ignore[misc]  # 名稱與成員都取自宣告
    choice.__doc__ = description or None
    return choice


def _defaulting(name: str, annotation: object, default: object) -> Parameter:
    """A parameter FastAPI validates, whose empty value reads as `default`."""
    return Parameter(
        name,
        Parameter.KEYWORD_ONLY,
        annotation=Annotated[annotation, _empty_reads_as(default)],
        default=default,
    )


def _run_series(
    request: Request,
    dataset: Dataset,
    *,
    fields: Sequence[StrEnum] | None,
    bucket: Bucket,
    agg: Agg | None,
) -> SeriesResponse:
    _ensure_enabled()
    with _explorer_errors():
        return DatasetQuery(_engine(request)).series(
            dataset,
            _query_params(request),
            fields=_field_names(fields),
            bucket=bucket,
            agg=agg,
        )


def _field_names(fields: Sequence[StrEnum] | None) -> list[str] | None:
    return [field.value for field in fields] if fields else None


@router.get("/data/status", response_model=StatusResponse)
def get_status(request: Request) -> StatusResponse:
    """Return shared dataset availability, freshness, and completeness, the persisted import state of each raw-response source, and how the last import ended."""
    _ensure_enabled()
    with _explorer_errors():
        return DatasetQuery(_engine(request)).status()


register_dataset_endpoints(router, DATASETS.values())
