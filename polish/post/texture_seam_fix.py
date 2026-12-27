"""General-purpose 4K VRM garment texture seam, patch, symmetry, and contact-normal repair tool.

Solves recurring Tripo / AI-projected garment texture and contact-edge defects directly on a
VRM 1.0 file without destroying fabric weave, double-stitching, prints, skin, or sibling
accessories (such as drawstrings, ribbons, or metal hardware sharing the same material):
  1. --diagnose           Audit rendered-space (base * delight_gain) UV-seam RGB cliffs,
                          3D left/right mirror color asymmetry, same-material sibling meshes
                          (possible baked "ghost shadows" underneath movable straps/cords),
                          contact-edge steep/flipped vertex normals (dot < 0.25), and optional
                          1K local-anomaly heatmap.
  2. --patches JSON       Island-locked 2D patching (strictly isolated per UV-connected island,
                          protecting sibling sub-meshes and preventing UV-gutter / skin bleed):
                            - op="inpaint": multi-scale Red-Black SOR Laplace harmonic fill +
                              clean neighbor high-frequency weave transfer;
                            - op="clone":   directional tangent cloning (for double-stitching
                              restoration & baked drawstring/strap shadow erasure) with
                              match_mode="horizontal" | "vertical" | "sor" | "none";
                            - op="denoise": frequency-separated burlap-grain equalization.
                          Supports both normalized UV [0..1] and raw pixel coords ("coords":"px").
  3. --seam-blend         Multi-pass (--seam-passes, default 2) 3D cross-UV-seam full-RGB
                          harmonization in rendered space with normalized-convolution blur
                          (zero attenuation at 0 px UV borders) + safe 28 px gutter extrapolation.
  4. --mirror-sym         3D left-right mirror low-frequency color symmetry across symmetric
                          garment regions while preserving high-frequency fabric grain.
  5. --smooth-normals-box Area-weighted welded vertex-normal smoothing restricted to steep or
                          flipped contact-edge triangles (dot(face_n, vert_n) < thresh),
                          removing jagged hood-rim / collar shadow shards without blurring folds.

Runs with standard Python 3 (numpy + Pillow) or inside Blender Python (bpy fallback).
Preserves 100% of VRM 1.0 extensions, SpringBone, MToon, morph targets, and vertex indices.

Examples:
  # 1. Diagnose UV-seam cliffs, mirror asymmetry, sibling sub-meshes, and contact normal spikes:
  python3 texture_seam_fix.py IN.vrm --diagnose --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --mirror-box=-0.17,0.17,1.15,1.35,-0.15,-0.06 \\
      --heatmap /tmp/anomaly.png

  # 2. Multi-pass cross-seam full-RGB harmonization + back L/R mirror symmetry + hood normal fix:
  python3 texture_seam_fix.py IN.vrm OUT.vrm --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --seam-blend --seam-passes 2 --mirror-sym \\
      --mirror-box=-0.17,0.17,1.15,1.35,-0.15,-0.06 \\
      --smooth-normals-box=0.10,0.22,1.32,1.395,-0.08,0.06 --smooth-normals-mirror

  # 3. Combine island-locked 2D patches (inpaint/clone/denoise) + cross-seam blend:
  python3 texture_seam_fix.py IN.vrm OUT.vrm --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --patches patches.json --seam-blend --seam-passes 2
"""
import argparse
import io
import json
import math
import os
import struct
import sys
from collections import defaultdict, deque

import numpy as np

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def s2l(x):
    return np.where(x <= 0.04045, x / 12.92, ((x + 0.055) / 1.055) ** 2.4).astype(np.float32)


def l2s(x):
    x = np.clip(x, 0.0, 1.0)
    return np.where(x <= 0.0031308, x * 12.92, 1.055 * (x ** (1.0 / 2.4)) - 0.055).astype(np.float32)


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


def read_accessor(J, BIN, i):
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


def write_accessor_vec3(J, BIN, i, arr):
    """Overwrite a tightly packed or strided float32 VEC3 accessor in place."""
    a = J["accessors"][i]
    v = J["bufferViews"][a["bufferView"]]
    off = v.get("byteOffset", 0) + a.get("byteOffset", 0)
    st = v.get("byteStride", 0)
    data = np.ascontiguousarray(arr, dtype=np.float32)
    if st and st != 12:
        raw = np.frombuffer(BIN[off:off + a["count"] * st], dtype=np.uint8).reshape(a["count"], st).copy()
        raw[:, :12] = data.view(np.uint8).reshape(a["count"], 12)
        BIN[off:off + a["count"] * st] = raw.tobytes()
    else:
        b = data.tobytes()
        BIN[off:off + len(b)] = b


def decode_image_topdown(img_bytes):
    """Decode JPEG/PNG bytes to float32 [0,1] RGB array in top-down layout (row 0 = UV v=0)."""
    if HAS_PIL:
        im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
        return np.asarray(im, dtype=np.float32) / 255.0
    import bpy, tempfile
    with tempfile.NamedTemporaryFile(suffix=".img", delete=False) as tf:
        tf.write(img_bytes)
        tmp = tf.name
    try:
        bi = bpy.data.images.load(tmp)
        W, H = bi.size
        arr = np.array(bi.pixels[:], dtype=np.float32).reshape(H, W, 4)[::-1, :, :3].copy()
        bpy.data.images.remove(bi)
        return arr
    finally:
        os.unlink(tmp)


def encode_image_topdown(rgb, fmt="JPEG", quality=93):
    """Encode float32 [0,1] top-down RGB array to JPEG or PNG bytes."""
    rgb_u8 = np.clip(rgb * 255.0 + 0.5, 0, 255).astype(np.uint8)
    if HAS_PIL:
        buf = io.BytesIO()
        im = Image.fromarray(rgb_u8)
        if fmt == "JPEG":
            im.save(buf, format="JPEG", quality=quality, subsampling=0)
        else:
            im.save(buf, format="PNG")
        return buf.getvalue()
    import bpy, tempfile
    H, W = rgb.shape[:2]
    rgba = np.concatenate([np.clip(rgb[::-1], 0.0, 1.0), np.ones((H, W, 1), dtype=np.float32)], axis=2)
    with tempfile.NamedTemporaryFile(suffix=".jpg" if fmt == "JPEG" else ".png", delete=False) as tf:
        tmp = tf.name
    try:
        bi = bpy.data.images.new("enc", W, H, alpha=(fmt == "PNG"))
        bi.pixels = rgba.ravel().tolist()
        bi.filepath_raw = tmp
        bi.file_format = fmt
        bi.save()
        bpy.data.images.remove(bi)
        return open(tmp, "rb").read()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def resize_bilinear(img, out_h, out_w):
    h, w = img.shape[:2]
    if h == out_h and w == out_w:
        return img.copy()
    fy = np.linspace(0, h - 1, out_h)
    fx = np.linspace(0, w - 1, out_w)
    iy0 = np.floor(fy).astype(int)
    iy1 = np.minimum(iy0 + 1, h - 1)
    ix0 = np.floor(fx).astype(int)
    ix1 = np.minimum(ix0 + 1, w - 1)
    if img.ndim == 3:
        ty = (fy - iy0)[:, None, None]
        tx = (fx - ix0)[None, :, None]
    else:
        ty = (fy - iy0)[:, None]
        tx = (fx - ix0)[None, :]
    return ((1 - ty) * ((1 - tx) * img[iy0][:, ix0] + tx * img[iy0][:, ix1])
            + ty * ((1 - tx) * img[iy1][:, ix0] + tx * img[iy1][:, ix1])).astype(np.float32)


