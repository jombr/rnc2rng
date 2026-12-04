from codecs import BOM_UTF16_BE, BOM_UTF16_LE
from urllib.request import urlopen
from urllib.parse import urljoin, urlparse
from bisect import bisect_right
from array import array
import re

import rply, sys, os
from rply.errors import LexingError
from rply.lexer import LexerStream
from rply.token import SourcePosition

# Appendix A.2: lexical structure.

# Sections 2.1-2.2: byte decoding and BOM handling.
def _decode_source(data):
    bom = data[:2] in {BOM_UTF16_BE, BOM_UTF16_LE}
    return data.decode('utf-16' if bom else 'utf-8')


# A physical newline is distinct from a character produced by an escape.
# NUL cannot occur in an XML character, so it can represent the marker.
NEWLINE_MARKER = '\0'
_MAX_SHORT_OFFSET = (1 << (array('I').itemsize * 8)) - 1


class Source(object):
    def __init__(self, src, fn=None):
        self.original = src
        self.fn = fn
        self.lines = re.split(r'\r\n|\r|\n', src)
        if self.lines[0].startswith('\ufeff'):
            self.lines[0] = self.lines[0][1:]
        first = 1 if src.startswith('\ufeff') else 0
        self.line_starts = [first] + [m.end() for m in re.finditer(r'\r\n|\r|\n', src)]
        self.text = src
        offset_type = 'I' if len(src) - 1 <= _MAX_SHORT_OFFSET else 'Q'
        self.offsets = array(offset_type, range(len(src)))

    def position(self, offset):
        line = bisect_right(self.line_starts, offset) - 1
        return SourcePosition(offset, line + 1, offset - self.line_starts[line] + 1)

    def error(self, offset, message):
        pos = self.position(offset)
        raise ParseError(None, self.fn, pos.lineno - 1, pos.colno - 1,
                         self.lines[pos.lineno - 1], message)


# Appendix A.2.2: BOM stripping.
def _strip_bom(source):
    if source.text.startswith('\ufeff'):
        source.text = source.text[1:]
        source.offsets = source.offsets[1:]


# Appendix A.2.3: physical newline normalization.
def _normalize_newlines(source):
    chars, offsets = [], array(source.offsets.typecode)
    i = 0
    while i < len(source.text):
        c = source.text[i]
        if c == NEWLINE_MARKER:
            source.error(source.offsets[i], 'Invalid XML character')
        offsets.append(source.offsets[i])
        if c == '\r' or c == '\n':
            chars.append(NEWLINE_MARKER)
            if c == '\r' and i + 1 < len(source.text) and source.text[i + 1] == '\n':
                i += 1
        else:
            chars.append(c)
        i += 1
    source.text, source.offsets = ''.join(chars), offsets


# XML 1.0 section 2.2, Char production: NUL (#x0) is excluded.
def _xml_char(code):
    return (code in (0x9, 0xA, 0xD) or 0x20 <= code <= 0xD7FF
            or 0xE000 <= code <= 0xFFFD or 0x10000 <= code <= 0x10FFFF)


# Appendix A.2.4: escape interpretation, without rescanning replacements.
def _interpret_escapes(source):
    text = source.text
    if '\\' not in text:
        return
    chars, offsets = [], array(source.offsets.typecode)
    i = 0
    while i < len(text):
        start = i
        # escapeSequence returns x, the Number returned by hexNumber.
        # escapeOpen ::= "\" xs "{"
        # xs ::= "x" | "x" xs
        if text[i] == '\\':
            j = i + 1
            while j < len(text) and text[j] == 'x':
                j += 1
            if j > i + 1 and j < len(text) and text[j] == '{':
                j += 1
                digits = j
                code = 0
                # hexDigit ::= [0-9a-fA-F]
                # hexNumber ::= hexDigit | hexNumber x hexDigit y
                #     { (x * 16) + y }
                while j < len(text) and text[j] in '0123456789abcdefABCDEF':
                    code = code * 16 + int(text[j], 16)
                    if code > 0x10FFFF:
                        source.error(source.offsets[j], 'Invalid XML character in escape')
                    j += 1
                # escapeClose ::= "}"
                # A matched escapeOpen without a full escapeSequence is an error.
                if j == digits or j >= len(text) or text[j] != '}':
                    offset = source.offsets[j] if j < len(text) else len(source.original)
                    source.error(offset, 'Malformed Unicode escape')
                # Require the Number to be an XML Char.
                if not _xml_char(code):
                    source.error(source.offsets[j], 'Invalid XML character in escape')
                chars.append(chr(code))
                offsets.append(source.offsets[start])
                i = j + 1
                continue
        chars.append(text[i])
        offsets.append(source.offsets[i])
        i += 1
    source.text, source.offsets = ''.join(chars), offsets


