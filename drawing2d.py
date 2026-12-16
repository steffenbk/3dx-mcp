"""2D engineering drawing of the active CATIA Part, generated from its exact B-rep edges.

Front, top and left views (ISO first-angle projection), cylinder silhouettes, hidden
edges dashed (face-occlusion test), centre marks, overall and position dimensions,
hole callouts, CATIA's iso image and a title block. Writes SVG, PDF and PNG.

Used by the server's `drawing` tool, or standalone with the CATIA part active:
    python drawing2d.py [out_folder]
Works best on prismatic, plate-like parts with holes along Z. Solid vs hole comes from the
feature that made each cylinder face (Pad = material, Pocket/Hole = void).
"""
import math
import os
import re
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
server = None        # the running server module; set by bind() (the tool passes itself)


def bind(srv):
    global server
    server = srv

import matplotlib  # noqa: E402
matplotlib.use("Agg")
matplotlib.rcParams["svg.fonttype"] = "none"      # keep SVG text as editable, searchable text
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

ARC_VBS = r'''
Function N(x)
N = Replace(CStr(x), ",", ".")
End Function
Function P(r)
Dim m, a
Dim st(2), md(2), en(2)
Set m = CATIA.ActiveEditor.GetService("MeasurableService").GetMeasurable(r, 2)
m.GetPoints st, md, en
a = m.GetAngle()
P = N(st(0)) & ";" & N(st(1)) & ";" & N(st(2)) & ";" & N(md(0)) & ";" & N(md(1)) & ";" & N(md(2)) & ";" & N(en(0)) & ";" & N(en(1)) & ";" & N(en(2)) & ";" & N(a)
End Function
Function Q(r)
Dim m
Dim st(2), md(2), en(2)
Set m = CATIA.ActiveEditor.GetService("MeasurableService").GetMeasurable(r, 4)
m.GetPoints st, md, en
Q = N(st(0)) & ";" & N(st(1)) & ";" & N(st(2)) & ";" & N(md(0)) & ";" & N(md(1)) & ";" & N(md(2)) & ";" & N(en(0)) & ";" & N(en(1)) & ";" & N(en(2))
End Function
'''

# ------------------------------------------------------------------ small vector helpers
def sub(a, b): return [a[i] - b[i] for i in range(3)]
def add(a, b): return [a[i] + b[i] for i in range(3)]
def mul(a, s): return [x * s for x in a]
def dot(a, b): return sum(a[i] * b[i] for i in range(3))
def cross(a, b): return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]
def norm(a):
    n = math.sqrt(dot(a, a))
    return [x / n for x in a] if n > 1e-12 else a
def dist(a, b): return math.dist(a, b)


# ------------------------------------------------------------------ 1. geometry from CATIA
def extract():
    part = server._need_part()
    ms = server._app().ActiveEditor.GetService("MeasurableService")
    refs = server._topo_refs(part, part.MainBody, "Edge")
    edges, circles, seen = [], [], set()
    for r in refs:
        d = server._edge_data(ms, r)
        if d["type"] == "line":
            m, u, L = d["mid"], d["direction"], d["length"]
            p0, p1 = sub(m, mul(u, L / 2)), add(m, mul(u, L / 2))
            key = ("L",) + tuple(sorted((tuple(round(c, 3) for c in p0), tuple(round(c, 3) for c in p1))))
            if key in seen:
                continue
            seen.add(key)
            edges.append({"kind": "line", "pts": [p0, p1]})
        elif d["type"] == "circle":
            v = [float(x) for x in server._vbscript(ARC_VBS, "P", "vbscript", [r]).split(";")]
            st, md, en, ang = v[0:3], v[3:6], v[6:9], v[9]
            c, rad, ax = d["center"], d["radius"], norm(d["axis"])
            key = ("C", tuple(round(x, 3) for x in c), round(rad, 3), tuple(round(x, 3) for x in st), round(ang, 2))
            if key in seen:
                continue
            seen.add(key)
            u = norm(sub(st, c))
            w = cross(ax, u)
            tm = math.radians(ang) / 2
            if dist(add(c, add(mul(u, rad * math.cos(tm)), mul(w, rad * math.sin(tm)))), md) > 1e-3 * max(rad, 1):
                w = mul(w, -1)
            n = max(12, int(ang / 4))
            pts = [add(c, add(mul(u, rad * math.cos(t)), mul(w, rad * math.sin(t))))
                   for t in [math.radians(ang) * i / n for i in range(n + 1)]]
            arc = {"kind": "arc", "pts": pts, "c": c, "r": rad, "ax": ax, "u": u, "w": w, "ang": ang}
            edges.append(arc)
            circles.append(arc)
        else:   # other curves: start / mid / end
            v = [float(x) for x in server._vbscript(ARC_VBS, "Q", "vbscript", [r]).split(";")]
            edges.append({"kind": "curve", "pts": [v[0:3], v[3:6], v[6:9]]})
    faces = []
    frefs, fdata = server._topo_data(part, part.MainBody, "faces")
    for fr, fd in zip(frefs, fdata):
        m = re.search(r"Brp:\((\w+?)[.;]", fr.DisplayName)
        fd["feat"] = m.group(1) if m else ""          # internal feature type: Pad, Pocket, Hole, ...
        faces.append(fd)
    box = server._xyz_box(part, part)
    return {"part": part.Name, "edges": edges, "circles": circles, "faces": faces, "box": box,
            "inertia": server._inertia(part)}


