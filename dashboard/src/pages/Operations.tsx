import { useState } from 'react';
import { Json, api, fmt, fmtAgo, fmtMoney, fmtSigned } from '../api';
import { Banner, Card, Empty, ErrorNote, KV, Level, OwnerBadge, Skeleton, Stat, StatusBadge, usePoll } from '../ui';

const EDGE: Record<string, { level: Level; text: string }> = {
  manual: { level: 'good', text: 'set in the policy' },
  observed: { level: 'good', text: 'seen in traffic' },
  declared: { level: 'warning', text: 'configured, no traffic seen' },
  stale: { level: 'warning', text: 'seen earlier, not recently' },
};
const SUITE: Record<string, string> = {
  live: 'Shop, as in the live runs', shop: 'Shop, mixed scenarios', load: 'Shop under heavy load, shared database', apps: 'Random other applications', heavy: 'Shop, sustained heavy load',
};

/** Rows of `[mean, low, high]`: a difference counts only when its 95% interval excludes 0. */
function Diff({ ci, base }: { ci?: number[]; base?: number }) {
  if (!ci) return <span className="muted">reference</span>;
  const clear = ci[1] > 0 || ci[2] < 0;
  const k = base ? 100 / base : 1;
  return (
    <span className={clear ? '' : 'muted'} title={`95% interval ${fmtSigned(ci[1] * k, 1)} to ${fmtSigned(ci[2] * k, 1)}`}>
      {fmtSigned(ci[0] * k, 1, base ? '%' : ' s')}{clear ? '' : ' (not clear)'}
    </span>
  );
}

function decisionText(d: Json): string {
  const why = (d.safety_reasons || []).filter((r: string) => r !== 'accepted').join(', ').replace(/_/g, ' ');
  const what = d.current_replicas === d.proposed_replicas ? `keep ${d.current_replicas}` : `${d.current_replicas} → ${d.proposed_replicas}${d.applied ? '' : ', not applied'}`;
  return why ? `${what}: ${why}` : what;
}

