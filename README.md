# LV-Interpreter

**VI Exporter v3** turns LabVIEW block diagrams into readable text. Built by Mad G.

Point it at a top-level VI and it walks the whole subVI hierarchy. For every VI it writes an outline of every loop, case and event frame, with the dataflow between nodes and the data type on each wire, plus automatic checks for CPU load, timing, memory and resource problems. A person or an AI assistant can then review the code without opening LabVIEW.

The exporter only reads VIs. It never changes or saves them.

## Contents
- [What it does](#what-it-does)
- [Example output](#example-output)
- [Requirements](#requirements)
- [Setup](#setup)
- [Usage](#usage)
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

## Example output
The example below is the real output for a small made-up program. `Main.vi` reads DAQ data in a loop and calls `Logger.vi`, which writes to a file.

The overview at the top of `vi_summary.txt`:
```
OVERVIEW
Exported by VI Exporter 3.0.0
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
- **Windows** with **LabVIEW**. Tested with LabVIEW 2026 Q3 (64-bit).
  - `VD_Objects.vi` and `VD_Wires.vi` are saved in LabVIEW 2026 Q3, so they open only in that version or newer.
  - For an older LabVIEW, open them in 2026 and use *File > Save for Previous Version*, or rebuild them from [docs/DESIGN.md](docs/DESIGN.md).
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
1. Double-click `Run_VI_Exporter.bat`.
2. **LabVIEW side** fills in by itself when the helper VIs are next to the app.
3. Under **Target**, click **VI...** to pick the top-level VI, or **Folder...** to pick a folder of VIs.
4. Press **Run**. The tree on the left shows **Overview (all VIs)** first, then the subVI hierarchy. Click a VI to see its outline.
5. **Save JSON + text...** writes two files:
   - `vi_summary.txt`: the overview plus every VI's outline. Use this one for a review.
   - `vi_export.json`: all the raw data.

   **Copy summary** copies the page that is showing.

The window remembers its settings in `%USERPROFILE%\.vi_exporter.json`.

### Command line
```
python VI_Exporter.py "C:\path\to\Main.vi" "C:\path\to\output folder"
```
This prints the overview and every outline, and saves both files to the output folder if one is given. The target can also be a folder of VIs.

## Reading the outline
| In the outline | Meaning |
|---|---|
| `#5` | a node or structure, numbered in diagram order |
| `"Name"` | a front-panel control or indicator terminal |
| `[name]` | the terminal of the node that the wire connects to |
| `<type>` | data type on the wire: `DBL`, `1D String`, `error`, `Cluster(5)`, `Enum{a, b, c, ...}`, `Queue ref`, `File ref`, … |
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

**INFO**
- How each While Loop is paced: a blocking node, `Wait (ms)` with its value, waits only in some cases, or nothing.
- What each While Loop does on every iteration and in some cases.
- A Dequeue timeout left at -1.
- Opens closed elsewhere in the hierarchy.
- Scalar coercions inside loops.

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
   - runs the checks across all exported VIs, which is how work inside subVIs is charged to the calling loop.

[docs/DESIGN.md](docs/DESIGN.md) has the details, including how to rebuild the two helper VIs.

## Repository files
| File | What it is |
|---|---|
| `VI_Exporter.py` | the app: window, command line, outline and checks |
| `VD_Objects.vi` | LabVIEW helper: every object on a block diagram |
| `VD_Wires.vi` | LabVIEW helper: every wire, with its terminals and data types |
| `Run_VI_Exporter.bat` | starts the app; installs pywin32 on the first run |
| `Build_EXE.bat` | builds `VI_Exporter.exe` with PyInstaller |
| `requirements.txt` | Python packages |
| `docs/DESIGN.md` | design notes and how to rebuild the helper VIs |

## Building an .exe
Run `Build_EXE.bat`. It installs PyInstaller and writes `VI_Exporter.exe` into the folder. Keep `VD_Objects.vi` and `VD_Wires.vi` next to the exe.

Windows Smart App Control, or a company application-control policy, may block a freshly built exe that isn't signed. If that happens, use `Run_VI_Exporter.bat`. The exe isn't committed to the repo; attach it to a GitHub Release if you want to share it.

## Known limits
- Library VIs (vi.lib, user.lib, instr.lib) are judged by their names only; their insides are not exported.
- Work split across two case structures with opposite conditions is reported as "in some cases", even if one of the two always runs.
- The properties a property node reads or writes appear only as terminal names on its wires.
- Type descriptions are cut at 600 characters, so a very large cluster shows as `Cluster(n)` without its element names.
- Frame names are matched to structures in diagram order. If NI's frame-name VI is not available, frames are numbered instead.
- Password-protected VIs have no readable block diagram.

## Version history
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
