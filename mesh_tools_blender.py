bl_info = {
    "name": "Roblox Mesh Tools - Send to Studio",
    "author": "BrownPeak64495",
    "version": (1, 23, 0),
    "blender": (3, 0, 0),
    "location": "3D View > Sidebar (N) > Roblox",
    "description": "Sends meshes (with bones) straight into Roblox Studio as local .mesh files (no upload) through Mesh Downloader",
    "category": "Import-Export",
}

# How it works
#   1. Your object is turned into a Roblox .mesh file right here in Blender.
#      - no armature: version 2.00 (shape + texture coords)
#      - with an armature: version 7.00 with the bones and weights (same layout
#        Roblox's own dynamic head uses)
#   2. It's sent to Mesh Downloader on this PC (http://localhost:47820), which saves it
#      and copies it into Studio's content folder.
#   3. The Mesh Tools plugin in Studio picks it up and makes a real MeshPart using
#      rbxasset://meshtools/<id>.mesh - in the same spot as in Blender - and builds
#      the Bones inside it.
#   Sending the same object again updates the part that's already in Studio.
#   Posing the armature with Live on moves the Bones in Studio (no resend needed).
#   Nothing is uploaded to Roblox.

import hashlib
import json
import os
import struct
import threading
import tempfile
import time
import urllib.error
import urllib.request

import bpy
import numpy as np
from bpy.app.handlers import persistent

KEY_PROP = "roblox_mesh_key"   # stored on each object you send, so resends update the same part
MAX_SUBSET_BONES = 26          # Roblox limit: bones per mesh section
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # never route localhost through a proxy

_state = {
    "status": "Not sent yet",
    "connected": None,
    "dirty": set(),          # objects whose mesh needs resending
    "pose_dirty": set(),     # objects whose pose needs resending
    "last_change": 0.0,
    "busy": False,
    "sent": {},              # object key -> info needed to send poses (bones, centre, scale ...)
}


# ------------------------------------------------------------------ talking to Mesh Downloader
def _url(props, path):
    return "http://localhost:%d%s" % (props.port, path)


def _post(props, path, meta, payload=b""):
    # body = [4-byte length][JSON][raw bytes]
    j = json.dumps(meta, separators=(",", ":")).encode("utf-8")
    body = struct.pack("<I", len(j)) + j + payload
    req = urllib.request.Request(_url(props, path), data=body, method="POST")
    req.add_header("Content-Type", "application/octet-stream")
    try:
        with _opener.open(req, timeout=10) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read().decode("utf-8"))
        except Exception:
            data = {"ok": False, "error": "HTTP %d" % e.code}
    except Exception as e:
        _state["connected"] = False
        raise RuntimeError("Mesh Downloader isn't open (or the Studio link is off). " + str(getattr(e, "reason", e)))
    _state["connected"] = True
    return data


# ------------------------------------------------------------------ axes
def _axis_matrix(props):
    # Blender is Z-up, Roblox is Y-up, and Roblox's own character meshes face -Z.
    #   Face Roblox's front (default): (x, y, z) -> (-x, z, y)   Blender's front (-Y) -> -Z
    #   off (plain FBX export):         (x, y, z) -> (x, z, -y)
    # Both are rotations, so nothing gets mirrored.
    if props.turn_around:
        return np.array([[-1, 0, 0], [0, 0, 1], [0, 1, 0]], dtype=np.float64)
    return np.array([[1, 0, 0], [0, 0, 1], [0, -1, 0]], dtype=np.float64)


def _corner_normals(me):
    n = len(me.loops)
    out = np.empty(n * 3, dtype=np.float32)
    if hasattr(me, "corner_normals"):           # Blender 4.1+
        me.corner_normals.foreach_get("vector", out)
    else:                                       # Blender 3.x - 4.0
        me.calc_normals_split()
        me.loops.foreach_get("normal", out)
    return out.reshape(n, 3)


def find_armature(obj):
    for mod in obj.modifiers:
        if mod.type == "ARMATURE" and mod.object is not None and mod.show_viewport:
            return mod.object
    if obj.parent is not None and obj.parent.type == "ARMATURE" and obj.parent_type == "ARMATURE":
        return obj.parent
    return None


def _bone_order(arm):
    # parents always before their children
    order = []
    def walk(b):
        order.append(b)
        for c in b.children:
            walk(c)
    for b in arm.data.bones:
        if b.parent is None:
            walk(b)
    return order


# ------------------------------------------------------------------ mesh data
def _read_mesh(obj, depsgraph, props, arm, want_tangents=False, mat_index=None, uv_spec=None):
    """Corner-level data in Blender world space (+ per-corner bone weights when skinned,
    + tangents for normal maps)."""
    src = obj.evaluated_get(depsgraph) if props.apply_modifiers else obj
    me = src.to_mesh()
    try:
        me.calc_loop_triangles()
        nt = len(me.loop_triangles)
        if nt == 0:
            raise RuntimeError("'%s' has no faces" % obj.name)
        tri_loops = np.empty(nt * 3, dtype=np.int32)
        me.loop_triangles.foreach_get("loops", tri_loops)
        if mat_index is not None:
            tm = np.empty(nt, dtype=np.int32)
            me.loop_triangles.foreach_get("material_index", tm)
            tri_loops = tri_loops.reshape(-1, 3)[tm == mat_index].ravel()
            if len(tri_loops) == 0:
                raise RuntimeError("'%s' has no faces with material %d" % (obj.name, mat_index))
        loop_verts = np.empty(len(me.loops), dtype=np.int32)
        me.loops.foreach_get("vertex_index", loop_verts)
        co = np.empty(len(me.vertices) * 3, dtype=np.float32)
        me.vertices.foreach_get("co", co)
        co = co.reshape(-1, 3)
        cn = _corner_normals(me)
        # the UV map the picture uses: the one its UV Map node names, else the render one
        # (the camera icon in the UV Maps list) - not just the one selected for editing
        want = (uv_spec or {}).get("name")
        uv_layer = me.uv_layers.get(want) if want else None
        if uv_layer is None:
            uv_layer = next((l for l in me.uv_layers if l.active_render), None) or me.uv_layers.active
        if uv_layer is not None:
            uv = np.empty(len(me.loops) * 2, dtype=np.float32)
            uv_layer.data.foreach_get("uv", uv)
            uv = uv.reshape(-1, 2)
            mp = (uv_spec or {}).get("mapping")
            if mp is not None:
                # bake the Mapping node (scale / move / turn) into the UVs, like Blender shows it
                h = np.hstack([uv.astype(np.float64), np.zeros((len(uv), 1)), np.ones((len(uv), 1))])
                uv = (h @ np.asarray(mp).T)[:, :2].astype(np.float32)
        else:
            uv = np.zeros((len(me.loops), 2), dtype=np.float32)

        tan = None
        if want_tangents and uv_layer is not None:
            try:
                me.calc_tangents(uvmap=uv_layer.name)
                t = np.empty(len(me.loops) * 3, dtype=np.float32)
                me.loops.foreach_get("tangent", t)
                sgn = np.empty(len(me.loops), dtype=np.float32)
                me.loops.foreach_get("bitangent_sign", sgn)
                tan = (t.reshape(-1, 3), sgn)
            except Exception:
                tan = None

        weights = None
        if arm is not None:
            group_names = [g.name for g in obj.vertex_groups]
            weights = [list() for _ in range(len(me.vertices))]
            for v in me.vertices:
                w = weights[v.index]
                for g in v.groups:
                    if g.weight > 0 and g.group < len(group_names):
                        w.append((group_names[g.group], g.weight))
    finally:
        src.to_mesh_clear()

    m = np.array(obj.matrix_world, dtype=np.float64)
    m3 = m[:3, :3]
    corner_v = loop_verts[tri_loops]
    pos = co[corner_v].astype(np.float64) @ m3.T + m[:3, 3]
    try:
        nm = np.linalg.inv(m3).T
    except np.linalg.LinAlgError:
        nm = m3
    nrm = cn[tri_loops].astype(np.float64) @ nm.T
    length = np.linalg.norm(nrm, axis=1, keepdims=True)
    length[length == 0] = 1
    nrm /= length
    tuv = uv[tri_loops].astype(np.float64)
    mirrored = np.linalg.det(m3) < 0
    # tangent (x, y, z) + sign: normal maps need them. Stored like Roblox does: (value + 1) * 127
    tng = np.zeros((len(tri_loops), 4), dtype=np.float64)
    if tan is not None:
        t = tan[0][tri_loops].astype(np.float64) @ m3.T
        ln = np.linalg.norm(t, axis=1, keepdims=True)
        ln[ln == 0] = 1
        tng[:, 0:3] = t / ln
        tng[:, 3] = tan[1][tri_loops] * (-1 if mirrored else 1)
    return pos, nrm, tuv, tng, corner_v, weights, mirrored


def _skin_table(weights, bone_index, fallback):
    """Per Blender vertex: 4 bone indices + 4 weights (0-255, adding up to 255), strongest first."""
    n = len(weights)
    idx = np.zeros((n, 4), dtype=np.int32)
    wts = np.zeros((n, 4), dtype=np.int32)
    over = 0
    for i, w in enumerate(weights):
        w = [(bone_index[name], val) for name, val in w if name in bone_index]
        if not w:
            idx[i, 0], wts[i, 0] = fallback, 255
            continue
        if len(w) > 4:
            over += 1
        w.sort(key=lambda t: -t[1])
        w = w[:4]                                  # Roblox: up to 4 bones per vertex
        total = sum(v for _, v in w)
        q = [int(round(v / total * 255)) for _, v in w]
        q[0] += 255 - sum(q)                       # exact total of 255
        for k, (b, _) in enumerate(w):
            idx[i, k], wts[i, k] = b, q[k]
    return idx, wts, over


def build_mesh(obj, depsgraph, props, normal_map=False, mat_index=None, uv_spec=None):
    """Returns (bytes, info). info: center, size, verts, tris, bones (or None), over4."""
    arm = find_armature(obj) if props.send_bones else None
    if arm is not None:
        # read the mesh in the armature's rest pose (bind pose)
        old = arm.data.pose_position
        arm.data.pose_position = "REST"
        bpy.context.view_layer.update()
        try:
            pos, nrm, tuv, tng, corner_v, weights, mirrored = _read_mesh(obj, bpy.context.evaluated_depsgraph_get(), props, arm, True, mat_index, uv_spec)
        finally:
            arm.data.pose_position = old
            bpy.context.view_layer.update()
        if _is_stiff(obj):
            arm = None                 # it hangs on a Motor6D in Studio: stays a normal, unskinned mesh
    else:
        pos, nrm, tuv, tng, corner_v, weights, mirrored = _read_mesh(obj, depsgraph, props, None, normal_map, mat_index, uv_spec)

    ax = _axis_matrix(props)
    frame = None
    if obj.get("roblox_built") and not obj.get("roblox_from_preview"):
        # a part from Studio: write the mesh in the part's own space, so it keeps its rotation there
        # (and the joints on it stay right) instead of getting it baked into the mesh
        frame = _ortho(ax @ np.array(obj.matrix_world, dtype=np.float64)[:3, :3] @ ax.T)
        ax = frame.T @ ax
    pos = (pos @ ax.T) * props.studs_per_meter
    nrm = nrm @ ax.T
    tng[:, 0:3] = tng[:, 0:3] @ ax.T
    if props.flip_v:
        tuv[:, 1] = 1.0 - tuv[:, 1]

    # columns: 0-2 position, 3-5 normal, 6-7 uv, 8-11 tangent, 12-15 bone ids, 16-19 weights
    cols = [np.round(pos, 5), np.round(nrm, 4), np.round(tuv, 5), np.round(tng, 3)]
    bones = None
    over = 0
    if arm is not None:
        order = _bone_order(arm)
        bone_index = {b.name: i for i, b in enumerate(order)}
        sidx, swts, over = _skin_table(weights, bone_index, 0)
        cols += [sidx[corner_v].astype(np.float64), swts[corner_v].astype(np.float64)]
    rows = np.ascontiguousarray(np.hstack(cols))
    keyed = rows.view(np.dtype((np.void, rows.dtype.itemsize * rows.shape[1]))).ravel()
    _, first, inverse = np.unique(keyed, return_index=True, return_inverse=True)
    verts = rows[first]
    faces = inverse.ravel().reshape(-1, 3).astype(np.int64)

    flip = props.flip_faces != bool(mirrored)       # negative scale turns faces inside out - undo that
    if flip:
        faces = faces[:, [0, 2, 1]]

    lo = verts[:, 0:3].min(axis=0)
    hi = verts[:, 0:3].max(axis=0)
    center = (lo + hi) / 2.0
    verts[:, 0:3] -= center
    info = {"center": [float(c) for c in center], "size": [float(s) for s in (hi - lo)], "over4": over}
    if frame is not None:
        info["frame"] = frame

    if arm is None and not normal_map:
        data = _write_v2(verts, faces)
    elif arm is None:
        data, _, _ = _write_v7(verts, faces, None)     # normal map: needs tangents, which 2.00 can't hold
    else:
        aw = np.array(arm.matrix_world, dtype=np.float64)
        bones = []
        for i, b in enumerate(order):
            head = aw[:3, :3] @ np.array(b.head_local) + aw[:3, 3]
            p = (ax @ head) * props.studs_per_meter - center
            parent = bone_index[b.parent.name] if b.parent else -1
            # the bone's own rotation (Blender's Y axis runs head -> tail), so Studio's Bone
            # UpVector points along the bone like it does in Blender. Bone physics such as
            # SmartBone need this; without it every Bone faces straight up.
            rot = _ortho(ax @ aw[:3, :3] @ _rest_rotation(b))
            rec = {"n": b.name, "p": parent, "x": float(p[0]), "y": float(p[1]), "z": float(p[2]),
                   "r": [round(float(v), 6) for v in rot.reshape(9)]}
            if b.get("roblox_kind"):
                rec["k"] = b["roblox_kind"]
            if b.get("roblox_old_name"):
                rec["o"] = b["roblox_old_name"]
            bones.append(rec)
        data, _, _ = _write_v7(verts, faces, bones)
        info["arm"] = arm.name
        info["bones"] = bones
        info["order"] = [b.name for b in order]
        info["ax"] = ax.tolist()
        info["scale"] = props.studs_per_meter
    info["verts"] = int(len(verts))
    info["tris"] = int(len(faces))
    return data, info


_VDT = np.dtype([("p", "<f4", 3), ("n", "<f4", 3), ("uv", "<f4", 2), ("t", "u1", 4), ("c", "u1", 4)])


def _write_v2(verts, faces):
    # version 2.00: header (12 bytes), vertices (40 bytes: pos, normal, uvw, colour), faces (3 x uint32)
    nv = len(verts)
    vdt = np.dtype([("p", "<f4", 3), ("n", "<f4", 3), ("uv", "<f4", 3), ("c", "u1", 4)])
    va = np.zeros(nv, dtype=vdt)
    va["p"] = verts[:, 0:3]
    va["n"] = verts[:, 3:6]
    va["uv"][:, 0:2] = verts[:, 6:8]
    va["c"] = 255
    header = b"version 2.00\n" + struct.pack("<HBBII", 12, 40, 12, nv, len(faces))
    return header + va.tobytes() + faces.astype("<u4").tobytes()


def _chunk(name, version, payload):
    return name.ljust(8, b"\0") + struct.pack("<II", version, len(payload)) + payload


def _tangent_bytes(t):
    return np.clip(np.round((t + 1.0) * 127.0), 0, 254).astype(np.uint8)


def _write_v7(verts, faces, bones):
    """version 7.00 with COREMESH (uncompressed), LODS and SKINNING (when bones) - tested in
    Studio with Roblox's own dynamic head rebuilt this way."""
    if not bones:
        nv, nf = len(verts), len(faces)
        va = np.zeros(nv, dtype=_VDT)
        va["p"] = verts[:, 0:3]
        va["n"] = verts[:, 3:6]
        va["uv"] = verts[:, 6:8]
        va["t"] = _tangent_bytes(verts[:, 8:12])
        va["c"] = 255
        core = struct.pack("<I", nv) + va.tobytes() + struct.pack("<I", nf) + faces.astype("<u4").tobytes()
        lods = struct.pack("<HBI", 0, 1, 2) + struct.pack("<II", 0, nf)
        return (b"version 7.00\n" + _chunk(b"COREMESH", 1, core) + _chunk(b"LODS", 1, lods)), nv, nf
    skin_idx = verts[:, 12:16].astype(np.int64)
    skin_w = verts[:, 16:20].astype(np.int64)

    # Roblox needs the mesh in sections of at most 26 bones each
    face_bones = []
    for f in faces:
        s = set()
        for v in f:
            for k in range(4):
                if skin_w[v, k] > 0:
                    s.add(int(skin_idx[v, k]))
        face_bones.append(s)
    dominant = np.array([skin_idx[f[0], 0] for f in faces])
    order = np.argsort(dominant, kind="stable")      # faces of the same bone stay together
    groups = []
    cur, cur_set = [], set()
    for fi in order:
        s = face_bones[fi]
        if cur and len(cur_set | s) > MAX_SUBSET_BONES:
            groups.append((cur, cur_set))
            cur, cur_set = [], set()
        cur.append(fi)
        cur_set |= s
    if cur:
        groups.append((cur, cur_set))

    out_v, out_f, out_s, subsets = [], [], [], []
    sub_global = []        # per output vertex: its section's bone list
    vbase = fbase = 0
    for flist, bset in groups:
        blist = sorted(bset)
        local = {b: i for i, b in enumerate(blist)}
        gf = faces[np.array(flist)]
        used, remap = np.unique(gf.ravel(), return_inverse=True)
        out_v.append(verts[used])
        out_f.append(remap.reshape(-1, 3) + vbase)
        si = np.zeros((len(used), 8), dtype=np.uint8)
        for r, v in enumerate(used):
            for k in range(4):
                if skin_w[v, k] > 0:
                    si[r, k] = local[int(skin_idx[v, k])]
                    si[r, 4 + k] = skin_w[v, k]
        out_s.append(si)
        sub_global.extend([blist] * len(used))
        subsets.append((fbase, len(gf), vbase, len(used), blist))
        vbase += len(used)
        fbase += len(gf)
    V = np.vstack(out_v)
    F = np.vstack(out_f).astype("<u4")
    S = np.vstack(out_s)

    nv, nf = len(V), len(F)
    va = np.zeros(nv, dtype=_VDT)
    va["p"] = V[:, 0:3]
    va["n"] = V[:, 3:6]
    va["uv"] = V[:, 6:8]
    va["t"] = _tangent_bytes(V[:, 8:12])
    va["c"] = 255
    core = struct.pack("<I", nv) + va.tobytes() + struct.pack("<I", nf) + F.tobytes()
    lods = struct.pack("<HBI", 0, 1, 2) + struct.pack("<II", 0, nf)

    # "culling" size per bone: Roblox's own files give every bone that moves vertices a
    # non-zero size (and 0 to bones that move nothing). Use a generous one: far enough from
    # the bone to cover every vertex it moves, plus the whole mesh's size.
    bone_verts = {}
    for v in range(nv):
        for k in range(4):
            if S[v, 4 + k] > 0:
                bone_verts.setdefault(int(sub_global[v][S[v, k]]), []).append(v)
    diag = float(np.linalg.norm(V[:, 0:3].max(axis=0) - V[:, 0:3].min(axis=0)))
    names = b""
    bone_bytes = b""
    for bi, b in enumerate(bones):
        off = len(names)
        names += b["n"].encode("utf-8") + b"\0"
        par = b["p"] if b["p"] >= 0 else 0xFFFF
        cull = 0.0
        if bi in bone_verts:
            here = np.array([b["x"], b["y"], b["z"]])
            cull = float(np.linalg.norm(V[bone_verts[bi], 0:3] - here, axis=1).max()) + diag
        r = b.get("r") or (1, 0, 0, 0, 1, 0, 0, 0, 1)   # rows r00..r22, like CFrame.new's numbers
        bone_bytes += struct.pack("<IHHf9f3f", off, par, par, cull,
                                  *r, b["x"], b["y"], b["z"])
    sub_bytes = b""
    for fb, fl, vb, vl, blist in subsets:
        ids = list(blist) + [0xFFFF] * (MAX_SUBSET_BONES - len(blist))
        sub_bytes += struct.pack("<5I26H", fb, fl, vb, vl, len(blist), *ids)
    skinning = (struct.pack("<I", nv) + S.tobytes() + struct.pack("<I", len(bones)) + bone_bytes
                + struct.pack("<I", len(names)) + names + struct.pack("<I", len(subsets)) + sub_bytes)

    data = (b"version 7.00\n" + _chunk(b"COREMESH", 1, core) + _chunk(b"LODS", 1, lods)
            + _chunk(b"SKINNING", 1, skinning))
    return data, nv, nf


