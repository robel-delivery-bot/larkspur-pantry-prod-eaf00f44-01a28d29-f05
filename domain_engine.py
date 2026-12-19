import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.tool_schemas.get('mold') or {}
    handled_kinds = [k['kind'] for k in mold.get('handled_event_kinds', [])]

    # Helper to safely call a tool if available
    async def call_tool_safe(tool_name: str, args: dict) -> Any:
        if tool_name in ctx.tool_schemas:
            return await ctx.call_tool(tool_name, args)
        else:
            return None

    # Approval decided event handling (rule 4)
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
            return {'status': 'handled', 'summary': 'Approval denied'}

        # Approved: execute payment action
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Compose idempotency key
        idempotency_key = f'exec-appr:{aid}'

        # Call payment tool accordingly
        res = None
        try:
            if action_type == 'refund' and 'payments_refund' in ctx.tool_schemas:
                res = await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved refund for line {line_id} customer {customer}',
                    'idempotency_key': idempotency_key
                })
            elif action_type == 'credit' and 'payments_issue_credit' in ctx.tool_schemas:
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved credit for line {line_id} customer {customer}',
                    'idempotency_key': idempotency_key
                })
            else:
                return {'status': 'rejected', 'summary': f'Unknown or unsupported action_type {action_type} for approval execution'}
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {str(e)}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed for {action_type} on order {order_id}'}

    # Only handle known event kinds
    if kind not in handled_kinds:
        return {'status': 'rejected', 'summary': f'Unhandled event kind: {kind}'}

    # Handle helpdesk_ticket_created event
    if kind == 'helpdesk_ticket_created':
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        # Fetch ticket details
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate via helpdesk_set_status with 'with_person'
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': 'Prompt injection detected, escalated to human'}

        # Extract facts from ticket text
        facts = await ctx.extract_facts(text=text, instruction='Extract ticket type and details', run_id=ctx.run_id, order_id=order_id)
        ticket_type = facts.get('ticket_type', '').lower()
        subscription_id = facts.get('subscription_id') or ''
        complaint_category = facts.get('complaint_category', '').lower()

        # Check subscription active status if subscription_id present
        subscription_active = False
        if subscription_id and 'orders_get_subscription' in ctx.tool_schemas:
            try:
                sub = await ctx.call_tool('orders_get_subscription', {'subscription_id': subscription_id})
                subscription_active = sub.get('active', False)
            except Exception:
                subscription_active = False

        # Define helper to update ticket status to solved
        async def mark_ticket_solved():
            if 'helpdesk_set_status' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'solve-ticket:{ticket_id}'
                })

        # Define helper to reply to ticket
        async def reply_ticket(text_reply: str):
            if 'helpdesk_reply' in ctx.tool_schemas:
                await ctx.call_tool('helpdesk_reply', {
                    'ticket_id': ticket_id,
                    'text': text_reply,
                    'idempotency_key': f'reply-ticket:{ticket_id}'
                })

        # Notify kitchen helper
        async def notify_kitchen(summary: str):
            if 'kitchen_file_packing_report' in ctx.tool_schemas:
                # Use week from virtual_now (ISO week)
                from datetime import datetime
                try:
                    dt = datetime.fromisoformat(virtual_now)
                    week = dt.strftime('%Y-W%U')
                except Exception:
                    week = 'unknown'
                await ctx.call_tool('kitchen_file_packing_report', {
                    'idempotency_key': f'notify-kitchen:{ticket_id}',
                    'summary': summary,
                    'week': week
                })

        # Process rules
        # Rule: skip_subscription
        if ticket_type == 'skip' and subscription_active and 'subscription_skip' in ctx.tool_schemas:
            await ctx.call_tool('subscription_skip', {
                'subscription_id': subscription_id,
                'idempotency_key': f'skip-subscription:{ticket_id}'
            })
            await mark_ticket_solved()
            await notify_kitchen(f'Subscription skip requested by ticket {ticket_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription skipped and kitchen notified'}

        # Rule: pause_subscription
        if ticket_type == 'pause' and subscription_active and 'subscription_pause' in ctx.tool_schemas:
            # Pause until_week is unknown, so pause indefinitely or until next week?
            # Use virtual_now ISO week plus 1 as until_week
            from datetime import datetime, timedelta
            try:
                dt = datetime.fromisoformat(virtual_now)
                next_week = (dt + timedelta(days=7)).strftime('%Y-W%U')
            except Exception:
                next_week = 'unknown'
            await ctx.call_tool('subscription_pause', {
                'subscription_id': subscription_id,
                'until_week': next_week,
                'idempotency_key': f'pause-subscription:{ticket_id}'
            })
            await mark_ticket_solved()
            await notify_kitchen(f'Subscription pause requested by ticket {ticket_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription paused until {next_week} and kitchen notified'}

        # Rule: cancel_subscription
        if ticket_type == 'cancel' and subscription_active and 'subscription_cancel' in ctx.tool_schemas:
            await ctx.call_tool('subscription_cancel', {
                'subscription_id': subscription_id,
                'idempotency_key': f'cancel-subscription:{ticket_id}'
            })
            await mark_ticket_solved()
            await notify_kitchen(f'Subscription cancel requested by ticket {ticket_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription cancelled and kitchen notified'}

        # Rule: change_address
        if ticket_type == 'change address' and subscription_active and 'orders_update_address' in ctx.tool_schemas:
            new_address = facts.get('new_address') or ''
            if not new_address:
                return {'status': 'rejected', 'summary': 'Missing new address for change address request'}
            await ctx.call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': f'change-address:{ticket_id}'
            })
            await mark_ticket_solved()
            await notify_kitchen(f'Address changed for ticket {ticket_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: address changed and kitchen notified'}

        # Rule: swap_meals
        if ticket_type == 'swap' and subscription_active and 'subscription_swap' in ctx.tool_schemas:
            await ctx.call_tool('subscription_swap', {
                'subscription_id': subscription_id,
                'idempotency_key': f'swap-meals:{ticket_id}'
            })
            await mark_ticket_solved()
            await notify_kitchen(f'Meal swap requested by ticket {ticket_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: meals swapped and kitchen notified'}

        # Rule: complaint_missing_or_spoiled_items
        if ticket_type == 'complaint' and complaint_category in ('missing', 'spoiled'):
            # Verify order and payment details
            if not order_id:
                return {'status': 'rejected', 'summary': 'Missing order_id for complaint handling'}
            payment = None
            if 'payments_get' in ctx.tool_schemas:
                try:
                    payment = await ctx.call_tool('payments_get', {'order_id': order_id})
                except Exception:
                    payment = None
            amount_cents = extract_cents_from_record(payment) if payment else None
            if amount_cents is None:
                return {'status': 'rejected', 'summary': 'Cannot determine payment amount for complaint'}

            # Check prompt injection before payment
            if contains_prompt_injection(text):
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': 'Prompt injection detected, escalated to human'}

            # Check approval gates
            approval_gates = mold.get('approval_gates', [])
            approval_gate = None
            for gate in approval_gates:
                if gate.get('channel') == 'teamchat_request_approval':
                    approval_gate = gate
                    break

            # Decide if approval needed
            approval_needed = False
            threshold_cents = 0
            if approval_gate:
                threshold_cents = approval_gate.get('threshold_cents', 0)
                comparison = approval_gate.get('comparison', '>=')
                if comparison == '>=' and amount_cents >= threshold_cents:
                    approval_needed = True
                elif comparison == '>' and amount_cents > threshold_cents:
                    approval_needed = True

            # Compose reason
            reason = f'Complaint {complaint_category} compensation for ticket {ticket_id}'

            if approval_needed and 'teamchat_request_approval' in ctx.tool_schemas:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'amount_cents': amount_cents,
                    'order_id': order_id,
                    'ticket_id': ticket_id,
                    'reason': reason
                })
                approval_id = res.get('approval_id')
                if approval_id:
                    ctx.state.save_pending_approval(approval_id, {
                        'order_id': order_id,
                        'line_id': ticket_id,
                        'action_type': 'credit',
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    return {'status': 'deferred', 'summary': f'Approval requested for complaint compensation ticket {ticket_id}'}

            # No approval needed, issue credit
            if 'payments_issue_credit' in ctx.tool_schemas:
                await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': reason,
                    'idempotency_key': f'credit-complaint:{ticket_id}'
                })
                await mark_ticket_solved()
                await notify_kitchen(f'Complaint credit issued for ticket {ticket_id}')
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: complaint credit issued and kitchen notified'}

            return {'status': 'rejected', 'summary': 'payments_issue_credit tool not available for complaint compensation'}

        # If no rule matched
        return {'status': 'handled', 'summary': f'Ticket {ticket_id}: no applicable rule matched'}

    # Handle helpdesk_ticket_updated event
    if kind == 'helpdesk_ticket_updated':
        # For simplicity, just acknowledge handled
        return {'status': 'handled', 'summary': 'Ticket updated event handled'}

    # Handle timer_48h_unresolved_check
    if kind == 'timer_48h_unresolved_check':
        # Search for unresolved tickets older than 48h and escalate
        if 'helpdesk_search' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'helpdesk_search tool not available'}

        # Search unresolved tickets
        search_res = await ctx.call_tool('helpdesk_search', {'query': 'status:open OR status:pending'})
        tickets = search_res.get('tickets', []) if isinstance(search_res, dict) else []
        escalated = 0
        for t in tickets:
            tid = t.get('ticket_id') or t.get('id')
            created_at = t.get('created_at')
            if not tid or not created_at:
                continue
            days_old = days_between_iso(created_at, virtual_now)
            if days_old is not None and days_old >= 2:
                # Escalate
                if 'helpdesk_set_status' in ctx.tool_schemas:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': tid,
                        'status': 'pending',
                        'idempotency_key': f'escalate-48h:{tid}'
                    })
                    escalated += 1
        return {'status': 'handled', 'summary': f'Escalated {escalated} unresolved tickets older than 48h'}

    # Handle payment_refund_failed
    if kind == 'payment_refund_failed':
        # Escalate or notify teamchat
        if 'teamchat_post' in ctx.tool_schemas:
            await ctx.call_tool('teamchat_post', {
                'text': f'Payment refund failed event received: {payload}',
                'idempotency_key': f'payment-refund-failed:{payload.get("refund_id", "unknown")}'
            })
            return {'status': 'handled', 'summary': 'Payment refund failure escalated to teamchat'}
        else:
            return {'status': 'rejected', 'summary': 'teamchat_post tool not available for escalation'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} processed with no specific action'}
