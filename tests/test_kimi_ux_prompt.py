import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
KNOWLEDGE = ROOT / "agents" / "knowledge" / "marketta-product-design.md"


class KimiUxKnowledgeContractTests(unittest.TestCase):
    def test_knowledge_pack_encodes_surface_specific_success_tests(self):
        text = KNOWLEDGE.read_text(encoding="utf-8")

        for required in (
            "Is my marketing working?",
            "What do I do this week?",
            "tired operator at 2am",
            "whoa before they read a word",
            "owner approval",
            "failed read",
            "390px",
            "WCAG 2.2 AA",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)

    def test_knowledge_pack_encodes_marketta_gates_and_k3_riders(self):
        text = KNOWLEDGE.read_text(encoding="utf-8")

        for required in (
            "Muse",
            "Halo",
            "Flux",
            "Proof",
            "Mason",
            "rendered evidence",
            "prefers-reduced-motion",
            "headline fully legible within 900ms",
            "targeted iteration",
            "Never infer required validation",
            "Internal does not mean desktop-only",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)

    def test_knowledge_pack_rejects_style_transplant_and_fake_product_state(self):
        text = KNOWLEDGE.read_text(encoding="utf-8")

        for required in (
            "Do not transplant",
            "fake liveness",
            "generic SaaS dashboard",
            "Never invent claims",
            "null and zero",
        ):
            with self.subTest(required=required):
                self.assertIn(required, text)


if __name__ == "__main__":
    unittest.main()
