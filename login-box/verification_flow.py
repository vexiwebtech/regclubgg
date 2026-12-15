"""Keep one optional login challenge open across new codes and resend commands."""
import time
from datetime import datetime, timezone


def publish(bot, animator_id, task_id, state):
    bot.update_animator_fields(animator_id, login_status='verification_required',
        worker_status='verification_required', session_active=False,
        current_bot_task_id=task_id, current_task='login_animator')
    if task_id:
        bot.update_bot_task_status(task_id, 'running', result={
            'verified': False, 'login_status': 'verification_required',
            'verification_status': 'pending', 'verification': state})


def service_resend(bot, animator_id, parent_task_id):
    """Claim only a resend explicitly linked to this active account and task."""
    for task in bot.pending_bot_tasks().get('tasks', []) or []:
        payload = task.get('payload') or {}
        if (task.get('action') != 'resend_login_code' or task.get('animator_id') != animator_id
                or payload.get('parent_task_id') != parent_task_id):
            continue
        if not bot.claim_bot_task(task['id']).get('success'):
            continue
        bot.update_bot_task_status(task['id'], 'running')
        if not bot.has_coordinates('login', ['login_resend_code']):
            bot.fail_bot_task(task['id'], 'Resend code coordinate has not been recorded')
            return None
        started = time.time()
        bot.click_coord('login', 'login_resend_code')
        bot.clear_dashboard_code(animator_id)
        return {'task_id': task['id'], 'started_at': started}
    return None


def complete(bot, animator, task_id=None):
    animator_id = animator['id']
    started = datetime.now(timezone.utc)
    stale_code, _ = bot.get_current_dashboard_code(animator_id)
    bot.clear_dashboard_code(animator_id)
    publish(bot, animator_id, task_id, {'state': 'awaiting_code', 'can_resend': True})
    if bot.click_dont_ask_again_on_device_if_visible():
        bot.focus_first_login_verification_code_box()
    deadline = time.monotonic() + bot.VERIFICATION_CODE_TIMEOUT_SECONDS
    attempted = set()
    submitted_at = None
    resend = None
    last_resend_at = 0
    last_state = None
    while time.monotonic() < deadline:
        state = bot.read_login_verification_state(since=submitted_at or bot._mitm_session_started)
        if state.get('state') == 'authenticated':
            return bot.verified_login_result(timeout=2)
        if resend:
            resend_state = bot.read_login_verification_state(since=resend['started_at'])
            if resend_state.get('state') == 'code_sent':
                bot.complete_bot_task(resend['task_id'], {'verified': True, 'verification_status': 'confirmed',
                                                         'verification': resend_state})
                publish(bot, animator_id, task_id, {'state': 'awaiting_new_code', 'can_resend': True})
                resend = None
            elif time.time() - resend['started_at'] > 15:
                bot.fail_bot_task(resend['task_id'], 'Resend click has no matching API confirmation',
                                 result={'verified': False, 'verification_status': 'unconfirmed'})
                resend = None
        if state.get('state') in ('code_rejected', 'code_expired', 'rate_limited'):
            marker = (state.get('state'), state.get('captured_at'))
            if marker != last_state:
                publish(bot, animator_id, task_id, {**state, 'can_resend': state['state'] != 'rate_limited',
                                                  'can_enter_new_code': True})
                bot.clear_dashboard_code(animator_id)
                # GGPass puts focus back into the first box after rejection.
                submitted_at = None
                last_state = marker
        if (task_id and resend is None and state.get('state') != 'rate_limited'
                and time.time() - last_resend_at >= 60):
            resend = service_resend(bot, animator_id, task_id)
            if resend:
                last_resend_at = time.time()
                publish(bot, animator_id, task_id, {'state': 'resend_requested', 'can_resend': False})
        code, timestamp = bot.get_current_dashboard_code(animator_id)
        if code and bot.dashboard_code_is_fresh(code, stale_code, timestamp, started):
            signature = (code, timestamp.isoformat() if timestamp else None)
            if signature not in attempted:
                attempted.add(signature)
                submitted_at = time.time()
                # Auto-submit occurs after the final digit. Never click Verify.
                bot.enter_login_verification_code(code)
                publish(bot, animator_id, task_id, {'state': 'checking_code', 'can_resend': False})
                bot.clear_dashboard_code(animator_id)
        time.sleep(3)
    if resend:
        bot.fail_bot_task(resend['task_id'], 'Verification session ended before resend confirmation',
                         result={'verified': False, 'verification_status': 'unconfirmed'})
    return {**bot.verified_login_result(), 'error_code': 'login_verification_timeout',
            'error': 'Verification ended without current authentication evidence'}
