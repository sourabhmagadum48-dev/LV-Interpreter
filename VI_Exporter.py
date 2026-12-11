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
v3.1: full cluster contents (with typedef names), opposite-condition case pairs,
communication map (queues, notifiers, user events, channels, messages and the
cases that handle them), a primer at the top of the outputs, and gRPC support
(.proto parser, grpc-labview server/client detection, RPC-to-handler map, checks).
v3.2: documentation generator (vi_docs.py: interactive offline HTML + Markdown with
architecture, flow and logic diagrams) and a reworked window (tabs, checks table,
syntax colouring, search, light/dark theme, open an existing export).

Keep VD_Objects.vi and VD_Wires.vi in the SAME folder as this file (or in a
'LabVIEW' subfolder). LabVIEW's own VI Scripting VIs (shipped with LabVIEW)
are used for case/event frame names.

Run with no arguments for the window.  Headless use:
  python VI_Exporter.py <top-level VI or folder> [output folder] [--proto <file or folder>] [--docs]
Documentation from an existing export:  python vi_docs.py <vi_export.json> <output folder>
"""
import html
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
VERSION = "3.2.1"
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
        try:
            ref = self._call(self.app, "GetVIReference", path, "", False, 0)
        except Exception as e:
            if "0x465" in str(e):               # LabVIEW error 1125
                raise RuntimeError(
                    f"{os.path.basename(path)} was saved in a newer LabVIEW than the one running "
                    f"(LabVIEW {self.version}). Open it in the newer LabVIEW and use "
                    "File > Save for Previous Version, or use the helper VIs shipped with VI Exporter "
                    "(saved for LabVIEW 2020, they open in 2020 and later).") from None
            raise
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
            step = "typedefs"
            typedefs = {}
            for p in ctl_paths(text):
                tr = self.typedef(p)
                if tr is not None:
                    typedefs[ntpath.basename(p)] = tr
        except Exception as e:
            raise RuntimeError(f"{step} failed: {type(e).__name__}: {e}") from e
        return make_record(vi_path, props, text, objects, wires, names, typedefs)

    def typedef(self, path):
        """Type tree of a cluster typedef (.ctl), from its Print to Text; None if not a cluster."""
        cache = self.__dict__.setdefault("_ctl", {})
        if path not in cache:
            cache[path] = None
            try:
                tmp = os.path.join(self.tmp, "ctl.txt")
                self._call(self._open(path), "PrintVIToText", tmp, False, 4)
                with open(tmp, "rb") as f:
                    ctl = parse_controls(f.read().decode("mbcs" if os.name == "nt" else "latin-1", "replace"))
                tr = print_tree(ctl[0]) if ctl else None
                if tr is not None and tr["k"] == "cluster" and not is_error_cluster(tr):
                    cache[path] = tr
            except Exception:
                pass
        return cache[path]


def plain(v):
    """COM result -> JSON-friendly lists, numbers and strings."""
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    return str(v)


VOID_XML = "<Default>"


def ctl_paths(text):
    """Paths of the non-library typedefs (.ctl) in a Print to Text 'List of SubVIs'.
    LabVIEW wraps long paths at a space or mid-word, so both joins are tried."""
    t = (text or "").replace("\r\n", "\n")
    i = t.find("List of SubVIs")
    if i < 0:
        return []
    out = []
    for block in t[i:].split("\n---\n"):
        lines = [x for x in block.split("\n") if x.strip()]
        if not lines or not lines[-1].lower().endswith(".ctl") or ":\\" not in lines[0]:
            continue
        cands = [lines[0]]
        for piece in lines[1:]:
            cands = [c + j + piece for c in cands for j in ("", " ")][:64]
        hit = next((c for c in cands if os.path.isfile(c)), "")
        if hit and not is_library(hit) and hit not in out:
            out.append(hit)
    return out


def make_record(vi_path, props, text, objects, wires, names, typedefs=None):
    """Raw helper output -> compact record (constants keep their XML; wire types are
    reduced to one-line names like 'DBL', '1D String' or '{rate: DBL, name: String}').
    Clusters cut short by the helper's 600-character limit are completed from typedefs,
    front-panel controls, constants or other wires of the same VI when their element names match."""
    typedefs = typedefs or {}
    objs = []
    for row in plain(objects) or []:
        row = list(row) + [None] * 11
        if row[3] and VOID_XML in str(row[3]):
            row[3] = ""                                   # not a constant
        objs.append(row[:11])
    raw = [[list(t) + [None] * 7 for t in _wire_terms(w)] for w in plain(wires) or []]
    trees = {}
    for ts in raw:
        for t in ts:
            if t[6] and str(t[6]) not in trees:
                trees[str(t[6])] = type_tree(t[6])
    known = [(_sig(tr), tr, name) for name, tr in typedefs.items()]
    more = [print_tree(c) for c in parse_controls(text)] + \
           [type_tree(r[3]) for r in objs if r[3] and "<Cluster>" in str(r[3])] + list(trees.values())
    known += [(_sig(c), c, "") for tr in more for c in _clusters(tr) if not c.get("trunc") and _sig(c)]
    cluster_types, ws = {}, []
    for ts in raw:
        out = []
        for t in ts:
            tr = trees.get(str(t[6])) if t[6] else None
            if tr is not None:
                fix_tree(tr, known)
                t[6] = type_line(tr)
                if any(not is_error_cluster(c) for c in _clusters(tr)):
                    cluster_types.setdefault(t[6], tr)
            else:
                t[6] = ""
            out.append(t[:7])
        ws.append([out])
    return {"name": ntpath.basename(vi_path), "path": vi_path, "props": props or {},
            "print": text or "", "objects": objs, "wires": ws,
            "frames": plain(names) or [], "typedefs": typedefs, "cluster_types": cluster_types}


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
    """Short name of a scalar type (clusters and arrays are handled by type_line)."""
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
    if tag == "Refnum":
        return _REF_KIND.get(refkind, f"{refkind} ref" if refkind else "ref")
    if tag == "Object":
        return (cls[:-8] if cls.lower().endswith(".lvclass") else cls or "LV") + " class"
    if tag == "LvVariant":
        return "Variant"
    if tag.endswith("Waveform"):
        return "Waveform " + tag[:-8] if tag != "Waveform" else "Waveform"
    return tag


# A type tree is a dict: {"k": "scalar"|"array"|"cluster", "n": element name, "d": short name
# (scalars), "dims"/"of" (arrays), "e": elements, "nelts", "trunc" (clusters), "typedef"}.
def _parse_type(toks, i, depth=0):
    """Type tree of the element opened at toks[i]."""
    if i >= len(toks) or toks[i][0]:
        return {"k": "scalar", "n": "", "d": ""}, i + 1
    tag = toks[i][1]
    i += 1
    dims, nelts, choices, cls, refkind, kids, name = 0, None, [], "", "", [], ""
    done = False
    while i < len(toks):
        closing, t, text = toks[i]
        if closing:
            i += 1
            if t == tag:
                done = True
                break
            continue
        if t in _TYPE_META or t == "Default":
            if t == "Name":
                name = html.unescape(text.strip())
            elif t == "Dimsize":
                dims += 1
            elif t == "NumElts":
                nelts = _int(text.strip(), None)
            elif t == "Choice":
                choices.append(html.unescape(text.strip()))
            elif t == "Class":
                cls = text.strip()
            elif t == "RefKind":
                refkind = text.strip()
            i = _close_at(toks, i, t)
            continue
        if depth < 8:
            d, i = _parse_type(toks, i, depth + 1)
            kids.append(d)
        else:
            i = _close_at(toks, i, t)
    if tag == "Array":
        return {"k": "array", "n": name, "dims": max(dims, 1),
                "of": kids[0] if kids else {"k": "scalar", "n": "", "d": "?"}}, i
    if tag == "Cluster":
        n = nelts if nelts is not None else len(kids)
        return {"k": "cluster", "n": name, "e": kids, "nelts": n,
                "trunc": not done or len(kids) < n}, i
    return {"k": "scalar", "n": name, "d": _type_desc(tag, dims, nelts, choices, cls, refkind, kids)}, i


def type_tree(xml):
    """Type XML from LabVIEW (may be cut short) -> type tree, or None."""
    toks = [(m.group(1) == "/", m.group(2), m.group(3)) for m in _TYPE_TOKEN.finditer(str(xml))]
    if not toks:
        return None
    i = 0
    if toks[0][1] == "LvVariant" and not toks[0][0]:
        i = 1
        while i < len(toks) and not toks[i][0] and toks[i][1] in ("Name", "Val"):
            i = _close_at(toks, i, toks[i][1])
    return _parse_type(toks, i)[0]


def is_error_cluster(tr):
    e = tr.get("e") or []
    return tr.get("k") == "cluster" and tr.get("nelts") == 3 and \
        [x.get("n", "").lower() for x in e] == ["status", "code", "source"]


def type_line(tr, depth=0, width=6):
    """One-line form: '1D DBL', 'error', 'Cfg.ctl{rate: DBL, chans: 1D String, +3 more}'."""
    if not tr:
        return ""
    if tr["k"] == "scalar":
        return tr.get("d", "")
    if tr["k"] == "array":
        return f"{tr['dims']}D {type_line(tr['of'], depth, width)}"
    if is_error_cluster(tr):
        return "error"
    td = tr.get("typedef", "")
    if depth >= 2:
        return td or f"Cluster({tr['nelts']})"
    parts = [f"{e.get('n') or '?'}: {type_line(e, depth + 1, 4)}" for e in tr["e"][:width]]
    rest = tr["nelts"] - min(len(tr["e"]), width)
    if rest > 0:
        parts.append(f"+{rest} more")
    elif tr.get("trunc"):
        parts.append("...")
    return f"{td}{{{', '.join(parts)}}}"


def type_lines(tr, ind="  "):
    """Full expanded form, one element per line (for VI headers)."""
    out = []
    for e in tr.get("e") or ():
        k = e.get("k")
        if k == "cluster" and not is_error_cluster(e):
            out.append(f"{ind}{e.get('n') or '?'}: {e.get('typedef') or 'cluster'} of {e['nelts']}")
            out += type_lines(e, ind + "  ")
        elif k == "array" and e["of"].get("k") == "cluster" and not is_error_cluster(e["of"]):
            of = e["of"]
            out.append(f"{ind}{e.get('n') or '?'}: {e['dims']}D array of {of.get('typedef') or 'cluster'}"
                       f" of {of['nelts']}")
            out += type_lines(of, ind + "  ")
        else:
            out.append(f"{ind}{e.get('n') or '?'}: {type_line(e, 2)}")
    if tr.get("trunc") and len(tr.get("e") or ()) < tr.get("nelts", 0):
        out.append(f"{ind}... ({tr['nelts'] - len(tr['e'])} more, not readable)")
    return out


def compact_type(xml):
    """'<LvVariant><Name>Data Type</Name><Array>...<DBL>' -> '1D DBL'. Works on truncated XML."""
    return type_line(type_tree(xml))


def _sig(tr):
    """Element names of a cluster (used to match typedefs and to repair cut-short types)."""
    return tuple((e.get("n") or "").lower() for e in tr.get("e") or ())


def _clusters(tr):
    """Every cluster inside a type tree (itself included)."""
    if not tr:
        return []
    if tr["k"] == "cluster":
        return [tr] + [c for e in tr["e"] for c in _clusters(e)]
    if tr["k"] == "array":
        return _clusters(tr["of"])
    return []


def fix_tree(tr, known):
    """Name typedefs and fill in clusters cut short by the 600-character XML limit.
    known: [(signature, tree, typedef name)] of complete clusters."""
    for c in _clusters(tr):
        sig = _sig(c)
        if not sig:
            continue
        for ksig, ktree, td in known:
            if len(ksig) != c["nelts"] or ksig[:len(sig)] != sig:
                continue
            if c.get("trunc") and ktree is not None and not ktree.get("trunc"):
                c["e"], c["trunc"] = ktree["e"], False
            if td and _sig(c) == ksig:
                c["typedef"] = td
            break
    return tr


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
    out, cur, mode, ids = [], None, None, {}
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
            name = m.group(3).strip()
            cap = re.match(r"^(.*)\[(.*)\]$", name)
            if cap and cap.group(1).strip():
                name = cap.group(1).strip()
            cur = {"name": name, "indicator": m.group(1) == "Indicator", "type": "", "elems": []}
            num = (m.group(1), m.group(2))                # controls and indicators number apart
            ids[num] = cur
            if "." in num[1]:                              # cluster/array element: nest it
                parent = ids.get((num[0], num[1].rsplit(".", 1)[0]))
                if parent is not None:
                    parent["elems"].append(cur)
            else:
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
    for c in ids.values():
        c["type"] = short_type(c["type"])
    return out


_PRINT_SCALAR = {"Boolean": "Bool", "Time Stamp": "Timestamp", "file path": "Path",
                 "byte stream file reference": "File ref"}


def print_tree(c):
    """A control from parse_controls -> type tree (same form as type_tree)."""
    t = c.get("type", "")
    kids = c.get("elems") or []
    m = re.match(r"^(\d)D array of", t)
    if m:
        of = print_tree(kids[0]) if kids else {"k": "scalar", "n": "", "d": short_type(t[m.end():])}
        return {"k": "array", "n": c["name"], "dims": int(m.group(1)), "of": of}
    if t.startswith("Cluster("):
        return {"k": "cluster", "n": c["name"], "e": [print_tree(k) for k in kids],
                "nelts": _int(t[8:-1], len(kids)), "trunc": False}
    d = _PRINT_SCALAR.get(t, t)
    if d.startswith("Waveform"):
        d = "Waveform " + d[9:-1] if "(" in d else "Waveform"
    return {"k": "scalar", "n": c["name"], "d": d}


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
            base = sub_name(o)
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


def is_instance_path(p):
    r"""'Caller.vi\<GUID>.vi': a malleable-VI (.vim) instance inside its caller, not a file.
    (Express VIs, 'Caller.vi\0', are not: they have no .vi name.)"""
    return ntpath.dirname(p or "").lower().endswith((".vi", ".vim", ".vit")) and \
        ntpath.basename(p or "").lower().endswith((".vi", ".vim"))


def sub_name(o):
    """File name of a subVI call; for a .vim instance its label (e.g. 'Client Unary Call.vim')."""
    base = ntpath.basename(o.subvi)
    if is_instance_path(o.subvi) and o.label:
        return o.label if o.label.lower().endswith((".vi", ".vim")) else o.label + ".vim"
    return base


def node_text(o):
    """Lower-case name of a node for keyword matching: label, subVI file name, class."""
    bits = [o.label, sub_name(o) if o.subvi else "", o.objclass]
    if o.cls == "SharedVariableDynamicOpen":
        bits.append("open variable connection")
    return " ".join(filter(None, bits)).lower()


def pair_text(o):
    """node_text for open/close counting. A Register For Events fed an existing registration refnum
    re-registers it (no new registration to unregister), so it is not counted as an opener."""
    txt = node_text(o)
    if "register for events" in txt and "unregister" not in txt and \
            any(not t.source and t.wire and "registration" in t.name.lower() for t in o.terms):
        return ""
    return txt


def pair_of(txt, closer=False):
    """Index in PAIRS of the opener (or closer) named in txt, or None."""
    for i, (a, b) in enumerate(PAIRS):
        if (b if closer else a).lower() in txt and (closer or b.lower() not in txt):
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


def diagram_effects(diag, node_effects, notes=None):
    """[(kind, text, always, node)] for a diagram and every structure inside it.
    node_effects(o) -> [(kind, text, always)] for one node.
    always = happens every time the diagram runs. Inside a case/event structure that is only
    so when every frame does that kind of work, or in the 'No Error' frame of an error case."""
    out, cases = [], []
    for o in diag.kids:
        if not o.tag:
            continue
        if not o.is_structure:
            out += [(k, t, a, o) for k, t, a in node_effects(o)]
            continue
        if o.cls in ("EventStructure", "TimedLoop"):     # these wait by themselves
            out.append(("wait", kind(o), True, o))
        frames = [(i, diagram_effects(f, node_effects, notes)) for i, f in enumerate(o.frames)
                  if frame_live(o, i)]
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
            cases.append((o, frames, common, len(out)))
            for _, effs in frames:
                out += [(k, t, a and k in common, n) for k, t, a, n in effs]
    # Work split across two boolean cases switched by the same signal (or its Not): the True
    # side of one plus the False side of the other runs on every pass.
    sig = {o.uid: bool_selector(o, diag) for o, _, _, _ in cases}
    extra = {}
    for a in range(len(cases)):
        for b in range(a + 1, len(cases)):
            (s1, f1, c1, _), (s2, f2, c2, _) = cases[a], cases[b]
            g1, g2 = sig[s1.uid], sig[s2.uid]
            if not g1 or not g2 or g1[0] is not g2[0]:
                continue
            by = {}                                      # signal value -> kinds done every time
            for s, frames, inv in ((s1, f1, g1[1]), (s2, f2, g2[1])):
                for i, effs in frames:
                    v = _bool_frame(s, i)
                    if v is not None:
                        by.setdefault(v != inv, set()).update(k for k, _, al, _ in effs if al)
            both = (by.get(True, set()) & by.get(False, set())) - c1 - c2 - {"wait"}
            if both:
                extra.setdefault(s1.uid, set()).update(both)
                extra.setdefault(s2.uid, set()).update(both)
                if notes is not None:
                    notes.append(f"{s1.tag}/{s2.tag} opposite cases together do "
                                 f"{', '.join(sorted(both))} every time")
    if extra:
        for o, frames, common, _ in cases:
            add = extra.get(o.uid)
            if not add:
                continue
            ids = {id(n) for _, effs in frames for *_, n in effs}
            out = [(k, t, a or (k in add and _always_in_frame(frames, n, k)), n) if id(n) in ids else
                   (k, t, a, n) for k, t, a, n in out]
    return out


def _always_in_frame(frames, node, kind_):
    """True when node does kind_ unconditionally inside its own frame."""
    return any(n is node and k == kind_ and al for _, effs in frames for k, _, al, n in effs)


def _bool_frame(s, i):
    """True/False for a frame of a boolean case structure, else None."""
    nm = (s.names[i] if i < len(s.names) else "").strip().strip('"').lower()
    return {"true": True, "false": False}.get(nm.replace(", default", "").strip())


def bool_selector(s, diag):
    """(source terminal, inverted) of the signal that switches a boolean case structure, or None.
    A Not in front of the selector is looked through, flipping 'inverted'."""
    if s.cls != "CaseStructure" or sorted(_bool_frame(s, i) for i in range(len(s.frames))
                                          if _bool_frame(s, i) is not None) != [False, True]:
        return None
    sel = next((k for k in s.kids if k.cls == "Tunnel"), None)
    t = next((t for t in (sel.terms if sel else []) if not t.source and t.wire and t.wire.src), None)
    if t is None:
        return None
    src, inv = t.wire.src, False
    for _ in range(4):
        ep = src.obj.parent if src.obj is not None and src.obj.parent is not None and \
            not src.obj.parent.is_diagram else None
        if ep is None or ep.label.lower() != "not":
            break
        x = next((u for u in ep.terms if not u.source and u.wire and u.wire.src), None)
        if x is None:
            break
        src, inv = x.wire.src, not inv
    return src, inv


def _pkey(path):
    return _str(path).strip().replace("/", "\\").lower()


class Context:
    """Everything read in one run: the models, what each VI does (through its subVIs too),
    and hierarchy-wide counts. Used by the cross-VI checks and the overview."""

    def __init__(self, results, errors=None, roots=(), tree=None, proto=None):
        self.results = results
        self.proto = proto or []
        self._grpc = None
        self.errors = errors or {}
        self.roots = list(roots)
        self.tree = tree or []
        self.by_path = {_pkey(r.get("path")): k for k, r in results.items()}
        self._models, self._desc, self._eff, self._checks, self._busy = {}, {}, {}, {}, set()
        self._pairs = None
        self._comm = None

    def grpc(self):
        """gRPC map (built once)."""
        if self._grpc is None:
            try:
                self._grpc = GrpcMap(self).build()
            except Exception:
                self._grpc = {"proto_files": [], "server": {}, "services": [], "clients": [], "generated_vis": [],
                              "checks": ["CHECK gRPC map failed: " + traceback.format_exc().splitlines()[-1]]}
        return self._grpc

    def comm(self):
        """Communication map (built once)."""
        if self._comm is None:
            try:
                self._comm = CommMap(self).build()
            except Exception:
                self._comm = [{"kind": "error", "name": "communication map failed", "created": [],
                               "senders": [], "receivers": [], "released": [], "handlers": [],
                               "checks": ["CHECK " + traceback.format_exc().splitlines()[-1]]}]
        return self._comm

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
                        txt = pair_text(o)
                        for a, b in PAIRS:
                            c[a] += a.lower() in txt and b.lower() not in txt    # 'Unregister' contains 'Register'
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
    effs, notes = [], []
    for i, f in enumerate(lp.frames):
        effs += diagram_effects(f, node_eff, notes)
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
            "ms": ms, "rate": rate, "work": work, "some": some, "pairs": notes}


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
    loop_pairs = set()
    for lp in [o for o in live if o.cls in ("WhileLoop", "ForLoop", "TimedLoop")]:
        rep = loop_report(m, d, lp, ctx)
        loop_pairs.update(rep["pairs"])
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
                   + (f"; in some cases: {'; '.join(some)}" if some else "")
                   + (f" ({'; '.join(rep['pairs'])})" if rep["pairs"] else "") + ".")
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

    # opposite-condition case pairs outside loops (inside loops they are in the loop's INFO)
    if m.root is not None:
        notes = []
        diagram_effects(m.root, lambda o: [(k, t, True) for k, t in direct_effects(o, d)], notes)
        for n in dict.fromkeys(notes):
            if n not in loop_pairs:
                out.append(f"INFO  {n}: counted as done on every run of this VI.")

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
            if error_case(cs) and all(cs.names[i].strip().lower().startswith("error") for i in range(len(cs.frames))
                                      if i not in wired and i < len(cs.names)):
                continue                                  # default data out of the Error case is the usual idiom
            nm = next((t.name for t in tun.terms if t.name), "")
            goes = sorted({x for t in outer_src for v in (t.wire.sinks if t.wire else [])
                           for x in d.dst(v, top=False)})
            what = f'output "{nm}"' if nm else "output"
            what += f" (to {', '.join(goes[:2])})" if goes else ""
            if goes and all(g.endswith(" stop") for g in goes):     # one case stops the loop: the usual idiom
                have = ", ".join(frame_title(cs, i) for i in wired[:4])
                out.append(f"INFO  {cs.tag} {kind(cs)} {what} is set only in {have}; the other cases pass the "
                           "default (False), so only that case stops the loop.")
                continue
            if len(wired) < len(missing):
                have = ", ".join(frame_title(cs, i) for i in wired[:4])
                out.append(f"CHECK {cs.tag} {kind(cs)} {what} is wired only in {have}; the other "
                           f"{len(missing)} cases output the default value. Make sure that is intended.")
            else:
                out.append(f"CHECK {cs.tag} {kind(cs)} {what} is not wired in {', '.join(missing[:5])}"
                           f"{' ...' if len(missing) > 5 else ''}: those cases output the default value.")

    # open/close balance: this VI, then the whole exported hierarchy
    names = [pair_text(o) for o in live]
    totals = ctx.pair_totals() if ctx else None
    for a, b in PAIRS:
        na = sum(a.lower() in n and b.lower() not in n for n in names)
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


# ------------------------------------------------------- communication map
# (text in the node name, kind, operation). Checked in order; the first hit wins.
COMM_OPS = [("unregister for events", None, None),
            ("obtain queue", "queue", "create"), ("lossy enqueue", "queue", "send"),
            ("enqueue element", "queue", "send"), ("dequeue element", "queue", "receive"),
            ("preview queue element", "queue", "peek"), ("flush queue", "queue", "flush"),
            ("release queue", "queue", "release"),
            ("obtain notifier", "notifier", "create"), ("send notification", "notifier", "send"),
            ("wait on notification", "notifier", "receive"), ("release notifier", "notifier", "release"),
            ("create notifier", "notifier", "create"), ("destroy notifier", "notifier", "release"),
            ("create user event", "user event", "create"), ("generate user event", "user event", "send"),
            ("destroy user event", "user event", "release"), ("register for events", "user event", "register")]
MSG_PINS = {"queue": "element", "notifier": "notification", "user event": "event data"}
MSG_FIELDS = ("message", "msg", "command", "cmd", "state", "name")
PASS_THROUGH = ("trim whitespace", "to upper case", "to lower case", "variant to data", "index array",
                "match pattern", "unbundle")
STATIC_EVENTS = ("value change", "mouse", "key ", "key down", "key up", "panel close", "timeout",
                 "application", "menu", "drag", "drop", "scroll", "resize")


def comm_op(o):
    """(kind, op) of a queue/notifier/user-event/channel/actor-message node, or None."""
    txt = node_text(o)
    for word, k, op in COMM_OPS:
        if word in txt:
            return (k, op) if k else None
    path = o.subvi.lower()
    base = ntpath.basename(path)
    if "channel" in path and ("write" in base or "read" in base):
        return "channel", "send" if "write" in base else "receive"
    if re.match(r"^send .+ ?msg\.vi$", base):
        return "actor message", "send"
    return None


def where_in(m, o):
    """'#150 While Loop [#153 case "Init"]' or 'top level' for a node."""
    chain = m.inside(o)
    loops = [k for k, (s, _) in enumerate(chain) if s.cls in LOOPS]
    if loops:
        s = chain[loops[-1]][0]
        base, rest = f"{s.tag} {kind(s)}", chain[loops[-1] + 1:]
    else:
        base, rest = "top level", chain
    fr = [f"{s.tag} {frame_title(s, i)}" for s, i in rest if s.cls in CONDITIONAL and len(s.frames) > 1]
    return base + (" [" + " > ".join(fr) + "]" if fr else "")


def show_expr(e):
    k = e[0]
    if k == "or":
        return " or ".join(show_expr(x) for x in e[1])
    if k == "const":
        v = str(e[1])
        if v.startswith(("{", "[")):
            return "(data)"
        return v if v.startswith('"') else f'"{v}"'
    if k == "param":
        return f"(input {e[1]})"
    if k == "param_out":
        return f"(output {e[1]})"
    if k == "label":
        return e[1]
    return f"(from {e[1]})" if len(e) > 1 and e[1] else "?"


def _frame_messages(name):
    """Case-selector values of one frame title: '"A", "B"' -> ['A', 'B'] (+ 'Default')."""
    out = []
    for part in re.findall(r'"[^"]*"|[^,]+', name or ""):
        p = part.strip()
        if p:
            out.append(p[1:-1] if p.startswith('"') and p.endswith('"') else p)
    return out


class CommMap:
    """Who talks to whom through queues, notifiers, user events, channels and actor messages.
    Each VI gets a list of operations; an operation whose reference or message comes from a
    VI input (or leaves through a VI output) is filled in at every call site, so references
    and message names are followed across subVIs."""

    def __init__(self, ctx):
        self.ctx = ctx
        self._ops, self._outs, self._busy = {}, {}, set()

    # ----- tracing inside one VI
    def _pin(self, node, name, source):
        return next((t for t in node.terms if t.source == source and t.name == name), None)

    def origin(self, key, m, node):
        """Identity of a reference made by node (Obtain Queue, Create User Event, channel writer)."""
        if node.subvi and comm_op(node) and comm_op(node)[0] == "channel":
            return ("label", f"channel from {self.ctx.results[key].get('name', '')} {node.tag}")
        for t in node.terms:
            if t.source and ("ref" in t.dtype.lower() or t.name.endswith(" out")) and "error" not in t.name:
                for stop in self.fwd(key, m, t):
                    if stop[0] in ("label", "param_out"):
                        return stop
        name = self.qname(m, node)
        if name:
            return ("label", name)
        return ("label", f"{self.ctx.results[key].get('name', '')} {node.tag} {node.label or node.cls}")

    @staticmethod
    def qname(m, node):
        """Name wired to Obtain Queue / Obtain Notifier, or ''."""
        name = const_into(m, node, "name")
        return "" if name in (None, '""', "") else name.strip('"')

    def back(self, key, m, t, msg=False, depth=0):
        """Where the data at sink terminal t comes from: ('const', v), ('param', input name),
        ('label', name), or ('?', text)."""
        s = t.wire.src if t is not None and t.wire is not None else None
        ep = m.endpoint(s) if s is not None else None
        if ep is None or depth > 25:
            return ("?", "")
        if ep.cls == "ControlTerminal":
            return ("param", s.name)
        if ep.is_const:
            if ep.cls == "ControlReferenceConstant":
                return ("label", s.name)
            return ("const", clean_value(ep.xml))
        if ep.is_tunnel:
            flat = ep.cls == "FlatSequenceInnerTunnel"
            want = "out" if m.side(s) == "in" else "in"
            for u in ep.terms:
                if not u.source and u is not t and (flat or m.side(u) == want):
                    r = self.back(key, m, u, msg, depth + 1)
                    if r[0] != "?":
                        return r
            return ("?", "")
        if ep.cls in ("Local", "Global"):
            return ("label", s.name)
        if ep.cls in ("NamedUnbundler", "Unbundler") and s.name:
            return ("label", s.name)
        op = comm_op(ep) if not self.ctx.key_of(ep.subvi) else None
        if op and op[1] == "create":
            return self.origin(key, m, ep)
        sub = self.ctx.key_of(ep.subvi)
        if sub:
            r = self.outs(sub).get(s.name, ("label", s.name))
            if r[0] == "param":
                pin = self._pin(ep, r[1], False)
                return self.back(key, m, pin, msg, depth + 1) if pin else ("label", r[1])
            if r[0] == "param_out":
                return self._first_label(key, m, self._pin(ep, r[1], True)) or ("label", s.name)
            return r
        if msg and ep.label.lower() == "select":         # one of two messages
            alts = [self.back(key, m, u, msg, depth + 1) for u in ep.terms
                    if not u.source and u.name.lower() in ("t", "f")]
            if alts and all(a[0] != "?" for a in alts):
                return ("or", alts)
        if msg and ep.cls in ("NamedBundler", "Bundler"):
            ins = [u for u in ep.terms if not u.source and u.wire and "error" not in u.name.lower()]
            # 'Message' before 'Message Data': exact field names first, then names that contain one
            ins.sort(key=lambda u: (u.name.lower() not in MSG_FIELDS,
                                    not any(f in u.name.lower() for f in MSG_FIELDS) or "data" in u.name.lower()))
            for u in ins:
                r = self.back(key, m, u, msg, depth + 1)
                if r[0] in ("const", "param"):
                    return r
        if s.name.endswith(" out"):                       # reference passed through a node
            base = s.name[:-4].lower()
            u = next((u for u in ep.terms if not u.source and u.name.lower().startswith(base)), None)
            if u is not None:
                return self.back(key, m, u, msg, depth + 1)
        return ("?", self.ctx.describer(key).node(ep))

    def fwd(self, key, m, s, through=False, depth=0, seen=None):
        """Where the data from source terminal s goes: [('label', name), ('param_out', name),
        ('selector', vi key, case structure), ('events', vi key, event structure)]."""
        seen = set() if seen is None else seen
        if s is None or s.wire is None or depth > 25 or id(s.wire) in seen:
            return []
        seen.add(id(s.wire))
        out = []
        for u in s.wire.sinks:
            ep = m.endpoint(u)
            if ep is None:
                continue
            if ep.cls == "ControlTerminal":
                out.append(("param_out", u.name))
            elif ep.cls in ("Local", "Global", "NamedBundler", "Bundler") and u.name:
                out.append(("label", u.name))
            elif ep.is_tunnel:
                if ep.cls == "Tunnel" and ep.parent is not None and ep.parent.cls == "CaseStructure":
                    out.append(("selector", key, ep.parent))
                    continue
                if ep.cls == "Tunnel" and ep.parent is not None and ep.parent.cls == "EventStructure":
                    out.append(("events", key, ep.parent))
                    continue
                flat = ep.cls == "FlatSequenceInnerTunnel"
                want = "in" if m.side(u) == "out" else "out"
                for x in ep.terms:
                    if x.source and (flat or m.side(x) == want or ep.cls.endswith("ShiftRegister")):
                        out += self.fwd(key, m, x, through, depth + 1, seen)
            elif through and any(w in node_text(ep) or w in ep.cls.lower() for w in PASS_THROUGH):
                for x in ep.terms:
                    if x.source and "error" not in x.name.lower():
                        out += self.fwd(key, m, x, through, depth + 1, seen)
        return out

    def _first_label(self, key, m, s):
        stops = self.fwd(key, m, s) if s is not None else []
        return next((x for x in stops if x[0] in ("label", "param_out")), None)

    def outs(self, key):
        """What each VI output carries in terms of the VI's own inputs/labels (for references)."""
        if key in self._outs:
            return self._outs[key]
        self._outs[key] = {}
        m = self.ctx.model(key)
        res = {}
        if m is not None:
            for o in m.objs:
                if o.cls == "ControlTerminal":
                    for t in o.terms:
                        if not t.source and t.name and ("ref" in t.dtype.lower() or not t.dtype):
                            r = self.back(key, m, t)
                            if r[0] != "?":
                                res[t.name] = r
        self._outs[key] = res
        return res

    # ----- operations per VI
    def ops(self, key):
        """[op] for a VI and everything it calls. op: kind, op, chan, msgs, outs, vi, loop, at."""
        if key in self._ops:
            return self._ops[key]
        if key in self._busy:
            return []
        self._busy.add(key)
        m, d = self.ctx.model(key), self.ctx.describer(key)
        name = self.ctx.results[key].get("name", "")
        res = []
        for o in (m.objs if m is not None else []):
            if not o.tag or m.disabled(o) or o.is_structure:
                continue
            loc = where_in(m, o)
            sub = self.ctx.key_of(o.subvi)
            if sub:
                for op in self.ops(sub):
                    res.append(self._instance(key, m, o, op, name, loc))
                continue
            co = comm_op(o)
            if co is None:
                continue
            k, op = co
            r = {"kind": k, "op": op, "chan": ("?", ""), "msgs": [], "outs": [], "vi": name, "loop": loc,
                 "at": f"{name} {loc}: {d.node(o)}", "qname": self.qname(m, o) if op == "create" else ""}
            if op == "create" or k == "channel" and op == "send":
                r["chan"] = self.origin(key, m, o)
            else:
                pin = next((t for t in o.terms if not t.source and t.dtype.lower().endswith("ref")), None) \
                    or next((t for t in o.terms if not t.source and k.split()[0] in t.name.lower()), None) \
                    or next((t for t in o.terms if not t.source and "channel" in t.name.lower()), None)
                r["chan"] = self.back(key, m, pin) if pin is not None else ("?", "")
            if k == "actor message":
                r["chan"] = ("label", "actor enqueuer")
                r["msgs"] = [("const", ntpath.basename(o.subvi)[:-3])]
            if op == "send" and k in MSG_PINS:
                pin = next((t for t in o.terms if not t.source and t.name.lower().startswith(MSG_PINS[k])), None)
                if pin is not None:
                    r["msgs"] = [self.back(key, m, pin, msg=True)]
            if op in ("receive", "register", "peek"):
                for t in o.terms:
                    if t.source and "error" not in t.name.lower() and not t.dtype.lower().endswith("ref"):
                        r["outs"] += self.fwd(key, m, t, through=True)
                    elif op == "register" and t.source and "error" not in t.name.lower():
                        r["outs"] += self.fwd(key, m, t, through=True)
            res.append(r)
        self._busy.discard(key)
        self._ops[key] = res
        return res

    def _instance(self, key, m, node, op, name, loc):
        """A subVI's operation seen from one call site: inputs/outputs replaced by the caller's wiring."""
        r = dict(op)
        r["chan"] = self._resolve(key, m, node, op["chan"])
        r["msgs"] = [self._resolve(key, m, node, e, msg=True) for e in op["msgs"]]
        outs = []
        for st in op["outs"]:
            if st[0] == "param_out":
                pin = self._pin(node, st[1], True)
                outs += self.fwd(key, m, pin, through=True) if pin else []
            else:
                outs.append(st)
        r["outs"] = outs
        r["vi"], r["loop"] = name, loc
        sub_at = re.sub(r" top level(?=[ :])", "", op["at"]).replace(".vi:", ".vi", 1)
        r["at"] = f"{name} {loc} > {sub_at}"
        return r

    def _resolve(self, key, m, node, e, msg=False):
        if e[0] == "or":
            return ("or", [self._resolve(key, m, node, x, msg) for x in e[1]])
        if e[0] == "param":
            pin = self._pin(node, e[1], False)
            if pin is None or pin.wire is None:
                return e if not msg else ("?", f"(unwired {e[1]})")      # stays the caller's input
            return self.back(key, m, pin, msg)
        if e[0] == "param_out":
            return self._first_label(key, m, self._pin(node, e[1], True)) or ("label", e[1])
        return e

    # ----- the whole map
    def tops(self):
        called = set()
        for key in self.ctx.results:
            m = self.ctx.model(key)
            for o in (m.objs if m is not None else []):
                k = self.ctx.key_of(o.subvi)
                if k and k != key:
                    called.add(k)
        roots = [self.ctx.key_of(r) for r in self.ctx.roots]
        # a VI another exported VI calls is reached through that caller (a folder export lists every VI as a root)
        keys = [k for k in roots if k and k not in called] + [k for k in self.ctx.results if k not in called]
        return list(dict.fromkeys(keys)) or [k for k in roots if k]

    def build(self):
        """[channel dict] sorted by kind and name."""
        chans, ops = {}, [op for top in self.tops() for op in self.ops(top)]
        alias, first = {}, {}                  # queues obtained by the same name are one queue
        for op in ops:
            if op["op"] == "create" and op.get("qname"):
                nm = show_expr(op["chan"])
                first.setdefault((op["kind"], op["qname"]), nm)
                if first[(op["kind"], op["qname"])] != nm:
                    alias[(op["kind"], nm)] = first[(op["kind"], op["qname"])]
        names = {}
        for op in ops:
            if op["op"] == "create" and op.get("qname"):
                nm = show_expr(op["chan"])
                names.setdefault((op["kind"], alias.get((op["kind"], nm), nm)), set()).add(op["qname"])
        seen = set()
        for op in ops:
                nm = show_expr(op["chan"])
                nm = alias.get((op["kind"], nm), nm)
                sig = (op["kind"], nm, op["op"], op["vi"], op["loop"], tuple(map(show_expr, op["msgs"])),
                       " > ".join(re.sub(r" \[.*|:.*", "", x) for x in op["at"].split(" > ")[1:]),
                       op["at"].split(" > ")[0])
                if sig in seen:
                    continue                   # same call reached through two paths inside a wrapper VI
                seen.add(sig)
                c = chans.setdefault((op["kind"], nm), {"kind": op["kind"], "name": nm,
                                                        "queue_name": sorted(names.get((op["kind"], nm), [])),
                                                        "created": [],
                                                        "senders": [], "receivers": [], "released": [],
                                                        "handlers": [], "checks": []})
                if op["op"] == "create":
                    c["created"].append(op["at"])
                elif op["op"] == "release":
                    c["released"].append(op["at"])
                elif op["op"] == "send":
                    c["senders"].append({"at": op["at"], "vi": op["vi"], "loop": op["loop"],
                                         "messages": [show_expr(x) for x in op["msgs"]]})
                else:
                    sts = [st for st in op["outs"] if st[0] in ("selector", "events")]
                    sts = [st for st in sts if not any(o2 is not st[2] and o2 in self._parents(st)
                                                       for _, _, o2 in sts)]
                    hs = [self._handler(st) for st in dict.fromkeys(sts)]
                    c["receivers"].append({"at": op["at"], "vi": op["vi"], "loop": op["loop"], "op": op["op"],
                                           "handled_by": [h["structure"] for h in hs if h]})
                    for h in hs:
                        if h and h["structure"] not in [x["structure"] for x in c["handlers"]]:
                            c["handlers"].append(h)
        out = sorted(chans.values(), key=lambda c: (c["kind"], c["name"].lower()))
        # releases whose reference could not be traced (e.g. destroyed in a loop over an array of them)
        untraced = {c["kind"] for c in out if c["released"] and c["name"].startswith(("?", "(from"))}
        for c in out:
            for k in ("created", "released"):
                c[k] = list(dict.fromkeys(c[k]))
            self._check(c, c["kind"] in untraced)
        return out

    def _parents(self, st):
        """Structures around a handler structure (to keep only the outermost one)."""
        return [s for s, _ in self.ctx.model(st[1]).inside(st[2])]

    def _handler(self, st):
        _, key, s = st
        m, d = self.ctx.model(key), self.ctx.describer(key)
        name = self.ctx.results[key].get("name", "")
        cases = []
        for i, f in enumerate(s.frames):
            title = frame_title(s, i)
            if s.cls == "EventStructure":
                low = title.lower()
                if any(w in low for w in STATIC_EVENTS) and "user event" not in low:
                    continue
            cases.append({"case": title, "messages": _frame_messages(s.names[i] if i < len(s.names) else ""),
                          "does": self.case_summary(key, m, d, f)})
        return {"structure": f"{name} {s.tag} {kind(s)} in {where_in(m, s)}", "vi": name, "cases": cases}

    def case_summary(self, key, m, d, frame):
        """One line on what a case does: its main nodes, then the kinds of work they do."""
        nodes = [o for o in m.descendants(frame) if o.tag and not o.is_structure and not m.disabled(o)]
        if not nodes:
            return "nothing (empty case)"
        rank = lambda o: (0 if o.subvi else 1 if o.cls in ("Property", "Invoke") else 2)
        main = [d.node(o, tag=False) for o in sorted(nodes, key=lambda o: (rank(o), o.idx))]
        main = [x for x in dict.fromkeys(main) if x.lower() not in ("merge errors", "unbundle by name",
                                                                         "bundle by name")]
        effs = diagram_effects(frame, lambda o: self.ctx.node_effects(d, o))
        kinds = [k for k in WORK_ORDER if any(e[0] == k for e in effs) and k not in ("opens", "closes")]
        txt = _short(main, 4) if main else f"{len(nodes)} node(s)"
        return txt + (f"  [{', '.join(kinds)}]" if kinds else "")

    @staticmethod
    def _check(c, maybe_released=False):
        if c["name"].startswith(("?", "(from", "(input", "(output")):
            return                                        # reference not traced: nothing to judge
        sent = [x for s in c["senders"] for m_ in s["messages"] for x in m_.split(" or ")]
        consts = {x.strip('"') for x in sent if x.startswith('"')}
        handled, has_default = set(), False
        for h in c["handlers"]:
            for cs in h["cases"]:
                for v in cs["messages"]:
                    if v.lower() == "default":
                        has_default = True
                    handled.add(v)
        if c["senders"] and not c["receivers"] and c["kind"] != "actor message":
            c["checks"].append(f"CHECK {c['kind']} {c['name']}: sent to but nothing in the exported VIs "
                               "receives from it.")
        if c["receivers"] and not c["senders"] and c["kind"] in ("queue", "notifier"):
            c["checks"].append(f"CHECK {c['kind']} {c['name']}: received from but nothing in the exported VIs "
                               "sends to it (unless a caller outside this export does): a wait on it never ends.")
        elif c["receivers"] and not c["senders"] and c["kind"] == "user event":
            c["checks"].append(f"INFO  user event {c['name']}: registered for, but nothing in the exported VIs "
                               "generates it (it may be fired from elsewhere, or be unused).")
        if c["created"] and not c["released"] and not maybe_released and \
                c["kind"] in ("queue", "notifier", "user event"):
            c["checks"].append(f"CHECK {c['kind']} {c['name']}: created but never released/destroyed in the "
                               "exported VIs (a leak if it is created more than once).")
        if c["handlers"] and consts and c["kind"] in ("queue", "notifier"):  # user event data selects no case
            low = {h.lower() for h in handled}
            miss = sorted(v for v in consts if v not in handled and v.lower() not in low)
            if miss and not has_default:
                c["checks"].append(f"WARN  {c['kind']} {c['name']}: message(s) {', '.join(miss[:6])} are sent but "
                                   "no case handles them and there is no Default case.")
            elif miss:
                c["checks"].append(f"CHECK {c['kind']} {c['name']}: message(s) {', '.join(miss[:6])} are sent but "
                                   "only the Default case handles them.")
            never = sorted(v for v in handled if v.lower() != "default" and v not in consts
                           and v.lower() not in {x.lower() for x in consts})
            if never:
                c["checks"].append(f"INFO  {c['kind']} {c['name']}: case(s) {', '.join(never[:8])}"
                                   f"{' ...' if len(never) > 8 else ''} are never sent as a constant "
                                   "(they may be sent by name built at run time, or be unused).")