# ------------------------------------------------------------------ 2. views
# view: name, direction into the scene (viewer looks along d), 2D axes (h, v)
VIEWS = {
    "FRONT": {"d": [0, 1, 0], "h": [1, 0, 0], "v": [0, 0, 1]},
    "TOP": {"d": [0, 0, -1], "h": [1, 0, 0], "v": [0, 1, 0]},
    "LEFT": {"d": [1, 0, 0], "h": [0, -1, 0], "v": [0, 0, 1]},   # seen from the left (-X)
}


def proj(p, vw):
    return (dot(p, vw["h"]), dot(p, vw["v"]))


def depth(p, vw):
    return dot(p, vw["d"])


SOLID_FEATS = {"Pad", "Shaft", "Rib", "Stiffener", "Loft", "Thickness", "CloseSurface", "ThickSurface"}
VOID_FEATS = {"Pocket", "Hole", "Groove", "Slot", "RemovedLoft"}


def cylinder_groups(circles, faces=()):
    """Coaxial circles with the same radius and >= 2 distinct positions = a cylinder.
    Solid or hole comes from the feature that made its face (Pad = material, Pocket/Hole = void)."""
    cyls = _cylinder_groups(circles)
    for cy in cyls:
        for f in faces:
            if f["type"] != "cylinder" or abs(f["radius"] - cy["r"]) > 1e-3 or abs(abs(dot(f["axis"], cy["ax"])) - 1) > 1e-6:
                continue
            q = sub(f["center"], cy["foot"])
            off = sub(q, mul(cy["ax"], dot(q, cy["ax"])))
            if math.sqrt(dot(off, off)) <= cy["r"] + 1e-3:
                cy["feat"] = f["feat"]
                if f["feat"] in SOLID_FEATS:
                    cy["solid"] = True
                elif f["feat"] in VOID_FEATS:
                    cy["solid"] = False
                break
    return cyls


def _cylinder_groups(circles):
    groups = {}
    for c in circles:
        a = c["ax"]
        k = max(range(3), key=lambda i: abs(a[i]))
        a = a if a[k] > 0 else mul(a, -1)
        t = dot(c["c"], a)
        foot = sub(c["c"], mul(a, t))
        key = (tuple(round(x, 3) for x in a), tuple(round(x, 2) for x in foot), round(c["r"], 3))
        groups.setdefault(key, []).append((t, c))
    cyls = []
    for (a, foot, r), items in groups.items():
        ts = sorted(set(round(t, 4) for t, _ in items))
        if len(ts) < 2:
            continue
        cyls.append({"ax": list(a), "foot": list(foot), "r": r, "t0": ts[0], "t1": ts[-1], "arcs": [c for _, c in items]})
    # solid (outer) vs hole: the largest radius on a shared axis line is taken as solid
    lines = {}
    for cy in cyls:
        lines.setdefault((tuple(cy["ax"]), tuple(cy["foot"])), []).append(cy)
    for same in lines.values():
        rmax = max(c["r"] for c in same)
        for c in same:
            c["solid"] = abs(c["r"] - rmax) < 1e-6
    return cyls


