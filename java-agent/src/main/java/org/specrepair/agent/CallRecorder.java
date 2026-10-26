package org.specrepair.agent;

import java.io.File;
import java.io.IOException;
import java.io.PrintWriter;
import java.lang.management.ManagementFactory;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;
import java.util.HashSet;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Called on entry of every instrumented method (from the bootstrap class path).
 *
 * For the first {@code samples} entries of each method it walks the stack to the
 * nearest frame of a project class (the caller) and records the edge, with the
 * first non-project frame in between if there is one ("via": reflection,
 * serialization, a generated proxy). Java 8 compatible: the stack comes from a
 * Throwable, so the caller is identified by class, method name, file and line.
 * Edges are written at JVM exit to {@code out}/calls-PID.tsv:
 * callee, caller class, caller method, caller file, caller line, via.
 */
public final class CallRecorder {
    private static final int SAMPLES = Integer.getInteger("specrepair.calls.samples", 20);
    private static final Set<String> PROJECT = load(System.getProperty("specrepair.calls.classes"));
    private static final Map<String, AtomicInteger> COUNTS = new ConcurrentHashMap<>();
    private static final Map<String, Boolean> EDGES = new ConcurrentHashMap<>();
    private static final ThreadLocal<Boolean> BUSY = new ThreadLocal<>();

    static {
        String out = System.getProperty("specrepair.calls.out");
        if (out != null) {
            Runtime.getRuntime().addShutdownHook(new Thread(() -> write(out)));
        }
    }

    private CallRecorder() {
    }

    public static void enter(String callee) {
        if (BUSY.get() != null) {
            return;
        }
        AtomicInteger count = COUNTS.computeIfAbsent(callee, k -> new AtomicInteger());
        if (count.incrementAndGet() > SAMPLES) {
            return;
        }
        BUSY.set(Boolean.TRUE);
        try {
            StackTraceElement[] stack = new Throwable().getStackTrace();
            // stack[0] is enter, stack[1] the instrumented callee.
            String via = "";
            for (int i = 2; i < stack.length; i++) {
                StackTraceElement frame = stack[i];
                if (PROJECT.contains(frame.getClassName())) {
                    EDGES.putIfAbsent(callee + "\t" + frame.getClassName() + "\t" + frame.getMethodName() + "\t" + frame.getFileName()
                            + "\t" + frame.getLineNumber() + "\t" + via, Boolean.TRUE);
                    return;
                }
                if (via.isEmpty()) {
                    via = frame.getClassName() + "." + frame.getMethodName();
                }
            }
        } catch (Throwable ignored) {
            // recording must never change the test's behaviour
        } finally {
            BUSY.remove();
        }
    }

    private static Set<String> load(String path) {
        Set<String> names = new HashSet<>();
        if (path == null) {
            return names;
        }
        try {
            for (String line : Files.readAllLines(Paths.get(path), StandardCharsets.UTF_8)) {
                if (!line.trim().isEmpty()) {
                    names.add(line.trim());
                }
            }
        } catch (IOException ignored) {
            // no project classes: nothing is recorded
        }
        return names;
    }

    private static void write(String out) {
        String pid = ManagementFactory.getRuntimeMXBean().getName().split("@")[0];
        File file = new File(out, "calls-" + pid + ".tsv");
        file.getParentFile().mkdirs();
        try (PrintWriter writer = new PrintWriter(file, "UTF-8")) {
            for (String edge : EDGES.keySet()) {
                writer.println(edge);
            }
        } catch (IOException ignored) {
            // a missing file means no runtime edges
        }
    }
}