# Appendix A.2.2-2.4: preprocessing before tokenization.
def _preprocess_source(src, fn=None):
    source = Source(src, fn)
    _strip_bom(source)
    _normalize_newlines(source)
    _interpret_escapes(source)
    return source

# Section 2.5: tokenization.
KEYWORDS = (
    'attribute',
    'default',
    'datatypes',
    'div',
    'element',
    'empty',
    'external',
    'grammar',
    'include',
    'inherit',
    'list',
    'mixed',
    'namespace',
    'notAllowed',
    'parent',
    'start',
    'string',
    'text',
    'token',
)

# Appendix A.2 (Lexical structure): token patterns and tokenization.
NCNAME = r'[A-Za-z_][\w.-]*'

def lexer():
    lg = rply.LexerGenerator()
    lg.add('LPAREN', r'\(')
    lg.add('RPAREN', r'\)')
    lg.add('LBRACE', r'{')
    lg.add('RBRACE', r'}')
    lg.add('LBRACKET', r'\[')
    lg.add('RBRACKET', r'\]')
    lg.add('COMBINE', r'\|=|&=')
    lg.add('EQUAL', r'=')
    lg.add('PIPE', r'[|]')
    lg.add('COMMA', r',')
    lg.add('AMP', r'&')
    lg.add('MINUS', r'[-]')
    lg.add('STAR', r'[*]')
    lg.add('PLUS', r'[+]')
    lg.add('QMARK', r'[?]')
    lg.add('CNAME', r'%s:(%s|\*)' % (NCNAME, NCNAME))
    lg.add('QID', r'\\%s' % NCNAME)
    lg.add('ID', NCNAME)
    # Triple delimiters take priority over shorter literal segments.
    lg.add('LITERAL', r'''"""(?:[^"]|"[^"]|""[^"])*"""|'''
                      r"'''(?:[^']|'[^']|''[^'])*'''|"
                      r"\"[^\x00\"]*\"|'[^\x00']*'")
    lg.add('DOCUMENTATION', r'##[^\x00\n]*')
    lg.add('COMMENT', r'#[^\x00\n]*')
    lg.add('TILDE', r'~')
    lg.ignore(r'[^\S\r\x00]+|\x00+')
    return lg.build()

LEXER = lexer()


class _SourceMappedLexerStream(LexerStream):
    def _update_pos(self, match):
        # RPLY's line scan is quadratic here; lex() maps offsets afterward.
        self.idx = match.end
        return 1


def lex(src, fn=None):
    source = _preprocess_source(src, fn)
    try:
        for t in _SourceMappedLexerStream(LEXER, source.text):
            t.source_pos = source.position(source.offsets[t.source_pos.idx])
            if t.name == 'ID' and t.value in KEYWORDS:
                t.name = t.value.upper()
            elif t.name == 'LITERAL':
                delimiter = 3 if t.value.startswith(t.value[0] * 3) else 1
                t.value = t.value[delimiter:-delimiter].replace(NEWLINE_MARKER, '\n')
            elif t.name == 'COMMENT':
                continue
            yield t
    except LexingError as exc:
        offset = source.offsets[exc.source_pos.idx]
        raise LexingError(exc.message, source.position(offset)) from exc

# Parser-generator configuration and AST node types.
pg = rply.ParserGenerator([
    'AMP', 'CNAME', 'COMBINE', 'COMMA', 'DOCUMENTATION', 'EQUAL', 'ID',
    'LBRACE', 'LBRACKET', 'LPAREN', 'LIST', 'LITERAL', 'MINUS', 'MIXED',
    'PLUS', 'PIPE', 'QID', 'QMARK', 'RBRACE', 'RBRACKET', 'RPAREN', 'STAR',
    'TILDE',
] + [s.upper() for s in KEYWORDS], precedence=[("left", ['TILDE'])])


# Parser values and names used by the serializer.
class Node(object):
    __slots__ = 'type', 'name', 'value'
    def __init__(self, type, name, value=None):
        self.type = type
        self.name = name
        self.value = value or []
        assert isinstance(self.value, list), self.value
    def __repr__(self):
        bits = [(k, getattr(self, k, None)) for k in self.__slots__]
        strs = ['%s=%r' % (k, v) for (k, v) in bits if v is not None]
        return 'Node(%s)' % ', '.join(strs)

