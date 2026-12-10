#!/usr/bin/env python3
"""
VI Exporter  -  Built by Mad G

Reads a LabVIEW VI hierarchy through LabVIEW's ActiveX server and two small
helper VIs (VD_Objects.vi, VD_Wires.vi), then writes a readable outline of
every VI: settings, inputs, outputs, subVIs, the block diagram as nested
structures / cases / events with the dataflow between nodes (with data types,
coercions and loop-tunnel indexing), and automatic checks for CPU load,
timing and resource problems. Checks follow subVI calls, so disk, UI, dialog
and hardware work done inside subVIs is charged to the loop that calls them.
The saved summary starts with an overview of the whole hierarchy.

v3: wire data types, auto-indexing/concatenating tunnels, targets of
reference-based property nodes, cross-VI loop profiles, hierarchy-wide
open/close balance, overview page.

Keep VD_Objects.vi and VD_Wires.vi in the SAME folder as this file (or in a
'LabVIEW' subfolder). LabVIEW's own VI Scripting VIs (shipped with LabVIEW)
are used for case/event frame names.

Run with no arguments for the window.  Headless use:
  python VI_Exporter.py <top-level VI or folder> [output folder]
"""
import json
import ntpath
import os
import queue
import re
import sys
import tempfile
import threading
import traceback
from collections import Counter

APP = "VI Exporter"
VERSION = "3.0.0"
AUTHOR = "Mad G"
CREDIT = f"Built by {AUTHOR}"

HELPERS = ("VD_Objects.vi", "VD_Wires.vi")
NI_TRAVERSE = r"vi.lib\Utility\traverseref.llb\Traverse for GObjects.vi"
NI_FRAME_NAMES = (r"resource\plugins\PopupMenus\edit time panel and diagram"
                  r"\Rearrange Cases.llb\RC_Get Frame Names from Multiframe Structure.vi")


# ------------------------------------------------------------- app files
def app_dir():
    """Folder of VI_Exporter.exe (frozen) or VI_Exporter.py."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def resource(name):
    """A file next to the app, or bundled inside the exe."""
    for d in (app_dir(), getattr(sys, "_MEIPASS", "")):
        p = os.path.join(d, name)
        if d and os.path.isfile(p):
            return p
    return ""


def _find_ci(folder, name):
    try:
        for f in os.listdir(folder):
            if f.lower() == name.lower():
                return os.path.join(folder, f)
    except OSError:
        pass
    return ""


def find_helpers(start=""):
    """Folder holding the VD_*.vi helpers: the given one, next to the app, or 'LabVIEW'."""
    places = []
    if start:
        places.append(start if os.path.isdir(start) else os.path.dirname(start))
    places += [app_dir(), os.path.join(app_dir(), "LabVIEW")]
    for d in places:
        if d and all(_find_ci(d, h) for h in HELPERS):
            return d
    return ""


# ---------------------------------------------------------------- engine
class LabVIEW:
    """One LabVIEW session. Create it inside the thread that uses it.

    Every call goes straight through IDispatch (method or property get), so
    pywin32 never has to guess and no type-library cache (gen_py) is involved.
    """

    def __init__(self, helper_dir):
        import pythoncom
        from win32com.client import dynamic
        pythoncom.CoInitialize()
        self._M, self._G = pythoncom.DISPATCH_METHOD, pythoncom.DISPATCH_PROPERTYGET
        self.app = dynamic.Dispatch("LabVIEW.Application")._oleobj_
        self.lvdir = str(self._get(self.app, "ApplicationDirectory"))
        self.version = str(self._get(self.app, "Version"))
        self.objects_vi = self._open(_find_ci(helper_dir, "VD_Objects.vi"))
        self.wires_vi = self._open(_find_ci(helper_dir, "VD_Wires.vi"))
        self.tmp = tempfile.mkdtemp(prefix="vi_exporter_")
        self.traverse = self.frame_names = None
        try:
            self.traverse = self._open(os.path.join(self.lvdir, NI_TRAVERSE))
            self.frame_names = self._open(os.path.join(self.lvdir, NI_FRAME_NAMES))
        except Exception:
            pass                                # frames are then numbered instead of named

    def _call(self, ole, name, *args):
        return ole.Invoke(ole.GetIDsOfNames(name), 0, self._M, True, *args)

    def _get(self, ole, name):
        return ole.Invoke(ole.GetIDsOfNames(name), 0, self._G, True)

    def _open(self, path):
        ref = self._call(self.app, "GetVIReference", path, "", False, 0)
        if ref is None:
            raise RuntimeError(f"LabVIEW returned no reference to {path}")
        return ref

    def _run(self, vi, inputs, output):
        for k, v in inputs.items():
            self._call(vi, "SetControlValue", k, v)
        self._call(vi, "Run", False)                    # False = wait until done
        return self._call(vi, "GetControlValue", output)

    def _names(self, vi):
        """Frame names of every case/event/sequence/disable structure, in diagram order."""
        if not (self.traverse and self.frame_names):
            return []
        self._call(self.traverse, "SetControlValue", "VI Refnum", vi)
        self._call(self.traverse, "SetControlValue", "Class Name", "MultiFrameStructure")
        self._call(self.traverse, "SetControlValue", "Traverse Target", 1)      # block diagram
        self._call(self.traverse, "Run", False)
        out = []
        for ref in self._call(self.traverse, "GetControlValue", "References") or ():
            try:
                self._call(self.frame_names, "SetControlValue", "MultiFrameStructure", ref)
                self._call(self.frame_names, "Run", False)
                out.append([str(n) for n in self._call(self.frame_names, "GetControlValue", "Frame Names") or ()])
            except Exception:
                out.append([])
        return out

    def dump(self, vi_path):
        step = "open VI"
        try:
            vi = self._open(vi_path)
            props = {}
            for p in ("Name", "Description", "VIType", "IsReentrant", "ReentrancyType", "ExecPriority",
                      "PreferredExecSystem", "AllowDebugging", "ExecInlining"):
                try:
                    props[p] = plain(self._get(vi, p))
                except Exception:
                    pass
            step = "print to text"
            text = ""
            try:
                tmp = os.path.join(self.tmp, "print.txt")
                self._call(vi, "PrintVIToText", tmp, False, 4)            # 4 = complete
                with open(tmp, "rb") as f:
                    text = f.read().decode("mbcs" if os.name == "nt" else "latin-1", "replace")
            except Exception:
                pass
            step = "VD_Objects.vi"
            objects = self._run(self.objects_vi, {"VI Path": vi_path}, "Objects")
            step = "VD_Wires.vi"
            wires = self._run(self.wires_vi, {"VI Path": vi_path}, "Wires")
            step = "frame names"
            names = []
            try:
                names = self._names(vi)
            except Exception:
                pass
        except Exception as e:
            raise RuntimeError(f"{step} failed: {type(e).__name__}: {e}") from e
        return make_record(vi_path, props, text, objects, wires, names)


def plain(v):
    """COM result -> JSON-friendly lists, numbers and strings."""
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


VOID_XML = "<Default>"


def make_record(vi_path, props, text, objects, wires, names):
    """Raw helper output -> compact record (constants keep their XML; wire types are
    reduced to short names like 'DBL' or '1D String')."""
    objs = []
    for row in plain(objects) or []:
        row = list(row) + [None] * 11
        if row[3] and VOID_XML in str(row[3]):
            row[3] = ""                                   # not a constant
        objs.append(row[:11])
    ws = []
    for w in plain(wires) or []:
        terms = _wire_terms(w)
        out = []
        for t in terms:
            t = list(t) + [None] * 7
            t[6] = compact_type(t[6]) if t[6] else ""
            out.append(t[:7])
        ws.append([out])
    return {"name": ntpath.basename(vi_path), "path": vi_path, "props": props or {},
            "print": text or "", "objects": objs, "wires": ws,
            "frames": plain(names) or []}


# ------------------------------------------------------------ data types
_TYPE_TOKEN = re.compile(r"<(/?)(\w+)>([^<]*)")
_NUM_TAGS = {"I8", "I16", "I32", "I64", "U8", "U16", "U32", "U64", "SGL", "DBL", "EXT", "CSG", "CDB", "CXT"}
_REF_KIND = {"LV Object": "ref", "Queue": "Queue ref", "Byte Stream File": "File ref",
             "Generic Tag": "IO name", "VISA": "VISA ref", "Notifier": "Notifier ref",
             "User Event": "User Event ref", "Event Registration": "Event reg ref",
             "TCP Network Connection": "TCP ref", "UDP Network Connection": "UDP ref"}
_TYPE_META = {"Name", "Val", "NumLevels", "Version", "Dimsize", "NumElts", "Choice", "Class", "RefKind"}


def _close_at(toks, i, tag):
    """Index just past the closing tag of the element opened at toks[i]."""
    depth = 0
    while i < len(toks):
        closing, t, _ = toks[i]
        if t == tag:
            depth += -1 if closing else 1
        i += 1
        if depth <= 0:
            break
    return i


def _type_desc(tag, dims, nelts, choices, cls, refkind, kids):
    if tag in _NUM_TAGS:
        return tag
    if tag == "Boolean":
        return "Bool"
    if tag in ("String", "Path", "Timestamp"):
        return tag
    if tag in ("EB", "EW", "EL"):
        if choices:
            return "Enum{" + ", ".join(choices[:3]) + (", ..." if len(choices) > 3 else "") + "}"
        return "Enum"
    if tag == "Array":
        return f"{max(dims, 1)}D {kids[0] if kids else '?'}"
    if tag == "Cluster":
        if kids[:3] == ["Bool", "I32", "String"] and nelts == 3:
            return "error"
        return f"Cluster({nelts})" if nelts else "Cluster"
    if tag == "Refnum":
        return _REF_KIND.get(refkind, f"{refkind} ref" if refkind else "ref")
    if tag == "Object":
        return (cls[:-8] if cls.lower().endswith(".lvclass") else cls or "LV") + " class"
    if tag == "LvVariant":
        return "Variant"
    if tag.endswith("Waveform"):
        return "Waveform " + tag[:-8] if tag != "Waveform" else "Waveform"
    return tag


def _parse_type(toks, i, depth=0):
    if i >= len(toks) or toks[i][0]:
        return "", i + 1
    tag = toks[i][1]
    i += 1
    dims, nelts, choices, cls, refkind, kids = 0, None, [], "", "", []
    while i < len(toks):
        closing, t, text = toks[i]
        if closing:
            if t == tag:
                return _type_desc(tag, dims, nelts, choices, cls, refkind, kids), i + 1
            i += 1
            continue
        if t in _TYPE_META or t == "Default":
            if t == "Dimsize":
                dims += 1
            elif t == "NumElts":
                nelts = _int(text.strip(), None)
            elif t == "Choice":
                choices.append(text.strip())
            elif t == "Class":
                cls = text.strip()
            elif t == "RefKind":
                refkind = text.strip()
            i = _close_at(toks, i, t)
            continue
        if depth < 4 and len(kids) < 3:
            d, i = _parse_type(toks, i, depth + 1)
            kids.append(d)
        else:
            i = _close_at(toks, i, t)
    return _type_desc(tag, dims, nelts, choices, cls, refkind, kids), i


def compact_type(xml):
    """'<LvVariant><Name>Data Type</Name><Array>...<DBL>' -> '1D DBL'. Works on truncated XML."""
    toks = [(m.group(1) == "/", m.group(2), m.group(3)) for m in _TYPE_TOKEN.finditer(str(xml))]
    if not toks:
        return ""
    i = 0
    if toks[0][1] == "LvVariant" and not toks[0][0]:
        i = 1
        while i < len(toks) and not toks[i][0] and toks[i][1] in ("Name", "Val"):
            i = _close_at(toks, i, toks[i][1])
    desc, _ = _parse_type(toks, i)
    return desc


# ------------------------------------------------------------ basic types
def _seq(v):
    if v is None:
        return []
    return list(v) if isinstance(v, (list, tuple)) else [v]


def _str(v):
    if v is None:
        return ""
    s = str(v)
    return "" if s.strip() in ("<Not A Path>", "None") else s


def _int(v, default=0):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _pair(v):
    v = _seq(v)
    return (_int(v[0]), _int(v[1])) if len(v) >= 2 else (0, 0)


# ----------------------------------------------------- print-text parsing
_ENTRY = re.compile(r"^(Control|Indicator) #([\d.]+):(.*)$")
_TYPES = [(r"^boolean", "Boolean"), (r"^string", "String"), (r"^path", "Path"),
          (r"^double \[64-bit real", "DBL"), (r"^single \[32-bit real", "SGL"),
          (r"^extended", "EXT"), (r"^long \[32-bit integer", "I32"), (r"^word \[16-bit integer", "I16"),
          (r"^byte \[8-bit integer", "I8"), (r"^quad \[64-bit integer", "I64"),
          (r"^unsigned long \[32-bit integer", "U32"), (r"^unsigned word \[16-bit integer", "U16"),
          (r"^unsigned byte \[8-bit integer", "U8"), (r"^unsigned quad \[64-bit integer", "U64"),
          (r"^complex double", "CDB"), (r"^complex single", "CSG"), (r"^time stamp", "Timestamp"),
          (r"^variant", "Variant"), (r"^waveform", "Waveform")]


def short_type(t):
    t = " ".join((t or "").split())
    if not t:
        return ""
    m = re.match(r"^(\d+D) array of (.*)$", t, re.I)
    if m:
        return f"{m.group(1)} array of {short_type(m.group(2))}"
    m = re.match(r"^cluster of (\d+) elements?", t, re.I)
    if m:
        return f"Cluster({m.group(1)})"
    m = re.match(r"^(.*?\bRefnum)\b", t)
    if m:
        return m.group(1)
    m = re.search(r"\b(enum|ring)\s*\{(.*)\}\s*$", t)
    if m:
        items = [x.strip() for x in m.group(2).split(",") if x.strip()]
        base = short_type(t[: m.start()])
        more = ", ..." if len(items) > 12 else ""
        return f"{m.group(1).capitalize()} {base}: " + ", ".join(items[:12]) + more
    low = t.lower()
    for pat, name in _TYPES:
        if re.search(pat, low):
            return name
    return t[:60]


def parse_controls(text):
    """Top-level controls and indicators from LabVIEW's Print VI to Text."""
    lines = (text or "").replace("\r\n", "\n").split("\n")
    out, cur, mode = [], None, None
    on = False
    for raw in lines:
        s = raw.strip()
        if s.startswith("Controls and Indicators:"):
            on = True
            continue
        if not on:
            continue
        if s.startswith(("List of SubVIs", "VI Revision History", "Position in Hierarchy",
                         "Front Panel", "Block Diagram", "Connector Pane")):
            break
        m = _ENTRY.match(s)
        if m:
            cur = None
            if "." in m.group(2):
                mode = None
                continue                                   # cluster element: skip
            name = m.group(3).strip()
            cap = re.match(r"^(.*)\[(.*)\]$", name)
            if cap and cap.group(1).strip():
                name = cap.group(1).strip()
            cur = {"name": name, "indicator": m.group(1) == "Indicator", "type": ""}
            out.append(cur)
            mode = "name"
            continue
        if cur is None:
            continue
        if s.startswith("Data Type:"):
            mode = "type"
            cur["type"] = s[len("Data Type:"):].strip()
        elif s.startswith("Description:") or s == "---":
            mode = None
        elif mode == "type" and s:
            cur["type"] += " " + s
        elif mode == "type":
            mode = None
    for c in out:
        c["type"] = short_type(c["type"])
    return out


