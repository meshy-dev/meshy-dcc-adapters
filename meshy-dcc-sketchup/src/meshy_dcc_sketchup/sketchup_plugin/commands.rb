# frozen_string_literal: true

require 'pathname'
require 'time'
require_relative 'verification'

module MeshyDcc
  module SketchupAdapter
    # A command the host declined for a reason the caller can act on. The
    # runtime forwards `code` as the bridge error code instead of host_error.
    class HostRefusal < StandardError
      attr_reader :code, :data

      # data, when given, travels with the error to the sidecar.
      def initialize(code, message, data = nil)
        @code = code
        @data = data
        super(message)
      end
    end

    class Commands
      MAX_LIST_ITEMS = 500
      MAX_OPTION_KEYS = 64
      MAX_PROBE_SYMBOLS = 128
      ADAPTER_VERSION = '0.1.0'
      OPTION_KEY_PATTERN = /\A[a-z][a-z0-9_]{0,63}\z/.freeze
      PROBE_ENTRY_PATTERN = /\A[A-Z][A-Za-z0-9]*(?:::[A-Z][A-Za-z0-9]*)*[#.][A-Za-z_][A-Za-z0-9_]*[?!=]?\z/.freeze
      IMPORT_EXTENSIONS = %w[.3ds .dae .dwg .dxf .glb .ifc .kmz .skp .stl .usdz].freeze
      MESHY_IMPORT_EXTENSIONS = %w[.glb .usdz].freeze
      # Formats a Meshy model may come in that SketchUp cannot import itself.
      IMPORT_FORMAT_HINTS = {
        '.obj' => 'SketchUp has no built-in OBJ importer.',
        '.fbx' => 'SketchUp has no built-in FBX importer.',
        '.gltf' => 'SketchUp imports glTF only as a single binary .glb file.'
      }.freeze
      IMPORT_ROUTE = 'Download the model from Meshy as GLB or USDZ and import that file.'
      TEXTURE_EXTENSIONS = %w[.bmp .jpg .jpeg .png .tif .tiff].freeze
      # SketchUp 2025 metallic-roughness channels: the enable flag, the scalar
      # and the texture accessor of each. Every call is guarded by respond_to?,
      # so a pre-2025 host reads as `supported: false` instead of raising.
      PBR_CHANNELS = {
        'metallic' => { 'enabled' => 'metalness_enabled', 'factor' => 'metallic_factor', 'texture' => 'metallic_texture', 'max' => 1.0 },
        'roughness' => { 'enabled' => 'roughness_enabled', 'factor' => 'roughness_factor', 'texture' => 'roughness_texture', 'max' => 1.0 },
        'normal' => { 'enabled' => 'normal_enabled', 'factor' => 'normal_scale', 'texture' => 'normal_texture', 'max' => 10.0 },
        'ao' => { 'enabled' => 'ao_enabled', 'factor' => 'ao_strength', 'texture' => 'ao_texture', 'max' => 1.0 }
      }.freeze
      PBR_TEXTURE_CHANNELS = (['basecolor'] + PBR_CHANNELS.keys).freeze
      # Channels SketchUp enables only once their texture is set.
      TEXTURE_BOUND_CHANNELS = %w[normal ao].freeze
      NORMAL_STYLES = { 'opengl' => :NORMAL_STYLE_OPENGL, 'directx' => :NORMAL_STYLE_DIRECTX }.freeze
      MATERIAL_PBR_KEYS = (
        PBR_CHANNELS.flat_map { |_channel, names| [names['factor'], "#{names['texture']}_path"] } + ['normal_style']
      ).freeze
      PBR_REQUIRED = 'PBR materials need SketchUp 2025 or newer; this SketchUp has no PBR material API'
      # A 200k-triangle import can expose three edge entities per face.
      MAX_INSPECT_NODES = 1_000_000
      MAX_INSPECT_DEPTH = 32
      QUIT_DELAY_SECS = 0.5
      MAX_WINDOWS_CLOSED = 64
      EXPORT_EXTENSIONS = %w[.3ds .dae .dwg .dxf .fbx .glb .ifc .kmz .obj .pdf .stl .usdz .wrl .xsi].freeze
      UNIT_FACTORS = {
        'inches' => 1.0,
        'feet' => 12.0,
        'millimeters' => 1.0 / 25.4,
        'centimeters' => 1.0 / 2.54,
        'meters' => 1.0 / 0.0254
      }.freeze

      def initialize
        @commands = {
          'diagnostics.ping' => method(:ping),
          'diagnostics.api_probe' => method(:api_probe),
          'model.inspect' => method(:inspect_model),
          'model.list_entities' => method(:list_entities),
          'model.save' => method(:save_model),
          'model.save_copy' => method(:save_copy),
          'model.validate' => method(:validate_model),
          'model.import' => method(:import_model),
          'meshy.import_model' => method(:meshy_import_model),
          'meshy.inspect_model' => method(:meshy_inspect_model),
          'session.quit' => method(:quit_session),
          'model.export' => method(:export_model),
          'geometry.add_box' => method(:add_box),
          'geometry.add_cylinder' => method(:add_cylinder),
          'geometry.group' => method(:group_entities),
          'entity.transform' => method(:transform_entity),
          'entity.rename' => method(:rename_entity),
          'entity.erase' => method(:erase_entities),
          'entity.select' => method(:select_entities),
          'materials.list' => method(:list_materials),
          'materials.create' => method(:create_material),
          'materials.update' => method(:update_material),
          'materials.assign' => method(:assign_material),
          'materials.remove' => method(:remove_material),
          'scenes.list' => method(:list_scenes),
          'scenes.create' => method(:create_scene),
          'scenes.update' => method(:update_scene),
          'scenes.remove' => method(:remove_scene),
          'tags.list' => method(:list_tags),
          'tags.create' => method(:create_tag),
          'tags.assign' => method(:assign_tag),
          'tags.remove' => method(:remove_tag)
        }.freeze
        @last_import_ids = nil
      end

      def execute(command_name, params)
        command = @commands[command_name]
        raise ArgumentError, "Unsupported SketchUp command: #{command_name}" unless command

        values = params.dup
        deadline = values.delete('_meshy_dcc_deadline_unix_ms')
        if deadline && integer(deadline, 'deadline') < (Time.now.to_f * 1000).to_i
          raise 'SketchUp request expired before main-thread execution'
        end
        command.call(values)
      end

      private

      def ping(params)
        require_keys(params, [])
        current = Sketchup.active_model
        # Still an error with no model focused, but one that carries how the
        # last safe stop ended: a stop that left SketchUp up can leave no model
        # focused, which is when the caller most needs to read it.
        raise HostRefusal.new('host_error', 'No active SketchUp model', 'last_stop' => @last_stop) unless current

        {
          'status' => 'ok',
          'sketchup_version' => Sketchup.version.to_s,
          'ruby_version' => RUBY_VERSION.to_s,
          'host_pid' => Process.pid,
          'adapter_version' => ADAPTER_VERSION,
          'plugin_path' => File.expand_path(__dir__),
          'host_thread_id' => Thread.current.object_id,
          'command_count' => @commands.length,
          'model_valid' => current.respond_to?(:valid?) ? current.valid? : false,
          # The last safe stop, seen only while SketchUp is still up:
          # quit_requested (Sketchup.quit was called) or windows_left_open.
          # Cleared when the next stop starts.
          'last_stop' => @last_stop
        }
      end

      # Answer "does this host expose the API the adapter depends on?" without
      # the Ruby side owning a second copy of the list. The caller (the Python
      # doctor) reads the symbols out of compat_matrix.json and sends them, so
      # the matrix stays the single source of truth across both runtimes.
      def api_probe(params)
        require_keys(params, %w[symbols], %w[symbols])
        symbols = params['symbols']
        raise ArgumentError, 'symbols must be an array' unless symbols.is_a?(Array)
        raise ArgumentError, "symbols must contain at most #{MAX_PROBE_SYMBOLS} entries" if symbols.length > MAX_PROBE_SYMBOLS

        {
          'status' => 'ok',
          'sketchup_version' => Sketchup.version.to_s,
          'ruby_version' => RUBY_VERSION.to_s,
          'probe' => symbols.map { |entry| probe_entry(entry) }
        }
      end

      def inspect_model(params)
        require_keys(params, [])
        entities = model.entities.to_a
        type_counts = entities.each_with_object(Hash.new(0)) do |entity, counts|
          counts[entity.typename.to_s] += 1
        end
        {
          'title' => model.title.to_s,
          'name' => model.name.to_s,
          'path' => model.path.to_s,
          'guid' => model.guid.to_s,
          'modified' => model.modified?,
          'valid' => model.valid?,
          'root_entity_count' => entities.length,
          'root_entity_types' => type_counts.sort.to_h,
          'material_count' => model.materials.length,
          'scene_count' => model.pages.length,
          'tag_count' => model.layers.length,
          'selection_count' => model.selection.length,
          'active_edit_depth' => Array(model.active_path).length,
          'bounds' => bounds_summary(model.bounds)
        }
      end

      def list_entities(params)
        require_keys(params, %w[kind limit])
        kind = optional_string(params['kind'])
        limit = params.key?('limit') ? integer(params['limit'], 'limit', 1, MAX_LIST_ITEMS) : 200
        values = model.entities.to_a
        values.select! { |entity| entity.typename.to_s.casecmp?(kind) } if kind
        {
          'entities' => values.first(limit).map { |entity| entity_summary(entity) },
          'total' => values.length,
          'truncated' => values.length > limit,
          'scope' => 'root'
        }
      end

      def save_model(params)
        require_keys(params, %w[path overwrite])
        overwrite = params.key?('overwrite') ? boolean(params['overwrite'], 'overwrite') : false
        path = params.key?('path') ? output_file(params['path'], 'path', ['.skp']) : nil
        reject_existing(path, overwrite) if path && !same_path?(path, current_model_path)
        result = path ? model.save(path) : model.save
        raise 'SketchUp did not save the model' unless result

        saved_path = model.path.to_s.empty? ? path.to_s : model.path.to_s
        checks = []
        Verification.check_file_written!('model.save', checks, saved_path)
        Verification.check!('model.save', checks, 'model_not_modified', false, model.modified?)
        { 'path' => model.path.to_s, 'saved' => true, 'modified' => model.modified? }
          .merge(Verification.verified('model.save', checks))
      end

      def save_copy(params)
        require_keys(params, %w[path overwrite], %w[path])
        overwrite = params.key?('overwrite') ? boolean(params['overwrite'], 'overwrite') : false
        path = output_file(params['path'], 'path', ['.skp'])
        reject_existing(path, overwrite)
        result = model.save_copy(path)
        raise 'SketchUp did not save the model copy' unless result

        checks = []
        Verification.check_file_written!('model.save_copy', checks, path)
        { 'path' => path, 'saved' => true, 'current_model_path' => model.path.to_s }
          .merge(Verification.verified('model.save_copy', checks))
      end

      def validate_model(params)
        require_keys(params, [])
        invalid = model.entities.to_a.reject(&:valid?)
        {
          'valid' => model.valid? && invalid.empty?,
          'invalid_root_entity_ids' => invalid.map { |entity| persistent_id(entity) },
          'modified' => model.modified?,
          'root_entity_count' => model.entities.length
        }
      end

      def import_model(params)
        require_keys(params, %w[path options], %w[path])
        path = import_file(params['path'], IMPORT_EXTENSIONS)
        options = import_options(params.fetch('options', {}))
        before = import_snapshot
        run_import(path, options)

        after_count = model.entities.length
        added = import_diff(before)
        checks = []
        # Import must not remove geometry. A count increase is the expected
        # outcome but is not asserted, because a legitimate import can add
        # nothing to the root context (for example a file that imports entirely
        # into a definition). Losing entities, however, is never legitimate.
        Verification.check_count_not_decreased!('model.import', checks, before[:count], after_count)
        Verification.check!('model.import', checks, 'source_file_readable', true, File.file?(path))
        {
          'path' => path, 'imported' => true, 'root_entity_count' => after_count,
          'imported_entities' => added[:entities].first(MAX_LIST_ITEMS).map { |item| entity_summary(item) },
          'imported_materials' => added[:materials].first(MAX_LIST_ITEMS).map { |item| material_summary(item) }
        }.merge(Verification.verified('model.import', checks))
      end

      # Import one Meshy GLB or USDZ, place what the importer left only as a
      # definition, optionally bind PBR texture files, and read the result back.
      # The importer runs its own undo step; placement and binding are one more
      # each. DefinitionList#import (SketchUp 2021.1+) is preferred because it
      # imports a component definition without the interactive placement tool
      # that Model#import starts.
      def meshy_import_model(params)
        require_keys(params, %w[path pbr_textures material place], %w[path])
        path = import_file(params['path'], MESHY_IMPORT_EXTENSIONS, 'Meshy import accepts .glb or .usdz')
        textures = params.key?('pbr_textures') ? pbr_texture_files(params['pbr_textures']) : {}
        material_name = params.key?('material') ? non_empty_string(params['material'], 'material') : nil
        place = params.key?('place') ? boolean(params['place'], 'place') : true
        pbr_channels = textures.keys - ['basecolor']
        if pbr_channels.any? && !pbr_host?
          raise ArgumentError, "#{PBR_REQUIRED}; pbr_textures #{pbr_channels.sort.join(', ')} cannot be bound"
        end

        before = import_snapshot
        imported, route = import_definition(path, { show_summary: false })
        added = import_diff(before)
        if imported && !added[:definitions].include?(imported) && !added[:entities].include?(imported)
          added[:definitions] << imported
        end
        checks = []
        Verification.check!('meshy.import_model', checks, 'source_file_readable', true, File.file?(path))
        Verification.check!(
          'meshy.import_model', checks, 'imported_content_present', true,
          added[:entities].any? || added[:definitions].any? || added[:materials].any?
        )
        roots = added[:entities]
        unplaced = added[:definitions].select { |definition| definition.instances.empty? }
        placed = []
        # Placement commits on its own, so a texture binding that fails below
        # never takes the placed model with it.
        if place && roots.empty? && unplaced.any?
          with_operation('Meshy DCC Place Imported Model') do
            unplaced.each do |definition|
              instance = model.entities.add_instance(definition, Geom::Transformation.new)
              Verification.check_entity_present!('meshy.import_model', checks, model, persistent_id(instance))
              placed << definition
              roots << instance
            end
          end
          unplaced = []
        end
        @last_import_ids = roots.map { |item| persistent_id(item) }
        target = nil
        bound = []
        unless textures.empty?
          with_operation('Meshy DCC Bind PBR Textures') do
            target = pbr_target_material(material_name, added[:materials], roots, path)
            bound = bind_pbr_textures(target, textures, checks)
          end
        end

        Verification.check_count_not_decreased!('meshy.import_model', checks, before[:count], model.entities.length)
        materials = import_diff(before)[:materials]
        {
          'path' => path,
          'import_route' => route,
          'imported_entities' => roots.first(MAX_LIST_ITEMS).map { |item| entity_summary(item) },
          'imported_materials' => materials.first(MAX_LIST_ITEMS).map { |item| material_summary(item) },
          'placed_definitions' => placed.map { |definition| definition.name.to_s },
          'unplaced_definitions' => unplaced.map { |definition| definition.name.to_s },
          'pbr_material' => target&.name&.to_s,
          'pbr_bound' => bound.sort,
          'readback' => inspect_entities(roots),
          'model_ref' => model.object_id
        }.merge(Verification.verified('meshy.import_model', checks))
      end

      def meshy_inspect_model(params)
        require_keys(params, %w[entity_ids])
        ids = params.key?('entity_ids') ? entity_id_array(params['entity_ids']) : @last_import_ids
        if ids.nil? || ids.empty?
          raise ArgumentError, 'entity_ids is required until meshy.import_model has imported something in this session'
        end

        inspect_entities(ids.map { |id| entity(id) })
      end

      # The safe stop's quit. An unsaved model is refused unless the caller
      # agreed to lose it; the quit itself runs from a one-shot timer so the
      # reply leaves before SketchUp starts shutting down.
      # Sketchup.active_model is the focused model only. On macOS several
      # model windows can be open, and the Ruby API has no call that lists
      # them. Without discard_unsaved a clean focused model is quit anyway:
      # an unsaved window elsewhere makes Sketchup.quit show its save prompt,
      # which holds SketchUp up until the user answers but loses nothing
      # (other_windows_unchecked tells the caller this can happen).
      def quit_session(params)
        require_keys(params, %w[discard_unsaved])
        discard = params.key?('discard_unsaved') ? boolean(params['discard_unsaved'], 'discard_unsaved') : false
        current = Sketchup.active_model
        modified = current ? current.modified? == true : false
        single = single_model_host?
        if !discard && modified
          raise HostRefusal.new(
            'unsaved_changes',
            'The SketchUp model has unsaved changes. Save it, or stop with discard_unsaved once the user agrees to lose them.'
          )
        end
        if discard && !single && !focus_moves_on_close?
          raise HostRefusal.new(
            'manual_close_required',
            "SketchUp #{Sketchup.version} is older than 2024.0: closing a model may leave no window focused while " \
            'others stay open, so the other model windows cannot be closed unattended. Close the other model ' \
            'windows by hand, saving what should be kept, then quit SketchUp.'
          )
        end

        # A new stop starts: what an earlier one left behind no longer holds.
        # A refused stop starts nothing, so it keeps the earlier outcome.
        @last_stop = nil
        fired = false
        timer = nil
        timer = UI.start_timer(QUIT_DELAY_SECS, false) do
          # A timer whose block opens a modal dialog can fire again; quit once.
          next if fired

          fired = true
          UI.stop_timer(timer) if timer
          if discard && single
            current.close(true) if modified && current.respond_to?(:close)
          elsif discard
            reason, closed = close_model_windows_without_saving
            # A window may still be open, possibly unsaved: Sketchup.quit would
            # stop at its save prompt, so stay up and say so instead.
            next record_windows_left_open(reason, closed) if reason
          end
          # Read only if SketchUp is still up afterwards: held at a save
          # prompt, or the user cancelled one.
          record_quit_requested(discard)
          Sketchup.quit
        end
        { 'quitting' => true, 'modified' => modified, 'discard_unsaved' => discard, 'other_windows_unchecked' => !single }
      end

      # Sketchup.mdi? (SketchUp 2026.2+) says whether this host runs several
      # model windows; before it, only Windows is known to have one model.
      def single_model_host?
        return !Sketchup.mdi? if Sketchup.respond_to?(:mdi?)

        Sketchup.respond_to?(:platform) && Sketchup.platform == :platform_win
      end

      # Model#close (SketchUp 2015) focuses the next model window from 2024.0;
      # before that Sketchup.active_model can be nil while other models stay
      # open, so older multi-window hosts are refused before anything closes.
      def focus_moves_on_close?
        host_release_year >= 2024
      end

      # Sketchup.version reads "24.0.553" for SketchUp 2024.
      def host_release_year
        major = Sketchup.version.to_s.split('.').first.to_i
        major < 100 ? 2000 + major : major
      end

      # Model#close closes only the focused model on macOS, so close whatever
      # is focused until no model is focused any more. The live model object
      # names the window: Model#guid names the saved file, and a copy of a file
      # shares it until it is modified and saved.
      #
      # Nothing is focused when Sketchup.active_model is nil or false: the API
      # documents false when there is no model, and Model#close mentions nil.
      #
      # Returns [nil, count] once nothing is focused, or [reason, count] when it
      # stopped while a window may still be open:
      # - focus_unchanged: a model already closed is still focused;
      # - model_invalid: the focused model is no longer valid;
      # - model_not_closable: what is focused has no close;
      # - window_limit: MAX_WINDOWS_CLOSED were closed and a model is focused.
      # count is how many windows went away; with focus_unchanged the one
      # still focused is not counted.
      def close_model_windows_without_saving
        closed = []
        MAX_WINDOWS_CLOSED.times do
          current = Sketchup.active_model
          return [nil, closed.length] unless current
          if closed.any? { |model| model.equal?(current) }
            return ['focus_unchanged', closed.count { |model| !model.equal?(current) }]
          end
          return ['model_invalid', closed.length] if current.respond_to?(:valid?) && !current.valid?
          return ['model_not_closable', closed.length] unless current.respond_to?(:close)

          closed << current
          current.close(true)
        end
        Sketchup.active_model ? ['window_limit', closed.length] : [nil, closed.length]
      end

      def record_quit_requested(discard)
        @last_stop = { 'outcome' => 'quit_requested', 'discard_unsaved' => discard, 'at' => Time.now.utc.iso8601 }
      end

      def record_windows_left_open(reason, closed)
        @last_stop = {
          'outcome' => 'windows_left_open',
          'reason' => reason,
          'windows_closed' => closed,
          'at' => Time.now.utc.iso8601
        }
        warn("Meshy DCC safe stop did not quit SketchUp: model windows may still be open (#{reason}, " \
             "#{closed} closed). Close them by hand, then quit SketchUp.")
        nil
      end

      def export_model(params)
        require_keys(params, %w[path options overwrite], %w[path])
        overwrite = params.key?('overwrite') ? boolean(params['overwrite'], 'overwrite') : false
        path = output_file(params['path'], 'path', EXPORT_EXTENSIONS)
        reject_existing(path, overwrite)
        options = symbol_keyed_options(params.fetch('options', {}), 'options')
        result = options.empty? ? model.export(path) : model.export(path, options)
        raise "SketchUp export failed: #{path}" unless result

        checks = []
        Verification.check_file_written!('model.export', checks, path)
        { 'path' => path, 'exported' => true, 'exists' => File.file?(path) }
          .merge(Verification.verified('model.export', checks))
      end

      def add_box(params)
        require_keys(params, %w[origin width depth height unit name], %w[width depth height])
        unit = unit_name(params.fetch('unit', 'meters'))
        origin = point(params.fetch('origin', [0, 0, 0]), 'origin', unit)
        width = positive_length(params['width'], 'width', unit)
        depth = positive_length(params['depth'], 'depth', unit)
        height = positive_length(params['height'], 'height', unit)
        name = optional_string(params['name']) || 'Meshy DCC Box'
        created = nil
        checks = []
        with_operation('Meshy DCC Add Box') do
          group = model.entities.add_group
          group.name = name
          points = [
            origin,
            offset_point(origin, width, 0, 0),
            offset_point(origin, width, depth, 0),
            offset_point(origin, 0, depth, 0)
          ]
          face = group.entities.add_face(points)
          raise 'SketchUp could not create the box base face' unless face

          face.reverse! if face.normal.z.negative?
          face.pushpull(height)
          created = group
          verify_added_geometry('geometry.add_box', checks, group, name, [width, depth, height])
        end
        { 'entity' => entity_summary(created), 'unit' => unit }
          .merge(Verification.verified('geometry.add_box', checks))
      end

      def add_cylinder(params)
        require_keys(
          params,
          %w[center radius height segments unit name],
          %w[radius height]
        )
        unit = unit_name(params.fetch('unit', 'meters'))
        center = point(params.fetch('center', [0, 0, 0]), 'center', unit)
        radius = positive_length(params['radius'], 'radius', unit)
        height = positive_length(params['height'], 'height', unit)
        segments = integer(params.fetch('segments', 24), 'segments', 3, 128)
        name = optional_string(params['name']) || 'Meshy DCC Cylinder'
        created = nil
        checks = []
        with_operation('Meshy DCC Add Cylinder') do
          group = model.entities.add_group
          group.name = name
          edges = group.entities.add_circle(center, [0, 0, 1], radius, segments)
          face = group.entities.add_face(edges)
          raise 'SketchUp could not create the cylinder base face' unless face

          face.reverse! if face.normal.z.negative?
          face.pushpull(height)
          created = group
          verify_added_geometry(
            'geometry.add_cylinder', checks, group, name,
            [radius * 2, radius * 2, height]
          )
        end
        { 'entity' => entity_summary(created), 'segments' => segments, 'unit' => unit }
          .merge(Verification.verified('geometry.add_cylinder', checks))
      end

      # Shared read-back for the two primitives built by push-pulling a base
      # face. It proves three independent things: the group survives a round
      # trip through the persistent id index, it carries the requested name, and
      # the bounding box has the requested extents -- the last one is what
      # catches a pushpull that silently produced no volume.
      def verify_added_geometry(tool, checks, group, name, expected_extents)
        identifier = persistent_id(group)
        found = Verification.check_entity_present!(tool, checks, model, identifier)
        return if found.nil?

        Verification.check_entity_name!(tool, checks, found, name)
        Verification.check_extents!(tool, checks, found, expected_extents.map(&:to_f))
      end

      def group_entities(params)
        require_keys(params, %w[entity_ids name], %w[entity_ids])
        entities = root_entities(params['entity_ids'])
        name = optional_string(params['name']) || 'Meshy DCC Group'
        created = nil
        checks = []
        with_operation('Meshy DCC Group Entities') do
          created = model.entities.add_group(entities)
          created.name = name
          identifier = persistent_id(created)
          found = Verification.check_entity_present!('geometry.group', checks, model, identifier)
          unless found.nil?
            Verification.check_entity_name!('geometry.group', checks, found, name)
            Verification.check_group_members!('geometry.group', checks, found, entities.length)
          end
        end
        { 'entity' => entity_summary(created), 'grouped_count' => entities.length }
          .merge(Verification.verified('geometry.group', checks))
      end

      def transform_entity(params)
        require_keys(
          params,
          %w[entity_id translation rotation_axis rotation_degrees scale unit],
          %w[entity_id]
        )
        entity = root_entity(params['entity_id'])
        unit = unit_name(params.fetch('unit', 'meters'))
        translation = vector(params.fetch('translation', [0, 0, 0]), 'translation', unit)
        axis = numeric_triplet(params.fetch('rotation_axis', [0, 0, 1]), 'rotation_axis')
        raise ArgumentError, 'rotation_axis must not be zero' if axis.all?(&:zero?)

        degrees = number(params.fetch('rotation_degrees', 0), 'rotation_degrees', -360_000, 360_000)
        scale = scale_triplet(params.fetch('scale', [1, 1, 1]))
        center = entity.respond_to?(:bounds) ? entity.bounds.center : Geom::Point3d.new(0, 0, 0)
        before_center = entity.respond_to?(:bounds) ? Verification.centre(entity.bounds) : nil
        transformation = Geom::Transformation.translation(translation)
        transformation *= Geom::Transformation.rotation(center, axis, degrees.degrees)
        transformation *= Geom::Transformation.scaling(center, *scale)
        # What the read-back compares against, taken before the transform. A
        # rotation about the old box centre keeps that point fixed, but the new
        # axis-aligned box of an asymmetric shape is centred elsewhere, so the
        # box centre is evidence only for a pure translation.
        translation_only = degrees.zero? && scale.all? { |value| value == 1 }
        expected_matrix = (transformation * entity.transformation).to_a if entity.respond_to?(:transformation)
        expected_points = transformed_positions(entity, transformation) if entity.respond_to?(:vertices)
        unless translation_only || expected_matrix || expected_points
          raise ArgumentError,
                "rotation and scaling are read back for groups, components, faces and edges, not a #{entity.typename}; " \
                'only translate it'
        end

        checks = []
        with_operation('Meshy DCC Transform Entity') do
          unless model.entities.transform_entities(transformation, [entity])
            raise "SketchUp could not transform entity: #{persistent_id(entity)}"
          end

          # transform_entities returns an entity array on some builds and a
          # truthy count on others, so the return value is not a success
          # signal; the read-back below is.
          verify_transform(entity, checks, translation_only, before_center, translation, expected_matrix, expected_points)
        end
        { 'entity' => entity_summary(entity), 'unit' => unit }
          .merge(Verification.verified('entity.transform', checks))
      end

      def transformed_positions(entity, transformation)
        entity.vertices.map { |vertex| point_array(transformation * vertex.position) }
      end

      # Pure translation: the box centre moved by exactly the translation.
      # Rotation or scaling: a group or component's transformation is the
      # requested one composed with its old one; loose geometry's vertices sit
      # where the transform puts them.
      def verify_transform(entity, checks, translation_only, before_center, translation, matrix, points)
        tool = 'entity.transform'
        if translation_only && before_center && entity.respond_to?(:bounds)
          Verification.check_center_moved!(tool, checks, entity, before_center, translation)
        elsif translation_only
          Verification.check!(tool, checks, 'entity_present', true, entity.valid?)
        elsif matrix
          Verification.check_transformation!(tool, checks, entity, matrix)
        else
          Verification.check_vertex_positions!(tool, checks, entity, points)
        end
      end

      def rename_entity(params)
        require_keys(params, %w[entity_id name model_ref], %w[entity_id name])
        require_model(params)
        entity = entity(params['entity_id'])
        raise ArgumentError, 'entity does not support names' unless entity.respond_to?(:name=)

        name = non_empty_string(params['name'], 'name')
        checks = []
        with_operation('Meshy DCC Rename Entity') do
          entity.name = name
          Verification.check_entity_present!(
            'entity.rename', checks, model, persistent_id(entity)
          )
          Verification.check_entity_name!('entity.rename', checks, entity, name)
        end
        { 'entity' => entity_summary(entity) }
          .merge(Verification.verified('entity.rename', checks))
      end

      def erase_entities(params)
        require_keys(params, %w[entity_ids model_ref], %w[entity_ids])
        require_model(params)
        entities = root_entities(params['entity_ids'])
        ids = entities.map { |item| persistent_id(item) }
        checks = []
        with_operation('Meshy DCC Erase Entities') do
          model.entities.erase_entities(entities)
          Verification.check_absent!('entity.erase', checks, model, ids, 'entity')
        end
        { 'erased_entity_ids' => ids, 'erased_count' => ids.length }
          .merge(Verification.verified('entity.erase', checks))
      end

      def select_entities(params)
        require_keys(params, %w[entity_ids replace], %w[entity_ids])
        entities = entities(params['entity_ids'])
        replace = params.key?('replace') ? boolean(params['replace'], 'replace') : true
        requested = entities.map { |item| persistent_id(item) }
        checks = []
        model.selection.clear if replace
        model.selection.add(entities)
        # Selection is not wrapped in an undo operation: SketchUp does not
        # commit selection changes as a model operation, and aborting one would
        # discard nothing while reporting a rollback that never happened.
        Verification.check_selection!('entity.select', checks, model, requested)
        {
          'selected_entity_ids' => model.selection.map { |item| persistent_id(item) },
          'selection_count' => model.selection.length
        }.merge(Verification.verified('entity.select', checks))
      end

      def list_materials(params)
        require_keys(params, [])
        values = model.materials.map { |material| material_summary(material) }
        { 'materials' => values, 'total' => values.length }
      end

      def create_material(params)
        require_keys(params, %w[name color alpha texture_path] + MATERIAL_PBR_KEYS, %w[name])
        name = non_empty_string(params['name'], 'name')
        raise ArgumentError, "material already exists: #{name}" if find_material(name, false)

        pbr = material_pbr_values(params)

        created = nil
        checks = []
        with_operation('Meshy DCC Create Material') do
          created = model.materials.add(name)
          apply_material_values(created, params)
          pbr_expected = apply_pbr_values(created, pbr)
          Verification.check_material!(
            'materials.create', checks, model, name, material_expectations(params)
          )
          if params.key?('texture_path')
            Verification.check_material_texture!('materials.create', checks, model, name)
          end
          Verification.check_material_pbr!('materials.create', checks, created, pbr_expected)
        end
        { 'material' => material_summary(created) }
          .merge(Verification.verified('materials.create', checks))
      end

      # The values a material must report back after create/update. Only the
      # fields the caller actually supplied are asserted: a read-back that
      # demanded defaults would fail on any host that fills them differently.
      def material_expectations(params)
        values = {}
        values['color'] = color_values(params['color']) if params.key?('color')
        values['alpha'] = number(params['alpha'], 'alpha', 0, 1).to_f if params.key?('alpha')
        values
      end

      def update_material(params)
        require_keys(
          params,
          %w[name new_name color alpha texture_path clear_texture] + MATERIAL_PBR_KEYS,
          %w[name]
        )
        material = find_material(params['name'])
        pbr = material_pbr_values(params)
        expected_name = params.key?('new_name') ? non_empty_string(params['new_name'], 'new_name') : material.name.to_s
        checks = []
        with_operation('Meshy DCC Update Material') do
          if params.key?('new_name')
            new_name = non_empty_string(params['new_name'], 'new_name')
            existing = find_material(new_name, false)
            raise ArgumentError, "material already exists: #{new_name}" if existing && existing != material

            material.name = new_name
          end
          if params.key?('clear_texture') && boolean(params['clear_texture'], 'clear_texture')
            material.texture = nil
          end
          apply_material_values(material, params)
          pbr_expected = apply_pbr_values(material, pbr)
          Verification.check_material!(
            'materials.update', checks, model, expected_name, material_expectations(params)
          )
          Verification.check_material_pbr!('materials.update', checks, material, pbr_expected)
          if params.key?('clear_texture') && boolean(params['clear_texture'], 'clear_texture')
            Verification.check_material_texture!(
              'materials.update', checks, model, expected_name, false
            )
          elsif params.key?('texture_path')
            Verification.check_material_texture!('materials.update', checks, model, expected_name)
          end
        end
        { 'material' => material_summary(material) }
          .merge(Verification.verified('materials.update', checks))
      end

      def assign_material(params)
        require_keys(params, %w[entity_id material side], %w[entity_id material])
        item = entity(params['entity_id'])
        material = find_material(params['material'])
        side = params.fetch('side', 'front').to_s
        raise ArgumentError, 'side must be front, back, or both' unless %w[front back both].include?(side)
        if %w[back both].include?(side) && !item.respond_to?(:back_material=)
          raise ArgumentError, 'back material is supported only by face-like entities'
        end

        checks = []
        with_operation('Meshy DCC Assign Material') do
          item.material = material if %w[front both].include?(side)
          item.back_material = material if %w[back both].include?(side)
          Verification.check_assigned_material!('materials.assign', checks, item, material, side)
        end
        { 'entity' => entity_summary(item), 'material' => material_summary(material), 'side' => side }
          .merge(Verification.verified('materials.assign', checks))
      end

      def remove_material(params)
        require_keys(params, %w[name], %w[name])
        material = find_material(params['name'])
        raise ArgumentError, "material is in use: #{material.name}" if material_in_use?(material)

        name = material.name.to_s
        checks = []
        with_operation('Meshy DCC Remove Material') do
          raise "SketchUp could not remove material: #{name}" unless model.materials.remove(material)

          Verification.check_material_absent!('materials.remove', checks, model, name)
        end
        { 'removed_material' => name }
          .merge(Verification.verified('materials.remove', checks))
      end

      def list_scenes(params)
        require_keys(params, [])
        values = model.pages.map { |page| scene_summary(page) }
        { 'scenes' => values, 'total' => values.length }
      end

      def create_scene(params)
        require_keys(params, %w[name description include_in_animation], %w[name])
        name = non_empty_string(params['name'], 'name')
        raise ArgumentError, "scene already exists: #{name}" if find_scene(name, false)

        created = nil
        checks = []
        expected_description = params['description'].to_s if params.key?('description')
        with_operation('Meshy DCC Create Scene') do
          created = model.pages.add(name)
          created.description = params['description'].to_s if params.key?('description')
          if params.key?('include_in_animation') && created.respond_to?(:include_in_animation=)
            created.include_in_animation = boolean(params['include_in_animation'], 'include_in_animation')
          end
          Verification.check_scene!('scenes.create', checks, model, name, expected_description)
        end
        { 'scene' => scene_summary(created) }
          .merge(Verification.verified('scenes.create', checks))
      end

      def update_scene(params)
        require_keys(
          params,
          %w[name new_name description include_in_animation capture_current_view],
          %w[name]
        )
        page = find_scene(params['name'])
        expected_name = params.key?('new_name') ? non_empty_string(params['new_name'], 'new_name') : page.name.to_s
        expected_description = params['description'].to_s if params.key?('description')
        checks = []
        with_operation('Meshy DCC Update Scene') do
          if params.key?('new_name')
            new_name = non_empty_string(params['new_name'], 'new_name')
            existing = find_scene(new_name, false)
            raise ArgumentError, "scene already exists: #{new_name}" if existing && existing != page

            page.name = new_name
          end
          page.description = params['description'].to_s if params.key?('description')
          if params.key?('include_in_animation') && page.respond_to?(:include_in_animation=)
            page.include_in_animation = boolean(params['include_in_animation'], 'include_in_animation')
          end
          if params.key?('capture_current_view') && boolean(params['capture_current_view'], 'capture_current_view')
            raise "SketchUp could not update scene: #{page.name}" unless page.update(PAGE_USE_ALL)
          end
          Verification.check_scene!('scenes.update', checks, model, expected_name, expected_description)
        end
        { 'scene' => scene_summary(page) }
          .merge(Verification.verified('scenes.update', checks))
      end

      def remove_scene(params)
        require_keys(params, %w[name], %w[name])
        page = find_scene(params['name'])
        name = page.name.to_s
        checks = []
        with_operation('Meshy DCC Remove Scene') do
          raise "SketchUp could not remove scene: #{name}" unless model.pages.erase(page)

          Verification.check_scene_absent!('scenes.remove', checks, model, name)
        end
        { 'removed_scene' => name }
          .merge(Verification.verified('scenes.remove', checks))
      end

      def list_tags(params)
        require_keys(params, [])
        values = model.layers.map { |layer| tag_summary(layer) }
        { 'tags' => values, 'total' => values.length, 'active_tag' => model.active_layer.name.to_s }
      end

      def create_tag(params)
        require_keys(params, %w[name visible], %w[name])
        name = non_empty_string(params['name'], 'name')
        raise ArgumentError, "tag already exists: #{name}" if find_tag(name, false)

        created = nil
        checks = []
        expected_visible = boolean(params['visible'], 'visible') if params.key?('visible')
        with_operation('Meshy DCC Create Tag') do
          created = model.layers.add(name)
          created.visible = boolean(params['visible'], 'visible') if params.key?('visible')
          Verification.check_tag!('tags.create', checks, model, name, expected_visible)
        end
        { 'tag' => tag_summary(created) }
          .merge(Verification.verified('tags.create', checks))
      end

      def assign_tag(params)
        require_keys(params, %w[entity_id tag], %w[entity_id tag])
        item = entity(params['entity_id'])
        tag = find_tag(params['tag'])
        raise ArgumentError, 'entity does not support tags' unless item.respond_to?(:layer=)

        checks = []
        with_operation('Meshy DCC Assign Tag') do
          item.layer = tag
          Verification.check_assigned_tag!('tags.assign', checks, item, tag)
        end
        { 'entity' => entity_summary(item), 'tag' => tag_summary(tag) }
          .merge(Verification.verified('tags.assign', checks))
      end

      def remove_tag(params)
        require_keys(params, %w[name], %w[name])
        tag = find_tag(params['name'])
        raise ArgumentError, 'the default Untagged tag cannot be removed' if tag == model.layers[0]
        raise ArgumentError, "tag is in use: #{tag.name}" if tag_in_use?(tag)

        name = tag.name.to_s
        checks = []
        with_operation('Meshy DCC Remove Tag') do
          raise "SketchUp could not remove tag: #{name}" unless model.layers.remove(tag)

          Verification.check_tag_absent!('tags.remove', checks, model, name)
        end
        { 'removed_tag' => name }
          .merge(Verification.verified('tags.remove', checks))
      end

      def import_file(value, extensions, refusal = nil)
        path = absolute_path(value, 'path')
        extension = File.extname(path).downcase
        if IMPORT_FORMAT_HINTS.key?(extension)
          raise ArgumentError, "#{IMPORT_FORMAT_HINTS[extension]} #{IMPORT_ROUTE}"
        end
        unless extensions.include?(extension)
          prefix = refusal || "path must use one of: #{extensions.sort.join(', ')}"
          raise ArgumentError, "#{prefix}. #{IMPORT_ROUTE}"
        end
        raise ArgumentError, 'path must be an existing file' unless File.file?(path)

        path
      end

      # The importer options always carry show_summary: false: the summary
      # dialog is modal and would hold the UI timer that pumps the bridge.
      def import_options(value)
        options = symbol_keyed_options(value, 'options')
        if options.key?(:show_summary) && options[:show_summary] != false
          raise ArgumentError, 'show_summary must be false: the summary dialog would block SketchUp until closed'
        end

        options[:show_summary] = false
        options
      end

      # SketchUp before 2018 took a boolean show_summary instead of a hash. Fall
      # back only when that boolean is all the caller asked for.
      def run_import(path, options)
        result = begin
          model.import(path, options)
        rescue ArgumentError, TypeError
          unless (options.keys - [:show_summary]).empty?
            raise ArgumentError, 'this SketchUp does not accept importer options; import without options'
          end

          model.import(path, options.fetch(:show_summary, false) ? true : false)
        end
        raise "SketchUp import failed: #{path}" unless result

        result
      end

      # [definition, 'definition'] from DefinitionList#import, or [nil, 'model']
      # after Model#import when this SketchUp has no definition importer for the
      # format. Model#import leaves its placement tool active; switching to the
      # Select tool ends it so the model is placed only by this command.
      def import_definition(path, options)
        definitions = model.definitions
        if definitions.respond_to?(:import)
          begin
            definition = definitions.import(path, options)
            return [definition, 'definition'] if definition
          rescue ArgumentError
            nil # no definition importer for this format here
          end
        end
        run_import(path, options)
        model.select_tool(nil) if model.respond_to?(:select_tool)
        [nil, 'model']
      end

      def import_snapshot
        {
          count: model.entities.length,
          entities: model.entities.map { |item| persistent_id(item) },
          materials: model.materials.map { |item| item.name.to_s },
          definitions: model.definitions.map { |item| item.name.to_s }
        }
      end

      def import_diff(before)
        {
          entities: model.entities.reject { |item| before[:entities].include?(persistent_id(item)) },
          materials: model.materials.reject { |item| before[:materials].include?(item.name.to_s) },
          definitions: model.definitions.reject do |item|
            before[:definitions].include?(item.name.to_s) ||
              (item.respond_to?(:group?) && item.group?) ||
              (item.respond_to?(:image?) && item.image?)
          end
        }
      end

      def pbr_texture_files(value)
        raise ArgumentError, 'pbr_textures must be an object' unless value.is_a?(Hash)

        value.each_with_object({}) do |(channel, path), files|
          unless PBR_TEXTURE_CHANNELS.include?(channel)
            raise ArgumentError, "pbr_textures channel must be one of: #{PBR_TEXTURE_CHANNELS.join(', ')}"
          end

          files[channel] = input_file(path, "pbr_textures.#{channel}", TEXTURE_EXTENSIONS)
        end
      end

      # The material pbr_textures go to. Raised errors say the model itself was
      # imported (and placed), so a caller fixes the binding instead of importing again.
      def pbr_target_material(name, imported, roots, path)
        kept = 'the model was imported and stays in the model; pbr_textures were not bound'
        if name
          found = find_material(name, false)
          raise ArgumentError, "#{kept}: material was not found: #{name}" unless found

          return found
        end
        return imported.first if imported.length == 1

        if imported.length > 1
          names = imported.map { |item| item.name.to_s }.sort.join(', ')
          raise ArgumentError,
                "#{kept}: it brought several materials (#{names}); " \
                'pass material to choose one, or use materials.update on the imported material'
        end
        if roots.empty?
          raise ArgumentError,
                "#{kept}: it brought no material and nothing was placed to bind one to; " \
                'import with place: true, or pass material'
        end

        base = File.basename(path, File.extname(path))
        created = model.materials.add("#{base} PBR")
        roots.each { |item| item.material = created if item.respond_to?(:material=) }
        created
      end

      def bind_pbr_textures(material, textures, checks)
        tool = 'meshy.import_model'
        if textures.key?('basecolor')
          material.texture = textures['basecolor']
          Verification.check!(tool, checks, 'material_texture', true, !material.texture.nil?)
        end
        channels = textures.reject { |channel, _path| channel == 'basecolor' }
        values = channels.to_h { |channel, file| [channel, { 'texture' => file }] }
        Verification.check_material_pbr!(tool, checks, material, apply_pbr_values(material, values))
        textures.keys
      end

      def inspect_entities(items)
        materials = {}
        totals = { faces: 0, edges: 0, truncated: false }
        entries = items.map do |item|
          stats = { faces: 0, edges: 0, instances: 0, nodes: 0, materials: {}, truncated: false }
          walk_entity(item, 0, stats)
          stats[:materials].each { |name, material| materials[name] ||= material }
          totals[:faces] += stats[:faces]
          totals[:edges] += stats[:edges]
          totals[:truncated] ||= stats[:truncated]
          entity_summary(item).merge(
            'definition_name' => item.respond_to?(:definition) ? item.definition.name.to_s : nil,
            'size' => size_summary(item),
            'face_count' => stats[:faces],
            'edge_count' => stats[:edges],
            'nested_instance_count' => stats[:instances],
            'material_names' => stats[:materials].keys.sort,
            'truncated' => stats[:truncated]
          )
        end
        {
          'entities' => entries,
          'materials' => materials.keys.sort.map { |name| material_summary(materials[name]) },
          'face_count' => totals[:faces],
          'edge_count' => totals[:edges],
          'truncated' => totals[:truncated],
          'complete' => totals[:faces].positive? && !totals[:truncated]
        }
      end

      def walk_entity(item, depth, stats)
        if stats[:nodes] >= MAX_INSPECT_NODES || depth > MAX_INSPECT_DEPTH
          stats[:truncated] = true
          return
        end

        stats[:nodes] += 1
        note_material(stats, item.material) if item.respond_to?(:material)
        case item.typename.to_s
        when 'Face'
          stats[:faces] += 1
          note_material(stats, item.back_material) if item.respond_to?(:back_material)
        when 'Edge'
          stats[:edges] += 1
        when 'Group'
          stats[:instances] += 1 if depth.positive?
          item.entities.each { |child| walk_entity(child, depth + 1, stats) }
        when 'ComponentInstance'
          stats[:instances] += 1 if depth.positive?
          item.definition.entities.each { |child| walk_entity(child, depth + 1, stats) }
        end
      end

      def note_material(stats, material)
        stats[:materials][material.name.to_s] ||= material if material
      end

      def size_summary(item)
        return nil unless item.respond_to?(:bounds)

        bounds = item.bounds
        { 'width' => bounds.width.to_f, 'height' => bounds.height.to_f, 'depth' => bounds.depth.to_f, 'unit' => 'inches' }
      end

      def model
        Sketchup.active_model || raise('No active SketchUp model')
      end

      # A write that passes the model_ref meshy.import_model returned is refused
      # while another model window is focused: persistent ids are per model, so
      # one there could name an unrelated entity. The live model object names
      # the window (Model#guid does not: a copied file shares it).
      def require_model(params)
        return unless params.key?('model_ref')
        return if model.object_id == integer(params['model_ref'], 'model_ref')

        raise HostRefusal.new(
          'model_changed',
          'Another SketchUp model window is focused now, not the one the import went into; nothing was changed.'
        )
      end

      def with_operation(name)
        started = model.start_operation(name, true)
        raise "SketchUp could not start operation: #{name}" unless started

        result = yield
        raise "SketchUp could not commit operation: #{name}" unless model.commit_operation

        started = false
        result
      rescue StandardError
        model.abort_operation if started
        raise
      end

      def entity(value)
        id = integer(value, 'entity_id', 1)
        found = model.find_entity_by_persistent_id(id)
        found = found.first if found.is_a?(Array)
        raise ArgumentError, "entity was not found: #{id}" unless found&.valid?

        found
      end

      def entities(values)
        entity_id_array(values).map { |value| entity(value) }
      end

      def root_entity(value)
        found = entity(value)
        raise ArgumentError, 'entity must be in the model root context' unless model.entities.to_a.include?(found)

        found
      end

      def root_entities(values)
        entity_id_array(values).map { |value| root_entity(value) }
      end

      def entity_summary(item)
        summary = {
          'persistent_id' => persistent_id(item),
          'entity_id' => item.entityID,
          'type' => item.typename.to_s,
          'valid' => item.valid?,
          'hidden' => item.respond_to?(:hidden?) ? item.hidden? : false,
          'locked' => item.respond_to?(:locked?) ? item.locked? : false
        }
        summary['name'] = item.name.to_s if item.respond_to?(:name)
        summary['tag'] = item.layer.name.to_s if item.respond_to?(:layer) && item.layer
        if item.respond_to?(:material)
          summary['material'] = item.material ? item.material.display_name.to_s : nil
        end
        summary['bounds'] = bounds_summary(item.bounds) if item.respond_to?(:bounds)
        summary
      end

      def persistent_id(item)
        raise 'entity does not expose a persistent id' unless item.respond_to?(:persistent_id)

        item.persistent_id
      end

      def bounds_summary(bounds)
        {
          'empty' => bounds.empty?,
          'min' => point_array(bounds.min),
          'max' => point_array(bounds.max),
          'width' => bounds.width.to_f,
          'height' => bounds.height.to_f,
          'depth' => bounds.depth.to_f,
          'unit' => 'inches'
        }
      end

      def material_summary(material)
        color = material.color
        {
          'name' => material.name.to_s,
          'display_name' => material.display_name.to_s,
          'color' => [color.red, color.green, color.blue],
          'alpha' => material.alpha.to_f,
          'texture_path' => material.texture ? material.texture.filename.to_s : nil,
          'pbr' => pbr_summary(material)
        }
      end

      def pbr_api?(material)
        material.respond_to?(:workflow) && material.respond_to?(:metallic_texture=)
      end

      # Whether this SketchUp's materials carry the PBR API (SketchUp 2025+).
      def pbr_host?
        Sketchup::Material.method_defined?(:metallic_texture=)
      end

      def pbr_summary(material)
        return { 'supported' => false } unless pbr_api?(material)

        values = { 'supported' => true, 'workflow' => Verification.workflow_name(material) }
        PBR_CHANNELS.each_value do |names|
          values[names['enabled']] = Verification.read_pbr_value(material, names['enabled'])
          values[names['factor']] = Verification.read_pbr_value(material, names['factor'])
          values[names['texture']] = Verification.read_pbr_value(material, names['texture'])
        end
        values['normal_style'] = Verification.read_pbr_value(material, 'normal_style')
        values
      end

      # Parse the PBR keys of materials.create/update before any operation starts.
      def material_pbr_values(params)
        values = {}
        PBR_CHANNELS.each do |channel, names|
          entry = {}
          factor_key = names['factor']
          texture_key = "#{names['texture']}_path"
          entry['factor'] = number(params[factor_key], factor_key, 0, names['max']) if params.key?(factor_key)
          entry['texture'] = input_file(params[texture_key], texture_key, TEXTURE_EXTENSIONS) if params.key?(texture_key)
          values[channel] = entry unless entry.empty?
        end
        if params.key?('normal_style')
          style = params['normal_style']
          unless NORMAL_STYLES.key?(style)
            raise ArgumentError, "normal_style must be one of: #{NORMAL_STYLES.keys.join(', ')}"
          end

          values['normal_style'] = style
        end
        values
      end

      # Writes the parsed PBR values and returns what the read-back must find.
      #
      # Per channel the texture goes first, then the scalar, then the enable
      # flag: normal_enabled= and ao_enabled= (SketchUp 2025.0.2+) raise unless
      # the channel's texture is already set, and before 2025.0.2 they do not
      # exist (the texture alone turns the channel on). A missing enable setter
      # is therefore skipped and not read back; a missing value setter is an
      # error, never silently ignored. A normal or AO value is refused only when
      # the caller passed no texture and the material has none; a passed
      # texture that does not read back is left to the read-back to report.
      def apply_pbr_values(material, values)
        return {} if values.empty?
        raise ArgumentError, PBR_REQUIRED unless pbr_api?(material)

        expected = {}
        PBR_CHANNELS.each do |channel, names|
          entry = values[channel]
          next unless entry

          if entry.key?('texture')
            set_pbr_value(material, names['texture'], entry['texture'])
            expected[names['texture']] = :present
          end
          if entry.key?('factor')
            set_pbr_value(material, names['factor'], entry['factor'])
            expected[names['factor']] = entry['factor']
          end
          if TEXTURE_BOUND_CHANNELS.include?(channel)
            has_texture = !material.public_send(names['texture']).nil?
            # Only a value given without any texture, passed now or already on
            # the material, is the caller's mistake.
            unless entry.key?('texture') || has_texture
              raise ArgumentError,
                    "#{names['factor']} needs the #{channel} texture: pass #{names['texture']}_path " \
                    "(SketchUp turns #{channel} mapping on only with its texture)"
            end
            # A texture that was passed but does not read back is a failed
            # write: the read-back reports it, and enabling the channel without
            # it would only raise (2025.0.2+).
            next unless has_texture
          end
          enable = :"#{names['enabled']}="
          next unless material.respond_to?(enable)

          material.public_send(enable, true)
          expected[names['enabled']] = true
        end
        if values.key?('normal_style')
          style = Verification.constant_value(NORMAL_STYLES.fetch(values['normal_style']))
          raise ArgumentError, "this SketchUp has no #{NORMAL_STYLES.fetch(values['normal_style'])}" if style.nil?

          set_pbr_value(material, 'normal_style', style)
          expected['normal_style'] = values['normal_style']
        end
        expected
      end

      def set_pbr_value(material, name, value)
        setter = :"#{name}="
        raise ArgumentError, "this SketchUp's materials have no #{name}= (PBR #{name})" unless material.respond_to?(setter)

        material.public_send(setter, value)
      end

      def apply_material_values(material, params)
        if params.key?('color')
          values = color_values(params['color'])
          material.color = Sketchup::Color.new(*values)
        end
        material.alpha = number(params['alpha'], 'alpha', 0, 1) if params.key?('alpha')
        if params.key?('texture_path')
          material.texture = input_file(params['texture_path'], 'texture_path', %w[.bmp .jpg .jpeg .png .tif .tiff])
        end
      end

      def find_material(value, required = true)
        name = non_empty_string(value, 'material')
        found = model.materials.find { |material| material.name.to_s == name || material.display_name.to_s == name }
        raise ArgumentError, "material was not found: #{name}" if required && !found

        found
      end

      def material_in_use?(material)
        each_drawing_element.any? do |item|
          (item.respond_to?(:material) && item.material == material) ||
            (item.respond_to?(:back_material) && item.back_material == material)
        end
      end

      def scene_summary(page)
        {
          'name' => page.name.to_s,
          'description' => page.description.to_s,
          'include_in_animation' => page.respond_to?(:include_in_animation?) ? page.include_in_animation? : true,
          'delay_time' => page.respond_to?(:delay_time) ? page.delay_time.to_f : nil,
          'transition_time' => page.respond_to?(:transition_time) ? page.transition_time.to_f : nil
        }
      end

      def find_scene(value, required = true)
        name = non_empty_string(value, 'scene')
        found = model.pages.find { |page| page.name.to_s == name }
        raise ArgumentError, "scene was not found: #{name}" if required && !found

        found
      end

      def tag_summary(tag)
        {
          'name' => tag.name.to_s,
          'visible' => tag.visible?,
          'active' => tag == model.active_layer,
          'default' => tag == model.layers[0]
        }
      end

      def find_tag(value, required = true)
        name = non_empty_string(value, 'tag')
        found = model.layers.find { |tag| tag.name.to_s == name }
        raise ArgumentError, "tag was not found: #{name}" if required && !found

        found
      end

      def tag_in_use?(tag)
        each_drawing_element.any? { |item| item.respond_to?(:layer) && item.layer == tag }
      end

      def each_drawing_element
        values = []
        model.entities.each { |entity| values << entity }
        model.definitions.each do |definition|
          definition.entities.each { |entity| values << entity }
        end
        values
      end

      def probe_entry(entry)
        text = entry.to_s
        unless PROBE_ENTRY_PATTERN.match?(text)
          raise ArgumentError, "probe entry must be Owner#symbol or Owner.symbol: #{entry.inspect}"
        end

        owner_name, symbol = text.split(/#(?!.*#)|\.(?!.*\.)/)
        owner = resolve_probe_owner(owner_name)
        {
          'owner' => owner_name,
          'symbol' => symbol,
          'present' => probe_present?(owner, symbol)
        }
      end

      def resolve_probe_owner(owner_name)
        owner_name.to_s.split('::').reduce(Object) do |namespace, segment|
          return nil unless namespace.const_defined?(segment, false)

          namespace.const_get(segment, false)
        end
      rescue NameError
        nil
      end

      # A symbol is present when the owner answers to it either as an instance
      # method or as a singleton method. `#alpha=` style setters are instance
      # methods, `Sketchup.version` style accessors are singleton methods.
      def probe_present?(owner, symbol)
        return false if owner.nil?

        name = symbol.to_sym
        owner.instance_methods.include?(name) ||
          owner.private_instance_methods.include?(name) ||
          owner.respond_to?(name)
      rescue StandardError
        false
      end

      def require_keys(params, allowed, required = [])
        unexpected = params.keys - allowed
        raise ArgumentError, "Unexpected parameters: #{unexpected.sort.join(', ')}" unless unexpected.empty?

        missing = required - params.keys
        raise ArgumentError, "Missing required parameters: #{missing.sort.join(', ')}" unless missing.empty?
      end

      def non_empty_string(value, name)
        raise ArgumentError, "#{name} must be a string" unless value.is_a?(String)

        text = value.strip
        raise ArgumentError, "#{name} must be a non-empty string" if text.empty?

        text
      end

      def optional_string(value)
        return nil if value.nil?
        raise ArgumentError, 'value must be a string' unless value.is_a?(String)

        text = value.strip
        text.empty? ? nil : text
      end

      def boolean(value, name)
        raise ArgumentError, "#{name} must be a boolean" unless value == true || value == false

        value
      end

      def number(value, name, minimum = nil, maximum = nil)
        raise ArgumentError, "#{name} must be numeric" unless value.is_a?(Numeric) && !value.is_a?(Complex)

        result = value.to_f
        raise ArgumentError, "#{name} must be finite" unless result.finite?
        raise ArgumentError, "#{name} must be at least #{minimum}" if minimum && result < minimum
        raise ArgumentError, "#{name} must be at most #{maximum}" if maximum && result > maximum

        result
      end

      def integer(value, name, minimum = nil, maximum = nil)
        raise ArgumentError, "#{name} must be an integer" unless value.is_a?(Integer)
        raise ArgumentError, "#{name} must be at least #{minimum}" if minimum && value < minimum
        raise ArgumentError, "#{name} must be at most #{maximum}" if maximum && value > maximum

        value
      end

      def non_empty_array(value, name)
        raise ArgumentError, "#{name} must be a non-empty array" unless value.is_a?(Array) && !value.empty?

        value
      end

      def entity_id_array(value)
        values = non_empty_array(value, 'entity_ids')
        raise ArgumentError, 'entity_ids must contain at most 500 values' if values.length > 500

        ids = values.map { |item| integer(item, 'entity_ids', 1) }
        raise ArgumentError, 'entity_ids must be unique' unless ids.uniq.length == ids.length

        ids
      end

      def numeric_triplet(value, name)
        raise ArgumentError, "#{name} must contain three numbers" unless value.is_a?(Array) && value.length == 3

        value.map { |item| number(item, name) }
      end

      def scale_triplet(value)
        values = numeric_triplet(value, 'scale')
        raise ArgumentError, 'scale values must be greater than zero' unless values.all?(&:positive?)

        values
      end

      def color_values(value)
        raise ArgumentError, 'color must contain three integer channels' unless value.is_a?(Array) && value.length == 3

        value.map { |item| integer(item, 'color', 0, 255) }
      end

      def unit_name(value)
        name = value.to_s.downcase
        raise ArgumentError, "unit must be one of: #{UNIT_FACTORS.keys.join(', ')}" unless UNIT_FACTORS.key?(name)

        name
      end

      def positive_length(value, name, unit)
        number(value, name, 0.000_001) * UNIT_FACTORS.fetch(unit)
      end

      def point(value, name, unit)
        Geom::Point3d.new(*numeric_triplet(value, name).map { |item| item * UNIT_FACTORS.fetch(unit) })
      end

      def vector(value, name, unit)
        numeric_triplet(value, name).map { |item| item * UNIT_FACTORS.fetch(unit) }
      end

      def offset_point(origin, x, y, z)
        Geom::Point3d.new(origin.x + x, origin.y + y, origin.z + z)
      end

      def point_array(value)
        [value.x.to_f, value.y.to_f, value.z.to_f]
      end

      def current_model_path
        path = model.path.to_s
        path.empty? ? nil : File.expand_path(path)
      end

      def same_path?(left, right)
        return false if left.nil? || right.nil?
        return File.identical?(left, right) if File.exist?(left) && File.exist?(right)

        File::ALT_SEPARATOR == '\\' ? left.casecmp?(right) : left == right
      rescue SystemCallError
        File::ALT_SEPARATOR == '\\' ? left.casecmp?(right) : left == right
      end

      def input_file(value, name, extensions)
        path = absolute_path(value, name)
        raise ArgumentError, "#{name} must be an existing file" unless File.file?(path)

        validate_extension(path, name, extensions)
      end

      def output_file(value, name, extensions)
        path = absolute_path(value, name)
        raise ArgumentError, "#{name} parent directory does not exist" unless File.directory?(File.dirname(path))
        # Writing through a link would put the file wherever the link points,
        # past the extension check and, for a dangling link, past overwrite.
        raise ArgumentError, "#{name} is a symbolic link; refusing to write through it: #{path}" if File.symlink?(path)

        validate_extension(path, name, extensions)
      end

      def absolute_path(value, name)
        text = non_empty_string(value, name)
        raise ArgumentError, "#{name} must be an absolute path" unless Pathname.new(text).absolute?

        File.expand_path(text)
      end

      def validate_extension(path, name, extensions)
        extension = File.extname(path).downcase
        unless extensions.include?(extension)
          raise ArgumentError, "#{name} must use one of: #{extensions.sort.join(', ')}"
        end

        path
      end

      def reject_existing(path, overwrite)
        return unless File.exist?(path)
        return if overwrite == true

        raise ArgumentError, "output already exists; set overwrite=true: #{path}"
      end

      def symbol_keyed_options(value, name)
        raise ArgumentError, "#{name} must be an object" unless value.is_a?(Hash)
        raise ArgumentError, "#{name} must contain at most #{MAX_OPTION_KEYS} keys" if value.length > MAX_OPTION_KEYS
        raise ArgumentError, "#{name} keys must be strings" unless value.keys.all? { |key| key.is_a?(String) }

        value.each_with_object({}) do |(key, option_value), options|
          unless OPTION_KEY_PATTERN.match?(key)
            raise ArgumentError, "#{name} key must match #{OPTION_KEY_PATTERN.inspect}: #{key.inspect}"
          end

          options[key.to_sym] = option_value
        end
      end
    end
  end
end