def pprint(n, level=0):
    if isinstance(n, list):
        print('[')
        for v in n:
            pprint(v, level + 2)
        print('%s]' % (' ' * level))
    else:
        print('%s%s' % (' ' * level, n.type), end=' ')
        if n.name is not None:
            print(n.name, end=' ')
        if not n.value:
            print('[]')
        else:
            pprint(n.value, level)

NODE_TYPES = [
    'ANNO_ATTR', 'ANNOTATION', 'ANY', 'ASSIGN', 'ATTR', 'CHOICE', 'DATATAG',
    'DATATYPES', 'DEFAULT_NS', 'DEFINE', 'DIV', 'DOCUMENTATION', 'ELEM',
    'EMPTY', 'EXCEPT', 'EXTERNAL', 'GRAMMAR', 'GROUP', 'INTERLEAVE', 'LIST',
    'LITERAL', 'MAYBE', 'MIXED', 'NAME', 'NOT_ALLOWED', 'NS', 'PARAM',
    'PARENT', 'REF', 'ROOT', 'ROOT_PATTERN', 'SEQ', 'SOME', 'START', 'TEXT',
    'LITERAL_TYPE'
]

for _node_type in NODE_TYPES:
    globals()[_node_type] = _node_type


# Appendix A.1 (Syntax): topLevel, preamble, decl, and topLevelBody.
@pg.production('start : preamble top-level-body')
def start(s, p):
    declarations = p[0]
    if s.has_inherited_namespace and not s.default_namespace_declared:
        declarations.append(Node('DEFAULT_NS', None, [s.default_namespace]))
    root_type, body = p[1]
    return Node(root_type, None, declarations + body)

@pg.production('preamble : ')
def preamble_empty(s, p):
    return []

@pg.production('preamble : decl preamble')
def preamble_multi(s, p):
    p[1].insert(0, p[0])
    return p[1]

@pg.production('decl : NAMESPACE id-or-kw EQUAL ns-uri-lit')
def decl_ns(s, p):
    raw_uri = p[3][0]
    uri = s.resolve_namespace(raw_uri)
    s.namespaces[p[1].name] = uri
    stored_uri = uri if s.has_inherited_namespace else raw_uri
    return Node('NS', p[1].name, [stored_uri])

@pg.production('decl : DEFAULT NAMESPACE EQUAL ns-uri-lit')
def decl_default_ns(s, p):
    raw_uri = p[3][0]
    uri = s.resolve_namespace(raw_uri)
    s.default_namespace = uri
    s.default_namespace_declared = True
    s.default_namespace_is_inherited = raw_uri == 'inherit' and not s.has_inherited_namespace
    stored_uri = uri if s.has_inherited_namespace else raw_uri
    return Node('DEFAULT_NS', None, [stored_uri])

@pg.production('decl : DEFAULT NAMESPACE id-or-kw EQUAL ns-uri-lit')
def decl_default_names_ns(s, p):
    raw_uri = p[4][0]
    uri = s.resolve_namespace(raw_uri)
    s.default_namespace = uri
    s.default_namespace_declared = True
    s.default_namespace_is_inherited = raw_uri == 'inherit' and not s.has_inherited_namespace
    s.namespaces[p[2].name] = uri
    stored_uri = uri if s.has_inherited_namespace else raw_uri
    return Node('DEFAULT_NS', p[2].name, [stored_uri])

@pg.production('decl : DATATYPES id-or-kw EQUAL strlit')
def decl_datatypes(s, p):
    return Node('DATATYPES', p[1].name, [p[3].value.strip('"')])

@pg.production('ns-uri-lit : strlit')
def ns_uri_lit(s, p):
    return [p[0].value.strip(' "')]

@pg.production('ns-uri-lit : INHERIT')
def ns_uri_inh(s, p):
    return ['inherit']

@pg.production('top-level-body : alt-top-level')
def top_level_body(s, p):
    if isinstance(p[0], list):
        return 'ROOT', p[0]
    return 'ROOT_PATTERN', [p[0]]

# Appendix A.1 (Syntax): topLevelBody, grammar, member, component, include.
# alt-top-level adapts the top-level shorthand; it does not yet route through
# pattern, so external has an explicit alternative here.
@pg.production('alt-top-level : annotations element-primary')
def top_level_element(s, p):
    p[1].value = p[0] + p[1].value
    return p[1]

@pg.production('alt-top-level : external-pattern')
def top_level_external(s, p):
    return p[0]

