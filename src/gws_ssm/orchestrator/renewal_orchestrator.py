"""Renewal Orchestrator (component #1).

Runs each renewal case from the Vector case to close.
Holds state in Firestore, calls each component in sequence,
and routes to human checkpoints at the right moments.

Stage flow:
  INTAKE → RESEARCH → PRICING → OPPORTUNITY → QUOTE → APPROVAL → AGREEMENT → CLOSE → DONE

Human checkpoints (analyst must act before the orchestrator continues):
  - RESEARCH  : confirm doubtful document fields
  - PRICING   : confirm baseline with sales; submit Skyvine request
  - OPPORTUNITY: choose entity/contact when Entity Resolver is not auto_resolved
  - QUOTE     : review and submit quote in Vector
  - AGREEMENT : review and confirm agreement draft
  - CLOSE     : close Vector case
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from gws_ssm.agents.approval_drafter import ApprovalDrafterAgent
from gws_ssm.agents.document_intake import DocumentIntakeAgent
from gws_ssm.agents.entity_resolver import EntityResolverAgent
from gws_ssm.agents.reconciliation import ReconciliationAgent
from gws_ssm.agents.sales_comms import SalesCommsDrafterAgent
from gws_ssm.connectors.workspace import WorkspaceConnector
from gws_ssm.effects import once
from gws_ssm.infra.bigquery import AuditLogger
from gws_ssm.infra.firestore import StateStore
from gws_ssm.models.case import Channel
from gws_ssm.models.checkpoint import CheckpointType
from gws_ssm.models.quote import RenewalQuote
from gws_ssm.models.renewal_state import CaseConflictError, RenewalStage, RenewalState, effect_key
from gws_ssm.services.agreement_drafter import AgreementDrafter
from gws_ssm.services.approval_tracker import ApprovalTracker
from gws_ssm.services.booking_monitor import BookingMonitor
from gws_ssm.services.contract_fetcher import ContractFetcher
from gws_ssm.services.quote_builder import QuoteBuilder
from gws_ssm.services.quote_validator import QuoteValidator
from gws_ssm.services.skyvine_filler import SkyvineRequestFiller
from gws_ssm.services.stage_automator import StageAutomator

logger = logging.getLogger(__name__)

_MAX_ATTEMPTS = 3
_MAX_STEPS = 8
_TERMINAL = (RenewalStage.DONE, RenewalStage.ERROR)


def _quote_rounds(state: RenewalState) -> int:
    """How many times the quote was sent back: a quote built after that is a new one, even for the same pricing."""
    return sum(
        1 for c in state.checkpoints
        if c.type == CheckpointType.QUOTE_REVIEW and (c.decision or {}).get("action") == "send_back"
    )


def _digest(value: Any) -> str:
    """Short fingerprint of some inputs, so a call made for different inputs is a different effect."""
    return hashlib.sha1(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:12]


class RenewalOrchestrator:
    """Coordinates all 16 components for one renewal case."""

    def __init__(self) -> None:
        self._store = StateStore()
        self._audit = AuditLogger()
        self._workspace = WorkspaceConnector()

        # Agents
        self._doc_intake = DocumentIntakeAgent()
        self._reconciliation = ReconciliationAgent()
        self._entity_resolver = EntityResolverAgent()
        self._approval_drafter = ApprovalDrafterAgent()
        self._sales_comms = SalesCommsDrafterAgent()

        # Deterministic/hybrid services
        self._contract_fetcher = ContractFetcher()
        self._stage_automator = StageAutomator()
        self._skyvine_filler = SkyvineRequestFiller()
        self._quote_builder = QuoteBuilder()
        self._quote_validator = QuoteValidator()
        self._approval_tracker = ApprovalTracker()
        self._agreement_drafter = AgreementDrafter()
        self._booking_monitor = BookingMonitor()

    async def run_to_wait(self, case_id: str, max_steps: int = _MAX_STEPS) -> None:
        """Keep advancing the case until it is waiting on a person or on an outside system.

        ``run`` does one stage. After an analyst answers a checkpoint the case would otherwise sit
        idle until something called it again, so decisions and new cases use this instead. Each stage
        returns without changing the case while it is waiting on an open checkpoint or on an outside
        system, so it stops as soon as the stage does not change, or the case is finished;
        ``max_steps`` bounds it.
        """
        for _ in range(max_steps):
            before = await self._store.load(case_id)
            if before is None or before.stage in _TERMINAL:
                return
            await self.run(case_id)
            after = await self._store.load(case_id)
            if after is None or after.stage in _TERMINAL or after.stage == before.stage:
                return

    async def run(self, case_id: str) -> None:
        """Advance the case. If an analyst saves it mid-run, the save is refused (never overwritten)
        and the run starts again from what the analyst saved."""
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            state = await self._store.load(case_id)
            if state is None:
                logger.error("No state found for case %s", case_id)
                return
            try:
                await self._run_once(state)
                return
            except CaseConflictError as exc:
                logger.warning("Case %s changed during run (attempt %d/%d): %s", case_id, attempt, _MAX_ATTEMPTS, exc)
        logger.error("Case %s kept changing under the orchestrator; giving up until the next trigger", case_id)

    async def _run_once(self, state: RenewalState) -> None:
        case_id = state.case_id
        logger.info("Orchestrator: processing case %s at stage %s", case_id, state.stage)

        try:
            if state.stage == RenewalStage.INTAKE:
                await self._stage_intake(state)
            elif state.stage == RenewalStage.RESEARCH:
                await self._stage_research(state)
            elif state.stage == RenewalStage.PRICING:
                await self._stage_pricing(state)
            elif state.stage == RenewalStage.OPPORTUNITY:
                await self._stage_opportunity(state)
            elif state.stage == RenewalStage.QUOTE:
                await self._stage_quote(state)
            elif state.stage == RenewalStage.APPROVAL:
                await self._stage_approval(state)
            elif state.stage == RenewalStage.AGREEMENT:
                await self._stage_agreement(state)
            elif state.stage == RenewalStage.CLOSE:
                await self._stage_close(state)
            else:
                logger.info("Case %s is in terminal stage %s", case_id, state.stage)
        except CaseConflictError:
            raise  # not a failure of the case: run() reloads and tries again
        except Exception as exc:
            logger.exception("Orchestrator error for case %s: %s", case_id, exc)
            state.stage = RenewalStage.ERROR
            state.add_audit("orchestrator", "error", details={"error": str(exc)})
            await self._store.save(state)

    # ── Intake ────────────────────────────────────────────────────────────────

    async def _stage_intake(self, state: RenewalState) -> None:
        case = state.case
        if case.chat_space_id:
            await self._notify(state, "received")

        # Process any documents already attached to the case
        for doc_meta in case.documents:
            if not doc_meta.extracted_fields:
                logger.info("Case %s: document %s pending OCR", state.case_id, doc_meta.doc_id)
                state.add_checkpoint(
                    CheckpointType.FIELD_REVIEW,
                    f"Review document: {doc_meta.doc_id}",
                    key=doc_meta.doc_id,
                )

        state.stage = RenewalStage.RESEARCH
        state.add_audit("orchestrator", "stage_intake_complete")
        await self._store.save(state)

    # ── Research ──────────────────────────────────────────────────────────────

    async def _stage_research(self, state: RenewalState) -> None:
        raw = await self._contract_fetcher.fetch(state.case_id, state.case.domain)
        baseline = await self._reconciliation.reconcile(
            case_id=state.case_id,
            admin_data=raw["google_admin"],
            oreo_data=raw["oreo"],
            orders_data=raw["cloud_orders_reporting"],
        )
        state.prior_contract = baseline
        state.case.prior_contract = baseline

        if baseline.source_conflicts:
            state.add_checkpoint(
                CheckpointType.BASELINE_CONFLICTS,
                f"Confirm baseline conflicts ({len(baseline.source_conflicts)}): "
                + "; ".join(baseline.source_conflicts[:3]),
                payload={"conflicts": list(baseline.source_conflicts)},
            )

        state.stage = RenewalStage.PRICING
        state.add_audit("orchestrator", "baseline_built", details={"conflicts": baseline.source_conflicts})
        await self._store.save(state)

    # ── Pricing ───────────────────────────────────────────────────────────────

    async def _stage_pricing(self, state: RenewalState) -> None:
        # Phase 1: analyst confirms pricing with sales. Orchestrator waits.
        # Once that checkpoint is resolved the case moves on to the opportunity stage, but nothing
        # is built on a baseline whose source conflicts the analyst hasn't confirmed yet.
        if state.has_resolved(CheckpointType.PRICING_CONFIRM):
            if state.open_checkpoints(CheckpointType.BASELINE_CONFLICTS):
                return
            state.stage = RenewalStage.OPPORTUNITY
            state.add_audit("orchestrator", "pricing_confirmed")
            await self._store.save(state)
            await self._stage_opportunity(state)
            return

        if not state.open_checkpoints(CheckpointType.PRICING_CONFIRM):
            state.add_checkpoint(
                CheckpointType.PRICING_CONFIRM,
                "Confirm year-by-year pricing with sales specialist "
                f"for domain {state.case.domain}",
                payload={"domain": state.case.domain},
            )
            await self._notify(state, "pricing_pending")
        await self._store.save(state)

    # ── Opportunity ───────────────────────────────────────────────────────────

    async def _stage_opportunity(self, state: RenewalState) -> None:
        # An analyst's earlier choice (saved by the entity-choice checkpoint) wins over the agent.
        entity = state.case.metadata.get("entity_resolution")
        if not entity:
            if state.open_checkpoints(CheckpointType.ENTITY_CHOICE):
                return  # still waiting for the analyst; don't call the agent again

            entity = await self._entity_resolver.resolve(
                case_id=state.case_id,
                domain=state.case.domain,
                customer_name=state.case.customer_name,
            )

            if not entity.get("auto_resolved"):
                question = entity.get("analyst_question") or "Choose the legal entity and primary contact."
                state.add_checkpoint(
                    CheckpointType.ENTITY_CHOICE,
                    question,
                    payload={
                        "question": question,
                        "reasoning": entity.get("reasoning", ""),
                        "candidates": [c for c in entity.get("candidates") or [] if isinstance(c, dict)],
                        "proposal": {
                            k: entity[k]
                            for k in ("legal_entity_id", "legal_entity_name", "contact_id",
                                      "contact_name", "billing_account_id", "ppid")
                            if entity.get(k)
                        },
                    },
                )
                await self._store.save(state)
                return  # wait for analyst choice

            # Persist the resolution: the quote builder reads it from case metadata.
            state.case.metadata["entity_resolution"] = entity

        opp_id, _ = await once(
            self._store, state, effect_key("create_opportunity"),
            lambda: self._stage_automator.create_opportunity(state, entity),
        )
        state.case.opportunity_id = opp_id
        state.stage = RenewalStage.QUOTE
        state.add_audit("orchestrator", "opportunity_created", source_ref=opp_id)
        await self._store.save(state)

    # ── Quote ─────────────────────────────────────────────────────────────────

    async def _stage_quote(self, state: RenewalState) -> None:
        if state.open_checkpoints(CheckpointType.QUOTE_REVIEW):
            # Already built and waiting for the analyst. Re-running would refill the Skyvine
            # request and, outside shadow mode, create another quote in Vector.
            return

        approved_skus: list[dict[str, Any]] = state.case.metadata.get("approved_skus", [])
        if not approved_skus:
            state.add_checkpoint(CheckpointType.SKYVINE_PRICING, "Provide Skyvine-approved SKU pricing.")
            await self._store.save(state)
            return

        list_prices: dict[str, float] = state.case.metadata.get("list_prices", {})

        # Fill Skyvine request
        skyvine_result, _ = await once(
            self._store, state, effect_key("skyvine_fill", _digest([approved_skus, list_prices])),
            lambda: self._skyvine_filler.fill(state=state, approved_skus=approved_skus, list_prices=list_prices),
        )
        state.skyvine_request_text = skyvine_result.get("text") or str(skyvine_result.get("payload"))
        if skyvine_result.get("request_id"):
            state.case.skyvine_request_id = skyvine_result["request_id"]

        # Draft approval texts
        quote_placeholder, _ = await once(
            self._store, state,
            effect_key("build_quote", state.case.opportunity_id, _digest(approved_skus), _quote_rounds(state)),
            lambda: self._quote_builder.build(
                case_id=state.case_id,
                opportunity_id=state.case.opportunity_id or "",
                domain=state.case.domain,
                baseline=state.prior_contract,
                entity_resolution=state.case.metadata.get("entity_resolution", {}),
                approved_skus=approved_skus,
                shadow_mode=state.shadow_mode,
            ),
            encode=lambda q: q.model_dump(mode="json"),
            decode=RenewalQuote.model_validate,
        )
        state.quote = quote_placeholder
        if quote_placeholder.quote_id:
            state.case.quote_id = quote_placeholder.quote_id  # later stages look it up here

        validation = await self._quote_validator.validate(
            case_id=state.case_id,
            quote=quote_placeholder,
            approved_skus=approved_skus,
        )

        issues = (
            [
                {"code": i["code"], "message": i["message"], "route": i.get("route", "")}
                for i in validation.issues
            ]
            if not validation.passed
            else []
        )

        case_summary = {
            "domain": state.case.domain,
            "channel": state.case.channel.value,
            "skus": approved_skus,
        }
        approval_text = await self._approval_drafter.draft_approval_reason(
            case_id=state.case_id,
            case_summary=case_summary,
            quote=quote_placeholder,
        )
        state.approval_reason_text = approval_text

        # Analyst must review before submit; mark pending
        state.add_checkpoint(
            CheckpointType.QUOTE_REVIEW,
            "Review and submit the quote in Vector."
            + (f" ({len(issues)} validation issue{'s' if len(issues) != 1 else ''})" if issues else ""),
            payload={
                "issues": issues,
                "explanation": (validation.explanations or {}).get("combined", ""),
                "approval_reason": approval_text,
            },
        )
        await self._notify(state, "quote_pending")
        await self._store.save(state)

    # ── Approval ──────────────────────────────────────────────────────────────

    async def _stage_approval(self, state: RenewalState) -> None:
        if state.shadow_mode:
            # Nothing was submitted, so there is nothing in Vector or Skyvine to wait for. The analyst's
            # approval of the quote review stands in for it; without this a shadow case stops here.
            state.stage = RenewalStage.AGREEMENT
            state.add_audit("orchestrator", "approval_simulated")
            await self._store.save(state)
            await self._stage_agreement(state)
            return

        approval_status = await self._approval_tracker.check(state)

        if approval_status.get("approved"):
            await self._approval_tracker.alert_on_approval(state)
            state.stage = RenewalStage.AGREEMENT
            state.add_audit("orchestrator", "approval_received")
        elif approval_status.get("needs_nudge"):
            logger.info("Case %s: nudging approvers", state.case_id)
            state.add_audit("orchestrator", "approvers_nudged")

        await self._store.save(state)

    # ── Agreement ─────────────────────────────────────────────────────────────

    async def _stage_agreement(self, state: RenewalState) -> None:
        if state.open_checkpoints(CheckpointType.AGREEMENT_REVIEW):
            return  # waiting for the analyst (e.g. for the parties); don't draft again

        # In shadow mode no quote exists in Vector, so there is no quote_id; the drafter's shadow
        # path doesn't call Vector.
        if not state.quote or (not state.case.quote_id and not state.shadow_mode):
            await self._store.save(state)
            return

        meta = state.case.metadata
        bill_to, ship_to = meta.get("bill_to") or {}, meta.get("ship_to") or {}
        signer_id = meta.get("signer_id") or ""
        custom = bill_to.get("custom_terms") or ship_to.get("custom_terms")
        if state.case.channel != Channel.RESELLER and not custom and not (bill_to and ship_to and signer_id):
            # The agreement is created in Vector from these; never create it with empty parties.
            state.add_checkpoint(
                CheckpointType.AGREEMENT_REVIEW,
                "Confirm who the agreement is with (bill-to, ship-to and signer).",
                key="parties_needed",
            )
            await self._store.save(state)
            return

        # A new draft after the analyst sent one back is a new effect: count the reviews already done.
        reviews_done = sum(1 for c in state.checkpoints if c.type == CheckpointType.AGREEMENT_REVIEW and not c.is_open)
        result, _ = await once(
            self._store, state, effect_key("draft_agreement", state.case.quote_id, reviews_done),
            lambda: self._agreement_drafter.draft(
                case_id=state.case_id,
                quote_id=state.case.quote_id or "",
                domain=state.case.domain,
                channel=state.case.channel,
                bill_to=bill_to,
                ship_to=ship_to,
                signer_id=signer_id,
                term_months=state.quote.term_months,
                shadow_mode=state.shadow_mode,
            ),
        )

        if result.get("status") == "drafted":
            state.agreement_draft_id = result.get("agreement_id")
            state.add_checkpoint(
                CheckpointType.AGREEMENT_REVIEW,
                "Review and confirm the legal agreement draft with the customer.",
                key="drafted",
                payload={
                    "agreement_id": result.get("agreement_id"),
                    "cover_note": result.get("cover_note", ""),
                    "terms": result.get("terms", {}),
                },
            )
        elif result.get("status") == "escalated_to_dpo":
            state.add_checkpoint(
                CheckpointType.AGREEMENT_REVIEW,
                "Custom contract terms — escalated to DPO/DSS for clause options.",
                key="custom_terms",
            )
        elif result.get("status") == "partner_notified":
            state.add_checkpoint(
                CheckpointType.AGREEMENT_REVIEW, "Reseller deal — partner has been notified.", key="partner_notified"
            )

        state.stage = RenewalStage.CLOSE
        await self._store.save(state)

    # ── Close ─────────────────────────────────────────────────────────────────

    async def _stage_close(self, state: RenewalState) -> None:
        if state.open_checkpoints(CheckpointType.CLOSE_OUT):
            return  # provisioned; waiting for the analyst to post the update and close the Vector case

        if state.shadow_mode:
            await self._stage_close_shadow(state)
            return

        if state.case.quote_id and state.booking_order_id is None:
            monitor_result = await self._booking_monitor.check_booking(
                case_id=state.case_id,
                quote_id=state.case.quote_id,
            )
            if monitor_result.get("provisioning_ok"):
                state.provisioning_ok = True
                state.booking_order_id = monitor_result.get("order_id")
                await self._notify(state, "provisioned")

                close_msg = await self._sales_comms.draft_milestone_update(
                    case_id=state.case_id,
                    milestone="close_out",
                    context={
                        "domain": state.case.domain,
                        "opportunity_id": state.case.opportunity_id,
                        "quote_id": state.case.quote_id,
                    },
                )
                logger.info("Close-out draft for analyst: %s", close_msg)
                state.add_checkpoint(
                    CheckpointType.CLOSE_OUT,
                    "Post close-out update and close the Vector case.",
                    payload={"draft_message": close_msg},
                )
                state.add_audit("orchestrator", "provisioning_confirmed", order_id=state.booking_order_id)
                # The case is not done yet: it stays in CLOSE (and in the review queue) until the
                # analyst finishes; resolving the close-out checkpoint marks it DONE / CLOSED.

        await self._store.save(state)

    async def _stage_close_shadow(self, state: RenewalState) -> None:
        """Shadow mode has no booking or provisioning to observe, so go straight to the close-out task.

        The analyst still walks the close-out screen (it never posts to Chat in shadow mode); the
        checkpoint is marked ``simulated`` and provisioning is not claimed.
        """
        if state.open_checkpoints(CheckpointType.AGREEMENT_REVIEW):
            await self._store.save(state)
            return  # nothing is "booked" until the agreement has been confirmed
        if not state.has_resolved(CheckpointType.CLOSE_OUT):
            close_msg = await self._sales_comms.draft_milestone_update(
                case_id=state.case_id,
                milestone="close_out",
                context={"domain": state.case.domain, "opportunity_id": state.case.opportunity_id},
            )
            state.add_checkpoint(
                CheckpointType.CLOSE_OUT,
                "Shadow mode: review the close-out update and close the case.",
                payload={"draft_message": close_msg, "simulated": True},
            )
            state.add_audit("orchestrator", "close_out_simulated")
        await self._store.save(state)

    # ── Helpers ───────────────────────────────────────────────────────────────

    async def _notify(self, state: RenewalState, milestone: str) -> None:
        if not state.case.chat_space_id:
            return
        draft = await self._sales_comms.draft_milestone_update(
            case_id=state.case_id,
            milestone=milestone,
            context={"domain": state.case.domain},
        )
        if not state.shadow_mode:
            await once(
                self._store, state, effect_key("chat", milestone),
                lambda: self._workspace.send_chat_message(state.case.chat_space_id, draft),
            )
        else:
            logger.info("[SHADOW] Chat milestone '%s': %s", milestone, draft[:120])