# ------------------------------------------------------------ value cleanup
def _num(text):
    try:
        x = float(text)
    except (TypeError, ValueError):
        return text
    return str(int(x)) if x.is_integer() and abs(x) < 1e15 else f"{x:g}"


def _xml_value(e):
    tag = e.tag
    meta = ("Name", "Dimsize", "NumElts", "Choice", "Val", "NumLevels", "Version", "RefKind")
    kids = [k for k in e if k.tag not in meta]
    if tag == "LvVariant":
        return _xml_value(kids[0]) if kids else ""
    if tag == "Default":
        return ""
    if e.find("Choice") is not None:                       # enum
        choices = [c.text or "" for c in e.findall("Choice")]
        try:
            return choices[int(e.findtext("Val"))]
        except (TypeError, ValueError, IndexError):
            return e.findtext("Val") or ""
    if tag == "Boolean":
        return "False" if (e.findtext("Val") or "0").strip() in ("0", "") else "True"
    if tag == "Array":
        items = [_xml_value(k) for k in kids]
        if not items:
            return "[]"
        more = f", ... +{len(items) - 6}" if len(items) > 6 else ""
        return "[" + ", ".join(items[:6]) + more + "]"
    if tag == "Object":
        return (e.findtext("Class") or "object").strip()
    if tag == "Cluster" or tag.endswith("Waveform"):
        parts = []
        for k in kids[:6]:
            n = (k.findtext("Name") or "").strip()
            parts.append(f"{n}={_xml_value(k)}" if n else _xml_value(k))
        return "{" + ", ".join(parts) + (", ..." if len(kids) > 6 else "") + "}"
    val = e.findtext("Val")
    if val is None:
        return ""
    if tag in ("String", "Path", "Refnum"):
        val = val.replace("\r", "").replace("\n", "\\n")
        return '"' + (val[:50] + "..." if len(val) > 50 else val) + '"'
    return _num(val.strip())


def clean_value(xml):
    text = (xml or "").strip()
    if not text.startswith("<"):
        return text
    import xml.etree.ElementTree as ET
    try:
        v = _xml_value(ET.fromstring(text))
    except ET.ParseError:
        vals = re.findall(r"<Val>(.*?)</Val>", text, re.S)
        v = ", ".join(vals) if vals else "?"
    return v if len(v) <= 90 else v[:87] + "..."


# ------------------------------------------------------------------ model
OBJ_FIELDS = ("class", "pos", "subvi", "xml", "label", "objclass", "size", "uid", "owner",
              "indexmode", "conditional")
TERM_FIELDS = ("pos", "source", "name", "uid", "coerced", "buffer", "type")
# LoopTunnel indexmode: 0 = last value, 1 = auto-indexing, 2 = concatenating
HIDDEN = {"Wire", "Diagram", "TopLevelDiagram", "Decoration", "Text", "PropertyItem",
          "Label", "FormulaParameter", "Pane", "Splitter"}
TERMINAL = {"Terminal", "InnerTerminal", "OuterTerminal", "ParameterTerminal",
            "OverridableParameterTerminal"}
LOOPS = {"WhileLoop", "ForLoop", "TimedLoop"}
NOT_MULTIFRAME = LOOPS | {"FlatSequence", "TimedSequence", "FormulaNode", "MathScriptNode"}
KIND = {"CaseStructure": "Case", "EventStructure": "Event", "WhileLoop": "While Loop",
        "ForLoop": "For Loop", "Sequence": "Stacked Sequence", "FlatSequence": "Flat Sequence",
        "DisableStructure": "Diagram Disable", "TimedLoop": "Timed Loop"}
CONST_KIND = {"ControlReferenceConstant": "control ref", "ClassSpecifierConstant": "class specifier",
              "Constant": "constant"}
CONDITIONAL = {"CaseStructure", "EventStructure"}         # frames that run only sometimes


def _row(row, fields):
    row = _seq(row)
    return {f: (row[i] if i < len(row) else None) for i, f in enumerate(fields)}


def _overlap(a, b, slack=4):
    return a[0] - slack <= b[2] and b[0] - slack <= a[2] and a[1] - slack <= b[3] and b[1] - slack <= a[3]


def kind(o):
    return KIND.get(o.cls, o.cls)


class Obj:
    __slots__ = ("idx", "cls", "pos", "size", "uid", "owner", "label", "subvi", "xml", "objclass",
                 "indexmode", "conditional", "parent", "kids", "tag", "frames", "names", "terms")

    def __init__(self, idx, r):
        self.idx = idx
        self.cls = _str(r["class"])
        self.pos = _pair(r["pos"])
        self.size = _pair(r["size"])
        self.uid = _int(r["uid"], -1)
        self.owner = _int(r["owner"], 0)
        self.label = _str(r["label"]).strip()
        self.subvi = _str(r["subvi"]).strip()
        self.xml = _str(r["xml"])
        self.objclass = _str(r["objclass"]).strip()
        loop_tunnel = self.cls == "LoopTunnel"
        self.indexmode = _int(r["indexmode"], 0) if loop_tunnel else 0
        self.conditional = bool(r["conditional"]) if loop_tunnel else False
        self.parent = None
        self.kids = []
        self.tag = ""
        self.frames = []
        self.names = []
        self.terms = []

    @property
    def rect(self):
        (l, t), (w, h) = self.pos, self.size
        return l, t, l + w, t + h

    def contains(self, other):
        l, t, r, b = self.rect
        ol, ot, orr, ob = other.rect
        return l <= ol and t <= ot and orr <= r and ob <= b and self.rect != other.rect

    @property
    def is_const(self):
        return self.cls.endswith("Constant") or self.cls == "Constant"

    @property
    def is_terminal(self):
        return self.cls in TERMINAL

    @property
    def is_tunnel(self):
        return "Tunnel" in self.cls or "ShiftRegister" in self.cls or self.cls == "SequenceLocal"

    @property
    def is_diagram(self):
        return self.cls in ("Diagram", "TopLevelDiagram")

    @property
    def is_structure(self):
        return bool(self.frames)

    @property
    def shown(self):
        """Gets a #tag: structures and real nodes."""
        return not (self.cls in HIDDEN or self.is_terminal or self.is_tunnel or self.is_const
                    or self.cls == "ControlTerminal" or self.is_diagram)


class Term:
    __slots__ = ("pos", "source", "name", "uid", "coerced", "buffer", "dtype", "obj", "wire")

    def __init__(self, r):
        self.pos = _pair(r["pos"])
        self.source = bool(r["source"])
        self.name = " ".join(_str(r["name"]).split())
        self.uid = _int(r["uid"], -1)
        self.coerced = bool(r["coerced"])
        self.buffer = bool(r["buffer"])
        t = _str(r["type"])
        self.dtype = compact_type(t) if t.startswith("<") else t
        self.obj = None
        self.wire = None


class Wire:
    __slots__ = ("idx", "terms", "diagram")

    def __init__(self, idx, terms):
        self.idx = idx
        self.terms = terms
        self.diagram = None

    @property
    def src(self):
        return next((t for t in self.terms if t.source), None)

    @property
    def sinks(self):
        return [t for t in self.terms if not t.source]


