import { useEffect, useRef, useState } from 'react';
import type { FormEvent, ReactNode } from 'react';
import './automation-console.css';

type Mode = 'manual' | 'assisted' | 'autonomous';
type Project = { enrollment: string | null; automation_mode: Mode; id: string; workspace: string; group_name: string; task_count: number; validated: number };
type Task = { id: string; objective: string; criteria: string[]; dependent: number; validation_state: string | null; display_status: string; reason: string | null; candidate_attempt_id: string | null; corrections: number | null };
type BatchTask = { id: string; objective: string; criteria: string[]; dependencies: string[]; fixture: string; paths?: string[]; validation?: string };
type BatchPolicy = { tasks: BatchTask[]; paths?: string[]; validation: string; correction_retries: number; max_turns?: number; max_intents?: number; mode?: Mode };
type Batch = { id: string; approval: string | null; fingerprint: string; policy: BatchPolicy };
type Decision = { task_id: string; attempt_id: string; request_id: string | number; category: string; candidate_digest: string; workspace_token: string; payload: { question?: string; questions?: { text: string; options: { label: string; description: string; value?: string }[] }[] } };
type Window = { used_percent: number; resets_at: string | null };
type Capacity = { group_id: string; state: string; blocker: string | null; next_check_at: number | null };
type Delivery = { task_id: string; attempt_id: string; commit_id: string | null; state: string; destination: string; integrated_tip: string | null; last_error: string | null };
type FixtureReview = { attempt: string; task: string; reviewer: string; verdict: string; hold: string | null; findings?: string | null };
type Enrollment = { state: string; fingerprint: string; scope: { baseline_commit: string; repository: string } };
type State = { managed_root: string; recovery: string | null; queue_project: string | null;
  automation: { mode: Mode; used_intents: number | null; max_intents: number | null; reviews: FixtureReview[] };
  mode: string; selected: string | null; projects: Project[]; tasks: Task[]; batches: Batch[]; inbox: Decision[];
  native_batch?: BatchPolicy | null; native_approval_bound?: boolean; native_turns_used?: number | null;
  running: boolean; active: string | null; runner: string; worker: { available?: boolean; account?: string; blockers?: string[]; included_confirmed?: boolean; windows?: { bucket_id: string | null; primary: Window | null; secondary: Window | null }[]; observed?: string };
  capacity: Capacity[]; deliveries: Delivery[]; activity: { task_id: string; kind: string; created_at: number; attempt_id: string | null }[];
  attempts: {id: string; task_id: string; phase: string; provider_outcome: string | null; turn_id: string | null; thread_id: string | null}[] };
type Validation = { status: string; exit_code: number | null; stdout: string; stderr: string };
type Candidate = { attempt: string; task: string; digest: string; scope: string[]; changed: string[]; base: string; diff: string; validation: Validation[] };
type Tab = 'Queue' | 'Decisions' | 'Delivery' | 'Activity';

const tabs: { name: Tab; icon: string }[] = [
  { name: 'Queue', icon: '☷' }, { name: 'Decisions', icon: '◇' }, { name: 'Delivery', icon: '↗' }, { name: 'Activity', icon: '◷' },
];
const sample: BatchTask[] = Array.from({ length: 10 }, (_, i) => ({
  id: 'T' + String(i + 1).padStart(2, '0'),
  objective: ['Choose the duration style', 'Normalize category labels', 'Check error handling', 'Verify empty input', 'Confirm output format', 'Review fixture defaults', 'Check whitespace', 'Verify zero values', 'Review edge cases', 'Confirm final status'][i],
  criteria: ['Set the fixture result to READY'], dependencies: [], fixture: i === 0 ? 'ask' : i === 2 ? 'correction' : 'success',
}));
const operatorLabels: Record<string, string> = {
  pending: 'Queued', validated: 'Validated', candidate: 'Awaiting validation', waiting_decision: 'Waiting for an answer',
  'waiting dependency': 'Waiting for prerequisite integration', needs_reconciliation: 'Prior turn must be reconciled',
  reconciliation: 'Prior turn must be reconciled', capacity_wait: 'Waiting for a fresh quota window',
  wait_interrupted: 'Waiting for the next quota check', account_capacity: 'Included usage exhausted',
  capacity_unknown: 'Fresh account allowance is unavailable', worker_locked: 'Worker execution is locked',
  slot_held: 'Execution lease is held', resume_binding_mismatch: 'The previous session could not be matched',
  approved_dispatch_budget_exhausted: 'Approved dispatch budget exhausted', leased: 'Active turn',
  independent_review_reject: 'Independent review rejected the candidate',
  independent_review_invalid: 'Independent review evidence did not verify',
  task_policy_hold: 'Project policy is holding this task', idle: 'Idle', paused: 'Paused',
};
const readable = (status: string) => operatorLabels[status] ?? status.replace(/_/g, ' ');
const modes: Record<Mode, string> = { manual: 'Manual', assisted: 'Assisted', autonomous: 'Autonomous' };
const blankEnrollment = { project: '', integration_branch: 'devo-integrated', max_tasks: 2, max_intents: 6, repository: '', workspace_root: '', baseline_branch: 'main', development_prefix: 'devo/task',
  paths: '', validation_argv: '', dependency_project_ids: '' };
