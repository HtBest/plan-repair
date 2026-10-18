package org.specrepair;

import com.ibm.wala.ipa.callgraph.*;
import com.ibm.wala.ipa.callgraph.propagation.*;
import com.ibm.wala.ipa.modref.*;
import com.ibm.wala.ipa.slicer.*;
import com.ibm.wala.ssa.*;
import java.util.*;

/**
 * Actual heap def/use edges with a conservative, flow-insensitive abstraction.
 * Every write whose abstract location may alias a read is a predecessor of that
 * read, irrespective of order or procedure. No strong update discards a writer.
 * This trades precision for bounded construction, not heap dependencies for a
 * call graph. Scalar/parameter/return/control edges come from a WALA SDG.
 */
final class HeapDependenceGraph {
  final SDG<InstanceKey> scalar;
  final Map<Statement, Set<PointerKey>> reads = new HashMap<>();
  final Map<PointerKey, Set<Statement>> writers = new HashMap<>();
  final Map<Statement, Set<Statement>> dispatchPredecessors = new HashMap<>();
  final Map<Statement, Set<Statement>> completionPredecessors = new HashMap<>();
  final Map<CGNode, List<Statement>> completionSources = new HashMap<>();
  final Map<Statement, Set<Statement>> summaryPredecessors = new HashMap<>();
  final Map<Statement, com.ibm.wala.classLoader.IField> getterReads = new HashMap<>();
  final Map<Statement, String> bytecodeSummaries = new HashMap<>();
  int dispatchFallbackEdges;
  int callCompletionEdges;
  final Set<Statement> dispatchFallbackCalls = new HashSet<>();
  int heapReadStatements, heapWriteStatements;

  HeapDependenceGraph(CallGraph cg, PointerAnalysis<InstanceKey> pa, ModRef<InstanceKey> modRef, boolean fallbackDispatch) {
    scalar = new SDG<>(cg, pa, Slicer.DataDependenceOptions.NO_HEAP, Slicer.ControlDependenceOptions.FULL);
    ExtendedHeapModel model=modRef.makeHeapModel(pa);
    AnalysisCacheImpl summaryCache=new AnalysisCacheImpl();
    for(CGNode node:cg) {
      IR ir=node.getIR();
      if(ir==null)continue;
      SSAInstruction[] instructions=ir.getInstructions();
      for(int i=0;i<instructions.length;i++) {
        SSAInstruction instruction=instructions[i];
        if(instruction==null)continue;
        Statement statement=new NormalStatement(node,i);
        Set<PointerKey> used=modRef.getRef(node,model,pa,instruction,null);
        Set<PointerKey> modified=modRef.getMod(node,model,pa,instruction,null);
        if(!used.isEmpty()){reads.put(statement,used);heapReadStatements++;}
        if(!modified.isEmpty())heapWriteStatements++;
        for(PointerKey location:modified)writers.computeIfAbsent(location,k->new LinkedHashSet<>()).add(statement);
        if(instruction instanceof SSAAbstractInvokeInstruction) {
          SSAAbstractInvokeInstruction call=(SSAAbstractInvokeInstruction)instruction;
          Set<CGNode> targets=cg.getPossibleTargets(node,call.getCallSite());
          for(CGNode target:targets)addCompletion(statement,target);
          if(targets.isEmpty()) {
            com.ibm.wala.classLoader.IMethod method=pa.getClassHierarchy().resolveMethod(call.getDeclaredTarget());
            com.ibm.wala.classLoader.IField field=verifiedGetter(method,summaryCache,pa);
            if(field!=null) {
              // The exact bytecode is a non-overridable instance field load and
              // return. Preserve every matching heap writer and the receiver's
              // value/nullness. This is a structural summary, not a name list.
              getterReads.put(statement,field);
              bytecodeSummaries.put(statement,method.getSignature()+" reads "+field.getReference()+"; no writes; null receiver throws NPE");
              for(int argument=0;argument<call.getNumberOfUses();argument++)
                addSummary(new ParamCaller(node,i,call.getUse(argument)),statement);
              if(call.getNumberOfReturnValues()>0)addSummary(statement,new NormalReturnCaller(node,i));
              addSummary(statement,new ExceptionalReturnCaller(node,i));
            }
          }
          if(fallbackDispatch&&targets.isEmpty()) {
            // Reflection can leave receiver points-to sets empty. Covered
            // method roots provide real bodies; use all hierarchy-compatible
            // targets present in this graph, never pick a guessed implementation.
            for(com.ibm.wala.classLoader.IMethod method:pa.getClassHierarchy().getPossibleTargets(call.getDeclaredTarget()))
              for(CGNode target:cg.getNodes(method.getReference())) {
                addCompletion(statement,target);
                dispatchFallbackCalls.add(new NormalStatement(node,i));
                addDispatch(new NormalStatement(node,i),new MethodEntryStatement(target));
                for(int argument=0;argument<call.getNumberOfUses();argument++)
                  addDispatch(new ParamCaller(node,i,call.getUse(argument)),new ParamCallee(target,argument+1));
                if(call.getNumberOfReturnValues()>0)addDispatch(new NormalReturnCallee(target),new NormalReturnCaller(node,i));
                addDispatch(new ExceptionalReturnCallee(target),new ExceptionalReturnCaller(node,i));
              }
          }
        }
      }
    }
    System.err.println("Heap def/use index ready: "+heapReadStatements+" reads, "+heapWriteStatements+" writes, "+writers.size()+" locations");
  }

