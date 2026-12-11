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
        return V._short(names, 4) if names else f"{len(nodes)} node(s)"

    def body(self, diag, prev, depth):
        """Chain the diagram's actions and structures after node prev; returns the last node id."""
        act = self.actions(diag)
        if act:
            a = self.new()
            self.lines.append(f'  {a}["{lab(act, 90)}"]')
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
                    self.lines.append(f"  {dec} --> {entry}")
                    last = self.body(f, entry, depth + 1)
                else:
                    last = self.new()
                    does = self.comm.case_summary(self.k, self.m, self.d, f)
                    self.lines.append(f'  {last}["{lab(title, 50)}<br/><small>{lab(does, 90)}</small>"]')
                    self.lines.append(f"  {dec} --> {last}")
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


# ---------------------------------------------------------------- HTML
CSS = r"""
:root{--bg:#f7f8fa;--panel:#fff;--text:#1d2330;--muted:#5d6675;--line:#dde1e7;--accent:#1f6feb;
--warn:#c62828;--check:#b26a00;--info:#1565c0;--code:#f1f3f6}
html.dark{--bg:#14171c;--panel:#1b1f26;--text:#e6e9ee;--muted:#9aa3b0;--line:#2c323c;--accent:#58a6ff;
--warn:#ff6b6b;--check:#f0b429;--info:#6cb6ff;--code:#11151a}
*{box-sizing:border-box}body{margin:0;font:14px/1.55 "Segoe UI",system-ui,sans-serif;background:var(--bg);color:var(--text)}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
#side{position:fixed;top:0;left:0;bottom:0;width:280px;background:var(--panel);border-right:1px solid var(--line);display:flex;flex-direction:column}
#side header{padding:16px 16px 8px}#side h1{font-size:17px;margin:0}#side .sub{color:var(--muted);font-size:12px}
#search{margin:8px 16px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--text)}
#nav{overflow:auto;padding:0 8px 16px;flex:1}#nav a{display:block;padding:4px 10px;border-radius:5px;color:var(--text)}
#nav a.on,#nav a:hover{background:var(--bg);text-decoration:none}#nav .grp{margin:12px 10px 4px;color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.06em}
#main{margin-left:280px;padding:24px 36px;max-width:1400px}
.page{display:none}.page.on{display:block}h2{margin-top:0;font-size:24px}h3{margin-top:28px;font-size:17px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:14px 18px;margin:12px 0}
.stats{display:flex;gap:12px;flex-wrap:wrap}.stat{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:10px 16px;min-width:120px}
.stat b{display:block;font-size:22px}.stat span{color:var(--muted);font-size:12px}
table{border-collapse:collapse;width:100%;background:var(--panel)}th,td{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--muted);font-weight:600;font-size:12px}td:first-child{white-space:nowrap}
.sev{font-weight:700;font-size:12px}.WARN{color:var(--warn)}.CHECK{color:var(--check)}.INFO{color:var(--info)}
pre{background:var(--code);border:1px solid var(--line);border-radius:6px;padding:10px;overflow:auto;font:12px/1.45 Consolas,monospace}
details>summary{cursor:pointer;color:var(--accent);margin:8px 0}
.dia{position:relative;background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow:hidden;min-height:120px;cursor:grab}
.dia .tools{position:absolute;right:8px;top:8px;z-index:2;display:flex;gap:4px}
.dia .tools button,#theme{border:1px solid var(--line);background:var(--panel);color:var(--text);border-radius:5px;padding:2px 8px;cursor:pointer}
.dia .mermaid{margin:0;padding:12px;background:none;border:0;overflow:visible}
.note{color:var(--muted);font-size:12px}.filters label{margin-right:12px}
#theme{margin:0 16px 8px}
"""

