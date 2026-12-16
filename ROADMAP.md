# Roadmap: what the 3DX MCP should be able to do next

Research done 2026-12-16 against 3DEXPERIENCE R2026x (6.429). I used three sources:

1. **All 65 installed type libraries** (`<install>\win_b64\code\bin\*.tlb`), surveyed for every `*Service` interface and every collection that can create things.
2. **Live probes** in the running session. All were read-only: services were fetched but not called, apart from one platform search. Nothing was created or saved.
3. **The web**: community macro posts and other CAD MCP servers. Sources are listed at the end.

Status words: **VERIFIED** = worked live today. **IN TLB** = the method exists in the type library, but I have not called it. **BLOCKED** = tried before and fails (see FEATURE_MAP.md).

## Where it stands

The server is strong at single-part work: inspection, verified modelling, measuring and design checks. Almost every tool needs the active object to be a **Part**. With a Physical Product open, or on the Welcome page, the part tools refuse to run. That is the gap behind "can we have it work with any model". The rest of this page is ordered to close that gap first.

## Verified live today

| What | Result |
|---|---|
| Session services that exist | `PLMSearch`, `Search`, `PLMOpenService`, `PLMNewService`, `PLMPropagateService`, `PLMRefreshService`, `PnOService`, `PLMScriptService`, `MATPLMService`, `VisuServices`, `PLMDocumentServices`, `ProductSessionService`, `SIMPLMService`, `SimSimulationService`, `KnowledgeServices`, `PlayerServices` |
| Session services that do not exist | `PLMNewService2` (suggested on forums), `DrawingService` (not at session level), `AssemblyServices` (not at session level), and every exchange or export name I tried: `DataExchangeService`, `ExchangeService`, `ExportService`, `PLMExportService`, `PLMImportService`, `PLMExchangeService`, `XCADExchangeService` |
| Editor services (Welcome page editor) | `PLMProductService`, `KnowledgeServices`, `InertiaService`, `MeasurableService`, `MATPLMService`, `VisuServices` OK. `PartServices` and `DrawingService` fail here; they probably need a Part or Drawing editor (not checked) |
| **Platform search** | `GetSessionService("Search").DatabaseSearch` with `BaseType="VPMReference"` and `AddEasyCriteria("PLM_ExternalID", "prd-*")`, then `Search()`: 6,627 hits, 60 per page, about 1 s. Each result gives `GetAttributeValue("V_Name")`. A bare `*` fails, and so does criteria without a `BaseType`. `V_Name` criteria matched nothing (the exact attribute for the displayed title is not yet known) |

## Priority 1: work with any model

| Capability | API route | Status | Notes |
|---|---|---|---|
| **Search the platform** (`platform_search`) | `Search` service, `DatabaseSearch` (BaseType, AddEasyCriteria / AddExtendedCriteria, SortBy, NextPage, Results) | **DONE 2026-12-16** | Built and tested (`tests/test_platform.py`): title / id / mine / attributes, products, 3D Shapes, drawings, sort, paging |
| **Open a search hit** (`platform_open`) | `PLMOpenService.PLMOpen(entity)` / `PLMOpenInNewWindow`, `getLastError` | **DONE 2026-12-16** | Opened an owned 3D Part in 10 s; it lands in Part Design and `describe_part` works on it. Opening a product, a 3D Shape alone, a drawing and `new_window=True` are not tested yet |
| **Part tools inside an open product** (`focus_part`) | occurrence → `RepOccurrences` → `RelatedRepInstance.ReferenceInstanceOf.GetItem("Part")` (`Shape3Ds` turned out to be session-wide) | **DONE 2026-12-16** (read tools) | describe_part, parameters, measure, topology, feature_info, sketch_info, bounding_box work on a component, in part coordinates. Editing a component inside the product is untested, so modifying tools refuse there; open the part on its own to edit |
| **Product-aware tools** | `PLMProductService.RootOccurrence`, then `Occurrences`, `RepOccurrences`, `Position` | **DONE 2026-12-16** | Children and positions verified on a real 4-component product. The rotation values were mislabelled as rows; they are the component's X/Y/Z axes (fixed) |
| **Assembly mass and COG** (`product_measure`) | `InertiaService.GetInertiaElement(occurrence)` | **DONE 2026-12-16** | Total and per component, product coordinates; components sum to the total exactly. Exact X/Y/Z box of the whole product: `product_box` (DONE 2026-12-16). Bill of materials with quantities and masses: `product_bom` (DONE 2026-12-16) |
| **Clash between components** | per-part copy into a scratch part, or `MeasureService.GetMeasureBetween` on occurrences | untested | Today `interference` and `distance` work only between bodies of one part |
| **Large models** | `report=False`, paged tree, limits | partly done | Needs a test on a real large part (many features, GSD-heavy) for speed and timeouts |

