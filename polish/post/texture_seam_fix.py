"""General-purpose 4K VRM garment texture seam, patch, and symmetry repair tool.

Solves four recurring Tripo / AI-projected garment texture defects without destroying
high-frequency fabric weave, double-stitching, prints, skin, or metal accessories:
  1. --diagnose       Audit UV-seam effective-RGB cliffs (base * delight gain),
                      3D left/right mirror color asymmetry, and optional anomaly heatmap.
  2. --patches JSON   2D multi-scale Red-Black SOR Laplace harmonic inpainting + neighbor
                      high-frequency grain transfer (for rectangular stamps / jagged UV walls)
                      and coarse-burlap grain equalization (keeping 3D fold shading).
  3. --seam-blend     Automatic 3D cross-UV-seam full-RGB effective-color harmonization
                      (5-hop BFS attenuation + 32-pass harmonic diffusion + normalized
                      convolution border extrapolation to prevent GPU bilinear seam bleed).
  4. --mirror-sym     3D left-right mirror low-frequency color symmetry across symmetric
                      garment regions (e.g. back torso / under-hood contact) while preserving
                      original high-frequency fabric grain.

Runs with standard Python 3 (numpy + Pillow) or inside Blender Python (bpy fallback).
Preserves 100% of VRM 1.0 extensions, SpringBone, MToon, morph targets, and vertex indices.

Examples:
  # 1. Diagnose UV-seam color cliffs & mirror asymmetry on any garment material:
  python3 texture_seam_fix.py IN.vrm --diagnose --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --mirror-box=-0.17,0.17,1.15,1.35,-0.15,-0.06 \\
      --heatmap /tmp/anomaly.png

  # 2. Automatic cross-seam full-RGB harmonization + back L/R mirror symmetry:
  python3 texture_seam_fix.py IN.vrm OUT.vrm --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --seam-blend --mirror-sym \\
      --mirror-box=-0.17,0.17,1.15,1.35,-0.15,-0.06

  # 3. Combine declarative 2D UV patches + cross-seam blend + mirror symmetry:
  python3 texture_seam_fix.py IN.vrm OUT.vrm --material Material_upper_body \\
      --gain looks/cowboy/hoodie.png --patches patches.json --seam-blend --mirror-sym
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
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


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
        im = Image.fromarray(rgb_u8, mode="RGB")
        if fmt == "JPEG":
            im.save(buf, format="JPEG", quality=quality)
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


def solve_laplace_roi(roi_rgb, roi_mask, iters=220, omega=1.72):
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


def rect_mask(H, W, u0, u1, v0, v1):
    u0, u1 = min(u0, u1), max(u0, u1)
    v0, v1 = min(v0, v1), max(v0, v1)
    m = np.zeros((H, W), dtype=bool)
    x0, x1 = max(0, int(round(u0 * W))), min(W, int(round(u1 * W)))
    y0, y1 = max(0, int(round(v0 * H))), min(H, int(round(v1 * H)))
    m[y0:y1, x0:x1] = True
    return m


def poly_mask(H, W, uv_pts):
    xs = [p[0] * W for p in uv_pts]
    ys = [p[1] * H for p in uv_pts]
    x0, x1 = max(0, int(math.floor(min(xs)))), min(W, int(math.ceil(max(xs))) + 1)
    y0, y1 = max(0, int(math.floor(min(ys)))), min(H, int(math.ceil(max(ys))) + 1)
    gx, gy = np.meshgrid(np.arange(x0, x1) + 0.5, np.arange(y0, y1) + 0.5)
    inside = np.zeros(gx.shape, dtype=bool)
    n = len(uv_pts)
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
    # Sample dominant garment color from mid-torso/sleeve vertices (avoiding skin-like warm tones)
    y_v = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
    x_v = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
    vc = img_top[y_v, x_v]
    sat_v = vc.max(1) - vc.min(1)
    lum_v = vc.mean(1)
    skin_v = ((vc[:, 0] - vc[:, 2]) > 0.08) & ((vc[:, 0] - vc[:, 1]) > 0.05) & (lum_v > 0.42)
    dom_sel = (~skin_v) & (lum_v > 0.12) & (lum_v < 0.93)
    ref_rgb = np.median(vc[dom_sel], axis=0) if dom_sel.any() else np.median(vc, axis=0)
    ref_sat = float(ref_rgb.max() - ref_rgb.min())

    # Guard against warm skin pixels + pure white logos/stars + black outlines
    px_lum = img_top.mean(axis=2)
    px_sat = img_top.max(axis=2) - img_top.min(axis=2)
    is_skin = ((img_top[:, :, 0] - img_top[:, :, 2]) > 0.08) & ((img_top[:, :, 0] - img_top[:, :, 1]) > 0.05) & (px_lum > 0.45)
    is_white_logo = (px_lum > 0.91) & (px_sat < 0.05)
    if ref_sat > 0.08:
        # Colored cloth: check chroma cosine similarity to dominant garment color
        ref_n = ref_rgb / max(np.linalg.norm(ref_rgb), 1e-6)
        px_n = img_top / np.maximum(np.linalg.norm(img_top, axis=2, keepdims=True), 1e-6)
        cos_sim = (px_n * ref_n[None, None, :]).sum(axis=2)
        guard = (~is_skin) & (~is_white_logo) & (cos_sim > 0.945) & (px_sat > 0.04) & (px_lum > 0.06)
    else:
        # Achromatic cloth (white/gray/black): protect skin and strongly colored decals
        guard = (~is_skin) & (px_sat < 0.14) & (px_lum > 0.04)
    return guard


def apply_inpaint_patch(img_buf, mask_full, cloth_guard, shift_dx, shift_dy, grain_strength=0.78, feather=5, label=""):
    H, W = img_buf.shape[:2]
    m = mask_full & cloth_guard
    if not m.any():
        return 0
    ys, xs = np.where(m)
    pad = 24
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    roi = img_buf[y0:y1, x0:x1].copy()
    rmask = m[y0:y1, x0:x1]
    rlav = cloth_guard[y0:y1, x0:x1]
    clean_b = (~rmask) & rlav
    if not clean_b.any():
        return 0
    roi_in = roi.copy()
    roi_in[~rlav] = np.median(roi[clean_b], axis=0)
    filled = solve_laplace_roi(roi_in, rmask)

    sy0 = np.clip(np.arange(y0, y1) + shift_dy, 0, H - 1)
    sx0 = np.clip(np.arange(x0, x1) + shift_dx, 0, W - 1)
    src = img_buf[np.ix_(sy0, sx0)]
    src_ok = cloth_guard[np.ix_(sy0, sx0)] & (~m[np.ix_(sy0, sx0)])
    src_hf = np.clip(src - box_blur_2d(src, 10), -0.06, 0.06) * src_ok[:, :, None].astype(np.float32)

    rebuilt = np.clip(filled + grain_strength * src_hf, 0.0, 1.0)
    w_b = box_blur_2d(rmask.astype(np.float32), feather)
    w_b = np.clip(np.maximum(w_b, rmask.astype(np.float32) * 0.96), 0.0, 1.0) * rlav.astype(np.float32)
    img_buf[y0:y1, x0:x1] = roi * (1.0 - w_b[:, :, None]) + rebuilt * w_b[:, :, None]
    if label:
        print(f"  [inpaint] {label}: {int(m.sum())} px (ROI {x1 - x0}x{y1 - y0})")
    return int(m.sum())


def apply_denoise_band(img_buf, mask_full, cloth_guard, shift_dx, shift_dy, r_coarse=14, feather=14, grain_strength=0.72, label=""):
    H, W = img_buf.shape[:2]
    m = mask_full & cloth_guard
    if not m.any():
        return 0
    ys, xs = np.where(m)
    pad = 28
    y0, y1 = max(0, int(ys.min()) - pad), min(H, int(ys.max()) + pad + 1)
    x0, x1 = max(0, int(xs.min()) - pad), min(W, int(xs.max()) + pad + 1)
    roi = img_buf[y0:y1, x0:x1].copy()
    rmask = m[y0:y1, x0:x1]
    rlav = cloth_guard[y0:y1, x0:x1]
    low_fold = box_blur_2d(roi, r_coarse)

    sy0 = np.clip(np.arange(y0, y1) + shift_dy, 0, H - 1)
    sx0 = np.clip(np.arange(x0, x1) + shift_dx, 0, W - 1)
    src = img_buf[np.ix_(sy0, sx0)]
    src_ok = cloth_guard[np.ix_(sy0, sx0)] & (~m[np.ix_(sy0, sx0)])
    src_hf = np.clip(src - box_blur_2d(src, 8), -0.045, 0.045) * src_ok[:, :, None].astype(np.float32)

    rebuilt = np.clip(low_fold + grain_strength * src_hf, 0.0, 1.0)
    w_b = box_blur_2d(rmask.astype(np.float32), feather) * rlav.astype(np.float32)
    img_buf[y0:y1, x0:x1] = roi * (1.0 - w_b[:, :, None]) + rebuilt * w_b[:, :, None]
    if label:
        print(f"  [denoise] {label}: {int(m.sum())} px")
    return int(m.sum())


def parse_box(s):
    vals = [float(x) for x in s.split(",")]
    if len(vals) != 6:
        raise ValueError(f"Expected 6 comma-separated floats xmin,xmax,ymin,ymax,zmin,zmax; got {s}")
    return vals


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


def find_primary_primitive(J, BIN, mat_idx):
    best_prim, best_n = None, -1
    for m in J["meshes"]:
        for pr in m["primitives"]:
            if pr.get("material") == mat_idx:
                n = J["accessors"][pr["attributes"]["POSITION"]]["count"]
                if n > best_n:
                    best_n, best_prim = n, pr
    if best_prim is None:
        raise SystemExit(f"No primitive found for material index {mat_idx}")
    return best_prim


def main():
    ap = argparse.ArgumentParser(description="General 4K VRM garment UV-seam, patch, and mirror-symmetry repair")
    ap.add_argument("src", help="Input .vrm file")
    ap.add_argument("dst", nargs="?", help="Output .vrm file (omit when using --diagnose only)")
    ap.add_argument("--material", default="Material_upper_body", help="Target material name")
    ap.add_argument("--gain", help="Optional delight gain map PNG/WebP (e.g. looks/cowboy/hoodie.png)")
    ap.add_argument("--gain-neutral", type=float, default=0.50288646, help="Neutral value in delight gain map")
    ap.add_argument("--cloth-guard", choices=["auto", "none"], default="auto", help="Protect skin/white prints/metal")
    ap.add_argument("--patches", help="JSON file of 2D UV inpaint/denoise patches")
    ap.add_argument("--seam-blend", action="store_true", help="3D cross-UV-seam full-RGB harmonic harmonization")
    ap.add_argument("--seam-thresh", type=float, default=0.045, help="Min effective-RGB jump to treat as broken UV seam")
    ap.add_argument("--seam-hops", type=int, default=5, help="Graph hops to feather seam harmonization")
    ap.add_argument("--mirror-sym", action="store_true", help="3D L/R mirror symmetry harmonization inside --mirror-box")
    ap.add_argument("--mirror-box", action="append", default=[], help="Box xmin,xmax,ymin,ymax,zmin,zmax for mirror symmetry")
    ap.add_argument("--protect-box", action="append", default=[], help="3D box xmin,xmax,ymin,ymax,zmin,zmax to keep untouched")
    ap.add_argument("--diagnose", action="store_true", help="Print UV-seam jump & mirror-symmetry audit")
    ap.add_argument("--heatmap", help="Optional path to save 1024x1024 UV local-anomaly heatmap PNG")
    ap.add_argument("--quality", type=int, default=93, help="Output JPEG quality")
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
    prim = find_primary_primitive(J, BIN, mat_idx)
    P = read_accessor(J, BIN, prim["attributes"]["POSITION"]).astype(np.float64)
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
        gain_top = np.clip(g4k / args.gain_neutral, 0.70, 2.20).astype(np.float32)
    else:
        gain_top = np.ones((H, W, 3), dtype=np.float32)

    n_u, v2u, u2vs, adj, Pu = build_welded_graph(P, IDX)
    cloth_guard = build_cloth_guard(img_orig, P, UV, mode=args.cloth_guard)
    protect_boxes = [parse_box(b) for b in args.protect_box]
    mirror_boxes = [parse_box(b) for b in args.mirror_box]

    def in_any_box(pts, boxes):
        if not boxes:
            return np.zeros(len(pts), dtype=bool)
        m = np.zeros(len(pts), dtype=bool)
        for x0, x1, y0, y1, z0, z1 in boxes:
            m |= (pts[:, 0] >= x0) & (pts[:, 0] <= x1) & (pts[:, 1] >= y0) & (pts[:, 1] <= y1) & (pts[:, 2] >= z0) & (pts[:, 2] <= z1)
        return m

    if args.diagnose:
        eff = img_orig * gain_top
        yv = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
        xv = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
        ve = eff[yv, xv]
        vg = cloth_guard[yv, xv]
        jumps = []
        for u, vs in u2vs.items():
            cv = [vi for vi in vs if vg[vi]]
            if len(cv) >= 2:
                de = float(np.abs(ve[cv].max(0) - ve[cv].min(0)).max())
                if de > args.seam_thresh:
                    jumps.append((de, Pu[u], [(round(float(UV[vi, 0]), 3), round(float(UV[vi, 1]), 3), round(float(ve[vi].mean()), 3)) for vi in cv]))
        jumps.sort(key=lambda x: -x[0])
        print(f"[DIAG] {args.material}: verts={len(P)}, welded={n_u}, tex={W}x{H}, cloth_guard={100*cloth_guard.mean():.1f}%")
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
        if args.heatmap:
            step = max(1, W // 1024)
            lum1k = img_orig[::step, ::step].mean(2)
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

    img = img_orig.copy()

    # ---------- STAGE A: Declarative 2D Laplace Inpainting & Coarse-Grain Denoising ----------
    if args.patches:
        spec = json.load(open(args.patches, encoding="utf-8"))
        patch_list = spec if isinstance(spec, list) else spec.get("patches", [])
        for p in patch_list:
            if "poly" in p:
                mask = poly_mask(H, W, p["poly"])
            elif "rect" in p:
                mask = rect_mask(H, W, *p["rect"])
            else:
                continue
            dx, dy = p.get("shift", [0, 0])
            op = p.get("op", "inpaint")
            if op == "denoise":
                apply_denoise_band(img, mask, cloth_guard, dx, dy,
                                   r_coarse=int(p.get("r_coarse", 14)),
                                   feather=int(p.get("feather", 14)),
                                   grain_strength=float(p.get("grain_strength", 0.72)),
                                   label=p.get("name", "denoise"))
            else:
                apply_inpaint_patch(img, mask, cloth_guard, dx, dy,
                                    grain_strength=float(p.get("grain_strength", 0.78)),
                                    feather=int(p.get("feather", 5)),
                                    label=p.get("name", "inpaint"))

    # ---------- STAGE B: 3D Cross-UV-Seam Full-RGB Harmonization & L/R Mirror Symmetry ----------
    if args.seam_blend or args.mirror_sym:
        eff_stageA = img * gain_top
        eff_low = box_blur_2d(eff_stageA, 14)

        yv = np.clip(UV[:, 1] * (H - 1), 0, H - 1).astype(int)
        xv = np.clip(UV[:, 0] * (W - 1), 0, W - 1).astype(int)
        v_eff = eff_low[yv, xv]
        v_prot = in_any_box(P, protect_boxes)
        is_cloth_v = cloth_guard[yv, xv] & (~v_prot)

        cloth_u = np.zeros(n_u, dtype=bool)
        eff_u = np.zeros((n_u, 3), dtype=np.float64)
        seam_jump_u = np.zeros(n_u, dtype=np.float64)
        for u, vs in u2vs.items():
            cv = [vi for vi in vs if is_cloth_v[vi]]
            if not cv:
                continue
            cloth_u[u] = True
            vals = v_eff[cv]
            if len(vals) >= 2:
                seam_jump_u[u] = float(np.abs(vals.max(0) - vals.min(0)).max())
                eff_u[u] = np.median(vals, axis=0)
            else:
                eff_u[u] = vals[0]

        seam_w = np.zeros(n_u, dtype=np.float64)
        if args.seam_blend:
            seeds = [u for u in np.where(cloth_u)[0] if seam_jump_u[u] > args.seam_thresh]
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
            print(f"  [seam-blend] {len(seeds)} seam verts -> {int((seam_w > 0.02).sum())} welded verts ({max_h} hops)")

        sym_w = np.zeros(n_u, dtype=np.float64)
        if args.mirror_sym and mirror_boxes:
            for x0, x1, y0, y1, z0, z1 in mirror_boxes:
                pad = 0.020
                w_b = (smoothstep((Pu[:, 0] - (x0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 0] - x1) / pad))
                       * smoothstep((Pu[:, 1] - (y0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 1] - y1) / pad))
                       * smoothstep((Pu[:, 2] - (z0 - pad)) / pad) * (1.0 - smoothstep((Pu[:, 2] - z1) / pad)))
                sym_w = np.maximum(sym_w, w_b)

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

        if args.mirror_sym and (sym_w > 0.05).any():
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
            s_seam = seam_w[u] * (0.40 + 0.58 * smoothstep((max_dev - 0.020) / 0.08))
            s_sym = sym_w[u] * (0.30 + 0.65 * smoothstep((max_dev - 0.025) / 0.09))
            strength_u[u] = min(0.98, max(s_seam, s_sym))

        # Rasterize top-down (row y = v * (H-1), col x = u * (W-1)) with 3.5px triangle padding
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
            # Normalized convolution keeps FULL strength up to UV island edges & extrapolates 10px past borders!
            v_blur = box_blur_2d(valid_f, 10)
            valid_ext = v_blur > 0.02
            target_eff_smooth = box_blur_2d(target_eff_map * valid_f[:, :, None], 10) / np.maximum(v_blur[:, :, None], 1e-4)
            strength_smooth = box_blur_2d(strength_map * valid_f, 10) / np.maximum(v_blur, 1e-4)
            target_base_low = np.clip(target_eff_smooth / np.maximum(gain_top, 0.5), 0.0, 1.0)

            low_rgb = box_blur_2d(img, 16)
            hi_ratio = np.clip(img / np.maximum(low_rgb, 0.08), 0.78, 1.24)
            rebuilt = np.clip(target_base_low * hi_ratio, 0.0, 1.0)
            edit_w = np.clip(strength_smooth, 0.0, 0.98) * cloth_guard.astype(np.float32) * valid_ext.astype(np.float32)
            img = img * (1.0 - edit_w[:, :, None]) + rebuilt * edit_w[:, :, None]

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
