"""
test_treeshap.py — Test & Verification Suite for TreeSHAP Integration.

Can be run via:
    pytest test_treeshap.py -v
or:
    python test_treeshap.py
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from treeshap_integration import (
    FEATURE_LABELS,
    TreeSHAPExplainer,
    get_treeshap_explainer,
)


class TestTreeSHAPIntegration(unittest.TestCase):
    """Test suite for TreeSHAP integration with PriceIQ's demand model."""

    @classmethod
    def setUpClass(cls):
        cls.explainer = get_treeshap_explainer()
        cls.sample_features = {
            "category_enc": 2,
            "price": 52.0,
            "cost_price": 35.0,
            "mrp": 60.0,
            "price_to_mrp": 52.0 / 60.0,
            "margin": (52.0 - 35.0) / 52.0,
            "rel_price": 1.02,
            "base_demand_28": 65.0,
            "base_demand_7": 62.0,
            "day_of_week": 5,
            "month": 10,
            "is_weekend": 1,
            "days_to_expiry": 4.0,
            "season_factor": 1.15,
            "event_flag": 1,
            "days_to_event": 0.0,
        }

    def test_01_explainer_initialization(self):
        """Verifies model loading, 16 features, and TreeExplainer setup."""
        self.assertIsNotNone(self.explainer.model)
        self.assertIsNotNone(self.explainer.explainer)
        self.assertEqual(len(self.explainer.features), 16)
        self.assertIn("price", self.explainer.features)
        self.assertIn("base_demand_28", self.explainer.features)
        self.assertGreater(self.explainer.expected_value, 0.0)

    def test_02_shapley_additivity_theorem(self):
        """Validates that sum(SHAP) + base_value == model_prediction across varied inputs."""
        np.random.seed(42)
        rows = []
        for _ in range(10):
            r = dict(self.sample_features)
            r["price"] = float(np.random.uniform(40.0, 70.0))
            r["base_demand_28"] = float(np.random.uniform(20.0, 100.0))
            r["margin"] = float((r["price"] - r["cost_price"]) / r["price"])
            rows.append(r)

        for row in rows:
            res = self.explainer.explain_instance(row)
            self.assertTrue(
                res["additivity_verified"],
                f"Additivity failed with error: {res['reconstruction_error']}",
            )
            self.assertLess(res["reconstruction_error"], 1e-4)

    def test_03_mathematical_equivalence_with_xgboost(self):
        """Verifies exact match between shap.TreeExplainer and XGBoost native pred_contribs."""
        df = pd.DataFrame([self.sample_features] * 25)
        # Add random variations
        df["price"] = df["price"] * np.random.uniform(0.85, 1.15, size=len(df))
        df["base_demand_28"] = df["base_demand_28"] * np.random.uniform(0.85, 1.15, size=len(df))

        verif = self.explainer.verify_against_xgboost_pred_contribs(df)
        self.assertTrue(verif["consistent"])
        self.assertLess(verif["max_feature_difference"], 1e-4)
        self.assertLess(verif["bias_difference"], 1e-4)

    def test_04_instance_explanation_formatting(self):
        """Verifies structure of local feature attribution and human-readable labeling."""
        res = self.explainer.explain_instance(self.sample_features, top_k=5)
        self.assertIn("prediction_units", res)
        self.assertIn("baseline_expected_value", res)
        self.assertIn("top_drivers", res)
        self.assertEqual(len(res["top_drivers"]), 5)

        for driver in res["top_drivers"]:
            self.assertIn("feature", driver)
            self.assertIn("label", driver)
            self.assertIn("contribution", driver)
            self.assertIn("direction", driver)
            self.assertIn(driver["direction"], ["increases demand", "decreases demand"])

    def test_05_price_ladder_decomposition(self):
        """Tests TreeSHAP decomposition across candidate pricing points."""
        candidate_prices = [45.0, 50.0, 55.0, 60.0]
        ladder = self.explainer.explain_price_ladder(self.sample_features, candidate_prices)
        self.assertEqual(len(ladder), len(candidate_prices))

        for step in ladder:
            self.assertIn("price", step)
            self.assertIn("predicted_units", step)
            self.assertIn("total_price_effect_shap", step)
            self.assertIn("price_feature_shap", step)
            self.assertIn("margin_feature_shap", step)

        # Economic validation: higher prices should yield lower demand
        p_low = ladder[0]["predicted_units"]
        p_high = ladder[-1]["predicted_units"]
        self.assertGreaterEqual(p_low, p_high)

    def test_06_pairwise_interactions(self):
        """Tests TreeSHAP interaction values calculation."""
        df = pd.DataFrame([self.sample_features] * 10)
        interactions = self.explainer.explain_interaction(df, sample_size=10)
        self.assertIn("top_interactions", interactions)
        self.assertGreater(len(interactions["top_interactions"]), 0)
        top_pair = interactions["top_interactions"][0]
        self.assertIn("feature_1", top_pair)
        self.assertIn("feature_2", top_pair)
        self.assertIn("interaction_strength", top_pair)

    def test_07_global_importance(self):
        """Tests global mean |SHAP| feature ranking."""
        df = pd.DataFrame([self.sample_features] * 15)
        importance = self.explainer.get_global_importance(df, sample_size=15)
        self.assertEqual(len(importance), 16)
        # Should be ordered descending
        for i in range(len(importance) - 1):
            self.assertGreaterEqual(
                importance[i]["mean_abs_shap"],
                importance[i + 1]["mean_abs_shap"],
            )

    def test_08_visual_artifacts_generation(self):
        """Verifies generation of visual reports (PNG and HTML)."""
        df = pd.DataFrame([self.sample_features] * 20)
        reports_dir = Path("treeshap_reports_test")
        plots = self.explainer.generate_visual_artifacts(df, output_dir=reports_dir, sample_size=20)
        
        self.assertIn("summary_bar", plots)
        self.assertIn("beeswarm", plots)
        self.assertIn("waterfall", plots)
        self.assertIn("dependence_price", plots)

        for key in ["summary_bar", "beeswarm", "waterfall", "dependence_price"]:
            p = Path(plots[key])
            self.assertTrue(p.exists(), f"Plot {key} was not created at {p}")
            self.assertGreater(p.stat().st_size, 0)

        # Cleanup test folder
        for f in reports_dir.glob("*"):
            try:
                f.unlink()
            except Exception:
                pass
        try:
            reports_dir.rmdir()
        except Exception:
            pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
