# frozen_string_literal: true

require 'sketchup.rb'
require 'extensions.rb'

module MeshyDcc
  module SketchupAdapter
    unless file_loaded?(__FILE__)
      extension = SketchupExtension.new('Meshy DCC', 'meshy_dcc_sketchup/main')
      extension.description = 'Meshy DCC adapter for SketchUp.'
      extension.version = '0.1.0'
      extension.creator = 'Meshy'
      extension.copyright = '2026 Meshy'
      Sketchup.register_extension(extension, true)
      file_loaded(__FILE__)
    end
  end
end
