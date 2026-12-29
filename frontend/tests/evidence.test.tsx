import { useEffect, useState, type ReactNode } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import { delivery, type Delivery, type HealthReference } from '../src/delivery';
import type { DispatchEvent, DrawerTab, EvidenceItem, ExpertResult, JudgmentNode, SessionSnapshot } from '../src/types';
import { WorkspaceDrawer } from '../src/components/WorkspaceDrawer';
import { Evidence, RawRecord, Reference, SourcePanel } from '../src/components/EvidencePanel';
import { makeTitle } from '../src/utils';
import { retainSingleStatus } from '../src/localHistory';

// Render the real drawer panels without a browser, viewport or portal.
vi.mock('antd', () => ({
  Grid: {useBreakpoint: () => ({lg:true})},
  Segmented: ({value}: {value:string}) => <span data-active={value}/>,
  Drawer: ({children}: {children:ReactNode}) => children,
}));

// Server rendering has no DOM effects. Observe only the two specific transitions below.
vi.mock('react', async importOriginal => {
  const react = await importOriginal<typeof import('react')>();
  return {...react, useState:vi.fn(react.useState), useEffect:vi.fn(react.useEffect)};
});

const parentId = 'risk_auditor_s23046df936e941dc99fb12833796aabc_v1';
function proof(source_type: EvidenceItem['source_type'], source_ref: string, snippet: string,
               verification_status: EvidenceItem['verification_status'] = 'VERIFIED'): EvidenceItem {
  return { source_type, source_ref, snippet, verification_status, created_by:'risk_auditor',
    evidence_id:parentId + '.' + source_ref };
}
const input = proof('USER_INPUT', 'conversation.user_input[0]', '这是合成用户原话。');
const rule = proof('LOCAL_DB', 'data/medical/rules.json#urate_screen', JSON.stringify({
  rule_id:'urate_screen', logic:{operator:'>='}, preconditions:['reported blood urate','recognized unit'],
  source_id:'CMA_URATE_2024', locator:'公开引言第 1 段', summary:'合成规则说明', limits:'适用限制示例',
}));
const calculation = proof('TOOL_CALC', 'tool:report_boundary_signals[0]',
  JSON.stringify({kind:'missing_critical_lab', grounded:true, rule_id:null}));
const node: JudgmentNode = {
  node_id:parentId + '.risk_0_assessment', owner:'risk_auditor', topic:'uric_acid.assessment',
  claim:'需要核实检查结果。', status:'ADOPTED', artifact_version:1,
  evidence_ids:[input.evidence_id, rule.evidence_id, calculation.evidence_id, 'not-available'],
};
const reference: HealthReference = {
  id:'hb_anemia_2025', organization:'湖北省卫生健康委员会', title:'检查资料科普',
  url:'https://wjw.hubei.gov.cn/bmdt/jkhb/spyy/202503/t20250317_5576709.shtml',
  scope:'仅限筛查', locator:'第 1 节', checked_at:'2026-12-24T05:00:00+00:00',
  status:'verified', summary:'仅限本次人工审阅过的段落。',
};
function specialist(audit:Record<string,unknown>={}): ExpertResult {
  return {
    expert_id:'risk_auditor', artifact_id:parentId, artifact_version:1, chat_message:'测试回复',
    structured_artifact:{assessment_metadata:audit}, evidences:[input,rule,calculation],
    judgments:[node], conflicts:[], uncertainties:[],
  };
}
function view(): SessionSnapshot {
  return {
    session_id:'example', mode:'dynamic', status:'completed', profile:{raw_text:'合成输入'},
    pending_clarification:null, artifacts:[specialist({health_references:[reference]})],
    judgments:[node], evidences:[input,rule,calculation], conflicts:[], dispatch_logs:[], events:[], condition_changes:[],
    final_plan:{risk_redlines:[], adopted_judgment_ids:[node.node_id], uncertainty_clinic_list:[],
      quarantine_notes:[], meal_plan:null, exercise_and_schedule:null, unresolved_conflicts:[], summary_markdown:''},
  };
}
function show(tab:DrawerTab, result:Delivery, historical=false) {
  return renderToStaticMarkup(<WorkspaceDrawer initialTab={tab} result={result} previous={null}
    historical={historical} status="completed" onClose={()=>{}} onDraft={()=>{}}/>);
}

