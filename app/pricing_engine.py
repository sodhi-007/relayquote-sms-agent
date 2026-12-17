"""Pure-Python deterministic pricing calculator reading knowledge_base/tech_stack_pricing.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.schemas import (
    ClientType,
    IntakeRecord,
    PricingLineItem,
    ProposalDraft,
    ProposalLineItem,
    ProposalPricing,
    QuoteCalculation,
    SizingParameters,
    UseCaseRecord,
    VolumeBucket,
)

PRICING_YAML_PATH = (
    Path(__file__).resolve().parent.parent / "knowledge_base" / "tech_stack_pricing.yaml"
)

_COMPLEXITY_RANK = {"low": 1, "medium": 2, "high": 3}


@lru_cache(maxsize=1)
def load_pricing_config() -> dict[str, Any]:
    with PRICING_YAML_PATH.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise RuntimeError("Invalid tech_stack_pricing.yaml format.")
    return data


def resolve_volume_bucket(monthly_volume: int) -> VolumeBucket:
    if monthly_volume <= 3000:
        return "low"
    if monthly_volume <= 25000:
        return "medium"
    if monthly_volume <= 80000:
        return "high"
    return "enterprise"


def calculate_quote(
    *,
    client_type: ClientType,
    selected_use_cases: list[UseCaseRecord],
    additional_use_cases: list[UseCaseRecord],
    sizing_params: SizingParameters,
) -> QuoteCalculation:
    """Deterministically compute monthly tech stack costs and Angad AI Services fees in pure Python."""
    cfg = load_pricing_config()
    currency = str(cfg.get("currency", "USD"))

    monthly_volume = max(100, int(sizing_params.monthly_volume))
    bucket = resolve_volume_bucket(monthly_volume)
    normalized_sizing = sizing_params.model_copy(
        update={"monthly_volume": monthly_volume, "volume_bucket": bucket}
    )

    # Collect required technical components across selected use cases
    components: set[str] = set()
    highest_complexity = "low"
    for uc in selected_use_cases:
        components.update(uc.components)
        if _COMPLEXITY_RANK[uc.complexity] > _COMPLEXITY_RANK[highest_complexity]:
            highest_complexity = uc.complexity

    tech_items: list[PricingLineItem] = []

    # 1. LLM API token costs (or private LLM hosting)
    if normalized_sizing.hosting_mode == "private_llm":
        priv_cost = int(cfg["private_llm_hosting_monthly_usd"])
        tech_items.append(
            PricingLineItem(
                category="LLM Inference",
                item="Private / Dedicated LLM Hosting",
                detail="Dedicated VPC/private inference endpoint (zero third-party data retention)",
                amount_usd=priv_cost,
            )
        )
    else:
        llm_cfg = cfg["llm_apis"]
        frontier_share = float(llm_cfg["frontier_share_by_complexity"][highest_complexity])
        fast_share = 1.0 - frontier_share
        in_millions = (monthly_volume * int(llm_cfg["avg_input_tokens_per_req"])) / 1_000_000.0
        out_millions = (monthly_volume * int(llm_cfg["avg_output_tokens_per_req"])) / 1_000_000.0

        fast_cost = in_millions * fast_share * float(llm_cfg["fast_per_1m_input_usd"]) + (
            out_millions * fast_share * float(llm_cfg["fast_per_1m_output_usd"])
        )
        frontier_cost = in_millions * frontier_share * float(
            llm_cfg["frontier_per_1m_input_usd"]
        ) + (out_millions * frontier_share * float(llm_cfg["frontier_per_1m_output_usd"]))

        llm_monthly_usd = max(5, round(fast_cost + frontier_cost))
        tech_items.append(
            PricingLineItem(
                category="LLM APIs",
                item="LLM Inference (Fast + Frontier Routing)",
                detail=f"{monthly_volume:,} reqs/mo ({int(round(fast_share * 100))}% fast / {int(round(frontier_share * 100))}% frontier)",
                amount_usd=llm_monthly_usd,
            )
        )

    # 2. App hosting & Postgres + pgvector tier
    tier_name = str(cfg["volume_buckets"][bucket]["hosting_tier"])
    tier_cfg = cfg["hosting_tiers"][tier_name]
    tech_items.append(
        PricingLineItem(
            category="Infrastructure",
            item=f"App Hosting ({tier_name.title()} Tier)",
            detail="Managed FastAPI container hosting with auto-TLS and observability",
            amount_usd=int(tier_cfg["app_hosting_monthly_usd"]),
        )
    )
    tech_items.append(
        PricingLineItem(
            category="Database & RAG",
            item=f"PostgreSQL + pgvector ({tier_name.title()} Tier)",
            detail="Durable conversation state, audit logs, and vector retrieval store",
            amount_usd=int(tier_cfg["postgres_pgvector_monthly_usd"]),
        )
    )

    # 3. Twilio SMS / Messaging components
    if "twilio_sms" in components:
        tw_cfg = cfg["twilio"]
        seg_cost = round(
            monthly_volume
            * int(tw_cfg["segments_per_conversation_turn"])
            * float(tw_cfg["sms_segment_usd"])
        )
        tw_fixed = int(tw_cfg["phone_number_monthly_usd"]) + int(tw_cfg["a2p_10dlc_monthly_usd"])
        tech_items.append(
            PricingLineItem(
                category="Messaging",
                item="Twilio SMS / WhatsApp + Number & A2P Fees",
                detail=f"{monthly_volume:,} turns/mo + dedicated phone number & carrier registration",
                amount_usd=seg_cost + tw_fixed,
            )
        )

    # 4. Third-party APIs (OCR, TTS, webhook automation)
    tp_cfg = cfg["third_party_apis"]
    if "ocr_api" in components:
        ocr_cost = max(10, round((monthly_volume / 1000.0) * float(tp_cfg["ocr_per_1k_pages_usd"])))
        tech_items.append(
            PricingLineItem(
                category="Document AI",
                item="OCR & Document Parsing API",
                detail=f"Estimated {monthly_volume:,} pages/docs per month",
                amount_usd=ocr_cost,
            )
        )
    if "tts_voice" in components:
        tts_cost = max(25, round((monthly_volume / 1000.0) * float(tp_cfg["tts_per_1k_mins_usd"])))
        tech_items.append(
            PricingLineItem(
                category="Voice AI",
                item="Text-to-Speech & Voice Pipeline",
                detail=f"Estimated {monthly_volume:,} voice minutes/requests per month",
                amount_usd=tts_cost,
            )
        )
    if "webhook_integrations" in components and normalized_sizing.integrations_count > 0:
        tech_items.append(
            PricingLineItem(
                category="Integrations",
                item="Webhook & Connector Runtime",
                detail=f"Runtime & monitoring for {normalized_sizing.integrations_count} connected system(s)",
                amount_usd=int(tp_cfg["webhook_automation_monthly_usd"]),
            )
        )

    monthly_tech_est = sum(item.amount_usd for item in tech_items)
    variance = float(cfg.get("range_variance_pct", 0.15))
    monthly_tech_low = max(1, round(monthly_tech_est * (1.0 - variance)))
    monthly_tech_high = round(monthly_tech_est * (1.0 + variance))

    # 5. Angad AI Services Fee Breakdown (One-Time Build + Optional Monthly Retainer)
    fee_cfg = cfg["service_fees"]
    service_items: list[PricingLineItem] = []

    base_arch = int(fee_cfg["base_architecture_usd"][client_type])
    service_items.append(
        PricingLineItem(
            category="Architecture",
            item=f"Base AI Architecture & Enablement ({client_type.title()})",
            detail="Discovery, security/PII guardrails, evaluation harness, and production deploy",
            amount_usd=base_arch,
        )
    )

    per_uc_fees = fee_cfg["per_use_case_build_usd"]
    for uc in selected_use_cases:
        uc_cost = int(per_uc_fees[uc.complexity])
        service_items.append(
            PricingLineItem(
                category="Use-Case Build",
                item=uc.name,
                detail=f"Complexity tier: {uc.complexity}",
                amount_usd=uc_cost,
            )
        )

    if normalized_sizing.integrations_count > 0:
        per_sys = int(fee_cfg["integration_addon_per_system_usd"])
        integ_total = normalized_sizing.integrations_count * per_sys
        service_items.append(
            PricingLineItem(
                category="Integrations",
                item="External System Connectors",
                detail=f"{normalized_sizing.integrations_count} system(s) x ${per_sys:,}",
                amount_usd=integ_total,
            )
        )

    compliance_table = fee_cfg["compliance_addons_usd"]
    effective_flags = set(normalized_sizing.compliance_flags)
    if normalized_sizing.hosting_mode == "private_llm":
        effective_flags.add("private_llm")

    flag_labels = {
        "canada_residency": "Canadian Data Residency Hardening",
        "pii_soc2": "PII Redaction & SOC2 Audit Logging",
        "private_llm": "Private LLM / VPC Deployment Setup",
    }
    for flag in sorted(effective_flags):
        addon = int(compliance_table.get(flag, 0))
        if addon > 0:
            service_items.append(
                PricingLineItem(
                    category="Compliance & Security",
                    item=flag_labels.get(flag, flag),
                    detail=f"Compliance add-on ({flag})",
                    amount_usd=addon,
                )
            )

    onetime_build = sum(item.amount_usd for item in service_items)
    monthly_retainer = int(fee_cfg["monthly_retainer_usd"][client_type])

    return QuoteCalculation(
        currency=currency,
        client_type=client_type,
        selected_use_cases=selected_use_cases,
        additional_use_cases=additional_use_cases,
        sizing_params=normalized_sizing,
        tech_stack_breakdown=tech_items,
        service_fee_breakdown=service_items,
        monthly_tech_low_usd=monthly_tech_low,
        monthly_tech_high_usd=monthly_tech_high,
        monthly_tech_est_usd=monthly_tech_est,
        onetime_build_usd=onetime_build,
        monthly_retainer_usd=monthly_retainer,
    )


# ---------------------------------------------------------------------------------------------
# Proposal pricing (Phase 2): every dollar comes from the YAML tables, never from the AI.
# ---------------------------------------------------------------------------------------------

_FLAG_LABELS = {
    "canada_residency": "Canadian Data Residency Hardening",
    "pii_soc2": "PII Redaction & SOC2 Audit Logging",
    "private_llm": "Private LLM / VPC Deployment Setup",
}


def _proposal_settings() -> dict[str, Any]:
    return dict(load_pricing_config().get("proposal") or {})


def proposal_client_type(team_size: int | None) -> ClientType:
    limit = int(_proposal_settings().get("individual_max_team_size", 10))
    return "organization" if (team_size or 1) > limit else "individual"


def _integration_phases(draft: ProposalDraft) -> dict[str, int]:
    """Each distinct client system, mapped to the earliest phase that needs it."""
    phases: dict[str, int] = {}
    names: dict[str, str] = {}
    for uc in draft.use_cases:
        for system in uc.integrations:
            key = " ".join(system.lower().split())
            if not key:
                continue
            names.setdefault(key, system.strip())
            phases[key] = min(phases.get(key, uc.phase), uc.phase)
    return {names[k]: v for k, v in phases.items()}


def calculate_proposal_pricing(draft: ProposalDraft, intake: IntakeRecord) -> ProposalPricing:
    """Price a checked proposal draft: build fees split by phase, monthly running costs, retainer."""
    cfg = load_pricing_config()
    fees = cfg["service_fees"]
    settings = _proposal_settings()
    client_type = proposal_client_type(intake.team_size)

    items: list[ProposalLineItem] = [
        ProposalLineItem(
            category="Architecture",
            item=f"Base AI Architecture & Enablement ({client_type.title()})",
            detail="Discovery, security/PII guardrails, evaluation harness, and production deploy",
            amount_usd=int(fees["base_architecture_usd"][client_type]),
            phase=1,
        )
    ]
    for uc in draft.use_cases:
        items.append(
            ProposalLineItem(
                category="Use-Case Build",
                item=f"{uc.ref}: {uc.name}",
                detail=f"Complexity tier: {uc.complexity}",
                amount_usd=int(fees["per_use_case_build_usd"][uc.complexity]),
                phase=uc.phase,
            )
        )

    per_system = int(fees["integration_addon_per_system_usd"])
    systems = _integration_phases(draft)
    for phase in (1, 2):
        names = sorted(name for name, p in systems.items() if p == phase)
        if names:
            items.append(
                ProposalLineItem(
                    category="Integrations",
                    item="External System Connectors",
                    detail=f"{', '.join(names)} ({len(names)} x ${per_system:,})",
                    amount_usd=len(names) * per_system,
                    phase=phase,
                )
            )

    flags = set(draft.sizing.compliance_flags)
    if draft.sizing.hosting_mode == "private_llm":
        flags.add("private_llm")
    for flag in sorted(flags):
        amount = int(fees["compliance_addons_usd"].get(flag, 0))
        if amount > 0:
            items.append(
                ProposalLineItem(
                    category="Compliance & Security",
                    item=_FLAG_LABELS.get(flag, flag),
                    detail=f"Compliance add-on ({flag})",
                    amount_usd=amount,
                    phase=1,
                )
            )

    discovery_fee = int(settings.get("discovery_item_usd", 750))
    for item in draft.discovery_items:
        label = f" (for {item.request_id})" if item.request_id else ""
        items.append(
            ProposalLineItem(
                category="Discovery",
                item=f"Discovery: {item.title}",
                detail=f"Fixed-fee scoping and prototype{label}",
                amount_usd=discovery_fee,
                phase=1,
            )
        )

    phase1 = sum(i.amount_usd for i in items if i.phase == 1)
    later = sum(i.amount_usd for i in items if i.phase == 2)
    total = phase1 + later

    # Monthly running costs reuse the original tech-stack formulas.
    sizing = SizingParameters(
        monthly_volume=min(max(100, int(draft.sizing.monthly_volume or 0)), 5_000_000),
        integrations_count=min(len(systems), 30),
        hosting_mode=draft.sizing.hosting_mode,
        compliance_flags=sorted(draft.sizing.compliance_flags),
    )
    records = [
        UseCaseRecord(id=uc.ref, name=uc.name, summary=uc.how_it_works, complexity=uc.complexity, components=uc.components)
        for uc in draft.use_cases
    ]
    monthly = calculate_quote(
        client_type=client_type, selected_use_cases=records, additional_use_cases=[], sizing_params=sizing
    )

    notes: list[str] = []
    low, high = (settings.get("build_price_bounds_usd") or [0, 10**9])[:2]
    if not int(low) <= total <= int(high):
        notes.append("This is an early estimate. The final price is confirmed when the Phase 1 scope is locked.")
    if draft.discovery_items:
        notes.append(
            f"Discovery items are fixed at ${discovery_fee:,} each and turn an open question into a scoped, tested plan."
        )

    return ProposalPricing(
        currency=str(cfg.get("currency", "USD")),
        client_type=client_type,
        build_items=items,
        phase1_build_usd=phase1,
        later_phases_build_usd=later,
        total_build_usd=total,
        monthly_items=monthly.tech_stack_breakdown,
        monthly_low_usd=monthly.monthly_tech_low_usd,
        monthly_high_usd=monthly.monthly_tech_high_usd,
        monthly_retainer_usd=int(fees["monthly_retainer_usd"][client_type]),
        notes=notes,
    )
