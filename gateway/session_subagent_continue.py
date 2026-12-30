"""Off-turn continuation shared by the session authority and the legacy RPC worker."""
import json


def rejected(subagent_id, error):
    return {'status': 'rejected', 'subagent_id': subagent_id, 'delegation_id': None, 'error': error}


def dispatch_continue(request, parent_agent, *, session_key, source, **routing):
    """Run in the live owner's profile scope. An RPC has no parent turn to join on pool exhaustion."""
    from gateway.session_context import clear_session_vars, set_session_vars
    from gateway.session_finite import finite_turn_scope
    from hermes_constants import get_hermes_home, profile_name_for_home
    from tools.approval_context import reset_current_session_key, set_current_session_key
    from tools.delegate_tool import _parent_live_home
    from tools.delegate_tool_continue import continue_subagent

    sub = request.subagent_id.strip()
    if parent_agent is None or not session_key:
        return rejected(sub, 'No live parent agent is attached. Send a message in this session first.')
    home = _parent_live_home(parent_agent)
    if home is None or home.resolve() != get_hermes_home().resolve():
        return rejected(sub, 'The live parent has no transcript store in this profile.')
    tokens = set_session_vars(session_key=session_key, session_id=parent_agent.session_id,
                              ui_session_id=request.session_id, source=source, cron_session='',
                              profile=profile_name_for_home(home) or 'default', **routing)
    approval = set_current_session_key(session_key)
    try:
        with finite_turn_scope(False):
            result = json.loads(continue_subagent(sub, request.text.strip(), parent_agent,
                                                  background=True, detached_only=True))
    finally:
        reset_current_session_key(approval)
        clear_session_vars(tokens)
    if result.get('error'):
        return rejected(sub, result['error'])
    return {'status': 'continued', 'subagent_id': sub, 'delegation_id': result.get('delegation_id'), 'error': None}
