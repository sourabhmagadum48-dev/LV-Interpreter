#!/usr/bin/env python3
"""
VI Exporter documentation generator  -  Built by Mad G

Reads a vi_export.json written by VI Exporter (no LabVIEW needed) and writes documentation a
person can read to understand the code:
  - overview (what the application does, top VI, call tree, size, check summary)
  - architecture (design patterns, parallel loops and their roles, communication diagram,
    module diagram)
  - flows (message/state flow per message handler, startup -> run -> shutdown, gRPC requests)
  - one page per VI (purpose, interface, cluster contents, logic block diagram, loops, checks,
    full outline)
  - issues (every WARN/CHECK with an explanation and a suggested fix)

Output: an interactive offline HTML site (index.html + mermaid.min.js; sidebar, search,
collapsible sections, zoom/pan diagrams, light/dark theme) and a Markdown version (docs.md).
Diagrams are Mermaid (MIT licence, bundled in vendor/, no internet needed).

  python vi_docs.py <vi_export.json> <output folder>
"""
import base64
import html
import json
import ntpath
import os
import re
import shutil
import sys
from collections import Counter, defaultdict

import VI_Exporter as V

MERMAID = "mermaid.min.js"
MAX_GRAPH_NODES = 90            # bigger call graphs are cut to their first levels
MAX_FRAMES = 14                 # frames drawn per case/event structure
MAX_DEPTH = 4                   # structure nesting drawn in a logic diagram


# ---------------------------------------------------------------- loading
def load(json_path):
    """vi_export.json -> (data, Context). The Context rebuilds every model from the raw records."""
    with open(json_path, encoding="utf-8") as f:
        data = json.load(f)
    results = {os.path.normcase(r.get("path", r.get("name", str(i)))): r for i, r in enumerate(data.get("vis") or [])}
    proto = (data.get("grpc") or {}).get("proto_files") or []
    ctx = V.Context(results, data.get("errors") or {}, data.get("roots") or [], None, proto)
    return data, ctx


def mermaid_js():
    """Path of the bundled mermaid.min.js (next to this file, the exe, or inside the exe)."""
    for d in (os.path.dirname(os.path.abspath(__file__)), V.app_dir(), getattr(sys, "_MEIPASS", "")):
        p = os.path.join(d, "vendor", MERMAID)
        if d and os.path.isfile(p):
            return p
    return ""


# ---------------------------------------------------------------- helpers
def esc(s):
    return html.escape(str(s or ""), quote=True)


def lab(s, n=60):
    """Text for a Mermaid label (inside double quotes)."""
    s = " ".join(str(s or "").split())
    if len(s) > n:
        s = s[:n - 1] + "…"
    return s.replace("&", "&amp;").replace('"', "#quot;").replace("<", "&lt;").replace(">", "&gt;")


def nid(*parts):
    return "n" + re.sub(r"\W", "_", "_".join(str(p) for p in parts))[:60]


def first_sentence(text, n=240):
    t = " ".join(str(text or "").split())
    m = re.match(r"(.+?[.!?])(\s|$)", t)
    t = m.group(1) if m else t
    return t if len(t) <= n else t[:n - 1] + "…"


class Doc:
    """Everything the writers need, computed once from the Context."""

    def __init__(self, data, ctx):
        self.data, self.ctx = data, ctx
        self.keys = list(ctx.results)
        self.rec = ctx.results
        self.name = {k: r.get("name", "") for k, r in self.rec.items()}
        self.page = {k: f"vi-{i + 1}" for i, k in enumerate(self.keys)}
        self.comm = data.get("communication") if data.get("communication") is not None else ctx.comm()
        self.grpc = data.get("grpc") or ctx.grpc()
        self.calls, self.callers = defaultdict(list), defaultdict(list)
        for k in self.keys:
            for p in V.subvi_paths(self.rec[k]):
                c = ctx.key_of(p)
                if c and c != k and c not in self.calls[k]:
                    self.calls[k].append(c)
                    self.callers[c].append(k)
        roots = [ctx.key_of(r) for r in ctx.roots]
        self.roots = [k for k in roots if k and not self.callers[k]] or \
            [k for k in self.keys if not self.callers[k]] or self.keys[:1]
        self.checks = {}
        for k in self.keys:
            try:
                self.checks[k] = V.vi_checks(self.rec[k], ctx)
            except Exception as e:
                self.checks[k] = [f"CHECK checks failed: {e}"]
        self.loops = self._loops()
        self.patterns = self._patterns()

    # ---- facts
    def model(self, k):
        return self.ctx.model(k)

    def link(self, k, text=None):
        return f'<a href="#{self.page[k]}">{esc(text or self.name[k])}</a>'

    def _loops(self):
        """[{key, vi, tag, kind, loop, pace, rate, work, some, role}] for every While/Timed loop."""
        out = []
        for k in self.keys:
            m, d = self.model(k), self.ctx.describer(k)
            if m is None:
                continue
            for lp in [o for o in m.objs if o.tag and o.cls in ("WhileLoop", "TimedLoop") and not m.disabled(o)]:
                try:
                    rep = V.loop_report(m, d, lp, self.ctx)
                except Exception:
                    continue
                if lp.cls == "WhileLoop" and "stop <- const True" in d.header(lp):
                    continue                                     # functional global: runs once
                out.append({"key": k, "vi": self.name[k], "tag": lp.tag, "loop": f"{lp.tag} {V.kind(lp)}",
                            "pace": rep["pace"], "rate": rep["rate"], "work": rep["work"], "some": rep["some"],
                            "ms": rep["ms"], "block": [d.node(w, tag=False) for w in rep["blocking"]][:1],
                            "role": self._role(m, lp, rep)})
        return out

    def _role(self, m, lp, rep):
        inner = m.descendants(lp)
        events = [o for o in inner if o.cls == "EventStructure"]
        if events:
            names = " ".join(n.lower() for e in events for n in e.names)
            if "grpc ue" in names:
                return "gRPC request handler"
            if any(w in names for w in ("value change", "mouse", "key ", "panel close")):
                return "user-interface / event handler"
            return "event handler (user events)"
        blocking = " ".join(V.node_text(o) for o in rep["blocking"])
        if any(w in blocking for w in ("dequeue", "notification")):
            if any(o.cls == "CaseStructure" and not V.error_case(o) for o in inner):
                return "message handler (consumer)"
            return "consumer"
        if "DAQ" in rep["work"] or "instrument/network I/O" in rep["work"]:
            return "acquisition"
        if "file I/O" in rep["work"]:
            return "logging"
        return "worker / polling loop" if rep["pace"] == "timed" else "worker"

    def _patterns(self):
        """[(pattern, evidence)] found in the hierarchy."""
        out = []
        for c in self.comm:
            if c["kind"] == "queue" and c["handlers"] and c["senders"]:
                h = c["handlers"][0]
                out.append(("Queued Message Handler (QMH)",
                            f"queue {c['name']}: {len(c['senders'])} send point(s), handled by {h['structure']} "
                            f"with {len(h['cases'])} message cases"))
            elif c["kind"] in ("queue", "notifier") and c["senders"] and c["receivers"]:
                s = {f"{x['vi']} {x['loop'].split(' [')[0]}" for x in c["senders"]}
                r = {f"{x['vi']} {x['loop'].split(' [')[0]}" for x in c["receivers"]}
                if s != r:
                    out.append(("Producer / consumer", f"{c['kind']} {c['name']}: {', '.join(sorted(s))} -> "
                                                       f"{', '.join(sorted(r))}"))
            if c["kind"] == "user event" and c["senders"] and not c["name"].startswith(("?", "(")):
                out.append(("User events", f"{c['name']}: fired from {c['senders'][0]['vi']}"))
            if c["kind"] == "actor message":
                out.append(("Actor Framework messages", f"{len(c['senders'])} message send(s)"))
        for lp in self.loops:
            if lp["role"].startswith("user-interface"):
                out.append(("Event-driven UI", f"{lp['vi']} {lp['loop']} handles front-panel/user events"))
        for k in self.keys:
            m = self.model(k)
            if m is None:
                continue
            d = self.ctx.describer(k)
            for lp in [o for o in m.objs if o.tag and o.cls == "WhileLoop"]:
                hdr = d.header(lp)
                if "stop <- const True" in hdr and "uninitialized" in hdr:
                    out.append(("Functional global variable (FGV)", f"{self.name[k]}: data kept in uninitialized "
                                                                    "shift registers of a run-once loop"))
                elif re.search(r'SR "[^"]*" <Enum', hdr) and any(
                        o.cls == "CaseStructure" for f in lp.frames for o in f.kids):
                    out.append(("State machine", f"{self.name[k]} {lp.tag} While Loop: enum shift register "
                                                 "drives a case structure"))
        g = self.grpc or {}
        if g.get("services") and (g.get("server", {}).get("start") or g.get("generated_vis")):
            out.append(("gRPC server (grpc-labview)", f"{len(g['services'])} RPC(s) served"))
        if g.get("clients"):
            out.append(("gRPC client (grpc-labview)", f"{len(g['clients'])} client call(s)"))
        grouped = defaultdict(list)                       # one row per pattern
        for p, e in out:
            if e not in grouped[p]:
                grouped[p].append(e)
        return [(p, V._short(es, 6).replace(", ", "; ") if len(es) > 1 else es[0]) for p, es in grouped.items()]

    def all_checks(self):
        for k in self.keys:
            for c in self.checks.get(k, []):
                yield k, c
        for c in self.comm:
            for x in c.get("checks", []):
                yield None, x
        for x in (self.grpc or {}).get("checks", []):
            yield None, x

    def summary(self):
        """What the application does, as bullet sentences."""
        out = []
        for k in self.roots[:3]:
            r = self.rec[k]
            desc = first_sentence((r.get("props") or {}).get("Description"))
            out.append(f"Top-level VI {self.name[k]}" + (f": {desc}" if desc else "."))
            ctl = V.parse_controls(r.get("print", ""))
            ins = [c["name"] for c in ctl if not c["indicator"]]
            outs = [c["name"] for c in ctl if c["indicator"]]
            if ins or outs:
                out.append(f"Its front panel has {len(ins)} control(s) ({V._short(ins, 6)}) and {len(outs)} "
                           f"indicator(s) ({V._short(outs, 6)}).")
        work = Counter()
        for k in self.keys:
            for kind_, _, _ in self.ctx.vi_effects(k):
                work[kind_] += 1
        hw = [w for w in ("DAQ", "instrument/network I/O", "file I/O", "dialog") if work.get(w)]
        if hw:
            out.append("It does " + ", ".join(hw) + " work (found by node names inside the VIs).")
        for c in self.comm:
            for h in c.get("handlers", []):
                names = [m for cs in h["cases"] for m in cs["messages"] if m.lower() != "default"]
                if names:
                    out.append(f"{h['structure']} handles {len(names)} messages: {V._short(names, 12)}.")
        g = self.grpc or {}
        if g.get("services"):
            svcs = sorted({e["service"] for e in g["services"]})
            out.append(f"It serves gRPC ({', '.join(svcs)}): " + V._short([e["rpc"] for e in g["services"]], 10) + ".")
        lp = [f"{x['vi']} {x['loop']} ({x['role']})" for x in self.loops]
        if lp:
            out.append(f"{len(lp)} While Loop(s) run in parallel: {V._short(lp, 6)}.")
        return out


# ---------------------------------------------------------------- diagrams (Mermaid text)
def call_graph(doc):
    """flowchart of who calls whom (exported VIs), cut to the first levels when big."""
    lines, seen, edges, level = ["flowchart LR"], set(), [], {}
    todo = [(k, 0) for k in doc.roots]
    while todo:
        k, lv = todo.pop(0)
        if k in level:
            continue
        level[k] = lv
        if len(level) >= MAX_GRAPH_NODES:
            break
        for c in doc.calls[k]:
            edges.append((k, c))
            todo.append((c, lv + 1))
    for k in level:
        lines.append(f'  {nid(doc.page[k])}["{lab(doc.name[k])}"]')
        lines.append(f'  click {nid(doc.page[k])} href "#{doc.page[k]}"')
    for a, b in edges:
        if a in level and b in level and (a, b) not in seen:
            seen.add((a, b))
            lines.append(f"  {nid(doc.page[a])} --> {nid(doc.page[b])}")
    for k in doc.roots:
        lines.append(f"  style {nid(doc.page[k])} stroke-width:3px")
    cut = len(level) < len(doc.keys)
    return "\n".join(lines), cut


