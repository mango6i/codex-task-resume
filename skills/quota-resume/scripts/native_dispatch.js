// Executed only by the native functions tool. Never starts an independent server.
const decode = (r, operation = 'Native tool') => {
  if (!r || r.isError) {
    const detail = r?.content?.filter(c => c.type === 'text').map(c => c.text).join(' ');
    throw Error(operation + ': ' + (detail || 'no result').replace(/\s+/g, ' ').slice(0, 600));
  }
  if (r.structuredContent) return r.structuredContent;
  if (Array.isArray(r.content)) {
    for (const c of r.content) if (c.type === 'text') {
      try { return JSON.parse(c.text); } catch (_) {}
    }
    throw Error(operation + ': JSON result unavailable');
  }
  return r;
};
// Only read operations may retry, once in this pass. Sends and reservations
// never go through this helper; uncertainty still prevents replay.
const readNative = async (operation, read, validate = value => value) => {
  for (let attempt = 0; attempt < 2; attempt++) {
    try { return validate(decode(await read(), operation)); }
    catch (error) {
      if (attempt === 1) throw Error(operation + ' failed after 2 read attempts: ' + String(error));
    }
  }
};
// PowerShell treats smart apostrophes as quote delimiters too. Only ASCII
// JSON/base64 enters command syntax; Unicode is reconstructed after parsing.
const asciiJson = value => JSON.stringify(value).replace(/[\u007f-\uffff]/g,
  ch => '\\u' + ch.charCodeAt(0).toString(16).padStart(4, '0'));
