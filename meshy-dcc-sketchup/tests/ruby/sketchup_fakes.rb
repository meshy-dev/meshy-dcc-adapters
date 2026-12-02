# frozen_string_literal: true

# An in-memory stand-in for the SketchUp Ruby API.
#
# These fakes exist so the Ruby contract tests can exercise the real read-back
# path instead of stubbing it out. That matters: the read-back is the thing
# under test, and a fake that cannot disagree with the caller would make every
# verification pass vacuously.
#
# So the fakes model state (a persistent-id index, mutable bounds, collections
# that really add and remove) and deliberately expose seams that let a test
# make the read-back fail -- see `drift_bounds` on FakeGroup and the
# `*_result` toggles on the collections. Those seams are how the contract tests
# prove a disagreement is reported rather than swallowed.
#
# This is a stub of the API surface the adapter uses. It is not a SketchUp
# emulator, and it is not host evidence: see compat_matrix.json.

module Sketchup
  class << self
    attr_accessor :active_model, :windows, :mdi_answer
    # What active_model gives once the last window has closed: nil, or false,
    # which the API documents as its return value when there is no model.
    attr_accessor :no_model
    attr_writer :version, :platform

    # :platform_win by default, a host with one model.
    def platform
      @platform || :platform_win
    end

    # Sketchup.mdi? arrived in SketchUp 2026.2; while mdi_answer is nil this
    # host predates it.
    def respond_to?(name, include_all = false)
      return !@mdi_answer.nil? if name.to_sym == :mdi?

      super
    end

    def mdi?
      raise NoMethodError, "undefined method `mdi?' for Sketchup:Module" if @mdi_answer.nil?

      @mdi_answer
    end

    # Model windows on a macOS-style host: closing the active model focuses
    # the next one, as Model#close does from SketchUp 2024.0.
    def close_window(model)
      return unless @windows&.delete(model)

      @active_model = @windows.empty? ? @no_model : @windows.first
    end

    def version
      @version || '2026.0'
    end

    def quit
      @quit_calls = quit_calls + 1
      true
    end

    def quit_calls
      @quit_calls || 0
    end

    def reset_quit!
      @quit_calls = 0
      @platform = nil
      @mdi_answer = nil
      @windows = nil
      @no_model = nil
    end
  end

  PAGE_USE_ALL = 1

  class Color
    attr_reader :red, :green, :blue

    def initialize(red, green, blue)
      @red = red
      @green = green
      @blue = blue
    end
  end

  # The SketchUp 2025 PBR constants. They are defined here for every fake
  # material, but only FakePbrMaterial answers the PBR methods, so the adapter's
  # respond_to? guards see a pre-2025 host when a test uses the classic class.
  class Material
    WORKFLOW_CLASSIC = 0
    WORKFLOW_PBR_METALLIC_ROUGHNESS = 1
    NORMAL_STYLE_OPENGL = 0
    NORMAL_STYLE_DIRECTX = 1

    class << self
      # Test seam: while set, the class answers method_defined? for the PBR
      # methods, which is how the adapter asks whether the host has them.
      attr_accessor :fake_pbr_host

      def method_defined?(name, *rest)
        return true if fake_pbr_host && FakePbrMaterial.public_method_defined?(name)

        super
      end
    end

    attr_accessor :name
    attr_accessor :color, :alpha

    def initialize(name)
      @name = name
      @color = Sketchup::Color.new(0, 0, 0)
      @alpha = 1.0
      @texture = nil
    end

    def display_name
      @name
    end

    def texture
      @texture
    end

    def texture=(value)
      @texture = value.nil? ? nil : FakeTexture.new(value.to_s)
    end
  end

  class Page
    attr_accessor :name, :description

    def initialize(name)
      @name = name
      @description = ''
    end

    def update(_flags)
      true
    end
  end

  class Layer
    attr_accessor :name

    def initialize(name)
      @name = name
      @visible = true
    end

    def visible?
      @visible
    end

    def visible=(value)
      @visible = value ? true : false
    end
  end
end

