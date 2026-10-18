package shop;

/** Computes the price charged for an item. */
public interface Pricing {
    /** @return the discounted price of {@code item}, never negative */
    int price(Cart.Item item);
}

/** Orders comparable values. */
class Ranking<T extends Comparable<T>> {
    <E extends Number> E first(java.util.List<E> values) { return values.get(0); }
    T best(T a, T b) { return a.compareTo(b) >= 0 ? a : b; }
}
