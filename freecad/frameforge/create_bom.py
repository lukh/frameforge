import math
from collections import defaultdict
from itertools import groupby

import Assembly
import FreeCAD
import FreeCADGui as Gui
import Part

from freecad.frameforge._utils import (
    is_extrudedcutout,
    is_fusion,
    is_group,
    is_link,
    is_part,
    is_part_or_part_design,
    is_profile,
    is_trimmedbody,
)


def _density_kg_mm3(obj):
    """Density of the object's material (FreeCAD 1.0+ ShapeMaterial), in kg/mm^3, or None."""
    mat = getattr(obj, "ShapeMaterial", None)
    if mat is None or getattr(mat, "Name", "") == "Default":  # the default material's density is a placeholder
        return None
    try:
        props = mat.PhysicalProperties
        if "Density" not in props:
            return None
        return FreeCAD.Units.Quantity(props["Density"]).getValueAs("kg/mm^3").Value
    except Exception:
        return None


def _own_axes_box(shape):
    """Bounding box of a shape in its own axes, so a plate placed at an angle still reads as L x W x T.

    The axes come from the largest flat face (its normal is the thickness) and that face's longest
    straight edge (the length). A shape with no flat face keeps the document's axes."""

    planes = [f for f in shape.Faces if isinstance(f.Surface, Part.Plane)]
    if not planes:
        return shape.BoundBox
    face = max(planes, key=lambda f: f.Area)
    n = face.normalAt(*face.Surface.parameter(face.CenterOfMass))
    lines = [e for e in face.Edges if isinstance(e.Curve, Part.Line)]
    if not lines:
        return shape.BoundBox
    edge = max(lines, key=lambda e: e.Length)
    u = edge.Vertexes[-1].Point - edge.Vertexes[0].Point
    u.normalize()
    n.normalize()
    v = n.cross(u)
    m = FreeCAD.Matrix(u.x, u.y, u.z, 0, v.x, v.y, v.z, 0, n.x, n.y, n.z, 0, 0, 0, 0, 1)
    local = shape.copy()
    local.transformShape(m, False, False)
    return local.BoundBox


def part_size_and_mass(obj):
    """Size (bounding box, largest first, 'L x W x T' in mm) and mass in kg of a part, body or link.

    The mass (a float, unrounded) comes from the shape's volume and its material's density; it is None
    when the part has no material with a density. Returns ("", None) when the object has no solid shape."""
    target = obj.LinkedObject if is_link(obj) and getattr(obj, "LinkedObject", None) else obj
    shape = getattr(target, "Shape", None)
    if shape is None or shape.isNull() or shape.Volume <= 0:
        return "", None
    bb = _own_axes_box(shape)
    dims = sorted((bb.XLength, bb.YLength, bb.ZLength), reverse=True)
    size = " x ".join(f"{d:.1f}".rstrip("0").rstrip(".") for d in dims)
    density = _density_kg_mm3(target)
    mass = shape.Volume * density if density else None
    return size, mass


