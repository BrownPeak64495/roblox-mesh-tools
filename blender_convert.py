"""Mesh Downloader runs this in Blender (hidden, no window) to turn a 3D file into local
Roblox meshes: it opens / imports the file, then sends every mesh to Studio with the
Roblox Mesh Tools add-on - textures, bones and weights included. Nothing is uploaded.

    blender -b --factory-startup --python blender_convert.py -- <file> <port> <add-on folder>
"""
import hashlib
import os
import sys
import traceback

import bpy


def log(msg):
    print("RMT: " + msg, flush=True)


def main():
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else sys.argv[1:]
    path, port, addon_dir = os.path.abspath(argv[0]), int(argv[1]), argv[2]
    sys.path.insert(0, addon_dir)
    ext = os.path.splitext(path)[1].lower()
    name = os.path.basename(path)

    if ext == ".blend":
        bpy.ops.wm.open_mainfile(filepath=path)
    else:
        bpy.ops.wm.read_factory_settings(use_empty=True)

    import mesh_tools_blender as m
    m.register()
    props = bpy.context.scene.roblox_mesh_tools
    props.port = port
    props.live = False
    props.receive = False

    before = set(bpy.data.objects)
    try:
        if ext == ".fbx":
            bpy.ops.import_scene.fbx(filepath=path)
        elif ext in (".glb", ".gltf"):
            bpy.ops.import_scene.gltf(filepath=path)
        elif ext == ".obj":
            if hasattr(bpy.ops.wm, "obj_import"):
                bpy.ops.wm.obj_import(filepath=path)
            else:
                bpy.ops.import_scene.obj(filepath=path)
        elif ext == ".dae":
            bpy.ops.wm.collada_import(filepath=path)
        elif ext == ".stl":
            if hasattr(bpy.ops.wm, "stl_import"):
                bpy.ops.wm.stl_import(filepath=path)
            else:
                bpy.ops.import_mesh.stl(filepath=path)
        elif ext == ".ply":
            bpy.ops.wm.ply_import(filepath=path)
        elif ext != ".blend":
            log("ERROR %s: Blender can't open %s files" % (name, ext))
            return 2
    except Exception as e:
        log("ERROR %s: Blender couldn't open it - %s" % (name, e))
        return 2

    if ext == ".blend":
        objs = [o for o in bpy.context.scene.objects if o.type == "MESH" and not o.hide_get() and not o.hide_render]
    else:
        objs = [o for o in bpy.data.objects if o.type == "MESH" and o not in before]
    # leave out bone display shapes (glTF imports an Icosphere for them) and hidden helpers
    shapes = {pb.custom_shape for a in bpy.data.objects if a.type == "ARMATURE" for pb in a.pose.bones if pb.custom_shape}
    objs = [o for o in objs if o not in shapes and o.name in bpy.context.scene.objects and o.visible_get()]
    if not objs:
        log("ERROR %s: no meshes in it" % name)
        return 3

    # the same file sent again updates the same parts in Studio instead of adding new ones
    for o in objs:
        if ext == ".blend" and o.get(m.KEY_PROP):
            continue                       # already linked to a part in Studio: keep that link
        o[m.KEY_PROP] = hashlib.sha1(("%s|%s" % (path.lower(), o.name)).encode("utf-8")).hexdigest()[:16]
    for o in bpy.data.objects:
        if o.type == "ARMATURE" and not o.get("roblox_rig_key"):
            o["roblox_rig_key"] = hashlib.sha1(("%s|rig|%s" % (path.lower(), o.name)).encode("utf-8")).hexdigest()[:16]

    bones = sum(1 for o in bpy.data.objects if o.type == "ARMATURE")
    log("%s: %d mesh(es)%s - sending to Studio" % (name, len(objs), ", %d armature(s)" % bones if bones else ""))
    m._send_many(objs, props, bpy.context.evaluated_depsgraph_get())
    log("DONE %s: %s" % (name, m._state.get("status", "")))
    return 0


try:
    code = main()
except Exception:
    log("ERROR " + traceback.format_exc().strip().splitlines()[-1])
    code = 1
sys.stdout.flush()