describe('本轮依据', () => {
  it('待核实原话必须单列，不和相同内容的专业判断合并，不把出处匹配说成医学核实',()=>{
    const r=specialist();
    const record={...node,topic:'boundary.pseudoscience',node_id:'questionable',
      claim:'这只是群友的断言',evidence_ids:[input.evidence_id,calculation.evidence_id]};
    r.judgments=[node,record];
    const html=renderToStaticMarkup(<SourcePanel result={delivery(null,r)}/>);
    expect(html).toContain('待核实的说法');
    expect(html).toContain('请勿将转述当作医疗建议');
    expect(html).toContain('待核实原话「这是合成用户原话。」');
    expect(html).not.toContain(record.claim);
    expect(html.indexOf('待核实的说法')).toBeGreaterThan(html.indexOf(node.claim));
    record.evidence_ids=['missing'];
    const absent=renderToStaticMarkup(<SourcePanel result={delivery(null,r)}/>);
    expect(absent).toContain('来源尚需核对');
    expect(absent).not.toContain('待核实原话「');
    r.judgments=[{...record,status:'STALE'}];
    expect(renderToStaticMarkup(<SourcePanel result={delivery(null,r)}/>)).toContain('历史说法，仅供回查');
  });
  it('自动标题不复述检验读数，只有有服务端凭证的更正才停用相邻上一条风控答复',()=>{
    for(const reading of ['468 μmol/L','2.1 mg/dL','42 毫克每分升','1.10 mmol／L','42 µmol/l'])
      expect(makeTitle('想问 '+reading+'。')).toBe('体检报告解读');
    expect(makeTitle('每天 42 元，做 7 天安排')).toBe('每天 42 元，做 7 天安排');
    const rows:Parameters<typeof retainSingleStatus>[0]=['甲','甲答','乙','乙答','乙更正'].map((content,i)=>({
      id:String(i),content,createdAt:i, role:i%2?'expert':'user',expertId:i%2?'risk_auditor':undefined}));
    const result=specialist();
    expect(retainSingleStatus(rows,result)).toBe(rows);
    result.supersedes_previous_report=true;
    const changed=retainSingleStatus(rows,result);
    expect(changed.filter(row=>row.superseded).map(row=>row.id)).toEqual(['3']);
    expect(changed[3].reportReplaced).toBe(true);
    expect(rows[3].superseded).toBeUndefined();
    expect(retainSingleStatus(rows,{...result,expert_id:'nutritionist'})).toBe(rows);
  });
  it('只读试算可查看份量和金额，但不生成已发布的餐单', () => {
    const trial={scene:'convenience',energy_kcal:241.5,protein_g:8.96,cost_rmb:8.79,
      ingredients:[{name:'纯牛奶',grams:250,basis:'包装重量',code:'01077'}],
      source_url:'https://fdc.nal.usda.gov/'};
    const item:ExpertResult={expert_id:'nutritionist',artifact_id:'trial',artifact_version:1,
      chat_message:'选盒牛奶配水果。',structured_artifact:{planning_audit:{
        turn_outcome:'answer_only',trial_estimates:[trial],delivery_verified:false}},
      conflicts:[],evidences:[],judgments:[],uncertainties:[]};
    const data=delivery(null,item);
    const html=renderToStaticMarkup(<SourcePanel result={data}/>);
    expect(html).toContain('241.5');
    expect(html).toContain('8.79');
    expect(html).toContain('纯牛奶');
    expect(html).toContain('未计入餐单');
    expect(html).toContain('01077');
    expect(data.nutrition).toBeNull();
    expect(data.hasSchedule).toBe(false);
    expect(delivery(null,{...item,structured_artifact:{planning_audit:{
      turn_outcome:'rejected',trial_estimates:[trial]}}}).estimates).toEqual([]);
  });
  it('切换外部入口时同步当前选项卡，不沿用用户在抽屉内选中的过程页', () => {
    const select = vi.fn();
    vi.mocked(useState).mockReturnValueOnce(['process',select]);
    vi.mocked(useEffect).mockImplementationOnce((run,deps) => {
      expect(deps).toEqual(['source']);
      run();
    });
    show('source',delivery(view(),null));
    expect(select).toHaveBeenCalledWith('source');
  });

  it('展开原始依据后才显示记录编号、定位和未改写的内容，收起后移除', () => {
    const toggle = vi.fn();
    const raw = {...input,snippet:'<script>untrusted()</script>'};
    vi.mocked(useState).mockReturnValueOnce([false,toggle]);
    const entry = RawRecord({value:raw});
    entry.props.onToggle({currentTarget:{open:true}});
    expect(toggle).toHaveBeenLastCalledWith(true);
    vi.mocked(useState).mockReturnValueOnce([true,toggle]);
    const details = renderToStaticMarkup(<RawRecord value={raw}/>);
    expect(details).toContain(raw.evidence_id);
    expect(details).toContain(raw.source_ref);
    expect(details).toContain('&lt;script&gt;untrusted()&lt;/script&gt;');
    expect(details).not.toContain('<script>');
    entry.props.onToggle({currentTarget:{open:false}});
    expect(toggle).toHaveBeenLastCalledWith(false);
    expect(renderToStaticMarkup(<RawRecord value={raw}/>)).not.toContain(raw.evidence_id);
  });

  it('用户原话、规则范围和计算记录分别说明，缺失依据不能凑数，原始编号按需加载', () => {
    const html = show('source', delivery(view(),null));
    expect(html).toContain('data-active="source"');
    expect(html).toContain('3 条可查依据 · 1 条暂缺');
    expect(html).toContain(input.snippet);
    expect(html).toContain('用户原话');
    expect(html).toContain('合成规则说明');
    expect(html).toContain('适用限制示例');
    expect(html).toContain('公开引言第 1 段');
    expect(html).toContain('此项只检查内容出处，不能证实医学结论');
    expect(html).toContain('判断编号与原始记录');
    expect(html).toContain('编号与原始记录');
    expect(html).not.toContain(parentId);
    expect(html).not.toMatch(/source_ref|operator|preconditions|grounded|data\/medical|<pre/);
  });

  it('结构化资料标记清楚，不补造单位或已确诊的说法', () => {
    const lab = proof('USER_INPUT','profile.labs.0.value', JSON.stringify({source_path:'labs.0.value',source_value:438}));
    const label = proof('USER_INPUT','profile.health_flags.KNEE_INJURY',
      JSON.stringify({source_path:'health_flags.KNEE_INJURY',source_value:true}));
    const html = renderToStaticMarkup(<><Evidence item={lab}/><Evidence item={label}/></>);
    expect(html).toContain('第 1 项检验数值 438');
    expect(html).toContain('膝伤 · 已填写');
    expect(html).not.toMatch(/确诊|μmol|source_value|KNEE_INJURY/);
  });

  it('失效依据不作为建议重述，待核对的原话不显示已完成', () => {
    const bad = proof('LOCAL_DB','old','不应直接展示的旧结论','INVALID');
    const awaiting = {...calculation, verification_status:'PENDING' as const};
    const html = renderToStaticMarkup(<><Evidence item={bad}/><Evidence item={awaiting}/></>);
    expect(html).toContain('已失效');
    expect(html).toContain('待核对');
    expect(html).not.toMatch(/不应直接展示的旧结论|已找到对应的用户原话|记录已核对/);
  });

  it('区分已采纳、未采纳和失效判断，不从专家草案回填', () => {
    const snapshot = view();
    snapshot.judgments.push({...node,node_id:'prior',status:'STALE'}, {...node,node_id:'rejected',status:'REJECTED'});
    const html = show('source', delivery(snapshot,null),true);
    expect(html).toContain('本轮采纳的判断 · 1');
    expect(html).toContain('未采纳或已失效的判断 · 2');
    expect(html).toContain('历史结果未按新条件复核');
    expect(html).toContain('仅供回查，不作为当前建议');
  });

  it('按餐位和已知金额展示，保留零元和未知项的差异', () => {
    const meal = proof('TOOL_CALC',parentId + '.nutrition_delivery',JSON.stringify({
      coverage:{planned_meals:21,expected_meals:21,nutrition_complete:false,unresolved_constraints:[]},
      daily_costs:[
        {date:'2026-12-24',total_cost_rmb:null,known_cost_subtotal_rmb:13.5,budget_passed:null,all_slots_present:true},
        {date:'2026-12-25',total_cost_rmb:0,known_cost_subtotal_rmb:0,budget_passed:true,all_slots_present:true},
        {date:'2026-12-26',total_cost_rmb:null,known_cost_subtotal_rmb:null,all_slots_present:false},
      ],complete:false,verified:false,
    }));
    const html = renderToStaticMarkup(<Evidence item={meal}/>);
    expect(html).toContain('21 个餐位');
    expect(html).toContain('部分营养数据不完整');
    expect(html).toContain('已知小计 ¥13.50');
    expect(html).toContain('全天 ¥0');
    expect(html).not.toMatch(/全天 ¥13|2026-12-26|daily_costs|planned_meals/);
  });

  it('不认识或损坏的结构只提供展开入口，不抛异常或当作已验证计算展示', () => {
    const html = renderToStaticMarkup(<Evidence item={proof('TOOL_CALC','tool:extension','{"broken":')}/>);
    expect(html).toContain('可展开查看完整记录');
    expect(html).not.toContain('broken');
  });
});