@pg.production('alt-top-level : grammar')
def top_level_grammar(s, p):
    return p[0]

@pg.production('alt-top-level : grammar-pattern')
def top_level_grammar_pattern(s, p):
    return p[0]

@pg.production('grammar : ')
def grammar_empty(s, p):
    return []

@pg.production('grammar : member grammar')
def grammar_multi(s, p):
    p[1].insert(0, p[0])
    return p[1]

@pg.production('member : annotated-component')
@pg.production('member : annotation-element-not-keyword')
def member(s, p):
    return p[0]

# Split the nullable annotation prefix for the future top-level pattern route.
@pg.production('annotated-component : component')
def component_unannotated(s, p):
    return p[0]

@pg.production('annotated-component : nonempty-annotations component')
def member_annotated_component(s, p):
    p[1].value = p[0] + p[1].value
    return p[1]

@pg.production('annotation-element-not-keyword : CNAME annotation-attributes-content')
def member_foreign_element_annotation(s, p):
    return Node('ANNOTATION', p[0].value, p[1])

@pg.production('component : grammar-start')
def component_start(s, p):
    return p[0]

@pg.production('component : define')
def component_define(s, p):
    return p[0]

@pg.production('component : include')
def component_include(s, p):
    return p[0]

@pg.production('include : INCLUDE strlit opt-inherit opt-include-body')
def include(s, p):
    if is_url(s.path) or is_url(p[1].value):  # it's a URL
        url = urljoin(s.path, p[1].value)
    else:
        url = os.path.join(s.path, p[1].value)
    inherited_namespace = s.default_namespace
    if p[2] is not None:
        prefix = p[2].name
        if prefix not in s.namespaces:
            raise _make_parse_error(
                s,
                p[0],
                'Unknown namespace prefix %r in include inherit declaration' % prefix,
            )
        inherited_namespace = s.namespaces[prefix]
    included = parse(f=url, inherited_namespace=inherited_namespace)
    if not p[3]:
        return included

    overrides = set()
    def collect(nodes):
        for node in nodes:
            if node.type in ('START', 'DEFINE'):
                overrides.add((node.type, node.name))
            elif node.type == 'DIV':
                collect(node.value)

    collect(p[3])
    remaining = overrides.copy()

    def remove_root(root):
        if root.type == 'ROOT_PATTERN':
            for node in root.value:
                if node.type in ('ELEM', 'EXTERNAL') and ('START', 'start') in overrides:
                    remaining.discard(('START', 'start'))
                    root.value.remove(node)
                    return
        root.value = remove(root.value)

    def remove(nodes):
        kept = []
        for node in nodes:
            key = (node.type, node.name)
            if node.type in ('START', 'DEFINE') and key in overrides:
                remaining.discard(key)
            else:
                # Do not descend into patterns and their nested grammars.
                if node.type in ('ROOT', 'ROOT_PATTERN'):
                    remove_root(node)
                elif node.type in ('GRAMMAR', 'DIV'):
                    node.value = remove(node.value)
                kept.append(node)
        return kept

    remove_root(included)
    if remaining:
        kind, name = sorted(remaining)[0]
        label = 'start' if kind == 'START' else 'definition %r' % name
        raise _make_parse_error(s, p[0], '%s does not override anything' % label)
    return Node('DIV', None, [included] + p[3])

@pg.production('component : DIV LBRACE grammar RBRACE')
def component_div(s, p):
    return Node('DIV', None, p[2])

# Parser-specific rules for the component alternatives above.
@pg.production('grammar-start : START definition')
def grammar_start(s, p):
    return Node('START', 'start', [p[1]])

@pg.production('define : identifier definition')
def define(s, p):
    return Node('DEFINE', p[0].name, [p[1]])

@pg.production('definition : EQUAL pattern')
def definition_equal(s, p):
    return Node('ASSIGN', p[0].value, p[1])

@pg.production('definition : COMBINE pattern')
def definition_combine(s, p):
    return Node('ASSIGN', p[0].value, p[1])

@pg.production('opt-inherit : ')
def opt_inherit_none(s, p):
    return None

@pg.production('opt-inherit : INHERIT EQUAL id-or-kw')
def opt_inherit(s, p):
    return Node('INHERIT', p[2].name)

@pg.production('opt-include-body : ')
def opt_include_body_none(s, p):
    return []

@pg.production('opt-include-body : LBRACE include-body RBRACE')
def opt_include_body(s, p):
    return p[1]

@pg.production('include-body : ')
def include_body_empty(s, p):
    return []