def _wire_terms(w):
    """A Wires row is [terminals] (cluster of one array) or the terminal list itself."""
    w = _seq(w)
    if len(w) == 1 and isinstance(w[0], (list, tuple)) and w[0] and isinstance(w[0][0], (list, tuple)) \
            and w[0][0] and isinstance(w[0][0][0], (list, tuple)):
        return _seq(w[0])
    return w


class Model:
    """Block diagram as a tree (owner links), with wires mapped to the objects they join."""

    def __init__(self, objects, wires, frame_names):
        self.objs = [Obj(i, _row(r, OBJ_FIELDS)) for i, r in enumerate(_seq(objects))]
        self.by_uid = {}
        for o in self.objs:
            self.by_uid.setdefault(o.uid, o)
        self.root = next((o for o in self.objs if o.cls == "TopLevelDiagram"), None)
        self._link()
        self._frames(frame_names)
        self._wires(wires)
        self._tags()
        self._conditions()

    def _link(self):
        orphans = []
        for o in self.objs:
            if self.by_uid.get(o.uid) is not o or o is self.root:
                continue                                 # duplicate row, or the root
            p = self.by_uid.get(o.owner)
            if p is None or p is o:
                orphans.append(o)
                continue
            o.parent = p
            p.kids.append(o)
        seqs = [s for s in self.objs if s.cls.endswith("Sequence") and s.cls != "Sequence"]
        for o in orphans:                    # e.g. flat-sequence frames: owner is not a GObject
            best = None
            if o.cls == "Diagram":           # its sequence is listed just before it
                before = [s for s in seqs if s.idx < o.idx]
                hit = [s for s in before if _overlap(s.rect, o.rect)]
                best = (hit or before or [None])[-1]
            if best is None:
                for s in self.objs:
                    if s is o or s.is_terminal or s.is_diagram or s.cls in HIDDEN or s.size == (0, 0):
                        continue
                    if s.contains(o) and (best is None or s.size[0] * s.size[1] < best.size[0] * best.size[1]):
                        best = s
            p = best or self.root
            if p is not None:
                o.parent = p
                p.kids.append(o)
        for o in self.objs:
            o.kids.sort(key=lambda k: k.idx)
            o.frames = [k for k in o.kids if k.cls == "Diagram"] if not o.is_diagram else []

    def _frames(self, frame_names):
        names = [[" ".join(_str(n).split()) for n in _seq(fr)] for fr in _seq(frame_names)]
        k = 0
        for o in self.objs:
            if not o.frames or o.cls in NOT_MULTIFRAME:
                continue
            if k < len(names) and len(names[k]) == len(o.frames):
                o.names = names[k]
                k += 1
        for o in self.objs:
            if o.frames and not o.names:
                o.names = [f"frame {i}" for i in range(len(o.frames))]

    def _wires(self, wires):
        self.wires = []
        wire_objs = [o for o in self.objs if o.cls == "Wire"]
        rows = _seq(wires)
        for i, w in enumerate(rows):
            terms = [Term(_row(t, TERM_FIELDS)) for t in _wire_terms(w)]
            wire = Wire(i, terms)
            for t in terms:
                t.wire = wire
                t.obj = self.by_uid.get(t.uid)
                ep = self.endpoint(t)
                if ep is not None:
                    ep.terms.append(t)
            wire.diagram = wire_objs[i].parent if len(wire_objs) == len(rows) else self._guess_diagram(wire)
            self.wires.append(wire)

    def endpoint(self, t):
        """Object a wire terminal belongs to: node, tunnel, constant, control terminal, or
        the free terminal itself (loop i / stop)."""
        o = t.obj
        if o is None:
            return None
        if o.cls == "ControlTerminal" or o.parent is None or o.parent.is_diagram:
            return o
        return o.parent

    def _guess_diagram(self, wire):
        for t in wire.terms:
            o = t.obj
            if o is None:
                continue
            if o.cls == "OuterTerminal" and o.parent and o.parent.parent:
                return o.parent.parent.parent
            if o.cls == "InnerTerminal":
                s = o.parent.parent if o.parent else None
                if s is not None and len(s.frames) == 1:
                    return s.frames[0]
                continue
            ep = self.endpoint(t)
            if ep is not None:
                return ep.parent
        return None

    def _tags(self):
        n = 0
        for o in self.objs:
            if o.shown and o.parent is not None and self.by_uid.get(o.uid) is o:
                n += 1
                o.tag = f"#{n}"

    def _conditions(self):
        """Small terminals on a loop diagram that switch a conditional output tunnel (the '?'
        next to it). They are plain 'Terminal' objects like the loop's own stop terminal."""
        self.cond_of = {}
        for lp in self.objs:
            if lp.cls not in LOOPS or not lp.frames:
                continue
            tuns = [k for k in lp.kids if k.cls == "LoopTunnel"]
            for k in lp.frames[0].kids:
                if k.cls != "Terminal" or max(k.size) > 12 or any(t.source for t in k.terms):
                    continue
                near = [t for t in tuns if abs(t.pos[0] - k.pos[0]) <= 14 and abs(t.pos[1] - k.pos[1]) <= 14]
                near.sort(key=lambda t: (not t.conditional, abs(t.pos[0] - k.pos[0]) + abs(t.pos[1] - k.pos[1])))
                if near:
                    self.cond_of[k.uid] = near[0]

    def side(self, t):
        """For a tunnel terminal: 'in' = wired inside its structure, 'out' = outside."""
        if t.obj is not None and t.obj.cls == "InnerTerminal":
            return "in"
        if t.obj is not None and t.obj.cls == "OuterTerminal":
            return "out"
        ep = self.endpoint(t)
        if ep is None or ep.parent is None or t.wire is None:
            return ""
        return "out" if t.wire.diagram is ep.parent.parent else "in"

    def inside(self, o):
        """Chain of (structure, frame index) from the top level down to o."""
        chain = []
        cur = o.parent
        while cur is not None and cur is not self.root:
            if cur.cls == "Diagram" and cur.parent is not None:
                s = cur.parent
                chain.append((s, s.frames.index(cur) if cur in s.frames else 0))
                cur = s.parent
            else:
                cur = cur.parent
        return list(reversed(chain))

    def disabled(self, o):
        return any(s.cls == "DisableStructure" and "Disabled" in (s.names[i] if i < len(s.names) else "")
                   for s, i in self.inside(o))

    def descendants(self, o):
        out, stack = [], list(o.kids)
        while stack:
            k = stack.pop()
            out.append(k)
            stack.extend(k.kids)
        return out


# --------------------------------------------------------------- outline
def tmark(tun, way, by=True):
    """Note for data that passes a loop tunnel which is not plain last-value.
    way 'in' = entering the loop, 'out' = leaving it. by: name the loop."""
    if tun is None or tun.cls != "LoopTunnel":
        return ""
    s = tun.parent
    at = f" by {s.tag}" if by and s is not None and s.tag else ""
    bits = []
    if way == "in" and tun.indexmode:
        bits.append(f"per element, {s.tag}" if at else "per element")
    elif tun.indexmode == 1:
        bits.append(f"collected into an array{at}")
    elif tun.indexmode == 2:
        bits.append(f"concatenated{at}")
    if tun.conditional:
        bits.append("only when its condition is True")
    return f" ({', '.join(bits)})" if bits else ""


def type_note(t):
    return f"  <{t.dtype}>" if t is not None and t.dtype else ""


