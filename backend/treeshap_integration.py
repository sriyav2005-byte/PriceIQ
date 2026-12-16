"""
treeshap_integration.py — TreeSHAP Integration Module for PriceIQ.

Integrates the official `shap` library (TreeExplainer) with PriceIQ's XGBoost demand
forecasting model (demand_xgb:v2) without modifying any existing project files.

Capabilities:
1. TreeSHAPExplainer:
   - High-level explainer using `shap.TreeExplainer`
   - Local feature attribution (waterfall, force plots, tabular explanations)
   - Global feature importance (mean absolute SHAP, beeswarm, summary plots)
   - Pairwise feature interactions via `shap_interaction_values`
   - Price sensitivity decomposition across candidate price points
2. Consistency & Validation:
   - Verifies the Shapley additivity theorem (sum of SHAP values + base value == model output)
   - Mathematically verifies equivalence with XGBoost's internal `pred_contribs=True`
3. Visual & Report Export:
   - Saves PNG figures: summary bar, beeswarm, waterfall, dependence plot
   - Saves interactive JavaScript/HTML force plot
   - Exports JSON explanation reports for downstream frontend / API consumption
"""

from __future__ import annotations

import json
import math
import os
import pickle
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
import shap
import xgboost as xgb

# Human-readable labels for features
FEATURE_LABELS = {
    "category_enc": "Product Category",
    "price": "Selling Price",
    "cost_price": "Cost Price",
    "mrp": "Maximum Retail Price (MRP)",
    "price_to_mrp": "Price-to-MRP Discount Ratio",
    "margin": "Profit Margin",
    "rel_price": "Relative Price (vs 28d Average)",
    "base_demand_28": "Baseline Demand (Past 28 Days)",
    "base_demand_7": "Short-Term Trend (Past 7 Days)",
    "day_of_week": "Day of the Week",
    "month": "Month of Year",
    "is_weekend": "Weekend Indicator",
    "days_to_expiry": "Days to Expiry / Freshness",
    "season_factor": "Seasonal Demand Factor",
    "event_flag": "Active Festival / Holiday Window",
    "days_to_event": "Days until Next Major Event",
}

DEFAULT_MODEL_PATH = Path(__file__).resolve().parent.parent / "models" / "demand_model_xgb_v2.pkl"
DEFAULT_DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "priceiq_synthetic_daily.csv"