def comm_lines(chans):
    """Overview text for the communication map."""
    out = ["", "COMMUNICATION  (queues, notifiers, user events, channels and messages between loops)"]
    if not chans:
        return out + ["  none found"]
    for c in chans:
        named = f"  (obtained by name {', '.join(c['queue_name'])})" if c.get("queue_name") else ""
        out.append(f"  {c['kind']} {c['name']}{named}")
        loops_s = list(dict.fromkeys(f"{s['vi']} {s['loop'].split(' [')[0]}" for s in c["senders"]))
        loops_r = list(dict.fromkeys(f"{r['vi']} {r['loop'].split(' [')[0]}" for r in c["receivers"]))
        if loops_s or loops_r:
            out.append(f"    loops: {_short(loops_s, 4) or '?'}  ->  {_short(loops_r, 4) or '?'}")
        for x in c["created"]:
            out.append(f"    created: {x}")
        for s in c["senders"]:
            msg = ", ".join(s["messages"])
            out.append(f"    sends{(' ' + msg) if msg else ''}: {s['at']}")
        for r in c["receivers"]:
            to = f"  -> {', '.join(r['handled_by'])}" if r["handled_by"] else ""
            verb = {"flush": "flushes", "peek": "peeks", "register": "registers"}.get(r["op"], r["op"] + "s")
            out.append(f"    {verb}: {r['at']}{to}")
        for h in c["handlers"]:
            out.append(f"    handled in {h['structure']}:")
            for cs in h["cases"]:
                out.append(f"      [{cs['case']}] {cs['does']}")
        for x in c["released"]:
            out.append(f"    released: {x}")
        out += ["    " + x for x in c["checks"]]
    return out


