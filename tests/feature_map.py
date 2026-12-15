"""CATIA 3DEXPERIENCE automation feature map.

Run inside the catia MCP `execute_python` tool:
    exec(open(r"<repo>/tests/feature_map.py").read())
    run("session")        # or any section name, see SECTIONS
    report()              # prints the table
    cleanup()             # deletes everything named T_*

Safety: works only in the active Part, in bodies/sets named T_*. Never saves,
never creates/opens platform objects, never calls blocking dialogs.
"""
import math, os, tempfile, time

R = globals().setdefault("FM_RESULTS", {})
OUT = os.path.join(tempfile.gettempdir(), "catia_fm")
os.makedirs(OUT, exist_ok=True)

ed = catia.ActiveEditor
part = ed.ActiveObject
sf = part.ShapeFactory
hsf = part.HybridShapeFactory
sel = ed.Selection
oe = part.OriginElements
ins = ed.GetService("InertiaService")
_created = []


def _err(e):
    a = getattr(e, "args", ())
    if len(a) >= 3 and isinstance(a[2], tuple) and a[2][2]:
        return f"{a[2][1]}: {a[2][2]}"
    return f"{type(e).__name__}: {e}"[:160]


def mk(obj):
    _created.append(obj)
    return obj


def _rollback():
    for o in reversed(_created):
        try:
            sel.Clear(); sel.Add(o); sel.Delete()
        except Exception:
            pass
    _created.clear()


def t(cat, name, fn):
    _created.clear()
    try:
        d = fn()
        R[(cat, name)] = ("OK", "" if d is None else str(d)[:160])
    except Exception as e:
        R[(cat, name)] = ("FAIL", _err(e))
        _rollback()
        try:
            part.Update()
        except Exception:
            pass
    _created.clear()


def ref(o):
    return part.CreateReferenceFromObject(o)


def vol(o=None):
    return round(ins.GetInertiaElement(o if o is not None else part).GetVolume() * 1e9, 2)


def new_body(name):
    b = part.Bodies.Add()
    b.Name = name
    part.InWorkObject = b
    return b


def new_set(name):
    h = part.HybridBodies.Add()
    h.Name = name
    part.InWorkObject = h
    return h


def rect_sketch(body, plane, x0, y0, w, h, name=None):
    s = body.Sketches.Add(plane)
    if name:
        s.Name = name
    f = s.OpenEdition()
    p = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    for (a, b), (c, d) in zip(p, p[1:] + p[:1]):
        f.CreateLine(a, b, c, d)
    s.CloseEdition()
    return s


def box(body, x0, y0, w, h, height, plane=None):
    part.InWorkObject = body
    s = rect_sketch(body, plane or oe.PlaneXY, x0, y0, w, h)
    p = sf.AddNewPad(s, height)
    part.UpdateObject(p)
    return p


def topo(obj, kind):
    """References to faces/edges of obj via Selection.Search."""
    sel.Clear(); sel.Add(obj)
    sel.Search(f"Topology.{kind},sel")
    out = [sel.Item(i).Reference for i in range(1, sel.Count + 1)]
    sel.Clear()
    return out


def gsd(shape, hb):
    hb.AppendHybridShape(shape)
    part.UpdateObject(shape)
    return shape


def area(o):
    m = ed.GetService("MeasurableService").GetMeasurable(ref(o), 10)
    return round(m.GetArea() * 1e6, 2)


# ===================================================================== sections
def s_session():
    c = "1 Session"
    t(c, "Caption/Visible/Language", lambda: (catia.Caption, catia.Visible, catia.UserInterfaceLanguage))
    t(c, "GetWorkbenchId", lambda: catia.GetWorkbenchId())
    t(c, "StartWorkbench (same id)", lambda: catia.StartWorkbench(catia.GetWorkbenchId()))
    t(c, "Editors / ActiveEditor.Name", lambda: (catia.Editors.Count, ed.Name))
    t(c, "Windows / ActiveWindow.Caption", lambda: (catia.Windows.Count, catia.ActiveWindow.Caption))
    t(c, "ActiveDocument", lambda: catia.ActiveDocument.Name)
    t(c, "Documents collection", lambda: catia.Documents.Count)
    t(c, "SystemService.Environ", lambda: catia.SystemService.Environ("USERNAME"))
    def status_bar():
        catia.StatusBar = "catia-mcp test"
        return catia.StatusBar
    t(c, "StatusBar put/get", status_bar)
    t(c, "RefreshDisplay", lambda: catia.RefreshDisplay)
    t(c, "Undo transaction toggle", lambda: (catia.DisableNewUndoRedoTransaction(), catia.EnableNewUndoRedoTransaction()))
    t(c, "Evaluate VBScript", lambda: catia.SystemService.Evaluate(
        "Function F(a)\nF = a * 2\nEnd Function", 0, "F", [21]))
    t(c, "Evaluate CATPython (lang 7)", lambda: catia.SystemService.Evaluate(
        "def F(a):\n    return a * 2\n", 7, "F", [21]))
    t(c, "DisplayFileAlerts get", lambda: catia.DisplayFileAlerts)
    t(c, "CacheSize / SystemConfiguration", lambda: (catia.CacheSize, catia.SystemConfiguration.Version))