class Describer:
    """Text for wire ends. Data that crosses a structure border is followed through the
    tunnels, so every line inside a case or loop shows where the data really comes from and
    goes to."""

    def __init__(self, m):
        self.m = m
        self._targets = {}

    def target(self, o):
        """What a reference-based property/invoke node acts on (traced from its reference)."""
        if o.uid in self._targets:
            return self._targets[o.uid]
        self._targets[o.uid] = ""                              # guards against cycles
        ref = next((t for t in o.terms if not t.source and t.name.lower().startswith("reference")), None)
        txt = ""
        if ref is not None and ref.wire is not None and ref.wire.src is not None:
            s = ref.wire.src
            ep = self.m.endpoint(s)
            if ep is not None and ep.cls in ("Property", "Invoke") and s.name.lower().startswith("reference"):
                txt = self.target(ep)                          # reference passed through a node
            else:
                txt = self.src(s)
                if txt.startswith("const ref "):
                    txt = txt[len("const ref "):]
        self._targets[o.uid] = txt
        return txt

    def node(self, o, tag=True, full=False):
        """Name of a node. Reference-based property/invoke nodes get the control they act on
        when it is a named control or constant (always with full=True)."""
        t = f"{o.tag} " if tag and o.tag else ""
        if o.cls in ("Property", "Invoke"):
            k = "Property" if o.cls == "Property" else "Invoke"
            if o.label and o.label not in ("Property Node", "Invoke Node"):
                return f'{t}{k} "{o.label}"'
            cls = o.objclass.replace(" (strict)", "")
            base = f"{t}{k} ({cls})" if cls else f"{t}{k}"
            tgt = self.target(o)
            if tgt and (full or (tgt.startswith('"') and len(tgt) <= 40)):
                return f"{base} on {tgt}"
            return base
        if o.cls in ("Local", "Global"):
            names = sorted({x.name for x in o.terms if x.name})
            return f'{t}{o.cls.lower()} "{names[0] if names else "?"}"'
        if o.subvi:
            base = ntpath.basename(o.subvi)
            if not base.lower().endswith((".vi", ".vim", ".vit")) and o.label:
                return f"{t}{o.label} (Express VI)"          # path is 'Caller.vi\0'
            return f"{t}{base}"
        if o.is_structure:
            return f"{t}{kind(o)}"
        return f"{t}{o.label or o.objclass or o.cls}"

    def role(self, tun):
        """Role of a plain 'Tunnel' on a structure: case selector, loop count, event timeout."""
        s = tun.parent
        if s is None or tun.cls != "Tunnel":
            return ""
        if s.cls == "CaseStructure":
            return "selector"
        if s.cls == "ForLoop":
            return "N"
        if s.cls == "EventStructure":
            return "timeout" if tun.pos == s.pos else "dynamic events"
        return ""

    def sr_name(self, sr):
        for t in sr.terms:
            if t.name:
                return t.name
        loop = sr.parent
        srs = [k for k in loop.kids if k.cls == sr.cls] if loop else [sr]
        return f"SR{srs.index(sr) + 1}" if sr in srs else "SR"

    def tunnel_used_inside(self, tun, as_source):
        return any(self.m.side(t) == "in" and t.source == as_source for t in tun.terms)

    def src(self, t, depth=0):
        m = self.m
        ep = m.endpoint(t) if t is not None else None
        if ep is None:
            return "?"
        name = t.name
        if ep.cls == "ControlTerminal":
            return f'"{name}"' if name else '"(control)"'
        if ep is t.obj and ep.parent is not None and ep.parent.is_diagram:
            s = ep.parent.parent
            return f"{s.tag} i" if s is not None and s.cls in LOOPS else f"{s.tag if s else ''} terminal"
        if ep.is_const:
            if ep.cls == "ControlReferenceConstant":
                return f'const ref "{name}"' if name else "const control ref"
            v = clean_value(ep.xml)
            return f"const {v}" if v != "" else f"const {CONST_KIND.get(ep.cls, ep.cls)}"
        if ep.is_tunnel:
            s = ep.parent
            side = m.side(t)
            if ep.cls == "LeftShiftRegister" and side == "in":
                return f'SR "{self.sr_name(ep)}"'
            if ep.cls == "RightShiftRegister" and side == "out":
                return f'{s.tag} SR "{self.sr_name(ep)}" (last value)'
            if side == "in" and depth < 15:                      # follow it back outside
                feeds = [u for u in ep.terms if not u.source and u is not t and
                         (ep.cls == "FlatSequenceInnerTunnel" or m.side(u) == "out")]
                for u in feeds:
                    if u.wire is not None and u.wire.src is not None:
                        return self.src(u.wire.src, depth + 1) + tmark(ep, "in")
                role = self.role(ep)
                return f"{s.tag} {role} value" if role else f'{s.tag} unwired tunnel "{name}"'
            out = f'{s.tag} {kind(s)} out "{name}"' if name else f"{s.tag} {kind(s)} output"
            return out + tmark(ep, "out", by=False)
        if ep.cls in ("Local", "Global"):
            return f'{ep.tag} {ep.cls.lower()} "{name}"'
        nm = self.node(ep)
        return f"{nm} [{name}]" if name else nm

    def dst(self, t, depth=0, top=True, stype=""):
        """Descriptions of a sink (empty list = shown elsewhere)."""
        m = self.m
        ep = m.endpoint(t)
        if ep is None:
            return ["?"]
        name = t.name
        mark = self.coercion(stype, t)
        if ep.cls == "ControlTerminal":
            return [(f'"{name}"' if name else '"(indicator)"') + mark]
        if ep is t.obj and ep.parent is not None and ep.parent.is_diagram:
            s = ep.parent.parent
            tun = m.cond_of.get(ep.uid)
            if tun is not None:                                  # condition of a conditional tunnel
                nm = next((x.name for x in tun.terms if x.name), "")
                what = f'output "{nm}"' if nm else "output"
                if not nm and depth < 15:                        # name it by where it goes outside
                    goes = [g for x in tun.terms if x.source and m.side(x) == "out" and x.wire
                            for v in x.wire.sinks for g in self.dst(v, depth + 1, False)]
                    if goes:
                        what = f"output to {goes[0]}"
                return [f"{s.tag} {kind(s)} condition for {what}" + mark]
            if top:
                return []                                        # loop stop: in the loop header
            what = "stop" if s is not None and s.cls == "WhileLoop" else "stop (conditional)"
            return [f"{s.tag if s else ''} {what}" + mark]
        if ep.is_tunnel:
            s = ep.parent
            side = m.side(t)
            if ep.cls == "RightShiftRegister" and side == "in":
                return [f'SR "{self.sr_name(ep)}"' + mark]
            if ep.cls == "LeftShiftRegister" and side == "out":
                return [] if top else [f'{s.tag} SR "{self.sr_name(ep)}" init' + mark]
            if side == "in" and depth < 15:                     # follow it out of the structure
                outs = [u for u in ep.terms if u.source and u is not t and
                        (ep.cls == "FlatSequenceInnerTunnel" or m.side(u) == "out")]
                res = []
                for u in outs:
                    for v in (u.wire.sinks if u.wire else []):
                        res += [x + tmark(ep, "out") for x in self.dst(v, depth + 1, False, u.dtype)]
                return res or [f'{s.tag} {kind(s)} out "{name}" (not wired outside)']
            if self.role(ep):
                return []                                        # selector/N/timeout: in the header
            if top and self.tunnel_used_inside(ep, as_source=True):
                return []                                        # shown inside the structure
            return [f'{s.tag} {kind(s)} in "{name}"' + mark]
        if ep.cls in ("Local", "Global"):
            return [f'{ep.tag} {ep.cls.lower()} "{name}"' + mark]
        nm = self.node(ep)
        return [(f"{nm} [{name}]" if name else nm) + mark]

    def line(self, w):
        s = w.src
        if s is None:
            return ""
        ep = self.m.endpoint(s)
        if ep is not None and ep.is_tunnel and ep.cls != "RightShiftRegister" and self.m.side(s) == "out" \
                and self.tunnel_used_inside(ep, as_source=False):
            return ""                                            # shown inside the structure
        dsts = []
        for t in w.sinks:
            for d in self.dst(t, stype=s.dtype):
                if d not in dsts:
                    dsts.append(d)
        if not dsts:
            return ""
        return f"{self.src(s)} -> {', '.join(dsts)}{type_note(s)}"

    @staticmethod
    def coercion(stype, t):
        if not t.coerced:
            return ""
        return f" (coerced {stype}->{t.dtype})" if stype and t.dtype and stype != t.dtype else " (coerced)"

    def header(self, s):
        bits = []
        for k in s.kids:
            role = self.role(k)
            if not role or role == "dynamic events":
                continue
            outer = [t for t in k.terms if not t.source and self.m.side(t) == "out"]
            if outer and outer[0].wire and outer[0].wire.src:
                w_src = outer[0].wire.src
                src = self.src(w_src) + self.coercion(w_src.dtype, outer[0])
            else:
                src = "unwired"
            if role == "timeout" and src == "unwired":
                src = "unwired (-1, waits for events)"
            if role == "N" and src == "unwired":
                over = []                                      # N comes from auto-indexing inputs
                for tun in s.kids:
                    if tun.cls == "LoopTunnel" and tun.indexmode == 1:
                        feed = [t for t in tun.terms if not t.source and self.m.side(t) == "out"]
                        if feed and feed[0].wire and feed[0].wire.src:
                            over.append(self.src(feed[0].wire.src))
                if len(over) == 1:
                    src = f"size of {over[0]} (auto-indexing)"
                elif over:
                    src = "smallest size of " + ", ".join(over[:3]) + (" ..." if len(over) > 3 else "") \
                          + " (auto-indexing)"
            bits.append(f"{role} <- {src}")
        if s.cls in LOOPS and s.frames:
            for f in s.frames[0].kids:
                if f.cls == "Terminal" and f.uid not in self.m.cond_of:
                    sinks = [t for t in f.terms if not t.source]
                    if sinks and sinks[0].wire:
                        bits.append(f"stop <- {self.src(sinks[0].wire.src)}")
            for sr in [k for k in s.kids if k.cls == "LeftShiftRegister"]:
                init = [t for t in sr.terms if not t.source and self.m.side(t) == "out"]
                how = f"init <- {self.src(init[0].wire.src)}" if init and init[0].wire else "uninitialized"
                dt = next((t.dtype for t in sr.terms if t.dtype), "")
                bits.append(f'SR "{self.sr_name(sr)}"{f" <{dt}>" if dt else ""} {how}')
        return f"{s.tag} {kind(s)}" + (": " + "; ".join(bits) if bits else "")


def frame_title(s, i):
    nm = s.names[i] if i < len(s.names) else ""
    if s.cls == "CaseStructure":
        return f"case {nm}"
    if s.cls == "EventStructure":
        return f"event {nm}"
    if s.cls == "DisableStructure":
        return nm + ("  (disabled: not compiled)" if "Disabled" in nm else "")
    if s.cls == "FlatSequence":
        return f"frame {i}"
    return nm or f"frame {i}"


def _order(m, diag, wires):
    """Sort wires so a diagram reads in dataflow order (sources first, then left to right)."""
    objs = {}
    for w in wires:
        for t in w.terms:
            ep = m.endpoint(t)
            if ep is not None:
                objs[ep.uid] = ep
    edges = {u: set() for u in objs}
    indeg = Counter()
    for w in wires:
        s = w.src
        se = m.endpoint(s) if s else None
        if se is None:
            continue
        for t in w.sinks:
            de = m.endpoint(t)
            if de is not None and de.uid != se.uid and de.uid not in edges[se.uid]:
                edges[se.uid].add(de.uid)
                indeg[de.uid] += 1
    level, ready = {}, [u for u in objs if indeg[u] == 0]
    for u in ready:
        level[u] = 0
    while ready:
        u = ready.pop()
        for v in edges[u]:
            level[v] = max(level.get(v, 0), level[u] + 1)
            indeg[v] -= 1
            if indeg[v] == 0:
                ready.append(v)

    def key(w):
        s = w.src
        se = m.endpoint(s) if s else None
        if se is None:
            return (0, 0, 0)
        return (level.get(se.uid, 99), se.pos[0], se.pos[1])

    return sorted(wires, key=key)


def outline(m, d=None):
    d = d or Describer(m)
    by_diag = {}
    for w in m.wires:
        if w.diagram is not None:
            by_diag.setdefault(w.diagram.uid, []).append(w)
    out = []

    def body(diag, ind):
        nodes = [o for o in diag.kids if o.tag and not o.is_structure]
        if nodes:
            out.append(ind + "nodes: " + ", ".join(d.node(o, full=True) for o in nodes))
        seen = set()
        for w in _order(m, diag, by_diag.get(diag.uid, [])):
            ln = d.line(w)
            if ln and ln not in seen:
                seen.add(ln)
                out.append(ind + ln)
        for s in [o for o in diag.kids if o.is_structure]:
            structure(s, ind)

    def structure(s, ind):
        out.append(ind + d.header(s))
        if len(s.frames) == 1 and s.cls not in ("CaseStructure", "EventStructure", "DisableStructure"):
            body(s.frames[0], ind + "  ")
            return
        for i, f in enumerate(s.frames):
            out.append(ind + "  [" + frame_title(s, i) + "]")
            body(f, ind + "    ")

    if m.root is not None:
        out.append("top level")
        body(m.root, "  ")
    return out


# ------------------------------------------------------------- effects
WAITS = ("wait (ms)", "wait until next ms multiple", "wait on occurrence", "wait on notification",
         "wait for front panel activity", "wait at rendezvous", "dequeue element", "preview queue element",
         "wait until done", "wait for next sample clock", "wait for event")
BLOCKING_SUBVI = ("daqmx read", "daqmx wait", "visa read", "tcp read", "udp read", "serial read",
                  "dequeue", "wait")
FILE_IO = ("write to text file", "read from text file", "write to binary file", "read from binary file",
           "write delimited spreadsheet", "read delimited spreadsheet", "write to spreadsheet file",
           "read from spreadsheet file", "tdms", "write to measurement file", "read from measurement file",
           "flush file", "set file position", "set file size", "open/create/replace file", "close file",
           "write to xml file", "read from xml file", "write key", "read key", "open config data",
           "close config data", "excel ", "create report", "save report", "dispose report",
           "create folder", "create directory")
DIALOGS = ("one button dialog", "two button dialog", "three button dialog", "display message to user",
           "prompt user for input", "file dialog")
ERROR_DIALOGS = ("simple error handler", "general error handler")
IO_WORDS = ("tcp ", "udp ", "visa ", "serial ", "modbus", "http", "network stream", "shared variable",
            "variable connection")
IO_TYPES = ("VISA ref", "TCP ref", "UDP ref")
NON_UI = ("daqmx", "visa", "application", "queue", "notifier", "tdms", "file", "task", "channel",
          "variable", "network")