def module_graph(doc):
    """Folders of VIs as modules, with call counts between them."""
    folders = {k: ntpath.dirname(doc.rec[k].get("path", "")) for k in doc.keys}
    try:
        common = os.path.commonpath(list(folders.values())) if len(set(folders.values())) > 1 else ""
    except ValueError:                                    # VIs on different drives, or a VI without a path
        common = ""
    short = {k: (f[len(common):].strip("\\/") or ntpath.basename(f) or "(top)") for k, f in folders.items()}
    count, groups = Counter(), defaultdict(list)
    for k in doc.keys:
        groups[short[k]].append(k)
        for c in doc.calls[k]:
            if short[c] != short[k]:
                count[(short[k], short[c])] += 1
    lines = ["flowchart LR"]
    for g, ks in sorted(groups.items()):
        lines.append(f'  {nid("m", g)}["{lab(g)}<br/>{len(ks)} VI(s)"]')
    for (a, b), n in count.most_common(60):
        lines.append(f'  {nid("m", a)} -->|"{n} call(s)"| {nid("m", b)}')
    return "\n".join(lines), len(groups)


def loop_id(vi, loop):
    return nid("L", vi, loop.split(" [")[0])


def comm_graph(doc):
    """Loops as nodes (grouped by VI), communication channels as labelled edges."""
    nodes, edges = {}, Counter()
    loops = {(x["vi"], x["loop"]): x for x in doc.loops}
    for c in doc.comm:
        if c["name"].startswith(("?", "(")):
            continue
        snd = {(s["vi"], s["loop"].split(" [")[0]) for s in c["senders"]}
        rcv = {(r["vi"], r["loop"].split(" [")[0]) for r in c["receivers"]}
        msgs = sorted({m for s in c["senders"] for m in s["messages"] if m and not m.startswith("(")})
        for n in snd | rcv:
            nodes[n] = True
        for a in snd:
            for b in rcv:
                if a != b or len(snd) == 1:
                    label = f"{c['kind']} {c['name']}" + (f": {len(msgs)} msg" if msgs else "")
                    edges[(a, b, label)] += 1
    g = doc.grpc or {}
    rpc_handlers = [(e["rpc"], h["at"].split(" #")[0]) for e in g.get("services", []) for h in e["handlers"][:1]]
    lines = ["flowchart LR"]
    by_vi = defaultdict(list)
    for vi, lp in nodes:
        by_vi[vi].append(lp)
    for vi, lps in sorted(by_vi.items()):
        lines.append(f'  subgraph {nid("S", vi)}["{lab(vi)}"]')
        for lp in sorted(lps):
            info = loops.get((vi, lp))
            sub = f"<br/>{lab(info['role'], 40)}" if info else ""
            lines.append(f'    {loop_id(vi, lp)}["{lab(lp)}{sub}"]')
        lines.append("  end")
    for (a, b, label), _ in edges.items():
        lines.append(f'  {loop_id(*a)} -->|"{lab(label, 40)}"| {loop_id(*b)}')
    if rpc_handlers:
        lines.append('  grpcClient(["gRPC client"])')
        for rpc, vi in rpc_handlers[:30]:
            lines.append(f'  {nid("H", vi)}["{lab(vi)}"]')
            lines.append(f'  grpcClient -->|"{lab(rpc, 30)}"| {nid("H", vi)}')
    for k in doc.keys:
        if doc.name[k] in by_vi:
            lines.append(f'  click {nid("S", doc.name[k])} href "#{doc.page[k]}"')
    return "\n".join(lines), bool(nodes or rpc_handlers)


def _case_of(loop_text, tag):
    """'#150 While Loop [#153 case "Update"]' -> 'Update' for structure #153."""
    m = re.search(re.escape(tag) + r' case (.+?)(?: > |\]$|\])', loop_text)
    if not m:
        return None
    return V._frame_messages(m.group(1))[0] if V._frame_messages(m.group(1)) else m.group(1)


def message_flow(c, h):
    """Which message leads to which case: external senders -> cases, case -> case."""
    tag = (re.search(r" (#\d+) ", h["structure"]) or [None, ""])[1]
    loop_base = (re.search(r" in (#\d+ [A-Za-z ]+?)(?: \[|$)", h["structure"]) or [None, ""])[1]
    target, cases = {}, []
    for cs in h["cases"]:
        cid = nid("C", tag, cs["case"])
        cases.append((cid, cs))
        for m in cs["messages"]:
            target[m.lower()] = cid
    default = target.get("default")
    lines = ["flowchart LR"]
    for cid, cs in cases:
        lines.append(f'  {cid}["{lab(cs["case"], 40)}<br/><small>{lab(cs["does"], 70)}</small>"]')
    seen = set()
    for s in c["senders"]:
        here = s["vi"] == h["vi"] and s["loop"].startswith(loop_base) and tag and f"{tag} case" in s["loop"]
        src_case = _case_of(s["loop"], tag) if here else None
        if src_case is not None:
            src = target.get(src_case.lower()) or nid("C", tag, src_case)
        else:
            ctxt = s["loop"]
            src = nid("X", s["vi"], ctxt)
            if src not in seen:
                lines.append(f'  {src}(["{lab(s["vi"] + " " + ctxt, 60)}"])')
                seen.add(src)
        for m in s["messages"]:
            for one in m.split(" or "):
                name = one.strip().strip('"')
                dst = target.get(name.lower()) or default
                if dst and (src, dst, name) not in seen:
                    seen.add((src, dst, name))
                    lines.append(f'  {src} -->|"{lab(name, 30)}"| {dst}')
    return "\n".join(lines)


def lifecycle(doc):
    """Startup -> run -> shutdown, from the main message handler."""
    best = None
    for c in doc.comm:
        for h in c.get("handlers", []):
            if best is None or len(h["cases"]) > len(best[1]["cases"]):
                best = (c, h)
    if best is None:
        return ""
    c, h = best
    stop_words = ("exit", "stop", "quit", "shutdown", "close")
    start = [m for s in c["senders"] if s["loop"].startswith("top level") for m in s["messages"]]
    stop_cases = [cs for cs in h["cases"] if any(w in cs["case"].lower() for w in stop_words)]
    run_cases = [cs for cs in h["cases"] if cs not in stop_cases and cs["case"].lower() not in ("default",)]
    lines = ["flowchart LR",
             f'  A(["Start {lab(h["vi"])}"]) --> B["Startup<br/>{lab(", ".join(start) or "initialise", 60)}"]',
             f'  B --> C["Run: {len(run_cases)} message case(s)<br/>{lab(", ".join(x["case"] for x in run_cases[:8]), 80)}"]',
             f'  C --> D["Shutdown<br/>{lab(", ".join(x["case"] for x in stop_cases) or "loop stops", 60)}"]']
    rel = list(dict.fromkeys(r.split(": ")[-1] for r in c.get("released", [])))
    lines.append(f'  D --> E(["End<br/>{lab(", ".join(rel) or "references released by LabVIEW", 60)}"])')
    return "\n".join(lines)


def grpc_flow(doc):
    g = doc.grpc or {}
    if not g.get("services"):
        return ""
    bad = " ".join(g.get("checks", []))
    lines = ["sequenceDiagram", "  participant C as Client", "  participant S as LabVIEW gRPC server",
             "  participant H as Handler VIs"]
    for e in g["services"][:40]:
        rpc = e["rpc"]
        lines.append(f"  C->>S: {lab(rpc, 30)}({lab(e['request'], 30)})")
        h = e["handlers"][0] if e["handlers"] else None
        if h:
            lines.append(f"  S->>H: {lab(h['at'].split(' #')[0], 50)}")
        broken = re.search(r"\b" + re.escape(rpc) + r"\b.*(never|empty|no handler|sends no)", bad) or not h
        if broken:
            lines.append(f"  Note over S,H: {lab(rpc, 30)}: no reply (see Issues)")
        else:
            lines.append(f"  H-->>C: {lab(e['response'], 30)}" + (" (stream)" if "stream" in e["kind"] else ""))
    return "\n".join(lines)


def _frame_label(s, i):
    """Short branch label of a frame: 'Init', 'True', 'Value Change'."""
    nm = s.names[i] if i < len(s.names) else f"frame {i}"
    return nm.replace('"', "").strip() or f"frame {i}"


class Logic:
    """Flowchart of one VI: structures as decisions/loops, each frame with its main actions."""

    def __init__(self, doc, k):
        self.doc, self.k = doc, k
        self.m, self.d = doc.model(k), doc.ctx.describer(k)
        self.comm = V.CommMap(doc.ctx)
        self.lines, self.n = ["flowchart TD"], 0

    def new(self):
        self.n += 1
        return f"x{self.n}"

    def actions(self, diag):
        nodes = [o for o in diag.kids if o.tag and not o.is_structure and not self.m.disabled(o)]
        if not nodes:
            return ""
        rank = lambda o: (0 if o.subvi else 1 if o.cls in ("Property", "Invoke") else 2)
        names = [self.d.node(o, tag=False) for o in sorted(nodes, key=lambda o: (rank(o), o.idx))]
        names = [x for x in dict.fromkeys(names) if x.lower() not in ("merge errors", "bundle by name",
                                                                       "unbundle by name")]
        more = f"<br/>+{len(names) - 5} more" if len(names) > 5 else ""
        return "<br/>".join(lab(x, 48) for x in names[:5]) + more if names else f"{len(nodes)} node(s)"

    def body(self, diag, prev, depth):
        """Chain the diagram's actions and structures after node prev; returns the last node id."""
        act = self.actions(diag)
        if act:
            a = self.new()
            self.lines.append(f'  {a}["{act}"]')
            self.lines.append(f"  {prev} --> {a}")
            prev = a
        structs = sorted([o for o in diag.kids if o.is_structure and o.tag], key=lambda o: (o.pos[0], o.pos[1]))
        loops = [s for s in structs if s.cls in V.LOOPS]
        if len(loops) < 2:
            for s in structs:
                prev = self.structure(s, prev, depth)
            return prev
        # sibling loops run in parallel: fork, run each, join
        start, ends = prev, []
        for s in structs:
            if s in loops:
                ends.append(self.structure(s, start, depth))
            else:
                prev = self.structure(s, prev, depth)
        if prev is not start:
            ends.append(prev)
        join = self.new()
        self.lines.append(f'  {join}(["{len(loops)} parallel loops done"])')
        for e in ends:
            self.lines.append(f"  {e} --> {join}")
        return join

    def structure(self, s, prev, depth):
        hdr = self.d.header(s)
        if depth >= MAX_DEPTH:
            x = self.new()
            self.lines.append(f'  {x}["{lab(hdr, 80)}<br/>(nested structures not drawn)"]')
            self.lines.append(f"  {prev} --> {x}")
            return x
        if s.cls in V.LOOPS:
            head = self.new()
            label = f"{s.tag} {V.kind(s)}"
            if s.cls == "WhileLoop":
                try:
                    label += "<br/>" + lab(V.loop_report(self.m, self.d, s, self.doc.ctx)["rate"], 70)
                except Exception:
                    pass
            self.lines.append(f'  {head}{{{{"{label}"}}}}')
            self.lines.append(f"  {prev} --> {head}")
            last = self.body(s.frames[0], head, depth + 1) if s.frames else head
            if last != head:
                self.lines.append(f'  {last} -.->|"next iteration"| {head}')
            out = self.new()
            self.lines.append(f'  {out}(["{lab(s.tag)} done"])')
            self.lines.append(f"  {head} -->|stop| {out}")
            return out
        if s.cls in ("CaseStructure", "EventStructure"):
            dec = self.new()
            self.lines.append(f'  {dec}{{"{lab(hdr, 90)}"}}')
            self.lines.append(f"  {prev} --> {dec}")
            merge = self.new()
            self.lines.append(f"  {merge}(( ))")
            live = [i for i in range(len(s.frames)) if V.frame_live(s, i)]
            for i in live[:MAX_FRAMES]:
                f = s.frames[i]
                title = V.frame_title(s, i)
                if any(o.is_structure for o in f.kids):
                    entry = self.new()
                    self.lines.append(f'  {entry}["{lab(title, 50)}"]')
                    self.lines.append(f'  {dec} -->|"{lab(_frame_label(s, i), 24)}"| {entry}')
                    last = self.body(f, entry, depth + 1)
                else:
                    last = self.new()
                    does = self.comm.case_summary(self.k, self.m, self.d, f)
                    self.lines.append(f'  {last}["{lab(title, 50)}<br/><small>{lab(does, 90)}</small>"]')
                    self.lines.append(f'  {dec} -->|"{lab(_frame_label(s, i), 24)}"| {last}')
                self.lines.append(f"  {last} --> {merge}")
            if len(live) > MAX_FRAMES:
                more = self.new()
                self.lines.append(f'  {more}["… {len(live) - MAX_FRAMES} more frames (see the outline)"]')
                self.lines.append(f"  {dec} --> {more} --> {merge}")
            return merge
        # sequences, disable structures, others: frames in order (live frames only)
        last = prev
        for i, f in enumerate(s.frames):
            if not V.frame_live(s, i):
                continue
            fr = self.new()
            self.lines.append(f'  {fr}["{lab(V.kind(s) + " " + V.frame_title(s, i), 50)}"]')
            self.lines.append(f"  {last} --> {fr}")
            last = self.body(f, fr, depth + 1)
        return last

    def chart_frame(self, s, i, arrives):
        """Flowchart of one frame (one message case): message arrives -> its logic -> done."""
        self.lines.append(f'  start(["{lab(arrives, 50)}"])')
        last = self.body(s.frames[i], "start", 1)
        self.lines.append('  stop(["done: wait for the next message"])')
        self.lines.append(f"  {last} --> stop")
        return "\n".join(self.lines)

    def chart(self):
        if self.m is None or self.m.root is None:
            return ""
        self.lines.append('  start(["Start"])')
        last = self.body(self.m.root, "start", 0)
        self.lines.append('  stop(["End"])')
        self.lines.append(f"  {last} --> stop")
        return "\n".join(self.lines)


