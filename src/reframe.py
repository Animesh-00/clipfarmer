"""Auto-reframe: find the person who is talking and keep the crop on them.

OpenCV (optional) samples a few frames per second, detects faces and picks
the active speaker (largest face, weighted by mouth-region movement). The
smoothed path is turned into a piecewise-linear ffmpeg crop expression, so
the vertical 9:16 frame follows the speaker and zooms in on them while the
rest of the pipeline (captions, grade, cards) stays unchanged.

Returns None whenever OpenCV or faces are unavailable, and the caller keeps
its centred, gently drifting crop.
"""
import os
import subprocess

SAMPLE_W = 384


def _probe_size(path):
    r = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height", "-of", "csv=p=0", path],
        capture_output=True, text=True, timeout=30,
    )
    parts = (r.stdout.strip().splitlines() or ["0,0"])[0].split(",")
    try:
        return int(float(parts[0])), int(float(parts[1]))
    except (ValueError, IndexError):
        return 0, 0


def _sample_frames(src, start, dur, src_w, src_h, fps=2.0, width=SAMPLE_W):
    """Grab low-res RGB frames as a list of raw byte buffers."""
    w = int(width)
    h = max(2, int(round(w * src_h / float(src_w) / 2.0)) * 2)
    cmd = [
        "ffmpeg", "-nostdin", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}",
        "-i", src, "-vf", f"fps={fps},scale={w}:{h}", "-pix_fmt", "rgb24",
        "-f", "rawvideo", "pipe:1",
    ]
    r = subprocess.run(cmd, capture_output=True, timeout=240)
    if r.returncode != 0 or not r.stdout:
        return [], w, h
    size = w * h * 3
    n = len(r.stdout) // size
    return [r.stdout[i * size:(i + 1) * size] for i in range(n)], w, h


def _detect(frames, w, h, fps):
    """Per-frame best speaker: (cx, cy, face_h_norm, motion) or None."""
    try:
        import cv2
        import numpy as np
    except Exception:
        return None
    cascade = cv2.CascadeClassifier()
    for xml in ("haarcascade_frontalface_default.xml",
                "haarcascade_frontalface_alt2.xml"):
        cascade.load(os.path.join(cv2.data.haarcascades, xml))
        if not cascade.empty():
            break
    if cascade.empty():
        return None
    min_side = max(12, int(w * 0.07))
    prev_gray = None
    out = []
    for buf in frames:
        img = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
        gray = cv2.cvtColor(img, cv2.COLOR_RGB2GRAY)
        boxes = cascade.detectMultiScale(gray, 1.1, 5,
                                         minSize=(min_side, min_side))
        best = None
        for (x, y, bw, bh) in boxes:
            motion = 0.0
            if prev_gray is not None:
                mx = int(x)
                my = int(y + bh * 0.62)
                mw = int(bw)
                mh = max(2, int(bh * 0.38))
                a = gray[my:my + mh, mx:mx + mw].astype("float32")
                b = prev_gray[my:my + mh, mx:mx + mw].astype("float32")
                if a.size and a.shape == b.shape:
                    motion = float(np.abs(a - b).mean())
            # bigger faces win; a moving mouth ("talking") tips the scale
            score = float(bw * bh) * (1.0 + 0.35 * min(motion, 25.0))
            if best is None or score > best[0]:
                best = (score, (x + bw / 2.0) / w, (y + bh / 2.0) / h,
                        bh / float(h), motion)
        out.append(best[1:] if best else None)
        prev_gray = gray
    return out