JS = r"""
const pages=[...document.querySelectorAll('.page')];
function show(id){id=id||'overview';pages.forEach(p=>p.classList.toggle('on',p.id===id));
 document.querySelectorAll('#nav a').forEach(a=>a.classList.toggle('on',a.getAttribute('href')==='#'+id));
 const p=document.getElementById(id);if(p){render(p);window.scrollTo(0,0);}}
async function render(p){const ds=[...p.querySelectorAll('.mermaid:not([data-processed])')];
 if(!ds.length||!window.mermaid)return;try{await mermaid.run({nodes:ds});}catch(e){console.error(e);}
 p.querySelectorAll('.dia').forEach(zoom);}
function zoom(box){if(box.dataset.z)return;const g=box.querySelector('.mermaid svg');if(!g)return;box.dataset.z=1;let s=1,x=0,y=0,drag=null;
 const ap=()=>g.style.transform=`translate(${x}px,${y}px) scale(${s})`;
 box.addEventListener('wheel',e=>{if(!e.ctrlKey&&!e.altKey)return;e.preventDefault();s=Math.min(4,Math.max(.2,s*(e.deltaY<0?1.1:.9)));ap();},{passive:false});
 box.addEventListener('mousedown',e=>{if(e.target.closest('a,button'))return;drag=[e.clientX-x,e.clientY-y];box.style.cursor='grabbing'});
 window.addEventListener('mouseup',()=>{drag=null;box.style.cursor='grab'});
 window.addEventListener('mousemove',e=>{if(drag){x=e.clientX-drag[0];y=e.clientY-drag[1];ap();}});
 const vb=g.viewBox&&g.viewBox.baseVal,w=(vb&&vb.width)||g.getBoundingClientRect().width,h=(vb&&vb.height)||g.getBoundingClientRect().height;
 g.style.width=w+'px';g.style.height=h+'px';g.style.maxWidth='none';g.style.transformOrigin='0 0';
 const fit=Math.min(1,(box.clientWidth-30)/Math.max(w,1));box.style.height=Math.max(160,Math.min(h*fit+50,innerHeight*0.8))+'px';
 s=fit;ap();
 const t=box.querySelector('.tools');t.innerHTML='<button>+</button><button>−</button><button>fit</button><button>1:1</button>';
 const b=t.querySelectorAll('button');b[0].onclick=()=>{s*=1.2;ap()};b[1].onclick=()=>{s/=1.2;ap()};
 b[2].onclick=()=>{s=fit;x=0;y=0;ap()};b[3].onclick=()=>{s=1;x=0;y=0;ap()};}
document.getElementById('search').addEventListener('input',e=>{const q=e.target.value.toLowerCase();
 document.querySelectorAll('#nav a.vi').forEach(a=>a.style.display=a.textContent.toLowerCase().includes(q)?'':'none');});
document.getElementById('search').addEventListener('keydown',e=>{if(e.key!=='Enter')return;const q=e.target.value.toLowerCase();if(!q)return;
 const hits=pages.filter(p=>p.id!=='search'&&p.textContent.toLowerCase().includes(q));
 document.getElementById('hits').innerHTML=hits.length?hits.map(p=>`<li><a href="#${p.id}">${p.dataset.title}</a></li>`).join(''):'<li>No match.</li>';
 document.getElementById('q').textContent=e.target.value;location.hash='search';});
document.querySelectorAll('.filters input').forEach(cb=>cb.addEventListener('change',()=>{const on=[...document.querySelectorAll('.filters input:checked')].map(c=>c.value);
 document.querySelectorAll('#issues tbody tr').forEach(r=>r.style.display=on.includes(r.dataset.sev)?'':'none');}));
document.getElementById('theme').onclick=()=>{localStorage.setItem('vidocs-theme',document.documentElement.classList.contains('dark')?'light':'dark');location.reload();};
window.addEventListener('hashchange',()=>show(location.hash.slice(1)));
const dark=document.documentElement.classList.contains('dark');
if(window.mermaid){mermaid.initialize({startOnLoad:false,securityLevel:'loose',theme:dark?'dark':'default',maxTextSize:2000000,maxEdges:20000,flowchart:{htmlLabels:true,useMaxWidth:false}});}
show(location.hash.slice(1));
"""


def dia(code, note=""):
    if not code:
        return '<p class="note">Nothing to draw.</p>'
    return (f'<div class="dia"><div class="tools"></div><pre class="mermaid">{esc(code)}</pre></div>'
            + (f'<p class="note">{esc(note)}</p>' if note else '')
            + '<p class="note">Drag to pan, Ctrl+wheel or the buttons to zoom. Click a VI to open its page.</p>')


def sev_of(c):
    return c[:5].strip()


def write_html(doc, folder):
    title = f"{doc.name[doc.roots[0]] if doc.roots else 'VI'} documentation"
    nav = ['<a href="#overview">Overview</a>', '<a href="#architecture">Architecture</a>',
           '<a href="#flows">Flows</a>', '<a href="#grpc">gRPC</a>', '<a href="#issues">Issues</a>',
           '<div class="grp">VIs</div>']
    nav += [f'<a class="vi" href="#{doc.page[k]}">{esc(doc.name[k])}</a>' for k in
            sorted(doc.keys, key=lambda k: doc.name[k].lower())]
    pages = [safe_page(f, doc, pid) for f, pid in ((page_overview, "overview"), (page_architecture, "architecture"),
                                                  (page_flows, "flows"), (page_grpc, "grpc"), (page_issues, "issues"))]
    pages.append('<section class="page" id="search" data-title="Search"><h2>Search: <span id="q"></span></h2><ul id="hits"></ul></section>')
    pages += [safe_page(page_vi, doc, doc.page[k], k) for k in doc.keys]
    out = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>{esc(title)}</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<script>if((localStorage.getItem('vidocs-theme')||(matchMedia('(prefers-color-scheme: dark)').matches?'dark':'light'))==='dark')document.documentElement.classList.add('dark');</script>