module Geom
  class Point3d
    attr_reader :x, :y, :z

    def initialize(x, y, z)
      @x = x
      @y = y
      @z = z
    end
  end

  # A 4x4 affine transform, stored like SketchUp's Transformation#to_a:
  # 16 floats, column-major, translation in elements 12..14. Real rotation and
  # scaling about a point, so the transform read-back is tested against
  # geometry that actually turns, including shapes whose bounding-box centre
  # moves under a rotation about the old centre.
  class Transformation
    IDENTITY = [1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0, 0, 0, 0, 0, 1.0].map(&:to_f).freeze

    def self.translation(vector)
      matrix = IDENTITY.dup
      matrix[12], matrix[13], matrix[14] = vector.to_a.map(&:to_f)
      new(matrix)
    end

    def self.rotation(point, axis, angle)
      length = Math.sqrt(axis.to_a.sum { |value| value.to_f**2 })
      x, y, z = axis.to_a.map { |value| value.to_f / length }
      c = Math.cos(angle)
      s = Math.sin(angle)
      t = 1 - c
      rows = [
        [c + (x * x * t), (x * y * t) - (z * s), (x * z * t) + (y * s)],
        [(y * x * t) + (z * s), c + (y * y * t), (y * z * t) - (x * s)],
        [(z * x * t) - (y * s), (z * y * t) + (x * s), c + (z * z * t)]
      ]
      about(point, from_rows(rows))
    end

    def self.scaling(point, x_scale, y_scale, z_scale)
      about(point, from_rows([[x_scale, 0, 0], [0, y_scale, 0], [0, 0, z_scale]]))
    end

    def self.from_rows(rows)
      matrix = IDENTITY.dup
      3.times { |row| 3.times { |column| matrix[(column * 4) + row] = rows[row][column].to_f } }
      new(matrix)
    end

    def self.about(point, inner)
      translation([point.x, point.y, point.z]) * inner * translation([-point.x, -point.y, -point.z])
    end

    def initialize(matrix = nil)
      @matrix = (matrix || IDENTITY).map(&:to_f)
    end

    def to_a
      @matrix.dup
    end

    def translation
      @matrix[12, 3]
    end

    def *(other)
      return apply(other) if other.is_a?(Point3d)

      left = @matrix
      right = other.to_a
      Transformation.new(
        Array.new(16) do |index|
          column, row = index.divmod(4)
          (0...4).sum { |k| left[(k * 4) + row] * right[(column * 4) + k] }
        end
      )
    end

    def apply(point)
      m = @matrix
      Point3d.new(
        (m[0] * point.x) + (m[4] * point.y) + (m[8] * point.z) + m[12],
        (m[1] * point.x) + (m[5] * point.y) + (m[9] * point.z) + m[13],
        (m[2] * point.x) + (m[6] * point.y) + (m[10] * point.z) + m[14]
      )
    end
  end
end

class Numeric
  # As in SketchUp: degrees to radians.
  def degrees
    self * Math::PI / 180.0
  end
end

# The axis-aligned box around a set of points.
def fake_bounds_of(points)
  xs = points.map(&:x)
  ys = points.map(&:y)
  zs = points.map(&:z)
  FakeBounds.new(xs.max - xs.min, ys.max - ys.min, zs.max - zs.min, xs.min, ys.min, zs.min)
end

# A box's eight corners carried through a transformation, re-boxed: what
# SketchUp reports for a group or instance after transform_entities.
def fake_transformed_bounds(bounds, transformation)
  low = bounds.min
  high = bounds.max
  corners = [low.x, high.x].product([low.y, high.y], [low.z, high.z])
  fake_bounds_of(corners.map { |x, y, z| transformation * Geom::Point3d.new(x, y, z) })
end

FakeVertex = Struct.new(:position)

# A face drawn straight into the model root, with vertices that move under
# transform_entities.
class FakeLooseFace
  attr_accessor :layer, :material, :back_material

  def initialize(points)
    @points = points
    @layer = FakeLayer.new
    @id = nil
  end

  def persistent_id
    @id ||= FakeIds.next
  end

  def entityID
    persistent_id + 1
  end

  def typename
    'Face'
  end

  def valid?
    true
  end

  def vertices
    @points.map { |point| FakeVertex.new(point) }
  end

  def bounds
    fake_bounds_of(@points)
  end

  def transform!(transformation)
    @points = @points.map { |point| transformation * point }
  end
