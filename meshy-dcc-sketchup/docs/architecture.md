# Architecture and host contract

The adapter has two process boundaries and one mandatory thread-affinity hop.

1. The Ruby extension loads on SketchUp's UI thread, binds an ephemeral
   `127.0.0.1` TCP listener, generates a random token, and starts the sidecar:
   from `server_argv.json` when the release package was installed (the
   package's interpreter with `-I -m meshy_dcc_sketchup`), otherwise the
   launcher named in `server_path.txt`.
2. The external Python sidecar hosts `meshy-dcc-core`, binds its lifecycle to the
   SketchUp PID, and sends only allowlisted command names over authenticated
   newline-delimited JSON-RPC.
3. A repeating `UI.start_timer` callback is the only owner of accepted sockets.
   It multiplexes at most 16 authenticated connections with zero-timeout
   `IO.select` and nonblocking accept, read, and write operations. Complete
   one-line frames are validated before entering a one-request queue.
   Connections that have not shown the token yet have 2 seconds to send their
   request and a separate pool of 8 (the oldest makes room for a new one), so a
   local process without the token cannot take the sidecar's slots.
4. The same callback executes at most one typed command per tick on SketchUp's
   UI thread, then pumps the correlated response without blocking. There is no
   Ruby network worker thread.

## Protocol invariants

- The listener is always loopback and uses an operating-system-assigned port.
- Every request carries JSON-RPC version `2.0`, a unique 32-character hex ID, a random
  token, a typed method name, and an object-valued parameter map.
- Non-health requests include an absolute millisecond deadline.
- Requests, responses, connections, per-socket I/O, and queues are bounded.
- Read, request, write, and peer-close phases all have deadlines; a connection
  carries exactly one newline-delimited request.
- Responses echo the request ID; the sidecar rejects mismatches.
- The extension launches one sidecar and terminates it on SketchUp shutdown.
- `session.quit` is the only lifecycle call: it refuses a modified focused
  model with `unsaved_changes` unless `discard_unsaved` is set, answers, and
  quits from a one-shot UI timer so the answer leaves first. The Ruby API
  shows only the focused model (`Sketchup.active_model`) and cannot list other
  model windows. Where several can be open (macOS; `Sketchup.mdi?` from
  2026.2) a stop without `discard_unsaved` still quits a clean focused model
  and answers `other_windows_unchecked: true`: an unsaved window elsewhere
  makes `Sketchup.quit` show its save prompt, which holds SketchUp up but loses
  nothing, and the sidecar's 202 says so (`save_prompt_possible`). With
  `discard_unsaved`, every window SketchUp focuses in turn is closed without
  saving. Windows are told apart by the live model object, not `Model#guid` (a
  copied file shares it). `Model#close` focuses the next window only from
  2024.0, so an older multi-window host refuses the discard with
  `manual_close_required`. SketchUp is quit only once no model is focused
  (`Sketchup.active_model` is nil or false: the API documents false,
  `Model#close` mentions nil).
- `last_stop` records the last accepted stop for a SketchUp that is still up:
  `{outcome: "quit_requested", discard_unsaved, at}` just before
  `Sketchup.quit` (still there means a save prompt held the quit, or the user
  cancelled it), or `{outcome: "windows_left_open", reason, windows_closed,
  at}` when closing stopped early. `reason` is `focus_unchanged` (a closed
  model keeps the focus), `model_invalid` (the focused model is invalid),
  `model_not_closable` (what is focused has no `close`) or `window_limit` (64
  closed, a model still focused); `windows_closed` counts the windows that
  went away; `at` is UTC ISO 8601. `diagnostics.ping` returns it, so the
  `get_status` tool (`bridge.health`) has it in `context.last_stop`. With no
  model focused, `diagnostics.ping` is still refused (`host_error`, "No active
  SketchUp model"), with `last_stop` in the error's `data`; the sidecar passes
  only known keys of that data (`HOST_ERROR_CONTEXT_KEYS`) into the tool
  result's `context` and the not-ready status, never over their own fields.
  The next accepted `session.quit` clears it; a refused one leaves it.

## Mutation invariants

- No command evaluates source or dispatches arbitrary methods.
- Imports always pass `show_summary: false`; the summary dialog is modal and
  would hold the UI timer that pumps the bridge. The Meshy import uses
  `DefinitionList#import` where it can, because `Model#import` starts an
  interactive placement tool; after a `Model#import` fallback the Select tool
  ends it.
- Every model mutation is wrapped by `start_operation`, `commit_operation`, and
  `abort_operation` on failure.
- Persistent IDs are the public entity reference.
- Destructive operations require explicit targets and are marked with MCP
  `destructive_hint` annotations.
- File output rejects an existing target unless `overwrite=true`, and any
  output path that is a symbolic link.
- `entity.transform` reads back a pure translation from the bounding-box
  centre, a rotation or scaling of a group or component from its
  transformation matrix, and of loose faces and edges from their vertex
  positions (a rotation moves an asymmetric shape's box centre). Other entity
  types can only be translated. Every vertex is compared, but the evidence is
  bounded (vertex count, largest deviation, first mismatch), so a dense face
  cannot push a committed result past the bridge's 1 MiB response limit.
- PBR normal and ambient occlusion textures are written before their channel
  is enabled; the enable setters exist only from SketchUp 2025.0.2 and raise
  without a texture.

## Verification tiers

1. Python unit tests cover protocol validation, installer ownership, sidecar PID
   binding, Skill validation, and manifest-to-script integrity.
2. Ruby tests cover syntax, the bounded command allowlist, deadlines, unit
   conversion, persistent IDs, and undo transaction boundaries with host mocks.
3. Real-host acceptance uses a supported SketchUp Desktop build to create,
   inspect, validate, save, and export geometry through typed Meshy DCC tools;
   the exported artifact is parsed independently of SketchUp.
4. Cross-DCC acceptance additionally imports a supported export into another
   live DCC when that host is available. It is reported separately and is never
   inferred from a successful SketchUp export alone.
5. Release acceptance installs the release package into a fresh SketchUp
   profile and repeats the artifact and entry-point checks.