# ---------------------------------------------------------------- issues
FIXES = [
    (r"nothing inside waits", "Add a Wait (ms), or block on a Dequeue / event structure, so the loop does not spin."),
    (r"waits only in", "Give every case a wait, or put one Wait (ms) outside the case structure."),
    (r"file I/O on every iteration", "Move file writes to a separate logging loop fed by a queue."),
    (r"dialog", "Do not open dialogs inside loops or handlers; report errors to the UI loop instead."),
    (r"opens a reference on every iteration|opens and closes", "Open references once before the loop; close them after it."),
    (r"grows every iteration|auto-indexing|concatenating", "Pre-allocate, keep a fixed-size buffer, or flush data regularly."),
    (r"local/global|local \"", "Replace locals/globals with wires, shift registers, queues or an FGV."),
    (r"never released|never be released|but only", "Release/close every reference you create when the program stops."),
    (r"not wired in|wired only in", "Wire the output in every case, or make the default value intentional."),
    (r"Timeout case but no timeout", "Wire a timeout, or delete the unused Timeout case."),
    (r"coercion", "Make the data types match to avoid copies."),
    (r"no case handles|only the Default case", "Add a case for the message, or stop sending it."),
    (r"nothing in the exported VIs receives|nothing in the exported VIs sends", "Check both ends of the queue/notifier exist; a waiting reader would hang."),
    (r"gRPC handler .* (empty|never calls|sends no)", "Fill the generated handler: read the request and always set a response."),
    (r"waits with no timeout|waits \d+ ms", "Use a timeout and reply with an error instead of blocking the client."),
    (r"no handler|matches no RPC", "Regenerate the server from the current .proto, or remove the stale RPC."),
    (r"Stop Server is never called", "Call Stop Server when the application exits."),
    (r"reentrant", "Make the functional global non-reentrant."),
    (r"priority with debugging", "Turn debugging off for time-critical VIs."),
]


def fix_for(text):
    for pat, fix in FIXES:
        if re.search(pat, text, re.I):
            return fix
    return ""


# ---------------------------------------------------------------- plain words
LOOP_NAMES = {"user-interface / event handler": "UI event loop", "event handler (user events)": "Event loop",
              "gRPC request handler": "gRPC request handler", "message handler (consumer)": "Message handler",
              "consumer": "Consumer loop", "acquisition": "Acquisition loop", "logging": "Logger loop",
              "worker / polling loop": "Polling loop", "worker": "Worker loop"}
TOUCH = {"DAQ": "DAQ", "instrument/network I/O": "I/O", "file I/O": "FILE", "UI": "UI", "dialog": "DIALOG",
         "error dialog": "DIALOG"}
FONT_FILES = ("IBMPlexSans-Variable.ttf", "IBMPlexSansCondensed-Medium.ttf", "IBMPlexSansCondensed-SemiBold.ttf",
              "IBMPlexMono-Regular.ttf", "IBMPlexMono-Medium.ttf", "IBM_PLEX_OFL.txt")


def vendor_file(name):
    js = mermaid_js()
    p = os.path.join(os.path.dirname(js), "fonts", name) if js else ""
    return p if p and os.path.isfile(p) else ""


def plain_case(name):
    """'"Init", "Start"' -> 'Init / Start'; 'case False' -> 'False'."""
    msgs = V._frame_messages(re.sub(r"^(case|event)\s+", "", name))
    return " / ".join(msgs) if msgs else name


def _lower(s):
    """Lower-case the first letter unless it starts an acronym (UI, DAQ, gRPC)."""
    return s if len(s) > 1 and (s[1].isupper() or s[0] == "g") else s[:1].lower() + s[1:]


def pace_words(lp):
    if lp["pace"] == "blocking":
        b = lp["block"][0] if lp["block"] else "a blocking call"
        return "waits on " + re.sub(r"\.vim?$", "", b)
    if lp["pace"] == "timed":
        return f"every {lp['ms']} ms" if lp["ms"] is not None else "timed wait"
    if lp["pace"] == "partial":
        return "waits only in some cases"
    return "never waits (runs flat out)"


class Sheets:
    """The drill-down documentation: home -> system map -> inside a loop -> one step's logic."""

    def __init__(self, doc):
        self.doc = doc
        self.loops = self._map_loops()
        self.by_base = {(x["vi"], x["tag"]): x for x in self.loops}
        self.handlers = self._handlers()

    # ---- which loops go on the map, with plain names and one line each
    def _map_loops(self):
        d = self.doc
        talk = set()
        for c in d.comm:
            for s in c["senders"] + c["receivers"]:
                talk.add((s["vi"], s["loop"].split(" [")[0].split(" ")[0]))
        top = {d.name[k] for k in d.roots}
        out, seen = [], Counter()
        grpc = [x for x in d.loops if x["role"] == "gRPC request handler"]
        for x in d.loops:
            if x["role"] == "gRPC request handler":
                continue
            if x["vi"] in top or (x["vi"], x["tag"]) in talk:
                out.append(dict(x))
        if not out:
            out = [dict(x) for x in d.loops if x["role"] != "gRPC request handler"][:12]
        for x in out:
            seen[LOOP_NAMES.get(x["role"], "Loop")] += 1
        n = Counter()
        for i, x in enumerate(out):
            base = LOOP_NAMES.get(x["role"], "Loop")
            n[base] += 1
            x["name"] = base if seen[base] == 1 else f"{base} {n[base]}"
            x["id"] = f"L{i + 1}"
            x["sheet"] = f"loop-{i + 1}"
            x["paced"] = pace_words(x)
        if grpc:
            out.append({"key": grpc[0]["key"], "vi": "gRPC", "tag": "", "loop": "", "role": "gRPC request handler",
                        "name": "gRPC request handlers", "id": "G", "sheet": f"loop-{len(out) + 1}",
                        "paced": f"{len(grpc)} handler loops, one per RPC", "work": {}, "some": {}, "pace": "blocking",
                        "ms": None, "block": [], "members": grpc})
        for x in out:
            x["line"] = self._line(x)
        return out

    def _sends(self, x):
        return [c for c in self.doc.comm if any(s["vi"] == x["vi"] and s["loop"].split(" [")[0].startswith(x["tag"])
                                                for s in c["senders"]) and x["tag"]]

    def _receives(self, x):
        return [c for c in self.doc.comm if any(r["vi"] == x["vi"] and r["loop"].split(" [")[0].startswith(x["tag"])
                                                for r in c["receivers"]) and x["tag"]]

    def _line(self, x):
        role, work = x["role"], {**x.get("some", {}), **x.get("work", {})}
        sends = [c for c in self._sends(x) if not c["name"].startswith(("?", "("))]
        recv = [c for c in self._receives(x) if not c["name"].startswith(("?", "("))]
        q = lambda cs: ", ".join(f'"{c["name"]}"' for c in cs[:2])
        if role.startswith("user-interface"):
            return ("Waits for button presses and turns each one into a command on " + q(sends) + ".") if sends \
                else "Waits for button presses and updates the front panel."
        if role == "message handler (consumer)":
            h = next((h for c in recv for h in c["handlers"]), None)
            n = len(h["cases"]) if h else 0
            return f"Runs one command at a time from {q(recv)}" + (f", {n} commands in all." if n else ".")
        if role == "consumer":
            return f"Takes data from {q(recv)}" + (" and writes it to files." if "file I/O" in work else " and processes it.")
        if role == "acquisition":
            return "Reads data from the hardware" + (f" and passes it on through {q(sends)}." if sends else ".")
        if role == "logging":
            return "Writes data to files on every pass."
        if role == "gRPC request handler":
            return "Answers requests from the gRPC client, one handler per RPC."
        if role == "event handler (user events)":
            return "Waits for events fired by other parts of the program."
        kinds = [k for k in ("DAQ", "file I/O", "UI") if k in work]
        what = {"DAQ": "talks to the hardware", "file I/O": "writes files", "UI": "updates the display"}
        return f"Repeats {x['paced']}" + (": " + ", ".join(what[k] for k in kinds) + "." if kinds else ".")

    # ---- message handlers in loops
    def _handlers(self):
        out = {}
        for x in self.loops:
            for c in self._receives(x):
                for h in c.get("handlers", []):
                    if h["vi"] == x["vi"] and f" in {x['tag']} " in h["structure"] + " ":
                        out.setdefault(x["id"], (c, h))
        return out

    def five_lines(self):
        order = ("user-interface / event handler", "message handler (consumer)", "acquisition", "consumer",
                 "logging", "worker / polling loop", "worker", "event handler (user events)", "gRPC request handler")
        out = []
        for role in order:
            for x in self.loops:
                if x["role"] == role and len(out) < 5:
                    out.append(f'The {_lower(x["name"])} ({x["vi"]}): {_lower(x["line"])}')
        names = [cs for c, h in self.handlers.values() for cs in h["cases"]]
        stops = [cs for w in ("exit", "stop", "shutdown", "quit") for cs in names
                 if w in [m.lower() for m in cs["messages"]]] or \
            [cs for cs in names if any(w in cs["case"].lower() for w in ("exit", "stop", "shutdown"))]
        if stops and len(out) < 5:
            out.append(f'Pressing {plain_case(stops[0]["case"])} stops the loops and releases the queues.')
        return out

    # ---- diagrams
    def map_chart(self):
        d, L = self.doc, ["flowchart TB"]
        cls = []
        for x in self.loops:
            line = lab(x["line"], 96)
            cut = line.find(" ", 44)                              # two short lines read better than one long one
            line = line[:cut] + "<br/>" + line[cut + 1:] if cut > 0 else line
            L.append(f'  {x["id"]}["<b>{lab(x["name"], 30)}</b><br/><span class=mono>{lab(x["vi"], 28)} '
                     f'{lab(x["tag"])} · {lab(x["paced"], 34)}</span><br/>{line}"]')
            L.append(f'  click {x["id"]} href "#{x["sheet"]}"')
            cls.append(x["id"])
        edges = set()
        for c in d.comm:
            if c["name"].startswith(("?", "(")):
                continue
            src = {self._at(s) for s in c["senders"]} - {None}
            dst = {self._at(r) for r in c["receivers"]} - {None}
            for a in src:
                for b in dst:
                    if (a, b, c["name"]) not in edges and (a != b or len(src) == 1):
                        edges.add((a, b, c["name"]))
                        L.append(f'  {a} -->|"{lab(c["kind"] + " " + c["name"], 30)}"| {b}')
        ext = []
        work = lambda x: {**x.get("some", {}), **x.get("work", {})}
        reads = [x for x in self.loops if any("read" in t.lower() for t in work(x).get("DAQ", []))]
        writes = [x for x in self.loops if any("write" in t.lower() for t in work(x).get("DAQ", []))]
        io = [x for x in self.loops if "instrument/network I/O" in work(x)]
        if reads or writes or io:
            L.append('  HW[["Hardware<br/><span class=mono>DAQ / instruments</span>"]]')
            ext.append("HW")
            for x in reads + io:
                L.append(f'  HW -.->|"signals in"| {x["id"]}')
            for x in writes:
                L.append(f'  {x["id"]} -.->|"outputs"| HW')
        files = [x for x in self.loops if "file I/O" in work(x)]
        if files:
            L.append('  FS[("Files<br/><span class=mono>logs / reports</span>")]')
            ext.append("FS")
            for x in files:
                L.append(f'  {x["id"]} -.->|"writes"| FS')
        ui = [x for x in self.loops if x["role"].startswith("user-interface")]
        if ui:
            L.append('  OP(["Operator"])')
            ext.append("OP")
            for x in ui:
                L.append(f'  OP -.->|"button presses"| {x["id"]}')
        g = next((x for x in self.loops if x["id"] == "G"), None)
        if g:
            L.append('  PY(["gRPC client<br/><span class=mono>e.g. Python UI</span>"])')
            ext.append("PY")
            L.append(f'  PY -->|"{len((d.grpc or {}).get("services", []))} RPCs"| G')
        L.append(f"  class {','.join(cls)} loop")
        if ext:
            L.append(f"  class {','.join(ext)} ext")
        return "\n".join(L)

    def _at(self, s):
        """Map loop id for a sender/receiver location."""
        base = s["loop"].split(" [")[0].split(" ")[0]
        x = self.by_base.get((s["vi"], base))
        if x:
            return x["id"]
        if any(m["vi"] == s["vi"] for g in self.loops if g["id"] == "G" for m in g["members"]):
            return "G"
        return None

    def loop_detail(self, x):
        """(chart, cases, operator, never) for a loop sheet. cases: [{id, title, ...side panel data}]."""
        if x["id"] in self.handlers:
            return self._handler_detail(x, *self.handlers[x["id"]])
        L = ["flowchart LR", f'  W(["wait: {lab(x["paced"], 40)}"])']
        prev, n = "W", 0
        work = {**x.get("some", {}), **x.get("work", {})}
        for kind_, items in work.items():
            if kind_ in ("opens", "closes"):
                continue
            n += 1
            L.append(f'  A{n}["{lab(kind_, 20)}<br/><span class=mono>{lab(V._short([i.split(" > ")[-1] for i in items], 2), 60)}</span>"]')
            L.append(f"  {prev} --> A{n}")
            prev = f"A{n}"
        for c in self._sends(x):
            n += 1
            L.append(f'  A{n}[/"send on {lab(c["kind"] + " " + c["name"], 30)}"/]')
            L.append(f"  {prev} --> A{n}")
            prev = f"A{n}"
        L.append(f'  {prev} -.->|"next pass"| W')
        if x["id"] == "G":
            L = ["flowchart LR", '  C(["request arrives"])']
            for i, m in enumerate(x["members"][:20]):
                L.append(f'  R{i}["{lab(m["vi"], 46)}"]')
                L.append(f"  C --> R{i}")
                L.append(f'  click R{i} href "#{self.doc.page[m["key"]]}"')
        return "\n".join(L), [], [], []

    def _handler_detail(self, x, c, h):
        tag = (re.search(r" (#\d+) ", h["structure"]) or [None, ""])[1]
        target, cases = {}, []
        for i, cs in enumerate(h["cases"]):
            cid = f"c{i}"
            for m in cs["messages"]:
                target[m.lower()] = cid
            cases.append({"id": cid, "title": plain_case(cs["case"]), "raw": cs["case"], "does": cs["does"],
                          "sent_by": [], "next": [], "index": i})
        default = target.get("default")
        by_id = {cs["id"]: cs for cs in cases}
        internal = []
        for s in c["senders"]:
            src_case = _case_of(s["loop"], tag) if tag and s["vi"] == h["vi"] and f"{tag} case" in s["loop"] else None
            src = target.get(src_case.lower()) if src_case else None
            where = self._at(s)
            who = next((y["name"] for y in self.loops if y["id"] == where), None) or \
                (f"start-up ({s['vi']})" if s["loop"].startswith("top level") else f"{s['vi']} {s['loop'].split(' [')[0]}")
            for m in s["messages"]:
                for one in m.split(" or "):
                    name = one.strip().strip('"')
                    dst = target.get(name.lower()) or default
                    if not dst:
                        continue
                    if src:
                        internal.append((src, dst, name))
                        by_id[src]["next"].append(name)
                        by_id[dst]["sent_by"].append(f'case {by_id[src]["title"]}')
                    else:
                        by_id[dst]["sent_by"].append(who)
                        if s["loop"].startswith("top level"):
                            internal.append(("START", dst, name))
        main = {a for a, _, _ in internal if a != "START"} | {b for _, b, _ in internal}
        L = ["flowchart LR"]
        if any(a == "START" for a, _, _ in internal):
            L.append('  START(["start-up"])')
        for cs in cases:
            if cs["id"] in main:
                L.append(f'  {cs["id"]}["<b>{lab(cs["title"], 28)}</b><br/><span class=mono>{lab(cs["does"].split("  [")[0], 46)}</span>"]')
                L.append(f'  click {cs["id"]} call showCase("{x["sheet"]}","{cs["id"]}")')
        for a, b, name in dict.fromkeys(internal):
            L.append(f'  {a} -->|"{lab(name, 24)}"| {b}')
        operator = [cs for cs in cases if cs["id"] not in main and cs["sent_by"]]
        never = [cs for cs in cases if not cs["sent_by"] and cs["id"] not in main
                 and cs["title"].lower() not in ("default", "error") and "default" not in cs["raw"].lower()]
        m = self.doc.model(x["key"])
        for cs in cases:
            kinds = cs["does"].split("  [", 1)[1].rstrip("]").split(", ") if "  [" in cs["does"] else []
            cs["touches"] = sorted({TOUCH[t] for t in kinds if t in TOUCH})
            cs["steps"] = [p for p in cs["does"].split("  [")[0].split(", ") if p][:5] + \
                [f'sends "{n}"' for n in dict.fromkeys(cs["next"])][:3]
            cs["logic"] = f'case-{x["sheet"][5:]}-{cs["index"]}'
        self._case_struct = getattr(self, "_case_struct", {})
        if m is not None and tag:
            s = next((o for o in m.objs if o.tag == tag), None)
            self._case_struct[x["id"]] = s
        return "\n".join(L) if len(L) > 1 else "", cases, operator, never


