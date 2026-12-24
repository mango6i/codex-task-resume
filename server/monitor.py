"""Model-free checks while a native MCP connection is alive. Never sends messages."""
import os
import threading
import time
import uuid

import state as core
import hook
import account_follow


def tick(path, usage_provider=hook.read_usage, now=None):
    fixed_now = now
    now = time.time() if now is None else now
    if not path.exists():
        return
    token = uuid.uuid4().hex
    with core.locked(path):
        state = core.load(path)
        if not state['enabled'] and not (state['settings'].get('followCurrentAccount')
                and core.monitoring_requested(state) and state.get('authorization')):
            return
        if now-state.get('lastProbeAt', 0) < state['settings']['checkSeconds'] or now < state.get('probeLeaseUntil', 0):
            # All connected MCP hosts share one 20-second health indicator.
            # Throttled workers need not fsync the full ledger every five seconds.
            if not 0 <= now-state.get('serviceHeartbeatAt', 0) < 10:
                state.update(serviceHeartbeatAt=now, servicePid=os.getpid())
                core.atomic_write(path, state)
            return
        state.update(serviceHeartbeatAt=now, servicePid=os.getpid(),
                     probeToken=token, probeLeaseUntil=now+25, lastProbeAt=now)
        core.atomic_write(path, state)
    try:
        usage = usage_provider()
        usage = account_follow.reconcile(path, usage, usage_provider, fixed_now, token)
        with core.locked(path):
            # Hooks may have recorded newer activity during the network read.
            # Judge that activity against the current snapshot, not probe start.
            now = time.time() if fixed_now is None else fixed_now
            state = core.load(path)
            if state.get('probeToken') != token:
                return
            state['probeLeaseUntil'] = 0
            if state['enabled']:
                threads = core.runtime_threads(state, now)
                core.observe(state, {'observedAt': now, 'usage': usage, 'threads': threads}, now)
                state['lastLiveUsage'] = usage
                state['lastProbeError'] = None
                state['lastProbeSuccessAt'] = now
                state['lastProbeSource'] = 'connected_service'
            core.atomic_write(path, state)
    except Exception:
        with core.locked(path):
            state = core.load(path)
            if state.get('probeToken') == token:
                state['probeLeaseUntil'] = 0
                state['lastProbeError'] = 'Read-only quota unavailable; no send authorized.'
                core.atomic_write(path, state)


class Worker:
    def __init__(self, path):
        self.path = path
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self.thread.start()

    def run(self):
        while not self.stop_event.is_set():
            try:
                tick(self.path)
            except Exception:
                # A corrupt or inaccessible state must not break MCP transport.
                pass
            self.stop_event.wait(5)

    def close(self):
        self.stop_event.set()
        self.thread.join(timeout=20)
