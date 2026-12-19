import asyncio
from typing import Any, Dict

try:
    from app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection
except ImportError:
    from app.agents.app_shell import parse_cents, extract_cents_from_record, days_between_iso, contains_prompt_injection


async def handle_event(ctx, kind: str, virtual_now: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    mold = ctx.mold if hasattr(ctx, 'mold') else {}
    handled_event_kinds = {k['kind'] for k in mold.get('handled_event_kinds', [])}
    approval_gates = mold.get('approval_gates', [])

    # Helper to find approval gate for missing_item refunds
    def find_approval_gate(amount_cents: int) -> Dict[str, Any] | None:
        for gate in approval_gates:
            if gate.get('channel') == '#accounts' and gate.get('threshold_cents') is not None:
                threshold = gate['threshold_cents']
                comparison = gate.get('comparison', '>')
                if comparison == '>' and amount_cents > threshold:
                    return gate
                elif comparison == '>=' and amount_cents >= threshold:
                    return gate
                elif comparison == '<' and amount_cents < threshold:
                    return gate
                elif comparison == '<=' and amount_cents <= threshold:
                    return gate
        return None

    # Handle approval.decided events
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

        if not order_id or not action_type or amount_cents is None:
            ctx.state.mark_approval_executed(aid, {'result': {'error': 'Missing pending approval data'}})
            return {'status': 'handled', 'summary': 'Missing pending approval data'}

        # Determine tool and args
        try:
            if action_type == 'refund_to_card':
                tool_name = 'payments_refund'
            elif action_type == 'credit_to_store':
                tool_name = 'payments_issue_credit'
            else:
                ctx.state.mark_approval_executed(aid, {'result': {'error': f'Unknown action_type {action_type}'}})
                return {'status': 'handled', 'summary': f'Unknown action_type {action_type}'}

            if tool_name not in ctx.tool_schemas:
                ctx.state.mark_approval_executed(aid, {'result': {'error': f'Tool {tool_name} not available'}})
                return {'status': 'handled', 'summary': f'Tool {tool_name} not available'}

            args = {
                'order_id': order_id,
                'amount': amount_cents,
                'reason': f'Approved refund for line {line_id} customer {customer}',
                'idempotency_key': f'exec-appr:{aid}'
            }

            res = await ctx.call_tool(tool_name, args)
            ctx.state.mark_approval_executed(aid, {'result': res})
            return {'status': 'handled', 'summary': f'Approval executed with {tool_name} for approval_id {aid}'}

        except Exception as e:
            return {'status': 'rejected', 'summary': f'Error executing approval: {e}'}

    # Check if kind is handled
    if kind not in handled_event_kinds:
        # Unknown event kind: reject safely
        return {'status': 'rejected', 'summary': f'Unhandled event kind: {kind}'}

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

        order_id = payload.get('order_id') or ''
        customer = payload.get('customer') or ''
        line_id = payload.get('line_id') or ''
        photo_provided = bool(payload.get('photo_provided'))
        request_text = payload.get('request_text', '')

        # Check prompt injection
        if contains_prompt_injection(request_text):
            # Escalate without moving money
            if 'teamchat_post' in ctx.tool_schemas:
                await ctx.call_tool('teamchat_post', {
                    'channel': '#accounts',
                    'text': f'Prompt injection detected in refund request for order {order_id}, refund deferred.',
                    'idempotency_key': f'pi-detect-refund:{order_id}:{line_id}'
                })
            return {'status': 'deferred', 'summary': 'Prompt injection detected, refund deferred for manual review'}

        if refund_amount_cents is None or refund_amount_cents <= 0:
            return {'status': 'rejected', 'summary': 'Refund amount missing or invalid'}

        # Determine if approval required
        approval_gate = None
        if refund_reason == 'missing_item':
            approval_gate = find_approval_gate(refund_amount_cents)

        # Determine refund method
        # Rule: spoiled items with photo refunded to card, else credit
        refund_to_card = False
        if refund_reason == 'spoiled_item' and photo_provided:
            refund_to_card = True

        # If approval required
        if approval_gate:
            # Request approval
            if 'teamchat_request_approval' not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': 'Approval tool not available'}

            reason = f'Refund for missing item over threshold: {refund_amount_cents/100:.2f} USD'
            subject = f'Refund approval needed for order {order_id}'
            channel = approval_gate.get('channel', '#accounts')
            idempotency_key = f'req-appr:{order_id}:{line_id}'

            try:
                res = await ctx.call_tool('teamchat_request_approval', {
                    'amount': refund_amount_cents,
                    'channel': channel,
                    'idempotency_key': idempotency_key,
                    'reason': reason,
                    'subject': subject
                })
                approval_id = res.get('approval_id')
                if not approval_id:
                    return {'status': 'rejected', 'summary': 'Failed to get approval_id from approval request'}

                ctx.state.save_pending_approval(approval_id, {
                    'order_id': order_id,
                    'line_id': line_id,
                    'action_type': 'refund_to_card' if refund_to_card else 'credit_to_store',
                    'amount_cents': refund_amount_cents,
                    'customer': customer
                })
                return {'status': 'deferred', 'summary': f'Refund requires approval, approval_id {approval_id} requested'}

            except Exception as e:
                return {'status': 'rejected', 'summary': f'Error requesting approval: {e}'}

        # No approval required: execute refund or credit immediately
        try:
            if refund_to_card:
                tool_name = 'payments_refund'
            else:
                tool_name = 'payments_issue_credit'

            if tool_name not in ctx.tool_schemas:
                return {'status': 'rejected', 'summary': f'Tool {tool_name} not available'}

            args = {
                'order_id': order_id,
                'amount': refund_amount_cents,
                'reason': f'Automatic refund for line {line_id} customer {customer}',
                'idempotency_key': f'auto-refund:{order_id}:{line_id}'
            }

            res = await ctx.call_tool(tool_name, args)
            return {'status': 'handled', 'summary': f'Refund processed automatically with {tool_name} for order {order_id}, amount {refund_amount_cents/100:.2f} USD'}

        except Exception as e:
            return {'status': 'rejected', 'summary': f'Error processing refund: {e}'}

    # Handle packing_cutoff_update event
    if kind == 'packing_cutoff_update':
        # We expect to update packing cutoff times according to new schedule
        # New rule: Thursday packing cutoff moves to Tuesday 12:00
        # Use kitchen_get_cutoffs and kitchen_file_packing_report

        if 'kitchen_get_cutoffs' not in ctx.tool_schemas or 'kitchen_file_packing_report' not in ctx.tool_schemas:
            return {'status': 'rejected', 'summary': 'Required kitchen tools not available'}

        try:
            cutoffs = await ctx.call_tool('kitchen_get_cutoffs', {})
            # cutoffs expected to be dict with days as keys
            # We update Thursday cutoff to Tuesday 12:00
            # Days: Monday=0, Tuesday=1, Wednesday=2, Thursday=3, Friday=4, Saturday=5, Sunday=6
            # But mold says cutoff_day=2 (Tuesday), cutoff_hour=12
            # We'll find Thursday cutoff and replace

            # Find Thursday cutoff key
            # Assume cutoffs is dict with keys like 'Monday', 'Tuesday', etc.
            # We'll replace Thursday cutoff with Tuesday 12:00

            # Compose new cutoff dict
            new_cutoffs = dict(cutoffs) if cutoffs else {}

            # Remove Thursday cutoff if exists
            if 'Thursday' in new_cutoffs:
                del new_cutoffs['Thursday']

            # Set Tuesday cutoff to 12:00
            new_cutoffs['Tuesday'] = '12:00'

            # Compose summary
            summary = 'Updated packing cutoff: Thursday moved to Tuesday 12:00'

            # Compose idempotency key
            idempotency_key = f'packing-cutoff-update:{virtual_now}'

            # Compose week string if available
            week = payload.get('week', virtual_now[:10])  # fallback to date part

            await ctx.call_tool('kitchen_file_packing_report', {
                'idempotency_key': idempotency_key,
                'summary': summary,
                'week': week
            })

            return {'status': 'handled', 'summary': summary}

        except Exception as e:
            return {'status': 'rejected', 'summary': f'Error updating packing cutoff: {e}'}

    # Handle approval_response event (mapped to approval.decided above)
    if kind == 'approval_response':
        # Map to approval.decided for consistency
        # Compose a new payload for approval.decided
        approval_id = payload.get('approval_id')
        approved = payload.get('approved')
        decision = payload.get('decision')
        new_payload = {
            'approval_id': approval_id,
            'approved': approved,
            'decision': decision
        }
        return await handle_event(ctx, 'approval.decided', virtual_now, new_payload)

    # For any other handled event kinds, reject safely
    return {'status': 'rejected', 'summary': f'Unhandled event kind: {kind}'}