# ---------------------------------------------------------------- static drawings (no JavaScript)
# The diagrams are written as Mermaid text. The same text is also laid out here in Python and drawn as
# a plain SVG, shown when Mermaid cannot run (blocked script, old browser, a diagram it rejects), and by
# the desktop app's system map. Only the subset of Mermaid these generators write is understood.
_SHAPES = (("([", "])", "pill"), ("[[", "]]", "ext"), ("[(", ")]", "ext"), ("((", "))", "dot"), ("{{", "}}", "hex"),
           ("[/", "/]", "box"), ("[", "]", "box"), ("(", ")", "pill"), ("{", "}", "dec"))
_ARROW = re.compile(r'\s*(-\.->|-->)\s*(?:\|"((?:[^"]|#quot;)*)"\|\s*)?')


def _plain(label):
    """Mermaid label markup -> lines of plain text."""
    t = re.sub(r"<br\s*/?>", "\n", label)
    t = re.sub(r"<[^>]+>", "", t).replace("#quot;", '"')
    return [html.unescape(x).strip() for x in t.split("\n") if x.strip()] or [""]


def parse_flowchart(code):
    """Mermaid flowchart text (as written here) -> (direction, nodes, edges, links).
    nodes: {id: {"lines", "shape", "cls"}}; edges: [(a, b, label, dashed)]; links: {id: href or js}."""
    lines = code.split("\n")
    direction = (lines[0].split() + ["TB"])[1] if lines else "TB"
    nodes, edges, links, ext = {}, [], {}, set()
    for ln in lines[1:]:
        s = ln.strip()
        if not s or s.startswith(("subgraph", "end", "classDef", "style", "%%")):
            continue
        if s.startswith("class "):
            parts = s.split()
            if parts[-1] == "ext":
                ext.update(parts[1].split(","))
            continue
        m = re.match(r'click (\w+) (href "([^"]*)"|call (.*))$', s)
        if m:
            links[m.group(1)] = m.group(3) if m.group(3) is not None else "js:" + m.group(4)
            continue
        if _ARROW.search(s):
            ids = re.split(r'\s*(?:-\.->|-->)\s*(?:\|"(?:[^"]|#quot;)*"\|\s*)?', s)
            arrows = _ARROW.findall(s)
            for i, (arrow, lbl) in enumerate(arrows):
                if i + 1 < len(ids):
                    edges.append((ids[i].strip(), ids[i + 1].strip(), " ".join(_plain(lbl)), arrow == "-.->"))
            continue
        m = re.match(r'(\w+)\s*(.*)$', s)
        if not m:
            continue
        nid_, rest = m.group(1), m.group(2)
        for a, b, shape in _SHAPES:
            if rest.startswith(a) and rest.endswith(b):
                inner = rest[len(a):len(rest) - len(b)].strip()
                inner = inner[1:-1] if inner.startswith('"') and inner.endswith('"') else inner
                nodes[nid_] = {"lines": _plain(inner), "shape": shape, "cls": ""}
                break
    for a, b, _, _ in edges:
        for n in (a, b):
            nodes.setdefault(n, {"lines": [n], "shape": "box", "cls": ""})
    for n in ext:
        if n in nodes:
            nodes[n]["cls"] = "ext"
    return direction, nodes, edges, links


def layout_flowchart(direction, nodes, edges, cw=6.4, lh=15):
    """Layered layout: {id: (x, y, w, h)}, total (W, H), and which edges point backwards."""
    ids = list(nodes)
    succ = {n: [] for n in ids}
    for a, b, _, _ in edges:
        succ[a].append(b)
    state, back = {}, set()

    def dfs(n):                                  # back edges close cycles; they are drawn around the side
        state[n] = 1
        for m in succ[n]:
            if state.get(m) == 1:
                back.add((n, m))
            elif m not in state:
                dfs(m)
        state[n] = 2
    for n in ids:
        if n not in state:
            dfs(n)
    rank = {n: 0 for n in ids}
    for _ in range(len(ids)):
        changed = False
        for a, b, _, _ in edges:
            if (a, b) not in back and a != b and rank[b] < rank[a] + 1:
                rank[b] = rank[a] + 1
                changed = True
        if not changed:
            break
    size = {}
    for n, d in nodes.items():
        w = max(60, max(len(x) for x in d["lines"]) * cw + 24)
        h = len(d["lines"]) * lh + 16
        if d["shape"] == "dec":
            w, h = w + 30, h + 18
        if d["shape"] == "dot":
            w = h = 18
        size[n] = (w, h)
    layers = {}
    for n in ids:
        layers.setdefault(rank[n], []).append(n)
    order = {}
    for r in sorted(layers):                     # keep children near their parents
        prev = {p: i for i, p in enumerate(layers.get(r - 1, []))}
        bary = lambda n: sum(prev[a] for a, b, _, _ in edges if b == n and a in prev) / \
            max(1, sum(1 for a, b, _, _ in edges if b == n and a in prev)) if any(b == n and a in prev for a, b, _, _ in edges) else 1e9
        layers[r].sort(key=lambda n: (bary(n), ids.index(n)))
        for i, n in enumerate(layers[r]):
            order[n] = i
    tb = direction in ("TB", "TD")
    gap_in, gap_out, pos = 28, (64 if direction in ("TB", "TD") else 110), {}
    along = 20
    spans = []
    for r in sorted(layers):
        thick = max((size[n][1] if tb else size[n][0]) for n in layers[r])
        span = sum((size[n][0] if tb else size[n][1]) for n in layers[r]) + gap_in * (len(layers[r]) - 1)
        spans.append(span)
        across = 20
        for n in layers[r]:
            w, h = size[n]
            if tb:
                pos[n] = [across, along + (thick - h) / 2, w, h]
                across += w + gap_in
            else:
                pos[n] = [along + (thick - w) / 2, across, w, h]
                across += h + gap_in
        along += thick + gap_out
    widest = max(spans or [0])
    for r in sorted(layers):                     # centre each layer
        span = spans[sorted(layers).index(r)]
        shift = (widest - span) / 2
        for n in layers[r]:
            pos[n][0 if tb else 1] += shift
    W = (widest + 40 + 120) if tb else along
    H = along if tb else (widest + 40 + 120)
    return {n: tuple(v) for n, v in pos.items()}, (W, H), back


