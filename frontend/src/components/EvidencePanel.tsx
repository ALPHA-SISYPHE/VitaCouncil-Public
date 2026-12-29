import { useState } from 'react';
import { ArrowUpRight, BookOpen, Calculator, ChevronRight, MessagesSquare, Quote } from 'lucide-react';
import type { EvidenceItem, JudgmentNode } from '../types';
import { expertLabel, formatMoney } from '../utils';
import type { Delivery, HealthReference } from '../delivery';
import { ClinicOptions, referenceLink } from './CareEvidence';

export const flags: Record<string, string> = {
  HIGH_URIC_ACID:'尿酸偏高', HYPERGLYCEMIA:'血糖偏高', HYPERTENSION:'血压偏高', FATTY_LIVER:'脂肪肝风险',
  DYSLIPIDEMIA:'血脂异常', MILD_ANEMIA:'贫血风险', RENAL_OR_LIVER_ABNORMAL:'肝肾指标异常', THYROID_RISK:'甲状腺风险',
  KNEE_INJURY:'膝伤', ANKLE_SPRAIN:'踝扭伤', LUMBAR_STRAIN:'腰部劳损', SHOULDER_INJURY:'肩伤', LOW_SLEEP:'睡眠不足',
  DRUG_FOOD_CONFLICT:'药食冲突',
};
const sources = {
  USER_INPUT: {name:'用户提供', icon:Quote, checked:'来源已核对'},
  LOCAL_DB: {name:'本地资料', icon:BookOpen, checked:'资料已核对'},
  TOOL_CALC: {name:'计算与核对', icon:Calculator, checked:'记录已核对'},
  AGENT_CLAIM: {name:'专家引用', icon:MessagesSquare, checked:'引用已核对'},
};
const judgments = {
  PENDING:'待核对', DISPUTED:'有分歧', REJECTED:'未采纳', ADOPTED:'已采纳', STALE:'已失效', PRESERVED:'已保留',
};
const publications: Record<string, string> = {
  CMA_URATE_2024:'中华医学会内分泌学分会 · 高尿酸血症与痛风诊疗指南',
  NHC_URATE_2024:'国家卫生健康委 · 成人高尿酸血症与痛风食养指南',
  NHC_DIABETES_2023:'国家卫生健康委 · 成人糖尿病食养指南',
  CMA_BP_2025:'中华医学会杂志社 · 国家基层高血压防治管理指南',
  NHS_KNEE:'英国国民医疗服务体系 · 膝痛', NHS_SPRAIN:'英国国民医疗服务体系 · 扭伤和拉伤',
};
type Fields = Record<string, unknown>;
const record = (v: unknown): v is Fields => typeof v === 'object' && v !== null && !Array.isArray(v);
const number = (v: unknown): v is number => typeof v === 'number' && Number.isFinite(v);
const text = (v: unknown) => typeof v === 'string' ? v.trim() : '';
function decoded(value: string): unknown {
  if (!/^[{[]/.test(value.trim())) return null;
  try { return JSON.parse(value); } catch { return undefined; }
}

// Do not mount long raw payloads until explicitly opened. Original records stay intact.
export function RawRecord({value, label = '编号与原始记录'}: {value: unknown; label?: string}) {
  const [open, setOpen] = useState(false);
  const original = () => {
    if (record(value) && typeof value.snippet === 'string') {
      const {snippet, ...metadata} = value;
      return JSON.stringify(metadata, null, 2) + '\n\n原始内容\n' + snippet;
    }
    return JSON.stringify(value, null, 2);
  };
  return <details className="review-raw" onToggle={event => setOpen(event.currentTarget.open)}>
    <summary>{label}</summary>
    {open && <pre tabIndex={0}>{original()}</pre>}
  </details>;
}

export function Reference({item}: {item: HealthReference}) {
  const link = referenceLink(item);
  const label = {catalog:'本地核对资料', verified:'原文片段匹配', excerpt:'原文短引', unavailable:'未能读取原文', changed:'原文待复查', directory:'官方查询入口'}[item.status];
  if (!link || !label) return null;
  const checked = item.checked_at ? new Date(item.checked_at) : null;
  return <article className="review-source">
    <div className="review-meta"><span>{item.organization}</span>
      <span className="review-state" data-tone={item.previous ? '' : item.status === 'verified' || item.status === 'excerpt' || item.status === 'catalog' ? 'positive' : item.status === 'directory' ? '' : 'attention'}>{item.previous ? '历史资料 · 本轮未复核' : label}</span>
    </div>
    <a href={link} target="_blank" rel="noreferrer noopener" referrerPolicy="no-referrer">{item.title}<ArrowUpRight size={14} aria-hidden/></a>
    {(item.status === 'verified' || item.status === 'catalog') && item.summary && <p>{item.summary}</p>}
    {item.status === 'directory' && item.steps && <p>{item.steps}</p>}
    {item.status === 'excerpt' && <>
      <small>{[item.published_at && item.published_at + ' 发布', item.origin && '来源 · ' + item.origin]
        .filter(Boolean).join('　')}</small>
      {item.support && <p className="source-focus">{item.support}</p>}
      {item.locator && <small>原文位置 · {item.locator}</small>}
      <blockquote className="source-excerpt" cite={link}>{item.quote}</blockquote>
    </>}
    {item.scope && <small>{item.scope}</small>}
    {item.limitation && <small>{item.limitation}</small>}
    {item.status !== 'excerpt' && item.locator && <small>原文位置 · {item.locator}</small>}
    {checked && Number.isFinite(checked.getTime()) && <small>{item.previous ? '上次查询于' : '查询于'} {checked.toLocaleString('zh-CN')}</small>}
    <RawRecord value={item} label="资料编号与链接"/>
  </article>;
}

function profileValue(row: Fields) {
  const path = text(row.source_path);
  const value = row.source_value;
  if (path.startsWith('health_flags.') && typeof value === 'boolean') {
    return (flags[path.slice('health_flags.'.length)] ?? '健康标记') + (value ? ' · 已填写' : ' · 未勾选');
  }
  const lab = /^labs\.(\d+)(?:\.(value|unit|name))?$/.exec(path);
  if (!lab) return '';
  const label = '第 ' + (Number(lab[1]) + 1) + ' 项检验';
  if (record(value) && number(value.value))
    return (text(value.name) || label) + ' ' + value.value + ' ' + text(value.unit);
  if (number(value) || text(value))
    return label + ({value:'数值', unit:'单位', name:'名称'} as Record<string,string>)[lab[2] ?? 'value'] + ' ' + value;
  return '';
}

function CostCheck({row}: {row: Fields}) {
  const coverage = record(row.coverage) ? row.coverage : {};
  const amounts = Array.isArray(row.daily_costs) ? row.daily_costs.filter(record)
    .filter(d => number(d.total_cost_rmb) || number(d.known_cost_subtotal_rmb)) : [];
  return <>
    <p>{number(coverage.planned_meals) ? '记录了 ' + coverage.planned_meals + ' 个餐位。' : ''}
      {coverage.nutrition_complete === false ? '部分营养数据不完整。' : ''}餐位可包含外食或留空，估算小计不含未知费用。</p>
    {amounts.map((d,i) => {
      const full = number(d.total_cost_rmb) && d.all_slots_present === true;
      const amount = full ? d.total_cost_rmb : d.known_cost_subtotal_rmb;
      return <div className="review-cost" key={i}>
        <span>{text(d.date)}</span>
        <span>{full ? '全天' : '已知小计'} {formatMoney(number(amount) ? amount : null)}</span>
        {d.budget_passed === false && <strong>超预算</strong>}
      </div>;
    })}
  </>;
}

export function Evidence({item}: {item: EvidenceItem}) {
  const source = sources[item.source_type];
  if (!source?.icon || typeof item.snippet !== 'string' || typeof item.source_ref !== 'string')
    return <article className="review-evidence"><small>记录格式无法识别。</small><RawRecord value={item}/></article>;
  const Icon = source.icon;
  const valid = item.verification_status === 'VERIFIED';
  const invalid = item.verification_status === 'INVALID';
  const data = decoded(item.snippet);
  const row = record(data) ? data : {};
  let name = source.name;
  let content = null;
  if (invalid) {
    content = <small>这条依据已失效，不应用于当前判断。</small>;
  } else if (item.source_type === 'USER_INPUT') {
    const ref = item.source_ref;
    const original = ref === 'profile.raw_text' || ref.startsWith('conversation.user_input');
    name = original ? '用户原话' : '用户提供的资料';
    const value = original ? item.snippet : profileValue(row) || (data === null ? item.snippet : '');
    const label = ({'profile.age':'年龄', 'profile.daily_budget_rmb':'每日餐费预算',
      'profile.weight_kg':'体重'} as Record<string,string>)[ref];
    if (value) content = <p className="review-quote">{label && label + ' · '}{value}</p>;
  } else if (item.source_type === 'LOCAL_DB') {
    const title = publications[text(row.source_id)];
    const description = text(row.summary) || text(row.message) || text(row.verified_summary);
    const locator = text(row.locator) || text(row.source_locator);
    if (title || description || locator) content = <>
      {title && <b>{title}</b>}
      {description && <p>{description}</p>}
      {text(row.limits) && <small>适用范围 · {text(row.limits)}</small>}
      {locator && /[\u4e00-\u9fff]/.test(locator) && <small>资料位置 · {locator}</small>}
    </>;
  } else if (item.source_type === 'TOOL_CALC') {
    if (item.source_ref.startsWith('tool:report_boundary_signals')) {
      name = '原话核对';
      content = <p>{valid && row.grounded === true ? '已找到对应的用户原话。' : ''}
        此项只检查内容出处，不能证实医学结论。</p>;
    } else if (record(row.coverage) && Array.isArray(row.daily_costs)) {
      name = '餐单复算';
      content = <CostCheck row={row}/>;
    } else if (item.source_ref.endsWith('.standalone_delivery') && Array.isArray(data)) {
      name = '单餐估算';
      content = <p>单独记录了 {data.length} 项估算，不计入周餐单。</p>;
    } else if (item.source_ref.endsWith('.daily_plans.meals.cost_rmb')) {
      name = '餐费合计';
      content = <p>按申报金额相加，未核实价格来源。</p>;
    }
  } else if (item.source_type === 'AGENT_CLAIM') {
    if (item.source_ref.startsWith('nutritionist:')) name = '引用营养师的记录';
    if (item.source_ref.startsWith('risk_auditor:')) name = '引用风控专家的记录';
  }
  return <article className="review-evidence">
    <div className="review-meta"><b><Icon size={14} aria-hidden/>{name}</b>
      <span className="review-state" data-tone={valid ? 'positive' : invalid ? 'attention' : ''}>
        {valid ? source.checked : invalid ? '已失效' : '待核对'}
      </span>
    </div>
    {content ?? (data === null ? <p>{item.snippet}</p> : <small>可展开查看完整记录。</small>)}
    <RawRecord value={item}/>
  </article>;
}

function groupedClaims(nodes: JudgmentNode[]) {
  const groups = new Map<string, JudgmentNode[]>();
  for (const node of nodes) {
    const key = JSON.stringify([node.owner, node.artifact_version, node.status, node.claim.trim()]);
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key)!.push(node);
  }
  return [...groups.values()];
}

function Claims({groups, evidence}: {groups: JudgmentNode[][]; evidence: Map<string,EvidenceItem>}) {
  return groups.map(group => {
    const node = group[0];
    const ids = [...new Set(group.flatMap(row => row.evidence_ids))];
    const matches = ids.flatMap(id => evidence.get(id) ?? []);
    const missing = ids.length - matches.length;
    return <details className="review-claim" key={node.node_id}>
      <summary>
        <span className="review-meta">
          <span>{expertLabel(node.owner)} · 第 {node.artifact_version} 版</span>
          <span className="review-state">{judgments[node.status]}</span>
        </span>
        <span className="review-claim-text">{node.claim}<ChevronRight size={16} aria-hidden/></span>
        <small>{matches.length} 条可查依据{missing ? ' · ' + missing + ' 条暂缺' : ''}</small>
      </summary>
      {matches.map(item => <Evidence key={item.evidence_id} item={item}/>)}
      {!matches.length && <p className="fine-print">这条判断没有可回查的依据。</p>}
      <RawRecord value={group.length > 1 ? group : node} label="判断编号与原始记录"/>
    </details>;
  });
}

export function SourcePanel({result}: {result: Delivery}) {
  const byId = new Map(result.evidence.map(row => [row.evidence_id,row]));
  const linked = new Set(result.judgments.flatMap(node => node.evidence_ids));
  const rest = result.evidence.filter(item => !linked.has(item.evidence_id));
  const adopted = result.plan && new Set(result.plan.adopted_judgment_ids);
  const current: JudgmentNode[] = [];
  const past: JudgmentNode[] = [];
  const disputed: JudgmentNode[] = [];
  for (const node of result.judgments) {
    // 记录了来源不代表原话属实。旧版 detail 既可能是转述也可能是辨析，均不作专业判断展示。
    if (node.topic==='boundary.pseudoscience') {
      disputed.push(node);
      continue;
    }
    const included = adopted
      ? adopted.has(node.node_id) && ['ADOPTED','PRESERVED'].includes(node.status)
      : ['PENDING','ADOPTED','PRESERVED'].includes(node.status);
    (included ? current : past).push(node);
  }
  const articles = result.references.filter(item => !item.previous && item.status !== 'directory' && referenceLink(item));
  const shown = groupedClaims(current);
  const earlierClaims = groupedClaims(past);
  const earlier = result.references.filter(item => item.previous && item.status !== 'directory' && referenceLink(item));
  const directories = result.references.filter(item => item.status === 'directory' && referenceLink(item));
  return <div className="review-panel">
    <p className="info-note">展开判断可查看原话、资料或计算记录。核对仅限标明的内容，不能代替医生判断。</p>
    {!!result.estimates.length && <section>
      <h3 className="panel-title">本轮试算</h3>
      <p className="fine-print">按食材可食部和常见份量估算。费用按场景估价，未计入餐单或实际支出。</p>
      {result.estimates.map((row,i) => <article key={i} className="review-evidence">
        <div className="review-meta"><b>{({home:'在家做',canteen:'食堂',takeaway:'外卖',convenience:'便利店'} as Record<string,string>)[row.scene] || '单餐'} · {row.energy_kcal} 千卡</b>
          {row.cost_rmb != null && <span>约 {formatMoney(row.cost_rmb)}</span>}</div>
        {row.protein_g != null && <p>蛋白质 {row.protein_g} 克</p>}
        {row.ingredients.map((part, j) => <p key={j}>{part.name} {part.grams} 克
          <small>{part.basis} · SR28 {part.code}</small></p>)}
        {/^https:\/\//.test(row.source_url) && <a href={row.source_url} target="_blank" rel="noopener noreferrer">
          美国农业部 SR28 食物成分表 <ArrowUpRight size={14}/></a>}
      </article>)}
    </section>}
    {(!!current.length || (!result.estimates.length && !articles.length && !earlier.length && !disputed.length)) && <>
      <h3 className="panel-title">{adopted ? '本轮采纳的判断' : '本轮判断'} · {shown.length}</h3>
      {!current.length && <p className="fine-print">{adopted ? '暂无纳入最终方案的判断。' : '暂无可逐条回查的判断。'}</p>}
      <Claims groups={shown} evidence={byId}/>
    </>}
    {!!disputed.length && <section>
      <h3 className="panel-title">待核实的说法 · {disputed.length}</h3>
      <p className="fine-print">这里只核对说法的出处。请勿将转述当作医疗建议。</p>
      {disputed.map(node=>{
        const proofs = [...new Set(node.evidence_ids)].flatMap(id=>byId.get(id) ?? []);
        const originals = proofs.filter(item=>item.source_type==='USER_INPUT' && item.verification_status==='VERIFIED');
        const inactive = ['REJECTED','STALE'].includes(node.status);
        return <details className="review-claim" key={node.node_id}>
          <summary>
            <span className="review-meta">
              <span>{expertLabel(node.owner)} · 第 {node.artifact_version} 版</span>
              <span className="review-state" data-tone="attention">{inactive ? '已失效' : '请勿据此行动'}</span>
            </span>
            <span className="review-claim-text">{inactive ? '历史说法，仅供回查' :
              originals.length===1 ? '待核实原话「'+originals[0].snippet+'」' : '来源尚需核对'}<ChevronRight size={16} aria-hidden/></span>
          </summary>
          {proofs.filter(item=>item.source_type==='LOCAL_DB').map(item=><Evidence key={item.evidence_id} item={item}/>)}
          <RawRecord value={{node,proofs}} label="说法与来源记录"/>
        </details>;
      })}
    </section>}
    {!!articles.length && <section>
      <h3 className="panel-title">公开资料 · {articles.length}</h3>
      <p className="fine-print">以下是专家查阅的资料。短引只反映原文内容，是否适用于你，请结合答复中的说明判断。</p>
      {articles.map(item => <Reference key={item.id} item={item}/>)}
    </section>}
    {!!earlier.length && <details className="review-group">
      <summary>上轮查阅的资料 · {earlier.length} 条，本轮未复核</summary>
      <small>这里保留上次读取的原文和查询时间。如需最新情况，可请专家重新查阅。</small>
      {earlier.map(item => <Reference key={item.id} item={item}/>)}
    </details>}
    {!!directories.length && <details className="review-group">
      <summary>就医查询入口 · {directories.length}</summary>
      <small>仅提供查询指引，未查询余号或代为预约。</small>
      <ClinicOptions items={directories}/>
      {directories.filter(item => !item.kind).map(item => <Reference key={item.id} item={item}/>)}
    </details>}
    {!!past.length && <details className="review-group">
      <summary>未采纳或已失效的判断 · {earlierClaims.length}</summary>
      <small>仅供回查，不作为当前建议。</small>
      <Claims groups={earlierClaims} evidence={byId}/>
    </details>}
    {!!rest.length && <details className="review-group">
      <summary>其他依据 · {rest.length}</summary>
      {rest.map(item => <Evidence key={item.evidence_id} item={item}/>)}
    </details>}
  </div>;
}
