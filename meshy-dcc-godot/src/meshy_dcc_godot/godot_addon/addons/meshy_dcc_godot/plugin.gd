@tool
extends EditorPlugin

const Commands = preload("res://addons/meshy_dcc_godot/commands.gd")
const RUNTIME_AUTOLOAD_NAME := "MeshyDccRuntimePeer"
const RUNTIME_AUTOLOAD_PATH := "res://addons/meshy_dcc_godot/runtime_peer.gd"
const BOOTSTRAP_STATUS_PATH := "res://.godot/meshy_dcc_godot_bootstrap.json"
# Written by `meshy-dcc install --project`; Godot does not scan dot directories.
const SIDECAR_CONFIG_PATH := "res://.meshy-dcc/godot.json"
const SIDECAR_STATE_ENV := "MESHY_DCC_GODOT_SIDECAR"

const MAX_BRIDGE_MESSAGE_BYTES := 1048576
const LEGACY_BRIDGE_MESSAGE_BYTES := 65535
# Leave room for WebSocket framing and queued packets.
const BRIDGE_BUFFER_BYTES := 2097152
const BRIDGE_MESSAGE_TOO_LARGE := -32005


class RuntimeDebugger extends EditorDebuggerPlugin:
	var owner

	func _init(plugin_owner) -> void:
		owner = plugin_owner

	func _has_capture(capture: String) -> bool:
		return capture == "meshy_dcc_godot"

	func _capture(message: String, data: Array, _session_id: int) -> bool:
		if message == "meshy_dcc_godot:ready":
			owner._runtime_ready = true
			return true
		if message == "meshy_dcc_godot:response" and not data.is_empty():
			owner._handle_runtime_response(data[0])
			return true
		return false

	func send_request(request_id, action: String, params: Dictionary) -> bool:
		if not owner._runtime_ready:
			return false
		for session in get_sessions():
			if session.is_active():
				session.send_message("meshy_dcc_godot:request", [{"id": request_id, "action": action, "params": params}])
				return true
		return false

var _socket := WebSocketPeer.new()
var _commands
var _hello_sent := false
var _hello_received := false
var _max_message_bytes := LEGACY_BRIDGE_MESSAGE_BYTES
var _menu_button: MenuButton
var _next_reconnect_ms := 0
var _debugger
var _runtime_ready := false
var _pending_guarded_commits: Dictionary = {}
var _inert := false


func _enter_tree() -> void:
	# An export run (`export_project`, or a command-line or CI export) is not an
	# editor session: starting a sidecar, saving project settings or writing
	# the bootstrap status there clashes with the editor that has this project
	# open, and the editor loses the reply to its own export call.
	_inert = _is_export_run()
	if _inert:
		set_process(false)
		return
	_setup_menu()
	_write_bootstrap_status("starting")
	_commands = Commands.new(self)
	_debugger = RuntimeDebugger.new(self)
	add_debugger_plugin(_debugger)
	if not ProjectSettings.has_setting("autoload/%s" % RUNTIME_AUTOLOAD_NAME):
		add_autoload_singleton(RUNTIME_AUTOLOAD_NAME, RUNTIME_AUTOLOAD_PATH)
		ProjectSettings.save()
	set_process(true)
	_start_meshy_sidecar()
	_connect_bridge()
	_write_bootstrap_status("ready")


func _is_export_run() -> bool:
	for argument in OS.get_cmdline_args():
		if argument.begins_with("--export-"):
			return true
	return false


func _exit_tree() -> void:
	if _inert:
		return
	set_process(false)
	if _socket != null:
		_socket.close()
	if _debugger != null:
		remove_debugger_plugin(_debugger)
	if _menu_button != null:
		remove_control_from_container(CONTAINER_TOOLBAR, _menu_button)
		_menu_button.queue_free()
		_menu_button = null
	_write_bootstrap_status("stopped")