# ------------------------------------------------------------------ poses
def _ortho(r):
    u, _, vt = np.linalg.svd(r)
    q = u @ vt
    if np.linalg.det(q) < 0:
        u[:, -1] *= -1
        q = u @ vt
    return q


def pose_transforms(obj, info):
    """Bone.Transform for every bone (as CFrame numbers), so Studio's Bones match Blender's pose."""
    arm = bpy.data.objects.get(info["arm"])
    if arm is None or arm.type != "ARMATURE":
        return None
    ax = np.array(info["ax"])
    s = info["scale"]
    c = np.array(info.get("pose_center") or info["center"])
    A = np.eye(4)
    A[:3, :3] = ax * s
    A[:3, 3] = -c
    Ai = np.linalg.inv(A)
    aw = np.array(arm.matrix_world, dtype=np.float64)
    awi = np.linalg.inv(aw)
    bpos = {b["n"]: np.array([b["x"], b["y"], b["z"]]) for b in info["bones"]}
    brot = {b["n"]: np.array(b.get("r") or (1, 0, 0, 0, 1, 0, 0, 0, 1), dtype=np.float64).reshape(3, 3)
            for b in info["bones"]}
    parent = {b["n"]: (info["bones"][b["p"]]["n"] if b["p"] >= 0 else None) for b in info["bones"]}
    M = {}
    out = {}
    for name in info["order"]:
        pb = arm.pose.bones.get(name)
        if pb is None:
            continue
        rest = np.array(pb.bone.matrix_local, dtype=np.float64)
        mb = aw @ np.array(pb.matrix, dtype=np.float64) @ np.linalg.inv(rest) @ awi
        mr = A @ mb @ Ai                     # the same movement, in Studio's mesh space
        mr[:3, :3] = _ortho(mr[:3, :3])     # Roblox bones can't scale
        M[name] = mr
        par = parent.get(name)
        mp = M.get(par, np.eye(4)) if par else np.eye(4)
        B = np.eye(4)
        B[:3, :3] = brot[name]
        B[:3, 3] = bpos[name]
        t = np.linalg.inv(B) @ np.linalg.inv(mp) @ mr @ B
        r = _ortho(t[:3, :3])
        out[name] = [round(float(v), 5) for v in (t[0, 3], t[1, 3], t[2, 3],
                                                   r[0, 0], r[0, 1], r[0, 2],
                                                   r[1, 0], r[1, 1], r[1, 2],
                                                   r[2, 0], r[2, 1], r[2, 2])]
    return out


def send_pose(obj, props):
    key = obj.get(KEY_PROP)
    info = _state["sent"].get(key) if key else None
    if not info or not info.get("bones"):
        return False
    ok = False
    for pk, pinfo in (info.get("pieces") or [(key, info)]):
        t = pose_transforms(obj, pinfo)
        if t is None:
            continue
        res = _post(props, "/blender/pose", {"key": pk, "t": t})
        ok = ok or bool(res.get("ok"))
    return ok


# ------------------------------------------------------------------ material
def _image_upstream(sock, depth=0):
    """The image feeding this input (through Mix / Hue / Gamma ... nodes too)."""
    if sock is None or not sock.is_linked or depth > 5:
        return None
    node = sock.links[0].from_node
    if node.type == "TEX_IMAGE":
        return node.image
    for inp in node.inputs:
        if inp.type in ("RGBA", "VALUE", "VECTOR"):
            img = _image_upstream(inp, depth + 1)
            if img is not None:
                return img
    return None


def _tex_node_upstream(sock, depth=0):
    if sock is None or not sock.is_linked or depth > 5:
        return None
    node = sock.links[0].from_node
    if node.type == "TEX_IMAGE":
        return node
    for inp in node.inputs:
        if inp.type in ("RGBA", "VALUE", "VECTOR"):
            n = _tex_node_upstream(inp, depth + 1)
            if n is not None:
                return n
    return None


def _texture_uv(tex):
    """How a picture node is placed on the mesh: (UV map name or None = the render one,
    4x4 Mapping-node matrix or None, problem text or None)."""
    if tex is None:
        return None, None, None
    problem = None
    if getattr(tex, "projection", "FLAT") != "FLAT":
        problem = "its picture is projected (%s), not laid out with UVs" % tex.projection.title()
    if getattr(tex.image, "source", "") == "TILED":
        problem = "its picture uses UDIM tiles - Roblox has one 0-1 square"
    sock = tex.inputs.get("Vector")
    uv_name, mat = None, None
    depth = 0
    while sock is not None and sock.is_linked and depth < 6:
        depth += 1
        node = sock.links[0].from_node
        out = sock.links[0].from_socket
        if node.type == "UVMAP":
            uv_name = node.uv_map or None
            break
        if node.type == "TEX_COORD":
            if out.name != "UV":
                problem = "its picture uses %s coordinates, not UVs" % out.name
            break
        if node.type == "MAPPING":
            m = _mapping_matrix(node)
            if m is None:
                problem = "a Mapping node with inputs plugged in"
                break
            mat = m if mat is None else mat @ m
            sock = node.inputs.get("Vector")
            continue
        if node.type == "REROUTE":
            sock = node.inputs[0]
            continue
        problem = "its picture coordinates go through a %s node" % node.bl_label
        break
    return uv_name, mat, problem


def _mapping_matrix(node):
    """A Mapping node as a 4x4 matrix (Point / Texture / Vector types), None if it's driven by links."""
    import mathutils
    vals = {}
    for name in ("Location", "Rotation", "Scale"):
        sk = node.inputs.get(name)
        if sk is not None and sk.is_linked:
            return None
        vals[name] = sk.default_value if sk is not None else None
    loc = mathutils.Vector(vals["Location"]) if vals["Location"] is not None else mathutils.Vector()
    rot = mathutils.Euler(vals["Rotation"]).to_matrix().to_4x4()
    sc = vals["Scale"]
    smat = mathutils.Matrix.Diagonal((sc[0], sc[1], sc[2], 1.0))
    t = node.vector_type
    if t == "POINT":
        m = mathutils.Matrix.Translation(loc) @ rot @ smat
    elif t == "TEXTURE":
        m = (mathutils.Matrix.Translation(loc) @ rot @ smat).inverted_safe()
    else:                      # VECTOR / NORMAL: no moving
        m = rot @ smat
    return np.array(m, dtype=np.float64)


def _constant_colour(sock, depth=0):
    """Linear RGB of a colour input that isn't a picture (plain colour, Gamma, RGB node), else None."""
    if sock is None or depth > 6:
        return None
    if not sock.is_linked:
        v = sock.default_value
        return [float(v[0]), float(v[1]), float(v[2])] if hasattr(v, "__len__") else [float(v)] * 3
    node = sock.links[0].from_node
    if node.type == "GAMMA":
        c = _constant_colour(node.inputs.get("Color"), depth + 1)
        g = node.inputs.get("Gamma")
        if c is None or g is None or g.is_linked:
            return None
        return [max(x, 0.0) ** float(g.default_value) for x in c]
    if node.type == "RGB":
        v = node.outputs[0].default_value
        return [float(v[0]), float(v[1]), float(v[2])]
    if node.type == "REROUTE":
        return _constant_colour(node.inputs[0], depth + 1)
    return None


def _image_rgba(img):
    w, h = img.size
    px = np.empty(w * h * img.channels, dtype=np.float32)
    img.pixels.foreach_get(px)
    px = px.reshape(h, w, img.channels)
    if img.channels == 3:
        px = np.concatenate([px, np.ones((h, w, 1), dtype=np.float32)], axis=2)
    elif img.channels < 3:
        g = px[:, :, :1]
        a = px[:, :, 1:2] if img.channels == 2 else np.ones((h, w, 1), dtype=np.float32)
        px = np.concatenate([g, g, g, a], axis=2)
    return px