def _smooth(dets, fps, fallback=(0.5, 0.45), alpha=0.35, gap_s=2.5):
    """Fill gaps and EMA-smooth speaker positions. -> [(t, cx, cy, face_h)]"""
    out = []
    cx, cy = fallback
    fh = 0.0
    gap = 0
    max_gap = int(round(gap_s * fps))
    for i, d in enumerate(dets):
        t = i / float(fps)
        if d is not None:
            nx, ny, nfh, _ = d
            a = alpha if out and gap == 0 else 1.0
            cx = cx + (nx - cx) * a
            cy = cy + (ny - cy) * a
            fh = fh + (nfh - fh) * (0.5 if out and gap == 0 else 1.0)
            gap = 0
            out.append((t, cx, cy, fh))
        else:
            gap += 1
            if gap > max_gap:
                # lost the speaker: drift back to the centre
                cx += (fallback[0] - cx) * 0.15
                cy += (fallback[1] - cy) * 0.15
            out.append((t, cx, cy, fh))
    return out


def _path_expr(points, axis, max_val, drift=0.0):
    """Piecewise-linear ffmpeg crop expression for x (axis 1) or y (axis 2).

    points: [(t, cx_norm_or_x, ...)] sorted by t, already in crop pixels for
    the requested axis via index `axis`. `drift` adds a slow sine wobble.
    """
    if not points:
        return f"{int(max_val) // 2}"
    pts = [(0.0, float(points[0][axis]))]
    for p in points:
        t = float(p[0])
        if t > pts[-1][0] + 1e-6:
            pts.append((t, float(p[axis])))
    expr = f"{pts[-1][1]:.1f}"
    for i in range(len(pts) - 2, -1, -1):
        t0, v0 = pts[i]
        t1, v1 = pts[i + 1]
        dt = max(0.001, t1 - t0)
        seg = f"({v0:.1f}+({v1 - v0:.1f})*(t-{t0:.2f})/{dt:.2f})"
        expr = f"if(lt(t,{t1:.2f}),{seg},{expr})"
    if drift:
        expr = f"({expr}+{drift:.1f}*sin(t*0.55))"
    return f"max(0,min({int(max_val)},{expr}))"


def plan(src, start, end, out_w=1080, out_h=1920, fps=2.0):
    """Return a face-follow crop plan for [start, end] or None.

    Keys: zoom, scale: (big_w, big_h), x_expr, y_expr, faces.
    """
    try:
        import cv2  # noqa: F401
    except Exception:
        return None
    sw, sh = _probe_size(src)
    if sw <= 0 or sh <= 0:
        return None
    dur = max(0.5, float(end) - float(start))
    frames, w, h = _sample_frames(src, start, dur, sw, sh, fps=fps)
    if not frames:
        return None
    dets = _detect(frames, w, h, fps)
    if not dets:
        return None
    found = [d for d in dets if d is not None]
    if len(found) < max(1, len(dets) // 10):
        return None

    sm = _smooth(dets, fps)
    face_h = sorted(d[2] for d in found)[len(found) // 2]
    # aim for the face to fill ~24% of the frame height, 1.05x..1.75x zoom
    zoom = max(1.05, min(1.75, 0.24 / max(face_h, 0.02)))

    big_h = int(round(out_h * zoom / 2.0)) * 2
    big_w = int(round(big_h * sw / float(sh) / 2.0)) * 2
    if big_w < out_w:
        big_w = int(round(out_w / 2.0)) * 2
        big_h = max(big_h, int(round(big_w * sh / float(sw) / 2.0)) * 2)
    max_x = max(0, big_w - out_w)
    max_y = max(0, big_h - out_h)

    # sample waypoints ~1s apart in crop-pixel coordinates
    pts = []
    last_t = -10.0
    for (t, cx, cy, fh) in sm:
        if t - last_t < 1.0 and t < dur - 0.2:
            continue
        last_t = t
        px = cx * big_w - out_w / 2.0
        # keep the face slightly above centre: captions sit at the bottom
        py = cy * big_h - out_h * 0.42
        pts.append((t, px, py))

    return {
        "zoom": zoom,
        "scale": (big_w, big_h),
        "x_expr": _path_expr(pts, 1, max_x, drift=min(10.0, max_x / 40.0)),
        "y_expr": _path_expr(pts, 2, max_y),
        "faces": len(found),
    }