@pg.production('include-body : include-member include-body')
def include_body_multi(s, p):
    p[1].insert(0, p[0])
    return p[1]

@pg.production('include-member : annotated-include-component')
def include_member(s, p):
    return p[0]

@pg.production('annotated-include-component : annotations include-component')
def annotated_include_component(s, p):
    p[1].value = p[0] + p[1].value
    return p[1]

@pg.production('include-component : grammar-start')
def include_component_start(s, p):
    return p[0]

@pg.production('include-component : define')
def include_component_define(s, p):
    return p[0]

@pg.production('include-component : include-div')
def include_component_div(s, p):
    return p[0]

@pg.production('include-div : DIV LBRACE include-body RBRACE')
def include_div(s, p):
    return Node('DIV', None, p[2])


# Appendix A.1 (Syntax): pattern, particle, primary, datatype, and grammar.
@pg.production('pattern : particle')
def pattern_particle(s, p):
    return [p[0]]

@pg.production('pattern : particle-choice')
def pattern_choice(s, p):
    return [p[0]]

@pg.production('pattern : particle-group')
def pattern_seq(s, p):
    return [p[0]]

@pg.production('pattern : particle-interleave')
def pattern_interleave(s, p):
    return [p[0]]

@pg.production('pattern : lead-annotated-data-except')
def pattern_data_except(s, p):
    return [p[0]]

@pg.production('particle-choice : particle PIPE particle')
def particle_choice_single(s, p):
    return Node('CHOICE', None, [p[0], p[2]])

@pg.production('particle-choice : particle PIPE particle-choice')
def particle_choice_multi(s, p):
    p[2].value.insert(0, p[0])
    return p[2]

@pg.production('particle-group : particle COMMA particle')
def particle_group_single(s, p):
    return Node('SEQ', None, [p[0], p[2]])

@pg.production('particle-group : particle COMMA particle-group')
def particle_group_multi(s, p):
    p[2].value.insert(0, p[0])
    return p[2]

@pg.production('particle-interleave : particle AMP particle')
def particle_interleave_single(s, p):
    return Node('INTERLEAVE', None, [p[0], p[2]])

@pg.production('particle-interleave : particle AMP particle-interleave')
def particle_interleave_multi(s, p):
    p[2].value.insert(0, p[0])
    return p[2]

@pg.production('particle : annotated-primary')
def particle_primary(s, p):
    return p[0]

@pg.production('particle : annotated-primary STAR')
def particle_any(s, p):
    return Node('ANY', None, [p[0]])

@pg.production('particle : annotated-primary PLUS')
def particle_some(s, p):
    return Node('SOME', None, [p[0]])

@pg.production('particle : annotated-primary QMARK')
def particle_maybe(s, p):
    return Node('MAYBE', None, [p[0]])

@pg.production('annotated-primary : lead-annotated-primary')
def annotated_primary(s, p):
    return p[0]

@pg.production('lead-annotated-data-except : data-except')
@pg.production('lead-annotated-primary : primary')
def unannotated_pattern(s, p):
    return p[0]

@pg.production('lead-annotated-data-except : nonempty-annotations data-except')
def lead_annotated_data_except(s, p):
    p[1].value = p[0] + p[1].value
    return p[1]

@pg.production('lead-annotated-primary : nonempty-annotations primary')
def lead_annotated_primary(s, p):
    # A.1 applies annotations to the grouped choice, interleave or repetition.
    if (p[0] and p[1].type == 'GROUP' and
            p[1].value[0].type in ('CHOICE', 'INTERLEAVE', 'ANY', 'SOME', 'MAYBE')):
        p[1].value[0].value = p[0] + p[1].value[0].value
        return p[1]
    p[1].value = p[0] + p[1].value
    return p[1]

@pg.production('primary : element-primary')
def primary_element(s, p):
    return p[0]

@pg.production('primary : ATTRIBUTE name-class LBRACE pattern RBRACE')
def primary_attrib(s, p):
    return Node('ATTR', None, p[1] + p[3])

@pg.production('primary : MIXED LBRACE pattern RBRACE')
def primary_mixed(s, p):
    return Node('MIXED', None, p[2])

@pg.production('primary : LIST LBRACE pattern RBRACE')
def primary_list(s, p):
    return Node('LIST', None, p[2])

@pg.production('primary : datatype-name opt-params')
def primary_type_params(s, p):
    return Node('DATATAG', p[0], p[1])

@pg.production('primary : datatype-name datatype-value')
def primary_typed_string(s, p):
    literal_type = [] if p[0] == 'token' else [Node('LITERAL_TYPE', p[0])]
    return Node('LITERAL', p[1], literal_type)

