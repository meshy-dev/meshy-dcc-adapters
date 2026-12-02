---
name: standalone-scene-report
description: |-
  Example headless-safe Maya skill for mayapy / maya.standalone. Creates a
  cube and returns a small scene report without using UI-only commands.
license: MIT
allowed-tools: Bash Read
metadata:
  meshy-dcc:
    dcc: maya
    layer: example
    stage: authoring
    version: 1.0.0
    tags:
    - maya
    - standalone
    - mayapy
    - example
    tools: tools.yaml
---
# standalone-scene-report

Example custom skill for a `mayapy` / `maya.standalone` MCP service.

The script lazy-imports `maya.cmds` inside the callable and declares
`affinity: main`, so the call runs on the thread that initialized Maya.
`run_maya_mcp.py` serves through `serve_headless()`, which runs those calls on
that thread. A host built on `MayaStandaloneDispatcher` must call
`drain_queue()` from its main loop instead.
