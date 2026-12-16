# CATIA automation feature map: 3DEXPERIENCE R2026x (6.429)

Tested 2026-12-15 against the live session through the `catia` MCP, in Part Design (`PrtCfg`).
The suite is [tests/feature_map.py](tests/feature_map.py); the raw results are in [tests/feature_map_results.json](tests/feature_map_results.json).
"OK" means the result was checked against a hand-calculated volume, area or centre of gravity, unless the evidence column says otherwise.
Nothing was saved, and no platform object was created. All test geometry was deleted afterwards; the bracket is unchanged at 63,673.45 mm³.

## Works

| Area | What works | Evidence |
|---|---|---|
| Session | Caption, Visible, language, `GetWorkbenchId`, `StartWorkbench`, `Editors`, `Windows`, `SystemService.Environ`, `SystemConfiguration` (6 / 429 / 0), undo-transaction toggle, `Evaluate` with VBScript | VBScript `F(21)` returned 42 |
| Viewer | `Reframe`, zoom, `Update`, `Viewpoint3D` put sight/up direction, focus distance, `NewCamera`, `CaptureToFile` in BMP, JPG and TIFF | files written (JPG about 100 KB) |
| Selection | Add/Item/Clear, `Search` by name, **`Search "Topology.Face,sel"` / `"Topology.Edge,sel"` gives face and edge references**, Copy/Paste of a body, rename, Inactivate/Activate, `FindObjectByName` | 6 faces and 12 edges on a box |
| Visuals | `VisProperties` color, opacity, show/hide | |
| Sketcher | point, line, arc, circle, ellipse, spline from control points, constraints (`AddMonoEltCst`) | a radius constraint set to 10 drove the pad volume to exactly π·10²·10 |
| Part Design | Pad (edit First/Second limit), Pocket (see the direction trap below), Shaft (`sketch.CenterLine = line`), Groove, Hole from a point on a face, Hole from a sketch (with `Reverse()`), Rib | all volumes exact |
| Dress-ups | Edge fillet (both the `Solid*` and V5 method names), Chamfer, Shell, Thickness, AutoFillet | fillet −160.95 mm³ = (1−π/4)·5²·30 |
| Patterns and booleans | RectPattern, CircPattern, Mirror, Add, Remove, Intersect, Assemble, Split by plane, Scaling, Translate (centre of gravity moved +25 mm), multi-section solid from circles | all exact |
| GSD | points, lines, planes (offset, 3 points), circle, spline, polyline, helix, extrude, revolve, offset, sphere, cylinder, fill, join, intersection, projection, split, symmetry, translate, extract, boundary, sweep, multi-section surface, show/hide, close surface → solid, thick surface → solid | sphere area 4π·10², extrude area 800 mm² |
| Knowledge | length, angle, real, integer, string and boolean parameters, `ValuateFromString`, comments, `CreateFormula` driving a feature, `CreateLaw` | a formula on pad length took the volume from 5000 to 1000 |
| Measure | `InertiaService` (volume, area, mass, centre of gravity), per body; `MeasurableService` face area and cylinder radius; inertia matrix, principal moments and bounding box **through VBScript** | the bracket's volume is exact |
| Product tools | `product_tree` / `product_info` read the root and its children (name, PLM id, shapes, position). `Position.GetAbsComponents` gives the component's X, Y, Z axis directions then its origin (point p of the part lands at x·X + y·Y + z·Z + origin). Component Part: `occurrence.RepOccurrences(i).RelatedRepInstance.ReferenceInstanceOf.GetItem("Part")`; read calls, `MeasurableService` and Topology search work on it from the product editor, in the part's own coordinates. `InertiaService.GetInertiaElement(occurrence)` gives volume, mass and COG in product coordinates; on the root occurrence it is the whole product. Tested 2026-12-16 on a 4-component product opened from the platform | `tests/test_product.py` 21/21: 4 components sum to the total exactly (119,919.276 mm³); part volume = occurrence volume; the part's COG mapped through the position = CATIA's assembly COG within 0.02 mm; write tools refused on a component |
| Faces / edges | classify and measure every face/edge (see Traps for how); `GetPlane` via VBScript with the face Reference passed as an `Evaluate` argument; constraint `Type`/`Status`/`Dimension`; `GetAbsoluteAxisData` and `Point2D.GetCoordinates` via VBScript | `tests/test_topology.py` 14/14: a 3 mm fillet on the edge chosen by geometry removed exactly (1−π/4)·9·40 = 77.257 mm³ |
| Windows | list captions, `Window.Activate()` switches the active editor (tools follow it) | `tests/test_check.py` |
| Health check | `Body.InBooleanOperation`, `Constraint.Status`, `Formula.Activated` / `Value`, `IsInactive` / `IsUpToDate` per feature | `tests/test_check.py` 13/13 on a part built with one of each problem |
| Design checks | parameter study (set, update, measure, restore); body overlap by copy/paste + `AddNewIntersect` on temporary copies; cross-section by `AddNewIntersection(body, plane)` (outline length) and a 0.1 mm slab intersect (area) | `tests/test_wide.py` 30/30: overlap 2000 exact, section 1157.080 exact |
| Distance (crash-safe) | minimum distance between two elements by alternating `DistanceMinToPoint` calls from the extreme points and COG of both (the `distance` tool); never uses `DistanceMinTo` | `tests/test_distance.py` 9/9 exact: parallel faces 7, box-cylinder 35, corner-corner 17.3205, concave U 8, cylinder-cylinder 12, touching 0 |
| Parametric sketches | shared corner points (`Line2D.StartPoint/EndPoint = Point2D`), H/V (`AddMonoEltCst` 10/13), length (5) and radius (14) dims, position by `AddBiEltCst(1, point, AbsoluteAxis.VerticalReference / HorizontalReference)`; constraint `Name` is settable and becomes the parameter path `Sketch\Width\Length`. Circle centre: create a `Point2D` and assign `Circle2D.CenterPoint` (reading it on a plain closed circle fails) | `tests/test_param.py` 16/16: width 40→60 = +4000 exact, edge stays put, formula-driven resize |
| Selection geometry | `Selection.Item(i).Type` (`PlanarFace`, `...Edge`) + `.Reference` measured like topology | `tests/test_param.py` |
| Hole types, sweeps | counterbored (`Type=2`, `HeadDiameter`, `HeadDepth`), countersunk (`Type=3`, `CounterSunkMode=2`, `HeadAngle`, `HeadDiameter`); depth counts from the face, head included. `AddNewRib`, `AddNewSlot` | `tests/test_features2.py` 8/8, volumes exact |
| Report | Markdown report (iso + 4-view images, mass, X/Y/Z box, feature definitions, parameters/formulas via `Formula.GetOutParameter(1)`, health check) written to a local folder: the practical stand-in for drawings/export | `tests/test_param.py` |
| Window layout | `ActiveWindow.Layout` get/put (0 tree only, 1 geometry only, 2 both): the screenshot tool sets 1 during capture so the tree is not in the image, then restores it | |
| PLM read-only | `PLMProductService.RootOccurrence`, reference attributes (`V_Name`, `PLM_ExternalID`), `Part.Parent` (3D Shape rep), getting the New/Open/Propagate/Search services (not called) | |
| **Platform search and open** (tested 2026-12-16) | `GetSessionService("Search").DatabaseSearch`: `BaseType` `VPMReference` (products, 3D Parts), `VPMRepReference` (3D Shapes) or `Drawing`; `AddEasyCriteria` on `V_Name`, `PLM_ExternalID`, `owner`, `V_usage`, `revision` (wildcards OK, criteria ANDed); extended mode (`Mode=1`, `AddExtendedCriteria` with EQ/LIKE) works; `SortBy("C_modified", 1)` = newest first; 60 hits per page; `PnOService.Person.PersonID` for "mine". `PLMOpenService.PLMOpen(entity)` from Python opens the object in a new tab; a 3D Part opens in Part Design with the Part active | `tests/test_platform.py` 11/11: exact id = 1 hit, AND of name + wrong id = 0, page 2 differs from page 1, one owned 3D Part opened in 10 s and `describe_part` read it (volume and mass from its applied material) |
| **Drawing tab** (tested 2026-12-16 by the drawing session, not re-run here) | `PLMNewService.PLMCreate "Drawing", ed` (VBScript) opens a new unsaved Drawing tab; `ActiveObject` is a `DrawingRoot`, `Sheets.ActiveSheet` is "Sheet.1" with 2 views. `DrawingViews.AddFrontView(x, y, name, 1,0,0, 0,1,0)` creates a view, but it is **not linked to the 3D** (`IsGenerative()` = False, 1 geometric element) | reported by that session |