def on_arc(arc, p):
    """Is 3D point p (on the arc's circle) within the arc's angular range?"""
    if arc["ang"] >= 359.9:
        return True
    q = sub(p, arc["c"])
    t = math.degrees(math.atan2(dot(q, arc["w"]), dot(q, arc["u"]))) % 360
    return t <= arc["ang"] + 1e-6


def fillet_arcs(circles, cyls, vw):
    """Edge fillets on a round part seen from the side: two coaxial full circles whose radius
    and height both differ by the same amount rho (and that are not one cylinder) get a
    quarter-arc silhouette, centred at (smaller r, height of the larger circle) = convex
    rounding of a solid edge."""
    out, full = [], [c for c in circles if c["ang"] >= 359.9]
    for i, c1 in enumerate(full):
        for c2 in full[i + 1:]:
            a = c1["ax"]
            if abs(abs(dot(a, c2["ax"])) - 1) > 1e-6 or abs(dot(a, vw["d"])) > 1e-6:
                continue
            q = sub(c2["c"], c1["c"])
            dt = dot(q, a)
            if math.sqrt(max(dot(q, q) - dt * dt, 0)) > 1e-3:
                continue                                   # not on the same axis line
            dr = c2["r"] - c1["r"]
            if abs(dr) < 1e-3 or abs(abs(dr) - abs(dt)) > 1e-3 or abs(dr) > 10:
                continue
            big, small = (c1, c2) if c1["r"] > c2["r"] else (c2, c1)
            rho = abs(dr)
            s = norm(cross(a, vw["d"]))
            for sign in (1, -1):
                ctr = add(add(small["c"], mul(sub(big["c"], small["c"]), 1.0)), mul(s, sign * small["r"]))
                p_big = add(big["c"], mul(s, sign * big["r"]))
                p_small = add(small["c"], mul(s, sign * small["r"]))
                u, w = norm(sub(p_big, ctr)), norm(sub(p_small, ctr))
                pts = [add(ctr, add(mul(u, rho * math.cos(t)), mul(w, rho * math.sin(t))))
                       for t in [math.pi / 2 * k / 12 for k in range(13)]]
                out.append({"kind": "arc2", "pts": pts, "rho": rho})
    return out


def silhouettes(cyls, vw):
    out = []
    for cy in cyls:
        a = cy["ax"]
        if abs(dot(a, vw["d"])) > 1e-6:
            continue
        s = norm(cross(a, vw["d"]))
        for sign in (1, -1):
            off = mul(s, sign * cy["r"])
            p0 = add(add(cy["foot"], mul(a, cy["t0"])), off)
            p1 = add(add(cy["foot"], mul(a, cy["t1"])), off)
            if any(on_arc(arc, add(arc["c"], off)) for arc in cy["arcs"]):
                out.append({"kind": "sil", "pts": [p0, p1], "cyl": cy})
    return out


def occluders(data, cyls, vw):
    """2D regions with a near depth: planar faces facing the viewer (minus circular holes
    in them) and solid cylinders seen from the side."""
    occ = []
    d = vw["d"]
    for f in data["faces"]:
        if f["type"] != "plane" or abs(dot(f["normal"], d)) < 0.999:
            continue
        z = depth(f["center"], vw)
        pts = [proj(p, vw) for e in data["edges"] for p in e["pts"] if abs(depth(p, vw) - z) < 1e-3]
        if not pts:
            continue
        holes = [(proj(c["c"], vw), c["r"]) for c in data["circles"]
                 if c["ang"] >= 359.9 and abs(depth(c["c"], vw) - z) < 1e-3 and abs(dot(c["ax"], d)) > 0.999]
        occ.append({"z": z, "x0": min(p[0] for p in pts), "x1": max(p[0] for p in pts),
                    "y0": min(p[1] for p in pts), "y1": max(p[1] for p in pts), "holes": holes})
    for cy in cyls:
        if not cy["solid"] or abs(dot(cy["ax"], d)) > 1e-6:
            continue
        s = norm(cross(cy["ax"], d))
        q = [proj(add(add(cy["foot"], mul(cy["ax"], t)), mul(s, k * cy["r"])), vw)
             for t in (cy["t0"], cy["t1"]) for k in (1, -1)]
        zc = depth(add(cy["foot"], mul(cy["ax"], cy["t0"])), vw) - cy["r"]
        occ.append({"z": zc, "x0": min(p[0] for p in q), "x1": max(p[0] for p in q),
                    "y0": min(p[1] for p in q), "y1": max(p[1] for p in q), "holes": []})
    return occ


