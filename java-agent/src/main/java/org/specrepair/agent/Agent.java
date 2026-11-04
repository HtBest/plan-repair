package org.specrepair.agent;

import java.io.File;
import java.io.IOException;
import java.lang.instrument.ClassFileTransformer;
import java.net.URISyntaxException;
import java.lang.instrument.Instrumentation;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.security.ProtectionDomain;
import java.util.Collections;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;
import java.util.WeakHashMap;
import java.util.jar.JarFile;

import org.objectweb.asm.ClassReader;
import org.objectweb.asm.ClassVisitor;
import org.objectweb.asm.ClassWriter;
import org.objectweb.asm.MethodVisitor;
import org.objectweb.asm.Opcodes;

/**
 * Records which project method called which while a test runs.
 *
 * Every method of a project class (listed in the file given as {@code classes=})
 * calls {@link CallRecorder#enter} on entry. The recorder looks at the stack to
 * find the nearest calling project method, and notes whether non-project
 * frames (reflection, serialization, generated proxies) lie in between: those
 * are the calls a static call graph misses. Arguments:
 * {@code -javaagent:call-recorder.jar=classes=FILE;out=DIR[;samples=N]}.
 * Put it after the JaCoCo agent, so JaCoCo sees the original class files.
 */
public final class Agent {
    private Agent() {
    }

    public static void premain(String arguments, Instrumentation instrumentation) throws IOException {
        String classes = null;
        for (String part : (arguments == null ? "" : arguments).split(";")) {
            int eq = part.indexOf('=');
            if (eq < 0) {
                continue;
            }
            String key = part.substring(0, eq).trim(), value = part.substring(eq + 1).trim();
            if (key.equals("classes")) {
                classes = value;
            }
            // The recorder runs in the bootstrap loader and reads its settings from system properties.
            System.setProperty("specrepair.calls." + key, value);
        }
        if (classes == null) {
            return;
        }
        // Instrumented code in any class loader must resolve the same recorder: load it from the bootstrap path.
        File jar;
        try {
            jar = new File(Agent.class.getProtectionDomain().getCodeSource().getLocation().toURI());
        } catch (URISyntaxException e) {
            throw new IOException(e);
        }
        instrumentation.appendToBootstrapClassLoaderSearch(new JarFile(jar));
        Set<String> project = new HashSet<>();
        for (String line : Files.readAllLines(Paths.get(classes), StandardCharsets.UTF_8)) {
            if (!line.trim().isEmpty()) {
                project.add(line.trim().replace('.', '/'));
            }
        }
        // Once the jar is on the bootstrap path, the transformer resolves from there, not from this (app) loader:
        // load it there explicitly; a direct reference would cross the two loaders and fail with IllegalAccessError.
        try {
            Class<?> transformer = Class.forName("org.specrepair.agent.Agent$Transformer", true, null);
            instrumentation.addTransformer((ClassFileTransformer) transformer.getConstructor(Set.class).newInstance(project));
        } catch (ReflectiveOperationException e) {
            throw new IOException(e);
        }
    }

    public static final class Transformer implements ClassFileTransformer {
        private static final String RECORDER = "org.specrepair.agent.CallRecorder";
        private final Set<String> project;
        private final Map<ClassLoader, Boolean> sees = Collections.synchronizedMap(new WeakHashMap<ClassLoader, Boolean>());

        public Transformer(Set<String> project) {
            this.project = project;
        }

        /** Isolating loaders (e.g. Ant's, running project code during a build) may not see the bootstrap recorder. */
        private boolean seesRecorder(ClassLoader loader) {
            if (loader == null) {
                return true;
            }
            Boolean known = sees.get(loader);
            if (known == null) {
                try {
                    known = Class.forName(RECORDER, false, loader) == Class.forName(RECORDER, false, null);
                } catch (ClassNotFoundException | LinkageError e) {
                    known = false;
                }
                sees.put(loader, known);
            }
            return known;
        }

        @Override
        public byte[] transform(ClassLoader loader, String name, Class<?> redefined, ProtectionDomain domain, byte[] bytes) {
            if (name == null || redefined != null || !project.contains(name) || !seesRecorder(loader)) {
                return null;
            }
            try {
                ClassReader reader = new ClassReader(bytes);
                ClassWriter writer = new ClassWriter(reader, ClassWriter.COMPUTE_MAXS);
                reader.accept(new ClassVisitor(Opcodes.ASM9, writer) {
                    @Override
                    public MethodVisitor visitMethod(int access, String method, String descriptor, String signature, String[] exceptions) {
                        MethodVisitor visitor = super.visitMethod(access, method, descriptor, signature, exceptions);
                        boolean noCode = (access & (Opcodes.ACC_ABSTRACT | Opcodes.ACC_NATIVE)) != 0;
                        if (noCode || method.startsWith("$jacoco")) {
                            return visitor;
                        }
                        final String callee = name.replace('/', '.') + "." + method + descriptor;
                        return new MethodVisitor(Opcodes.ASM9, visitor) {
                            @Override
                            public void visitCode() {
                                super.visitCode();
                                // A static call before super(...) is valid bytecode, so constructors are covered too.
                                visitLdcInsn(callee);
                                visitMethodInsn(Opcodes.INVOKESTATIC, "org/specrepair/agent/CallRecorder", "enter", "(Ljava/lang/String;)V", false);
                            }
                        };
                    }
                }, 0);
                return writer.toByteArray();
            } catch (RuntimeException e) {
                return null;   // leave a class we cannot rewrite unchanged
            }
        }
    }
}