# ------------------------------------------------------------------ gRPC
_PROTO_TOKEN = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'|[A-Za-z_][\w.]*|-?\d[\w.+-]*|\S')
PROTO_SCALARS = {"double", "float", "int32", "int64", "uint32", "uint64", "sint32", "sint64", "fixed32",
                 "fixed64", "sfixed32", "sfixed64", "bool", "string", "bytes"}


def parse_proto(text, fname=""):
    """A .proto file -> {file, syntax, package, imports, messages, enums, services}. No protoc needed.
    messages: {name: [field]}, field = {name, type, num, label, oneof}; nested names use dots.
    enums: {name: [value names]}. services: [{name, rpcs: [{name, request, response,
    client_stream, server_stream}]}]."""
    text = re.sub(r"/\*.*?\*/", " ", text or "", flags=re.S)
    text = re.sub(r"//[^\n]*", " ", text)
    toks = _PROTO_TOKEN.findall(text)
    res = {"file": fname, "syntax": "", "package": "", "imports": [], "messages": {}, "enums": {},
           "services": []}
    pos = [0]

    def peek(k=0):
        i = pos[0] + k
        return toks[i] if i < len(toks) else ""

    def take():
        t = peek()
        pos[0] += 1
        return t

    def skip_statement():
        """Up to and including the next ';' at this level, or a whole {...} block."""
        depth = 0
        while pos[0] < len(toks):
            t = take()
            if t == "{":
                depth += 1
            elif t == "}":
                depth -= 1
                if depth <= 0:
                    return
            elif t == ";" and depth == 0:
                return

    def skip_brackets():
        if peek() == "[":
            depth = 0
            while pos[0] < len(toks):
                t = take()
                depth += t == "["
                depth -= t == "]"
                if depth == 0:
                    return

    def enum_body(name):
        vals = []
        take()                                            # {
        while pos[0] < len(toks) and peek() != "}":
            t = peek()
            if t in ("option", "reserved"):
                skip_statement()
            elif t == ";":
                take()
            elif peek(1) == "=":
                vals.append(take())
                take()
                take()                                    # = number
                skip_brackets()
                if peek() == ";":
                    take()
            else:
                skip_statement()
        take()                                            # }
        res["enums"][name] = vals

    def field(fields, oneof=""):
        label = ""
        if peek() in ("repeated", "optional", "required"):
            label = take()
        if peek() == "map" and peek(1) == "<":
            take(), take()
            k = take()
            take()                                        # ,
            v = take()
            take()                                        # >
            typ = f"map<{k}, {v}>"
        else:
            typ = take()
        name = take()
        num = ""
        if peek() == "=":
            take()
            num = take()
        skip_brackets()
        if peek() == ";":
            take()
        fields.append({"name": name, "type": typ, "num": _int(num, None), "label": label, "oneof": oneof})

    def message_body(name):
        fields = []
        res["messages"][name] = fields
        take()                                            # {
        while pos[0] < len(toks) and peek() != "}":
            t = peek()
            if t == "message":
                take()
                sub = take()
                message_body(f"{name}.{sub}")
            elif t == "enum":
                take()
                sub = take()
                enum_body(f"{name}.{sub}")
            elif t == "oneof":
                take()
                group = take()
                take()                                    # {
                while pos[0] < len(toks) and peek() != "}":
                    if peek() in ("option",):
                        skip_statement()
                    elif peek() == ";":
                        take()
                    else:
                        field(fields, group)
                take()
            elif t in ("option", "reserved", "extensions", "extend"):
                skip_statement()
            elif t == ";":
                take()
            else:
                field(fields)
        take()                                            # }

    def rpc_type():
        take()                                            # (
        stream = peek() == "stream"
        if stream:
            take()
        typ = take()
        take()                                            # )
        return typ, stream

    def service_body(name):
        svc = {"name": name, "rpcs": []}
        res["services"].append(svc)
        take()                                            # {
        while pos[0] < len(toks) and peek() != "}":
            t = peek()
            if t == "rpc":
                take()
                rpc = {"name": take()}
                rpc["request"], rpc["client_stream"] = rpc_type()
                if peek() == "returns":
                    take()
                rpc["response"], rpc["server_stream"] = rpc_type()
                if peek() == "{":
                    skip_statement()
                elif peek() == ";":
                    take()
                svc["rpcs"].append(rpc)
            elif t == ";":
                take()
            else:
                skip_statement()
        take()

    while pos[0] < len(toks):
        t = peek()
        if t == "syntax" or t == "edition":
            take(), take()
            res["syntax"] = take().strip("\"'")
            if peek() == ";":
                take()
        elif t == "package":
            take()
            res["package"] = take()
            if peek() == ";":
                take()
        elif t == "import":
            take()
            if peek() in ("public", "weak"):
                take()
            res["imports"].append(take().strip("\"'"))
            if peek() == ";":
                take()
        elif t == "message":
            take()
            message_body(take())
        elif t == "enum":
            take()
            enum_body(take())
        elif t == "service":
            take()
            service_body(take())
        elif t == ";":
            take()
        else:
            skip_statement()
    return res


