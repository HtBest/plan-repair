package org.specrepair;

import com.ibm.wala.classLoader.IField;
import com.ibm.wala.ipa.callgraph.*;
import com.ibm.wala.ipa.callgraph.propagation.*;
import com.ibm.wala.ipa.modref.*;
import com.ibm.wala.ipa.slicer.HeapExclusions;
import com.ibm.wala.ssa.*;
import com.ibm.wala.util.intset.OrdinalSet;
import java.util.*;

/**
 * Coarsen SDG heap locations, without removing heap reads or writes. The call
 * graph and points-to sets retain their original precision. Only dependence
 * locations merge instances of the same concrete type and field (array content
 * and length remain distinct). This deliberately adds possible alias flows.
 */
final class TypeFieldModRef extends ModRef<InstanceKey> {
  @Override
  public ExtendedHeapModel makeHeapModel(PointerAnalysis<InstanceKey> pa) {
    return new DelegatingExtendedHeapModel(pa.getHeapModel()) {
      private InstanceKey representative(InstanceKey instance) {
        return new ConcreteTypeKey(instance.getConcreteType());
      }
      @Override
      public PointerKey getPointerKeyForInstanceField(InstanceKey instance, IField field) {
        return new InstanceFieldKey(representative(instance), field);
      }
      @Override
      public PointerKey getPointerKeyForArrayContents(InstanceKey instance) {
        return new ArrayContentsKey(representative(instance));
      }
      @Override
      public PointerKey getPointerKeyForArrayLength(InstanceKey instance) {
        return new ArrayLengthKey(representative(instance));
      }
    };
  }

  @Override
  public Map<CGNode, OrdinalSet<PointerKey>> computeRef(
      CallGraph cg, PointerAnalysis<InstanceKey> pa, HeapExclusions exclusions) {
    ExtendedHeapModel model = makeHeapModel(pa);
    Map<CGNode, Collection<PointerKey>> scan = CallGraphTransitiveClosure.collectNodeResults(cg, n -> {
      Set<PointerKey> locations = new HashSet<>();
      IR ir = n.getIR();
      if (ir != null) {
        Iterator<SSAInstruction> instructions = ir.iterateNormalInstructions();
        while (instructions.hasNext()) {
          SSAInstruction instruction = instructions.next();
          locations.addAll(getRef(n, model, pa, instruction, exclusions));
          // Merged locations represent several objects. A write to one object
          // must preserve incoming definitions for the others. WALA uses weak
          // updates for instance/array locations; exposing mod locations as
          // inputs carries these definitions through even write-only callees.
          locations.addAll(getMod(n, model, pa, instruction, exclusions));
        }
      }
      return locations;
    });
    return CallGraphTransitiveClosure.transitiveClosure(cg, scan);
  }
}
