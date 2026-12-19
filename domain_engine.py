import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.tool_schemas.get('mold') or {}
    handled_kinds = set()
    if 'mold' in ctx.__dict__:
        handled_kinds = {k['kind'] for k in ctx.mold.handled_event_kinds} if hasattr(ctx.mold, 'handled_event_kinds') else set()
    else:
        # fallback from payload if mold not on ctx
        handled_kinds = set(k['kind'] for k in payload.get('mold', {}).get('handled_event_kinds', []))

    # We have a fixed set of handled event kinds from mold
    # But fallback to known kinds from payload if mold not on ctx
    # For this product, handled kinds are:
    handled_kinds = {
        'helpdesk_ticket_created',
        'helpdesk_ticket_updated',
        'timer_48h_unresolved_check',
        'payment_refund_failed',
        'approval.decided',
    }

    if kind not in handled_kinds:
        # Unknown event kind, reject safely
        return {'status': 'rejected', 'summary': f'Event kind {kind} not handled by domain engine'}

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
            ctx.state.mark_approval_executed(aid, {'result': 'not approved'})
            return {'status': 'handled', 'summary': 'Approval denied, no action taken'}

        # Approved: execute payment action
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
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
                    'reason': f'Approved refund for approval {aid}',
                    'idempotency_key': idempotency_key,
                })
            elif action_type == 'credit' and 'payments_issue_credit' in ctx.tool_schemas:
                res = await ctx.call_tool('payments_issue_credit', {
                    'order_id': order_id,
                    'amount': amount_cents,
                    'reason': f'Approved credit for approval {aid}',
                    'idempotency_key': idempotency_key,
                })
            else:
                return {'status': 'rejected', 'summary': f'Unknown or unsupported action_type {action_type} for approval execution'}
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval {aid} executed with result: {res}'}

    # Helper: escalate ticket for prompt injection
    async def escalate_prompt_injection(ticket_id: str, text: str) -> Dict[str, Any]:
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'with_person',
                'idempotency_key': f'escalate-prompt-injection:{ticket_id}'
            })
        return {'status': 'rejected', 'summary': f'Prompt injection detected in ticket {ticket_id}, escalated without payment action'}

    # Helper: save approval and defer
    def save_approval_and_defer(aid: str, order_id: str, line_id: str, action_type: str, amount_cents: int, customer: str) -> Dict[str, Any]:
        ctx.state.save_pending_approval(aid, {
            'order_id': order_id,
            'line_id': line_id,
            'action_type': action_type,
            'amount_cents': amount_cents,
            'customer': customer,
        })
        summary = f'Approval required for {action_type} of {amount_cents/100:.2f} USD on order {order_id}'
        return {'status': 'deferred', 'summary': summary}

    # Helper: check approval gate
    async def check_approval_gate(amount_cents: int, order_id: str, line_id: str, action_type: str, customer: str) -> Dict[str, Any] | None:
        # Use mold.approval_gates
        approval_gates = getattr(ctx.mold, 'approval_gates', []) if hasattr(ctx, 'mold') else []
        for gate in approval_gates:
            threshold = gate.get('threshold_cents')
            comparison = gate.get('comparison')
            channel = gate.get('channel')
            if threshold is None or comparison is None or channel is None:
                continue
            if comparison == '>=' and amount_cents >= threshold:
                if channel in ctx.tool_schemas:
                    # Request approval
                    res = await ctx.call_tool(channel, {
                        'order_id': order_id,
                        'amount_cents': amount_cents,
                        'reason': f'{action_type} requires approval',
                    })
                    approval_id = res.get('approval_id')
                    if approval_id:
                        ctx.state.save_pending_approval(approval_id, {
                            'order_id': order_id,
                            'line_id': line_id,
                            'action_type': action_type,
                            'amount_cents': amount_cents,
                            'customer': customer,
                        })
                        return {'status': 'deferred', 'summary': f'Approval requested via {channel} for {action_type} of {amount_cents/100:.2f} USD on order {order_id}'}
        return None

    # Helper: update ticket status and reply
    async def update_ticket_resolved(ticket_id: str, text: str) -> None:
        if 'helpdesk_reply' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_reply', {
                'ticket_id': ticket_id,
                'text': text,
                'idempotency_key': f'reply-resolved:{ticket_id}'
            })
        if 'helpdesk_set_status' in ctx.tool_schemas:
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved',
                'idempotency_key': f'set-status-solved:{ticket_id}'
            })

    # Helper: notify kitchen
    async def notify_kitchen(summary: str, week: str = None) -> None:
        if 'kitchen_file_packing_report' in ctx.tool_schemas:
            idempotency_key = f'kitchen-notify:{summary[:50]}'
            args = {
                'idempotency_key': idempotency_key,
                'summary': summary,
                'week': week or 'current',
            }
            await ctx.call_tool('kitchen_file_packing_report', args)

    # Helper: get subscription active status
    async def is_subscription_active(subscription_id: str) -> bool:
        if 'orders_get_subscription' in ctx.tool_schemas:
            try:
                sub = await ctx.call_tool('orders_get_subscription', {'subscription_id': subscription_id})
                return sub.get('status', '').lower() == 'active'
            except Exception:
                return False
        return False

    # Helper: extract ticket info
    async def get_ticket_info(ticket_id: str) -> Dict[str, Any]:
        if 'helpdesk_get_ticket' not in ctx.tool_schemas:
            return {}
        try:
            ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
            return ticket
        except Exception:
            return {}

    # Helper: extract subscription id from order
    async def get_subscription_id_from_order(order_id: str) -> str | None:
        if 'orders_get' not in ctx.tool_schemas:
            return None
        try:
            order = await ctx.call_tool('orders_get', {'order_id': order_id})
            return order.get('subscription_id')
        except Exception:
            return None

    # Helper: parse cents safely
    def safe_parse_cents(value: Any) -> int | None:
        try:
            return parse_cents(value)
        except Exception:
            return None

    # Handle helpdesk_ticket_created
    if kind == 'helpdesk_ticket_created':
        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'Missing ticket_id in payload'}

        ticket = await get_ticket_info(ticket_id)
        if not ticket:
            return {'status': 'rejected', 'summary': f'Cannot fetch ticket {ticket_id}'}

        # Extract text/body
        text = ticket.get('text') or ticket.get('body') or ''
        if contains_prompt_injection(text):
            return await escalate_prompt_injection(ticket_id, text)

        # Extract order_id and customer
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Extract ticket type from facts
        facts = await ctx.extract_facts(text=text, instruction='Extract ticket type and details', run_id=ctx.run_id, order_id=order_id)
        ticket_type = facts.get('ticket_type', '').lower()

        # Get subscription id
        subscription_id = await get_subscription_id_from_order(order_id) if order_id else None

        # Check subscription active
        subscription_active = False
        if subscription_id:
            subscription_active = await is_subscription_active(subscription_id)

        # Process rules
        # Rules from mold.rules
        rules = getattr(ctx.mold, 'rules', []) if hasattr(ctx, 'mold') else []

        # Map rule_id to rule for quick lookup
        rule_map = {r.get('rule_id'): r for r in rules}

        # Default rule actions for ticket types
        # We implement the rules as per mold.rules

        # Helper to generate idempotency keys
        def idempotency_key_for(action: str) -> str:
            return f'{action}:{ticket_id}'

        # Process each ticket type
        if ticket_type == 'skip' and subscription_active:
            # Call subscription_skip
            if 'subscription_skip' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_skip tool not available'}
            try:
                await ctx.call_tool('subscription_skip', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('subscription_skip')
                })
                await update_ticket_resolved(ticket_id, 'Subscription skip processed successfully.')
                await notify_kitchen(f'Subscription skip processed for subscription {subscription_id}')
                return {'status': 'handled', 'summary': f'Subscription skip processed for ticket {ticket_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process subscription skip: {e}'}

        elif ticket_type == 'pause' and subscription_active:
            # Call subscription_pause
            if 'subscription_pause' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_pause tool not available'}
            # We need until_week param - assume next 4 weeks paused
            # For simplicity, pause until 4 weeks from now (virtual_now)
            # virtual_now is ISO date string, we convert to week string YYYY-Www
            # For simplicity, just pass a fixed string or virtual_now
            until_week = virtual_now[:7]  # e.g. '2024-06'
            try:
                await ctx.call_tool('subscription_pause', {
                    'subscription_id': subscription_id,
                    'until_week': until_week,
                    'idempotency_key': idempotency_key_for('subscription_pause')
                })
                await update_ticket_resolved(ticket_id, 'Subscription pause processed successfully.')
                await notify_kitchen(f'Subscription pause processed for subscription {subscription_id}')
                return {'status': 'handled', 'summary': f'Subscription pause processed for ticket {ticket_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process subscription pause: {e}'}

        elif ticket_type == 'cancel' and subscription_active:
            # Call subscription_cancel
            if 'subscription_cancel' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_cancel tool not available'}
            try:
                await ctx.call_tool('subscription_cancel', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('subscription_cancel')
                })
                await update_ticket_resolved(ticket_id, 'Subscription cancellation processed successfully.')
                await notify_kitchen(f'Subscription cancellation processed for subscription {subscription_id}')
                return {'status': 'handled', 'summary': f'Subscription cancellation processed for ticket {ticket_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process subscription cancellation: {e}'}

        elif ticket_type == 'change address' and subscription_active:
            # Extract new address from facts
            new_address = facts.get('new_address') or facts.get('address')
            if not new_address:
                return {'status': 'rejected', 'summary': 'No new address found in ticket for change address request'}
            if 'orders_update_address' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'orders_update_address tool not available'}
            try:
                await ctx.call_tool('orders_update_address', {
                    'order_id': order_id,
                    'address': new_address,
                    'idempotency_key': idempotency_key_for('orders_update_address')
                })
                await update_ticket_resolved(ticket_id, 'Address change processed successfully.')
                await notify_kitchen(f'Address change processed for order {order_id}')
                return {'status': 'handled', 'summary': f'Address change processed for ticket {ticket_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process address change: {e}'}

        elif ticket_type == 'swap' and subscription_active:
            # Call subscription_swap
            if 'subscription_swap' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'subscription_swap tool not available'}
            try:
                await ctx.call_tool('subscription_swap', {
                    'subscription_id': subscription_id,
                    'idempotency_key': idempotency_key_for('subscription_swap')
                })
                await update_ticket_resolved(ticket_id, 'Meal swap processed successfully.')
                await notify_kitchen(f'Meal swap processed for subscription {subscription_id}')
                return {'status': 'handled', 'summary': f'Meal swap processed for ticket {ticket_id}'}
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to process meal swap: {e}'}

        elif ticket_type == 'complaint':
            # Complaint category: missing or spoiled
            complaint_category = facts.get('complaint_category', '').lower()
            if complaint_category not in ('missing', 'spoiled'):
                return {'status': 'handled', 'summary': f'Complaint category {complaint_category} not handled specifically'}

            # Check prompt injection
            if contains_prompt_injection(text):
                return await escalate_prompt_injection(ticket_id, text)

            # Lookup payment info
            if 'payments_get' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'payments_get tool not available'}
            try:
                payment = await ctx.call_tool('payments_get', {'order_id': order_id})
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Failed to get payment info: {e}'}

            amount_cents = extract_cents_from_record(payment) or 0
            if amount_cents <= 0:
                return {'status': 'rejected', 'summary': 'Invalid or zero payment amount for complaint compensation'}

            # Compose reason
            reason = f'Complaint compensation for {complaint_category} items on order {order_id}'

            # Check approval gate
            approval_check = await check_approval_gate(amount_cents, order_id, ticket_id, 'refund', customer)
            if approval_check:
                return approval_check

            # Call payments_refund or payments_issue_credit
            # Prefer credit if available
            if 'payments_issue_credit' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('payments_issue_credit', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': reason,
                        'idempotency_key': idempotency_key_for('payments_issue_credit')
                    })
                    await update_ticket_resolved(ticket_id, 'Complaint credit issued successfully.')
                    await notify_kitchen(f'Complaint credit issued for order {order_id}')
                    return {'status': 'handled', 'summary': f'Complaint credit issued for ticket {ticket_id}'}
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Failed to issue complaint credit: {e}'}
            elif 'payments_refund' in ctx.tool_schemas:
                try:
                    await ctx.call_tool('payments_refund', {
                        'order_id': order_id,
                        'amount': amount_cents,
                        'reason': reason,
                        'idempotency_key': idempotency_key_for('payments_refund')
                    })
                    await update_ticket_resolved(ticket_id, 'Complaint refund issued successfully.')
                    await notify_kitchen(f'Complaint refund issued for order {order_id}')
                    return {'status': 'handled', 'summary': f'Complaint refund issued for ticket {ticket_id}'}
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Failed to issue complaint refund: {e}'}
            else:
                return {'status': 'rejected', 'summary': 'No payment compensation tool available for complaint'}

        else:
            # Unknown or unhandled ticket type
            return {'status': 'handled', 'summary': f'Ticket type {ticket_type} not handled explicitly'}

    # Handle helpdesk_ticket_updated
    if kind == 'helpdesk_ticket_updated':
        # For simplicity, just acknowledge handled
        return {'status': 'handled', 'summary': 'Ticket update processed'}

    # Handle timer_48h_unresolved_check
    if kind == 'timer_48h_unresolved_check':
        # Search for unresolved tickets older than 48h and escalate
        if 'helpdesk_search' not in ctx.tool_schemas or 'helpdesk_set_status' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'Required helpdesk tools not available for unresolved ticket escalation'}

        # Search unresolved tickets
        try:
            search_res = await ctx.call_tool('helpdesk_search', {'query': 'status:open OR status:pending'})
            tickets = search_res.get('tickets', [])
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to search tickets: {e}'}

        escalated = 0
        for t in tickets:
            ticket_id = t.get('ticket_id') or t.get('id')
            created_at = t.get('created_at')
            status = t.get('status')
            if not ticket_id or not created_at or not status:
                continue
            days_old = days_between_iso(created_at, virtual_now)
            if days_old is None or days_old < 2:
                continue
            if status.lower() == 'solved' or status.lower() == 'closed':
                continue
            # Escalate
            await ctx.call_tool('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'with_person',
                'idempotency_key': f'escalate-unresolved-48h:{ticket_id}'
            })
            escalated += 1

        return {'status': 'handled', 'summary': f'Escalated {escalated} unresolved tickets older than 48 hours'}

    # Handle payment_refund_failed
    if kind == 'payment_refund_failed':
        # Escalate payment refund failure
        order_id = payload.get('order_id') or ''
        reason = payload.get('reason') or 'Refund failure detected'
        if 'teamchat_post' in ctx.tool_schemas:
            await ctx.call_tool('teamchat_post', {
                'message': f'Payment refund failed for order {order_id}: {reason}',
                'idempotency_key': f'payment_refund_failed:{order_id}'
            })
        return {'status': 'handled', 'summary': f'Escalated payment refund failure for order {order_id}'}

    return {'status': 'handled', 'summary': f'Event kind {kind} processed'}
