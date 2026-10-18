package org.specrepair;

import com.fasterxml.jackson.databind.*;
import com.ibm.wala.classLoader.*;
import com.ibm.wala.core.util.config.AnalysisScopeReader;
import com.ibm.wala.ipa.callgraph.*;
import com.ibm.wala.ipa.callgraph.impl.DefaultEntrypoint;
import com.ibm.wala.ipa.callgraph.impl.Util;
import com.ibm.wala.ipa.callgraph.propagation.InstanceKey;
import com.ibm.wala.ipa.cha.*;
import com.ibm.wala.ipa.slicer.*;
import com.ibm.wala.ssa.*;
import com.ibm.wala.types.ClassLoaderReference;
import java.io.*;
import java.util.*;

/**
 * Step 1 analysis bridge: method-level dependency neighbourhood of a failure.
 *
 * Input JSON: classpath, entrypoints (bytecode signatures of test entry
 * methods), criterion {method, line}, optional exclusions file, limits
 * {max_depth, max_statements}. The failure location is a starting point, not
 * an assumed bug location.
 *
 * Output: for each project method reached, its shortest dependency distance
 * from the failure location and why it is related. Distances come from a
 * backward walk over statement-level dependence edges (data incl. heap
 * def/use, control, parameter/return, call completion); a method's distance
 * is the number of project-method boundaries crossed (library code is free;
 * a dependence only on a callee's normal completion costs 2). Callers and callees of related
 * methods in the call graph are reported separately with their own distance,
 * so static neighbours outside the slice remain visible.
 */
public final class Analyzer {
  static final ObjectMapper JSON = new ObjectMapper();

  static Map<String, Object> map(Object... fields) {
    Map<String, Object> result = new LinkedHashMap<>();
    for (int i = 0; i < fields.length; i += 2) result.put((String) fields[i], fields[i + 1]);
    return result;
  }

  static boolean application(CGNode node) {
    return node.getMethod().getDeclaringClass().getClassLoader().getReference().equals(ClassLoaderReference.Application);
  }

  static int line(CGNode node, int instructionIndex) {
    try {
      IBytecodeMethod<?> method = (IBytecodeMethod<?>) node.getMethod();
      return method.getLineNumber(method.getBytecodeIndex(instructionIndex));
    } catch (Exception ignored) { return -1; }
  }

  static int line(Statement statement) {
    if (!(statement instanceof StatementWithInstructionIndex)) return -1;
    return line(statement.getNode(), ((StatementWithInstructionIndex) statement).getInstructionIndex());
  }

  /** Short, stable label for a statement-level edge kind. */
  static String kind(Set<String> labels, Statement from, Statement to) {
    if (labels.contains("HEAP_DATA_DEP") || labels.contains("BYTECODE_GETTER_HEAP_DEP")) return "heap";
    if (labels.contains("CALL_COMPLETION_DEP")) return "call_completion";
    for (String label : labels) if (label.contains("CONTROL")) return "control";
    if (from.getKind() == Statement.Kind.PARAM_CALLER || to.getKind() == Statement.Kind.PARAM_CALLEE) return "parameter";
    if (from.getKind() == Statement.Kind.NORMAL_RET_CALLEE || to.getKind() == Statement.Kind.NORMAL_RET_CALLER) return "return";
    return "data";
  }