end

class FakeTexture
  attr_reader :filename

  def initialize(filename)
    @filename = filename
  end
end

# A SketchUp 2025+ material: the classic surface plus the metallic-roughness
# PBR channels, following the official API documentation per release:
#
# * every PBR getter and the metalness/roughness enable setters exist from
#   2025.0;
# * normal_enabled= and ao_enabled= exist from 2025.0.2 and raise ArgumentError
#   when the channel's texture is not set before enabling; before 2025.0.2 the
#   normal and ambient occlusion channels are on exactly when their texture is;
# * normal_texture= rejects image data below 24 bits per pixel (a path ending
#   in "_8bit.png" stands in for such an image here).
#
# FakePbrMaterial.api_version picks the release. `drop_pbr_writes` is the seam
# that makes a setter accept a value without keeping it, so the PBR read-back
# has something real to catch.
class FakePbrMaterial < Sketchup::Material
  TEXTURE_BOUND = %i[normal ao].freeze

  class << self
    attr_writer :api_version

    def api_version
      @api_version || '2026.0'
    end

    def enable_setters?
      (api_version.split('.').map(&:to_i) <=> [2025, 0, 2]) >= 0
    end
  end

  attr_accessor :metallic_factor, :roughness_factor, :normal_scale, :normal_style, :ao_strength
  attr_accessor :drop_pbr_writes

  def initialize(name)
    super
    @metalness_enabled = false
    @roughness_enabled = false
    @normal_enabled = false
    @ao_enabled = false
    @metallic_factor = 0.0
    @roughness_factor = 1.0
    @normal_scale = 1.0
    @normal_style = NORMAL_STYLE_OPENGL
    @ao_strength = 1.0
    @textures = {}
    @drop_pbr_writes = false
  end

  def workflow
    @metalness_enabled || @roughness_enabled ? WORKFLOW_PBR_METALLIC_ROUGHNESS : WORKFLOW_CLASSIC
  end

  def respond_to?(name, include_all = false)
    if !self.class.enable_setters? && TEXTURE_BOUND.any? { |channel| name.to_sym == :"#{channel}_enabled=" }
      return false
    end

    super
  end

  %i[metalness roughness].each do |channel|
    define_method(:"#{channel}_enabled?") { instance_variable_get(:"@#{channel}_enabled") }
    define_method(:"#{channel}_enabled=") do |value|
      instance_variable_set(:"@#{channel}_enabled", value ? true : false) unless @drop_pbr_writes
    end
  end

  TEXTURE_BOUND.each do |channel|
    define_method(:"#{channel}_enabled?") do
      self.class.enable_setters? ? instance_variable_get(:"@#{channel}_enabled") : !@textures[channel].nil?
    end
    define_method(:"#{channel}_enabled=") do |value|
      unless self.class.enable_setters?
        raise NoMethodError, "undefined method `#{channel}_enabled=' for #{self.class}"
      end
      next if @drop_pbr_writes
      if value && @textures[channel].nil?
        raise ArgumentError, "the #{channel} texture is not set before enabling #{channel}"
      end

      instance_variable_set(:"@#{channel}_enabled", value ? true : false)
    end
  end

  %i[metallic roughness normal ao].each do |channel|
    define_method(:"#{channel}_texture") { @textures[channel] }
    define_method(:"#{channel}_texture=") do |value|
      next if @drop_pbr_writes
      if channel == :normal && value.to_s.end_with?('_8bit.png')
        raise ArgumentError, 'the image data is not 24 bits per pixels or higher'
      end

      @textures[channel] = value.nil? ? nil : FakeTexture.new(value.to_s)
    end
  end
end

# The import seams: what an importer leaves behind is a test decision, because
# real importers differ (geometry in the root, or only a component definition).
class FakeEdge
  attr_accessor :layer

  def typename
    'Edge'
  end

  def valid?
    true
  end
end

class FakeMeshFace
  attr_accessor :material, :back_material, :layer

  def initialize(material = nil)
    @material = material
    @back_material = nil
  end

  def typename
    'Face'
  end

  def valid?
    true
  end
