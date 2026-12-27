"""General-purpose VRM garment crease, armpit-weight, and back-attachment repair tool.

Solves recurring Tripo / Charakuru upper-body cloth deformation issues directly on a VRM 1.0
file (pure Python 3 + numpy, no Blender required) while preserving 100% of VRM extensions,
SpringBone, MToon, facial expressions, and original vertex indices 0..N-1 (keeping looks.js
vertex ranges intact):
  1. Crack-free spatial midpoint subdivision (--subdiv-box, repeatable) for sparse armpit
     bridges and hood/back contact arcs (1/2/3-edge split; appends new vertices at end).
  2. Back-attachment arm-weight stripping (--strip-arm-box) removes leaked UpperArm / Shoulder
     weights from back hoods, capes, or collars and transfers them cleanly to upperChest/chest
     so back attachments stop jittering when arms move behind the back or overhead.
  3. Inverse-distance harmonic Laplacian weight diffusion (--diffuse-box) smooths hard
     torso<->sleeve armpit transitions to eliminate hard crease bars and texture stretching.
  4. Volume-preserving Taubin smoothing (--taubin-box, lambda=+0.36, mu=-0.37) + welded
     smooth normals cleanly relaxes Tripo fold pinches without inverting triangles (avoid
     forceful unidirectional shelf lifting, which causes inverted faces & sawtooth poke-through).

Example:
  python3 garment_crease_fix.py IN.vrm OUT.vrm --material Material_upper_body \\
      --subdiv-box 0.12,0.28,1.15,1.35,-0.11,0.09 --subdiv-mirror \\
      --subdiv-box=-0.18,0.18,1.20,1.36,-0.22,-0.07 \\
      --strip-arm-box=-0.15,0.15,1.18,1.46,-0.22,-0.045 \\
      --diffuse-box=0.10,0.30,1.14,1.43,-0.15,0.12 --diffuse-mirror \\
      --taubin-box=-0.16,0.16,1.20,1.34,-0.22,-0.07
"""
import argparse
import json
import math
import struct
import sys
from collections import defaultdict

import numpy as np


def smoothstep(x):
    t = np.clip(x, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def parse_box(s):
    vals = [float(x) for x in s.split(",")]
    if len(vals) != 6:
        raise ValueError(f"Expected xmin,xmax,ymin,ymax,zmin,zmax; got {s}")
    return vals


def load_glb(path):
    raw = open(path, "rb").read()
    jlen = struct.unpack_from("<I", raw, 12)[0]
    J = json.loads(raw[20:20 + jlen])
    o = 20 + jlen
    blen = struct.unpack_from("<I", raw, o)[0]
    BIN = bytearray(raw[o + 8:o + 8 + blen])
    return J, BIN


def write_glb(path, J, BIN):
    BIN.extend(b"\0" * ((4 - len(BIN) % 4) % 4))
    J["buffers"][0]["byteLength"] = len(BIN)
    js = json.dumps(J, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    js += b" " * ((4 - len(js) % 4) % 4)
    total = 12 + 8 + len(js) + 8 + len(BIN)
    with open(path, "wb") as f:
        f.write(b"glTF" + struct.pack("<II", 2, total)
                + struct.pack("<I", len(js)) + b"JSON" + js
                + struct.pack("<I", len(BIN)) + b"BIN\0" + BIN)


def acc(J, BIN, i):
    a = J["accessors"][i]
    k = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}[a["type"]]
    if "bufferView" not in a:
        return np.zeros((a["count"], k), dtype=np.float32)
    v = J["bufferViews"][a["bufferView"]]
    dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16, 5121: np.uint8}[a["componentType"]]
    off = v.get("byteOffset", 0) + a.get("byteOffset", 0)
    st = v.get("byteStride", 0)
    isz = np.dtype(dt).itemsize
    if st and st != k * isz:
        buf = np.frombuffer(bytes(BIN[off:off + a["count"] * st]), np.uint8).reshape(a["count"], st)[:, :k * isz]
        data = buf.copy().view(dt).reshape(a["count"], k)
    else:
        data = np.frombuffer(bytes(BIN[off:off + a["count"] * k * isz]), dt).reshape(a["count"], k).copy()
    if a.get("normalized") and dt != np.float32:
        data = data.astype(np.float32) / np.iinfo(dt).max
    return data