  private static com.ibm.wala.classLoader.IField verifiedGetter(com.ibm.wala.classLoader.IMethod method,AnalysisCacheImpl cache,PointerAnalysis<InstanceKey> pa) {
    if(method==null||method.isStatic()||method.isNative()||method.isSynchronized()||method.getNumberOfParameters()!=1)return null;
    try {
      if(!method.isFinal()&&!method.isPrivate()&&!java.lang.reflect.Modifier.isFinal(method.getDeclaringClass().getModifiers()))return null;
      IR ir=cache.getIR(method);
      if(ir==null)return null;
      List<SSAInstruction> instructions=new ArrayList<>();
      for(SSAInstruction instruction:ir.getInstructions())if(instruction!=null)instructions.add(instruction);
      if(instructions.size()!=2||!(instructions.get(0) instanceof SSAGetInstruction)||!(instructions.get(1) instanceof SSAReturnInstruction))return null;
      SSAGetInstruction get=(SSAGetInstruction)instructions.get(0);
      SSAReturnInstruction ret=(SSAReturnInstruction)instructions.get(1);
      if(get.isStatic()||get.getRef()!=ir.getParameter(0)||ret.returnsVoid()||ret.getResult()!=get.getDef())return null;
      return pa.getClassHierarchy().resolveField(get.getDeclaredField());
    } catch(RuntimeException unsupported) { return null; }
  }

  private void addSummary(Statement from,Statement to) {
    summaryPredecessors.computeIfAbsent(to,k->new LinkedHashSet<>()).add(from);
  }

  private void addCompletion(Statement call,CGNode target) {
    // Whether a call returns or throws can control a later assertion even
    // when its result is unused. WALA's local invoke-to-successor control
    // edge alone does not traverse the callee's completion conditions.
    for(Statement source:completionSources.computeIfAbsent(target,node->{
      List<Statement> result=new ArrayList<>();
      IR ir=node.getIR();
      if(ir==null)return result;
      SSAInstruction[] instructions=ir.getInstructions();
      for(int i=0;i<instructions.length;i++)
        if(instructions[i] instanceof SSAReturnInstruction)result.add(new NormalStatement(node,i));
      result.add(new ExceptionalReturnCallee(node));
      return result;
    }))if(completionPredecessors.computeIfAbsent(call,k->new LinkedHashSet<>()).add(source))callCompletionEdges++;
  }

  private void addDispatch(Statement from,Statement to) {
    if(dispatchPredecessors.computeIfAbsent(to,k->new LinkedHashSet<>()).add(from))dispatchFallbackEdges++;
  }

  Set<Statement> predecessors(Statement to) {
    Set<Statement> result=new LinkedHashSet<>();
    scalar.getPredNodes(to).forEachRemaining(result::add);
    result.addAll(dispatchPredecessors.getOrDefault(to,Collections.emptySet()));
    result.addAll(completionPredecessors.getOrDefault(to,Collections.emptySet()));
    result.addAll(summaryPredecessors.getOrDefault(to,Collections.emptySet()));
    com.ibm.wala.classLoader.IField field=getterReads.get(to);
    if(field!=null)for(Map.Entry<PointerKey,Set<Statement>> entry:writers.entrySet())
      if(entry.getKey() instanceof InstanceFieldKey&&field.equals(((InstanceFieldKey)entry.getKey()).getField()))result.addAll(entry.getValue());
    for(PointerKey location:reads.getOrDefault(to,Collections.emptySet()))
      result.addAll(writers.getOrDefault(location,Collections.emptySet()));
    return result;
  }

  Set<String> labels(Statement from,Statement to) {
    Set<String> result=new TreeSet<>();
    if(scalar.hasEdge(from,to))scalar.getEdgeLabels(from,to).forEach(label->result.add(label.toString()));
    if(dispatchPredecessors.getOrDefault(to,Collections.emptySet()).contains(from))result.add("CONSERVATIVE_DISPATCH_DEP");
    if(completionPredecessors.getOrDefault(to,Collections.emptySet()).contains(from))result.add("CALL_COMPLETION_DEP");
    if(summaryPredecessors.getOrDefault(to,Collections.emptySet()).contains(from))result.add("BYTECODE_GETTER_DEP");
    com.ibm.wala.classLoader.IField field=getterReads.get(to);
    if(field!=null)for(Map.Entry<PointerKey,Set<Statement>> entry:writers.entrySet())
      if(entry.getKey() instanceof InstanceFieldKey&&field.equals(((InstanceFieldKey)entry.getKey()).getField())&&entry.getValue().contains(from))result.add("BYTECODE_GETTER_HEAP_DEP");
    for(PointerKey location:reads.getOrDefault(to,Collections.emptySet()))
      if(writers.getOrDefault(location,Collections.emptySet()).contains(from))result.add("HEAP_DATA_DEP");
    return result;
  }
}
