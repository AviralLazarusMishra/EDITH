import pytest
from pydantic import BaseModel

from app.core.capabilities import (
    DuplicateToolError,
    InvalidToolIdentifierError,
    InvalidToolImplementationError,
    ToolContext,
    ToolMetadata,
    ToolNotFoundError,
    ToolRegistry,
    ToolResult,
)


class ScanInput(BaseModel):
    target: str


class FakeTool:
    def __init__(
        self,
        tool_id: str,
        *,
        category: str = "network",
        active: bool = True,
    ) -> None:
        self.metadata = ToolMetadata(
            tool_id=tool_id,
            name=tool_id,
            description="A fake capability for registry tests.",
            version="1.0.0",
            category=category,
            active=active,
        )
        self.input_model = ScanInput

    def execute(self, inputs: ScanInput, context: ToolContext) -> ToolResult:
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data={"target": inputs.target, "request_id": str(context.request_id)},
            message="Completed.",
            duration_ms=1,
        )


def _tool(
    name: str = "scan",
    *,
    category: str = "network",
    active: bool = True,
) -> FakeTool:
    return FakeTool(f"edith.test:{name}", category=category, active=active)


def test_register_and_get_returns_registered_structural_tool():
    registry = ToolRegistry()
    tool = _tool()

    registry.register(tool)

    assert registry.get(tool.metadata.tool_id) is tool
    assert registry.exists(tool.metadata.tool_id)
    assert registry.count() == 1


def test_duplicate_registration_is_rejected_without_replacing_tool():
    registry = ToolRegistry()
    original = _tool()
    duplicate = _tool()
    registry.register(original)

    with pytest.raises(DuplicateToolError, match="already registered"):
        registry.register(duplicate)

    assert registry.get(original.metadata.tool_id) is original
    assert registry.count() == 1


@pytest.mark.parametrize(
    "invalid_tool",
    [
        object(),
        type(
            "BadInputTool",
            (),
            {
                "metadata": _tool().metadata,
                "input_model": dict,
                "execute": lambda self, inputs, context: None,
            },
        )(),
        type(
            "BadExecuteTool",
            (),
            {
                "metadata": _tool().metadata,
                "input_model": ScanInput,
                "execute": lambda self: None,
            },
        )(),
        type(
            "BadMetadataTool",
            (),
            {
                "metadata": "not metadata",
                "input_model": ScanInput,
                "execute": lambda self, inputs, context: None,
            },
        )(),
    ],
)
def test_invalid_tool_implementations_are_rejected(invalid_tool):
    registry = ToolRegistry()

    with pytest.raises(InvalidToolImplementationError):
        registry.register(invalid_tool)

    assert registry.count() == 0


def test_unknown_and_malformed_identifiers_have_clear_typed_errors():
    registry = ToolRegistry()

    with pytest.raises(ToolNotFoundError, match="not registered"):
        registry.get("edith.test:missing")
    assert registry.exists("edith.test:missing") is False
    with pytest.raises(ToolNotFoundError):
        registry.unregister("edith.test:missing")
    with pytest.raises(ToolNotFoundError):
        registry.activate("edith.test:missing")
    with pytest.raises(ToolNotFoundError):
        registry.deactivate("edith.test:missing")
    with pytest.raises(InvalidToolIdentifierError, match="Invalid tool identifier"):
        registry.get("not namespaced")


def test_discovery_returns_metadata_in_deterministic_identifier_order():
    registry = ToolRegistry()
    registry.register(_tool("zebra"))
    registry.register(_tool("alpha"))
    registry.register(_tool("middle"))

    discovered = registry.discover()

    assert tuple(metadata.tool_id for metadata in discovered) == (
        "edith.test:alpha",
        "edith.test:middle",
        "edith.test:zebra",
    )
    assert isinstance(discovered, tuple)