def _edge_path(pa, pb, tb, is_back, lane=0, W=0, H=0):
    xa, ya, wa, ha = pa
    xb, yb, wb, hb = pb
    skip = (yb - (ya + ha) > 100) if tb else (xb - (xa + wa) > 120)
    if skip and not is_back:                     # jumps over a layer: run down the outer edge, clear of the boxes
        if tb:
            x = W - 30 - lane * 14
            return [(xa + wa, ya + ha / 2), (x, ya + ha / 2), (x, yb + hb / 2), (xb + wb, yb + hb / 2)]
        y = H - 30 - lane * 14
        return [(xa + wa / 2, ya + ha), (xa + wa / 2, y), (xb + wb / 2, y), (xb + wb / 2, yb + hb)]
    if is_back:                                  # around the far side
        if tb:
            x = max(xa + wa, xb + wb) + 24
            return [(xa + wa, ya + ha / 2), (x, ya + ha / 2), (x, yb + hb / 2), (xb + wb, yb + hb / 2)]
        y = max(ya + ha, yb + hb) + 24
        return [(xa + wa / 2, ya + ha), (xa + wa / 2, y), (xb + wb / 2, y), (xb + wb / 2, yb + hb)]
    if tb:
        x1, y1, x2, y2 = xa + wa / 2, ya + ha, xb + wb / 2, yb
        ym = y1 + (y2 - y1) / 2
        return [(x1, y1), (x1, ym), (x2, ym), (x2, y2)]
    x1, y1, x2, y2 = xa + wa, ya + ha / 2, xb, yb + hb / 2
    xm = x1 + (x2 - x1) / 2
    return [(x1, y1), (xm, y1), (xm, y2), (x2, y2)]


def flowchart_svg(code):
    """A static SVG of a flowchart, styled with the page's CSS variables; '' if it cannot be drawn."""
    try:
        direction, nodes, edges, links = parse_flowchart(code)
        if not nodes:
            return ""
        pos, (W, H), back = layout_flowchart(direction, nodes, edges)
    except Exception:
        return ""
    tb = direction in ("TB", "TD")
    out = [f'<svg class="static" xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W:.0f} {H:.0f}" '
           f'width="{W:.0f}" height="{H:.0f}" font-family="IBM Plex Mono,Consolas,monospace" font-size="11">',
           '<defs><marker id="arr" viewBox="0 0 8 8" refX="7" refY="4" markerWidth="7" markerHeight="7" orient="auto">'
           '<path d="M0 0L8 4L0 8z" style="fill:var(--ink)"/></marker></defs>']
    labels, lane = [], 0
    for a, b, lbl, dashed in edges:
        pts = _edge_path(pos[a], pos[b], tb, (a, b) in back or a == b, lane, W, H)
        if len(pts) == 4 and (pts[1][0] >= W - 30 - lane * 14 - 1 if tb else pts[1][1] >= H - 30 - lane * 14 - 1):
            lane += 1
        d = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts)
        dash = ' stroke-dasharray="5 4"' if dashed else ""
        out.append(f'<path d="{d}" fill="none" style="stroke:var(--ink)" stroke-width="1.3"{dash} marker-end="url(#arr)"/>')
        if lbl:
            (x1, y1), (x2, y2) = pts[1], pts[2]
            labels.append(((x1 + x2) / 2, (y1 + y2) / 2, lbl[:40]))
    for n, d in nodes.items():
        x, y, w, h = pos[n]
        dash = ' stroke-dasharray="6 4"' if d["cls"] == "ext" or d["shape"] == "ext" else ""
        fill = "none" if dash else "var(--box)"
        if d["shape"] == "dec":
            shape = (f'<path d="M{x + w / 2:.1f} {y:.1f}L{x + w:.1f} {y + h / 2:.1f}L{x + w / 2:.1f} {y + h:.1f}'
                     f'L{x:.1f} {y + h / 2:.1f}Z"')
        elif d["shape"] == "dot":
            shape = f'<circle cx="{x + w / 2:.1f}" cy="{y + h / 2:.1f}" r="7"'
        else:
            rx = h / 2 if d["shape"] == "pill" else 1
            shape = f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{rx:.1f}"'
        g = [f'{shape} style="fill:{fill};stroke:var(--ink)" stroke-width="1.5"{dash}/>']
        for i, t in enumerate(d["lines"]):
            ty = y + h / 2 - (len(d["lines"]) - 1) * 7.5 + i * 15 + 4
            weight = ' font-weight="600"' if i == 0 and len(d["lines"]) > 1 else ""
            g.append(f'<text x="{x + w / 2:.1f}" y="{ty:.1f}" text-anchor="middle" style="fill:var(--text)"{weight}>'
                     f'{esc(t)}</text>')
        link = links.get(n, "")
        if link.startswith("js:"):
            out.append(f'<g class="node" style="cursor:pointer" onclick="{esc(link[3:])}">' + "".join(g) + "</g>")
        elif link:
            out.append(f'<a href="{esc(link)}">' + "".join(g) + "</a>")
        else:
            out.append("<g>" + "".join(g) + "</g>")
    for x, y, t in labels:
        w = len(t) * 6.4 + 8
        out.append(f'<rect x="{x - w / 2:.1f}" y="{y - 8:.1f}" width="{w:.1f}" height="16" style="fill:var(--ground)"/>'
                   f'<text x="{x:.1f}" y="{y + 4:.1f}" text-anchor="middle" style="fill:var(--text)">{esc(t)}</text>')
    out.append("</svg>")
    return "".join(out)


def diagram_list(code):
    """Last resort when even the static drawing fails: the boxes and arrows as a list."""
    try:
        _, nodes, edges, _ = parse_flowchart(code)
    except Exception:
        return '<p class="note">This diagram could not be drawn.</p>'
    rows = "".join(f'<li>{esc(" · ".join(nodes[a]["lines"][:1]))} → {esc(" · ".join(nodes[b]["lines"][:1]))}'
                   f'{" (" + esc(lbl) + ")" if lbl else ""}</li>' for a, b, lbl, _ in edges[:200])
    return f'<ul class="dlist">{rows}</ul>' if rows else '<p class="note">This diagram could not be drawn.</p>'


def sequence_list(code):
    """Readable text of a sequence diagram (fallback)."""
    rows = []
    for ln in code.split("\n")[1:]:
        m = re.match(r"\s*(\w+)\s*(-->>|->>)\s*(\w+):\s*(.*)$", ln)
        if m:
            rows.append(f"<li>{esc(m.group(1))} → {esc(m.group(3))}: {esc(html.unescape(m.group(4)))}</li>")
        m = re.match(r"\s*Note over .*?:\s*(.*)$", ln)
        if m:
            rows.append(f'<li class="WARN">{esc(html.unescape(m.group(1)))}</li>')
    return f'<ul class="dlist">{"".join(rows)}</ul>'


# ---------------------------------------------------------------- HTML
CSS = r"""
@font-face{font-family:'IBM Plex Sans';src:url(fonts/IBMPlexSans-Variable.ttf) format('truetype');font-weight:100 700}
@font-face{font-family:'IBM Plex Sans Condensed';src:url(fonts/IBMPlexSansCondensed-Medium.ttf) format('truetype');font-weight:500}
@font-face{font-family:'IBM Plex Sans Condensed';src:url(fonts/IBMPlexSansCondensed-SemiBold.ttf) format('truetype');font-weight:600}
@font-face{font-family:'IBM Plex Mono';src:url(fonts/IBMPlexMono-Regular.ttf) format('truetype');font-weight:400}
@font-face{font-family:'IBM Plex Mono';src:url(fonts/IBMPlexMono-Medium.ttf) format('truetype');font-weight:500}
:root{--ground:#0D2742;--panel:#0A2036;--panel2:rgba(8,26,45,.85);--bar:#081A2D;--border:#3A6286;--inner:#2B4D6E;
--ink:#8EC3EA;--text:#E8F1FA;--muted:#A9BFD6;--sel:#5FD0F2;--selfill:#183F66;--box:#10304F;--amber:#F2B544;--amberink:#0D2742;
--gmaj:rgba(150,200,240,.07);--gmin:rgba(150,200,240,.03);--stamp:#8EC3EA;--stamptext:#E8F1FA}
html.paper{--ground:#F3EFE4;--panel:#FBF8F1;--panel2:rgba(251,248,241,.92);--bar:#E6E0D0;--border:#8A9BB0;--inner:#B9C3CF;
--ink:#1F4E79;--text:#1B2838;--muted:#56657A;--sel:#1F6FB2;--selfill:#DCE8F4;--box:#FFFFFF;--amber:#B8741A;--amberink:#FFFFFF;
--gmaj:rgba(31,78,121,.08);--gmin:rgba(31,78,121,.035);--stamp:#1F4F7A;--stamptext:#13314F}
*{box-sizing:border-box}
body{margin:0;color:var(--text);font:14px/1.55 'IBM Plex Sans','Segoe UI',sans-serif;background-color:var(--ground);
background-image:linear-gradient(var(--gmaj) 1px,transparent 1px),linear-gradient(90deg,var(--gmaj) 1px,transparent 1px),
linear-gradient(var(--gmin) 1px,transparent 1px),linear-gradient(90deg,var(--gmin) 1px,transparent 1px);
background-size:80px 80px,80px 80px,16px 16px,16px 16px}
a{color:var(--sel);text-decoration:none}a:hover{text-decoration:underline}
.mono,code,pre,.crumb,.lbl,th,.chip,.tb{font-family:'IBM Plex Mono',Consolas,monospace}
#top{position:fixed;top:0;left:0;right:0;height:46px;background:var(--bar);border-bottom:1px solid var(--border);display:flex;align-items:center;gap:14px;padding:0 16px;z-index:5}
#top .mark{width:22px;height:22px;border:1.5px solid var(--ink);position:relative}
#top .mark:before{content:'';position:absolute;left:4px;right:4px;top:9px;height:1.5px;background:var(--ink)}
#top .mark:after{content:'';position:absolute;top:4px;bottom:4px;left:9px;width:1.5px;background:var(--ink)}
#top .word{font:600 15px 'IBM Plex Sans Condensed','Segoe UI',sans-serif;letter-spacing:.22em;color:var(--text)}
#top .proj{font:12px 'IBM Plex Mono',Consolas,monospace;color:var(--muted)}
#top input{margin-left:auto;width:280px;background:var(--panel);border:1px solid var(--border);color:var(--text);padding:5px 8px;font:12px 'IBM Plex Mono',monospace}
#top button,.btn{background:transparent;border:1px solid var(--border);color:var(--text);padding:5px 10px;font:12px 'IBM Plex Mono',monospace;cursor:pointer}
.btn.primary{background:var(--amber);border-color:var(--amber);color:var(--amberink);font-weight:500}
#side{position:fixed;top:46px;left:0;bottom:0;width:250px;background:var(--panel2);border-right:1px solid var(--border);overflow:auto;padding:12px 0}
#side .grp{font:11px 'IBM Plex Mono',monospace;letter-spacing:.14em;color:var(--muted);margin:14px 16px 4px}
#side a{display:block;padding:4px 16px;color:var(--text);font-size:13px}
#side a.on{background:var(--ink);color:var(--ground)}#side a:hover{text-decoration:none;background:var(--selfill)}
#side a.on:hover{background:var(--ink)}
#main{margin:46px 0 0 250px;padding:30px 34px 40px}
.page{display:none;max-width:1500px}.page.on{display:block}
.crumb{font-size:11px;letter-spacing:.12em;color:var(--muted);text-transform:uppercase;margin-bottom:6px}
.crumb a{color:var(--muted)}.crumb a:hover{color:var(--sel)}
.lbl{font-size:11px;letter-spacing:.16em;color:var(--muted);text-transform:uppercase;margin:24px 0 8px;font-weight:500}
h1,h2{font:600 28px/1.2 'IBM Plex Sans Condensed','Segoe UI',sans-serif;margin:4px 0 4px;letter-spacing:.01em}
h3{font:600 17px 'IBM Plex Sans Condensed','Segoe UI',sans-serif;margin:22px 0 8px}
.sub{color:var(--muted);font-family:'IBM Plex Mono',monospace;font-size:12px}
.figs{display:grid;grid-template-columns:repeat(4,1fr);gap:0;border:1px solid var(--border);margin-top:14px;background:var(--panel2)}
.fig{padding:12px 16px;border-right:1px solid var(--inner)}.fig:last-child{border-right:0}
.fig b{display:block;font:600 30px 'IBM Plex Sans Condensed',sans-serif}.fig span{font:11px 'IBM Plex Mono',monospace;letter-spacing:.1em;color:var(--muted);text-transform:uppercase}
.fig.amber b{color:var(--amber)}
.row3{display:grid;grid-template-columns:260px 1fr 1fr;gap:20px;align-items:start}
.cols{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:20px;align-items:start}
.panel,.card{background:var(--panel2);border:1px solid var(--border);padding:14px 18px;margin:10px 0}
ol.five{margin:0;padding-left:22px}ol.five li{margin:6px 0}
.chip{display:inline-block;font-size:11px;letter-spacing:.08em;border:1px solid var(--ink);padding:0 6px;margin:0 4px 2px 0;color:var(--ink)}
.chip.WARN,.chip.CHECK,.WARN,.CHECK{color:var(--amber);border-color:var(--amber)}.INFO{color:var(--ink)}
.sev{font:500 11px 'IBM Plex Mono',monospace;letter-spacing:.08em}
table{border-collapse:collapse;width:100%;background:var(--panel2);border:1px solid var(--border)}
th,td{border-bottom:1px solid var(--inner);padding:6px 9px;text-align:left;vertical-align:top}th{color:var(--muted);font-size:11px;letter-spacing:.1em;text-transform:uppercase;font-weight:500}
td:first-child{white-space:nowrap}
pre{background:var(--panel);border:1px solid var(--inner);padding:10px;overflow:auto;font-size:12px;line-height:1.45}
details>summary{cursor:pointer;color:var(--sel);margin:8px 0;font-family:'IBM Plex Mono',monospace;font-size:12px}
.dia{position:relative;background:var(--panel2);border:1px solid var(--border);overflow:hidden;min-height:140px;cursor:grab}
.dia .tools{position:absolute;right:8px;top:8px;z-index:2;display:flex;gap:4px}
.dia .tools button{border:1px solid var(--border);background:var(--panel);color:var(--text);padding:1px 8px;cursor:pointer;font:11px 'IBM Plex Mono',monospace}
.dia .art{padding:14px}.dia .art svg{display:block}
.dlist{font-family:'IBM Plex Mono',Consolas,monospace;font-size:12px;margin:0;padding-left:20px}
.note{color:var(--muted);font-size:12px}
.never{border:1px solid var(--amber);color:var(--amber);padding:8px 12px;margin:10px 0;font-size:13px}
.list a{display:inline-block;border:1px solid var(--ink);background:var(--box);color:var(--text);padding:4px 10px;margin:0 6px 6px 0;font-size:13px;cursor:pointer}
.list a:hover,.list a.on{border-color:var(--sel);background:var(--selfill);text-decoration:none}
#case-panel h3{margin-top:0}#case-panel ol{padding-left:20px;margin:6px 0}
.tb{display:grid;grid-template-columns:62px 2fr 2fr 1fr 1fr 1fr 1fr;border:1px solid var(--border);margin-top:30px;font-size:11px;background:var(--panel2)}
.tb div{border-right:1px solid var(--inner);padding:5px 8px}.tb div:last-child{border-right:0}
.tb .tbstamp{padding:3px;display:flex;align-items:center;justify-content:center}.tb .stamp{width:52px;height:52px}
#top .logo{display:block}
.tb small{display:block;color:var(--muted);letter-spacing:.12em;font-size:9px}
.filters label{margin-right:14px;font-family:'IBM Plex Mono',monospace;font-size:12px}
.legend{font-size:12px}.legend span{display:inline-block;width:26px;height:0;border-top:1.5px solid var(--ink);vertical-align:middle;margin-right:6px}
.legend span.d{border-top-style:dashed}.legend i{display:inline-block;width:14px;height:10px;border:1.5px solid var(--ink);background:var(--box);margin-right:6px;vertical-align:middle}
.legend i.d{border-style:dashed;background:transparent}
span.mono{font-size:11px;color:var(--muted)}
"""

