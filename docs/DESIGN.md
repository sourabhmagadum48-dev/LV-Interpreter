# VI Exporter — design notes

These notes explain how VI Exporter v3.2 reads a block diagram, what the LabVIEW data means, how the cross-VI checks work, and how to rebuild the two helper VIs.

## Pipeline
1. Python connects to `LabVIEW.Application` through ActiveX (pywin32). Every call is a raw IDispatch `Invoke` (a method call or a property get), so no type-library cache is involved.
2. The VI's ActiveX properties give its settings: `VIType`, `IsReentrant`, `ReentrancyType`, `ExecPriority`, `PreferredExecSystem`, `AllowDebugging`, `ExecInlining` and `Description`.
3. `PrintVIToText(path, False, 4)` gives the controls and indicators with their data types.
4. `VD_Objects.vi` runs and returns indicator **Objects**: one row of 11 fields per GObject on the block diagram.
5. `VD_Wires.vi` runs and returns indicator **Wires**: one row per wire, with 7 fields for each terminal the wire joins.
6. Frame names come from NI's `vi.lib\Utility\traverseref.llb\Traverse for GObjects.vi`, run with Class Name "MultiFrameStructure" and target BD. Its output feeds `resource\plugins\PopupMenus\edit time panel and diagram\Rearrange Cases.llb\RC_Get Frame Names from Multiframe Structure.vi`.
7. For every non-library typedef (`.ctl`) in the VI's *List of SubVIs*, Python prints the typedef to text too, so clusters can be named after their typedef.
8. Python rebuilds each diagram as a tree from the UID and owner-UID links, and maps wires to objects by terminal UID. It follows data through tunnels and shortens each terminal's type XML to a short name. It then prints the outline and runs the checks, using a context that covers every exported VI.

## Rebuilding the helper VIs
Use LabVIEW with VI Scripting on: **Tools > Options > VI Server**, then tick "Show VI Scripting functions, properties and methods". Turn off automatic error handling for these VIs.

### VD_Objects.vi
1. VI Path (path control) → Open VI Reference → `Traverse for GObjects.vi` (Class Name constant "GObject", Traverse Target BD) → References → For Loop.
2. In the loop, a Property Node (GObject) reads [ClassName, Position, Bounds, UID, Owner].
3. Owner → To More Specific Class (GObject class constant) → Property Node [UID]. This is the owner UID.
4. Add these casts. Each cast gets its own property node, and each cast's error out is wired to its property node's error in:
   - SubVI → [VI Path]
   - Constant → [Value] → Flatten To XML
   - Node → [Label.Text]
   - ObjectFunction → [Class]
   - LoopTunnel → [Index Mode, Is Conditional?]. The class is under Generic ▸ GObject ▸ Tunnel ▸ LoopTunnel.
5. Bundle these 11 values in this order: ClassName, Position, VIPath, XML, Label.Text, ObjClass, Bounds, UID, OwnerUID, IndexMode, IsConditional.
6. Bundle → indexing tunnel → indicator **Objects**.

### VD_Wires.vi
1. VI Path → Open VI Reference → Traverse (Class Name "Wire", target BD) → For Loop A.
2. In loop A: To More Specific Class (Wire) → Property Node [Terminals[]] → For Loop B.
3. In loop B: Property Node (Terminal) reads [Position, IsSource, Name, UID, Coercion Dot?, Has Buffer Allocation, Data Type].
4. Data Type is a variant: Data Type → Flatten To XML → String Subset (length 600, offset unwired) → 7th Bundle input.
5. Bundle the 7 values → indexing tunnel.
6. In loop A: Bundle (1 element, the terminals array) → indexing tunnel → indicator **Wires**.

After any change to a Bundle, delete the indicator and create it again (right-click the tunnel, Create > Indicator), then save.

## What the LabVIEW data means
### Owner links
- Nodes, constants and control terminals are owned by a Diagram.
- A Diagram is owned by its structure.
- Tunnels and shift registers are owned by their structure.
- Inner and outer terminals are owned by their tunnel.
- Node terminals are owned by their node.