def hidden(p3, occ, vw, eps=1e-3):
    x, y = proj(p3, vw)
    z = depth(p3, vw)
    for o in occ:
        if o["z"] < z - eps and o["x0"] + eps < x < o["x1"] - eps and o["y0"] + eps < y < o["y1"] - eps:
            if any(math.hypot(x - hc[0], y - hc[1]) < hr - eps for hc, hr in o["holes"]):
                continue
            return True
    return False


def view_lines(data, cyls, vw):
    """2D polylines split into (points, hidden?) runs."""
    occ = occluders(data, cyls, vw)
    runs = []

    def on_cylinder(e):
        """Straight edge along a cylinder's surface (tangent or seam line): not drawn."""
        if e["kind"] != "line":
            return False
        p0, p1 = e["pts"]
        u = norm(sub(p1, p0))
        for cy in cyls:
            if abs(abs(dot(u, cy["ax"])) - 1) > 1e-6:
                continue
            q = sub(p0, cy["foot"])
            off = sub(q, mul(cy["ax"], dot(q, cy["ax"])))
            if abs(math.sqrt(dot(off, off)) - cy["r"]) < 1e-3:
                return True
        return False

    for e in [e for e in data["edges"] if not on_cylinder(e)] + silhouettes(cyls, vw) + \
            fillet_arcs(data["circles"], cyls, vw):
        pts = e["pts"]
        if e["kind"] in ("line", "sil"):           # subdivide straight edges for partial hiding
            p0, p1 = pts
            n = 24
            pts = [add(p0, mul(sub(p1, p0), i / n)) for i in range(n + 1)]
        cur, state = [proj(pts[0], vw)], None
        for a, b in zip(pts, pts[1:]):
            h = hidden(mul(add(a, b), 0.5), occ, vw)
            if state is None:
                state = h
            if h != state:
                runs.append((cur, state))
                cur, state = [proj(a, vw)], h
            cur.append(proj(b, vw))
        runs.append((cur, state))
    return runs


# ------------------------------------------------------------------ 3. drawing helpers
LW_VIS, LW_HID, LW_THIN = 0.7, 0.35, 0.25


def dim(ax, p1, p2, off, text, vertical=False, size=7):
    """Linear dimension between 2D points p1, p2 (drawing mm), offset `off` mm."""
    if vertical:
        x = p1[0] + off
        ax.plot([p1[0], x + math.copysign(1.5, off)], [p1[1]] * 2, lw=LW_THIN, color="k")
        ax.plot([p2[0], x + math.copysign(1.5, off)], [p2[1]] * 2, lw=LW_THIN, color="k")
        ax.annotate("", (x, p1[1]), (x, p2[1]), arrowprops=dict(arrowstyle="<|-|>", lw=LW_THIN, color="k",
                                                                    shrinkA=0, shrinkB=0, mutation_scale=6))
        ax.text(x - 1.2, (p1[1] + p2[1]) / 2, text, rotation=90, ha="right", va="center", fontsize=size)
    else:
        y = p1[1] + off
        ax.plot([p1[0]] * 2, [p1[1], y + math.copysign(1.5, off)], lw=LW_THIN, color="k")
        ax.plot([p2[0]] * 2, [p2[1], y + math.copysign(1.5, off)], lw=LW_THIN, color="k")
        ax.annotate("", (p1[0], y), (p2[0], y), arrowprops=dict(arrowstyle="<|-|>", lw=LW_THIN, color="k",
                                                                    shrinkA=0, shrinkB=0, mutation_scale=6))
        ax.text((p1[0] + p2[0]) / 2, y + 1.0, text, ha="center", va="bottom", fontsize=size)


def leader(ax, at, to, text, size=7):
    ax.annotate(text, xy=at, xytext=to, fontsize=size, ha="left", va="center",
                arrowprops=dict(arrowstyle="-|>", lw=LW_THIN, color="k", mutation_scale=6))


def fmt(v):
    return f"{v:.2f}".rstrip("0").rstrip(".")