@pg.production('primary : datatype-value')
def primary_literal(s, p):
    return Node('LITERAL', p[0])

@pg.production('primary : EMPTY')
def primary_empty(s, p):
    return Node('EMPTY', None)

@pg.production('primary : NOTALLOWED')
def primary_notallowed(s, p):
    return Node('NOT_ALLOWED', None)

@pg.production('external-pattern : EXTERNAL strlit opt-inherit')
def external_pattern(s, p):
    if p[2] is not None:
        prefix = p[2].name
        if prefix not in s.namespaces:
            raise _make_parse_error(
                s,
                p[0],
                'Unknown namespace prefix %r in external inherit declaration' % prefix,
            )
        inherited_namespace = s.namespaces[prefix]
    else:
        inherited_namespace = s.default_namespace
        if s.default_namespace_is_inherited:
            inherited_namespace = 'inherit'
    return Node('EXTERNAL', p[1].value, [inherited_namespace])

@pg.production('primary : TEXT')
def primary_text(s, p):
    return Node('TEXT', None)

@pg.production('primary : identifier')
def primary_id(s, p):
    return Node('REF', p[0].name)

@pg.production('primary : PARENT ID')
def primary_parent(s, p):
    return Node('PARENT', p[1].value)

@pg.production('primary : grammar-pattern')
def primary_grammar(s, p):
    return p[0]

@pg.production('primary : external-pattern')
def primary_external(s, p):
    return p[0]

# Parenthesized patterns are handled by Appendix A's leadAnnotatedPrimary.
@pg.production('primary : LPAREN pattern RPAREN')
def annotated_primary_group(s, p):
    return Node('GROUP', None, p[1])

@pg.production('data-except : datatype-name opt-params MINUS lead-annotated-primary')
def data_except(s, p):
    return Node('DATATAG', p[0], p[1] + [Node('EXCEPT', None, [p[3]])])

@pg.production('datatype-name : CNAME')
@pg.production('datatype-name : STRING')
@pg.production('datatype-name : TOKEN')
def datatype_name(s, p):
    return p[0].value

@pg.production('datatype-value : strlit')
def datatype_value(s, p):
    return p[0].value

@pg.production('opt-params : ')
def opt_params_none(s, p):
    return []

@pg.production('opt-params : LBRACE params RBRACE')
def opt_params(s, p):
    return p[1]

# Parser-specific productions supporting the primary alternatives above.
@pg.production('element-primary : ELEMENT name-class LBRACE pattern RBRACE')
def element_primary(s, p):
    return Node('ELEM', None, p[1] + p[3])

# This local rule wraps Appendix A's grammar for the primary alternative.
@pg.production('grammar-pattern : GRAMMAR LBRACE grammar RBRACE')
def grammar_pattern(s, p):
    return Node('GRAMMAR', None, p[2])

# Datatype parameters are shared by primary and data-except.
@pg.production('params : ')
def params_empty(s, p):
    return []

@pg.production('params : params param')
def params_multi(s, p):
    p[0].append(p[1])
    return p[0]

@pg.production('param : id-or-kw EQUAL strlit')
def param_single(s, p):
    return Node('PARAM', p[0].name, [p[2].value])


# Appendix A.1 (Syntax): nameClass and its component productions.
@pg.production('name-class : simple-name-class')
def name_class_name(s, p):
    return p[0]

@pg.production('name-class : name-class-choice')
def name_class_choice(s, p):
    return p[0]

@pg.production('name-class-choice : simple-name-class PIPE simple-name-class')
def name_class_choice_simple(s, p):
    return [Node('CHOICE', None, p[0] + p[2])]

@pg.production('name-class-choice : simple-name-class PIPE name-class-choice')
def name_class_choice_nested(s, p):
    p[2][0].value.insert(0, p[0][0])
    return p[2]

@pg.production('name-class : except-name-class')
def name_class_except(s, p):
    return p[0]

@pg.production('except-name-class : simple-name-class MINUS except-name-class')
def except_name_class_nested(s, p):
    p[0].value = p[2]
    return p[0]

@pg.production('except-name-class : simple-name-class MINUS simple-name-class')
def except_name_class_simple(s, p):
    p[0][0].value = [Node('EXCEPT', None, p[2])]
    return p[0]

@pg.production('name : CNAME')
def name_cname(s, p):
    return Node('NAME', p[0].value)

@pg.production('name : id-or-kw')
def name_id(s, p):
    return p[0]