## Priority 2: missing engineering data

| Capability | API route | Status | Notes |
|---|---|---|---|
| **Materials: read** | `MATPLMService.GetMaterialCore(support)`, `GetMaterialsInSession`, `LoadMaterials(ref, recursive)`; `Part.Density` | **PARTLY** (2026-12-16) | `GetMaterialCore` fails for every support tried (FEATURE_MAP.md), so which part has which material is not readable. Working: CATIA's mass already uses the material, so `measure` and `product_bom` show the implied density; `GetMaterialsInSession` lists material names. Untried: a `PathElement`-style support, `LoadMaterials` first |
| Materials: apply | `MATPLMService.SetMaterialCore` / `SetMaterialCovering` | IN TLB | Changes platform data, so it needs a confirm |
| **Engineering connections (assembly constraints): read** | `VPMReference.GetItem("CATEngConnections")`, then `EngConnection.Type`, `AssemblyConstraints`, `GetValue` | **DONE 2026-12-16** (`connections`), details untested | The collection reads (Count 0 on the test product). Type, constraints and values are read with the TLB names but have not met a real connection yet: test on a product that has some |
| Engineering connections: create | `EngConnections.Add(type, impacteds)` / `AddWithContext`, `AssemblyConstraints.Add(type, geometries)` | IN TLB | Would be the assembly-mates equivalent. Needs an assembly with children to test |
| **3D annotations / PMI: read** | `Part.AnnotationSets` (CATAnnotationTypeLib, 53 interfaces) | IN TLB | Tolerances and notes into `report` |
| **Publications** | `VPMReference.Publications` (read); `SimPublicationServices.CreatePublication` | IN TLB | Needed for robust assembly references |
| **Stable face names** | `Part.CreateReferenceFromBRepName`, `PartServices.GetSubElements` / `GetNearSubElements` | IN TLB | `GetSubElements` could replace `Selection.Search("Topology.Face")`, which today **wipes the user's selection** (a known trap) |
| Freeze / unfreeze features | `Part.Freeze` / `Unfreeze` / `IsFrozen` | IN TLB | Small addition to `tree_edit` |

## Priority 3: new kinds of work

| Capability | API route | Status | Notes |
|---|---|---|---|
| **Drawings** | `PLMNewService.PLMCreate("Drawing", ed)`, then `DrawingDefineGenView.DefineFrontView` / `DefineProjectionView` / `DefineIsometricView`, `DrawingSheet.GenerateDimensions`, `PrintToFile` | **Drawing tab works; linked views BLOCKED** (tested 2026-12-16 by the drawing session) | Creating a Drawing tab works. `AddFrontView` makes an empty view that is not linked to the 3D. `DefineFrontView` with `Nothing` for the view properties is accepted without a crash, but fails for every part and product instance tried. The drawing probably needs to be in the product's context, which automation cannot set up here (FEATURE_MAP.md). Working route: the `drawing` tool builds an A3 drawing (SVG/PDF/PNG) from the B-rep without the drafting API (DONE, `tests/test_drawing.py` 27/27) |
| **Kinematics** | `KinMechanism.RunCommand(cmd, value)`, `Commands`, `Joints`, `PrepareSimulation` / `RunSimulation` | IN TLB | Drive a mechanism through its range and check clearance at each step |
| **Knowledge rules and checks, second route** | `KnowledgeObjects.GetKnowledgeRootSet`; Expert rule bases (`ExpertRuleBase`, `ExpertRuleSet.CreateCheck` / `CreateRule`, `Solve`) | IN TLB | The V5 `Relations.CreateCheck` / `CreateProgram` fail (BLOCKED). Licence or role is suspected but not verified |
| Assembly patterns | `AssemblyServices.CreatePatternInstances` | IN TLB (service not at session level) | Only useful once inserting components works |
| Scene filters and layers | `VisuServices.CreateFilter`, `CurrentLayer`, `SeeHiddenElements` | service VERIFIED | Cleaner screenshots of big models |
| Run platform scripts | `PLMScriptService.ExecuteScriptV6` | service VERIFIED | Runs macros or EKL stored on the platform |