func _write_bootstrap_status(status: String, message := "") -> void:
	var directory_error := DirAccess.make_dir_recursive_absolute(
		ProjectSettings.globalize_path("res://.godot")
	)
	if directory_error != OK:
		push_error("Meshy DCC bootstrap diagnostics directory failed: %s" % error_string(directory_error))
		return
	var file := FileAccess.open(BOOTSTRAP_STATUS_PATH, FileAccess.WRITE)
	if file == null:
		push_error("Meshy DCC bootstrap diagnostics file failed: %s" % error_string(FileAccess.get_open_error()))
		return
	file.store_string(JSON.stringify({
		"status": status,
		"message": message,
		"engine_version": Engine.get_version_info().get("string", "unknown"),
	}))


func _start_meshy_sidecar() -> void:
	if not FileAccess.file_exists(SIDECAR_CONFIG_PATH):
		return
	# "<editor pid>:<sidecar pid>:<bridge port>" keeps one sidecar across plugin
	# reloads. An editor restarted in place inherits it under another pid.
	var state := OS.get_environment(SIDECAR_STATE_ENV).split(":")
	if state.size() == 3 and state[0].to_int() == OS.get_process_id() \
		and OS.is_process_running(state[1].to_int()):
		OS.set_environment("MESHY_DCC_GODOT_BRIDGE_URL", "ws://127.0.0.1:%s" % state[2])
		return
	var config = JSON.parse_string(FileAccess.get_file_as_string(SIDECAR_CONFIG_PATH))
	if not config is Dictionary or str(config.get("owner", "")) != "meshy-dcc-godot":
		push_error("Meshy DCC: %s is not a Meshy DCC sidecar config" % SIDECAR_CONFIG_PATH)
		return
	var sidecar := str(config.get("sidecar", ""))
	if not sidecar.is_absolute_path() or not FileAccess.file_exists(sidecar):
		push_error("Meshy DCC: sidecar not found: %s" % sidecar)
		return
	# One bridge port per editor, so several editors can run at once.
	# ponytail: the port is free when probed, not reserved; a clash shows as a
	# bridge that never connects.
	var listener := TCPServer.new()
	if listener.listen(0, "127.0.0.1") != OK:
		push_error("Meshy DCC: no free loopback port for the bridge")
		return
	var port := listener.get_local_port()
	listener.stop()
	# Where install recorded the package's Python (Windows, whose launcher is a
	# .cmd), run it directly instead of going through cmd.exe.
	var program := sidecar
	var args := PackedStringArray()
	var python := str(config.get("python", ""))
	if not python.is_empty():
		if not python.is_absolute_path() or not FileAccess.file_exists(python):
			push_error("Meshy DCC: sidecar Python not found: %s" % python)
			return
		program = python
		args.append_array(["-m", "meshy_dcc_godot"])
	args.append_array([
		"serve", "--watch-pid", str(OS.get_process_id()), "--bridge-port", str(port),
	])
	# The sidecar registers this as the instance's version (`list`: godot@4.7.2).
	var version := Engine.get_version_info()
	OS.set_environment("MESHY_DCC_GODOT_VERSION", "%d.%d.%d" % [version.major, version.minor, version.patch])
	var pid := OS.create_process(program, args)
	if pid <= 0:
		push_error("Meshy DCC: the sidecar could not be started: %s" % sidecar)
		return
	OS.set_environment(SIDECAR_STATE_ENV, "%d:%d:%d" % [OS.get_process_id(), pid, port])
	OS.set_environment("MESHY_DCC_GODOT_BRIDGE_URL", "ws://127.0.0.1:%d" % port)


func _meshy_core_quit() -> void:
	get_tree().quit()


func _disable_plugin() -> void:
	if ProjectSettings.has_setting("autoload/%s" % RUNTIME_AUTOLOAD_NAME):
		remove_autoload_singleton(RUNTIME_AUTOLOAD_NAME)
		ProjectSettings.save()


