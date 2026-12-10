# VI Exporter — design notes

These notes explain how VI Exporter v3 reads a block diagram, what the LabVIEW data means, how the cross-VI checks work, and how to rebuild the two helper VIs.

## Pipeline
1. Python connects to `LabVIEW.Application` through ActiveX (pywin32). Every call is a raw IDispatch `Invoke` (a method call or a property get), so no type-library cache is involved.
2. The VI's ActiveX properties give its settings: `VIType`, `IsReentrant`, `ReentrancyType`, `ExecPriority`, `PreferredExecSystem`, `AllowDebugging`, `ExecInlining` and `Description`.
3. `PrintVIToText(path, False, 4)` gives the controls and indicators with their data types.
4. `VD_Objects.vi` runs and returns indicator **Objects**: one row of 11 fields per GObject on the block diagram.
5. `VD_Wires.vi` runs and returns indicator **Wires**: one row per wire, with 7 fields for each terminal the wire joins.
6. Frame names come from NI's `vi.lib\Utility\traverseref.llb\Traverse for GObjects.vi`, run with Class Name "MultiFrameStructure" and target BD. Its output feeds `resource\plugins\PopupMenus\edit time panel and diagram\Rearrange Cases.llb\RC_Get Frame Names from Multiframe Structure.vi`.
7. Python rebuilds each diagram as a tree from the UID and owner-UID links, and maps wires to objects by terminal UID. It follows data through tunnels and shortens each terminal's type XML to a short name. It then prints the outline and runs the checks, using a context that covers every exported VI.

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
  - The XML is cut at 600 characters, and the parser copes with that.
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

### Loop pace
- **blocking:** a node that always waits and is not a plain Wait (ms);
- **timed:** Wait (ms), with its value;
- **partial:** waits only in some cases;
- **free:** nothing waits.

A loop is treated as **acquiring** when a DAQmx read or a sample-clock wait, or instrument/network I/O, runs on every iteration. It is **fast** when it is free, partial, or timed at 20 ms or less.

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
- Detect work split across two case structures with opposite conditions.
- Flag a non-reentrant subVI called from two parallel loops (blocking contention).
- List the property names that each property node reads or writes.
