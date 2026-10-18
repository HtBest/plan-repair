"""Parser and safe interpreter for an explicit, limited JML expression subset.

No Java methods or Python eval are executed. Full JML checking is a separate
OpenJML step. Unsupported syntax must remain a failure/unknown, never pass.
"""
from __future__ import annotations

import math
from typing import Any

from lark import Lark, Tree, Token

GRAMMAR = r'''
?start: implication
?implication: conditional (IMPLIES implication)?
            | conditional EQUIV conditional -> equivalence
?conditional: disjunction
            | disjunction "?" implication ":" conditional -> ternary
?disjunction: conjunction (OR conjunction)*
?conjunction: bitor (AND bitor)*
?bitor: bitxor (BITOR bitxor)*
?bitxor: bitand (BITXOR bitand)*
?bitand: comparison (BITAND comparison)*
?comparison: relation (EQUALITY relation)?
?relation: shift (RELATION shift)?
         | shift "instanceof" type -> instanceof
?shift: sum (SHIFT sum)*
?sum: product (ADD product)*
?product: unary (MUL unary)*
?unary: ADD unary -> signed
      | PRIMITIVE_CAST unary -> cast
      | unary_rest
// Java: a cast to a reference type cannot be followed by unary + or -.
?unary_rest: NOT unary -> negation
           | TILDE unary -> complement
           | "(" type ")" unary_rest -> cast
           | postfix
?postfix: atom suffix*
?suffix: "." NAME -> member
       | "[" implication "]" -> index
       | "(" [arguments] ")" -> call
arguments: implication ("," implication)*
type: qualified dims?
    | PRIMITIVE dims?
qualified: NAME ("." NAME)*
dims: ("[" "]")+
?atom: NUMBER -> number
     | ESCAPED_STRING -> string
     | CHAR -> char
     | "true" -> true
     | "false" -> false
     | "null" -> null
     | "this" -> this
     | "\\result" -> result
     | "\\old" "(" implication ")" -> old
     | "\\nonnullelements" "(" implication ")" -> nonnullelements
     | "(" QUANTIFIER type NAME ";" implication ";" implication ")" -> quantified
     | NAME -> identifier
     | "(" implication ")"
PRIMITIVE.2: "boolean" | "byte" | "char" | "short" | "int" | "long" | "float" | "double"
PRIMITIVE_CAST.3: /\(\s*(?:boolean|byte|char|short|int|long|float|double)\s*\)/
QUANTIFIER: "\\forall" | "\\exists"
IMPLIES: "==>"
EQUIV: "<==>"
OR: "||"
AND: "&&"
BITOR: /\|(?!\|)/
BITXOR: "^"
BITAND: /&(?!&)/
EQUALITY: "==" | "!="
RELATION: "<=" | ">=" | /<(?![<=])/ | /(?<!>)>(?![>=])/
SHIFT: "<<" | ">>>" | ">>"
ADD: "+" | "-"
MUL: "*" | "/" | "%"
NOT: /!(?!=)/
TILDE: "~"
NAME: /(?!(?:instanceof|true|false|null|this)\b)[A-Za-z_$][A-Za-z0-9_$]*/
NUMBER: /(?:0[xX][0-9a-fA-F]+|(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?)[dDfFlL]?/
CHAR: /'(?:[^'\\\n]|\\(?:[btnfr"'\\]|u[0-9a-fA-F]{4}|[0-7]{1,3}))'/
%import common.ESCAPED_STRING
%import common.WS
%ignore WS
'''
PARSER = Lark(GRAMMAR, parser="earley", lexer="dynamic", ambiguity="resolve")


class UnknownValue(Exception):
    pass


def parse(expression: str) -> Tree:
    return PARSER.parse(expression)


INT32=(-(2**31),2**31-1)
INT64=(-(2**63),2**63-1)