@pg.production('simple-name-class : name')
def simple_name_class_name(s, p):
    return [p[0]]

@pg.production('simple-name-class : STAR')
def simple_name_class_any(s, p):
    return [Node('NAME', p[0].value)]

@pg.production('simple-name-class : LPAREN name-class RPAREN')
def name_class_group(s, p):
    return p[1]

# Appendix A.1 (Syntax): annotations and annotation content.
@pg.production('annotations : ')
def annotations_empty(s, p):
    return []

# Nonempty means syntax is present; [] still produces an empty list.
@pg.production('annotations : nonempty-annotations')
@pg.production('nonempty-annotations : nonempty-documentations')
def annotations_nonempty(s, p):
    return p[0]

@pg.production('nonempty-annotations : documentations LBRACKET start-annotations RBRACKET')
def annotations_multi(s, p):
    p[0] += p[2]
    return p[0]

@pg.production('start-annotations : ')
def start_annotations_empty(s, p):
    return []

@pg.production('start-annotations : CNAME cname-annotations')
def start_annotations_cname(s, p):
    p[1][0].name = p[0].value
    return p[1]

@pg.production('cname-annotations : EQUAL strlit start-annotations')
def cname_annotations_attrib(s, p):
    return [Node('ANNO_ATTR', None, [p[1].value])] + p[2]

@pg.production('cname-annotations : annotation-attributes-content annotation-elements')
def cname_annotations_element(s, p):
    return [Node('ANNOTATION', None, p[0])] + p[1]

@pg.production('annotation-elements : ')
def annotation_elements_empty(s, p):
    return []

@pg.production('annotation-elements : annotation-element annotation-elements')
def annotation_elements_multi(s, p):
    p[1].insert(0, p[0])
    return p[1]

@pg.production('annotation-element : CNAME annotation-attributes-content')
def nested_annotation_element(s, p):
    return Node('ANNOTATION', p[0].value, p[1])

@pg.production('annotation-attributes-content : LBRACKET start-annotation-content RBRACKET')
def annotation_attributes_content(s, p):
    return p[1]

@pg.production('start-annotation-content : ')
def start_annotation_content_empty(s, p):
    return []

@pg.production('start-annotation-content : CNAME cname-annotation-content')
def start_annotation_content_cname(s, p):
    p[1][0].name = p[0].value
    return p[1]

@pg.production('start-annotation-content : ID EQUAL strlit start-annotation-content')
def start_annotation_content_id(s, p):
    return [Node('ANNO_ATTR', p[0].value, [p[2].value])] + p[3]

@pg.production('start-annotation-content : strlit annotation-content')
def start_annotation_content_literal(s, p):
    return [Node('LITERAL', p[0].value)] + p[1]

@pg.production('cname-annotation-content : EQUAL strlit start-annotation-content')
def cname_annotation_content_attribute(s, p):
    return [Node('ANNO_ATTR', None, [p[1].value])] + p[2]

@pg.production('cname-annotation-content : annotation-attributes-content annotation-content')
def cname_annotation_content_element(s, p):
    return [Node('ANNOTATION', None, p[0])] + p[1]

@pg.production('annotation-content : ')
def annotation_content_empty(s, p):
    return []

@pg.production('annotation-content : annotation-element annotation-content')
def annotation_content_nested(s, p):
    return [p[0]] + p[1]

@pg.production('annotation-content : strlit annotation-content')
def annotation_content_literal(s, p):
    return [Node('LITERAL', p[0].value)] + p[1]

# Appendix A.1 (Syntax): documentations.
@pg.production('documentations : ')
def documentations_empty(s, p):
    return []

@pg.production('documentations : nonempty-documentations')
def documentations_nonempty(s, p):
    return p[0]

@pg.production('nonempty-documentations : DOCUMENTATION documentations')
def documentations_multi(s, p):
    cur = Node('DOCUMENTATION', None, []) if not p[1] else p[1][0]
    content = p[0].value.lstrip('#').rstrip('\r') # strip all leading "#" ( left-recursion in documentationLineContent)
    if content.startswith(' '):
        content = content[1:] # strip *one* " ", but no more (now the production is readOfLine)
    cur.value.insert(0, content)
    return [cur]


# Appendix A.1 (Syntax): identifiers and keywords.
@pg.production('id-or-kw : identifier')
def id_or_kw_identifier(s, p):
    return p[0]

@pg.production('id-or-kw : keyword')
def id_or_kw_keyword(s, p):
    return p[0]