func _process(_delta: float) -> void:
	# Godot turns processing back on at ready because this method exists.
	if _inert:
		return
	# Tool-script reloads can briefly clear initialized members before the new
	# plugin instance enters the tree. Recreate the peer instead of polling a
	# stale/null object left by the previous instance.
	if _socket == null:
		_connect_bridge()
		return
	_socket.poll()
	var state := _socket.get_ready_state()
	if state == WebSocketPeer.STATE_OPEN:
		if not _hello_sent:
			_send_json({
				"type": "hello",
				"client": "godot",
				"version": Engine.get_version_info().get("string", "unknown"),
				"transport": {"max_message_bytes": MAX_BRIDGE_MESSAGE_BYTES},
			})
			_hello_sent = true
		while _socket.get_available_packet_count() > 0:
			var packet := _socket.get_packet()
			if packet.size() > MAX_BRIDGE_MESSAGE_BYTES:
				_socket.close(1009, "Bridge message byte limit exceeded")
				return
			_handle_packet(packet.get_string_from_utf8())
	elif state == WebSocketPeer.STATE_CLOSED and Time.get_ticks_msec() >= _next_reconnect_ms:
		_connect_bridge()


func _connect_bridge() -> void:
	# Authorization belongs to one exact WebSocket connection. A replacement
	# connection can never inherit a queued mutation from its predecessor.
	_pending_guarded_commits.clear()
	_socket = WebSocketPeer.new()
	_socket.inbound_buffer_size = BRIDGE_BUFFER_BYTES
	_socket.outbound_buffer_size = BRIDGE_BUFFER_BYTES
	_hello_sent = false
	_hello_received = false
	_max_message_bytes = LEGACY_BRIDGE_MESSAGE_BYTES
	var url := OS.get_environment("MESHY_DCC_GODOT_BRIDGE_URL")
	if url.is_empty():
		url = "ws://127.0.0.1:13847"
	# connect_to_url can return OK before the TCP connect is refused, so always
	# wait before the next attempt.
	_next_reconnect_ms = Time.get_ticks_msec() + 1000
	_socket.connect_to_url(url)


func _setup_menu() -> void:
	_menu_button = MenuButton.new()
	_menu_button.name = "MeshyDccMenu"
	_menu_button.text = "Meshy DCC"
	_menu_button.focus_mode = Control.FOCUS_NONE
	var config := ConfigFile.new()
	var version := "unknown"
	if config.load("res://addons/meshy_dcc_godot/plugin.cfg") == OK:
		version = str(config.get_value("plugin", "version", version))
	var popup := _menu_button.get_popup()
	popup.add_item("Plugin version: %s" % version)
	popup.set_item_disabled(0, true)
	popup.add_item("Bridge: Offline")
	popup.set_item_disabled(1, true)
	popup.about_to_popup.connect(_update_menu_status)
	add_control_to_container(CONTAINER_TOOLBAR, _menu_button)


func _update_menu_status() -> void:
	var status := "Offline"
	if _socket != null:
		match _socket.get_ready_state():
			WebSocketPeer.STATE_CONNECTING:
				status = "Connecting"
			WebSocketPeer.STATE_OPEN:
				status = "Connected" if _hello_received else "Connecting"
	_menu_button.get_popup().set_item_text(1, "Bridge: %s" % status)


func _handle_packet(text: String) -> void:
	var message = JSON.parse_string(text)
	if not message is Dictionary:
		return
	if message.get("type") == "hello_ack":
		_hello_received = true
		var transport = message.get("transport")
		var limit = transport.get("max_message_bytes") if transport is Dictionary else null
		# Godot's JSON parser represents numbers as floats.
		if (limit is int or limit is float) and is_finite(limit) and limit > 0 and limit == floor(limit):
			_max_message_bytes = int(minf(limit, MAX_BRIDGE_MESSAGE_BYTES))
		return
	if message.get("type") == "commit_authorization":
		_handle_commit_authorization(message)
		return
	if message.get("type") != "request":
		return
	if str(message.get("method", "")) == "capability.commit_typed_action":
		_stage_guarded_commit(message)
		return
	_execute_bridge_request(message)


