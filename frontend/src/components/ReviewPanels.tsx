import { AlertCircle, CircleHelp, Hospital, ListChecks } from 'lucide-react';
import type { ConflictSignal, DispatchEvent } from '../types';
import { expertLabel, formatDateLabel } from '../utils';
import { actionText, assignedTask, auditOf, readableStep, toolNames, type Audit, type Delivery } from '../delivery';
import { flags, RawRecord, Reference } from './EvidencePanel';
import { ClinicOptions, referenceLink, VisitSheet } from './CareEvidence';

const conflictNames: Record<string, string> = {
  PURINE_EXCEEDED:'嘌呤限制', GI_EXCEEDED:'升糖指数限制', BUDGET_EXCEEDED:'餐费超出预算',
  ENERGY_IMBALANCE:'能量目标待核对', INJURY_CONTRAINDICATION:'伤病与动作限制',
  SLEEP_CONFLICT:'睡眠时段冲突', SCHEDULE_COLLISION:'日程冲突', MISSING_CRITICAL_LAB:'缺少检查资料',
  PSEUDOSCIENCE_DETECTED:'说法待核实', OFF_TOPIC_DRIFT:'超出健康咨询范围',
};

// Format display text only. Neither scope nor execution status is derived from a message.
function readable(value: string) {
  const line = readableStep(value)
    .replace(/\b(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b/g, key =>
      ({Mon:'周一',Tue:'周二',Wed:'周三',Thu:'周四',Fri:'周五',Sat:'周六',Sun:'周日'} as Record<string,string>)[key])
    .replace(/\bv(\d+)\b/g, '第 $1 版');
  if (/^[{[]|[0-9a-f]{16,}|[a-zA-Z]+_[a-zA-Z_]+|[a-z]+\[\d+\]/i.test(line.trim())) return '';
  return line;
}

function Conflict({item}: {item:ConflictSignal}) {
  const lines = item.description.split('\n');
  const detail = lines.length > 1 && lines[0].startsWith('【餐次定位】') ? lines.slice(1).join('\n') : item.description;
  const why = readable(detail);
  const next = readable(item.suggested_resolution);
  return <article className="review-source">
    <div className="review-meta">
      <b>{conflictNames[item.code] ?? '待核对事项'}</b>
      <span>{expertLabel(item.raised_by)}</span>
    </div>
    {why && <p>{why}</p>}
    {next && <small>建议 · {next}</small>}
    <RawRecord value={item} label="问题编号与原始记录"/>
  </article>;
}

export function Notes({result}: {result:Delivery}) {
  const directories = result.references.filter(item => item.status === 'directory' && referenceLink(item));
  const general = directories.filter(item => !item.kind && (!item.region || item.region === '全国'));
  const local = directories.filter(item => !item.kind && item.region && item.region !== '全国');
  const labels = result.risk?.risk_flags ?? [];
  const conflicts = result.conflicts.filter(item => item.status !== 'RESOLVED');
  // 只折叠已完整显示在本页顶部的同一条正文，不能据相似字词删去独立就医提示。
  const stop = result.stopped ? result.plan?.exercise_stop : undefined;
  const clinic = stop ? result.clinic.filter(text => text.trim() !== stop.trim()) : result.clinic;
  const sections = [
    {label:'需要注意', icon:AlertCircle, items:result.redlines},
    {label:stop && clinic.every(text=>/就医|急诊/.test(text)) ? '就医提醒' : '还需确认', icon:CircleHelp, items:clinic},
    {label:'饮食限制', icon:ListChecks, items:result.risk?.contraindicated_foods ?? []},
    {label:'运动限制', icon:ListChecks, items:result.risk?.contraindicated_movements ?? []},
  ];
  const excluded = result.plan?.quarantine_notes.length ?? 0;
  return <div className="review-panel">
    {result.stopped && <p className="info-note caution">{stop ||
      '请优先处理安全提醒，原计划可能已不适用。'}</p>}
    {result.stopDetail && <p className="info-note caution">{result.stopDetail.notice}</p>}
    {!!labels.length && <section>
      <h3 className="panel-title">需要留意的情况</h3>
      <div className="flags">{labels.map(id => <span key={id}>{flags[id] ?? '其他提示'}</span>)}</div>
    </section>}
    {sections.map(({label,items,icon:Icon}) => items.length > 0 && <section key={label}>
      <h3 className="panel-title"><Icon size={15} aria-hidden/>{label}</h3>
      <ul className="notes">{items.map((item,i) => <li key={i}>{item}</li>)}</ul>
    </section>)}
    {!!conflicts.length && <section>
      <h3 className="panel-title">待处理问题 · {conflicts.length}</h3>
      {conflicts.map(item => <Conflict key={item.conflict_id} item={item}/>)}
    </section>}
    {excluded > 0 && <p className="info-note">有 {excluded} 条隔离或待确认记录，请结合已采纳的判断查看。</p>}
    {!sections.some(section => section.items.length) && !labels.length && !conflicts.length && !result.stopped &&
      !directories.length && !result.visitBrief &&
      <p className="info-note">本轮没有单列健康提醒。仍需结合个人情况核实。</p>}
    {result.stopDetail?.reference && <Reference item={result.stopDetail.reference}/>}
    {result.visitBrief && <VisitSheet brief={result.visitBrief}/>}
    {directories.length > 0 && <section>
      <h3 className="panel-title"><Hospital size={15} aria-hidden/>就医导航</h3>
      <p className="fine-print">可自行核对机构、科室或医师。未查询余号或代为预约。</p>
      <ClinicOptions items={directories}/>
      {local.map(item => <Reference key={item.id} item={item}/>)}
      {!!general.length && <details className="review-group" open={general.length === directories.length}>
        <summary>全国机构、医保与医师查询 · {general.length}</summary>
        {general.map(item => <Reference key={item.id} item={item}/>)}
      </details>}
    </section>}
    <p className="fine-print">风险提示不能代替诊断。如遇紧急情况，请及时联系当地急救服务。</p>
  </div>;
}

function Step({log}: {log:DispatchEvent}) {
  const request = ['INVOKE_EXPERT','REVISE_ARTIFACT','INCREMENTAL_REPLAN'].includes(log.action) && log.target_expert;
  const count = log.triggered_by_conflicts?.length;
  const reason = readable(assignedTask(log)) || (count && log.action === 'REVISE_ARTIFACT'
    ? '针对 ' + count + ' 项待处理问题请求调整。' : readable(log.reason));
  const state = !request ? '' : log.result_artifact_id ? '已返回结果'
    : log.outcome ? '未返回可用结果' : '暂无结果记录';
  const outcome = log.outcome && readable(log.outcome);
  return <li>
    <div className="review-meta">
      <b>{actionText(log)}</b>
      {state && <span className="review-state" data-tone={!log.result_artifact_id && log.outcome ? 'attention' : ''}>{state}</span>}
    </div>
    {reason && <p>{reason}</p>}
    {outcome && outcome !== reason && <small>{outcome}</small>}
    <RawRecord value={log} label="调度记录与编号"/>
  </li>;
}

type ToolStep = NonNullable<Audit['tool_trace']>[number] & {
  arguments?: {invalid_arguments?:unknown; arguments?:unknown};
  result?: {executed?:boolean};
};
const failureLabels = new Map([
  ['date','日期需核对'], ['slot','时段不可用'], ['exercise','动作需调整'],
  ['arguments','参数需核对'], ['state','当前无法修改'],
]);
function failureHint(step:ToolStep) {
  const codes = step.result?.failure_codes;
  if (!Array.isArray(codes)) return '';
  return [...new Set(codes.map(code => failureLabels.get(code)).filter(Boolean))].join('、');
}

function toolState(step: ToolStep): string {
  const {result,tool} = step;
  if (step.kind === 'invalid_tool_request' || result?.executed === false || step.arguments?.arguments === '未执行'
      || step.arguments?.invalid_arguments !== undefined) return '未执行';
  if (result == null) return '未记录结果';
  if (tool === 'search_health_references') {
    const labels: Record<string,string> = {verified:'原文片段匹配', excerpt:'已读取原文短引', unavailable:'未能读取原文',
      changed:'原文待复查', limited:'达到查询上限'};
    if (result.status && labels[result.status]) return labels[result.status];
  }
  const labels: Record<string,string> = {
    not_executed:'未执行', skipped:'已跳过', tool_error:'工具报错', rejected:'未采纳',
    blocked:'已阻止', needs_revision:'需要调整', unverified:'待核实', no_verified_observations:'没有可核实的观测',
    safety_priority:'优先处理安全提醒', red_flag:'触发安全提醒', unavailable:'暂不可用',
  };
  return labels[result.status ?? ''] ?? '已返回';
}

export function Activity({result}: {result:Delivery}) {
  const usage = result.usage as {llm_calls?:number;total_tokens?:number;usage_note?:string} | undefined;
  const timeline = <ol className="timeline">{result.logs.map(log => <Step key={log.step_index} log={log}/>)}</ol>;
  return <div className="review-panel">
    {result.logs.length > 0 && <section>
      <h3 className="panel-title">协作过程 · {result.logs.length} 步</h3>
      {result.coordination.length ? <>
        {result.coordination.map(row => <article className="resolved-time" key={row.id}>
          <strong>{formatDateLabel(row.date)} · {row.label}已错开固定日程</strong>
          <p>{expertLabel(row.raisedBy)}发现 {row.from} 有冲突，{expertLabel(row.changedBy)}将餐时改为 {row.to}。</p>
        </article>)}
        <details className="review-group"><summary>查看全部调度和复核记录</summary>{timeline}</details>
      </> : timeline}
    </section>}
    {result.results.length > 0 && <>
      <h3 className="panel-title">专家工具记录</h3>
      <p className="fine-print">“已返回”表示工具提供了结果。是否采纳，请查看本轮依据。</p>
    </>}
    {result.results.map(item => {
      const audit = auditOf(item);
      const calls = result.logs.length ? (item.token_usage as {llm_calls?:number} | undefined)?.llm_calls : undefined;
      const events = (Array.isArray(audit.tool_trace) ? audit.tool_trace : []).filter(row =>
        row && (row.kind === 'tool_call' || row.kind === 'invalid_tool_request' || (!row.kind && row.tool)));
      return <section className="review-tools" key={item.artifact_id}>
        <h4>{expertLabel(item.expert_id)} · 第 {item.artifact_version} 版</h4>
        {events.map((step,i) => {
          const state = [toolState(step), failureHint(step)].filter(Boolean).join(' · ');
          return <div className="tool-row" key={i}>
            <span>{toolNames[step.tool] ?? (step.kind === 'invalid_tool_request' ? '检查工具请求' : '专家工具')}</span>
            <small>{state}</small>
          </div>;
        })}
        {!events.length && <small>{calls === 0 ? '此版未请求模型，核对过程见调度记录。'
          : calls != null && calls > 0 ? '此版请求模型 ' + calls + ' 次，未留存工具明细。'
          : '本轮没有保留详细工具记录。'}</small>}
        {item.uncertainties?.length > 0 && <details className="review-group">
          <summary>限制和待核实项 · {item.uncertainties.length}</summary>
          {item.uncertainties.map((note,i) => <p key={i}>{note}</p>)}
        </details>}
        <RawRecord label="结果编号与工具状态" value={{
          artifact_id:item.artifact_id, revised_from:item.revised_from, artifact_version:item.artifact_version,
          tools:events.map(step => ({tool:step.tool, kind:step.kind, status:step.result?.status})),
        }}/>
      </section>;
    })}
    {!result.results.length && !result.logs.length && <p className="info-note">暂无本轮处理记录。</p>}
    {usage?.llm_calls != null && <p className="info-note">本轮模型请求 {usage.llm_calls} 次
      {usage.total_tokens != null && ' · 已记录 ' + usage.total_tokens.toLocaleString('zh-CN') + ' 个词元'}</p>}
  </div>;
}
