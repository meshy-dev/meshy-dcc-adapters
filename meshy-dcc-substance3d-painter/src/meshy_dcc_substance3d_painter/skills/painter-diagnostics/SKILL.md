---
name: painter-diagnostics
description: Read-only readiness diagnostics for a running Substance 3D Painter adapter.
license: MIT
compatibility: "Substance 3D Painter 8.1+ (Python 3.9+); meshy-dcc-core 0.2.x, 0.3.x or 0.4.x"
allowed-tools: Python
metadata:
  meshy-dcc:
    dcc: substance3d_painter
    version: "1.0.0"
    layer: host
    stage: diagnostics
    search-hint: "substance painter readiness ping main thread adapter health"
    tags: "substance,painter,diagnostics,readiness,ping"
    tools: tools.yaml
---

# Painter diagnostics

Use `ping` to prove that the embedded server can dispatch a fresh call on
Painter's main thread. A registry entry or reachable HTTP endpoint alone does
not prove that the host event loop is servicing adapter work.