# ------------------------------------------------------------------ 4. sheet
def make_drawing(out_dir, title=None, material="-", iso_png=None):
    data = extract()
    cyls = cylinder_groups(data["circles"], data["faces"])
    b = data["box"]
    (x0, y0, z0), (x1, y1, z1) = b["min"], b["max"]
    L, W, H = x1 - x0, y1 - y0, z1 - z0

    fig = plt.figure(figsize=(420 / 25.4, 297 / 25.4))           # A3 landscape
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, 420); ax.set_ylim(0, 297); ax.set_aspect("equal"); ax.axis("off")
    ax.add_patch(Rectangle((10, 10), 400, 277, fill=False, lw=1.0))   # border

    # room on A3 for FRONT + LEFT side by side and FRONT + TOP stacked, plus dimensions
    scale = min(2.0, 220 / max(L + W, 1), 180 / max(W + H, 1))
    scale = next(s for s in (2, 1.5, 1, 0.75, 0.5, 0.4, 0.25, 0.2, 0.1) if s <= max(scale, 0.1) or s == 0.1)
    # first-angle layout: FRONT top-left, TOP below FRONT, LEFT to the right of FRONT
    fx, fy = 40 - x0 * scale, 287 - 40 - z1 * scale
    origins = {"FRONT": (fx, fy),
               "TOP": (fx, fy + z0 * scale - 25 - y1 * scale),
               "LEFT": (fx + x1 * scale + 35 + y1 * scale, fy)}

    def T(name, p2):
        ox, oy = origins[name]
        return (ox + p2[0] * scale, oy + p2[1] * scale)

    for name, vw in VIEWS.items():
        for pts, hid in view_lines(data, cyls, vw):
            xs, ys = zip(*[T(name, p) for p in pts])
            ax.plot(xs, ys, color="k", lw=LW_HID if hid else LW_VIS,
                    ls=(0, (3, 1.5)) if hid else "-", solid_capstyle="round", zorder=1 if hid else 2)
        # centre marks for circles seen face-on, axis lines for cylinders seen from the side
        for cy in cyls:
            if abs(dot(cy["ax"], vw["d"])) > 0.999:
                c = T(name, proj(add(cy["foot"], mul(cy["ax"], cy["t0"])), vw))
                e = cy["r"] * scale + 2
                ax.plot([c[0] - e, c[0] + e], [c[1]] * 2, lw=LW_THIN, color="k", ls=(0, (8, 2, 1, 2)))
                ax.plot([c[0]] * 2, [c[1] - e, c[1] + e], lw=LW_THIN, color="k", ls=(0, (8, 2, 1, 2)))
            elif abs(dot(cy["ax"], vw["d"])) < 1e-6 and cy["solid"]:
                a0 = T(name, proj(add(cy["foot"], mul(cy["ax"], cy["t0"] - 2 / scale)), vw))
                a1 = T(name, proj(add(cy["foot"], mul(cy["ax"], cy["t1"] + 2 / scale)), vw))
                ax.plot([a0[0], a1[0]], [a0[1], a1[1]], lw=LW_THIN, color="k", ls=(0, (8, 2, 1, 2)))
        ox, oy = origins[name]
        lab = {"FRONT": proj([x0, 0, z0], vw), "TOP": proj([x0, y0, 0], vw), "LEFT": proj([0, y1, z0], vw)}[name]
        p = T(name, lab)
        if name != "TOP":                      # TOP label goes below its ordinate dimensions
            ax.text(p[0], p[1] - 7, name + " VIEW", fontsize=8, weight="bold")

    # ---- dimensions
    F, Tp, Lf = (lambda p: T("FRONT", proj(p, VIEWS["FRONT"]))), (lambda p: T("TOP", proj(p, VIEWS["TOP"]))), \
        (lambda p: T("LEFT", proj(p, VIEWS["LEFT"])))
    dim(ax, F([x0, 0, z1]), F([x1, 0, z1]), 10, fmt(L))
    # main step height = the largest upward-facing flat face below the top (e.g. plate top)
    ups = [f for f in data["faces"] if f["type"] == "plane" and abs(f["normal"][2]) > 0.999
           and z0 + 1e-3 < f["center"][2] < z1 - 1e-3]
    if ups:
        step = max(ups, key=lambda f: f["area"])["center"][2]
        dim(ax, F([x0, 0, z0]), F([x0, 0, step]), -8, fmt(step - z0), vertical=True)
    dim(ax, F([x0, 0, z0]), F([x0, 0, z1]), -18, fmt(H), vertical=True)
    dim(ax, Tp([x0, y0, 0]), Tp([x1, y0, 0]), -12, fmt(L))
    dim(ax, Tp([x1, y0, 0]), Tp([x1, y1, 0]), 12, fmt(W), vertical=True)
    dim(ax, Lf([0, y1, z0]), Lf([0, y0, z0]), -10, fmt(W))

    # ---- what is round when seen from the top (axis along Z), classified by feature
    zc = [cy for cy in cyls if abs(dot(cy["ax"], [0, 0, 1])) > 0.999]
    def is_full(cy):
        return any(a["ang"] >= 359.9 for a in cy["arcs"])
    voids = [cy for cy in zc if not cy["solid"]]
    bosses = [cy for cy in zc if cy["solid"] and is_full(cy)]
    corners = [cy for cy in zc if cy["solid"] and not is_full(cy)]
    pv = [cy for cy in voids if not is_full(cy)]
    slots, used = [], set()
    for i, a in enumerate(pv):                     # slot = two half-cylinders, same radius
        for b2 in pv[i + 1:]:
            if abs(a["r"] - b2["r"]) < 1e-3 and id(a) not in used and id(b2) not in used:
                slots.append((a, b2)); used |= {id(a), id(b2)}

    # ordinate dimensions of hole / bore / boss / slot centres from the lower-left corner
    centres = {(round(cy["foot"][0], 3), round(cy["foot"][1], 3)) for cy in voids + bosses}
    xs = sorted({x for x, _ in centres} - {round(x0, 3), round(x1, 3)})
    ys = sorted({y for _, y in centres} - {round(y0, 3), round(y1, 3)})
    o = Tp([x0, y0, 0])
    base_y = o[1] - 24
    ax.plot([o[0], o[0]], [o[1] - 2, base_y + 3], lw=LW_THIN, color="k")
    ax.text(o[0], base_y, "0", ha="center", va="top", fontsize=6.5)
    for x in xs:
        p = Tp([x, y0, 0])
        ax.plot([p[0], p[0]], [p[1] - 2, base_y + 3], lw=LW_THIN, color="k")
        ax.text(p[0], base_y, fmt(x - x0), ha="center", va="top", fontsize=6.5, rotation=90)
    base_x = o[0] - 14
    ax.plot([base_x + 3, o[0] - 2], [o[1], o[1]], lw=LW_THIN, color="k")
    ax.text(base_x, o[1], "0", ha="right", va="center", fontsize=6.5)
    for y in ys:
        p = Tp([x0, y, 0])
        ax.plot([base_x + 3, p[0] - 2], [p[1], p[1]], lw=LW_THIN, color="k")
        ax.text(base_x, p[1], fmt(y - y0), ha="right", va="center", fontsize=6.5)
    ax.text(o[0], base_y - 14, "TOP VIEW", fontsize=8, weight="bold")

    # callouts
    by_c = {}
    for cy in voids + bosses:
        if is_full(cy):
            by_c.setdefault((round(cy["foot"][0], 3), round(cy["foot"][1], 3)), []).append(cy)
    notes = {}                                      # text -> [(x, y, r_for_leader)]
    for (cx, cy_), cs in by_c.items():
        hs = sorted([c for c in cs if not c["solid"]], key=lambda c: c["r"])
        bs = [c for c in cs if c["solid"]]
        for b in bs:
            notes.setdefault(f"Ø{fmt(2 * b['r'])} BOSS", []).append((cx, cy_, b["r"]))
        if hs:
            small, big = hs[0], hs[-1]
            thru = small["t0"] <= z0 + 1e-3
            txt = f"Ø{fmt(2 * small['r'])}{' THRU' if thru else ' DEEP ' + fmt(small['t1'] - small['t0'])}"
            if big is not small and big["t1"] >= small["t1"] - 1e-3:
                txt += f"\nCBORE Ø{fmt(2 * big['r'])} DEEP {fmt(big['t1'] - big['t0'])}"
            notes.setdefault(txt, []).append((cx, cy_, big["r"] if big is not small else small["r"]))
    for a, b2 in slots:
        length = dist(a["foot"], b2["foot"]) + 2 * a["r"]
        thru = min(a["t0"], b2["t0"]) <= z0 + 1e-3
        mid = mul(add(a["foot"], b2["foot"]), 0.5)
        notes.setdefault(f"SLOT {fmt(2 * a['r'])} × {fmt(length)}{' THRU' if thru else ''}", []).append(
            (mid[0], mid[1] + a["r"], 0))
    anchor = Tp([x1, y1, 0])
    for i, (txt, where) in enumerate(sorted(notes.items(), key=lambda kv: -len(kv[1]))):
        wx, wy, wr = where[0]
        at = Tp([wx + wr * 0.7071, wy + wr * 0.7071, 0])
        to = (anchor[0] + 22, anchor[1] - 4 - 14 * i)
        leader(ax, at, to, (f"{len(where)}× " if len(where) > 1 else "") + txt)
    extra = []
    for r in sorted({round(c["r"], 3) for c in corners}):
        n = sum(1 for c in corners if abs(c["r"] - r) < 1e-3)
        extra.append(f"{n}× R{fmt(r)} corners")
    rhos = sorted({round(a["rho"], 3) for a in fillet_arcs(data["circles"], cyls, VIEWS["FRONT"])})
    extra += [f"Edge fillet R{fmt(r)}" for r in rhos]
    if extra:
        ax.text(anchor[0] + 22, anchor[1] - 4 - 14 * len(notes), "\n".join(extra), fontsize=7, va="top")

    # ---- iso picture and title block
    if iso_png and os.path.exists(iso_png):
        img = plt.imread(iso_png)
        h, w = img.shape[:2]
        bw = 115; bh = bw * h / w
        ax.imshow(img, extent=(285, 285 + bw, 150, 150 + bh), zorder=0)
        ax.text(285, 146, "ISOMETRIC (rendered by CATIA, not to scale)", fontsize=6.5)
    tb = (250, 10, 160, 42)
    ax.add_patch(Rectangle(tb[:2], tb[2], tb[3], fill=False, lw=0.8))
    ine = data["inertia"]
    rows = [("TITLE", title or data["part"]), ("PART", data["part"]), ("MATERIAL", material),
            ("SCALE", f"{fmt(scale)}:1   UNITS mm   SHEET A3"),
            ("PROJECTION", "ISO first angle (E)"),
            ("MASS PROPS", f"V {ine['volume_mm3']:.0f} mm³   A {ine['area_mm2']:.0f} mm²"),
            ("DATE", time.strftime("%Y-%m-%d")),
            ("SOURCE", "generated from CATIA B-rep by 3dx-mcp")]
    for i, (k, v) in enumerate(rows):
        yy = tb[1] + tb[3] - 5 - i * 5
        ax.text(tb[0] + 2, yy, k, fontsize=5.5, color="0.35")
        ax.text(tb[0] + 30, yy, v, fontsize=7 if i else 9, weight="bold" if i == 0 else "normal")
    ax.text(14, 14, "General tolerances ISO 2768-m. Break sharp edges. Hidden lines dashed; "
            "drawing generated automatically from the 3D model, check before use.", fontsize=6)

    os.makedirs(out_dir, exist_ok=True)
    stem = os.path.join(out_dir, "".join(c if c.isalnum() or c in "-_" else "_" for c in data["part"]))
    for ext in ("svg", "pdf", "png"):
        fig.savefig(f"{stem}.{ext}", dpi=200 if ext == "png" else None)
    plt.close(fig)
    return stem, data, cyls, scale


def run(out_dir, title="", material="-"):
    """Iso picture + drawing. Call on the server's COM thread (the tool does)."""
    os.makedirs(out_dir, exist_ok=True)
    iso = os.path.join(out_dir, "iso.jpg")
    shutil.copy(server._screenshot("iso", None, False, 900, True), iso)
    return make_drawing(out_dir, title=title or None, material=material or "-", iso_png=iso)


if __name__ == "__main__":
    sys.path.insert(0, HERE)
    import server as _srv
    bind(_srv)
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "examples", "drawing")
    stem, data, cyls, scale = run(out, title="Mounting plate", material="Aluminium 6082-T6")
    print(f"written {stem}.svg/.pdf/.png  scale {scale}:1  edges {len(data['edges'])}  cylinders {len(cyls)}")