def s_viewer():
    c = "2 Viewer"
    v = catia.ActiveWindow.ActiveViewer
    t(c, "Reframe / ZoomIn / ZoomOut / Update", lambda: (v.Reframe(), v.ZoomIn(), v.ZoomOut(), v.Update()))
    t(c, "Width x Height", lambda: (v.Width, v.Height))
    t(c, "RenderingMode get", lambda: v.RenderingMode)
    for fmt, ext in ((4, "bmp"), (5, "jpg"), (2, "tif")):
        def cap(fmt=fmt, ext=ext):
            p = os.path.join(OUT, f"cap.{ext}")
            if os.path.exists(p):
                os.remove(p)
            v.CaptureToFile(fmt, p)
            return f"{os.path.getsize(p)} bytes"
        t(c, f"CaptureToFile {ext}", cap)
    vp = v.Viewpoint3D
    t(c, "Viewpoint3D.GetOrigin (py array out)", lambda: _chk_filled(vp.GetOrigin([0.0] * 3)))
    t(c, "Viewpoint3D FocusDistance/FieldOfView", lambda: (round(vp.FocusDistance, 1), round(vp.FieldOfView, 1)))
    def set_view():
        vp.PutSightDirection([-1.0, -1.0, -1.0]); vp.PutUpDirection([0.0, 0.0, 1.0]); v.Reframe()
        return "iso view set"
    t(c, "Viewpoint3D.PutSightDirection (py array in)", set_view)
    t(c, "GetBackgroundColor (py array out)", lambda: _chk_filled(v.GetBackgroundColor([0.0] * 3)))
    t(c, "NewCamera", lambda: v.NewCamera().Name)


def _chk_filled(tup):
    if not any(tup):
        raise RuntimeError(f"returned unfilled {tup}")
    return tup


def s_selection():
    c = "3 Selection & visuals"
    b = new_body("T_SelBody")
    p = box(b, 100, 0, 20, 20, 20)
    t(c, "Add/Count/Item/Clear", lambda: (sel.Clear(), sel.Add(p), sel.Count, sel.Item(1).Value.Name, sel.Clear()))
    def search_name():
        sel.Clear(); sel.Search("Name=Bracket*,all"); n = sel.Count; sel.Clear(); return f"{n} found"
    t(c, "Search by name", search_name)
    t(c, "Search Topology.Face", lambda: f"{len(topo(p, 'Face'))} faces")
    t(c, "Search Topology.Edge", lambda: f"{len(topo(p, 'Edge'))} edges")
    t(c, "Search Topology.CGMEdge", lambda: f"{len(topo(p, 'CGMEdge'))} edges")
    def color():
        sel.Clear(); sel.Add(b); sel.VisProperties.SetRealColor(200, 60, 60, 0); sel.Clear(); return "red"
    t(c, "VisProperties.SetRealColor", color)
    def opacity():
        sel.Clear(); sel.Add(b); sel.VisProperties.SetRealOpacity(128, 0); sel.Clear()
    t(c, "VisProperties.SetRealOpacity", opacity)
    def hide():
        sel.Clear(); sel.Add(b); vp = sel.VisProperties
        vp.SetShow(1); s1 = vp.GetShow(0); vp.SetShow(0); sel.Clear(); return f"hidden state read={s1}"
    t(c, "VisProperties.SetShow hide/show", hide)
    def copy_paste():
        n0 = part.Bodies.Count
        sel.Clear(); sel.Add(b); sel.Copy(); sel.Clear(); sel.Add(part); sel.Paste(); sel.Clear()
        n1 = part.Bodies.Count
        if n1 != n0 + 1:
            raise RuntimeError(f"bodies {n0}->{n1}")
        mk(part.Bodies.Item(n1)).Name = "T_Pasted"
        return "body pasted"
    t(c, "Copy/Paste body", copy_paste)
    t(c, "Rename feature", lambda: setattr(p, "Name", "T_Renamed") or p.Name)
    t(c, "Inactivate/Activate", lambda: (part.Inactivate(p), part.IsInactive(p), part.Activate(p), part.IsInactive(p)))
    t(c, "FindObjectByName", lambda: part.FindObjectByName("Bracket_Pad").Name)


