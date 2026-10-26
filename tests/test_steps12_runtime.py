"""Steps 1-2 additions: runtime call edges, sibling and peer methods (no Defects4J, no Java)."""
from pathlib import Path

from specrepair.context import peers, siblings
from specrepair.defects4j import runtime_calls
from specrepair.methods import Limits, runtime_edges, select
from specrepair.source import SourceIndex

FIXTURE = Path(__file__).parent / "fixtures/shop"
TOTAL, PRICE = "shop.Cart.total()", "shop.Discount.price(shop.Cart.Item)"


def test_recorded_calls_are_parsed(tmp_path):
    (tmp_path / "calls-1.tsv").write_text("shop.Discount.price(Lshop/Cart$Item;)I\tshop.Cart\ttotal\tCart.java\t25\tsun.reflect.X.invoke\n"
                                          "broken line\n")
    assert runtime_calls(tmp_path) == [{"callee": "shop.Discount.price(Lshop/Cart$Item;)I", "caller_owner": "shop.Cart", "caller_name": "total",
                                        "caller_file": "Cart.java", "caller_line": 25, "via": "sun.reflect.X.invoke"}]


def test_only_calls_hidden_from_static_analysis_are_kept_and_they_extend_the_selection():
    index = SourceIndex([str(FIXTURE / "src")])
    total, price = index.methods[TOTAL], index.methods[PRICE]
    call = {"callee": price.bytecode_signature, "caller_owner": "shop.Cart", "caller_name": "total", "caller_file": "Cart.java", "caller_line": 25}
    assert runtime_edges(index, [dict(call, via="")], set()) == []
    edges = runtime_edges(index, [dict(call, via="sun.reflect.X.invoke")], set())
    assert edges == [{"caller": total.bytecode_signature, "callee": price.bytecode_signature, "via": "sun.reflect.X.invoke"}]
    assert runtime_edges(index, [dict(call, via="")], {price.bytecode_signature}) != []
    location = {"bytecode": total.bytecode_signature, "kind": "assertion", "exception": "E", "line": 25, "trigger": "shop.CartTest::t"}
    chosen = select(index, [str(FIXTURE / "test")], [location], [{}], {total.bytecode_signature, price.bytecode_signature}, Limits(), [edges])
    picked = {s.method: s for s in chosen}
    assert picked[PRICE].distance == 2
    assert picked[PRICE].reasons[0].startswith("runtime call: called by shop.Cart.total() through sun.reflect.X.invoke")


def test_siblings_and_peers_like_the_previous_system(tmp_path):
    source = tmp_path / "p" / "Complex.java"
    source.parent.mkdir()
    source.write_text("package p;\nclass Complex {\n"
                      "  Complex add(Complex o) { return o; }\n"
                      "  Complex add(double d) { return this; }\n"
                      "  /** Difference. */\n  Complex subtract(Complex o) { return o; }\n"
                      "  int hash(Complex o) { return 0; }\n}\n")
    index = SourceIndex([str(tmp_path)])
    add = index.methods["p.Complex.add(p.Complex)"]
    assert [m.signature for m in siblings(add, index)] == ["p.Complex.add(double)"]
    assert [m.signature for m in peers(add, index)] == ["p.Complex.subtract(p.Complex)"]