  static Object neighbourhood(JsonNode request) throws Exception {
    File exclusions = request.hasNonNull("exclusions") ? new File(request.path("exclusions").asText()) : null;
    AnalysisScope scope = AnalysisScopeReader.instance.makeJavaBinaryAnalysisScope(request.path("classpath").asText(), exclusions);
    IClassHierarchy cha = ClassHierarchyFactory.make(scope);
    Set<String> wanted = new HashSet<>();
    request.path("entrypoints").forEach(n -> wanted.add(n.asText()));
    // Methods the failing test executed (coverage) can be added as extra roots
    // when reflection or generated code hides them from the static call graph.
    boolean rooted = request.path("extra_entrypoints").size() > 0;
    request.path("extra_entrypoints").forEach(n -> wanted.add(n.asText()));
    List<Entrypoint> entries = new ArrayList<>();
    for (IClass klass : cha) {
      if (!klass.getClassLoader().getReference().equals(ClassLoaderReference.Application)) continue;
      for (IMethod method : klass.getDeclaredMethods())
        if (wanted.contains(method.getSignature())) entries.add(new DefaultEntrypoint(method, cha));
    }
    if (entries.isEmpty()) throw new IllegalArgumentException("No exact entrypoint signatures resolved");
    AnalysisOptions options = new AnalysisOptions(scope, entries);
    options.setReflectionOptions(AnalysisOptions.ReflectionOptions.NONE);
    CallGraphBuilder<InstanceKey> builder = Util.makeZeroOneCFABuilder(com.ibm.wala.classLoader.Language.JAVA, options, new AnalysisCacheImpl(), cha);
    CallGraph cg = builder.makeCallGraph(options, null);
    System.err.println("Call graph ready: " + cg.getNumberOfNodes() + " nodes");
    // Executed project methods (from coverage) that the static call graph
    // does not contain: a measure of reflection/generated-code blind spots.
    Set<String> inGraph = new HashSet<>();
    for (CGNode n : cg) if (application(n)) inGraph.add(n.getMethod().getSignature());
    List<String> executedMissing = new ArrayList<>();
    request.path("executed").forEach(e -> { if (!inGraph.contains(e.asText())) executedMissing.add(e.asText()); });

    String target = request.path("criterion").path("method").asText();
    int targetLine = request.path("criterion").path("line").asInt(-1);
    boolean assertion = request.path("criterion").path("kind").asText("").equals("assertion");
    List<Statement> seeds = new ArrayList<>();
    for (CGNode n : cg) {
      if (!n.getMethod().getSignature().equals(target) || n.getIR() == null) continue;
      SSAInstruction[] instructions = n.getIR().getInstructions();
      for (int i = 0; i < instructions.length; i++) {
        if (instructions[i] == null || (targetLine >= 0 && line(n, i) != targetLine)) continue;
        if (assertion && instructions[i] instanceof SSAAbstractInvokeInstruction && testFramework(((SSAAbstractInvokeInstruction) instructions[i]).getDeclaredTarget())) {
          SSAAbstractInvokeInstruction invoke = (SSAAbstractInvokeInstruction) instructions[i];
          com.ibm.wala.types.MethodReference ref = invoke.getDeclaredTarget();
          String name = ref.getName().toString();
          if (name.equals("fail")) {
            // Reaching fail() is the violated expectation: what matters is
            // the control path to it, not the message text.
            seeds.add(new NormalStatement(n, i));
            continue;
          }
          // The checked values are the assertion's arguments; a leading
          // String message is only reporting text and is skipped.
          int first = invoke.isStatic() ? 0 : 1;
          if (hasMessage(ref)) first++;
          for (int use = first; use < invoke.getNumberOfUses(); use++) seeds.add(new ParamCaller(n, i, invoke.getUse(use)));
          continue;
        }
        seeds.add(new NormalStatement(n, i));
      }
    }
    if (seeds.isEmpty()) throw new IllegalArgumentException("NO_CRITERION_STATEMENT: no call-graph statement matches the failure location " + target + ":" + targetLine);

    // Heap locations: "allocation-site" uses the pointer analysis' abstract
    // objects; "type-field" merges all instances of a concrete type (coarser,
    // more spurious heap paths, cheaper).
    String heap = request.path("heap_model").asText("allocation-site");
    if (!heap.equals("allocation-site") && !heap.equals("type-field")) throw new IllegalArgumentException("Unknown heap model " + heap);
    HeapDependenceGraph graph = new HeapDependenceGraph(cg, builder.getPointerAnalysis(),
        heap.equals("type-field") ? new TypeFieldModRef() : new com.ibm.wala.ipa.modref.ModRef<InstanceKey>(), rooted);
    int maxDepth = request.path("limits").path("max_depth").asInt(4);
    int maxStatements = request.path("limits").path("max_statements").asInt(400000);

    // Executed lines per application class (JaCoCo, of this failing test).
    // When given, dependencies are followed only through statements whose
    // source line was executed, approximating a dynamic slice of the run.
    Map<String, Set<Integer>> executedLines = new HashMap<>();
    request.path("executed_lines").fields().forEachRemaining(entry -> {
      Set<Integer> lines = new HashSet<>();
      entry.getValue().forEach(l -> lines.add(l.asInt()));
      executedLines.put(entry.getKey(), lines);
    });
    boolean lineFilter = !executedLines.isEmpty();
    // Also prune classes the failing test never loaded (no executed line).
    boolean executedClassesOnly = lineFilter && request.path("prune_unexecuted_classes").asBoolean(true);
    int[] pruned = {0};

    // Shortest paths (Dijkstra; small integer costs): an edge inside one
    // method costs 0, crossing a method boundary 1, and a dependence only on
    // a callee's normal completion (no value flows) 2.
    Map<Statement, Integer> distance = new HashMap<>();
    Map<Statement, Statement> via = new HashMap<>();
    Map<Statement, String> viaKind = new HashMap<>();
    List<Deque<Statement>> buckets = new ArrayList<>();
    for (int b = 0; b <= maxDepth; b++) buckets.add(new ArrayDeque<>());
    for (Statement seed : seeds) { distance.put(seed, 0); buckets.get(0).add(seed); }
    boolean truncated = false;
    for (int current = 0; current <= maxDepth; current++) {
      Deque<Statement> bucket = buckets.get(current);
      while (!bucket.isEmpty()) {
        Statement to = bucket.removeFirst();
        if (distance.get(to) != current) continue;  // stale entry
        for (Statement from : graph.predecessors(to)) {
          // WALA's synthetic root calls every entrypoint (including the extra
          // coverage roots); its call edges are artefacts, not dependencies.
          if (from.getNode().getMethod().getDeclaringClass().getName().toString().startsWith("Lcom/ibm/wala/")) continue;
          if (lineFilter && application(from.getNode())) {
            int ln = line(from);
            String owner = from.getNode().getMethod().getDeclaringClass().getName().toString().substring(1).replace('/', '.');
            Set<Integer> lines = executedLines.get(owner);
            // Statements with a source line in a class the test ran, on a
            // line it never executed, did not affect this failing run.
            if (ln > 0 && lines != null && !lines.contains(ln)) { pruned[0]++; continue; }
            if (ln > 0 && lines == null && !from.getNode().getMethod().isSynthetic() && executedClassesOnly) { pruned[0]++; continue; }
          }
          // Distance counts project-method boundaries: stepping into library
          // code (JDK, test framework) is free, so a path through e.g.
          // Double.isNaN is as near as a direct one.
          int step = from.getNode().equals(to.getNode()) || !application(from.getNode()) ? 0
              : (graph.labels(from, to).equals(Collections.singleton("CALL_COMPLETION_DEP")) ? 2 : 1);
          int candidate = current + step;
          if (candidate > maxDepth) continue;
          Integer known = distance.get(from);
          if (known != null && known <= candidate) continue;
          if (known == null && distance.size() >= maxStatements) { truncated = true; continue; }
          distance.put(from, candidate);
          via.put(from, to);
          viaKind.put(from, kind(graph.labels(from, to), from, to));
          buckets.get(candidate).addLast(from);
        }
      }
    }

    // Per method: best distance, how it was reached, statement lines involved.
    Map<String, Map<String, Object>> methods = new TreeMap<>();
    for (Map.Entry<Statement, Integer> entry : distance.entrySet()) {
      Statement s = entry.getKey();
      if (!application(s.getNode())) continue;
      String signature = s.getNode().getMethod().getSignature();
      Map<String, Object> record = methods.computeIfAbsent(signature, k -> map("method", k, "distance", Integer.MAX_VALUE,
          "relations", new TreeSet<String>(), "lines", new TreeSet<Integer>(), "reached_from", null));
      int ln = line(s);
      if (ln > 0) ((Set<Integer>) record.get("lines")).add(ln);
      Statement next = via.get(s);
      boolean crossing = next != null && !next.getNode().equals(s.getNode());
      if (crossing) ((Set<String>) record.get("relations")).add(viaKind.get(s));
      // The method's distance and the dependent method on its shortest path.
      if (entry.getValue() < (Integer) record.get("distance") || (crossing && record.get("reached_from") == null && entry.getValue().equals(record.get("distance")))) {
        record.put("distance", entry.getValue());
        record.put("reached_from", crossing ? next.getNode().getMethod().getSignature() : null);
        record.put("reached_by", crossing ? viaKind.get(s) : null);
      }
    }
    String failureSignature = target;
    if (methods.containsKey(failureSignature)) ((Set<String>) methods.get(failureSignature).get("relations")).add("failure_location");

    // Call-graph neighbours (callers/callees) of every dependency-related method.
    Map<String, Map<String, Object>> neighbours = new TreeMap<>();
    for (CGNode n : cg) {
      if (!application(n)) continue;
      String signature = n.getMethod().getSignature();
      Map<String, Object> related = methods.get(signature);
      if (related == null) continue;
      int d = (Integer) related.get("distance");
      for (Iterator<CGNode> it = cg.getSuccNodes(n); it.hasNext(); ) addNeighbour(neighbours, methods, it.next(), "callee_of", signature, d + 1, maxDepth);
      for (Iterator<CGNode> it = cg.getPredNodes(n); it.hasNext(); ) addNeighbour(neighbours, methods, it.next(), "caller_of", signature, d + 1, maxDepth);
    }

    // Direct call edges among all reported project methods.
    Set<String> reported = new HashSet<>(methods.keySet());
    reported.addAll(neighbours.keySet());
    List<Object> calls = new ArrayList<>();
    Set<String> callSeen = new HashSet<>();
    for (CGNode n : cg) {
      if (!application(n) || !reported.contains(n.getMethod().getSignature()) || n.getIR() == null) continue;
      for (Iterator<CallSiteReference> sites = n.iterateCallSites(); sites.hasNext(); ) {
        CallSiteReference site = sites.next();
        for (CGNode callee : cg.getPossibleTargets(n, site)) {
          if (!application(callee) || !reported.contains(callee.getMethod().getSignature())) continue;
          int ln = -1;
          try { ln = ((IBytecodeMethod<?>) n.getMethod()).getLineNumber(site.getProgramCounter()); } catch (Exception ignored) {}
          String key = n.getMethod().getSignature() + "|" + callee.getMethod().getSignature() + "|" + ln;
          if (callSeen.add(key)) calls.add(map("caller", n.getMethod().getSignature(), "callee", callee.getMethod().getSignature(), "line", ln));
        }
      }
    }
    List<Object> edges = new ArrayList<>();
    Set<String> seen = new HashSet<>();
    for (Map.Entry<Statement, Statement> entry : via.entrySet()) {
      Statement from = entry.getKey(), to = entry.getValue();
      if (!application(from.getNode()) || !application(to.getNode()) || from.getNode().equals(to.getNode())) continue;
      String key = from.getNode().getMethod().getSignature() + "|" + to.getNode().getMethod().getSignature() + "|" + viaKind.get(from);
      if (seen.add(key)) edges.add(map("from", from.getNode().getMethod().getSignature(), "to", to.getNode().getMethod().getSignature(),
          "kind", viaKind.get(from), "from_line", line(from), "to_line", line(to)));
    }
    return map("status", "PASS", "tool", "WALA 1.6.10", "criterion", request.path("criterion"),
        "seeds", seeds.size(), "statements_reached", distance.size(), "truncated", truncated,
        "methods", new ArrayList<>(methods.values()), "call_neighbours", new ArrayList<>(neighbours.values()), "edges", edges, "calls", calls,
        "line_filter", lineFilter, "pruned_statements", pruned[0], "extra_entrypoints", rooted, "executed_total", request.path("executed").size(), "executed_not_in_call_graph", executedMissing,
        "configuration", map("call_graph", "zero-one CFA", "heap_model", heap, "heap_flow", "flow-insensitive",
            "distance", "method boundaries crossed on backward dependence paths", "max_depth", maxDepth, "max_statements", maxStatements));
  }