JS = r"""
const pages=[...document.querySelectorAll('.page')];
function show(id){id=id||'home';if(!document.getElementById(id))id='home';pages.forEach(p=>p.classList.toggle('on',p.id===id));
 document.querySelectorAll('#side a').forEach(a=>a.classList.toggle('on',a.getAttribute('href')==='#'+id));
 const p=document.getElementById(id);render(p);window.scrollTo(0,0);}
let nDia=0;const useMermaid=!!window.mermaid&&!/[?&]static/.test(location.search);
function code(box){const b=atob(box.dataset.code);return new TextDecoder().decode(Uint8Array.from(b,c=>c.charCodeAt(0)));}
async function render(p){
 for(const box of p.querySelectorAll('.dia:not([data-done])')){box.dataset.done=1;
  if(useMermaid){try{const r=await mermaid.render('mmd'+(nDia++),code(box));const art=box.querySelector('.art');art.innerHTML=r.svg;
   if(r.bindFunctions)r.bindFunctions(art);box.dataset.drawn='mermaid';}
   catch(e){console.warn('diagram kept as a static drawing:',e&&e.message);box.dataset.drawn='static';}}
  else box.dataset.drawn='static';}
 p.querySelectorAll('.dia').forEach(zoom);}
function zoom(box){if(box.dataset.z)return;const g=box.querySelector('.art svg');if(!g)return;box.dataset.z=1;let s=1,x=0,y=0,drag=null;
 const vb=g.viewBox&&g.viewBox.baseVal,w=(vb&&vb.width)||g.getBoundingClientRect().width,h=(vb&&vb.height)||g.getBoundingClientRect().height;
 g.style.width=w+'px';g.style.height=h+'px';g.style.maxWidth='none';g.style.transformOrigin='0 0';
 const fit=Math.min(1,(box.clientWidth-30)/Math.max(w,1));box.style.height=Math.max(170,Math.min(h*fit+50,innerHeight*0.78))+'px';
 const ap=()=>g.style.transform=`translate(${x}px,${y}px) scale(${s})`;s=fit;ap();
 box.addEventListener('wheel',e=>{if(!e.ctrlKey&&!e.altKey)return;e.preventDefault();s=Math.min(4,Math.max(.15,s*(e.deltaY<0?1.1:.9)));ap();},{passive:false});
 box.addEventListener('mousedown',e=>{if(e.target.closest('a,button,.node'))return;drag=[e.clientX-x,e.clientY-y];box.style.cursor='grabbing'});
 window.addEventListener('mouseup',()=>{drag=null;box.style.cursor='grab'});
 window.addEventListener('mousemove',e=>{if(drag){x=e.clientX-drag[0];y=e.clientY-drag[1];ap();}});
 const t=box.querySelector('.tools');t.innerHTML='<button>+</button><button>−</button><button>fit</button><button>1:1</button>';
 const b=t.querySelectorAll('button');b[0].onclick=()=>{s*=1.2;ap()};b[1].onclick=()=>{s/=1.2;ap()};
 b[2].onclick=()=>{s=fit;x=0;y=0;ap()};b[3].onclick=()=>{s=1;x=0;y=0;ap()};}
function showCase(sheet,id){const d=(CASES[sheet]||{})[id];if(!d)return;const p=document.querySelector('#'+sheet+' .case-panel');
 p.innerHTML=`<div class="lbl">Message</div><h3>${d.title}</h3><div class="lbl">What it does</div><ol>${d.steps.map(s=>'<li>'+s+'</li>').join('')}</ol>`+
 (d.touches.length?`<div class="lbl">Touches</div>${d.touches.map(t=>'<span class="chip">'+t+'</span>').join('')}`:'')+
 `<div class="lbl">Sent by</div><div>${d.sent_by.join('<br>')||'<span class=note>nothing sends it as a constant</span>'}</div>`+
 `<p><a href="#${d.logic}">Open its logic &gt;</a></p>`;
 document.querySelectorAll('#'+sheet+' .list a').forEach(a=>a.classList.toggle('on',a.dataset.id===id));}
document.getElementById('q').addEventListener('input',e=>{const q=e.target.value.toLowerCase();
 document.querySelectorAll('#side a.vi').forEach(a=>a.style.display=a.textContent.toLowerCase().includes(q)?'':'none');});
document.getElementById('q').addEventListener('keydown',e=>{if(e.key!=='Enter')return;const q=e.target.value.toLowerCase();if(!q)return;
 const hits=pages.filter(p=>p.id!=='search'&&p.textContent.toLowerCase().includes(q));
 document.getElementById('hits').innerHTML=hits.length?hits.map(p=>`<li><a href="#${p.id}">${p.dataset.title}</a></li>`).join(''):'<li>No match.</li>';
 document.getElementById('qq').textContent=e.target.value;location.hash='search';});
document.querySelectorAll('.filters input').forEach(cb=>cb.addEventListener('change',()=>{const on=[...document.querySelectorAll('.filters input:checked')].map(c=>c.value);
 document.querySelectorAll('#issues tbody tr').forEach(r=>r.style.display=on.includes(r.dataset.sev)?'':'none');}));
document.getElementById('theme').onclick=()=>{localStorage.setItem('vidocs-theme',document.documentElement.classList.contains('paper')?'dark':'paper');location.reload();};
window.addEventListener('hashchange',()=>show(location.hash.slice(1)));
const paper=document.documentElement.classList.contains('paper'),css=getComputedStyle(document.documentElement),v=n=>css.getPropertyValue(n).trim();
if(useMermaid){mermaid.initialize({startOnLoad:false,securityLevel:'loose',suppressErrorRendering:true,theme:'base',maxTextSize:2000000,maxEdges:20000,
 themeVariables:{fontFamily:"'IBM Plex Mono',Consolas,monospace",fontSize:'13px',background:'transparent',primaryColor:v('--box'),primaryBorderColor:v('--ink'),
 primaryTextColor:v('--text'),lineColor:v('--ink'),secondaryColor:v('--panel'),tertiaryColor:v('--panel'),edgeLabelBackground:v('--ground'),
 clusterBkg:'transparent',clusterBorder:v('--border'),actorBkg:v('--box'),actorBorder:v('--ink'),actorTextColor:v('--text'),signalColor:v('--ink'),
 signalTextColor:v('--text'),noteBkgColor:v('--panel'),noteTextColor:v('--amber'),noteBorderColor:v('--amber'),labelBoxBkgColor:v('--box'),sequenceNumberColor:v('--ground')},
 flowchart:{htmlLabels:true,useMaxWidth:false,curve:'step',nodeSpacing:46,rankSpacing:70,padding:14}});}
(document.fonts?document.fonts.ready:Promise.resolve()).then(()=>show(location.hash.slice(1)));  // measure text with the real font
"""


MERMAID_CLASSES = ("\n  classDef loop stroke-width:1.5px"            # colours come from the theme variables
                   "\n  classDef ext fill:none,stroke-width:1.5px,stroke-dasharray:6 4")


def dia(code, note=""):
    if not code:
        return '<p class="note">Nothing to draw.</p>'
    if code.startswith("flowchart"):
        code += MERMAID_CLASSES
    if code.startswith("flowchart"):
        art = flowchart_svg(code) or diagram_list(code)
    else:
        art = sequence_list(code) if code.startswith("sequenceDiagram") else diagram_list(code)
    data = base64.b64encode(code.encode("utf-8")).decode("ascii")   # never shown as text, whatever happens
    return (f'<div class="dia" data-code="{data}"><div class="tools"></div><div class="art">{art}</div></div>'
            + (f'<p class="note">{esc(note)}</p>' if note else '')
            + '<p class="note">Drag to pan · Ctrl + wheel or the buttons to zoom · click a box to go deeper.</p>')


def sev_of(c):
    return c[:5].strip()


def crumb(*parts):
    """Breadcrumb from (title, page id) pairs; the last one is the current sheet."""
    bits = [f'<a href="#{pid}">{esc(t)}</a>' if pid else esc(t) for t, pid in parts[:-1]]
    return '<div class="crumb">' + " &gt; ".join(bits + [esc(parts[-1][0])]) + "</div>"


STAMP_SVG = ('<svg class="stamp" viewBox="0 0 200 200" fill="none" aria-label="Built by Mad G">'
             '<defs><path id="stampring" d="M100 100m-70 0a70 70 0 1 1 140 0a70 70 0 1 1 -140 0"/></defs>'
             '<circle cx="100" cy="100" r="92" style="stroke:var(--stamp)" stroke-width="3"/>'
             '<circle cx="100" cy="100" r="56" style="stroke:var(--stamp)" stroke-width="1.5"/>'
             '<text font-family="IBM Plex Mono,Consolas,monospace" font-size="14" style="fill:var(--stamp)" '
             'textLength="436" lengthAdjust="spacing"><textPath href="#stampring">BUILT BY · MAD G · LABVIEW TOOLS · '
             'EST 2026 ·</textPath></text><text x="100" y="114" text-anchor="middle" font-family="IBM Plex Sans Condensed,'
             'sans-serif" font-weight="600" font-size="42" letter-spacing="2" style="fill:var(--stamptext)">MG</text>'
             '<path d="M76 126h48" stroke="#F2B544" stroke-width="3"/></svg>')


def asset_file(name):
    """A file from assets/ next to this module, the app or inside the exe."""
    for d in (os.path.dirname(os.path.abspath(__file__)), V.app_dir(), getattr(sys, "_MEIPASS", "")):
        p = os.path.join(d, "assets", name)
        if d and os.path.isfile(p):
            return p
    return ""