def traverse_assembly(profiles_data, links_data, obj, parent="", full_parent_path=False):
    p = {}
    if is_fusion(obj):
        for child in obj.Shapes:
            traverse_assembly(
                profiles_data,
                links_data,
                child,
                parent=(f"{parent} / " if full_parent_path else "") + obj.Label,
                full_parent_path=full_parent_path,
            )

    elif is_group(obj):
        for child in obj.Group:
            traverse_assembly(
                profiles_data,
                links_data,
                child,
                parent=(f"{parent} / " if full_parent_path else "") + obj.Label,
                full_parent_path=full_parent_path,
            )

    elif is_part(obj):
        for child in obj.Group:
            # TODO: Fix this ugly way to find children
            # I didn't find another way when into a Part
            # It makes it mandatory to have visible object when generating BOM
            if child.getParentGroup() in (obj, None) and child.Visibility:
                traverse_assembly(
                    profiles_data,
                    links_data,
                    child,
                    parent=(f"{parent} / " if full_parent_path else "") + obj.Label,
                    full_parent_path=full_parent_path,
                )

    elif is_profile(obj) or is_trimmedbody(obj) or is_extrudedcutout(obj):
        p["parent"] = parent
        p["ID"] = obj.PID
        p["label"] = obj.Label
        p["family"] = (
            getattr(getattr(obj.CustomProfile, "LinkedObject", obj), "Label", "CustomProfile")
            if obj.CustomProfile
            else getattr(obj, "Family", "N/A")
        )
        p["size_name"] = obj.SizeName
        p["material"] = obj.Material
        p["length"] = f"{obj.Length.Value:.1f}"
        p["cut_angle_1"] = obj.CuttingAngleA
        p["cut_angle_2"] = obj.CuttingAngleB
        p["cutout"] = "Yes" if obj.Cutout else ""
        p["approx_weight"] = str(obj.ApproxWeight)
        _, shape_mass = part_size_and_mass(obj)
        # Mass of the body itself (after cuts and trims) when its material has a density, else the
        # profile's table weight (linear weight x length).
        p["mass"] = shape_mass if shape_mass is not None else obj.ApproxWeight
        p["obj"] = obj
        p["price"] = str(obj.Price)
        p["quantity"] = "1"

        profiles_data.append(p)

    elif is_link(obj):
        size, mass = part_size_and_mass(obj)
        links_data.append(
            {
                "parent": parent,
                "ID": obj.PID,
                "label": obj.Label,
                "part": obj.LinkedObject.Label,
                "quantity": "1",
                "price": getattr(obj.LinkedObject, "Price", "N/A"),
                "size": size,
                "mass": mass,
                "obj": obj.LinkedObject,
            }
        )

    elif is_part_or_part_design(obj):
        size, mass = part_size_and_mass(obj)
        links_data.append(
            {
                "parent": parent,
                "label": obj.Label,
                "part": obj.Label,
                "quantity": "1",
                "price": getattr(obj, "Price", "N/A"),
                "size": size,
                "mass": mass,
                "obj": obj,
            }
        )


def group_profiles(profiles_data):
    key_func = lambda x: (
        x["parent"],
        x["family"],
        round(float(x["length"]), 1),
        x["material"],
        x["size_name"],
        # round(float(x["price"]), 1), # TODO: Workaround for Lenght problem
        x["cut_angle_1"],
        x["cut_angle_2"],
        x["cutout"],
    )

    profiles_data_sorted = sorted(profiles_data, key=key_func)

    profiles_data_grouped = []

    for k, group in groupby(profiles_data_sorted, key=key_func):
        group = list(group)
        g = group[0]
        d = {}

        d["parent"] = g["parent"]
        d["ID"] = ", ".join(set([g["ID"] for g in group]))
        d["label"] = ", ".join([g["label"] for g in group])
        d["family"] = g["family"]
        d["size_name"] = g["size_name"]
        d["material"] = g["material"]
        d["length"] = g["length"]
        d["cut_angle_1"] = g["cut_angle_1"]
        d["cut_angle_2"] = g["cut_angle_2"]
        d["cutout"] = g["cutout"]
        d["approx_weight"] = g["approx_weight"]
        d["mass"] = g.get("mass")
        d["objs"] = [x["obj"] for x in group if "obj" in x]
        d["price"] = g["price"]
        d["quantity"] = len(group)

        profiles_data_grouped.append(d)

    return profiles_data_grouped


def group_links(links_data):
    out_list = []
    links_data_grouped = defaultdict(list)

    for lnk in links_data:
        key = (lnk["parent"], lnk["part"], lnk["price"])
        links_data_grouped[key].append(lnk)

    for k, group in links_data_grouped.items():
        ol = {}
        ol["parent"] = k[0]
        ol["ID"] = ", ".join(set([g.get("ID", "") for g in group]))
        ol["label"] = ", ".join([g["label"] for g in group])
        ol["part"] = k[1]
        ol["price"] = k[2]
        ol["quantity"] = len(group)
        ol["size"] = group[0].get("size", "")
        ol["mass"] = group[0].get("mass")
        ol["objs"] = [x["obj"] for x in group if "obj" in x]

        out_list.append(ol)

    return out_list