def _alpha_picture(mat, base, base_img, alpha_sock, atex):
    """One picture for Roblox: RGB from Base Color (picture or plain colour), A from the picture in Alpha."""
    src = atex.image
    if src.size[0] == 0 or not (src.has_data or src.filepath or src.packed_file):
        return None
    a_px = _image_rgba(src)
    h, w = a_px.shape[:2]
    out_sock = alpha_sock.links[0].from_socket if alpha_sock.links[0].from_node == atex else None
    if out_sock is not None and out_sock.name == "Color":
        # a colour plugged into a number: Blender uses its brightness
        rgb = a_px[:, :, :3]
        lin = np.where(rgb <= 0.04045, rgb / 12.92, ((rgb + 0.055) / 1.055) ** 2.4) if not src.is_float else rgb
        a = lin[:, :, 0] * 0.2126 + lin[:, :, 1] * 0.7152 + lin[:, :, 2] * 0.0722
    else:
        a = a_px[:, :, 3]
    if base_img is not None and base_img.size[0] > 0:
        c_px = _image_rgba(base_img)
        ys = (np.arange(h) * c_px.shape[0] // h)
        xs = (np.arange(w) * c_px.shape[1] // w)
        rgb = c_px[ys][:, xs, :3]
    else:
        c = _constant_colour(base)
        if c is None:
            c = [1.0, 1.0, 1.0]
        rgb = np.empty((h, w, 3), dtype=np.float32)
        rgb[:, :] = [_to_srgb(x) for x in c]          # pictures hold sRGB
    pix = np.concatenate([rgb, a[:, :, None]], axis=2).astype(np.float32)
    name = "Roblox alpha %s" % mat.name
    made = bpy.data.images.get(name)
    if made is None or tuple(made.size) != (w, h):
        if made is not None:
            bpy.data.images.remove(made)
        made = bpy.data.images.new(name, w, h, alpha=True)
    made.pixels.foreach_set(pix.ravel())
    made.update()
    return made


def _overlay_colour(base):
    """sRGB colour if Base Color is Mix(colour, picture, factor = picture alpha), else None."""
    if base is None or not base.is_linked:
        return None
    node = base.links[0].from_node
    if node.type not in ("MIX", "MIX_RGB"):
        return None
    socks = [i for i in node.inputs if i.enabled] if hasattr(node.inputs[0], "enabled") else list(node.inputs)
    fac = next((i for i in socks if i.type == "VALUE" or i.name in ("Fac", "Factor")), None)
    if fac is None or not fac.is_linked:
        return None
    src = fac.links[0]
    if src.from_node.type != "TEX_IMAGE" or src.from_socket.name != "Alpha":
        return None
    cols = [i for i in socks if i.type == "RGBA"]
    plain = next((i for i in cols if not i.is_linked), None)
    if plain is None:
        return None
    return [_to_srgb(c) for c in plain.default_value[:3]]


def _png_from_pixels(img):
    """The image's own pixels as a PNG (no view transform, includes unsaved painting)."""
    import zlib
    w, h = img.size
    if w == 0 or h == 0:
        return None
    px = np.empty(w * h * img.channels, dtype=np.float32)
    img.pixels.foreach_get(px)
    px = px.reshape(h, w, img.channels)
    if img.channels == 3:
        px = np.concatenate([px, np.ones((h, w, 1), dtype=np.float32)], axis=2)
    elif img.channels < 3:
        g = px[:, :, :1]
        a = px[:, :, 1:2] if img.channels == 2 else np.ones((h, w, 1), dtype=np.float32)
        px = np.concatenate([g, g, g, a], axis=2)
    rgb = px[:, :, :3]
    if img.is_float and img.colorspace_settings.name not in ("sRGB", "Non-Color"):
        # float images hold linear colour: store sRGB like a normal picture
        rgb = np.where(rgb <= 0.0031308, rgb * 12.92, 1.055 * np.power(np.clip(rgb, 0, None), 1 / 2.4) - 0.055)
    px = np.concatenate([rgb, px[:, :, 3:4]], axis=2)
    b = (np.clip(px, 0, 1) * 255 + 0.5).astype(np.uint8)[::-1]          # Blender stores rows bottom-up
    raw = b"".join(b"\x00" + row.tobytes() for row in b)

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def _image_bytes(img):
    """(bytes, ext) of a Blender image as PNG/JPG."""
    if img is None:
        return None, None
    if img.is_dirty and img.has_data:
        data = _png_from_pixels(img)            # painted in Blender and not saved yet
        if data:
            return data, ".png"
    if img.packed_file is not None:
        data = bytes(img.packed_file.data)
        if data[:2] == b"\xff\xd8":
            return data, ".jpg"
        if data[:4] == b"\x89PNG":
            return data, ".png"
    path = bpy.path.abspath(img.filepath_raw or img.filepath)
    ext = os.path.splitext(path)[1].lower()
    if img.packed_file is None and ext in (".png", ".jpg", ".jpeg") and os.path.isfile(path):
        with open(path, "rb") as f:
            return f.read(), (".jpg" if ext == ".jpeg" else ext)
    # anything else (generated, .tga, .exr ...) -> its own pixels as a PNG
    if img.size[0] > 0:
        data = _png_from_pixels(img)
        if data:
            return data, ".png"
    if not img.has_data and img.size[0] == 0:
        return None, None
    tmp = os.path.join(tempfile.gettempdir(), "roblox_mesh_tools_tex_%s.png" % hashlib.sha1(img.name.encode()).hexdigest()[:8])
    scene = bpy.context.scene
    fmt = scene.render.image_settings.file_format
    try:
        scene.render.image_settings.file_format = "PNG"
        img.save_render(tmp, scene=scene)
    finally:
        scene.render.image_settings.file_format = fmt
    with open(tmp, "rb") as f:
        return f.read(), ".png"


def _to_srgb(c):
    c = max(0.0, min(1.0, float(c)))
    return c * 12.92 if c <= 0.0031308 else 1.055 * (c ** (1 / 2.4)) - 0.055


def get_material(obj, mat=False):
    """What Roblox can show of the object's first material:
    maps (color / normal / roughness / metalness images), see-through, plain colour, both sides."""
    out = {"maps": {}, "alpha": False, "tint": None, "double": True}
    if mat is False:                 # the object's first material
        mat = None
        for slot in obj.material_slots:
            if slot.material is not None:
                mat = slot.material
                break
    if mat is None:
        return out
    out["double"] = not getattr(mat, "use_backface_culling", False)
    if not mat.use_nodes or not mat.node_tree:
        out["tint"] = [_to_srgb(c) for c in mat.diffuse_color[:3]]
        return out
    nodes = mat.node_tree.nodes
    bsdf = next((n for n in nodes if n.type == "BSDF_PRINCIPLED"), None)
    if bsdf is None:
        img = next((n.image for n in nodes if n.type == "TEX_IMAGE" and n.image), None)
        if img is not None:
            out["maps"]["color"] = img
        return out
    base = bsdf.inputs.get("Base Color")
    img = _image_upstream(base)
    if img is not None:
        out["maps"]["color"] = img
        out["uv"], out["uv_mapping"], out["uv_problem"] = _texture_uv(_tex_node_upstream(base))
        over = _overlay_colour(base)
        if over is not None:
            # picture over a plain colour through its see-through spots (a Roblox Overlay /
            # SpecialMesh look): Studio paints it over the part colour, so the colour stays editable
            out["look"] = "overlay"
            out["color"] = over
    elif base is not None and not base.is_linked:
        out["tint"] = [_to_srgb(c) for c in base.default_value[:3]]
    alpha = bsdf.inputs.get("Alpha")
    if alpha is not None and (alpha.is_linked or alpha.default_value < 0.999):
        out["alpha"] = True
    atex = _tex_node_upstream(alpha) if (alpha is not None and alpha.is_linked) else None
    if atex is not None and atex.image is not None and (img is None or img != atex.image):
        # the see-through comes from a picture in Alpha (like a gradient over a base colour):
        # Roblox takes one picture, so make one - colour from Base Color, see-through from Alpha
        made = _alpha_picture(mat, base, img, alpha, atex)
        if made is not None:
            out["maps"]["color"] = made
            out["tint"] = None
            out["look"] = None
            out["uv"], out["uv_mapping"], out["uv_problem"] = _texture_uv(atex)
    nrm = bsdf.inputs.get("Normal")
    if nrm is not None and nrm.is_linked:
        node = nrm.links[0].from_node
        if node.type == "NORMAL_MAP":
            nimg = _image_upstream(node.inputs.get("Color"))
            if nimg is not None:
                out["maps"]["normal"] = nimg
    for name, kind in (("Roughness", "roughness"), ("Metallic", "metalness")):
        sock = bsdf.inputs.get(name)
        if sock is not None and sock.is_linked and sock.links[0].from_node.type == "TEX_IMAGE":
            out["maps"][kind] = sock.links[0].from_node.image
    return out


# ------------------------------------------------------------------ sending
def _material_pieces(obj, props):
    """{material index: look} when the object's materials need their own parts in Studio
    (a MeshPart holds one picture), else None."""
    if not props.send_texture or len(obj.material_slots) < 2:
        return None
    used = sorted({p.material_index for p in obj.data.polygons})
    if len(used) < 2:
        return None
    looks = {}
    for i in used:
        mat = obj.material_slots[i].material if i < len(obj.material_slots) else None
        looks[i] = get_material(obj, mat)
    def sig(lk):
        img = lk["maps"].get("color")
        return (img.name if img else None, tuple(lk["tint"] or ()), lk.get("look"), lk["alpha"])
    if len({sig(lk) for lk in looks.values()}) < 2:
        return None                           # they all look the same: one part is fine
    return looks


def send_object(obj, props, depsgraph):
    if obj.get("roblox_waiting"):
        del obj["roblox_waiting"]          # sent by hand: from now on it's linked like any other
    key = obj.get(KEY_PROP)
    if not key:
        key = hashlib.sha1(("%s|%f" % (obj.name, time.time())).encode()).hexdigest()[:16]
        obj[KEY_PROP] = key
    pieces = _material_pieces(obj, props)
    if not pieces:
        return _send_piece(obj, props, depsgraph, key, obj.name, None, None)
    # one Studio part per material, each with its own picture
    total = None
    sent = []
    for i, look in pieces.items():
        mat = obj.material_slots[i].material
        pk = key + "%02x" % i
        info = _send_piece(obj, props, depsgraph, pk, "%s (%s)" % (obj.name, mat.name if mat else i), i, look)
        sent.append((pk, info))
        if total is None:
            total = dict(info)
        else:
            total["tris"] += info["tris"]
    for k in ("roblox_sent_id", "roblox_sent_center", "roblox_sent_size", "roblox_sent_matrix"):
        if k in obj:
            del obj[k]                         # Studio has several parts for it: no single one to follow
    skinned = [(pk, inf) for pk, inf in sent if inf.get("bones")]
    if skinned:
        _state["sent"][key] = dict(skinned[0][1], pieces=skinned)
    total["pieces"] = len(sent)
    withtex = sum(1 for _, inf in sent if str(inf.get("texture") or "").startswith("texture "))
    total["texture"] = "%d of them with a texture" % withtex
    return total


def _send_piece(obj, props, depsgraph, key, name, mat_index, look):
    if look is None:
        look = get_material(obj) if props.send_texture else {"maps": {}, "alpha": False, "tint": None, "double": True}
    uv_spec = {"name": look.get("uv"), "mapping": look.get("uv_mapping")}
    if not props.send_texture:
        info_tex = "texture off (Options > Send material)"
    elif "color" not in look["maps"]:
        info_tex = "no texture (no Image Texture plugged into Base Color)"
    else:
        info_tex = None
    data, info = build_mesh(obj, depsgraph, props, normal_map="normal" in look["maps"], mat_index=mat_index, uv_spec=uv_spec)
    if look.get("uv_problem"):
        info["uv_problem"] = look["uv_problem"]

    # pictures: each one is only sent if Mesh Downloader doesn't have it yet
    maps, blobs = [], {}
    for kind, img in look["maps"].items():
        b, ext = _image_bytes(img)
        if not b and kind == "color":
            info_tex = "no texture (its picture file is missing: %s)" % (img.filepath or img.name)
        if b:
            h = hashlib.sha1(b).hexdigest()[:20]
            maps.append({"kind": kind, "hash": h, "ext": ext})
            blobs[h] = (b, ext)

    off = _stored_offset(obj, props)
    info["pose_center"] = list(info["center"])
    if info.get("frame") is not None:
        info["center"] = (info["frame"] @ np.array(info["center"])).tolist()
    info["center"] = [float(c) + float(o) for c, o in zip(info["center"], off)]
    meta = {"key": key, "name": name, "center": info["center"], "size": info["size"],
            "maps": maps, "alpha": look["alpha"], "double": look["double"]}
    if look["tint"] is not None:
        meta["tint"] = look["tint"]
    if info.get("frame") is not None:
        meta["rot"] = [round(float(v), 7) for v in info["frame"].reshape(9)]
    if look.get("look"):
        meta["look"] = look["look"]
        meta["color"] = look["color"]
    if info.get("bones"):
        meta["bones"] = info["bones"]
        arm = bpy.data.objects.get(info.get("arm") or "")
        if arm is not None:
            # meshes on the same armature share one set of bones in Studio
            if not arm.get("roblox_rig_key"):
                arm["roblox_rig_key"] = hashlib.sha1(("%s|%f" % (arm.name, time.time())).encode()).hexdigest()[:16]
            meta["rig"] = arm["roblox_rig_key"]
            meta["rigName"] = arm.name
    res = _post(props, "/blender/mesh", meta, data)
    if res.get("needTextures"):
        for h in res["needTextures"]:
            if h in blobs:
                r2 = _post(props, "/blender/texture", {"hash": h, "ext": blobs[h][1]}, blobs[h][0])
                if not r2.get("ok"):
                    raise RuntimeError("Texture: " + str(r2.get("error")))
        res = _post(props, "/blender/mesh", meta, data)
    if not res.get("ok"):
        raise RuntimeError(str(res.get("error") or "Mesh Downloader said no"))
    info["texture"] = info_tex or ("texture " + str(res.get("texture"))) if res.get("texture") else (info_tex or "texture sent")
    if res.get("id") and mat_index is None:
        target = _move_target(obj)
        obj["roblox_sent_id"] = str(res["id"])
        obj["roblox_sent_center"] = [float(c) for c in info["center"]]
        obj["roblox_sent_size"] = [float(c) for c in info["size"]]
        obj["roblox_sent_rot"] = [float(v) for v in (info["frame"] if info.get("frame") is not None else np.eye(3)).reshape(9)]
        if obj.get("roblox_built"):
            obj["roblox_sig"] = _signature(obj)
        obj["roblox_sent_matrix"] = [float(x) for row in target.matrix_world for x in row]

    if mat_index is not None:
        if info.get("bones"):
            try:
                t = pose_transforms(obj, info)
                if t is not None:
                    _post(props, "/blender/pose", {"key": key, "t": t})
            except Exception:
                pass
        return info
    if info.get("bones"):
        _state["sent"][key] = info
        try:
            send_pose(obj, props)            # show the current pose right away
        except Exception:
            pass
    else:
        _state["sent"].pop(key, None)
    return info


def _send_many(objs, props, depsgraph):
    sent, errors, notes = [], [], []
    for obj in objs:
        try:
            if obj.mode == "EDIT":
                obj.update_from_editmode()
            info = send_object(obj, props, depsgraph)
            extra = ", %d bones" % len(info["bones"]) if info.get("bones") else ""
            if info.get("pieces"):
                extra += ", %d parts (one per material)" % info["pieces"]
            if info.get("texture") and not str(info["texture"]).startswith("texture "):
                extra += ", " + str(info["texture"])
            if info.get("uv_problem"):
                notes.append("%s: %s - it may look different in Studio" % (obj.name, info["uv_problem"]))
            sent.append("%s (%d tris%s)" % (obj.name, info["tris"], extra))
            if info.get("over4"):
                notes.append("%s: %d vertices had more than 4 bones - kept the strongest 4" % (obj.name, info["over4"]))
        except Exception as e:
            errors.append("%s: %s" % (obj.name, e))
    if sent:
        _state["status"] = "Sent " + ", ".join(sent) + time.strftime("  at %H:%M:%S")
    if notes:
        _state["status"] += "  |  " + notes[0]
    if errors:
        _state["status"] = "Problem - " + errors[0]
    return sent, errors


# ------------------------------------------------------------------ live mode
def _linked_objects():
    return [o for o in bpy.data.objects if o.type == "MESH" and o.get(KEY_PROP)]


def _signature(obj):
    """Changes when the object is really edited: shape, UVs, weights, place. Blender also reports
    'changes' for selecting, posing or simply opening a file."""
    me = obj.data
    h = hashlib.sha1()

    def add(coll, attr, n, dtype=np.float32):
        a = np.empty(len(coll) * n, dtype=dtype)
        coll.foreach_get(attr, a)
        h.update(np.round(a, 5).tobytes() if dtype is np.float32 else a.tobytes())
    add(me.vertices, "co", 3)
    add(me.loops, "vertex_index", 1, np.int32)
    add(me.polygons, "material_index", 1, np.int32)
    for l in me.uv_layers:
        add(l.data, "uv", 2)
    names = [g.name for g in obj.vertex_groups]
    h.update(repr([[(names[g.group], round(g.weight, 4)) for g in v.groups if g.group < len(names) and g.weight > 0]
                   for v in me.vertices]).encode())
    h.update((np.round(np.array(obj.matrix_world, dtype=np.float64), 4) + 0.0).tobytes())
    h.update(repr([(m.name, m.type) for m in obj.modifiers]).encode())
    return h.hexdigest()


def _really_edited(obj):
    if obj.mode == "EDIT":
        obj.update_from_editmode()
    return obj.get("roblox_sig") is None or obj["roblox_sig"] != _signature(obj)


def _flush():
    scene = bpy.context.scene
    props = scene.roblox_mesh_tools
    if not props.live:
        _state["dirty"].clear()
        _state["pose_dirty"].clear()
        return None
    # poses: small, so they go out quickly
    if _state["pose_dirty"]:
        names = list(_state["pose_dirty"])
        _state["pose_dirty"].clear()
        _state["busy"] = True
        try:
            for n in names:
                o = bpy.data.objects.get(n)
                if o is not None:
                    try:
                        send_pose(o, props)
                    except Exception as e:
                        _state["status"] = "Problem - %s" % e
        finally:
            _state["busy"] = False
    if not _state["dirty"]:
        return None
    wait = props.live_delay - (time.time() - _state["last_change"])
    if wait > 0.02:
        return min(wait, 0.1) if _state["pose_dirty"] else wait     # still changing - wait until it settles
    names = list(_state["dirty"])
    _state["dirty"].clear()
    objs = [bpy.data.objects.get(n) for n in names]
    objs = [o for o in objs if o is not None and o.type == "MESH" and o.get(KEY_PROP)]
    objs = [o for o in objs if _really_edited(o)]       # never send back what you didn't touch
    if objs:
        _state["busy"] = True
        try:
            _send_many(objs, props, bpy.context.evaluated_depsgraph_get())
        finally:
            _state["busy"] = False
        _redraw()
    return None


@persistent
def _on_depsgraph(scene, depsgraph):
    props = getattr(scene, "roblox_mesh_tools", None)
    if props is None or not props.live or _state["busy"] or time.time() < _state.get("quiet_until", 0):
        return
    mesh_changed = False
    pose_changed = False
    linked = None
    for u in depsgraph.updates:
        idb = u.id
        if isinstance(idb, bpy.types.Object):
            obj = idb.original
            if obj.type == "ARMATURE":
                if linked is None:
                    linked = _linked_objects()
                for o in linked:
                    key = o.get(KEY_PROP)
                    info = _state["sent"].get(key)
                    if info and info.get("arm") == obj.name:
                        _state["pose_dirty"].add(o.name)
                        pose_changed = True
            elif obj.type == "MESH" and obj.get(KEY_PROP) and not obj.get("roblox_waiting"):
                skinned = obj.get(KEY_PROP) in _state["sent"]
                # a skinned mesh's geometry "changes" every time its armature moves - poses
                # handle that, so only resend it when it's moved or really edited
                if u.is_updated_transform or (u.is_updated_geometry and not skinned):
                    _state["dirty"].add(obj.name)
                    mesh_changed = True
        elif isinstance(idb, bpy.types.Mesh):
            me = idb.original
            if linked is None:
                linked = _linked_objects()
            for obj in linked:
                if obj.data == me and not obj.get("roblox_waiting"):
                    _state["dirty"].add(obj.name)
                    mesh_changed = True
    if mesh_changed:
        _state["last_change"] = time.time()
    if (mesh_changed or pose_changed) and not bpy.app.timers.is_registered(_flush):
        first = 0.05 if pose_changed else max(0.1, props.live_delay)
        bpy.app.timers.register(_flush, first_interval=first)


def _redraw():
    try:
        for win in bpy.context.window_manager.windows:
            for area in win.screen.areas:
                if area.type == "VIEW_3D":
                    area.tag_redraw()
    except Exception:
        pass


# ------------------------------------------------------------------ reading .mesh files (Studio -> Blender, Import)


class MeshError(Exception):
    pass


def _v1(data):
    text = data.decode("ascii", "replace").splitlines()
    ver = text[0].strip()
    nf = int(text[1].strip())
    nums = [float(x) for x in __import__("re").findall(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?", " ".join(text[2:]))]
    # every vertex: [px,py,pz][nx,ny,nz][u,v,w]
    arr = np.array(nums[: nf * 3 * 9], dtype=np.float32).reshape(-1, 9)
    pos = arr[:, 0:3] * (0.5 if ver == "version 1.00" else 1.0)
    uv = arr[:, 6:8].copy()
    uv[:, 1] = 1.0 - uv[:, 1]          # 1.0x stores v the other way round
    faces = np.arange(len(arr), dtype=np.uint32).reshape(-1, 3)
    return {"pos": pos, "nrm": arr[:, 3:6], "uv": uv, "faces": faces, "bones": [], "skin_idx": None, "skin_w": None}


def _verts(data, off, nv, stride):
    raw = np.frombuffer(data, dtype=np.uint8, count=nv * stride, offset=off).reshape(nv, stride)
    f = raw[:, 0:36].copy().view("<f4").reshape(nv, 9)
    return f[:, 0:3], f[:, 3:6], f[:, 6:8]


def _bones_names_subsets(data, p, nb, names_size, nsub):
    bones = []
    raw = []
    for i in range(nb):
        ni, par, _lod, _cull = struct.unpack_from("<IHHf", data, p)
        r = np.array(struct.unpack_from("<9f", data, p + 12), dtype=np.float64).reshape(3, 3)
        t = np.array(struct.unpack_from("<3f", data, p + 48), dtype=np.float64)
        raw.append((ni, par, r, t))
        p += 60
    names = data[p:p + names_size]
    p += names_size
    for ni, par, r, t in raw:
        end = names.find(b"\0", ni)
        nm = names[ni:end if end >= 0 else None].decode("utf-8", "replace")
        bones.append({"n": nm, "p": -1 if par == 0xFFFF else par, "pos": t, "rot": r})
    subsets = []
    for i in range(nsub):
        fb, fl, vb, vl, nbi = struct.unpack_from("<5I", data, p)
        ids = struct.unpack_from("<26H", data, p + 20)[:nbi]
        subsets.append((fb, fl, vb, vl, ids))
        p += 72
    return bones, subsets, p


def _global_skin(local, nv, subsets):
    """Subset-local bone numbers -> bone list numbers."""
    idx = np.zeros((nv, 4), dtype=np.int32)
    w = local[:, 4:8].astype(np.float32) / 255.0
    for fb, fl, vb, vl, ids in subsets:
        table = np.array(list(ids) + [0], dtype=np.int32)
        li = local[vb:vb + vl, 0:4].astype(np.int32)
        li = np.where(li < len(ids), li, len(ids))
        idx[vb:vb + vl] = table[li]
    return idx, w


def _v2_to_v5(data, ver, off):
    if ver.startswith("version 2."):
        hs, vs, fs, nv, nf = struct.unpack_from("<HBBII", data, off)
        p = off + hs
        pos, nrm, uv = _verts(data, p, nv, vs)
        p += nv * vs
        faces = np.frombuffer(data, dtype="<u4", count=nf * 3, offset=p).reshape(nf, 3)
        return {"pos": pos, "nrm": nrm, "uv": uv, "faces": faces, "bones": [], "skin_idx": None, "skin_w": None}
    if ver.startswith("version 3."):
        hs, vs, fs, lodsz, nlod, nv, nf = struct.unpack_from("<HBBHHII", data, off)
        p = off + hs
        pos, nrm, uv = _verts(data, p, nv, vs)
        p += nv * vs
        faces = np.frombuffer(data, dtype="<u4", count=nf * 3, offset=p).reshape(nf, 3)
        p += nf * 12
        if nlod >= 2:
            lods = struct.unpack_from("<%dI" % nlod, data, p)
            faces = faces[lods[0]:lods[1]]
        return {"pos": pos, "nrm": nrm, "uv": uv, "faces": faces, "bones": [], "skin_idx": None, "skin_w": None}
    # 4.00 / 4.01 / 5.00
    hs, lodtype, nv, nf, nlod, nb, names_size, nsub, hq, _pad = struct.unpack_from("<HHIIHHIHBB", data, off)
    p = off + hs
    pos, nrm, uv = _verts(data, p, nv, 40)
    p += nv * 40
    local = None
    if nb > 0:
        local = np.frombuffer(data, dtype=np.uint8, count=nv * 8, offset=p).reshape(nv, 8)
        p += nv * 8
    faces = np.frombuffer(data, dtype="<u4", count=nf * 3, offset=p).reshape(nf, 3)
    p += nf * 12
    lods = struct.unpack_from("<%dI" % nlod, data, p) if nlod else ()
    p += nlod * 4
    if len(lods) >= 2:
        faces = faces[lods[0]:lods[1]]
    bones, subsets, p = _bones_names_subsets(data, p, nb, names_size, nsub)
    out = {"pos": pos, "nrm": nrm, "uv": uv, "faces": faces, "bones": bones, "skin_idx": None, "skin_w": None}
    if local is not None:
        out["skin_idx"], out["skin_w"] = _global_skin(local, nv, subsets)
    return out


def _draco(blob):
    """Decode Roblox's Draco-compressed COREMESH (version 2) with the Draco library that
    Blender's own glTF importer ships."""
    import ctypes
    import os
    try:
        import io_scene_gltf2
    except Exception:
        import addon_utils
        addon_utils.enable("io_scene_gltf2", default_set=False)
        import io_scene_gltf2
    folder = os.path.dirname(io_scene_gltf2.__file__)
    for name in ("extern_draco.dll", "libextern_draco.so", "libextern_draco.dylib"):
        path = os.path.join(folder, name)
        if os.path.isfile(path):
            break
    else:
        raise MeshError("this Blender has no Draco decoder (it comes with the glTF add-on)")
    dll = ctypes.cdll.LoadLibrary(path)
    dll.decoderCreate.restype = ctypes.c_void_p
    dll.decoderRelease.argtypes = [ctypes.c_void_p]
    dll.decoderDecode.restype = ctypes.c_bool
    dll.decoderDecode.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
    dll.decoderReadAttribute.restype = ctypes.c_bool
    dll.decoderReadAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_char_p]
    dll.decoderGetVertexCount.restype = ctypes.c_uint32
    dll.decoderGetVertexCount.argtypes = [ctypes.c_void_p]
    dll.decoderGetIndexCount.restype = ctypes.c_uint32
    dll.decoderGetIndexCount.argtypes = [ctypes.c_void_p]
    dll.decoderGetAttributeByteLength.restype = ctypes.c_size_t
    dll.decoderGetAttributeByteLength.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    dll.decoderCopyAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p]
    dll.decoderReadIndices.restype = ctypes.c_bool
    dll.decoderReadIndices.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
    dll.decoderGetIndicesByteLength.restype = ctypes.c_size_t
    dll.decoderGetIndicesByteLength.argtypes = [ctypes.c_void_p]
    dll.decoderCopyIndices.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    dec = dll.decoderCreate()
    try:
        buf = ctypes.create_string_buffer(bytes(blob), len(blob))
        if not dll.decoderDecode(dec, buf, len(blob)):
            raise MeshError("couldn't decode the compressed mesh")
        nv = dll.decoderGetVertexCount(dec)

        def attr(uid, comp, typ, dtype, width):
            if not dll.decoderReadAttribute(dec, uid, comp, typ):
                return None
            n = dll.decoderGetAttributeByteLength(dec, uid)
            out = ctypes.create_string_buffer(n)
            dll.decoderCopyAttribute(dec, uid, out)
            return np.frombuffer(out.raw, dtype=dtype).reshape(nv, width).copy()

        pos = attr(0, 5126, b"VEC3", "<f4", 3)
        nrm = attr(1, 5126, b"VEC3", "<f4", 3)
        uv = attr(2, 5126, b"VEC2", "<f4", 2)
        if not dll.decoderReadIndices(dec, 5125):
            raise MeshError("couldn't decode the mesh's triangles")
        n = dll.decoderGetIndicesByteLength(dec)
        out = ctypes.create_string_buffer(n)
        dll.decoderCopyIndices(dec, out)
        faces = np.frombuffer(out.raw, dtype="<u4").reshape(-1, 3).copy()
    finally:
        dll.decoderRelease(dec)
    if pos is None:
        raise MeshError("compressed mesh has no positions")
    if nrm is None:
        nrm = np.zeros_like(pos)
    if uv is None:
        uv = np.zeros((nv, 2), dtype=np.float32)
    return pos, nrm, uv, faces


def _chunked(data, off):
    chunks = {}
    p = off
    while p + 16 <= len(data):
        name = data[p:p + 8].rstrip(b"\0").decode("ascii", "replace")
        ver, size = struct.unpack_from("<II", data, p + 8)
        chunks[name] = (ver, data[p + 16:p + 16 + size])
        p += 16 + size
    if "COREMESH" not in chunks:
        raise MeshError("no COREMESH chunk")
    ver, core = chunks["COREMESH"]
    if ver == 1:
        nv, = struct.unpack_from("<I", core, 0)
        pos, nrm, uv = _verts(core, 4, nv, 40)
        nf, = struct.unpack_from("<I", core, 4 + nv * 40)
        faces = np.frombuffer(core, dtype="<u4", count=nf * 3, offset=8 + nv * 40).reshape(nf, 3)
    elif ver == 2:
        n, = struct.unpack_from("<I", core, 0)
        pos, nrm, uv, faces = _draco(core[4:4 + n])
    else:
        raise MeshError("unknown COREMESH version %d" % ver)
    if "LODS" in chunks:
        lv, lod = chunks["LODS"]
        try:
            _t, _hq, nl = struct.unpack_from("<HBI", lod, 0)
            offs = struct.unpack_from("<%dI" % nl, lod, 7)
            if nl >= 2 and offs[1] > offs[0]:
                faces = faces[offs[0]:offs[1]]
        except struct.error:
            pass
    out = {"pos": pos, "nrm": nrm, "uv": uv, "faces": faces, "bones": [], "skin_idx": None, "skin_w": None}
    if "SKINNING" in chunks:
        sk = chunks["SKINNING"][1]
        ns, = struct.unpack_from("<I", sk, 0)
        local = np.frombuffer(sk, dtype=np.uint8, count=ns * 8, offset=4).reshape(ns, 8)
        p = 4 + ns * 8
        nb, = struct.unpack_from("<I", sk, p)
        p += 4
        # bones, then the name table size, then names, then subsets
        q = p + nb * 60
        names_size, = struct.unpack_from("<I", sk, q)
        bone_part = sk[p:p + nb * 60] + sk[q + 4:q + 4 + names_size]
        nsub, = struct.unpack_from("<I", sk, q + 4 + names_size)
        tail = sk[q + 8 + names_size:]
        bones, subsets, _ = _bones_names_subsets(bone_part + tail, 0, nb, names_size, nsub)
        out["bones"] = bones
        if ns == len(pos):
            out["skin_idx"], out["skin_w"] = _global_skin(local, ns, subsets)
    return out


def read_mesh(data):
    data = bytes(data)
    nl = data.find(b"\n")
    if nl < 0 or nl > 32 or not data.startswith(b"version "):
        raise MeshError("not a Roblox .mesh file")
    ver = data[:nl].decode("ascii").strip()
    off = nl + 1
    if ver.startswith("version 1."):
        out = _v1(data)
    elif ver[8:9] in "2345":
        out = _v2_to_v5(data, ver, off)
    elif ver[8:9] in "67":
        out = _chunked(data, off)
    else:
        raise MeshError("unsupported " + ver)
    out["version"] = ver
    out["pos"] = np.asarray(out["pos"], dtype=np.float32)
    out["faces"] = np.asarray(out["faces"], dtype=np.uint32)
    # drop triangles that point past the vertex list (damaged files)
    ok = (out["faces"] < len(out["pos"])).all(axis=1)
    out["faces"] = out["faces"][ok]
    return out


def _srgb_to_linear(c):
    c = max(0.0, min(1.0, float(c)))
    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4


def _mix_node(nt):
    """A colour Mix node (newer Blender: ShaderNodeMix, older: ShaderNodeMixRGB) -> (node, fac, a, b, out)."""
    try:
        n = nt.nodes.new("ShaderNodeMix")
        n.data_type = "RGBA"
        a = next(i for i in n.inputs if i.name == "A" and i.type == "RGBA")
        b = next(i for i in n.inputs if i.name == "B" and i.type == "RGBA")
        out = next(o for o in n.outputs if o.name == "Result" and o.type == "RGBA")
        return n, n.inputs[0], a, b, out
    except Exception:
        n = nt.nodes.new("ShaderNodeMixRGB")
        return n, n.inputs[0], n.inputs[1], n.inputs[2], n.outputs[0]


def make_material(name, image, look, color, transparency):
    """Sets up a material the way Roblox draws the part:
    opaque  = TextureID on a MeshPart (see-through spots show the picture's hidden colour)
    overlay = SpecialMesh / SurfaceAppearance Overlay (see-through spots show the part colour)
    alpha   = SurfaceAppearance Transparency (see-through spots are see-through)"""
    mat = bpy.data.materials.new(name)
    mat.use_nodes = True
    nt = mat.node_tree
    bsdf = next(n for n in nt.nodes if n.type == "BSDF_PRINCIPLED")
    col = [_srgb_to_linear(c) for c in (color or (1, 1, 1))] + [1.0]
    mat["roblox_look"] = look
    mat["roblox_color"] = list(color or (1, 1, 1))
    mat["roblox_transparency"] = float(transparency or 0)
    alpha_sock = None
    if image is None:
        bsdf.inputs["Base Color"].default_value = col
    else:
        tex = nt.nodes.new("ShaderNodeTexImage")
        tex.image = image
        tex.location = (-600, 200)
        if look == "overlay":
            mix, fac, a, b, out = _mix_node(nt)
            mix.location = (-300, 250)
            a.default_value = col
            nt.links.new(tex.outputs["Alpha"], fac)
            nt.links.new(tex.outputs["Color"], b)
            nt.links.new(out, bsdf.inputs["Base Color"])
        else:
            nt.links.new(tex.outputs["Color"], bsdf.inputs["Base Color"])
            if look == "alpha":
                alpha_sock = tex.outputs["Alpha"]
    t = float(transparency or 0)
    if alpha_sock is not None and t > 0.001:
        mul = nt.nodes.new("ShaderNodeMath")
        mul.operation = "MULTIPLY"
        mul.inputs[1].default_value = 1.0 - t
        nt.links.new(alpha_sock, mul.inputs[0])
        nt.links.new(mul.outputs[0], bsdf.inputs["Alpha"])
    elif alpha_sock is not None:
        nt.links.new(alpha_sock, bsdf.inputs["Alpha"])
    elif t > 0.001:
        bsdf.inputs["Alpha"].default_value = 1.0 - t
    if alpha_sock is not None or t > 0.001:
        if hasattr(mat, "surface_render_method"):
            mat.surface_render_method = "DITHERED"
        else:
            mat.blend_method = "HASHED"
    mat.use_backface_culling = False
    return mat


def _move_target(obj):
    """What to move when the part moves: the armature for rigged meshes, else the object
    (a part of a whole rig from Studio moves on its own)."""
    if obj.get("roblox_rig_part"):
        return obj
    return obj.parent if (obj.parent is not None and obj.parent.type == "ARMATURE") else obj


def _rbx_matrix(cf, scale=None):
    m = np.eye(4)
    m[:3, :3] = np.array(cf[3:12], dtype=np.float64).reshape(3, 3)
    if scale is not None:
        m[:3, :3] = m[:3, :3] @ np.diag(scale)
    m[:3, 3] = cf[0:3]
    return m


def _offset(props):
    """Studio position (studs) that sits at Blender's (0,0,0) for the object being handled. Every
    object from Studio remembers its own, so it goes back to where it was."""
    cur = _state.get("offset")
    if cur is not None:
        return np.array(cur, dtype=np.float64)
    return np.array(props.studio_offset, dtype=np.float64) if props.studio_offset_set else np.zeros(3)


def _stored_offset(obj, props):
    """The offset an object was placed with: its own, its rig's, or the file's (older add-ons)."""
    for o in (obj, find_armature(obj) if obj is not None and obj.type == "MESH" else None):
        if o is not None and o.get("roblox_offset") is not None:
            return [float(v) for v in o["roblox_offset"]]
    return list(props.studio_offset) if props.studio_offset_set else [0.0, 0.0, 0.0]


def _view_spot():
    """Where the user is looking in the biggest 3D view (what the view turns around), on the floor
    unless they're looking at something far above or below it. Blender metres."""
    best = None
    wm = bpy.context.window_manager
    for win in (wm.windows if wm else []):
        for area in win.screen.areas:
            if area.type == "VIEW_3D":
                r3d = area.spaces.active.region_3d
                size = area.width * area.height
                if r3d is not None and (best is None or size > best[0]):
                    best = (size, r3d)
    if best is None:
        return np.zeros(3)
    spot = np.array(best[1].view_location, dtype=np.float64)
    if abs(spot[2]) <= best[1].view_distance:
        spot[2] = 0.0
    return spot


def _new_offset(ev, props, at):
    """Offset for something new from Studio. One send (batch) shares one, so it stays together."""
    if not props.center_studio:
        return [0.0, 0.0, 0.0]
    batches = _state.setdefault("batches", {})
    batch = ev.get("batch") or "old plugin %d" % int(time.time() / 5)
    if batch not in batches:
        at = ev.get("at") or at
        spot = _axis_matrix(props) @ _view_spot() * props.studs_per_meter
        batches[batch] = [round(float(a) - float(b), 3) for a, b in zip(at, spot)]
        while len(batches) > 20:
            batches.pop(next(iter(batches)))
    return batches[batch]


def _space_matrices(props):
    """k: Roblox world (studs) -> Blender world (metres), including the offset. kl: same without it."""
    ax = _axis_matrix(props)
    kl = np.eye(4)
    kl[:3, :3] = ax.T / props.studs_per_meter
    t = np.eye(4)
    t[:3, 3] = -_offset(props)
    return kl @ t, kl


def _to_blender_space(m, props):
    """A Roblox-space change (4x4, studs) -> the same change in Blender space."""
    k, _ = _space_matrices(props)
    return k @ m @ np.linalg.inv(k)


def _follow_studio(obj, ev, props):
    """The part shows the mesh this object last sent: move / turn / resize the object the same way."""
    import mathutils
    c0 = obj.get("roblox_sent_center")
    s0 = obj.get("roblox_sent_size")
    m0 = obj.get("roblox_sent_matrix")
    if c0 is None or s0 is None or m0 is None or not ev.get("cframe"):
        return
    size = ev.get("size") or list(s0)
    ratio = [float(a) / float(b) if abs(float(b)) > 1e-6 else 1.0 for a, b in zip(size, s0)]
    sent = np.eye(4)
    sent[:3, 3] = list(c0)
    if obj.get("roblox_sent_rot") is not None:
        sent[:3, :3] = np.array(list(obj["roblox_sent_rot"]), dtype=np.float64).reshape(3, 3)
    now = _rbx_matrix(ev["cframe"], ratio)
    delta = _to_blender_space(now @ np.linalg.inv(sent), props)
    new = delta @ np.array(list(m0), dtype=np.float64).reshape(4, 4)
    _move_target(obj).matrix_world = mathutils.Matrix(new.tolist())


def _cframe_matrix(cf, props):
    """Roblox CFrame (x, y, z, R00..R22) -> Blender object matrix (object space = mesh space in metres)."""
    import mathutils
    k, kl = _space_matrices(props)
    return mathutils.Matrix((k @ _rbx_matrix(cf) @ np.linalg.inv(kl)).tolist())


def _nearly_identity(r):
    return np.abs(np.asarray(r) - np.eye(3)).max() < 1e-4


def _place_bone(eb, head, rot, kids, default_len, tidy_tail=None):
    """Head at the Roblox bone's position, pointing the way the Roblox bone points. The tail always
    stops short of the next bone: Roblox bones are parented, not joined, and drawing them end to
    end would look joined. use_connect stays off for the same reason.

    tidy_tail (option "Draw joints through their part"): draw it to there instead. The real rotation
    is then kept in the bone's roblox_rest property and used when sending back."""
    head = np.asarray(head, dtype=np.float64)
    rot = _ortho(np.asarray(rot, dtype=np.float64))
    up = rot[:, 1]
    length = default_len
    if kids:
        length = min(float(np.linalg.norm(k - head)) for k in kids) * 0.5
    length = max(length, 1e-3)
    if tidy_tail is not None and np.linalg.norm(tidy_tail - head) > 1e-3:
        eb.head = head.tolist()
        eb.tail = np.asarray(tidy_tail).tolist()
    else:
        import mathutils
        eb.head = head.tolist()
        eb.tail = (head + up * length).tolist()
        m = mathutils.Matrix(rot.tolist()).to_4x4()
        m.translation = head.tolist()
        eb.matrix = m
        eb.length = length
    eb.use_connect = False
    shown = np.array(eb.matrix, dtype=np.float64)[:3, :3]
    fix = shown.T @ rot
    if not _nearly_identity(fix):
        eb["roblox_rest"] = [float(v) for v in fix.reshape(9)]


def _real_matrix(eb):
    m = np.array(eb.matrix, dtype=np.float64)
    fix = eb.get("roblox_rest")
    if fix is not None:
        m[:3, :3] = m[:3, :3] @ np.array(list(fix), dtype=np.float64).reshape(3, 3)
    return m


def _rest_rotation(bone):
    """Armature-space rotation of a bone as Roblox knows it."""
    r = np.array(bone.matrix_local, dtype=np.float64)[:3, :3]
    fix = bone.get("roblox_rest")
    return r @ np.array(list(fix), dtype=np.float64).reshape(3, 3) if fix is not None else r


def _is_stiff(obj):
    """A part from a Studio rig that hangs on one joint (no weights of its own)."""
    b = obj.get("roblox_stiff")
    if obj.get("roblox_from_preview"):
        return False               # no Motor6D waiting in Studio: goes there skinned to the shared Bones
    return bool(b) and [g.name for g in obj.vertex_groups] == [b]


def _rig_groups(obj, rig, bone, mesh, scale, key, props):
    """Weights of a skinned mesh on a rig from Studio. Bones that only exist inside the mesh (the
    face bones of a dynamic head) are added to the armature, so no weights are lost."""
    ax = _axis_matrix(props)
    s = props.studs_per_meter
    alias = json.loads(rig.get("roblox_alias") or "{}").get(key or "", {})
    names = [alias.get(b["n"], b["n"]) or ("Bone%d" % i) for i, b in enumerate(mesh["bones"])]
    idx, wts = mesh["skin_idx"], mesh["skin_w"]
    weighted = {int(b) for b in np.unique(idx[wts > 0])}
    missing = [i for i in range(len(names)) if i in weighted and names[i] not in rig.data.bones]
    fallback = bone if (bone and bone in rig.data.bones) else (rig.data.bones[0].name if rig.data.bones else None)
    if missing:
        bpy.context.view_layer.update()
        to_rig = np.array(rig.matrix_world.inverted() @ obj.matrix_world, dtype=np.float64)
        heads = {i: to_rig[:3, :3] @ (np.array(mesh["bones"][i]["pos"], dtype=np.float64) * scale @ ax / s) + to_rig[:3, 3]
                 for i in range(len(names))}
        size = max(obj.dimensions) or 1.0
        prev = bpy.context.view_layer.objects.active
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        ebs = rig.data.edit_bones
        for i in sorted(missing, key=lambda i: _depth(mesh["bones"], i)):
            b = mesh["bones"][i]
            eb = ebs.new(names[i])
            kids = [heads[j] for j in missing if mesh["bones"][j]["p"] == i and np.linalg.norm(heads[j] - heads[i]) > 1e-4]
            r = to_rig[:3, :3] @ ax.T @ np.array(b["rot"], dtype=np.float64).reshape(3, 3)
            _place_bone(eb, heads[i], r, kids, size * 0.05)
            j = b["p"]
            while j >= 0 and names[j] not in ebs:
                j = mesh["bones"][j]["p"]
            par = names[j] if j >= 0 else fallback
            if par and par != eb.name and par in ebs:
                eb.parent = ebs[par]
            eb["roblox_kind"] = "mesh"
            names[i] = eb.name
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.objects.active = prev
    _fill_groups(obj, names, idx, wts)
    # vertices with no weight at all ride along with the part
    loose = np.nonzero(wts.sum(axis=1) <= 0)[0]
    if len(loose) and fallback:
        g = obj.vertex_groups.get(fallback) or obj.vertex_groups.new(name=fallback)
        g.add(loose.tolist(), 1.0, "REPLACE")


def _depth(bones, i):
    n = 0
    while bones[i]["p"] >= 0 and n < 1000:
        i = bones[i]["p"]
        n += 1
    return n


def _fill_groups(obj, names, idx, wts):
    v, k = np.nonzero(wts > 0)
    if not len(v):
        return
    bone, w = idx[v, k], np.round(wts[v, k].astype(np.float64), 5)
    for b in np.unique(bone):
        g = obj.vertex_groups.get(names[int(b)]) or obj.vertex_groups.new(name=names[int(b)])
        on = bone == b
        vb, wb = v[on], w[on]
        for val in np.unique(wb):               # vertices with the same weight in one go
            g.add(vb[wb == val].tolist(), float(val), "ADD")


def _attach_to_rig(obj, rig, bone, mesh):
    """A part of a rig from Studio: moves with the rig's bones. Skinned meshes keep their weights
    (by bone name); other parts follow the one bone their part hangs on."""
    groups_made = any(len(g.name) for g in obj.vertex_groups)
    if not groups_made:
        b = bone if (bone and bone in rig.data.bones) else (rig.data.bones[0].name if rig.data.bones else None)
        if b is None:
            return
        g = obj.vertex_groups.new(name=b)
        g.add(list(range(len(obj.data.vertices))), 1.0, "REPLACE")
        obj["roblox_stiff"] = b
    mod = obj.modifiers.new("Armature", "ARMATURE")
    mod.object = rig
    mw = obj.matrix_world.copy()
    obj.parent = rig
    obj.matrix_world = mw
    obj["roblox_rig_part"] = True


def build_object(name, mesh, props, scale=(1, 1, 1), image=None, look="opaque", color=None, transparency=0.0, matrix=None,
                 rig=None, bone=None, key=None):
    """Makes a Blender object from a read .mesh: with its own armature when the mesh has bones,
    or attached to a rig from Studio (rig=armature object)."""
    ax = _axis_matrix(props)
    s = props.studs_per_meter
    sc = np.array(scale, dtype=np.float64)
    pos = mesh["pos"].astype(np.float64) * sc
    nrm = mesh["nrm"].astype(np.float64) / np.where(sc == 0, 1, sc)
    ln = np.linalg.norm(nrm, axis=1, keepdims=True)
    ln[ln == 0] = 1
    nrm /= ln
    vb = pos @ ax / s                     # Roblox mesh space -> Blender object space
    nb = nrm @ ax
    faces = mesh["faces"].astype(np.int64)

    me = bpy.data.meshes.new(name)
    me.from_pydata(vb.tolist(), [], faces.tolist())
    me.update()
    uv = mesh["uv"].astype(np.float64).copy()
    if props.flip_v:
        uv[:, 1] = 1.0 - uv[:, 1]
    uvl = me.uv_layers.new(name="UVMap")
    lv = np.empty(len(me.loops), dtype=np.int32)
    me.loops.foreach_get("vertex_index", lv)
    uvl.data.foreach_set("uv", uv[lv].astype(np.float32).ravel())
    for poly in me.polygons:
        poly.use_smooth = True
    try:
        if hasattr(me, "use_auto_smooth"):
            me.use_auto_smooth = True
        me.normals_split_custom_set_from_vertices(nb.tolist())
    except Exception:
        pass
    obj = bpy.data.objects.new(name, me)
    bpy.context.scene.collection.objects.link(obj)
    if matrix is not None:
        obj.matrix_world = matrix
    if look or image is not None or color is not None:
        me.materials.append(make_material(name, image, look, color, transparency))

    if rig is not None:
        if mesh["bones"] and mesh["skin_idx"] is not None:
            _rig_groups(obj, rig, bone, mesh, sc, key, props)
        _attach_to_rig(obj, rig, bone, mesh)
    elif mesh["bones"]:
        arm_data = bpy.data.armatures.new(name + "_Rig")
        rig = bpy.data.objects.new(name + "_Rig", arm_data)
        bpy.context.scene.collection.objects.link(rig)
        rig.matrix_world = obj.matrix_world.copy()
        prev = bpy.context.view_layer.objects.active
        bpy.context.view_layer.objects.active = rig
        bpy.ops.object.mode_set(mode="EDIT")
        heads = [np.array(b["pos"]) * sc @ ax / s for b in mesh["bones"]]
        size = float(np.linalg.norm(vb.max(axis=0) - vb.min(axis=0))) or 1.0
        made = []
        for i, b in enumerate(mesh["bones"]):
            eb = arm_data.edit_bones.new(b["n"] or ("Bone%d" % i))
            kids = [heads[j] for j, c in enumerate(mesh["bones"]) if c["p"] == i and np.linalg.norm(heads[j] - heads[i]) > 1e-4]
            _place_bone(eb, heads[i], ax.T @ np.array(b["rot"], dtype=np.float64).reshape(3, 3), kids, size * 0.05)
            made.append(eb)
        for i, b in enumerate(mesh["bones"]):
            if 0 <= b["p"] < len(made):
                made[i].parent = made[b["p"]]
        names = [eb.name for eb in made]           # Blender renames duplicates / long names
        bpy.ops.object.mode_set(mode="OBJECT")
        bpy.context.view_layer.objects.active = prev
        if mesh["skin_idx"] is not None:
            _fill_groups(obj, names, mesh["skin_idx"], mesh["skin_w"])
        mod = obj.modifiers.new("Armature", "ARMATURE")
        mod.object = rig
        obj.parent = rig
        obj.matrix_parent_inverse = rig.matrix_world.inverted()
    return obj


# ------------------------------------------------------------------ Studio -> Blender
def _get(props, path, timeout=2.0):
    with _opener.open(_url(props, path), timeout=timeout) as r:
        return r.read()


def _find_linked(key):
    for o in bpy.data.objects:
        if o.get(KEY_PROP) == key and o.type == "MESH":
            return o
    return None


def _remove_object(o):
    rig = o.parent if (o.parent is not None and o.parent.type == "ARMATURE") else None
    bpy.data.objects.remove(o, do_unlink=True)
    if rig is not None and not rig.children and not rig.get("roblox_rig_from_studio"):
        bpy.data.objects.remove(rig, do_unlink=True)


BUILD_FORMAT = 3        # goes up when objects from Studio are built differently: old ones get rebuilt
HEAD_RIM = 0.5


# Where each face of a classic body part sits on the 585 x 559 clothing template (pixels), measured
# from Roblox's own layout: face -> (pixel at the low end, pixel at the high end) across and down.
# Faces are (axis, side) in Studio space; the character looks along -Z.
_LAYOUT = {"torso": (233, 124, 363, 429, 167, 76, 9, 205), "left": (310, 60, 376, 442, 508, 357, 291, 487),
           "right": (219, 60, 21, 87, 153, 357, 291, 487)}


def _limb_uv(area, axis, side, sgn):
    """Template pixel of the corner (sgn = which end of x, y, z) of one face."""
    kind = "torso" if area == "torso" else ("left" if str(area or "left").startswith("left") else "right")
    fx, fw, sx_, bx, px_, top, up, down = _LAYOUT[kind]
    a, b, c = sgn
    if axis == 1:                                       # top / bottom: above / below the front
        x = fx + (fw if a < 0 else 0)
        y = (up + (60 if c < 0 else 0)) if side > 0 else (down + (60 if c > 0 else 0))
        return x, y
    y = top + (0 if b > 0 else 124)
    if axis == 2:
        return (fx + (fw if a < 0 else 0), y) if side < 0 else (bx + (fw if a > 0 else 0), y)
    return (sx_ + (60 if c > 0 else 0), y) if side < 0 else (px_ + (60 if c < 0 else 0), y)


def shape_mesh(shape, size, area=None):
    """A Roblox plain-part shape as mesh arrays in the part's own space (studs)."""
    sx, sy, sz = [float(v) for v in size]
    pos, nrm, faces = [], [], []

    def quad(a, b, c, d, n):
        i = len(pos)
        pos.extend([a, b, c, d])
        nrm.extend([n] * 4)
        faces.extend([[i, i + 1, i + 2], [i, i + 2, i + 3]])

    def tri(a, b, c, n):
        i = len(pos)
        pos.extend([a, b, c])
        nrm.extend([n] * 3)
        faces.append([i, i + 1, i + 2])

    def ring_body(axis, length, radius_a, radius_b, n=24, caps=True):
        # cylinder along axis 0 (X) or 1 (Y)
        def P(t, ang):
            c, s_ = np.cos(ang) * radius_a, np.sin(ang) * radius_b
            return [t, c, s_] if axis == 0 else [c, t, s_]
        h = length / 2
        base = len(pos)
        for k in range(n + 1):
            ang = 2 * np.pi * k / n
            for t in (-h, h):
                pos.append(P(t, ang))
                v = P(0, ang)
                ln = np.linalg.norm(v) or 1
                nrm.append([x / ln for x in v])
        for k in range(n):
            a = base + 2 * k
            if axis == 0:
                faces.extend([[a, a + 2, a + 1], [a + 1, a + 2, a + 3]])
            else:
                faces.extend([[a, a + 1, a + 2], [a + 1, a + 3, a + 2]])
        if caps:
            for t, sgn in ((-h, -1), (h, 1)):
                cn = [sgn, 0, 0] if axis == 0 else [0, sgn, 0]
                c = len(pos)
                pos.append(P(t, 0)[:0] + ([t, 0, 0] if axis == 0 else [0, t, 0]))
                nrm.append(cn)
                for k in range(n + 1):
                    pos.append(P(t, 2 * np.pi * k / n))
                    nrm.append(cn)
                for k in range(n):
                    a, b = c + 1 + k, c + 2 + k
                    flip = (sgn > 0) == (axis == 0)
                    faces.append([c, a, b] if flip else [c, b, a])

    x, y, z = sx / 2, sy / 2, sz / 2
    if shape in ("block", "cornerwedge"):
        quad([x, -y, -z], [x, y, -z], [x, y, z], [x, -y, z], [1, 0, 0])
        quad([-x, -y, z], [-x, y, z], [-x, y, -z], [-x, -y, -z], [-1, 0, 0])
        quad([-x, y, -z], [-x, y, z], [x, y, z], [x, y, -z], [0, 1, 0])
        quad([-x, -y, z], [-x, -y, -z], [x, -y, -z], [x, -y, z], [0, -1, 0])
        quad([-x, -y, z], [x, -y, z], [x, y, z], [-x, y, z], [0, 0, 1])
        quad([x, -y, -z], [-x, -y, -z], [-x, y, -z], [x, y, -z], [0, 0, -1])
    elif shape == "wedge":
        # full bottom and back (+Z); the slope runs from the top of the back down to the front
        sl = np.array([0, sz, sy], dtype=np.float64)
        sl = (sl / np.linalg.norm(sl)).tolist()
        quad([-x, -y, z], [-x, -y, -z], [x, -y, -z], [x, -y, z], [0, -1, 0])
        quad([-x, -y, z], [x, -y, z], [x, y, z], [-x, y, z], [0, 0, 1])
        quad([x, -y, -z], [-x, -y, -z], [-x, y, z], [x, y, z], sl)
        tri([x, -y, -z], [x, y, z], [x, -y, z], [1, 0, 0])
        tri([-x, -y, z], [-x, y, z], [-x, -y, -z], [-1, 0, 0])
    elif shape == "ball":
        r = min(sx, sy, sz) / 2
        nu, nv = 24, 16
        base = len(pos)
        for i in range(nv + 1):
            th = np.pi * i / nv
            for j in range(nu + 1):
                ph = 2 * np.pi * j / nu
                d = [np.sin(th) * np.cos(ph), np.cos(th), np.sin(th) * np.sin(ph)]
                pos.append([r * c for c in d])
                nrm.append(d)
        for i in range(nv):
            for j in range(nu):
                a = base + i * (nu + 1) + j
                b = a + nu + 1
                faces.extend([[a, a + 1, b], [a + 1, b + 1, b]])
    elif shape == "cylinder":
        ring_body(0, sx, min(sy, sz) / 2, min(sy, sz) / 2)
    elif shape == "limb":
        # classic arm / leg / torso: a box with every edge cut off at 45 degrees
        c = 0.065 * min(sx, sz)
        ext = [x, y, z]
        cor = {}
        for sgn in [(a, b, d) for a in (-1, 1) for b in (-1, 1) for d in (-1, 1)]:
            for ax_ in range(3):               # the corner point lying on the face along axis ax_
                cor[(sgn, ax_)] = [sgn[i] * (ext[i] if i == ax_ else ext[i] - c) for i in range(3)]

        # every point is shaded like the face it lies on, so light blends softly over the bevel -
        # that's how Roblox's own mesh is made
        uvs = []

        def put(keys):
            px = [_limb_uv(area, k[1], k[0][k[1]], k[0]) for k in keys]
            if len({k[1] for k in keys}) > 1:
                # a bevel takes the edge pixels of one of its faces: the faces are apart on the
                # template, and running across the gap would show the skin through
                own = next((k for k in keys if k[1] == 2), None) or next(k for k in keys if k[1] == 0)
                px = [_limb_uv(area, own[1], k[0][own[1]], k[0]) for k in keys]
            i0 = len(pos)
            for k, t in zip(keys, px):
                n = [0.0, 0.0, 0.0]
                n[k[1]] = float(k[0][k[1]])
                pos.append(cor[k])
                nrm.append(n)
                uvs.append([t[0] / 585.0, t[1] / 559.0])
            faces.append([i0, i0 + 1, i0 + 2])
            if len(keys) == 4:
                faces.append([i0, i0 + 2, i0 + 3])

        def sg(vals):
            return tuple(vals[i] for i in range(3))
        for a in range(3):
            u, w = [i for i in range(3) if i != a]
            for sa in (-1, 1):                 # 6 faces
                put([(sg({a: sa, u: q, w: r}), a) for q, r in ((-1, -1), (1, -1), (1, 1), (-1, 1))])
            for su in (-1, 1):                 # 12 edges (running along axis a)
                for sw in (-1, 1):
                    put([(sg({a: -1, u: su, w: sw}), u), (sg({a: 1, u: su, w: sw}), u),
                         (sg({a: 1, u: su, w: sw}), w), (sg({a: -1, u: su, w: sw}), w)])
        for sgn in sorted({k[0] for k in cor}):        # 8 corners
            put([(sgn, i) for i in range(3)])
    elif shape == "head":
        # classic head: round, as wide as the part's smaller side, with rounded rims
        rad, half = min(sx, sz) * 0.48, sy * 0.48
        rim = min(rad, half) * HEAD_RIM
        prof = [(0.0, -half, 0.0, -1.0)]
        for k in range(7):
            t = np.pi / 2 * k / 6
            prof.append((rad - rim + rim * np.sin(t), -half + rim - rim * np.cos(t), np.sin(t), -np.cos(t)))
        prof += [(r_, -h_, nr, -ny) for r_, h_, nr, ny in reversed(prof)]
        seg = 32
        base = len(pos)
        for r_, h_, nr, ny in prof:
            for k in range(seg + 1):
                an = np.pi / 2 + 2 * np.pi * k / seg       # the seam runs down the back
                pos.append([r_ * np.cos(an), h_, r_ * np.sin(an)])
                nrm.append([nr * np.cos(an), ny, nr * np.sin(an)])
        for i in range(len(prof) - 1):
            for k in range(seg):
                a = base + i * (seg + 1) + k
                b = a + seg + 1
                if prof[i][0] > 1e-9:
                    faces.append([a, a + 1, b])
                if prof[i + 1][0] > 1e-9:
                    faces.append([a + 1, b + 1, b])
    pos = np.array(pos, dtype=np.float64)
    nrm = np.array(nrm, dtype=np.float64)
    faces = np.array(faces, dtype=np.int64)
    uv = np.zeros((len(pos), 2))
    if shape == "limb":
        uv = np.array(uvs)
    elif shape == "head":
        # the face picture sits flat on the front half; the back only touches its (clear) border
        r = max(min(sx, sz) * 0.48, 1e-6)
        first = np.arange(len(pos)) % 33 <= 16          # half a turn from the seam, on -X
        uv[:, 0] = np.where(pos[:, 2] < 1e-6, 0.5 - pos[:, 0] / (2 * r), np.where(first, 1.0, 0.0))
        uv[:, 1] = 0.5 - pos[:, 1] / max(sy * 0.96, 1e-6)
    # keep every triangle facing outwards (so Blender's shading matches the normals)
    a, b, c = pos[faces[:, 0]], pos[faces[:, 1]], pos[faces[:, 2]]
    fn = np.cross(b - a, c - a)
    wrong = (fn * (nrm[faces[:, 0]] + nrm[faces[:, 1]] + nrm[faces[:, 2]])).sum(1) < 0
    faces[wrong] = faces[wrong][:, [0, 2, 1]]
    return {"pos": pos, "nrm": nrm, "uv": uv, "faces": faces, "bones": [],
            "skin_idx": None, "skin_w": None}


def _rbx_point(p, props):
    ax = _axis_matrix(props)
    return (np.array(p, dtype=np.float64) - _offset(props)) @ ax / props.studs_per_meter


def build_rig(ev, props):
    """A skeleton from Studio (Motor6D joints + Bones) as an armature. Meshes come later
    (Attach meshes to rig)."""
    key = str(ev.get("key") or "")
    bones = ev.get("bones") or []
    name = str(ev.get("name") or "Roblox rig")
    old = next((o for o in bpy.data.objects if o.type == "ARMATURE" and o.get("roblox_rig_from_studio") == key), None)
    if old is not None:
        arm_data = old.data
        rig = old
    else:
        arm_data = bpy.data.armatures.new(name)
        rig = bpy.data.objects.new(name, arm_data)
        bpy.context.scene.collection.objects.link(rig)
    rig["roblox_rig_from_studio"] = key
    rig["roblox_rig_key"] = key                 # meshes on it share one skeleton in Studio
    plist = ev.get("parts") or []
    at = (0, 0, 0)
    if plist:
        lo = min(float(pp["pcf"][1]) - abs(float(pp["size"][1])) / 2 for pp in plist)
        r0 = bones[0]["pos"] if bones else plist[0]["pcf"][0:3]
        at = (r0[0], lo, r0[2])                  # feet on the ground
    elif bones:
        at = bones[0]["pos"]
    if rig.get("roblox_offset") is not None:
        _state["offset"] = [float(v) for v in rig["roblox_offset"]]      # sent before: stays where it is
    else:
        _state["offset"] = _new_offset(ev, props, at)
        rig["roblox_offset"] = _state["offset"]
    # the armature's origin goes to the character's feet; whatever hangs on it stays put
    kids_at = [(o, o.matrix_world.copy()) for o in rig.children]
    origin = _rbx_point(at, props)
    import mathutils
    rig.matrix_world = mathutils.Matrix.Translation(origin.tolist())
    bpy.context.view_layer.update()
    for o, mw in kids_at:
        o.matrix_world = mw
    alias = {}                                  # part key -> {name in its mesh: name in the rig}
    for b in bones:
        for k in (b.get("hosts") or []):
            alias.setdefault(str(k), {})[str(b.get("o"))] = b["n"]
    rig["roblox_alias"] = json.dumps(alias)
    heads = [_rbx_point(b["pos"], props) - origin for b in bones]
    parts = []
    for pp in plist:
        bi = int(pp.get("b", 0))
        parts.append({"part": str(pp.get("n") or ""),
                      "bone": bones[bi]["n"] if 0 <= bi < len(bones) else bones[0]["n"],
                      "center": _rbx_point(pp["pcf"][0:3], props).tolist(),
                      "size": (np.abs(np.array(pp.get("size") or [1, 1, 1], dtype=np.float64)) / props.studs_per_meter).tolist()})
    if not parts:                               # older plugin: parts came with the bones
        for b in bones:
            if b.get("part") and b.get("pcf"):
                parts.append({"part": b["part"], "bone": b["n"], "center": _rbx_point(b["pcf"][0:3], props).tolist(),
                              "size": (np.abs(np.array(b.get("size") or [1, 1, 1], dtype=np.float64)) / props.studs_per_meter).tolist()})
    rig["roblox_parts"] = json.dumps(parts)
    own = {}                                   # bone -> the part it was made for (its joint's part)
    for b in bones:
        if b.get("part") and b.get("pcf"):
            own[b["n"]] = {"center": _rbx_point(b["pcf"][0:3], props) - origin,
                           "size": float(np.max(np.abs(np.array(b.get("size") or [1, 1, 1], dtype=np.float64)))) / props.studs_per_meter}
    rig["roblox_has_skin_bones"] = any(not b.get("part") for b in bones)

    prev = bpy.context.view_layer.objects.active
    for o in bpy.context.view_layer.objects:
        o.select_set(False)
    bpy.context.view_layer.objects.active = rig
    bpy.ops.object.mode_set(mode="EDIT")
    extra = []                                  # bones from inside meshes: (bone, parent name, place on parent)
    for eb in arm_data.edit_bones:
        if eb.get("roblox_kind") == "mesh" and eb.parent is not None:
            extra.append((eb.name, eb.parent.name, np.linalg.inv(_real_matrix(eb.parent)) @ np.array(eb.matrix), eb.length))
    keep = {e[0] for e in extra}
    for eb in list(arm_data.edit_bones):
        if eb.name not in keep:
            arm_data.edit_bones.remove(eb)
    made = []
    axr = _axis_matrix(props)
    for i, b in enumerate(bones):
        eb = arm_data.edit_bones.new(b["n"] or ("Bone%d" % i))
        head = heads[i]
        kids = [heads[j] for j, c in enumerate(bones) if c["p"] == i and np.linalg.norm(heads[j] - head) > 1e-4]
        rot = axr.T @ np.array(b.get("r") or np.eye(3), dtype=np.float64).reshape(3, 3)
        mine = own.get(b["n"])
        tidy = None
        if mine is not None and np.linalg.norm(mine["center"] - head) > 1e-3:
            tidy = head + 2 * (mine["center"] - head)      # through its own part: shoulder -> elbow, neck -> top of head
        elif mine is not None:
            tidy = head + np.array([0, 0, mine["size"] * 0.5])   # root: joint in the middle of its part
        if props.joints_through_parts:
            _place_bone(eb, head, rot, kids, 0.3 / max(props.studs_per_meter, 1e-6), tidy)
        else:
            _place_bone(eb, head, rot, kids, mine["size"] * 0.3 if mine else 0.3 / max(props.studs_per_meter, 1e-6))
        if mine is not None:
            eb["roblox_kind"] = "joint"
        if b.get("o"):
            eb["roblox_old_name"] = str(b["o"])
        made.append(eb)
    for i, b in enumerate(bones):
        if 0 <= b["p"] < len(made) and b["p"] != i:
            made[i].parent = made[b["p"]]
    left = list(extra)
    while left:
        ready = [e for e in left if e[1] not in {q[0] for q in left}] or left
        for name_, par, rel, ln in ready:
            eb, pb = arm_data.edit_bones.get(name_), arm_data.edit_bones.get(par)
            if eb is not None and pb is not None:
                import mathutils
                eb.parent = pb
                eb.matrix = mathutils.Matrix((_real_matrix(pb) @ rel).tolist())
                eb.length = ln
        left = [e for e in left if e not in ready]
    bpy.ops.object.mode_set(mode="OBJECT")
    rig.show_in_front = True
    bpy.context.view_layer.objects.active = prev if prev is not None else rig
    _state["status"] = "From Studio: rig %s (%d bones)" % (name, len(bones))
    return rig


def apply_studio_event(ev, props):
    try:
        _apply_studio_event(ev, props)
    finally:
        _state["offset"] = None


def _apply_studio_event(ev, props):
    """A part sent from Studio: make it (or update the linked object)."""
    if ev.get("type") == "rig":
        build_rig(ev, props)
        return
    key = str(ev.get("key") or "")
    mesh_id = str(ev.get("meshId") or "")
    if ev.get("shape"):
        mesh_id = "shape:" + str(ev["shape"])
    if not key or not mesh_id:
        return
    obj = _find_linked(key)
    rig = None
    if ev.get("rig"):
        rig = next((o for o in bpy.data.objects if o.type == "ARMATURE" and o.get("roblox_rig_from_studio") == ev["rig"]), None)
    if rig is not None and rig.get("roblox_offset") is not None and not (obj is not None and obj.get("roblox_sent_id")):
        _state["offset"] = [float(v) for v in rig["roblox_offset"]]
    elif obj is not None and (obj.get("roblox_offset") is not None or obj.get("roblox_sent_id") or not ev.get("batch")):
        _state["offset"] = _stored_offset(obj, props)                    # already here: stays in its spot
    else:
        cf = ev.get("cframe") or [0, 0, 0]
        bottom = float(cf[1]) - float((ev.get("size") or [0, 0, 0])[1]) / 2
        _state["offset"] = _new_offset(ev, props, (cf[0], bottom, cf[2]))
    matrix = _cframe_matrix(ev["cframe"], props) if ev.get("cframe") else None
    if obj is not None and mesh_id == str(obj.get("roblox_sent_id") or ""):
        _follow_studio(obj, ev, props)            # Studio shows what this object sent
        _set_colour(obj, ev)
        return
    if obj is not None and obj.get("roblox_sent_id"):
        # Studio shows an older mesh (undo?) - never rebuild over work done in Blender
        _state["status"] = "Studio shows an older mesh for %s - kept yours (send it again to update Studio)" % obj.name
        return
    tex_name = str(ev.get("texture") or ev.get("asset") or "")
    look = str(ev.get("look") or "opaque")
    if ev.get("clothes"):
        tex_name, look = json.dumps(ev["clothes"], sort_keys=True), "overlay"
    color = ev.get("color") or [1, 1, 1]
    transparency = float(ev.get("transparency") or 0)
    scale_key = json.dumps([round(float(x), 4) for x in (ev.get("scale") or ev.get("size") or [])])
    same_mesh = (obj is not None and obj.get("roblox_mesh_id") == mesh_id and obj.get("roblox_scale") == scale_key
                 and obj.get("roblox_built") == BUILD_FORMAT
                 and bool(obj.get("roblox_nobones")) == bool(ev.get("nobones")) and (rig is None or find_armature(obj) == rig)
                 and (not obj.get("roblox_stiff") or obj["roblox_stiff"] == (ev.get("bone") or obj["roblox_stiff"])))
    same_look = obj is not None and obj.get("roblox_look_key") == "%s|%s|%.3f" % (tex_name, look, transparency)
    if same_mesh:
        obj["roblox_offset"] = _state["offset"]
        # only moved / recoloured: no need to rebuild
        target = _move_target(obj)
        if matrix is not None:
            target.matrix_world = matrix
        if not same_look:
            old = [m for m in obj.data.materials if m is not None]
            obj.data.materials.clear()
            for m in old:
                if m.users == 0:
                    bpy.data.materials.remove(m)
            img = _event_image(props, ev)
            obj.data.materials.append(make_material(obj.name, img, look, color, transparency))
        else:
            _set_colour(obj, ev)
            obj["roblox_look_key"] = "%s|%s|%.3f" % (tex_name, look, transparency)
        return
    if ev.get("shape"):
        mesh = shape_mesh(ev["shape"], ev.get("size") or [1, 1, 1], ev.get("area"))
        ev = dict(ev)
        ev.pop("size", None)          # the shape already has its size
    else:
        mesh = read_mesh(_file(props, "/blender/file?kind=mesh&id=" + mesh_id))
    if ev.get("nobones"):
        mesh["bones"], mesh["skin_idx"], mesh["skin_w"] = [], None, None
    if ev.get("centerMesh"):
        mid = (mesh["pos"].max(axis=0) + mesh["pos"].min(axis=0)) / 2.0
        mesh["pos"] = mesh["pos"] - mid
        for b in mesh["bones"]:
            b["pos"] = (np.array(b["pos"], dtype=np.float64) - mid).tolist()
    if ev.get("scale"):
        scale = [float(x) for x in ev["scale"]]
    elif ev.get("size"):
        ext = mesh["pos"].max(axis=0) - mesh["pos"].min(axis=0)
        scale = [float(sz) / float(e) if e > 1e-6 else 1.0 for sz, e in zip(ev["size"], ext)]
    else:
        scale = [1.0, 1.0, 1.0]
    name = str(ev.get("name") or "Roblox mesh")
    if obj is not None:
        name = obj.name
        _remove_object(obj)
    img = _event_image(props, ev)
    new = build_object(name, mesh, props, scale, img, look, color, transparency, matrix, rig=rig, bone=ev.get("bone"), key=key)
    if rig is None and new.parent is not None and matrix is not None:
        new.parent.matrix_world = matrix
        new.matrix_world = matrix
    new[KEY_PROP] = key
    new["roblox_mesh_id"] = mesh_id
    new["roblox_built"] = BUILD_FORMAT
    new["roblox_offset"] = _state["offset"]
    new["roblox_nobones"] = bool(ev.get("nobones"))
    if ev.get("preview"):
        new["roblox_from_preview"] = True  # from the Inserter: Studio has no such part yet, so Live
        new["roblox_waiting"] = True       # leaves it alone until you press Send to Studio
    elif not props.live:
        props.live = True                    # so edits here go back to the linked part
    new["roblox_scale"] = scale_key
    new["roblox_look_key"] = "%s|%s|%.3f" % (tex_name, look, transparency)
    if mesh["bones"] and mesh["skin_idx"] is not None:
        extra = ", weights on %d bones" % len(new.vertex_groups)
    elif rig is not None:
        extra = ", no weights in this mesh - follows the bone %s" % ev.get("bone")
    else:
        extra = ""
    _state["status"] = "From Studio: %s (%d tris%s)" % (name, len(mesh["faces"]), extra)
    print("Roblox Mesh Tools: " + _state["status"])


def _set_colour(obj, ev):
    """Studio changed the colour of a part whose look is picture-over-colour: follow it."""
    if not ev.get("color"):
        return
    for slot in obj.material_slots:
        mat = slot.material
        if mat is None or not mat.use_nodes:
            continue
        bsdf = next((n for n in mat.node_tree.nodes if n.type == "BSDF_PRINCIPLED"), None)
        base = bsdf and bsdf.inputs.get("Base Color")
        if base is None:
            continue
        want = [_srgb_to_linear(c) for c in ev["color"]] + [1.0]
        if not base.is_linked and "roblox_look" in mat:
            # plain colour, no picture (only materials made from Studio parts)
            if any(abs(a - b) > 1e-4 for a, b in zip(base.default_value, want)):
                base.default_value = want
            return
        if _overlay_colour(base) is None:
            continue
        node = base.links[0].from_node
        socks = [i for i in node.inputs if i.enabled] if hasattr(node.inputs[0], "enabled") else list(node.inputs)
        plain = next(i for i in socks if i.type == "RGBA" and not i.is_linked)
        if any(abs(a - b) > 1e-4 for a, b in zip(plain.default_value, want)):
            plain.default_value = want
        return


_R15_AREA = {"torso": ("R15CompositTorsoBase", 388, 272), "left_arm": ("R15CompositLeftArmBase", 264, 284),
             "right_arm": ("R15CompositRightArmBase", 264, 284)}


def _over(under, top):
    """top painted over under (both straight-alpha RGBA arrays of one size)."""
    a, b = top[:, :, 3:4], under[:, :, 3:4]
    out = a + b * (1 - a)
    rgb = (top[:, :, :3] * a + under[:, :, :3] * b * (1 - a)) / np.maximum(out, 1e-6)
    return np.concatenate([rgb, out], axis=2)


def _sample(px, u, v):
    """Smoothly read a top-down RGBA array at u, v (0-1), without colour bleeding from clear spots."""
    h, w = px.shape[:2]
    x, y = np.clip(u * w - 0.5, 0, w - 1), np.clip(v * h - 0.5, 0, h - 1)
    x0, y0 = np.floor(x).astype(int), np.floor(y).astype(int)
    x1, y1 = np.minimum(x0 + 1, w - 1), np.minimum(y0 + 1, h - 1)
    fx, fy = (x - x0)[:, None], (y - y0)[:, None]
    pm = np.concatenate([px[:, :, :3] * px[:, :, 3:4], px[:, :, 3:4]], axis=2)
    r = (pm[y0, x0] * (1 - fx) + pm[y0, x1] * fx) * (1 - fy) + (pm[y1, x0] * (1 - fx) + pm[y1, x1] * fx) * fy
    r[:, :3] /= np.maximum(r[:, 3:4], 1e-6)
    return r


def _project(guide, tpl, w, h, scale):
    """Lays a clothing template out the way a body's own UVs expect it, with Roblox's layout mesh
    (positions = place on the body picture, UVs = place on the template)."""
    out = np.zeros((h * scale, w * scale, 4))
    P = np.round(guide["pos"][:, :2].astype(np.float64))
    P[:, 1] = h - P[:, 1]
    P *= scale
    for f in guide["faces"]:
        a, b, c = P[f]
        d = (b[0] - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (b[1] - a[1])
        if abs(d) < 1e-9:
            continue
        x0, x1 = int(max(np.floor(min(a[0], b[0], c[0])), 0)), int(min(np.ceil(max(a[0], b[0], c[0])), w * scale))
        y0, y1 = int(max(np.floor(min(a[1], b[1], c[1])), 0)), int(min(np.ceil(max(a[1], b[1], c[1])), h * scale))
        if x1 <= x0 or y1 <= y0:
            continue
        X, Y = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
        s_ = ((X - a[0]) * (c[1] - a[1]) - (c[0] - a[0]) * (Y - a[1])) / d
        t_ = ((b[0] - a[0]) * (Y - a[1]) - (X - a[0]) * (b[1] - a[1])) / d
        on = (s_ > -1e-6) & (t_ > -1e-6) & (s_ + t_ < 1 + 1e-6)
        if on.any():
            s1, t1 = s_[on][:, None], t_[on][:, None]
            uv = guide["uv"][f[0]] * (1 - s1 - t1) + guide["uv"][f[1]] * s1 + guide["uv"][f[2]] * t1
            out[y0:y1, x0:x1][on] = _sample(tpl, uv[:, 0], uv[:, 1])
    return out


def _clothes_image(props, cl):
    """One picture for a body part: pants, shirt and T-shirt on top of each other, see-through where
    the skin shows. None if nothing could be loaded."""
    layout, area = str(cl.get("layout")), str(cl.get("area"))
    names = [str(cl.get(k) or "") for k in ("pants", "shirt", "graphic")]
    spot = "all" if layout == "template" and area != "torso" else area
    name = "Roblox clothes %s %s %s" % (layout, spot, hashlib.sha1("|".join(names).encode()).hexdigest()[:8])
    if layout == "template" and area != "torso":
        name += " legs" if "leg" in area else " arms"
    img = bpy.data.images.get(name)
    if img is not None:
        return img
    px = {}
    for k, n in zip(("pants", "shirt", "graphic"), names):
        src = _studio_image(props, n) if n else None
        if src is not None and src.size[0] > 0:
            px[k] = _image_rgba(src)[::-1].astype(np.float64)
    if "graphic" in px:                                # a T-shirt is a square on the front of the torso
        base = px.get("shirt")
        if base is None:
            base = np.zeros((559, 585, 4))
        h, w = base.shape[:2]
        x0, x1, y0, y1 = int(231 / 585 * w), int(359 / 585 * w), int(74 / 559 * h), int(202 / 559 * h)
        X, Y = np.meshgrid((np.arange(x1 - x0) + 0.5) / (x1 - x0), (np.arange(y1 - y0) + 0.5) / (y1 - y0))
        base = base.copy()
        base[y0:y1, x0:x1] = _over(base[y0:y1, x0:x1], _sample(px["graphic"], X.ravel(), Y.ravel()).reshape(y1 - y0, x1 - x0, 4))
        px["shirt"] = base
    layers = [px[k] for k in ("pants", "shirt") if k in px]
    if not layers:
        return None

    def guide(n):
        return read_mesh(_file(props, "/blender/file?kind=asset&name=avatar/compositing/%s.mesh" % n))
    if layout == "r15":
        g, w, h = _R15_AREA[area.replace("leg", "arm")]
        g = guide(g)
        layers = [_project(g, t, w, h, 2) for t in layers]
    elif layout == "r6":
        layers = [_project(guide("CompositPantsTemplate" if k == "pants" else "CompositShirtTemplate"), px[k], 1024, 512, 1)
                  for k in ("pants", "shirt") if k in px]
    out = layers[0]
    for t in layers[1:]:
        if t.shape != out.shape:
            h, w = out.shape[:2]
            X, Y = np.meshgrid((np.arange(w) + 0.5) / w, (np.arange(h) + 0.5) / h)
            t = _sample(t, X.ravel(), Y.ravel()).reshape(h, w, 4)
        out = _over(out, t)
    h, w = out.shape[:2]
    img = bpy.data.images.new(name, w, h, alpha=True)
    img.pixels.foreach_set(out[::-1].astype(np.float32).ravel())
    img.update()
    img.pack()
    return img


def _event_image(props, ev):
    if ev.get("clothes"):
        img = _clothes_image(props, ev["clothes"])
        if img is not None:
            return img
    if ev.get("asset"):
        try:
            return _studio_image(props, "asset:" + str(ev["asset"]))
        except Exception:
            return None                                # this Studio doesn't have that picture
    return _studio_image(props, str(ev.get("texture") or ""))


def _studio_image(props, tex_name):
    if not tex_name:
        return None
    existing = bpy.data.images.get("Roblox " + tex_name)
    if existing is not None:
        return existing
    if tex_name.startswith("asset:"):
        data = _file(props, "/blender/file?kind=asset&name=" + tex_name[6:])
        tex_file = tex_name.split("/")[-1]
    else:
        data = _file(props, "/blender/file?kind=tex&name=" + tex_name)
        tex_file = tex_name
    path = os.path.join(tempfile.gettempdir(), "roblox_mesh_tools_in_" + tex_file)
    with open(path, "wb") as f:
        f.write(data)
    img = bpy.data.images.load(path)
    img.name = "Roblox " + tex_name
    img.pack()
    return img


def _self_update(props):
    """Mesh Downloader keeps the newest add-on; when it's newer than this one, swap and reload."""
    import re
    try:
        data = _get(props, "/blender/addon", 2.0)
    except Exception:
        return
    m = re.search(rb'"version":\s*\((\d+),\s*(\d+),\s*(\d+)\)', data)
    if not m:
        return
    new = tuple(int(x) for x in m.groups())
    if new <= tuple(bl_info["version"]):
        return
    path = os.path.abspath(__file__)
    try:
        compile(data, path, "exec")                       # never install a broken file
        with open(path + ".new", "wb") as f:
            f.write(data)
        os.replace(path + ".new", path)
        try:
            import importlib.util
            os.remove(importlib.util.cache_from_source(path))   # a same-size file in the same second would load the old copy
        except Exception:
            pass
    except Exception as e:
        _state["status"] = "Couldn't update the add-on: %s" % e
        return
    name = __name__
    _state["status"] = "Add-on updated to %d.%d.%d" % new

    def _reload():
        try:
            bpy.ops.preferences.addon_disable(module=name)
            bpy.ops.preferences.addon_enable(module=name)
        except Exception as e:
            print("Roblox Mesh Tools: reload after update failed - restart Blender (%s)" % e)
        return None
    bpy.app.timers.register(_reload, first_interval=0.2)


class _Net:
    """Talks to Mesh Downloader in the background, so Blender never waits for it. No bpy in here."""
    def __init__(self):
        self.port = 47820
        self.on = False
        self.stop = False
        self.ok = False
        self.lock = threading.Lock()
        self.events = []
        self.files = {}
        self.thread = None

    def fetch(self, path):
        with self.lock:
            if path in self.files:
                return self.files[path]
        data = _get(self, path, 15)
        with self.lock:
            self.files[path] = data
            while len(self.files) > 200:
                self.files.pop(next(iter(self.files)))
        return data

    def paths(self, ev):
        out = []
        if ev.get("meshId"):
            out.append("/blender/file?kind=mesh&id=" + str(ev["meshId"]))
        if ev.get("texture"):
            out.append("/blender/file?kind=tex&name=" + str(ev["texture"]))
        return out

    def run(self):
        last = 0.0
        while not self.stop:
            if not self.on:
                time.sleep(0.5)
                continue
            try:
                got = json.loads(_get(self, "/blender/incoming", 5).decode("utf-8")).get("events") or []
                self.ok = True
            except Exception:
                self.ok = False
                time.sleep(2.0)
                continue
            for ev in got:
                last = time.time()
                for path in self.paths(ev):
                    try:
                        self.fetch(path)
                    except Exception:
                        pass                    # reported when the part is built
                with self.lock:
                    self.events.append(ev)
            time.sleep(0.1 if time.time() - last < 10 else 0.4)


_net = _Net()


def _file(props, path):
    if _net.thread is not None and _net.port == props.port:
        return _net.fetch(path)
    return _get(props, path, 10)


def _poll_studio():
    try:
        props = bpy.context.scene.roblox_mesh_tools
    except Exception:
        return 1.0
    _net.port, _net.on = props.port, props.receive
    if not props.receive:
        return 1.0
    if _net.thread is None or not _net.thread.is_alive():
        _net.stop = False
        _net.thread = threading.Thread(target=_net.run, daemon=True)
        _net.thread.start()
    if _net.ok and time.time() - _state.get("update_check", 0) > 60 and time.time() - _state.get("last_in", 0) > 30:
        _state["update_check"] = time.time()
        _self_update(props)
    if bpy.context.mode != "OBJECT" and _net.events:
        return 0.3                              # in the middle of editing: wait until you're done
    with _net.lock:
        events, _net.events = _net.events, []
    if events:
        _apply_events(events, props)
    return 0.1


def _apply_events(events, props):
    _state["last_in"] = time.time()
    _state["busy"] = True
    _state["quiet_until"] = time.time() + 1.5   # our own changes aren't edits to send back
    touched = set()
    try:
        for ev in events:
            try:
                apply_studio_event(ev, props)
                touched.add(str(ev.get("key") or ""))
            except Exception as e:
                _state["status"] = "Problem with %s from Studio - %s" % (ev.get("name"), e)
        bpy.context.view_layer.update()
        for o in _linked_objects():
            if o.get("roblox_built") and o.get(KEY_PROP) in touched:
                o["roblox_sig"] = _signature(o)
    finally:
        _state["busy"] = False
        _state["quiet_until"] = time.time() + 1.5
    _redraw()


def _norm_name(n):
    import re
    n = re.sub(r"\.\d{3}$", "", n.lower())
    n = re.sub(r"(_?mesh|_?part|_?geo|_?obj)$", "", n)
    return re.sub(r"[^a-z0-9]", "", n)


def _fit_similarity(src, dst):
    """Scale, rotation, move that best put src points on dst (Umeyama). -> 4x4, rms error"""
    src = np.asarray(src, dtype=np.float64)
    dst = np.asarray(dst, dtype=np.float64)
    ms, md = src.mean(0), dst.mean(0)
    a, b = src - ms, dst - md
    cov = b.T @ a / len(src)
    u, d, vt = np.linalg.svd(cov)
    sgn = np.eye(3)
    if np.linalg.det(u) * np.linalg.det(vt) < 0:
        sgn[2, 2] = -1
    r = u @ sgn @ vt
    var = (a ** 2).sum() / len(src)
    scale = float(np.trace(np.diag(d) @ sgn) / var) if var > 1e-12 else 1.0
    t = md - scale * r @ ms
    m = np.eye(4)
    m[:3, :3] = scale * r
    m[:3, 3] = t
    fitted = (scale * (r @ src.T)).T + t
    return m, float(np.sqrt(((fitted - dst) ** 2).sum(1).mean()))


def _world_center(o):
    import mathutils
    pts = [o.matrix_world @ mathutils.Vector(c) for c in o.bound_box]
    lo = np.min([p[:] for p in pts], axis=0)
    hi = np.max([p[:] for p in pts], axis=0)
    return (lo + hi) / 2.0


class RMT_OT_attach(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.attach"
    bl_label = "Attach meshes to rig"
    bl_description = ("Put the selected meshes on the active armature: lines them up with the rig's parts "
                      "(by name), then binds each piece to its bone, or bends it smoothly")
    bl_options = {"REGISTER", "UNDO"}
    mode: bpy.props.EnumProperty(
        name="How", default="AUTO",
        items=[("AUTO", "Automatic", "Pieces named like a part follow that bone; the rest bend smoothly if the rig has Bones, else follow the nearest part"),
               ("STIFF", "Stiff pieces", "Each piece follows one bone (blocky R15-style parts)"),
               ("SMOOTH", "Smooth", "Blender's automatic weights (one body that bends)")])
    line_up: bpy.props.BoolProperty(name="Line up with the rig", default=True,
                                    description="Move / turn / scale the meshes so the pieces sit on the rig's parts (needs 3+ pieces named like parts)")

    @classmethod
    def poll(cls, context):
        a = context.active_object
        return a is not None and a.type == "ARMATURE" and any(o.type == "MESH" for o in context.selected_objects)

    def execute(self, context):
        import mathutils
        rig = context.active_object
        meshes = [o for o in context.selected_objects if o.type == "MESH"]
        raw = json.loads(rig.get("roblox_parts") or "[]")
        if isinstance(raw, dict):                  # made by 6.6
            raw = [dict(v, bone=k) for k, v in raw.items()]
        parts = [p for p in raw if p.get("bone") in rig.data.bones]
        by_norm = {}
        for i, pinfo in enumerate(parts):
            by_norm.setdefault(_norm_name(pinfo["part"]), []).append(i)
        match = {}                                 # mesh -> index in parts (unique names only)
        for o in meshes:
            for nm in (o.name, o.data.name):
                hit = by_norm.get(_norm_name(nm or ""))
                if hit and len(hit) == 1:
                    match[o] = hit[0]
                    break

        note = ""
        pairs = list(match.items())
        if self.line_up and len(pairs) >= 3:
            dst = [parts[i]["center"] for _, i in pairs]
            m, err = _fit_similarity([_world_center(o) for o, _ in pairs], dst)
            size = max(np.linalg.norm(np.array(d) - np.array(dst[0])) for d in dst) or 1.0
            mm = mathutils.Matrix(m.tolist())
            for o in meshes:
                if o.parent is None or o.parent not in meshes:
                    o.matrix_world = mm @ o.matrix_world
            note = " | lined up (%d pieces, off by %.0f%%)" % (len(pairs), 100 * err / size)
            if err / size > 0.15:
                note += " - check it, the names may not match the parts"
        elif self.line_up:
            note = " | not lined up (needs 3+ pieces named like the rig's parts)"

        smooth_rig = bool(rig.get("roblox_has_skin_bones"))
        stiff_n = smooth_n = 0
        for o in meshes:
            for md in [md for md in o.modifiers if md.type == "ARMATURE"]:
                o.modifiers.remove(md)
            hit = match.get(o)
            bone = parts[hit]["bone"] if hit is not None else None
            mode = self.mode
            if mode == "AUTO":
                mode = "STIFF" if (bone or not smooth_rig) else "SMOOTH"
            if mode == "STIFF":
                if bone is None and parts:
                    # same name as several parts, or no name match: the nearest part of that name / any part
                    c = _world_center(o)
                    pool = by_norm.get(_norm_name(o.name)) or range(len(parts))
                    near = min(pool, key=lambda i: np.linalg.norm(np.array(parts[i]["center"]) - c))
                    bone = parts[near]["bone"]
                if bone is None:
                    mode = "SMOOTH"
            mw = o.matrix_world.copy()
            if mode == "STIFF":
                o.vertex_groups.clear()
                g = o.vertex_groups.new(name=bone)
                g.add(list(range(len(o.data.vertices))), 1.0, "REPLACE")
                md = o.modifiers.new("Armature", "ARMATURE")
                md.object = rig
                o.parent = rig
                o.matrix_world = mw
                stiff_n += 1
            else:
                for x in context.view_layer.objects:
                    x.select_set(False)
                o.select_set(True)
                rig.select_set(True)
                context.view_layer.objects.active = rig
                bpy.ops.object.parent_set(type="ARMATURE_AUTO")
                smooth_n += 1
        for o in meshes:
            o.select_set(True)
        rig.select_set(True)
        context.view_layer.objects.active = rig
        msg = "Attached %d piece(s) stiff, %d smooth%s" % (stiff_n, smooth_n, note)
        _state["status"] = msg
        self.report({"INFO"}, msg)
        return {"FINISHED"}


class RMT_OT_import(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.import_mesh"
    bl_label = "Roblox Mesh (.mesh)"
    bl_description = "Import a Roblox .mesh file (any version, with bones)"
    filter_glob: bpy.props.StringProperty(default="*.mesh", options={"HIDDEN"})
    filepath: bpy.props.StringProperty(subtype="FILE_PATH")
    files: bpy.props.CollectionProperty(type=bpy.types.OperatorFileListElement)
    directory: bpy.props.StringProperty(subtype="DIR_PATH")

    def invoke(self, context, event):
        context.window_manager.fileselect_add(self)
        return {"RUNNING_MODAL"}

    def execute(self, context):
        props = context.scene.roblox_mesh_tools
        paths = [os.path.join(self.directory, f.name) for f in self.files if f.name] or [self.filepath]
        n = 0
        for path in paths:
            try:
                with open(path, "rb") as f:
                    mesh = read_mesh(f.read())
                build_object(os.path.splitext(os.path.basename(path))[0], mesh, props, look=None)
                n += 1
            except Exception as e:
                self.report({"ERROR"}, "%s: %s" % (os.path.basename(path), e))
        self.report({"INFO"}, "Imported %d .mesh file(s)" % n)
        return {"FINISHED"}


def _menu_import(self, context):
    self.layout.operator(RMT_OT_import.bl_idname, text="Roblox Mesh (.mesh)")


# ------------------------------------------------------------------ UI
class RMT_Props(bpy.types.PropertyGroup):
    studs_per_meter: bpy.props.FloatProperty(
        name="Studs per metre", default=1.0, min=0.001, soft_max=10.0,
        description="1 = a 2 m cube becomes a 2-stud cube. Roblox's docs count 1 stud as 0.28 m, so use 3.57 for real-world size")
    flip_v: bpy.props.BoolProperty(
        name="Flip texture vertically", default=True,
        description="Roblox stores texture coordinates upside-down compared to Blender. Turn off if the texture shows upside-down")
    flip_faces: bpy.props.BoolProperty(
        name="Flip faces", default=False, description="Turn on if the mesh shows inside-out in Studio")
    turn_around: bpy.props.BoolProperty(
        name="Face Roblox's front", default=True,
        description="Blender's front (-Y) becomes Roblox's front (-Z), the way Roblox's own character meshes are stored. Off = same as a plain FBX export (front ends up facing backwards)")
    apply_modifiers: bpy.props.BoolProperty(name="Apply modifiers", default=True)
    send_texture: bpy.props.BoolProperty(
        name="Send material", default=True,
        description="Sends the Base Color picture (or colour), Normal / Roughness / Metallic pictures, see-through and both-sides settings")
    send_bones: bpy.props.BoolProperty(
        name="Send bones", default=True,
        description="Objects with an Armature get its bones and weights, so they bend in Studio")
    live: bpy.props.BoolProperty(
        name="Live", default=False,
        description="Resend objects you've already sent whenever they change, and move their bones when you pose")
    live_delay: bpy.props.FloatProperty(
        name="Wait", default=1.0, min=0.2, max=10.0, subtype="TIME", unit="TIME",
        description="How long the mesh has to stop changing before it resends (poses go right away)")
    port: bpy.props.IntProperty(name="Port", default=47820, min=1, max=65535)
    center_studio: bpy.props.BoolProperty(
        name="Put things from Studio where I'm looking", default=True,
        description="New things land on the floor in the middle of your 3D view. Sending back puts them where they were in Studio. Off: at their Studio position")
    studio_offset: bpy.props.FloatVectorProperty(name="Studio offset", size=3, default=(0.0, 0.0, 0.0),
                                                 description="Studio position (studs) that sits at Blender's centre")
    studio_offset_set: bpy.props.BoolProperty(default=False, options={"HIDDEN"})
    joints_through_parts: bpy.props.BoolProperty(
        name="Draw joints through their part", default=False,
        description="Off: bones look like they are in Roblox (separate). On: shoulder to elbow, neck to top of head. "
                    "Only the drawing changes; send the rig again to see it")
    receive: bpy.props.BoolProperty(
        name="Receive from Studio", default=True,
        description="Parts sent with 'Send to Blender' in Studio show up here, and stay linked both ways")


class RMT_OT_send(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.send"
    bl_label = "Send to Studio"
    bl_description = "Send the selected mesh objects to Roblox Studio (local .mesh, no upload)"

    def execute(self, context):
        objs = [o for o in context.selected_objects if o.type == "MESH"]
        if not objs and context.active_object and context.active_object.type == "MESH":
            objs = [context.active_object]
        if not objs:
            # an armature is selected: send the meshes it moves
            arms = [o for o in context.selected_objects if o.type == "ARMATURE"]
            objs = [o for o in context.scene.objects if o.type == "MESH" and find_armature(o) in arms
                    and not o.get("rmt_backup")]
        if not objs:
            self.report({"WARNING"}, "Select a mesh object first")
            return {"CANCELLED"}
        props = context.scene.roblox_mesh_tools
        _state["busy"] = True
        try:
            sent, errors = _send_many(objs, props, context.evaluated_depsgraph_get())
        finally:
            _state["busy"] = False
        if errors:
            self.report({"ERROR"}, errors[0])
            return {"CANCELLED"} if not sent else {"FINISHED"}
        self.report({"INFO"}, "Sent %d object(s) to Studio" % len(sent))
        return {"FINISHED"}


class RMT_OT_pose(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.pose"
    bl_label = "Send pose"
    bl_description = "Move the Bones in Studio to match the current pose (for objects already sent)"

    def execute(self, context):
        props = context.scene.roblox_mesh_tools
        n = 0
        for o in _linked_objects():
            try:
                if send_pose(o, props):
                    n += 1
            except Exception as e:
                self.report({"ERROR"}, str(e))
                return {"CANCELLED"}
        if n == 0:
            self.report({"WARNING"}, "Send a mesh with an armature first")
            return {"CANCELLED"}
        self.report({"INFO"}, "Sent the pose of %d object(s)" % n)
        return {"FINISHED"}


class RMT_OT_unlink(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.unlink"
    bl_label = "Unlink"
    bl_description = "Forget which Studio part these objects update. The next send makes a new part"

    def execute(self, context):
        n = 0
        for o in context.selected_objects:
            if KEY_PROP in o:
                _state["sent"].pop(o[KEY_PROP], None)
                del o[KEY_PROP]
                n += 1
        self.report({"INFO"}, "Unlinked %d object(s)" % n)
        return {"FINISHED"}


class _Spread:
    """Weight of one bone's group: full on the selected vertices, fading out along the surface."""
    def __init__(self, obj, clear=False):
        import heapq
        me = obj.data
        self.obj, self.clear = obj, clear
        self.gi = obj.vertex_groups.active_index
        n = len(me.vertices)
        co = np.empty(n * 3, dtype=np.float64)
        me.vertices.foreach_get("co", co)
        m = np.array(obj.matrix_world, dtype=np.float64)[:3, :3]
        co = co.reshape(-1, 3) @ m.T
        sel = np.empty(n, dtype=bool)
        me.vertices.foreach_get("select", sel)
        # imported meshes are cut open along UV seams: vertices in the same spot count as one
        size = max(float((co.max(0) - co.min(0)).max()), 1e-9)
        _, same = np.unique(np.round(co / size * 1e5).astype(np.int64), axis=0, return_inverse=True)
        same = same.reshape(-1)
        near = [[] for _ in range(int(same.max()) + 1)]
        total = count = 0.0
        ed = np.empty(len(me.edges) * 2, dtype=np.int64)
        me.edges.foreach_get("vertices", ed)
        for a, b in ed.reshape(-1, 2):
            d = float(np.linalg.norm(co[a] - co[b]))
            a, b = int(same[a]), int(same[b])
            if a != b:
                near[a].append((b, d))
                near[b].append((a, d))
                total += d
                count += 1
        self.step = total / count if count else 0.1
        dist = np.full(len(near), np.inf)
        dist[same[sel]] = 0.0
        heap = [(0.0, int(v)) for v in np.unique(same[sel])]
        while heap:
            d, v = heapq.heappop(heap)
            if d > dist[v]:
                continue
            for u, e in near[v]:
                if d + e < dist[u]:
                    dist[u] = d + e
                    heapq.heappush(heap, (d + e, u))
        self.dist = dist[same]
        self.far = float(self.dist[np.isfinite(self.dist)].max()) if sel.any() else 0.0
        self.old = [{g.group: g.weight for g in v.groups} for v in me.vertices]
        self.now = list(self.old)
        # who holds the rest of the weight: this bone's parent, else the first other bone
        arm = find_armature(obj)
        self.deform = {g.index for g in obj.vertex_groups if arm is not None and g.name in arm.data.bones}
        self.holder, self.need = None, None
        bone = arm.data.bones.get(obj.vertex_groups[self.gi].name) if arm is not None else None
        if bone is not None:
            other = bone.parent or next((b for b in arm.data.bones if b != bone), None)
            if other is not None:
                g = obj.vertex_groups.get(other.name)
                self.need = other.name
                self.holder = g.index if g is not None else -1

    def apply(self, radius):
        groups = self.obj.vertex_groups
        if self.holder == -1:
            g = groups.get(self.need) or groups.new(name=self.need)
            groups.active_index = self.gi
            self.holder = g.index
            self.deform.add(g.index)
        t = np.clip(self.dist / max(radius, 1e-9), 0.0, 1.0)
        w = 1.0 - t                       # even fade: red, yellow, green and blue rings equally wide
        for v in range(len(w)):
            old, new = self.old[v], float(w[v])
            if not self.clear:
                new = max(new, old.get(self.gi, 0.0))
            if (w[v] <= 0 and not self.clear) or (new <= 0 and self.gi not in old):
                want = old
            else:
                want = dict(old)
                want[self.gi] = new
                if self.holder is not None:
                    rest = {g: x for g, x in old.items() if g != self.gi and g in self.deform and x > 0}
                    tot = sum(rest.values())
                    if tot <= 0:
                        rest, tot = {self.holder: 1.0}, 1.0
                    for g, x in rest.items():
                        want[g] = x / tot * (1.0 - new)
            self.write(v, want)

    def write(self, v, want):
        now = self.now[v]
        if want is now or want == now:
            return
        for g in now:
            if want.get(g, 0.0) <= 0:
                self.obj.vertex_groups[g].remove([v])
        for g, x in want.items():
            if x > 0 and now.get(g) != x:
                self.obj.vertex_groups[g].add([v], x, "REPLACE")
        self.now[v] = want

    def undo(self):
        for v in range(len(self.old)):
            self.write(v, self.old[v])


class RMT_OT_spread(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.spread_weight"
    bl_label = "Spread weight from selection"
    bl_description = ("Paints the selected vertices full for the chosen vertex group and fades out from there, along the "
                      "surface. Scroll to spread it further, click to keep it, right-click to cancel")
    bl_options = {"REGISTER", "UNDO"}
    radius: bpy.props.FloatProperty(name="Spread", default=0.0, min=0.0, subtype="DISTANCE", options={"SKIP_SAVE"})
    clear: bpy.props.BoolProperty(name="Clear old paint of this bone", default=False, options={"SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        o = context.active_object
        return o is not None and o.type == "MESH" and o.mode in {"EDIT", "WEIGHT_PAINT"} and o.vertex_groups.active is not None

    def start(self, context):
        obj = context.active_object
        if obj.mode != "WEIGHT_PAINT":
            bpy.ops.object.mode_set(mode="WEIGHT_PAINT")       # so the colours show while scrolling
        if not any(v.select for v in obj.data.vertices):
            self.report({"WARNING"}, "Select the middle vertices first (Tab, click them)")
            return None
        return _Spread(obj, self.clear)

    def execute(self, context):
        sp = self.start(context)
        if sp is None:
            return {"CANCELLED"}
        sp.apply(self.radius or sp.step * 3)
        context.active_object.data.update()
        return {"FINISHED"}

    def invoke(self, context, event):
        self._sp = self.start(context)
        if self._sp is None:
            return {"CANCELLED"}
        self.radius = self._sp.step * 3
        self.show(context)
        context.window_manager.modal_handler_add(self)
        return {"RUNNING_MODAL"}

    def show(self, context):
        self._sp.clear = self.clear
        self._sp.apply(self.radius)
        self._sp.obj.data.update()
        if context.area is not None:
            context.area.tag_redraw()
        if context.workspace is not None:
            context.workspace.status_text_set(
                "Spread weight of '%s':   Scroll = wider / narrower    Click or Enter = keep    Right-click or Esc = cancel    "
                "C = clear this bone's old paint (%s)" % (self._sp.obj.vertex_groups[self._sp.gi].name, "on" if self.clear else "off"))

    def done(self, context, result):
        if context.workspace is not None:
            context.workspace.status_text_set(None)
        self._sp.obj.data.update()
        self._sp = None
        return result

    def modal(self, context, event):
        up = event.type in {"WHEELUPMOUSE", "UP_ARROW", "NUMPAD_PLUS", "EQUAL"}
        down = event.type in {"WHEELDOWNMOUSE", "DOWN_ARROW", "NUMPAD_MINUS", "MINUS"}
        if (up or down) and event.value == "PRESS":
            k = 1.05 if event.shift else 1.18
            self.radius = min(max(self.radius * (k if up else 1 / k), self._sp.step * 0.2), self._sp.far * 2 + self._sp.step)
            self.show(context)
        elif event.type == "C" and event.value == "PRESS":
            self.clear = not self.clear
            self.show(context)
        elif event.type in {"LEFTMOUSE", "RET", "NUMPAD_ENTER"} and event.value == "PRESS":
            return self.done(context, {"FINISHED"})
        elif event.type in {"RIGHTMOUSE", "ESC"} and event.value == "PRESS":
            self._sp.undo()
            return self.done(context, {"CANCELLED"})
        elif event.type in {"MIDDLEMOUSE", "MOUSEMOVE", "INBETWEEN_MOUSEMOVE", "TIMER"}:
            return {"PASS_THROUGH"}                              # turning the view still works
        return {"RUNNING_MODAL"}


def _closest_on_tris(p, a, b, c):
    """Closest point to p on each triangle -> (distance squared, barycentric weights)."""
    ab, ac, ap = b - a, c - a, p - a
    d00, d01, d11 = (ab * ab).sum(1), (ab * ac).sum(1), (ac * ac).sum(1)
    d20, d21 = (ap * ab).sum(1), (ap * ac).sum(1)
    den = np.maximum(d00 * d11 - d01 * d01, 1e-30)
    v, w = (d11 * d20 - d01 * d21) / den, (d00 * d21 - d01 * d20) / den
    best = np.stack([1 - v - w, v, w], axis=1)
    out = (best < 0).any(axis=1)
    dist = np.where(out, np.inf, ((best[:, :1] * a + best[:, 1:2] * b + best[:, 2:] * c - p) ** 2).sum(1))
    for i, j, P, Q in ((0, 1, a, b), (1, 2, b, c), (2, 0, c, a)):            # the three edges
        e = Q - P
        t = np.clip(((p - P) * e).sum(1) / np.maximum((e * e).sum(1), 1e-30), 0, 1)
        d = ((P + e * t[:, None] - p) ** 2).sum(1)
        on = d < dist
        dist = np.where(on, d, dist)
        q = np.zeros_like(best)
        q[:, i], q[:, j] = 1 - t, t
        best[on] = q[on]
    return dist, best


class _OldSurface:
    """A mesh before remeshing: finds the texture spot, weights and shading for points on the new one."""
    def __init__(self, me):
        from mathutils.bvhtree import BVHTree
        me.calc_loop_triangles()
        n = len(me.loop_triangles)
        co = np.empty(len(me.vertices) * 3)
        me.vertices.foreach_get("co", co)
        self.co = co.reshape(-1, 3)
        tl, tv = np.empty(n * 3, dtype=np.int64), np.empty(n * 3, dtype=np.int64)
        me.loop_triangles.foreach_get("loops", tl)
        me.loop_triangles.foreach_get("vertices", tv)
        self.tl, self.tv = tl.reshape(-1, 3), tv.reshape(-1, 3)
        self.mat = np.empty(n, dtype=np.int64)
        me.loop_triangles.foreach_get("material_index", self.mat)
        self.uvs = {}
        for l in me.uv_layers:
            u = np.empty(len(me.loops) * 2)
            l.data.foreach_get("uv", u)
            self.uvs[l.name] = u.reshape(-1, 2)
        nr = np.empty(len(me.loops) * 3)
        me.corner_normals.foreach_get("vector", nr)
        self.nrm = nr.reshape(-1, 3)
        self.bvh = BVHTree.FromPolygons(self.co.tolist(), self.tv.tolist())
        self.tri = self.co[self.tv]
        fn = np.cross(self.tri[:, 1] - self.tri[:, 0], self.tri[:, 2] - self.tri[:, 0])
        self.fn = fn / np.maximum(np.linalg.norm(fn, axis=1, keepdims=True), 1e-30)
        # neighbours: triangles sharing an edge, in space and on the texture. Elsewhere is a seam.
        size = max(float(np.ptp(self.co, axis=0).max()), 1e-9)
        spot = np.unique(np.round(self.co / size * 1e5).astype(np.int64), axis=0, return_inverse=True)[1].reshape(-1)
        act = me.uv_layers.active
        uv = np.round(self.uvs[act.name] * 4096).astype(np.int64) if act else np.zeros((len(me.loops), 2), dtype=np.int64)
        edges = {}
        for t in range(n):
            for k in range(3):
                i, j = k, (k + 1) % 3
                p, q = int(spot[self.tv[t, i]]), int(spot[self.tv[t, j]])
                if p > q:
                    p, q, i, j = q, p, j, i
                if p != q:
                    edges.setdefault((p, q), []).append((t, uv[self.tl[t, i]], uv[self.tl[t, j]], self.tv[t, i], self.tv[t, j]))
        self.near = [[] for _ in range(n)]
        seam = []
        for group in edges.values():
            for x in range(len(group)):
                for y in range(x + 1, len(group)):
                    A, B = group[x], group[y]
                    if np.abs(A[1] - B[1]).max() <= 2 and np.abs(A[2] - B[2]).max() <= 2:
                        self.near[A[0]].append(B[0])
                        self.near[B[0]].append(A[0])
                    else:
                        seam.append((A[3], A[4]))
        self.seam = self.co[np.array(seam)] if seam else np.zeros((0, 2, 3))

    def under(self, p, normal):
        """Triangle below a new face: the closest one that looks the same way."""
        import mathutils
        v = mathutils.Vector(p)
        loc, _, i, d = self.bvh.find_nearest(v)
        if i is None:
            return 0
        if self.fn[i] @ normal > 0.3:
            return i
        hits = [h for h in self.bvh.find_nearest_range(v, d * 2 + 1e-4) if self.fn[h[2]] @ normal > 0.3]
        return min(hits, key=lambda h: h[3])[2] if hits else i

    def patch(self, t, p, r):
        """Triangles around t reachable without crossing a seam, within r of p."""
        seen, todo, out = {t}, [t], []
        while todo and len(out) < 1500:
            x = todo.pop()
            out.append(x)
            for y in self.near[x]:
                if y not in seen:
                    seen.add(y)
                    if _closest_on_tris(p, *[self.tri[y:y + 1, k] for k in range(3)])[0][0] < r * r:
                        todo.append(y)
        return np.array(out)


def _quadriflow(me, faces, keep_sharp, seed):
    """Blender's quad remesher on one closed-up piece -> new mesh, or None if it can't do it."""
    tmp = bpy.data.objects.new("rmt_remesh", me)
    bpy.context.scene.collection.objects.link(tmp)
    vl = bpy.context.view_layer
    was, picked = vl.objects.active, [o for o in vl.objects if o.select_get()]
    for o in picked:
        o.select_set(False)
    vl.objects.active = tmp
    tmp.select_set(True)
    n = len(me.polygons)
    try:
        ok = "FINISHED" in bpy.ops.object.quadriflow_remesh(
            mode="FACES", target_faces=faces, use_preserve_sharp=keep_sharp, use_preserve_boundary=True,
            use_mesh_symmetry=False, seed=seed)
    except RuntimeError:
        ok = False
    finally:
        out = tmp.data
        bpy.data.objects.remove(tmp)
        for o in picked:
            o.select_set(True)
        vl.objects.active = was
    if ok and len(out.polygons) and (n < 8 or len(out.polygons) > 3):
        return out
    bpy.data.meshes.remove(out)
    return None


def _remesh_pieces(bm, faces, keep_sharp, seed):
    """Remesh each separate piece by its share of the surface. Small detailed ones (eyes, buttons)
    would vanish at that size, so they stay as they are. Frees bm."""
    import bmesh
    left, pieces = set(bm.faces), []
    while left:
        todo, part = [left.pop()], []
        while todo:
            f = todo.pop()
            part.append(f)
            for e in f.edges:
                for g in e.link_faces:
                    if g in left:
                        left.discard(g)
                        todo.append(g)
        pieces.append((sum(f.calc_area() for f in part), part))
    total = sum(a for a, _ in pieces) or 1.0
    co, polys, kept, done = [], [], 0, 0
    for area, part in sorted(pieces, key=lambda x: -x[0]):
        verts = list({v: None for f in part for v in f.verts})
        at = {v: i for i, v in enumerate(verts)}
        pc, pf = [tuple(v.co) for v in verts], [tuple(at[v] for v in f.verts) for f in part]
        share = int(round(faces * area / total))
        got = None
        if share >= 24 or (share >= 6 and len(part) <= share * 2):
            me = bpy.data.meshes.new("rmt_remesh")
            me.from_pydata(pc, [], pf)
            got = _quadriflow(me, share, keep_sharp, seed)
        if got is None:
            kept += 1
        else:
            done += 1
            pc, pf = [tuple(v.co) for v in got.vertices], [tuple(p.vertices) for p in got.polygons]
            bpy.data.meshes.remove(got)
        k = len(co)
        co += pc
        polys += [tuple(i + k for i in f) for f in pf]
    bm.free()
    if not done:
        raise RuntimeError("Blender's remesher can't handle this shape - try more faces, or fill its holes first")
    out = bpy.data.meshes.new("rmt_remesh")
    out.from_pydata(co, [], polys)
    out.validate()
    return out, kept


def quad_remesh(obj, faces, keep_sharp=True, seed=0):
    """New, evenly laid out quads with the old UVs, weights, materials and shading put back on.
    Returns (new mesh, pieces left as they were). obj gets the new mesh; the caller keeps the old one."""
    import bmesh
    old = obj.data
    src = _OldSurface(old)
    weights = [{g.group: g.weight for g in v.groups} for v in old.vertices]
    # remesh a plain, closed copy: imported meshes are cut open along their seams
    size = max(float(np.ptp(src.co, axis=0).max()), 1e-9)
    bm = bmesh.new()
    bm.from_mesh(old)
    bmesh.ops.remove_doubles(bm, verts=bm.verts, dist=size * 1e-5)
    bmesh.ops.dissolve_degenerate(bm, edges=bm.edges, dist=size * 1e-6)
    twins, seen = [], set()
    for f in bm.faces:
        k = frozenset(v.index for v in f.verts)
        twins.append(f) if k in seen else seen.add(k)
    if twins:
        bmesh.ops.delete(bm, geom=twins, context="FACES")
    bad = [e for e in bm.edges if len(e.link_faces) > 2 or (len(e.link_faces) == 2 and not e.is_contiguous)]
    if bad:
        bmesh.ops.split_edges(bm, edges=bad)
    loose = [v for v in bm.verts if not v.link_faces]
    if loose:
        bmesh.ops.delete(bm, geom=loose, context="VERTS")
    bmesh.ops.triangulate(bm, faces=bm.faces)
    new, kept = _remesh_pieces(bm, faces, keep_sharp, seed)
    new.name = old.name
    nv, nf = len(new.vertices), len(new.polygons)
    co = np.empty(nv * 3)
    new.vertices.foreach_get("co", co)
    co = co.reshape(-1, 3)
    polys = [list(p.vertices) for p in new.polygons]
    under = np.zeros(nf, dtype=np.int64)
    reach = np.zeros(nf)
    patches = []
    for f, vs in enumerate(polys):
        mid = co[vs].mean(0)
        reach[f] = np.linalg.norm(co[vs] - mid, axis=1).max()
        under[f] = src.under(mid, np.array(new.polygons[f].normal))
        patches.append(src.patch(int(under[f]), mid, reach[f] * 2.2))
    # where the new mesh crosses a seam, slide its edge onto the seam: the texture is cut there
    if len(src.seam):
        sides, sets = {}, [set(p.tolist()) for p in patches]
        for f, vs in enumerate(polys):
            for k in range(len(vs)):
                sides.setdefault(tuple(sorted((vs[k], vs[(k + 1) % len(vs)]))), []).append(f)
        border = {v for e, fs in sides.items() if len(fs) == 2 and int(under[fs[1]]) not in sets[fs[0]] for v in e}
        around = {}
        for f, vs in enumerate(polys):
            for v in vs:
                around.setdefault(v, []).append(reach[f])
        links = {}
        for x, y in sides:
            links.setdefault(x, set()).add(y)
            links.setdefault(y, set()).add(x)
        a, e = src.seam[:, 0], src.seam[:, 1] - src.seam[:, 0]
        for v in border:
            t = np.clip(((co[v] - a) * e).sum(1) / np.maximum((e * e).sum(1), 1e-30), 0, 1)
            q = a + e * t[:, None]
            d = np.linalg.norm(q - co[v], axis=1)
            i = int(d.argmin())
            room = min(around[v])
            if d[i] < room * 0.9 and min(np.linalg.norm(co[w] - q[i]) for w in links[v]) > room * 0.3:
                co[v] = q[i]
        new.vertices.foreach_set("co", co.ravel())
        new.update()
    # texture spot, shading and weights of every corner, from its own side of the seam
    loops = len(new.loops)
    uvs = {n: np.zeros((loops, 2)) for n in src.uvs}
    nrm = np.zeros((loops, 3))
    vw = [None] * nv
    li = 0
    for f, vs in enumerate(polys):
        t = patches[f]
        T = src.tri[t]
        for v in vs:
            d, b = _closest_on_tris(co[v], T[:, 0], T[:, 1], T[:, 2])
            i = int(d.argmin())
            tl, w = src.tl[t[i]], b[i]
            for n, u in src.uvs.items():
                uvs[n][li] = w @ u[tl]
            nrm[li] = w @ src.nrm[tl]
            if vw[v] is None:
                acc = {}
                for k, x in zip(src.tv[t[i]], w):
                    for g, val in weights[int(k)].items():
                        acc[g] = acc.get(g, 0.0) + val * float(x)
                vw[v] = acc
            li += 1
    for l in list(new.uv_layers):
        new.uv_layers.remove(l)
    act, ren = old.uv_layers.active_index, next((i for i, l in enumerate(old.uv_layers) if l.active_render), 0)
    for n, u in uvs.items():
        new.uv_layers.new(name=n, do_init=False).data.foreach_set("uv", u.astype(np.float32).ravel())
    if uvs:
        new.uv_layers.active_index = act
        new.uv_layers[ren].active_render = True
    new.materials.clear()
    for mt in old.materials:
        new.materials.append(mt)
    new.polygons.foreach_set("material_index", src.mat[under].astype(np.int32))
    new.polygons.foreach_set("use_smooth", np.ones(nf, dtype=bool))
    for k in old.keys():
        try:
            new[k] = old[k]
        except Exception:
            pass
    names, active = [g.name for g in obj.vertex_groups], obj.vertex_groups.active_index
    obj.data = new                               # the group names live on the mesh: put them back
    for n in names[len(obj.vertex_groups):]:
        obj.vertex_groups.new(name=n)
    if names:
        obj.vertex_groups.active_index = max(active, 0)
    for g in range(len(names)):
        by = {}
        for v, a in enumerate(vw):
            x = round((a or {}).get(g, 0.0), 4)
            if x > 0.001:
                by.setdefault(x, []).append(v)
        for x, vs in by.items():
            obj.vertex_groups[g].add(vs, x, "REPLACE")
    ln = np.linalg.norm(nrm, axis=1, keepdims=True)
    new.normals_split_custom_set((nrm / np.maximum(ln, 1e-9)).tolist())
    new.update()
    return new, kept


class RMT_OT_remesh(bpy.types.Operator):
    bl_idname = "roblox_mesh_tools.quad_remesh"
    bl_label = "Remesh to clean quads (keep UVs)"
    bl_description = ("New, evenly laid out square faces. The UVs, texture, weights and shading are put back on. "
                      "The old mesh is kept as a hidden copy")
    bl_options = {"REGISTER", "UNDO"}
    faces: bpy.props.IntProperty(name="Faces", default=0, min=0, max=100000, options={"SKIP_SAVE"},
                                 description="About how many square faces (each is 2 triangles in Roblox)")
    keep_sharp: bpy.props.BoolProperty(name="Keep hard edges", default=True)
    keep_old: bpy.props.BoolProperty(name="Keep the old mesh (hidden)", default=True)

    @classmethod
    def poll(cls, context):
        o = context.active_object
        return o is not None and o.type == "MESH" and o.mode == "OBJECT"

    def invoke(self, context, event):
        me = context.active_object.data
        me.calc_loop_triangles()
        self.faces = max(len(me.loop_triangles) // 2, 50)
        return context.window_manager.invoke_props_dialog(self)

    def execute(self, context):
        obj = context.active_object
        old = obj.data
        if old.shape_keys:
            self.report({"ERROR"}, "This mesh has shape keys - they can't be carried over to new faces")
            return {"CANCELLED"}
        if not self.faces:
            old.calc_loop_triangles()
            self.faces = max(len(old.loop_triangles) // 2, 50)
        backup = None
        if self.keep_old:
            backup = obj.copy()                  # shares the old mesh, with its weights
            backup.data = old
            backup.name = obj.name + " (before remesh)"
            for k in [k for k in backup.keys() if k.startswith("roblox") or k == KEY_PROP]:
                del backup[k]
            backup["rmt_backup"] = True          # never sent to Studio with its armature
        try:
            new, kept = quad_remesh(obj, self.faces, self.keep_sharp)
        except RuntimeError as e:
            if backup is not None:
                bpy.data.objects.remove(backup)
            self.report({"ERROR"}, str(e))
            return {"CANCELLED"}
        if backup is not None:
            (obj.users_collection[0] if obj.users_collection else context.scene.collection).objects.link(backup)
            backup.hide_set(True)
            backup.hide_render = True
        self.report({"INFO"}, "%d faces (%d triangles in Roblox)%s" % (
            len(new.polygons), sum(len(p.vertices) - 2 for p in new.polygons),
            ". %d small piece(s) left as they were" % kept if kept else ""))
        return {"FINISHED"}


class RMT_PT_panel(bpy.types.Panel):
    bl_label = "Send to Studio"
    bl_idname = "RMT_PT_panel"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Roblox"

    def draw(self, context):
        props = context.scene.roblox_mesh_tools
        col = self.layout.column()
        col.scale_y = 1.4
        col.operator("roblox_mesh_tools.send", icon="EXPORT")

        row = self.layout.row(align=True)
        row.prop(props, "live", toggle=True, icon="REC" if props.live else "PLAY")
        row.prop(props, "live_delay")
        if any(_state["sent"].values()):
            self.layout.operator("roblox_mesh_tools.pose", icon="ARMATURE_DATA")
        if props.live:
            self.layout.label(text="Live updates objects you've sent once", icon="INFO")

        self.layout.prop(props, "receive", icon="IMPORT")
        act = context.active_object
        if act is not None and act.type == "ARMATURE":
            self.layout.operator("roblox_mesh_tools.attach", icon="ARMATURE_DATA")
        if act is not None and act.type == "MESH" and act.mode == "OBJECT":
            self.layout.operator("roblox_mesh_tools.quad_remesh", icon="MOD_REMESH")
        if act is not None and act.type == "MESH" and act.mode in {"EDIT", "WEIGHT_PAINT"}:
            box = self.layout.box()
            vg = act.vertex_groups.active
            box.label(text="Bone: " + vg.name if vg else "Pick a vertex group first", icon="GROUP_VERTEX")
            box.operator("roblox_mesh_tools.spread_weight", icon="WPAINT_HLT")
            box.label(text="Select the middle, click, then scroll")
        box = self.layout.box()
        box.label(text=_state["status"])
        if _state["connected"] is False:
            box.label(text="Open Mesh Downloader (Studio link on)", icon="ERROR")

        obj = context.active_object
        if obj and obj.type == "MESH" and find_armature(obj) is not None and props.send_bones:
            self.layout.label(text="Armature: %s (bones will be sent)" % find_armature(obj).name, icon="BONE_DATA")
        if obj and obj.get(KEY_PROP):
            r = self.layout.row()
            r.label(text="Linked to a Studio part", icon="LINKED")
            r.operator("roblox_mesh_tools.unlink", text="", icon="UNLINKED")


class RMT_PT_options(bpy.types.Panel):
    bl_label = "Options"
    bl_idname = "RMT_PT_options"
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "Roblox"
    bl_parent_id = "RMT_PT_panel"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        props = context.scene.roblox_mesh_tools
        col = self.layout.column()
        col.prop(props, "studs_per_meter")
        col.prop(props, "apply_modifiers")
        col.prop(props, "send_texture")
        col.prop(props, "send_bones")
        col.prop(props, "flip_v")
        col.prop(props, "flip_faces")
        col.prop(props, "turn_around")
        col.prop(props, "port")
        col.separator()
        col.prop(props, "center_studio")
        col.prop(props, "joints_through_parts")


CLASSES = (RMT_Props, RMT_OT_send, RMT_OT_pose, RMT_OT_unlink, RMT_OT_import, RMT_OT_attach, RMT_OT_spread, RMT_OT_remesh, RMT_PT_panel, RMT_PT_options)


def register():
    for c in CLASSES:
        bpy.utils.register_class(c)
    bpy.types.Scene.roblox_mesh_tools = bpy.props.PointerProperty(type=RMT_Props)
    if _on_depsgraph not in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)
    if _on_frame not in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.append(_on_frame)
    bpy.types.TOPBAR_MT_file_import.append(_menu_import)
    if not bpy.app.timers.is_registered(_poll_studio):
        bpy.app.timers.register(_poll_studio, first_interval=2.0, persistent=True)


@persistent
def _on_frame(scene, depsgraph=None):
    # playing an animation: stream the pose
    props = getattr(scene, "roblox_mesh_tools", None)
    if props is None or not props.live or _state["busy"]:
        return
    for o in _linked_objects():
        if o.get(KEY_PROP) in _state["sent"]:
            _state["pose_dirty"].add(o.name)
    if _state["pose_dirty"] and not bpy.app.timers.is_registered(_flush):
        bpy.app.timers.register(_flush, first_interval=0.05)


def unregister():
    if _on_depsgraph in bpy.app.handlers.depsgraph_update_post:
        bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph)
    if _on_frame in bpy.app.handlers.frame_change_post:
        bpy.app.handlers.frame_change_post.remove(_on_frame)
    if bpy.app.timers.is_registered(_flush):
        bpy.app.timers.unregister(_flush)
    if bpy.app.timers.is_registered(_poll_studio):
        bpy.app.timers.unregister(_poll_studio)
    _net.stop = True
    try:
        bpy.types.TOPBAR_MT_file_import.remove(_menu_import)
    except Exception:
        pass
    del bpy.types.Scene.roblox_mesh_tools
    for c in reversed(CLASSES):
        bpy.utils.unregister_class(c)


if __name__ == "__main__":
    register()