def s_sketch():
    c = "4 Sketcher"
    b = new_body("T_SketchBody")
    s = b.Sketches.Add(oe.PlaneXY)
    f = s.OpenEdition()
    t(c, "CreatePoint", lambda: f.CreatePoint(0, -100).Name)
    t(c, "CreateLine", lambda: f.CreateLine(0, -100, 20, -100).Name)
    t(c, "CreateClosedCircle", lambda: f.CreateClosedCircle(50, -100, 5).Name)
    t(c, "CreateCircle (arc)", lambda: f.CreateCircle(80, -100, 5, 0, math.pi).Name)
    t(c, "CreateClosedEllipse", lambda: f.CreateClosedEllipse(110, -100, 1, 0, 8, 4).Name)
    def spline():
        pts = [f.CreateControlPoint(x, y) for x, y in ((130, -100), (140, -90), (150, -100))]
        return f.CreateSpline(pts).Name
    t(c, "CreateSpline (py list of control points)", spline)
    s.CloseEdition()
    t(c, "Sketch with lines -> GeometricElements", lambda: s.GeometricElements.Count)

    # constraints driving geometry
    def constrained():
        bb = new_body("T_CstBody"); mk(bb)
        sk = bb.Sketches.Add(oe.PlaneXY)
        ff = sk.OpenEdition()
        ln = ff.CreateLine(0, -150, 30, -150)
        cs = sk.Constraints.AddMonoEltCst(5, ref(ln))      # catCstTypeLength
        cs.Dimension.Value = 45.0
        sk.CloseEdition()
        part.UpdateObject(sk)
        L = math.dist(*[(p.GetCoordinates([0.0, 0.0])) for p in (ln.StartPoint, ln.EndPoint)])
        return f"length constraint set to 45 -> line now {L:.2f} (py array-out GetCoordinates)"
    t(c, "Constraint drives geometry (AddMonoEltCst length)", constrained)

    def h_v():
        bb = new_body("T_CstBody2"); mk(bb)
        sk = bb.Sketches.Add(oe.PlaneXY); ff = sk.OpenEdition()
        ln = ff.CreateLine(0, -200, 30, -195)
        sk.Constraints.AddMonoEltCst(10, ref(ln))          # horizontality
        sk.CloseEdition(); part.UpdateObject(sk)
        return f"{sk.Constraints.Count} cst, broken={sk.Constraints.BrokenConstraintsCount}"
    t(c, "Horizontality constraint", h_v)


def s_partdesign():
    c = "5 Part Design"
    b = new_body("T_PD")
    v0 = vol(b) if False else 0

    def pad_limits():
        bb = mk(new_body("T_Pad"))
        p = box(bb, 100, 50, 20, 20, 10)
        v1 = vol(bb)
        p.FirstLimit.Dimension.Value = 30.0
        part.UpdateObject(p)
        return f"vol {v1} -> {vol(bb)} after FirstLimit=30"
    t(c, "Pad + edit FirstLimit", pad_limits)

    def pad_two_sided():
        bb = mk(new_body("T_Pad2"))
        p = box(bb, 130, 50, 20, 20, 10)
        p.SecondLimit.Dimension.Value = 5.0
        part.UpdateObject(p)
        return f"vol {vol(bb)} (expect 6000)"
    t(c, "Pad SecondLimit", pad_two_sided)

    def pocket():
        bb = mk(new_body("T_Pocket"))
        box(bb, 160, 50, 20, 20, 20)
        s = rect_sketch(bb, oe.PlaneXY, 165, 55, 10, 10)
        pk = sf.AddNewPocket(s, 10.0)
        pk.DirectionOrientation = 1
        part.UpdateObject(pk)
        return f"vol {vol(bb)} (8000 - 1000 = 7000 expected)"
    t(c, "Pocket", pocket)

    def shaft():
        bb = mk(new_body("T_Shaft"))
        s = bb.Sketches.Add(oe.PlaneYZ)        # H=Y, V=Z
        f = s.OpenEdition()
        axis = f.CreateLine(-150, 0, -150, 30)
        s.CenterLine = axis
        for a, b2, c2, d in ((-150, 0, -140, 0), (-140, 0, -140, 30), (-140, 30, -150, 30)):
            f.CreateLine(a, b2, c2, d)
        s.CloseEdition()
        sh = sf.AddNewShaft(s)
        part.UpdateObject(sh)
        exp = math.pi * 10 ** 2 * 30
        return f"vol {vol(bb)} (cylinder r10 h30 = {exp:.1f})"
    t(c, "Shaft (sketch CenterLine)", shaft)

    def groove():
        bb = mk(new_body("T_Groove"))
        s = bb.Sketches.Add(oe.PlaneYZ); f = s.OpenEdition()
        ax = f.CreateLine(-200, 0, -200, 30); s.CenterLine = ax
        for seg in ((-200, 0, -190, 0), (-190, 0, -190, 30), (-190, 30, -200, 30)):
            f.CreateLine(*seg)
        s.CloseEdition(); part.UpdateObject(sf.AddNewShaft(s))
        g = bb.Sketches.Add(oe.PlaneYZ); f = g.OpenEdition()
        ax2 = f.CreateLine(-200, 0, -200, 30); g.CenterLine = ax2
        for seg in ((-192, 10, -188, 10), (-188, 10, -188, 20), (-188, 20, -192, 20), (-192, 20, -192, 10)):
            f.CreateLine(*seg)
        g.CloseEdition()
        gr = sf.AddNewGroove(g); part.UpdateObject(gr)
        return f"vol {vol(bb)} (< {math.pi*100*30:.0f})"
    t(c, "Groove", groove)

    def hole_sketch():
        bb = mk(new_body("T_HoleS"))
        box(bb, 190, 50, 20, 20, 10)
        s = bb.Sketches.Add(oe.PlaneXY); f = s.OpenEdition(); f.CreatePoint(200, 60); s.CloseEdition()
        h = sf.AddNewHoleFromSketch(s, 10.0); h.Diameter.Value = 6.0
        h.Reverse() if False else None
        part.UpdateObject(h)
        return f"vol {vol(bb)} (4000 - {math.pi*9*10:.1f} expected)"
    t(c, "Hole from sketch point", hole_sketch)

    def hole_point():
        bb = mk(new_body("T_HoleP"))
        p = box(bb, 220, 50, 20, 20, 10)
        top = [r for r in topo(p, "Face")]
        last = None
        for fr in top:       # find the face that gives a valid hole
            try:
                h = sf.AddNewHoleFromPoint(230, 60, 10, fr, 10.0); h.Diameter.Value = 6.0
                part.UpdateObject(h); last = h; break
            except Exception:
                try:
                    sel.Clear(); sel.Add(h); sel.Delete()
                except Exception:
                    pass
        if last is None:
            raise RuntimeError("no face accepted the hole")
        return f"vol {vol(bb)}"
    t(c, "Hole from point on face ref", hole_point)

    def rib():
        bb = mk(new_body("T_Rib"))
        path = bb.Sketches.Add(oe.PlaneXY); f = path.OpenEdition()
        f.CreateLine(100, 100, 140, 100); path.CloseEdition()
        prof = bb.Sketches.Add(oe.PlaneYZ); f = prof.OpenEdition()
        f.CreateClosedCircle(100, 0, 3); prof.CloseEdition()
        # profile plane YZ at X=0 is off-path; move it onto path via offset plane
        return _rib_on_offset(bb)
    t(c, "Rib (profile + center curve)", rib)

    def stiff():
        bb = mk(new_body("T_Stiff"))
        s = rect_sketch(bb, oe.PlaneYZ, 120, 0, 30, 2)   # thin slab, YZ plane
        part.UpdateObject(sf.AddNewPad(s, 20))
        return "skipped detail"
    # stiffener needs open profile between walls; not covered


