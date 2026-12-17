from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from cross_web import HTTPException
from graphql import GraphQLSyntaxError, parse
from graphql.language.ast import (
    DocumentNode,
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    InlineFragmentNode,
    OperationDefinitionNode,
    SelectionSetNode,
)
from strawberry.aiohttp.views import GraphQLView


@dataclass(frozen=True)
class GraphQLQueryLimits:
    max_depth: int
    max_fields: int
    max_aliases: int
    allow_introspection: bool


@dataclass
class _QueryStats:
    depth: int = 0
    fields: int = 0
    aliases: int = 0
    has_introspection: bool = False


class SecureGraphQLView(GraphQLView):
    def __init__(self, *args: Any, limits: GraphQLQueryLimits, **kwargs: Any) -> None:  # noqa: ANN401
        super().__init__(*args, **kwargs)
        self._limits = limits

    async def execute_single(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        request_data = kwargs.get("request_data")
        if request_data is None and len(args) >= 6:
            request_data = args[5]

        query = getattr(request_data, "query", None)
        if query:
            _validate_query(query, self._limits)

        return await super().execute_single(*args, **kwargs)


def _validate_query(query: str, limits: GraphQLQueryLimits) -> None:
    try:
        document = parse(query)
    except GraphQLSyntaxError as exc:
        raise HTTPException(400, "Invalid GraphQL query") from exc

    stats = _collect_query_stats(document)
    if stats.has_introspection and not limits.allow_introspection:
        raise HTTPException(400, "GraphQL introspection is disabled")
    if stats.depth > limits.max_depth:
        raise HTTPException(400, "GraphQL query exceeds the configured depth limit")
    if stats.fields > limits.max_fields:
        raise HTTPException(400, "GraphQL query exceeds the configured field limit")
    if stats.aliases > limits.max_aliases:
        raise HTTPException(400, "GraphQL query exceeds the configured alias limit")


def _collect_query_stats(document: DocumentNode) -> _QueryStats:
    fragments = {
        definition.name.value: definition
        for definition in document.definitions
        if isinstance(definition, FragmentDefinitionNode)
    }
    stats = _QueryStats()
    for definition in document.definitions:
        if isinstance(definition, OperationDefinitionNode):
            _walk_selection_set(definition.selection_set, fragments, stats, depth=0, visited_fragments=set())
    return stats


def _walk_selection_set(
    selection_set: SelectionSetNode | None,
    fragments: dict[str, FragmentDefinitionNode],
    stats: _QueryStats,
    *,
    depth: int,
    visited_fragments: set[str],
) -> None:
    if selection_set is None:
        return

    for selection in selection_set.selections:
        if isinstance(selection, FieldNode):
            next_depth = depth + 1
            stats.depth = max(stats.depth, next_depth)
            stats.fields += 1
            if selection.alias is not None:
                stats.aliases += 1
            if selection.name.value.startswith("__"):
                stats.has_introspection = True
            _walk_selection_set(
                selection.selection_set,
                fragments,
                stats,
                depth=next_depth,
                visited_fragments=set(visited_fragments),
            )
        elif isinstance(selection, FragmentSpreadNode):
            fragment_name = selection.name.value
            if fragment_name in visited_fragments:
                continue
            fragment = fragments.get(fragment_name)
            if fragment is None:
                continue
            _walk_selection_set(
                fragment.selection_set,
                fragments,
                stats,
                depth=depth,
                visited_fragments=visited_fragments | {fragment_name},
            )
        elif isinstance(selection, InlineFragmentNode):
            _walk_selection_set(
                selection.selection_set,
                fragments,
                stats,
                depth=depth,
                visited_fragments=set(visited_fragments),
            )
