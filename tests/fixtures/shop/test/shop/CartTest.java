package shop;

import junit.framework.TestCase;

public class CartTest extends TestCase {
    private Cart cart;

    protected void setUp() { cart = new Cart(new Discount()); }

    public void testThresholdIsInclusive() {
        cart.add(new Cart.Item("book", 1000));
        assertEquals(900, cart.total());
    }

    public void testNullItem() {
        try { cart.add(null); fail("expected"); } catch (IllegalArgumentException expected) {}
    }
}