def smoothstep(x):
    t = np.clip(x, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def box_blur_2d(im, r):
    """Fast separable box blur on 2D or 3D float32 array."""
    if r <= 0:
        return im.copy()
    k = 2 * r + 1
    if im.ndim == 2:
        p1 = np.pad(im, ((0, 0), (r + 1, r)), mode="edge")
        c1 = np.cumsum(p1, axis=1, dtype=np.float64)
        tmp = ((c1[:, k:] - c1[:, :-k]) / k).astype(np.float32)
        p2 = np.pad(tmp, ((r + 1, r), (0, 0)), mode="edge")
        c2 = np.cumsum(p2, axis=0, dtype=np.float64)
        return ((c2[k:, :] - c2[:-k, :]) / k).astype(np.float32)
    out = np.empty_like(im)
    for ch in range(im.shape[2]):
        out[:, :, ch] = box_blur_2d(im[:, :, ch], r)
    return out


def extrap_sub_outward(sub, valid_mask, passes=24):
    """Fill ~valid_mask pixels inside a local sub-patch by outward extrapolation from valid_mask."""
    out = sub.copy()
    valid = valid_mask.copy()
    for _ in range(passes):
        need = ~valid
        if not need.any():
            break
        acc = np.zeros_like(out)
        cnt = np.zeros(valid.shape, dtype=np.float32)
        for dy, dx in [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]:
            v_s = np.roll(np.roll(valid, dy, axis=0), dx, axis=1)
            if dy == 1: v_s[0, :] = False
            elif dy == -1: v_s[-1, :] = False
            if dx == 1: v_s[:, 0] = False
            elif dx == -1: v_s[:, -1] = False
            w = 1.0 if (dy == 0 or dx == 0) else 0.707
            acc += np.roll(np.roll(out, dy, axis=0), dx, axis=1) * (v_s.astype(np.float32) * w)[:, :, None]
            cnt += v_s.astype(np.float32) * w
        fill = need & (cnt > 0)
        if not fill.any():
            break
        out[fill] = acc[fill] / cnt[fill, None]
        valid[fill] = True
    return out


def extrapolate_island_border(img_buf, island_mask, protect_mask, region_mask=None, passes=28):
    """Extrapolate clean island pixels into empty UV gutter (~protect_mask) without touching sibling islands."""
    src_m = island_mask if region_mask is None else (island_mask & region_mask)
    ys, xs = np.where(src_m)
    if len(ys) == 0:
        return
    H, W = img_buf.shape[:2]
    pad = passes + 4
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    sub = img_buf[y0:y1, x0:x1].copy()
    valid = island_mask[y0:y1, x0:x1].copy()
    can_write = ~protect_mask[y0:y1, x0:x1]
    if region_mask is not None:
        can_write &= region_mask[y0:y1, x0:x1]
    for _ in range(passes):
        need = (~valid) & can_write
        if not need.any():
            break
        acc = np.zeros_like(sub)
        cnt = np.zeros(valid.shape, dtype=np.float32)
        for dy, dx in [(-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (-1, 1), (1, -1), (1, 1)]:
            v_s = np.roll(np.roll(valid, dy, axis=0), dx, axis=1)
            if dy == 1: v_s[0, :] = False
            elif dy == -1: v_s[-1, :] = False
            if dx == 1: v_s[:, 0] = False
            elif dx == -1: v_s[:, -1] = False
            w = 1.0 if (dy == 0 or dx == 0) else 0.707
            acc += np.roll(np.roll(sub, dy, axis=0), dx, axis=1) * (v_s.astype(np.float32) * w)[:, :, None]
            cnt += v_s.astype(np.float32) * w
        fill = need & (cnt > 0)
        if not fill.any():
            break
        sub[fill] = acc[fill] / cnt[fill, None]
        valid[fill] = True
    img_buf[y0:y1, x0:x1] = sub


def rasterize_uv_mask(H, W, uv, tris, tri_sel=None):
    """Rasterize mesh UV triangles into an HxW boolean mask."""
    t_arr = tris if tri_sel is None else tris[tri_sel]
    if len(t_arr) == 0:
        return np.zeros((H, W), dtype=bool)
    if HAS_PIL:
        im = Image.new("L", (W, H), 0)
        draw = ImageDraw.Draw(im)
        for a, b, c in t_arr:
            draw.polygon([
                (float(uv[a, 0] * W), float(uv[a, 1] * H)),
                (float(uv[b, 0] * W), float(uv[b, 1] * H)),
                (float(uv[c, 0] * W), float(uv[c, 1] * H)),
            ], fill=255)
        return np.asarray(im) > 127
    mask = np.zeros((H, W), dtype=bool)
    for a, b, c in t_arr:
        pts = uv[[a, b, c]] * [W, H]
        x0, x1 = max(0, int(math.floor(pts[:, 0].min()))), min(W - 1, int(math.ceil(pts[:, 0].max())))
        y0, y1 = max(0, int(math.floor(pts[:, 1].min()))), min(H - 1, int(math.ceil(pts[:, 1].max())))
        if x1 < x0 or y1 < y0:
            continue
        xs, ys = np.meshgrid(np.arange(x0, x1 + 1) + 0.5, np.arange(y0, y1 + 1) + 0.5)
        (ax_, ay_), (bx, by), (cx, cy) = pts
        den = (by - cy) * (ax_ - cx) + (cx - bx) * (ay_ - cy)
        if abs(den) < 1e-6:
            continue
        l1 = ((by - cy) * (xs - cx) + (cx - bx) * (ys - cy)) / den
        l2 = ((cy - ay_) * (xs - cx) + (ax_ - cx) * (ys - cy)) / den
        ins = (l1 >= -0.01) & (l2 >= -0.01) & (1.0 - l1 - l2 >= -0.01)
        mask[y0:y1 + 1, x0:x1 + 1] |= ins
    return mask


def build_uv_island_partition(H, W, uv, tris):
    """Partition mesh triangles into UV-connected island components using Union-Find."""
    N = len(uv)
    parent = list(range(N))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for a, b, c in tris:
        ra, rb, rc = find(int(a)), find(int(b)), find(int(c))
        if ra != rb:
            parent[rb] = ra
        if ra != rc:
            parent[rc] = ra

    tri_cid = np.array([find(int(t[0])) for t in tris], dtype=np.int32)
    comp_verts = defaultdict(list)
    for v in range(N):
        comp_verts[find(v)].append(v)

    # Precompute bounding boxes of components in pixel space for fast lookup
    comp_bbox = {}
    for cid, vs in comp_verts.items():
        pts = uv[vs] * [W, H]
        comp_bbox[cid] = (float(pts[:, 0].min()), float(pts[:, 1].min()),
                          float(pts[:, 0].max()), float(pts[:, 1].max()), len(vs))
    cache = {}

    def get_mask(cid):
        if cid not in cache:
            cache[cid] = rasterize_uv_mask(H, W, uv, tris, tri_cid == cid)
        return cache[cid]

    def match_island_for_patch(patch_mask, seed_px=None):
        """Return the primary UV island mask overlapping patch_mask (or nearest to seed_px)."""
        if seed_px is not None:
            sx, sy = seed_px
            best_cid, best_d = None, 1e12
            for cid, vs in comp_verts.items():
                if len(vs) < 4:
                    continue
                pts = uv[vs] * [W, H]
                d = float(np.hypot(pts[:, 0] - sx, pts[:, 1] - sy).min())
                if d < best_d:
                    best_d, best_cid = d, cid
            return get_mask(best_cid), best_cid
        ys, xs = np.where(patch_mask)
        if len(ys) == 0:
            return None, None
        px0, px1, py0, py1 = float(xs.min()), float(xs.max()), float(ys.min()), float(ys.max())
        best_cid, best_ov = None, 0
        for cid, (bx0, by0, bx1, by1, nv) in comp_bbox.items():
            if bx1 < px0 or bx0 > px1 or by1 < py0 or by0 > py1:
                continue
            imask = get_mask(cid)
            ov = int((imask & patch_mask).sum())
            if ov > best_ov:
                best_ov, best_cid = ov, cid
        if best_cid is None:
            return None, None
        return get_mask(best_cid), best_cid

    return match_island_for_patch, len(comp_verts)


def solve_laplace_roi(roi_rgb, roi_mask, iters=240, omega=1.78):
    """Multi-scale coarse-to-fine Red-Black SOR Laplace harmonic solver (C-infinity boundary fill)."""
    h, w, _ = roi_rgb.shape
    out = roi_rgb.copy()
    if h >= 32 and w >= 32:
        dh, dw = max(4, h // 4), max(4, w // 4)
        ys_c = np.linspace(0, h - 1, dh).astype(int)
        xs_c = np.linspace(0, w - 1, dw).astype(int)
        c_rgb = roi_rgb[np.ix_(ys_c, xs_c)].copy()
        c_m = roi_mask[np.ix_(ys_c, xs_c)].copy()
        if c_m.any() and (~c_m).any():
            c_rgb[c_m] = c_rgb[~c_m].mean(axis=0)
            cm_in = c_m.copy()
            cm_in[0, :] = False; cm_in[-1, :] = False; cm_in[:, 0] = False; cm_in[:, -1] = False
            for _ in range(180):
                avg = 0.25 * (c_rgb[:-2, 1:-1] + c_rgb[2:, 1:-1] + c_rgb[1:-1, :-2] + c_rgb[1:-1, 2:])
                c_rgb[1:-1, 1:-1] = np.where(cm_in[1:-1, 1:-1, None], avg, c_rgb[1:-1, 1:-1])
            up = resize_bilinear(c_rgb, h, w)
            out[roi_mask] = up[roi_mask]
        elif (~roi_mask).any():
            out[roi_mask] = roi_rgb[~roi_mask].mean(axis=0)
    elif (~roi_mask).any():
        out[roi_mask] = roi_rgb[~roi_mask].mean(axis=0)

    m_in = roi_mask.copy()
    m_in[0, :] = False; m_in[-1, :] = False; m_in[:, 0] = False; m_in[:, -1] = False
    if not m_in.any():
        return out
    yy, xx = np.indices((h - 2, w - 2))
    red = ((yy + xx) % 2 == 0) & m_in[1:-1, 1:-1]
    blk = ((yy + xx) % 2 == 1) & m_in[1:-1, 1:-1]
    for _ in range(iters):
        avg = 0.25 * (out[:-2, 1:-1] + out[2:, 1:-1] + out[1:-1, :-2] + out[1:-1, 2:])
        out[1:-1, 1:-1] = np.where(red[:, :, None], out[1:-1, 1:-1] + omega * (avg - out[1:-1, 1:-1]), out[1:-1, 1:-1])
        avg = 0.25 * (out[:-2, 1:-1] + out[2:, 1:-1] + out[1:-1, :-2] + out[1:-1, 2:])
        out[1:-1, 1:-1] = np.where(blk[:, :, None], out[1:-1, 1:-1] + omega * (avg - out[1:-1, 1:-1]), out[1:-1, 1:-1])
    return np.clip(out, 0.0, 1.0)


def rect_mask(H, W, u0, u1, v0, v1, coords="uv"):
    if coords == "px":
        x0, x1 = max(0, int(round(min(u0, u1)))), min(W, int(round(max(u0, u1))))
        y0, y1 = max(0, int(round(min(v0, v1)))), min(H, int(round(max(v0, v1))))
    else:
        u0, u1 = min(u0, u1), max(u0, u1)
        v0, v1 = min(v0, v1), max(v0, v1)
        x0, x1 = max(0, int(round(u0 * W))), min(W, int(round(u1 * W)))
        y0, y1 = max(0, int(round(v0 * H))), min(H, int(round(v1 * H)))
    m = np.zeros((H, W), dtype=bool)
    m[y0:y1, x0:x1] = True
    return m


def poly_mask(H, W, pts, coords="uv"):
    if coords == "px":
        xs = [float(p[0]) for p in pts]
        ys = [float(p[1]) for p in pts]
    else:
        xs = [float(p[0]) * W for p in pts]
        ys = [float(p[1]) * H for p in pts]
    x0, x1 = max(0, int(math.floor(min(xs)))), min(W, int(math.ceil(max(xs))) + 1)
    y0, y1 = max(0, int(math.floor(min(ys)))), min(H, int(math.ceil(max(ys))) + 1)
    gx, gy = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
    inside = np.zeros(gx.shape, dtype=bool)
    n = len(pts)
    for i in range(n):
        ax_, ay_ = xs[i], ys[i]
        bx, by = xs[(i + 1) % n], ys[(i + 1) % n]
        cond = ((ay_ > gy) != (by > gy)) & (gx < (bx - ax_) * (gy - ay_) / ((by - ay_) + 1e-12) + ax_)
        inside ^= cond
    m = np.zeros((H, W), dtype=bool)
    m[y0:y1, x0:x1] = inside
    return m


def build_cloth_guard(img_top, P, UV, mode="auto"):
    """Build pixel-level cloth mask protecting skin, bright white prints, and dark/metallic trim."""
    if mode == "none":
        return np.ones(img_top.shape[:2], dtype=bool)
    H, W = img_top.shape[:2]
    y_v = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
    x_v = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
    vc = img_top[y_v, x_v]
    lum_v = vc.mean(1)
    skin_v = ((vc[:, 0] - vc[:, 2]) > 0.08) & ((vc[:, 0] - vc[:, 1]) > 0.05) & (lum_v > 0.42)
    dom_sel = (~skin_v) & (lum_v > 0.12) & (lum_v < 0.93)
    ref_rgb = np.median(vc[dom_sel], axis=0) if dom_sel.any() else np.median(vc, axis=0)
    ref_sat = float(ref_rgb.max() - ref_rgb.min())

    px_lum = img_top.mean(axis=2)
    px_sat = img_top.max(axis=2) - img_top.min(axis=2)
    is_skin = ((img_top[:, :, 0] - img_top[:, :, 2]) > 0.08) & ((img_top[:, :, 0] - img_top[:, :, 1]) > 0.05) & (px_lum > 0.45)
    is_white_logo = (px_lum > 0.91) & (px_sat < 0.05)
    if ref_sat > 0.08:
        ref_n = ref_rgb / max(np.linalg.norm(ref_rgb), 1e-6)
        px_n = img_top / np.maximum(np.linalg.norm(img_top, axis=2, keepdims=True), 1e-6)
        cos_sim = (px_n * ref_n[None, None, :]).sum(axis=2)
        guard = (~is_skin) & (~is_white_logo) & (cos_sim > 0.945) & (px_sat > 0.04) & (px_lum > 0.06)
    else:
        guard = (~is_skin) & (px_sat < 0.14) & (px_lum > 0.04)
    return guard


def apply_inpaint_patch(img_buf, mask_full, valid_domain, shift_dx, shift_dy,
                        grain_strength=0.78, feather=5, label=""):
    """Island-locked multi-scale Red-Black SOR Laplace inpainting + clean neighbor weave transfer."""
    H, W = img_buf.shape[:2]
    m = mask_full & valid_domain
    if not m.any():
        return 0
    ys, xs = np.where(m)
    pad = max(28, feather * 3)
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    roi = img_buf[y0:y1, x0:x1].copy()
    rmask = m[y0:y1, x0:x1]
    rdom = valid_domain[y0:y1, x0:x1]
    clean_b = (~rmask) & rdom
    if not clean_b.any():
        return 0

    # Replace pixels outside valid_domain with outward-extrapolated clean boundary pixels
    # so dark UV gutters, skin strips, or sibling islands never leak into Dirichlet BCs.
    roi_in = roi.copy()
    if (~rdom).any():
        roi_ext = extrap_sub_outward(roi, clean_b, passes=32)
        roi_in[~rdom] = roi_ext[~rdom]
    filled = solve_laplace_roi(roi_in, rmask)

    if grain_strength > 0 and (shift_dx != 0 or shift_dy != 0):
        sy0 = np.clip(np.arange(y0, y1) + shift_dy, 0, H - 1)
        sx0 = np.clip(np.arange(x0, x1) + shift_dx, 0, W - 1)
        src = img_buf[np.ix_(sy0, sx0)].copy()
        src_ok = valid_domain[np.ix_(sy0, sx0)] & (~m[np.ix_(sy0, sx0)])
        if (~src_ok).any() and src_ok.any():
            src = extrap_sub_outward(src, src_ok, passes=20)
        src_hf = np.clip(src - box_blur_2d(src, 8), -0.06, 0.06)
        rebuilt = np.clip(filled + grain_strength * src_hf, 0.0, 1.0)
    else:
        rebuilt = filled

    w_b = box_blur_2d(rmask.astype(np.float32), feather)
    w_b = np.clip(np.maximum(w_b, rmask.astype(np.float32) * 0.94), 0.0, 1.0) * rdom.astype(np.float32)
    img_buf[y0:y1, x0:x1] = np.clip(roi * (1.0 - w_b[:, :, None]) + rebuilt * w_b[:, :, None], 0.0, 1.0)
    if label:
        print(f"  [inpaint] {label}: {int(m.sum())} px (ROI {x1 - x0}x{y1 - y0})")
    return int(m.sum())


def apply_directional_clone(img_buf, mask_full, valid_domain, shift_dx, shift_dy,
                            match_mode="sor", feather=7, label=""):
    """Island-locked directional tangent clone with horizontal / vertical / SOR low-freq matching.

    Use match_mode='horizontal' or 'vertical' near UV island borders (e.g. baked drawstring
    shadows on chest/pockets) so dark UV gutters or adjacent skin never contaminate the fill.
    Use match_mode='sor' along stitching lines (e.g. drop-shoulder double-stitching).
    """
    H, W = img_buf.shape[:2]
    m = mask_full & valid_domain
    if not m.any():
        return 0
    ys, xs = np.where(m)
    pad = max(32, feather * 3)
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    roi = img_buf[y0:y1, x0:x1].copy()
    rmask = m[y0:y1, x0:x1]
    rdom = valid_domain[y0:y1, x0:x1]
    h, w = rmask.shape

    sy0 = np.clip(np.arange(y0, y1) + shift_dy, 0, H - 1)
    sx0 = np.clip(np.arange(x0, x1) + shift_dx, 0, W - 1)
    donor = img_buf[np.ix_(sy0, sx0)].copy()
    donor_dom = valid_domain[np.ix_(sy0, sx0)]
    if (~donor_dom).any() and donor_dom.any():
        donor = extrap_sub_outward(donor, donor_dom, passes=24)

    if match_mode == "sor":
        clean_b = (~rmask) & rdom
        roi_in = roi.copy()
        if (~rdom).any() and clean_b.any():
            roi_ext = extrap_sub_outward(roi, clean_b, passes=32)
            roi_in[~rdom] = roi_ext[~rdom]
        tgt_low = solve_laplace_roi(roi_in, rmask)
        donor_low = box_blur_2d(donor, 12)
        cloned = np.clip(tgt_low + (donor - donor_low), 0.0, 1.0)
    elif match_mode == "horizontal":
        tgt_low = roi.copy()
        donor_low = box_blur_2d(donor, 10)
        for r in range(h):
            cols = np.where(rmask[r])[0]
            if len(cols) == 0:
                continue
            cL, cR = int(cols[0]), int(cols[-1])
            left_idx = [c for c in range(max(0, cL - 18), cL) if rdom[r, c] and not rmask[r, c]]
            right_idx = [c for c in range(cR + 1, min(w, cR + 19)) if rdom[r, c] and not rmask[r, c]]
            if left_idx and right_idx:
                vL = roi[r, left_idx].mean(axis=0)
                vR = roi[r, right_idx].mean(axis=0)
                t = np.linspace(0.0, 1.0, cR - cL + 1, dtype=np.float32)[:, None]
                tgt_low[r, cL:cR + 1] = vL * (1.0 - t) + vR * t
            elif left_idx:
                tgt_low[r, cL:cR + 1] = roi[r, left_idx].mean(axis=0)
            elif right_idx:
                tgt_low[r, cL:cR + 1] = roi[r, right_idx].mean(axis=0)
            else:
                tgt_low[r, cL:cR + 1] = donor_low[r, cL:cR + 1]
        mf_s = rmask.astype(np.float32)
        den = box_blur_2d(mf_s, 3)
        tgt_low = np.where(den[:, :, None] > 1e-4, box_blur_2d(tgt_low * mf_s[:, :, None], 3) / np.maximum(den[:, :, None], 1e-4), tgt_low)
        cloned = np.clip(tgt_low + (donor - donor_low), 0.0, 1.0)
    elif match_mode == "vertical":
        tgt_low = roi.copy()
        donor_low = box_blur_2d(donor, 10)
        for c in range(w):
            rows = np.where(rmask[:, c])[0]
            if len(rows) == 0:
                continue
            rT, rB = int(rows[0]), int(rows[-1])
            top_idx = [r for r in range(max(0, rT - 18), rT) if rdom[r, c] and not rmask[r, c]]
            bot_idx = [r for r in range(rB + 1, min(h, rB + 19)) if rdom[r, c] and not rmask[r, c]]
            if top_idx and bot_idx:
                vT = roi[top_idx, c].mean(axis=0)
                vB = roi[bot_idx, c].mean(axis=0)
                t = np.linspace(0.0, 1.0, rB - rT + 1, dtype=np.float32)[:, None]
                tgt_low[rT:rB + 1, c] = vT * (1.0 - t) + vB * t
            elif top_idx:
                tgt_low[rT:rB + 1, c] = roi[top_idx, c].mean(axis=0)
            elif bot_idx:
                tgt_low[rT:rB + 1, c] = roi[bot_idx, c].mean(axis=0)
            else:
                tgt_low[rT:rB + 1, c] = donor_low[rT:rB + 1, c]
        mf_s = rmask.astype(np.float32)
        den = box_blur_2d(mf_s, 3)
        tgt_low = np.where(den[:, :, None] > 1e-4, box_blur_2d(tgt_low * mf_s[:, :, None], 3) / np.maximum(den[:, :, None], 1e-4), tgt_low)
        cloned = np.clip(tgt_low + (donor - donor_low), 0.0, 1.0)
    else:
        cloned = donor

    w_b = box_blur_2d(rmask.astype(np.float32), feather)
    w_b = np.where(rmask, np.clip(w_b * 1.6, 0.0, 1.0), w_b * 0.45) * rdom.astype(np.float32)
    img_buf[y0:y1, x0:x1] = np.clip(roi * (1.0 - w_b[:, :, None]) + cloned * w_b[:, :, None], 0.0, 1.0)
    if label:
        print(f"  [clone/{match_mode}] {label}: {int(m.sum())} px shift=({shift_dx},{shift_dy})")
    return int(m.sum())


def apply_denoise_band(img_buf, mask_full, valid_domain, shift_dx, shift_dy,
                       r_coarse=14, feather=14, grain_strength=0.72, label=""):
    H, W = img_buf.shape[:2]
    m = mask_full & valid_domain
    if not m.any():
        return 0
    ys, xs = np.where(m)
    pad = 28
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    roi = img_buf[y0:y1, x0:x1].copy()
    rmask = m[y0:y1, x0:x1]
    rdom = valid_domain[y0:y1, x0:x1]
    low_fold = box_blur_2d(roi, r_coarse)

    sy0 = np.clip(np.arange(y0, y1) + shift_dy, 0, H - 1)
    sx0 = np.clip(np.arange(x0, x1) + shift_dx, 0, W - 1)
    src = img_buf[np.ix_(sy0, sx0)]
    src_ok = valid_domain[np.ix_(sy0, sx0)] & (~m[np.ix_(sy0, sx0)])
    src_hf = np.clip(src - box_blur_2d(src, 8), -0.045, 0.045) * src_ok[:, :, None].astype(np.float32)

    rebuilt = np.clip(low_fold + grain_strength * src_hf, 0.0, 1.0)
    w_b = box_blur_2d(rmask.astype(np.float32), feather) * rdom.astype(np.float32)
    img_buf[y0:y1, x0:x1] = np.clip(roi * (1.0 - w_b[:, :, None]) + rebuilt * w_b[:, :, None], 0.0, 1.0)
    if label:
        print(f"  [denoise] {label}: {int(m.sum())} px")
    return int(m.sum())


def parse_box(s):
    vals = [float(x) for x in s.split(",")]
    if len(vals) != 6:
        raise ValueError(f"Expected 6 comma-separated floats xmin,xmax,ymin,ymax,zmin,zmax; got {s}")
    return vals


def in_any_box(pts, boxes, mirror_x=False):
    if not boxes:
        return np.zeros(len(pts), dtype=bool)
    m = np.zeros(len(pts), dtype=bool)
    px = np.abs(pts[:, 0]) if mirror_x else pts[:, 0]
    for x0, x1, y0, y1, z0, z1 in boxes:
        m |= (px >= x0) & (px <= x1) & (pts[:, 1] >= y0) & (pts[:, 1] <= y1) & (pts[:, 2] >= z0) & (pts[:, 2] <= z1)
    return m


def build_welded_graph(P, IDX):
    keys = np.round(P * 2000).astype(np.int64)
    pos_map, v2u, u2vs = {}, np.zeros(len(P), dtype=np.int32), defaultdict(list)
    for i, k in enumerate(map(tuple, keys)):
        if k not in pos_map:
            pos_map[k] = len(pos_map)
        u = pos_map[k]
        v2u[i] = u
        u2vs[u].append(i)
    n_u = len(pos_map)
    adj = defaultdict(set)
    for a, b, c in v2u[IDX]:
        a, b, c = int(a), int(b), int(c)
        if a != b: adj[a].add(b); adj[b].add(a)
        if b != c: adj[b].add(c); adj[c].add(b)
        if c != a: adj[c].add(a); adj[a].add(c)
    Pu = np.zeros((n_u, 3), dtype=np.float64)
    for u, vs in u2vs.items():
        Pu[u] = P[vs[0]]
    return n_u, v2u, u2vs, adj, Pu


def find_material_primitives(J, mat_idx):
    """Return (primary_prim, sibling_prims_with_names) for all primitives sharing mat_idx."""
    found = []
    for m in J["meshes"]:
        mname = m.get("name", "<unnamed>")
        for pr in m["primitives"]:
            if pr.get("material") == mat_idx:
                n = J["accessors"][pr["attributes"]["POSITION"]]["count"]
                found.append((n, mname, pr))
    if not found:
        raise SystemExit(f"No primitive found for material index {mat_idx}")
    found.sort(key=lambda r: -r[0])
    primary = found[0][2]
    siblings = [(mname, n, pr) for n, mname, pr in found[1:]]
    return primary, siblings


def detect_normal_spikes(P, NRM, IDX, dot_thresh=0.25):
    """Find triangles whose stored vertex normal diverges steeply or flips vs geometric face normal."""
    fn = np.cross(P[IDX[:, 1]] - P[IDX[:, 0]], P[IDX[:, 2]] - P[IDX[:, 0]])
    fn_len = np.linalg.norm(fn, axis=1, keepdims=True)
    fn_u = fn / np.maximum(fn_len, 1e-12)
    vn = NRM[IDX].sum(axis=1)
    vn_u = vn / np.maximum(np.linalg.norm(vn, axis=1, keepdims=True), 1e-12)
    dots = (fn_u * vn_u).sum(axis=1)
    valid_tri = fn_len[:, 0] > 1e-10
    bad_tri_idx = np.where(valid_tri & (dots < dot_thresh))[0]
    return bad_tri_idx, dots, fn


def main():
    ap = argparse.ArgumentParser(description="General 4K VRM garment UV-seam, island-locked patch, symmetry, and contact-normal repair")
    ap.add_argument("src", help="Input .vrm file")
    ap.add_argument("dst", nargs="?", help="Output .vrm file (omit when using --diagnose only)")
    ap.add_argument("--material", default="Material_upper_body", help="Target material name")
    ap.add_argument("--gain", help="Optional delight gain map PNG/WebP (e.g. looks/cowboy/hoodie.png)")
    ap.add_argument("--gain-neutral", type=float, default=0.50288646, help="Neutral value in delight gain map")
    ap.add_argument("--gain-space", choices=["linear", "srgb"], default="linear",
                    help="Color space for base*gain multiplication (default: linear, matches WebGL/Three.js)")
    ap.add_argument("--cloth-guard", choices=["auto", "none"], default="auto", help="Protect skin/white prints/metal")
    ap.add_argument("--patches", help="JSON file of 2D UV inpaint/clone/denoise patches")
    ap.add_argument("--no-island-lock", action="store_true", help="Disable per-UV-island isolation during 2D patching")
    ap.add_argument("--seam-blend", action="store_true", help="3D cross-UV-seam full-RGB harmonic harmonization")
    ap.add_argument("--seam-passes", type=int, default=2, help="Number of iterative cross-seam harmonization passes (default: 2)")
    ap.add_argument("--seam-thresh", type=float, default=0.045, help="Min effective-RGB jump to treat as broken UV seam")
    ap.add_argument("--seam-hops", type=int, default=5, help="Graph hops to feather seam harmonization")
    ap.add_argument("--seam-box", action="append", default=[], help="Optional 3D box(es) to restrict --seam-blend")
    ap.add_argument("--seam-mirror", action="store_true", help="Treat --seam-box X range as |x|")
    ap.add_argument("--mirror-sym", action="store_true", help="3D L/R mirror symmetry harmonization inside --mirror-box")
    ap.add_argument("--mirror-box", action="append", default=[], help="Box xmin,xmax,ymin,ymax,zmin,zmax for mirror symmetry")
    ap.add_argument("--protect-box", action="append", default=[], help="3D box xmin,xmax,ymin,ymax,zmin,zmax to keep untouched")
    ap.add_argument("--smooth-normals-box", action="append", default=[],
                    help="Box xmin,xmax,ymin,ymax,zmin,zmax to smooth steep/flipped contact vertex normals")
    ap.add_argument("--smooth-normals-mirror", action="store_true", help="Treat --smooth-normals-box X range as |x|")
    ap.add_argument("--normal-dot-thresh", type=float, default=0.25,
                    help="Face/vertex normal dot threshold below which contact normals are flagged/smoothed")
    ap.add_argument("--diagnose", action="store_true", help="Print UV-seam jump, mirror-symmetry, sibling-mesh & normal-spike audit")
    ap.add_argument("--heatmap", help="Optional path to save 1024x1024 UV local-anomaly heatmap PNG")
    ap.add_argument("--quality", type=int, default=95, help="Output JPEG quality (default: 95)")
    args = ap.parse_args()

    J, BIN = load_glb(args.src)
    mat_idx = next((i for i, m in enumerate(J["materials"]) if m.get("name") == args.material), None)
    if mat_idx is None:
        sub = [i for i, m in enumerate(J["materials"]) if args.material in (m.get("name") or "")]
        if len(sub) == 1:
            mat_idx = sub[0]
        else:
            avail = [m.get("name") for m in J["materials"]]
            raise SystemExit(f"Material not found: {args.material}. Available: {avail}")

    prim, sibling_prims = find_material_primitives(J, mat_idx)
    P = read_accessor(J, BIN, prim["attributes"]["POSITION"]).astype(np.float64)
    NRM = read_accessor(J, BIN, prim["attributes"]["NORMAL"]).astype(np.float64) if "NORMAL" in prim["attributes"] else None
    UV = read_accessor(J, BIN, prim["attributes"]["TEXCOORD_0"]).astype(np.float64)
    IDX = read_accessor(J, BIN, prim["indices"]).reshape(-1, 3).astype(np.int32)

    tex_i = J["materials"][mat_idx]["pbrMetallicRoughness"]["baseColorTexture"]["index"]
    img_i = J["textures"][tex_i]["source"]
    bv = J["bufferViews"][J["images"][img_i]["bufferView"]]
    img_bytes = bytes(BIN[bv.get("byteOffset", 0):bv.get("byteOffset", 0) + bv["byteLength"]])
    img_orig = decode_image_topdown(img_bytes)
    H, W = img_orig.shape[:2]

    if args.gain and os.path.exists(args.gain):
        g_raw = decode_image_topdown(open(args.gain, "rb").read())
        g4k = resize_bilinear(g_raw, H, W)
        if args.gain_space == "linear":
            gain_lin = np.clip(s2l(g4k) / args.gain_neutral, 0.35, 3.0).astype(np.float32)
        else:
            gain_lin = np.clip(g4k / args.gain_neutral, 0.50, 2.5).astype(np.float32)
    else:
        gain_lin = np.ones((H, W, 3), dtype=np.float32)

    def to_eff(base_rgb):
        if args.gain_space == "linear":
            return l2s(s2l(base_rgb) * gain_lin)
        return np.clip(base_rgb * gain_lin, 0.0, 1.0).astype(np.float32)

    def from_eff(eff_rgb):
        if args.gain_space == "linear":
            return l2s(np.clip(s2l(eff_rgb) / np.maximum(gain_lin, 0.1), 0.0, 1.0))
        return np.clip(eff_rgb / np.maximum(gain_lin, 0.25), 0.0, 1.0).astype(np.float32)

    n_u, v2u, u2vs, adj, Pu = build_welded_graph(P, IDX)
    eff_orig = to_eff(img_orig)
    cloth_guard = build_cloth_guard(eff_orig, P, UV, mode=args.cloth_guard)
    protect_boxes = [parse_box(b) for b in args.protect_box]
    mirror_boxes = [parse_box(b) for b in args.mirror_box]
    seam_boxes = [parse_box(b) for b in args.seam_box]
    smooth_n_boxes = [parse_box(b) for b in args.smooth_normals_box]

    # Build sibling-mesh protection mask (e.g. drawstrings/ribbons sharing garment material)
    sibling_uv = np.zeros((H, W), dtype=bool)
    for _, _, spr in sibling_prims:
        suv = read_accessor(J, BIN, spr["attributes"]["TEXCOORD_0"]).astype(np.float64)
        sidx = read_accessor(J, BIN, spr["indices"]).reshape(-1, 3).astype(np.int32)
        sibling_uv |= rasterize_uv_mask(H, W, suv, sidx)

    if args.diagnose:
        yv = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
        xv = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
        ve = eff_orig[yv, xv]
        vg = cloth_guard[yv, xv]
        jumps = []
        for u, vs in u2vs.items():
            cv = [vi for vi in vs if vg[vi]]
            if len(cv) >= 2:
                de = float(np.abs(ve[cv].max(0) - ve[cv].min(0)).max())
                if de > args.seam_thresh:
                    jumps.append((de, Pu[u], [(round(float(UV[vi, 0]), 3), round(float(UV[vi, 1]), 3), round(float(ve[vi].mean()), 3)) for vi in cv]))
        jumps.sort(key=lambda x: -x[0])
        print(f"[DIAG] {args.material}: verts={len(P)}, welded={n_u}, tex={W}x{H}, cloth_guard={100*cloth_guard.mean():.1f}%, gain_space={args.gain_space}")
        if sibling_prims:
            sib_desc = ", ".join(f"{nm}({nv}v)" for nm, nv, _ in sibling_prims)
            print(f"[DIAG] Sibling sub-meshes sharing {args.material}: {sib_desc}")
            print("       -> Inspect underlying cloth with sibling meshes hidden/swung aside for baked ghost shadows!")
        print(f"[DIAG] UV-seam effective-RGB cliffs > {args.seam_thresh}: {len(jumps)}")
        for de, p0, items in jumps[:15]:
            print(f"  dEff={de:.3f} pos=({p0[0]:+.3f},{p0[1]:.3f},{p0[2]:+.3f}) {items}")
        for bi, box in enumerate(mirror_boxes):
            sel = in_any_box(P, [box]) & vg
            r_idx = np.where(sel & (P[:, 0] < -0.005))[0]
            l_idx = np.where(sel & (P[:, 0] > +0.005))[0]
            if len(r_idx) and len(l_idx):
                pm = P[r_idx].copy(); pm[:, 0] *= -1
                nn = np.argmin(np.linalg.norm(pm[:, None, :] - P[l_idx][None, :, :], axis=2), axis=1)
                diff = ve[r_idx].mean(1) - ve[l_idx[nn]].mean(1)
                print(f"[DIAG] Mirror box #{bi} L/R eff-lum diff (R-L): mean={diff.mean():+.3f}, p10={np.percentile(diff,10):+.3f}, p90={np.percentile(diff,90):+.3f}, min={diff.min():+.3f}, max={diff.max():+.3f}")
        if NRM is not None:
            bad_tris, dots, _ = detect_normal_spikes(P, NRM, IDX, dot_thresh=args.normal_dot_thresh)
            print(f"[DIAG] Steep/flipped contact normals (dot < {args.normal_dot_thresh}): {len(bad_tris)} tris")
            if len(bad_tris):
                tc = P[IDX[bad_tris]].mean(axis=1)
                order = np.argsort(dots[bad_tris])
                for k in order[:10]:
                    ti_b = bad_tris[k]
                    c = tc[k]
                    print(f"  dot={dots[ti_b]:+.3f} tri={ti_b} cen=({c[0]:+.3f},{c[1]:.3f},{c[2]:+.3f})")
        if args.heatmap:
            step = max(1, W // 1024)
            lum1k = eff_orig[::step, ::step].mean(2)
            diff1k = lum1k - box_blur_2d(lum1k, 28)
            vis = np.stack([
                np.clip(0.5 + diff1k * 5.0, 0, 1),
                np.clip(0.5 - np.abs(diff1k) * 3.0, 0, 1),
                np.clip(0.5 - diff1k * 5.0, 0, 1),
            ], axis=2)
            open(args.heatmap, "wb").write(encode_image_topdown(vis, fmt="PNG"))
            print(f"[DIAG] Saved UV anomaly heatmap: {args.heatmap}")
        if not args.dst:
            return

    if not args.dst:
        raise SystemExit("Output path dst is required unless --diagnose only")

    eff = eff_orig.copy()
    all_primary_uv = rasterize_uv_mask(H, W, UV, IDX)
    all_mat_uv = all_primary_uv | sibling_uv
    edited_islands = {}

    # ---------- STAGE A: Island-Locked 2D Inpainting, Directional Cloning & Denoising ----------
    if args.patches:
        match_island, n_islands = build_uv_island_partition(H, W, UV, IDX)
        print(f"[STAGE A] UV islands={n_islands}, sibling_protected_px={int(sibling_uv.sum())}")
        spec = json.load(open(args.patches, encoding="utf-8"))
        patch_list = spec if isinstance(spec, list) else spec.get("patches", [])
        for p in patch_list:
            coords = p.get("coords", "uv")
            if "poly" in p:
                mask = poly_mask(H, W, p["poly"], coords=coords)
            elif "rect" in p:
                mask = rect_mask(H, W, *p["rect"], coords=coords)
            else:
                continue
            dx, dy = p.get("shift", [0, 0])
            op = p.get("op", "inpaint")
            use_island = (not args.no_island_lock) and bool(p.get("island_lock", True))
            use_guard = bool(p.get("cloth_guard", op != "clone"))
            dom = cloth_guard if use_guard else np.ones((H, W), dtype=bool)
            dom = dom & (~sibling_uv)
            if use_island:
                seed_px = tuple(p["island_seed"]) if "island_seed" in p else None
                imask, cid = match_island(mask, seed_px=seed_px)
                if imask is not None:
                    dom = dom & imask
                    edited_islands[cid] = imask
            if op == "denoise":
                apply_denoise_band(eff, mask, dom, int(dx), int(dy),
                                   r_coarse=int(p.get("r_coarse", 14)),
                                   feather=int(p.get("feather", 14)),
                                   grain_strength=float(p.get("grain_strength", 0.72)),
                                   label=p.get("name", "denoise"))
            elif op == "clone":
                apply_directional_clone(eff, mask, dom, int(dx), int(dy),
                                        match_mode=p.get("match_mode", "sor"),
                                        feather=int(p.get("feather", 7)),
                                        label=p.get("name", "clone"))
            else:
                apply_inpaint_patch(eff, mask, dom, int(dx), int(dy),
                                    grain_strength=float(p.get("grain_strength", 0.78)),
                                    feather=int(p.get("feather", 5)),
                                    label=p.get("name", "inpaint"))

    # ---------- STAGE B: Multi-Pass 3D Cross-UV-Seam Full-RGB Harmonization & L/R Mirror Symmetry ----------
    if args.seam_blend or args.mirror_sym:
        n_passes = max(1, args.seam_passes) if args.seam_blend else 1
        yv = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
        xv = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
        v_prot = in_any_box(P, protect_boxes)
        v_in_seam = in_any_box(P, seam_boxes, mirror_x=args.seam_mirror) if seam_boxes else np.ones(len(P), dtype=bool)
        is_cloth_v = cloth_guard[yv, xv] & (~v_prot)

        for pass_i in range(n_passes):
            eff_low = box_blur_2d(eff, 14)
            v_eff = eff_low[yv, xv]

            cloth_u = np.zeros(n_u, dtype=bool)
            in_seam_u = np.zeros(n_u, dtype=bool)
            eff_u = np.zeros((n_u, 3), dtype=np.float64)
            seam_jump_u = np.zeros(n_u, dtype=np.float64)
            for u, vs in u2vs.items():
                cv = [vi for vi in vs if is_cloth_v[vi]]
                if not cv:
                    continue
                cloth_u[u] = True
                in_seam_u[u] = any(v_in_seam[vi] for vi in cv)
                vals = v_eff[cv]
                if len(vals) >= 2:
                    seam_jump_u[u] = float(np.abs(vals.max(0) - vals.min(0)).max())
                    eff_u[u] = np.median(vals, axis=0)
                else:
                    eff_u[u] = vals[0]

            seam_w = np.zeros(n_u, dtype=np.float64)
            if args.seam_blend:
                seeds = [u for u in np.where(cloth_u & in_seam_u)[0] if seam_jump_u[u] > args.seam_thresh]
                hops = np.full(n_u, 99, dtype=np.int32)
                q = deque()
                for u in seeds:
                    hops[u] = 0
                    q.append(u)
                max_h = max(1, args.seam_hops)
                while q:
                    cur = q.popleft()
                    if hops[cur] >= max_h:
                        continue
                    for nb in adj[cur]:
                        if cloth_u[nb] and hops[nb] > hops[cur] + 1:
                            hops[nb] = hops[cur] + 1
                            q.append(nb)
                for u in np.where(hops <= max_h)[0]:
                    seam_w[u] = math.exp(-((hops[u] / max(max_h * 0.48, 1.0)) ** 2))
                max_j = float(seam_jump_u[cloth_u & in_seam_u].max()) if (cloth_u & in_seam_u).any() else 0.0
                print(f"  [seam-blend pass {pass_i + 1}/{n_passes}] {len(seeds)} seam verts -> {int((seam_w > 0.02).sum())} welded verts (max_jump={max_j*255:.1f}/255)")

            sym_w = np.zeros(n_u, dtype=np.float64)
            run_sym = args.mirror_sym and mirror_boxes and (pass_i == n_passes - 1)
            if run_sym:
                for x0, x1, y0, y1, z0, z1 in mirror_boxes:
                    pad = 0.020
                    w_b = (smoothstep((Pu[:, 0] - (x0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 0] - x1) / pad))
                           * smoothstep((Pu[:, 1] - (y0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 1] - y1) / pad))
                           * smoothstep((Pu[:, 2] - (z0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 2] - z1) / pad)))
                    sym_w = np.maximum(sym_w, w_b)

            if (seam_w <= 0.02).all() and (sym_w <= 0.02).all():
                break

            eff_3d = eff_u.copy()
            c_idx = [u for u in np.where(cloth_u)[0] if len(adj[u]) >= 2]
            for _ in range(32):
                en = eff_3d.copy()
                for u in c_idx:
                    prob = max(seam_w[u], sym_w[u] * 0.85)
                    if prob < 0.02:
                        continue
                    nbs = [nb for nb in adj[u] if cloth_u[nb]]
                    if nbs:
                        w_nb = 0.28 + 0.56 * prob
                        en[u] = (1.0 - w_nb) * eff_3d[u] + w_nb * eff_3d[nbs].mean(0)
                eff_3d = en

            if run_sym and (sym_w > 0.05).any():
                sym_us = np.where(cloth_u & (sym_w > 0.05))[0]
                sym_pts = Pu[sym_us]
                eff_sym = eff_3d.copy()
                for u in sym_us:
                    mir = np.array([-Pu[u, 0], Pu[u, 1], Pu[u, 2]])
                    dists = np.linalg.norm(sym_pts - mir, axis=1)
                    mu = sym_us[int(np.argmin(dists))]
                    if dists.min() < 0.018:
                        c1, c2 = eff_3d[u], eff_3d[mu]
                        m1, m2 = c1.mean(), c2.mean()
                        if m1 < m2 * 0.88:
                            tgt = 0.28 * c1 + 0.72 * c2
                        elif m2 < m1 * 0.88:
                            tgt = 0.72 * c1 + 0.28 * c2
                        else:
                            tgt = 0.50 * (c1 + c2)
                        eff_sym[u] = (1.0 - sym_w[u]) * eff_3d[u] + sym_w[u] * tgt
                eff_3d = eff_sym
                for _ in range(12):
                    en = eff_3d.copy()
                    for u in sym_us:
                        nbs = [nb for nb in adj[u] if cloth_u[nb]]
                        if nbs:
                            en[u] = 0.55 * eff_3d[u] + 0.45 * eff_3d[nbs].mean(0)
                    eff_3d = en
                print(f"  [mirror-sym] symmetrized {len(sym_us)} welded verts")

            strength_u = np.zeros(n_u, dtype=np.float64)
            for u in np.where(cloth_u)[0]:
                cv = [vi for vi in u2vs[u] if is_cloth_v[vi]]
                max_dev = float(np.max(np.abs(v_eff[cv] - eff_3d[u])))
                s_seam = seam_w[u] * (0.45 + 0.53 * smoothstep((max_dev - 0.015) / 0.075))
                s_sym = sym_w[u] * (0.30 + 0.65 * smoothstep((max_dev - 0.025) / 0.09))
                strength_u[u] = min(0.98, max(s_seam, s_sym))

            target_eff_map = np.zeros((H, W, 3), dtype=np.float32)
            strength_map = np.zeros((H, W), dtype=np.float32)
            weight_acc = np.zeros((H, W), dtype=np.float32)
            for a, b, c in IDX:
                a, b, c = int(a), int(b), int(c)
                ua, ub, uc = int(v2u[a]), int(v2u[b]), int(v2u[c])
                if not (cloth_u[ua] and cloth_u[ub] and cloth_u[uc]):
                    continue
                sa, sb, sc = strength_u[ua], strength_u[ub], strength_u[uc]
                if max(sa, sb, sc) < 0.02:
                    continue
                tri_uv = UV[[a, b, c]]
                pts = np.stack([tri_uv[:, 0] * (W - 1), tri_uv[:, 1] * (H - 1)], axis=1)
                ctr = pts.mean(0)
                dv = pts - ctr
                dl = np.maximum(np.linalg.norm(dv, axis=1, keepdims=True), 1e-6)
                pts_p = pts + (dv / dl) * 3.5
                x0, x1 = max(0, int(math.floor(pts_p[:, 0].min()))), min(W - 1, int(math.ceil(pts_p[:, 0].max())))
                y0, y1 = max(0, int(math.floor(pts_p[:, 1].min()))), min(H - 1, int(math.ceil(pts_p[:, 1].max())))
                if x1 < x0 or y1 < y0 or (x1 - x0) * (y1 - y0) > 90000:
                    continue
                xs, ys = np.meshgrid(np.arange(x0, x1 + 1), np.arange(y0, y1 + 1))
                (ax_, ay_), (bx, by), (cx, cy) = pts_p
                den = (by - cy) * (ax_ - cx) + (cx - bx) * (ay_ - cy)
                if abs(den) < 1e-6:
                    continue
                l1 = ((by - cy) * (xs - cx) + (cx - bx) * (ys - cy)) / den
                l2 = ((cy - ay_) * (xs - cx) + (ax_ - cx) * (ys - cy)) / den
                ins = (l1 >= -0.02) & (l2 >= -0.02) & (1.0 - l1 - l2 >= -0.02)
                if not ins.any():
                    continue
                (oax, oay), (obx, oby), (ocx, ocy) = pts
                oden = (oby - ocy) * (oax - ocx) + (ocx - obx) * (oay - ocy)
                if abs(oden) > 1e-6:
                    b1 = np.clip(((oby - ocy) * (xs[ins] - ocx) + (ocx - obx) * (ys[ins] - ocy)) / oden, 0.0, 1.0)
                    b2 = np.clip(((ocy - oay) * (xs[ins] - ocx) + (oax - ocx) * (ys[ins] - ocy)) / oden, 0.0, 1.0)
                    b3 = np.clip(1.0 - b1 - b2, 0.0, 1.0)
                    bs = np.maximum(b1 + b2 + b3, 1e-6)
                    b1, b2, b3 = b1 / bs, b2 / bs, b3 / bs
                else:
                    b1 = b2 = b3 = np.full(int(ins.sum()), 1.0 / 3.0)
                iy, ix = ys[ins], xs[ins]
                target_eff_map[iy, ix] += (b1[:, None] * eff_3d[ua] + b2[:, None] * eff_3d[ub] + b3[:, None] * eff_3d[uc]).astype(np.float32)
                strength_map[iy, ix] += (b1 * sa + b2 * sb + b3 * sc).astype(np.float32)
                weight_acc[iy, ix] += 1.0

            valid_px = weight_acc > 0
            if valid_px.any():
                valid_f = valid_px.astype(np.float32)
                target_eff_map[valid_px] /= weight_acc[valid_px, None]
                strength_map[valid_px] /= weight_acc[valid_px]
                # Normalized convolution keeps FULL strength up to 0 px UV borders & extrapolates past edges!
                v_blur = box_blur_2d(valid_f, 10)
                valid_ext = (v_blur > 0.02) & (~sibling_uv)
                target_eff_smooth = box_blur_2d(target_eff_map * valid_f[:, :, None], 10) / np.maximum(v_blur[:, :, None], 1e-4)
                strength_smooth = box_blur_2d(strength_map * valid_f, 10) / np.maximum(v_blur, 1e-4)

                low_eff = box_blur_2d(eff, 16)
                hi_ratio = np.clip(eff / np.maximum(low_eff, 0.08), 0.78, 1.24)
                rebuilt_eff = np.clip(target_eff_smooth * hi_ratio, 0.0, 1.0)
                edit_w = np.clip(strength_smooth, 0.0, 0.98) * cloth_guard.astype(np.float32) * valid_ext.astype(np.float32)
                eff = eff * (1.0 - edit_w[:, :, None]) + rebuilt_eff * edit_w[:, :, None]

    # ---------- STAGE C: Safe Per-Island 28px UV Gutter Extrapolation ----------
    if edited_islands:
        for cid, imask in edited_islands.items():
            extrapolate_island_border(eff, imask, all_mat_uv, passes=28)
        print(f"  [border-extrap] extrapolated {len(edited_islands)} edited UV islands (28px, sibling-safe)")

    # ---------- STAGE D: Contact-Edge Steep / Flipped Vertex-Normal Smoothing ----------
    if smooth_n_boxes and NRM is not None:
        tc = P[IDX].mean(axis=1)
        in_nb = in_any_box(tc, smooth_n_boxes, mirror_x=args.smooth_normals_mirror)
        bad_tris, _, fn_all = detect_normal_spikes(P, NRM, IDX, dot_thresh=args.normal_dot_thresh)
        sel_bad = bad_tris[in_nb[bad_tris]]
        bad_verts = np.unique(IDX[sel_bad]) if len(sel_bad) else np.array([], dtype=np.int32)
        if len(bad_verts):
            v_fn = np.zeros_like(NRM)
            for ti_k, (a, b, c) in enumerate(IDX):
                v_fn[a] += fn_all[ti_k]
                v_fn[b] += fn_all[ti_k]
                v_fn[c] += fn_all[ti_k]
            nrm_new = NRM.copy()
            for v in bad_verts:
                u = int(v2u[v])
                s = sum(v_fn[vi] for vi in u2vs[u])
                ln = np.linalg.norm(s)
                if ln > 1e-10:
                    nrm_new[v] = s / ln
            write_accessor_vec3(J, BIN, prim["attributes"]["NORMAL"], nrm_new)
            print(f"  [smooth-normals] smoothed {len(bad_verts)} steep/flipped vertices ({len(sel_bad)} tris)")
        else:
            print("  [smooth-normals] 0 steep/flipped contact vertices in target box(es)")

    img = from_eff(eff)
    changed = int((np.abs(img - img_orig).max(axis=2) > 0.02).sum())
    jpg_bytes = encode_image_topdown(img, fmt="JPEG", quality=args.quality)
    off = len(BIN)
    off += (4 - off % 4) % 4
    BIN.extend(b"\0" * (off - len(BIN)))
    BIN.extend(jpg_bytes)
    J["bufferViews"].append({"buffer": 0, "byteOffset": off, "byteLength": len(jpg_bytes)})
    J["images"][img_i]["bufferView"] = len(J["bufferViews"]) - 1
    J["images"][img_i]["mimeType"] = "image/jpeg"
    write_glb(args.dst, J, BIN)
    print(f"TEXTURE_SEAM_OK {args.dst} modified_texels={changed}")


if __name__ == "__main__":
    main()