PAIRS = [("Obtain Queue", "Release Queue"), ("Obtain Notifier", "Release Notifier"),
         ("Open VI Reference", "Close Reference"), ("Open/Create/Replace File", "Close File"),
         ("VISA Open", "VISA Close"), ("TCP Open Connection", "TCP Close Connection"),
         ("DAQmx Create Task", "DAQmx Clear Task"), ("Create User Event", "Destroy User Event"),
         ("Register For Events", "Unregister For Events"), ("Create Report", "Dispose Report"),
         ("Open Variable Connection", "Close Variable Connection")]
GROWERS = ("build array", "insert into array", "concatenate strings", "append")


def node_text(o):
    """Lower-case name of a node for keyword matching: label, subVI file name, class."""
    bits = [o.label, ntpath.basename(o.subvi), o.objclass]
    if o.cls == "SharedVariableDynamicOpen":
        bits.append("open variable connection")
    return " ".join(filter(None, bits)).lower()


def pair_of(txt, closer=False):
    """Index in PAIRS of the opener (or closer) named in txt, or None."""
    for i, (a, b) in enumerate(PAIRS):
        if (b if closer else a).lower() in txt:
            return i
    return None


def is_wait(o):
    """Waits or blocks by itself (by name). SubVIs that wait inside are found through the Context."""
    txt = node_text(o)
    if o.cls in ("EventStructure", "TimedLoop"):
        return True
    if any(w in txt for w in WAITS):
        return True
    return bool(o.subvi) and any(b in ntpath.basename(o.subvi).lower() for b in BLOCKING_SUBVI)


def is_io_type(dtype):
    return dtype in IO_TYPES or "modbus" in dtype.lower()


def direct_effects(o, d, typed=True):
    """What one node does by itself: [(kind, text)].
    typed: also judge by the data types on its terminals (for nodes whose inside is not exported)."""
    txt, out = node_text(o), []
    name = d.node(o, tag=False)
    if any(w in txt for w in FILE_IO):
        out.append(("file I/O", name))
    if any(w in txt for w in DIALOGS):
        out.append(("dialog", name))
    if any(w in txt for w in ERROR_DIALOGS):
        out.append(("error dialog", name))
    if "daqmx" in txt:
        out.append(("DAQ", name))
    if any(w in txt for w in IO_WORDS) or o.cls.startswith("SharedVariable") or \
            (typed and not o.is_structure and any(is_io_type(t.dtype) for t in o.terms)):
        out.append(("instrument/network I/O", name))
    if o.cls in ("Property", "Invoke") and not any(w in o.objclass.lower() for w in NON_UI):
        out.append(("UI", name))
    if pair_of(txt) is not None:
        out.append(("opens", name))
    if pair_of(txt, closer=True) is not None:
        out.append(("closes", name))
    if is_wait(o):
        out.append(("wait", name))
    return out


def cond_path(m, o, top):
    """(structure, frame) pairs between `top` (exclusive; None = the whole VI) and o."""
    chain = m.inside(o)
    if top is None:
        return chain
    k = next((n for n, (s, _) in enumerate(chain) if s is top), -1)
    return chain[k + 1:]


def frame_live(s, i):
    """False for a disabled frame of a Diagram Disable structure (not compiled)."""
    return not (s.cls == "DisableStructure" and "Disabled" in (s.names[i] if i < len(s.names) else ""))


def error_case(s):
    """Case structure switched by an error cluster: its 'No Error' frame is the normal path."""
    return s.cls == "CaseStructure" and any(n.strip().lower() == "no error" for n in s.names)


def diagram_effects(diag, node_effects):
    """[(kind, text, always, node)] for a diagram and every structure inside it.
    node_effects(o) -> [(kind, text, always)] for one node.
    always = happens every time the diagram runs. Inside a case/event structure that is only
    so when every frame does that kind of work, or in the 'No Error' frame of an error case."""
    out = []
    for o in diag.kids:
        if not o.tag:
            continue
        if not o.is_structure:
            out += [(k, t, a, o) for k, t, a in node_effects(o)]
            continue
        if o.cls in ("EventStructure", "TimedLoop"):     # these wait by themselves
            out.append(("wait", kind(o), True, o))
        frames = [(i, diagram_effects(f, node_effects)) for i, f in enumerate(o.frames) if frame_live(o, i)]
        if o.cls not in CONDITIONAL:
            for _, effs in frames:
                out += effs
        elif error_case(o):
            for i, effs in frames:
                normal = i < len(o.names) and o.names[i].strip().lower() == "no error"
                out += [(k, t, a and normal, n) for k, t, a, n in effs]
        else:
            kinds = [{k for k, _, a, _ in effs if a} for _, effs in frames]
            common = set.intersection(*kinds) if kinds else set()
            for _, effs in frames:
                out += [(k, t, a and k in common, n) for k, t, a, n in effs]
    return out


def _pkey(path):
    return _str(path).strip().replace("/", "\\").lower()


class Context:
    """Everything read in one run: the models, what each VI does (through its subVIs too),
    and hierarchy-wide counts. Used by the cross-VI checks and the overview."""

    def __init__(self, results, errors=None, roots=(), tree=None):
        self.results = results
        self.errors = errors or {}
        self.roots = list(roots)
        self.tree = tree or []
        self.by_path = {_pkey(r.get("path")): k for k, r in results.items()}
        self._models, self._desc, self._eff, self._checks, self._busy = {}, {}, {}, {}, set()
        self._pairs = None

    def key_of(self, path):
        return self.by_path.get(_pkey(path)) if path else None

    def model(self, key):
        if key not in self._models:
            rec = self.results.get(key) or {}
            try:
                self._models[key] = Model(rec.get("objects"), rec.get("wires"), rec.get("frames")) \
                    if rec.get("objects") else None
            except Exception:
                self._models[key] = None
        return self._models[key]

    def describer(self, key):
        if key not in self._desc:
            m = self.model(key)
            self._desc[key] = Describer(m) if m is not None else None
        return self._desc[key]

    def node_effects(self, d, o):
        """[(kind, text, always)] for one node, including what its subVI does inside.
        always = happens on every call of the subVI (not only in some case)."""
        key = self.key_of(o.subvi)
        out = [(k, t, True) for k, t in direct_effects(o, d, typed=key is None)]
        if key:
            sub = ntpath.basename(o.subvi)
            out += [(k, f"{sub} > {t}", a) for k, t, a in self.vi_effects(key)]
        return out

    def vi_effects(self, key):
        """[(kind, text, always)] for everything a VI does, through its own subVIs too."""
        if key in self._eff:
            return self._eff[key]
        if key in self._busy:                       # recursive call chain
            return []
        self._busy.add(key)
        m, d = self.model(key), self.describer(key)
        res = []
        if m is not None and m.root is not None:
            effs = diagram_effects(m.root, lambda o: self.node_effects(d, o))
            res = list(dict.fromkeys((k, t, a) for k, t, a, _ in effs))
        self._busy.discard(key)
        self._eff[key] = res
        return res

    def pair_totals(self):
        """Count of every opener and closer in PAIRS across all exported VIs."""
        if self._pairs is None:
            c = Counter()
            for key in self.results:
                m = self.model(key)
                if m is None:
                    continue
                for o in m.objs:
                    if o.tag and not m.disabled(o):
                        txt = node_text(o)
                        for a, b in PAIRS:
                            c[a] += a.lower() in txt
                            c[b] += b.lower() in txt
            self._pairs = c
        return self._pairs


# ------------------------------------------------------------------ checks
def const_into(m, o, term_hint=""):
    """Value of a constant wired into node o (optionally the input whose name contains term_hint)."""
    for t in o.terms:
        if t.source or (term_hint and term_hint not in t.name.lower()):
            continue
        s = t.wire.src if t.wire else None
        se = m.endpoint(s) if s else None
        if se is not None and se.is_const:
            return clean_value(se.xml)
    return None


def wired_input(o, term_hint):
    return any(not t.source and term_hint in t.name.lower() for t in o.terms)


def _short(items, n=4):
    items = list(dict.fromkeys(items))
    return ", ".join(items[:n]) + (f" (+{len(items) - n} more)" if len(items) > n else "")


def _ms(m, d, w):
    """Wait time of a Wait (ms) node: (int or None, text)."""
    v = const_into(m, w)
    if v is not None and v.lstrip("-").isdigit():
        return int(v), f"{v} ms"
    ins = [t for t in w.terms if not t.source and t.wire and t.wire.src and "error" not in t.name.lower()]
    return None, (f"<- {d.src(ins[0].wire.src)}" if ins else "unwired")


def loop_report(m, d, lp, ctx=None):
    """Timing and per-iteration work of one loop (subVIs included when a Context is given)."""
    if ctx is not None:
        node_eff = lambda o: ctx.node_effects(d, o)
    else:
        node_eff = lambda o: [(k, t, True) for k, t in direct_effects(o, d)]
    effs = []
    for i, f in enumerate(lp.frames):
        effs += diagram_effects(f, node_eff)
    always_wait, some_wait = [], []
    for k, _, a, o in effs:
        if k == "wait":
            (always_wait if a else some_wait).append(o)
    always_wait = list(dict.fromkeys(always_wait))
    some_wait = [o for o in dict.fromkeys(some_wait) if o not in always_wait]
    timed, blocking, sometimes = [], [], some_wait
    for o in always_wait:
        txt = node_text(o)
        if not o.subvi and ("wait (ms)" in txt or "wait until next ms" in txt):
            timed.append(o)
        else:
            blocking.append(o)
    times = [_ms(m, d, w) for w in timed]
    known = [v for v, _ in times if v is not None]
    ms = max(known) if known else None
    timed_txt = ", ".join(f"{w.tag} {w.label} = {txt}" for w, (_, txt) in zip(timed, times))
    if blocking:
        pace = "blocking"
        rate = "paced by " + _short([d.node(w) for w in blocking], 3) + (f"; also {timed_txt}" if timed else "")
    elif timed:
        pace = "timed"
        if ms == 0:
            rate = f"{timed_txt} (runs flat out)"
        elif ms:
            rate = f"paced by {timed_txt} (at most {max(1, 1000 // ms)} iterations/s)"
        else:
            rate = f"paced by {timed_txt}"
    elif sometimes:
        pace = "partial"
        rate = "waits only in some cases (" + _short([d.node(w) for w in sometimes], 3) + ")"
    else:
        pace, rate = "free", "nothing waits"
    work, some = {}, {}
    for k, t, a, o in effs:
        if k != "wait":
            (work if a else some).setdefault(k, []).append(f"{o.tag} {t}")
    for k in work:
        work[k] = list(dict.fromkeys(work[k]))
    for k in list(some):
        some[k] = [x for x in dict.fromkeys(some[k]) if x not in work.get(k, [])]
        if not some[k]:
            del some[k]
    nodes = [o for o in m.descendants(lp) if o.tag and not m.disabled(o)]
    return {"nodes": nodes, "timed": timed, "blocking": blocking, "sometimes": sometimes, "pace": pace,
            "ms": ms, "rate": rate, "work": work, "some": some}


WORK_ORDER = ("DAQ", "instrument/network I/O", "file I/O", "dialog", "error dialog", "UI", "opens", "closes")


