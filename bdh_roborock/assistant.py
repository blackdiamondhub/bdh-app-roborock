from bdh_sdk import ADMIN_ONLY, ALL_MODES
from bdh_sdk.tools import Tool, ToolError, validate_args

from . import service


def tools(mode=None):
    control_modes = ALL_MODES if service.can_control("guest") else ADMIN_ONLY
    return [
        Tool("device_status", "Device status",
             "Read the example device's current state. This starter is not connected to real equipment.",
             modes=ALL_MODES, readonly=True),
        Tool("set_device", "Set device",
             "Turn the example device on or off. Ask the user for confirmation before changing it.",
             params={"properties": {"enabled": {"type": "boolean"}}, "required": ["enabled"]},
             modes=control_modes, confirm=True),
    ]


def run_tool(tool_id, args, mode=None):
    offered = next((tool for tool in tools(mode) if tool.id == tool_id), None)
    if offered is None:
        raise ToolError("Unknown tool.")
    if mode not in offered.modes:
        raise ToolError("You do not have permission to use this tool.")
    args = validate_args(offered.params, args)
    try:
        current = (service.set_enabled(args["enabled"], mode)
                   if tool_id == "set_device" else service.snapshot())
    except service.AppError as exc:
        raise ToolError(str(exc)) from None
    return f"{current['name']} is {'on' if current['enabled'] else 'off'}. This is an example device."
