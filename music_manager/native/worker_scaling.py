"""Supervisor-local capacity decisions. No worker claims or resource reservations here."""
from collections import deque
import os
from pathlib import Path
import time

INTERVAL = 5
WINDOW = 30
DEMAND_SAMPLE = 8
PROVIDER_WAITS = ('Waiting for MusicBrainz', 'Waiting for identical MusicBrainz',
                  'Waiting for AcoustID', 'Waiting for identical AcoustID', 'Waiting for Cover Art Archive')
PROVIDER_IO = ('Contacting MusicBrainz', 'Contacting AcoustID')
AUDIO_WORK = ('FFmpeg', 'FLACCheck', 'Fingerprint audio sections', 'Calculate AcoustID fingerprint',
              'Exact lossless PCM fingerprint', 'Measure audio characteristics',
              'Sample spectral audio windows', 'Estimate tempo and key')
SPACE_WAITS = ('Waiting for free space', 'Waiting for other workers to release scratch')
CAPACITY_WAITS = PROVIDER_WAITS + SPACE_WAITS + ('Waiting for a publication conversion slot',)
# Max additions, minimum delay between additions, CPU utilization ceiling.
PROFILES = {'conservative': (1, 10, 75), 'balanced': (4, 5, 88), 'aggressive': (8, 5, 95)}


