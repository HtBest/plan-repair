"""Derive the JDK purity allowlist from OpenJML's bundled JML specifications.

A method is listed only when OpenJML declares it pure, spec_pure or
strictly_pure, either on the method or (JML semantics) on its whole class.
Model methods are excluded: they are specification-only and not Java calls.
Output lines are erased qualified signatures, e.g. java.lang.String.length().
No model API requests; reads only the installed OpenJML specs directory.
"""
import argparse
import hashlib
import json
from pathlib import Path
import re

import tree_sitter_java
from tree_sitter import Language, Parser

REPO = Path(__file__).resolve().parents[1]
PARSER = Parser(Language(tree_sitter_java.language()))
PURE = re.compile(r'\b(pure|spec_pure|strictly_pure)\b')
MODIFIERS = {'pure', 'spec_pure', 'strictly_pure', 'helper', 'non_null', 'nullable', 'spec_public',
             'spec_protected', 'public', 'protected', 'private', 'static', 'final', 'immutable', 'function',
             'non_null_by_default', 'nullable_by_default', 'query', 'skipesc', 'skiprac', 'code_java_math',
             'code_safe_math', 'code_bigint_math', 'spec_java_math', 'spec_safe_math', 'spec_bigint_math', 'inline'}
PRIMITIVES = {'void', 'boolean', 'byte', 'char', 'short', 'int', 'long', 'float', 'double'}