def make_bom(profiles_data, links_data, bom_name="BOM", spreadsheet=None):
    doc = FreeCAD.ActiveDocument

    if spreadsheet is None:
        spreadsheet = doc.addObject("Spreadsheet::Sheet", bom_name)

    spreadsheet.set("A1", "Profiles")

    spreadsheet.set("A2", "Parent")
    spreadsheet.set("B2", "ID")
    spreadsheet.set("C2", "Family")
    spreadsheet.set("D2", "SizeName")
    spreadsheet.set("E2", "Length")
    spreadsheet.set("F2", "CutAngle1")
    spreadsheet.set("G2", "CutAngle2")
    spreadsheet.set("H2", "Drill/Cutout")
    spreadsheet.set("I2", "Quantity")
    spreadsheet.set("J2", "Material")
    spreadsheet.set("K2", "ApproxWeight")
    spreadsheet.set("L2", "Price/U")
    spreadsheet.set("M2", "Name")

    row = 3

    for prof in profiles_data:
        spreadsheet.set("A" + str(row), prof["parent"])
        spreadsheet.set("B" + str(row), prof["ID"])
        spreadsheet.set("C" + str(row), prof["family"])
        spreadsheet.set("D" + str(row), prof["size_name"])
        spreadsheet.set("E" + str(row), prof["length"])
        spreadsheet.set("F" + str(row), "'" + str(prof["cut_angle_1"]))
        spreadsheet.set("G" + str(row), "'" + str(prof["cut_angle_2"]))
        spreadsheet.set("H" + str(row), "'" + str(prof["cutout"]))
        spreadsheet.set("I" + str(row), str(prof["quantity"]))
        spreadsheet.set("J" + str(row), prof["material"])
        spreadsheet.set("K" + str(row), prof["approx_weight"])
        spreadsheet.set("L" + str(row), prof["price"])
        spreadsheet.set("M" + str(row), prof["label"])

        row += 1

    if len(links_data) > 0:
        row += 1
        spreadsheet.set("A" + str(row), "Parts")
        row += 1
        spreadsheet.set("A" + str(row), "Parent")
        spreadsheet.set("B" + str(row), "ID")
        spreadsheet.set("C" + str(row), "Part/Type")
        spreadsheet.set("D" + str(row), "Price/U")
        spreadsheet.set("E" + str(row), "Quantity")
        spreadsheet.set("F" + str(row), "Name")
        spreadsheet.set("G" + str(row), "Size (mm)")
        spreadsheet.set("H" + str(row), "Mass/U (kg)")
        row += 1

        for lnk in links_data:
            spreadsheet.set("A" + str(row), lnk["parent"])
            spreadsheet.set("B" + str(row), lnk["ID"])
            spreadsheet.set("C" + str(row), lnk["part"])
            spreadsheet.set("D" + str(row), str(lnk["price"]))
            spreadsheet.set("E" + str(row), str(lnk["quantity"]))
            spreadsheet.set("F" + str(row), lnk["label"])
            spreadsheet.set("G" + str(row), "'" + lnk.get("size", ""))
            spreadsheet.set("H" + str(row), _fmt_mass(lnk.get("mass")))

            row += 1

    row += 2
    spreadsheet.set("A" + str(row), "Legend")
    spreadsheet.set("A" + str(row + 1), "*")
    spreadsheet.set("B" + str(row + 1), "Angles 1 and 2 are rotated 90° along the edge")
    spreadsheet.set("A" + str(row + 2), "-")
    spreadsheet.set(
        "B" + str(row + 2),
        "Angles 1 and 2 are cut in the same direction (no need to rotate the stock 180° when cutting)",
    )
    spreadsheet.set("A" + str(row + 3), "@")
    spreadsheet.set(
        "B" + str(row + 3),
        "Angle is calculated from a TrimmedProfile -> be careful to check length, angles and cut direction",
    )
    spreadsheet.set("A" + str(row + 4), "P")
    spreadsheet.set("B" + str(row + 4), "Perfect Cut, you have to notch it !")


def _fmt_mass(m):
    return f"{m:.2f}" if m is not None else ""