class Resources:
    def __init__(self):
        self.previous = None

    def sample(self):
        root = Path('/sys/fs/cgroup')
        result = dict(cpu_use=None, memory_use=None, memory_free=None)
        try:
            quota, period = (root / 'cpu.max').read_text().split()
            capacity = len(os.sched_getaffinity(0))
            if quota != 'max':
                capacity = min(capacity, int(quota) / int(period))
            result['cpu_capacity'] = capacity
            usage = int(dict(line.split() for line in (root / 'cpu.stat').read_text().splitlines())['usage_usec'])
            now = time.monotonic()
            if self.previous:
                then, baseline = self.previous
                if now > then and usage >= baseline and capacity > 0:
                    result['cpu_use'] = round((usage-baseline) / (10000 * (now-then) * capacity), 1)
            self.previous = now, usage
        except (AttributeError, OSError, KeyError, ValueError, ZeroDivisionError):
            self.previous = None
        try:
            limit = int((root / 'memory.max').read_text())
            used = int((root / 'memory.current').read_text())
            # Discount reclaimable inactive file cache on media-heavy workloads.
            stats = dict(line.split() for line in (root / 'memory.stat').read_text().splitlines())
            working = max(0, used - int(stats.get('inactive_file', 0)))
            if limit > 0:
                result.update(memory_use=round(100*working/limit, 1),
                              memory_free=max(0, limit-working)//1048576)
        except (OSError, ValueError):
            pass
        return result


def workload(storage, tasks):
    activity = storage.get('activity', {})
    labels = [item.get('label','') for item in activity.values()]
    providers = sum(s.startswith(PROVIDER_WAITS) for s in labels)
    requests = sum(s.startswith(PROVIDER_IO) for s in labels)
    # Activity overlays the current stage. Do not count an active wait as a
    # decoder or compare the labels of different attempts of the same job.
    audio = sum(task.get('label','').startswith(AUDIO_WORK)
                for pk, task in tasks.items()
                if activity.get(pk, {}).get('attempt') != task.get('attempt'))
    scratch = (any(s.startswith(SPACE_WAITS) for s in labels) or bool(storage.get('scratch_limit') and
                   storage['scratch'] >= storage['scratch_limit']))
    conversions = bool(storage.get('build_queue') and storage.get('build_limit')
                       and storage['builds'] >= storage['build_limit'])
    return dict(provider_waits=providers, provider_requests=requests, audio_workers=audio,
                scratch_blocked=scratch, conversions_full=conversions)


class Adaptive:
    """Use live admission for growth and longer, continuously busy windows for feedback."""
    def __init__(self):
        self.target = None
        self.policy = None
        self.samples = deque(maxlen=64)
        self.history = deque(maxlen=12)
        self.rate = self.learned = self.best_rate = None
        self.learned_until = self.cool_until = self.changed = 0
        self.idle_since = self.loaded_since = None
        self.changed_count = self.loaded_count = 0
        self.loaded_kinds = self.learned_kinds = None
        self.probe = self.wait_counts = None
        self.provider_probe = False
        self.last_provider_wait = None
        self.pressured = 0
        self.reason = ''
        self.constraint = ''
        self.action = ''

    def choose(self, config, busy, ready, signal, completed, pool_wait=0, *, now=None,
               relief=False, workload_kinds=(), draining=False, wait_counts=None, fresh_audio=False):
        now = time.monotonic() if now is None else now
        maximum = config['NUMBER_OF_WORKERS']
        automatic = config['ADAPTIVE_WORKERS']
        profile = config.get('ADAPTIVE_WORKER_PROFILE','balanced')
        step, spacing, cpu_cap = PROFILES[profile]
        enabled = automatic and maximum > 0
        policy = (enabled, profile, config.get('PAUSED_JOB_TYPES',''))
        starting = self.policy is None or not self.policy[0]
        reset = policy != self.policy
        if reset:
            self.policy = policy
            self.samples.clear()
            self.rate = self.best_rate = self.learned = None
            self.idle_since = self.loaded_since = None
            self.cool_until = self.pressured = 0
            self.changed, self.changed_count = now, completed
            self.probe = None
        waits = signal.get('provider_waits',0) + signal.get('provider_requests',0)
        if reset or self.last_provider_wait is None or now - self.last_provider_wait >= WINDOW:
            self.provider_probe = False
        if waits:
            self.last_provider_wait = now
        if self.learned and (now >= self.learned_until or self.learned > maximum):
            self.learned = self.best_rate = None
            self.probe = None
        # A wait can start and finish between supervisor samples. Do not bridge
        # those intervals or a gap in observations when measuring throughput.
        interrupted = (self.wait_counts != wait_counts or bool(self.samples and (
            now - self.samples[-1][0] > 2 * INTERVAL or completed < self.samples[-1][1])))
        self.wait_counts = wait_counts
        if interrupted:
            self.loaded_since = None
        self.samples.append((now,completed))
        while len(self.samples)>1 and self.samples[1][0] <= now-WINDOW:
            self.samples.popleft()
        elapsed = now-self.samples[0][0]
        count = max(0, completed-self.samples[0][1])
        self.rate = round(count*60/elapsed, 2) if elapsed >= 5 else None

        def decide(target, reason, constraint=''):
            old = self.target
            target = min(maximum, max(0,target))
            if old != target:
                self.changed, self.changed_count = now, completed
                self.loaded_since = None
            action = ('Starting' if old is None else 'Increasing' if target>old else
                      'Reducing' if target<old else 'Holding')
            if old != target or self.reason != reason or self.constraint != constraint or reset:
                self.history.appendleft(dict(at=int(time.time()), before=old, target=target,
                                            reason=reason, constraint=constraint, profile=profile if automatic else 'manual'))
            self.action, self.reason, self.constraint = action, reason, constraint
            self.target = target
            return target

        if not automatic or not maximum:
            return decide(maximum, 'Fixed worker count' if maximum else 'Worker limit is zero')
        if starting:
            return decide(min(2,maximum), 'Adaptive warm-up')
        target = self.target
        if target > maximum:
            return decide(maximum, 'Configured maximum reduced', 'Worker limit')
        if draining or busy > target:
            self.loaded_since = None
            return decide(target, 'Waiting for retiring workers to finish', 'Draining')
        if ready is None:
            self.loaded_since = None
            return decide(target, 'Waiting for a current queue sample', 'Demand unknown')
        if not ready and busy < target:
            self.loaded_since = None
            self.pressured = 0
            if self.idle_since is None:
                self.idle_since = now
            if now-self.idle_since >= WINDOW and target>1 and now-self.changed >= INTERVAL:
                self.probe = None
                return decide(max(1,busy,target-max(1,target//4)), 'Retiring unused slots', 'Low demand')
            return decide(target, 'No additional work ready', 'Low demand')
        self.idle_since = None
        cpu, io = signal.get('cpu'), signal.get('io')
        memory = signal.get('memory_use')
        issue = ''
        if pool_wait:
            issue = 'PostgreSQL connection wait'
        elif (memory is not None and memory >= 90) or (signal.get('memory') or 0) >= 5:
            issue = 'Memory pressure'
        elif cpu is not None and cpu >= 30:
            issue = 'CPU pressure'
        elif io is not None and io >= 15:
            issue = 'I/O pressure'
        elif signal.get('scratch_blocked'):
            issue = 'Scratch or free space'
        if issue:
            self.pressured += 1
            self.loaded_since = None
            self.cool_until = now + 15
            if self.pressured >= 2 and target>1:
                self.pressured = 0
                self.learned = self.best_rate = None
                self.probe = None
                return decide(target-max(1,target//4), 'Reducing after sustained contention', issue)
            return decide(target, 'Waiting for resource pressure to ease', issue)
        self.pressured = 0
        if not ready or busy < target:
            self.loaded_since = None
            return decide(target, 'Waiting for all slots to be busy with more jobs ready', 'Demand')
        if now < self.cool_until:
            self.loaded_since = None
            return decide(target, 'Allowing resources to settle', 'Recovery')
        if (signal.get('cpu_use') or 0) >= cpu_cap:
            self.loaded_since = None
            return decide(target, 'Holding at the profile CPU utilization threshold', 'CPU utilization')
        if signal.get('conversions_full'):
            self.loaded_since = None
            if not workload_kinds or set(workload_kinds)=={'publish'}:
                return decide(target, 'Publication conversions are queued', 'Conversion limit')
            step = 1
        if waits:
            self.loaded_since = None
            if waits*2 >= busy and not set(workload_kinds).intersection({'publish','metadata_update'}) and not relief:
                # Give newly queued local work one extra slot during a prolonged
                # provider backlog. Do not keep ramping on each heartbeat.
                if (fresh_audio and not self.provider_probe and target < maximum
                        and now-self.changed >= spacing and not signal.get('conversions_full')
                        and cpu is not None and cpu < 20 and io is not None and io < 10
                        and signal.get('cpu_use') is not None and signal['cpu_use'] < cpu_cap
                        and (memory is None or memory < 80)):
                    self.provider_probe = True
                    return decide(target+1, 'Adding one worker for local analysis during provider waits',
                                  'Provider waits')
                return decide(target, 'Provider work is occupying at least half the workers', 'Provider waits')
            step = 1
        if cpu is None or io is None:
            self.loaded_since = None
            if relief and target == busy == 1 and maximum >= 2:
                return decide(2, 'Adding a second worker during a long job')
            return decide(target, 'CPU or I/O pressure unavailable', 'Missing pressure data')

        # The rolling UI rate can span several targets. Learn from a separate
        # counter delta at one target under steady, comparable demand.
        headroom_limited = (memory is not None and memory >= 80) or cpu >= 20 or io >= 10
        kinds = frozenset(workload_kinds)
        if self.learned and self.learned_kinds != kinds:
            self.learned = self.best_rate = self.probe = None
        clean = not (interrupted or waits or signal.get('conversions_full') or headroom_limited)
        if not clean:
            self.loaded_since = None
        else:
            if self.loaded_since is None or self.loaded_kinds != kinds:
                self.loaded_since, self.loaded_count, self.loaded_kinds = now, completed, kinds
            duration = now - self.loaded_since
            finished = completed - self.loaded_count
            if duration >= WINDOW:
                self.loaded_since, self.loaded_count = now, completed
            if duration >= WINDOW and finished >= 3:
                rate = finished * 60 / duration
                if self.learned and target > self.learned and rate < self.best_rate * .9:
                    self.cool_until = now + 60
                    return decide(self.learned, 'Returning to a faster observed worker count', 'Throughput fell')
                if not self.learned or rate >= self.best_rate:
                    self.learned, self.best_rate, self.learned_kinds = target, rate, kinds
                    self.learned_until = now + 900
            # Allow the first growth step and completion-free ramps. Once
            # jobs are finishing, take at most one bounded intermediate sample.
            # A disrupted window never extends the hold.
            if not self.learned and 1 < target < maximum and (target > 2 or maximum == 3):
                if self.probe is None and completed > self.changed_count and duration < WINDOW:
                    self.probe = (target, self.loaded_since + WINDOW)
                if self.probe and self.probe[0] == target and now < self.probe[1]:
                    return decide(target, 'Measuring sustained throughput before adding workers')
        if target >= maximum:
            return decide(target, 'At the configured maximum', 'Worker limit')
        if now-self.changed < spacing:
            return decide(target, 'Waiting for the next growth step', 'Profile timing')
        learned = self.learned and target < self.learned
        growth = min(ready, step, maximum-target)
        if learned:
            growth = min(growth, self.learned-target)
        elif profile != 'aggressive':
            growth = min(growth, target)
        limit = 'Provider waits' if waits else 'Conversion limit' if signal.get('conversions_full') else ''
        if headroom_limited:
            growth = min(growth,1)
            limit = 'Limited resource headroom'
        if (clean and not self.learned and self.probe is None and target == 2
                and completed > self.changed_count and growth > 1 and target + growth == maximum):
            # A short ramp can otherwise jump directly from warm-up to the cap.
            growth -= 1
        return decide(target+growth, 'Reusing recent capacity' if learned else
                      'Adding capacity for ready jobs', limit)

    def telemetry(self):
        return dict(action=self.action, constraint=self.constraint, recommended=self.learned,
                    history=list(self.history), rate=self.rate)
