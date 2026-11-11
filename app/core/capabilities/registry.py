from dataclasses import dataclass, replace
from inspect import Signature, signature
from typing import TypeGuard

from pydantic import BaseModel, TypeAdapter, ValidationError

from app.core.capabilities.contracts import CapabilityTool, ToolIdentifier, ToolMetadata

_tool_identifier_adapter = TypeAdapter(ToolIdentifier)


class ToolRegistryError(Exception):
    """Base exception for tool registry failures."""


class DuplicateToolError(ToolRegistryError):
    """Raised when a tool identifier is already registered."""


class ToolNotFoundError(ToolRegistryError):
    """Raised when an operation references an unregistered identifier."""


class InvalidToolIdentifierError(ToolRegistryError, ValueError):
    """Raised when a registry operation receives a malformed identifier."""


class InvalidToolImplementationError(ToolRegistryError, TypeError):
    """Raised when an object does not meet the minimum capability contract."""


@dataclass(frozen=True)
class _RegistryEntry:
    tool: CapabilityTool
    metadata: ToolMetadata
    active: bool


def _is_input_model(value: object) -> TypeGuard[type[BaseModel]]:
    return isinstance(value, type) and issubclass(value, BaseModel)


class ToolRegistry:
    """In-memory registry for discovering capabilities; it does not authorize execution."""

    def __init__(self) -> None:
        self._tools: dict[str, _RegistryEntry] = {}

    def register(self, tool: CapabilityTool) -> None:
        metadata = self._validate_tool(tool)
        tool_id = metadata.tool_id
        if tool_id in self._tools:
            raise DuplicateToolError(f"Tool {tool_id!r} is already registered")

        metadata_snapshot = metadata.model_copy(deep=True)
        self._tools[tool_id] = _RegistryEntry(
            tool=tool,
            metadata=metadata_snapshot,
            active=metadata.active,
        )

    def get(self, tool_id: str) -> CapabilityTool:
        return self._get_entry(tool_id).tool

    def exists(self, tool_id: str) -> bool:
        normalized_id = self._validate_tool_id(tool_id)
        return normalized_id in self._tools

    def discover(
        self,
        *,
        category: str | None = None,
        active: bool | None = None,
    ) -> tuple[ToolMetadata, ...]:
        if active is not None and type(active) is not bool:
            raise TypeError("active filter must be a bool or None")

        entries = (
            entry
            for entry in self._tools.values()
            if (category is None or entry.metadata.category == category)
            and (active is None or entry.active is active)
        )
        return tuple(
            entry.metadata.model_copy(update={"active": entry.active})
            for entry in sorted(entries, key=lambda item: item.metadata.tool_id)
        )

    def deactivate(self, tool_id: str) -> None:
        self._set_active(tool_id, False)

    def activate(self, tool_id: str) -> None:
        self._set_active(tool_id, True)

    def unregister(self, tool_id: str) -> None:
        normalized_id = self._validate_tool_id(tool_id)
        if normalized_id not in self._tools:
            raise ToolNotFoundError(f"Tool {normalized_id!r} is not registered")
        del self._tools[normalized_id]

    def count(self, *, active: bool | None = None) -> int:
        if active is None:
            return len(self._tools)
        if type(active) is not bool:
            raise TypeError("active filter must be a bool or None")
        return sum(entry.active is active for entry in self._tools.values())

    def _set_active(self, tool_id: str, active: bool) -> None:
        entry = self._get_entry(tool_id)
        self._tools[entry.metadata.tool_id] = replace(entry, active=active)

    def _get_entry(self, tool_id: str) -> _RegistryEntry:
        normalized_id = self._validate_tool_id(tool_id)
        try:
            return self._tools[normalized_id]
        except KeyError as exc:
            raise ToolNotFoundError(f"Tool {normalized_id!r} is not registered") from exc

    @staticmethod
    def _validate_tool_id(tool_id: str) -> str:
        try:
            return _tool_identifier_adapter.validate_python(tool_id, strict=True)
        except ValidationError as exc:
            raise InvalidToolIdentifierError(f"Invalid tool identifier: {tool_id!r}") from exc

    @classmethod
    def _validate_tool(cls, tool: CapabilityTool) -> ToolMetadata:
        if not isinstance(tool, CapabilityTool):
            raise InvalidToolImplementationError(
                "Tool must expose metadata, input_model, and execute"
            )
        metadata = tool.metadata
        if not isinstance(metadata, ToolMetadata):
            raise InvalidToolImplementationError("Tool metadata must be a ToolMetadata instance")
        if not _is_input_model(tool.input_model):
            raise InvalidToolImplementationError("Tool input_model must be a Pydantic model class")
        if not callable(tool.execute):
            raise InvalidToolImplementationError("Tool execute must be callable")

        try:
            execute_signature: Signature = signature(tool.execute)
            execute_signature.bind(object(), object())
        except (TypeError, ValueError) as exc:
            raise InvalidToolImplementationError(
                "Tool execute must accept validated input and ToolContext arguments"
            ) from exc
        return metadata
