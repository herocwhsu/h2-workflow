import ast
import json
import pathlib
import re
import unittest

from host_sync.catalog import estimate_cost_usd

ROOT = pathlib.Path(__file__).resolve().parent.parent
CATALOG = json.loads((ROOT / "catalog.json").read_text())
ALLOWLIST = set()


def parse_patch_rules(patch):
    active = False
    pending = []
    rules = []
    for line in patch.splitlines():
        if not line or line[0] not in " +" or line.startswith("+++"):
            continue
        text = line[1:].strip()
        if not active:
            active = "DEFAULT_PRICING_RULES" in text
            continue
        if not pending and text.startswith(")"):
            break
        if not pending and not text.startswith("{"):
            continue
        pending.append(text)
        try:
            rule = ast.literal_eval("\n".join(pending).rstrip(","))
        except SyntaxError:
            continue
        if not isinstance(rule, dict):
            raise ValueError("pricing rule is not a dictionary")
        rules.append(rule)
        pending.clear()
    if pending:
        raise ValueError("incomplete pricing rule in patch")
    return rules


class TestCatalog(unittest.TestCase):
    def test_polish_defaults_are_loaded_from_fixture(self):
        import sys
        import tempfile
        from unittest.mock import patch
        sys.path.insert(0, str(ROOT / 'scripts' / 'polish'))
        import polish_engine
        with tempfile.TemporaryDirectory() as tmp:
            fixture = pathlib.Path(tmp) / 'catalog.json'
            fixture.write_text(json.dumps({'polishDefaults': {'claude': 'claude-fixture', 'gemini': 'gemini-fixture'}}))
            with patch.object(polish_engine, 'load_catalog', side_effect=lambda: __import__('host_sync.catalog', fromlist=['load_catalog']).load_catalog(fixture)):
                self.assertEqual(polish_engine.polish_default('claude'), 'claude-fixture')
                self.assertEqual(polish_engine.polish_default('gemini'), 'gemini-fixture')

    def test_tier_models_have_prices(self):
        for tier, models in CATALOG["subagentTiers"].items():
            for model in models:
                with self.subTest(tier=tier, model=model):
                    self.assertGreater(estimate_cost_usd(model, 1_000_000, 1_000_000), 0)

    def test_provider_costs_match_pricing(self):
        for provider in CATALOG["providers"].values():
            for model in provider.get("models", []):
                if "cost" not in model:
                    continue
                for index, component in enumerate(("input", "output", "cacheRead", "cacheWrite")):
                    tokens = [0, 0, 0, 0]
                    tokens[index] = 1_000_000
                    with self.subTest(model=model["id"], component=component):
                        self.assertEqual(estimate_cost_usd(model["id"], *tokens), model["cost"][component])

    def test_patch_parser_handles_multiline_rules_and_hunks(self):
        patch = '''@@ -1,2 +1,6 @@
 DEFAULT_PRICING_RULES = (
+    {"match": "sample",
+     "input": 3},
@@ -8,2 +12,3 @@
     {"match": "other", "input": 2},
 )
'''
        self.assertEqual(parse_patch_rules(patch), [{"match": "sample", "input": 3}, {"match": "other", "input": 2}])

    def test_gateway_patch_rules_match_catalog(self):
        patch = (ROOT / "scripts/kiro-gateway/patches/kiro-gateway-pricing.patch").read_text()
        rules = parse_patch_rules(patch)
        self.assertTrue(rules, "no pricing rules found in patch")
        by_match = {rule["match"]: rule for rule in CATALOG["pricing"]}
        for rule in rules:
            with self.subTest(match=rule["match"]):
                self.assertEqual(rule, by_match[rule["match"]])

    def test_selectable_model_literals_do_not_drift(self):
        ids = {model for models in CATALOG["subagentTiers"].values() for model in models}
        ids.update(model for tiers in CATALOG["outsideAgents"].values() for model in tiers.values())
        ids.update(model for _, model in CATALOG["polishModels"])
        ids.update(CATALOG["polishDefaults"].values())
        pattern = re.compile(r'''["'`](''' + "|".join(re.escape(model) for model in sorted(ids, key=len, reverse=True)) + r''')["'`]''')
        files = list((ROOT / "extensions").rglob("*.ts")) + list((ROOT / "scripts").rglob("*.py")) + list((ROOT / "scripts").rglob("*.sh")) + [p for p in (ROOT / "hooks").rglob("*") if p.is_file()]
        violations = []
        for path in files:
            relative = path.relative_to(ROOT).as_posix()
            if relative in ALLOWLIST or path.name.endswith(".test.ts") or path.name.startswith("test_") or "__pycache__" in path.parts:
                continue
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if pattern.search(line):
                    violations.append(f"{relative}:{number}: {line.strip()}")
        self.assertEqual(violations, [], "\n" + "\n".join(violations))


if __name__ == "__main__":
    unittest.main()