export function Operations({ app, live }: { app: string; live: Json }) {
  const { data, error } = usePoll<Json>(() => api.operations(app), 10000, [app]);
  const [suite, setSuite] = useState('live');
  if (!data) return error ? <ErrorNote error={error} what="Operations" /> : <div className="card p-5"><Skeleton h={90} /></div>;
  const { graph, recovery: rec, energy, evidence } = data;
  const services: Json[] = (live?.services || []).filter((s: Json) => s.eligible);
  const decided: Json[] = live?.operator?.last_decisions || [];
  const bench = evidence?.benchmark;
  const arms: [string, Json][] = Object.entries(bench?.suites?.[suite] || {});
  const base = bench?.suites?.[suite]?.hpa_default?.mean?.replica_hours;

  return (
    <div className="space-y-4">
      <ErrorNote error={error} what="Operations" />
      {data.errors?.map((e: string) => <ErrorNote key={e} error={e} what="Part of this page" />)}
      {rec?.problem && <Banner level="critical"><b>Autoscaling is at risk.</b> {rec.problem}.</Banner>}

      <div className="grid gap-3 grid-cols-2 lg:grid-cols-4">
        <Stat label="Recovery service" icon="shield" value={rec ? { active: 'Active', down: 'Down', not_installed: 'Not installed' }[rec.state as string] : '—'}
          level={rec?.state === 'active' ? 'good' : rec?.frozen?.length ? 'critical' : 'unknown'} sub={rec?.state === 'active' ? `leader ${rec.leader.holder}` : 'returns HPAs if the operator dies'} />
        <Stat label="Frozen HPAs" icon="layers" value={rec?.frozen?.length ?? '—'} sub={rec?.frozen?.length ? rec.frozen.map((f: Json) => f.service).join(', ') : 'every HPA has its own limits'} />
        <Stat label="Nodes needed" icon="layers" value={energy?.nodes_needed ?? '—'} sub={energy?.error || (energy?.nodes_needed != null ? `estimate on ${energy.instance_type}; ${energy.nodes_needed_at_minimum} at minimum replicas` : 'no services discovered')} />
        <Stat label="Node cost per hour" icon="clock" value={energy?.estimated_cost_per_hour != null ? fmtMoney(energy.estimated_cost_per_hour, energy.currency, 3) : '—'}
          sub={energy?.estimated_cost_per_hour != null ? 'estimate, not a bill' : 'set cost.nodes.price_per_hour in the policy'} />
      </div>

      <div className="grid gap-4 xl:grid-cols-2">
        <Card eyebrow="Ownership" title="Who scales each service">
          {services.length ? (
            <div className="overflow-x-auto scroll-thin"><table className="data w-full text-sm">
              <thead><tr><th>Service</th><th>Owner</th><th>Replicas</th><th>Last decision</th><th>Limited by</th></tr></thead>
              <tbody>{services.map((s) => {
                const d = decided.find((x: Json) => x?.service === s.name);
                return (
                  <tr key={s.name}><td>{s.name}</td><td><OwnerBadge owner={s.owner} compact /></td><td className="tnum">{s.ready_replicas}/{s.desired_replicas}</td>
                    <td className="text-xs">{d ? decisionText(d) : <span className="muted">no operator running</span>}</td>
                    <td className="text-xs">{d?.bottleneck ? <span title={d.bottleneck.reason}>{String(d.bottleneck.class).replace(/_/g, ' ')}</span> : '—'}</td></tr>
                );
              })}</tbody>
            </table></div>
          ) : <Empty icon="layers">No services discovered.</Empty>}
        </Card>
        <Card eyebrow="Recovery" title="Lease and recovery events">
          <div className="grid grid-cols-2 gap-3 text-sm mb-3">
            <KV k="Controller lease" v={rec?.controller_lease?.holder ? `${rec.controller_lease.holder}${rec.controller_lease.expired ? ' (expired)' : ''}` : 'free'} wrap />
            <KV k="Lease length" v={rec?.controller_lease ? `${rec.controller_lease.duration_seconds} s` : '—'} mono />
          </div>
          {rec?.events?.length ? (
            <ul className="text-sm space-y-2 max-h-64 overflow-y-auto scroll-thin">
              {rec.events.map((e: Json, i: number) => <li key={i}><span className="muted">{fmtAgo(e.ts ? Date.parse(e.ts) / 1000 : null)}</span> · {e.message}</li>)}
            </ul>
          ) : <Empty icon="shield" height={110}>No recovery has been recorded in this namespace.</Empty>}
        </Card>
      </div>

      <Card eyebrow="Discovered graph" title={`${graph?.edges?.length ?? 0} calls between ${graph?.services?.length ?? 0} services`}
        actions={graph?.by === 'dashboard' && !graph.used_for_control ? <StatusBadge level="unknown" label="shown only; this policy uses its own list" /> : undefined}>
        {graph?.edges?.length ? (
          <div className="overflow-auto max-h-80 scroll-thin"><table className="data w-full text-sm">
            <thead><tr><th>Caller</th><th>Callee</th><th>Evidence</th><th>Source</th><th>Calls/s</th></tr></thead>
            <tbody>{graph.edges.map((e: Json) => (
              <tr key={`${e.caller}>${e.callee}`}><td>{e.caller}</td><td>{e.callee}</td><td><StatusBadge level={EDGE[e.state]?.level || 'unknown'} label={EDGE[e.state]?.text || e.state} /></td>
                <td className="text-xs">{e.sources.join(', ') || '—'}</td><td className="tnum">{fmt(e.rate, 2)}</td></tr>
            ))}</tbody>
          </table></div>
        ) : <Empty icon="graph">No dependency has evidence yet. FlexaScale does not guess calls from service names.</Empty>}
        {graph?.unknown?.length > 0 && <p className="text-xs muted mt-3">No evidence of any dependency for: {graph.unknown.join(', ')}</p>}
      </Card>

      <Card eyebrow="Energy and cost" title="Measured where a tool is installed, otherwise unavailable">
        <div className="grid gap-4 sm:grid-cols-2 text-sm">
          <KV wrap k="Energy, last 15 min (Kepler)" v={energy?.kepler?.available ? `${fmt(energy.kepler.kwh * 1000, 2)} Wh` : <span className="muted">{energy?.kepler?.reason || '—'}</span>} />
          <KV wrap k="Node prices (OpenCost)" v={energy?.opencost?.available ? `${fmtMoney(energy.opencost.nodes_cost_per_hour)}/h, allocation, not an invoice` : <span className="muted">{energy?.opencost?.reason || '—'}</span>} />
        </div>
      </Card>

      <Card eyebrow="Benchmark v10 · simulation" title="Controllers on held-out episodes" pad={false}
        actions={bench ? <select className="field !w-auto !py-1.5 text-sm" aria-label="Workload" value={suite} onChange={(e) => setSuite(e.target.value)}>
          {Object.keys(bench.suites).map((s) => <option key={s} value={s}>{SUITE[s] || s}</option>)}</select> : undefined}>
        {bench ? (
          <div className="overflow-x-auto scroll-thin"><table className="data w-full text-sm tnum">
            <thead><tr><th>Controller</th><th>Replica-hours</th><th>vs default HPA</th><th>SLO violation (s)</th><th>vs default HPA</th><th>p95 (ms)</th></tr></thead>
            <tbody>{arms.map(([name, a]) => (
              <tr key={name}><td>{name}</td><td>{fmt(a.mean.replica_hours, 2)}</td><td><Diff ci={a.vs_default?.replica_hours} base={base} /></td>
                <td>{fmt(a.mean.slo_violation_s, 1)}</td><td><Diff ci={a.vs_default?.slo_violation_s} /></td><td>{fmt(a.mean.p95_ms)}</td></tr>
            ))}</tbody>
          </table><p className="text-xs muted px-5 py-3">{bench.n_per_suite} paired episodes per workload on the application twin. Simulated, not a live result. /slo: tuned for the lowest cost at the default HPA's SLO.</p></div>
        ) : <Empty icon="compare">The held-out benchmark has not been run.</Empty>}
      </Card>

      <Card eyebrow="Recovery tests" title={evidence?.recovery ? `${evidence.recovery.results.filter((r: Json) => r.passed).length} of ${evidence.recovery.results.length} failure scenarios passed` : 'Not run'}>
        {evidence?.recovery ? (
          <>
            <p className="text-xs muted mb-3">{evidence.recovery.when} · {evidence.recovery.environment}. Node failure has not been tested.</p>
            <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-3 text-sm">
              {evidence.recovery.results.map((r: Json) => (
                <div key={r.scenario} className="card-flat p-3 flex items-center justify-between gap-2"><span>{r.scenario.replace(/-/g, ' ')}</span>
                  <StatusBadge level={r.passed ? 'good' : 'critical'} label={r.fault_to_recovered_s != null ? `${fmt(r.fault_to_recovered_s, 1)} s` : r.passed ? 'passed' : 'failed'} /></div>
              ))}
            </div>
          </>
        ) : <Empty icon="shield">Run scripts/verify_recovery.py to record the failure tests.</Empty>}
      </Card>
    </div>
  );
}