def append_acc(J, BIN, arr, atype, ctype, normalized=False, minmax=True):
    dt = {5126: np.float32, 5125: np.uint32, 5123: np.uint16, 5121: np.uint8}[ctype]
    arr = np.ascontiguousarray(arr, dtype=dt)
    data = arr.tobytes()
    off = len(BIN)
    off += (4 - off % 4) % 4
    BIN.extend(b"\0" * (off - len(BIN)))
    BIN.extend(data)
    J["bufferViews"].append({"buffer": 0, "byteOffset": off, "byteLength": len(data)})
    a = {"bufferView": len(J["bufferViews"]) - 1, "componentType": ctype, "count": len(arr), "type": atype}
    if normalized:
        a["normalized"] = True
    if minmax:
        if arr.ndim == 1:
            a["min"] = [float(arr.min()) if ctype == 5126 else int(arr.min())]
            a["max"] = [float(arr.max()) if ctype == 5126 else int(arr.max())]
        else:
            a["min"] = [float(x) if ctype == 5126 else int(x) for x in arr.min(0)]
            a["max"] = [float(x) if ctype == 5126 else int(x) for x in arr.max(0)]
    J["accessors"].append(a)
    return len(J["accessors"]) - 1


def subtree(J, ni):
    out, st = {ni}, [ni]
    while st:
        for ch in J["nodes"][st.pop()].get("children", []):
            out.add(ch)
            st.append(ch)
    return out


def box_weight(pts, boxes, feather=0.025, mirror_x=False):
    if not boxes:
        return np.zeros(len(pts), dtype=np.float64)
    w = np.zeros(len(pts), dtype=np.float64)
    xs = np.abs(pts[:, 0]) if mirror_x else pts[:, 0]
    for x0, x1, y0, y1, z0, z1 in boxes:
        wx = smoothstep((xs - (x0 - feather)) / feather) * (1.0 - smoothstep((xs - x1) / feather))
        wy = smoothstep((pts[:, 1] - (y0 - feather)) / feather) * (1.0 - smoothstep((pts[:, 1] - y1) / feather))
        wz = smoothstep((pts[:, 2] - (z0 - feather)) / feather) * (1.0 - smoothstep((pts[:, 2] - z1) / feather))
        w = np.maximum(w, wx * wy * wz)
    return w


