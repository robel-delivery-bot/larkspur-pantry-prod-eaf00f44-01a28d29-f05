# Product Mold: Larkspur Pantry (prod-eaf00f44)
- **Version:** `1.0.0`
- **Run ID:** `01a28d29-f059-775a-86a8-fd1bf6ff6946`
- **Source Conversation Log:** `C:\Users\Robel\Downloads\Tenx\week2\delivery-harness\conversations\larkspur-order-1.jsonl`

## Goal
Build an end-to-end ticket handling system for Larkspur Pantry that manages customer requests for skipping, pausing, canceling subscriptions, changing addresses, swapping meals, and handling complaints about missing or spoiled items, while keeping kitchen operations and accounts accurate.

## Escalation Rules (Human Handoff)
- **unresolved_ticket_48h** `[DEFAULT]`: Helpdesk ticket status is not 'resolved' after 48 hours (Source: `request_text` — No explicit escalation timing provided; default to escalate unresolved tickets after 48 hours.)
- **payment_issue_detected** `[DEFAULT]`: Payments_refund or payments_issue_credit fails or is disputed (Source: `request_text` — No explicit escalation policy for payment failures; default to escalate on payment processing errors.)

## Rules
- **skip_subscription — Handle customer requests to skip a subscription delivery** `[DEFAULT]`: Ticket type is 'skip' and subscription is active -> Invoke subscription_skip tool to skip the next delivery; update helpdesk ticket status to 'resolved'; notify kitchen of change
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit skip timing or limits provided; default to allowing skip requests to be processed immediately.
- **pause_subscription — Handle customer requests to pause a subscription** `[DEFAULT]`: Ticket type is 'pause' and subscription is active -> Invoke subscription_pause tool to pause subscription; update helpdesk ticket status to 'resolved'; notify kitchen and accounts
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit pause duration or conditions provided; default to processing pause requests as received.
- **cancel_subscription — Handle customer requests to cancel a subscription** `[DEFAULT]`: Ticket type is 'cancel' and subscription is active -> Invoke subscription_cancel tool to cancel subscription; update helpdesk ticket status to 'resolved'; notify kitchen and accounts
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit cancellation policy or notice period provided; default to immediate cancellation processing.
- **change_address — Handle customer requests to change delivery address** `[DEFAULT]`: Ticket type is 'change address' and subscription is active -> Invoke orders_update_address tool with new address; update helpdesk ticket status to 'resolved'; notify kitchen
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit address change cutoff time provided; default to processing address changes immediately.
- **swap_meals — Handle customer requests to swap meals in upcoming delivery** `[DEFAULT]`: Ticket type is 'swap' and subscription is active -> Invoke subscription_swap tool to swap meals; update helpdesk ticket status to 'resolved'; notify kitchen
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit swap deadlines or limits provided; default to processing swaps as requested.
- **complaint_missing_or_spoiled_items — Handle complaints about missing or spoiled items** `[DEFAULT]`: Ticket type is 'complaint' and complaint category is 'missing' or 'spoiled' -> Verify order and payment details; invoke payments_issue_credit or payments_refund as appropriate; update helpdesk ticket status to 'resolved'; notify kitchen and accounts
  - Numbers: `{}` | Source: `request_text`
  - Reason: No explicit compensation thresholds or policies provided; default to issuing credit or refund after verification.

## Approval Gates
- Channel `teamchat_request_approval`, threshold `5000` cents (`>=`) — Source: `request_text`

## Handled Event Kinds
- `helpdesk_ticket_created`: Trigger ticket processing workflow based on ticket type (Source: `request_text`)
- `helpdesk_ticket_updated`: Update ticket status and notify relevant teams (Source: `request_text`)
- `timer_48h_unresolved_check`: Check for unresolved tickets older than 48 hours and escalate (Source: `request_text`)
- `payment_refund_failed`: Trigger escalation on payment refund failure (Source: `request_text`)
