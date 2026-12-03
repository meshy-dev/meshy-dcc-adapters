# frozen_string_literal: true

require 'json'
require 'minitest/autorun'
require 'stringio'
require 'tmpdir'
require 'timeout'

module Sketchup
  class AppObserver
  end
end unless defined?(Sketchup::AppObserver)

module Sketchup
  def self.version
    '26.0.575'
  end
end unless Sketchup.respond_to?(:version)

require_relative '../../src/meshy_dcc_sketchup/sketchup_plugin/runtime'

class RuntimeTest < Minitest::Test
  def setup
    @runtime = MeshyDcc::SketchupAdapter::PluginRuntime.allocate
    @runtime.instance_variable_set(:@token, 'local-token')
  end

  def test_envelope_requires_bounded_correlated_identifiers
    envelope = {
      'jsonrpc' => '2.0',
      'id' => 'a' * 32,
      'token' => 'local-token',
      'method' => 'model.inspect',
      'params' => {}
    }

    assert_nil @runtime.send(:validate_envelope, envelope)
    error = assert_raises(ArgumentError) do
      @runtime.send(:validate_envelope, envelope.merge('id' => 'not-a-request-id'))
    end
    assert_match(/32-character lowercase hex/, error.message)
    error = assert_raises(ArgumentError) do
      @runtime.send(:validate_envelope, envelope.merge('method' => 'ruby.eval!'))
    end
    assert_match(/dotted lowercase identifier/, error.message)
  end

  def test_oversized_response_uses_a_small_non_recursive_error
    payload = @runtime.send(
      :response_payload,
      'b' * 32,
      'result' => 'x' * (MeshyDcc::SketchupAdapter::MAX_MESSAGE_BYTES + 1)
    )

    response = JSON.parse(payload)
    assert_equal 'b' * 32, response['id']
    assert_equal 'response_too_large', response.dig('error', 'code')
    assert_operator payload.bytesize, :<, 1024
  end

  def test_socket_response_is_written_as_one_correlated_line
    state = MeshyDcc::SketchupAdapter::ConnectionState.new(request_id: 'f' * 32)

    @runtime.send(:queue_response, state, 'result' => { 'status' => 'ok' })

    response = JSON.parse(state.output)
    assert_equal 'f' * 32, response['id']
    assert_equal 'ok', response.dig('result', 'status')
    assert state.output.end_with?("\n")
    assert_equal :writing, state.phase
    assert_operator state.io_deadline, :>, Process.clock_gettime(Process::CLOCK_MONOTONIC)
  end

  def test_connection_linger_is_disabled_before_handler_ownership
    options = []
    connection = Object.new
    connection.define_singleton_method(:setsockopt) { |option| options << option }

    @runtime.send(:disable_connection_linger, connection)

    assert_equal 1, options.length
    assert_equal [false, 0], options.first.linger
  end

  def test_invalid_response_id_is_not_reflected
    closed = false
    connection = Object.new
    connection.define_singleton_method(:closed?) { closed }
    connection.define_singleton_method(:close) { closed = true }
    state = MeshyDcc::SketchupAdapter::ConnectionState.new(
      socket: connection,
      request_id: 'attacker-controlled'
    )
    @runtime.instance_variable_set(:@connections, { connection => state })

    @runtime.send(:queue_error_response, state, 'invalid_request', 'bad id')

    assert closed
    assert_empty @runtime.send(:connections)
  end

  def test_slow_connection_does_not_block_authenticated_request
    Dir.mktmpdir do |directory|
      slow = nil
      valid = nil
      begin
        port = start_network_runtime(directory)
        slow = TCPSocket.new('127.0.0.1', port)
        valid = TCPSocket.new('127.0.0.1', port)
        request_id = 'd' * 32
        valid.write(
          JSON.generate(
            'jsonrpc' => '2.0',
            'id' => request_id,
            'token' => 'local-token',
            'method' => 'bridge.health',
            'params' => {}
          ) + "\n"
        )

        response = pump_responses(valid).first

        assert_equal request_id, response['id']
        assert_equal 'ok', response.dig('result', 'status')
        assert_operator(
          @runtime.send(:connections).length,
          :<=,
          MeshyDcc::SketchupAdapter::MAX_CONNECTIONS
        )
      ensure
        slow&.close
        valid&.close
        stop_network_runtime
      end
    end
  end

  def test_partial_utf8_request_round_trips_through_one_frame
    Dir.mktmpdir do |directory|
      client = nil
      begin
        port = start_network_runtime(directory)
        client = TCPSocket.new('127.0.0.1', port)
        request_id = '1' * 32
        payload = JSON.generate(
          'jsonrpc' => '2.0',
          'id' => request_id,
          'token' => 'local-token',
          'method' => 'model.inspect',
          'params' => { 'label' => '中文材质' }
        ).encode(Encoding::UTF_8) + "\n"
        split = payload.index('中'.encode(Encoding::UTF_8)) + 1
        client.write(payload.byteslice(0, split))
        3.times { @runtime.stub(:check_child_liveness, nil) { @runtime.send(:poll) } }
        assert_empty @runtime.instance_variable_get(:@requests)
        client.write(payload.byteslice(split, payload.bytesize - split))

        response = pump_responses(client).first

        assert_equal request_id, response['id']
        assert_equal 'ok', response.dig('result', 'status')
      ensure
        client&.close
        stop_network_runtime
      end
    end
  end

  def test_concurrent_authenticated_connections_are_bounded_by_main_thread_queue
    Dir.mktmpdir do |directory|
      clients = []
      begin
        port = start_network_runtime(directory)
        ids = %w[4 5].map { |digit| digit * 32 }
        clients = ids.map { TCPSocket.new('127.0.0.1', port) }
        clients.zip(ids).each do |client, request_id|
          client.write(
            JSON.generate(
              'jsonrpc' => '2.0',
              'id' => request_id,
              'token' => 'local-token',
              'method' => 'bridge.health',
              'params' => {}
            ) + "\n"
          )
        end

        responses = pump_responses(*clients)

        assert_equal ids.sort, responses.map { |response| response['id'] }.sort
        assert_equal ['busy'], responses.filter_map { |response| response.dig('error', 'code') }
        assert_equal ['ok'], responses.filter_map { |response| response.dig('result', 'status') }
      ensure
        clients.each(&:close)
        stop_network_runtime
      end
    end
  end

  def test_invalid_utf8_and_trailing_frames_are_rejected
    invalid_utf8 = MeshyDcc::SketchupAdapter::ConnectionState.new(
      buffer: "{\"jsonrpc\":\"2.0\",\"id\":\"#{'2' * 32}\",\"token\":\"local-token\",\"method\":\"model.inspect\",\"params\":{\"label\":\"\xFF\"}}".b
    )
    assert_raises(ArgumentError) { @runtime.send(:process_request_payload, invalid_utf8) }

    state = MeshyDcc::SketchupAdapter::ConnectionState.new(buffer: +''.b, phase: :reading)
    closed = false
    socket = Object.new
    socket.define_singleton_method(:recv_nonblock) do |_size, _flags, _buffer, exception:|
      assert_equal false, exception
      "{}\n{}\n".b
    end
    socket.define_singleton_method(:closed?) { closed }
    socket.define_singleton_method(:close) { closed = true }
    state.socket = socket
    @runtime.instance_variable_set(:@connections, { socket => state })
    @runtime.send(:process_readable, state)
    assert closed
    assert_empty @runtime.send(:connections)
  end

  def test_partial_response_write_and_write_deadline
    chunks = []
    exception_modes = []
    shutdown_modes = []
    connection = Object.new
    connection.define_singleton_method(:write_nonblock) do |data, exception:|
      exception_modes << exception
      chunks << data
      [2, data.bytesize].min
    end
    connection.define_singleton_method(:shutdown) { |mode| shutdown_modes << mode }
    state = MeshyDcc::SketchupAdapter::ConnectionState.new(
      socket: connection,
      request_id: '3' * 32,
      phase: :writing,
      output: 'abcdef',
      output_offset: 0,
      io_deadline: Process.clock_gettime(Process::CLOCK_MONOTONIC) + 1
    )

    3.times { @runtime.send(:process_writable, state) }

    assert_equal ['abcdef', 'cdef', 'ef'], chunks
    assert_equal [false, false, false], exception_modes
    assert_equal :closing, state.phase
    assert_equal [Socket::SHUT_WR], shutdown_modes

    closed = false
    stalled = Object.new
    stalled.define_singleton_method(:closed?) { closed }
    stalled.define_singleton_method(:close) { closed = true }
    expired = MeshyDcc::SketchupAdapter::ConnectionState.new(
      socket: stalled,
      phase: :writing,
      io_deadline: Process.clock_gettime(Process::CLOCK_MONOTONIC) - 1
    )
    @runtime.instance_variable_set(:@connections, { stalled => expired })
    @runtime.send(:expire_connections)
    assert closed
    assert_empty @runtime.send(:connections)
  end

  def test_connection_cap_excludes_listener_from_read_set
    listener = Object.new
    @runtime.instance_variable_set(:@listener, listener)
    connections = {}
    MeshyDcc::SketchupAdapter::MAX_CONNECTIONS.times do
      socket = Object.new
      connections[socket] = MeshyDcc::SketchupAdapter::ConnectionState.new(
        socket: socket,
        phase: :waiting,
        authenticated: true,
        response_queue: Queue.new,
        request_deadline: Time.now.to_f + 1
      )
    end
    @runtime.instance_variable_set(:@connections, connections)
    read_sets = []
    IO.stub(:select, lambda { |reads, _writes, _errors, _timeout|
      read_sets << reads
      nil
    }) do
      @runtime.send(:pump_socket_events)
    end

    assert_empty read_sets.first
  end

  # --- connections that have not shown the token --------------------------

  def health_request(request_id)
    JSON.generate(
      'jsonrpc' => '2.0', 'id' => request_id, 'token' => 'local-token', 'method' => 'bridge.health', 'params' => {}
    ) + "\n"
  end

  def poll_until
    Timeout.timeout(2) do
      @runtime.stub(:check_child_liveness, nil) do
        until yield
          @runtime.send(:poll)
          sleep(0.005)
        end
      end
    end
  end

  def pending_states
    @runtime.send(:connections).values.reject(&:authenticated)
  end

  def test_unauthenticated_connections_have_a_short_deadline_and_their_own_cap
    assert_operator MeshyDcc::SketchupAdapter::AUTH_DEADLINE_SECS, :<=, 2.0
    assert_operator MeshyDcc::SketchupAdapter::MAX_PENDING_CONNECTIONS, :<, MeshyDcc::SketchupAdapter::MAX_CONNECTIONS
  end

  def test_a_silent_connection_is_closed_once_its_auth_deadline_passes
    Dir.mktmpdir do |directory|
      silent = nil
      begin
        port = start_network_runtime(directory)
        silent = TCPSocket.new('127.0.0.1', port)
        poll_until { pending_states.length == 1 }
        pending_states.first.io_deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) - 0.1

        poll_until { @runtime.send(:connections).empty? }

        assert_nil silent.read_nonblock(1, exception: false) # closed by the bridge
      ensure
        silent&.close
        stop_network_runtime
      end
    end
  end

  def test_silent_connections_cannot_take_the_slots_of_an_authenticated_sidecar
    Dir.mktmpdir do |directory|
      silent = []
      valid = nil
      begin
        port = start_network_runtime(directory)
        # More silent connections than the bridge has slots at all; each one is
        # accepted before the next connects.
        (MeshyDcc::SketchupAdapter::MAX_CONNECTIONS + 4).times do
          silent << TCPSocket.new('127.0.0.1', port)
          listener = @runtime.instance_variable_get(:@listener)
          poll_until { IO.select([listener], nil, nil, 0).nil? }
        end
        assert_equal MeshyDcc::SketchupAdapter::MAX_PENDING_CONNECTIONS, pending_states.length

        valid = TCPSocket.new('127.0.0.1', port)
        valid.write(health_request('e' * 32))
        response = pump_responses(valid).first

        assert_equal 'ok', response.dig('result', 'status')
      ensure
        silent.each(&:close)
        valid&.close
        stop_network_runtime
      end
    end
  end

  def test_a_large_request_that_arrived_before_its_deadline_is_served
    Dir.mktmpdir do |directory|
      client = nil
      begin
        port = start_network_runtime(directory)
        client = TCPSocket.new('127.0.0.1', port)
        poll_until { pending_states.length == 1 }
        # The frame is already in the socket, but SketchUp was busy past the
        # deadline (a long command on the main thread) before reading it.
        client.write(health_request('f' * 32).chomp + (' ' * 80_000) + "\n")
        sleep(0.05)
        pending_states.first.io_deadline = Process.clock_gettime(Process::CLOCK_MONOTONIC) - 0.1

        response = pump_responses(client).first

        assert_equal 'ok', response.dig('result', 'status')
      ensure
        client&.close
        stop_network_runtime
      end
    end
  end

  class QuietSocket
    attr_reader :closed

    def recv_nonblock(*_args, exception: true)
      :wait_readable
    end

    def set_encoding(_encoding); end

    def closed?
      @closed == true
    end

    def close
      @closed = true
    end
  end

  def test_authenticated_connections_beyond_the_pending_pool_still_leave_room_to_accept
    now = Process.clock_gettime(Process::CLOCK_MONOTONIC)
    connections = {}
    12.times do
      socket = QuietSocket.new
      connections[socket] = MeshyDcc::SketchupAdapter::ConnectionState.new(
        socket: socket, phase: :waiting, authenticated: true, response_queue: Queue.new, request_deadline: Time.now.to_f + 5
      )
    end
    pending = Array.new(MeshyDcc::SketchupAdapter::MAX_PENDING_CONNECTIONS) do |index|
      socket = QuietSocket.new
      connections[socket] = MeshyDcc::SketchupAdapter::ConnectionState.new(
        socket: socket, phase: :reading, authenticated: false, buffer: +''.b, accepted_at: now + index, io_deadline: now + 5
      )
      socket
    end
    @runtime.instance_variable_set(:@connections, connections)
    incoming = [QuietSocket.new]
    listener = Object.new
    listener.define_singleton_method(:accept_nonblock) { incoming.empty? ? raise(IO::EAGAINWaitReadable) : incoming.shift }
    @runtime.instance_variable_set(:@listener, listener)
    read_sets = []
    newcomer = incoming.first

    IO.stub(:select, lambda { |reads, _writes, _errors, _timeout|
      read_sets << reads
      [reads.include?(listener) ? [listener] : [], []]
    }) do
      @runtime.send(:pump_socket_events)
    end

    # 20 connections in all, but only 12 authenticated: the listener stays in
    # the read set, the newcomer is accepted and the oldest pending one goes.
    assert_includes read_sets.first, listener
    assert connections.key?(newcomer)
    assert pending.first.closed?
    assert_equal 12, connections.values.count(&:authenticated)
    assert_equal MeshyDcc::SketchupAdapter::MAX_PENDING_CONNECTIONS, connections.values.count { |state| !state.authenticated }
  end

  def test_a_frame_with_the_wrong_token_is_not_counted_as_authenticated
    state = MeshyDcc::SketchupAdapter::ConnectionState.new(
      buffer: JSON.generate(
        'jsonrpc' => '2.0', 'id' => 'c' * 32, 'token' => 'wrong-token', 'method' => 'bridge.health', 'params' => {}
      ).b,
      phase: :reading,
      authenticated: false
    )

    assert_raises(SecurityError) { @runtime.send(:process_request_payload, state) }
    refute state.authenticated
  end

  def test_stop_timer_pump_closes_slow_clients
    Dir.mktmpdir do |directory|
      slow = nil
      begin
        port = start_network_runtime(directory)
        slow = TCPSocket.new('127.0.0.1', port)
        Timeout.timeout(2) do
          while @runtime.send(:connections).empty?
            @runtime.stub(:check_child_liveness, nil) { @runtime.send(:poll) }
            sleep(0.01)
          end
        end

        stop_network_runtime

        assert_empty @runtime.send(:connections)
      ensure
        slow&.close
        stop_network_runtime
      end
    end
  end

  def test_poll_continues_after_child_liveness_error
    Dir.mktmpdir do |directory|
      configure_runtime(directory)
      checks = 0
      child_alive = lambda do
        checks += 1
        raise Errno::EINVAL, 'unsupported probe' if checks == 1

        true
      end

      @runtime.stub(:child_alive?, child_alive) do
        @runtime.send(:poll)
        response_queue = Queue.new
        @runtime.instance_variable_get(:@requests).push(
          MeshyDcc::SketchupAdapter::Request.new(
            id: 'e' * 32,
            method: 'bridge.health',
            params: {},
            response_queue: response_queue,
            deadline: Time.now.to_f + 2
          )
        )
        @runtime.send(:poll)

        assert_equal 'ok', response_queue.pop.dig('result', 'status')
      end
    end
  end

  def test_stop_child_does_not_signal_an_exited_child
    @runtime.instance_variable_set(:@child_pid, 12_345)

    @runtime.stub(:child_alive?, false) do
      Process.stub(:kill, ->(*) { flunk('an exited child must not be signalled') }) do
        @runtime.send(:stop_child)
      end
    end

    assert_nil @runtime.instance_variable_get(:@child_pid)
  end

  def test_stop_child_uses_the_platform_signal_and_reaps_the_child
    @runtime.instance_variable_set(:@child_pid, 12_345)
    alive = [true, false]
    signals = []

    @runtime.stub(:child_alive?, -> { alive.shift }) do
      @runtime.stub(:child_stop_signal, 'KILL') do
        Process.stub(:kill, ->(signal, pid) { signals << [signal, pid] }) do
          @runtime.send(:stop_child)
        end
      end
    end

    assert_equal [['KILL', 12_345]], signals
    assert_nil @runtime.instance_variable_get(:@child_pid)
  end

  def test_stop_child_is_idempotent_when_windows_reports_invalid_argument
    @runtime.instance_variable_set(:@child_pid, 12_345)

    @runtime.stub(:child_alive?, true) do
      @runtime.stub(:child_stop_signal, 'KILL') do
        Process.stub(:kill, ->(*) { raise Errno::EINVAL, 'child already exited' }) do
          @runtime.send(:stop_child)
        end
      end
    end

    assert_nil @runtime.instance_variable_get(:@child_pid)
  end

  def test_connection_failure_diagnostic_does_not_record_identifier_value
    request_id = 'c' * 32
    _, diagnostic = capture_io do
      @runtime.send(
        :record_connection_failure,
        'validate',
        request_id,
        ArgumentError.new('sensitive detail'),
        'invalid_request'
      )
    end

    assert_includes diagnostic, 'code=invalid_request stage=validate error=ArgumentError'
    assert_includes diagnostic, 'id_present=true id_bytes=32 id_valid=true'
    refute_includes diagnostic, request_id
    refute_includes diagnostic, 'sensitive detail'
  end

  # --- sidecar launch ----------------------------------------------------

  def test_server_argv_json_launches_the_package_python_directly
    Dir.mktmpdir do |directory|
      python = File.join(directory, 'python', 'pythonw.exe')
      Dir.mkdir(File.dirname(python))
      File.write(python, 'binary')
      File.write(
        File.join(directory, 'server_argv.json'),
        JSON.generate('schema_version' => 1, 'argv' => [python, '-I', '-m', 'meshy_dcc_sketchup'])
      )
      File.write(File.join(directory, 'server_path.txt'), File.join(directory, 'launcher.cmd'))
      spawned = launch_with(directory)

      env, *argv = spawned[:args]
      assert_equal [python, '-I', '-m', 'meshy_dcc_sketchup', 'serve',
                    '--host-pid', Process.pid.to_s, '--bridge-port', '4321'], argv
      assert_equal '127.0.0.1', env['MESHY_DCC_SKETCHUP_BRIDGE_HOST']
      assert_equal '4321', env['MESHY_DCC_SKETCHUP_BRIDGE_PORT']
      assert_equal 'local-token', env['MESHY_DCC_SKETCHUP_BRIDGE_TOKEN']
      assert_equal Sketchup.version.to_s, env['MESHY_DCC_SKETCHUP_VERSION']
      assert_equal Process.pid.to_s, env['MESHY_DCC_SKETCHUP_HOST_PID']
      assert(env.keys.grep(/BRIDGE|HOST_PID/).all? { |key| key.start_with?('MESHY_DCC_SKETCHUP_') })
    end
  end

  def test_launch_passes_the_isolated_meshy_dcc_environment_through
    Dir.mktmpdir do |directory|
      server = File.join(directory, 'sidecar')
      File.write(server, '#!/bin/sh')
      File.write(File.join(directory, 'server_path.txt'), server)
      previous = ENV.to_h.slice('MESHY_DCC_GATEWAY_PORT', 'MESHY_DCC_REGISTRY_DIR')
      ENV['MESHY_DCC_GATEWAY_PORT'] = '29769'
      ENV['MESHY_DCC_REGISTRY_DIR'] = File.join(directory, 'registry')
      begin
        env, *argv = launch_with(directory)[:args]
      ensure
        %w[MESHY_DCC_GATEWAY_PORT MESHY_DCC_REGISTRY_DIR].each { |key| ENV[key] = previous[key] }
      end

      assert_equal server, argv.first
      assert_equal '29769', env['MESHY_DCC_GATEWAY_PORT']
      assert_equal File.join(directory, 'registry'), env['MESHY_DCC_REGISTRY_DIR']
    end
  end

  def test_server_override_environment_wins_over_installed_files
    Dir.mktmpdir do |directory|
      override = File.join(directory, 'dev-sidecar')
      File.write(override, '#!/bin/sh')
      File.write(File.join(directory, 'server_argv.json'), JSON.generate('argv' => ['/nowhere/python']))
      previous = ENV['MESHY_DCC_SKETCHUP_SERVER']
      ENV['MESHY_DCC_SKETCHUP_SERVER'] = override
      begin
        argv = launch_with(directory)[:args].drop(1)
      ensure
        ENV['MESHY_DCC_SKETCHUP_SERVER'] = previous
      end

      assert_equal override, argv.first
      assert_equal 'serve', argv[1]
    end
  end

  def test_invalid_server_argv_is_refused_before_spawning
    Dir.mktmpdir do |directory|
      real = File.join(directory, 'python')
      File.write(real, 'binary')
      [
        { 'argv' => [] },
        { 'argv' => ['relative/python', '-I'] },
        { 'argv' => [File.join(directory, 'missing-python')] },
        { 'argv' => [real, 7] },
        { 'argv' => [real] + (['-I'] * 16) },
        ['not', 'an', 'object']
      ].each do |payload|
        File.write(File.join(directory, 'server_argv.json'), JSON.generate(payload))
        error = assert_raises(RuntimeError) { launch_with(directory, expect_spawn: false) }
        assert_match(/server_argv\.json/, error.message, payload.inspect)
      end
    end
  end

  def test_missing_server_files_name_the_reinstall
    Dir.mktmpdir do |directory|
      error = assert_raises(RuntimeError) { launch_with(directory, expect_spawn: false) }

      assert_match(/reinstall/, error.message)
    end
  end

  def test_host_refusal_keeps_its_error_code
    commands = Object.new
    commands.define_singleton_method(:execute) do |_method, _params|
      raise MeshyDcc::SketchupAdapter::HostRefusal.new('unsaved_changes', 'save first')
    end
    @runtime.instance_variable_set(:@commands, commands)
    request = MeshyDcc::SketchupAdapter::Request.new(id: 'd' * 32, method: 'session.quit', params: {})

    response = @runtime.send(:execute_request, request)

    assert_equal({ 'error' => { 'code' => 'unsaved_changes', 'message' => 'save first' } }, response)
  end

  def test_a_health_check_refused_with_no_model_carries_the_last_stop
    last_stop = { 'outcome' => 'windows_left_open', 'reason' => 'focus_unchanged', 'windows_closed' => 0 }
    commands = Object.new
    commands.define_singleton_method(:execute) do |_method, _params|
      raise MeshyDcc::SketchupAdapter::HostRefusal.new('host_error', 'No active SketchUp model',
                                                       'last_stop' => last_stop)
    end
    @runtime.instance_variable_set(:@commands, commands)
    request = MeshyDcc::SketchupAdapter::Request.new(id: 'e' * 32, method: 'bridge.health', params: {})

    response = @runtime.send(:execute_request, request)

    assert_equal(
      { 'error' => { 'code' => 'host_error', 'message' => 'No active SketchUp model',
                     'data' => { 'last_stop' => last_stop } } },
      response
    )
  end

  def test_request_deadline_uses_the_meshy_dcc_field
    deadline = ((Time.now.to_f + 30) * 1000).to_i
    envelope = { 'method' => 'model.inspect', 'params' => { '_meshy_dcc_deadline_unix_ms' => deadline } }

    assert_in_delta deadline / 1000.0, @runtime.send(:response_deadline, envelope), 0.001
  end

  private

  def launch_with(directory, expect_spawn: true)
    @runtime.instance_variable_set(:@plugin_dir, directory)
    @runtime.instance_variable_set(:@log_path, File.join(directory, 'sidecar.log'))
    spawned = {}
    spawn = lambda do |*args, **options|
      flunk('spawn must not run') unless expect_spawn
      spawned[:args] = args
      spawned[:options] = options
      4242
    end
    Process.stub(:spawn, spawn) { @runtime.send(:launch_sidecar, 4321) }
    spawned
  ensure
    handle = @runtime.instance_variable_get(:@log_handle)
    handle&.close
    @runtime.instance_variable_set(:@log_handle, nil)
  end

  def configure_runtime(directory)
    commands = Object.new
    commands.define_singleton_method(:execute) { |_method, _params| { 'status' => 'ok' } }
    @runtime.instance_variable_set(:@commands, commands)
    @runtime.instance_variable_set(
      :@requests,
      SizedQueue.new(MeshyDcc::SketchupAdapter::REQUEST_QUEUE_SIZE)
    )
    @runtime.instance_variable_set(:@stopped, false)
    @runtime.instance_variable_set(:@child_pid, 12_345)
    @runtime.instance_variable_set(:@connections, {})
    @runtime.instance_variable_set(:@log_path, File.join(directory, 'sidecar.log'))
  end

  def start_network_runtime(directory)
    configure_runtime(directory)
    listener = TCPServer.new('127.0.0.1', 0)
    listener.listen(8)
    @runtime.instance_variable_set(:@listener, listener)
    listener.addr[1]
  end

  def pump_responses(*clients)
    Timeout.timeout(2) do
      @runtime.stub(:check_child_liveness, nil) do
        loop do
          @runtime.send(:poll)
          if clients.all? { |client| IO.select([client], nil, nil, 0) }
            return clients.map { |client| JSON.parse(client.gets) }
          end
          sleep(0.005)
        end
      end
    end
  end

  def stop_network_runtime
    return unless @runtime

    @runtime.instance_variable_set(:@stopped, true)
    @runtime.send(:connections).values.each do |state|
      @runtime.send(:close_connection_state, state)
    end
    listener = @runtime.instance_variable_get(:@listener)
    listener&.close unless listener&.closed?
    @runtime.instance_variable_set(:@listener, nil)
  end
end