## Does not work

| What | Result | Workaround |
|---|---|---|
| `catia.ActiveDocument` | fails | use `catia.ActiveEditor.ActiveObject`, which is the Part |
| **File export** (`ExportData` to stp, stl, igs, 3dxml, CATPart, wrl, cgr or pdf) | fails on every session document; no export or exchange service exists | export manually in 3DEXPERIENCE. Screenshots still work. |
| **Generative drawing views**: `DrawingViews.DrawingDefineGenView.DefineFrontView(x, y, iListofPrdInst, iPlane, iViewStyle, iComputeUpdate, iViewProp)` (same for `DefineIsometricView`; `DefineProjectionView` takes a parent view) | "Type mismatch" with `Array(Part)` or `Array(Part.Parent)` (the VPMRepReference) as the instance list, plane `Array(1,0,0,0,1,0)`, style `""` or `"Default"`, and iViewProp `0` or `""`. Tested 2026-12-16 by the drawing session. `DrawingGenService` (the only other holder of a `DrawingGenViewProperties` getter, `DrawingGenViewProp`) does not exist: `GetService` fails at session level, on the Welcome page editor and on the Drawing editor (tested 2026-12-16). With **`Nothing` for iViewProp** (VBScript) the call is accepted (no type mismatch, **no crash**), but CATIA then answers "The method DefineFrontView failed" for every instance list tried: a standalone 3D Shape's `Part`, `Part.MainBody`, `Part.Parent` (VPMRepReference), a product's `RootOccurrence` (product with 0 children and 1 rep, and one with 4 children) and `RepOccurrences(1)`; style `""`/`"Default"`, update True/False. The drawing was a standalone `PLMCreate("Drawing")`. Probable cause, not verified: a generative view needs the drawing to live in, or be opened from, the product's context, and there is no automation route for that here. **Status: linked views BLOCKED** (tested 2026-12-16 by the drawing session) | `examples/drawing2d.py` draws a complete A3 drawing (SVG/PDF/PNG) from the B-rep without the drafting API: edges from Topology search, arcs from `MeasurableCircle` via VBScript, hidden lines from face occlusion, solid vs hole from the face's `Reference.DisplayName` prefix (`Brp:(Pad.2;...`) |
| Draft (`AddNewDraft`) | fails on all 6 faces, from both Python and VBScript, with the V5 argument list | none found |
| Knowledge checks, rules (`CreateProgram`), sets of equations, design tables | the method fails, even for a trivial `1 > 0` | possibly a licence or role limit (not verified) |
| `PLMNewService.PLMCreate` for products (`VPMReference`, `Physical Product`, `3DPart`, `PLMProductDS`), from Python and VBScript, also after `SetAttributeValue "V_Name"` | "The method PLMCreate failed", empty `getLastError`, nothing created. `PLMCreate "3DShape", ed` (VBScript) **works** and opens a standalone 3D Shape with no product. Tested 2026-12-15. | create assemblies by hand (Insert Existing / New Product) |
| `VPMReference.Instances.Add(reference)` (insert a component), from VBScript and Python, into a new empty Physical Product, inserting a product open in another tab | "The method Add failed", nothing added. Tested 2026-12-15. | insert components by hand (Insert Existing Product) |
| `Window.Close()` on an unsaved new 3D Shape | blocks: CATIA opens a save prompt and the call waits until the user answers (other COM calls keep working). Tested 2026-12-15. | close tabs by hand; do not call `Close` from automation |
| `CreateSetOfParameters` | no error, but no set appears | none |
| `Evaluate` with CATPython (language 7) | "Unknown macro function" | use the `execute_python` tool instead |
| `StatusBar` put | blocked unless `ScriptCommand` mode is set | none |
| `CacheSize` | fails | none |
| Multi-section solid with **square** sections | update fails | circular sections work; square ones probably need closing points or coupling (not tried) |
| GSD revolve of a line lying in the plane perpendicular to the axis | update fails | a profile parallel to the axis works |
| **Array output arguments from Python** (`GetOrigin`, `GetBackgroundColor`, `GetInertiaMatrix`, `GetPrincipalMoments`, `GetBoundingBox`, `GetAbsoluteAxisData`, `Point2D.GetCoordinates`) | come back unfilled | use `run_vbscript`. Scalar outputs such as `GetCOGPosition` work from Python. |