describe('公开资料及提醒', () => {
  it('展示机构、范围、核对状态与受信链接，不加载非允许主机', () => {
    const html = renderToStaticMarkup(<Reference item={reference}/>);
    expect(html).toContain('原文片段匹配');
    expect(html).toContain(reference.organization);
    expect(html).toContain(reference.scope);
    expect(html).toContain(reference.summary);
    expect(html).toContain('rel="noreferrer noopener"');
    const untrusted = {...reference, url:'https://wjw.hubei.gov.cn.example.org/page'};
    expect(renderToStaticMarkup(<Reference item={untrusted}/>)).toBe('');
  });

  it.each(['unavailable','changed'] as const)('%s 状态不展示摘要，异常时间不给出伪日期', status => {
    const html = renderToStaticMarkup(<Reference item={{...reference,status,checked_at:'not-a-time'}}/>);
    expect(html).toContain(reference.organization);
    expect(html).not.toContain(reference.summary);
    expect(html).not.toMatch(/Invalid Date|原文片段匹配/);
  });

  it('就医入口与提醒独立展示，无预约或确诊暗示', () => {
    const entry = {...reference,status:'directory',steps:'按所在地区查询。'};
    const expert = specialist({care_navigation:[entry]});
    expert.structured_artifact.risk_flags = ['ANKLE_SPRAIN'];
    expert.structured_artifact.uncertainty_clinic_list = ['合成待核实资料'];
    const html = show('risk',delivery(null,expert));
    expect(html).toContain('踝扭伤');
    expect(html).toContain('合成待核实资料');
    expect(html).toContain('未查询余号或代为预约');
    expect(html).toContain(entry.steps);
    expect(html).not.toContain('本轮没有单列健康提醒');
    expect(html).not.toContain(reference.summary);
  });

  it('餐时冲突用具体时间说明，原始定位和机器字段只在详情中保留', () => {
    const snapshot = view();
    snapshot.final_plan!.unresolved_conflicts = [{
      conflict_id:'conflict_' + parentId,code:'SCHEDULE_COLLISION',severity:'MEDIUM',raised_by:'fitness_schedule',
      description:'【餐次定位】2026-12-24 meals[1] 【固定安排】fixed_schedule[0]\n2026-12-24 餐次 12:00–12:30 与课程重叠；餐单版本 v1',
      suggested_resolution:'请核实午餐时间',status:'UNRESOLVED',
    }];
    const html = show('risk',delivery(snapshot,null));
    expect(html).toContain('日程冲突');
    expect(html).toContain('12:00–12:30 与课程重叠');
    expect(html).toContain('请核实午餐时间');
    expect(html).not.toMatch(/SCHEDULE_COLLISION|fixed_schedule|meals\[1\]|conflict_risk/);
  });
});