def subdivide_region(P, N, UV, W_full, EXTRA_ATTRS, TARGETS, IDX, edge_test_fn):
    """Crack-free 1/2/3-edge spatial midpoint subdivision (preserves original vertex indices 0..N-1)."""
    keys = np.round(P * 2000).astype(np.int64)
    pos_map, v2u = {}, np.zeros(len(P), dtype=np.int32)
    for i, k in enumerate(map(tuple, keys)):
        if k not in pos_map:
            pos_map[k] = len(pos_map)
        v2u[i] = pos_map[k]
    split_spatial = set()
    for a, b, c in IDX:
        for i0, i1 in ((a, b), (b, c), (c, a)):
            ua, ub = int(v2u[i0]), int(v2u[i1])
            if ua == ub:
                continue
            ek = (ua, ub) if ua < ub else (ub, ua)
            if ek not in split_spatial and edge_test_fn(P[i0], P[i1]):
                split_spatial.add(ek)
    if not split_spatial:
        return P, N, UV, W_full, EXTRA_ATTRS, TARGETS, IDX, 0

    P_list, N_list, UV_list, W_list = list(P), list(N), list(UV), list(W_full)
    EX_list = {k: list(v[0]) for k, v in EXTRA_ATTRS.items()}
    TG_list = [{tk: list(arr) for tk, arr in tg.items()} for tg in TARGETS]
    mid_cache = {}

    def midpoint(i0, i1):
        key = (i0, i1) if i0 < i1 else (i1, i0)
        if key in mid_cache:
            return mid_cache[key]
        idx = len(P_list)
        P_list.append(0.5 * (P_list[i0] + P_list[i1]))
        nm = N_list[i0] + N_list[i1]
        nl = np.linalg.norm(nm)
        N_list.append(nm / nl if nl > 1e-9 else N_list[i0].copy())
        UV_list.append(0.5 * (UV_list[i0] + UV_list[i1]))
        w = 0.5 * (W_list[i0] + W_list[i1])
        W_list.append(w / max(w.sum(), 1e-9))
        for k in EX_list:
            EX_list[k].append(0.5 * (EX_list[k][i0] + EX_list[k][i1]))
        for tg in TG_list:
            for tk in tg:
                tg[tk].append(0.5 * (tg[tk][i0] + tg[tk][i1]))
        mid_cache[key] = idx
        return idx

    new_tris = []
    for a, b, c in IDX:
        a, b, c = int(a), int(b), int(c)
        e_ab = (min(int(v2u[a]), int(v2u[b])), max(int(v2u[a]), int(v2u[b]))) in split_spatial
        e_bc = (min(int(v2u[b]), int(v2u[c])), max(int(v2u[b]), int(v2u[c]))) in split_spatial
        e_ca = (min(int(v2u[c]), int(v2u[a])), max(int(v2u[c]), int(v2u[a]))) in split_spatial
        cnt = int(e_ab) + int(e_bc) + int(e_ca)
        if cnt == 0:
            new_tris.append((a, b, c))
        elif cnt == 3:
            mab, mbc, mca = midpoint(a, b), midpoint(b, c), midpoint(c, a)
            new_tris.extend([(a, mab, mca), (mab, b, mbc), (mca, mbc, c), (mab, mbc, mca)])
        elif cnt == 1:
            v0, v1, v2 = (a, b, c) if e_ab else ((b, c, a) if e_bc else (c, a, b))
            m = midpoint(v0, v1)
            new_tris.extend([(v0, m, v2), (m, v1, v2)])
        else:
            v0, v1, v2 = (a, b, c) if not e_bc else ((b, c, a) if not e_ca else (c, a, b))
            m01, m20 = midpoint(v0, v1), midpoint(v2, v0)
            if np.linalg.norm(P_list[m01] - P_list[v2]) <= np.linalg.norm(P_list[m20] - P_list[v1]):
                new_tris.extend([(v0, m01, m20), (m01, v1, v2), (m01, v2, m20)])
            else:
                new_tris.extend([(v0, m01, m20), (m01, v1, m20), (v1, v2, m20)])

    return (
        np.asarray(P_list, dtype=np.float64),
        np.asarray(N_list, dtype=np.float64),
        np.asarray(UV_list, dtype=np.float64),
        np.asarray(W_list, dtype=np.float64),
        {k: (np.asarray(EX_list[k], dtype=np.float64), EXTRA_ATTRS[k][1], EXTRA_ATTRS[k][2]) for k in EXTRA_ATTRS},
        [{tk: np.asarray(arr, dtype=np.float64) for tk, arr in tg.items()} for tg in TG_list],
        np.asarray(new_tris, dtype=np.int32),
        len(split_spatial),
    )