const short = (id: string | null | undefined) => id ? id.slice(0, 10) : '—';
const time = (value: string | number | null | undefined) => value == null ? 'Awaiting telemetry' :
  new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(new Date(typeof value === 'number' ? value * 1000 : value));
async function api<T>(route: string, body?: object): Promise<T> {
  const reply = await fetch('/api/automation' + route, body === undefined ? undefined : {
    method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Devo-Operator': '1' }, body: JSON.stringify(body),
  });
  if (!reply.ok) {
    const error = await reply.json().catch(() => ({}));
    throw new Error(typeof error.detail === 'string' ? error.detail : 'Check the submitted values and try again.');
  }
  return reply.json() as Promise<T>;
}
function Status({ value }: { value: string }) {
  const tone = ['validated', 'published', 'ready', 'running', 'passed', 'integrated'].includes(value) ? 'good' :
    ['waiting_decision', 'waiting dependency', 'needs approval', 'parked', 'candidate'].includes(value) ? 'waiting' :
    ['failed', 'blocked', 'needs_reconciliation', 'reconciliation'].includes(value) ? 'bad' : '';
  return <span className={'op-status ' + tone}><i />{readable(value)}</span>;
}
function Card({ title, children, right }: { title: string; children: ReactNode; right?: ReactNode }) {
  return <section className="op-card"><div className="op-card-head"><h2>{title}</h2>{right}</div>{children}</section>;
}
function Quota({ name, window }: { name: string; window: Window | null | undefined }) {
  return <div className="op-quota"><div><span>{name}</span><strong>{window ? Math.max(0, 100 - window.used_percent) + '% left' : 'Unknown'}</strong></div>
    <div className="op-bar"><i style={{ width: Math.min(window?.used_percent ?? 0, 100) + '%' }} /></div>
    <small>{window ? window.used_percent + '% used · ' : ''}{window?.resets_at ? 'Resets ' + time(window.resets_at) : 'Reset time unavailable'}</small></div>;
}