def _to_float(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def weldment_cut_list_items(profiles_data, links_data):
    """One item per set of identical bodies, like a SolidWorks weldment cut list.

    Profiles are identical when family, size, material, length, cut angles and cutout match; plates
    and other parts when they are the same part. Profiles come first, longest first, then the other
    parts in model order. Returns a list of dicts: item, quantity, description, size, material,
    length, cut_angle_1, cut_angle_2, mass (each, kg, float or None), objs (the source objects)."""
    items = []

    key_func = lambda x: (
        x["family"],
        x["size_name"],
        x["material"],
        round(float(x["length"]), 1),
        str(x["cut_angle_1"]),
        str(x["cut_angle_2"]),
        x["cutout"],
    )
    groups = defaultdict(list)
    for prof in profiles_data:
        groups[key_func(prof)].append(prof)
    for k, group in sorted(groups.items(), key=lambda kv: -kv[0][3]):
        g = group[0]
        items.append(
            {
                "quantity": sum(int(x.get("quantity", 1)) for x in group),
                "description": g["size_name"],
                "size": "",
                "material": g["material"],
                "length": g["length"],
                "cut_angle_1": g["cut_angle_1"],
                "cut_angle_2": g["cut_angle_2"],
                "mass": _to_float(g.get("mass", g.get("approx_weight"))),
                "objs": [o for x in group for o in (x.get("objs") or [x.get("obj")]) if o is not None],
                "kind": "profile",
            }
        )

    parts = defaultdict(list)
    for lnk in links_data:
        parts[lnk["part"]].append(lnk)
    part_items = []
    for name, group in parts.items():
        g = group[0]
        objs = [o for x in group for o in (x.get("objs") or [x.get("obj")]) if o is not None]
        mat = getattr(getattr(objs[0], "ShapeMaterial", None), "Name", "") if objs else ""
        part_items.append(
            {
                "quantity": sum(int(x.get("quantity", 1)) for x in group),
                "description": name,
                "size": g.get("size", ""),
                "material": "" if mat == "Default" else mat,
                "length": "",
                "cut_angle_1": "",
                "cut_angle_2": "",
                "mass": _to_float(g.get("mass")),
                "objs": objs,
                "kind": "part",
            }
        )
    items.extend(part_items)

    for i, it in enumerate(items, start=1):
        it["item"] = i
    return items


def set_cut_list_item_numbers(items):
    """Write each item number to its source objects (property CutListItem), so balloons and
    drawings can show the cut list's item number."""
    for it in items:
        for o in {id(o): o for o in it["objs"]}.values():
            if not hasattr(o, "CutListItem"):
                o.addProperty("App::PropertyString", "CutListItem", "Base", "Item number in the weldment cut list")
                o.setEditorMode("CutListItem", 1)
                # Output: setting it doesn't mark the part for recompute (it's written during one)
                o.setPropertyStatus("CutListItem", ["Output", "NoRecompute"])
            if o.CutListItem != str(it["item"]):
                o.CutListItem = str(it["item"])


def make_weldment_cut_list(profiles_data, links_data, cutlist_name="WeldmentCutList", spreadsheet=None,
                           set_item_numbers=True):
    """A weldment cut list sheet: one row per set of identical bodies (profiles and plates), with
    quantity, size, length, cut angles and mass, and the total mass. Returns the items."""
    doc = FreeCAD.ActiveDocument

    if spreadsheet is None:
        spreadsheet = doc.addObject("Spreadsheet::Sheet", cutlist_name)

    # Clear the old rows but keep column widths and formats (clearAll() would reset them)
    for cell in spreadsheet.getUsedCells():
        spreadsheet.clear(cell, False)

    items = weldment_cut_list_items(profiles_data, links_data)
    if set_item_numbers:
        set_cut_list_item_numbers(items)

    headers = ["Item", "Qty", "Description", "Size", "Material", "Length", "CutAngle1", "CutAngle2",
               "Mass/U (kg)", "Mass (kg)"]
    cols = "ABCDEFGHIJ"
    for c, h in zip(cols, headers):
        spreadsheet.set(f"{c}1", h)

    row = 2
    total = 0.0
    total_known = True
    for it in items:
        m = it["mass"]
        line = m * it["quantity"] if m is not None else None
        if line is None:
            total_known = False
        else:
            total += line
        values = [
            str(it["item"]),
            str(it["quantity"]),
            it["description"],
            "'" + str(it["size"]),
            it["material"],
            str(it["length"]),
            "'" + str(it["cut_angle_1"]),
            "'" + str(it["cut_angle_2"]),
            _fmt_mass(m),
            _fmt_mass(line),
        ]
        for c, v in zip(cols, values):
            spreadsheet.set(f"{c}{row}", v)
        row += 1

    spreadsheet.set(f"C{row}", "Total" if total_known else "Total (parts without a material not included)")
    spreadsheet.set(f"J{row}", f"{total:.2f}")
    return items


class WeldmentCutList:
    """A weldment cut list that rebuilds its spreadsheet on every recompute, like the cut list of a
    weldment in commercial CAD. Source holds the assemblies, parts or groups to list; Result is the
    spreadsheet it fills. It depends on Source, so a change to any body listed recomputes it."""

    def __init__(self, obj, sources=None, spreadsheet=None):
        obj.Proxy = self
        self.init_properties(obj)
        obj.Source = sources or []
        obj.Result = spreadsheet

    def init_properties(self, obj):
        props = obj.PropertiesList
        if "Source" not in props:
            obj.addProperty("App::PropertyLinkList", "Source", "WeldmentCutList",
                            "Assemblies, parts, groups or profiles to list")
        if "Result" not in props:
            obj.addProperty("App::PropertyLink", "Result", "WeldmentCutList", "Spreadsheet that shows the cut list")
        if "AutoUpdate" not in props:
            obj.addProperty("App::PropertyBool", "AutoUpdate", "WeldmentCutList",
                            "Rebuild the cut list on every recompute").AutoUpdate = True
        if "SetItemNumbers" not in props:
            obj.addProperty("App::PropertyBool", "SetItemNumbers", "WeldmentCutList",
                            "Write the item number to each body (CutListItem), for balloons").SetItemNumbers = True
        if "FullParentPath" not in props:
            obj.addProperty("App::PropertyBool", "FullParentPath", "WeldmentCutList",
                            "Use the full parent path when listing").FullParentPath = False
        if "TotalMass" not in props:
            obj.addProperty("App::PropertyFloat", "TotalMass", "WeldmentCutList",
                            "Total mass in kg of the bodies that have a mass")
            obj.setPropertyStatus("TotalMass", ["ReadOnly", "Output"])

    def onDocumentRestored(self, obj):
        obj.Proxy = self
        self.init_properties(obj)

    def execute(self, obj):
        if not obj.AutoUpdate or obj.Result is None:
            return
        profiles_data, links_data = [], []
        for src in obj.Source:
            traverse_assembly(profiles_data, links_data, src, full_parent_path=obj.FullParentPath)
        items = make_weldment_cut_list(
            profiles_data, links_data, spreadsheet=obj.Result, set_item_numbers=obj.SetItemNumbers
        )
        obj.TotalMass = sum(it["mass"] * it["quantity"] for it in items if it["mass"] is not None)
        # The sheet was written during this recompute: bring it up to date now so the document
        # doesn't end the recompute with it still touched.
        obj.Result.recompute()
        obj.Result.purgeTouched()

    def __getstate__(self):
        return None

    def __setstate__(self, state):
        return None

    # FreeCAD < 1.0
    def dumps(self):
        return None

    def loads(self, state):
        return None


class ViewProviderWeldmentCutList:
    def __init__(self, vobj):
        vobj.Proxy = self

    def attach(self, vobj):
        self.ViewObject = vobj
        self.Object = vobj.Object

    def getIcon(self):
        import os

        from freecad.frameforge.ff_tools import ICONPATH

        return os.path.join(ICONPATH, "bom.svg")

    def claimChildren(self):
        r = getattr(self.Object, "Result", None)
        return [r] if r else []

    def doubleClicked(self, vobj):
        r = vobj.Object.Result
        if r is not None and r.ViewObject is not None:
            r.ViewObject.doubleClicked()
        return True

    def __getstate__(self):
        return None

    def __setstate__(self, state):
        return None

    def dumps(self):
        return None

    def loads(self, state):
        return None


def make_weldment_cut_list_object(sources, name="WeldmentCutList", spreadsheet=None, doc=None):
    """A live weldment cut list for sources (assemblies, parts, groups or profiles): a document object
    that rebuilds its spreadsheet on every recompute. Reuses spreadsheet if given."""
    doc = doc or FreeCAD.ActiveDocument
    if spreadsheet is None:
        spreadsheet = doc.addObject("Spreadsheet::Sheet", name + "_Sheet")
    else:
        # A cut list already fills this sheet: point it at the new sources instead of adding another
        for o in doc.Objects:
            if isinstance(getattr(o, "Proxy", None), WeldmentCutList) and o.Result == spreadsheet:
                o.Source = list(sources)
                o.recompute()
                return o
    obj = doc.addObject("App::FeaturePython", name)
    WeldmentCutList(obj, list(sources), spreadsheet)
    if FreeCAD.GuiUp:
        ViewProviderWeldmentCutList(obj.ViewObject)
    obj.recompute()
    return obj


def make_cut_list(sorted_stocks, cutlist_name="CutList", spreadsheet=None):
    doc = FreeCAD.ActiveDocument

    if spreadsheet is None:
        spreadsheet = doc.addObject("Spreadsheet::Sheet", cutlist_name)

    spreadsheet.set("A1", "Material")
    spreadsheet.set("B1", "Stock")
    spreadsheet.set("C1", "CutPart ID")
    spreadsheet.set("D1", "Length")
    spreadsheet.set("E1", "CutAngle1")
    spreadsheet.set("F1", "CutAngle2")
    spreadsheet.set("G1", "Quantity")

    row = 2

    for stocks in sorted_stocks:
        stock_idx = 0
        for stock in sorted_stocks[stocks]:
            cut_part_idx = 0
            for cut_part in stock.parts:
                prof = cut_part.obj
                if cut_part_idx == 0:
                    spreadsheet.set("A" + str(row), stocks + f" / used = {stock.used:.1f}, left = {stock.left:.1f}")

                spreadsheet.set("B" + str(row), str(stock_idx))
                spreadsheet.set("C" + str(row), prof["ID"])
                spreadsheet.set("D" + str(row), str(prof["length"]))
                spreadsheet.set("E" + str(row), "'" + str(prof["cut_angle_1"]))
                spreadsheet.set("F" + str(row), "'" + str(prof["cut_angle_2"]))
                spreadsheet.set("G" + str(row), str(prof["quantity"]))

                row += 1
                cut_part_idx += 1

            stock_idx += 1

        row += 1

    row += 1
    spreadsheet.set("A" + str(row), "Stock statistics")
    spreadsheet.set("B" + str(row), "Length Used")
    spreadsheet.set("C" + str(row), "Stock Used")
    spreadsheet.set("D" + str(row), "Stock Count")
    row += 1
    for stocks in sorted_stocks:
        spreadsheet.set("A" + str(row), stocks)
        spreadsheet.set("B" + str(row), f"{sum([s.used for s in sorted_stocks[stocks]])}")
        spreadsheet.set("C" + str(row), f"{sum([s.length for s in sorted_stocks[stocks]])}")
        spreadsheet.set("D" + str(row), f"{len(sorted_stocks[stocks])}")

        row += 1

    row += 1
    spreadsheet.set("A" + str(row), "Legend")
    spreadsheet.set("A" + str(row + 1), "*")
    spreadsheet.set("B" + str(row + 1), "Angles 1 and 2 are rotated 90° along the edge")
    spreadsheet.set("A" + str(row + 2), "-")
    spreadsheet.set(
        "B" + str(row + 2),
        "Angles 1 and 2 are cut in the same direction (no need to rotate the stock 180° when cutting)",
    )
    spreadsheet.set("A" + str(row + 3), "~")
    spreadsheet.set(
        "B" + str(row + 3),
        "Angle is calculated from a TrimmedProfile -> be careful to check length, angles and cut direction",
    )
    spreadsheet.set("A" + str(row + 4), "?")
    spreadsheet.set("B" + str(row + 4), "Can't compute the angle, do it yourself !")