class TreeSHAPExplainer:
    """Production TreeSHAP Explainer wrapping PriceIQ's XGBoost demand model."""

    def __init__(self, model_path: Optional[Union[str, Path]] = None):
        self.model_path = Path(model_path) if model_path else DEFAULT_MODEL_PATH
        self._lock = threading.Lock()
        self.artifact: Dict[str, Any] = {}
        self.model: Optional[xgb.XGBRegressor] = None
        self.features: List[str] = []
        self.encoder: Dict[str, int] = {}
        self.objective: str = "reg:squarederror"
        self.explainer: Optional[shap.TreeExplainer] = None
        self.expected_value: float = 0.0

        self._load_model()

    def _load_model(self) -> None:
        """Loads model artifact and initializes shap.TreeExplainer."""
        if not self.model_path.exists():
            raise FileNotFoundError(f"Model file not found at {self.model_path}")

        with open(self.model_path, "rb") as f:
            self.artifact = pickle.load(f)

        self.model = self.artifact["model"]
        self.features = list(self.artifact.get("features", []))
        self.encoder = dict(self.artifact.get("encoder", {}))
        self.objective = str(self.artifact.get("objective", "reg:squarederror"))

        # Initialize TreeExplainer
        # TreeExplainer uses fast C++ implementation for XGBoost trees
        self.explainer = shap.TreeExplainer(self.model)
        
        # Base value E[f(x)]
        ev = self.explainer.expected_value
        if isinstance(ev, (list, np.ndarray)):
            self.expected_value = float(ev[0])
        else:
            self.expected_value = float(ev)

    @property
    def is_log_link(self) -> bool:
        """True if model operates in log space (e.g. Poisson objective)."""
        return self.objective.startswith("count:")

    def _prepare_frame(self, X: pd.DataFrame) -> pd.DataFrame:
        df = X.copy()
        for col in self.features:
            if col not in df.columns:
                df[col] = np.nan
            else:
                df[col] = pd.to_numeric(df[col], errors="coerce").astype(float)
        return df[self.features]

    def predict(self, X: pd.DataFrame) -> np.ndarray:
        """Model predictions clipped at 0."""
        aligned_X = self._prepare_frame(X)
        preds = self.model.predict(aligned_X)
        return np.clip(preds, 0.0, None)

    def explain_instance(
        self,
        row: Union[pd.Series, pd.DataFrame, Dict[str, Any]],
        top_k: int = 8,
    ) -> Dict[str, Any]:
        """Calculates exact TreeSHAP attribution for a single instance / pricing state.

        Returns:
            Dictionary containing prediction, base value, feature contributions,
            percentage effect on demand, and additivity verification.
        """
        if isinstance(row, dict):
            df = pd.DataFrame([row])
        elif isinstance(row, pd.Series):
            df = pd.DataFrame([row])
        else:
            df = row.head(1)

        aligned_X = self._prepare_frame(df)
        
        # Use TreeExplainer Explanation API
        explanation = self.explainer(aligned_X)
        instance_shap = explanation.values[0]
        base_val = float(explanation.base_values[0]) if hasattr(explanation.base_values, "__len__") else float(explanation.base_values)

        pred_val = float(self.predict(aligned_X)[0])
        raw_pred = float(self.model.predict(aligned_X)[0])

        contributions = []
        for feat_name, c_val in zip(self.features, instance_shap):
            raw_val = aligned_X.iloc[0][feat_name]
            effect_pct = (math.exp(c_val) - 1.0) * 100.0 if self.is_log_link else None
            
            contributions.append({
                "feature": feat_name,
                "label": FEATURE_LABELS.get(feat_name, feat_name),
                "value": None if pd.isna(raw_val) else round(float(raw_val), 4),
                "contribution": round(float(c_val), 4),
                "effect_pct": None if effect_pct is None else round(effect_pct, 2),
                "direction": "increases demand" if c_val > 0 else "decreases demand",
                "abs_importance": abs(float(c_val)),
            })

        # Sort features by absolute contribution impact
        contributions.sort(key=lambda x: x["abs_importance"], reverse=True)

        # Shapley additivity check: sum(shap) + base_value == raw_pred
        sum_shap = float(np.sum(instance_shap))
        reconstructed = base_val + sum_shap
        error = abs(reconstructed - raw_pred)

        return {
            "model_family": "demand_xgb:v2",
            "method": "shap.TreeExplainer (TreeSHAP exact)",
            "objective": self.objective,
            "prediction_units": round(pred_val, 2),
            "raw_model_output": round(raw_pred, 4),
            "baseline_expected_value": round(base_val, 4),
            "scale": "log-demand" if self.is_log_link else "units/day",
            "additivity_verified": bool(error < 1e-4),
            "reconstruction_error": float(error),
            "top_drivers": [
                {k: v for k, v in c.items() if k != "abs_importance"}
                for c in contributions[:top_k]
            ],
            "all_contributions": [
                {k: v for k, v in c.items() if k != "abs_importance"}
                for c in contributions
            ],
        }

    def explain_dataset(
        self,
        X: pd.DataFrame,
        sample_size: Optional[int] = 500,
        random_state: int = 42,
    ) -> Tuple[np.ndarray, shap.Explanation]:
        """Computes SHAP values and Explanation object for a dataframe."""
        aligned_X = self._prepare_frame(X)
        if sample_size and len(aligned_X) > sample_size:
            aligned_X = aligned_X.sample(n=sample_size, random_state=random_state)

        explanation = self.explainer(aligned_X)
        shap_vals = explanation.values
        return shap_vals, explanation

    def get_global_importance(
        self,
        X: pd.DataFrame,
        sample_size: int = 1000,
    ) -> List[Dict[str, Any]]:
        """Computes mean absolute SHAP values across a dataset."""
        aligned_X = self._prepare_frame(X)
        if len(aligned_X) > sample_size:
            aligned_X = aligned_X.sample(n=sample_size, random_state=42)

        shap_vals = self.explainer.shap_values(aligned_X)
        if isinstance(shap_vals, list):
            shap_vals = shap_vals[0]
        mean_abs = np.mean(np.abs(shap_vals), axis=0)

        importance_list = []
        for feat, imp in zip(self.features, mean_abs):
            importance_list.append({
                "feature": feat,
                "label": FEATURE_LABELS.get(feat, feat),
                "mean_abs_shap": round(float(imp), 4),
            })

        importance_list.sort(key=lambda x: x["mean_abs_shap"], reverse=True)
        return importance_list

    def explain_interaction(
        self,
        X: pd.DataFrame,
        sample_size: int = 100,
    ) -> Dict[str, Any]:
        """Computes TreeSHAP pairwise interaction values."""
        aligned_X = self._prepare_frame(X)
        if len(aligned_X) > sample_size:
            aligned_X = aligned_X.sample(n=sample_size, random_state=42)

        # shap_interaction_values shape: (N, num_features, num_features)
        interaction_vals = self.explainer.shap_interaction_values(aligned_X)
        
        # Mean absolute interaction strength
        mean_abs_interaction = np.mean(np.abs(interaction_vals), axis=0)

        pairs = []
        n = len(self.features)
        for i in range(n):
            for j in range(i + 1, n):
                f1 = self.features[i]
                f2 = self.features[j]
                strength = float(mean_abs_interaction[i, j] + mean_abs_interaction[j, i])
                pairs.append({
                    "feature_1": f1,
                    "label_1": FEATURE_LABELS.get(f1, f1),
                    "feature_2": f2,
                    "label_2": FEATURE_LABELS.get(f2, f2),
                    "interaction_strength": round(strength, 4),
                })

        pairs.sort(key=lambda x: x["interaction_strength"], reverse=True)
        return {
            "top_interactions": pairs[:10],
            "all_interactions": pairs,
        }

    def explain_price_ladder(
        self,
        base_state: Dict[str, Any],
        candidate_prices: List[float],
    ) -> List[Dict[str, Any]]:
        """Decomposes the demand change across candidate price points.

        Shows how altering price impacts not just `price` directly, but also
        `margin`, `price_to_mrp`, and `rel_price`.
        """
        results = []
        mrp = float(base_state.get("mrp", 100.0))
        cost = float(base_state.get("cost_price", 50.0))
        prev_avg_price = float(base_state.get("price", 80.0))

        for p in candidate_prices:
            simulated = dict(base_state)
            simulated["price"] = p
            simulated["price_to_mrp"] = round(p / mrp, 4) if mrp > 0 else 1.0
            simulated["margin"] = round((p - cost) / p, 4) if p > 0 else 0.0
            simulated["rel_price"] = round(p / prev_avg_price, 4) if prev_avg_price > 0 else 1.0

            explanation = self.explain_instance(simulated, top_k=6)
            
            # Extract price-related feature contributions
            price_features = ["price", "price_to_mrp", "margin", "rel_price"]
            price_contribs = {
                c["feature"]: c["contribution"]
                for c in explanation["all_contributions"]
                if c["feature"] in price_features
            }
            total_price_effect = sum(price_contribs.values())

            results.append({
                "price": round(p, 2),
                "predicted_units": explanation["prediction_units"],
                "total_price_effect_shap": round(total_price_effect, 4),
                "price_feature_shap": price_contribs.get("price", 0.0),
                "margin_feature_shap": price_contribs.get("margin", 0.0),
                "price_to_mrp_shap": price_contribs.get("price_to_mrp", 0.0),
                "rel_price_shap": price_contribs.get("rel_price", 0.0),
                "top_drivers": explanation["top_drivers"],
            })

        return results

    def verify_against_xgboost_pred_contribs(self, X: pd.DataFrame) -> Dict[str, Any]:
        """Compares shap.TreeExplainer against XGBoost's native predict(pred_contribs=True).

        Validates that both engines yield identical mathematical results.
        """
        aligned_X = self._prepare_frame(X).head(50)
        
        # 1. shap.TreeExplainer
        explanation = self.explainer(aligned_X)
        shap_vals = explanation.values
        base_vals = explanation.base_values

        # 2. XGBoost native C++ pred_contribs
        dm = xgb.DMatrix(aligned_X, missing=np.nan)
        xgb_contribs = self.model.get_booster().predict(dm, pred_contribs=True)
        # In XGBoost pred_contribs, the last column is the bias (base value)
        xgb_features_contrib = xgb_contribs[:, :-1]
        xgb_bias = xgb_contribs[:, -1]

        # Differences
        diff_features = np.abs(shap_vals - xgb_features_contrib)
        max_diff = float(np.max(diff_features))
        mean_diff = float(np.mean(diff_features))
        bias_diff = float(np.max(np.abs(base_vals - xgb_bias)))

        is_consistent = max_diff < 1e-4 and bias_diff < 1e-4

        return {
            "consistent": is_consistent,
            "max_feature_difference": max_diff,
            "mean_feature_difference": mean_diff,
            "bias_difference": bias_diff,
            "samples_evaluated": len(aligned_X),
            "verdict": "TreeSHAP and XGBoost pred_contribs are mathematically equivalent"
            if is_consistent
            else "Discrepancy detected",
        }

    def generate_visual_artifacts(
        self,
        X: pd.DataFrame,
        output_dir: Union[str, Path] = "treeshap_reports",
        sample_size: int = 300,
    ) -> Dict[str, str]:
        """Generates publication-quality SHAP plots and saves them to output_dir."""
        import matplotlib
        matplotlib.use("Agg")  # Non-interactive backend
        import matplotlib.pyplot as plt

        out_path = Path(output_dir)
        out_path.mkdir(parents=True, exist_ok=True)
        paths = {}

        aligned_X = self._prepare_frame(X)
        if len(aligned_X) > sample_size:
            aligned_X = aligned_X.sample(n=sample_size, random_state=42)

        # Compute SHAP explanation
        _, explanation = self.explain_dataset(aligned_X)
        
        # Rename display column names in explanation to readable labels
        readable_feature_names = [FEATURE_LABELS.get(f, f) for f in self.features]

        # 1. Summary Bar Chart
        plt.figure(figsize=(10, 6))
        shap.summary_plot(
            explanation.values,
            aligned_X,
            feature_names=readable_feature_names,
            plot_type="bar",
            show=False,
        )
        plt.title("TreeSHAP Global Feature Importance (Mean |SHAP|)", fontsize=13, pad=12)
        plt.tight_layout()
        bar_path = out_path / "treeshap_summary_bar.png"
        plt.savefig(bar_path, dpi=200)
        plt.close()
        paths["summary_bar"] = str(bar_path)

        # 2. Beeswarm Plot
        plt.figure(figsize=(10, 7))
        shap.summary_plot(
            explanation.values,
            aligned_X,
            feature_names=readable_feature_names,
            show=False,
        )
        plt.title("TreeSHAP Summary Distribution (Impact on Demand)", fontsize=13, pad=12)
        plt.tight_layout()
        beeswarm_path = out_path / "treeshap_beeswarm.png"
        plt.savefig(beeswarm_path, dpi=200)
        plt.close()
        paths["beeswarm"] = str(beeswarm_path)

        # 3. Waterfall Plot for a representative decision
        sample_exp = shap.Explanation(
            values=explanation.values[0],
            base_values=float(explanation.base_values[0]) if hasattr(explanation.base_values, "__len__") else float(explanation.base_values),
            data=aligned_X.iloc[0].values,
            feature_names=readable_feature_names,
        )
        plt.figure(figsize=(9, 6))
        shap.plots.waterfall(sample_exp, max_display=10, show=False)
        plt.title("TreeSHAP Decision Waterfall: Single Pricing Observation", fontsize=12, pad=12)
        plt.tight_layout()
        waterfall_path = out_path / "treeshap_waterfall.png"
        plt.savefig(waterfall_path, dpi=200)
        plt.close()
        paths["waterfall"] = str(waterfall_path)

        # 4. Price Dependence Plot
        if "price" in self.features:
            plt.figure(figsize=(9, 5))
            price_idx = self.features.index("price")
            shap.dependence_plot(
                price_idx,
                explanation.values,
                aligned_X,
                feature_names=readable_feature_names,
                show=False,
            )
            plt.title("TreeSHAP Price Dependence & Interaction", fontsize=12, pad=12)
            plt.tight_layout()
            dep_path = out_path / "treeshap_dependence_price.png"
            plt.savefig(dep_path, dpi=200)
            plt.close()
            paths["dependence_price"] = str(dep_path)

        # 5. Interactive Force Plot (HTML)
        try:
            base_val = float(explanation.base_values[0]) if hasattr(explanation.base_values, "__len__") else float(explanation.base_values)
            force_plot = shap.plots.force(
                base_val,
                explanation.values[0],
                aligned_X.iloc[0],
                feature_names=readable_feature_names,
            )
            html_path = out_path / "treeshap_force_plot.html"
            shap.save_html(str(html_path), force_plot)
            paths["force_html"] = str(html_path)
        except Exception as e:
            paths["force_html_error"] = str(e)

        return paths