  @SuppressWarnings("unchecked")
  static void addNeighbour(Map<String, Map<String, Object>> neighbours, Map<String, Map<String, Object>> methods, CGNode node,
                           String relation, String anchor, int distance, int maxDepth) {
    if (!application(node) || distance > maxDepth) return;
    String signature = node.getMethod().getSignature();
    if (methods.containsKey(signature)) return;
    Map<String, Object> record = neighbours.computeIfAbsent(signature, k -> map("method", k, "distance", distance, "relations", new TreeSet<String>()));
    ((Set<String>) record.get("relations")).add(relation + ":" + anchor);
    if (distance < (Integer) record.get("distance")) record.put("distance", distance);
  }

  /** JUnit overloads whose first parameter is a failure message. */
  static boolean hasMessage(com.ibm.wala.types.MethodReference ref) {
    int count = ref.getNumberOfParameters();
    if (count == 0 || !ref.getParameterType(0).getName().toString().equals("Ljava/lang/String")) return false;
    String name = ref.getName().toString();
    switch (name) {
      case "assertTrue": case "assertFalse": case "assertNull": case "assertNotNull": return count == 2;
      case "assertSame": case "assertNotSame": case "assertThat": return count == 3;
      case "assertEquals": case "assertArrayEquals": case "assertNotEquals": {
        if (count == 4) return true;  // message, expected, actual, delta
        if (count != 3) return false; // (expected, actual) can be two Strings
        String last = ref.getParameterType(2).getName().toString();
        return !(last.equals("D") || last.equals("F")); // (expected, actual, delta) has no message
      }
      default: return false;
    }
  }

  static boolean testFramework(com.ibm.wala.types.MethodReference reference) {
    String owner = reference.getDeclaringClass().getName().toString();
    return owner.startsWith("Ljunit/") || owner.startsWith("Lorg/junit/") || owner.startsWith("Lorg/hamcrest/");
  }

  public static void main(String[] args) throws Exception {
    JsonNode request = JSON.readTree(new File(args[0]));
    String operation = request.path("operation").asText();
    if (!operation.equals("neighbourhood")) throw new IllegalArgumentException("Unknown operation: " + operation);
    JSON.writeValue(new File(args[1]), neighbourhood(request));
  }
}
