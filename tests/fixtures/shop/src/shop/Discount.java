package shop;

/** Ten percent off items of at least 1000 cents. */
public class Discount implements Pricing {
    public int price(Cart.Item item) {
        int cents = item.cents();
        // bug: the threshold should be inclusive
        if (cents > 1000) {
            return cents - cents / 10;
        }
        return cents;
    }

    /** Unrelated helper. */
    public String label() { return "10%"; }
}