def _rib_on_offset(bb):
    hb = new_set("T_RibPlanes"); mk(hb)
    pl = gsd(hsf.AddNewPlaneOffset(ref(oe.PlaneYZ), 100.0, False), hb)
    part.InWorkObject = bb
    path = bb.Sketches.Add(oe.PlaneXY); f = path.OpenEdition()
    f.CreateLine(100, 100, 160, 100); path.CloseEdition()
    prof = bb.Sketches.Add(ref(pl)); f = prof.OpenEdition()
    f.CreateClosedCircle(100, 0, 3); prof.CloseEdition()
    r = sf.AddNewRib(prof, path); part.UpdateObject(r)
    return f"vol {vol(bb)} (r3 x 60 = {math.pi*9*60:.1f})"


def s_dressup():
    c = "6 Dress-up (needs face/edge refs)"
    def mkbox(name, x):
        bb = mk(new_body(name)); return bb, box(bb, x, 150, 30, 30, 30)

    def fillet():
        bb, p = mkbox("T_Fillet", 100)
        e = topo(p, "Edge")[0]
        f = sf.AddNewSolidEdgeFilletWithConstantRadius(e, 1, 5.0); part.UpdateObject(f)
        return f"vol {vol(bb)} (<27000)"
    t(c, "Edge fillet (Solid*)", fillet)

    def fillet_v5():
        bb, p = mkbox("T_Fillet5", 140)
        e = topo(p, "Edge")[0]
        f = sf.AddNewEdgeFilletWithConstantRadius(e, 1, 5.0); part.UpdateObject(f)
        return f"vol {vol(bb)}"
    t(c, "Edge fillet (V5 name)", fillet_v5)

    def chamfer():
        bb, p = mkbox("T_Chamfer", 180)
        e = topo(p, "Edge")[0]
        ch = sf.AddNewChamfer(e, 0, 1, 0, 3.0, 45.0); part.UpdateObject(ch)
        return f"vol {vol(bb)} (<27000)"
    t(c, "Chamfer", chamfer)

    def shell():
        bb, p = mkbox("T_Shell", 220)
        last = None
        for fr in topo(p, "Face"):
            try:
                s = sf.AddNewShell(fr, 2.0, 0.0); part.UpdateObject(s); last = s; break
            except Exception:
                _del(s if 's' in dir() else None)
        if last is None:
            raise RuntimeError("shell failed on every face")
        return f"vol {vol(bb)} (thin)"
    t(c, "Shell", shell)

    def thickness():
        bb, p = mkbox("T_Thick", 260)
        fr = topo(p, "Face")[0]
        th = sf.AddNewThickness(fr, 5.0); part.UpdateObject(th)
        return f"vol {vol(bb)} (27000 + 4500 = 31500)"
    t(c, "Thickness", thickness)

    def draft():
        bb, p = mkbox("T_Draft", 300)
        faces = topo(p, "Face")
        d = sf.AddNewDraft(faces[0], ref(oe.PlaneXY), 0, ref(oe.PlaneXY), 0.0, 0.0, 1.0, 0, 5.0, 0)
        part.UpdateObject(d)
        return f"vol {vol(bb)}"
    t(c, "Draft", draft)

    def autofillet():
        bb, p = mkbox("T_AutoFillet", 340)
        a = sf.AddNewAutoFillet(2.0, 2.0); part.UpdateObject(a)
        return f"vol {vol(bb)}"
    t(c, "AutoFillet", autofillet)


def _del(o):
    if o is None:
        return
    try:
        sel.Clear(); sel.Add(o); sel.Delete()
    except Exception:
        pass


