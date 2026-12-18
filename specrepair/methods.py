"""Step 1 — identify methods relevant to a failing test.

Starting point: the failing assertion or the innermost project frame of the
thrown exception (deepest ``Caused by``). It is where the failure is observed,
not an assumed bug location. From there the WALA bridge walks backward data
(incl. heap), control, parameter/return and call-completion dependencies and
reports each project method's distance in method boundaries. Call-graph
callers/callees of related methods are added with their own distance.

Selection splits candidates into those the failing tests executed (JaCoCo
coverage, plus stack frames) and those that are only statically related, ranks
each group by distance, and fills a method budget with a reserved share for
unexecuted ones. The budget grows with the bug: executed candidates within
`near_distance` of the failure are selected as long as the spectrum ranks them
as specific to the failure (Ochiai >= `min_ochiai`; the failure location always),
best first, up to `max_near`; `max_methods` is the minimum. Every selected method
carries the reasons it was included.

With the spectrum (SPECREPAIR_SPECTRUM, on by default), the executed candidates
nearest the failure also get a hit counter and the failing tests' classes run
once more with the passing tests of the related classes: within one distance,
executed candidates are then ranked by their Ochiai score (run by the failing
tests, rarely by passing ones). Only the buggy program and its tests are used.
The test classes that ran each method are kept (`spectrum.classes`) so Step 4
runs the tests that reach the specified methods.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import os
from pathlib import Path
import re
from typing import Any

from .defects4j import Checkout, run_trigger, stack_frames
from .harness import harness
from .source import SourceIndex
from .tools import java_analysis, save, tool_path

TEST_FRAMEWORK = ("junit.", "org.junit.", "org.hamcrest.", "sun.", "java.", "jdk.", "org.apache.tools.ant.", "org.opentest4j.", "org.assertj.")
ASSERTION_ERRORS = re.compile(r"(AssertionFailedError|AssertionError|ComparisonFailure|junit\.framework\.\w*Error)")


@dataclass
class Limits:
    max_depth: int = 4                 # method boundaries crossed from the failure location
    # The budget is dynamic (see select): executed candidates near the failure, ranked by the spectrum, up to max_near;
    # max_methods is the minimum, filled in the usual order when fewer are near.
    max_methods: int = 12              # selected methods per bug, at least
    near_distance: int = 2             # executed candidates this close to the failure are near ...
    max_near: int = 24                 # ... and selected up to this many (twice the minimum: Step 3-4 cost and prompt size)
    min_ochiai: float = 0.1            # near methods below this spectrum score (run by ~100 passing tests per failing one) are generic
    unexecuted_share: float = 0.25     # budget reserved for statically related, unexecuted methods
    max_statements: int = 400000       # analysis bound on reached SDG statements
    heap_model: str = "allocation-site"  # or "type-field" (coarser heap locations)
    executed_lines_only: bool = True   # follow dependencies only through lines the failing test ran
    include_tests: bool = False        # test-code methods are context, not repair targets
    runtime_edge_cost: int = 2         # distance added per recorded runtime call edge (static edges cost 1)
    spectrum_methods: int = 200        # executed candidates that get a hit counter (0 = no spectrum)

    @classmethod
    def from_env(cls) -> "Limits":
        values = {}
        for name, kind in (("max_depth", int), ("max_methods", int), ("unexecuted_share", float), ("max_statements", int), ("heap_model", str),
                           ("runtime_edge_cost", int), ("spectrum_methods", int),
                           ("near_distance", int), ("max_near", int), ("min_ochiai", float)):
            raw = os.environ.get("SPECREPAIR_" + name.upper())
            if raw:
                values[name] = kind(raw)
        return cls(**values)


@dataclass
class Selected:
    method: str                        # source signature
    bytecode: str
    file: str
    lines: list[int]
    executed: bool
    distance: int
    rank: int
    reasons: list[str] = field(default_factory=list)
    test_classes: list[str] = field(default_factory=list)    # test classes that ran the method (spectrum)


def failure_location(trace: str, index: SourceIndex, test_roots: list[str]) -> dict[str, Any]:
    """Where the failing test observes the failure.

    Assertion failures: the assertion statement in test code (the checked value
    is what depends on the program). Exceptions: the innermost frame in project
    production code, falling back to the innermost project frame.
    """
    frames = stack_frames(trace)
    if not frames:
        raise ValueError("NO_STACK_TRACE")
    lines = [l for l in trace.strip().splitlines() if l.strip()]
    # Defects4J `failing_tests`: "--- Class::test" then the exception line.
    header = next((l for l in lines if not l.startswith("---")), "")
    exception = header.split(":", 1)[0].strip()
    assertion = bool(ASSERTION_ERRORS.search(header))
    first_line = header
    in_tests = lambda m: any(m.file.startswith(root) for root in test_roots)
    project = []
    for owner, name, file, line in frames:
        if owner.startswith(TEST_FRAMEWORK):
            continue
        method = index.at(file, line, owner)
        if method is not None:
            project.append((method, line))
    if not project:
        raise ValueError("NO_PROJECT_FRAME")
    if assertion:
        method, line = project[0]
        return {"kind": "assertion", "exception": exception, "method": method.signature, "bytecode": method.bytecode_signature,
                "file": method.file, "line": line, "message": first_line}
    production = [(m, l) for m, l in project if not in_tests(m)]
    method, line = (production or project)[0]
    return {"kind": "exception", "exception": exception, "method": method.signature, "bytecode": method.bytecode_signature,
            "file": method.file, "line": line, "message": first_line,
            "frames": [{"method": m.signature, "line": l} for m, l in project]}


def neighbourhood(co: Checkout, index: SourceIndex, trigger: str, location: dict, executed: list[str], output: Path, limits: Limits,
                  lines: dict | None = None) -> dict:
    """WALA dependency neighbourhood of one failing test's failure location."""
    test_class, test_name = trigger.split("::")
    roots, entry = harness(index, test_class, test_name, co.classpath, output, str(Path(co.java).with_name("javac")))
    request = {"operation": "neighbourhood", "classpath": os.pathsep.join([roots] + co.classpath), "entrypoints": [entry],
               "criterion": {"method": location["bytecode"], "line": location["line"], "kind": location["kind"]}, "exclusions": str(tool_path("wala_exclusions")),
               "limits": {"max_depth": limits.max_depth, "max_statements": limits.max_statements},
               "heap_model": limits.heap_model, "executed": executed}
    if limits.executed_lines_only and lines:
        # The failure line itself must stay a seed even if JaCoCo has no probe on it.
        merged = {k: list(v) for k, v in lines.items()}
        owner = index.methods[location["method"]].binary_owner if location["method"] in index.methods else None
        if owner:
            merged.setdefault(owner, []).append(location["line"])
        request["executed_lines"] = merged
    production = {m.bytecode_signature for m in index.methods.values() if not m.file.startswith(co.test_prefixes)}
    try:
        graph = java_analysis(request, output / "analysis", co.java)
    except RuntimeError as exc:
        if "NO_CRITERION_STATEMENT" not in str(exc) or not executed:
            raise
        graph = None
    missing = [m for m in (graph or {}).get("executed_not_in_call_graph", executed) if m in production]
    if graph is not None and not missing:
        return graph
    # Reflection, serialization or generated code (e.g. CGLIB proxies) can
    # hide executed methods from the static call graph. Root the methods the
    # failing test actually executed and connect their unresolved dispatch
    # conservatively.
    request["extra_entrypoints"] = executed
    because = "criterion not reachable statically" if graph is None else str(len(missing)) + " executed production methods absent from the static call graph"
    frames = [location] + [{"method": f["method"], "line": f["line"]} for f in location.get("frames", [])[1:]]
    for depth, frame in enumerate(frames):
        method = index.methods.get(frame["method"])
        if method is None:
            continue
        request["criterion"] = {"method": method.bytecode_signature, "line": frame["line"], "kind": location["kind"] if depth == 0 else "exception"}
        try:
            rooted = java_analysis(request, output / ("analysis-rooted" + ("" if depth == 0 else "-frame" + str(depth))), co.java)
        except RuntimeError as exc:
            # A frame with no analyzable statement (e.g. a method only called
            # from generated proxy code) moves to the next outer frame.
            if "NO_CRITERION_STATEMENT" in str(exc):
                continue
            raise
        rooted["rooted_because"] = because
        if depth:
            rooted["criterion_frame"] = {"depth": depth, "method": frame["method"], "line": frame["line"],
                                         "note": "inner frames had no analyzable statement; started from an outer frame of the same stack"}
        return rooted
    raise RuntimeError("NO_CRITERION_STATEMENT in every frame of the failing stack")