const quote = s => "'" + String(s).replace(/'/g, "''") + "'";
const pathArg = s => '(ConvertFrom-Json ' + quote(asciiJson(String(s))) + ')';
const encodePayload = value => {
  const data = asciiJson(value), alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/';
  let result = '';
  for (let i = 0; i < data.length; i += 3) {
    const a = data.charCodeAt(i), b = data.charCodeAt(i + 1), c = data.charCodeAt(i + 2);
    result += alphabet[a >> 2] + alphabet[((a & 3) << 4) | ((b || 0) >> 4)]
      + (i + 1 < data.length ? alphabet[((b & 15) << 2) | ((c || 0) >> 6)] : '=')
      + (i + 2 < data.length ? alphabet[c & 63] : '=');
  }
  return result;
};
const local = async (action, payload = {}) => {
  const cmd = '& ' + pathArg(config.python) + ' -X utf8 ' + pathArg(config.script)
    + ' --state ' + pathArg(config.state) + ' ' + action + ' --payload-base64 ' + quote(encodePayload(payload));
  if (cmd.length > 30000) throw Error('Local ' + action + ' input exceeds the Windows command limit');
  const max_output_tokens = ['plan', 'reserve', 'read-quota'].includes(action) ? 64000 : 4000;
  let r = await tools.exec_command({cmd, max_output_tokens});
  let output = r.output || '';
  // Collect this same process when the host yields during a slow quota read.
  // Starting the command again could duplicate a persistent operation.
  while (r.session_id != null && r.exit_code == null) {
    r = await tools.write_stdin({session_id: r.session_id, chars: '', yield_time_ms: 10000, max_output_tokens});
    output += r.output || '';
  }
  if (r.exit_code !== 0) throw Error('Local ' + action + ' failed (exit '
    + String(r.exit_code ?? 'unfinished') + '): ' + (output || 'no diagnostic output'));
  try { return JSON.parse(output); }
  catch { throw Error('Local ' + action + ' returned incomplete JSON'); }
};
const readQuota = async () => {
  try {
    let observedAt;
    const usage = await readNative('Live quota', () => {
      observedAt = Date.now()/1000;
      return tools.mcp__codex_app__get_usage_limits({});
    });
    return {usage, observedAt};
  } catch (nativeError) {
    try {
      const fallback = await local('read-quota');
      if (!fallback.usage || !Number.isFinite(fallback.observedAt)
          || Math.abs(Date.now()/1000-fallback.observedAt) > 90)
        throw Error('Fresh read-only quota unavailable');
      return fallback;
    } catch (error) {
      throw Error(String(nativeError) + '; read-only quota fallback: ' + String(error));
    }
  }
};
const report = {sent: [], skipped: [], failures: []};
const recorded = async target => {
    let observedAt;
    return await readNative('Recorded task status', () => {
      observedAt = Date.now()/1000;
      return tools.mcp__codex_app__wait_threads({
        targets: [{threadId: target.threadId, hostId: 'local'}], timeoutMs: 0});
    }, snapshot => {
      const matches = snapshot.polls?.filter(p => p.thread?.id === target.threadId) || [];
      const errors = snapshot.errors?.filter(e => !e.threadId || e.threadId === target.threadId) || [];
      if (matches.length !== 1 || errors.length) {
        const detail = errors.map(e => e.message).join('; ');
        throw Error(detail || 'Exact recorded native target unavailable');
      }
      return {poll: matches[0], observedAt};
    });
};
const age = Date.now()/1000 - config.plan?.plannedAt;
const plan = age >= -5 && age <= 15 ? config.plan : await local('plan');
const skippedEarly = new Set();
const confirmations = [];
const quotaFields = usage => {
  // Other model limits and account metadata do not belong on a command line.
  const {accountId, ordinaryUsageAllowed, rateLimitsByLimitId, rateLimits} = usage;
  const limit = plan.limitId || 'codex';
  const bucket = rateLimitsByLimitId && Object.keys(rateLimitsByLimitId).length
    ? rateLimitsByLimitId[limit] : rateLimits?.limitId === limit ? rateLimits : null;
  if (!bucket) return {accountId, ordinaryUsageAllowed};
  const {primary, secondary, individualLimit, spendControlReached, rateLimitReachedType} = bucket;
  return {accountId, ordinaryUsageAllowed, rateLimitsByLimitId: {
    [limit]: {primary, secondary, individualLimit, spendControlReached, rateLimitReachedType}
  }};
};
for (const target of plan.targets) {
  if (target.dueAt > Date.now()/1000) {
    skippedEarly.add(target.dueAt);
    continue;
  }
  let reservation, capturedTurnId;
  try {
    // Only this recorded target. No inventory scan, history read or task-text analysis.
    const [quota, snapshot] = await Promise.allSettled([
      readQuota(),
      recorded(target)
    ]);
    // Wait for both reads, including any persistent failure hold, before finish.
    if (quota.status === 'rejected') throw quota.reason;
    if (snapshot.status === 'rejected') throw snapshot.reason;
    const usage = quotaFields(quota.value.usage), poll = snapshot.value.poll;
    const clock = await tools.clock__curr_time({});
    const now = Date.parse(clock.current_time.replace(' UTC', 'Z').replace(' ', 'T'))/1000;
    const observedAt = Math.min(quota.value.observedAt, snapshot.value.observedAt);
    if (!Number.isFinite(now) || now-observedAt > 90 || observedAt-now > 5)
      throw Error('Native observation became stale while checking the target');
    capturedTurnId = poll.latestTurn?.id;
    // Never forward conversation text into the helper or model output.
    const thread = poll.thread, turn = poll.latestTurn || {};
    const flags = {polls: [{thread: {id: thread.id, hostId: thread.hostId, kind: thread.kind,
      archived: thread.archived, isSubagent: thread.isSubagent, parentThreadId: thread.parentThreadId,
      attachedThreadParentId: thread.attachedThreadParentId, ephemeral: thread.ephemeral,
      status: {type: thread.status?.type, activeFlags: thread.status?.activeFlags}},
      latestTurn: {id: turn.id, status: turn.status, startedAt: turn.startedAt,
      completedAt: turn.completedAt, error: {message: turn.error?.message,
        codexErrorInfo: typeof turn.error?.codexErrorInfo === 'string' ? turn.error.codexErrorInfo : undefined}},
      assistantPhase: poll.latestAssistantMessage?.phase}]};
    const payload = {threadId: target.threadId, windowKey: target.windowKey, turnId: target.turnId,
      captureId: target.captureId, timerId: plan.automationId, plannedAt: plan.plannedAt,
      wokeAt: plan.wokeAt, observedAt, usage, snapshot: flags};
    reservation = await local('reserve', payload);
    if (typeof reservation.prepareMessage === 'string') {
      const {prepareMessage, messageDigest} = reservation;
      reservation = await local('reserve', {...payload, messageDigest});
      if (reservation.prepareMessage !== undefined) throw Error('Saved prompt changed during verification');
      if (reservation.accepted && reservation.messageDigest === messageDigest) reservation.message = prepareMessage;
    }
    if (!reservation.accepted) {
      report.skipped.push(target.threadId);
      if (reservation.reason) report.failures.push({threadId: target.threadId, stage: 'check', reason: reservation.reason});
      continue;
    }
  } catch (error) {
    // Retain the candidate without repeated model wake-ups. Only a fresh
    // trusted work event for this exact turn can release the persistent hold.
    try {
      await local('defer', {threadId: target.threadId, turnId: target.turnId,
        captureId: target.captureId, timerId: plan.automationId,
        windowKey: target.windowKey, reason: String(error).slice(0, 600)});
    } catch (holdError) {
      report.failures.push({threadId: target.threadId, stage: 'defer', reason: String(holdError)});
    }
    report.failures.push({threadId: target.threadId, stage: 'check', reason: String(error)});
    continue;
  }
  let confirmed = false;
  try {
    if (reservation.threadId !== target.threadId || reservation.hostId !== 'local'
        || typeof reservation.message !== 'string' || !reservation.message.trim()) {
      throw Error('Invalid local reservation');
    }
    const r = await tools.mcp__codex_app__send_message_to_thread({threadId: reservation.threadId,
      hostId: reservation.hostId, prompt: reservation.message});
    const receipt = decode(r);
    confirmed = receipt.threadId === reservation.threadId && receipt.success !== false && !receipt.error
      && !receipt.errors?.length && (receipt.hostId === undefined || receipt.hostId === 'local');
  } catch (_) { /* Uncertain delivery is never retried. */ }
  try {
    await local('commit', {token: reservation.token, outcome: confirmed ? 'sent' : 'uncertain'});
  } catch (error) {
    report.failures.push({threadId: target.threadId, stage: 'commit', reason: String(error)});
    // A persisted reservation also prevents replay after an unconfirmed commit.
  }
  if (!confirmed) {
    report.failures.push({threadId: target.threadId, stage: 'send', reason: 'uncertain; do not retry'});
    continue;
  }
  // A slow post-delivery read must not hold up another target's preflight.
  // Each send is still serial and committed before the next reservation.
  const delivery = {threadId: target.threadId, title: target.title, running: false};
  report.sent.push(delivery);
  confirmations.push((async () => {
    try {
      const result = decode(await tools.mcp__codex_app__wait_threads({targets: [
        {threadId: target.threadId, hostId: 'local'}], timeoutMs: 0}));
      const matches = result.polls?.filter(p => p.thread?.id === target.threadId);
      const latest = matches?.length === 1 ? matches[0] : null;
      delivery.running = latest?.thread?.hostId === 'local' && latest.thread.status?.type === 'active'
        && latest.latestTurn?.status === 'inProgress' && Boolean(latest.latestTurn.id)
        && latest.latestTurn.id !== capturedTurnId && !result.errors?.length;
    } catch (_) {}
  })());
}
try {
  // A skipped target can become due while another target is being checked.
  const finish = () => local('finish', {skippedEarly: [...skippedEarly]});
  let final = await finish();
  const updateTimer = async args => {
    if (!args?.id || args.mode !== 'update' || args.id !== plan.automationId)
      throw Error('Recovery timer changed or missing. No new timer was created.');
    const result = decode(await tools.mcp__codex_app__automation_update(args));
    if (result.automationId !== args.id || result.success === false || result.error || result.errors?.length)
      throw Error('Unexpected timer receipt');
    return result;
  };
  if (final.action === 'pause') {
    const result = await updateTimer(final.arguments);
    await local('ack-pause', {id: result.automationId});
  } else if (final.action === 'rearm') {
    // At most two timing corrections, never a minute-by-minute model monitor.
    for (let attempt = 0; attempt < 3; attempt++) {
      const request = final.request;
      if (!request) throw Error('Recovery re-arm plan unavailable');
      const result = await updateTimer(request.arguments);
      try {
        await local('ack-arm', {id: result.automationId, dueAt: request.dueAt});
        break;
      } catch (error) {
        if (attempt === 2) throw error;
        final = await finish();
        if (final.action !== 'rearm') throw error;
      }
    }
  }
} catch (error) {
  report.failures.push({stage: 'schedule', reason: String(error)});
}
await Promise.all(confirmations);
return report;