def _inline_js():
    """Mermaid's code, put inside the page so the docs need no second file (file:// pages may not load one)."""
    js = mermaid_js()
    if not js:
        return ""
    with open(js, encoding="utf-8") as f:
        return f.read().replace("</script", "<\\/script")


def write_html(doc, folder):
    sh = Sheets(doc)
    project = os.path.splitext(doc.name[doc.roots[0]])[0] if doc.roots else "VI"
    date = __import__("datetime").date.today().isoformat()
    pages, cases = [], {}
    pages.append(("home", "Home", "Project home", safe_sheet(sheet_home, doc, sh, "home")))
    pages.append(("map", "System map", "System map", safe_sheet(sheet_map, doc, sh, "map")))
    for x in sh.loops:
        html, data, extra = safe_sheet(sheet_loop, doc, sh, x["sheet"], x)
        pages.append((x["sheet"], x["name"], f'{x["name"]} · level 2', html))
        cases[x["sheet"]] = data
        pages += extra
    for f, pid, title in ((page_issues, "issues", "Issues"), (page_grpc, "grpc", "gRPC"),
                          (page_architecture, "architecture", "Architecture details"), (page_flows, "flows", "All flows")):
        pages.append((pid, title, title, safe_page(f, doc, pid)))
    pages += [(doc.page[k], doc.name[k], doc.name[k], safe_page(page_vi, doc, doc.page[k], k)) for k in doc.keys]
    total = len(pages)
    body = []
    for n, (pid, title, tbtitle, html) in enumerate(pages, 1):
        stamp = STAMP_SVG.replace("stampring", f"stampring{n}")       # one id per sheet: hidden sheets keep theirs
        tb = (f'<div class="tb"><div class="tbstamp">{stamp}</div><div><small>PROJECT</small>{esc(project)}</div>'
              f'<div><small>TITLE</small>{esc(tbtitle)}</div><div><small>BUILT BY</small>{esc(V.AUTHOR)}</div><div><small>REV</small>{esc(V.VERSION.rsplit(".", 1)[0])}</div>'
              f'<div><small>SHEET</small>{n} / {total}</div><div><small>DATE</small>{date}</div></div>')
        if 'class="crumb"' not in html[:600]:                # reference pages: add a breadcrumb
            j = html.find(">") + 1
            html = html[:j] + crumb(("Home", "home"), (title, "")) + html[j:]
        i = html.rfind("</section>")
        body.append(html[:i] + tb + html[i:] if i >= 0 else html)
    body.append('<section class="page" id="search" data-title="Search"><div class="crumb"><a href="#home">Home</a> &gt; Search</div>'
                '<h2>Search: <span id="qq"></span></h2><ul id="hits"></ul></section>')
    nav = ['<div class="grp">OVERVIEW</div><a href="#home">Home</a><a href="#map">System map</a>',
           '<div class="grp">LOOPS</div>'] + [f'<a href="#{x["sheet"]}">{esc(x["name"])}</a>' for x in sh.loops]
    nav += ['<div class="grp">REVIEW</div><a href="#issues">Issues</a><a href="#grpc">gRPC</a>',
            '<div class="grp">REFERENCE</div><a href="#architecture">Architecture details</a><a href="#flows">All flows</a>',
            '<div class="grp">ALL VIS</div>']
    nav += [f'<a class="vi" href="#{doc.page[k]}">{esc(doc.name[k])}</a>' for k in sorted(doc.keys, key=lambda k: doc.name[k].lower())]
    out = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{esc(project)} · design notes</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><link rel="icon" href="icon.png">
<script>if(localStorage.getItem('vidocs-theme')==='paper')document.documentElement.classList.add('paper');</script>
<style>{CSS}</style><noscript><style>.page{{display:block;border-bottom:1px solid var(--border);padding-bottom:30px}}</style></noscript>
<script>{_inline_js()}</script></head><body>
<header id="top"><img class="logo" src="icon.png" alt="" width="24" height="24"><div class="word">VI EXPORTER</div><div class="proj">{esc(project)} · {esc(doc.data.get('app', ''))}</div>
<input id="q" placeholder="filter VIs · Enter searches every sheet"><button id="theme">dark / paper</button></header>
<nav id="side">{''.join(nav)}</nav><main id="main">{''.join(body)}</main>
<script>const CASES={json.dumps(cases)};</script><script>{JS}</script></body></html>"""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    stale = os.path.join(folder, MERMAID)            # older builds kept it as a separate file
    if os.path.isfile(stale):
        os.remove(stale)
    os.makedirs(os.path.join(folder, "fonts"), exist_ok=True)
    for name in FONT_FILES:
        src = vendor_file(name)
        if src:
            shutil.copyfile(src, os.path.join(folder, "fonts", name))
    if asset_file("icon_64.png"):
        shutil.copyfile(asset_file("icon_64.png"), os.path.join(folder, "icon.png"))
    return path


def safe_sheet(fn, doc, sh, pid, *args):
    """A sheet; if building it fails, a sheet that says so (and empty extras)."""
    try:
        return fn(doc, sh, *args)
    except Exception as e:
        html = (f'<section class="page" id="{pid}" data-title="{esc(pid)}"><h2>{esc(pid)}</h2>'
                f'<p class="WARN">This sheet could not be built: {esc(type(e).__name__)}: {esc(e)}</p></section>')
        return (html, {}, []) if args else html


def safe_page(fn, doc, pid, *args):
    """A page; if building it fails, a page that says so instead of stopping the whole build."""
    try:
        return fn(doc, *args)
    except Exception as e:
        title = doc.name.get(args[0], pid) if args else pid.title()
        return (f'<section class="page" id="{pid}" data-title="{esc(title)}"><h2>{esc(title)}</h2>'
                f'<p class="WARN">This page could not be built: {esc(type(e).__name__)}: {esc(e)}</p></section>')


def top_issues(doc, n=5):
    rows = [(k, c) for k, c in doc.all_checks() if sev_of(c) in ("WARN", "CHECK")]
    rows.sort(key=lambda r: sev_of(r[1]) != "WARN")
    return rows[:n]


def sheet_home(doc, sh):
    sev = Counter(sev_of(c) for _, c in doc.all_checks())
    chans = [c for c in doc.comm if not c["name"].startswith(("?", "("))]
    msgs = len({m for c in chans for s in c["senders"] for m in s["messages"]})
    root = doc.name[doc.roots[0]] if doc.roots else "?"
    figs = [(len(doc.keys), "VIs", ""), (len(sh.loops), "loops in parallel", ""),
            (f"{msgs} · {len(chans)}", "messages · channels", ""),
            (sev.get("WARN", 0) + sev.get("CHECK", 0), f"to look at ({sev.get('WARN', 0)} warnings)", "amber")]
    issues = "".join(f'<li><span class="chip {sev_of(c)}">{sev_of(c)}</span> {esc(c[5:].strip()[:160])}'
                     f'{" <span class=note>· " + doc.link(k) + "</span>" if k else ""}</li>' for k, c in top_issues(doc)) \
        or "<li>Nothing flagged.</li>"
    return f"""<section class="page" id="home" data-title="Home"><div class="crumb">Home</div>
<div class="lbl">Sheet 1 · project home</div><h1>{esc(os.path.splitext(root)[0])}</h1>
<div class="sub">{esc(root)} and {len(doc.keys) - 1} subVIs · exported {esc(doc.data.get('app', ''))}</div>
<div class="figs">{''.join(f'<div class="fig {c}"><b>{v}</b><span>{esc(t)}</span></div>' for v, t, c in figs)}</div>
<div class="cols"><div><div class="lbl">How it works, in five lines</div><div class="panel"><ol class="five">
{''.join(f'<li>{esc(x)}</li>' for x in sh.five_lines()) or '<li>No parallel loops found.</li>'}</ol></div>
<p><a class="btn primary" href="#map">Open the system map →</a> <a class="btn" href="#issues">All issues</a> <a class="btn" href="#architecture">Architecture details</a></p></div>
<div><div class="lbl">Worth a look</div><div class="panel"><ul style="padding-left:18px;margin:0">{issues}</ul></div>
<div class="lbl">Also in these notes</div><div class="panel note">Every VI has a reference page with its inputs, outputs, logic block diagram and checks (left panel, ALL VIS). Use dark / paper at the top right to switch the theme.</div></div></div></section>"""


def sheet_map(doc, sh):
    plain = [f'{len(sh.loops)} loop{"s" if len(sh.loops) != 1 else ""} run at the same time.']
    for x in sh.loops[:3]:
        plain.append(f'The {_lower(x["name"])} {_lower(x["line"])}')
    watch = "".join(f'<li><span class="chip {sev_of(c)}">{sev_of(c)}</span> {esc(c[5:].strip()[:120])}</li>'
                    for _, c in top_issues(doc, 3)) or "<li>Nothing flagged.</li>"
    return f"""<section class="page" id="map" data-title="System map">{crumb(("Home", "home"), ("System map", ""))}
<div class="lbl">Sheet 2 · system map · level 1</div><h2>What runs, and how the parts talk</h2>
{dia(sh.map_chart())}<div class="row3"><div>
<div class="lbl">Legend</div><div class="panel legend"><div><i></i>a loop (click to open it)</div><div><i class="d"></i>outside the program</div>
<div><span></span>queue, notifier or event</div><div><span class="d"></span>hardware, files, operator</div></div></div>
<div><div class="lbl">In plain words</div><div class="panel">{' '.join(esc(p) for p in plain)}</div>
</div><div><div class="lbl">Watch for</div><div class="panel"><ul style="padding-left:18px;margin:0">{watch}</ul></div></div></div></section>"""


def sheet_loop(doc, sh, x):
    chart, cases, operator, never = sh.loop_detail(x)
    extra, data = [], {}
    crumbs = (("Home", "home"), ("System map", "map"), (x["name"], ""))
    body = [f'<section class="page" id="{x["sheet"]}" data-title="{esc(x["name"])}">{crumb(*crumbs)}',
            f'<div class="lbl">Sheet · inside a loop · level 2</div><h2>{esc(x["name"])}</h2>',
            f'<div class="sub">{esc(x["vi"])} {esc(x["tag"])} · {esc(x["paced"])}</div><p>{esc(x["line"])}</p>']
    if cases:
        body.append('<div class="cols"><div>')
        if chart:
            body.append('<div class="lbl">Main path · which message queues which next</div>' + dia(chart))
        if operator:
            body.append('<div class="lbl">Also handled, when the operator or another loop asks</div><div class="list">' +
                        "".join(f'<a data-id="{c["id"]}" onclick="showCase(\'{x["sheet"]}\',\'{c["id"]}\')">{esc(c["title"])}</a>'
                                for c in operator) + "</div>")
        if never:
            body.append('<div class="never">NEVER SENT · ' + ", ".join(esc(c["title"]) for c in never) +
                        ' · no part of the exported code sends these as a constant (dead code, or the name is built at run time).</div>')
        body.append('</div><div><div class="panel case-panel" id="case-panel"><div class="lbl">Message</div>'
                    '<p class="note">Click a message box or button to see what it does.</p></div></div></div>')
        s = sh._case_struct.get(x["id"])
        for c in cases:
            data[c["id"]] = {"title": esc(c["title"]), "steps": [esc(t) for t in c["steps"]] or ["(empty case)"],
                             "touches": c["touches"], "sent_by": [esc(t) for t in dict.fromkeys(c["sent_by"])],
                             "logic": c["logic"]}
            extra.append((c["logic"], c["title"], f'{x["name"]} · {c["title"]}',
                          safe_page(sheet_case, doc, c["logic"], c["logic"], sh, x, c, s)))
    else:
        body.append('<div class="lbl">One pass of the loop</div>' + dia(chart))
        if x["id"] != "G":
            body.append(f'<p><a href="#{doc.page[x["key"]]}">Open the logic of {esc(x["vi"])} &gt;</a></p>')
    body.append("</section>")
    return "".join(body), data, extra


def _case_outline(doc, k, s, i):
    """The exporter's outline lines for one frame of structure s."""
    lines = V.outline(doc.model(k), doc.ctx.describer(k))
    title = "[" + V.frame_title(s, i) + "]"
    start = next((n for n, ln in enumerate(lines) if ln.strip().startswith(s.tag + " ")), None)
    if start is None:
        return ""
    n = next((n for n in range(start, len(lines)) if lines[n].strip() == title), None)
    if n is None:
        return ""
    ind = len(lines[n]) - len(lines[n].lstrip())
    out = [lines[n]]
    for ln in lines[n + 1:]:
        if len(ln) - len(ln.lstrip()) <= ind and ln.strip():
            break
        out.append(ln)
    return "\n".join(x[ind:] for x in out)