def runtime_edges(index: SourceIndex, calls: list[dict], missing: set[str]) -> list[dict]:
    """Recorded caller -> callee pairs the static call graph is likely to miss.

    Kept: calls that went through non-project frames (reflection,
    serialization, generated proxies: `via`), and calls into executed methods
    the static call graph does not contain. Direct calls between project
    methods are already static edges.
    """
    out = {}
    for call in calls:
        callee = index.by_bytecode.get(call["callee"])
        caller = None
        if call["caller_line"] > 0:
            # Anonymous and local classes are indexed under their enclosing named class.
            caller = index.at(call["caller_file"], call["caller_line"], call["caller_owner"]) or index.at(call["caller_file"], call["caller_line"])
        if callee is None or caller is None or caller.signature == callee.signature:
            continue
        if not call["via"] and callee.bytecode_signature not in missing:
            continue
        out[(caller.bytecode_signature, callee.bytecode_signature)] = {"caller": caller.bytecode_signature, "callee": callee.bytecode_signature,
                                                                      "via": call["via"]}
    return list(out.values())


def test_vocabulary(index: SourceIndex, locations: list[dict]) -> str:
    """Source text of the failing tests and test methods on their stacks."""
    texts = []
    for location in locations:
        test_class, _, test_name = location.get("trigger", "").partition("::")
        texts.extend(m.source for m in index.lookup(test_class, test_name))
        for frame in location.get("frames", []):
            method = index.methods.get(frame["method"])
            if method is not None:
                texts.append(method.source)
        if location.get("kind") == "assertion" and location.get("method") in index.methods:
            texts.append(index.methods[location["method"]].source)
    return "\n".join(texts)