def s_transform():
    c = "7 Patterns, booleans, transforms"
    hb = mk(new_set("T_Dirs"))
    lx = gsd(hsf.AddNewLinePtDir(gsd(hsf.AddNewPointCoord(0, 0, 0), hb), hsf.AddNewDirectionByCoord(1, 0, 0), 0, 10, False), hb)
    ly = gsd(hsf.AddNewLinePtDir(gsd(hsf.AddNewPointCoord(0, 0, 0), hb), hsf.AddNewDirectionByCoord(0, 1, 0), 0, 10, False), hb)
    lz = gsd(hsf.AddNewLinePtDir(gsd(hsf.AddNewPointCoord(0, 0, 0), hb), hsf.AddNewDirectionByCoord(0, 0, 1), 0, 10, False), hb)
    _created.clear()   # keep helper set for this section

    def rect():
        bb = mk(new_body("T_RectPat"))
        p = box(bb, 100, 200, 10, 10, 10)
        rp = sf.AddNewRectPattern(p, 3, 2, 20.0, 20.0, 1, 1, ref(lx), ref(ly), True, True, 0.0)
        part.UpdateObject(rp)
        return f"vol {vol(bb)} (6 x 1000 = 6000)"
    t(c, "RectPattern", rect)

    def circ():
        bb = mk(new_body("T_CircPat"))
        p = box(bb, 30, -5, 10, 10, 10)
        cp = sf.AddNewCircPattern(p, 1, 4, 20.0, 90.0, 1, 1, ref(lz), ref(lz), True, 0.0, True)
        part.UpdateObject(cp)
        return f"vol {vol(bb)} (4 x 1000 = 4000)"
    t(c, "CircPattern", circ)

    def mirror():
        bb = mk(new_body("T_Mirror"))
        box(bb, 100, 250, 10, 10, 10)
        m = sf.AddNewMirror(ref(oe.PlaneZX)); part.UpdateObject(m)
        return f"vol {vol(bb)} (2000)"
    t(c, "Mirror", mirror)

    def boolean(kind, expect):
        def fn():
            a = mk(new_body(f"T_{kind}_A")); box(a, 100, 300, 20, 20, 20)
            bt = mk(new_body(f"T_{kind}_B")); box(bt, 110, 310, 20, 20, 20)
            part.InWorkObject = a
            op = getattr(sf, f"AddNew{kind}")(bt); part.UpdateObject(op)
            return f"vol {vol(a)} (expect {expect})"
        return fn
    t(c, "Boolean Add", boolean("Add", "16000 - 2000 = 14000"))
    t(c, "Boolean Remove", boolean("Remove", "8000 - 2000 = 6000"))
    t(c, "Boolean Intersect", boolean("Intersect", "2000"))
    t(c, "Boolean Assemble", boolean("Assemble", "14000"))

    def split():
        bb = mk(new_body("T_Split"))
        box(bb, 100, 350, 20, 20, 20)
        h2 = new_set("T_SplitPl"); mk(h2)
        pl = gsd(hsf.AddNewPlaneOffset(ref(oe.PlaneXY), 10.0, False), h2)
        part.InWorkObject = bb
        s = sf.AddNewSplit(ref(pl), 0); part.UpdateObject(s)
        return f"vol {vol(bb)} (4000)"
    t(c, "Split by plane", split)

    def translate():
        bb = mk(new_body("T_Translate"))
        box(bb, 100, 400, 10, 10, 10)
        tr = sf.AddNewTranslate2(25.0)
        hs = tr.HybridShape
        hs.VectorType = 0
        hs.Direction = hsf.AddNewDirection(ref(lx))
        hs.DistanceValue = 25.0
        part.UpdateObject(tr)
        return f"vol {vol(bb)}"
    t(c, "Translate (body transform)", translate)

    def scaling():
        bb = mk(new_body("T_Scale"))
        box(bb, 100, 450, 10, 10, 10)
        sc = sf.AddNewScaling2(ref(oe.PlaneXY), 2.0); part.UpdateObject(sc)
        return f"vol {vol(bb)} (scaled)"
    t(c, "Scaling", scaling)

    def loft():
        bb = mk(new_body("T_Loft"))
        h2 = new_set("T_LoftPl"); mk(h2)
        pl = gsd(hsf.AddNewPlaneOffset(ref(oe.PlaneXY), 30.0, False), h2)
        part.InWorkObject = bb
        s1 = rect_sketch(bb, oe.PlaneXY, 200, 400, 20, 20)
        s2 = bb.Sketches.Add(ref(pl)); f = s2.OpenEdition()
        pts = [(205, 405), (215, 405), (215, 415), (205, 415)]
        for (a, b2), (c2, d) in zip(pts, pts[1:] + pts[:1]):
            f.CreateLine(a, b2, c2, d)
        s2.CloseEdition()
        lo = sf.AddNewLoft(); h = lo.HybridShape
        h.AddSectionToLoft(ref(s1), 1, None); h.AddSectionToLoft(ref(s2), 1, None)
        part.UpdateObject(lo)
        return f"vol {vol(bb)} (frustum 400->100, h30 = 7000)"
    t(c, "Multi-section solid (Loft)", loft)