def sheet_case(doc, pid, sh, x, c, s):
    k = x["key"]
    crumbs = (("Home", "home"), ("System map", "map"), (x["name"], x["sheet"]), (c["title"], ""))
    chart, io, raw = "", "", ""
    if s is not None and c["index"] < len(s.frames):
        chart = Logic(doc, k).chart_frame(s, c["index"], f'"{c["title"]}" arrives')
        raw = _case_outline(doc, k, s, c["index"])
        ins, outs = [], []
        for ln in raw.split("\n")[1:]:
            m = re.match(r"\s*(.+?) -> (.+?)\s+<([^<>]+)>\s*$", ln)
            if not m:
                continue
            if m.group(1).startswith(('"', "SR ")) or " (per element" in m.group(1):
                ins.append(f"{m.group(1)}  <{m.group(3)}>")
            if m.group(2).startswith(('"', "SR ")) or " out " in m.group(2):
                outs.append(f"{m.group(2)}  <{m.group(3)}>")
        io = ('<div class="lbl">Data in</div><pre>' + esc("\n".join(dict.fromkeys(ins)) or "none") + '</pre>'
              '<div class="lbl">Data out</div><pre>' + esc("\n".join(dict.fromkeys(outs)) or "none") + '</pre>')
    return (f'<section class="page" id="{pid}" data-title="{esc(c["title"])}">{crumb(*crumbs)}'
            f'<div class="lbl">Sheet · one step\'s logic · level 3</div><h2>{esc(c["title"])}</h2>'
            f'<div class="sub">{esc(x["vi"])} · {esc(x["name"])} · {esc(c["raw"])}</div>'
            f'<div class="cols"><div>{dia(chart)}<p><a href="#{doc.page[k]}">Full reference page of {esc(x["vi"])} &gt;</a></p></div>'
            f'<div>{io}<div class="lbl">For reviewers · raw outline</div><pre>{esc(raw) or "not found"}</pre></div></div></section>')


def page_architecture(doc):
    pats = ''.join(f'<tr><td><b>{esc(p)}</b></td><td>{esc(e)}</td></tr>' for p, e in doc.patterns) or \
        '<tr><td colspan="2">No known pattern found.</td></tr>'
    loops = ''.join(f'<tr><td>{doc.link(x["key"], x["vi"])}</td><td>{esc(x["loop"])}</td><td>{esc(x["role"])}</td>'
                    f'<td>{esc(x["rate"])}</td><td>{esc("; ".join(f"{k}: {V._short(v, 2)}" for k, v in x["work"].items() if k not in ("opens", "closes")))}</td></tr>'
                    for x in doc.loops) or '<tr><td colspan="5">No While Loops.</td></tr>'
    cg, any_ = comm_graph(doc)
    cg2, cut = call_graph(doc)
    mg, ngroups = module_graph(doc)
    chans = ''.join(f'<tr><td>{esc(c["kind"])}</td><td>{esc(c["name"])}</td><td>{len(c["senders"])}</td>'
                    f'<td>{len(c["receivers"])}</td><td>{esc(V._short(c["created"], 1))}</td></tr>' for c in doc.comm)
    return f"""<section class="page" id="architecture" data-title="Architecture"><h2>Architectural design</h2>
<h3>Design patterns found</h3><table><tr><th>Pattern</th><th>Evidence</th></tr>{pats}</table>
<h3>Parallel loops</h3><table><tr><th>VI</th><th>Loop</th><th>Role</th><th>Pace</th><th>Every iteration</th></tr>{loops}</table>
<h3>Communication between loops</h3>{dia(cg) if any_ else '<p class="note">No queues, notifiers, user events or gRPC links found.</p>'}
<details><summary>All channels ({len(doc.comm)})</summary><table><tr><th>Kind</th><th>Name</th><th>Send points</th><th>Receive points</th><th>Created</th></tr>{chans}</table></details>
<h3>Call tree</h3>{dia(cg2, 'Only the first levels are drawn (large hierarchy).' if cut else '')}
<h3>Modules (folders)</h3>{dia(mg) if ngroups > 1 else '<p class="note">All VIs are in one folder.</p>'}
</section>"""


def page_flows(doc):
    parts = ['<section class="page" id="flows" data-title="Flows"><h2>Flows</h2><h3>Startup → run → shutdown</h3>',
             dia(lifecycle(doc))]
    n = 0
    for c in doc.comm:
        for h in c.get("handlers", []):
            n += 1
            parts.append(f'<h3>Message flow: {esc(c["kind"])} {esc(c["name"])} → {esc(h["structure"])}</h3>')
            parts.append(dia(message_flow(c, h), "Arrows are messages; a case that sends a message points at the "
                                                 "case that handles it."))
    if not n:
        parts.append('<p class="note">No message handlers found.</p>')
    g = grpc_flow(doc)
    if g:
        parts += ['<h3>gRPC request flow</h3>', dia(g)]
    parts.append("</section>")
    return "".join(parts)


def page_grpc(doc):
    g = doc.grpc or {}
    if not g.get("services") and not g.get("clients"):
        return '<section class="page" id="grpc" data-title="gRPC"><h2>gRPC</h2><p>No .proto file and no grpc-labview VIs found.</p></section>'
    rows = ''.join(f'<tr><td><b>{esc(e["rpc"])}</b><br><span class="note">{esc(e["kind"])}</span></td>'
                   f'<td>{esc(e["request"])}<br><span class="note">{esc(", ".join(e["request_fields"]))}</span></td>'
                   f'<td>{esc(e["response"])}<br><span class="note">{esc(", ".join(e["response_fields"]))}</span></td>'
                   f'<td>{"<br>".join(esc(h["at"]) + "<br><span class=note>" + esc(h["does"]) + "</span>" for h in e["handlers"]) or "<b class=WARN>no handler</b>"}</td></tr>'
                   for e in g.get("services", []))
    checks = ''.join(f'<li><span class="sev {sev_of(c)}">{sev_of(c)}</span> {esc(c[5:].strip())}</li>' for c in g.get("checks", []))
    return f"""<section class="page" id="grpc" data-title="gRPC"><h2>gRPC</h2>
<table><tr><th>RPC</th><th>Request</th><th>Response</th><th>Handled by</th></tr>{rows}</table>
<h3>gRPC checks</h3><ul>{checks or '<li>None.</li>'}</ul></section>"""


def page_issues(doc):
    rows = []
    for k, c in doc.all_checks():
        s = sev_of(c)
        if s not in ("WARN", "CHECK"):
            continue
        where = doc.link(k) if k else "communication / gRPC"
        rows.append(f'<tr data-sev="{s}"><td class="sev {s}">{s}</td><td>{where}</td><td>{esc(c[5:].strip())}</td>'
                    f'<td>{esc(fix_for(c))}</td></tr>')
    return f"""<section class="page" id="issues" data-title="Issues"><h2>Issues</h2>
<p class="filters"><label><input type="checkbox" value="WARN" checked> WARN (likely problem)</label>
<label><input type="checkbox" value="CHECK" checked> CHECK (worth a look)</label></p>
<table id="issues"><thead><tr><th></th><th>Where</th><th>Finding</th><th>Suggested fix</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan="4">Nothing flagged.</td></tr>'}</tbody></table></section>"""


def page_vi(doc, k):
    r = doc.rec[k]
    p = r.get("props") or {}
    ctl = V.parse_controls(r.get("print", ""))
    io = ''.join(f'<tr><td>{"output" if c["indicator"] else "input"}</td><td>{esc(c["name"])}</td><td>{esc(c["type"])}</td></tr>'
                 for c in ctl) or '<tr><td colspan="3">none</td></tr>'
    clusters = "\n".join(V.cluster_block(r, ctl))
    loops = [x for x in doc.loops if x["key"] == k]
    checks = doc.checks.get(k, [])
    try:
        logic_chart = Logic(doc, k).chart()
    except Exception as e:
        logic_chart = ""
        checks = checks + [f"INFO  logic diagram failed: {e}"]
    try:
        outline = V.summarize(r, doc.ctx)
    except Exception as e:
        outline = f"outline failed: {e}"
    desc = " ".join(V._str(p.get("Description")).split())
    return f"""<section class="page" id="{doc.page[k]}" data-title="{esc(doc.name[k])}"><h2>{esc(doc.name[k])}</h2>
<div class="card"><b>Purpose:</b> {esc(desc) or '<span class="note">no description in the VI</span>'}<br>
<b>Settings:</b> {esc(V.settings_line(p))}<br><b>Path:</b> <span class="note">{esc(r.get('path', ''))}</span><br>
<b>Called by:</b> {', '.join(doc.link(c) for c in doc.callers[k]) or 'top level'}<br>
<b>Calls:</b> {', '.join(doc.link(c) for c in doc.calls[k]) or '<span class="note">no exported subVIs</span>'}</div>
<h3>Inputs and outputs</h3><table><tr><th></th><th>Name</th><th>Type</th></tr>{io}</table>
{f'<details><summary>Cluster contents</summary><pre>{esc(clusters)}</pre></details>' if clusters else ''}
<h3>Logic block diagram</h3>{dia(logic_chart)}
{'<h3>Loops</h3><ul>' + ''.join(f'<li><b>{esc(x["loop"])}</b> ({esc(x["role"])}): {esc(x["rate"])}</li>' for x in loops) + '</ul>' if loops else ''}
<h3>Checks</h3><ul>{''.join(f'<li><span class="sev {sev_of(c)}">{sev_of(c)}</span> {esc(c[5:].strip())}</li>' for c in checks) or '<li>Nothing flagged.</li>'}</ul>
<details><summary>Full outline (LOGIC)</summary><pre>{esc(outline)}</pre></details></section>"""


# ---------------------------------------------------------------- Markdown
def write_markdown(doc, folder):
    out = [f"# {doc.name[doc.roots[0]] if doc.roots else 'VI'} documentation", "",
           f"_{doc.data.get('app', '')} · {V.CREDIT}_", "", "## Overview", ""]
    out += [f"- {x}" for x in doc.summary()] + ["", "### Call tree", "", "```mermaid", call_graph(doc)[0], "```", ""]
    out += ["## Architecture", "", "| Pattern | Evidence |", "|---|---|"]
    out += [f"| {p} | {e.replace('|', '/')} |" for p, e in doc.patterns] + [""]
    out += ["### Parallel loops", "", "| VI | Loop | Role | Pace |", "|---|---|---|---|"]
    out += [f"| {x['vi']} | {x['loop']} | {x['role']} | {x['rate'].replace('|', '/')} |" for x in doc.loops] + [""]
    cg, any_ = comm_graph(doc)
    if any_:
        out += ["### Communication", "", "```mermaid", cg, "```", ""]
    out += ["## Flows", "", "```mermaid", lifecycle(doc) or "flowchart LR\n  a[no message handler]", "```", ""]
    for c in doc.comm:
        for h in c.get("handlers", []):
            out += [f"### {c['kind']} {c['name']} → {h['structure']}", "", "```mermaid", message_flow(c, h), "```", ""]
    g = grpc_flow(doc)
    if g:
        out += ["### gRPC", "", "```mermaid", g, "```", ""]
    out += ["## Issues", "", "| | Where | Finding | Fix |", "|---|---|---|---|"]
    for k, c in doc.all_checks():
        if sev_of(c) in ("WARN", "CHECK"):
            out.append(f"| {sev_of(c)} | {doc.name[k] if k else 'communication/gRPC'} | "
                       f"{c[5:].strip().replace('|', '/')} | {fix_for(c)} |")
    out.append("")
    for k in doc.keys:
        out += [f"## {doc.name[k]}", "", "```mermaid", Logic(doc, k).chart() or "flowchart TD\n  a[no diagram]", "```",
                "", "```", V.summarize(doc.rec[k], doc.ctx), "```", ""]
    path = os.path.join(folder, "docs.md")
    os.makedirs(folder, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))
    return path


def generate(json_path, folder, markdown=True):
    """vi_export.json -> folder/index.html (+ mermaid.min.js, docs.md). Returns the index path."""
    data, ctx = load(json_path)
    doc = Doc(data, ctx)
    path = write_html(doc, folder)
    if markdown:
        write_markdown(doc, folder)
    return path


def main():
    if len(sys.argv) < 3:
        sys.exit("usage: python vi_docs.py <vi_export.json> <output folder>")
    print(generate(sys.argv[1], sys.argv[2]))


if __name__ == "__main__":
    main()