def select(index: SourceIndex, test_roots: list[str], locations: list[dict], graphs: list[dict], executed: set[str], limits: Limits,
           runtime: list[list[dict]] | None = None, scores: dict[str, dict] | None = None) -> list[Selected]:
    """Merge per-test neighbourhoods (plus recorded runtime call edges) and fill the method budget.
    `scores`: the spectrum per method signature; executed methods are ranked by it first."""
    candidates: dict[str, dict] = {}
    vocabulary = test_vocabulary(index, locations)

    def add(bytecode: str, distance: int, reason: str, lines=(), value_flow: bool = True):
        method = index.by_bytecode.get(bytecode)
        if method is None:
            return
        if not limits.include_tests and any(method.file.startswith(r) for r in test_roots):
            return
        entry = candidates.setdefault(method.signature, {"method": method, "distance": distance, "reasons": [], "lines": set(), "value_flow": value_flow, "tests": set()})
        entry["tests"].add(current_test[0])
        if distance < entry["distance"] or (distance == entry["distance"] and value_flow):
            entry["value_flow"] = value_flow if distance < entry["distance"] else entry["value_flow"] or value_flow
        entry["distance"] = min(entry["distance"], distance)
        if reason not in entry["reasons"]:
            entry["reasons"].append(reason)
        entry["lines"].update(l for l in lines if l and l > 0)
        entry["slice_lines"] = max(entry.get("slice_lines", 0), len([l for l in lines if l and l > 0]))

    current_test = [""]
    for number, (location, graph) in enumerate(zip(locations, graphs)):
        test = location.get("trigger", "")
        current_test[0] = test
        add(location["bytecode"], 0, "failure location (" + location["kind"] + " " + location["exception"] + ") in " + test, [location["line"]])
        for frame in location.get("frames", [])[1:]:
            method = index.methods.get(frame["method"])
            if method is not None:
                add(method.bytecode_signature, 1, "on the failing stack of " + test, [frame["line"]])
        for record in graph.get("methods", []):
            relations = [r for r in record.get("relations", []) if r != "failure_location"]
            how = "/".join(relations) or "intra-method"
            origin = record.get("reached_from")
            reason = "backward " + how + " dependency" + (" via " + short(origin, index) if origin else "") + ", distance " + str(record["distance"])
            add(record["method"], record["distance"], reason, record.get("lines", []), record.get("reached_by") not in ("call_completion",))
        for record in graph.get("call_neighbours", []):
            relation = ", ".join(sorted(short_relation(r, index) for r in record.get("relations", [])))
            add(record["method"], record["distance"], "call-graph neighbour: " + relation + ", distance " + str(record["distance"]), value_flow=False)
        # Runtime call edges, in both directions, from everything reached so far (test methods included, as
        # starting points only). Each edge costs runtime_edge_cost.
        edges = runtime[number] if runtime and number < len(runtime) else []
        distance = {location["bytecode"]: 0}
        for frame in location.get("frames", [])[1:]:
            if frame["method"] in index.methods:
                distance.setdefault(index.methods[frame["method"]].bytecode_signature, 1)
        for entry in candidates.values():
            if test in entry["tests"]:
                b = entry["method"].bytecode_signature
                distance[b] = min(distance.get(b, entry["distance"]), entry["distance"])
        frontier = sorted(distance, key=distance.get)
        while frontier:
            node = frontier.pop(0)
            for edge in edges:
                for here, there, word in ((edge["caller"], edge["callee"], "called by"), (edge["callee"], edge["caller"], "calls")):
                    if here != node:
                        continue
                    reached = distance[node] + limits.runtime_edge_cost
                    if reached > limits.max_depth or reached >= distance.get(there, reached + 1):
                        continue
                    distance[there] = reached
                    frontier.append(there)
                    via = (" through " + edge["via"]) if edge["via"] else ""
                    add(there, reached, "runtime call: " + word + " " + short(node, index) + via + " (not in the static call graph), distance "
                        + str(reached), value_flow=False)

    executed_group, static_group = [], []
    for signature, entry in candidates.items():
        (executed_group if entry["method"].bytecode_signature in executed else static_group).append(entry)
    # Nearer first; at equal distance, in order:
    #  - values (data, heap, control, parameters, returns) reaching the failure
    #    before relations only through a call's completion or the call graph;
    #  - related to more of the failing tests (independent neighbourhoods);
    #  - declared in a class the failing tests mention by name;
    #  - ordinary methods before constructors, initializers and trivial
    #    accessors, which are usually context rather than behaviour;
    #  - more of the method's own statements on the dependency paths.
    for entry in candidates.values():
        m = entry["method"]
        entry["named_by_test"] = bool(re.search(r"\b" + re.escape(m.owner.rsplit(".", 1)[-1]) + r"\b", vocabulary))
        entry["plumbing"] = m.name in ("<init>", "<clinit>") or (m.end - m.start <= 2 and not m.parameters)
    spectrum_of = lambda e: round((scores or {}).get(e["method"].signature, {}).get("ochiai", 0.0), 2) if scores else 0.0
    # The spectrum breaks ties within a distance; it never moves a method ahead of a nearer one.
    order = lambda e: (e["distance"], -spectrum_of(e), not e["value_flow"], -len(e["tests"]), not e["named_by_test"], e["plumbing"],
                       -e.get("slice_lines", 0), e["method"].signature)
    executed_group.sort(key=order)
    static_group.sort(key=order)
    # Dynamic budget: the executed methods near the failure (distance <= near_distance), as many as there are up to max_near.
    # Within them the failure location (distance 0) comes first, then the spectrum decides: methods the failing tests run
    # and few passing tests run first; generic ones that most passing tests run (Ochiai < min_ochiai) are left out.
    # Without a spectrum only distances 0-1 count as near. max_methods is the minimum, filled in the usual order.
    near = [e for e in executed_group if e["distance"] <= (limits.near_distance if scores else min(1, limits.near_distance))]
    if scores:
        near.sort(key=lambda e: (e["distance"] > 0, -spectrum_of(e)) + order(e))
        near = [e for e in near if e["distance"] == 0 or spectrum_of(e) >= limits.min_ochiai]
    near = near[:limits.max_near]
    rest = [e for e in executed_group if all(e is not n for n in near)]
    reserved = min(len(static_group), int(round(limits.max_methods * limits.unexecuted_share)))
    chosen_executed = near + rest[:max(0, limits.max_methods - reserved - len(near))]
    take_static = min(len(static_group), max(reserved, limits.max_methods - len(chosen_executed)))
    chosen = chosen_executed + static_group[:take_static]
    select.ranked = [(e["method"].signature, e["distance"], e["method"].bytecode_signature in executed, e["value_flow"]) for e in sorted(executed_group + static_group, key=order)]
    select.order = order
    result = []
    for rank, entry in enumerate(sorted(chosen, key=order), 1):
        m = entry["method"]
        executed_flag = m.bytecode_signature in executed
        reasons = entry["reasons"] + (["executed by the failing test(s)"] if executed_flag else ["not executed by the failing test(s); statically related"])
        if len(locations) > 1:
            reasons.append("related to " + str(len(entry["tests"])) + " of " + str(len(locations)) + " failing tests")
        if entry["named_by_test"]:
            reasons.append("its class is named in the failing test code")
        hit = (scores or {}).get(m.signature)
        if hit:
            reasons.append("run by " + str(hit["failing"]) + " failing and " + str(hit["passing"]) + " passing tests (Ochiai " + str(hit["ochiai"]) + ")")
        result.append(Selected(m.signature, m.bytecode_signature, index.relative(m.file), sorted(entry["lines"]), executed_flag, entry["distance"], rank, reasons,
                               list((hit or {}).get("classes", []))))
    return result


