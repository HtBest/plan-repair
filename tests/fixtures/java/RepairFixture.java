package fixture;

public class RepairFixture {
    /** Return twice x, with one extra unit when x is positive. */
    public static int calculate(int x) {
        int value = twice(x);
        if (x > 0) value += 1;
        return value - 1; // intentional bug
    }
    public static int twice(int x) { return x * 2; }
    public static int unused(int x) { return x + 100; }
    public static int calculate(String x) { return x.length(); }
    public static void main(String[] args) {
        int result = calculate(2);
        if (result != 5) throw new AssertionError("expected 5, got " + result);
    }
}
