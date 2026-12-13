bl_info = {
    "name": "LODGen",
    "description": "Editable LOD lists, per-level budgets and confirmed rebuilding",
    "author": "F1dg3t, biologed",
    "version": (0, 9, 0),
    "blender": (5, 3, 1),
    "location": "View3D > Sidebar > Create Tab > LODGen",
    "warning": "",
    "doc_url": "https://github.com/biologed/BlenderLODGen",
    "category": "Object",
}

import importlib
from . import budgets, appearance, far, bake, materials, shell, sections, simplify, generation, rebuild, main

importlib.reload(budgets)
importlib.reload(appearance)
importlib.reload(far)
importlib.reload(bake)
importlib.reload(materials)
importlib.reload(shell)
importlib.reload(sections)
importlib.reload(simplify)
importlib.reload(generation)
importlib.reload(rebuild)
importlib.reload(main)

def register():
    main.register()

def unregister():
    main.unregister()

if __name__ == "__main__":
    register()