def short(bytecode: str, index: SourceIndex) -> str:
    method = index.by_bytecode.get(bytecode)
    return method.signature if method else bytecode


def short_relation(relation: str, index: SourceIndex) -> str:
    kind, _, anchor = relation.partition(":")
    return kind.replace("_", " ") + " " + short(anchor, index)


def identify(co: Checkout, output: Path, limits: Limits | None = None) -> dict:
    """Run Step 1 for every trigger test; write `methods.json`."""
    limits = limits or Limits.from_env()
    index = SourceIndex(co.roots)
    test_roots = list(co.test_prefixes)
    locations, graphs, executed, per_test, runtime = [], [], set(), [], []
    for number, trigger in enumerate(co.triggers):
        directory = output / ("test-" + str(number))
        run_info = run_trigger(co, trigger, directory)
        co.failures[trigger] = run_info["stacktrace"]
        (directory / "failing_tests.txt").write_text(run_info["stacktrace"])
        record = {"trigger": trigger, "coverage_status": run_info["coverage_status"]}
        try:
            location = failure_location(run_info["stacktrace"], index, test_roots)
            location["trigger"] = trigger
            # Stack frames executed even when JaCoCo saw no probe in them.
            frames = {index.methods[f["method"]].bytecode_signature for f in location.get("frames", []) if f["method"] in index.methods}
            covered = set(run_info["coverage"]) | frames | {location["bytecode"]}
            graph = neighbourhood(co, index, trigger, location, sorted(covered), directory, limits, run_info.get("lines"))
            calls = runtime_edges(index, run_info.get("runtime_calls", []), set(graph.get("executed_not_in_call_graph", [])))
            locations.append(location)
            graphs.append(graph)
            runtime.append(calls)
            executed |= covered
            record.update(runtime_calls={"status": run_info.get("runtime_calls_status"), "recorded": len(run_info.get("runtime_calls", [])),
                                         "missed_by_static_analysis": len(calls)})
            record.update(status="PASS", location=location, methods_reached=len(graph.get("methods", [])),
                          neighbours=len(graph.get("call_neighbours", [])), truncated=graph.get("truncated"),
                          rooted=graph.get("rooted_because"), executed_not_in_call_graph=len(graph.get("executed_not_in_call_graph", [])),
                          line_filter=graph.get("line_filter"), pruned_statements=graph.get("pruned_statements"))
        except Exception as exc:
            record.update(status="FAILED", error=str(exc)[:1500])
        per_test.append(record)
    selected = select(index, test_roots, locations, graphs, executed, limits, runtime) if locations else []
    spectrum_run = {"status": "not run"}
    if selected and limits.spectrum_methods > 0 and os.environ.get("SPECREPAIR_SPECTRUM", "1") != "0":
        candidates = [m for m, _, ran, _ in getattr(select, "ranked", []) if ran][:limits.spectrum_methods]
        try:
            from .check import Javac
            from .runtime import spectrum
            javac = Javac(str(Path(co.java).with_name("javac")) if co.java != "java" else "javac", co.classpath, index, output / "spectrum-javac")
            javac.checkout = co
            scores, spectrum_run = spectrum(javac, candidates, output / "spectrum")
            if scores:
                selected = select(index, test_roots, locations, graphs, executed, limits, runtime, scores)
                spectrum_run["top"] = sorted(({"method": k, **v} for k, v in scores.items()), key=lambda r: -r["ochiai"])
        except Exception as exc:          # the spectrum only reorders; Step 1 stands without it
            spectrum_run = {"status": "failed", "reason": str(exc)[:1000]}
    edges = []
    keep = {s.bytecode for s in selected}
    for calls in runtime:
        for call in calls:
            if call["caller"] in keep and call["callee"] in keep:
                edges.append({"from": short(call["caller"], index), "to": short(call["callee"], index), "kind": "calls",
                              "observed": "runtime" + (" via " + call["via"] if call["via"] else "")})
    for graph in graphs:
        for edge in graph.get("edges", []):
            if edge["from"] in keep and edge["to"] in keep:
                edges.append({"from": short(edge["from"], index), "to": short(edge["to"], index), "kind": edge["kind"],
                              "from_line": edge["from_line"], "to_line": edge["to_line"]})
        for call in graph.get("calls", []):
            if call["caller"] in keep and call["callee"] in keep:
                edges.append({"from": short(call["caller"], index), "to": short(call["callee"], index), "kind": "calls", "from_line": call["line"]})
    unique = {tuple(sorted(e.items())): e for e in edges}
    ranked = getattr(select, "ranked", [])
    result = {"bug_id": co.bug_id, "status": "PASS" if selected else "FAILED", "limits": asdict(limits), "tests": per_test,
              "selected": [asdict(s) for s in selected], "relationships": list(unique.values()), "spectrum": spectrum_run,
              "candidates": {"total": len(ranked), "top": [{"method": m, "distance": d, "executed": x, "value_flow": v} for m, d, x, v in ranked[:60]]},
              "note": "Failure locations are starting points, not assumed bug locations."}
    save(output / "methods.json", result)
    return result