def find_protos(target, roots=()):
    """.proto files: the given file/folder, else near the top-level VIs (their folder and
    subfolders, then the parent folder)."""
    if target:
        if os.path.isfile(target):
            return [target]
        out = []
        for root, _, files in os.walk(target):
            out += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(".proto")]
        return out
    out = []
    for r in roots:
        d = r if os.path.isdir(r) else os.path.dirname(r)
        if not d:
            continue
        for root, dirs, files in os.walk(d):
            if root[len(d):].count(os.sep) >= 4:
                dirs[:] = []
            out += [os.path.join(root, f) for f in sorted(files) if f.lower().endswith(".proto")]
            if len(out) > 50:
                break
        parent = os.path.dirname(d)
        try:
            out += [os.path.join(parent, f) for f in sorted(os.listdir(parent)) if f.lower().endswith(".proto")]
        except OSError:
            pass
    return list(dict.fromkeys(os.path.normpath(p) for p in out))[:50]


def load_protos(paths):
    out = []
    for p in paths:
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                out.append(parse_proto(f.read(), p))
        except OSError as e:
            out.append({"file": p, "error": str(e), "package": "", "imports": [], "messages": {},
                        "enums": {}, "services": []})
    return out


# grpc-labview (github.com/ni/grpc-labview) names, lower case, matched against subVI file names.
GRPC_SERVER_API = ("create server", "start server", "stop server", "create and register server event",
                   "create and register generic method server event", "register message metadata",
                   "set call status", "run server", "start sync", "start async", "monitor for stop")
GRPC_CLIENT_API = ("create client", "close client", "client unary call", "client begin server streaming call",
                   "client read from stream", "client complete streaming call",
                   "client begin client streaming call", "client write to stream", "client writes complete",
                   "client complete client streaming call", "client begin bidirectional streaming call",
                   "client cancel call")
GRPC_GENERATED = re.compile(r"^(rpc method |get |set |bind rpc )(.+?)( request| response)?\.vim?$", re.I)


def _norm(name):
    """'demo_Cryo_SetValve', 'demo.Cryo SetValve' -> 'demo cryo setvalve'."""
    return " ".join(re.sub(r"[_.]", " ", name or "").lower().split())


def _rpc_keys(pkg, svc, rpc):
    """Name forms a generated VI may use for one RPC, longest first. grpc-labview 1.7 writes
    '<Service> <rpc>' (e.g. 'RPC Method Cryo SetValve.vi'); older templates used
    '<pkg>_<service>_<rpc>'. Compared after _norm."""
    return [_norm(k) for k in (f"{pkg} {svc} {rpc}" if pkg else "", f"{svc} {rpc}", rpc) if k]


def _rpc_match(name, keys):
    n = _norm(name)
    return any(n == k or n.endswith(" " + k) for k in keys)


class GrpcMap:
    """RPCs from the .proto files, matched to the grpc-labview VIs and event cases that serve or call them."""

    def __init__(self, ctx):
        self.ctx = ctx
        self.comm = CommMap(ctx)
        self._checked = set()

    def _calls(self):
        """[(vi key, node, lower-case file name)] of every subVI call in the export."""
        out = []
        for key in self.ctx.results:
            m = self.ctx.model(key)
            for o in (m.objs if m is not None else []):
                if o.tag and o.subvi and not m.disabled(o):
                    out.append((key, o, sub_name(o).lower()))
        return out

    def _at(self, key, node):
        m, d = self.ctx.model(key), self.ctx.describer(key)
        return f"{self.ctx.results[key].get('name', '')} {where_in(m, node)}: {d.node(node)}"

    def _does(self, key, node):
        """What the frame around a node does (the case or event case that holds it, else the VI)."""
        m, d = self.ctx.model(key), self.ctx.describer(key)
        chain = [(s, i) for s, i in m.inside(node) if s.cls in CONDITIONAL]
        if chain:
            s, i = chain[-1]
            return f"{s.tag} {frame_title(s, i)}: " + self.comm.case_summary(key, m, d, s.frames[i])
        return "whole VI: " + self.comm.case_summary(key, m, d, m.root) if m.root is not None else ""

    def _stub_state(self, key, frame):
        """'empty' (the generated event case was never filled in), 'noresp' (no Set ... Response) or 'ok'."""
        m = self.ctx.model(key)
        nodes = [o for o in m.descendants(frame) if o.tag and not m.disabled(o)
                 and "event data node" not in node_text(o)]
        if not nodes:
            return "empty"
        return "ok" if any("response" in node_text(o) for o in nodes) else "noresp"

    @staticmethod
    def _stub_checks(states, kind_, out):
        """states: [(label, state)] of every event case that handles one RPC. A project has both a
        synchronous (Start Sync.vi) and an asynchronous (RPC Method VI) handler per RPC and runs only
        one, so an empty case is reported only when no handler for that RPC was filled in."""
        if not states:
            return
        if all(st == "empty" for _, st in states):
            more = f" (and {len(states) - 1} more)" if len(states) > 1 else ""
            out.append(f"CHECK gRPC handler {states[0][0]}{more} is empty (the generated template was never filled "
                       "in): the call never completes and the client times out.")
        elif not any(st == "ok" for _, st in states):
            what = "sends no stream message" if "server" in kind_ or "bidirectional" in kind_ else \
                "never calls Set ... Response"
            for label, st in states:
                if st == "noresp":
                    out.append(f"CHECK gRPC handler {label} {what}: the call never completes and the client "
                               "times out.")

    def _handler_checks(self, key, frame_or_vi, label, streaming, out):
        """Blocking work, long waits and (for streams) a missing stop/cancel path in one handler."""
        if (key, frame_or_vi.uid) in self._checked:
            return                                        # same frame reached as event case and Get Request
        self._checked.add((key, frame_or_vi.uid))
        m, d = self.ctx.model(key), self.ctx.describer(key)
        nodes = [o for o in m.descendants(frame_or_vi) if o.tag and not m.disabled(o)]
        effs = diagram_effects(frame_or_vi, lambda o: self.ctx.node_effects(d, o))
        dialogs = [t for k, t, _, _ in effs if k in ("dialog", "error dialog")]
        if dialogs:
            out.append(f"WARN  gRPC handler {label} opens a dialog ({_short(dialogs, 2)}): the client waits "
                       "until someone clicks.")
        for w in nodes:
            txt = node_text(w)
            if "wait (ms)" in txt or "wait until next ms" in txt:
                v, _ = _ms(m, d, w)
                if v is not None and v >= 500:
                    out.append(f"CHECK gRPC handler {label} waits {v} ms ({w.tag}): the reply is delayed and "
                               "the client may time out.")
            elif ("dequeue element" in txt or "wait on notification" in txt) and not wired_input(w, "timeout"):
                out.append(f"CHECK gRPC handler {label} waits with no timeout ({w.tag} {w.label}): a missing "
                           "message hangs the call.")
        slow = sorted({k for k, _, _, _ in effs if k in ("DAQ", "instrument/network I/O", "file I/O")})
        if slow:
            out.append(f"INFO  gRPC handler {label} does {', '.join(slow)} before replying: keep it short or "
                       "hand the work to another loop.")
        if streaming and any(o.cls in LOOPS for o in nodes):
            if not any(w in node_text(o) for o in nodes for w in ("cancel", "stop", "complete", "abort")):
                out.append(f"CHECK gRPC streaming handler {label} loops with no cancel/stop/complete check: a "
                           "client that goes away leaves the stream running.")

    def build(self):
        protos = self.ctx.proto or []
        rpcs = []
        for pf in protos:
            for svc in pf.get("services", []):
                for r in svc["rpcs"]:
                    rpcs.append((pf, svc, r))
        calls = self._calls()
        server = {"create": [], "start": [], "stop": [], "api": []}
        clients, generated, checks = [], [], []
        for key, o, base in calls:
            stem = base.rsplit(".", 1)[0]
            if stem in ("create server",):
                server["create"].append(self._at(key, o))
            elif stem in ("start server", "start sync", "start async", "run server") or \
                    re.match(r"^run .+_server$", stem):
                server["start"].append(self._at(key, o))
            elif stem in ("stop server",):
                server["stop"].append(self._at(key, o))
            elif stem in GRPC_SERVER_API:
                server["api"].append(self._at(key, o))
            elif stem in GRPC_CLIENT_API:
                m = self.ctx.model(key)
                meth = next((v for t in o.terms if not t.source and t.wire and t.wire.src
                             for v in [const_into(m, o, t.name.lower())] if v and v.startswith('"') and "/" in v), "")
                clients.append({"call": stem, "at": self._at(key, o), "key": key, "node": o, "method": meth.strip('"')})
            else:
                g = GRPC_GENERATED.match(sub_name(o))
                if g and (g.group(1).lower() in ("rpc method ", "bind rpc ") or g.group(3)):
                    generated.append({"what": g.group(1).strip().lower() + (g.group(3) or "").lower(),
                                      "rpc_name": g.group(2), "key": key, "node": o, "at": self._at(key, o)})
        # exported generated VIs themselves (an 'RPC Method X.vi' is a handler even when nothing calls it)
        for key, rec in self.ctx.results.items():
            g = GRPC_GENERATED.match(rec.get("name", ""))
            if g and g.group(1).lower() == "rpc method ":
                generated.append({"what": "rpc method vi", "rpc_name": g.group(2), "key": key, "node": None,
                                  "at": rec.get("name", "")})
        services = []
        used = set()
        for pf, svc, r in rpcs:
            keys = _rpc_keys(pf.get("package", ""), svc["name"], r["name"])
            entry = {"service": (pf.get("package") + "." if pf.get("package") else "") + svc["name"],
                     "rpc": r["name"], "request": r["request"], "response": r["response"],
                     "kind": ("bidirectional streaming" if r["client_stream"] and r["server_stream"] else
                              "client streaming" if r["client_stream"] else
                              "server streaming" if r["server_stream"] else "unary"),
                     "request_fields": self._fields(protos, pf, r["request"]),
                     "response_fields": self._fields(protos, pf, r["response"]),
                     "handlers": [], "callers": [], "registered": []}
            method_vis = []
            streaming = r["client_stream"] or r["server_stream"]
            for i, g in enumerate(generated):
                if _rpc_match(g["rpc_name"], keys):
                    used.add(i)
                    if g["node"] is None:
                        method_vis.append(g)                  # used only when no event case is found in it
                    elif g["what"] in ("bind rpc", "rpc method"):
                        entry["registered"].append(g["at"])   # plumbing: binds the event / starts the method VI
                    else:
                        m = self.ctx.model(g["key"])
                        chain = [(s, i2) for s, i2 in m.inside(g["node"]) if s.cls in CONDITIONAL]
                        frame = chain[-1][0].frames[chain[-1][1]] if chain else m.root
                        entry["handlers"].append({"at": g["at"], "via": g["what"], "does": self._does(g["key"], g["node"]),
                                                  "_frame": (g["key"], frame.uid)})
                        if g["what"].startswith("get"):
                            self._handler_checks(g["key"], frame, f"{g['at']} ({r['name']})", streaming, checks)
            # event cases named after the RPC: in 'RPC Method X.vi' (async) or Start Sync.vi (sync)
            states = []
            for key in self.ctx.results:
                m = self.ctx.model(key)
                for s in (m.objs if m is not None else []):
                    if s.cls != "EventStructure" or not s.tag:
                        continue
                    for i, nm in enumerate(s.names):
                        low = nm.lower()
                        if re.search(r"(^|[^a-z0-9])" + re.escape(r["name"].lower()) + r"([^a-z0-9]|$)", low) \
                                and "value change" not in low and "internal" not in low:
                            at = f"{self.ctx.results[key].get('name', '')} {s.tag} event {nm}"
                            entry["handlers"].append({"at": at, "via": "event case",
                                                      "does": self.comm.case_summary(key, m, self.ctx.describer(key),
                                                                                     s.frames[i]),
                                                      "_frame": (key, s.frames[i].uid)})
                            self._handler_checks(key, s.frames[i], at, streaming, checks)
                            states.append((at, self._stub_state(key, s.frames[i])))
            self._stub_checks(states, entry["kind"], checks)
            for c in clients:
                meth = c["method"].lower().rstrip("/")
                if meth and (meth == r["name"].lower() or meth.endswith("/" + r["name"].lower())):
                    entry["callers"].append({"at": c["at"], "call": c["call"]})
            # generated client VIs (grpc-labview 1.7): '<Svc> <rpc>.vi' (unary), 'Begin <Svc> <rpc>.vi',
            # '<Svc> <rpc> Read.vi' / 'Write.vi', 'End <Svc> <rpc>.vi'
            svc_rpc = _norm(f"{svc['name']} {r['name']}")
            for key, o, base in calls:
                stem = _norm(base.rsplit(".", 1)[0])
                for pre, post, what in (("", "", "unary call"), ("begin ", "", "begin stream"),
                                        ("end ", "", "end stream"), ("", " read", "read stream"),
                                        ("", " write", "write stream")):
                    if stem == pre + svc_rpc + post:
                        entry["callers"].append({"at": self._at(key, o), "call": what})
                        clients.append({"call": what, "at": self._at(key, o), "key": key, "node": o, "method": ""})
            for g in method_vis:                          # an 'RPC Method X.vi' without a matching event case
                if not any(h["at"].startswith(g["at"] + " ") for h in entry["handlers"]):
                    m = self.ctx.model(g["key"])
                    if m is not None and m.root is not None:
                        does = "whole VI: " + self.comm.case_summary(g["key"], m, self.ctx.describer(g["key"]), m.root)
                        entry["handlers"].append({"at": g["at"], "via": g["what"], "does": does})
                        self._handler_checks(g["key"], m.root, f"{g['at']} ({r['name']})", streaming, checks)
            kept = {}                                     # one entry per frame; the event case wins
            for h in entry["handlers"]:
                f = h.pop("_frame", None) or (h["at"], h["does"])
                if f not in kept or h["via"] == "event case":
                    kept[f] = h
            entry["handlers"] = list(kept.values())
            services.append(entry)
        has_server = bool(server["create"] or server["start"] or generated)
        if rpcs and has_server:
            for e in services:
                if not e["handlers"]:
                    checks.append(f"CHECK rpc {e['service']}/{e['rpc']} is in the .proto but no VI or event case "
                                  "in the export handles it.")
        if rpcs and not has_server and not clients:
            checks.append(f"INFO  the .proto files define {len(rpcs)} RPC(s) but no grpc-labview server or client "
                          "VIs were found in the export (they may sit in vi.lib/user.lib; untick 'Skip vi.lib' "
                          "or export the server project).")
        if rpcs:
            for i, g in enumerate(generated):
                if i not in used:
                    checks.append(f"CHECK {g['at']}: generated gRPC VI for '{g['rpc_name']}' matches no RPC in "
                                  "the .proto files (renamed or removed RPC?).")
        if (server["create"] or server["start"]) and not server["stop"]:
            checks.append("CHECK a gRPC server is created/started but Stop Server is never called in the export: "
                          "the port stays open after the app stops.")
        # streams begun somewhere but never completed, cancelled or ended anywhere in the export
        if not any("cancel" in c["call"] or "complete" in c["call"] or c["call"] == "end stream" for c in clients):
            for key in dict.fromkeys(c["key"] for c in clients if "begin" in c["call"]):
                checks.append(f"CHECK {self.ctx.results[key].get('name', '')} begins a streaming gRPC call but "
                              "never completes or cancels it.")
        return {"proto_files": [{k: v for k, v in pf.items()} for pf in protos],
                "server": server, "services": services,
                "clients": [{"call": c["call"], "at": c["at"], "method": c["method"]} for c in clients],
                "generated_vis": [{"what": g["what"], "rpc_name": g["rpc_name"], "at": g["at"]} for g in generated],
                "checks": list(dict.fromkeys(checks))}

    @staticmethod
    def _fields(protos, pf, typ):
        """Fields of a message type, searched in the file's package first, then everywhere."""
        name = typ.lstrip(".")
        pkg = pf.get("package", "")
        if pkg and name.startswith(pkg + "."):
            name = name[len(pkg) + 1:]
        for p in [pf] + [x for x in protos if x is not pf]:
            msgs = p.get("messages", {})
            for cand in (name, name.split(".")[-1]):
                if cand in msgs:
                    return [f"{f['label'] + ' ' if f['label'] else ''}{f['type']} {f['name']}"
                            + (f" (oneof {f['oneof']})" if f["oneof"] else "") for f in msgs[cand]]
        if name in ("google.protobuf.Empty", "Empty"):
            return []
        return [f"({typ}: definition not found)"]


