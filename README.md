# GATOR

GATOR sizes analog circuits. It leaves the topology alone and searches for the device sizes, such as widths, lengths
and multipliers, that make the circuit meet its specifications. It works by trial and error: it proposes a set of
sizes, simulates every proposal in a real circuit simulator, and learns from the results.

A few words come up everywhere, so here they are once. A *task* is what you hand GATOR: one circuit, the values it may
change, what to measure, and the specifications. Each complete set of sizes that GATOR tries is a *design*, and a
design *passes* when it meets every specification. A *run* is one execution of a task. You work in a browser page
served from your own machine; the page and its server together are called the workbench.

A run never simulates more designs than the budget you approved when you pressed Start. It leaves you its best design,
along with the data of every design it simulated.

![The GATOR workbench after a finished run. Above: the task's four specifications and the run's settings. Below: the
run's key numbers and two charts, in which the reward and the share of passing designs rise over 300
designs.](docs/images/workbench-ngspice-example.png)

*The workbench after a run of the built-in ngspice example on 12 November 2026: 300 designs in about two minutes,
225 of them passing.*

In short:

- GATOR learns by reinforcement learning (Soft Actor-Critic). Its neural network, by default a graph transformer,
  reads the circuit as a graph. See [How it works](#how-it-works).
- It simulates with Cadence Spectre or with ngspice. Spectre is for schematics drawn in Cadence Virtuoso, which GATOR
  reaches through the [virtuoso-bridge](https://github.com/Arcadia-1/virtuoso-bridge-lite) package. ngspice is free
  and takes SPICE netlists.
- GATOR simulates every design it tries. With Virtuoso and Spectre, 800 designs took 8 to 14 minutes on a test
  circuit, four simulations at a time.
- *From scratch* means with an untrained network. Started that way, hundreds of a run's 800 designs passed on an
  amplifier, tens on a ring oscillator, few or none on a regulator, and none on a flip-flop. After further training
  on a new task, a trained model reaches passing designs sooner, though its final designs are usually no better. How
  much sooner depends on the task. The numbers are under [What the experiments found](#what-the-experiments-found).
- This repository holds the code and the written record, but not the run data, the saved models (trained networks) or
  the thesis. A run from a clone therefore starts from scratch.

I'm Fengyan Wang. I built GATOR for my MSc by Research (MScR) at the University of Edinburgh's School of Engineering.
The MScR experiments were finished on 3 November 2026. Later changes are maintenance; the code stays usable.

To try GATOR, go to [Install and run](#install-and-run), which ends with a first run for whichever simulator you
have. With Virtuoso, a run writes device sizes into the cell it is given, so read
[Limits and safeguards](#limits-and-safeguards) before you point GATOR at a circuit of your own.

## Limits and safeguards

GATOR starts simulations and, with Virtuoso, writes into a cell, so here is what it does on your machine:

- On the page, simulations start only when you press a button. Saving a new task is one such press: it simulates the
  task's starting design once.
- The page does one thing without being asked: when it opens, it tests the connection in use, to Virtuoso or to
  ngspice. That test costs no budget and simulates none of your circuits.
- A Virtuoso run writes sizes into a working copy of the cell, the copy that you made and named, and never into your
  original cell. The sizes are put back when the run ends, although a forced abort can leave them changed. Saving a
  task also writes a Maestro test named GATOR into the copy's testbench.
- Each run keeps its results in its own folder, by default under `outputs/` in the clone. That folder holds the best
  design's sizes, which the Run status tab also lists, and the data of every design as Parquet tables.

What it does not do, and what it needs:

- An evaluation is the simulation of one design. Each one is a nominal schematic simulation, that is, the schematic
  at typical conditions. No task can be run at process corners, and there is no Monte Carlo and no layout.
- A PDK is the design kit of a fabrication process. The simulator side was built against two of them on a Cadence
  host: one generic 45 nm PDK and one foundry PDK. The foundry PDK is the one that the experiments below call the
  second PDK. I keep its name and files out of this repository.
- The neural network cannot take a current as a parameter yet.
- A design with a missing measurement counts as a failure, and five failures in a row end a run. You can change that
  number under Limits in Run configuration.
- The server has no login. It listens only on its own machine unless you start it with another `--host`. With the
  default `--host`, it also refuses requests to start a run or change a task that a web page of another site sends
  through your browser. No other site can show the page inside its own to catch your clicks.
- The page has an Agent tab, which is optional and only advises. A suggestion goes through the normal editor as one
  change that you can undo, and the Agent never starts a simulation. Its advice on parameter setup and optimisation
  settings comes from a local language model, an NVIDIA Nemotron model on your own GPU, run through a pinned
  llama.cpp build for Windows (WSL included). There is a large model and a small one: the large needs 22 GiB of free
  GPU memory, the small 8 GiB.

## Install and run

You need Linux (WSL counts), Python 3.10 and Node.js. Node.js is only there to build the browser page (18, or 20 and
later; 24 was used). Later Python versions are accepted, but they have not been tried. Training uses the CPU build of
PyTorch, so you don't need a GPU.

What you can do after that depends on the simulator you have:

| You have | You can | You also need |
|---|---|---|
| No simulator | Run the tests, open the page and print an example circuit's graph, but not size a circuit | Nothing more |
| ngspice, which is free | Size the built-in example amplifier, or a SPICE netlist of your own | ngspice installed |
| Cadence Virtuoso and Spectre | Size a cell of your own | virtuoso-bridge 0.8.0 (installed separately), a PDK, and a cell with its testbench |

Make a virtual environment and activate it (it grows to about 1 GB). Then:

1. Get the code.

   ```bash
   git clone https://github.com/FengyanWong/gator.git && cd gator
   ```

2. Install PyTorch from its CPU index, then GATOR.

   ```bash
   python -m pip install -c constraints.txt torch --index-url https://download.pytorch.org/whl/cpu
   python -m pip install -c constraints.txt -e '.[graph,test,web,webtest]'
   ```

3. Build the browser page.

   ```bash
   (cd frontend && npm ci && npm run build)
   ```

4. Run the tests.

   ```bash
   OMP_NUM_THREADS=1 python -m pytest -q -n 4 --dist loadgroup
   ```

5. Start the server. It keeps running in that terminal.

   ```bash
   gator-workbench serve --port 8765
   ```

6. Open <http://127.0.0.1:8765/> in a browser.

<details>
<summary>Tried as written on a fresh clone (12 November 2026), and why the versions are pinned</summary>

Steps 1 to 5 ran, and about 2,870 tests passed in three to five minutes. Another 35 to 40 were skipped, because they
read evidence folders that are not in the repository, or need ngspice, BoTorch or virtuoso-bridge.

A saved model loads only under the versions it was saved with. That is why [constraints.txt](constraints.txt) pins
the exact torch, torch-geometric, numpy and networkx versions. The pinned `torch==2.14.0+cpu` exists only on PyTorch's
CPU index, so torch is installed from there first.

GitHub repeats steps 2 to 4 on its own machine at every push and pull request, with ngspice installed, and runs the
page's own tests there too. If a test fails there while the other test processes are running, it is run once more
by itself before the test run counts as failed. Once a week GitHub does the same for the code on the `main` branch.
The weekly run is there because an install takes the newest allowed release of every Python library that
[constraints.txt](constraints.txt) does not pin, and a new release can make the tests fail on a day without a push.
The steps are in [the workflow file](.github/workflows/tests.yml); the results are on the repository's Actions
tab.

</details>

### A first run

Before you start: the page opens its windows (Connection, Tasks and others) as separate browser windows, so allow
pop-ups for it. Some buttons show only a picture, and their names appear as tooltips. Start, for one, is the play
triangle in the header.

**No simulator.** You can still look around. The tests use their own stand-in circuit. The page opens too, but with
no task to run. This command prints the graph GATOR builds from a five-transistor amplifier's netlist:

```bash
python examples/netlist_demo.py --config configs/gpdk045_opamp.json examples/circuits/gpdk045_ota5.scs
```

**ngspice.** Install ngspice on the machine where the server runs, because that is where the server looks for the
`ngspice` command. These six steps then end in a run like the one in the picture at the top:

1. Open the Connection window (its button is in the page's header) and add an "ngspice on this machine" connection.
2. Press **From an ngspice netlist...** (on the empty page or in the Tasks window), then **Example**, then
   **Save as task**. The example is a five-transistor amplifier on textbook transistor models, so it needs no PDK.
   Saving simulates the starting design once.
3. On the Parameters tab, tick the row `ibias_dc` and press Delete selected (the bin). The neural network cannot take
   a current as a parameter yet, so the page blocks Start while that row is there.
4. Press **Matched devices...**, then **Review...** and **Apply**. The two input transistors now share one size, and
   so do the two load transistors. Don't skip this one: in a trial run without these ties, half of the first 36
   designs had no unity-gain frequency, and the run ended as failed.
5. Fill in the Specs tab. The example leaves the specifications to you: they are your requirements on the values it
   measures. The Probes tab lists those values, such as gain, unity-gain frequency, phase margin and supply power.
   The picture shows the four rows of its run: gain at least 48 dB, unity-gain frequency at least 40 MHz, phase
   margin at least 60 degrees, and supply power at most 80 uW and then as low as possible.
6. In Run configuration, set the evaluation budget and the concurrent jobs. The page starts with 60 and 1; the run in
   the picture had 300 and 4. Press Start and confirm the number of simulations.

This route was tried on a fresh clone on a desktop PC (12 November 2026). The best passing design used 46 uW of supply
power, against 71 uW for the starting design. The window behind **From an ngspice netlist...** also takes a netlist of
your own:
[the ngspice window](docs/workbench.md#an-ngspice-netlist-as-a-task-the-ngspice-window-added-2026-09-23-user-request)
in the workbench reference says what it must contain.

**Cadence Virtuoso and Spectre.** A run writes device sizes into the cell it works in, so work on a copy. In outline:

1. Install [virtuoso-bridge](https://github.com/Arcadia-1/virtuoso-bridge-lite) 0.8.0 and add a Virtuoso connection
   in the Connection window. Virtuoso may run on the server's machine or on another one, reached over SSH. See
   [connection profiles](docs/workbench.md#connection-profiles-section-21).
2. In Virtuoso, copy the cell and its testbench. Reading a cell into the page does not copy it for you.
3. Press **From a Virtuoso cell...**, choose the copy and press **Read this cell into the workbench**. The page asks
   you to confirm that it is a copy.
4. Fill in the tabs Parameters, Probes and Specs: what a run may change, what is measured, and your limits on it.
5. Press **Save as**, then Start. [Limits and safeguards](#limits-and-safeguards) says what each of them writes into
   the copy.

The details are in
[a task's Virtuoso side](docs/workbench.md#a-tasks-virtuoso-side-the-cell-it-works-in-saving-the-run).

**Without the page.** You can also start a run from a configuration file, such as the one that **Export JSON** on the
page writes:

```bash
gator-workbench run --authorize-real my.config.json
```

The `--authorize-real` flag approves the file's number of simulations, as Start does on the page. This was tried with
the ngspice example.

## How it works

![How GATOR sizes a circuit: the circuit, its sizes and the specifications are read as a circuit graph; a graph
encoder and policy propose device sizes, which are moved to legal values and simulated; the measurements and the
reward go back to the policy, which learns from them.](docs/images/sizing-loop.svg)

In the picture, the *policy* is the part of the neural network that proposes sizes. The *reward* is a design's score,
computed from its measurements and the specifications.

The name stands for **Graph-Aware Transformer Optimizer for Reinforcement learning**. Each word names one part of the
method:

- **Graph-aware.** GATOR reads the circuit from its netlist (the list of its devices and connections) as a graph. Each
  device and each net (a wire) is a point, and each device terminal is a link between them; in graph terms, nodes and
  edges. The graph records which terminal touches which net, so a gate is not taken for a drain. It also records the
  hierarchy of subcircuits and which devices share a value.
- **Transformer.** The part of the neural network that reads that graph is called the encoder. By default it is a
  graph transformer, but it can be swapped. Six encoders are included: graph transformer, RGCN, GATv2,
  [GraphGPS](docs/global-encoders.md), [CircuitGPS](docs/circuit-gps.md) and
  [parameter-group cross-attention](docs/global-encoders.md).
- **Optimizer.** At each step GATOR proposes one complete design, with one value per independent parameter (matched
  devices share one). Before simulation, each value is moved to a legal value, which means inside its bounds and on
  its grid of allowed values.
- **Reinforcement learning.** The network learns by trial and error from the simulation results, with Soft
  Actor-Critic (SAC). It can do so during a run or from an archive of earlier runs (offline training). A trained model
  can then be trained further (fine-tuned) on new specifications, another fabrication process or another circuit.

A classical search can take the network's place in a run, so that you can compare on equal terms. There are two, and
neither is a neural network: a trust-region Bayesian optimiser (TuRBO-1) and a Pareto optimiser. You choose them in a
configuration file, not on the page. The workbench reference describes the first under
[a comparison method](docs/workbench.md#search-sac-only-2026-10-06-record-7226). The second is the arm called M+ in
[the archive comparison](docs/plan-bo-mobo-rl-archive-comparison.md). It is a multi-objective Bayesian optimiser and
needs BoTorch (0.16.1 was used), which the install commands do not install.

## What the experiments found

Several experiments asked whether a trained model can be reused: for new specifications, in another fabrication
process, or on another circuit. Reuse helps once the model is trained further on the new task. How much it helps
depends on the task. The gain is time: passing designs come sooner, but the final designs are usually no better.

Read the numbers with some care. Most comparisons have one to three runs for each setting compared, and every
evaluation is a nominal schematic simulation (see [Limits and safeguards](#limits-and-safeguards)). A run normally had
800 simulated designs. The numbers in brackets are entries in the project's dated record: each link opens the log file
that holds the entry, and you can search it for the number.

*From scratch* means a fresh network, trained on this one task only. A run from a clone starts this way. How far it
gets depends on the circuit. Of 800 designs, 363 to 619 passed on a five-transistor amplifier and 62 to 87 on a ring
oscillator. On a regulator, one run found 75 passing designs and four found none. On a flip-flop, five runs found
none. For each circuit there were five runs, spread over three sets of specifications, all with the GraphGPS encoder
([records 7.310 and 7.314](docs/workbench-log/7.301-7.323.md)).

Where a trained model helped:

- When the specifications changed and the circuit stayed the same, a model that had first been trained on two related
  tasks reached passing designs earlier. It did so on three analog circuits (an amplifier, a ring oscillator and a
  regulator) and on a flip-flop. With a changed specification, the amplifier's first passing design came at design
  13 to 31 instead of 118 to 186. On the regulator and the flip-flop, no run from scratch found a passing design
  under the changed specifications ([records 7.310 and 7.314](docs/workbench-log/7.301-7.323.md)).
- To test another fabrication process, models trained in the generic 45 nm PDK were trained further on circuits
  moved to a second PDK. The measure here is *early passes*, the share of passing designs among designs 9 to 108 of a
  run. The table gives it, with a range over the different models that the runs started from:

  | Circuit in the second PDK | From scratch | From a model trained in the generic 45 nm PDK |
  |---|---|---|
  | Amplifier | 3 % | 60-66 % |
  | Ring oscillator | 2 % | 29-41 % |

  On a regulator almost nothing passed, whatever the run started from
  ([record 7.329](docs/workbench-log/7.324-7.335.md)). In the reverse direction, back to the generic PDK, only the
  amplifier gained ([record 7.454](docs/workbench-log/7.439-7.459.md)).
- To test an unseen circuit, a general model was trained on the recorded designs of several circuits. On a
  telescopic amplifier, which was not among them, it raised the early passes from 21 % to 79 %
  ([record 7.330](docs/workbench-log/7.324-7.335.md)).

And the limits:

- The final designs were not better. A run from a trained model usually ended level with a run from scratch. On the
  ring oscillator its best designs used about twice the power of those from scratch.
- Without further training, a trained model was no use. Used as it was, it proposed 300 designs, and none of them
  passed. That held on every circuit moved to another fabrication process, and on the four circuits of a preprint
  (AgenticSizing, [arXiv:2609.25873](https://arxiv.org/abs/2609.25873)).
- On the AgenticSizing preprint's regulator, Bayesian optimisation was stronger. TuRBO-1 found 337 to 396 passing
  designs of 800, against at most 264 in any SAC run ([record 7.318](docs/workbench-log/7.301-7.323.md)). A second
  comparison ran over three seeds. (A *seed* fixes a run's random choices; a repeat is the same run with another
  seed.) Given a shared archive of earlier designs and a fixed target, TuRBO-1 reached the target on an amplifier in
  two seeds and on a regulator in all three. Neither pretrained SAC arm reached it in any of nine runs, and on a
  flip-flop no method did. So TuRBO-1 stayed the default for a fixed target: nothing replaced it
  ([record 7.453](docs/workbench-log/7.439-7.459.md)).

[The experiments in plain words](docs/plan-transfer-experiment.md#1-in-plain-words) lists the questions that were
asked.

## What is in the repository

The code has three parts: the browser page in [frontend/](frontend/), its server in
[src/gator_workbench/](src/gator_workbench/) and the optimizer library in
[src/analog_optimizer/](src/analog_optimizer/). The [documentation index](docs/README.md) lists every document.

<details>
<summary>Every folder, one line each</summary>

| Location | What it holds |
|---|---|
| [frontend/](frontend/) | The browser page (React, TypeScript): read a circuit from Virtuoso or an ngspice netlist, edit its parameters, probes and specifications, start, pause and continue runs, read their data, compare saved models. |
| [src/gator_workbench/](src/gator_workbench/) | The server behind the page: saved tasks, run control, the recorded data, the two classical searches and the local Agent. The [workbench reference](docs/workbench.md) describes every panel. |
| [src/analog_optimizer/](src/analog_optimizer/) | The optimizer library: netlist parser, circuit graph, parameter actions, measurements, reward, the six encoders, SAC and the simulator backends. See the [optimizer package](docs/optimizer-package.md). |
| [tests/](tests/) | Offline tests with stand-in simulators and pinned fixtures. |
| [examples/](examples/) | Scripts of the early milestones, benchmarks and audits, kept as research history, not as tutorials. The netlist demo above is one of them. |
| [configs/](configs/) | Parser mappings and research configurations. Files pinned by an audit stay unchanged. |
| [docs/](docs/README.md) | The written record: references, plans with their outcomes, and a dated record of every change and experiment, listed in the [index of records](docs/frontend_implementation_status.md). [README history](docs/history-readme-milestones.md) keeps the first README's milestones. |
| [.agents/](.agents/), [CLAUDE.md](CLAUDE.md), [the specification](docs/workbench-specification.md) | The research contracts, the working rules and the workbench's specification, written for the coding agents that helped build GATOR. |
| [pyproject.toml](pyproject.toml), [constraints.txt](constraints.txt) | Dependencies, and the exact versions that saved models need. |
| [.github/](.github/workflows/tests.yml) | The test run GitHub starts at every push and pull request, and once a week: the install, build and test steps of this README, and the page's own tests. |
| [CITATION.cff](CITATION.cff) | How to cite GATOR, in the form that GitHub and reference managers read. |

</details>

What you won't find here:

- the simulation data, the saved models and the evidence folders that the records cite (`artifacts/local/` and
  `outputs/` are local and git-ignored),
- the circuits and scripts of the later experiments,
- any PDK or Cadence file,
- the thesis.

So the records show what was done and found, but you cannot re-run the experiments from a clone alone.

The dated records are kept as they were written, so they name folders on my machine. Some early ones are in Chinese.
The [decisions document](docs/decisions.md) stops on 15 October 2026; later decisions are in the records. The
workbench, the records and this README were written with the help of coding agents. The records say what was done by
whom and when.

If you want to read on:

- The [glossary](docs/glossary.md), for the project's words.
- [How the networks size a circuit](docs/graph-transformers-reading-guide.md), about 25 minutes. It follows GraphGPS
  and CircuitGPS, two of the six encoders, and assumes you know transistors but not transformers.
- The [functionality reference](docs/functionality-reference.md): each feature's code, tests and record.

## Citing and licence

No paper describes GATOR, so if you want to cite it, please cite this repository: Fengyan Wang, *GATOR: Graph-Aware
Transformer Optimizer for Reinforcement learning*, 2026, <https://github.com/FengyanWong/gator>. If you have a
question, open an issue there. The same citation is in [CITATION.cff](CITATION.cff), which GitHub offers under
**Cite this repository**.

<details>
<summary>BibTeX</summary>

```bibtex
@misc{wang2026gator,
  author       = {Wang, Fengyan},
  title        = {{GATOR}: Graph-Aware Transformer Optimizer for Reinforcement learning},
  year         = {2026},
  howpublished = {\url{https://github.com/FengyanWong/gator}}
}
```

</details>

GATOR is released under the [MIT licence](LICENSE). The licence covers this repository's code and documents, but not
Cadence Virtuoso, Spectre, any PDK, the NVIDIA models or the other software GATOR works with: each of those has its
own terms.