def s_gsd():
    c = "8 GSD (wireframe & surfaces)"
    hb = new_set("T_GSD")
    st = {}

    def g(name, fn):
        def run_():
            o = fn(); gsd(o, hb); st[name] = o; return o.Name
        t(c, name, run_)
    g("Point coord", lambda: hsf.AddNewPointCoord(0, -300, 0))
    g("Point coord 2", lambda: hsf.AddNewPointCoord(40, -300, 0))
    g("Line pt-pt", lambda: hsf.AddNewLinePtPt(ref(st["Point coord"]), ref(st["Point coord 2"])))
    g("Plane offset", lambda: hsf.AddNewPlaneOffset(ref(oe.PlaneXY), 50.0, False))
    g("Plane 3 points", lambda: hsf.AddNewPlane3Points(ref(st["Point coord"]), ref(st["Point coord 2"]),
                                                       ref(gsd(hsf.AddNewPointCoord(0, -260, 10), hb))))
    g("Circle ctr-rad", lambda: hsf.AddNewCircleCtrRad(ref(st["Point coord"]), ref(oe.PlaneXY), False, 15.0))
    def spline():
        sp = hsf.AddNewSpline()
        for x, y in ((0, -350), (20, -340), (40, -355), (60, -345)):
            sp.AddPoint(ref(gsd(hsf.AddNewPointCoord(x, y, 0), hb)))
        return sp
    g("Spline through points", spline)
    g("Polyline", lambda: _poly(hb))
    g("Helix", lambda: hsf.AddNewHelix(ref(lz_axis(hb)), False, ref(gsd(hsf.AddNewPointCoord(20, 0, 0), hb)), 5.0, 30.0, False, 0.0, 0.0, False))
    g("Extrude (surface)", lambda: hsf.AddNewExtrude(ref(st["Line pt-pt"]), 20.0, 0.0, hsf.AddNewDirectionByCoord(0, 0, 1)))
    t(c, "Measure extrude area (MeasurableService)", lambda: f"{area(st['Extrude (surface)'])} mm2 (40x20=800)")
    g("Revolve", lambda: hsf.AddNewRevol(ref(st["Line pt-pt"]), 0.0, 90.0, ref(lz_axis(hb))))
    g("Offset surface", lambda: hsf.AddNewOffset(ref(st["Extrude (surface)"]), 5.0, False, 0.01))
    g("Sphere", lambda: hsf.AddNewSphere(ref(st["Point coord"]), None, -90.0, 90.0, 0.0, 360.0) if _sph_radius() else None)
    g("Cylinder", lambda: hsf.AddNewCylinder(ref(st["Point coord 2"]), 10.0, 20.0, 0.0, hsf.AddNewDirectionByCoord(0, 0, 1)))
    g("Fill (from circle)", lambda: _fill(st["Circle ctr-rad"]))
    g("Join", lambda: _join(st["Extrude (surface)"], st["Offset surface"]))
    g("Intersection", lambda: hsf.AddNewIntersection(ref(st["Extrude (surface)"]), ref(st["Plane offset"]))
      if False else hsf.AddNewIntersection(ref(st["Extrude (surface)"]), ref(gsd(hsf.AddNewPlaneOffset(ref(oe.PlaneXY), 10.0, False), hb))))
    g("Project point on surface", lambda: hsf.AddNewProject(ref(gsd(hsf.AddNewPointCoord(20, -310, 10), hb)), ref(st["Extrude (surface)"])))
    g("Split surface", lambda: hsf.AddNewHybridSplit(ref(st["Extrude (surface)"]), ref(gsd(hsf.AddNewPlaneOffset(ref(oe.PlaneYZ), 20.0, False), hb)), 1))
    g("Symmetry", lambda: hsf.AddNewSymmetry(ref(st["Line pt-pt"]), ref(oe.PlaneZX)))
    g("Translate", lambda: hsf.AddNewTranslate(ref(st["Line pt-pt"]), hsf.AddNewDirectionByCoord(0, 0, 1), 15.0))
    g("Extract face", lambda: hsf.AddNewExtract(ref(st["Extrude (surface)"])))
    g("Boundary", lambda: hsf.AddNewBoundaryOfSurface(ref(st["Extrude (surface)"])))
    g("Sweep (explicit)", lambda: hsf.AddNewSweepExplicit(ref(st["Circle ctr-rad"]), ref(st["Line pt-pt"])))
    def loft():
        c1 = st["Circle ctr-rad"]
        c2 = gsd(hsf.AddNewCircleCtrRad(ref(gsd(hsf.AddNewPointCoord(0, -300, 40), hb)),
                                        ref(st["Plane offset"]), False, 8.0), hb)
        lo = hsf.AddNewLoft(); lo.AddSectionToLoft(ref(c1), 1, None); lo.AddSectionToLoft(ref(c2), 1, None)
        return lo
    g("Loft (surface)", loft)
    t(c, "Hide GSD element (GSMVisibility)", lambda: hsf.GSMVisibility(ref(st["Point coord"]), 0))
    t(c, "GetGeometricalFeatureType", lambda: hsf.GetGeometricalFeatureType(ref(st["Extrude (surface)"])))

    def close_surface():
        bb = mk(new_body("T_CloseSurf"))
        cs = sf.AddNewCloseSurface(ref(st["Sphere"])) if "Sphere" in st else None
        if cs is None:
            raise RuntimeError("no sphere to close")
        part.UpdateObject(cs); return f"vol {vol(bb)}"
    t(c, "Close surface -> solid", close_surface)

    def thick_surface():
        bb = mk(new_body("T_ThickSurf"))
        ts = sf.AddNewThickSurface(ref(st["Extrude (surface)"]), 0, 2.0, 0.0); part.UpdateObject(ts)
        return f"vol {vol(bb)} (800 x 2 = 1600)"
    t(c, "Thick surface -> solid", thick_surface)


