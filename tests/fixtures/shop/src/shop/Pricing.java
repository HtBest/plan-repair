package shop;

/** Computes the price charged for an item. */
public interface Pricing {
    /** @return the discounted price of {@code item}, never negative */
    int price(Cart.Item item);
}