export function AutomationConsole() {
  const [state, setState] = useState<State>();
  const [project, setProject] = useState(() => new URLSearchParams(location.search).get('project') ?? '');
  const [tab, setTab] = useState<Tab>('Queue');
  const [modal, setModal] = useState<'project' | 'tasks' | 'enrollment'>();
  const [automationMode, setAutomationMode] = useState<Mode>('assisted');
  const [enrollment, setEnrollment] = useState(blankEnrollment);
  const [preview, setPreview] = useState<Enrollment>();
  const [taskPaths, setTaskPaths] = useState('');
  const [dispatchBudget, setDispatchBudget] = useState(6);
  const [projectId, setProjectId] = useState('');
  const [inputMode, setInputMode] = useState<'single' | 'batch'>('single');
  const [taskId, setTaskId] = useState('');
  const [title, setTitle] = useState('');
  const [criteria, setCriteria] = useState('');
  const [dependencies, setDependencies] = useState('');
  const [batchText, setBatchText] = useState('');
  const [retry, setRetry] = useState(false);
  const [notice, setNotice] = useState('');
  const [error, setError] = useState('');
  const [loading, setLoading] = useState(false);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [candidate, setCandidate] = useState<Candidate>();
  const [checked, setChecked] = useState<Record<string, Candidate>>({});
  const [viewedTask, setViewedTask] = useState<string | null>(null);
  const [baseline, setBaseline] = useState('');
  const generation = useRef(0);
  const endpoint = '/state' + (project ? '?project=' + encodeURIComponent(project) : '');

  useEffect(() => {
    let active = true;
    async function refresh() {
      const ticket = ++generation.current;
      try { const fresh = await api<State>(endpoint); if (active && ticket === generation.current) setState(fresh); }
      catch (e) { if (active && ticket === generation.current) setError(String(e instanceof Error ? e.message : e)); }
    }
    void refresh();
    const interval = setInterval(refresh, 1800);
    return () => { active = false; clearInterval(interval); };
  }, [endpoint]);

  async function action(fn: () => Promise<unknown>, message: string) {
    if (loading) return;
    setLoading(true); setError(''); setNotice('');
    try {
      await fn();
      const ticket = ++generation.current;
      const fresh = await api<State>(endpoint);
      if (ticket === generation.current) setState(fresh);
      setNotice(message);
    } catch (e) { setError(e instanceof Error ? e.message : String(e)); }
    finally { setLoading(false); }
  }
  function choose(name: string) {
    setProject(name); setCandidate(undefined); setViewedTask(null); setChecked({}); setError('');
    const url = new URL(location.href);
    if (name) url.searchParams.set('project', name); else url.searchParams.delete('project');
    history.replaceState(null, '', url);
  }
  const activeProject = state?.projects.find(p => p.id === state.selected);
  const worker = state?.worker;
  const decisions = state?.inbox.filter(d => state.tasks.some(t => t.id === d.task_id)) ?? [];
  const pending = decisions.filter(d => ['requirement', 'implementation'].includes(d.category));
  const deliveries = state?.deliveries ?? [];
  const tasks = state?.tasks ?? [];
  const reviews = state?.automation.reviews.filter(r => r.hold) ?? [];
  const draftBatches = state?.batches.filter(b => !b.approval) ?? [];
  const reviewRequests = decisions.filter(d => d.category === 'review');
  const attentionDecisions = decisions.filter(d => ['approval', 'security', 'validation'].includes(d.category));
  const metrics = [
    ['Queued', tasks.filter(t => t.display_status === 'pending').length],
    ['Running', tasks.filter(t => t.display_status === 'running').length],
    ['Validated', tasks.filter(t => t.validation_state === 'passed').length],
    ['Awaiting review', reviewRequests.length],
    ['Published', deliveries.filter(d => d.state === 'published').length],
    ['Integrated', deliveries.filter(d => d.integrated_tip).length],
    ['Dependency blocked', tasks.filter(t => t.display_status === 'waiting dependency').length],
    ['Failed', tasks.filter(t => t.display_status === 'failed' || (t.display_status === 'candidate' &&
      ['failed', 'error', 'timed_out', 'interrupted'].includes(t.validation_state ?? ''))).length],
  ] as const;
  const integrationPending = deliveries.filter(d => d.state === 'published' && !d.integrated_tip).length;
  const attentionCount = pending.length + reviewRequests.length + attentionDecisions.length + draftBatches.length +
    integrationPending + reviews.length + Number(!!state?.recovery);
  const selected = state?.tasks.find(t => t.id === viewedTask);
  const quota = worker?.windows?.find(w => w.bucket_id === 'codex');
  const next = state?.capacity.find(x => x.group_id === activeProject?.group_name);
  const queueState = state?.running ? 'running' : 'paused';
  const native = state?.native_batch;
  const mode = activeProject?.automation_mode ?? 'assisted';
  const intentLimit = native?.max_turns ?? state?.automation.max_intents;
  const intentUsed = state?.native_turns_used ?? state?.automation.used_intents ?? 0;
  const enrolled = !!activeProject?.enrollment;
  const nativeArchive = native && !enrolled;
  const enrollmentBody = () => ({
    ...enrollment, mode: automationMode, correction_retries: retry && automationMode !== 'manual' ? 1 : 0,
    paths: enrollment.paths.split('\n').map(v => v.trim()).filter(Boolean),
    validation_argv: enrollment.validation_argv.split('\n').filter(v => v.trim()),
    dependency_project_ids: enrollment.dependency_project_ids.split(',').map(v => v.trim()).filter(Boolean),
  });
  const budgetSpent = native?.max_turns != null && (state?.native_turns_used ?? 0) >= native.max_turns;

  function submit(event: FormEvent) {
    event.preventDefault();
    if (modal === 'enrollment') {
      void action(async () => setPreview(await api<Enrollment>('/enrollment-plan', enrollmentBody())), '');
    } else if (modal === 'project') {
      void action(async () => { const response = await api<{ id: string }>('/projects', { id: projectId, mode: automationMode, confirm: true });
        choose(response.id); setModal(undefined); setProjectId(''); }, 'Disposable project registered.');
    } else if (activeProject) {
      void action(async () => {
        const tasks = inputMode === 'batch' ? JSON.parse(batchText) : [{ id: taskId, objective: title,
          criteria: criteria.split('\n').filter(v => v.trim()), dependencies: dependencies.split(',').map(v => v.trim()).filter(Boolean),
          ...(enrolled ? { paths: taskPaths.split('\n').map(v => v.trim()).filter(Boolean) } : {}) }];
        await api('/batches', { project: activeProject.id, tasks, correction_retries: retry && mode !== 'manual' ? 1 : 0,
          ...(enrolled ? { max_intents: dispatchBudget } : {}) });
        setModal(undefined); setTaskId(''); setTitle(''); setCriteria(''); setDependencies(''); setBatchText('');
      }, 'Task scope saved. Review it below before approving.');
    }
  }

  async function openCandidate(attempt: string) {
    if (loading) return;
    setCandidate(undefined);
    setTab('Delivery');
    await action(async () => {
      setCandidate(await api<Candidate>('/candidates/' + encodeURIComponent(attempt)));
    }, '');
  }

  return <div className="op-shell">
    <aside className="op-nav"><div className="op-brand"><span>◈</span><div><strong>Devo</strong><small>Operator Console</small></div></div>
      <div className="op-navbody"><label htmlFor="op-project">Project</label><select id="op-project" value={activeProject?.id ?? ''}
        onChange={e => choose(e.target.value)}><option value="" disabled>Select project</option>
        {state?.projects.map(p => <option key={p.id} value={p.id}>{p.id}</option>)}</select>
        <button className="op-secondary op-register" onClick={() => setModal('project')}>＋ Register fixture</button>
        <button className="op-secondary" onClick={() => {
          setPreview(undefined); setRetry(false);
          if (state?.managed_root) setEnrollment({ ...enrollment,
            workspace_root: state.managed_root.replace(/\\/g, '/') + '/' + crypto.randomUUID().replace(/-/g, '') });
          setModal('enrollment');
        }}>Enroll a local repo</button>
        <nav aria-label="Operator navigation">{tabs.map(item => <button key={item.name} className={tab === item.name ? 'active' : ''}
          onClick={() => setTab(item.name)} aria-current={tab === item.name ? 'page' : undefined}><span aria-hidden='true'>{item.icon}</span>{item.name}{item.name === 'Decisions' && attentionCount > 0 ? <b>{attentionCount}</b> : null}</button>)}</nav>
      </div>
      <div className="op-navfoot"><Status value={state?.mode === 'codex' ? 'Local Codex' : 'Fixture mode'} /><small>Local ledger</small></div>
    </aside>
    <main className="op-main">
      <header className="op-heading"><div><div className="op-breadcrumb">Workspace <span>/</span> {activeProject?.id ?? 'Projects'}</div>
        <h1>{tab === 'Queue' ? 'Development queue' : tab === 'Decisions' ? 'Attention inbox' : tab === 'Delivery' ? 'Review & delivery' : 'Execution activity'}</h1>
        <p>{tab === 'Queue' ? 'Approve task scope and follow work from dispatch to validation.' : tab === 'Decisions' ? 'Review approvals, delivery holds and questions tied to exact tasks.' : tab === 'Delivery' ? 'Inspect the exact candidate before approving fixture publication.' : 'Track attempts, delivery and recovery from the ledger.'}</p></div>
        <div className="op-actions"><button className="op-secondary" disabled={loading || !state || (!state.running && (budgetSpent || (enrolled &&
          (state.mode !== 'codex' || !state.native_approval_bound || !state.batches.some(b => b.approval)))))}
          onClick={() => void action(() => api('/queue', { running: !state?.running, project: activeProject?.id, confirm: true }), state?.running ? 'Future dispatches paused. An active turn can finish.' : 'Queue started.')}>{state?.running ? 'Pause queue' : mode === 'manual' ? 'Run one eligible task' : 'Start queue'}</button>
          {nativeArchive
            ? <button className="op-primary" disabled={loading || !!state?.batches.length}
                onClick={() => void action(() => api('/native-batch', { confirm: true }), 'Exact native batch submitted for approval.')}>Submit prepared batch</button>
            : <button className="op-primary" disabled={loading || (!enrolled && activeProject?.group_name !== 'operator-fixture') || (enrolled && !!state?.batches.length)} onClick={() => setModal('tasks')}>＋ Add tasks</button>}</div></header>
      {error ? <div className="op-message op-error" role="alert">{error}</div> : null}
      {notice ? <div className="op-message" role="status">{notice}</div> : null}
      <div className={'op-attention' + (attentionCount ? ' op-attention-needed' : '')}>
        <div><strong>{attentionCount ? 'Action required' : 'No operator action required'}</strong>
          <small>{state?.recovery ?? (attentionCount ? `${attentionCount} ${attentionCount === 1 ? 'item' : 'items'} in the attention inbox` :
            next?.blocker ? readable(next.blocker) : readable(state?.runner ?? 'Connecting'))}</small></div>
        {attentionCount > 0 && <button className="op-secondary" onClick={() => setTab('Decisions')}>Open inbox</button>}
      </div>
      <div className="op-grid">
        <div className="op-stack">
          {tab === 'Queue' && <>
            <div className="op-metrics op-mvp-metrics">{metrics.map(([label, value]) =>
              <div key={label} className="op-metric"><span>{label}</span><strong>{value}</strong></div>)}</div>
            <Card title="Task queue" right={<Status value={queueState} />}>
              {state?.tasks.length ? <div className="op-table-wrap"><table className="op-table"><thead><tr><th>Task</th><th>Status</th><th>Candidate</th></tr></thead>
                <tbody>{state.tasks.map(task => <tr key={task.id}><td><button className="op-textbutton" onClick={() => setViewedTask(viewedTask === task.id ? null : task.id)}><span>{task.id.split('/').pop()}</span>{task.objective}</button></td>
                  <td><Status value={deliveries.some(d => d.task_id === task.id && d.integrated_tip) ? 'integrated' : deliveries.some(d => d.task_id === task.id && d.state === 'published') ? 'published' : task.display_status} />{task.reason && <small className="op-reason">{readable(task.reason)}</small>}</td>
                  <td>{task.candidate_attempt_id ? <button className="op-link" disabled={loading} onClick={() => void openCandidate(task.candidate_attempt_id!)}>Inspect ↗</button> : '—'}</td></tr>)}</tbody></table></div>
                : <div className="op-empty">{nativeArchive ? 'Submit the prepared native batch to begin.' : activeProject ? 'Add one task or submit a batch to begin.' : 'Register a disposable project to begin.'}
                  {!activeProject && <button className="op-primary" onClick={() => setModal('project')}>Register project</button>}</div>}
            </Card>
            {selected && <Card title={selected.objective}><div className="op-detail">
              <p>{selected.criteria.join(' · ')}</p><p>Approved corrections used {selected.corrections ?? 0}</p>
              {selected.dependent > 0 && mode !== 'autonomous' && <div className="op-inline"><input aria-label="Verified integration commit" value={baseline} onChange={e => setBaseline(e.target.value)} placeholder="Verified integration commit" />
                <button className="op-secondary" disabled={loading || !baseline} onClick={() => void action(() => api('/baseline/' + selected.id, { commit: baseline, confirm: true }), 'Verified baseline approved.')}>Approve base</button></div>}</div></Card>}
            {state?.batches.map(batch => <Card title={batch.approval ? 'Approved task scope' : 'Task scope awaiting approval'} key={batch.id}
              right={<Status value={batch.approval ? 'ready' : 'needs approval'} />}><div className="op-detail">
              <p>{modes[batch.policy.mode ?? 'assisted']} · {batch.policy.tasks.length} tasks · {batch.policy.max_intents != null ? 'One bound file per task' : batch.policy.paths?.join(', ') ?? 'Bound file per task'} · {batch.policy.validation} · {batch.policy.correction_retries} correction retry</p>
              {batch.policy.max_intents != null && <p>{batch.policy.max_intents} total intents · Independent deterministic fixture review</p>}
              <code title={batch.fingerprint}>{short(batch.fingerprint)}</code>
              {(batch.policy.max_turns || batch.policy.max_intents) && <details><summary>Review task scopes</summary>
                {batch.policy.tasks.map(task => <div className="op-list" key={task.id}><span><strong>{task.id} {task.objective}</strong>
                  <small>{task.paths?.join(', ')} · {task.validation} · Dependencies {task.dependencies.join(', ') || 'none'}</small></span></div>)}
              </details>}
              {!batch.approval && !state.native_approval_bound && batch.policy.max_turns && <p>Owner approval is required for this fingerprint.</p>}
              {!batch.approval && <button className="op-primary" disabled={loading || (!!batch.policy.max_turns && !state.native_approval_bound)} onClick={() => void action(
                () => api('/batches/' + batch.id + '/approve', { fingerprint: batch.fingerprint, confirm: true }), 'Exact batch scope approved.')}>Approve scope</button>}</div></Card>)}
          </>}
          {tab === 'Decisions' && <>
            <Card title="Approvals and holds" right={<span className="op-count">{attentionCount - pending.length}</span>}>
              {draftBatches.length > 0 && <div className="op-list"><span>{draftBatches.length} batch scopes need approval</span><button className="op-link" onClick={() => setTab('Queue')}>Review scope</button></div>}
              {(reviewRequests.length > 0 || integrationPending > 0) && <div className="op-list"><span>{reviewRequests.length} candidates await review · {integrationPending} await integration</span><button className="op-link" onClick={() => setTab('Delivery')}>Review delivery</button></div>}
              {state?.recovery && <div className="op-list"><span>{state.recovery}</span><button className="op-link" onClick={() => setTab('Activity')}>Inspect attempt</button></div>}
              {attentionDecisions.map(d => <div className="op-list" key={d.attempt_id + d.request_id}><span><strong>{d.task_id}</strong><small>{d.payload.question ?? readable(d.category)}</small></span><button className="op-link" onClick={() => setTab('Activity')}>Inspect activity</button></div>)}
              {reviews.map(r => <div className="op-list" key={r.attempt}><span><strong>{r.task}</strong><small>{readable(r.hold ?? '')}</small></span><button className="op-link" onClick={() => void openCandidate(r.attempt)}>Inspect candidate</button></div>)}
              {attentionCount === pending.length && <div className="op-empty">No approvals or execution holds in this project.</div>}
            </Card>
            <Card title="Open questions" right={<span className="op-count">{pending.length}</span>}>
            {!pending.length && <div className="op-empty">No task questions are waiting for a response.</div>}
            {pending.map(d => { const key = d.attempt_id + ':' + d.request_id; return <div className="op-detail op-decision" key={key}>
              <strong>{d.task_id}</strong><p>{d.payload.questions?.map(q => q.text).join(' · ') ?? d.payload.question}</p>
              <small>Attempt {short(d.attempt_id)} · Workspace {short(d.workspace_token)}</small>
              <label htmlFor={key}>Scoped response</label><textarea id={key} rows={3} value={answers[key] ?? ''} onChange={e => setAnswers({ ...answers, [key]: e.target.value })} />
              {d.payload.questions?.flatMap(q => q.options ?? []).map(option => <button key={option.label} className="op-secondary" type="button" onClick={() => setAnswers({ ...answers, [key]: option.value ?? option.label })}>{option.label}</button>)}
              <button className="op-primary" disabled={loading || !answers[key]?.trim()} onClick={() => void action(() =>
                api('/answers', { attempt: d.attempt_id, request: d.request_id, workspace: d.workspace_token, digest: d.candidate_digest, answer: answers[key] }), 'Response recorded for the exact attempt.')}>Send response</button></div>; })}
          </Card></>}
          {tab === 'Delivery' && <>
            <Card title="Candidates" right={<span className="op-count">{Object.keys(checked).length} selected</span>}>
              {state?.tasks.filter(t => t.candidate_attempt_id).map(task => <div className="op-list" key={task.id}>
                <span><strong>{task.id}</strong><small>{task.objective}</small></span><button className="op-link" disabled={loading} onClick={() => void openCandidate(task.candidate_attempt_id!)}>Inspect exact diff ↗</button></div>)}
              {!state?.tasks.some(t => t.candidate_attempt_id) && <div className="op-empty">No candidates are ready to inspect.</div>}
            </Card>
            {candidate && mode === 'manual' && !candidate.validation.length && <button type="button" className="op-primary" disabled={loading}
              onClick={() => void action(async () => { await api('/validate/' + candidate.attempt, { confirm: true });
                setCandidate(await api<Candidate>('/candidates/' + candidate.attempt)); }, 'Formal validation recorded.')}>Run formal validation</button>}
            {candidate && <Card title={candidate.task + ' candidate'} right={<Status value={candidate.validation[candidate.validation.length - 1]?.status ?? 'candidate'} />}>
              <div className="op-detail"><p>{candidate.changed.join(', ')} · Base {short(candidate.base)} · Fingerprint <code title={candidate.digest}>{short(candidate.digest)}</code></p>
                <pre className="op-diff">{candidate.diff || 'No textual changes'}</pre>
                {candidate.validation.map((v, i) => <div className="op-validation" key={i}><Status value={v.status} /><pre>{[v.stdout, v.stderr].filter(Boolean).join('\n')}</pre></div>)}
                <label className="op-check"><input type="checkbox" disabled={!candidate.validation.some(v => v.status === 'passed')}
                  checked={!!checked[candidate.attempt]} onChange={e => { const next = { ...checked }; if (e.target.checked) next[candidate.attempt] = candidate; else delete next[candidate.attempt]; setChecked(next); }} /> I reviewed these exact bytes</label></div>
            </Card>}
            <button className="op-primary" disabled={loading || Object.keys(checked).length === 0} onClick={() => void action(async () => {
              const results = await api<{state: string; last_error: string | null}[]>('/publish', { candidates: Object.values(checked).map(c => ({ attempt: c.attempt, digest: c.digest })), confirm: true });
              if (results.some(row => row.state !== 'published')) throw new Error(results.find(row => row.state !== 'published')?.last_error ?? 'Publication requires reconciliation.');
              setChecked({});
            }, 'Trusted fixture publication verified.')}>Approve selected publication</button>
            <Card title="Published commits">
              {state?.deliveries.map(d => <div key={d.attempt_id} className="op-list"><span><strong>{d.task_id}</strong><small title={d.destination}>{d.destination}</small></span>
                <span><code title={d.commit_id ?? ''}>{short(d.commit_id)}</code><small>{d.integrated_tip ? 'Integrated ' + short(d.integrated_tip) : 'Awaiting integration'}</small></span>
                <Status value={d.state} /></div>)}
              {!state?.deliveries.length && <div className="op-empty">No delivery has been recorded for this project.</div>}
            </Card>
          </>}
          {tab === 'Activity' && <>
            <Card title="Execution attempts">
              {state?.attempts.map(a => <div className="op-list" key={a.id}><span><strong>{a.task_id} · {short(a.id)}</strong><small title={a.thread_id ?? ''}>Thread {short(a.thread_id)} · Turn {short(a.turn_id)}</small></span>
                <Status value={a.phase} />
                {a.phase === 'reconciliation' && <button className="op-secondary" disabled={loading} onClick={() => void action(() =>
                  api('/recover/' + a.id, { confirm: true }), 'Native stop verified. See the queue for the recovered task status.')}>Verify stop</button>}</div>)}
              {!state?.attempts.length && <div className="op-empty">No attempts in this project.</div>}
            </Card>
            <Card title="Activity">{state?.activity.map((row, i) => <div className="op-list" key={i}><span><strong>{readable(row.kind)}</strong><small>{row.task_id}</small></span><small>{time(row.created_at)}</small></div>)}
              {!state?.activity.length && <div className="op-empty">No project activity yet.</div>}</Card>
          </>}
        </div>
        <aside className="op-stack op-side">
          <Card title="Worker status" right={<span className={'op-dot ' + (worker?.available ? 'online' : '')} />}>
            <div className="op-detail">
              <strong>{state?.mode === 'codex' ? (worker?.available ? 'Codex connected' : 'Codex unavailable') : 'Disposable fixture'}</strong>
              <p>{state?.mode === 'codex' ? 'Dedicated Plus profile · Strict MXC' : 'Deterministic workflow preview'}</p>
              <div className="op-kv"><span>Queue</span><strong>{queueState}{state?.running && state.queue_project ? ' · ' + state.queue_project : ''}</strong><span>Runner</span><strong>{readable(state?.runner ?? 'connecting')}</strong>
                <span>Active attempt</span><strong>{short(state?.active)}</strong><span>Parked questions</span><strong>{pending.length}</strong></div>
              <p>{state?.mode === 'codex' ? (worker?.included_confirmed ? 'Included capacity confirmed' : 'Funding or capacity unverified') : 'Fixture quota shown below'}</p>
              <p>Project mode <strong>{modes[mode]}</strong></p>
              {intentLimit != null && <small>Dispatch budget {Math.max(0, intentLimit - intentUsed)} remaining · {intentUsed} used of {intentLimit}</small>}
              {budgetSpent && <small className="op-reason">The approved dispatch budget is exhausted.</small>}
              {worker?.blockers?.map(blocker => <small className="op-reason" key={blocker}>{readable(blocker)}</small>)}
            </div>
          </Card>
          <Card title="Usage windows"><div className="op-detail"><Quota name="Five-hour allowance" window={quota?.primary} /><Quota name="Weekly allowance" window={quota?.secondary} />
            <p className="op-next">{next?.next_check_at ? 'Next quota check ' + time(next.next_check_at) :
              next?.blocker ? readable(next.blocker) : 'Next action follows the ledger queue.'}</p></div></Card>
          <Card title="Workspace boundaries"><div className="op-detail">
            <p>{activeProject ? enrolled ? 'Managed copy of an existing Git repository' : 'Managed disposable Git worktrees' : 'Select a disposable project'}</p>
            {activeProject && <><p className="op-path" title={activeProject.workspace}>{activeProject.workspace}</p>
              <div className="op-kv"><span>Validation</span><strong>{activeProject.group_name === 'operator-fixture' ? mode === 'autonomous' ? 'Fixed per-task result' : 'Fixed result' : 'Pinned pilot harness'}</strong>
                <span>Publication</span><strong>Trusted fixture refs</strong></div></>}</div></Card>
        </aside>
      </div>
    </main>
    {modal && <div className="op-overlay"><form className="op-modal" onSubmit={submit} aria-label={modal === 'project' ? 'Register project' : modal === 'enrollment' ? 'Preview Git enrollment' : 'Add tasks'}>
      <h2>{modal === 'project' ? 'Register disposable project' : modal === 'enrollment' ? 'Preview Git enrollment' : 'Add tasks'}</h2>
      {modal !== 'tasks' && <label>Automation mode<select value={automationMode} onChange={e => { setAutomationMode(e.target.value as Mode); setPreview(undefined); }}>
        {Object.entries(modes).map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></label>}
      {modal === 'project' ? <><label>Project ID<input required pattern="[a-z][a-z0-9-]{1,39}" autoFocus value={projectId} onChange={e => setProjectId(e.target.value)} placeholder="timer-fixture" /></label>
        <p>Devo creates a local workspace with fixed result file boundaries and a registered validator.</p></> : modal === 'enrollment' ? <>
        <p>Import the pinned Git baseline into an isolated copy. The source checkout and its refs stay in place. Native execution has a separate exact batch approval.</p>
        {([
          ['project', 'Project ID', 'local-project'], ['repository', 'Local repository', 'E:/Projects/example'],
          ['workspace_root', 'Managed workspace directory', 'Use the suggested directory'],
          ['baseline_branch', 'Source baseline branch', 'main'], ['development_prefix', 'Local task branch prefix', 'devo/task'],
          ['integration_branch', 'Local integration branch', 'devo-integrated'],
        ] as const).map(([key, label, placeholder]) => <label key={key}>{label}<input required
          placeholder={placeholder} value={enrollment[key]} onChange={e => { setEnrollment({ ...enrollment, [key]: e.target.value }); setPreview(undefined); }} /></label>)}
        <div className="op-inline">
          <label>Task limit<input required type="number" min={1} max={20} value={enrollment.max_tasks}
            onChange={e => { setEnrollment({ ...enrollment, max_tasks: Number(e.target.value) }); setPreview(undefined); }} /></label>
          <label>Dispatch intent limit<input required type="number" min={1} max={80} value={enrollment.max_intents}
            onChange={e => { setEnrollment({ ...enrollment, max_intents: Number(e.target.value) }); setPreview(undefined); }} /></label>
        </div>
        {automationMode !== 'manual' && <label className="op-check"><input type="checkbox" checked={retry}
          onChange={e => { setRetry(e.target.checked); setPreview(undefined); }} /> Allow one validation correction per task</label>}
        <label>Approved paths<textarea required rows={2} placeholder="One repository-relative path per line" value={enrollment.paths}
          onChange={e => { setEnrollment({ ...enrollment, paths: e.target.value }); setPreview(undefined); }} /></label>
        <label>Validation command arguments<textarea required rows={3} placeholder={'python\n-I\n-B\nchecks.py'} value={enrollment.validation_argv}
          onChange={e => { setEnrollment({ ...enrollment, validation_argv: e.target.value }); setPreview(undefined); }} /></label>
        {preview && <div className="op-detail"><strong>Owner authorization required</strong>
          <p>Baseline <code title={preview.scope.baseline_commit}>{preview.scope.baseline_commit}</code></p>
          <p>Scope fingerprint <code title={preview.fingerprint}>{preview.fingerprint}</code></p>
          <button type="button" className="op-primary" disabled={loading} onClick={() => void action(async () => {
            const result = await api<{project: string}>('/enrollments', {scope: enrollmentBody(), fingerprint: preview.fingerprint, confirm: true});
            choose(result.project); setModal(undefined); setPreview(undefined);
          }, 'Isolated repository enrolled. Live execution is locked.')}>Authorize this local enrollment</button>
        </div>}
      </> : <>
        <div className="op-actions"><button type="button" className={inputMode === 'single' ? 'op-primary' : 'op-secondary'} onClick={() => setInputMode('single')}>Single task</button>
          <button type="button" className={inputMode === 'batch' ? 'op-primary' : 'op-secondary'} onClick={() => setInputMode('batch')}>Batch</button></div>
        {inputMode === 'single' ? <><label>Task ID<input required value={taskId} onChange={e => setTaskId(e.target.value)} /></label>
          <label>Objective<input required value={title} onChange={e => setTitle(e.target.value)} /></label>
          <label>Acceptance criteria<textarea required rows={3} value={criteria} onChange={e => setCriteria(e.target.value)} placeholder="One criterion per line" /></label>
          {enrolled && <label>Task file boundaries<textarea rows={2} required value={taskPaths} onChange={e => setTaskPaths(e.target.value)} /></label>}
          <label>Dependencies<input value={dependencies} onChange={e => setDependencies(e.target.value)} placeholder="Task IDs separated by commas" /></label></> :
          <><label>Batch JSON<textarea required rows={10} value={batchText} onChange={e => setBatchText(e.target.value)} placeholder='[{"id":"T01","objective":"Check output","criteria":["Return READY"],"dependencies":[]}]' /></label>
            {!enrolled && <button type="button" className="op-link" onClick={() => setBatchText(JSON.stringify(sample, null, 2))}>Load 10-task fixture</button>}</>}
        {enrolled && <label>Native dispatch intent limit<input type="number" required min={1} max={80} value={dispatchBudget}
          onChange={e => setDispatchBudget(Number(e.target.value))} /></label>}
        {mode !== "manual" && <label className="op-check"><input type="checkbox" checked={retry} onChange={e => setRetry(e.target.checked)} /> Allow one fixed-validation correction per task</label>}
      </>}
      {error && <p role="alert" className="op-error">{error}</p>}
      <div className="op-actions"><button type="button" className="op-secondary" onClick={() => setModal(undefined)}>Cancel</button>
        <button type="submit" className="op-primary" disabled={loading}>{modal === 'project' ? 'Register' : modal === 'enrollment' ? 'Verify local scope' : 'Save draft scope'}</button></div>
    </form></div>}
  </div>;
}
