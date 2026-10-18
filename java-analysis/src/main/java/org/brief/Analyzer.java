package org.brief;

import com.fasterxml.jackson.databind.*;
import com.github.javaparser.*;
import com.github.javaparser.ast.*;
import com.github.javaparser.ast.body.*;
import com.github.javaparser.ast.expr.*;
import com.github.javaparser.symbolsolver.JavaSymbolSolver;
import com.github.javaparser.symbolsolver.resolution.typesolvers.*;
import com.ibm.wala.classLoader.Language;
import com.ibm.wala.core.util.config.AnalysisScopeReader;
import com.ibm.wala.ipa.callgraph.*;
import com.ibm.wala.ipa.callgraph.impl.DefaultEntrypoint;
import com.ibm.wala.ipa.callgraph.impl.Util;
import com.ibm.wala.ipa.callgraph.propagation.InstanceKey;
import com.ibm.wala.ipa.cha.*;
import com.ibm.wala.ipa.modref.ModRef;
import com.ibm.wala.ipa.slicer.*;
import com.ibm.wala.ssa.*;
import com.ibm.wala.types.ClassLoaderReference;
import java.io.*;
import java.nio.file.*;
import java.util.*;
import java.util.stream.*;

/** JSON bridge to WALA SDG slicing and JavaParser SymbolSolver. */
public final class Analyzer {
  static final ObjectMapper JSON = new ObjectMapper();
  static Map<String,Object> map(Object... fields) {
    Map<String,Object> result = new LinkedHashMap<>();
    for(int i=0;i<fields.length;i+=2) result.put((String)fields[i],fields[i+1]);
    return result;
  }
  static boolean application(CGNode node) {
    return node.getMethod().getDeclaringClass().getClassLoader().getReference().equals(ClassLoaderReference.Application);
  }
  static int line(Statement statement) {
    if (!(statement instanceof StatementWithInstructionIndex)) return -1;
    try {
      int index=((StatementWithInstructionIndex)statement).getInstructionIndex();
      com.ibm.wala.classLoader.IBytecodeMethod<?> method=(com.ibm.wala.classLoader.IBytecodeMethod<?>)statement.getNode().getMethod();
      return method.getLineNumber(method.getBytecodeIndex(index));
    } catch(Exception ignored) { return -1; }
  }
  static Object slice(JsonNode request) throws Exception {
    String cp=request.path("classpath").asText();
    File exclusions=request.hasNonNull("exclusions")?new File(request.path("exclusions").asText()):null;
    AnalysisScope scope=AnalysisScopeReader.instance.makeJavaBinaryAnalysisScope(cp,exclusions);
    IClassHierarchy cha=ClassHierarchyFactory.make(scope);
    System.err.println("Class hierarchy ready: "+cha.getNumberOfClasses()+" classes");
    List<Entrypoint> entries=new ArrayList<>();
    Set<String> selected=new HashSet<>();
    request.path("entrypoints").forEach(n->selected.add(n.asText()));
    request.path("coverage_entrypoints").forEach(n->selected.add(n.asText()));
    for(com.ibm.wala.classLoader.IClass klass:cha) {
      if (!klass.getClassLoader().getReference().equals(ClassLoaderReference.Application)) continue;
      for(com.ibm.wala.classLoader.IMethod method:klass.getDeclaredMethods())
        if(selected.contains(method.getSignature())) entries.add(new DefaultEntrypoint(method,cha));
    }
    if(entries.isEmpty()) throw new IllegalArgumentException("No exact entrypoint signatures resolved");
    AnalysisOptions options=new AnalysisOptions(scope,entries);
    String reflection=request.path("reflection").asText("NONE");
    try { options.setReflectionOptions(AnalysisOptions.ReflectionOptions.valueOf(reflection)); }
    catch(IllegalArgumentException ex) { throw new IllegalArgumentException("Unsupported reflection mode: "+reflection,ex); }
    String graph=request.path("call_graph").asText("zero-one CFA");
    if(!Arrays.asList("zero CFA","zero-one CFA","vanilla zero-one CFA").contains(graph))throw new IllegalArgumentException("Unsupported call graph: "+graph);
    CallGraphBuilder<InstanceKey> builder;
    if(graph.equals("zero CFA"))builder=Util.makeZeroCFABuilder(Language.JAVA,options,new AnalysisCacheImpl(),cha);
    else if(graph.equals("vanilla zero-one CFA"))builder=Util.makeVanillaZeroOneCFABuilder(Language.JAVA,options,new AnalysisCacheImpl(),cha);
    else builder=Util.makeZeroOneCFABuilder(Language.JAVA,options,new AnalysisCacheImpl(),cha);
    System.err.println("Building call graph: "+graph);
    CallGraph cg=builder.makeCallGraph(options,null);
    System.err.println("Call graph ready: "+cg.getNumberOfNodes()+" nodes");
    String target=request.path("criterion").path("method").asText();
    int targetLine=request.path("criterion").path("line").asInt(-1);
    String call=request.path("criterion").path("call").asText("");
    String assertion=request.path("criterion").path("assertion").asText("");
    String failureCall=request.path("criterion").path("failure_call").asText("");
    List<Statement> seeds=new ArrayList<>();
    for(CGNode n:cg) {
      if(!n.getMethod().getSignature().equals(target)||n.getIR()==null) continue;
      SSAInstruction[] instructions=n.getIR().getInstructions();
      for(int i=0;i<instructions.length;i++) {
        if(instructions[i]==null) continue;
        Statement s=new NormalStatement(n,i);
        if(targetLine>=0 && line(s)!=targetLine) continue;
        if(!assertion.isEmpty()) {
          if(!(instructions[i] instanceof SSAAbstractInvokeInstruction))continue;
          SSAAbstractInvokeInstruction invoke=(SSAAbstractInvokeInstruction)instructions[i];
          com.ibm.wala.types.MethodReference ref=invoke.getDeclaredTarget();
          com.ibm.wala.classLoader.IMethod assertionMethod=cha.resolveMethod(ref);
          String owner=assertionMethod==null?ref.getDeclaringClass().getName().toString():assertionMethod.getDeclaringClass().getName().toString();
          if(!ref.getName().toString().equals(assertion)||!owner.startsWith("Lorg/junit/")&&!owner.startsWith("Ljunit/framework/"))continue;
          int count=ref.getNumberOfParameters(),actual=count-1;
          if(assertion.equals("assertEquals")||assertion.equals("assertArrayEquals")) {
            if(count==2)actual=1;
            else if(count==3) {
              String last=ref.getParameterType(2).getName().toString();
              if(last.equals("D")||last.equals("F"))actual=1;
              else if(ref.getParameterType(0).getName().toString().equals("Ljava/lang/String"))actual=2;
              else throw new IllegalArgumentException("Unrecognized assertion overload: "+ref);
            } else if(count==4&&ref.getParameterType(0).getName().toString().equals("Ljava/lang/String"))actual=2;
            else throw new IllegalArgumentException("Unrecognized assertion overload: "+ref);
          }
          s=new ParamCaller(n,i,invoke.getUse(actual+(invoke.isStatic()?0:1)));
        }
        if(!failureCall.isEmpty()) {
          if(!failureCall.equals("fail"))throw new IllegalArgumentException("Unsupported failure call");
          if(!(instructions[i] instanceof SSAAbstractInvokeInstruction))continue;
          SSAAbstractInvokeInstruction invoke=(SSAAbstractInvokeInstruction)instructions[i];
          com.ibm.wala.classLoader.IMethod resolved=cha.resolveMethod(invoke.getDeclaredTarget());
          if(resolved==null||!resolved.getName().toString().equals("fail"))continue;
          String owner=resolved.getDeclaringClass().getName().toString();
          if(!owner.startsWith("Lorg/junit/")&&!owner.startsWith("Ljunit/framework/"))continue;
          // Reaching fail() is the violated expectation. Slice its control and
          // exception dependencies, rather than treating the message as a value.
        }
        if(!call.isEmpty()) {
          if(!(instructions[i] instanceof SSAAbstractInvokeInstruction)) continue;
          SSAAbstractInvokeInstruction invoke=(SSAAbstractInvokeInstruction)instructions[i];
          if(!invoke.getDeclaredTarget().getSignature().equals(call)) continue;
          if(cg.getPossibleTargets(n,invoke.getCallSite()).isEmpty()&&request.path("coverage_entrypoints").size()==0)throw new IllegalArgumentException("Value-producing call has no resolved target; check lifecycle and dispatch");
          if(invoke.getNumberOfReturnValues()==0) continue;
          s=new NormalReturnCaller(n,i);
        }
        seeds.add(s);
      }
    }
    if(seeds.isEmpty()) throw new IllegalArgumentException("No statement matches slice criterion");
    if((!assertion.isEmpty()||!failureCall.isEmpty())&&seeds.size()!=1)throw new IllegalArgumentException("Assertion criterion is ambiguous");
    System.err.println("Slice seeds resolved: "+seeds.size());
    if(request.path("operation").asText().equals("criterion"))return map("status","PASS","scope","Criterion binding only; no dependence slice computed","criterion",request.path("criterion"),"seeds",seeds.stream().map(Object::toString).collect(Collectors.toList()));
    String heap=request.path("heap_model").asText("type-field");
    if(!Arrays.asList("type-field","allocation-site").contains(heap))throw new IllegalArgumentException("Unsupported dependence heap model: "+heap);
    ModRef<InstanceKey> modRef=heap.equals("type-field")?new TypeFieldModRef():new ModRef<>();
    String heapFlow=request.path("heap_flow").asText("flow-insensitive");
    if(!Arrays.asList("flow-insensitive","reaching-definitions").contains(heapFlow))throw new IllegalArgumentException("Unsupported heap flow: "+heapFlow);
    System.err.println("Building dependence graph with heap model: "+heap+", heap flow: "+heapFlow);
    HeapDependenceGraph conservative=heapFlow.equals("flow-insensitive")?new HeapDependenceGraph(cg,builder.getPointerAnalysis(),modRef,request.path("coverage_entrypoints").size()>0):null;
    SDG<InstanceKey> sdg=conservative!=null?conservative.scalar:new SDG<>(cg,builder.getPointerAnalysis(),modRef,Slicer.DataDependenceOptions.FULL,Slicer.ControlDependenceOptions.FULL) {
      final Set<CGNode> logged=new HashSet<>();
      @Override public PDG<InstanceKey> getPDG(CGNode node) {
        if(request.path("trace_pdg").asBoolean(false)&&logged.add(node))
          System.err.println("PDG requested: "+node.getMethod().getSignature());
        return super.getPDG(node);
      }
    };
    String algorithm=request.path("slice_algorithm").asText("graph-reachability");
    if(!Arrays.asList("graph-reachability","context-matched").contains(algorithm))throw new IllegalArgumentException("Unsupported slice algorithm: "+algorithm);
    if(conservative!=null&&algorithm.equals("context-matched"))throw new IllegalArgumentException("Flow-insensitive heap uses graph reachability; context-matched requires reaching-definitions");
    Set<Statement> statements=new LinkedHashSet<>();
    if(algorithm.equals("context-matched")) {
      for(Statement seed:seeds) statements.addAll(Slicer.computeBackwardSlice(sdg,seed));
    } else {
      // Backward reachability on actual SDG dependence edges overapproximates
      // realizable call/return paths. It retains explicit heap and full control dependencies,
      // but avoids IFDS's quadratic entry/exit summary expansion. Call-graph
      // edges themselves are never used as substitute dependence edges.
      Deque<Statement> pending=new ArrayDeque<>();
      for(Statement seed:seeds)if(statements.add(seed))pending.add(seed);
      while(!pending.isEmpty()) {
        Statement to=pending.removeFirst();
        Iterator<Statement> predecessors=conservative!=null?conservative.predecessors(to).iterator():sdg.getPredNodes(to);
        while(predecessors.hasNext()) {
          Statement from=predecessors.next();
          if(statements.add(from))pending.addLast(from);
        }
        if(statements.size()%10000==0)System.err.println("SDG statements reached: "+statements.size());
      }
    }
    System.err.println("Backward slice ready: "+statements.size()+" statements");
    List<Statement> project=statements.stream().filter(s->application(s.getNode())).sorted(Comparator.comparing(Object::toString)).collect(Collectors.toList());
    Map<Statement,String> ids=new HashMap<>();
    List<Object> nodes=new ArrayList<>(), edges=new ArrayList<>();
    for(Statement s:project) {
      String id="s"+ids.size(); ids.put(s,id);
      String file="";
      try {file=s.getNode().getMethod().getDeclaringClass().getSourceFileName();}catch(Exception ignored){}
      nodes.add(map("id",id,"method",s.getNode().getMethod().getSignature(),"file",file,"line",line(s),"kind",s.getKind().toString(),"code",s.toString()));
    }
    for(Statement to:project) {
      // Predecessors are already required by backward slicing. Asking for all
      // successors can unnecessarily materialize unrelated callees' PDGs.
      Iterator<Statement> it=conservative!=null?conservative.predecessors(to).iterator():sdg.getPredNodes(to);
      while(it.hasNext()) {
        Statement from=it.next(); if(!ids.containsKey(from))continue;
        Set<String> labels=conservative!=null?conservative.labels(from,to):sdg.getEdgeLabels(from,to).stream().map(Object::toString).collect(Collectors.toCollection(TreeSet::new));
        edges.add(map("from",ids.get(from),"to",ids.get(to),"kinds",labels));
      }
    }
    List<String> unresolved=new ArrayList<>();
    Set<String> unresolvedInSlice=new TreeSet<>();
    Set<String> summariesInSlice=new TreeSet<>();
    Set<Statement> instructionStatements=new HashSet<>();
    for(Statement statement:statements)if(statement instanceof StatementWithInstructionIndex)
      instructionStatements.add(new NormalStatement(statement.getNode(),((StatementWithInstructionIndex)statement).getInstructionIndex()));
    for(CGNode n:cg)if(application(n)&&n.getIR()!=null)for(SSAInstruction i:n.getIR().getInstructions())
      if(i instanceof SSAAbstractInvokeInstruction) {
        SSAAbstractInvokeInstruction invoke=(SSAAbstractInvokeInstruction)i;
        if(cg.getPossibleTargets(n,invoke.getCallSite()).isEmpty()) {
          unresolved.add(invoke.getDeclaredTarget().getSignature());
          int index=Arrays.asList(n.getIR().getInstructions()).indexOf(i);
          Statement callStatement=new NormalStatement(n,index);
          if(instructionStatements.contains(callStatement)&&(conservative==null||!conservative.dispatchFallbackCalls.contains(callStatement))) {
            if(conservative!=null&&conservative.bytecodeSummaries.containsKey(callStatement))summariesInSlice.add(conservative.bytecodeSummaries.get(callStatement));
            else unresolvedInSlice.add(n.getMethod().getSignature()+":"+line(callStatement)+" -> "+invoke.getDeclaredTarget().getSignature());
          }
        }
      }
    return map("criterion",request.path("criterion"),"nodes",nodes,"edges",edges,"unknowns",unresolved.stream().distinct().sorted().collect(Collectors.toList()),"status","PASS","tool","WALA 1.6.10","configuration",map("call_graph",graph,"heap_model",heap,"heap_flow",heapFlow,"heap_precision",heap.equals("type-field")?"Conservative merging by concrete type and field; array contents and length separate; write-only inputs preserved":"WALA pointer-analysis heap locations","slice_algorithm",algorithm,"call_return_precision",algorithm.equals("graph-reachability")?"Conservative context-insensitive dependence paths":"IFDS matched call/return paths","data_dependence",conservative!=null?"SSA scalar/parameter/return plus explicit may-alias heap def/use edges":"WALA FULL","scalar_sdg_heap",conservative!=null?"NO_HEAP; heap edges supplied by HeapDependenceGraph":"FULL","coverage_entrypoints",request.path("coverage_entrypoints"),"dispatch_fallback",conservative!=null?conservative.dispatchFallbackEdges:0,"call_completion_edges",conservative!=null?conservative.callCompletionEdges:0,"unresolved_in_slice",unresolvedInSlice,"bytecode_summaries_in_slice",summariesInSlice,"control_dependence","FULL","reflection",reflection,"exclusions",exclusions==null?Collections.emptyList():Files.readAllLines(exclusions.toPath())));
  }
  static boolean memberScope(Expression expression) {
    Optional<Node> parent=expression.getParentNode();
    if(!parent.isPresent())return false;
    if(parent.get() instanceof FieldAccessExpr)return ((FieldAccessExpr)parent.get()).getScope()==expression;
    if(parent.get() instanceof MethodCallExpr)return ((MethodCallExpr)parent.get()).getScope().map(scope->scope==expression).orElse(false);
    return false;
  }
  static boolean pureArrayClone(MethodCallExpr call) {
    // Java array clone has fixed VM semantics: a fresh shallow array copy,
    // with no writes to the source or its elements. Object.clone may be
    // overridden and must still traverse normal resolution/purity checks.
    if(!call.getNameAsString().equals("clone")||!call.getArguments().isEmpty()||!call.getScope().isPresent())return false;
    try {return call.getScope().get().calculateResolvedType().isArray();}
    catch(Exception unresolved) {return false;}
  }
  /** Qualified name with erased parameter types, the form used by allowlists. */
  static String erased(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved) {
    List<String> types=new ArrayList<>();
    for(int i=0;i<resolved.getNumberOfParams();i++) {
      com.github.javaparser.resolution.types.ResolvedType type=resolved.getParam(i).getType();
      try {type=type.erasure();} catch(RuntimeException ignored) {}
      types.add(type.describe().replaceAll("<.*>",""));
    }
    return resolved.getQualifiedName()+"("+String.join(", ",types)+")";
  }
  static boolean allowlisted(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved,Set<String> allowlist) {
    if(allowlist.contains(resolved.getQualifiedSignature())||allowlist.contains(erased(resolved)))return true;
    // JML purity is inherited by overriding library methods (behavioural
    // subtyping); look for the same erased signature on library ancestors.
    try {
      String suffix=erased(resolved).substring(resolved.getQualifiedName().length()-resolved.getName().length());
      for(com.github.javaparser.resolution.types.ResolvedReferenceType ancestor:resolved.declaringType().getAllAncestors())
        if(allowlist.contains(ancestor.getQualifiedName()+"."+suffix))return true;
    } catch(RuntimeException unresolvedAncestors) {}
    return false;
  }
  static Set<String> unoverridden=new HashSet<>();
  static Map<String,List<String>> overrides=new HashMap<>();
  static com.github.javaparser.resolution.TypeSolver typeSolver;
  /** Every project override of `resolved`, or null when one cannot be resolved. */
  static List<com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration> projectOverrides(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved) {
    List<String> owners=overrides.get(erased(resolved));
    if(owners==null)return null;
    String suffix=erased(resolved).substring(resolved.getQualifiedName().length()-resolved.getName().length());
    List<com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration> result=new ArrayList<>();
    for(String owner:owners) {
      com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration found=null;
      try {
        for(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration m:typeSolver.solveType(owner).getDeclaredMethods())
          if(erased(m).equals(owner+"."+suffix))found=m;
      } catch(RuntimeException unresolved) {return null;}
      if(found==null)return null;
      result.add(found);
    }
    return result;
  }
  static String purity(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved,
                       Set<String> allowlist, Set<String> visiting, List<String> issues, MethodDeclaration original) {
    String q=resolved.getQualifiedSignature();
    if(allowlisted(resolved,allowlist))return "PASS";
    // Write-freedom is a greatest fixed point: a call cycle in which no
    // method writes state writes nothing. Each body in the cycle is still
    // checked when it is first entered.
    if(!visiting.add(q))return "PASS";
    try {
      Optional<Node> ast=resolved.toAst();
      if(!ast.isPresent()||!(ast.get() instanceof MethodDeclaration)){issues.add("No pure summary for "+q);return "UNKNOWN";}
      boolean declaredAbstract=!((MethodDeclaration)ast.get()).getBody().isPresent();
      List<com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration> implementations=projectOverrides(resolved);
      MethodDeclaration body=q.equals(original.resolve().getQualifiedSignature())?original:(MethodDeclaration)ast.get();
      // JavaParserTypeSolver caches source units parsed without the request's
      // symbol resolver. Transitive calls/types in those units need the same
      // configured source roots and classpath as the original contract.
      body.findCompilationUnit().ifPresent(unit -> unit.setData(Node.SYMBOL_RESOLVER_KEY,original.getSymbolResolver()));
      if(!body.getBody().isPresent()) {
        // Abstract in a closed class hierarchy: pure iff every project override is.
        if(declaredAbstract&&implementations!=null&&!implementations.isEmpty()) {
          String combined="PASS";
          for(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration implementation:implementations) {
            String child=purity(implementation,allowlist,visiting,issues,original);
            if(child.equals("FAIL"))return "FAIL";
            if(child.equals("UNKNOWN"))combined="UNKNOWN";
          }
          return combined;
        }
        issues.add("No body for "+q);return "UNKNOWN";
      }
      String status="PASS";
      List<Expression> writes=new ArrayList<>();
      for(AssignExpr a:body.findAll(AssignExpr.class))writes.add(a.getTarget());
      for(UnaryExpr u:body.findAll(UnaryExpr.class))if(u.getOperator()==UnaryExpr.Operator.POSTFIX_INCREMENT||u.getOperator()==UnaryExpr.Operator.PREFIX_INCREMENT||u.getOperator()==UnaryExpr.Operator.POSTFIX_DECREMENT||u.getOperator()==UnaryExpr.Operator.PREFIX_DECREMENT)writes.add(u.getExpression());
      for(Expression write:writes) {
        if(write instanceof FieldAccessExpr||write instanceof ArrayAccessExpr){issues.add("Writes observable state in "+q);return "FAIL";}
        if(write instanceof NameExpr)try {
          if(((NameExpr)write).resolve().isField()){issues.add("Writes observable state in "+q);return "FAIL";}
        }catch(Exception e){status="UNKNOWN";issues.add("Unresolved write in "+q);}
        else {status="UNKNOWN";issues.add("Write requires alias analysis in "+q);}
      }
      // A constructor writes only the fresh object unless its body (or a
      // library spec) says otherwise. Allocations are pure when the library
      // constructor is declared pure, or the project constructor body (and
      // its explicit super/this call) writes only fields of `this`.
      for(ObjectCreationExpr creation:body.findAll(ObjectCreationExpr.class)) {
        if(creation.getAnonymousClassBody().isPresent()){status="UNKNOWN";issues.add("Anonymous class allocation in "+q);continue;}
        String child=constructorPurity(creation,allowlist,visiting,issues,original);
        if(child.equals("FAIL"))return "FAIL";
        if(child.equals("UNKNOWN"))status="UNKNOWN";
      }
      for(MethodCallExpr nested:body.findAll(MethodCallExpr.class))try {
        if(pureArrayClone(nested))continue;
        String child=purity(nested.resolve(),allowlist,visiting,issues,original);
        if(child.equals("FAIL"))return "FAIL";
        if(child.equals("UNKNOWN"))status="UNKNOWN";
      }catch(Exception e){status="UNKNOWN";issues.add("Unresolved transitive call in "+q);}
      boolean finalClass=body.findAncestor(ClassOrInterfaceDeclaration.class).map(c->c.isFinal()).orElse(false);
      // Project sources form a closed world for overriding (the caller lists
      // methods no indexed subclass/anonymous class redeclares).
      boolean closed=unoverridden.contains(q)||unoverridden.contains(erased(resolved));
      if(!body.isStatic()&&!body.isPrivate()&&!body.isFinal()&&!finalClass&&!closed) {
        // Overridden within the project: every override must be pure as well.
        if(implementations==null){status="UNKNOWN";issues.add("Virtual dispatch may override "+q);}
        else for(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration implementation:implementations) {
          String child=purity(implementation,allowlist,visiting,issues,original);
          if(child.equals("FAIL"))return "FAIL";
          if(child.equals("UNKNOWN"))status="UNKNOWN";
        }
      }
      return status;
    } finally {visiting.remove(q);}
  }
  static String constructorPurity(ObjectCreationExpr creation,Set<String> allowlist,Set<String> visiting,List<String> issues,MethodDeclaration original) {
    com.github.javaparser.resolution.declarations.ResolvedConstructorDeclaration constructor;
    try {constructor=creation.resolve();} catch(Exception e) {issues.add("Unresolved allocation "+creation.getType());return "UNKNOWN";}
    return constructorPurity(constructor,allowlist,visiting,issues,original);
  }
  /** The no-argument constructor of the superclass of `type`, if resolvable. */
  static String superclassDefaultPurity(TypeDeclaration<?> type,Set<String> allowlist,Set<String> visiting,List<String> issues,MethodDeclaration original,String key) {
    if(!(type instanceof ClassOrInterfaceDeclaration)||((ClassOrInterfaceDeclaration)type).getExtendedTypes().isEmpty())return "PASS";
    try {
      com.github.javaparser.resolution.declarations.ResolvedReferenceTypeDeclaration superType=((ClassOrInterfaceDeclaration)type).getExtendedTypes(0).resolve().asReferenceType().getTypeDeclaration().get();
      if(superType.getQualifiedName().equals("java.lang.Object"))return "PASS";
      for(com.github.javaparser.resolution.declarations.ResolvedConstructorDeclaration c:superType.getConstructors())
        if(c.getNumberOfParams()==0)return constructorPurity(c,allowlist,visiting,issues,original);
      if(superType.getConstructors().isEmpty())return constructorPurity(superType,allowlist,visiting,issues,original);
    } catch(Exception e) {}
    issues.add("Superclass constructor needs a summary in "+key);return "UNKNOWN";
  }
  /** Implicit default constructor of a type without declared constructors. */
  static String constructorPurity(com.github.javaparser.resolution.declarations.ResolvedReferenceTypeDeclaration type,Set<String> allowlist,Set<String> visiting,List<String> issues,MethodDeclaration original) {
    String owner=type.getQualifiedName(),simple=owner.substring(owner.lastIndexOf('.')+1),key=owner+"."+simple+"()";
    if(allowlist.contains(key))return "PASS";
    Optional<Node> ast=type.toAst();
    if(!ast.isPresent()){issues.add("No pure summary for constructor "+key);return "UNKNOWN";}
    String fields=initializersPure((TypeDeclaration<?>)ast.get(),allowlist,visiting,issues,original,key);
    String parent=superclassDefaultPurity((TypeDeclaration<?>)ast.get(),allowlist,visiting,issues,original,key);
    if(fields.equals("FAIL")||parent.equals("FAIL"))return "FAIL";
    return fields.equals("PASS")&&parent.equals("PASS")?"PASS":"UNKNOWN";
  }
  static String constructorPurity(com.github.javaparser.resolution.declarations.ResolvedConstructorDeclaration constructor,Set<String> allowlist,Set<String> visiting,List<String> issues,MethodDeclaration original) {
    String owner=constructor.declaringType().getQualifiedName();
    List<String> types=new ArrayList<>();
    for(int i=0;i<constructor.getNumberOfParams();i++) {
      com.github.javaparser.resolution.types.ResolvedType type=constructor.getParam(i).getType();
      try {type=type.erasure();} catch(RuntimeException ignored) {}
      types.add(type.describe().replaceAll("<.*>",""));
    }
    String simple=owner.substring(owner.lastIndexOf('.')+1);
    String key=owner+"."+simple+"("+String.join(", ",types)+")";
    if(allowlist.contains(key))return "PASS";
    if(!visiting.add(key))return "PASS";
    try {
      Optional<Node> ast=constructor.toAst();
      if(!ast.isPresent()) {
        // Default constructor of a project class: field initializers and the
        // superclass's no-argument constructor run.
        return constructorPurity(constructor.declaringType(),allowlist,visiting,issues,original);
      }
      if(!(ast.get() instanceof ConstructorDeclaration)){issues.add("No pure summary for constructor "+key);return "UNKNOWN";}
      ConstructorDeclaration declaration=(ConstructorDeclaration)ast.get();
      declaration.findCompilationUnit().ifPresent(unit -> unit.setData(Node.SYMBOL_RESOLVER_KEY,original.getSymbolResolver()));
      String status="PASS";
      List<Expression> targets=new ArrayList<>();
      for(AssignExpr a:declaration.findAll(AssignExpr.class))targets.add(a.getTarget());
      for(UnaryExpr u:declaration.findAll(UnaryExpr.class))if(u.getOperator()==UnaryExpr.Operator.POSTFIX_INCREMENT||u.getOperator()==UnaryExpr.Operator.PREFIX_INCREMENT||u.getOperator()==UnaryExpr.Operator.POSTFIX_DECREMENT||u.getOperator()==UnaryExpr.Operator.PREFIX_DECREMENT)targets.add(u.getExpression());
      for(Expression target:targets) {
        if(target instanceof FieldAccessExpr&&((FieldAccessExpr)target).getScope() instanceof ThisExpr)continue;
        if(target instanceof NameExpr)try {
          com.github.javaparser.resolution.declarations.ResolvedValueDeclaration value=((NameExpr)target).resolve();
          if(!value.isField())continue;
          // A bare name is a field of this class: static fields are shared.
          if(value.asField().isStatic()){issues.add("Constructor writes static state: "+key);return "FAIL";}
          continue;
        } catch(Exception e) {status="UNKNOWN";issues.add("Unresolved write in constructor "+key);continue;}
        issues.add("Constructor writes non-receiver state: "+key);return "FAIL";
      }
      for(MethodCallExpr nested:declaration.findAll(MethodCallExpr.class))try {
        String child=purity(nested.resolve(),allowlist,visiting,issues,original);
        if(child.equals("FAIL"))return "FAIL";
        if(child.equals("UNKNOWN"))status="UNKNOWN";
      }catch(Exception e){status="UNKNOWN";issues.add("Unresolved transitive call in constructor "+key);}
      for(ObjectCreationExpr nested:declaration.findAll(ObjectCreationExpr.class)) {
        String child=constructorPurity(nested,allowlist,visiting,issues,original);
        if(child.equals("FAIL"))return "FAIL";
        if(child.equals("UNKNOWN"))status="UNKNOWN";
      }
      List<com.github.javaparser.ast.stmt.ExplicitConstructorInvocationStmt> explicit=declaration.findAll(com.github.javaparser.ast.stmt.ExplicitConstructorInvocationStmt.class);
      for(com.github.javaparser.ast.stmt.ExplicitConstructorInvocationStmt call:explicit) {
        String child;
        try {child=constructorPurity(call.resolve(),allowlist,visiting,issues,original);}
        catch(Exception e) {child="UNKNOWN";issues.add("Unresolved super/this constructor call in "+key);}
        if(child.equals("FAIL"))return "FAIL";
        if(child.equals("UNKNOWN"))status="UNKNOWN";
      }
      Optional<TypeDeclaration> type=declaration.findAncestor(TypeDeclaration.class);
      if(type.isPresent()) {
        // this(...) delegates field initialization; super(...) or implicit
        // super() is followed by this class's field initializers.
        boolean delegates=explicit.stream().anyMatch(com.github.javaparser.ast.stmt.ExplicitConstructorInvocationStmt::isThis);
        if(!delegates) {
          String fields=initializersPure(type.get(),allowlist,visiting,issues,original,key);
          if(fields.equals("FAIL"))return "FAIL";
          if(fields.equals("UNKNOWN"))status="UNKNOWN";
        }
        if(explicit.isEmpty()) {
          String parent=superclassDefaultPurity(type.get(),allowlist,visiting,issues,original,key);
          if(parent.equals("FAIL"))return "FAIL";
          if(parent.equals("UNKNOWN"))status="UNKNOWN";
        }
      }
      return status;
    } finally {visiting.remove(key);}
  }
  static boolean superIsObject(ConstructorDeclaration declaration) {
    return declaration.findAncestor(ClassOrInterfaceDeclaration.class).map(c->c.getExtendedTypes().isEmpty()).orElse(false);
  }
  /** Instance field initializers and initializer blocks of a type. */
  static String initializersPure(TypeDeclaration<?> type,Set<String> allowlist,Set<String> visiting,List<String> issues,MethodDeclaration original,String key) {
    String status="PASS";
    for(BodyDeclaration<?> member:type.getMembers()) {
      if(member instanceof InitializerDeclaration&&!((InitializerDeclaration)member).isStatic()){issues.add("Instance initializer block needs a summary in "+key);status="UNKNOWN";}
      if(!(member instanceof FieldDeclaration)||((FieldDeclaration)member).isStatic())continue;
      for(VariableDeclarator variable:((FieldDeclaration)member).getVariables()) {
        if(!variable.getInitializer().isPresent())continue;
        Expression init=variable.getInitializer().get();
        for(MethodCallExpr call:init.findAll(MethodCallExpr.class))try {
          String child=purity(call.resolve(),allowlist,visiting,issues,original);
          if(child.equals("FAIL"))return "FAIL";
          if(child.equals("UNKNOWN"))status="UNKNOWN";
        }catch(Exception e){status="UNKNOWN";issues.add("Unresolved field initializer call in "+key);}
        for(ObjectCreationExpr creation:init.findAll(ObjectCreationExpr.class)) {
          String child=constructorPurity(creation,allowlist,visiting,issues,original);
          if(child.equals("FAIL"))return "FAIL";
          if(child.equals("UNKNOWN"))status="UNKNOWN";
        }
      }
    }
    return status;
  }
  static Object symbols(JsonNode request) throws Exception {
    CombinedTypeSolver solver=new CombinedTypeSolver(new ReflectionTypeSolver());
    for(JsonNode root:request.path("source_roots"))solver.add(new JavaParserTypeSolver(new File(root.asText())));
    for(JsonNode jar:request.path("classpath"))if(jar.asText().endsWith(".jar"))solver.add(new JarTypeSolver(jar.asText()));
    ParserConfiguration configuration=new ParserConfiguration().setSymbolResolver(new JavaSymbolSolver(solver));
    JavaParser parser=new JavaParser(configuration);
    CompilationUnit unit=parser.parse(new File(request.path("file").asText())).getResult().orElseThrow();
    String signature=request.path("method").asText();
    MethodDeclaration target=null;
    // The caller identifies methods by erased parameter types; JavaParser
    // reports declared generic types, so compare both forms.
    for(MethodDeclaration method:unit.findAll(MethodDeclaration.class))try {
      com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved=method.resolve();
      if(resolved.getQualifiedSignature().equals(signature)||erased(resolved).equals(signature))target=method;
    }catch(Exception ignored){}
    if(target==null)throw new IllegalArgumentException("Target method did not resolve: "+signature);
    List<Object> checks=new ArrayList<>();
    Set<String> allowlist=new HashSet<>();
    for(JsonNode pure:request.path("pure_allowlist"))allowlist.add(pure.asText());
    for(JsonNode method:request.path("unoverridden"))unoverridden.add(method.asText());
    request.path("overrides").fields().forEachRemaining(entry->{List<String> owners=new ArrayList<>();entry.getValue().forEach(o->owners.add(o.asText()));overrides.put(entry.getKey(),owners);});
    typeSolver=solver;
    for(JsonNode clause:request.path("clauses")) {
      String expression=clause.path("java_expression").asText();
      Map<String,Object> output=map("id",clause.path("id").asText(),"symbols","PASS","purity","PASS","issues",new ArrayList<String>());
      @SuppressWarnings("unchecked") List<String> issues=(List<String>)output.get("issues");
      MethodDeclaration copy=null;
      try {
        copy=target.clone();
        com.github.javaparser.ast.stmt.BlockStmt block=new com.github.javaparser.ast.stmt.BlockStmt();
        String returnType=target.getType().toString();
        if(!clause.path("exception_type").isNull()&&!clause.path("exception_type").asText("").isEmpty())block.addStatement(StaticJavaParser.parseStatement(clause.path("exception_type").asText()+" e = null;"));
        if(!returnType.equals("void"))block.addStatement(StaticJavaParser.parseStatement(returnType+" __brief_result = "+(target.getType().isPrimitiveType()?(returnType.equals("boolean")?"false":"0"):"null")+";"));
        // Quantifier variables are declared locals for name/type resolution.
        for(JsonNode declaration:clause.path("declarations"))block.addStatement(StaticJavaParser.parseStatement(declaration.asText()));
        block.addStatement(StaticJavaParser.parseStatement("boolean __brief_check = "+expression+";"));
        copy.setBody(block); target.replace(copy);
        Expression evaluated=copy.getBody().get().getStatements().getLast().get().asExpressionStmt().getExpression().asVariableDeclarationExpr().getVariable(0).getInitializer().get();
        if(!evaluated.calculateResolvedType().describe().equals("boolean"))throw new IllegalArgumentException("Contract expression is not boolean");
        // A name or partial qualified name used as the scope of a member access
        // may denote a type or package (Double.isNaN, JsonToken.X, org.a.B.C);
        // resolving the enclosing access validates it.
        for(NameExpr name:evaluated.findAll(NameExpr.class))if(!memberScope(name))name.resolve();
        for(FieldAccessExpr field:evaluated.findAll(FieldAccessExpr.class))if(!memberScope(field))field.resolve();
        List<com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration> resolvedCalls=new ArrayList<>();
        for(MethodCallExpr call:evaluated.findAll(MethodCallExpr.class))resolvedCalls.add(call.resolve());
        copy.replace(target);copy=null;
        for(com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved:resolvedCalls) {
          String q=resolved.getQualifiedSignature();
          String p=purity(resolved,allowlist,new HashSet<>(),issues,target);
          if(p.equals("FAIL")||(!output.get("purity").equals("FAIL")&&p.equals("UNKNOWN")))output.put("purity",p);
        }
      }catch(Exception e) {output.put("symbols","FAIL");issues.add(e.getClass().getSimpleName()+": "+e.getMessage());}
      finally {if(copy!=null&&copy.getParentNode().isPresent())copy.replace(target);}
      checks.add(output);
    }
    return map("checks",checks,"tool","JavaParser SymbolSolver 3.26.4");
  }
  /** Erased static types of Java expressions evaluated in a method's entry scope. */
  static Object types(JsonNode request) throws Exception {
    CombinedTypeSolver solver=new CombinedTypeSolver(new ReflectionTypeSolver());
    for(JsonNode root:request.path("source_roots"))solver.add(new JavaParserTypeSolver(new File(root.asText())));
    for(JsonNode jar:request.path("classpath"))if(jar.asText().endsWith(".jar"))solver.add(new JarTypeSolver(jar.asText()));
    JavaParser parser=new JavaParser(new ParserConfiguration().setSymbolResolver(new JavaSymbolSolver(solver)));
    CompilationUnit unit=parser.parse(new File(request.path("file").asText())).getResult().orElseThrow();
    String signature=request.path("method").asText();
    MethodDeclaration target=null;
    for(MethodDeclaration method:unit.findAll(MethodDeclaration.class))try {
      com.github.javaparser.resolution.declarations.ResolvedMethodDeclaration resolved=method.resolve();
      if(resolved.getQualifiedSignature().equals(signature)||erased(resolved).equals(signature))target=method;
    }catch(Exception ignored){}
    if(target==null)throw new IllegalArgumentException("Target method did not resolve: "+signature);
    List<Object> results=new ArrayList<>();
    for(JsonNode item:request.path("expressions")) {
      MethodDeclaration copy=target.clone();
      try {
        com.github.javaparser.ast.stmt.BlockStmt block=new com.github.javaparser.ast.stmt.BlockStmt();
        block.addStatement(StaticJavaParser.parseStatement("Object __brief_value = ("+item.asText()+");"));
        copy.setBody(block);target.replace(copy);
        Expression value=block.getStatements().getLast().get().asExpressionStmt().getExpression().asVariableDeclarationExpr().getVariable(0).getInitializer().get();
        com.github.javaparser.resolution.types.ResolvedType type=value.calculateResolvedType();
        if(type.isReferenceType()||type.isTypeVariable())type=type.erasure();
        results.add(map("expression",item.asText(),"type",type.describe()));
      }catch(Exception e){results.add(map("expression",item.asText(),"error",e.getClass().getSimpleName()+": "+e.getMessage()));}
      finally {if(copy.getParentNode().isPresent())copy.replace(target);}
    }
    return map("types",results,"tool","JavaParser SymbolSolver 3.26.4");
  }
  public static void main(String[] args) throws Exception {
    JsonNode request=JSON.readTree(new File(args[0]));
    String operation=request.path("operation").asText();
    if(!Arrays.asList("slice","criterion","symbols","types").contains(operation))throw new IllegalArgumentException("Unknown operation: "+operation);
    Object result=operation.equals("symbols")?symbols(request):operation.equals("types")?types(request):slice(request);
    JSON.writeValue(new File(args[1]),result);
  }
}