def test_discovery_filters_by_category_and_active_state():
    registry = ToolRegistry()
    registry.register(_tool("network-active", category="network"))
    registry.register(_tool("network-inactive", category="network", active=False))
    registry.register(_tool("local-active", category="local"))

    assert [item.tool_id for item in registry.discover(category="network")] == [
        "edith.test:network-active",
        "edith.test:network-inactive",
    ]
    assert [item.tool_id for item in registry.discover(active=True)] == [
        "edith.test:local-active",
        "edith.test:network-active",
    ]
    assert [item.tool_id for item in registry.discover(active=False)] == [
        "edith.test:network-inactive"
    ]
    assert [item.tool_id for item in registry.discover(category="network", active=False)] == [
        "edith.test:network-inactive"
    ]


def test_deactivate_and_activate_update_registry_state_without_mutating_metadata():
    registry = ToolRegistry()
    tool = _tool()
    original_metadata = tool.metadata
    registry.register(tool)

    registry.deactivate(tool.metadata.tool_id)
    inactive_metadata = registry.discover()[0]

    assert inactive_metadata.active is False
    assert tool.metadata is original_metadata
    assert tool.metadata.active is True

    registry.activate(tool.metadata.tool_id)

    assert registry.discover()[0].active is True
    assert tool.metadata is original_metadata
    assert tool.metadata.active is True


def test_repeated_activation_and_deactivation_are_idempotent():
    registry = ToolRegistry()
    tool = _tool(active=False)
    registry.register(tool)

    registry.deactivate(tool.metadata.tool_id)
    registry.deactivate(tool.metadata.tool_id)
    assert registry.discover(active=False)[0].active is False

    registry.activate(tool.metadata.tool_id)
    registry.activate(tool.metadata.tool_id)
    assert registry.discover(active=True)[0].active is True


def test_unregister_cleans_state_and_allows_reregistration():
    registry = ToolRegistry()
    tool = _tool(active=False)
    registry.register(tool)
    registry.activate(tool.metadata.tool_id)

    registry.unregister(tool.metadata.tool_id)

    assert registry.exists(tool.metadata.tool_id) is False
    assert registry.discover() == ()
    assert registry.count() == 0
    with pytest.raises(ToolNotFoundError):
        registry.get(tool.metadata.tool_id)

    replacement = _tool(active=False)
    registry.register(replacement)
    assert registry.get(replacement.metadata.tool_id) is replacement
    assert registry.discover()[0].active is False


def test_discovery_metadata_cannot_mutate_registry_state():
    registry = ToolRegistry()
    tool = _tool()
    registry.register(tool)
    discovered = registry.discover()

    with pytest.raises(ValueError):
        discovered[0].active = False
    assert registry.discover(active=True)[0].active is True


def test_registry_instances_have_isolated_state():
    first = ToolRegistry()
    second = ToolRegistry()
    tool = _tool()

    first.register(tool)

    assert first.exists(tool.metadata.tool_id)
    assert not second.exists(tool.metadata.tool_id)
    assert second.discover() == ()


def test_counts_report_total_active_and_inactive_tools():
    registry = ToolRegistry()
    active_tool = _tool("active")
    inactive_tool = _tool("inactive", active=False)
    registry.register(active_tool)
    registry.register(inactive_tool)

    assert registry.count() == 2
    assert registry.count(active=True) == 1
    assert registry.count(active=False) == 1

    registry.deactivate(active_tool.metadata.tool_id)
    registry.activate(inactive_tool.metadata.tool_id)

    assert registry.count() == 2
    assert registry.count(active=True) == 1
    assert registry.count(active=False) == 1


def test_registration_and_activation_do_not_grant_authorization():
    registry = ToolRegistry()
    tool = _tool()
    registry.register(tool)
    registry.activate(tool.metadata.tool_id)

    assert registry.get(tool.metadata.tool_id) is tool
    assert registry.discover(active=True)[0].tool_id == tool.metadata.tool_id
    assert not hasattr(registry, "execute")
    assert not hasattr(registry, "authorize")