## Traps

- **CRASH: `MeasurableBetween.DistanceMinTo(ref, None)` from Python kills 3DEXPERIENCE** ("The remote procedure call failed", process gone). Tested 2026-12-15. Passing `0` or `""` is refused by pywin32 before the call ("Objects for SAFEARRAYS must be sequences"), so the axis argument is an array. Never pass None to an array argument of a CATIA method. `DistanceMinToPoint(x, y, z)` is safe.
- **Measurable type is not checked**: `GetMeasurable(face, 7)` (plane) succeeds on a cylinder too. Classify by calling a type-only method: cylinder `GetMeasurable(f,5).GetRadius()` works only on cylinders; cone faces fail that but return `GetAxis()`; `GetPlane` (VBScript) works only on planes; on edges `GetMeasurable(e,2).GetRadius()` works only on circles. `GetCOfG()` of a face is in mm, `GetAxis()` is not unit length.
- **Topology search clears the selection**: `Selection.Search("Topology.Face,sel")` (used by faces/edges/pick_*) replaces whatever the user had selected. Read the selection first.
- **A face is not accepted as fillet input** (`AddNewSolidEdgeFilletWithConstantRadius(face)` fails): collect the face's edges instead (the `fillet_face` helper does).
- **Intersection of a solid with a plane gives the outline, not a face**: `SolidMode = True` does not make it measurable as an area.
- **Hidden bodies do not count**: `InertiaService` on the Part leaves out hidden bodies (hiding an 8000 mm³ body dropped the part volume by 8000; showing it restored it). Volumes, mass, COG and every volume-based check depend on what is shown.
- **`AddNewRectPattern` reverse flags**: `iIsReversedDir1/2 = True` copies ALONG the direction line; `False` copies the opposite way (tested with lines along +X/+Y).
- **A formula CATIA cannot parse is created silently**: `CreateFormula` with an unknown name returns a relation with `Activated = False` and an empty `Value`, no error, and the parameter is unchanged. Check those two after creating. A pattern feature's own measurable is the whole body result.
- `GetPlane` gives origin + two in-plane directions; their cross product is NOT the outward normal (top and bottom face of a box both give +Z).