def _sph_radius():
    return True


def _poly(hb):
    pl = hsf.AddNewPolyline()
    for i, (x, y) in enumerate(((80, -300), (100, -300), (100, -280))):
        pl.InsertElement(ref(gsd(hsf.AddNewPointCoord(x, y, 0), hb)), i + 1)
    return pl


def _fill(curve):
    f = hsf.AddNewFill(); f.AddBound(ref(curve)); return f


def _join(a, b):
    j = hsf.AddNewJoin(ref(a), ref(b)); j.SetConnex(False); return j


_LZ = {}
def lz_axis(hb):
    if "z" not in _LZ:
        _LZ["z"] = gsd(hsf.AddNewLinePtDir(gsd(hsf.AddNewPointCoord(0, 0, 0), hb),
                                           hsf.AddNewDirectionByCoord(0, 0, 1), 0, 50, False), hb)
    return _LZ["z"]


def s_knowledge():
    c = "9 Knowledge"
    ps, rs = part.Parameters, part.Relations
    st = {}
    def mkp(kind, fn):
        def run_():
            p = fn(); st[kind] = p; mk(p) if False else None; return f"{p.Name} = {p.ValueAsString()}"
        t(c, f"Create {kind} parameter", run_)
    mkp("Length", lambda: ps.CreateDimension("T_Len", "LENGTH", 12.5))
    mkp("Angle", lambda: ps.CreateDimension("T_Ang", "ANGLE", 30.0))
    mkp("Real", lambda: ps.CreateReal("T_Real", 3.5))
    mkp("Integer", lambda: ps.CreateInteger("T_Int", 4))
    mkp("String", lambda: ps.CreateString("T_Str", "hello"))
    mkp("Boolean", lambda: ps.CreateBoolean("T_Bool", True))
    t(c, "Parameter ValuateFromString", lambda: (st["Length"].ValuateFromString("20mm"), st["Length"].Value)[1])
    t(c, "Parameter range/comment", lambda: (setattr(st["Length"], "Comment", "test"), st["Length"].Comment)[1])
    t(c, "Parameters lookup by name", lambda: ps.Item("T_Len").Name)

    def formula_drives_pad():
        bb = mk(new_body("T_KwPad"))
        p = box(bb, 100, 500, 10, 10, 10)
        drv = ps.CreateDimension("T_Drive", "LENGTH", 25.0)
        lim = p.FirstLimit.Dimension
        fm = rs.CreateFormula("T_Formula", "", lim, ps.GetNameToUseInRelation(drv) + " * 2")
        part.Update()
        v1 = vol(bb)
        drv.Value = 5.0; part.Update()
        return f"pad driven by formula: vol {v1} -> {vol(bb)} (5000 -> 1000)"
    t(c, "Formula drives feature", formula_drives_pad)
    t(c, "CreateCheck", lambda: rs.CreateCheck("T_Check", "", ps.GetNameToUseInRelation(st["Length"]) + " > 1mm").Name)
    t(c, "CreateProgram (rule)", lambda: rs.CreateProgram("T_Rule", "", "if " + ps.GetNameToUseInRelation(st["Integer"]) + " > 2 { " + ps.GetNameToUseInRelation(st["Real"]) + " = 9 }").Name)
    t(c, "CreateSetOfParameters", lambda: ps.CreateSetOfParameters(part).Name)
    def design_table():
        path = os.path.join(OUT, "dt.txt")
        with open(path, "w") as f:
            f.write("T_DTLen (mm)\n10\n20\n30\n")
        ps.CreateDimension("T_DTLen", "LENGTH", 10.0)
        dt = rs.CreateDesignTable("T_DT", "", False, path)
        return f"{dt.Name}, configs={dt.ConfigurationsNb}"
    t(c, "Design table from txt file", design_table)


