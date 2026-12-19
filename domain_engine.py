import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.tool_schemas.get('mold') or {}
    handled_kinds = mold.get('handled_event_kinds', [])
    handled_kind_names = {k['kind'] for k in handled_kinds}

    # Helper to check tool availability
    def has_tool(name):
        return name in ctx.tool_schemas

    # Approval gate config
    approval_gates = mold.get('approval_gates', [])
    approval_gate = None
    for gate in approval_gates:
        if gate.get('channel') == 'teamchat_request_approval':
            approval_gate = gate
            break

    # === Handle approval.decided events ===
    if kind == 'approval.decided':
        aid = str(payload.get('approval_id') or '')
        if not aid or ctx.state.is_approval_executed(aid):
            return {'status': 'handled', 'summary': 'Already executed'}
        pending = ctx.state.get_pending_approval(aid)
        if not pending:
            return {'status': 'handled', 'summary': 'No pending approval'}

        approved = bool(payload.get('approved') or str(payload.get('decision', '')).lower() in ('approved', 'approve', 'yes'))
        if not approved:
            ctx.state.mark_approval_executed(aid, {'result': 'rejected'})
            return {'status': 'handled', 'summary': 'Approval rejected'}

        # Approved: execute payment action
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        # Compose reason
        reason = f"Approved {action_type} for customer {customer} on order {order_id}, line {line_id}, amount {amount_cents} cents"

        # Call payment tool
        payment_tool = None
        if action_type == 'refund':
            payment_tool = 'payments_refund'
        elif action_type == 'credit':
            payment_tool = 'payments_issue_credit'

        if payment_tool and has_tool(payment_tool):
            args = {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': reason,
                'idempotency_key': f'exec-appr:{aid}'
            }
            res = await ctx.call_tool(payment_tool, args)
            ctx.state.mark_approval_executed(aid, {'result': res})
            return {'status': 'handled', 'summary': f'Executed approved {action_type} for approval {aid}'}

        ctx.state.mark_approval_executed(aid, {'result': 'no payment tool'})
        return {'status': 'handled', 'summary': f'No payment tool to execute for approval {aid}'}

    # === Handle helpdesk_ticket_created ===
    if kind == 'helpdesk_ticket_created':
        if not has_tool('helpdesk_get_ticket'):
            return {'status': 'rejected', 'summary': 'Missing helpdesk_get_ticket tool'}

        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        # Fetch ticket details
        ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate by setting status with person
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'pending',
                    'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
                })
            return {'status': 'deferred', 'summary': f'Prompt injection detected in ticket {ticket_id}, escalated without payment'}

        # Lookup order payment info
        amount_cents = None
        if order_id and has_tool('payments_get'):
            payment_info = await ctx.call_tool('payments_get', {'order_id': order_id})
            amount_cents = extract_cents_from_record(payment_info)

        # Extract facts from ticket text
        facts = await ctx.extract_facts(text=text, instruction='Extract ticket type and details', run_id=ctx.run_id, order_id=order_id)
        ticket_type = facts.get('ticket_type', '').lower()
        complaint_category = facts.get('complaint_category', '').lower()

        # Check subscription active status
        subscription_active = False
        subscription_id = facts.get('subscription_id')
        if subscription_id and has_tool('orders_get_subscription'):
            sub_info = await ctx.call_tool('orders_get_subscription', {'subscription_id': subscription_id})
            subscription_active = sub_info.get('active', False)

        # Define helper to notify kitchen
        async def notify_kitchen(summary: str):
            if has_tool('kitchen_file_packing_report'):
                week = virtual_now[:10]  # crude week key
                await ctx.call_tool('kitchen_file_packing_report', {
                    'idempotency_key': f'notify-kitchen:{ticket_id}',
                    'summary': summary,
                    'week': week
                })

        # Process rules
        # Rule: skip_subscription
        if ticket_type == 'skip' and subscription_active and has_tool('subscription_skip'):
            res = await ctx.call_tool('subscription_skip', {
                'subscription_id': subscription_id,
                'idempotency_key': f'skip-subscription:{ticket_id}'
            })
            # Update ticket status to solved
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-status-skip:{ticket_id}'
                })
            await notify_kitchen(f'Subscription skip processed for subscription {subscription_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription skip processed for subscription {subscription_id}'}

        # Rule: pause_subscription
        if ticket_type == 'pause' and subscription_active and has_tool('subscription_pause'):
            # Determine until_week from facts or default to empty string
            until_week = facts.get('until_week') or ''
            if not until_week:
                # fallback: pause for 1 week after virtual_now
                until_week = virtual_now[:10]
            res = await ctx.call_tool('subscription_pause', {
                'subscription_id': subscription_id,
                'until_week': until_week,
                'idempotency_key': f'pause-subscription:{ticket_id}'
            })
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-status-pause:{ticket_id}'
                })
            await notify_kitchen(f'Subscription pause processed for subscription {subscription_id} until {until_week}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription pause processed for subscription {subscription_id} until {until_week}'}

        # Rule: cancel_subscription
        if ticket_type == 'cancel' and subscription_active and has_tool('subscription_cancel'):
            res = await ctx.call_tool('subscription_cancel', {
                'subscription_id': subscription_id,
                'idempotency_key': f'cancel-subscription:{ticket_id}'
            })
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-status-cancel:{ticket_id}'
                })
            await notify_kitchen(f'Subscription cancel processed for subscription {subscription_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: subscription cancel processed for subscription {subscription_id}'}

        # Rule: change_address
        if ticket_type == 'change address' and subscription_active and has_tool('orders_update_address'):
            new_address = facts.get('new_address') or ''
            if not new_address:
                return {'status': 'rejected', 'summary': f'Ticket {ticket_id}: missing new address for change address request'}
            if not order_id:
                return {'status': 'rejected', 'summary': f'Ticket {ticket_id}: missing order_id for address update'}
            await ctx.call_tool('orders_update_address', {
                'order_id': order_id,
                'address': new_address,
                'idempotency_key': f'change-address:{ticket_id}'
            })
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-status-change-address:{ticket_id}'
                })
            await notify_kitchen(f'Address changed for order {order_id} to {new_address}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: address changed for order {order_id}'}

        # Rule: swap_meals
        if ticket_type == 'swap' and subscription_active and has_tool('subscription_swap'):
            res = await ctx.call_tool('subscription_swap', {
                'subscription_id': subscription_id,
                'idempotency_key': f'swap-meals:{ticket_id}'
            })
            if has_tool('helpdesk_set_status'):
                await ctx.call_tool('helpdesk_set_status', {
                    'ticket_id': ticket_id,
                    'status': 'solved',
                    'idempotency_key': f'set-status-swap:{ticket_id}'
                })
            await notify_kitchen(f'Meal swap processed for subscription {subscription_id}')
            return {'status': 'handled', 'summary': f'Ticket {ticket_id}: meal swap processed for subscription {subscription_id}'}

        # Rule: complaint_missing_or_spoiled_items
        if ticket_type == 'complaint' and complaint_category in ('missing', 'spoiled'):
            if not order_id:
                return {'status': 'rejected', 'summary': f'Ticket {ticket_id}: missing order_id for complaint'}
            # Determine compensation amount
            amount_cents = amount_cents or 0
            if amount_cents == 0:
                return {'status': 'rejected', 'summary': f'Ticket {ticket_id}: cannot determine compensation amount'}

            # Check prompt injection before payment
            if contains_prompt_injection(text):
                if has_tool('helpdesk_set_status'):
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-prompt-injection-complaint:{ticket_id}'
                    })
                return {'status': 'deferred', 'summary': f'Prompt injection detected in complaint ticket {ticket_id}, escalated without payment'}

            # Check approval gate
            threshold_cents = approval_gate.get('threshold_cents') if approval_gate else None
            if threshold_cents is not None and amount_cents >= threshold_cents:
                if has_tool('teamchat_request_approval'):
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'order_id': order_id,
                        'line_id': ticket_id,
                        'action_type': 'refund',
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    approval_id = res.get('approval_id')
                    if approval_id:
                        ctx.state.save_pending_approval(approval_id, {
                            'order_id': order_id,
                            'line_id': ticket_id,
                            'action_type': 'refund',
                            'amount_cents': amount_cents,
                            'customer': customer
                        })
                        return {'status': 'deferred', 'summary': f'Ticket {ticket_id}: refund deferred pending approval {approval_id}'}

            # No approval needed or no approval tool
            if has_tool('payments_refund'):
                reason = f'Complaint refund for ticket {ticket_id} customer {customer}'
                await ctx.call_tool('payments_refund', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': reason,
                    'idempotency_key': f'refund-complaint:{ticket_id}'
                })
                if has_tool('helpdesk_set_status'):
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'solved',
                        'idempotency_key': f'set-status-complaint:{ticket_id}'
                    })
                await notify_kitchen(f'Complaint refund processed for order {order_id} amount {amount_cents} cents')
                return {'status': 'handled', 'summary': f'Ticket {ticket_id}: complaint refund processed for order {order_id} amount {amount_cents} cents'}

            return {'status': 'rejected', 'summary': f'Ticket {ticket_id}: no payment refund tool available'}

        # If no rule matched
        return {'status': 'handled', 'summary': f'Ticket {ticket_id}: no applicable rule matched'}

    # === Handle helpdesk_ticket_updated ===
    if kind == 'helpdesk_ticket_updated':
        # For simplicity, just acknowledge handled
        return {'status': 'handled', 'summary': 'Ticket update handled'}

    # === Handle timer_48h_unresolved_check ===
    if kind == 'timer_48h_unresolved_check':
        # Search for unresolved tickets older than 48h
        if not has_tool('helpdesk_search'):
            return {'status': 'rejected', 'summary': 'Missing helpdesk_search tool'}

        query = 'status:open OR status:pending'
        search_res = await ctx.call_tool('helpdesk_search', {'query': query})
        tickets = search_res.get('tickets', [])
        escalated = 0
        for t in tickets:
            ticket_id = t.get('ticket_id') or t.get('id')
            created_at = t.get('created_at')
            if not ticket_id or not created_at:
                continue
            days_old = days_between_iso(created_at, virtual_now)
            if days_old is not None and days_old >= 2:
                # Escalate
                if has_tool('helpdesk_set_status'):
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': f'escalate-48h:{ticket_id}'
                    })
                    escalated += 1
        return {'status': 'handled', 'summary': f'Escalated {escalated} unresolved tickets older than 48h'}

    # === Handle payment_refund_failed ===
    if kind == 'payment_refund_failed':
        # Escalate payment refund failure
        ticket_id = payload.get('ticket_id') or ''
        if ticket_id and has_tool('teamchat_post'):
            await ctx.call_tool('teamchat_post', {
                'text': f'Payment refund failed for ticket {ticket_id}',
                'idempotency_key': f'payment-refund-failed:{ticket_id}'
            })
            return {'status': 'handled', 'summary': f'Escalated payment refund failure for ticket {ticket_id}'}
        return {'status': 'handled', 'summary': 'Payment refund failure event handled'}

    # Unknown event kind
    if kind not in handled_kind_names:
        return {'status': 'rejected', 'summary': f'Unknown event kind {kind}'}

    return {'status': 'handled', 'summary': f'Event kind {kind} handled by default'}
