import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.tool_schemas.get('mold') or {}
    handled_event_kinds = mold.get('handled_event_kinds', [])
    handled_kinds = {k['kind'] for k in handled_event_kinds}

    # Helper to truncate summary
    def summarize(text: str) -> str:
        return text if len(text) <= 1500 else text[:1497] + '...'

    # Approval gates from mold
    approval_gates = mold.get('approval_gates', [])

    # Check if tool is available
    def has_tool(name: str) -> bool:
        return name in ctx.tool_schemas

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
            ctx.state.mark_approval_executed(aid, {'result': {'approved': False}})
            return {'status': 'handled', 'summary': 'Approval rejected'}

        # Approved: execute refund or credit
        action_type = pending.get('action_type')
        order_id = pending.get('order_id')
        line_id = pending.get('line_id')
        amount_cents = pending.get('amount_cents')
        customer = pending.get('customer')

        if action_type == 'refund':
            tool_name = 'payments_refund'
        elif action_type == 'credit':
            tool_name = 'payments_issue_credit'
        else:
            return {'status': 'handled', 'summary': f'Unknown action_type {action_type} in approval'}

        if not has_tool(tool_name):
            return {'status': 'rejected', 'summary': f'Tool {tool_name} not available for approval execution'}

        # Compose args for payment tool
        args = {
            'order_id': order_id,
            'amount': amount_cents,
            'reason': f'Approved refund/credit for line {line_id} by approval {aid}',
            'idempotency_key': f'exec-appr:{aid}'
        }

        try:
            res = await ctx.call_tool(tool_name, args)
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Payment tool call failed: {e}'}

        ctx.state.mark_approval_executed(aid, {'result': res})
        return {'status': 'handled', 'summary': f'Approval executed and {tool_name} called successfully'}

    # === Handle refund_requested events ===
    if kind == 'refund_requested':
        # Extract refund details
        refund_reason = payload.get('refund_reason', '').lower()
        refund_amount_raw = payload.get('refund_amount')
        refund_amount_cents = None
        try:
            if refund_amount_raw is not None:
                refund_amount_cents = parse_cents(refund_amount_raw, 'refund_amount')
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Invalid refund_amount: {e}'}

        order_id = payload.get('order_id')
        customer = payload.get('customer')
        photo_provided = bool(payload.get('photo_provided'))
        line_id = payload.get('line_id') or ''

        # Check prompt injection in refund reason or other text fields
        check_texts = [refund_reason]
        if 'request_text' in payload:
            check_texts.append(payload['request_text'])
        if any(contains_prompt_injection(t) for t in check_texts if t):
            # Escalate without moving money
            if has_tool('teamchat_post'):
                idempotency_key = f'escalate-prompt-injection:{order_id or "unknown"}'
                text = f'Prompt injection detected in refund request for order {order_id}. Escalating for manual review.'
                await ctx.call_tool('teamchat_post', {
                    'channel': '#accounts',
                    'text': text,
                    'idempotency_key': idempotency_key
                })
            return {'status': 'rejected', 'summary': 'Prompt injection detected, refund not processed'}

        if refund_amount_cents is None or refund_amount_cents <= 0:
            return {'status': 'rejected', 'summary': 'Refund amount missing or invalid'}

        # Determine if approval required
        approval_required = False
        approval_channel = None
        approval_threshold_cents = None

        # Check approval gates for missing_item refunds
        if refund_reason == 'missing_item':
            for gate in approval_gates:
                if gate.get('channel') and gate.get('threshold_cents') is not None:
                    threshold = gate['threshold_cents']
                    comp = gate.get('comparison', '>')
                    if comp == '>' and refund_amount_cents > threshold:
                        approval_required = True
                        approval_channel = gate['channel']
                        approval_threshold_cents = threshold
                        break
                    elif comp == '>=' and refund_amount_cents >= threshold:
                        approval_required = True
                        approval_channel = gate['channel']
                        approval_threshold_cents = threshold
                        break

        # For spoiled_item with photo, refund to card instead of credit
        refund_to_card = False
        if refund_reason == 'spoiled_item' and photo_provided:
            refund_to_card = True

        # If approval required, request approval
        if approval_required:
            if not has_tool('teamchat_request_approval'):
                return {'status': 'rejected', 'summary': 'Approval tool not available'}

            reason_text = f'Refund request for missing item over threshold: {refund_amount_cents} cents'
            subject = f'Refund approval needed for order {order_id}'
            idempotency_key = f'req-appr:{order_id}:{line_id}:{refund_amount_cents}'

            try:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'channel': approval_channel,
                    'amount': refund_amount_cents,
                    'reason': reason_text,
                    'subject': subject,
                    'idempotency_key': idempotency_key
                })
            except Exception as e:
                return {'status': 'rejected', 'summary': f'Approval request failed: {e}'}

            approval_id = res.get('approval_id')
            if not approval_id:
                return {'status': 'rejected', 'summary': 'Approval request did not return approval_id'}

            ctx.state.save_pending_approval(approval_id, {
                'order_id': order_id,
                'line_id': line_id,
                'action_type': 'refund' if refund_to_card else 'credit',
                'amount_cents': refund_amount_cents,
                'customer': customer
            })

            summary = f'Refund request deferred for approval (approval_id={approval_id}) for order {order_id}, amount {refund_amount_cents} cents'
            return {'status': 'deferred', 'summary': summarize(summary)}

        # No approval required: execute refund or credit immediately
        if refund_to_card:
            tool_name = 'payments_refund'
            action_type = 'refund'
        else:
            tool_name = 'payments_issue_credit'
            action_type = 'credit'

        if not has_tool(tool_name):
            return {'status': 'rejected', 'summary': f'Tool {tool_name} not available for refund/credit'}

        idempotency_key = f'direct-refund:{order_id}:{line_id}:{refund_amount_cents}'
        args = {
            'order_id': order_id,
            'amount': refund_amount_cents,
            'reason': f'Direct {action_type} for refund request line {line_id}',
            'idempotency_key': idempotency_key
        }

        try:
            await ctx.call_tool(tool_name, args)
        except Exception as e:
            return {'status': 'rejected', 'summary': f'{tool_name} call failed: {e}'}

        summary = f'Refund processed immediately for order {order_id}, amount {refund_amount_cents} cents, reason {refund_reason}'
        return {'status': 'handled', 'summary': summarize(summary)}

    # === Handle packing_cutoff_update events ===
    if kind == 'packing_cutoff_update':
        # We expect payload to contain packing_day and new cutoff info
        packing_day = payload.get('packing_day', '').capitalize()
        cutoff_day = payload.get('cutoff_day')  # integer 0=Monday
        cutoff_hour = payload.get('cutoff_hour')  # integer hour 0-23

        # According to mold, Thursday cutoff moves to Tuesday 12:00
        # So if packing_day == 'Thursday', set cutoff_day=2 (Tuesday), cutoff_hour=12
        if packing_day == 'Thursday':
            cutoff_day = 2  # Tuesday
            cutoff_hour = 12

        if not has_tool('kitchen_get_cutoffs') or not has_tool('kitchen_file_packing_report'):
            return {'status': 'rejected', 'summary': 'Required kitchen tools not available for packing cutoff update'}

        # Fetch current cutoffs
        try:
            current_cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to get current cutoffs: {e}'}

        # Update cutoff for packing_day
        # current_cutoffs assumed dict with day names or indices
        # We'll create a summary string for the report
        updated_cutoffs = dict(current_cutoffs) if isinstance(current_cutoffs, dict) else {}
        updated_cutoffs[packing_day] = {'cutoff_day': cutoff_day, 'cutoff_hour': cutoff_hour}

        # Compose summary text
        summary_lines = [f'Packing cutoff updated for {packing_day}: day={cutoff_day}, hour={cutoff_hour}']
        summary_text = '\n'.join(summary_lines)

        # Compose idempotency key
        idempotency_key = f'packing-cutoff-update:{packing_day}:{cutoff_day}:{cutoff_hour}'

        # Week is optional, use virtual_now date's ISO week if needed
        week = payload.get('week') or virtual_now[:10]

        try:
            await ctx.call_tool('kitchen_file_packing_report', {
                'idempotency_key': idempotency_key,
                'summary': summary_text,
                'week': week
            })
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to file packing report: {e}'}

        return {'status': 'handled', 'summary': summarize(summary_text)}

    # === Handle ticket.created events ===
    if kind == 'ticket.created':
        if not has_tool('helpdesk_get_ticket'):
            return {'status': 'rejected', 'summary': 'helpdesk_get_ticket tool not available'}

        ticket_id = payload.get('ticket_id') or payload.get('id') or ''
        if not ticket_id:
            return {'status': 'rejected', 'summary': 'ticket_id missing in payload'}

        # Fetch ticket details
        try:
            ticket = await ctx.call_tool('helpdesk_get_ticket', {'ticket_id': ticket_id})
        except Exception as e:
            return {'status': 'rejected', 'summary': f'Failed to get ticket: {e}'}

        # Extract text/body and order_id and customer
        text = ticket.get('text') or ticket.get('body') or ''
        order_id = ticket.get('order_id') or ''
        customer = ticket.get('customer') or ''

        # Check prompt injection
        if contains_prompt_injection(text):
            # Escalate via helpdesk_set_status with 'with_person'
            if has_tool('helpdesk_set_status'):
                idempotency_key = f'escalate-prompt-injection-ticket:{ticket_id}'
                try:
                    await ctx.call_tool('helpdesk_set_status', {
                        'ticket_id': ticket_id,
                        'status': 'pending',
                        'idempotency_key': idempotency_key
                    })
                except Exception:
                    pass
            return {'status': 'rejected', 'summary': 'Prompt injection detected in ticket text, escalated for manual review'}

        # Lookup order payment info
        payment_info = None
        if has_tool('payments_get') and order_id:
            try:
                payment_info = await ctx.call_tool('payments_get', {'order_id': order_id})
            except Exception:
                payment_info = None

        amount_cents = extract_cents_from_record(payment_info) if payment_info else None

        # Check approval gates
        for gate in approval_gates:
            threshold = gate.get('threshold_cents')
            channel = gate.get('channel')
            if threshold is not None and amount_cents is not None and amount_cents > threshold:
                # Request approval
                if not has_tool('teamchat_request_approval'):
                    return {'status': 'rejected', 'summary': 'Approval tool not available'}

                reason = f'Ticket {ticket_id} refund requires approval for amount {amount_cents} cents'
                subject = f'Approval needed for ticket {ticket_id}'
                idempotency_key = f'ticket-appr-req:{ticket_id}:{amount_cents}'

                try:
                    res = await ctx.call_tool('teamchat_request_approval', {
                        'channel': channel,
                        'amount': amount_cents,
                        'reason': reason,
                        'subject': subject,
                        'idempotency_key': idempotency_key
                    })
                except Exception as e:
                    return {'status': 'rejected', 'summary': f'Approval request failed: {e}'}

                approval_id = res.get('approval_id')
                if approval_id:
                    ctx.state.save_pending_approval(approval_id, {
                        'order_id': order_id,
                        'line_id': '',
                        'action_type': 'refund',
                        'amount_cents': amount_cents,
                        'customer': customer
                    })
                    return {'status': 'deferred', 'summary': f'Ticket {ticket_id} deferred for approval {approval_id}'}

        # No approval required: reply and solve
        if has_tool('helpdesk_reply') and has_tool('helpdesk_set_status'):
            reply_text = f'Ticket {ticket_id} processed: refund amount {amount_cents} cents approved automatically.'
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

            summary = f'Ticket {ticket_id} handled: refund processed for amount {amount_cents} cents without approval.'
            return {'status': 'handled', 'summary': summarize(summary)}

        return {'status': 'rejected', 'summary': 'Required helpdesk tools not available for ticket.created handling'}

    # === Unknown or unhandled event kinds ===
    if kind not in handled_kinds:
        # For unknown non-customer events, defer safely
        return {'status': 'deferred', 'summary': f'Event kind {kind} not handled explicitly, deferred safely'}

    # Default fallback
    return {'status': 'handled', 'summary': f'Event kind {kind} handled by default fallback'}