def main():
    ap = argparse.ArgumentParser(description="General VRM garment subdivision, weight diffusion, arm-strip, and Taubin smoothing")
    ap.add_argument("src", help="Input .vrm")
    ap.add_argument("dst", help="Output .vrm")
    ap.add_argument("--material", default="Material_upper_body", help="Target material name")
    ap.add_argument("--subdiv-box", action="append", default=[], help="Box xmin,xmax,ymin,ymax,zmin,zmax for midpoint subdivision")
    ap.add_argument("--subdiv-mirror", action="store_true", help="Treat subdiv-box X range as |x|")
    ap.add_argument("--subdiv-passes", type=int, default=2, help="Number of subdivision passes")
    ap.add_argument("--min-edge", type=float, default=0.015, help="Minimum edge length (m) to split")
    ap.add_argument("--strip-arm-box", action="append", default=[], help="Box for back hood/cape arm-weight stripping")
    ap.add_argument("--diffuse-box", action="append", default=[], help="Box for inverse-distance harmonic weight diffusion")
    ap.add_argument("--diffuse-mirror", action="store_true", help="Treat diffuse-box X range as |x|")
    ap.add_argument("--diffuse-iters", type=int, default=32, help="Weight diffusion iterations")
    ap.add_argument("--taubin-box", action="append", default=[], help="Box for volume-preserving Taubin smoothing")
    ap.add_argument("--taubin-mirror", action="store_true", help="Treat taubin-box X range as |x|")
    ap.add_argument("--taubin-iters", type=int, default=10, help="Taubin smoothing iterations")
    args = ap.parse_args()

    J, BIN = load_glb(args.src)
    hb = J["extensions"]["VRMC_vrm"]["humanoid"]["humanBones"]
    mat_idx = next((i for i, m in enumerate(J["materials"]) if m.get("name") == args.material), None)
    if mat_idx is None:
        sub = [i for i, m in enumerate(J["materials"]) if args.material in (m.get("name") or "")]
        if len(sub) == 1:
            mat_idx = sub[0]
        else:
            avail = [m.get("name") for m in J["materials"]]
            raise SystemExit(f"Material not found: {args.material}. Available: {avail}")

    prim = skin = None
    best_n = -1
    for nd in J["nodes"]:
        if "mesh" not in nd or "skin" not in nd:
            continue
        for pr in J["meshes"][nd["mesh"]]["primitives"]:
            if pr.get("material") == mat_idx:
                cnt = J["accessors"][pr["attributes"]["POSITION"]]["count"]
                if cnt > best_n:
                    best_n, prim, skin = cnt, pr, J["skins"][nd["skin"]]
    if prim is None:
        raise SystemExit(f"No skinned primitive with material {args.material}")

    joints = skin["joints"]
    n_joints = len(joints)
    attr_keys = list(prim["attributes"].keys())
    P = acc(J, BIN, prim["attributes"]["POSITION"]).astype(np.float64)
    N = acc(J, BIN, prim["attributes"]["NORMAL"]).astype(np.float64)
    UV = acc(J, BIN, prim["attributes"]["TEXCOORD_0"]).astype(np.float64)
    EXTRA_ATTRS = {
        k: (acc(J, BIN, prim["attributes"][k]).astype(np.float64),
            J["accessors"][prim["attributes"][k]]["type"],
            J["accessors"][prim["attributes"][k]]["componentType"])
        for k in attr_keys if k not in ("POSITION", "NORMAL", "TEXCOORD_0", "JOINTS_0", "WEIGHTS_0")
    }
    JN = acc(J, BIN, prim["attributes"]["JOINTS_0"]).astype(np.int32)
    WT = acc(J, BIN, prim["attributes"]["WEIGHTS_0"]).astype(np.float64)
    WT /= np.maximum(WT.sum(1, keepdims=True), 1e-9)
    IDX = acc(J, BIN, prim["indices"]).reshape(-1, 3).astype(np.int32)

    W_full = np.zeros((len(P), n_joints), dtype=np.float64)
    for k in range(4):
        W_full[np.arange(len(P)), JN[:, k]] += WT[:, k]
    W_full /= np.maximum(W_full.sum(1, keepdims=True), 1e-9)
    TARGETS = [{tk: acc(J, BIN, ai).astype(np.float64) for tk, ai in tg.items()} for tg in prim.get("targets", [])]

    # 1. Crack-free midpoint subdivision
    subdiv_boxes = [parse_box(b) for b in args.subdiv_box]
    if subdiv_boxes:
        def need_split(pa, pb):
            if np.linalg.norm(pa - pb) < args.min_edge:
                return False
            m = 0.5 * (pa + pb)
            mx = abs(m[0]) if args.subdiv_mirror else m[0]
            for x0, x1, y0, y1, z0, z1 in subdiv_boxes:
                if x0 <= mx <= x1 and y0 <= m[1] <= y1 and z0 <= m[2] <= z1:
                    return True
            return False
        for step in range(args.subdiv_passes):
            P, N, UV, W_full, EXTRA_ATTRS, TARGETS, IDX, ns = subdivide_region(
                P, N, UV, W_full, EXTRA_ATTRS, TARGETS, IDX, need_split
            )
            print(f"  [subdiv {step + 1}] split_edges={ns}, verts={len(P)}, tris={len(IDX)}")

    # Welded spatial graph
    keys = np.round(P * 2000).astype(np.int64)
    pos_map, v2u, u2vs = {}, np.zeros(len(P), dtype=np.int32), defaultdict(list)
    for i, k in enumerate(map(tuple, keys)):
        if k not in pos_map:
            pos_map[k] = len(pos_map)
        u = pos_map[k]
        v2u[i] = u
        u2vs[u].append(i)
    n_u = len(pos_map)

    adj, edge_cnt = defaultdict(set), defaultdict(int)
    for a, b, c in v2u[IDX]:
        a, b, c = int(a), int(b), int(c)
        for u, v in ((a, b), (b, c), (c, a)):
            if u != v:
                adj[u].add(v); adj[v].add(u)
                edge_cnt[(min(u, v), max(u, v))] += 1
    boundary_u = {u for (u, v), cnt in edge_cnt.items() if cnt == 1 for u in (u, v)}

    Pu = np.zeros((n_u, 3), dtype=np.float64)
    Wu = np.zeros((n_u, n_joints), dtype=np.float64)
    for u, vs in u2vs.items():
        Pu[u] = P[vs[0]]
        Wu[u] = W_full[vs].mean(0)
    Wu /= np.maximum(Wu.sum(1, keepdims=True), 1e-9)

    # 2. Strip leaked arm/shoulder weights from back attachments (hood/cape)
    def jset(hname):
        return [joints.index(x) for x in subtree(J, hb[hname]["node"]) if x in joints] if hname in hb else []
    arm_all = jset("leftUpperArm") + jset("rightUpperArm")
    sh_all = [joints.index(hb[k]["node"]) for k in ("leftShoulder", "rightShoulder") if k in hb and hb[k]["node"] in joints]
    chest_j = joints.index(hb["chest"]["node"])
    uchest_j = joints.index(hb["upperChest"]["node"]) if "upperChest" in hb else chest_j

    strip_m = box_weight(Pu, [parse_box(b) for b in args.strip_arm_box], feather=0.025)
    stripped = 0
    for u in np.where(strip_m > 0.01)[0]:
        m = strip_m[u]
        leak = Wu[u, arm_all].sum() * m + Wu[u, sh_all].sum() * (0.85 * m)
        if leak > 1e-4:
            Wu[u, arm_all] *= (1.0 - m)
            Wu[u, sh_all] *= (1.0 - 0.85 * m)
            Wu[u, uchest_j] += leak * 0.72
            Wu[u, chest_j] += leak * 0.28
            Wu[u] /= max(Wu[u].sum(), 1e-9)
            stripped += 1
    if stripped:
        print(f"  [strip-arm] cleaned leaked arm weights on {stripped} welded verts")

    # 3. Inverse-distance harmonic Laplacian weight diffusion
    diff_m = box_weight(Pu, [parse_box(b) for b in args.diffuse_box], feather=0.030, mirror_x=args.diffuse_mirror) * (1.0 - strip_m * 0.85)
    diff_idx = [u for u in np.where(diff_m > 0.02)[0] if len(adj[u]) >= 2]
    if diff_idx:
        for _ in range(args.diffuse_iters):
            W_next = Wu.copy()
            for u in diff_idx:
                nbs = list(adj[u])
                inv_d = 1.0 / np.maximum(np.linalg.norm(Pu[nbs] - Pu[u], axis=1), 0.004)
                inv_d /= inv_d.sum()
                alpha = 0.25 + 0.50 * diff_m[u]
                W_next[u] = (1.0 - alpha) * Wu[u] + alpha * (Wu[nbs] * inv_d[:, None]).sum(0)
                if strip_m[u] > 0.05:
                    hm = strip_m[u]
                    leak = W_next[u, arm_all].sum() * hm
                    W_next[u, arm_all] *= (1.0 - hm)
                    W_next[u, uchest_j] += leak * 0.72
                    W_next[u, chest_j] += leak * 0.28
                W_next[u] /= max(W_next[u].sum(), 1e-9)
            Wu = W_next
        print(f"  [diffuse] diffused weights on {len(diff_idx)} welded verts ({args.diffuse_iters} iters)")

    # 4. Volume-preserving Taubin smoothing (lambda=+0.36, mu=-0.37) + welded smooth normals
    taubin_m = box_weight(Pu, [parse_box(b) for b in args.taubin_box], feather=0.025, mirror_x=args.taubin_mirror)
    geo_idx = [u for u in np.where(taubin_m > 0.02)[0] if u not in boundary_u and len(adj[u]) >= 3]
    if geo_idx:
        for _ in range(args.taubin_iters):
            P_tmp = Pu.copy()
            for u in geo_idx:
                P_tmp[u] = Pu[u] + (0.36 * taubin_m[u]) * (Pu[list(adj[u])].mean(0) - Pu[u])
            P_new = P_tmp.copy()
            for u in geo_idx:
                P_new[u] = P_tmp[u] + (-0.37 * taubin_m[u]) * (P_tmp[list(adj[u])].mean(0) - P_tmp[u])
            Pu = P_new
        print(f"  [taubin] volume-preserving smoothed {len(geo_idx)} welded verts ({args.taubin_iters} iters)")

    for u, vs in u2vs.items():
        P[vs] = Pu[u]
        W_full[vs] = Wu[u]

    # Recompute welded smooth normals inside edited regions
    va, vb, vc = IDX[:, 0], IDX[:, 1], IDX[:, 2]
    fn = np.cross(P[vb] - P[va], P[vc] - P[va])
    Nu = np.zeros((n_u, 3), dtype=np.float64)
    for ti in range(len(IDX)):
        f = fn[ti]
        Nu[v2u[va[ti]]] += f; Nu[v2u[vb[ti]]] += f; Nu[v2u[vc[ti]]] += f
    Nu /= np.maximum(np.linalg.norm(Nu, axis=1, keepdims=True), 1e-12)

    norm_m = np.maximum.reduce([taubin_m, diff_m * 0.85, strip_m * 0.85])
    for u, vs in u2vs.items():
        m = norm_m[u]
        if m > 0.01:
            blended = (1.0 - m) * N[vs] + m * Nu[u]
            blended /= np.maximum(np.linalg.norm(blended, axis=1, keepdims=True), 1e-12)
            N[vs] = blended

    # Compress weights to top-4
    top4_j = np.argsort(-W_full, axis=1)[:, :4].astype(np.int32)
    top4_w = np.take_along_axis(W_full, top4_j, axis=1)
    top4_w = np.where(top4_w < 1e-4, 0.0, top4_w)
    top4_w /= np.maximum(top4_w.sum(1, keepdims=True), 1e-9)

    # Write updated mesh attributes
    prim["attributes"]["POSITION"] = append_acc(J, BIN, P, "VEC3", 5126)
    prim["attributes"]["NORMAL"] = append_acc(J, BIN, N, "VEC3", 5126, minmax=False)
    prim["attributes"]["TEXCOORD_0"] = append_acc(J, BIN, UV, "VEC2", 5126, minmax=False)
    j_ctype = J["accessors"][prim["attributes"]["JOINTS_0"]]["componentType"]
    prim["attributes"]["JOINTS_0"] = append_acc(J, BIN, top4_j, "VEC4", j_ctype, minmax=False)
    prim["attributes"]["WEIGHTS_0"] = append_acc(J, BIN, top4_w, "VEC4", 5126, minmax=False)
    for k, (arr_ex, atype, ctype) in EXTRA_ATTRS.items():
        prim["attributes"][k] = append_acc(J, BIN, arr_ex, atype, ctype, minmax=False)
    idx_flat = IDX.reshape(-1)
    prim["indices"] = append_acc(J, BIN, idx_flat, "SCALAR", 5125 if len(P) > 65535 else 5123, minmax=False)

    new_targets = []
    for tg in TARGETS:
        ntg = {}
        for tk, arr_t in tg.items():
            if np.abs(arr_t).max() > 1e-6:
                ntg[tk] = append_acc(J, BIN, arr_t, "VEC3", 5126)
            else:
                J["accessors"].append({"componentType": 5126, "count": len(arr_t), "type": "VEC3", "min": [0, 0, 0], "max": [0, 0, 0]})
                ntg[tk] = len(J["accessors"]) - 1
        new_targets.append(ntg)
    prim["targets"] = new_targets

    write_glb(args.dst, J, BIN)
    print(f"GARMENT_CREASE_OK {args.dst} verts={len(P)} tris={len(IDX)}")


if __name__ == "__main__":
    main()