def s_measure():
    c = "10 Measure"
    ie = ins.GetInertiaElement(part)
    t(c, "Inertia part volume/area/mass", lambda: (vol(), round(ie.GetArea() * 1e6, 1), round(ie.GetMass(), 3)))
    t(c, "Inertia GetCOGPosition (py scalar out)", lambda: [round(x * 1000, 2) for x in ie.GetCOGPosition()])
    t(c, "Inertia GetInertiaMatrix (py array out)", lambda: _chk_filled(ie.GetInertiaMatrix([0.0] * 9)))
    t(c, "Inertia GetPrincipalMoments (py array out)", lambda: _chk_filled(ie.GetPrincipalMoments([0.0] * 3)))
    t(c, "Inertia of single body", lambda: vol(part.MainBody))
    t(c, "InertiaBoxService", lambda: _ibox())
    def face_measure():
        pad = part.FindObjectByName("Bracket_Pad")
        faces = topo(pad, "Face")
        ms = ed.GetService("MeasurableService")
        areas = sorted(round(ms.GetMeasurable(f, 10).GetArea() * 1e6, 1) for f in faces)
        return f"{len(faces)} faces, largest {areas[-3:]}"
    t(c, "MeasurableService face areas", face_measure)
    def cyl():
        h = part.FindObjectByName("Base_Holes")
        ms = ed.GetService("MeasurableService")
        out = []
        for f in topo(h, "Face"):
            try:
                out.append(round(ms.GetMeasurable(f, 5).GetRadius() * 1000, 2))
            except Exception:
                pass
        if not out:
            raise RuntimeError("no cylinder measured")
        return f"hole radii {out}"
    t(c, "MeasurableCylinder radius of hole", cyl)
    t(c, "MeasureService exists", lambda: ed.GetService("MeasureService").Name)


def _ibox():
    s = ed.GetService("InertiaBoxService")
    return s.Name


def s_export():
    c = "11 Export / files"
    for ext in ("stp", "stl", "igs", "3dxml", "wrl", "CATPart", "cgr"):
        def ex(ext=ext):
            p = os.path.join(OUT, f"export.{ext}")
            if os.path.exists(p):
                os.remove(p)
            catia.ActiveDocument.ExportData(p, ext)
            return f"{os.path.getsize(p)} bytes"
        t(c, f"ActiveDocument.ExportData {ext}", ex)


def s_plm():
    c = "12 PLM (read-only)"
    t(c, "PLMProductService.RootOccurrence", lambda: ed.GetService("PLMProductService").RootOccurrence.Name)
    t(c, "PLMProductService.EditedContent", lambda: ed.GetService("PLMProductService").EditedContent.Count)
    def ref_attrs():
        ro = ed.GetService("PLMProductService").RootOccurrence
        r = ro.ReferenceRootOccurrenceOf
        return {a: r.GetAttributeValue(a) for a in ("V_Name", "PLM_ExternalID", "V_description", "revision", "current")}
    t(c, "Root reference attributes", ref_attrs)
    def child_occ():
        ro = ed.GetService("PLMProductService").RootOccurrence
        return [ro.Occurrences.Item(i).Name for i in range(1, ro.Occurrences.Count + 1)]
    t(c, "Child occurrences", child_occ)
    t(c, "Part.Parent (rep ref)", lambda: part.Parent.Name)
    t(c, "Rep reference attributes", lambda: part.Parent.GetAttributeValue("V_Name"))
    t(c, "SearchService exists", lambda: ed.GetService("SearchService").Name if False else catia.GetSessionService("Search").Name)
    t(c, "GetSessionService PLMOpenService (no call)", lambda: catia.GetSessionService("PLMOpenService").Name)
    t(c, "GetSessionService PLMPropagateService (no call)", lambda: catia.GetSessionService("PLMPropagateService").Name)
    t(c, "GetSessionService PLMNewService (no call)", lambda: catia.GetSessionService("PLMNewService").Name)


SECTIONS = {
    "session": s_session, "viewer": s_viewer, "selection": s_selection, "sketch": s_sketch,
    "partdesign": s_partdesign, "dressup": s_dressup, "transform": s_transform, "gsd": s_gsd,
    "knowledge": s_knowledge, "measure": s_measure, "export": s_export, "plm": s_plm,
}


def run(name):
    t0 = time.time()
    try:
        SECTIONS[name]()
    except Exception as e:
        R[(name, "SECTION SETUP")] = ("FAIL", _err(e))
    try:
        part.Update()
        upd = "part updates OK"
    except Exception as e:
        upd = "PART UPDATE FAILS: " + _err(e)
    n = [v for k, v in R.items() if k[0][0:2].strip() and True]
    print(f"{name}: done in {time.time()-t0:.1f}s, {upd}")
    report(name)


def report(only=None):
    rows = sorted(R.items())
    for (cat, nm), (st, d) in rows:
        if only and not cat.lower().split(" ", 1)[-1].startswith(only[:4]) and not cat == only:
            continue
        print(f"{st:4} | {cat} | {nm} | {d}")


def cleanup():
    sel.Clear()
    n = 0
    for coll in (part.Bodies, part.HybridBodies):
        for i in range(coll.Count, 0, -1):
            o = coll.Item(i)
            if o.Name.startswith("T_"):
                try:
                    sel.Clear(); sel.Add(o); sel.Delete(); n += 1
                except Exception as e:
                    print("could not delete", o.Name, _err(e))
    ps, rs = part.Parameters, part.Relations
    for coll in (rs, ps):
        for i in range(coll.Count, 0, -1):
            try:
                o = coll.Item(i)
                if o.Name.split("\\")[-1].startswith("T_"):
                    sel.Clear(); sel.Add(o); sel.Delete(); n += 1
            except Exception:
                pass
    sel.Clear()
    part.Update()
    print(f"deleted {n} test objects; bodies now {[part.Bodies.Item(i).Name for i in range(1, part.Bodies.Count+1)]}, "
          f"sets {part.HybridBodies.Count}, params {ps.Count}, relations {rs.Count}")