### Frames and wires
- **Frame order:** a structure's Diagram children, in traversal order, are its frames in frame order.
- **Flat sequences:** a frame's Diagram has owner UID 0, because FlatSequenceFrame is not a GObject. It is attached to the nearest preceding flat sequence whose rectangle overlaps it.
- **Wire order:** the k-th VD_Wires row belongs to the k-th Wire object in VD_Objects. That gives each wire its diagram.

### Special terminals
- **Plain "Tunnel" objects** on a structure are:
  - a Case Structure's selector;
  - a For Loop's N;
  - an Event Structure's timeout (at the structure's own position), or its dynamic-event terminals.
- **"Terminal" objects owned by a loop's Diagram:**
  - 16×16: the loop's i terminal (a source) or its stop/conditional terminal (a sink);
  - 9×9, right next to a LoopTunnel: the condition terminal of a conditional output tunnel.

### Values reported by LabVIEW
- **LoopTunnel Index Mode:** 0 = last value, 1 = indexing (array outside, element inside), 2 = concatenating. *Is Conditional?* means a conditional tunnel.
- **ReentrancyType** (when IsReentrant is True): 0 = shared clones, 1 = preallocated clones.
- **Terminal Data Type XML:**
  - It starts with `<LvVariant><Name>Data Type</Name>`.
  - Tags seen: Cluster, Array, Refnum (RefKind "LV Object", "Queue", "Byte Stream File", "Generic Tag", "VISA"), Boolean, DBL, SGL, I16, I32, U16, U32, EB, EW, String, Path, Object (with Class), LvVariant, DBLWaveform, Timestamp.
  - The cluster of Boolean, I32 and String is shown as `error`.
  - The XML is cut at 600 characters, and the parser copes with that (see *Cluster types* below).
  - Polymorphic inputs (for example Divide's y) report the wired type, so some coercions show only `(coerced)`.
- **ControlReferenceConstant:** its wire-terminal name is the linked control's name.
- **Express VIs:** their VI Path is `Caller.vi\0`, so their label is used as the name.
- **Dynamic-dispatch subVIs** have no VI Path, so their label is used as the name.
- **Implicitly linked property nodes** have the control's label as their label.
- **Terminal names** give function and subVI pin names, property names (Value, DisabledEnum…), local variable names and Unbundle field names.

## Outline format
- **Header:** Settings, Description, Inputs, Outputs, SubVIs and Size.
- **LOGIC:** an indented tree.
  - Each structure has a header, for example `#5 While Loop: stop <- "Exit"; SR "count" <I32> init <- const 0`.
  - Frames appear as `[case "Init"]` or `[event "Stop": Value Change]`, followed by `nodes:` and dataflow lines `source -> sink, sink  <source type>`.
- **Dataflow lines:**
  - When data crosses a tunnel inward, the line shows the source outside it.
  - When data crosses outward, the line shows the destination outside it.
  - Lines are sorted in dataflow order (sources first), then left to right.
- **Property and invoke nodes** fed by a reference name their target when it is a named control or constant. The `nodes:` list always shows the full target trace.

## Cluster types (v3.1)
- Each wire type XML becomes a **type tree**: scalars, arrays (`dims`, `of`) and clusters (`e` elements with names, `nelts`, `trunc` when the XML was cut short). An error cluster (status, code, source) stays `error`.
- **One-line form** on dataflow lines: `{rate: DBL, chans: 1D String, +3 more}`. Nested clusters are shown two levels deep, then as `Cluster(n)` or their typedef name.
- **Expanded form** in the VI header (*Cluster contents*): Print to Text numbers cluster elements `#9.1`, `#9.1.2` …, which gives the full tree of every front-panel cluster, however large. Controls and indicators are numbered separately.
- **Repair and typedef names:** a cluster is matched by its element names against typedef clusters, front-panel clusters, cluster constants and complete wire types. A cluster cut short gets the full element list of a match whose names start the same and whose size is equal. A cluster whose names equal a typedef's gets the typedef name (`Settings.ctl{...}`). A second pass after the walk repeats this across the whole hierarchy.
- Typedef paths in *List of SubVIs* are wrapped at a space or mid-word, so both joins are tried until a file exists.
- JSON: each VI record has `typedefs` (name → tree) and `cluster_types` (one-line form → tree).

## Cross-VI analysis
### Effects
Each node gets **effects** from its name, class and terminal types:
- **file I/O:** text, binary and spreadsheet files, TDMS, config files, Excel and reports, creating folders;
- **dialog:** one-, two- and three-button dialogs, Display Message, Prompt User, File Dialog;
- **error dialog:** Simple and General Error Handler;
- **DAQ:** DAQmx;
- **instrument/network I/O:** TCP, UDP, VISA, serial, Modbus, HTTP, network streams and shared variables, or a VISA/TCP/UDP/Modbus data type on a node whose inside is not exported;
- **UI:** property and invoke nodes, except on DAQmx, VISA, queue, file and application classes;
- **opens / closes:** the open/close pairs;
- **wait:** Wait (ms), Wait Until Next ms Multiple, Dequeue, notifiers, occurrences, an Event Structure, a Timed Loop, blocking reads, and subVIs with those words in their names.

### How effects add up
- An exported subVI adds everything inside it to its caller, prefixed `Sub.vi > …`. This works recursively, with a guard against recursion.
- **always** means the work happens every time the diagram runs:
  - Inside a Case or Event structure, a kind of work counts as always only when every live frame does it.
  - The "No Error" frame of an error case structure counts as the normal path.
  - Disabled frames of a Diagram Disable structure are skipped.
- **Opposite-condition pairs (v3.1):** two boolean case structures on the same diagram whose selectors come from the same wire source, looking through `Not` nodes (each Not flips the polarity). For each signal value, the kinds of work done every time in the matching frames of both structures are joined; a kind done for both values (True side of one plus False side of the other, or True and True when one selector is inverted) counts as **always**. The loop's INFO line says which pair did it; outside loops an INFO line says so for the VI.

### Loop pace
- **blocking:** a node that always waits and is not a plain Wait (ms);
- **timed:** Wait (ms), with its value;
- **partial:** waits only in some cases;
- **free:** nothing waits.

A loop is treated as **acquiring** when a DAQmx read or a sample-clock wait, or instrument/network I/O, runs on every iteration. It is **fast** when it is free, partial, or timed at 20 ms or less.

## Communication map (v3.1)
- **Operations** by node name: Obtain/Release Queue, Enqueue Element (also At Opposite End, Lossy), Dequeue Element, Preview, Flush; Obtain/Release Notifier, Send Notification, Wait on Notification; Create/Destroy/Generate User Event, Register For Events; channel writers/readers (subVIs under a `channel` path); actor-framework `Send ... Msg.vi`.
- **Reference identity:** traced backwards from the reference input through wires, tunnels (both directions), shift registers, pass-through outputs (`queue out` → `queue`), unbundle-by-name fields, locals/globals, control-reference constants and exported subVIs (through what each subVI output carries). It stops at a name: the unbundled field, local, or the field it was bundled into at creation. A queue made by Obtain Queue is named by where its reference goes (the bundle field or VI output), or by its queue name; queues obtained by the same name are merged.
- **Across subVIs:** every VI gets a list of operations whose reference, message or output may be one of its own inputs/outputs (`param`). At each call site those are replaced by the caller's wiring, so `Enqueue Message.vi` called with `"Start"` becomes a send of `"Start"` on the caller's queue, from the caller's loop.
- **Messages:** the element/notification/event-data input is traced back to a constant, through Bundle (preferring fields named message/msg/command/state/name) and Select (both constants). Non-scalar constants show as `(data)`.
- **Handlers:** from a Dequeue/Wait output, data is followed forwards (through tunnels, unbundles and simple string functions) to a case-structure selector; only the outermost such structure is kept. Each frame's selector values are the message names it handles. Its one-line summary lists its main subVIs and nodes and the kinds of work found by the effects analysis.
- **Location:** `VI #loop [#case frame > …] > Sub.vi > … : node`.
- **Top-level callers:** operations are collected from VIs that no other exported VI calls, so a folder export does not count a subVI twice.
- **Not judged:** references that could not be traced (`?`, `(from …)`, `(input …)`) get no checks, and user events get no message-name checks (event data does not select a case).
- **Checks:** sent but never received; received but never sent (CHECK for queues and notifiers, INFO for user events); created but never released (skipped when a release of that kind could not be traced, e.g. destroyed in a loop over an array); a constant message no case handles (WARN without Default, CHECK with Default); cases never sent as a constant (INFO).

## gRPC (v3.1)
- **.proto parser:** comments are removed, the text is split into tokens, and a small recursive-descent parser reads `syntax`, `package`, `import`, `option`, `message` (fields with labels, `map<K, V>`, `oneof`, nested messages and enums, `reserved`, field options), `enum` and `service` / `rpc` (with `stream` on either side and option blocks). Unknown statements are skipped up to `;` or a balanced `{...}`.
- **Search:** the given file/folder, else the top-level VI's folder (4 levels down) and its parent folder, at most 50 files.
- **grpc-labview names** (checked against a server and client generated by grpc-labview 1.7.0.1 into LabVIEW 2026): server API `Read Call Request`, `Write Call Response`, `Is Call Cancelled`, `Complete Call`, `Create Server`, `Start Server`, `Stop Server`, `Create And Register Server Event`, `Set Call Status`, template `Run Server`, `Start Sync`, `Start Async`; generated per-RPC VIs `RPC Method <Service> <rpc>`, `Get <Service> <rpc> Request`, `Set <Service> <rpc> Response`, `Bind RPC <Service> <rpc>` (the template's placeholder is `package_service_method`, and older versions used underscores, so `_`, `.` and spaces are treated alike); generated client VIs `<Service> <rpc>` (unary), `Begin <Service> <rpc>`, `<Service> <rpc> Read` / `Write`, `End <Service> <rpc>`; event cases `<Service> <rpc> gRPC UE` (async, in the RPC Method VI) and `<Server RPC Methods.Service rpc gRPC UE>` (sync, in Start Sync.vi), next to `... Internal UE` cases that are ignored; client API `Create Client`, `Close Client`, `Client Unary Call`, `Client Begin Server/Client/Bidirectional Streaming Call`, `Client Read From Stream`, `Client Write To Stream`, `Client Writes Complete`, `Client Complete (Client) Streaming Call`, `Client Cancel Call`.
- **Matching:** a generated VI's `<…>` part equals or ends in `_<rpc>` (`<pkg>_<service>_<rpc>`, `<service>_<rpc>` or `<rpc>`). Event cases whose name contains the RPC name (not Value Change events) are synchronous handlers. Client calls match when a string constant wired to them ends in `/<rpc>`.
- **Malleable VIs:** a call to a `.vim` instance has the subVI path `Caller.vi\<GUID>.vi`. It is named by its label (e.g. `Client Unary Call.vim`) and is not walked as a file.
- **Handler summary:** the innermost case/event frame holding the Get Request call, the event case, or the whole RPC Method VI.
- **Checks:** RPC with no handler (only when server code was found); handler event cases with nothing but their Event Data Node (template never filled in), reported only when every handler of that RPC (sync and async) is empty; a handler with no `Set … Response` (unary) or no stream message (server/bidirectional streaming), reported only when no handler of that RPC answers; generated VI with no RPC; created/started but no Stop Server; dialog in a handler (WARN); Wait of 500 ms or more, or Dequeue/Wait on Notification with no timeout in a handler; DAQ/file/instrument I/O in a handler (INFO); a streaming handler with a loop and no node named cancel/stop/complete/abort; a client that begins a streaming call and never completes or cancels it.

## Primer (v3.1)
`vi_export.json` starts with `readme`: what the tool is, how to read each part of the file, and the notation key. `vi_summary.txt` starts with a short version (READ ME FIRST). The JSON then has `app`, `roots`, `overview` (text), `communication`, `grpc`, `vis` and `errors`.

## Documentation generator (v3.2)
`vi_docs.py` reads `vi_export.json`, rebuilds the Context from the raw records (no LabVIEW), and uses the stored `communication` and `grpc` maps.
- **Overview:** facts from the top VI's description and front panel, the kinds of work found by the effects analysis, message names from the handler cases, gRPC services and loop roles. Call tree: breadth-first from the top VIs, cut at 90 nodes. Modules: VI folders relative to their common folder, with call counts between folders.
- **Patterns:** QMH (a queue whose receiver feeds a case structure), producer/consumer (sender and receiver loops differ), event-driven UI (an event structure with Value Change / mouse / key / panel-close events), state machine (an enum shift register and a case structure in one While Loop), FGV (run-once loop with uninitialized shift registers), user events, actor messages, gRPC server/client.
- **Loop roles:** a gRPC request handler (event case `… gRPC UE`), a UI/event handler, a message handler (blocks on Dequeue or a notifier and has a non-error case structure), a consumer, acquisition (DAQ or instrument I/O every iteration), logging (file I/O every iteration), or a worker.
- **Communication diagram:** every (VI, loop) that sends or receives is a node, grouped by VI. Each channel draws arrows from sender loops to receiver loops, labelled with the kind, the name and the number of distinct messages. gRPC clients point at the handler VIs.
- **Message flow:** for each handler case structure, the cases are nodes. A send located in a case of the same structure (its location contains `#tag case "X"`) draws case X → handling case, otherwise external location → case. Messages that no case names go to the Default case.
- **Logic block diagram:** a flowchart built from the model tree. Each diagram's main nodes form one action box. Case and event structures are decision nodes with one branch per live frame (at most 14), joining at a merge node. Loops are hexagons with their pace and a dotted "next iteration" edge; sibling loops fork and join. Sequences and Diagram Disable structures chain their live frames. Below 4 nesting levels the structure is summarised.
- **Rendering:** Mermaid 11 runs in the page (`securityLevel: loose` for click links, `maxTextSize` 2,000,000, `maxEdges` 20,000). Diagrams render when their page is first shown, fit to the page width, and can be panned and zoomed (CSS transform on the SVG).
- **Issues:** WARN/CHECK from the VI checks, the communication map and the gRPC map, each with a fix chosen by keyword (`FIXES` in `vi_docs.py`).

### Drill-down sheets (`Sheets` in `vi_docs.py`)
- **Loops on the map:** every While/Timed Loop of the top VIs, plus any loop that sends or receives on a channel. gRPC request-handler loops are grouped into one box. Plain names come from the loop role (`LOOP_NAMES`); the pace in words comes from the loop report (blocking node, `every N ms`, partial, never waits); the one-line description is a template per role, filled with the channel names and message count.
- **Five lines:** one sentence per role in a fixed order (UI, message handler, acquisition, consumer, logger, polling, events, gRPC), then the shutdown message (`Exit`/`Stop` first).
- **Map:** `flowchart TB`, step curves. Loops are boxes, channels are labelled arrows from sender loops to receiver loops. Hardware (DAQ read → into the loop, DAQ write → out), files, the operator (into UI loops) and a gRPC client (into the handler group) are dashed boxes.
- **Inside a message handler:** the handler case structure of a loop is the one whose structure string says `in #<loop tag>`. A send located in one of its own cases is an edge case → case (the main path); a send from start-up adds a start-up node. Cases sent only by other loops are listed as buttons; cases nothing sends (not Default or Error) are the amber NEVER SENT note. Clicking a box calls `showCase()`, which fills the side panel from the `CASES` data in the page (steps, TOUCHES chips from the effect kinds, SENT BY, link to level 3).
- **One step's logic:** `Logic.chart_frame()` draws one frame of the case structure (message arrives → body → done). The raw outline is cut from the exporter's outline at that frame's `[case …]` line; data in/out are the outline lines whose source or sink is a control, shift register or tunnel.
- **Look:** CSS variables for the two themes (blueprint dark default, paper), a drafting grid made of four background gradients, square corners, IBM Plex Sans/Condensed/Mono loaded with `@font-face` from `fonts/`. Mermaid uses `theme: 'base'` with theme variables read from the CSS, and renders after `document.fonts.ready` so text is measured with the real font. Each sheet ends with a title block (project, title, built by, rev, sheet n / N, date); reference pages get a breadcrumb added.

## Static drawings and fallbacks (v3.2.1)
- `index.html` carries Mermaid inside a `<script>` (a page opened from a file may not be allowed to load a second file, and some company setups block it). Each diagram's Mermaid text is stored base64-encoded in `data-code`, so it can never be shown as text.
- Every flowchart is also laid out in Python (`parse_flowchart`, `layout_flowchart`, `flowchart_svg`): the subset of Mermaid the generators write is parsed into nodes and edges; back edges are found with a DFS; layers are the longest path from the sources; nodes in a layer are ordered by the mean position of their parents; edges are orthogonal, edges that skip a layer run down the outer edge, back edges go round the side. The result is an SVG styled with the page's CSS variables and is placed in the page before any script runs.
- In the page, each diagram is rendered with `mermaid.render` on its own, inside try/catch; on success the static picture is replaced, otherwise it stays. `?static` skips Mermaid. With scripts off, a `<noscript>` style shows all sheets.
- The window's System map page draws the same layout on a Tk canvas (`_draw_map`), with click bindings to the loop sheets.

## Window (v3.2)
Per-monitor DPI-aware (`SetProcessDpiAwareness(2)`, falling back to `SetProcessDPIAware`), with pixel sizes multiplied by the screen's scale; the window and taskbar icon come from `assets/icon.ico` (16 to 256 px, hand-drawn up to 48 px) and the same sizes as PNGs through `iconphoto`, under the AppUserModelID `MadG.VIExporter`. Tkinter with the ttk `clam` theme and two palettes (`THEMES`: blueprint dark, default; paper). The bundled IBM Plex TTFs are loaded for the process only with `AddFontResourceExW(…, FR_PRIVATE)`; GDI lists each weight as its own family, so the condensed face is found as `IBM Plex Sans Condensed SemiBol(d)`, with Segoe UI / Consolas as fallbacks. A top bar (drawn mark, wordmark, File/Run/View/Help as pop-up menus, current target, theme toggle) sits above a side panel (`SIDEBAR` groups) and stacked pages (`Pages`, a frame that raises one page at a time). The home page, system map text and loop table are filled from `vi_docs.Doc`/`Sheets` after a run or when an export is opened. The outline is coloured line by line with regular expressions (skipped for pages over 600 kB). **Open existing export** loads `vi_export.json` through `vi_docs.load` and rebuilds the call tree from the subVI paths (`tree_entries`). The documentation is built in a background thread; opening a sheet first builds the documentation if needed. Pages open in the default browser through a small `_open.html` stub, because Windows drops `#fragments` from file links.

## Checks
**WARN**
- A While Loop that is free (nothing waits).
- A wait of 0 ms only.
- An Event timeout of 0.
- A Dequeue timeout of 0.
- A dialog on every iteration.
- File I/O on every iteration of a spinning or acquiring loop.
- A reference opened every iteration with no matching close in the loop.
- A growing array or string fed into a shift register.
- A reentrant functional global, with separate wording for shared and preallocated clones.

**CHECK**
- Waits only in some cases.
- An Event timeout under 20 ms.
- A Timeout case with no timeout wired.
- Case or event outputs unwired in some frames.
- An open/close imbalance across the hierarchy.
- 8 or more local/global accesses.
- A local written and read in different loops.
- UI nodes on every iteration of a fast or acquiring loop.
- An error dialog on every iteration.
- File I/O in some cases of a fast or acquiring loop.
- An open and close on every iteration.
- A While Loop output tunnel that indexes or concatenates.
- Array coercions inside loops.
- Time-critical priority with debugging on.

**INFO**
- Each While Loop's pace and work, on every iteration and in some cases.
- A Dequeue timeout left at -1.
- An open/close pair balanced elsewhere in the hierarchy.
- Scalar coercions inside loops, with their types.

## Ideas for later
- Follow references stored in arrays (Index Array / Build Array of queues) in the communication map.
- Flag a non-reentrant subVI called from two parallel loops (blocking contention).
- List the property names that each property node reads or writes.
