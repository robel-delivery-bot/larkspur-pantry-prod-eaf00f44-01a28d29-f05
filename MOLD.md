# Product Mold: Larkspur Pantry (prod-eaf00f44)
- **Version:** `1.1.0`
- **Run ID:** `01a28d29-f059-775a-86a8-fd1bf6ff6946`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-change-1.jsonl`

## Goal
Implement updated refund approval and packing cutoff policies for Larkspur Pantry

## Escalation Rules (Human Handoff)
- **refund_requires_approval**: refund_reason == 'missing_item' AND refund_amount_cents > 2000 AND approval_status != 'approved_by_Aoife' (Source: `request_text` — Escalate refunds over €20 missing items until Aoife approves as per new policy)

## Rules
- **refund_approval_threshold — Refunds for missing items over €20 require Aoife's approval in #accounts**: refund_reason == 'missing_item' AND refund_amount_cents > 2000 -> Require approval from Aoife in #accounts channel before processing refund
  - Numbers: `{"approval_threshold_cents": 2000}` | Source: `request_text`
  - Reason: Explicitly stated in client request to change approval threshold from €300 to €20 for missing items refunds
- **refund_approval_threshold_below_20 — Refunds for missing items €20 or below do not require approval**: refund_reason == 'missing_item' AND refund_amount_cents <= 2000 -> Process refund without approval
  - Numbers: `{"approval_threshold_cents": 2000}` | Source: `request_text`
  - Reason: Implied by new approval threshold change in request_text
- **refund_approval_threshold_previous — Previous approval threshold for refunds below €300 did not require approval** `[DEFAULT]`: refund_reason == 'missing_item' AND refund_amount_cents <= 30000 -> No approval required
  - Numbers: `{"previous_approval_threshold_cents": 30000}` | Source: `request_text`
  - Reason: Previous threshold mentioned but no explicit rule needed; preserved for context
- **spoiled_items_refund_method — Spoiled items with photo are refunded to card instead of credited**: refund_reason == 'spoiled_item' AND photo_provided == true -> Issue refund to payment card instead of store credit
  - Numbers: `{}` | Source: `request_text`
  - Reason: Explicitly stated in client request
- **packing_cutoff_change — Thursday packing cutoff moves to Tuesday 12:00**: packing_day == 'Thursday' -> Set packing cutoff to Tuesday 12:00
  - Numbers: `{"cutoff_hour": 12, "cutoff_day": 2}` | Source: `request_text`
  - Reason: Explicitly stated in client request

## Approval Gates
- Channel `#accounts`, threshold `2000` cents (`>`) — Source: `request_text`

## Handled Event Kinds
- `refund_requested`: Evaluate refund amount and reason; trigger approval gate if conditions met (Source: `request_text`)
- `packing_cutoff_update`: Update packing cutoff times according to new schedule (Source: `request_text`)
- `approval_response`: Record approval or rejection from Aoife in #accounts channel (Source: `request_text`)
