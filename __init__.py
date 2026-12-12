bl_info = {
    "name": "LODGen",
    "description": "Create static LODs and explicitly rebuild one selected level",
    "author": "F1dg3t, biologed",
    "version": (0, 2, 0),
    "blender": (4, 5, 0),
    "location": "View3D > Sidebar > Create Tab > LODGen",
    "warning": "",
    "doc_url": "https://github.com/biologed/BlenderLODGen",
    "category": "Object",
}

import importlib
from . import generation, rebuild, main

importlib.reload(generation)
importlib.reload(rebuild)
importlib.reload(main)

def register():
    main.register()

def unregister():
    main.unregister()

if __name__ == "__main__":
    register()
