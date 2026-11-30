from time import perf_counter

from pydantic import BaseModel, ConfigDict, Field

from app.core.capabilities import (
    CapabilityError,
    CapabilityErrorCode,
    ToolContext,
    ToolMetadata,
    ToolRegistry,
    ToolResult,
)
from tools.scanner import analyze_ports, scan_ports
from tools.whois import run_whois


class PortScanInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    target: str = Field(min_length=1, description="Hostname or IPv4 address to scan.")


class WhoisInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    target: str = Field(min_length=1, description="Domain name for WHOIS lookup.")


class PortScanCapability:
    """Capability wrapper for the local TCP port scanner."""

    metadata = ToolMetadata(
        tool_id="edith.network:port-scan",
        name="Port Scan",
        description="Scan an authorized host for open TCP ports and assess exposure risks.",
        version="0.1.0",
        category="network",
        active=True,
    )
    input_model = PortScanInput
    required_permission = "sensitive"

    def execute(self, inputs: PortScanInput, context: ToolContext) -> ToolResult:
        del context
        started = perf_counter()
        scan_data = scan_ports(inputs.target)
        analysis = analyze_ports(scan_data)
        duration_ms = (perf_counter() - started) * 1000.0
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data=analysis,
            message=f"Port scan completed for {inputs.target}.",
            duration_ms=duration_ms,
        )


class WhoisCapability:
    """Capability wrapper for domain WHOIS lookups."""

    metadata = ToolMetadata(
        tool_id="edith.domain:whois",
        name="WHOIS Lookup",
        description="Look up domain registration records for a target domain.",
        version="0.1.0",
        category="domain",
        active=True,
    )
    input_model = WhoisInput
    required_permission = "read_only"

    def execute(self, inputs: WhoisInput, context: ToolContext) -> ToolResult:
        del context
        started = perf_counter()
        output = run_whois(inputs.target)
        duration_ms = (perf_counter() - started) * 1000.0
        if output.startswith("[WHOIS ERROR]"):
            return ToolResult(
                success=False,
                tool_id=self.metadata.tool_id,
                data=None,
                message=f"WHOIS lookup failed for {inputs.target}.",
                duration_ms=duration_ms,
                error=CapabilityError(
                    code=CapabilityErrorCode.EXECUTION_FAILED,
                    user_message="WHOIS lookup failed for the requested domain.",
                ),
            )
        return ToolResult(
            success=True,
            tool_id=self.metadata.tool_id,
            data={"target": inputs.target, "record": output},
            message=f"WHOIS lookup completed for {inputs.target}.",
            duration_ms=duration_ms,
        )


def register_default_capabilities(registry: ToolRegistry | None = None) -> ToolRegistry:
    """Register EDITH's built-in capabilities into a ToolRegistry."""
    target_registry = ToolRegistry() if registry is None else registry
    for capability in (PortScanCapability(), WhoisCapability()):
        if not target_registry.exists(capability.metadata.tool_id):
            target_registry.register(capability)
    return target_registry