@pg.production('keyword : ATTRIBUTE')
def keyword_attr(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : DATATYPES')
def keyword_dtypes(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : DEFAULT')
def keyword_default(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : DIV')
def keyword_div(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : ELEMENT')
def keyword_elem(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : EMPTY')
def keyword_empty(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : EXTERNAL')
def keyword_external(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : GRAMMAR')
def keyword_grammar(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : INCLUDE')
def keyword_include(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : INHERIT')
def keyword_inherit(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : LIST')
def keyword_list(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : MIXED')
def keyword_mixed(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : NAMESPACE')
def keyword_namespace(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : NOTALLOWED')
def keyword_notallowed(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : PARENT')
def keyword_parent(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : START')
def keyword_start(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : STRING')
def keyword_string(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : TEXT')
def keyword_text(s, p):
    return Node('NAME', p[0].value)

@pg.production('keyword : TOKEN')
def keyword_token(s, p):
    return Node('NAME', p[0].value)

# Appendix A.2 defines identifier lexically; these productions adapt its
# lexer tokens to the parser's identifier value.
@pg.production('identifier : ID')
def id_kw_id(s, p):
    return Node('NAME', p[0].value)

@pg.production('identifier : QID')
def id_kw_quoted_identifier(s, p):
    return Node('NAME', p[0].value[1:])

# Appendix A.1 (Syntax): literal.
@pg.production('strlit : LITERAL')
def strlit_literal(s, p):
    return p[0]

@pg.production('strlit : strlit TILDE strlit')
def strlit_concat(s, p):
    p[0].value += p[2].value
    return p[0]


# Parser errors and source/input handling.
class ParseError(Exception):

    def __init__(self, t, fn, ln, col, line, message=None):

        self.token = t
        self.location = fn, ln, col
        self.line = line

        fn = fn if fn is not None else '(unknown)'
        loc = 'in %s [%s:%s]' % (fn, ln + 1, col + 1)
        if message is not None:
            loc += ': ' + message
        spaces = col + 3 * min(col, line.count('\t'))
        line = line.replace('\t', ' ' * 4).rstrip()
        self.msg = '\n'.join((loc, line, ' ' * spaces + '^'))
        Exception.__init__(self, self.msg)

def _make_parse_error(s, t, message=None):
    ln = t.source_pos.lineno - 1
    col = t.source_pos.colno - 1
    line = s.lines[ln] if ln < len(s.lines) else ''
    return ParseError(t, s.fn, ln, col, line, message)

@pg.error
def error(s, t):
    if t.name == '$end':
        # RPLY's synthetic EOF token has no position; use the original
        # source's end rather than the last token's position.
        line = s.lines[-1]
        raise ParseError(t, s.fn, len(s.lines) - 1, len(line),
                         line, 'Unexpected end of input')
    raise _make_parse_error(s, t)

parser = pg.build()

class State(object):
    def __init__(self, fn=None, src='', inherited_namespace=None):
        self.fn = fn
        self.path = os.getcwd()
        if fn is not None:
            self.path = os.path.dirname(os.path.abspath(fn)) if not is_url(fn) else fn
        self.lines = re.split(r'\r\n|\r|\n', src)
        if self.lines[0].startswith('\ufeff'):
            self.lines[0] = self.lines[0][1:]
        self.has_inherited_namespace = inherited_namespace is not None
        self.inherited_namespace = inherited_namespace or ''
        self.default_namespace = self.inherited_namespace
        self.default_namespace_declared = False
        self.default_namespace_is_inherited = inherited_namespace is None
        self.namespaces = {
            'xml': 'http://www.w3.org/XML/1998/namespace',
        }

    def resolve_namespace(self, uri):
        return self.inherited_namespace if uri == 'inherit' else uri

if sys.version_info[0] < 3:
    str_types = str, bytes, unicode  # noqa: unicode not defined in Python 3
else:
    str_types = str, bytes

def is_url(fn):
    parse_result = urlparse(fn)
    return parse_result.scheme in ('http', 'https', 'file')

def parse(src=None, f=None, inherited_namespace=None):
    assert src is None or f is None
    if f is not None and isinstance(f, str_types):
        fn = f
        if is_url(fn):
            with urlopen(fn) as f:
                bytes = f.read()
        else:
            with open(fn, 'rb') as f:
                bytes = f.read()
        src = _decode_source(bytes)
    elif f is not None:
        fn, src = f.name, f.read()
    else:
        # Caller only gave source code, no filename.
        fn = None
    return parser.parse(lex(src, fn), state=State(fn, src, inherited_namespace))