func _stage_guarded_commit(message: Dictionary) -> void:
	var request_id = message.get("id")
	var params = message.get("params", {})
	var fence = params.get("__meshy_dcc_commit_fence") if params is Dictionary else null
	if not fence is Dictionary \
		or fence.keys().size() != 3 \
		or not fence.has_all(["guard_id", "request_id", "request_digest"]) \
		or not fence.guard_id is String \
		or str(fence.guard_id).length() != 32 \
		or fence.request_id != request_id \
		or not fence.request_digest is String \
		or str(fence.request_digest).length() != 64 \
		or _pending_guarded_commits.has(str(fence.guard_id)):
		_send_json({
			"type": "response",
			"id": request_id,
			"error": {"code": -32003, "message": "typed_action_commit_fence_invalid"},
		})
		return
	var guarded_params: Dictionary = params.duplicate(true)
	guarded_params.erase("__meshy_dcc_commit_fence")
	var guard_id := str(fence.guard_id)
	_pending_guarded_commits[guard_id] = {
		"id": request_id,
		"method": message.get("method"),
		"params": guarded_params,
		"request_digest": str(fence.request_digest),
	}
	_send_json({
		"type": "commit_intent",
		"guard_id": guard_id,
		"request_id": request_id,
		"request_digest": str(fence.request_digest),
	})


func _handle_commit_authorization(message: Dictionary) -> void:
	if message.keys().size() != 6 \
		or not message.has_all([
			"type", "guard_id", "request_id", "request_digest", "authorized", "reason",
		]) \
		or not message.guard_id is String:
		return
	var guard_id := str(message.guard_id)
	var pending = _pending_guarded_commits.get(guard_id)
	if not pending is Dictionary \
		or pending.id != message.request_id \
		or str(pending.request_digest) != str(message.request_digest):
		return
	_pending_guarded_commits.erase(guard_id)
	if not bool(message.authorized) or str(message.reason) != "authorized":
		var terminal_reason := str(message.reason)
		if terminal_reason not in [
			"request_terminal", "request_identity_mismatch", "request_already_authorized",
			"commit_guard_rejected", "host_identity_mismatch",
		]:
			terminal_reason = "request_terminal"
		_send_json({
			"type": "response",
			"id": pending.id,
			"error": {"code": -32004, "message": "typed_action_commit_terminal:%s" % terminal_reason},
		})
		return
	_execute_bridge_request(pending)


func _execute_bridge_request(message: Dictionary) -> void:
	var request_id = message.get("id")
	var result: Dictionary = _commands.execute(
		str(message.get("method", "")),
		message.get("params", {}) as Dictionary,
	)
	if result.has("__error__"):
		_send_json({
			"type": "response",
			"id": request_id,
			"error": {"code": -32000, "message": result["__error__"]},
		})
	elif result.has("__runtime_action__"):
		if not _debugger.send_request(request_id, result["__runtime_action__"], result.get("params", {})):
			if result["__runtime_action__"] == "get_runtime_status":
				_send_json({"type": "response", "id": request_id, "result": {"connected": false, "playing": EditorInterface.is_playing_scene(), "runtime_ready": _runtime_ready}})
			else:
				_send_json({"type": "response", "id": request_id, "error": {"code": -32001, "message": "No running Godot game debugger session"}})
	else:
		_send_json({"type": "response", "id": request_id, "result": result})


func _handle_runtime_response(payload) -> void:
	if not payload is Dictionary or not payload.has("id"):
		return
	if payload.has("error"):
		_send_json({"type": "response", "id": payload.id, "error": {"code": -32002, "message": str(payload.error)}})
	else:
		_send_json({"type": "response", "id": payload.id, "result": payload.get("result", {})})


func _send_json(value: Dictionary) -> void:
	if _socket == null or _socket.get_ready_state() != WebSocketPeer.STATE_OPEN:
		return
	var packet := JSON.stringify(value).to_utf8_buffer()
	if packet.size() > _max_message_bytes and value.get("type") == "response":
		packet = JSON.stringify({
			"type": "response",
			"id": value.get("id"),
			"error": {
				"code": BRIDGE_MESSAGE_TOO_LARGE,
				"message": "Godot bridge response exceeds the message byte limit. Check the operation's state before retrying.",
				"data": {
					"direction": "response",
					"actual_bytes": packet.size(),
					"max_bytes": _max_message_bytes,
					"outcome": "unknown",
				},
			},
		}).to_utf8_buffer()
	if packet.size() > _max_message_bytes:
		_socket.close(1009, "Bridge message byte limit exceeded")
		return
	var error := _socket.send(packet, WebSocketPeer.WRITE_MODE_TEXT)
	if error != OK:
		push_warning("Meshy DCC bridge send failed: %s" % error_string(error))
		_socket.close(1011, "Bridge send failed")