- **Pocket and hole direction**: a pocket or hole drawn on the face plane can be created with no error and remove nothing. Set `DirectionOrientation`, call `Reverse()` or use `IsSymmetric = True`, then **check the volume**.
- **A failed feature stays in the tree** and makes every later `part.Update()` fail. Delete it straight away.
- **Platform search**: `SearchService.DatabaseSearch` can be read only **once per service proxy** (a second read fails with "The method DatabaseSearch failed"), so call `GetSessionService("Search")` again for every search. A search with no criteria, a bare `*`, or criteria without a `BaseType` fails. `NextPage()` **appends** to `Results` (page 2 gives 120 items). Sorting thousands of hits takes 10 to 15 s. `C_modified` / `C_created` are epoch seconds. `AddExtendedCriteria` with a date comparison (GT on `C_modified`) failed.
- **`ProductSessionService.Shape3Ds` is session-wide**: it lists every 3D Shape loaded in the session (other tabs too), not the shapes of one product. Go through the occurrences instead.
- **Part coordinates vs product coordinates**: measures on a component's Part (inertia, MeasurableService, faces) are in the part's own axes; only `InertiaService` on an occurrence gives product coordinates.
- **Units**: `InertiaService` returns SI units (m, m², m³, kg). `MeasurableService` returns area in m² but **radius in mm**.
- The bounding box is **aligned to the principal inertia axes**, not to X/Y/Z.
- Parameter text uses the Windows decimal comma (`12,5mm`); `Value` is a plain number in mm.
- Sketch axes: XY plane H=X, V=Y; YZ plane H=Y, V=Z; ZX plane H=Z, V=X.
- Copy/Paste leaves `ccp_dummy*` clipboard documents in the `Documents` list. They exist only in the session.

## Not tested on purpose

Saving or propagating, new or open from the platform (search/open has since been tested, see Works), drawings (partly tested since, see above; `GenerateDimensions` and `PrintToFile` still not tried), inserting assembly components and applying materials all create or change platform data. I also left out anything that opens a dialog and waits for you (`MsgBox`, `InputBox`, `FileSelectionBox`, `StartCommand`), because it would block the session.
