import tempfile
import unittest
from pathlib import Path

from codeshift.analyzer import analyze
from codeshift.imports import update_callers


class ContractTests(unittest.TestCase):
    def test_rename_edits_only_literal_module_specifiers(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "lib.js").write_text("exports.f = () => 1;")
            caller = base / "main.js"
            caller.write_text("""// require('./lib.js')
const example = "require('./lib.js')";
const mod = require('./lib.js');
import { f } from './lib.js';
""")
            index = analyze(root, ["."], [])
            self.assertEqual(update_callers(index, "lib.js", "lib.ts"), ["main.js"])
            self.assertIn("const mod = require('./lib.ts')", caller.read_text())
            self.assertIn("from './lib.ts'", caller.read_text())
            self.assertEqual(caller.read_text().count("require('./lib.js')"), 2)

    def test_jsdoc_type_consumers_register_contract_on_provider(self):
        with tempfile.TemporaryDirectory() as root:
            base = Path(root)
            (base / "lib.js").write_text("module.exports = {};")
            (base / "main.js").write_text("/** @typedef {import('./lib').Options} Opt */")
            index = analyze(root, ["."], [])
            self.assertEqual(index.get("lib.js").required_types, ["Options"])
