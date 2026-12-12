bl_info = {
    "name": "LODGen",
    "description": "Create editable static LOD snapshots without overwriting existing work",
    "author": "F1dg3t, biologed",
    "version": (0, 1, 0),
    "blender": (4, 5, 0),
    "location": "View3D > Sidebar > Create Tab > LODGen",
    "warning": "",
    "doc_url": "https://github.com/biologed/BlenderLODGen",
    "category": "Object",
}

import importlib
from . import generation, main

importlib.reload(generation)
importlib.reload(main)

def register():
    main.register()

def unregister():
    main.unregister()

if __name__ == "__main__":
    register()