def checks(m, rec, ctx=None, d=None):
    d = d or Describer(m)
    out = []
    live = [o for o in m.objs if o.tag and not m.disabled(o)]

    def where(o, lp):
        """Case/event frames between loop lp and o, e.g. '#6 case "Start" > #9 case True'."""
        return " > ".join(f"{s.tag} {frame_title(s, i)}" for s, i in cond_path(m, o, lp)
                          if s.cls not in LOOPS and len(s.frames) > 1)

    # loops: timing, per-iteration work, references and growing data
    for lp in [o for o in live if o.cls in ("WhileLoop", "ForLoop", "TimedLoop")]:
        rep = loop_report(m, d, lp, ctx)
        work = rep["work"]
        hdr = d.header(lp)
        name = f"{lp.tag} {kind(lp)}"
        once = lp.cls == "WhileLoop" and "stop <- const True" in hdr          # functional global
        # references opened on every iteration
        opened = {}
        for t in work.get("opens", []):
            opened.setdefault(pair_of(t.lower()), []).append(t)
        closed = {pair_of(t.lower(), closer=True) for t in work.get("closes", [])}
        for i, items in opened.items():
            if i is None:
                continue
            if i not in closed:
                out.append(f"WARN  {name} opens a reference on every iteration ({_short(items, 2)}) and nothing "
                           f"in the loop runs {PAIRS[i][1]} each time: a new reference every iteration leaks "
                           "memory.")
            elif lp.cls == "WhileLoop" and not once:
                out.append(f"CHECK {name} opens and closes on every iteration ({_short(items, 2)}): slow. "
                           "Open once before the loop and close after it.")
        if lp.cls != "WhileLoop" or once:
            continue
        # timing
        fast_ms = rep["pace"] == "timed" and rep["ms"] is not None and rep["ms"] <= 20
        acquiring = any(("daqmx read" in x.lower() or "sample clock" in x.lower())
                        for x in work.get("DAQ", [])) or bool(work.get("instrument/network I/O"))
        spinning = rep["pace"] in ("free", "partial") or (rep["pace"] == "timed" and rep["ms"] == 0)
        if rep["pace"] == "free":
            out.append(f"WARN  {name}: nothing inside waits or blocks (no Wait, Dequeue, event structure, "
                       "blocking read, or subVI that waits). It will spin and load a CPU core to 100%.")
        elif rep["pace"] == "partial":
            spots = sorted({where(w, lp) for w in rep["sometimes"]} - {""})
            out.append(f"CHECK {name} waits only in {'; '.join(spots[:4]) or 'some cases'}"
                       f"{' ...' if len(spots) > 4 else ''}. Every other case runs the loop without "
                       "waiting (CPU spin while the loop stays in those cases).")
        elif rep["pace"] == "timed" and rep["ms"] == 0:
            out.append(f"WARN  {name} waits 0 ms: it still runs flat out.")
        # work done on every iteration
        if work.get("dialog"):
            out.append(f"WARN  {name} opens a dialog on every iteration ({_short(work['dialog'], 2)}): the "
                       "loop stops until someone clicks.")
        if work.get("error dialog"):
            out.append(f"CHECK {name} runs an error handler with a dialog on every iteration "
                       f"({_short(work['error dialog'], 2)}): on an error the loop stops until someone "
                       "clicks OK.")
        why = "it also reads hardware" if acquiring else "it runs fast"
        if work.get("file I/O") and (spinning or acquiring or fast_ms):
            sev = "WARN " if (spinning or acquiring) else "CHECK"
            out.append(f"{sev} {name} does file I/O on every iteration ({_short(work['file I/O'], 3)}) and "
                       f"{why}: a slow disk write stalls the loop. Queue the data to a separate logging "
                       "loop (producer/consumer).")
        elif rep["some"].get("file I/O") and (acquiring or fast_ms):
            out.append(f"CHECK {name} does file I/O in some cases ({_short(rep['some']['file I/O'], 3)}) and "
                       f"{why}: while those cases run, a slow disk write stalls the loop. Consider a separate "
                       "logging loop (producer/consumer).")
        if work.get("UI") and (spinning or acquiring or fast_ms):
            out.append(f"CHECK {name} runs {len(work['UI'])} property/invoke node(s) on every iteration "
                       f"({_short(work['UI'], 3)}). They run in the UI thread; update the front panel only "
                       "when values change, or at a slower rate.")
        parts = [f"{k} ({_short(work[k], 3)})" for k in WORK_ORDER if k in work and k not in ("opens", "closes")]
        some = [f"{k} ({_short(rep['some'][k], 2)})" for k in WORK_ORDER
                if k in rep["some"] and k not in ("opens", "closes")]
        out.append(f"INFO  {name}: {rep['rate']}" + (f"; every iteration: {'; '.join(parts)}" if parts else "")
                   + (f"; in some cases: {'; '.join(some)}" if some else "") + ".")
        # data that grows without limit
        for tun in [k for k in lp.kids if k.cls == "LoopTunnel" and k.indexmode in (1, 2)]:
            if any(t.source and m.side(t) == "out" for t in tun.terms):
                nm = next((t.name for t in tun.terms if t.name), "")
                how = "auto-indexing" if tun.indexmode == 1 else "concatenating"
                label = f' "{nm}"' if nm else ""
                out.append(f"CHECK {name} output tunnel{label} is {how}: it adds to an array on every "
                           "iteration, so memory grows for as long as the loop runs. Fine for short loops, "
                           "not for a loop that runs for the whole test.")
        for g in [o for o in rep["nodes"] if any(x in node_text(o) for x in GROWERS)]:
            if any(x.startswith("SR ") for t2 in g.terms if t2.source and t2.wire
                   for t in t2.wire.sinks for x in d.dst(t)):
                out.append(f"WARN  {g.tag} {g.label} inside {name} feeds a shift register: the array/string "
                           "grows every iteration (memory and CPU grow without limit).")

    # event structures
    for ev in [o for o in live if o.cls == "EventStructure"]:
        hdr = d.header(ev)
        mt = re.search(r"timeout <- const (-?\d+)", hdr)
        if mt and int(mt.group(1)) == 0:
            out.append(f"WARN  {ev.tag} Event Structure timeout is 0 ms: the Timeout case runs continuously "
                       "(busy loop).")
        elif mt and 0 < int(mt.group(1)) < 20:
            out.append(f"CHECK {ev.tag} Event Structure timeout is {mt.group(1)} ms: the Timeout case runs at "
                       f"about {1000 // int(mt.group(1))} Hz. Confirm that rate is needed.")
        if any("timeout" in n.lower() for n in ev.names) and "timeout <- unwired" in hdr:
            out.append(f"CHECK {ev.tag} Event Structure has a Timeout case but no timeout wired (-1): that "
                       "case never runs.")

    # queues
    for q in [o for o in live if "dequeue element" in node_text(o)]:
        v = const_into(m, q, "timeout")
        if v is not None and _int(v, -1) == 0:
            out.append(f"WARN  {q.tag} Dequeue Element timeout 0: it polls (busy CPU when the queue is empty).")
        elif not wired_input(q, "timeout"):
            out.append(f"INFO  {q.tag} Dequeue Element timeout unwired (-1): waits forever, so the loop exits "
                       "only when a message arrives or the queue is released.")

    # case/event outputs left unwired in some frames ("use default if unwired")
    for cs in [o for o in live if o.cls in ("CaseStructure", "EventStructure") and len(o.frames) > 1]:
        for tun in [k for k in cs.kids if k.cls == "SelectorTunnel"]:
            outer_src = [t for t in tun.terms if t.source and m.side(t) == "out"]
            if not outer_src:
                continue
            inner = [k for k in tun.kids if k.cls == "InnerTerminal"]
            wired = [i for i, k in enumerate(inner) if any(t.obj is k for t in tun.terms)]
            missing = [frame_title(cs, i) for i in range(min(len(inner), len(cs.frames))) if i not in wired]
            if not missing or not wired:
                continue
            nm = next((t.name for t in tun.terms if t.name), "")
            goes = sorted({x for t in outer_src for v in (t.wire.sinks if t.wire else [])
                           for x in d.dst(v, top=False)})
            what = f'output "{nm}"' if nm else "output"
            what += f" (to {', '.join(goes[:2])})" if goes else ""
            if len(wired) < len(missing):
                have = ", ".join(frame_title(cs, i) for i in wired[:4])
                out.append(f"CHECK {cs.tag} {kind(cs)} {what} is wired only in {have}; the other "
                           f"{len(missing)} cases output the default value. Make sure that is intended.")
            else:
                out.append(f"CHECK {cs.tag} {kind(cs)} {what} is not wired in {', '.join(missing[:5])}"
                           f"{' ...' if len(missing) > 5 else ''}: those cases output the default value.")

    # open/close balance: this VI, then the whole exported hierarchy
    names = [node_text(o) for o in live]
    totals = ctx.pair_totals() if ctx else None
    for a, b in PAIRS:
        na = sum(a.lower() in n for n in names)
        nb = sum(b.lower() in n for n in names)
        if na <= nb:
            continue
        if totals is None:
            out.append(f"CHECK {a} x{na} but {b} x{nb} in this VI: release/close it on exit unless another "
                       "VI does.")
        elif totals[b] >= totals[a]:
            out.append(f"INFO  {a} x{na}, {b} x{nb} in this VI; balanced across the hierarchy "
                       f"({totals[a]} {a}, {totals[b]} {b} in all VIs).")
        elif totals[b] == 0:
            out.append(f"CHECK {a} x{na} in this VI and no {b} anywhere in the exported VIs: the reference "
                       "is never released (unless a library VI or the caller does it).")
        else:
            out.append(f"CHECK {a} x{na}, {b} x{nb} in this VI; {totals[a]} {a} but only {totals[b]} {b} "
                       "in all exported VIs: something may never be released.")

    # locals / globals
    loc = Counter()
    writers, readers = {}, {}
    for o in live:
        if o.cls in ("Local", "Global"):
            for t in o.terms:
                if t.name:
                    loc[t.name] += 1
                    loops = tuple(s.uid for s, _ in m.inside(o) if s.cls in LOOPS)
                    (readers if t.source else writers).setdefault(t.name, set()).add(loops)
    if sum(loc.values()) >= 8:
        out.append(f"CHECK {sum(loc.values())} local/global variable accesses: extra data copies and race "
                   "risk. Prefer wires, shift registers or queues.")
    for nm in sorted(writers):
        if nm in readers and any(r != w for r in readers[nm] for w in writers[nm]):
            out.append(f'CHECK local "{nm}" is written and read in different loops: possible race condition.')

    # coercions inside loops
    arrays, scalars = [], []
    for w in m.wires:
        stype = w.src.dtype if w.src else ""
        for t in w.sinks:
            ep = m.endpoint(t)
            if not t.coerced or ep is None or m.disabled(ep):
                continue
            loops = [s for s, _ in m.inside(ep) if s.cls in LOOPS]
            if not loops:
                continue
            role = d.role(ep) if ep.is_tunnel else ""
            if role:
                at = f"{ep.parent.tag} {kind(ep.parent)} {role}"
            elif ep.tag:
                at = f"{d.node(ep)} [{t.name}]" if t.name else d.node(ep)
            else:
                at = (d.dst(t, top=False) or [d.node(ep)])[0].replace(" (coerced)", "")
            types = f" {stype}->{t.dtype}" if stype and t.dtype and stype != t.dtype else ""
            item = f"{at}{types} in {loops[-1].tag}"
            big = any(x.startswith(("1D", "2D", "3D", "4D")) or x.startswith("Waveform") for x in (stype, t.dtype))
            (arrays if big else scalars).append(item)
    if arrays:
        out.append(f"CHECK {len(arrays)} array coercion(s) inside loops copy the whole array every iteration: "
                   f"{_short(arrays, 3)}. Match the data types.")
    if scalars:
        out.append(f"INFO  {len(scalars)} scalar coercion(s) inside loops: {_short(scalars, 4)}.")

    # settings
    p = rec.get("props") or {}
    fgv = [o for o in live if o.cls == "WhileLoop" and "stop <- const True" in d.header(o)
           and "uninitialized" in d.header(o)]
    if fgv and p.get("IsReentrant"):
        if _int(p.get("ReentrancyType"), 1) == 0:
            out.append("WARN  This VI is a functional global (loop runs once, uninitialized shift registers) but "
                       "it is reentrant with shared clones: callers get clones from a pool, so the stored data "
                       "is unpredictable. Make it non-reentrant.")
        else:
            out.append("WARN  This VI is a functional global (loop runs once, uninitialized shift registers) but "
                       "it is reentrant: each call site keeps its own copy of the stored data. Make it "
                       "non-reentrant if callers must share it.")
    if _int(p.get("ExecPriority"), 2) in (5, 6) and p.get("AllowDebugging"):
        out.append("CHECK Time-critical/subroutine priority with debugging enabled: disable debugging for "
                   "speed.")
    return out