def annotation_words(comment):
    """Words of a modifier-only JML annotation comment, else None."""
    if comment.startswith('//@'):
        body = comment[3:]
    elif comment.startswith('/*@') and comment.endswith('*/'):
        body = comment[3:-2]
    elif comment.startswith('//+OPENJML@') or comment.startswith('//+RAC@') or comment.startswith('//-RAC@'):
        body = comment.split('@', 1)[1]
    else:
        return None
    body = re.sub(r'//.*', '', body).replace('@', ' ')
    words = body.split()
    return words if words and all(w in MODIFIERS for w in words) else None


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--specs', type=Path, default=REPO.parent / 'tmp/tools/openjml/specs')
    p.add_argument('--classes', type=Path, default=REPO / 'formal_spec/jdk11-classes.txt')
    p.add_argument('--output', type=Path, default=REPO / 'formal_spec/jml-pure-methods.txt')
    a = p.parse_args()
    jdk = set(a.classes.read_text().split())
    pure = set()
    digest = hashlib.sha256()
    files = sorted(a.specs.rglob('*.jml'))
    for path in files:
        data = path.read_bytes();digest.update(str(path.relative_to(a.specs)).encode() + data)
        tree = PARSER.parse(data)
        text = lambda n: data[n.start_byte:n.end_byte].decode(errors='replace')
        package = '.'.join(path.relative_to(a.specs).parent.parts)
        imports = {}
        for n in tree.root_node.named_children:
            if n.type == 'import_declaration':
                name = text(n).removeprefix('import').strip(' ;\n')
                if not name.startswith('static ') and not name.endswith('.*'):imports[name.rsplit('.', 1)[-1]] = name

        def qualify(t, variables):
            t = re.sub(r'<.*>', '', t).replace('...', '[]').strip()
            suffix = '[]' * t.count('[]');base = t.replace('[]', '').strip()
            if base in variables:return variables[base] + suffix
            if base in PRIMITIVES or '.' in base:return base + suffix
            if base in imports:return imports[base] + suffix
            for scope in (package, 'java.lang'):
                if scope + '.' + base in jdk:return scope + '.' + base + suffix
            return package + '.' + base + suffix

        def marked(node):
            """Modifier-only JML comments directly preceding or inside the header."""
            words = []
            sibling = node.prev_named_sibling
            while sibling is not None and sibling.type in ('block_comment', 'line_comment'):
                found = annotation_words(text(sibling).strip())
                if found is None:break
                words += found;sibling = sibling.prev_named_sibling
            header_end = (node.child_by_field_name('body') or node).start_byte if node.type.endswith('class_declaration') or node.type == 'interface_declaration' else (node.child_by_field_name('parameters') or node).start_byte
            for comment in re.findall(r'/\*@.*?@?\*/|//@[^\n]*', data[node.start_byte:header_end].decode(errors='replace'), re.S):
                found = annotation_words(comment.strip())
                if found:words += found
            return any(PURE.fullmatch(w) for w in words)

        def type_variables(node):
            variables = {};chain = []
            while node is not None:chain.append(node);node = node.parent
            for scope in reversed(chain):
                declared = scope.child_by_field_name('type_parameters')
                for parameter in declared.named_children if declared else []:
                    identifier = next((c for c in parameter.named_children if c.type == 'type_identifier'), None)
                    bound = next((c for c in parameter.named_children if c.type == 'type_bound'), None)
                    if identifier:variables[text(identifier)] = qualify(text(bound.named_children[0]), variables) if bound and bound.named_children else 'java.lang.Object'
            return variables

        def visit(node, owner, class_pure):
            for child in node.named_children:
                if child.type in ('class_declaration', 'interface_declaration', 'enum_declaration'):
                    name = text(child.child_by_field_name('name'))
                    visit(child.child_by_field_name('body'), (owner + '.' if owner else (package + '.' if package else '')) + name, class_pure or marked(child))
                elif child.type == 'ERROR' and owner and child.child_by_field_name('parameters') is None and any(c.type == 'formal_parameters' for c in child.named_children):
                    # Body-less constructor declarations (`public C(String s);`)
                    # are legal JML specs but not Java; tree-sitter yields ERROR.
                    parameters = next(c for c in child.named_children if c.type == 'formal_parameters')
                    identifier = next((c for c in child.named_children if c.type == 'identifier'), None)
                    if identifier is None or text(identifier) != owner.rsplit('.', 1)[-1]:continue
                    if not (class_pure or marked(child)):continue
                    variables = type_variables(child);types = []
                    for parameter in parameters.named_children:
                        if parameter.type == 'formal_parameter':
                            types.append(qualify(text(parameter.child_by_field_name('type')) + (text(parameter.child_by_field_name('dimensions')) if parameter.child_by_field_name('dimensions') else ''), variables))
                        elif parameter.type == 'spread_parameter':
                            kind = next(c for c in parameter.named_children if c.type not in ('modifiers', 'variable_declarator'))
                            types.append(qualify(text(kind), variables) + '[]')
                    pure.add(owner + '.' + text(identifier) + '(' + ', '.join(types) + ')')
                elif child.type in ('method_declaration', 'constructor_declaration') and owner:
                    if 'model' in data[child.start_byte:(child.child_by_field_name('parameters') or child).start_byte].decode(errors='replace').split():continue
                    if not (class_pure or marked(child)):continue
                    variables = type_variables(child);types = []
                    for parameter in child.child_by_field_name('parameters').named_children:
                        if parameter.type == 'formal_parameter':
                            types.append(qualify(text(parameter.child_by_field_name('type')) + (text(parameter.child_by_field_name('dimensions')) if parameter.child_by_field_name('dimensions') else ''), variables))
                        elif parameter.type == 'spread_parameter':
                            kind = next(c for c in parameter.named_children if c.type not in ('modifiers', 'variable_declarator'))
                            types.append(qualify(text(kind), variables) + '[]')
                    name = owner.rsplit('.', 1)[-1] if child.type == 'constructor_declaration' else text(child.child_by_field_name('name'))
                    pure.add(owner + '.' + name + '(' + ', '.join(types) + ')')
        visit(tree.root_node, '', False)
    a.output.write_text(''.join(line + '\n' for line in sorted(pure)))
    version = (a.specs.parent / 'version-info.txt')
    provenance = {'source': 'OpenJML bundled JML specifications', 'specs_dir': str(a.specs), 'spec_files': len(files),
                  'specs_sha256': digest.hexdigest(), 'openjml_version': version.read_text().strip() if version.exists() else None,
                  'pure_methods': len(pure), 'rule': 'method or enclosing class annotated pure/spec_pure/strictly_pure; model methods excluded'}
    a.output.with_suffix('.json').write_text(json.dumps(provenance, indent=2) + '\n')
    print(json.dumps(provenance))


if __name__ == '__main__':main()