end

class FakeDefinition
  attr_accessor :name
  attr_reader :entities, :instances

  def initialize(name)
    @name = name
    @entities = FakeGroupEntities.new(self)
    @instances = []
    @group = false
    @image = false
  end

  def group?
    @group
  end

  def image?
    @image
  end

  def mark_group!
    @group = true
  end
end

class FakeComponentInstance
  attr_accessor :name, :material, :layer
  attr_reader :definition, :transformation

  def initialize(definition, transformation)
    @definition = definition
    @transformation = transformation
    @name = ''
    @material = nil
    @layer = FakeLayer.new
    @bounds = FakeBounds.new(1, 2, 3)
    @id = nil
    definition.instances << self
  end

  def persistent_id
    @id ||= FakeIds.next
  end

  def entityID
    persistent_id + 1
  end

  def typename
    'ComponentInstance'
  end

  def valid?
    true
  end

  def hidden?
    false
  end

  def locked?
    false
  end

  def bounds
    @bounds
  end

  def transform!(transformation)
    @bounds = fake_transformed_bounds(@bounds, transformation)
    @transformation = transformation * @transformation
  end
end

class FakeDefinitions
  include Enumerable

  # Seam for DefinitionList#import (SketchUp 2021.1+): nil means no importer
  # for the format, which the real API reports as ArgumentError.
  attr_accessor :importer
  attr_reader :import_calls

  def initialize
    @values = []
    @importer = nil
    @import_calls = []
  end

  def import(path, options = {})
    raise ArgumentError, 'no suitable importer could be found' unless @importer

    @import_calls << [path, options]
    @importer.call(self, path)
  end

  def each(&block)
    @values.each(&block)
  end

  def length
    @values.length
  end

  def add(name)
    definition = FakeDefinition.new(name)
    @values << definition
    definition
  end
end

class FakeBounds
  attr_accessor :width, :height, :depth
  attr_accessor :ox, :oy, :oz

  def initialize(width = 1, height = 1, depth = 1, ox = 0, oy = 0, oz = 0)
    @width = width
    @height = height
    @depth = depth
    @ox = ox
    @oy = oy
    @oz = oz
  end

  def empty?
    false
  end

  def min
    Geom::Point3d.new(@ox, @oy, @oz)
  end

  def max
    Geom::Point3d.new(@ox + @width, @oy + @height, @oz + @depth)
  end

  def center
    Geom::Point3d.new(@ox + (@width / 2.0), @oy + (@height / 2.0), @oz + (@depth / 2.0))
  end
end

class FakeFace
  attr_reader :pushed

  def initialize(owner, points)
    @owner = owner
    @points = points
    @pushed = nil
    @normal = Struct.new(:z).new(1)
  end

  def normal
    @normal
  end

  def reverse!
    @normal = Struct.new(:z).new(-1)
    nil
  end

  def pushpull(value)
    @pushed = value
    @owner.apply_extents(@points, value)
  end
end

class FakeGroupEntities
  include Enumerable

  attr_reader :face

  def initialize(group)
    @group = group
    @values = []
    @circle_points = []
  end

  def add_face(argument)
    points = argument.is_a?(Array) && argument.first.is_a?(Geom::Point3d) ? argument : @circle_points
    @face = FakeFace.new(@group, points)
  end

  # SketchUp's add_circle produces true arc edges, not straight segments, so the
  # face's bounding box is the full diameter no matter how many segments were
  # requested. Modelling the polygon instead would make the extents read-back
  # fail at low segment counts for a cylinder that is in fact correct.
  def add_circle(center, _axis, radius, _segments)
    @circle_points = [
      Geom::Point3d.new(center.x - radius, center.y - radius, center.z),
      Geom::Point3d.new(center.x + radius, center.y - radius, center.z),
      Geom::Point3d.new(center.x + radius, center.y + radius, center.z),
      Geom::Point3d.new(center.x - radius, center.y + radius, center.z)
    ]
    %i[edge1 edge2 edge3]
  end

  def length
    @values.length
  end

  def each(&block)
    @values.each(&block)
  end

  def to_a
    @values.dup
  end

  def <<(entity)
    @values << entity
    self
  end
