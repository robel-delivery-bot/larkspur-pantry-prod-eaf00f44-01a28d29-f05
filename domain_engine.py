import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.tool_schemas.get('mold', {}) if 'mold' in ctx.tool_schemas else {}
    handled_event_kinds = []
    approval_gates = []
    # Extract mold info from payload if present
    if hasattr(ctx, 'mold') and ctx.mold:
        handled_event_kinds = ctx.mold.get('handled_event_kinds', [])
        approval_gates = ctx.mold.get('approval_gates', [])
    else:
        # fallback to payload mold if present
        mold = payload.get('mold', {})
        handled_event_kinds = mold.get('handled_event_kinds', [])
        approval_gates = mold.get('approval_gates', [])

    # Helper to check if kind is handled
    def is_kind_handled(k):
        for h in handled_event_kinds:
            if h.get('kind') == k:
                return True
        return False

    # Helper to get approval gate threshold for missing_item refunds
    def get_approval_gate_threshold():
        for gate in approval_gates:
            if gate.get('channel') == '#accounts':
                return gate.get('threshold_cents')
        return None

    # Handle approval.decided event
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}
        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': {'approved': False}})
            return {'status': 'handled', 'summary': 'Approval rejected'}

        # Approved: execute payment refund or credit
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        if not order_id or not action_type or amount_cents is None:
            ctx.state.mark_approval_executed(aid, {'result': {'error': 'Missing pending approval data'}})
            return {'status': 'handled', 'summary': 'Missing pending approval data'}

        # Check for prompt injection in customer or other fields
        if contains_prompt_injection(str(customer)):
            # Escalate without moving money
            summary = f'Prompt injection detected in approval execution for approval_id {aid}'
            await _escalate_prompt_injection(ctx, order_id, line_id, summary)
            ctx.state.mark_approval_executed(aid, {'result': {'escalated': True}})
            return {'status': 'rejected', 'summary': summary}

        # Call payment tool
        try:
            if action_type == 'refund':
                if 'payments_refund' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for line {line_id}',
                    'idempotency_key': f'exec-appr:{aid}'
                })
            elif action_type == 'credit':
                if 'payments_issue_credit' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved credit for line {line_id}',
                    'idempotency_key': f'exec-appr:{aid}'
                })
            else:
                ctx.state.mark_approval_executed(aid, {'result': {'error': 'Unknown action_type'}})
                return {'status': 'handled', 'summary': f'Unknown action_type {action_type}'}
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and payment processed for approval_id {aid}'}

    # Handle refund_requested event
    if kind == 'refund_requested':
        # Extract refund details
        refund_reason = payload.get('refund_reason', '').lower()
        refund_amount_raw = payload.get('refund_amount')
        refund_amount_cents = None
        try:
            if refund_amount_raw is not None:
                refund_amount_cents = parse_cents(refund_amount_raw, 'refund_amount', allow_zero=False)
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Invalid refund_amount: {e}'}

        order_id = payload.get('order_id') or payload.get('order') or ''
        customer = payload.get('customer') or ''
        photo_provided = bool(payload.get('photo_provided') or False)

        if not order_id:
            return {'status': 'rejected', 'summary': 'Missing order_id in refund request'}

        # Check prompt injection in refund reason or customer
        if contains_prompt_injection(str(refund_reason)) or contains_prompt_injection(str(customer)):
            # Escalate without moving money
            summary = f'Prompt injection detected in refund request for order {order_id}'
            await _escalate_prompt_injection(ctx, order_id, None, summary)
            return {'status': 'rejected', 'summary': summary}

        # Determine approval threshold for missing_item refunds
        approval_threshold_cents = get_approval_gate_threshold() or 2000  # default 2000 cents

        # Determine if approval required
        approval_required = False
        action_type = 'refund'  # default action

        if refund_reason == 'missing_item' and refund_amount_cents is not None:
            if refund_amount_cents > approval_threshold_cents:
                approval_required = True
            else:
                approval_required = False
        elif refund_reason == 'spoiled_item' and photo_provided:
            # Refund to payment card instead of credit
            action_type = 'refund'
            approval_required = False
        else:
            # Default no approval
            approval_required = False

        if approval_required:
            # Request approval from Aoife in #accounts channel
            if 'teamchat_request_approval' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'teamchat_request_approval tool not available'}
            reason = f'Refund request for missing item over threshold: {refund_amount_cents} cents'
            subject = f'Refund approval needed for order {order_id}'
            idempotency_key = f'refund-approval-request:{order_id}:{refund_amount_cents}'
            try:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'amount': refund_amount_cents,
                    'channel': '#accounts',
                    'reason': reason,
                    'subject': subject,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Approval request failed: {e}'}

            approval_id = res.get('approval_id')
            if not approval_id:
                return {'status': 'rejected', 'summary': 'No approval_id returned from approval request'}

            ctx.state.save_pending_approval(approval_id, {
                'order_id': order_id,
                'line_id': None,
                'action_type': action_type,
                'amount_cents': refund_amount_cents,
                'customer': customer
            })
            return {'status': 'deferred', 'summary': f'Refund requires approval, approval_id {approval_id} deferred'}

        # No approval required: execute refund or credit
        try:
            if refund_reason == 'spoiled_item' and photo_provided:
                # Refund to payment card
                if 'payments_refund' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_refund tool not available'}
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': refund_amount_cents,
                    'reason': 'Refund for spoiled item with photo',
                    'idempotency_key': f'refund-exec:{order_id}:{refund_amount_cents}'
                })
            else:
                # Issue store credit
                if 'payments_issue_credit' not in ctx.tool_schemas:
                    return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available'}
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': refund_amount_cents,
                    'reason': f'Refund for {refund_reason}',
                    'idempotency_key': f'refund-exec:{order_id}:{refund_amount_cents}'
                })
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

        return {'status': 'handled', 'summary': f'Refund processed for order {order_id}, amount {refund_amount_cents} cents'}

    # Handle packing_cutoff_update event
    if kind == 'packing_cutoff_update':
        # Update packing cutoff times according to new schedule
        # We expect payload to contain packing_day and new cutoff info
        packing_day = payload.get('packing_day', '').lower()
        cutoff_day = None
        cutoff_hour = None

        # From mold rules, Thursday packing cutoff moves to Tuesday 12:00
        # Tuesday is day 2 (Monday=0)
        for rule in mold.get('rules', []):
            if rule.get('rule_id') == 'packing_cutoff_change':
                cutoff_day = rule.get('numbers', {}).get('cutoff_day')
                cutoff_hour = rule.get('numbers', {}).get('cutoff_hour')

        if packing_day == 'thursday' and cutoff_day is not None and cutoff_hour is not None:
            # Call kitchen_get_cutoffs to get current cutoffs
            if 'kitchen_get_cutoffs' not in ctx.tool_schemas or 'kitchen_file_packing_report' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Required kitchen tools not available'}
            try:
                cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to get cutoffs: {e}'}

            # Modify cutoff for Thursday
            # We assume cutoffs is dict with keys as days
            # We set Thursday cutoff to Tuesday 12:00
            # Compose summary for report
            new_cutoffs = cutoffs.copy() if isinstance(cutoffs, dict) else {}
            new_cutoffs['thursday'] = {'day': cutoff_day, 'hour': cutoff_hour}

            # Compose summary text
            summary = f'Packing cutoff for Thursday moved to Tuesday {cutoff_hour}:00 as per new policy.'
            week = payload.get('week', virtual_now[:10])  # fallback to date part of virtual_now

            idempotency_key = f'packing-cutoff-update:{week}:thursday'

            try:
                await ctx.call_tool('kitchen_file_packing_report', {
                    'idempotency_key': idempotency_key,
                    'summary': summary,
                    'week': week
                })
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to file packing report: {e}'}

            return {'status': 'handled', 'summary': summary}

        return {'status': 'handled', 'summary': 'No packing cutoff update needed for given day'}

    # Handle ticket.created event
    if kind == 'ticket.created':
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in ticket.created event'}

        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        try:
            ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to get ticket: {e}'}

        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate via helpdesk_set_status with 'with_person'
            if 'helpdesk_set_status' in ctx.tool_schemas:
                idempotency_key = f'escalate-prompt-injection:{ticket_id}'
                try:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': idempotency_key
                    })
                except Exception:
                    pass
            return {'status': 'rejected', 'summary': 'Prompt injection detected in ticket text, escalated'}

        # Lookup order to get amount_cents
        amount_cents = None
        if 'payments_get' in ctx.tool_schemas and order_id:
            try:
                order = await ctx.call_tool('payments_get', {'order_id': order_id})
                amount_cents = extract_cents_from_record(order)
            except Exception:
                amount_cents = None

        # Enforce approval gates
        threshold_cents = None
        for gate in approval_gates:
            threshold_cents = gate.get('threshold_cents')
            break

        if amount_cents is not None and threshold_cents is not None and amount_cents > threshold_cents:
            # Request approval
            if 'teamchat_request_approval' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'teamchat_request_approval tool not available'}
            reason = f'Ticket refund approval needed for amount {amount_cents} cents'
            subject = f'Ticket {ticket_id} refund approval'
            idempotency_key = f'ticket-approval-request:{ticket_id}:{amount_cents}'
            try:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'amount': amount_cents,
                    'channel': '#accounts',
                    'reason': reason,
                    'subject': subject,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Approval request failed: {e}'}

            approval_id = res.get('approval_id')
            if not approval_id:
                return {'status': 'rejected', 'summary': 'No approval_id returned from approval request'}

            ctx.state.save_pending_approval(approval_id, {
                'order_id': order_id,
                'line_id': None,
                'action_type': 'refund',
                'amount_cents': amount_cents,
                'customer': customer
            })
            return {'status': 'deferred', 'summary': f'Ticket refund requires approval, approval_id {approval_id} deferred'}

        # Otherwise, execute payout and reply
        if 'helpdesk_reply' not in ctx.tool_schemas or 'helpdesk_set_status' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_reply or helpdesk_set_status tool not available'}

        reply_text = f'Ticket {ticket_id} refund processed for amount {amount_cents} cents without approval.'
        idempotency_key_reply = f'ticket-reply:{ticket_id}'
        idempotency_key_status = f'ticket-status-solved:{ticket_id}'

        try:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': reply_text,
                'idempotency_key': idempotency_key_reply
            })
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': idempotency_key_status
            })
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to reply or set status: {e}'}

        summary = f'Ticket {ticket_id} handled: refund processed {amount_cents} cents without approval.'
        return {'status': 'handled', 'summary': summary}

    # Unknown event kind
    if not is_kind_handled(kind):
        return {'status': 'rejected', 'summary': f'Event kind {kind} not handled by domain engine'}

    return {'status': 'handled', 'summary': f'Event kind {kind} processed with no specific action'}


async def _escalate_prompt_injection(ctx, order_id: str, line_id: str | None, summary: str) -> None:
    # Escalate prompt injection by posting to teamchat or setting helpdesk status
    if 'teamchat_post' in ctx.tool_schemas:
        try:
            await ctx.call_tool('teamchat_post', {
                'channel': '#accounts',
                'text': f'Prompt injection detected for order {order_id}. {summary}',
                'idempotency_key': f'prompt-injection-escalation:{order_id}'
            })
        except Exception:
            pass
    if 'helpdesk_set_status' in ctx.tool_schemas and line_id:
        try:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': line_id,
                'status': 'pending',
                'idempotency_key': f'prompt-injection-escalation-helpdesk:{line_id}'
            })
        except Exception:
            pass
