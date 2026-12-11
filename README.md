<p align="center"><img src="assets/icon_128.png" width="96" alt="VI Exporter icon">&nbsp;&nbsp;&nbsp;<img src="assets/stamp_paper_256.png" width="110" alt="Built by Mad G"></p>

# LV-Interpreter

**VI Exporter v3.2** turns LabVIEW block diagrams into readable text and documentation. Built by Mad G.

Point it at a top-level VI and it walks the whole subVI hierarchy. For every VI it writes an outline of every loop, case and event frame, with the dataflow between nodes and the data type on each wire, plus automatic checks for CPU load, timing, memory and resource problems. A person or an AI assistant can then review the code without opening LabVIEW. It also writes interactive documentation, with architecture, flow and logic diagrams, for people who need to understand the code.

The exporter only reads VIs. It never changes or saves them.

## Contents
- [What it does](#what-it-does)
- [Example output](#example-output)
- [Requirements](#requirements)
- [Setup](#setup)
- [Usage](#usage)
- [Documentation](#documentation)
- [gRPC](#grpc)
- [Reading the outline](#reading-the-outline)
- [Checks](#checks)
- [How it works](#how-it-works)
- [Repository files](#repository-files)
- [Building an .exe](#building-an-exe)
- [Known limits](#known-limits)
- [Version history](#version-history)

## What it does
- **Reads a whole hierarchy:** the top-level VI (or every VI in a folder) and every subVI it calls. VIs from vi.lib, user.lib and instr.lib can be skipped.
- **Shows each VI's interface:**
  - settings: VI type, reentrancy (shared or preallocated clones), priority, execution system and debugging;
  - the description;
  - inputs and outputs with their types;
  - the subVIs it calls and its size.
- **Writes each block diagram as an indented tree** of structures and frames. Each wire becomes a line `source -> destination [terminal]  <data type>`.
  - Wires that cross a loop or case border are followed through the tunnels, so each line shows the real source and destination.
  - Coercions are shown with both types (`I32->DBL`).
  - Auto-indexing, concatenating and conditional loop tunnels are marked.
  - Shift registers are shown with their initial values.
  - For Loops show where N comes from.
  - Property and invoke nodes fed by a reference show which control they act on.
- **Runs checks that follow subVI calls.** A disk write, dialog or front-panel update inside a subVI is charged to the loop that calls it.
- **Starts with an overview of the whole hierarchy:** the call tree, the WARN/CHECK count per VI, every issue, and how each While Loop is paced and what it does on every iteration.
- **Shows full cluster contents.** Dataflow lines show `{element: type, ...}` on one line, and the VI header expands every cluster input and output element by element. A cluster that matches a project typedef is named after it (`Config.ctl{...}`).
- **Maps communication between loops.** For every queue, notifier, user event, channel and actor message it lists who creates it, which loop sends which message names, which loop receives, which case handles each message, and a one-line summary of that case. References and message names are followed through subVIs (for example the QMH template's `Enqueue Message.vi` and `Dequeue Message.vi`).
- **Maps gRPC services.** Give it a `.proto` file or folder (or let it search near the top-level VI). It parses services, RPCs, messages and enums in Python (no `protoc`), finds the [grpc-labview](https://github.com/ni/grpc-labview) server and client VIs in the hierarchy, and maps each RPC to the VI or event case that handles it.
- **Writes design notes** (v3.2): an offline, interactive set of blueprint-style sheets that start simple (how it works in five lines, a system map of the parallel loops and how they talk) and go deeper on click (the messages a loop handles, then one message's logic), plus reference pages for every VI and every issue with a suggested fix. A Markdown copy is written too. See [Documentation](#documentation).
- **Explains itself.** `vi_export.json` starts with a `readme` field (what the tool is, how to read the data, the notation key), and `vi_summary.txt` starts with a short version, so either file makes sense on its own.

## Example output
The examples below are for a small made-up program. `Main.vi` reads DAQ data in a loop and calls `Logger.vi`, which writes to a file.

The overview at the top of `vi_summary.txt`:
```
OVERVIEW
Exported by VI Exporter 3.1.0
Top level: Main.vi
VIs read: 2   errors: 0
WARN = likely problem, CHECK = worth a look, INFO = how it works

HIERARCHY  (subVIs under their callers; vi.lib/user.lib/instr.lib not shown)
  Main.vi
    Logger.vi

VIS
  VI          size                    WARN  CHECK
  Main.vi     4 nodes, 1 loops           1      1
  Logger.vi   1 nodes, 0 loops           0      0

ISSUES
  Main.vi
    WARN  #2 While Loop does file I/O on every iteration (#4 Logger.vi > Write Delimited Spreadsheet (DBL).vi) and it also reads hardware: a slow disk write stalls the loop. Queue the data to a separate logging loop (producer/consumer).
    CHECK Obtain Queue x1 in this VI and no Release Queue anywhere in the exported VIs: the reference is never released (unless a library VI or the caller does it).

LOOPS  (how each While Loop is paced, and what runs on every iteration)
  Main.vi #2 While Loop: paced by #3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi; every iteration: DAQ (#3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi); file I/O (#4 Logger.vi > Write Delimited Spreadsheet (DBL).vi).

COMMUNICATION  (queues, notifiers, user events, channels and messages between loops)
  queue Data  (obtained by name Data)
    loops: Main.vi #2 While Loop  ->  ?
    created: Main.vi top level: #1 Obtain Queue
    CHECK queue Data: sent to but nothing in the exported VIs receives from it.

gRPC  (.proto services, and the grpc-labview VIs that serve or call them)
  none found (no .proto file and no grpc-labview VIs)
```

A queued message handler (also made up): an event loop sends commands to a message loop through the template's `Enqueue Message.vi`.
```
COMMUNICATION  (queues, notifiers, user events, channels and messages between loops)
  queue Cmd
    loops: Rig.vi #3 While Loop  ->  Rig.vi #9 While Loop
    created: Rig.vi top level > Create Queues.vi: #1 Obtain Queue
    sends "Start": Rig.vi #3 While Loop [#4 event "Start": Value Change] > Enqueue Message.vi: #2 Enqueue Element
    sends "Stop": Rig.vi #3 While Loop [#4 event "Stop": Value Change] > Enqueue Message.vi: #2 Enqueue Element
    sends "Exit": Rig.vi #3 While Loop [#4 event "Panel Close?"] > Enqueue Message.vi: #2 Enqueue Element
    receives: Rig.vi #9 While Loop > Dequeue Message.vi #3 Dequeue Element  -> Rig.vi #11 Case in #9 While Loop
    handled in Rig.vi #11 Case in #9 While Loop:
      [case "Start"] DAQmx Start Task.vi, Property "Running"  [DAQ, UI]
      [case "Stop"] DAQmx Stop Task.vi  [DAQ]
      [case "Calibrate"] Cal Table.vi, Write to Text File  [file I/O]
      [case "Exit", Default] Release Queue
    released: Rig.vi #9 While Loop [#11 case "Exit", Default]: #20 Release Queue
    INFO  queue Cmd: case(s) Calibrate are never sent as a constant (they may be sent by name built at run time, or be unused).
```

A cluster input in a VI header, and the same cluster on a wire:
```
Cluster contents:
  Settings (input): Settings.ctl of 3
    rate: DBL
    channels: 1D String
    limits: cluster of 2
      low: DBL
      high: DBL

    "Settings" -> #7 Unbundle By Name [input cluster]  <Settings.ctl{rate: DBL, channels: 1D String, limits: {low: DBL, high: DBL}}>
```

The page for one VI:
```
VI: Main.vi
Path: C:\Demo\Rig Control\Main.vi
Settings: standard VI | non-reentrant | priority normal | exec same as caller | debugging on
Inputs: Samples [I32]; Stop [Boolean]
Outputs: Graph [1D array of DBL]; Total [DBL]
SubVIs: DAQmx Read (Analog 1D DBL 1Chan NSamp).vi, Logger.vi
Size: 4 nodes, 1 structures (1 loops), 5 wires

LOGIC  (source -> destination [terminal]  <data type>)
  top level
    nodes: #1 Obtain Queue
    const "Data" -> #1 Obtain Queue [name]  <String>
    #2 While Loop: stop <- "Stop"
      nodes: #3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi, #4 Logger.vi, #5 Add
      #3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi [data] -> "Graph", #4 Logger.vi [Data]  <1D DBL>
      "Samples" -> #5 Add [x] (coerced I32->DBL)  <I32>
      #5 Add [x+y] -> "Total"  <DBL>

CHECKS
  WARN  #2 While Loop does file I/O on every iteration (#4 Logger.vi > Write Delimited Spreadsheet (DBL).vi) and it also reads hardware: a slow disk write stalls the loop. Queue the data to a separate logging loop (producer/consumer).
  INFO  #2 While Loop: paced by #3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi; every iteration: DAQ (#3 DAQmx Read (Analog 1D DBL 1Chan NSamp).vi); file I/O (#4 Logger.vi > Write Delimited Spreadsheet (DBL).vi).
  CHECK Obtain Queue x1 in this VI and no Release Queue anywhere in the exported VIs: the reference is never released (unless a library VI or the caller does it).
  INFO  1 scalar coercion(s) inside loops: #5 Add [x] I32->DBL in #2.
```

## Requirements
- **Windows** with **LabVIEW 2020 or newer** (64-bit). Tested with LabVIEW 2026 Q3.
  - `VD_Objects.vi` and `VD_Wires.vi` are saved for LabVIEW 2020, so they open in 2020 and every newer version.
  - If you edit them in a newer LabVIEW, save them back with *File > Save for Previous Version* (2020), or older LabVIEW versions show error 1125.
- **Python 3.10 or newer** from python.org, which includes Tkinter. Tested with Python 3.12.
- **pywin32.** `Run_VI_Exporter.bat` installs it on the first run.

## Setup
1. Get the files:
   ```
   git clone https://github.com/sourabhmagadum48-dev/LV-Interpreter.git
   ```
   Keep `VD_Objects.vi` and `VD_Wires.vi` in the same folder as `VI_Exporter.py`.
2. In LabVIEW, go to **Tools > Options > VI Server** and:
   - tick **ActiveX** under Protocols;
   - tick **Show VI Scripting functions, properties and methods**.
3. If several LabVIEW versions are installed, open the one you want before running the exporter. It connects to the running LabVIEW.

## Usage
### Window
Double-click `VI_Exporter.exe` or `Run_VI_Exporter.bat`. The window uses a dark blueprint style by default (**dark / paper** at the top right switches to a light drawing-paper style). The left side has three groups:

| Group | Page | What it does |
|---|---|---|
| PROJECT | **Home** | The project's figures (VIs, loops running in parallel, messages and queues, checks to look at), **how it works, in five lines**, the issues worth a look, and the **New export** panel: top VI or folder, optional `.proto`, where to save, *Skip NI library VIs*, *Build docs after export*, and **RUN EXPORT**. |
| | **Run an export** | All settings (including the helper VI folder and recent targets) and the progress log. **Open existing export...** (Ctrl+O) loads a `vi_export.json` from an earlier run; this needs no LabVIEW. |
| UNDERSTAND | **System map** | The system map drawn in the window: one box per loop, labelled arrows for queues and events. Click a loop to open its sheet; drag to move the drawing. |
| | **Loops** | The loops in a table; double-click one to open its sheet (the messages it handles and what each one does). |
| | **Messages and queues** | The communication map. |
| | **All VIs** | The subVI hierarchy and each VI's outline, coloured, with Find. |
| | **gRPC** | The gRPC map. |
| REVIEW | **Checks** | Every WARN, CHECK and INFO in a table, filtered by severity, VI or text, with a suggested fix. Double-click to open the VI. |
| | **Export documentation** | Build the documentation (F7), open it in the browser, open the Markdown copy or the folder. |

The top bar has the File, Run, View and Help menus and shows the current target. A title block (built by, revision, sheet, date) sits at the bottom of the side panel. Settings, recent targets and the theme are remembered in `%USERPROFILE%\.vi_exporter.json`.

**File > Save JSON + text...** (Ctrl+S) writes:
- `vi_summary.txt`: a short primer, the overview (with the communication map and gRPC map), then every VI's outline. Use this one for a review.
- `vi_export.json`: a `readme` primer first, then `overview`, `communication`, `grpc`, and the raw data of every VI (`vis`).

![Home](docs/images/app_home.png)
![Loops](docs/images/app_loops.png)
![Checks](docs/images/app_checks.png)

### Command line
```
python VI_Exporter.py "C:\path\to\Main.vi" "C:\path\to\output folder"
python VI_Exporter.py "C:\path\to\Main.vi" "C:\path\to\output folder" --proto "C:\path\to\protos"
python VI_Exporter.py "C:\path\to\Main.vi" "C:\path\to\output folder" --docs
python vi_docs.py "C:\path\to\output folder\vi_export.json" "C:\path\to\docs folder"
```
This prints the overview and every outline, and saves both files to the output folder if one is given. The target can also be a folder of VIs. `--proto` takes a `.proto` file or a folder of them; without it the exporter searches near the top-level VI. `--docs` also writes the documentation to `<output folder>\docs`. `vi_docs.py` builds the documentation from an existing export without LabVIEW.


## Documentation
`vi_docs.py` turns `vi_export.json` into design notes for people who need to understand the code. It writes `index.html` (with the diagram library inside it), `icon.png`, a `fonts` folder and `docs.md` to a folder. Open `index.html` in any browser; it works offline and sends nothing anywhere.

Every diagram is also drawn in advance as a plain picture. If the browser cannot run the diagram library (scripts blocked by a company policy, an old browser, or one diagram it rejects), that picture is shown instead, so a diagram never appears as code. Add `?static` to the address to see only the plain pictures; with scripts switched off, all sheets are shown one after another.

The notes are drawn like an engineering drawing set: a dark blueprint sheet by default (or drawing paper for printing), each sheet with a breadcrumb and a title block. You start simple and click to go deeper:

| Level | Sheet | What it shows |
|---|---|---|
| 1 | **Project home** | The figures (VIs, loops in parallel, messages and queues, checks), **how it works, in five lines** (plain sentences built from the loops' roles), the issues worth a look. |
| 1 | **System map** | One box per parallel loop: its plain name, where it is, what paces it and one line on what it does. Queues, notifiers and events are labelled arrows between loops. Hardware, files, the operator and a gRPC client are dashed boxes. Click a loop to open it. |
| 2 | **Inside a loop** | For a message handler: the main path (which message leads to which next message), the messages sent by the operator or other loops, and a **never sent** note for dead cases. Click a message to see what it does (in a few steps), what it touches (DAQ, files, UI) and who sends it. For other loops: one pass of the loop. |
| 3 | **One step's logic** | A flowchart of one message case: the message arrives, the VIs and functions it calls, decisions with their branches, done. Next to it: the data going in and out, and the exporter's raw outline for reviewers. |
| ref | **Issues, gRPC, Architecture details, All flows, one page per VI** | The detailed reference: every WARN/CHECK with a suggested fix, each RPC and its handler, design patterns, the call tree and modules, every VI's inputs, outputs, cluster contents, logic block diagram, checks and full outline. |

In every diagram you can drag to pan and use Ctrl+wheel or the buttons to zoom. The search box filters the VI list, and Enter searches every sheet.

The diagrams use [Mermaid](https://mermaid.js.org) 11 (MIT licence, `vendor/MERMAID_LICENSE.txt`) and the text uses IBM Plex Sans, Sans Condensed and Mono (SIL Open Font Licence, `vendor/fonts/IBM_PLEX_OFL.txt`). Both are shipped in `vendor/` and built into the exe, so no internet connection is needed.

Example sheets for a made-up cryo-control project (a LabVIEW gRPC server built with grpc-labview and NI's QMH template):

![Sheet 1: project home](docs/images/sheet1_home.png)
![Sheet 2: system map](docs/images/sheet2_system_map.png)
![Sheet 3: inside a loop](docs/images/sheet3_loop.png)
![Sheet 4: one step's logic](docs/images/sheet4_logic.png)

## gRPC
For a LabVIEW core served over gRPC with NI's [grpc-labview](https://github.com/ni/grpc-labview) toolkit:
- **.proto parsing (no protoc):** package, imports, services, RPCs (unary, server streaming, client streaming, bidirectional), messages with their fields (`repeated`, `optional`, `map<>`, `oneof`, nested messages) and enums.
- **Detection by VI name** (checked against code generated by grpc-labview 1.7.0.1): server API (`Create Server.vi`, `Start Server.vi`, `Stop Server.vi`, `Create And Register Server Event.vim`, `Read Call Request.vim`, `Write Call Response.vim`, `Is Call Cancelled.vi`, `Set Call Status.vi`, the template's `Run Server.vi`, `Start Sync.vi`, `Start Async.vi`), generated per-RPC VIs (`RPC Method <Service> <rpc>.vi`, `Get <Service> <rpc> Request.vi`, `Set <Service> <rpc> Response.vi`, `Bind RPC <Service> <rpc>.vi`; the older `<pkg>_<service>_<rpc>` form is matched too), generated client VIs (`<Service> <rpc>.vi`, `Begin/End <Service> <rpc>.vi`, `<Service> <rpc> Read/Write.vi`) and client API calls (`Create Client.vi`, `Client Unary Call.vim`, `Client Begin Server Streaming Call.vim`, `Client Read From Stream.vim`, `Client Write To Stream.vim`, `Client Complete Streaming Call.vi`, `Client Cancel Call.vi`, …). Calls to malleable VIs (`.vim` instances) are named by their label.
- **RPC → handler:** the handler is the event case `<Service> <rpc> gRPC UE` in the generated `RPC Method <Service> <rpc>.vi` (asynchronous server) or in `Start Sync.vi` (synchronous server), plus any case that calls `Get <Service> <rpc> Request.vi`. `Bind RPC` and `Start Async` calls are listed as *registered*. The overview shows each handler's location and a one-line summary of what it does, plus the request and response fields.

Made-up example:
```
gRPC  (.proto services, and the grpc-labview VIs that serve or call them)
  .proto C:\Demo\cryo_demo.proto (package demo): 1 service(s), 3 rpc(s), 6 message(s), 1 enum(s)
  rpc demo.Cryo/SetValve (ValveRequest) returns (ValveReply)  [unary]
    request ValveRequest: string valve_id, bool open
    response ValveReply: bool ok, string error
    handled (get request): Server.vi #3 While Loop [#4 event "SetValve": User Event]: #5 Get demo_Cryo_SetValve Request.vi
      does: #4 event "SetValve": User Event: Get demo_Cryo_SetValve Request.vi, Valve Write.vi, Set demo_Cryo_SetValve Response.vi  [DAQ]
  rpc demo.Cryo/StreamTemps (StreamRequest) returns (TempSample)  [server streaming]
    request StreamRequest: repeated string sensors, double period_s
    response TempSample: map<string, double> kelvin, int64 timestamp_ns
    handled (rpc method vi): RPC Method demo_Cryo_StreamTemps.vi
      does: whole VI: Read Sensors.vi, Wait (ms)  [instrument/network I/O]
  rpc demo.Cryo/GetStatus (google.protobuf.Empty) returns (Status)  [unary]
    request google.protobuf.Empty: no fields
    response Status: State state, repeated string alarms
    handled: no handler found
  server create: Server.vi top level: #1 Create Server.vi
  server start: Server.vi top level: #2 Start Server.vi
  server stop: none
  CHECK gRPC streaming handler RPC Method demo_Cryo_StreamTemps.vi (StreamTemps) loops with no cancel/stop/complete check: a client that goes away leaves the stream running.
  CHECK rpc demo.Cryo/GetStatus is in the .proto but no VI or event case in the export handles it.
  CHECK gRPC handler RPC Method Cryo Reset.vi #9 event <Cryo Reset gRPC UE>: User Event is empty (the generated template was never filled in): the call gets no response.
  CHECK a gRPC server is created/started but Stop Server is never called in the export: the port stays open after the app stops.
```
With no `.proto` file and no gRPC VIs, the section says `none found`.

If the grpc-labview VIs live in vi.lib or user.lib, the calls to them are still found (by name), but their insides are only read when **Skip vi.lib, user.lib and instr.lib** is unticked.

## Reading the outline
| In the outline | Meaning |
|---|---|
| `#5` | a node or structure, numbered in diagram order |
| `"Name"` | a front-panel control or indicator terminal |
| `[name]` | the terminal of the node that the wire connects to |
| `<type>` | data type on the wire: `DBL`, `1D String`, `error`, `{rate: DBL, name: String}` (cluster; `+N more` when long), `Cfg.ctl{...}` (cluster from a typedef), `Enum{a, b, c, ...}`, `Queue ref`, `File ref`, … |
| `const ...` | a constant and its value |
| `SR "x"` | a shift register (`SR1`, `SR2`, … when unnamed) |
| `(per element, #5)` | the data enters loop #5 one element per iteration (auto-indexing) |
| `(collected into an array by #5)` | loop #5 builds an array from the data |
| `(concatenated by #5)` | loop #5 concatenates the data |
| `only when its condition is True` | a conditional tunnel |
| `(coerced A->B)` | LabVIEW converts the type here (coercion dot) |
| `Sub.vi > Write to Text File` | the work happens inside that subVI |

**Structure headers** say where each special terminal gets its data:
```
#5 While Loop: stop <- "Exit"; SR "count" <I32> init <- const 0
#6 Case: selector <- #4 Dequeue Element [element]
#7 Event: timeout <- const 100
#8 For Loop: N <- size of #3 Build Array [appended array] (auto-indexing)
```

**Frames** appear as `[case "Init"]`, `[event "Stop": Value Change]` or `[frame 0]`. Each frame lists its `nodes:` first, then its dataflow lines.

## Checks
- **WARN** means a likely problem.
- **CHECK** means worth a look.
- **INFO** explains how something works.

**WARN**
- A While Loop where nothing waits or blocks: it spins one CPU core at 100%.
- A loop whose only wait is 0 ms.
- An event timeout of 0, or a Dequeue timeout of 0.
- A dialog on every iteration.
- File I/O on every iteration of a loop that spins or also reads hardware.
- A reference opened on every iteration without a matching close in the loop.
- An array or string that grows through a shift register.
- A functional global (runs once, uninitialized shift registers) that is reentrant.
- A message sent on a queue that no case handles, with no Default case.
- A gRPC handler that opens a dialog, an error-handler dialog included.

**CHECK**
- A loop that waits only in some cases.
- An event timeout under 20 ms.
- A Timeout case with no timeout wired.
- Case or event outputs left unwired in some frames.
- More opens than closes across the whole exported hierarchy. This covers queues, notifiers, files, VI references, VISA, TCP, DAQmx tasks, user events, event registrations, reports and shared-variable connections.
- 8 or more local/global variable accesses.
- A local written and read in different loops.
- Front-panel property/invoke nodes on every iteration of a fast or data-acquisition loop.
- An error-handler dialog on every iteration.
- File I/O in some cases of a fast or data-acquisition loop.
- A file or reference opened and closed on every iteration.
- A While Loop output tunnel that auto-indexes or concatenates, so memory grows while the loop runs.
- Array coercions inside loops.
- Time-critical or subroutine priority with debugging on.
- A queue/notifier/user event that is sent to but never received, received from but never sent to, or created but never released.
- A message handled only by the Default case.
- gRPC: an RPC in the `.proto` with no handler; an RPC whose handler event cases are all still empty as generated (a project has a sync and an async handler per RPC and runs one, so one filled-in handler is enough); a handler that never calls `Set ... Response` or never sends a stream message; a generated handler VI that matches no RPC; a server started but never stopped; a long wait (500 ms or more) or a wait with no timeout inside a handler; a streaming handler that loops with no cancel/stop/complete check; a client streaming call that is never completed or cancelled.

**INFO**
- How each While Loop is paced: a blocking node, `Wait (ms)` with its value, waits only in some cases, or nothing.
- What each While Loop does on every iteration and in some cases.
- A Dequeue timeout left at -1.
- Opens closed elsewhere in the hierarchy.
- Scalar coercions inside loops.
- Work split across two boolean case structures on the same signal (or its Not), counted as done every time.
- Message cases that are never sent as a constant.
- DAQ, file or instrument I/O inside a gRPC handler.

## How it works
1. Python (pywin32) drives LabVIEW through its ActiveX server (`LabVIEW.Application`).
2. The VI's own properties give its settings. LabVIEW's **Print VI to Text** gives the controls and indicators with their types.
3. **`VD_Objects.vi`** lists every object on the block diagram. For each object it gives the class, position, size, UID, owner UID, subVI path, constant value, label, property-node class and loop-tunnel mode.
4. **`VD_Wires.vi`** lists every wire and the terminals it joins. For each terminal it gives the name, direction, coercion dot and data type.
5. NI's own scripting VIs, `Traverse for GObjects.vi` and `RC_Get Frame Names from Multiframe Structure.vi`, give the names of case and event frames.
6. Python then:
   - rebuilds each diagram as a tree from the owner links;
   - maps wires to the objects they join;
   - follows data through tunnels;
   - writes the outline;
   - runs the checks across all exported VIs, which is how work inside subVIs is charged to the calling loop;
   - builds the communication map and the gRPC map.

[docs/DESIGN.md](docs/DESIGN.md) has the details, including how to rebuild the two helper VIs.

## Repository files
| File | What it is |
|---|---|
| `VI_Exporter.py` | the app: window, command line, outline, checks, communication map, `.proto` parser and gRPC map |
| `vi_docs.py` | documentation generator (`vi_export.json` → interactive HTML + Markdown) |
| `vendor/mermaid.min.js` | Mermaid diagram library (MIT, `vendor/MERMAID_LICENSE.txt`) used offline by the documentation |
| `assets/` | the app icon (`icon.svg`, `icon.ico`, PNGs from 16 to 256 px) and the Built by Mad G stamp (`stamp_dark.svg`, `stamp_paper.svg` and PNGs) |
| `vendor/fonts/` | IBM Plex fonts (OFL, `IBM_PLEX_OFL.txt`) for the documentation and the window |
| `docs/images/` | screenshots of a made-up example project |
| `VD_Objects.vi` | LabVIEW helper: every object on a block diagram |
| `VD_Wires.vi` | LabVIEW helper: every wire, with its terminals and data types |
| `Run_VI_Exporter.bat` | starts the app; installs pywin32 on the first run |
| `Build_EXE.bat` | builds `VI_Exporter.exe` with PyInstaller |
| `requirements.txt` | Python packages |
| `docs/DESIGN.md` | design notes and how to rebuild the helper VIs |

## Building an .exe
Run `Build_EXE.bat`. It installs PyInstaller and writes `VI_Exporter.exe` into the folder. The documentation generator and Mermaid are built into the exe. Keep `VD_Objects.vi` and `VD_Wires.vi` next to the exe.

Windows Smart App Control, or a company application-control policy, may block a freshly built exe that isn't signed. If that happens, use `Run_VI_Exporter.bat`. The exe isn't committed to the repo; attach it to a GitHub Release if you want to share it.

## Known limits
- Library VIs (vi.lib, user.lib, instr.lib) are judged by their names only; their insides are not exported.
- Opposite-condition pairs are found only for boolean case structures on the same diagram fed by the same wire (or its Not).
- The properties a property node reads or writes appear only as terminal names on its wires.
- Wire type descriptions are cut at 600 characters. A large cluster is completed from a typedef, a control, a constant or another wire with the same element names; otherwise its line ends in `+N more`. Front-panel clusters are always shown in full.
- The communication map follows references through wires, tunnels, shift registers, bundles/unbundles by name, locals and exported subVIs. Message names are found when they are constants (or a Select of two constants); names built at run time show as `(from ...)`.
- gRPC handlers are matched by VI and event-case names, so renamed generated VIs or events are not recognised. The names were checked against a project generated by grpc-labview 1.7.0.1; other versions may name things differently.
- Frame names are matched to structures in diagram order. If NI's frame-name VI is not available, frames are numbered instead.
- Password-protected VIs have no readable block diagram.
- The documentation's "what the application does" and loop roles are inferred from names, descriptions and node kinds. Read them as a starting point, not a specification.
- Very large VIs make wide logic diagrams. Up to 14 frames per structure and 4 nesting levels are drawn; the full outline is on the same page.

## Version history
**3.2.1** (December 2026)
- Fixed:
  - diagrams showed as code on some PCs: the diagram library is now inside `index.html`, each diagram is drawn on its own, and a plain picture drawn in Python is shown whenever the library cannot run;
  - blurry taskbar icon: hand-drawn, pixel-sharp icon sizes from 16 to 48 px (16, 20, 24, 32, 40, 48, 64, 256 in the .ico), the window uses all of them, and the app is DPI-aware so it stays sharp at 125 % and 150 %.
- New: the window's System map page draws the map (click a loop to open its sheet).

**3.2.0** (December 2026)
- New:
  - documentation generator (`vi_docs.py`): an interactive offline HTML site and Markdown with overview, architecture, flow and logic diagrams, VI reference pages and issues with fixes; built from the window, with `--docs`, or from an existing `vi_export.json`;
  - blueprint design for the window and the documentation (dark by default, paper as the alternative), IBM Plex fonts, title blocks;
  - an app icon (exe, window, taskbar, documentation) and the Built by Mad G stamp (window, About box, every sheet's title block, README);
  - documentation you can drill into: project home → system map → inside a loop → one step's logic, then the detailed reference pages;
  - window with a side panel (Home, Run an export, System map, Loops, Messages and queues, All VIs, gRPC, Checks, Export documentation), a home page with a New export panel, a loop table, a checks table with filters and suggested fixes, coloured outline with Find, recent targets, and opening an existing export without LabVIEW.
- Fixed: documentation for exports with VIs on several drives (for example with NI library VIs included).

**3.1.0** (December 2026)
- New:
  - full cluster contents (one-line form on wires, expanded form in the VI header and JSON), with typedef names;
  - opposite-condition case pairs counted as every iteration;
  - communication map of queues, notifiers, user events, channels and actor messages, with the case that handles each message;
  - primer at the top of `vi_export.json` and `vi_summary.txt`;
  - gRPC: `.proto` parser, grpc-labview server/client detection (names checked against code generated by grpc-labview 1.7.0.1), RPC-to-handler map and checks; `.proto` picker in the window and `--proto` on the command line;
  - calls to malleable-VI (`.vim`) instances are named by their label and are no longer opened as files;
  - tested end to end on a generated stand-in project (a LabVIEW gRPC server and a Python client).
- Fixed (found on that project and on NI's QMH template):
  - a folder export no longer counts subVIs as separate top-level callers in the communication map;
  - `Unregister For Events` is no longer counted as a `Register For Events`, in the map or in the open/close balance;
  - the QMH template's `Message` pin is used as the message name, not `Message Data`;
  - the legacy `Create Notifier.vi` and `Destroy Notifier.vi` are recognised;
  - no message-name checks for user events, and no checks at all for references that could not be traced;
  - a user event that is registered but never generated is INFO, not CHECK;
  - an output left unwired only in the Error case of an error case structure is no longer flagged;
  - a case output that only stops the loop (the usual way to exit from one case) is INFO, not CHECK.
- The helper VIs are unchanged from v3.

**3.0.0** (December 2026)
- New:
  - wire data types and typed coercions;
  - auto-indexing, concatenating and conditional tunnels;
  - property-node targets and For Loop N sources;
  - shared or preallocated reentrancy;
  - cross-VI loop profiles and checks;
  - open/close balance across the whole hierarchy;
  - overview page.
- Fixed:
  - the condition terminals of conditional tunnels were shown as extra loop stops;
  - Express VIs are now named by their labels;
  - the "No Error" frame of an error case structure now counts as the normal path.

**2.0.0** (December 2026)
- `VD_Objects.vi` and `VD_Wires.vi` helpers.
- Outline of structures and frames, with dataflow traced through tunnels.
- Checks for spinning loops, waits, event timeouts, unwired case outputs, open/close pairs, locals and growing arrays.
- Window with the hierarchy tree, and command-line mode.