end

class FakeLayer
  def name
    'Untagged'
  end
end

class FakeGroup
  attr_accessor :name, :material, :back_material, :layer
  attr_reader :entities

  def initialize(members = [])
    @entities = FakeGroupEntities.new(self)
    members.each { |member| @entities << member }
    @bounds = FakeBounds.new(0, 0, 0)
    @name = ''
    @material = nil
    @back_material = nil
    @layer = FakeLayer.new
    @valid = true
    @id = nil
    @transformation = Geom::Transformation.new
  end

  attr_reader :transformation

  def transform!(transformation)
    @bounds = fake_transformed_bounds(@bounds, transformation)
    @transformation = transformation * @transformation
  end

  # Assigned lazily so a group created outside the model still answers
  # consistently once the model indexes it.
  def persistent_id
    @id ||= FakeIds.next
  end

  def entityID
    persistent_id + 1
  end

  def typename
    'Group'
  end

  def valid?
    @valid
  end

  def invalidate!
    @valid = false
  end

  def hidden?
    false
  end

  def locked?
    false
  end

  def bounds
    @bounds
  end

  # Test seam: make the geometry disagree with what was requested, so the
  # read-back has something real to catch.
  def drift_bounds(width, height, depth)
    @bounds = FakeBounds.new(width, height, depth, @bounds.ox, @bounds.oy, @bounds.oz)
  end

  def translate(vector)
    @bounds = FakeBounds.new(
      @bounds.width, @bounds.height, @bounds.depth,
      @bounds.ox + vector[0], @bounds.oy + vector[1], @bounds.oz + vector[2]
    )
  end

  def apply_extents(points, height)
    xs = points.map(&:x)
    ys = points.map(&:y)
    zs = points.map(&:z)
    @bounds = FakeBounds.new(xs.max - xs.min, ys.max - ys.min, (zs.max + height) - zs.min)
  end
end

module FakeIds
  @next = 100

  def self.next
    @next += 1
  end

  # Reset between tests so a persistent id asserted in one test is not shifted
  # by however many entities earlier tests happened to create.
  def self.reset!
    @next = 100
  end
end

# Enumerable collection with the explicit "make this call fail" seams the
# command layer's own error paths need.
class FakeCollection
  include Enumerable

  def initialize
    @values = []
  end

  def each(&block)
    @values.each(&block)
  end

  def length
    @values.length
  end

  def [](index)
    @values[index]
  end

  def add_existing(item)
    @values << item
    item
  end

  protected

  attr_reader :values
end

class FakeEntities < FakeCollection
  def initialize(model)
    super()
    @model = model
  end

  def add_instance(definition, transformation)
    instance = FakeComponentInstance.new(definition, transformation)
    @model.register(instance)
    @values << instance
    instance
  end

  # Import seam: put an existing entity into the root context, as an importer
  # that drops geometry straight into the model does.
  def add_imported(entity)
    @model.register(entity)
    @values << entity
    entity
  end

  # SketckUp's Entities#add_group accepts either a variadic list or a single
  # array of entities. Flatten so both call shapes produce one member per
  # entity -- without this the member count read-back compares a nested array
  # against a flat one and reports a mismatch that is an artifact of the fake.
  def add_group(*members)
    group = FakeGroup.new(members.flatten)
    @model.register(group)
    @values << group
    group
  end

  def erase_entities(list)
    list.each do |entity|
      @values.delete(entity)
      @model.unregister(entity.persistent_id)
      entity.invalidate! if entity.respond_to?(:invalidate!)
    end
    list
  end

  def transform_entities(transformation, list)
    list.each { |entity| entity.transform!(transformation) }
    list
  end
end

class FakeMaterials < FakeCollection
  attr_accessor :remove_result
  attr_reader :pbr_api

  def initialize
    super
    @remove_result = true
    self.pbr_api = false
  end

  def pbr_api=(value)
    @pbr_api = value
    Sketchup::Material.fake_pbr_host = value
  end

  def add(name)
    material = (@pbr_api ? FakePbrMaterial : Sketchup::Material).new(name)
    @values << material
    material
  end

  def remove(material)
    @values.delete(material) if @remove_result
    @remove_result
  end
