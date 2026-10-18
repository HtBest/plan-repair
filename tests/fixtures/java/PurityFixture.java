package fixture;

public final class PurityFixture {
    public int count;
    private static int state;
    public static int leaf(int x) { return x + 1; }
    public static int transitive(int x) { return leaf(x); }
    public static int mutate() { state++; return state; }
    public static int hiddenMutation() { return mutate(); }
    public static int recursive(int x) { return x <= 0 ? 0 : recursive(x - 1); }
    public static int unknownLibrary(int x) { return java.util.Calendar.getInstance().get(x); }
    private static int[] values = {1, 2};
    public static int[] arraySnapshot() { return values.clone(); }
    private static final class CloneTrap {
        @Override public CloneTrap clone() { state++; return this; }
    }
    private static CloneTrap trap = new CloneTrap();
    public static CloneTrap objectClone() { return trap.clone(); }
    public int bump(int x) { count += x; return count; }
    public static int requirePositive(int x) {
        if (x < 0) throw new IllegalArgumentException();
        return x;
    }
}
