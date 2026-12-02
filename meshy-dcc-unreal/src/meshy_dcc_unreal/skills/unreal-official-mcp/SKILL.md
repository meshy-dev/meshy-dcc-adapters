---
name: unreal-official-mcp
description: >-
  Enable, discover, and call Unreal Engine 5.8+ built-in Unreal MCP tools
  through the Meshy DCC gateway. Use when the user asks to set up, include,
  compare, inspect, or use Epic's official MCP or Toolset Registry
  capabilities. Not a replacement for Meshy DCC on Unreal 5.0-5.7.
license: MIT
compatibility: Meshy DCC Unreal 0.2+, optional Unreal Engine 5.8+ Unreal MCP plugin
allowed-tools: Read Bash
metadata:
  meshy-dcc:
    dcc: unreal
    version: "0.2.0"
    layer: integration
    stage: runtime
    search-hint: "enable setup bootstrap official epic unreal mcp model context protocol toolset registry bridge"
    tags: [unreal, mcp, epic, toolset-registry, compatibility]
    tools: tools.yaml
---

# Unreal Official MCP Bridge

Enable and bridge Epic's optional Unreal MCP into Meshy DCC without
redistributing the Epic plugin. The engine plugin must be installed with the
engine; this skill can enable it for the current project and configure its
loopback HTTP endpoint.

## Workflow

1. Call `official_mcp_bridge` with `operation=status`.
2. If status is unavailable on Unreal Engine 5.8+, obtain explicit permission
   to change project configuration, then call `prepare_official_mcp`. Enable
   `NiagaraToolsets` only when the task needs Niagara authoring.
3. When `restart_required` is true, restart the editor and verify the Meshy DCC
   instance before retrying `operation=status`. Do not claim success from the
   configuration write alone.
4. Use `list_toolsets`, then `describe_toolset`, before calling an unfamiliar
   tool. Preserve Epic's tool names and schemas.
5. Use `call_tool` with the selected toolset and arguments. Do not issue
   overlapping mutating calls; Epic serializes tool invocations on the game
   thread.
6. Fall back to the normal Meshy DCC Unreal skills when the official endpoint is
   unavailable or the running engine is older than 5.8.

`prepare_official_mcp` appends its settings to the editor INI without touching
the bytes already there (comments, repeated keys, `+Key` array lines), validates
both files before writing, reads them back, and restores the originals if
anything fails.

The bridge accepts loopback HTTP endpoints only. Run it with `affinity:any`;
never block Unreal's game thread while making an HTTP request back into the
same editor process.

The `describe_toolset` operation keeps its name on every engine version, but
its result is whatever the engine's description tool returns. Newer engines
advertise `describe_toolsets` in place of `describe_toolset`; the bridge then
reads its input schema, passes the toolset name in its single string-array
parameter, and sets `include_schemas=true`, so the result is that tool's
toolset list with tool schemas. A schema without exactly one such parameter and
a boolean `include_schemas`, or one that requires other arguments, returns an
error. Engines that advertise only `describe_toolset` keep the singular call. A
failed plural call is not retried through the singular tool.

## Scripts

- `prepare_official_mcp`
- `official_mcp_bridge`