end

class FakePages < FakeCollection
  attr_accessor :erase_result

  def initialize
    super
    @erase_result = true
  end

  def add(name)
    page = Sketchup::Page.new(name)
    @values << page
    page
  end

  def erase(page)
    @values.delete(page) if @erase_result
    @erase_result
  end
end

class FakeLayers < FakeCollection
  attr_accessor :remove_result

  def initialize
    super
    @remove_result = true
    @values << Sketchup::Layer.new('Untagged')
  end

  def add(name)
    layer = Sketchup::Layer.new(name)
    @values << layer
    layer
  end

  def remove(layer)
    @values.delete(layer) if @remove_result
    @remove_result
  end
end

class FakeSelection < FakeCollection
  def clear
    @values.clear
  end

  def add(list)
    list.each { |entity| @values << entity unless @values.include?(entity) }
    self
  end
end

class FakeModel
  attr_reader :entities, :materials, :pages, :layers, :selection, :definitions
  attr_reader :commits, :aborts, :import_call, :export_call, :import_calls, :close_calls, :tool_calls
  attr_accessor :modified, :import_effect, :import_signature, :import_result

  def modified?
    @modified
  end

  def initialize
    @entities = FakeEntities.new(self)
    @materials = FakeMaterials.new
    @pages = FakePages.new
    @layers = FakeLayers.new
    @selection = FakeSelection.new
    @definitions = FakeDefinitions.new
    @import_calls = []
    @import_effect = nil
    @import_signature = :options
    @import_result = true
    @close_calls = []
    @tool_calls = []
    @commits = 0
    @aborts = 0
    @index = {}
    @path = ''
    @modified = true
  end

  def valid?
    true
  end

  def title
    'Fake Model'
  end

  def name
    'Fake Model'
  end

  def guid
    'fake-guid'
  end

  def path
    @path
  end

  def active_layer
    @layers[0]
  end

  def active_path
    nil
  end

  def bounds
    FakeBounds.new(0, 0, 0)
  end

  def register(entity)
    @index[entity.persistent_id] = entity
    entity
  end

  def unregister(persistent_id)
    @index.delete(persistent_id)
  end

  def find_entity_by_persistent_id(persistent_id)
    @index[persistent_id]
  end

  def start_operation(_name, _disable_ui)
    true
  end

  def commit_operation
    @commits += 1
    true
  end

  def abort_operation
    @aborts += 1
    true
  end

  def save(target = nil)
    destination = target || @path
    return false if destination.to_s.empty?

    File.write(destination, 'fake sketchup model')
    @path = destination
    @modified = false
    true
  end

  def save_copy(target)
    File.write(target, 'fake sketchup model copy')
    true
  end

  # `import_signature = :legacy` models a host whose importer takes the old
  # boolean show-summary argument and rejects an options hash.
  def import(path, options = nil)
    if @import_signature == :legacy && options.is_a?(Hash)
      raise TypeError, 'wrong argument type Hash (expected true or false)'
    end

    @import_call = [path, options]
    @import_calls << [path, options]
    @import_effect&.call(self)
    @import_result
  end

  def select_tool(tool)
    @tool_calls << tool
    nil
  end

  def close(ignore_changes = false)
    @close_calls << ignore_changes
    Sketchup.close_window(self)
    true
  end

  def guid
    @guid ||= "model-#{object_id}"
  end

  def export(path, options = nil)
    @export_call = [path, options]
    File.write(path, 'fake export payload')
    true
  end
end

# UI.start_timer stand-in: timers are recorded, and a test fires them with
# FakeUI.fire_timers! to see what the deferred block does.
unless defined?(UI)
  module UI
    @timers = []

    class << self
      attr_reader :timers

      def start_timer(interval, repeat = false, &block)
        @timers << { interval: interval, repeat: repeat, block: block }
        @timers.length
      end

      def stop_timer(_id)
        nil
      end

      def fire_timers!
        pending = @timers
        @timers = []
        pending.each { |timer| timer[:block].call }
      end

      def reset_timers!
        @timers = []
      end
    end
  end
end