# Singleton instance helper
_explainer_instance: Optional[TreeSHAPExplainer] = None


def get_treeshap_explainer(model_path: Optional[Union[str, Path]] = None) -> TreeSHAPExplainer:
    """Returns singleton instance of TreeSHAPExplainer."""
    global _explainer_instance
    if _explainer_instance is None:
        _explainer_instance = TreeSHAPExplainer(model_path)
    return _explainer_instance


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="TreeSHAP Explainer for PriceIQ Demand Models")
    parser.add_argument("--demo", action="store_true", help="Run comprehensive TreeSHAP demo")
    parser.add_argument("--plots", action="store_true", help="Generate and save visual plots")
    args = parser.parse_args()

    explainer = get_treeshap_explainer()
    print(f"[*] Loaded TreeSHAPExplainer for model: {explainer.model_path.name}")
    print(f"[*] Base Expected Value: {explainer.expected_value:.4f}")
    print(f"[*] Number of Model Features: {len(explainer.features)}")

    # Load sample synthetic data
    sample_row = {
        "category_enc": 1,
        "price": 45.0,
        "cost_price": 30.0,
        "mrp": 55.0,
        "price_to_mrp": 45.0 / 55.0,
        "margin": (45.0 - 30.0) / 45.0,
        "rel_price": 1.05,
        "base_demand_28": 50.0,
        "base_demand_7": 52.0,
        "day_of_week": 4,
        "month": 9,
        "is_weekend": 0,
        "days_to_expiry": 5.0,
        "season_factor": 1.1,
        "event_flag": 0,
        "days_to_event": 14.0,
    }
    res = explainer.explain_instance(sample_row)
    print("\n--- TreeSHAP Local Explanation Sample ---")
    print(f"Predicted Units: {res['prediction_units']}")
    print(f"Additivity Verified: {res['additivity_verified']} (reconstruction error: {res['reconstruction_error']:.2e})")
    print("Top Drivers:")
    for d in res["top_drivers"]:
        print(f"  * {d['label']} ({d['feature']}): contribution={d['contribution']:+.4f} [{d['direction']}]")

    # Verify against XGBoost native pred_contribs
    sample_df = pd.DataFrame([sample_row] * 20)
    for col in ["price", "base_demand_28", "margin"]:
        sample_df[col] = sample_df[col] * np.random.uniform(0.9, 1.1, size=len(sample_df))
    verif = explainer.verify_against_xgboost_pred_contribs(sample_df)
    print(f"\n--- Equivalence Check vs Native Booster ---")
    print(f"Verdict: {verif['verdict']} (max diff: {verif['max_feature_difference']:.2e})")

    if args.plots or args.demo:
        print("\nGenerating visual artifacts in 'treeshap_reports/'...")
        plots = explainer.generate_visual_artifacts(sample_df)
        for k, p in plots.items():
            print(f"  [+] {k}: {p}")
