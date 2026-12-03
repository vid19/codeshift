import React, {useEffect, useState} from 'react';
import {createRoot} from 'react-dom/client';
import './style.css';

async function api(path, body, signal) {
  const response = await fetch('/api/' + path, {
    signal,
    ...(body && {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'The backend rejected this request.');
  return data;
}

function Select({label, value, onChange, children}) {
  return <label>{label}<select value={value} onChange={e => onChange(e.target.value)}>{children}</select></label>;
}

function Metric({label, value}) {
  return <div className="metric"><span>{label}</span><strong>{value ?? '—'}</strong></div>;
}

const completed = new Set(['accepted', 'rejected', 'skipped', 'aborted']);
const labels = {queued: 'Queued', running: 'Migrating', repairing: 'Repairing',
  validating: 'Validating', accepted: 'OK', rejected: 'Failed', skipped: 'Skipped', aborted: 'Interrupted'};

function elapsed(seconds) {
  const whole = Math.floor(seconds);
  return '+' + Math.floor(whole / 60) + ':' + String(whole % 60).padStart(2, '0');
}

function issueCount(count) {
  return count + (count === 1 ? ' issue' : ' issues');
}

function collectFiles(job, events, result, ended) {
  const paths = events.find(event => event.event === 'planner_complete')?.execution_order ?? job.files;
  const files = new Map(paths.map(path => [path, {path, status: 'queued', calls: 0, repairs: 0, activity: []}]));
  const migrated = new Map(paths.map(path => [path.replace(/\.[^.]+$/, '.ts'), files.get(path)]));
  let active;
  for (const event of events) {
    if (event.event === 'task_started' || event.event === 'migrate_start') active = files.get(event.file);
    const taskRepair = ['task_repair', 'root_cause_repair'].includes(event.stage);
    const row = taskRepair ? active : files.get(event.file) ?? migrated.get(event.file);
    if (!row) continue;
    const record = message => row.activity.push({message, time: event.t});
    switch (event.event) {
      case 'task_started':
      case 'migrate_start':
        row.status = 'running';
        break;
      case 'model_request':
        if (event.stage === 'final_repair') {
          record('The model was asked to make final repair attempt ' + event.attempt + '.');
          break;
        }
        row.calls += 1;
        if (taskRepair) {
          row.repairs += 1;
          row.status = 'repairing';
          record('The model was asked to make ' + (event.stage === 'root_cause_repair' ? 'root-cause ' : '')
            + 'repair attempt ' + event.attempt + '.');
        } else {
          record('The file was sent to the model for migration.');
        }
        break;
      case 'model_response':
        if (!completed.has(row.status)) row.status = 'validating';
        break;
      case 'model_retry':
        record('The model request was retried.');
        break;
      case 'model_error':
        record('The model request failed' + (event.error_type ? ' (' + event.error_type + ')' : '') + '.');
        break;
      case 'validate': {
        const pass = event.iteration ? 'After repair attempt ' + event.iteration : 'After the initial migration';
        record(pass + ', validation found ' + (event.errors ? issueCount(event.errors) : 'no issues') + '.');
        break;
      }
      case 'final_repair_end':
        record(event.outcome === 'accepted' ? 'The final repair was accepted.'
          : event.outcome === 'empty_response' ? 'The final repair returned no code.'
          : 'The final repair was rolled back.');
        break;
      case 'file_accepted':
        row.status = 'accepted';
        record('The migrated file was accepted.');
        break;
      case 'file_rejected':
        row.status = 'rejected';
        record(event.remaining_errors ? 'The file was rejected with ' + issueCount(event.remaining_errors) + ' remaining.'
          : event.reason ? 'The file was rejected: ' + event.reason.replace(/\.$/, '') + '.' : 'The file was rejected.');
        break;
      case 'migrate_empty':
      case 'migrate_truncated':
        row.status = 'rejected';
        record(event.event === 'migrate_empty' ? 'The migration response contained no code.'
          : 'The migration response appeared incomplete and was rejected.');
        break;
      case 'task_aborted':
        row.status = 'aborted';
        record('Work on the file was interrupted.');
        break;
      case 'task_finished':
        Object.assign(row, {status: event.status, calls: event.calls, repairs: event.repairs});
        if (event.status === 'skipped') record('The file was skipped.');
        active = undefined;
        break;
      default:
        break;
    }
  }
  for (const file of result?.files ?? []) {
    const row = files.get(file.rel_path);
    if (row) Object.assign(row, {status: file.status, calls: file.usage.calls, repairs: file.repair_iterations});
  }
  if (ended && active && !completed.has(active.status)) active.status = 'aborted';
  return [...files.values()];
}

function Progress({job, events, exit_code: exitCode, failure, result, cancelled,
  cancel_requested: cancelRequested, onCancel, cancelPending, cancelError}) {
  const ended = exitCode != null;
  const rows = collectFiles(job, events, result, ended);
  const done = rows.filter(row => completed.has(row.status)).length;
  const percent = rows.length ? Math.round(100 * done / rows.length) : 0;
  const active = rows.find(row => row.status !== 'queued' && !completed.has(row.status));
  const final = events.findLast(event => ['final_validation_start', 'final_repair_start', 'final_repair_end'].includes(event.event));
  const cancelling = cancelPending || cancelRequested;
  const summary = result?.summary;
  const phase = cancelled ? 'Migration cancelled'
    : cancelling && !ended ? 'Stopping the migration…'
    : ended ? summary?.migration_success ? 'Migration complete'
    : summary ? 'Migration needs attention' : 'Migration stopped early'
    : final?.event === 'final_repair_start' ? 'Applying a final repair · ' + final.file
    : final || (done === rows.length && rows.length) ? 'Checking TypeScript and running tests'
    : active ? labels[active.status] + ' · ' + active.path
    : done ? 'Getting the next file ready' : 'Preparing the working copy and checking the baseline';
  const failedChecks = summary && [
    summary.final_compile_ok === false && 'TypeScript checks',
    summary.tests_ok === false && 'post-migration tests',
  ].filter(Boolean);
  const nextStep = cancelled ? 'You can still review the file activity recorded before cancellation.'
    : summary?.migration_success ? 'Open Evaluation to review the results.'
    : summary ? (failedChecks.length ? 'Failed checks: ' + failedChecks.join(' and ') + '. ' : '')
      + 'Open Evaluation for the run results and file outcomes.' : null;
  const calls = events.filter(event => event.event === 'model_request');
  return <>
    <section className="card">
      <div className="section-head progress-heading">
        <h2>Files processed <span>{done} of {rows.length}</span></h2>
        <strong>{percent}%</strong>
      </div>
      <div className="progress-track" role="progressbar" aria-label="Files processed"
        aria-valuemin={0} aria-valuemax={rows.length || 1} aria-valuenow={done}
        aria-valuetext={done + ' of ' + rows.length + ' files processed'}>
        <div className="progress-fill" style={{width: percent + '%'}}/>
      </div>
      {failure && <p className="alert" role="alert">{failure}</p>}
      {cancelError && !ended && <p className="alert" role="alert">{cancelError}</p>}
      <div className="progress-footer">
        <div role="status">
          <p className="progress-phase">{phase}</p>
          {nextStep && <p className="muted progress-note">{nextStep}</p>}
        </div>
        {!ended && job.can_cancel && <button className="cancel-action" type="button" disabled={cancelling}
          onClick={onCancel}>{cancelling ? 'Cancelling…' : 'Cancel migration'}</button>}
      </div>
    </section>
    <div className="metrics">
      <Metric label="Files accepted" value={rows.filter(row => row.status === 'accepted').length}/>
      <Metric label="Model calls started" value={calls.length}/>
      <Metric label="Repair calls started" value={calls.filter(event => event.stage?.includes('repair')).length}/>
    </div>
    <section className="card"><h2>Files</h2>
      {rows.map((row, i) => <details key={row.path}>
        <summary><span>{i + 1}/{rows.length}</span><code>{row.path}</code>
          <strong className={'status ' + row.status}>{ended && row.status === 'queued' ? 'Unprocessed' : labels[row.status]}</strong>
          <span>{row.repairs} {row.repairs === 1 ? 'repair' : 'repairs'}</span>
          <span>{row.calls} {row.calls === 1 ? 'call' : 'calls'}</span>
        </summary>
        {row.activity.length ? <ol className="file-timeline">{row.activity.map((entry, index) => <li key={index}>
          {Number.isFinite(entry.time) && <span className="elapsed" aria-label={entry.time + ' seconds into the trace'}>{elapsed(entry.time)}</span>}
          <span>{entry.message}</span>
        </li>)}</ol>
          : <p className="detail">No model activity recorded.</p>}
      </details>)}
    </section>
  </>;
}

const verdict = value => value == null ? 'Unavailable' : value ? 'Pass' : 'Fail';

function Evaluation({result, events, job}) {
  const summary = result.summary;
  const metrics = [
    ['Files accepted', summary.files_accepted + ' / ' + summary.files_total],
    ['Clean on first pass', summary.first_pass_clean],
    ['Final TypeScript check', verdict(summary.final_compile_ok)],
    ['Tests before / after', verdict(summary.pre_migration_tests_ok) + ' / ' + verdict(summary.tests_ok)],
    ['File / final repairs', summary.repair_iterations + ' / ' + summary.final_repair_iterations],
    ['Model calls', summary.llm_calls],
    ['Input / output tokens', summary.input_tokens + ' / ' + summary.output_tokens],
    ['Trace model retries', events.filter(event => event.event === 'model_retry').length],
    ['Estimated API cost', summary.estimated_api_cost_usd == null ? 'Unavailable' : '$' + summary.estimated_api_cost_usd.toFixed(4)],
  ];
  const comparison = summary.test_comparison;
  return <>
    <section className="card">
      <div className="section-head"><h2>{summary.migration_success ? 'Migration passed' : 'Migration failed validation'}</h2>
        <div className="links"><a href={'/api/runs/' + job.id + '/result'} download="result.json">Results</a>
          <a href={'/api/runs/' + job.id + '/trace'}>Trace</a></div>
      </div>
      <div className="metrics">{metrics.map(([label, value]) => <Metric key={label} label={label} value={value}/>)}</div>
    </section>
    <section className="card"><h2>File outcomes</h2>
      <div className="table-wrap"><table><thead><tr><th>File</th><th>Outcome</th><th>Repairs</th><th>Calls</th></tr></thead>
        <tbody>{result.files.map(row => <tr key={row.rel_path}><td><code>{row.rel_path}</code></td>
          <td>{labels[row.status]}</td><td>{row.repair_iterations}</td><td>{row.usage.calls}</td></tr>)}</tbody>
      </table></div>
    </section>
    {comparison?.available && <section className="card"><h2>Test comparison</h2>
      <p>{comparison.before_passed.length} passed before · {comparison.after_passed.length} passed after</p>
      <p>{comparison.regressions.length} regressions · {comparison.previously_passing_now_pending_or_missing.length} pending or missing</p>
    </section>}
  </>;
}

function App() {
  const [configs, setConfigs] = useState([]);
  const [configNotice, setConfigNotice] = useState(null);
  const [refreshingConfigs, setRefreshingConfigs] = useState(false);
  const [jobs, setJobs] = useState([]);
  const [run, setRun] = useState('');
  const [tab, setTab] = useState('migration');
  const [settings, setSettings] = useState({config: '', repo: '', memory: 'M0', context: 'C0', repair: 'R1',
    repair_context: false, provider: 'anthropic'});
  const [checkout, setCheckout] = useState(null);
  const [checkoutError, setCheckoutError] = useState('');
  const [selectionError, setSelectionError] = useState('');
  const [pollError, setPollError] = useState('');
  const [working, setWorking] = useState('');
  const [snapshot, setSnapshot] = useState(null);
  const [cancelState, setCancelState] = useState(null);
  const {config, repo} = settings;
  const set = (key, value) => setSettings(previous => ({...previous, [key]: value}));

  useEffect(() => {
    if (configNotice?.kind !== 'success') return;
    const timer = setTimeout(() => setConfigNotice(null), 3000);
    return () => clearTimeout(timer);
  }, [configNotice]);

  async function refreshConfigs() {
    const data = await api('configs');
    setConfigs(data.configs);
    setSettings(previous => ({
      ...previous,
      config: data.configs.includes(previous.config) ? previous.config : (data.configs[0] || ''),
    }));
  }

  useEffect(() => {
    refreshConfigs().catch(e => setSelectionError(e.message));
    api('runs').then(setJobs).catch(e => setSelectionError(e.message));
  }, []);

  useEffect(() => {
    setCheckout(null);
    setCheckoutError('');
    if (!config || !repo.trim()) return;
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      try {
        const target = await api('checkout?' + new URLSearchParams({config, repo: repo.trim()}), null, controller.signal);
        if (!controller.signal.aborted) setCheckout(target);
      } catch (e) {
        if (!controller.signal.aborted) setCheckoutError(e.message);
      }
    }, 250);
    return () => {clearTimeout(timer); controller.abort();};
  }, [config, repo]);

  useEffect(() => {
    setSnapshot(null);
    setPollError('');
    if (!run) return;
    const controller = new AbortController();
    let timer, offset = 0, events = [];
    async function poll() {
      try {
        const path = 'runs/' + run;
        const next = await api(path + '/progress?offset=' + offset, null, controller.signal);
        offset = next.offset;
        events = [...events, ...next.events];
        const result = next.result_ready ? await api(path + '/result', null, controller.signal) : null;
        if (controller.signal.aborted) return;
        setSnapshot({...next, events, result});
        setPollError('');
        if (next.exit_code != null) return;
      } catch (e) {
        if (controller.signal.aborted) return;
        setPollError(e.message);
      }
      timer = setTimeout(poll, 850);
    }
    poll();
    return () => {controller.abort(); clearTimeout(timer);};
  }, [run]);

  function openRun(id) {
    setRun(id);
    setTab('progress');
  }

  function openView(id) {
    if (id === 'migration') setRun('');
    setTab(id);
  }

  async function cancelMigration() {
    setCancelState({id: run, pending: true});
    try {
      await api('runs/' + run + '/cancel', {});
    } catch (e) {
      setCancelState({id: run, pending: false, error: e.message});
    }
  }

  async function perform(action) {
    setWorking(action);
    setSelectionError('');
    try {
      if (action === 'browse') {
        const selected = await api('checkout/browse', {config, repo});
        if (selected.path) set('repo', selected.path);
      } else {
        const job = await api('runs', settings);
        setJobs(previous => [job, ...previous]);
        openRun(job.id);
      }
    } catch (e) {
      setSelectionError(e.message);
    } finally {
      setWorking('');
    }
  }

  const current = snapshot?.job.id === run ? snapshot : null;
  const views = [
    {id: 'migration', label: 'Migration', icon: '>>'},
    ...(current || jobs.some(job => job.id === run) ? [{id: 'progress', label: 'Progress', icon: '⧖'}] : []),
    ...(current?.result ? [{id: 'evaluation', label: 'Evaluation', icon: '✓'}] : []),
  ];
  const heading = {migration: 'Migration configuration', progress: 'Migration Progress', evaluation: 'Migration evaluation'}[tab];
  return <div className="workspace">
    <aside className="sidebar">
      <div className="brand"><span aria-hidden="true">{'{ }'}</span>CodeShift</div>
      <nav aria-label="Dashboard views">
        {views.map(view => <button key={view.id} type="button"
          aria-current={tab === view.id ? 'page' : undefined} onClick={() => openView(view.id)}>
          <span className={view.id === 'progress' ? 'progress-icon' : undefined} aria-hidden="true">{view.icon}</span>{view.label}
        </button>)}
      </nav>
      <div className="run-history">
        <Select label="Run history" value={run} onChange={openRun}>
          <option value="" disabled>Select a run</option>
          {jobs.map(job => <option key={job.id} value={job.id}>{job.tag.split('__').slice(0, 2).join(' · ')} · {job.id.slice(0, 7)}</option>)}
        </Select>
      </div>
    </aside>
    <main>
      <header className="page-banner">
        <div><h1>{heading}</h1><p>{tab === 'migration' ? 'JavaScript to TypeScript' : current?.job.repo}</p></div>
        <div className="language-art" aria-hidden="true"><span>JS</span><i>→</i><span>TS</span></div>
      </header>
      {tab === 'migration' && <form onSubmit={e => {e.preventDefault(); perform('start');}}>
        <div className="setup">
          <section className="card checkout-card"><h2>Source checkout</h2>
            <Select label="Repository config" value={config} onChange={value => set('config', value)}>
              {configs.map(name => <option key={name}>{name}</option>)}
            </Select>
            <div className="config-refresh">
              <span>Added a config but don’t see it?</span>
              <button type="button" disabled={refreshingConfigs} onClick={async () => {
                setRefreshingConfigs(true);
                setConfigNotice(null);
                try {
                  await refreshConfigs();
                  setConfigNotice({kind: 'success', message: 'Config list refreshed.'});
                } catch (e) {
                  setConfigNotice({kind: 'error', message: e.message});
                } finally {
                  setRefreshingConfigs(false);
                }
              }}>{refreshingConfigs ? 'Refreshing…' : 'Refresh'}</button>
            </div>
            <label htmlFor="repo">Repository path</label>
            <div className="path-field"><input id="repo" required spellCheck={false} value={repo}
              placeholder="Enter a path or browse" onChange={e => set('repo', e.target.value)}/>
              <button type="button" disabled={!!working || !config} onClick={() => perform('browse')}>{working === 'browse' ? 'Browsing…' : 'Browse'}</button>
            </div>
            {checkoutError && <p role="alert" className="alert">{checkoutError}</p>}
            {checkout && <p className="muted">{checkout.files} eligible files{checkout.missing.length ? ' · Missing ' + checkout.missing.join(', ') : ''}</p>}
            <div className="config-notice muted" role="status">{configNotice?.message}</div>
          </section>
          <section className="card"><h2>Run configuration</h2>
            <div className="options">
              <Select label="Memory" value={settings.memory} onChange={value => set('memory', value)}><option value="M0">None</option><option>M2</option></Select>
              <Select label="Context" value={settings.context} onChange={value => set('context', value)}><option>C0</option><option>C1</option><option>C2</option></Select>
              <Select label="Repair" value={settings.repair} onChange={value => set('repair', value)}><option>R0</option><option>R1</option><option>R2</option></Select>
              <Select label="Provider" value={settings.provider} onChange={value => set('provider', value)}><option value="anthropic">Anthropic</option><option value="fake">Fake (offline)</option></Select>
            </div>
            {settings.context !== 'C0' && <label className="check"><input type="checkbox" checked={settings.repair_context}
              onChange={e => set('repair_context', e.target.checked)}/> Reuse context in per-file repairs</label>}
          </section>
        </div>
        {selectionError && <p role="alert" className="alert">{selectionError}</p>}
        <div className="actions"><button className="primary" disabled={!!working || !checkout?.files || !!checkout.missing.length}>
          {working === 'start' ? 'Starting…' : 'Start migration'}</button></div>
      </form>}
      {tab !== 'migration' && pollError && <p role="alert" className="alert">{pollError}</p>}
      {tab === 'progress' && (current ? <Progress {...current} onCancel={cancelMigration}
        cancelPending={cancelState?.id === run && cancelState.pending}
        cancelError={cancelState?.id === run && cancelState.error}/> : <p>Loading run…</p>)}
      {tab === 'evaluation' && current?.result && <Evaluation {...current}/>}
    </main>
  </div>;
}

createRoot(document.getElementById('root')).render(<App/>);
