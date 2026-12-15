# Tube helpers for the bicycle example. Run inside execute_python (uses the preloaded
# self-checking helpers: revolve, plane_offset, ...). Units mm; the bike stands on z=0,
# rides along +X, and its centre plane is y=0.

def newbody(name):
    b = part.Bodies.Add()
    b.Name = name
    part.InWorkObject = b
    return b

_planes = {}
def zx_plane(y0):
    """Sketch support parallel to ZX at y=y0 (H=Z, V=X)."""
    if abs(y0) < 1e-9:
        return "zx"
    key = ("zx", y0)
    if key not in _planes:
        _planes[key] = plane_offset("zx", y0, name=f"P_y{y0:g}", set_name="Bike_Construction")
    return _planes[key]

def yz_plane(x0):
    """Sketch support parallel to YZ at x=x0 (H=Y, V=Z)."""
    key = ("yz", x0)
    if key not in _planes:
        _planes[key] = plane_offset("yz", x0, name=f"P_x{x0:g}", set_name="Bike_Construction")
    return _planes[key]

def tube(p1, p2, r, y0=0.0, name=None):
    """Solid round tube between (x1, z1) and (x2, z2) in the plane y=y0."""
    (x1, z1), (x2, z2) = p1, p2
    a, b = (z1, x1), (z2, x2)                       # sketch coordinates on ZX: H=Z, V=X
    L = math.hypot(b[0] - a[0], b[1] - a[1])
    d = ((b[0] - a[0]) / L, (b[1] - a[1]) / L)
    n = (-d[1] * r, d[0] * r)
    prof = [a, b, (b[0] + n[0], b[1] + n[1]), (a[0] + n[0], a[1] + n[1])]
    return revolve(zx_plane(y0), prof, axis=(a[0], a[1], b[0], b[1]), name=name)

def tube_y(x, z, y1, y2, r, name=None):
    """Solid round tube along Y from y1 to y2, axis through (x, z)."""
    prof = [(y1, z), (y2, z), (y2, z + r), (y1, z + r)]
    return revolve(yz_plane(x), prof, axis=(y1, z, y2, z), name=name)

def ring_y(x, z, y1, y2, r_in, r_out, name=None):
    """Ring (tyre / rim / disc) around a Y axis through (x, z)."""
    prof = [(y1, z + r_in), (y2, z + r_in), (y2, z + r_out), (y1, z + r_out)]
    return revolve(yz_plane(x), prof, axis=(y1, z, y2, z), name=name)