def grpc_lines(g):
    out = ["", "gRPC  (.proto services, and the grpc-labview VIs that serve or call them)"]
    if not g["proto_files"] and not g["services"] and not g["clients"] and not g["generated_vis"] \
            and not any(g["server"].values()):
        return out + ["  none found (no .proto file and no grpc-labview VIs)"]
    for pf in g["proto_files"]:
        if pf.get("error"):
            out.append(f"  .proto {pf['file']}: {pf['error']}")
            continue
        n = sum(len(s["rpcs"]) for s in pf["services"])
        out.append(f"  .proto {pf['file']}" + (f" (package {pf['package']})" if pf["package"] else "")
                   + f": {len(pf['services'])} service(s), {n} rpc(s), {len(pf['messages'])} message(s), "
                     f"{len(pf['enums'])} enum(s)")
    for e in g["services"]:
        out.append(f"  rpc {e['service']}/{e['rpc']} ({e['request']}) returns ({e['response']})  [{e['kind']}]")
        out.append(f"    request {e['request']}: {', '.join(e['request_fields']) or 'no fields'}")
        out.append(f"    response {e['response']}: {', '.join(e['response_fields']) or 'no fields'}")
        for h in e["handlers"]:
            out.append(f"    handled ({h['via']}): {h['at']}")
            if h["does"]:
                out.append(f"      does: {h['does']}")
        if not e["handlers"]:
            out.append("    handled: no handler found")
        for x in e.get("registered", [])[:2]:
            out.append(f"    registered: {x}")
        for c in e["callers"]:
            out.append(f"    called ({c['call']}): {c['at']}")
    s = g["server"]
    if any(s.values()):
        for k in ("create", "start", "stop"):
            out.append(f"  server {k}: " + (_short(s[k], 3) or "none"))
    for c in g["clients"]:
        out.append(f"  client {c['call']}{(' ' + c['method']) if c['method'] else ''}: {c['at']}")
    out += ["  " + c for c in g["checks"]]
    return out


# ------------------------------------------------------------------ primer
PRIMER = {
    "what": f"{APP} {VERSION} (built by {AUTHOR}) read a LabVIEW VI hierarchy through LabVIEW's VI Scripting "
            "and wrote this file. Each VI's block diagram is turned into text so a person or an AI can "
            "review the code without LabVIEW.",
    "how_to_read": [
        "Start with 'overview' (text, same as the first page of vi_summary.txt): call tree, per-VI counts, "
        "all WARN/CHECK findings, how every While Loop is paced, the communication map and the gRPC map.",
        "'communication' lists each queue/notifier/user event/channel: who creates it, who sends which "
        "message names from which loop, who receives, which case handles each message and what that case does.",
        "'grpc' lists the .proto services and RPCs (request/response fields) and the VIs or event cases that "
        "handle or call each RPC.",
        "'vis' holds one record per VI: name, path, props (VI settings), print (LabVIEW's Print to Text: "
        "front panel controls and types), objects (one row per block-diagram object: class, position, subVI "
        "path, constant value XML, label, object class, size, UID, owner UID, tunnel index mode, conditional), "
        "wires (each wire's terminals: position, is-source, name, UID, coerced, buffer, one-line data type), "
        "frames (case/event frame names in diagram order), typedefs and cluster_types (full cluster trees).",
        "vi_summary.txt has the same overview followed by a readable outline (LOGIC) and CHECKS for every VI."],
    "notation": {
        "#12": "tag of a node or structure inside one VI (numbered in diagram order); '#12 While Loop' etc.",
        "a -> b": "data flows from source a to destination b; 'a -> b, c' = one wire branching",
        "<-": "in structure headers, what feeds a terminal: 'stop <- \"Exit\"', 'selector <- #5 Dequeue'",
        "[pin]": "the terminal (pin) name on a node: '#7 Build Array [element]'",
        "<type>": "data type at the end of a dataflow line: <DBL>, <1D String>, <error>, "
                  "<{rate: DBL, name: String}> (cluster: element: type, '+N more' when long), "
                  "<Cfg.ctl{...}> (cluster from typedef Cfg.ctl)",
        "\"Name\"": "a front-panel control/indicator terminal, or a constant string",
        "const X": "a constant on the diagram",
        "[case \"A\"] / [event ...]": "a frame of a case / event structure; 'Default' marks the default case",
        "per element": "data enters a loop through an auto-indexing tunnel (one element per iteration)",
        "collected / concatenated": "data leaves a loop through an indexing/concatenating tunnel (an array is built)",
        "(coerced X->Y)": "LabVIEW converts the type at that input (coercion dot)",
        "SR \"x\"": "shift register",
        "Sub.vi > ...": "work done inside a subVI, charged to the caller",
        "every iteration / in some cases": "work done on every pass of a loop / only in some case frames "
                                           "(opposite cases of two structures on the same boolean count as every iteration)",
        "WARN": "likely problem", "CHECK": "worth a look", "INFO": "how it works"},
}


def primer_text():
    lines = ["READ ME FIRST", PRIMER["what"]] + ["  - " + x for x in PRIMER["how_to_read"][:1] +
                                                 PRIMER["how_to_read"][-1:]]
    lines.append("Notation:")
    lines += [f"  {k:<26} {v}" for k, v in PRIMER["notation"].items()]
    return "\n".join(lines)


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
        if p and p.lower().endswith((".vi", ".vim")) and not is_instance_path(p) and p not in out:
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


def control_trees(rec, ctl=None):
    """[(control, type tree)] for the front-panel clusters (and arrays of clusters) of a VI,
    typedef names filled in."""
    ctl = parse_controls(rec.get("print", "")) if ctl is None else ctl
    known = [(_sig(tr), tr, name) for name, tr in (rec.get("typedefs") or {}).items()]
    out = []
    for c in ctl:
        tr = fix_tree(print_tree(c), known)
        inner = tr["of"] if tr["k"] == "array" else tr
        if inner["k"] == "cluster" and not is_error_cluster(inner):
            out.append((c, tr))
    return out


def cluster_block(rec, ctl=None):
    """Header lines that expand every cluster input/output, element by element."""
    out = []
    for c, tr in control_trees(rec, ctl):
        inner = tr["of"] if tr["k"] == "array" else tr
        what = (f"{tr['dims']}D array of " if tr["k"] == "array" else "") + \
               (inner.get("typedef") or "cluster") + f" of {inner['nelts']}"
        out.append(f"  {c['name']} ({'output' if c['indicator'] else 'input'}): {what}")
        out += type_lines(inner, "    ")
    return (["Cluster contents:"] + out) if out else []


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
    out += cluster_block(rec, ctl)
    subs = sorted({ntpath.basename(x) for x in subvi_paths(rec)})
    out.append("SubVIs: " + (", ".join(subs) or "none"))
    if rec.get("typedefs"):
        out.append("Typedefs: " + ", ".join(sorted(rec["typedefs"])))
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
    out += comm_lines(ctx.comm())
    out += grpc_lines(ctx.grpc())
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
    repair_types(results)
    return results, errors, tree


def repair_types(results):
    """Second pass over all VIs: clusters still cut short, or not yet named after a typedef, are
    completed from the typedefs and complete clusters of every other VI in the export."""
    known = [(_sig(tr), tr, name) for r in results.values() for name, tr in (r.get("typedefs") or {}).items()]
    known += [(_sig(c), c, "") for r in results.values() for tr in (r.get("cluster_types") or {}).values()
              for c in _clusters(tr) if not c.get("trunc") and _sig(c)]
    for r in results.values():
        ct = r.get("cluster_types") or {}
        new = {}
        for line, tr in list(ct.items()):
            fixed = type_line(fix_tree(tr, known))
            if fixed != line:
                new[line] = fixed
        if not new:
            continue
        r["cluster_types"] = {new.get(k, k): v for k, v in ct.items()}
        for w in r.get("wires") or []:
            for t in _wire_terms(w):
                if len(t) > 6 and t[6] in new:
                    t[6] = new[t[6]]


def save(results, errors, folder, ctx=None):
    """Write vi_export.json (raw data) and vi_summary.txt (overview, then one outline per VI)."""
    ctx = ctx or Context(results, errors)
    os.makedirs(folder, exist_ok=True)
    try:
        ov = overview(ctx)
    except Exception:
        ov = f"OVERVIEW FAILED:\n{traceback.format_exc()}"
    with open(os.path.join(folder, "vi_export.json"), "w", encoding="utf-8") as f:
        json.dump({"readme": PRIMER, "app": f"{APP} {VERSION}", "roots": ctx.roots, "overview": ov,
                   "communication": ctx.comm(), "grpc": ctx.grpc(), "vis": list(results.values()),
                   "errors": errors}, f)
    with open(os.path.join(folder, "vi_summary.txt"), "w", encoding="utf-8") as f:
        f.write(primer_text() + "\n\n" + "=" * 70 + "\n\n")
        f.write(ov + "\n\n" + "=" * 70 + "\n\n")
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


def tree_entries(results, ctx):
    """Call-tree entries (like walk()'s) for results loaded from a vi_export.json."""
    called = {ctx.key_of(p) for r in results.values() for p in subvi_paths(r)} - {None}
    roots = [k for k in (ctx.key_of(r) for r in ctx.roots) if k and k not in called] or \
        [k for k in results if k not in called] or list(results)[:1]
    tree, seen = [], set()
    stack = [(None, k) for k in reversed(roots)]
    while stack:
        parent, k = stack.pop()
        repeat = k in seen
        tree.append({"parent": parent, "path": results[k].get("path", ""), "key": k, "repeat": repeat})
        if repeat:
            continue
        seen.add(k)
        me = len(tree) - 1
        for p in reversed(subvi_paths(results[k])):
            c = ctx.key_of(p)
            if c and c != k:
                stack.append((me, c))
    return tree


THEMES = {      # blueprint (dark, default) and drawing paper
    "dark": {"bg": "#0D2742", "panel": "#0A2036", "side": "#0B2239", "text": "#E8F1FA", "muted": "#A9BFD6",
             "line": "#3A6286", "inner": "#2B4D6E", "ink": "#8EC3EA", "box": "#10304F", "accent": "#5FD0F2",
             "accent_fg": "#0D2742", "amber": "#F2B544", "head": "#081A2D", "head_fg": "#E8F1FA",
             "warn": "#F2B544", "check": "#F2B544", "info": "#8EC3EA", "tag": "#5FD0F2", "str": "#B9E0A5",
             "type": "#7F9CB8", "frame": "#8EC3EA", "sel": "#183F66", "hit": "#6B5A12"},
    "paper": {"bg": "#F3EFE4", "panel": "#FBF8F1", "side": "#EDE7D8", "text": "#1B2838", "muted": "#56657A",
              "line": "#8A9BB0", "inner": "#B9C3CF", "ink": "#1F4E79", "box": "#FFFFFF", "accent": "#1F6FB2",
              "accent_fg": "#FFFFFF", "amber": "#B8741A", "head": "#E6E0D0", "head_fg": "#1B2838",
              "warn": "#B8741A", "check": "#B8741A", "info": "#1F4E79", "tag": "#1F6FB2", "str": "#3D6B2A",
              "type": "#6B7A8C", "frame": "#1F4E79", "sel": "#DCE8F4", "hit": "#F5DC8A"},
}
SIDEBAR = [("PROJECT", [("home", "Home"), ("run", "Run an export")]),
           ("UNDERSTAND", [("map", "System map"), ("loops", "Loops"), ("comm", "Messages and queues"),
                           ("explorer", "All VIs"), ("grpc", "gRPC")]),
           ("REVIEW", [("checks", "Checks"), ("docs", "Export documentation")])]


def load_fonts():
    """IBM Plex (bundled, OFL) for this process only; returns (sans, condensed, mono) family names."""
    fams = ("IBM Plex Sans", "IBM Plex Sans Condensed", "IBM Plex Mono")
    if sys.platform == "win32":
        try:
            import ctypes
            for d in (app_dir(), getattr(sys, "_MEIPASS", "")):
                fd = os.path.join(d, "vendor", "fonts")
                if d and os.path.isdir(fd):
                    for f in os.listdir(fd):
                        if f.lower().endswith(".ttf"):
                            ctypes.windll.gdi32.AddFontResourceExW(os.path.join(fd, f), 0x10, 0)   # FR_PRIVATE
                    break
        except Exception:
            pass
    return fams


HIGHLIGHT = [("warn", r"^\s*WARN\b.*$"), ("check", r"^\s*CHECK\b.*$"), ("info", r"^\s*INFO\b.*$"),
             ("head", r"^(VI: .*|[A-Z][A-Z ]{3,}[A-Z](  .*)?|READ ME FIRST)$"), ("frame", r"\[(case|event|frame)[^\]]*\]"),
             ("tag", r"#\d+"), ("str", r'"[^"\n]*"'), ("type", r"<[^<>\n]+>\s*$")]