def _char_value(literal: str) -> int:
    body=literal[1:-1]
    if not body.startswith('\\'):return ord(body)
    if body[1]=='u':return int(body[2:],16)
    if body[1] in '01234567':return int(body[1:],8)
    return ord({'b':'\b','t':'\t','n':'\n','f':'\f','r':'\r','"':'"',"'":"'",'\\':'\\'}[body[1]])


def evaluate(tree: Tree | Token, bindings: dict[str, Any], old: dict[str, Any] | None = None, tolerance: float = 0) -> Any:
    """Evaluate known scalar/array values; anything else raises UnknownValue.

    Java chars evaluate to their UTF-16 code unit (char promotes to int in
    comparisons). Width-dependent operations (shifts, narrowing casts of
    unknown width, floating casts) are UNKNOWN rather than guessed.
    """
    if isinstance(tree, Token):
        return str(tree)
    tag = str(tree.data)
    children = tree.children
    if tag == "number":
        raw = str(children[0])
        if raw[:2] in ('0x','0X'):return int(raw.rstrip('lL'),16)
        value = raw.rstrip("dDfFlL")
        return float(value) if any(c in value for c in '.eE') or raw[-1] in 'dDfF' else int(value)
    if tag == "string":
        import json
        return json.loads(str(children[0]))
    if tag == "char":
        return _char_value(str(children[0]))
    if tag in ("true", "false", "null"):
        return {"true": True, "false": False, "null": None}[tag]
    if tag == "this":
        if 'this' not in bindings:raise UnknownValue('Receiver unavailable')
        return bindings['this']
    if tag == "identifier":
        name = str(children[0])
        if name not in bindings:
            raise UnknownValue("Unbound symbol: " + name)
        return bindings[name]
    if tag == "result":
        if "\\result" not in bindings:
            raise UnknownValue("Expected return value unavailable")
        return bindings["\\result"]
    if tag == "old":
        if old is None:
            raise UnknownValue("Pre-state unavailable")
        return evaluate(children[0], old, None, tolerance)
    if tag in ("negation", "signed", "complement"):
        op, child = children
        value = evaluate(child, bindings, old, tolerance)
        if str(op) == "!":
            if not isinstance(value,bool):raise UnknownValue('Logical negation of a non-boolean value')
            return not value
        if isinstance(value,bool) or not isinstance(value,(int,float)):raise UnknownValue('Arithmetic on a non-numeric value')
        if str(op) == "~":
            if not isinstance(value,int):raise UnknownValue('Bitwise complement of a non-integral value')
            return ~value
        return +value if str(op) == "+" else -value
    if tag == "ternary":
        condition=evaluate(children[0], bindings, old, tolerance)
        if not isinstance(condition,bool):raise UnknownValue('Conditional test is not boolean')
        return evaluate(children[1] if condition else children[2], bindings, old, tolerance)
    if tag == "equivalence":
        left,right=evaluate(children[0], bindings, old, tolerance),evaluate(children[2], bindings, old, tolerance)
        if not isinstance(left,bool) or not isinstance(right,bool):raise UnknownValue('Equivalence of non-boolean values')
        return left==right
    if tag == "cast":
        target,child=children
        value=evaluate(child, bindings, old, tolerance)
        name=str(target).strip('() \t') if isinstance(target,Token) else None
        if name is None:
            # Reference cast: a value of statically unknown dynamic type.
            if value is None:return None
            raise UnknownValue('Reference cast requires the dynamic type')
        if name=='boolean':
            if isinstance(value,bool):return value
            raise UnknownValue('Invalid boolean cast')
        if isinstance(value,bool) or not isinstance(value,(int,float)):raise UnknownValue('Numeric cast of a non-numeric value')
        bounds={'byte':(-128,127),'short':(-32768,32767),'char':(0,65535),'int':INT32,'long':INT64}
        if name in bounds:
            if not isinstance(value,int) or not bounds[name][0]<=value<=bounds[name][1]:raise UnknownValue('Narrowing or floating conversion is not modelled')
            return value
        return float(value) if name=='double' else (_ for _ in ()).throw(UnknownValue('float32 conversion is not modelled'))
    if tag == "instanceof":
        value=evaluate(children[0], bindings, old, tolerance)
        if value is None:return False
        raise UnknownValue('instanceof requires the dynamic type')
    if tag == "nonnullelements":
        value=evaluate(children[0], bindings, old, tolerance)
        if isinstance(value,list):return all(v is not None for v in value)
        if value is None:return False
        raise UnknownValue('Array contents unavailable')
    if tag == "quantified":
        raise UnknownValue('Quantified expressions are checked by OpenJML and the runtime check, not by static test evaluation')
    if tag == "postfix":
        value = evaluate(children[0], bindings, old, tolerance)
        for part in children[1:]:
            if part.data == "member":
                name = str(part.children[0])
                if name == "length" and isinstance(value, (list, str)):
                    value = len(value)
                elif isinstance(value, dict) and name in value:
                    value = value[name]
                else:
                    raise UnknownValue("Member unavailable: " + name)
            elif part.data == "index":
                index=evaluate(part.children[0], bindings, old, tolerance)
                if not isinstance(value,list) or not isinstance(index,int) or index<0 or index>=len(value):raise UnknownValue('Array index is outside Java bounds')
                value = value[index]
            else:
                raise UnknownValue("Method calls require resolved summaries")
        return value
    value = evaluate(children[0], bindings, old, tolerance)
    for i in range(1, len(children), 2):
        op = str(children[i])
        if op == "&&" and value is False:
            return False
        if op == "||" and value is True:
            return True
        if op == "==>" and value is False:
            return True
        right = evaluate(children[i + 1], bindings, old, tolerance)
        if op in ('&&','||','==>'):
            if not isinstance(value,bool) or not isinstance(right,bool):raise UnknownValue('Logical operator on non-boolean values')
            value = right
            continue
        if op in ("==", "!="):
            if value is not None and right is not None and (isinstance(value,(str,list,dict)) or isinstance(right,(str,list,dict))):
                raise UnknownValue('Java reference equality cannot be inferred from value equality')
            equal = value == right
            if tolerance and isinstance(value, (int, float)) and isinstance(right, (int, float)):
                equal = math.isclose(value, right, rel_tol=0, abs_tol=tolerance)
            value = equal if op == "==" else not equal
            continue
        if op in ('&','|','^'):
            if isinstance(value,bool) and isinstance(right,bool):
                value = {'&':value and right,'|':value or right,'^':value != right}[op]
            elif isinstance(value,int) and isinstance(right,int) and not isinstance(value,bool) and not isinstance(right,bool):
                value = {'&':value & right,'|':value | right,'^':value ^ right}[op]
            else:raise UnknownValue('Bitwise operator on mixed or non-integral values')
            continue
        if op in ('<<','>>','>>>'):
            raise UnknownValue('Shift results depend on the int/long operand width')
        if isinstance(value,bool) or isinstance(right,bool) or not isinstance(value,(int,float)) or not isinstance(right,(int,float)):
            if op=='+' and (isinstance(value,str) or isinstance(right,str)):raise UnknownValue('String concatenation is not modelled')
            raise UnknownValue('Arithmetic or ordering on non-numeric values')
        if op == "+": value += right
        elif op == "-": value -= right
        elif op == "*": value *= right
        elif op in ('/', '%'):
            if right==0:raise UnknownValue('Division by zero')
            if isinstance(value,int) and isinstance(right,int):
                quotient=(abs(value)//abs(right))*(-1 if (value<0)!=(right<0) else 1)
                value=quotient if op=='/' else value-quotient*right
            else:
                value=value/right if op=='/' else math.fmod(value,right)
        elif op == "<": value = value < right
        elif op == ">": value = value > right
        elif op == "<=": value = value <= right
        elif op == ">=": value = value >= right
        else: raise UnknownValue("Unsupported operator " + op)
    return value
