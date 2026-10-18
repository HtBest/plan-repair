package shop;

import java.util.*;

/** A shopping cart holding priced items. */
public class Cart {
    private final List<Item> items = new ArrayList<Item>();
    private final Pricing pricing;

    public Cart(Pricing pricing) { this.pricing = pricing; }

    /** Adds an item; null items are rejected. */
    public void add(Item item) {
        if (item == null) throw new IllegalArgumentException("item");
        items.add(item);
    }

    /**
     * Returns the total price after discounts.
     * @return the sum of discounted item prices
     */
    public int total() {
        int sum = 0;
        for (Item item : items) {
            sum += pricing.price(item);
        }
        return sum;
    }

    /** Never called by the failing test. */
    public int count() { return items.size(); }

    public static class Item {
        final String name;
        final int cents;
        public Item(String name, int cents) { this.name = name; this.cents = cents; }
        public int cents() { return cents; }
    }
}