def gui():
    import tkinter as tk
    import webbrowser
    from tkinter import filedialog, messagebox, ttk
    FAM = load_fonts()

    class Pages(tk.Frame):
        """Stacked pages chosen from the sidebar (replaces a notebook's tabs)."""

        def __init__(self, master, on_change):
            super().__init__(master)
            self.frames, self.current, self.on_change = {}, "", on_change

        def add(self, frame, key):
            frame.place(in_=self, x=0, y=0, relwidth=1, relheight=1)
            self.frames[key] = frame

        def select(self, key):
            if key in self.frames:
                self.frames[key].tkraise()
                self.current = key
                self.on_change(key)

    class App(tk.Tk):
        def __init__(self):
            super().__init__()
            self.dpi = max(1.0, self.winfo_fpixels("1i") / 96.0)     # pixel sizes below scale with Windows' setting
            px = lambda v: int(round(v * self.dpi))
            self.px = px
            self.title(f"{APP}  -  {CREDIT}")
            self.geometry(f"{min(self.px(1360), self.winfo_screenwidth() - 40)}x"
                          f"{min(self.px(860), self.winfo_screenheight() - self.px(90))}")
            self.minsize(1000, 600)
            self.cfg = load_cfg()
            self.q = queue.Queue()
            self.results, self.errors, self.entries, self.ctx, self.ov = {}, {}, [], None, ""
            self.json_path, self.docs_path, self.running, self.pending_page = "", "", False, ""
            saved = self.cfg.get("helpers", "")
            self.helpers = tk.StringVar(value=find_helpers(saved if saved and os.path.exists(saved) else ""))
            self.target = tk.StringVar(value=self.cfg.get("target", ""))
            self.proto = tk.StringVar(value=self.cfg.get("proto", ""))
            self.outdir = tk.StringVar(value=self.cfg.get("outdir", os.path.join(os.path.expanduser("~"), "VI_Exporter_output")))
            self.skip_lib = tk.BooleanVar(value=self.cfg.get("skip_lib", True))
            self.auto_docs = tk.BooleanVar(value=self.cfg.get("auto_docs", True))
            self.font_size = tk.IntVar(value=self.cfg.get("font_size", 11))
            self.theme = {"light": "paper"}.get(self.cfg.get("theme", "dark"), self.cfg.get("theme", "dark"))
            if self.theme not in THEMES:
                self.theme = "dark"
            import tkinter.font as tkfont
            have = set(tkfont.families(self))
            self.f_sans = FAM[0] if FAM[0] in have else "Segoe UI"
            self.f_cond = next((f for f in (FAM[1], FAM[1] + " SemiBol", FAM[1] + " SemiBold", FAM[1] + " Medium")
                                if f in have), "Segoe UI Semibold")      # GDI names each weight as its own family
            self.f_mono = FAM[2] if FAM[2] in have else "Consolas"
            self.last_run = self.cfg.get("last_run", "")
            self.status = tk.StringVar(value="Pick a target VI or folder and press Run, or open an existing export.")
            self.style = ttk.Style(self)
            self.style.theme_use("clam")
            self._build()
            self._apply_theme()
            self.font_size.trace_add("write", lambda *_: self._apply_font())
            self.protocol("WM_DELETE_WINDOW", self._close)
            self.after(100, self._poll)

        # ---------------- layout
        def _build(self):
            self._menu()
            self.top = tk.Frame(self, height=self.px(48))
            self.top.pack(fill="x")
            self.top.pack_propagate(False)
            self.mark = tk.Canvas(self.top, width=self.px(26), height=self.px(26), highlightthickness=0)
            self.mark.pack(side="left", padx=(16, 10))
            self.word = tk.Label(self.top, text="V I   E X P O R T E R")
            self.word.pack(side="left")
            self.menu_btns = []
            for name in ("File", "Run", "View", "Help"):
                b = tk.Label(self.top, text=name, padx=10, cursor="hand2")
                b.pack(side="left", padx=(18 if name == "File" else 0, 0))
                b.bind("<Button-1>", lambda e, n=name, w=b: self.menus[n].tk_popup(w.winfo_rootx(), w.winfo_rooty() + w.winfo_height()))
                self.menu_btns.append(b)
            self.theme_btn = tk.Label(self.top, text="dark / paper", padx=10, pady=3, cursor="hand2")
            self.theme_btn.pack(side="right", padx=16)
            self.theme_btn.bind("<Button-1>", lambda e: self._toggle_theme())
            self.path_lbl = tk.Label(self.top, textvariable=self.target)
            self.path_lbl.pack(side="right", padx=8)
            self.top_line = tk.Frame(self, height=1)
            self.top_line.pack(fill="x")
            bar = tk.Frame(self)
            bar.pack(fill="x", side="bottom")
            self.statusbar = bar
            self.status_lbl = tk.Label(bar, textvariable=self.status, anchor="w", padx=12, pady=4)
            self.status_lbl.pack(side="left", fill="x", expand=True)
            self.prog = ttk.Progressbar(bar, mode="indeterminate", length=180)
            self.prog.pack(side="right", padx=10)
            body = tk.Frame(self)
            body.pack(fill="both", expand=True)
            self.body = body
            self.side = tk.Frame(body, width=self.px(232))
            self.side.pack(side="left", fill="y")
            self.side.pack_propagate(False)
            self.side_line = tk.Frame(body, width=1)
            self.side_line.pack(side="left", fill="y")
            self.nb = Pages(body, self._page_changed)
            self.nb.pack(side="left", fill="both", expand=True, padx=18, pady=14)
            self.nav = {}
            self.nav_heads = []
            for grp, items in SIDEBAR:
                h = tk.Label(self.side, text=" ".join(grp), anchor="w", padx=16)
                h.pack(fill="x", pady=(16, 4))
                self.nav_heads.append(h)
                for key, text in items:
                    w = tk.Label(self.side, text=text, anchor="w", padx=16, pady=4, cursor="hand2")
                    w.pack(fill="x")
                    w.bind("<Button-1>", lambda e, k=key: self.nb.select(k))
                    self.nav[key] = w
            self.tblock = tk.Frame(self.side)
            self.stamp_lbl = tk.Label(self.side, borderwidth=0)
            self.stamp_lbl.pack(side="bottom", pady=(6, 0))
            self.tblock.pack(side="bottom", fill="x", padx=10, pady=12)
            self.tb_cells = []
            for i, (lab_, val) in enumerate((("BUILT BY", AUTHOR), ("REV", VERSION.rsplit(".", 1)[0]),
                                             ("SHEET", "1 / 9"), ("DATE", __import__("datetime").date.today().isoformat()))):
                cell = tk.Frame(self.tblock, highlightthickness=1)
                cell.grid(row=i // 2, column=i % 2, sticky="nsew")
                l1 = tk.Label(cell, text=lab_, anchor="w", padx=6)
                l1.pack(fill="x")
                l2 = tk.Label(cell, text=val, anchor="w", padx=6)
                l2.pack(fill="x", pady=(0, 3))
                self.tb_cells.append((cell, l1, l2))
            self.tblock.columnconfigure(0, weight=1)
            self.tblock.columnconfigure(1, weight=1)
            self._page_home()
            self._tab_run()
            self._page_map()
            self._page_loops()
            self.comm_text = self._text_tab("comm", "Messages and queues")
            self._tab_explorer()
            self.grpc_text = self._text_tab("grpc", "gRPC")
            self._tab_checks()
            self._tab_docs()
            self.nb.select("home")

        def _page_changed(self, key):
            c = THEMES[self.theme]
            for k, w in self.nav.items():
                on = k == key
                w.configure(background=c["ink"] if on else c["side"], foreground=c["bg"] if on else c["text"])
            keys = [k for _, items in SIDEBAR for k, _ in items]
            if key in keys:
                self.tb_cells[2][2].configure(text=f"{keys.index(key) + 1} / {len(keys)}")

        def _img(self, name):
            """A bundled PNG from assets/ (kept so Tk does not drop it), or None."""
            cache = self.__dict__.setdefault("_imgs", {})
            if name not in cache:
                p = resource(os.path.join("assets", name))
                try:
                    cache[name] = tk.PhotoImage(file=p) if p else None
                except tk.TclError:
                    cache[name] = None
            return cache[name]

        def _draw_mark(self):
            c = THEMES[self.theme]
            m = self.mark
            m.delete("all")
            m.configure(background=c["head"])
            icon = self._img(f"icon_{24 if self.dpi < 1.2 else 32 if self.dpi < 1.6 else 48}.png")
            if icon:
                m.create_image(self.px(13), self.px(13), image=icon)
            stamp = self._img(f"stamp_{self.theme}_{64 if self.dpi < 1.6 else 128}.png")
            if stamp:
                self.stamp_lbl.configure(image=stamp, background=c["side"])

        def _panel(self, parent, title):
            """A bordered drawing panel with a small mono heading; returns its inner frame."""
            outer = tk.Frame(parent)
            tk.Label(outer, text=" ".join(title.upper()), anchor="w", font=(self.f_mono, 8)).pack(fill="x", pady=(10, 4))
            box = tk.Frame(outer, highlightthickness=1, padx=12, pady=10)
            box.pack(fill="both", expand=True)
            return outer, box

        def _page_home(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "home")
            self.home_title = tk.Label(tab, text="No project yet", anchor="w", font=(self.f_cond, 24, "bold"))
            tk.Label(tab, text="S H E E T   1   ·   P R O J E C T   H O M E", anchor="w", font=(self.f_mono, 8)).pack(fill="x")
            self.home_title.pack(fill="x")
            self.home_sub = tk.Label(tab, text="Run an export, or open an existing one (File > Open export).",
                                     anchor="w", font=(self.f_mono, 10))
            self.home_sub.pack(fill="x", pady=(0, 10))
            figs = tk.Frame(tab, highlightthickness=1)
            figs.pack(fill="x")
            self.figs = []
            for i in range(4):
                f = tk.Frame(figs, padx=16, pady=8)
                f.grid(row=0, column=i, sticky="nsew")
                figs.columnconfigure(i, weight=1)
                v = tk.Label(f, text="–", anchor="w", font=(self.f_cond, 24, "bold"))
                v.pack(fill="x")
                t = tk.Label(f, text="", anchor="w", font=(self.f_mono, 8))
                t.pack(fill="x")
                self.figs.append((f, v, t))
            cols = tk.Frame(tab)
            cols.pack(fill="both", expand=True)
            left = tk.Frame(cols)
            left.pack(side="left", fill="both", expand=True, padx=(0, 16))
            right = tk.Frame(cols, width=self.px(430))
            right.pack(side="right", fill="y")
            o, self.five_box = self._panel(left, "How it works, in five lines")
            o.pack(fill="x")
            self.five = tk.Label(self.five_box, text="", anchor="nw", justify="left", font=(self.f_sans, 11))
            self.five.pack(fill="x")
            o, wbox = self._panel(left, "Worth a look")
            o.pack(fill="x")
            self.worth = tk.Label(wbox, text="", anchor="nw", justify="left", font=(self.f_sans, 10))
            self.worth.pack(fill="x")
            row = tk.Frame(left)
            row.pack(fill="x", pady=12)
            ttk.Button(row, text="Open the system map  →", style="Accent.TButton",
                       command=lambda: self._open_docs("map")).pack(side="left")
            ttk.Button(row, text="Export documentation", command=self._build_docs).pack(side="left", padx=8)
            o, nb = self._panel(right, "New export")
            o.pack(fill="x")
            nb.columnconfigure(0, weight=1)
            for r, (label, var, cmd) in enumerate((("Top VI or folder", self.target, self._pick_vi),
                                                   (".proto (optional)", self.proto, self._pick_proto),
                                                   ("Save to", self.outdir, self._pick_out))):
                tk.Label(nb, text=label.upper(), anchor="w", font=(self.f_mono, 8)).grid(row=2 * r, column=0, sticky="w", pady=(6, 0))
                ttk.Entry(nb, textvariable=var).grid(row=2 * r + 1, column=0, sticky="ew")
                ttk.Button(nb, text="…", width=3, command=cmd).grid(row=2 * r + 1, column=1, padx=(4, 0))
            ttk.Checkbutton(nb, text="Skip NI library VIs", variable=self.skip_lib, style="Card.TCheckbutton").grid(row=6, column=0, sticky="w", pady=(10, 0))
            ttk.Checkbutton(nb, text="Build docs after export", variable=self.auto_docs,
                            style="Card.TCheckbutton").grid(row=7, column=0, sticky="w")
            self.run_btn2 = ttk.Button(nb, text="R U N   E X P O R T", style="Amber.TButton", command=self._run)
            self.run_btn2.grid(row=8, column=0, columnspan=2, sticky="ew", pady=(12, 4))
            self.last_lbl = tk.Label(nb, text=self.last_run or "No run yet.", anchor="w", font=(self.f_mono, 8))
            self.last_lbl.grid(row=9, column=0, columnspan=2, sticky="w")
            self.panels = [self.five_box, wbox, nb]

        def _page_map(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "map")
            tk.Label(tab, text="S H E E T   2   ·   S Y S T E M   M A P   ·   L E V E L   1", anchor="w", font=(self.f_mono, 8)).pack(fill="x")
            tk.Label(tab, text="What runs, and how the parts talk", anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x")
            row = tk.Frame(tab)
            row.pack(fill="x", pady=8)
            ttk.Button(row, text="Open the drawing  →", style="Accent.TButton", command=lambda: self._open_docs("map")).pack(side="left")
            tk.Label(row, text="  Click a loop to open its sheet. Drag to move the drawing.",
                     font=(self.f_sans, 10)).pack(side="left")
            box = tk.Frame(tab, highlightthickness=1)
            box.pack(fill="both", expand=True)
            self.map_box = box
            self.map_cv = tk.Canvas(box, highlightthickness=0, borderwidth=0)
            sy = ttk.Scrollbar(box, orient="vertical", command=self.map_cv.yview)
            sx = ttk.Scrollbar(box, orient="horizontal", command=self.map_cv.xview)
            self.map_cv.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
            sx.pack(side="bottom", fill="x")
            sy.pack(side="right", fill="y")
            self.map_cv.pack(side="left", fill="both", expand=True)
            self.map_cv.bind("<ButtonPress-1>", lambda e: self.map_cv.scan_mark(e.x, e.y))
            self.map_cv.bind("<B1-Motion>", lambda e: self.map_cv.scan_dragto(e.x, e.y, gain=1))
            self.map_code = ""

        def _draw_map(self):
            """The system map on a canvas: same layout as the docs' static drawing (vi_docs)."""
            import vi_docs
            c, cv = THEMES[self.theme], self.map_cv
            cv.delete("all")
            cv.configure(background=c["panel"])
            self.map_box.configure(background=c["panel"], highlightbackground=c["line"])
            if not self.map_code:
                cv.create_text(20, 20, anchor="nw", text="Run an export, or open one, to draw the map.",
                               fill=c["muted"], font=(self.f_sans, 11))
                return
            direction, nodes, edges, links = vi_docs.parse_flowchart(self.map_code)
            pos, (W, H), back = vi_docs.layout_flowchart(direction, nodes, edges, cw=7.2, lh=17)
            tb = direction in ("TB", "TD")
            mono = (self.f_mono, 9)
            lane = 0
            for a, b, lbl, dashed in edges:
                pts = vi_docs._edge_path(pos[a], pos[b], tb, (a, b) in back or a == b, lane, W, H)
                if len(pts) == 4 and (pts[1][0] >= W - 31 - lane * 14 if tb else pts[1][1] >= H - 31 - lane * 14):
                    lane += 1
                cv.create_line(*[v for pt in pts for v in pt], fill=c["ink"], width=1.3, arrow="last",
                               dash=(5, 4) if dashed else ())
                if lbl:
                    (x1, y1), (x2, y2) = pts[1], pts[2]
                    t = cv.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=lbl[:40], fill=c["text"], font=mono)
                    r = cv.create_rectangle(cv.bbox(t), fill=c["panel"], outline="")
                    cv.tag_lower(r, t)
            for n, d in nodes.items():
                x, y, w, h = pos[n]
                tag = f"n_{n}"
                ext = d["cls"] == "ext" or d["shape"] == "ext"
                kw = dict(outline=c["ink"], width=1.5, fill="" if ext else c["box"], dash=(6, 4) if ext else (), tags=tag)
                cv.create_rectangle(x, y, x + w, y + h, **kw)
                for i, t in enumerate(d["lines"]):
                    ty = y + h / 2 - (len(d["lines"]) - 1) * 8.5 + i * 17
                    cv.create_text(x + w / 2, ty, text=t, fill=c["text"], tags=tag,
                                   font=(self.f_mono, 9, "bold") if i == 0 and len(d["lines"]) > 1 else mono)
                href = links.get(n, "")
                if href.startswith("#"):
                    cv.tag_bind(tag, "<Button-1>", lambda e, h_=href[1:]: self._open_docs(h_))
                    cv.tag_bind(tag, "<Enter>", lambda e: cv.configure(cursor="hand2"))
                    cv.tag_bind(tag, "<Leave>", lambda e: cv.configure(cursor=""))
            cv.configure(scrollregion=(0, 0, W, H))

        def _page_loops(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "loops")
            tk.Label(tab, text="L E V E L   2   ·   L O O P S", anchor="w", font=(self.f_mono, 8)).pack(fill="x")
            tk.Label(tab, text="Loops running in parallel", anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x")
            tk.Label(tab, text="Double-click a loop to open its sheet: the messages it handles and what each one does.",
                     anchor="w", font=(self.f_sans, 10)).pack(fill="x", pady=(0, 8))
            cols = ("name", "where", "pace", "does")
            self.loop_tv = ttk.Treeview(tab, columns=cols, show="headings", selectmode="browse")
            for col, w, h in (("name", 190, "LOOP"), ("where", 190, "VI · LOOP"), ("pace", 260, "PACED BY"), ("does", 600, "WHAT IT DOES")):
                self.loop_tv.heading(col, text=h)
                self.loop_tv.column(col, width=w, stretch=col == "does", anchor="w")
            self.loop_tv.pack(fill="both", expand=True)
            self.loop_tv.bind("<Double-1>", lambda e: self.loop_tv.focus() and self._open_docs(self.loop_tv.focus()))

        def _menu(self):
            m = tk.Menu(self)
            f = tk.Menu(m, tearoff=False)
            f.add_command(label="Open export (vi_export.json)...", command=self._open_json, accelerator="Ctrl+O")
            f.add_command(label="Save JSON + text...", command=self._save, accelerator="Ctrl+S")
            f.add_separator()
            f.add_command(label="Exit", command=self._close)
            m.add_cascade(label="File", menu=f)
            v = tk.Menu(m, tearoff=False)
            v.add_command(label="Dark / paper theme", command=self._toggle_theme)
            v.add_command(label="Larger text", command=lambda: self.font_size.set(self.font_size.get() + 1))
            v.add_command(label="Smaller text", command=lambda: self.font_size.set(max(8, self.font_size.get() - 1)))
            m.add_cascade(label="View", menu=v)
            d = tk.Menu(m, tearoff=False)
            d.add_command(label="Build documentation", command=self._build_docs, accelerator="F7")
            d.add_command(label="Open documentation in browser", command=lambda: self._open_docs(""))
            d.add_command(label="Open Markdown (docs.md)", command=self._open_md)
            m.add_cascade(label="Documentation", menu=d)
            h = tk.Menu(m, tearoff=False)
            h.add_command(label="About", command=self._about)
            m.add_cascade(label="Help", menu=h)
            r = tk.Menu(self, tearoff=False)
            r.add_command(label="Run export", command=self._run, accelerator="F5")
            r.add_command(label="Open existing export...", command=self._open_json, accelerator="Ctrl+O")
            self.menus = {"File": f, "Run": r, "View": v, "Help": h}
            self.bind("<Control-o>", lambda e: self._open_json())
            self.bind("<Control-s>", lambda e: self._save())
            self.bind("<F5>", lambda e: self._run())
            self.bind("<F7>", lambda e: self._build_docs())

        def _field(self, parent, r, label, var, buttons, combo=None):
            ttk.Label(parent, text=label, style="Card.TLabel").grid(row=r, column=0, sticky="w", pady=5, padx=(0, 10))
            if combo is not None:
                w = ttk.Combobox(parent, textvariable=var, values=combo)
            else:
                w = ttk.Entry(parent, textvariable=var)
            w.grid(row=r, column=1, sticky="ew", padx=4)
            for i, (txt, cmd) in enumerate(buttons):
                ttk.Button(parent, text=txt, command=cmd).grid(row=r, column=2 + i, padx=2)
            return w

        def _tab_run(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "run")
            tk.Label(tab, text="Run an export", anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x", pady=(0, 6))
            card = ttk.Frame(tab, style="Card.TFrame", padding=16)
            card.pack(fill="x")
            card.columnconfigure(1, weight=1)
            ttk.Label(card, text="Export settings", style="CardHead.TLabel").grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
            self.target_box = self._field(card, 1, "Target VI or folder", self.target,
                                          [("VI...", self._pick_vi), ("Folder...", self._pick_folder)],
                                          combo=self.cfg.get("recent", []))
            self._field(card, 2, ".proto (optional)", self.proto, [("File...", self._pick_proto), ("Folder...", self._pick_proto_dir)])
            self._field(card, 3, "Output folder", self.outdir, [("Browse...", self._pick_out)])
            self._field(card, 4, "LabVIEW helper VIs", self.helpers, [("Browse...", self._pick_helpers)])
            opts = ttk.Frame(card, style="Card.TFrame")
            opts.grid(row=5, column=0, columnspan=4, sticky="w", pady=(8, 0))
            ttk.Checkbutton(opts, text="Skip vi.lib, user.lib and instr.lib", variable=self.skip_lib,
                            style="Card.TCheckbutton").pack(side="left")
            ttk.Checkbutton(opts, text="Save and build documentation after the run", variable=self.auto_docs,
                            style="Card.TCheckbutton").pack(side="left", padx=18)
            btns = ttk.Frame(tab)
            btns.pack(fill="x", pady=12)
            self.run_btn = ttk.Button(btns, text="Run export  (F5)", style="Accent.TButton", command=self._run)
            self.run_btn.pack(side="left")
            ttk.Button(btns, text="Open existing export...", command=self._open_json).pack(side="left", padx=8)
            ttk.Label(tab, text="Progress", style="Muted.TLabel").pack(anchor="w")
            self.log = tk.Text(tab, height=14, relief="flat", wrap="none", padx=10, pady=8, state="disabled")
            self.log.pack(fill="both", expand=True, pady=(4, 0))

        def _tab_explorer(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "explorer")
            pw = ttk.PanedWindow(tab, orient="horizontal")
            pw.pack(fill="both", expand=True)
            left = ttk.Frame(pw)
            self.filter = tk.StringVar()
            fe = ttk.Entry(left, textvariable=self.filter)
            fe.pack(fill="x", pady=(0, 6))
            fe.insert(0, "")
            self.filter.trace_add("write", lambda *_: self._fill_tree())
            self.tree = ttk.Treeview(left, show="tree", selectmode="browse")
            sb = ttk.Scrollbar(left, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=sb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            self.tree.bind("<<TreeviewSelect>>", self._show)
            pw.add(left, weight=1)
            right = ttk.Frame(pw)
            find = ttk.Frame(right)
            find.pack(fill="x", pady=(0, 6))
            ttk.Label(find, text="Find").pack(side="left")
            self.find = tk.StringVar()
            fe2 = ttk.Entry(find, textvariable=self.find, width=34)
            fe2.pack(side="left", padx=6)
            fe2.bind("<Return>", lambda e: self._find_next())
            ttk.Button(find, text="Next", command=self._find_next).pack(side="left")
            ttk.Button(find, text="Copy page", command=self._copy).pack(side="right")
            ttk.Spinbox(find, from_=8, to=28, width=4, textvariable=self.font_size).pack(side="right", padx=6)
            ttk.Label(find, text="Text size").pack(side="right")
            self.text = self._textbox(right)
            pw.add(right, weight=4)

        def _textbox(self, parent):
            box = ttk.Frame(parent)
            box.pack(fill="both", expand=True)
            t = tk.Text(box, wrap="none", padx=14, pady=10, relief="flat", state="disabled", undo=False)
            sy = ttk.Scrollbar(box, orient="vertical", command=t.yview)
            sx = ttk.Scrollbar(box, orient="horizontal", command=t.xview)
            t.configure(yscrollcommand=sy.set, xscrollcommand=sx.set)
            sx.pack(side="bottom", fill="x")
            sy.pack(side="right", fill="y")
            t.pack(side="left", fill="both", expand=True)
            self.__dict__.setdefault("texts", []).append(t)
            return t

        def _text_tab(self, key, name):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, key)
            tk.Label(tab, text=name, anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x", pady=(0, 6))
            return self._textbox(tab)

        def _tab_checks(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "checks")
            tk.Label(tab, text="Checks", anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x", pady=(0, 6))
            bar = ttk.Frame(tab)
            bar.pack(fill="x", pady=(0, 6))
            self.sev = {s: tk.BooleanVar(value=s != "INFO") for s in ("WARN", "CHECK", "INFO")}
            for s, v in self.sev.items():
                ttk.Checkbutton(bar, text=s, variable=v, command=self._fill_checks).pack(side="left", padx=(0, 10))
            ttk.Label(bar, text="VI").pack(side="left", padx=(12, 4))
            self.chk_vi = ttk.Combobox(bar, values=["All VIs"], state="readonly", width=34)
            self.chk_vi.set("All VIs")
            self.chk_vi.pack(side="left")
            self.chk_vi.bind("<<ComboboxSelected>>", lambda e: self._fill_checks())
            ttk.Label(bar, text="Contains").pack(side="left", padx=(12, 4))
            self.chk_q = tk.StringVar()
            ttk.Entry(bar, textvariable=self.chk_q, width=28).pack(side="left")
            self.chk_q.trace_add("write", lambda *_: self._fill_checks())
            self.chk_count = ttk.Label(bar, style="Muted.TLabel")
            self.chk_count.pack(side="right")
            cols = ("sev", "vi", "text")
            self.chk = ttk.Treeview(tab, columns=cols, show="headings", selectmode="browse")
            for c, w, h in (("sev", 70, "Severity"), ("vi", 230, "Where"), ("text", 900, "Finding")):
                self.chk.heading(c, text=h)
                self.chk.column(c, width=w, stretch=c == "text", anchor="w")
            sb = ttk.Scrollbar(tab, orient="vertical", command=self.chk.yview)
            self.chk.configure(yscrollcommand=sb.set)
            self.chk_detail = tk.Text(tab, height=5, wrap="word", relief="flat", padx=10, pady=6, state="disabled")
            self.chk_detail.pack(side="bottom", fill="x", pady=(6, 0))
            self.texts_extra = [self.chk_detail]
            sb.pack(side="right", fill="y")
            self.chk.pack(fill="both", expand=True)
            self.chk.bind("<<TreeviewSelect>>", self._check_detail)
            self.chk.bind("<Double-1>", self._check_jump)
            self.all_checks = []

        def _tab_docs(self):
            tab = tk.Frame(self.nb)
            self.nb.add(tab, "docs")
            tk.Label(tab, text="Export documentation", anchor="w", font=(self.f_cond, 22, "bold")).pack(fill="x", pady=(0, 6))
            card = ttk.Frame(tab, style="Card.TFrame", padding=16)
            card.pack(fill="x")
            ttk.Label(card, text="Design notes for people who need to understand the code", style="CardHead.TLabel").pack(anchor="w")
            ttk.Label(card, style="Card.TLabel", wraplength=1000, justify="left", text=(
                "Start at the project home, open the system map, click a loop to see the messages it handles, and "
                "click a message to see its logic. Every VI also has a reference page, and every issue has a "
                "suggested fix. It is an offline web page in a blueprint style (dark, or paper for printing), "
                "and a Markdown copy (docs.md) is written too.")).pack(anchor="w", pady=(6, 10))
            row = ttk.Frame(card, style="Card.TFrame")
            row.pack(anchor="w")
            ttk.Button(row, text="Build documentation  (F7)", style="Accent.TButton", command=self._build_docs).pack(side="left")
            ttk.Button(row, text="Open in browser", command=lambda: self._open_docs("")).pack(side="left", padx=6)
            ttk.Button(row, text="Open Markdown", command=self._open_md).pack(side="left")
            ttk.Button(row, text="Open folder", command=self._open_docs_folder).pack(side="left", padx=6)
            self.docs_status = ttk.Label(card, style="Muted.TLabel", text="Not built yet.")
            self.docs_status.pack(anchor="w", pady=(10, 0))
            ttk.Label(tab, text="Pages (double-click to open)", style="Muted.TLabel").pack(anchor="w", pady=(14, 4))
            self.pages = ttk.Treeview(tab, show="tree", selectmode="browse")
            self.pages.pack(fill="both", expand=True)
            self.pages.bind("<Double-1>", lambda e: self._open_docs(self.pages.focus()))

        # ---------------- theme
        def _apply_theme(self):
            c = THEMES[self.theme]
            s = self.style
            sans, mono = (self.f_sans, 10), (self.f_mono, 9)
            s.configure(".", background=c["bg"], foreground=c["text"], fieldbackground=c["panel"], bordercolor=c["line"],
                        lightcolor=c["bg"], darkcolor=c["bg"], troughcolor=c["panel"], font=sans, focuscolor=c["accent"])
            s.configure("TFrame", background=c["bg"])
            s.configure("Card.TFrame", background=c["panel"], relief="solid", borderwidth=1)
            for name, bg in (("TLabel", c["bg"]), ("Card.TLabel", c["panel"])):
                s.configure(name, background=bg, foreground=c["text"])
            s.configure("CardHead.TLabel", background=c["panel"], foreground=c["text"], font=(self.f_cond, 13, "bold"))
            s.configure("Muted.TLabel", background=c["bg"], foreground=c["muted"], font=mono)
            for name, bg in (("TCheckbutton", c["bg"]), ("Card.TCheckbutton", c["panel"])):
                s.configure(name, background=bg, foreground=c["text"], indicatorbackground=c["panel"], indicatorforeground=c["ink"])
                s.map(name, background=[("active", bg)])
            s.configure("TButton", background=c["bg"], foreground=c["text"], padding=(10, 4), borderwidth=1, relief="solid",
                        bordercolor=c["line"], font=mono)
            s.map("TButton", background=[("active", c["sel"])], bordercolor=[("active", c["accent"])])
            s.configure("Accent.TButton", background=c["box"], foreground=c["text"], bordercolor=c["ink"], font=(self.f_mono, 9, "bold"))
            s.map("Accent.TButton", background=[("active", c["sel"])])
            s.configure("Amber.TButton", background=c["amber"], foreground="#0D2742" if self.theme == "dark" else "#FFFFFF",
                        bordercolor=c["amber"], font=(self.f_mono, 10, "bold"), padding=(10, 8))
            s.map("Amber.TButton", background=[("active", c["amber"]), ("disabled", c["line"])])
            s.configure("Treeview", background=c["panel"], fieldbackground=c["panel"], foreground=c["text"], rowheight=self.px(26),
                        borderwidth=0, font=sans)
            s.map("Treeview", background=[("selected", c["sel"])], foreground=[("selected", c["text"])])
            s.configure("Treeview.Heading", background=c["bg"], foreground=c["muted"], font=(self.f_mono, 8), relief="flat")
            s.configure("TEntry", fieldbackground=c["panel"], foreground=c["text"], insertcolor=c["text"], bordercolor=c["line"])
            s.configure("TCombobox", fieldbackground=c["panel"], foreground=c["text"], arrowcolor=c["ink"])
            s.configure("TSpinbox", fieldbackground=c["panel"], foreground=c["text"], arrowcolor=c["ink"])
            s.configure("TScrollbar", background=c["panel"], troughcolor=c["bg"], arrowcolor=c["ink"], bordercolor=c["inner"])
            s.configure("TProgressbar", background=c["ink"], troughcolor=c["panel"])
            s.configure("TPanedwindow", background=c["bg"])
            self.option_add("*TCombobox*Listbox.background", c["panel"])
            self.option_add("*TCombobox*Listbox.foreground", c["text"])

            def paint(w):
                """Plain tk widgets take the page colours (labels, frames) unless they are special."""
                for ch in w.winfo_children():
                    if isinstance(ch, (tk.Frame, tk.Label)) and ch not in skip:
                        ch.configure(background=c["bg"])
                        if isinstance(ch, tk.Label):
                            ch.configure(foreground=c["text"])
                    paint(ch)
            skip = set()
            paint(self.body)
            self.body.configure(background=c["bg"])
            self.nb.configure(background=c["bg"])
            self.configure(background=c["bg"])
            for w in (self.top, self.word, self.path_lbl, self.theme_btn, *self.menu_btns):
                w.configure(background=c["head"])
            self.word.configure(foreground=c["head_fg"], font=(self.f_cond, 13, "bold"))
            self.path_lbl.configure(foreground=c["muted"], font=(self.f_mono, 9))
            self.theme_btn.configure(foreground=c["text"], font=mono, highlightthickness=1, highlightbackground=c["line"])
            for b in self.menu_btns:
                b.configure(foreground=c["text"], font=(self.f_sans, 10))
            self.top_line.configure(background=c["line"])
            self.side_line.configure(background=c["line"])
            self.statusbar.configure(background=c["head"])
            self.status_lbl.configure(background=c["head"], foreground=c["muted"], font=mono)
            self._draw_mark()
            self.side.configure(background=c["side"])
            for h in self.nav_heads:
                h.configure(background=c["side"], foreground=c["muted"], font=(self.f_mono, 8))
            for w in self.nav.values():
                w.configure(font=(self.f_sans, 10))
            self.tblock.configure(background=c["side"])
            for cell, l1, l2 in self.tb_cells:
                cell.configure(background=c["side"], highlightbackground=c["line"], highlightcolor=c["line"])
                l1.configure(background=c["side"], foreground=c["muted"], font=(self.f_mono, 7))
                l2.configure(background=c["side"], foreground=c["text"], font=(self.f_mono, 9))
            for p in self.panels:
                p.configure(background=c["panel"], highlightbackground=c["line"], highlightcolor=c["line"])
                for ch in p.winfo_children():
                    if isinstance(ch, tk.Label):
                        ch.configure(background=c["panel"], foreground=c["text"] if ch not in (self.last_lbl,) else c["muted"])
            for f, v, t in self.figs:
                f.master.configure(background=c["panel"], highlightbackground=c["line"])
                f.configure(background=c["panel"])
                v.configure(background=c["panel"], foreground=c["text"])
                t.configure(background=c["panel"], foreground=c["muted"])
            self.figs[3][1].configure(foreground=c["amber"])
            for t in self.texts + self.texts_extra + [self.log]:
                t.configure(background=c["panel"], foreground=c["text"], insertbackground=c["text"],
                            selectbackground=c["sel"], highlightthickness=1, highlightbackground=c["line"],
                            highlightcolor=c["line"])
                for tag in ("warn", "check", "info", "tag", "str", "type", "frame"):
                    t.tag_configure(tag, foreground=c[tag])
                t.tag_configure("hit", background=c["hit"])
            for sv in ("warn", "check", "info"):
                self.chk.tag_configure(sv, foreground=c[sv])
            self._apply_font()
            self._page_changed(self.nb.current)
            self._draw_map()

        def _toggle_theme(self):
            self.theme = "paper" if self.theme == "dark" else "dark"
            self._apply_theme()

        def _apply_font(self):
            try:
                size = max(8, min(int(self.font_size.get()), 40))
            except (tk.TclError, ValueError):
                return
            for t in self.texts + [self.log]:
                t.configure(font=(self.f_mono, size))
                t.tag_configure("head", font=(self.f_mono, size, "bold"), foreground=THEMES[self.theme]["accent"])
            self.chk_detail.configure(font=(self.f_sans, 10))

        # ---------------- text helpers
        def _set_text(self, t, s):
            t.configure(state="normal")
            t.delete("1.0", "end")
            t.insert("1.0", s)
            if len(s) < 600000:                       # colour the outline (skipped for huge pages)
                for i, line in enumerate(s.split("\n"), 1):
                    for tag, pat in HIGHLIGHT:
                        for m in re.finditer(pat, line):
                            t.tag_add(tag, f"{i}.{m.start()}", f"{i}.{m.end()}")
            t.configure(state="disabled")

        def _logline(self, s):
            self.log.configure(state="normal")
            self.log.insert("end", s + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")

        def _find_next(self):
            q = self.find.get()
            t = self.text
            t.tag_remove("hit", "1.0", "end")
            if not q:
                return
            start = t.index("insert")
            idx = t.search(q, start + "+1c", nocase=True, stopindex="end") or t.search(q, "1.0", nocase=True)
            if not idx:
                self.status.set(f'"{q}" not found.')
                return
            end = f"{idx}+{len(q)}c"
            t.tag_add("hit", idx, end)
            t.mark_set("insert", idx)
            t.see(idx)

        # ---------------- pickers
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

        def _pick_proto(self):
            p = filedialog.askopenfilename(title="Select a .proto file (gRPC)",
                                           filetypes=[("Protocol Buffers", "*.proto"), ("All files", "*.*")])
            if p:
                self.proto.set(os.path.normpath(p))

        def _pick_proto_dir(self):
            p = filedialog.askdirectory(title="Select a folder of .proto files")
            if p:
                self.proto.set(os.path.normpath(p))

        def _pick_out(self):
            p = filedialog.askdirectory(title="Folder for vi_export.json, vi_summary.txt and the documentation")
            if p:
                self.outdir.set(os.path.normpath(p))

        def _remember(self):
            recent = [self.target.get()] + [r for r in self.cfg.get("recent", []) if r != self.target.get()]
            self.cfg.update(helpers=self.helpers.get(), target=self.target.get(), proto=self.proto.get(),
                            outdir=self.outdir.get(), skip_lib=self.skip_lib.get(), auto_docs=self.auto_docs.get(),
                            font_size=self.font_size.get(), theme=self.theme, last_run=self.last_run,
                            recent=[r for r in recent if r][:10])
            save_cfg(self.cfg)
            self.target_box.configure(values=self.cfg["recent"])

        # ---------------- run
        def _run(self):
            if self.running:
                return
            hd = find_helpers(self.helpers.get().strip())
            tgt = self.target.get().strip()
            if not hd:
                messagebox.showerror(APP, "LabVIEW helper VIs not found.\n\nKeep VD_Objects.vi and "
                                     "VD_Wires.vi next to this app:\n" + app_dir() + "\n\nor pick their folder.")
                return
            self.helpers.set(hd)
            if not os.path.exists(tgt):
                messagebox.showerror(APP, "Target VI or folder not found.")
                return
            roots = find_vis(tgt) if os.path.isdir(tgt) else [tgt]
            mine = {os.path.normcase(os.path.abspath(os.path.join(hd, h))) for h in HELPERS}
            roots = [r for r in roots if os.path.normcase(os.path.abspath(r)) not in mine]
            if not roots:
                messagebox.showinfo(APP, "No VIs found there.")
                return
            pr = self.proto.get().strip()
            if pr and not os.path.exists(pr):
                messagebox.showerror(APP, ".proto file or folder not found (leave it empty to search near the VI).")
                return
            self._remember()
            self.running = True
            self.run_btn.configure(state="disabled")
            self.run_btn2.configure(state="disabled")
            self.prog.start(12)
            self.status.set("Starting LabVIEW...")
            self._logline(f"Export of {tgt}")
            self.t0 = __import__("time").time()
            threading.Thread(target=self._worker, args=(hd, roots, self.skip_lib.get(), pr), daemon=True).start()

        def _worker(self, hd, roots, skip, pr=""):
            try:
                try:
                    lv = LabVIEW(hd)
                except RuntimeError as e:       # our own clear message, no traceback
                    self.q.put(("fail", str(e)))
                    return
                results, errors, tree = walk(lv, roots, skip,
                                             lambda p, n: self.q.put(("progress", f"VI {n}: {os.path.basename(p)}")))
                self.q.put(("progress", f"checks across {len(results)} VIs"))
                ctx = Context(results, errors, roots, tree, load_protos(find_protos(pr, roots)))
                try:
                    ov = overview(ctx)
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
                        self._logline(val)
                    elif kind_ == "done":
                        self._finish(*val)
                    elif kind_ == "docs":
                        self._docs_done(val)
                    elif kind_ == "fail":
                        self._stop()
                        self.status.set("Failed - see the message.")
                        self._logline(val)
                        messagebox.showerror(APP, val[-1500:])
            except queue.Empty:
                pass
            self.after(100, self._poll)

        def _stop(self):
            self.running = False
            self.prog.stop()
            self.run_btn.configure(state="normal")
            self.run_btn2.configure(state="normal")

        def _finish(self, results, errors, entries, ctx, ov, json_path=""):
            self._stop()
            self.results, self.errors, self.entries, self.ctx, self.ov = results, errors, entries, ctx, ov
            self.json_path = json_path
            self._fill_tree()
            self._set_text(self.comm_text, "\n".join(comm_lines(ctx.comm())[1:]))
            self._set_text(self.grpc_text, "\n".join(grpc_lines(ctx.grpc())[1:]))
            self._collect_checks()
            self._fill_checks()
            msg = f"{len(results)} VIs read, {len(errors)} errors."
            if not json_path and getattr(self, "t0", None):
                self.last_run = f"Last run took {int(__import__('time').time() - self.t0)} s · {len(errors)} errors"
                self.last_lbl.configure(text=self.last_run)
            self._fill_home()
            self._logline("Done: " + msg)
            self.status.set("Done: " + msg)
            self.nb.select("home")
            if not json_path and self.auto_docs.get() and self.outdir.get().strip():
                folder = self.outdir.get().strip()
                try:
                    save(results, errors, folder, ctx)
                    self.json_path = os.path.join(folder, "vi_export.json")
                    self._logline(f"Saved vi_export.json and vi_summary.txt to {folder}")
                    self._build_docs()
                except Exception as e:
                    self._logline(f"Save failed: {e}")

        def _fill_home(self):
            """Home figures, five lines, worth a look, the map text and the loop list (from the doc generator)."""
            try:
                import vi_docs
                doc = vi_docs.Doc({"communication": self.ctx.comm(), "grpc": self.ctx.grpc(), "app": f"{APP} {VERSION}"},
                                  self.ctx)
                sh = vi_docs.Sheets(doc)
            except Exception as e:
                self.five.configure(text=f"Summary not available: {e}")
                return
            root = doc.name[doc.roots[0]] if doc.roots else "?"
            self.home_title.configure(text=os.path.splitext(root)[0])
            self.home_sub.configure(text=f"{root} and {len(doc.keys) - 1} subVIs")
            sev = Counter(c[:5].strip() for _, c in doc.all_checks())
            chans = [c for c in doc.comm if not c["name"].startswith(("?", "("))]
            msgs = len({m for c in chans for s in c["senders"] for m in s["messages"]})
            vals = [(len(doc.keys), "VIS"), (len(sh.loops), "LOOPS IN PARALLEL"), (f"{msgs} · {len(chans)}", "MESSAGES · QUEUES"),
                    (sev.get("WARN", 0) + sev.get("CHECK", 0), f"TO LOOK AT · {sev.get('WARN', 0)} WARNINGS")]
            for (f, v, t), (n, label) in zip(self.figs, vals):
                v.configure(text=str(n))
                t.configure(text=label)
            self.figs[3][1].configure(foreground=THEMES[self.theme]["amber"])
            self.five.configure(text="\n".join(f"{i}.  {x}" for i, x in enumerate(sh.five_lines(), 1)) or "No parallel loops found.")
            worth = vi_docs.top_issues(doc, 5)
            self.worth.configure(text="\n".join(f"{c[:5].strip()}   {c[5:].strip()[:150]}" for _, c in worth) or "Nothing flagged.",
                                 wraplength=self.px(760))
            self.map_code = sh.map_chart()
            self._draw_map()
            self.loop_tv.delete(*self.loop_tv.get_children())
            for x in sh.loops:
                self.loop_tv.insert("", "end", iid=x["sheet"], values=(x["name"], f"{x['vi']} {x['tag']}", x["paced"], x["line"]))
            self.nav["checks"].configure(text=f"Checks   ({sev.get('WARN', 0) + sev.get('CHECK', 0)})")

        # ---------------- explorer
        def _fill_tree(self):
            self.tree.delete(*self.tree.get_children())
            if not self.results and not self.errors:
                return
            q = self.filter.get().strip().lower()
            self.tree.insert("", "end", iid="ov", text="Overview (all VIs)")
            if q:                                    # flat list of matches
                for i, e in enumerate(self.entries):
                    name = os.path.basename(e["path"])
                    if q in name.lower() and not e["repeat"]:
                        self.tree.insert("", "end", iid=str(i), text=name)
                return
            for i, e in enumerate(self.entries):
                name = os.path.basename(e["path"])
                if e["repeat"]:
                    name += "  (again)"
                elif e["key"] in self.errors:
                    name += "  ERROR"
                parent = "" if e["parent"] is None else str(e["parent"])
                self.tree.insert(parent, "end", iid=str(i), text=name, open=e["parent"] is None)
            self.tree.selection_set("ov")

        def _show(self, _=None):
            sel = self.tree.selection()
            if not sel:
                return
            if sel[0] == "ov":
                self._set_text(self.text, self.ov)
                return
            e = self.entries[int(sel[0])]
            if e["key"] in self.results:
                try:
                    self._set_text(self.text, summarize(self.results[e["key"]], self.ctx))
                except Exception:
                    self._set_text(self.text, traceback.format_exc())
            elif e["key"] in self.errors:
                self._set_text(self.text, f"{e['path']}\n\nERROR: {self.errors[e['key']]}")

        def _select_vi(self, key):
            for i, e in enumerate(self.entries):
                if e["key"] == key and not e["repeat"]:
                    self.filter.set("")
                    self.nb.select("explorer")
                    self.tree.see(str(i))
                    self.tree.selection_set(str(i))
                    return

        # ---------------- checks
        def _collect_checks(self):
            rows = []
            for key, rec in self.results.items():
                try:
                    for c in vi_checks(rec, self.ctx):
                        rows.append((c[:5].strip(), rec.get("name", ""), c[5:].strip(), key))
                except Exception:
                    pass
            for c in self.ctx.comm():
                for x in c.get("checks", []):
                    rows.append((x[:5].strip(), f"{c['kind']} {c['name']}", x[5:].strip(), None))
            for x in self.ctx.grpc().get("checks", []):
                rows.append((x[:5].strip(), "gRPC", x[5:].strip(), None))
            self.all_checks = rows
            self.chk_vi.configure(values=["All VIs"] + sorted({r[1] for r in rows}))

        def _fill_checks(self):
            self.chk.delete(*self.chk.get_children())
            q = self.chk_q.get().strip().lower()
            vi = self.chk_vi.get()
            n = Counter()
            for i, (sev, where, text, _) in enumerate(self.all_checks):
                if not self.sev.get(sev, tk.BooleanVar(value=True)).get():
                    continue
                if vi != "All VIs" and where != vi:
                    continue
                if q and q not in text.lower() and q not in where.lower():
                    continue
                n[sev] += 1
                self.chk.insert("", "end", iid=str(i), values=(sev, where, text), tags=(sev.lower(),))
            self.chk_count.configure(text="   ".join(f"{k}: {v}" for k, v in sorted(n.items())) or "nothing shown")

        def _check_detail(self, _=None):
            sel = self.chk.selection()
            if not sel:
                return
            sev, where, text, _ = self.all_checks[int(sel[0])]
            fix = ""
            try:
                import vi_docs
                fix = vi_docs.fix_for(text)
            except Exception:
                pass
            self.chk_detail.configure(state="normal")
            self.chk_detail.delete("1.0", "end")
            self.chk_detail.insert("1.0", f"{sev}  {where}\n{text}" + (f"\n\nSuggested fix: {fix}" if fix else ""))
            self.chk_detail.configure(state="disabled")

        def _check_jump(self, _=None):
            sel = self.chk.selection()
            if sel and self.all_checks[int(sel[0])][3]:
                self._select_vi(self.all_checks[int(sel[0])][3])

        # ---------------- open / save
        def _open_json(self):
            p = filedialog.askopenfilename(title="Open a VI Exporter export",
                                           filetypes=[("VI Exporter export", "vi_export.json"), ("JSON", "*.json")])
            if not p:
                return
            try:
                import vi_docs
                data, ctx = vi_docs.load(p)
            except Exception as e:
                messagebox.showerror(APP, f"Could not read {p}:\n{e}")
                return
            results = ctx.results
            ctx.tree = tree_entries(results, ctx)
            try:
                ov = overview(ctx)
            except Exception:
                ov = data.get("overview", "")
            self._logline(f"Opened {p}")
            self._finish(results, ctx.errors, ctx.tree, ctx, ov, json_path=p)

        def _save(self):
            if not self.results and not self.errors:
                messagebox.showinfo(APP, "Run an export or open one first.")
                return
            folder = filedialog.askdirectory(title="Save vi_export.json and vi_summary.txt to")
            if folder:
                save(self.results, self.errors, folder, self.ctx)
                self.json_path = os.path.join(folder, "vi_export.json")
                self.status.set(f"Saved to {folder}")

        def _copy(self):
            self.clipboard_clear()
            self.clipboard_append(self.text.get("1.0", "end-1c"))
            self.status.set("Page copied.")

        # ---------------- documentation
        def _build_docs(self):
            if not self.results:
                messagebox.showinfo(APP, "Run an export or open one first.")
                return
            if not self.json_path:
                folder = self.outdir.get().strip() or filedialog.askdirectory(title="Save the export to")
                if not folder:
                    return
                save(self.results, self.errors, folder, self.ctx)
                self.json_path = os.path.join(folder, "vi_export.json")
            out = os.path.join(os.path.dirname(self.json_path), "docs")
            self.status.set("Building documentation...")
            self.docs_status.configure(text="Building...")
            self.prog.start(12)

            def work():
                try:
                    import vi_docs
                    self.q.put(("docs", vi_docs.generate(self.json_path, out)))
                except Exception:
                    self.q.put(("fail", traceback.format_exc()))
            threading.Thread(target=work, daemon=True).start()

        def _docs_done(self, path):
            self.prog.stop()
            self.docs_path = path
            self.docs_status.configure(text=f"Built: {path}")
            self.status.set("Documentation built.")
            self._logline(f"Documentation: {path}")
            self.pages.delete(*self.pages.get_children())
            for iid, name in (("overview", "Overview"), ("architecture", "Architecture"), ("flows", "Flows"),
                              ("grpc", "gRPC"), ("issues", "Issues")):
                self.pages.insert("", "end", iid=iid, text=name)
            self.pages.insert("", "end", iid="vis", text="VIs", open=True)
            for i, k in enumerate(self.results):
                self.pages.insert("vis", "end", iid=f"vi-{i + 1}", text=self.results[k].get("name", ""))
            self.nb.select("docs")
            if self.pending_page:
                self._open_docs(self.pending_page)
                self.pending_page = ""

        def _open_docs(self, page):
            if not self.docs_path or not os.path.isfile(self.docs_path):
                if not self.results:
                    messagebox.showinfo(APP, "Run an export or open one first.")
                    return
                self.pending_page = page or "home"
                self._build_docs()
                return
            if page == "vis":
                return
            target = self.docs_path
            if page:                                   # Windows drops '#page' from file links: go via a stub
                target = os.path.join(os.path.dirname(self.docs_path), "_open.html")
                with open(target, "w", encoding="utf-8") as f:
                    f.write(f'<!DOCTYPE html><meta charset="utf-8"><script>location.replace("index.html#{page}")</script>')
            webbrowser.open("file:///" + target.replace("\\", "/"))

        def _open_md(self):
            md = os.path.join(os.path.dirname(self.docs_path), "docs.md") if self.docs_path else ""
            if md and os.path.isfile(md):
                os.startfile(md) if sys.platform == "win32" else webbrowser.open(md)
            else:
                messagebox.showinfo(APP, "Build the documentation first.")

        def _open_docs_folder(self):
            if self.docs_path:
                d = os.path.dirname(self.docs_path)
                os.startfile(d) if sys.platform == "win32" else webbrowser.open(d)
            else:
                messagebox.showinfo(APP, "Build the documentation first.")

        def _about(self):
            c = THEMES[self.theme]
            w = tk.Toplevel(self, background=c["panel"], padx=28, pady=22)
            w.title(f"About {APP}")
            w.resizable(False, False)
            w.transient(self)
            stamp = self._img(f"stamp_{self.theme}_{128 if self.dpi < 1.6 else 256}.png")
            if stamp:
                tk.Label(w, image=stamp, background=c["panel"]).pack()
            for text, font, fg in ((APP.upper(), (self.f_cond, 18, "bold"), c["text"]),
                                   (f"{CREDIT}  |  v{VERSION}", (self.f_mono, 10), c["ink"]),
                                   ("Reads LabVIEW VI hierarchies through VI Scripting and turns them into readable "
                                    "outlines, checks, a communication map, a gRPC map and design notes.", (self.f_sans, 10), c["text"]),
                                   ("Diagrams: Mermaid (MIT). Fonts: IBM Plex (OFL). Both bundled for offline use.",
                                    (self.f_mono, 8), c["muted"])):
                tk.Label(w, text=text, font=font, foreground=fg, background=c["panel"], wraplength=380,
                         justify="center").pack(pady=(8, 0))
            ttk.Button(w, text="Close", command=w.destroy).pack(pady=(16, 0))
            w.grab_set()

        def _close(self):
            self._remember()
            self.destroy()

    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(2)          # per-monitor: sharp text and icons at 125/150 %
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MadG.VIExporter")   # own taskbar icon
        except Exception:
            pass
    app = App()
    ico = resource(os.path.join("assets", "icon.ico"))
    try:
        if ico:
            app.iconbitmap(default=ico)
        big = [app._img(f"icon_{n}.png") for n in (256, 64, 48, 40, 32, 24, 20, 16)]   # Windows picks per DPI
        if all(big):
            app.iconphoto(True, *big)
    except tk.TclError:
        pass
    app.mainloop()


def headless(target, out, proto="", docs=False):
    hd = find_helpers()
    if not hd:
        sys.exit(f"LabVIEW helper VIs (VD_Objects.vi, VD_Wires.vi) not found in {app_dir()}")
    roots = find_vis(target) if os.path.isdir(target) else [target]
    mine = {os.path.normcase(os.path.abspath(os.path.join(hd, h))) for h in HELPERS}
    roots = [r for r in roots if os.path.normcase(os.path.abspath(r)) not in mine]
    lv = LabVIEW(hd)
    results, errors, tree = walk(lv, roots, True, lambda p, n: print(f"VI {n}: {p}", flush=True))
    protos = find_protos(proto, roots)
    for p in protos:
        print(f".proto: {p}", flush=True)
    ctx = Context(results, errors, roots, tree, load_protos(protos))
    print("\n" + overview(ctx))
    for rec in results.values():
        print("\n" + summarize(rec, ctx))
    for p, e in errors.items():
        print(f"ERROR {p}: {e}")
    if out:
        save(results, errors, out, ctx)
        print(f"\nSaved to {out}")
        if docs:
            import vi_docs
            print("Documentation:", vi_docs.generate(os.path.join(out, "vi_export.json"), os.path.join(out, "docs")))


def main():
    if len(sys.argv) > 1:
        import argparse
        ap = argparse.ArgumentParser(prog="VI_Exporter", description=f"{APP} {VERSION} - {CREDIT}")
        ap.add_argument("target", help="top-level VI or a folder of VIs")
        ap.add_argument("out", nargs="?", default="", help="folder for vi_export.json and vi_summary.txt")
        ap.add_argument("--proto", default="", help=".proto file or folder (default: search near the VI)")
        ap.add_argument("--docs", action="store_true", help="also build the documentation (needs an output folder)")
        a = ap.parse_args()
        if a.proto and not os.path.exists(a.proto):
            sys.exit(f".proto file or folder not found: {a.proto}")
        if a.docs and not a.out:
            sys.exit("--docs needs an output folder")
        headless(a.target, a.out, a.proto, a.docs)
        return
    try:
        gui()
    except Exception:
        with open(CRASH_LOG, "w", encoding="utf-8") as f:
            f.write(traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