## Priority 4: platform writes (always confirm first)

| Capability | API route | Status | Notes |
|---|---|---|---|
| Save | `PLMPropagateService.Save` / `PLMPropagate`, `getLastError` | IN TLB, service VERIFIED | A `save` tool that asks for confirmation and reports what was saved |
| Attach the report to the platform | `PLMDocumentServices.CreateDocument(attrNames, attrValues, files, comment)` | IN TLB, service VERIFIED | Puts the Markdown report and images on the platform as a Document |
| Refresh with others' changes | `PLMRefreshService.AddObjectToRefresh` / `PerformRefresh` / `getConcurrentEngineeringStatus` | IN TLB, service VERIFIED | |
| New product, insert component | `PLMNewService.PLMCreate("VPMReference")`, `VPMInstances.Add` | **BLOCKED** | Rand 3D says the product-structure edit methods were removed after 2014x. Forums report `Add` failing, and also needing the right licence on cloud. Untried leads: Copy/Paste a product into a product (Rand 3D says Copy/Paste still works), and the `"Product"` type string from a forum post |

## No route found

- **STEP / STL / IGES export**: no exchange service exists (every name above failed), and `ExportData` fails (FEATURE_MAP.md). The forums agree there is no V6 `ExportData` equivalent. The platform route is the batch tool `DataExchangePLMBatch`, a separate program, not COM. Possible later: start it with `SystemService.ExecuteBackgroundProcessus`, if its command line is documented for this install (not checked).
- **Drawing views linked to the 3D model**: `DefineFrontView` fails for every instance list tried (FEATURE_MAP.md). Use the `drawing` tool (B-rep based) instead.
- **Closing tabs** (save prompt blocks the call) and **dialogs** (`MsgBox`, `StartCommand`): leave them out.

## How this compares with other CAD MCP servers

Other CAD MCP servers do not do this kind of checking. The SolidWorks servers list 88 to 90 tools, the FreeCAD "robust" server has undo, export and a parts library, and Fusion and Onshape have official servers with mates and cloud data. No public CATIA or 3DEXPERIENCE MCP server came up. This server already beats them on checking: change reports, checkpoint/rollback, health check, verified volumes. Where it falls behind is **assemblies (mates and inserting components), export and drawings**. Of those, only mates (engineering connections) still have an untested API route on this install. Drawing views linked to the 3D are blocked through the API, but the `drawing` tool bypasses the drafting API.

## Next tests (need you to open things)

1. **A Part open** (any real part): `PartServices.GetSubElements`, `CreateReferenceFromBRepName`, `MATPLMService.GetMaterialCore`, `Part.Density`, `Part.AnnotationSets`.
2. **A product with at least two children open**: done for parts, positions and mass (2026-12-16). Still open: `GetItem("CATEngConnections")` (engineering connections) on a product that has some, and sub-assemblies (depth > 1).
3. **Your go-ahead** before `PLMOpen` on a search hit (loads data into the session) and before `PLMCreate("Drawing")` (makes a new unsaved object, like the 3D Shapes the tests already make).

## Sources

- Rand 3D, "Transitioning Macros from CATIA V5 to the 3DEXPERIENCE: Product Modeler": https://resources.rand3d.com/insights-from-within/transitioning-macros-from-catia-v5-to-the-3dexperience-product-modeler
- scripting4v5, "CATIA V6 Macro Programming" (PLMSearch / PLMOpen example, reader comments on PLMCreate and Instances.Add): https://www.scripting4v5.com/additional-articles/catia-v6-macro-programming/
- Eng-Tips threads on V6 product creation and DataExchangePLMBatch: https://www.eng-tips.com/threads/catia-v6-2013x-vba-add-new-product-file-and-add-an-existing-part-in-it.404915/ , https://www.eng-tips.com/viewthread.cfm?qid=488431
- Stack Overflow archive, "export a part as stp in CATIA 3DEXPERIENCE macro": https://kiwix.lema.org/stackoverflow.com_en_all_2023-11/questions/75984984/how-do-i-export-a-part-as-a-stp-in-catia-3dexperience-macro
- CAD MCP landscape: https://www.getleo.ai/blog/cad-mcp-server-comparison-2026 , https://chatforest.com/reviews/cad-3d-modeling-mcp-servers/ , https://github.com/spkane/freecad-addon-robust-mcp-server
