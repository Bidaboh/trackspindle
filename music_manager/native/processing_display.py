"""Display projections only. Never authorize a claim or mutation from a label."""
from . import queue
from .configuration import JOB_TYPES
from .models import Job


def job_policy(config):
    """Show the effective type policy independently of the global pause."""
    paused = set(config['PAUSED_JOB_TYPES'].split(','))
    return {
        'allowed': [label for kind, label in JOB_TYPES.items() if kind not in paused],
        'paused': [label for kind, label in JOB_TYPES.items() if kind in paused],
        'adoption_paused': 'adopt' in paused,
    }


def initial_adoption_pending(control):
    return (control.adoption_scanned and not control.adoption_error and
            queue.current_jobs().filter(kind='adopt', blocking_adoption=True,
                                        state__in=['queued', 'running', 'failed']).exists())


def processing_status(control, target=None, *, running=None, adoption_pending=None):
    """Use current job records for drain state, independent of slot heartbeats."""
    if control is None:
        return {'label': 'Status unavailable', 'tone': 'neutral'}
    if control.setup_phase == 'hold':
        label, tone = 'Waiting for first start', 'warning'
    elif control.setup_phase != 'ready':
        label, tone = 'Setup required', 'warning'
    elif control.paused:
        if running is None:
            running = Job.objects.filter(state='running').exists()
        label, tone = ('Paused · draining', 'warning') if running else ('Paused and drained', 'neutral')
    elif control.adoption_error:
        label, tone = 'Inventory error', 'danger'
    elif not control.adoption_scanned:
        label, tone = 'Waiting for inventory', 'warning'
    else:
        if adoption_pending is None:
            adoption_pending = initial_adoption_pending(control)
        if adoption_pending:
            label, tone = 'Initial adoption pending', 'warning'
        elif target is None:
            label, tone = 'Enabled · worker target unknown', 'neutral'
        elif target == 0:
            label, tone = 'No worker slots', 'warning'
        else:
            label, tone = 'Processing enabled', 'good'
    return {'label': label, 'tone': tone}