describe('协作与调用记录', () => {
  it('用已解决冲突、定向调度、两版核算和已发餐时解释协作，缺一不标记已调整', () => {
    const snapshot = view();
    const day = '2026-12-30';
    const before = {start_time:'18:30',end_time:'19:00',foods:['主食'],meal_kcal:430,cost_rmb:4,meal_slot:'dinner'};
    const after = {...before,start_time:'20:15',end_time:'20:45'};
    const meal = (row:typeof before) => ({daily_plans:{[day]:{
      meals:[row],total_intake_kcal:430,total_cost_rmb:4,budget_passed:true}}});
    const delta = {date:day,meal_index:0,conflict_ids:['c1'],observed_artifact_id:'m1',before,after};
    snapshot.artifacts = [
      {...specialist(),expert_id:'nutritionist',artifact_id:'m1',structured_artifact:meal(before)},
      {...specialist(),expert_id:'nutritionist',artifact_id:'m2',revised_from:'m1',artifact_version:2,
        structured_artifact:{...meal(after),planning_audit:{collaboration_revision_log:[delta]}}}];
    snapshot.final_plan!.meal_plan = meal(after);
    snapshot.conflicts = [{conflict_id:'c1',code:'SCHEDULE_COLLISION',status:'RESOLVED',severity:'MEDIUM',
      raised_by:'fitness_schedule',resolution_artifact_id:'m2',description:'内部定位',suggested_resolution:'调整餐时'}];
    snapshot.dispatch_logs = [{step_index:1,target_expert:'nutritionist',result_artifact_id:'m2',
      timestamp:'2026-12-24T09:00:00Z',action:'REVISE_ARTIFACT',reason:'修订',triggered_by_conflicts:['c1']}];
    const html = show('process',delivery(snapshot,null));
    expect(html).toContain('行动教练发现 18:30–19:00 有冲突，营养师将餐时改为 20:15–20:45');
    expect(html).not.toContain('内部定位');
    for (const change of [
      (s:SessionSnapshot)=>{s.dispatch_logs[0].triggered_by_conflicts=[];},
      (s:SessionSnapshot)=>{s.conflicts[0].status='OPEN';},
      (s:SessionSnapshot)=>{s.artifacts.shift();},
      (s:SessionSnapshot)=>{s.final_plan!.meal_plan=null;},
      (s:SessionSnapshot)=>{s.final_plan!.meal_plan=meal(before);},
    ]) {
      const altered = structuredClone(snapshot);
      change(altered);
      expect(delivery(altered,null).coordination).toEqual([]);
    }
  });

  it('调度返回、没有方案、没有回执严格区分，不能从请求推断已执行', () => {
    const first: DispatchEvent = {step_index:1, action:'INVOKE_EXPERT', timestamp:'2026-12-24T09:00:00Z',
      reason:'首轮按固定顺序调用 risk_auditor', target_expert:'risk_auditor',
      result_artifact_id:parentId, outcome:'risk_auditor 返回 v1'};
    const snapshot = view();
    snapshot.dispatch_logs = [first,
      {...first,step_index:2,action:'REVISE_ARTIFACT',result_artifact_id:null,outcome:'修订缺少有效依据',
        triggered_by_conflicts:['signal-1'],reason:'冲突 ' + parentId + '（BUDGET_EXCEEDED）要求 nutritionist 定向修订'},
      {...first,step_index:3, target_expert:'nutritionist', result_artifact_id:null,outcome:null},
    ];
    const html = show('process',delivery(snapshot,null));
    expect(html).toContain('协作过程 · 3 步');
    expect(html).toContain('风控专家 返回 第 1 版');
    expect(html).toContain('针对 1 项待处理问题请求调整');
    expect(html).toContain('已返回结果');
    expect(html).toContain('未返回可用结果');
    expect(html).toContain('暂无结果记录');
    expect(html).not.toMatch(/risk_auditor|BUDGET_EXCEEDED|23046df9|已通过/);
  });

  it('不把工具返回、未知状态、参数拒绝、缺记录等同于核实成功', () => {
    const tool_trace = [
      {kind:'tool_call',tool:'validate_health_observations',result:{status:'checked'}},
      {kind:'tool_call',tool:'calculate_meal_or_plan',result:{status:'calculated'}},
      {kind:'tool_call',tool:'apply_scoped_meal_revision',result:{status:'rejected'}},
      {kind:'tool_call',tool:'lookup_exercises',arguments:{invalid_arguments:'bad'},result:{status:'tool_error'}},
      {kind:'invalid_tool_request',raw_response:'internal payload'},
      {kind:'tool_call',tool:'search_health_references',result:{status:'changed'}},
      {kind:'tool_call',tool:'lookup_food_facts',result:{status:'unknown-status'}},
      {kind:'tool_call',tool:'lookup_health_guidance'},
      {kind:'answer',text:'隐藏的内部记录'},
    ];
    const html = show('process',delivery(null,specialist({tool_trace})));
    expect(html).toContain('核对症状与指标');
    expect(html).toContain('原文待复查');
    expect(html).toContain('未采纳');
    expect(html).toContain('未记录结果');
    expect(html.match(/<small>未执行<\/small>/g)).toHaveLength(2);
    expect(html.match(/<small>已返回<\/small>/g)).toHaveLength(3);
    expect(html).not.toMatch(/hidden|internal payload|工具通过|已通过|隐藏的内部记录|unknown-status/);
  });

  it('仅展示可解释的失败类别，不展开原始模型参数或未知失败字段', () => {
    const tool_trace = [{kind:'tool_call',tool:'commit_fitness_plan',result:{
      status:'tool_error', failure_codes:['slot','date','slot','__proto__','untrusted-key'], error:'internal-error',
    }}];
    const html = show('process',delivery(null,specialist({tool_trace})));
    expect(html).toContain('工具报错 · 时段不可用、日期需核对');
    expect(html.match(/时段不可用/g)).toHaveLength(1);
    expect(html).not.toMatch(/__proto__|untrusted-key|internal-error/);
  });

  it('保存的历史可缺工具详情和词元统计，不把未知用量写成零', () => {
    const expert = specialist({tool_trace:[]});
    expert.token_usage = {llm_calls:0};
    const html = show('process',delivery(null,expert));
    expect(html).toContain('本轮没有保留详细工具记录');
    expect(html).toContain('本轮模型请求 0 次');
    expect(html).not.toContain('0 个词元');
  });
});
