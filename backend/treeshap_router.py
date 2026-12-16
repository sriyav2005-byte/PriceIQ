"""
treeshap_router.py — FastAPI Router & Standalone Service for TreeSHAP Explainability.

This file provides a plug-and-play REST API for TreeSHAP explainability in PriceIQ
WITHOUT modifying any existing project files.

Can be run standalone:
    python treeshap_router.py
or mounted into another FastAPI app:
    from treeshap_router import router as treeshap_router
    app.include_router(treeshap_router)
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from treeshap_integration import (
    DEFAULT_DATA_PATH,
    FEATURE_LABELS,
    get_treeshap_explainer,
)

router = APIRouter(prefix="/api/v1/treeshap", tags=["TreeSHAP Explainability"])


class FeatureVectorInput(BaseModel):
    category_enc: Optional[float] = 1.0
    price: float = Field(..., description="Target selling price")
    cost_price: float = Field(..., description="Product cost price")
    mrp: float = Field(..., description="Maximum retail price")
    price_to_mrp: Optional[float] = None
    margin: Optional[float] = None
    rel_price: Optional[float] = 1.0
    base_demand_28: float = Field(..., description="Average units/day over previous 28 days")
    base_demand_7: float = Field(..., description="Average units/day over previous 7 days")
    day_of_week: int = Field(0, description="Day of week (0=Mon, 6=Sun)")
    month: int = Field(9, description="Month (1-12)")
    is_weekend: int = Field(0, description="1 if Sat/Sun else 0")
    days_to_expiry: Optional[float] = None
    season_factor: float = Field(1.0, description="Seasonality multiplier")
    event_flag: int = Field(0, description="1 if inside promotional or festival window")
    days_to_event: float = Field(60.0, description="Days to next major event")
    top_k: int = Field(8, description="Number of top drivers to return")


class PriceLadderInput(BaseModel):
    base_features: FeatureVectorInput
    candidate_prices: List[float] = Field(..., description="List of price points to simulate")


@router.get("/status")
def get_treeshap_status():
    """Returns TreeSHAP engine status, loaded model family, and feature metadata."""
    explainer = get_treeshap_explainer()
    return {
        "status": "ready",
        "model_file": explainer.model_path.name,
        "objective": explainer.objective,
        "is_log_link": explainer.is_log_link,
        "baseline_expected_value": round(explainer.expected_value, 4),
        "total_features": len(explainer.features),
        "features": explainer.features,
        "feature_labels": FEATURE_LABELS,
    }


@router.post("/explain")
def explain_features(payload: FeatureVectorInput):
    """Calculates exact TreeSHAP attribution and top drivers for a pricing state."""
    explainer = get_treeshap_explainer()
    data = payload.model_dump()
    top_k = data.pop("top_k", 8)

    # Automatically derive financial ratios if omitted
    p = data["price"]
    mrp = data["mrp"]
    cost = data["cost_price"]
    if data.get("price_to_mrp") is None and mrp > 0:
        data["price_to_mrp"] = round(p / mrp, 4)
    if data.get("margin") is None and p > 0:
        data["margin"] = round((p - cost) / p, 4)

    try:
        explanation = explainer.explain_instance(data, top_k=top_k)
        return explanation
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/price-ladder")
def explain_price_ladder(payload: PriceLadderInput):
    """Explains demand and feature attribution changes across candidate price points."""
    explainer = get_treeshap_explainer()
    base_dict = payload.base_features.model_dump()
    ladder = explainer.explain_price_ladder(base_dict, payload.candidate_prices)
    return {
        "candidate_count": len(ladder),
        "ladder": ladder,
    }


@router.get("/global-importance")
def get_global_importance(sample_size: int = 500):
    """Computes global feature importance using mean absolute SHAP values."""
    explainer = get_treeshap_explainer()
    if not DEFAULT_DATA_PATH.exists():
        raise HTTPException(status_code=404, detail="Training / synthetic dataset not found")

    df = pd.read_csv(DEFAULT_DATA_PATH, nrows=sample_size * 2)
    # Prepare required feature columns if missing from raw csv
    for col in explainer.features:
        if col not in df.columns:
            if col == "price_to_mrp":
                df["price_to_mrp"] = df["price"] / df["mrp"]
            elif col == "margin":
                df["margin"] = (df["price"] - df["cost_price"]) / df["price"]
            elif col == "rel_price":
                df["rel_price"] = 1.0
            elif col == "base_demand_28":
                df["base_demand_28"] = df["units_sold"].rolling(28, min_periods=1).mean()
            elif col == "base_demand_7":
                df["base_demand_7"] = df["units_sold"].rolling(7, min_periods=1).mean()
            elif col == "category_enc":
                df["category_enc"] = 1
            elif col == "event_flag":
                df["event_flag"] = 0
            elif col == "days_to_event":
                df["days_to_event"] = 30.0

    importance = explainer.get_global_importance(df, sample_size=sample_size)
    return {"feature_importance": importance}


@router.get("/interactions")
def get_pairwise_interactions(sample_size: int = 50):
    """Computes top pairwise feature interactions via TreeSHAP."""
    explainer = get_treeshap_explainer()
    if not DEFAULT_DATA_PATH.exists():
        raise HTTPException(status_code=404, detail="Synthetic dataset not found")

    df = pd.read_csv(DEFAULT_DATA_PATH, nrows=sample_size * 2)
    for col in explainer.features:
        if col not in df.columns:
            if col == "price_to_mrp":
                df["price_to_mrp"] = df["price"] / df["mrp"]
            elif col == "margin":
                df["margin"] = (df["price"] - df["cost_price"]) / df["price"]
            elif col == "rel_price":
                df["rel_price"] = 1.0
            elif col == "base_demand_28":
                df["base_demand_28"] = df["units_sold"].rolling(28, min_periods=1).mean()
            elif col == "base_demand_7":
                df["base_demand_7"] = df["units_sold"].rolling(7, min_periods=1).mean()
            elif col == "category_enc":
                df["category_enc"] = 1
            elif col == "event_flag":
                df["event_flag"] = 0
            elif col == "days_to_event":
                df["days_to_event"] = 30.0

    return explainer.explain_interaction(df, sample_size=sample_size)


@router.get("/plots/{plot_type}")
def get_treeshap_plot(plot_type: str):
    """Serves generated visual reports (summary_bar, beeswarm, waterfall, dependence_price, force_plot)."""
    reports_dir = Path("treeshap_reports")
    file_map = {
        "summary_bar": reports_dir / "treeshap_summary_bar.png",
        "beeswarm": reports_dir / "treeshap_beeswarm.png",
        "waterfall": reports_dir / "treeshap_waterfall.png",
        "dependence_price": reports_dir / "treeshap_dependence_price.png",
        "force_plot": reports_dir / "treeshap_force_plot.html",
    }
    target = file_map.get(plot_type)
    if not target or not target.exists():
        raise HTTPException(
            status_code=404,
            detail=f"Plot '{plot_type}' not found. Generate plots first using `python treeshap_integration.py --plots`",
        )

    if plot_type == "force_plot":
        return HTMLResponse(content=target.read_text(encoding="utf-8"))
    return FileResponse(str(target), media_type="image/png")


# Standalone application
app = FastAPI(
    title="PriceIQ TreeSHAP Explainability Service",
    description="TreeSHAP demand and pricing attribution service for PriceIQ",
    version="1.0.0",
)
app.include_router(router)


if __name__ == "__main__":
    import uvicorn
    print("[*] Starting PriceIQ TreeSHAP Explainability Service on http://127.0.0.1:8005 ...")
    uvicorn.run("treeshap_router:app", host="127.0.0.1", port=8005, reload=False)
