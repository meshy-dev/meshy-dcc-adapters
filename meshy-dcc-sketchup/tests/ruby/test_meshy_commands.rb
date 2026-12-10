# frozen_string_literal: true

require 'minitest/autorun'
require 'tmpdir'
require_relative 'sketchup_fakes'
require_relative '../../src/meshy_dcc_sketchup/sketchup_plugin/commands'

# Contract tests for the Meshy import path, the SketchUp 2025+ PBR material
# surface and the session quit that backs the safe stop. Like the rest of the
# Ruby suite they run against tests/ruby/sketchup_fakes.rb: contract evidence,
# not host evidence.
class MeshyCommandsTest < Minitest::Test
  Commands = MeshyDcc::SketchupAdapter::Commands
  PBR_RELEASES = %w[2025.0.0 2025.0.1 2025.0.2 2026.0].freeze

  def setup
    FakePbrMaterial.api_version = nil
    FakeIds.reset!
    Sketchup.active_model = FakeModel.new
    Sketchup.reset_quit!
    UI.reset_timers!
    @commands = Commands.new
  end

  def model
    Sketchup.active_model
  end

  def write_file(directory, name, payload = 'payload')
    path = File.join(directory, name)
    File.binwrite(path, payload)
    path
  end

  # An importer that drops one group with two faces and an edge into the root,
  # plus the material the faces use.
  def geometry_import(material_name = 'Meshy_PBR')
    lambda do |target|
      material = target.materials.add(material_name)
      group = FakeGroup.new
      group.entities << FakeMeshFace.new(material) << FakeMeshFace.new(material) << FakeEdge.new
      group.drift_bounds(10, 20, 30)
      target.entities.add_imported(group)
    end
  end

  # An importer that only leaves a component definition behind.
  def definition_only_import(name = 'meshy_chair')
    lambda do |target|
      definition = target.definitions.add(name)
      definition.entities << FakeMeshFace.new << FakeMeshFace.new << FakeMeshFace.new << FakeEdge.new
    end
  end

  def textures(directory, channels = %w[basecolor metallic roughness normal ao])
    channels.to_h { |channel| [channel, write_file(directory, "#{channel}.png")] }
  end

  # --- import formats ----------------------------------------------------

  def test_import_extensions_cover_meshy_formats_and_leave_obj_out
    assert_equal %w[.3ds .dae .dwg .dxf .glb .ifc .kmz .skp .stl .usdz], Commands::IMPORT_EXTENSIONS
    refute_includes Commands::IMPORT_EXTENSIONS, '.obj'
    refute_includes Commands::IMPORT_EXTENSIONS, '.fbx'
  end

  def test_model_import_accepts_glb_and_usdz_without_the_summary_dialog
    Dir.mktmpdir do |directory|
      %w[model.glb model.usdz].each do |name|
        path = write_file(directory, name)

        result = @commands.execute('model.import', 'path' => path)

        assert_equal [path, { show_summary: false }], model.import_call
        assert_equal true, result['imported']
      end
    end
  end

  def test_model_import_refuses_the_summary_dialog
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'model.glb')

      error = assert_raises(ArgumentError) do
        @commands.execute('model.import', 'path' => path, 'options' => { 'show_summary' => true })
      end
      assert_match(/show_summary/, error.message)
      assert_empty model.import_calls

      @commands.execute('model.import', 'path' => path, 'options' => { 'show_summary' => false })
      assert_equal({ show_summary: false }, model.import_call[1])
    end
  end

  def test_obj_fbx_and_gltf_are_refused_with_the_glb_usdz_route
    Dir.mktmpdir do |directory|
      %w[model.obj model.fbx model.gltf].each do |name|
        path = write_file(directory, name)
        %w[model.import meshy.import_model].each do |command|
          error = assert_raises(ArgumentError) { @commands.execute(command, 'path' => path) }

          assert_match(/GLB or USDZ/, error.message, "#{command} #{name}")
        end
      end
      assert_empty model.import_calls
    end
  end

  def test_legacy_importer_signature_falls_back_to_the_boolean_argument
    model.import_signature = :legacy
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'model.glb')

      @commands.execute('model.import', 'path' => path)

      assert_equal [path, false], model.import_call
    end
  end

  def test_legacy_importer_does_not_silently_drop_other_options
    model.import_signature = :legacy
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'source.dae')

      error = assert_raises(ArgumentError) do
        @commands.execute('model.import', 'path' => path, 'options' => { 'merge_coplanar_faces' => true })
      end

      assert_match(/importer options/, error.message)
      assert_empty model.import_calls
    end
  end

  def test_model_import_reports_the_entities_and_materials_it_added
    model.import_effect = geometry_import('Imported_Wood')
    Dir.mktmpdir do |directory|
      result = @commands.execute('model.import', 'path' => write_file(directory, 'model.glb'))

      assert_equal [101], result['imported_entities'].map { |item| item['persistent_id'] }
      assert_equal ['Imported_Wood'], result['imported_materials'].map { |item| item['name'] }
    end
  end

  # --- meshy.import_model ------------------------------------------------

  def test_meshy_import_accepts_only_glb_and_usdz
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute('meshy.import_model', 'path' => write_file(directory, 'source.dae'))
      end

      assert_match(/\.glb or \.usdz/, error.message)
      assert_empty model.import_calls
    end
  end

  def test_meshy_import_reads_back_geometry_and_materials
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'chair.glb')

      result = @commands.execute('meshy.import_model', 'path' => path)

      assert_equal [path, { show_summary: false }], model.import_call
      assert_equal ['Group'], result['imported_entities'].map { |item| item['type'] }
      assert_equal ['Meshy_PBR'], result['imported_materials'].map { |item| item['name'] }
      assert_equal({ 'supported' => false }, result['imported_materials'].first['pbr'])
      assert_equal [], result['placed_definitions']
      assert_equal 2, result.dig('readback', 'face_count')
      assert_equal 1, result.dig('readback', 'edge_count')
      assert_equal true, result.dig('readback', 'complete')
      assert_equal true, result.dig('verification', 'verified')
      assert_equal 'meshy.import_model', result.dig('verification', 'tool')
      checks = result['verification']['checks'].map { |check| check['check'] }
      assert_includes checks, 'imported_content_present'
      assert_includes checks, 'root_entity_count_not_decreased'
    end
  end

  def test_meshy_import_uses_the_definition_importer_and_places_the_result
    model.definitions.importer = lambda do |definitions, path|
      definition = definitions.add(File.basename(path, '.glb'))
      definition.entities << FakeMeshFace.new << FakeMeshFace.new << FakeEdge.new
      definition
    end
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'lamp.glb')

      result = @commands.execute('meshy.import_model', 'path' => path)

      assert_equal 'definition', result['import_route']
      assert_equal [[path, { show_summary: false }]], model.definitions.import_calls
      assert_empty model.import_calls
      assert_empty model.tool_calls
      assert_equal ['lamp'], result['placed_definitions']
      assert_equal ['ComponentInstance'], model.entities.map(&:typename)
      assert_equal 2, result.dig('readback', 'face_count')
    end
  end

  def test_meshy_import_falls_back_to_the_model_importer_and_drops_its_placement_tool
    model.import_effect = definition_only_import
    Dir.mktmpdir do |directory|
      result = @commands.execute('meshy.import_model', 'path' => write_file(directory, 'chair.usdz'))

      assert_equal 'model', result['import_route']
      assert_equal 1, model.import_calls.length
      assert_equal [nil], model.tool_calls
      assert_equal ['meshy_chair'], result['placed_definitions']
    end
  end

  def test_meshy_import_places_a_definition_the_importer_left_unplaced
    model.import_effect = definition_only_import
    Dir.mktmpdir do |directory|
      result = @commands.execute('meshy.import_model', 'path' => write_file(directory, 'chair.usdz'))

      assert_equal ['meshy_chair'], result['placed_definitions']
      assert_equal ['ComponentInstance'], model.entities.map(&:typename)
      assert_equal [model.entities.first.persistent_id], result['imported_entities'].map { |item| item['persistent_id'] }
      assert_equal 3, result.dig('readback', 'face_count')
      assert_equal 1, model.commits
    end
  end

  def test_meshy_import_can_leave_definitions_unplaced
    model.import_effect = definition_only_import
    Dir.mktmpdir do |directory|
      result = @commands.execute(
        'meshy.import_model', 'path' => write_file(directory, 'chair.glb'), 'place' => false
      )

      assert_equal [], result['placed_definitions']
      assert_equal ['meshy_chair'], result['unplaced_definitions']
      assert_equal 0, model.entities.length
    end
  end

  # The sidecar names (or erases) what the import placed in separate requests.
  # A model window focused in between may hold an entity with the same
  # persistent id; a request that passes the import's model_ref leaves it alone.
  def test_a_rename_or_erase_meant_for_the_imported_model_refuses_another_focused_model
    model.import_effect = definition_only_import
    Dir.mktmpdir do |directory|
      result = @commands.execute('meshy.import_model', 'path' => write_file(directory, 'chair.usdz'))
      imported = result['imported_entities'].first['persistent_id']
      ref = result['model_ref']
      first = model
      other = FakeModel.new
      bystander = FakeGroup.new
      bystander.instance_variable_set(:@id, imported)
      bystander.name = 'Keep'
      other.entities.add_imported(bystander)
      Sketchup.active_model = other

      [
        ['entity.rename', { 'entity_id' => imported, 'name' => 'Chair', 'model_ref' => ref }],
        ['entity.erase', { 'entity_ids' => [imported], 'model_ref' => ref }]
      ].each do |name, params|
        error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) { @commands.execute(name, params) }
        assert_equal 'model_changed', error.code
      end
      assert_equal 'Keep', bystander.name
      assert_equal [bystander], other.entities.to_a
      assert_equal 0, other.commits

      Sketchup.active_model = first
      renamed = @commands.execute('entity.rename', 'entity_id' => imported, 'name' => 'Chair', 'model_ref' => ref)
      assert_equal 'Chair', renamed.dig('entity', 'name')
      @commands.execute('entity.erase', 'entity_ids' => [imported], 'model_ref' => ref)
      assert_equal 0, first.entities.length
    end
  end

  def test_meshy_import_that_adds_nothing_is_a_failed_read_back
    Dir.mktmpdir do |directory|
      error = assert_raises(MeshyDcc::SketchupAdapter::VerificationFailure) do
        @commands.execute('meshy.import_model', 'path' => write_file(directory, 'empty.glb'))
      end

      assert_equal 'imported_content_present', error.payload['check']
    end
  end

  def test_meshy_import_binds_pbr_textures_on_a_pbr_host
    model.materials.pbr_api = true
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      result = @commands.execute(
        'meshy.import_model',
        'path' => write_file(directory, 'chair.glb'),
        'pbr_textures' => textures(directory)
      )

      pbr = result['imported_materials'].first['pbr']
      assert_equal true, pbr['supported']
      assert_equal 'pbr_metallic_roughness', pbr['workflow']
      %w[metalness roughness normal ao].each { |flag| assert_equal true, pbr["#{flag}_enabled"], flag }
      %w[metallic roughness normal ao].each do |channel|
        assert_equal File.join(directory, "#{channel}.png"), pbr["#{channel}_texture"], channel
      end
      assert_equal File.join(directory, 'basecolor.png'), result['imported_materials'].first['texture_path']
      assert_equal %w[ao basecolor metallic normal roughness], result['pbr_bound']
      checks = result['verification']['checks'].map { |check| check['check'] }
      assert_includes checks, 'material_metallic_texture'
      assert_includes checks, 'material_ao_enabled'
      assert_equal 1, model.commits
    end
  end

  def test_meshy_import_refuses_pbr_channels_before_importing_on_a_classic_host
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory, %w[metallic])
        )
      end

      assert_match(/SketchUp 2025/, error.message)
      assert_empty model.import_calls
    end
  end

  def test_meshy_import_binds_a_base_color_on_a_classic_host
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      result = @commands.execute(
        'meshy.import_model',
        'path' => write_file(directory, 'chair.glb'),
        'pbr_textures' => textures(directory, %w[basecolor])
      )

      assert_equal File.join(directory, 'basecolor.png'), result['imported_materials'].first['texture_path']
      assert_equal ['basecolor'], result['pbr_bound']
    end
  end

  def test_meshy_import_creates_and_assigns_a_material_when_the_importer_made_none
    model.materials.pbr_api = true
    model.import_effect = lambda do |target|
      group = FakeGroup.new
      group.entities << FakeMeshFace.new
      target.entities.add_imported(group)
    end
    Dir.mktmpdir do |directory|
      result = @commands.execute(
        'meshy.import_model',
        'path' => write_file(directory, 'statue.glb'),
        'pbr_textures' => textures(directory, %w[basecolor roughness])
      )

      assert_equal 'statue PBR', result['pbr_material']
      assert_equal 'statue PBR', model.entities.first.material.name
      assert_equal true, result['imported_materials'].first.dig('pbr', 'roughness_enabled')
    end
  end

  def test_meshy_import_asks_which_material_when_the_importer_made_several
    model.materials.pbr_api = true
    model.import_effect = lambda do |target|
      target.materials.add('Seat')
      target.materials.add('Legs')
      geometry_import('Frame').call(target)
    end
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory, %w[roughness])
        )
      end
      assert_match(/Frame, Legs, Seat/, error.message)
      assert_match(/imported/, error.message)

      result = @commands.execute(
        'meshy.import_model',
        'path' => write_file(directory, 'chair.glb'),
        'pbr_textures' => textures(directory, %w[roughness]),
        'material' => 'Seat'
      )
      assert_equal 'Seat', result['pbr_material']
    end
  end

  def test_meshy_import_rolls_back_pbr_binding_that_did_not_stick
    model.materials.pbr_api = true
    model.import_effect = lambda do |target|
      geometry_import.call(target)
      target.materials.first.drop_pbr_writes = true
    end
    Dir.mktmpdir do |directory|
      error = assert_raises(MeshyDcc::SketchupAdapter::VerificationFailure) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory, %w[metallic])
        )
      end

      assert_match(/material_metal/, error.payload['check'])
      assert_equal 1, model.aborts
      assert_equal 0, model.commits
    end
  end

  def test_a_failed_binding_keeps_the_placed_import_and_its_readback
    model.materials.pbr_api = true
    model.import_effect = lambda do |target|
      definition_only_import.call(target)
      target.materials.add('Seat')
      target.materials.add('Legs')
    end
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory, %w[roughness])
        )
      end

      assert_match(/stays in the model/, error.message)
    end
    assert_equal ['ComponentInstance'], model.entities.map(&:typename)
    assert_equal [1, 1], [model.commits, model.aborts]
    readback = @commands.execute('meshy.inspect_model', {})
    assert_equal [model.entities.first.persistent_id], readback['entities'].map { |item| item['persistent_id'] }
  end

  def test_unplaced_import_without_materials_refuses_to_bind_to_nothing
    model.materials.pbr_api = true
    model.import_effect = definition_only_import
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'place' => false,
          'pbr_textures' => textures(directory, %w[metallic])
        )
      end

      assert_match(/nothing was placed/, error.message)
    end
    assert_equal [], model.materials.map(&:name)
  end

  def test_an_unknown_target_material_says_the_import_stays
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory, %w[basecolor]),
          'material' => 'Nope'
        )
      end

      assert_match(/stays in the model.*not found: Nope/, error.message)
    end
  end

  def test_meshy_import_validates_texture_channels_and_files
    Dir.mktmpdir do |directory|
      path = write_file(directory, 'chair.glb')
      [
        [{ 'emissive' => write_file(directory, 'e.png') }, /pbr_textures channel/],
        [{ 'metallic' => write_file(directory, 'm.exr') }, /must use one of/],
        [{ 'metallic' => 'relative.png' }, /absolute path/],
        [{ 'metallic' => File.join(directory, 'missing.png') }, /existing file/],
        ['not-a-hash', /must be an object/]
      ].each do |value, pattern|
        error = assert_raises(ArgumentError) do
          @commands.execute('meshy.import_model', 'path' => path, 'pbr_textures' => value)
        end
        assert_match pattern, error.message
      end
      assert_empty model.import_calls
    end
  end

  # --- meshy.inspect_model -----------------------------------------------

  def test_meshy_inspect_defaults_to_the_last_import
    model.import_effect = geometry_import
    Dir.mktmpdir do |directory|
      @commands.execute('meshy.import_model', 'path' => write_file(directory, 'chair.glb'))
    end

    result = @commands.execute('meshy.inspect_model', {})

    assert_equal [101], result['entities'].map { |item| item['persistent_id'] }
    item = result['entities'].first
    assert_equal 2, item['face_count']
    assert_equal 1, item['edge_count']
    assert_equal ['Meshy_PBR'], item['material_names']
    assert_equal({ 'width' => 10.0, 'height' => 20.0, 'depth' => 30.0, 'unit' => 'inches' },
                 item['size'])
    assert_equal ['Meshy_PBR'], result['materials'].map { |material| material['name'] }
    refute_includes result.keys, 'verification'
  end

  def test_meshy_inspect_needs_entity_ids_before_any_import
    error = assert_raises(ArgumentError) { @commands.execute('meshy.inspect_model', {}) }

    assert_match(/entity_ids/, error.message)
  end

  def test_meshy_inspect_walks_nested_components_and_reports_pbr
    model.materials.pbr_api = true
    material = model.materials.add('Brass')
    material.metalness_enabled = true
    material.metallic_factor = 0.9
    material.metallic_texture = '/textures/brass_metal.png'
    definition = model.definitions.add('knob')
    definition.entities << FakeMeshFace.new(material) << FakeMeshFace.new(material)
    group = model.entities.add_group
    group.entities << FakeComponentInstance.new(definition, Geom::Transformation.new)
    group.entities << FakeEdge.new

    result = @commands.execute('meshy.inspect_model', 'entity_ids' => [group.persistent_id])

    item = result['entities'].first
    assert_equal 2, item['face_count']
    assert_equal 1, item['edge_count']
    assert_equal 1, item['nested_instance_count']
    assert_equal ['Brass'], item['material_names']
    pbr = result['materials'].first['pbr']
    assert_equal 'pbr_metallic_roughness', pbr['workflow']
    assert_in_delta 0.9, pbr['metallic_factor']
    assert_equal '/textures/brass_metal.png', pbr['metallic_texture']
  end

  def test_meshy_inspect_counts_faces_after_a_large_edge_collection
    group = model.entities.add_group
    edge = FakeEdge.new
    210_000.times { group.entities << edge }
    group.entities << FakeMeshFace.new

    result = @commands.execute('meshy.inspect_model', 'entity_ids' => [group.persistent_id])

    assert_equal 210_000, result['edge_count']
    assert_equal 1, result['face_count']
    assert result['complete']
  end

  # --- PBR material read and write --------------------------------------

  def test_classic_host_material_summary_degrades_without_raising
    model.materials.add('Brick')

    result = @commands.execute('materials.list', {})

    assert_equal({ 'supported' => false }, result['materials'].first['pbr'])
  end

  def test_create_material_writes_and_reads_back_pbr_values
    model.materials.pbr_api = true
    Dir.mktmpdir do |directory|
      result = @commands.execute(
        'materials.create',
        'name' => 'Steel',
        'metallic_factor' => 0.7,
        'roughness_texture_path' => write_file(directory, 'rough.png'),
        'normal_texture_path' => write_file(directory, 'normal.png'),
        'normal_style' => 'directx',
        'ao_texture_path' => write_file(directory, 'ao.png'),
        'ao_strength' => 0.5
      )

      pbr = result.dig('material', 'pbr')
      assert_equal true, pbr['metalness_enabled']
      assert_in_delta 0.7, pbr['metallic_factor']
      assert_equal true, pbr['roughness_enabled']
      assert_equal File.join(directory, 'rough.png'), pbr['roughness_texture']
      assert_equal 'directx', pbr['normal_style']
      assert_equal true, pbr['ao_enabled']
      assert_in_delta 0.5, pbr['ao_strength']
      checks = result['verification']['checks'].map { |check| check['check'] }
      assert_includes checks, 'material_metallic_factor'
      assert_includes checks, 'material_roughness_texture'
      assert_includes checks, 'material_normal_style'
    end
  end

  def test_update_material_writes_pbr_values
    model.materials.pbr_api = true
    model.materials.add('Steel')

    result = @commands.execute('materials.update', 'name' => 'Steel', 'roughness_factor' => 0.25)

    assert_in_delta 0.25, result.dig('material', 'pbr', 'roughness_factor')
    assert_equal true, result.dig('material', 'pbr', 'roughness_enabled')
  end

  def test_pbr_write_on_a_classic_host_is_refused_and_rolled_back
    error = assert_raises(ArgumentError) do
      @commands.execute('materials.create', 'name' => 'Steel', 'metallic_factor' => 0.7)
    end

    assert_match(/SketchUp 2025/, error.message)
    assert_equal 0, model.commits
    assert_equal 1, model.aborts
  end

  def test_pbr_write_that_did_not_stick_is_a_failed_read_back
    model.materials.pbr_api = true
    material = model.materials.add('Steel')
    material.drop_pbr_writes = true

    error = assert_raises(MeshyDcc::SketchupAdapter::VerificationFailure) do
      @commands.execute('materials.update', 'name' => 'Steel', 'metallic_factor' => 0.7)
    end

    assert_match(/material_metal/, error.payload['check'])
    assert_equal 1, model.aborts
  end

  def test_pbr_values_are_validated_before_the_operation
    model.materials.pbr_api = true
    [
      [{ 'metallic_factor' => 1.5 }, /at most 1/],
      [{ 'roughness_factor' => 'high' }, /numeric/],
      [{ 'normal_style' => 'vulkan' }, /normal_style/],
      [{ 'ao_texture_path' => '/missing/ao.png' }, /existing file/]
    ].each do |values, pattern|
      error = assert_raises(ArgumentError) do
        @commands.execute('materials.create', { 'name' => 'Steel' }.merge(values))
      end
      assert_match pattern, error.message
    end
    assert_equal 0, model.commits
  end

  # --- PBR enable order across 2025 releases ----------------------------

  def test_normal_and_ao_get_their_texture_before_they_are_enabled_on_every_release
    model.materials.pbr_api = true
    PBR_RELEASES.each do |release|
      FakePbrMaterial.api_version = release
      Dir.mktmpdir do |directory|
        result = @commands.execute(
          'materials.create',
          'name' => "Steel #{release}",
          'normal_texture_path' => write_file(directory, 'normal.png'), 'normal_scale' => 0.8,
          'ao_texture_path' => write_file(directory, 'ao.png'), 'ao_strength' => 0.5,
          'metallic_factor' => 0.9
        )

        pbr = result.dig('material', 'pbr')
        assert_equal [true, true, true], [pbr['normal_enabled'], pbr['ao_enabled'], pbr['metalness_enabled']], release
        assert_equal File.join(directory, 'normal.png'), pbr['normal_texture'], release
        assert_in_delta 0.8, pbr['normal_scale']
        assert_in_delta 0.5, pbr['ao_strength']
        checks = result['verification']['checks'].map { |check| check['check'] }
        assert_includes checks, 'material_normal_texture', release
        assert_includes checks, 'material_metalness_enabled', release
        if FakePbrMaterial.enable_setters?
          assert_includes checks, 'material_normal_enabled', release
        else
          refute_includes checks, 'material_normal_enabled', release
        end
      end
    end
  end

  def test_meshy_import_binds_normal_and_ao_on_every_release
    model.materials.pbr_api = true
    PBR_RELEASES.each do |release|
      FakePbrMaterial.api_version = release
      Sketchup.active_model = FakeModel.new
      model.materials.pbr_api = true
      model.import_effect = geometry_import
      Dir.mktmpdir do |directory|
        result = @commands.execute(
          'meshy.import_model',
          'path' => write_file(directory, 'chair.glb'),
          'pbr_textures' => textures(directory)
        )

        pbr = result['imported_materials'].first['pbr']
        assert_equal [true, true], [pbr['normal_enabled'], pbr['ao_enabled']], release
        assert_equal %w[ao basecolor metallic normal roughness], result['pbr_bound'], release
      end
    end
  end

  def test_a_normal_or_ao_value_without_its_texture_is_refused_on_every_release
    model.materials.pbr_api = true
    PBR_RELEASES.each do |release|
      FakePbrMaterial.api_version = release
      [{ 'normal_scale' => 0.8 }, { 'ao_strength' => 0.5 }].each do |values|
        aborts = model.aborts
        error = assert_raises(ArgumentError, "#{release} #{values}") do
          @commands.execute('materials.create', { 'name' => "Plain #{release} #{values.keys.first}" }.merge(values))
        end
        assert_match(/needs the (normal|ao) texture/, error.message)
        assert_equal aborts + 1, model.aborts
      end
    end
  end

  def test_a_value_for_a_channel_that_already_has_its_texture_enables_it
    model.materials.pbr_api = true
    material = model.materials.add('Steel')
    material.normal_texture = '/textures/steel_normal.png'

    result = @commands.execute('materials.update', 'name' => 'Steel', 'normal_scale' => 0.4)

    assert_equal true, result.dig('material', 'pbr', 'normal_enabled')
    assert_in_delta 0.4, result.dig('material', 'pbr', 'normal_scale')
  end

  # A texture the caller passed that does not read back is a failed write the
  # read-back reports, not a missing argument, on every release.
  def test_a_normal_or_ao_texture_that_does_not_stick_fails_the_read_back_on_every_release
    model.materials.pbr_api = true
    PBR_RELEASES.each do |release|
      FakePbrMaterial.api_version = release
      %w[normal ao].each do |channel|
        material = model.materials.add("Dropped #{release} #{channel}")
        material.drop_pbr_writes = true
        Dir.mktmpdir do |directory|
          params = { 'name' => material.name, "#{channel}_texture_path" => write_file(directory, "#{channel}.png") }
          error = assert_raises(MeshyDcc::SketchupAdapter::VerificationFailure, "#{release} #{channel}") do
            @commands.execute('materials.update', params)
          end
          assert_equal "material_#{channel}_texture", error.payload['check'], "#{release} #{channel}"
        end
      end
    end
  end

  def test_a_meshy_ao_binding_that_does_not_stick_fails_the_read_back
    model.materials.pbr_api = true
    model.import_effect = lambda do |target|
      geometry_import.call(target)
      target.materials.first.drop_pbr_writes = true
    end
    Dir.mktmpdir do |directory|
      error = assert_raises(MeshyDcc::SketchupAdapter::VerificationFailure) do
        @commands.execute(
          'meshy.import_model', 'path' => write_file(directory, 'chair.glb'), 'pbr_textures' => textures(directory, %w[ao])
        )
      end

      assert_equal 'material_ao_texture', error.payload['check']
    end
  end

  def test_normal_style_alone_sets_the_style_without_enabling_normal_mapping
    model.materials.pbr_api = true

    result = @commands.execute('materials.create', 'name' => 'Steel', 'normal_style' => 'directx')

    assert_equal 'directx', result.dig('material', 'pbr', 'normal_style')
    assert_equal false, result.dig('material', 'pbr', 'normal_enabled')
  end

  def test_a_missing_pbr_setter_is_refused_not_ignored
    model.materials.pbr_api = true
    material = model.materials.add('Steel')
    material.singleton_class.send(:undef_method, :normal_style=)

    error = assert_raises(ArgumentError) do
      @commands.execute('materials.update', 'name' => 'Steel', 'normal_style' => 'directx')
    end

    assert_match(/normal_style=/, error.message)
    assert_equal 1, model.aborts
  end

  def test_an_8_bit_normal_map_is_refused_with_sketchups_reason
    model.materials.pbr_api = true
    Dir.mktmpdir do |directory|
      error = assert_raises(ArgumentError) do
        @commands.execute(
          'materials.create', 'name' => 'Steel', 'normal_texture_path' => write_file(directory, 'n_8bit.png')
        )
      end

      assert_match(/24 bits/, error.message)
    end
  end

  # --- outputs through links ---------------------------------------------

  def test_outputs_through_a_symbolic_link_are_refused
    Dir.mktmpdir do |directory|
      victim = write_file(directory, 'victim.rb', 'puts 1')
      live = File.join(directory, 'live.skp')
      File.symlink(victim, live)
      dangling = File.join(directory, 'dangling.dae')
      File.symlink(File.join(directory, 'nowhere.rb'), dangling)
      [
        ['model.save', { 'path' => live, 'overwrite' => true }],
        ['model.save_copy', { 'path' => live, 'overwrite' => true }],
        ['model.export', { 'path' => dangling }]
      ].each do |command, params|
        error = assert_raises(ArgumentError, command) { @commands.execute(command, params) }
        assert_match(/symbolic link/, error.message)
      end

      assert_equal 'puts 1', File.read(victim)
      refute File.exist?(File.join(directory, 'nowhere.rb'))
    end
  end

  # --- session.quit ------------------------------------------------------

  def test_quit_refuses_unsaved_changes
    model.modified = true

    error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) do
      @commands.execute('session.quit', {})
    end

    assert_equal 'unsaved_changes', error.code
    assert_empty UI.timers
    assert_equal 0, Sketchup.quit_calls
  end

  def test_quit_with_discard_closes_the_model_without_saving_then_quits
    model.modified = true

    result = @commands.execute('session.quit', 'discard_unsaved' => true)

    assert_equal({ 'quitting' => true, 'modified' => true, 'discard_unsaved' => true, 'other_windows_unchecked' => false }, result)
    assert_equal 0, Sketchup.quit_calls, 'the quit must wait until the reply has left'
    assert_equal false, UI.timers.first[:repeat]
    UI.fire_timers!
    assert_equal [true], model.close_calls
    assert_equal 1, Sketchup.quit_calls
  end

  def test_quit_of_a_saved_model_does_not_close_it_first
    model.modified = false

    @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_empty model.close_calls
    assert_equal 1, Sketchup.quit_calls
  end

  def test_quit_timer_fires_its_quit_once
    model.modified = false
    @commands.execute('session.quit', {})
    timer = UI.timers.first[:block]

    timer.call
    timer.call

    assert_equal 1, Sketchup.quit_calls
  end

  def test_a_quit_that_waited_past_its_deadline_never_quits
    model.modified = true
    late = ((Time.now.to_f - 1) * 1000).to_i

    assert_raises(RuntimeError) do
      @commands.execute('session.quit', 'discard_unsaved' => true, '_meshy_dcc_deadline_unix_ms' => late)
    end

    assert_empty UI.timers
    assert_equal 0, Sketchup.quit_calls
  end

  # macOS can have several model windows open; the Ruby API only shows the
  # focused one (Sketchup.active_model) and has no call that lists the rest.
  # Without discard_unsaved a clean focused model is quit: a window with
  # unsaved changes makes Sketchup.quit show its save prompt, which holds
  # SketchUp up until the user answers it but loses nothing.

  def test_on_macos_a_clean_focused_model_quits
    Sketchup.platform = :platform_osx
    model.modified = false

    result = @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_equal({ 'quitting' => true, 'modified' => false, 'discard_unsaved' => false, 'other_windows_unchecked' => true }, result)
    assert_empty model.close_calls
    assert_equal 1, Sketchup.quit_calls
    assert_equal %w[quit_requested], [stop_status['outcome']]
    assert_equal false, stop_status['discard_unsaved']
  end

  def test_on_macos_another_unsaved_window_is_left_to_sketchups_save_prompt
    Sketchup.platform = :platform_osx
    model.modified = false
    other = FakeModel.new
    other.modified = true
    Sketchup.windows = [model, other]

    result = @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_equal true, result['other_windows_unchecked']
    assert_equal 1, Sketchup.quit_calls
    # Nothing is closed without saving: Sketchup.quit asks about the other window.
    assert_equal [[], []], [model.close_calls, other.close_calls]
    assert_equal true, other.modified?
  end

  def test_unsaved_changes_in_the_focused_model_still_come_first
    Sketchup.platform = :platform_osx
    model.modified = true

    error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) { @commands.execute('session.quit', {}) }

    assert_equal 'unsaved_changes', error.code
    assert_empty UI.timers
    assert_equal 0, Sketchup.quit_calls
  end

  def test_a_requested_quit_stays_visible_while_sketchup_is_still_up
    model.modified = false
    assert_nil stop_status

    @commands.execute('session.quit', {})
    assert_nil stop_status
    UI.fire_timers!

    assert_equal 1, Sketchup.quit_calls
    status = stop_status
    assert_equal ['quit_requested', false], status.values_at('outcome', 'discard_unsaved')
    assert_match(/\A\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\z/, status['at'])
  end

  def test_discard_closes_every_model_window_in_turn_before_quitting
    Sketchup.platform = :platform_osx
    first = model
    second = FakeModel.new
    second.modified = true
    Sketchup.windows = [first, second]

    result = @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal true, result['other_windows_unchecked']
    assert_equal [[true], [true]], [first.close_calls, second.close_calls]
    assert_nil Sketchup.active_model
    assert_equal 1, Sketchup.quit_calls
  end

  # Model#guid names the saved file, not the window: a copy of a file keeps
  # its GUID until it is modified and saved. Each window is its own model.
  def test_windows_that_share_a_saved_guid_are_still_closed_one_by_one
    Sketchup.platform = :platform_osx
    first = model
    copy = FakeModel.new
    copy.modified = true
    copy.define_singleton_method(:guid) { first.guid }
    Sketchup.windows = [first, copy]

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal [[true], [true]], [first.close_calls, copy.close_calls]
    assert_equal 1, Sketchup.quit_calls
  end

  # Before SketchUp 2024.0, Model#close may leave no model focused while
  # other windows stay open, so they cannot be closed unattended.
  def test_before_2024_a_discard_stop_with_possible_other_windows_is_refused
    Sketchup.platform = :platform_osx
    Sketchup.version = '23.1.340'
    second = FakeModel.new
    second.modified = true
    Sketchup.windows = [model, second]

    error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) do
      @commands.execute('session.quit', 'discard_unsaved' => true)
    end

    assert_equal 'manual_close_required', error.code
    assert_match(/2024/, error.message)
    assert_match(/by hand/, error.message)
    assert_empty UI.timers
    assert_equal [[], []], [model.close_calls, second.close_calls]
  ensure
    Sketchup.version = nil
  end

  # Without discard nothing is closed, so the older focus rule does not matter.
  def test_before_2024_a_stop_without_discard_of_a_clean_model_still_quits
    Sketchup.platform = :platform_osx
    Sketchup.version = '23.1.340'
    model.modified = false

    @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_empty model.close_calls
    assert_equal 1, Sketchup.quit_calls
  ensure
    Sketchup.version = nil
  end

  def test_before_2024_a_single_model_host_still_closes_and_quits
    Sketchup.version = '23.1.340'
    model.modified = true

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal [true], model.close_calls
    assert_equal 1, Sketchup.quit_calls
  ensure
    Sketchup.version = nil
  end

  # When closing stops before every window is gone, SketchUp is not quit (it
  # would stop at a save prompt for what is left), and the outcome is kept
  # for the next status query instead of looking like a normal exit. With no
  # model focused the status query is refused, and the refusal carries it.
  def stop_status
    @commands.execute('diagnostics.ping', {})['last_stop']
  rescue MeshyDcc::SketchupAdapter::HostRefusal => e
    e.data.fetch('last_stop')
  end

  def stuck_on_close(window)
    window.define_singleton_method(:close) do |ignore_changes = false|
      close_calls << ignore_changes
      true
    end
  end

  def test_windows_left_open_when_focus_does_not_move_are_not_quit_over
    Sketchup.platform = :platform_osx
    stuck = model
    other = FakeModel.new
    other.modified = true
    Sketchup.windows = [stuck, other]
    # The close is acknowledged, but the same model keeps the focus.
    stuck.define_singleton_method(:close) do |ignore_changes = false|
      close_calls << ignore_changes
      true
    end
    assert_nil stop_status

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 0, Sketchup.quit_calls
    assert_empty other.close_calls
    status = stop_status
    assert_equal 'windows_left_open', status['outcome']
    assert_equal 'focus_unchanged', status['reason']
    # The close was asked for, but that window did not go away.
    assert_equal 0, status['windows_closed']
  end

  def test_windows_closed_counts_only_the_windows_that_went_away
    Sketchup.platform = :platform_osx
    first = model
    stuck = FakeModel.new
    other = FakeModel.new
    Sketchup.windows = [first, stuck, other]
    stuck_on_close(stuck)

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 0, Sketchup.quit_calls
    assert_equal [[true], [true], []], [first.close_calls, stuck.close_calls, other.close_calls]
    assert_equal ['focus_unchanged', 1], stop_status.values_at('reason', 'windows_closed')
  end

  # Sketchup.active_model is documented to return false when there is no
  # model, and Model#close to leave nil: either one means nothing is focused.
  def test_a_false_active_model_after_the_last_window_closed_still_quits
    Sketchup.platform = :platform_osx
    Sketchup.no_model = false
    first = model
    second = FakeModel.new
    second.modified = true
    Sketchup.windows = [first, second]

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 1, Sketchup.quit_calls
    assert_equal [[true], [true]], [first.close_calls, second.close_calls]
    assert_equal false, Sketchup.active_model
    assert_equal 'quit_requested', stop_status['outcome']
  end

  def test_a_false_active_model_after_exactly_the_window_limit_still_quits
    Sketchup.platform = :platform_osx
    Sketchup.no_model = false
    windows = [model] + Array.new(Commands::MAX_WINDOWS_CLOSED - 1) { FakeModel.new }
    Sketchup.windows = windows.dup

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 1, Sketchup.quit_calls
    assert(windows.all? { |window| window.close_calls == [true] })
    assert_equal 'quit_requested', stop_status['outcome']
  end

  def test_a_false_active_model_from_the_start_still_quits
    Sketchup.platform = :platform_osx
    Sketchup.active_model = false

    result = @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal false, result['modified']
    assert_equal 1, Sketchup.quit_calls
    assert_equal ['quit_requested', true], stop_status.values_at('outcome', 'discard_unsaved')
  end

  def test_a_focused_object_that_cannot_be_closed_stops_the_closing_without_a_quit
    Sketchup.platform = :platform_osx
    first = model
    # Neither a model's valid? nor its close.
    stranger = Object.new
    Sketchup.windows = [first, stranger]

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 0, Sketchup.quit_calls
    assert_equal [true], first.close_calls
    assert_same stranger, Sketchup.active_model
    assert_equal %w[windows_left_open model_not_closable], stop_status.values_at('outcome', 'reason')
    assert_equal 1, stop_status['windows_closed']
  end

  def test_a_later_stop_clears_the_outcome_of_the_one_that_stayed_up
    Sketchup.platform = :platform_osx
    stuck = model
    stuck.modified = false
    Sketchup.windows = [stuck]
    stuck_on_close(stuck)
    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!
    assert_equal 'focus_unchanged', stop_status['reason']

    # A refused stop starts nothing, so what the last one left stays.
    stuck.modified = true
    error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) { @commands.execute('session.quit', {}) }
    assert_equal 'unsaved_changes', error.code
    assert_equal 'focus_unchanged', stop_status['reason']

    # Once the window can close, the next stop starts afresh and quits.
    stuck.singleton_class.send(:remove_method, :close)
    @commands.execute('session.quit', 'discard_unsaved' => true)
    assert_nil stop_status
    UI.fire_timers!

    assert_equal 1, Sketchup.quit_calls
    assert_nil Sketchup.active_model
    assert_equal 'quit_requested', stop_status['outcome']
  end

  def test_a_status_query_with_no_model_focused_still_reports_the_last_stop
    Sketchup.platform = :platform_osx
    stuck = model
    other = FakeModel.new
    Sketchup.windows = [stuck, other]
    stuck_on_close(stuck)
    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    # The user then closes the windows by hand and SketchUp stays up.
    [nil, false].each do |no_model|
      Sketchup.active_model = no_model
      error = assert_raises(MeshyDcc::SketchupAdapter::HostRefusal) do
        @commands.execute('diagnostics.ping', {})
      end

      assert_equal 'No active SketchUp model', error.message
      assert_equal %w[windows_left_open focus_unchanged], error.data['last_stop'].values_at('outcome', 'reason')
    end
  end

  def test_a_focused_model_that_is_no_longer_valid_stops_the_closing_without_a_quit
    Sketchup.platform = :platform_osx
    gone = model
    gone.define_singleton_method(:valid?) { false }
    other = FakeModel.new
    other.modified = true
    Sketchup.windows = [gone, other]

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal 0, Sketchup.quit_calls
    assert_equal [[], []], [gone.close_calls, other.close_calls]
    assert_equal %w[windows_left_open model_invalid], stop_status.values_at('outcome', 'reason')
  end

  def test_more_windows_than_the_limit_are_not_quit_over
    Sketchup.platform = :platform_osx
    windows = [model] + Array.new(MeshyDcc::SketchupAdapter::Commands::MAX_WINDOWS_CLOSED + 1) { FakeModel.new }
    Sketchup.windows = windows.dup

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    closed = windows.count { |window| window.close_calls == [true] }
    assert_equal MeshyDcc::SketchupAdapter::Commands::MAX_WINDOWS_CLOSED, closed
    assert_equal 0, Sketchup.quit_calls
    assert_equal %w[windows_left_open window_limit], stop_status.values_at('outcome', 'reason')
  end

  def test_a_host_that_says_it_is_not_mdi_has_one_model
    Sketchup.platform = :platform_osx
    Sketchup.mdi_answer = false
    model.modified = false

    result = @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_equal false, result['other_windows_unchecked']
    assert_equal 1, Sketchup.quit_calls
  end

  def test_a_host_that_says_it_is_mdi_reports_its_other_windows_unchecked_on_any_platform
    Sketchup.mdi_answer = true
    model.modified = false

    result = @commands.execute('session.quit', {})
    UI.fire_timers!

    assert_equal true, result['other_windows_unchecked']
    assert_equal 1, Sketchup.quit_calls
  end

  def test_on_windows_discard_closes_the_one_model_once
    model.modified = true
    original = model
    # Model#close on Windows is File/New: SketchUp hands back a fresh model.
    original.define_singleton_method(:close) do |ignore_changes = false|
      close_calls << ignore_changes
      Sketchup.active_model = FakeModel.new
      true
    end

    @commands.execute('session.quit', 'discard_unsaved' => true)
    UI.fire_timers!

    assert_equal [true], original.close_calls
    assert_empty Sketchup.active_model.close_calls
    assert_equal 1, Sketchup.quit_calls
  end

  def test_quit_rejects_a_non_boolean_discard_flag
    error = assert_raises(ArgumentError) do
      @commands.execute('session.quit', 'discard_unsaved' => 'yes')
    end

    assert_match(/boolean/, error.message)
  end
end