# ----------------------------------------------------------------- summary
PRIORITY = {1: "background", 2: "normal", 3: "above normal", 4: "high", 5: "time critical",
            6: "subroutine"}
EXEC_SYS = {1: "user interface", 2: "standard", 3: "instrument I/O", 4: "data acquisition",
            5: "other 1", 6: "other 2", 7: "same as caller"}
VI_TYPES = {1: "standard VI", 2: "control", 3: "global", 4: "polymorphic", 5: "configuration",
            6: "subsystem", 7: "facade", 8: "method", 9: "statechart"}
REENTRANCY = {0: "reentrant (shared clones)", 1: "reentrant (preallocated clones)"}


def subvi_paths(rec):
    out = []
    for row in rec.get("objects") or []:
        p = _str(row[2] if len(row) > 2 else "").strip()
        if p and p.lower().endswith((".vi", ".vim")) and p not in out:
            out.append(p)
    return out


def settings_line(p):
    if not p:
        return ""
    if p.get("IsReentrant"):
        reent = REENTRANCY.get(_int(p.get("ReentrancyType"), -1), "reentrant")
    else:
        reent = "non-reentrant"
    bits = [VI_TYPES.get(_int(p.get("VIType")), "VI"), reent,
            f"priority {PRIORITY.get(_int(p.get('ExecPriority')), '?')}",
            f"exec {EXEC_SYS.get(_int(p.get('PreferredExecSystem')), '?')}",
            "debugging " + ("on" if p.get("AllowDebugging") else "off")]
    if p.get("ExecInlining"):
        bits.append("inlined")
    return " | ".join(bits)


def _model_for(rec, ctx):
    key = ctx.key_of(rec.get("path")) if ctx is not None else None
    if key is not None:
        return ctx.model(key), ctx.describer(key), key
    if not rec.get("objects"):
        return None, None, None
    m = Model(rec.get("objects"), rec.get("wires"), rec.get("frames"))
    return m, Describer(m), None


def vi_checks(rec, ctx=None):
    m, d, key = _model_for(rec, ctx)
    if m is None:
        return []
    if key is not None and key in ctx._checks:
        return ctx._checks[key]
    res = checks(m, rec, ctx, d)
    if key is not None:
        ctx._checks[key] = res
    return res


def summarize(rec, ctx=None):
    p = rec.get("props") or {}
    out = [f"VI: {rec.get('name', '')}", f"Path: {rec.get('path', '')}"]
    s = settings_line(p)
    if s:
        out.append("Settings: " + s)
    desc = " ".join(_str(p.get("Description")).split())
    if desc:
        out.append("Description: " + (desc[:400] + "..." if len(desc) > 400 else desc))
    ctl = parse_controls(rec.get("print", ""))
    fmt = lambda c: f"{c['name']} [{c['type']}]" if c["type"] else c["name"]
    out.append("Inputs: " + ("; ".join(fmt(c) for c in ctl if not c["indicator"]) or "none"))
    out.append("Outputs: " + ("; ".join(fmt(c) for c in ctl if c["indicator"]) or "none"))
    subs = sorted({ntpath.basename(x) for x in subvi_paths(rec)})
    out.append("SubVIs: " + (", ".join(subs) or "none"))
    m, d, _ = _model_for(rec, ctx)
    if m is None:
        out += ["", "LOGIC", "  (block diagram not readable: password-protected, or no diagram)"]
        return "\n".join(out)
    nodes = [o for o in m.objs if o.tag]
    loops = sum(1 for o in nodes if o.cls in LOOPS)
    out.append(f"Size: {sum(1 for o in nodes if not o.is_structure)} nodes, "
               f"{sum(1 for o in nodes if o.is_structure)} structures ({loops} loops), {len(m.wires)} wires")
    out += ["", "LOGIC  (source -> destination [terminal]  <data type>)"]
    out += ["  " + ln for ln in outline(m, d)]
    found = vi_checks(rec, ctx)
    out += ["", "CHECKS"] + (["  " + c for c in found] or ["  nothing flagged"])
    return "\n".join(out)


def hierarchy_lines(tree, errors=None, limit=400):
    """Call tree from walk(): callers above, subVIs indented under them."""
    depth, out = {}, []
    for i, e in enumerate(tree):
        dp = 0 if e["parent"] is None else depth.get(e["parent"], 0) + 1
        depth[i] = dp
        name = ntpath.basename(e["path"])
        if e["repeat"]:
            name += "  (again)"
        elif errors and e["key"] in errors:
            name += "  ERROR"
        out.append("  " + "  " * dp + name)
    if len(out) > limit:
        out = out[:limit] + [f"  ... {len(out) - limit} more calls"]
    return out


def overview(ctx):
    """One page for the whole export: call tree, VI list, every WARN/CHECK, every loop's timing."""
    res = ctx.results
    roots = ctx.roots or [r.get("path", "") for r in list(res.values())[:1]]
    top = ", ".join(ntpath.basename(r) for r in roots) if len(roots) <= 5 else \
        f"{len(roots)} VIs in {ntpath.dirname(roots[0])}"
    out = ["OVERVIEW", f"Exported by {APP} {VERSION}", f"Top level: {top}",
           f"VIs read: {len(res)}   errors: {len(ctx.errors)}",
           "WARN = likely problem, CHECK = worth a look, INFO = how it works"]
    if ctx.tree:
        out += ["", "HIERARCHY  (subVIs under their callers; vi.lib/user.lib/instr.lib not shown)"]
        out += hierarchy_lines(ctx.tree, ctx.errors)
    rows, issues, loops = [], [], []
    for key, rec in res.items():
        m = ctx.model(key)
        try:
            found = vi_checks(rec, ctx)
        except Exception:
            found = [f"CHECK checks failed: {traceback.format_exc().splitlines()[-1]}"]
        if m is not None:
            tags = [o for o in m.objs if o.tag]
            size = (f"{sum(1 for o in tags if not o.is_structure)} nodes, "
                    f"{sum(1 for o in tags if o.cls in LOOPS)} loops")
        else:
            size = "no diagram"
        nw = sum(c.startswith("WARN") for c in found)
        nc = sum(c.startswith("CHECK") for c in found)
        name = rec.get("name", "")
        rows.append((name, size, nw, nc))
        bad = [c for c in found if c.startswith(("WARN", "CHECK"))]
        if bad:
            issues.append((name, bad))
        loops += [(name, c[6:]) for c in found if c.startswith("INFO") and " While Loop: " in c]
    w = max([len(r[0]) for r in rows] + [10])
    out += ["", "VIS", f"  {'VI'.ljust(w)}  {'size'.ljust(22)}  WARN  CHECK"]
    for name, size, nw, nc in rows:
        out.append(f"  {name.ljust(w)}  {size.ljust(22)}  {str(nw).rjust(4)}  {str(nc).rjust(5)}")
    out += ["", "ISSUES"]
    if not issues:
        out.append("  nothing flagged")
    for name, bad in sorted(issues, key=lambda x: (-sum(c.startswith("WARN") for c in x[1]), x[0].lower())):
        out.append(f"  {name}")
        out += ["    " + c for c in bad]
    out += ["", "LOOPS  (how each While Loop is paced, and what runs on every iteration)"]
    out += [f"  {name} {txt}" for name, txt in loops] or ["  no while loops"]
    if ctx.errors:
        out += ["", "ERRORS"] + [f"  {p}: {e}" for p, e in ctx.errors.items()]
    return "\n".join(out)


# ------------------------------------------------------------------- walk
def is_library(path):
    p = path.lower().replace("/", "\\")
    return any(s in p for s in ("\\vi.lib\\", "\\user.lib\\", "\\instr.lib\\", "\\resource\\"))


def find_vis(folder):
    out = []
    for root, _, files in os.walk(folder):
        out += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith((".vi", ".vim"))]
    return out


def walk(lv, roots, skip_lib=True, on_progress=None):
    """Dump every VI reachable from roots. Returns results, errors, tree.
    tree entries: {"parent": index or None, "path", "key", "repeat"}"""
    results, errors, tree = {}, {}, []
    stack = [(None, r) for r in reversed(roots)]
    while stack:
        parent, path = stack.pop()
        key = os.path.normcase(os.path.abspath(path))
        repeat = key in results or key in errors
        tree.append({"parent": parent, "path": path, "key": key, "repeat": repeat})
        if repeat:
            continue
        me = len(tree) - 1
        if on_progress:
            on_progress(path, len(results) + len(errors) + 1)
        try:
            results[key] = lv.dump(path)
        except Exception as e:                      # keep going on bad VIs
            errors[key] = str(e)
            continue
        for sp in reversed(subvi_paths(results[key])):
            if not (skip_lib and is_library(sp)):
                stack.append((me, sp))
    return results, errors, tree


def save(results, errors, folder, ctx=None):
    """Write vi_export.json (raw data) and vi_summary.txt (overview, then one outline per VI)."""
    ctx = ctx or Context(results, errors)
    os.makedirs(folder, exist_ok=True)
    with open(os.path.join(folder, "vi_export.json"), "w", encoding="utf-8") as f:
        json.dump({"app": f"{APP} {VERSION}", "roots": ctx.roots, "vis": list(results.values()),
                   "errors": errors}, f)
    with open(os.path.join(folder, "vi_summary.txt"), "w", encoding="utf-8") as f:
        try:
            f.write(overview(ctx) + "\n\n" + "=" * 70 + "\n\n")
        except Exception:
            f.write(f"OVERVIEW FAILED:\n{traceback.format_exc()}\n\n")
        for rec in results.values():
            try:
                f.write(summarize(rec, ctx) + "\n\n" + "=" * 70 + "\n\n")
            except Exception:
                f.write(f"VI: {rec.get('name')}\nSUMMARY FAILED:\n{traceback.format_exc()}\n\n")
        for p, e in errors.items():
            f.write(f"ERROR {p}: {e}\n")


