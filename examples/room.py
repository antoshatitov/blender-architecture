"""Generate a small metric test room from the default scene in background Blender."""
from pathlib import Path
import bpy

if not bpy.app.background or bpy.data.filepath:
    raise RuntimeError("Run in a fresh background session")
target = Path.cwd() / "room.blend"
if target.exists():
    raise FileExistsError(target)
bpy.ops.object.select_all(action="SELECT")
bpy.ops.object.delete()
scene = bpy.context.scene
scene.unit_settings.system = "METRIC"
scene.unit_settings.scale_length = 1.0
for name, center, size in [
    ("West", (-0.1, 1.5, 1.4), (0.2, 3, 2.8)),
    ("East", (4.1, 1.5, 1.4), (0.2, 3, 2.8)),
    ("South", (2, -0.1, 1.4), (4.4, 0.2, 2.8)),
    ("North", (2, 3.1, 1.4), (4.4, 0.2, 2.8)),
]:
    bpy.ops.mesh.primitive_cube_add(size=1, location=center)
    wall = bpy.context.object
    wall.name = name
    wall.dimensions = size
    bpy.ops.object.transform_apply(location=False, rotation=False, scale=True)
bpy.context.preferences.filepaths.file_preview_type = "NONE"
bpy.ops.wm.save_as_mainfile(filepath=str(target))