<style>{CSS}</style><script src="{MERMAID}"></script></head><body>
<nav id="side"><header><h1>{esc(title)}</h1><div class="sub">{esc(doc.data.get('app', ''))} · {V.CREDIT}</div></header>
<input id="search" placeholder="Filter VIs, Enter = search all pages"><button id="theme">Light / dark</button>
<div id="nav">{''.join(nav)}</div></nav><main id="main">{''.join(pages)}</main><script>{JS}</script></body></html>"""
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, "index.html")
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    js = mermaid_js()
    if js:
        shutil.copyfile(js, os.path.join(folder, MERMAID))
    return path


def safe_page(fn, doc, pid, *args):
    """A page; if building it fails, a page that says so instead of stopping the whole build."""
    try:
        return fn(doc, *args)
    except Exception as e:
        title = doc.name.get(args[0], pid) if args else pid.title()
        return (f'<section class="page" id="{pid}" data-title="{esc(title)}"><h2>{esc(title)}</h2>'
                f'<p class="WARN">This page could not be built: {esc(type(e).__name__)}: {esc(e)}</p></section>')


def page_overview(doc):
    nodes = sum(sum(1 for o in doc.model(k).objs if o.tag and not o.is_structure) for k in doc.keys if doc.model(k))
    sev = Counter(sev_of(c) for _, c in doc.all_checks())
    stats = [("VIs", len(doc.keys)), ("nodes", nodes), ("parallel loops", len(doc.loops)),
             ("WARN", sev.get("WARN", 0)), ("CHECK", sev.get("CHECK", 0)), ("errors", len(doc.ctx.errors))]
    cg, cut = call_graph(doc)
    mg, ngroups = module_graph(doc)
    return f"""<section class="page" id="overview" data-title="Overview"><h2>Overview</h2>
<div class="stats">{''.join(f'<div class="stat"><b>{v}</b><span>{esc(n)}</span></div>' for n, v in stats)}</div>
<h3>What the application does</h3><div class="card"><ul>{''.join(f'<li>{esc(x)}</li>' for x in doc.summary())}</ul>
<p class="note">Inferred from VI names, descriptions, front panels, messages and the nodes used.</p></div>
<h3>Top-level VI{'s' if len(doc.roots) > 1 else ''}</h3><p>{', '.join(doc.link(k) for k in doc.roots)}</p>
<h3>Call tree</h3>{dia(cg, 'Only the first levels are drawn (large hierarchy).' if cut else '')}
<h3>Modules (folders)</h3>{dia(mg) if ngroups > 1 else '<p class="note">All VIs are in one folder.</p>'}</section>"""


def page_architecture(doc):
    pats = ''.join(f'<tr><td><b>{esc(p)}</b></td><td>{esc(e)}</td></tr>' for p, e in doc.patterns) or \
        '<tr><td colspan="2">No known pattern found.</td></tr>'
    loops = ''.join(f'<tr><td>{doc.link(x["key"], x["vi"])}</td><td>{esc(x["loop"])}</td><td>{esc(x["role"])}</td>'
                    f'<td>{esc(x["rate"])}</td><td>{esc("; ".join(f"{k}: {V._short(v, 2)}" for k, v in x["work"].items() if k not in ("opens", "closes")))}</td></tr>'
                    for x in doc.loops) or '<tr><td colspan="5">No While Loops.</td></tr>'
    cg, any_ = comm_graph(doc)
    chans = ''.join(f'<tr><td>{esc(c["kind"])}</td><td>{esc(c["name"])}</td><td>{len(c["senders"])}</td>'
                    f'<td>{len(c["receivers"])}</td><td>{esc(V._short(c["created"], 1))}</td></tr>' for c in doc.comm)
    return f"""<section class="page" id="architecture" data-title="Architecture"><h2>Architectural design</h2>
<h3>Design patterns found</h3><table><tr><th>Pattern</th><th>Evidence</th></tr>{pats}</table>
<h3>Parallel loops</h3><table><tr><th>VI</th><th>Loop</th><th>Role</th><th>Pace</th><th>Every iteration</th></tr>{loops}</table>
<h3>Communication between loops</h3>{dia(cg) if any_ else '<p class="note">No queues, notifiers, user events or gRPC links found.</p>'}
<details><summary>All channels ({len(doc.comm)})</summary><table><tr><th>Kind</th><th>Name</th><th>Send points</th><th>Receive points</th><th>Created</th></tr>{chans}</table></details>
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