# -------------------------------------------------------------------- GUI
CONFIG = os.path.join(os.path.expanduser("~"), ".vi_exporter.json")
CRASH_LOG = os.path.join(os.path.expanduser("~"), "vi_exporter_error.txt")


def load_cfg():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    try:
        with open(CONFIG, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=1)
    except OSError:
        pass


def gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.title(f"{APP}  -  {AUTHOR}")
            self.geometry("1200x760")
            self.minsize(900, 500)
            self.cfg = load_cfg()
            self.q = queue.Queue()
            self.results, self.errors, self.entries, self.ctx, self.ov = {}, {}, [], None, ""
            self.running = False
            saved = self.cfg.get("helpers", "")
            self.helpers = tk.StringVar(value=find_helpers(saved if saved and os.path.exists(saved) else ""))
            self.target = tk.StringVar(value=self.cfg.get("target", ""))
            self.skip_lib = tk.BooleanVar(value=self.cfg.get("skip_lib", True))
            self.font_size = tk.IntVar(value=self.cfg.get("font_size", 13))
            self.status = tk.StringVar(value="Pick a target VI or folder, then Run.")
            self._build()
            self.font_size.trace_add("write", lambda *_: self._apply_font())
            self.protocol("WM_DELETE_WINDOW", self._close)
            self.after(100, self._poll)

        def _row(self, parent, r, label, var, buttons):
            ttk.Label(parent, text=label, width=12).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(parent, textvariable=var).grid(row=r, column=1, sticky="ew", padx=4)
            for i, (txt, cmd) in enumerate(buttons):
                ttk.Button(parent, text=txt, command=cmd).grid(row=r, column=2 + i, padx=2)

        def _header(self):
            bar = tk.Frame(self, background="white")
            bar.pack(fill="x")
            logo = resource("logo.png")
            if logo:
                try:
                    img = tk.PhotoImage(file=logo)
                    step = max(1, img.height() // 56)
                    self._logo = img.subsample(step, step)
                    tk.Label(bar, image=self._logo, background="white").pack(side="left", padx=(12, 6), pady=6)
                except tk.TclError:
                    pass
            tk.Label(bar, text=APP, font=("Segoe UI", 16, "bold"), background="white").pack(side="left", padx=8, pady=8)
            tk.Label(bar, text=f"{CREDIT}  |  v{VERSION}", font=("Segoe UI", 10),
                     foreground="#555555", background="white").pack(side="right", padx=12)
            ttk.Separator(self, orient="horizontal").pack(fill="x")

        def _build(self):
            self._header()
            top = ttk.Frame(self, padding=8)
            top.pack(fill="x")
            top.columnconfigure(1, weight=1)
            self._row(top, 0, "LabVIEW side", self.helpers, [("Browse...", self._pick_helpers)])
            self._row(top, 1, "Target", self.target, [("VI...", self._pick_vi), ("Folder...", self._pick_folder)])
            opts = ttk.Frame(top)
            opts.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(6, 0))
            ttk.Checkbutton(opts, text="Skip vi.lib, user.lib and instr.lib", variable=self.skip_lib).pack(side="left")
            ttk.Label(opts, text="     Text size").pack(side="left")
            ttk.Spinbox(opts, from_=9, to=28, width=4, textvariable=self.font_size).pack(side="left", padx=4)
            self.run_btn = ttk.Button(opts, text="Run", command=self._run)
            self.run_btn.pack(side="right")
            self.prog = ttk.Progressbar(opts, mode="indeterminate", length=200)
            self.prog.pack(side="right", padx=8)
            body = ttk.PanedWindow(self, orient="horizontal")
            body.pack(fill="both", expand=True, padx=8)
            left = ttk.Frame(body)
            self.tree = ttk.Treeview(left, show="tree", selectmode="browse")
            sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<<TreeviewSelect>>", self._show)
            body.add(left, weight=1)
            right = ttk.Frame(body)
            self.text = tk.Text(right, wrap="none", padx=14, pady=12, relief="flat",
                                background="white", foreground="black")
            sb2 = ttk.Scrollbar(right, orient="vertical", command=self.text.yview)
            sb3 = ttk.Scrollbar(right, orient="horizontal", command=self.text.xview)
            self.text.configure(yscrollcommand=sb2.set, xscrollcommand=sb3.set, state="disabled")
            sb3.pack(side="bottom", fill="x")
            self.text.pack(side="left", fill="both", expand=True)
            sb2.pack(side="right", fill="y")
            body.add(right, weight=3)
            self._apply_font()
            bottom = ttk.Frame(self, padding=8)
            bottom.pack(fill="x")
            ttk.Label(bottom, textvariable=self.status).pack(side="left")
            ttk.Button(bottom, text="Save JSON + text...", command=self._save).pack(side="right")
            ttk.Button(bottom, text="Copy summary", command=self._copy).pack(side="right", padx=6)

        def _apply_font(self):
            try:
                size = int(self.font_size.get())
            except (tk.TclError, ValueError):
                return
            self.text.configure(font=("Consolas", max(8, min(size, 40))))

        def _set_text(self, s):
            self.text.configure(state="normal")
            self.text.delete("1.0", "end")
            self.text.insert("1.0", s)
            self.text.configure(state="disabled")

        def _pick_helpers(self):
            p = filedialog.askdirectory(title="Select the folder with VD_Objects.vi and VD_Wires.vi")
            if p:
                self.helpers.set(find_helpers(os.path.normpath(p)) or os.path.normpath(p))

        def _pick_vi(self):
            p = filedialog.askopenfilename(title="Select the top-level VI", filetypes=[("LabVIEW VI", "*.vi *.vim")])
            if p:
                self.target.set(os.path.normpath(p))

        def _pick_folder(self):
            p = filedialog.askdirectory(title="Select a folder of VIs")
            if p:
                self.target.set(os.path.normpath(p))

        def _remember(self):
            self.cfg.update(helpers=self.helpers.get(), target=self.target.get(),
                            skip_lib=self.skip_lib.get(), font_size=self.font_size.get())
            save_cfg(self.cfg)

        def _run(self):
            if self.running:
                return
            hd = find_helpers(self.helpers.get().strip())
            tgt = self.target.get().strip()
            if not hd:
                messagebox.showerror(APP, "LabVIEW helper VIs not found.\n\nKeep VD_Objects.vi and "
                                     "VD_Wires.vi next to this app:\n" + app_dir()
                                     + "\n\nor pick their folder with Browse.")
                return
            self.helpers.set(hd)
            if not os.path.exists(tgt):
                messagebox.showerror(APP, "Target VI or folder not found.")
                return
            self._remember()
            roots = find_vis(tgt) if os.path.isdir(tgt) else [tgt]
            mine = {os.path.normcase(os.path.abspath(os.path.join(hd, h))) for h in HELPERS}
            roots = [r for r in roots if os.path.normcase(os.path.abspath(r)) not in mine]
            if not roots:
                messagebox.showinfo(APP, "No VIs found there.")
                return
            self.tree.delete(*self.tree.get_children())
            self._set_text("")
            self.running = True
            self.run_btn.configure(state="disabled")
            self.prog.start(12)
            self.status.set("Starting LabVIEW...")
            threading.Thread(target=self._worker, args=(hd, roots, self.skip_lib.get()), daemon=True).start()

        def _worker(self, hd, roots, skip):
            try:
                lv = LabVIEW(hd)
                results, errors, tree = walk(lv, roots, skip,
                                             lambda p, n: self.q.put(("progress", f"VI {n}: {os.path.basename(p)}")))
                self.q.put(("progress", f"checks across {len(results)} VIs"))
                ctx = Context(results, errors, roots, tree)
                try:
                    ov = overview(ctx)                       # builds every model and check once
                except Exception:
                    ov = "OVERVIEW FAILED\n\n" + traceback.format_exc()
                self.q.put(("done", (results, errors, tree, ctx, ov)))
            except Exception:
                self.q.put(("fail", traceback.format_exc()))

        def _poll(self):
            try:
                while True:
                    kind_, val = self.q.get_nowait()
                    if kind_ == "progress":
                        self.status.set("Reading " + val)
                    elif kind_ == "done":
                        self._finish(*val)
                    elif kind_ == "fail":
                        self._stop()
                        self.status.set("Failed - see the message.")
                        messagebox.showerror(APP, val[-1500:])
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _stop(self):
            self.running = False
            self.prog.stop()
            self.run_btn.configure(state="normal")

        def _finish(self, results, errors, entries, ctx, ov):
            self._stop()
            self.results, self.errors, self.entries, self.ctx, self.ov = results, errors, entries, ctx, ov
            self.tree.insert("", "end", iid="ov", text="Overview (all VIs)")
            for i, e in enumerate(entries):
                name = os.path.basename(e["path"])
                if e["repeat"]:
                    name += "  (again)"
                elif e["key"] in errors:
                    name += "  ERROR"
                parent = "" if e["parent"] is None else str(e["parent"])
                self.tree.insert(parent, "end", iid=str(i), text=name, open=True)
            self.status.set(f"Done: {len(results)} VIs read, {len(errors)} errors.")
            self.tree.selection_set("ov")

        def _show(self, _=None):
            sel = self.tree.selection()
            if not sel:
                return
            if sel[0] == "ov":
                self._set_text(self.ov)
                return
            e = self.entries[int(sel[0])]
            if e["key"] in self.results:
                try:
                    self._set_text(summarize(self.results[e["key"]], self.ctx))
                except Exception:
                    self._set_text(traceback.format_exc())
            elif e["key"] in self.errors:
                self._set_text(f"{e['path']}\n\nERROR: {self.errors[e['key']]}")
            else:
                self._set_text(e["path"])

        def _save(self):
            if not self.results and not self.errors:
                messagebox.showinfo(APP, "Run first.")
                return
            folder = filedialog.askdirectory(title="Save vi_export.json and vi_summary.txt to")
            if folder:
                save(self.results, self.errors, folder, self.ctx)
                self.status.set(f"Saved to {folder}")

        def _copy(self):
            self.clipboard_clear()
            self.clipboard_append(self.text.get("1.0", "end-1c"))
            self.status.set("Summary copied.")

        def _close(self):
            self._remember()
            self.destroy()

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


def headless(target, out):
    hd = find_helpers()
    if not hd:
        sys.exit(f"LabVIEW helper VIs (VD_Objects.vi, VD_Wires.vi) not found in {app_dir()}")
    roots = find_vis(target) if os.path.isdir(target) else [target]
    mine = {os.path.normcase(os.path.abspath(os.path.join(hd, h))) for h in HELPERS}
    roots = [r for r in roots if os.path.normcase(os.path.abspath(r)) not in mine]
    lv = LabVIEW(hd)
    results, errors, tree = walk(lv, roots, True, lambda p, n: print(f"VI {n}: {p}", flush=True))
    ctx = Context(results, errors, roots, tree)
    print("\n" + overview(ctx))
    for rec in results.values():
        print("\n" + summarize(rec, ctx))
    for p, e in errors.items():
        print(f"ERROR {p}: {e}")
    if out:
        save(results, errors, out, ctx)
        print(f"\nSaved to {out}")


def main():
    if len(sys.argv) > 1:
        headless(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")
        return
    try:
        gui()
    except Exception:
        with open(CRASH_LOG, "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
