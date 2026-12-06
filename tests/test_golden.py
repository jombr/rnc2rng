import rnc2rng
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from rnc2rng.parser import ParseError
from urllib.parse import urlparse
from urllib.request import url2pathname
from pathlib import Path
import importlib.resources as resources
from . import golden


class TestSuite(unittest.TestCase):
    def test_from_string(self):
        with (
            resources.open_text(golden, "features.rnc") as src,
            resources.open_text(golden, "features.rng") as expect_src,
        ):
            expected = expect_src.read().rstrip()
            actual = rnc2rng.dumps(rnc2rng.loads(src.read())).strip()
            self.assertEqual(expected, actual)

    def _is_golden(self, fn):
        root = rnc2rng.load(fn)
        ref = fn.replace(".rnc", ".rng")
        if ref.startswith("file:"):
            parse_result = urlparse(ref)
            ref = url2pathname(parse_result.path)
        # Extract just the filename for resources.open_text
        ref = Path(ref).name
        with resources.open_text(golden, ref) as expect_src:
            expected = expect_src.read().rstrip()
            actual = rnc2rng.dumps(root).strip()
            self.assertEqual(expected, actual)

    def test_data_files_exist(self):
        self.assertNotEqual(list(resources.files(golden).iterdir()), [])

    def test_golden(self):
        for fn in filter(
            lambda f: f.suffix == ".rnc", resources.files(golden).iterdir()
        ):
            with self.subTest(fn=fn):
                self._is_golden(str(fn))

    def test_unknown_include_inherit_prefix(self):
        with self.assertRaisesRegex(ParseError, "Unknown namespace prefix"):
            rnc2rng.loads('include "child.rnc" inherit = missing\n')

    def test_unknown_external_inherit_prefix(self):
        with self.assertRaisesRegex(ParseError, "Unknown namespace prefix"):
            rnc2rng.loads('external "child.rnc" inherit = missing\n')

    def test_unknown_namespace_wildcard_prefix(self):
        for prefix in ("missing", "a"):
            for name_class in (f"{prefix}:*", f"({prefix}:* - {prefix}:name)"):
                with self.subTest(name_class=name_class):
                    source = f"start = element root {{ attribute {name_class} {{ text }}* }}"
                    with self.assertRaises(KeyError) as error:
                        rnc2rng.dumps(rnc2rng.loads(source))
                    self.assertEqual(error.exception.args, (prefix,))

    def test_empty_datatype_parameters(self):
        for datatype in ("string", "token", "xsd:string"):
            with self.subTest(datatype=datatype):
                plain = rnc2rng.dumps(rnc2rng.loads(f"element root {{ {datatype} }}"))
                empty = rnc2rng.dumps(rnc2rng.loads(f"element root {{ {datatype} {{}} }}"))
                self.assertEqual(plain, empty)

    def test_datatype_exception_requires_grouping(self):
        for pattern in ('xsd:token - "x" | "y"', 'xsd:token - "x"*'):
            with self.subTest(pattern=pattern), self.assertRaises(ParseError):
                rnc2rng.loads(f"element root {{ {pattern} }}")

    def test_nested_grammar_retains_wrapper(self):
        body = 'start = element root { empty }'
        nested = rnc2rng.dumps(rnc2rng.loads('start = grammar { ' + body + ' }'))
        root = ET.fromstring(nested)
        ns = '{http://relaxng.org/ns/structure/1.0}'
        self.assertIsNotNone(root.find(ns + 'start/' + ns + 'grammar/' + ns + 'start'))

    def test_root_distinguishes_patterns_from_grammar_members(self):
        body = 'element root { empty }'
        pattern = rnc2rng.loads(body)
        grammar = rnc2rng.loads('start = ' + body)
        self.assertEqual((pattern.type, pattern.value[-1].type), ('ROOT_PATTERN', 'ELEM'))
        self.assertEqual(grammar.type, 'ROOT')
        ns = '{http://relaxng.org/ns/structure/1.0}'
        self.assertEqual(ET.fromstring(rnc2rng.dumps(pattern)).tag, ns + 'element')
        self.assertEqual(ET.fromstring(rnc2rng.dumps(grammar)).tag, ns + 'grammar')
        external = rnc2rng.loads('external "child.rnc"')
        self.assertEqual((external.type, external.value[-1].type), ('ROOT_PATTERN', 'EXTERNAL'))
        braced = rnc2rng.loads('grammar { start = ' + body + ' }')
        self.assertEqual((braced.type, braced.value[-1].type), ('ROOT_PATTERN', 'GRAMMAR'))
        self.assertEqual(rnc2rng.loads('').type, 'ROOT')

    def test_include_override_bare_pattern_start(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            for child in ('element old { empty }', 'external "target.rnc"'):
                (path / 'child.rnc').write_text(child, encoding='utf-8')
                (path / 'parent.rnc').write_text(
                    'include "child.rnc" { start = element replacement { empty } }',
                    encoding='utf-8',
                )
                with self.subTest(child=child):
                    xml = rnc2rng.dumps(rnc2rng.load(str(path / 'parent.rnc')))
                    root = ET.fromstring(xml)
                    ns = '{http://relaxng.org/ns/structure/1.0}'
                    self.assertEqual(root.find('.//' + ns + 'name').text, 'replacement')
                    self.assertEqual(len(root.findall('.//' + ns + 'start')), 1)

    def test_top_level_datatype_and_group_patterns(self):
        ns = '{http://relaxng.org/ns/structure/1.0}'
        for source, tag in (
                ('xsd:string', 'data'),
                ('[ xml:lang = "fr" ] xsd:string', 'data'),
                ('xsd:string "value"', 'value'),
                ('xsd:string { minLength = "1" }', 'data'),
                ('xsd:string - "reserved"', 'data'),
                ('element a { empty }, element b { empty }', 'group'),
                ('element a { empty }?', 'optional'),
                ('(element root { empty })', 'element')):
            with self.subTest(source=source):
                root = ET.fromstring(rnc2rng.dumps(rnc2rng.loads(source)))
                self.assertEqual(root.tag, ns + tag)

    def test_top_level_datatype_library_does_not_override_nested_xsd(self):
        source = 'datatypes c = "urn:custom"\nc:outer - xsd:string'
        root = ET.fromstring(rnc2rng.dumps(rnc2rng.loads(source)))
        ns = '{http://relaxng.org/ns/structure/1.0}'
        self.assertEqual(root.get('datatypeLibrary'), 'urn:custom')
        nested = root.find(ns + 'except/' + ns + 'data')
        self.assertEqual(nested.get('datatypeLibrary'),
                         'http://www.w3.org/2001/XMLSchema-datatypes')

    def test_top_level_datatype_library_xsd_alias(self):
        xsd = 'http://www.w3.org/2001/XMLSchema-datatypes'
        for override in ('', 'datatypes xsd = "urn:other"\n'):
            with self.subTest(override=override):
                source = override + f'datatypes c = "{xsd}"\nc:string'
                root = ET.fromstring(rnc2rng.dumps(rnc2rng.loads(source)))
                self.assertEqual(root.get('datatypeLibrary'), xsd)

    def test_parenthesized_external_uses_explicit_inherited_namespace(self):
        source = ('default namespace = "urn:default"\n'
                  'namespace n = "urn:external"\n'
                  '(external "child.rnc" inherit = n)')
        root = ET.fromstring(rnc2rng.dumps(rnc2rng.loads(source)))
        self.assertEqual(root.get('ns'), 'urn:external')

    def test_top_level_value_annotation_error(self):
        source = 'namespace ann = "urn:annotations"\n[ ann:note [] ] "value"'
        with self.assertRaisesRegex(ValueError, 'multiple XML roots'):
            rnc2rng.dumps(rnc2rng.loads(source))
        result = subprocess.run([sys.executable, '-m', 'rnc2rng'], input=source,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertIn('serialization error', result.stdout)
        self.assertIn('multiple XML roots', result.stdout)
        self.assertNotIn('Traceback', result.stdout + result.stderr)

    def test_top_level_mixed_operators_require_grouping(self):
        source = 'element a { empty } | element b { empty }, element c { empty }'
        with self.assertRaises(ParseError):
            rnc2rng.loads(source)

    def test_grammar_annotation_rejects_leading_annotations(self):
        prefix = 'namespace ann = "urn:annotations"\n'
        for annotation in ('[] ', '## documentation\n'):
            with self.subTest(annotation=annotation), self.assertRaises(ParseError):
                rnc2rng.loads(prefix + annotation + 'ann:note []')
        root = ET.fromstring(rnc2rng.dumps(rnc2rng.loads(prefix + 'ann:note [ "hello" ]')))
        self.assertEqual(root.find('{urn:annotations}note').text, 'hello')

    def test_include_top_level_pattern_restrictions(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'parent.rnc').write_text('include "child.rnc"', encoding='utf-8')
            child = path / 'child.rnc'
            child.write_text('element a { empty } | element b { empty }', encoding='utf-8')
            with self.assertRaisesRegex(ParseError, 'Included schema must be a grammar'):
                rnc2rng.load(str(path / 'parent.rnc'))
            child.write_text('(grammar { start = element root { empty } })', encoding='utf-8')
            root = ET.fromstring(rnc2rng.dumps(rnc2rng.load(str(path / 'parent.rnc'))))
            ns = '{http://relaxng.org/ns/structure/1.0}'
            self.assertIsNotNone(root.find(ns + 'start/' + ns + 'element'))

    def test_included_top_level_grammar(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'child.rnc').write_text(
                'namespace a = "urn:child"\n'
                'grammar { a:note [ "child" ] start = element root { empty } }',
                encoding='utf-8',
            )
            (path / 'parent.rnc').write_text(
                'default namespace = "urn:parent"\n'
                'namespace a = "urn:outer"\n'
                'include "child.rnc"',
                encoding='utf-8',
            )
            root = ET.fromstring(rnc2rng.dumps(rnc2rng.load(str(path / 'parent.rnc'))))
        ns = '{http://relaxng.org/ns/structure/1.0}'
        self.assertEqual([child.tag for child in root],
                         ['{urn:child}note', ns + 'start'])
        self.assertEqual(root.find('{urn:child}note').text, 'child')
        name = root.find(ns + 'start/' + ns + 'element/' + ns + 'name')
        self.assertEqual((name.text, name.get('ns')), ('root', 'urn:parent'))

    def test_include_override_requires_matching_component(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'child.rnc').write_text('item = empty\n', encoding='utf-8')
            for override in ('missing = empty', 'start = empty'):
                (path / 'parent.rnc').write_text(
                    'include "child.rnc" { ' + override + ' }\n', encoding='utf-8')
                with self.subTest(override=override), self.assertRaisesRegex(
                        ParseError, 'does not override'):
                    rnc2rng.load(str(path / 'parent.rnc'))

    def test_include_override_does_not_match_nested_grammar(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path / 'child.rnc').write_text(
                'start = grammar { start = item item = element inner { empty } }\n',
                encoding='utf-8',
            )
            (path / 'parent.rnc').write_text(
                'include "child.rnc" { item = element replacement { empty } }\n',
                encoding='utf-8',
            )
            with self.assertRaisesRegex(ParseError, 'does not override'):
                rnc2rng.load(str(path / 'parent.rnc'))

    # synthesize a test that reads its input from a URL
    def test_urlinput(self):
        with resources.path(golden, "include.rnc") as path:
            self._is_golden(path.absolute().as_uri())


if __name__ == "__main__":
    unittest.main()
