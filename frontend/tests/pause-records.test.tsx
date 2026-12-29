// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { App as AntdApp, ConfigProvider } from 'antd';
import { delivery, historySafetyCaption } from '../src/delivery';
import { planGuard } from '../src/planFacts';
import { calendarFile } from '../src/calendar';
import { GroupStatement } from '../src/components/GroupThread';
import { PlanView } from '../src/components/PlanView';
import { Notes } from '../src/components/ReviewPanels';
import { SourcePanel } from '../src/components/EvidencePanel';
import type { ChatMessage, ExpertResult, GroupCard, HistoryRecord, SessionSnapshot } from '../src/types';

const stop='被引用的运动已经暂停。旧的安排只供回看。';
const clinic='需要继续核对的独立提醒。';
const day='2099-01-05';
const hidden='混合了旧出行指引的专家原话。';
const meal={meal_slot:'lunch' as const,meal_kind:'catalog' as const,start_time:'11:15',end_time:'11:45',
  meal_kcal:440,cost_rmb:12,foods:['示例米饭']};
const notice='原意见中的未经核实的许可说法。';

beforeEach(()=>{
  vi.stubGlobal('matchMedia',(media:string)=>({
    media,matches:false,addEventListener:vi.fn(),removeEventListener:vi.fn(),addListener:vi.fn(),removeListener:vi.fn(),
  }));
  vi.stubGlobal('ResizeObserver',class {observe(){} unobserve(){} disconnect(){}});
});
afterEach(()=>{cleanup();vi.unstubAllGlobals();});

function artifact(id:string,role:ExpertResult['expert_id'],data:ExpertResult['structured_artifact']):ExpertResult {
  return {artifact_id:id,artifact_version:1,expert_id:role,structured_artifact:data,chat_message:hidden,
    evidences:[],judgments:[],conflicts:[],uncertainties:[]};
}

function fixture():SessionSnapshot {
  const risk=artifact('risk','risk_auditor',{assessment_metadata:{mode:'model_tool_loop'}});
  risk.evidences=[{evidence_id:'basis',source_type:'LOCAL_DB',source_ref:'source',snippet:'核验用的本地资料',
    verification_status:'VERIFIED',created_by:'risk_auditor'}];
  risk.judgments=[{owner:'risk_auditor',status:'PENDING',node_id:'review',artifact_version:1,
    evidence_ids:['basis'],topic:'注意事项',claim:'已采纳的风险提示'}];
  const activity=artifact('exercise','fitness_schedule',{daily_totals:{},exercise_sessions:[],
    planning_audit:{mode:'safety_check',reason:'follow_up_paused',pause_reason:'stopped_reference'}});
  const menu={daily_plans:{[day]:{meals:[structuredClone(meal)],total_cost_rmb:null,total_intake_kcal:440,budget_passed:true}}};
  const food=artifact('food','nutritionist',{...structuredClone(menu),planning_audit:{
    validation_status:'passed',delivery_verified:true,recheck_only:true,scope:'published_menu_recheck',
    based_on:{session_id:'prior',artifact_id:'menu',artifact_version:1},
  }});
  return {
    session_id:'now',mode:'dynamic',status:'completed',profile:{raw_text:'我之前那份运动安排现在还适用吗？'},
    pending_clarification:null,artifacts:[risk,activity,food],evidences:structuredClone(risk.evidences),
    judgments:[{...risk.judgments[0],status:'ADOPTED'}],conflicts:[],events:[],condition_changes:[],dispatch_logs:[],
    final_plan:{exercise_stop:stop,reply_source:'safety',summary_markdown:stop,uncertainty_clinic_list:[clinic,stop],
      risk_redlines:[],adopted_judgment_ids:['review'],meal_plan:menu,exercise_and_schedule:null,
      quarantine_notes:[],unresolved_conflicts:[]},
    group_thread:{cards:{
      risk:{role:'risk_auditor',version:1,source:'expert',status:'opinion',links:[]},
      exercise:{role:'fitness_schedule',source:'tool',status:'held',version:1,links:[],background:true},
      food:{role:'nutritionist',version:1,source:'review',status:'published',links:[],background:true,
        reviewed_from:{kind:'expert',artifact_id:'menu',session_id:'prior',version:1},
        meals:[{date:day,index:0,slot:'lunch',start:meal.start_time,end:meal.end_time,cost:12,pending:false}]},
    }},
  };
}

function statement(snapshot:SessionSnapshot,id:string,hold=true,full=false,send=vi.fn()) {
  const card=snapshot.group_thread!.cards[id];
  const entry:ChatMessage={id,role:'expert',expertId:card.role,artifactId:id,
    version:card.version,createdAt:1,content:hold ? hidden : notice};
  const result=delivery(snapshot,null);
  return <GroupStatement key={id} entry={entry} card={card} sid={snapshot.session_id} thread={snapshot.group_thread!}
    rows={[entry]} full={full} jump={vi.fn()} send={send} hold={hold} old={false} stopReceipt={hold}
    pauseRecord={result.pauseRecords.get(id)} body={<p>{entry.content}</p>}/>;
}

it.each([false,true])('停练引用按实际来源说明三个角色，不恢复混合建议或导出权限（完整讨论 %s）',full=>{
  const s=fixture(), before=JSON.stringify(s);
  const result=delivery(s,null);
  const {container}=render(<ConfigProvider theme={{token:{motion:false}}}><AntdApp>
    <div role="group" aria-label="停练回执">{s.artifacts.map(item=>statement(s,item.artifact_id,true,full))}</div>
    <PlanView result={result} canEdit previous={null} onDraft={vi.fn()}/>
    <SourcePanel result={result}/>
  </AntdApp></ConfigProvider>);
  expect(result.issues).toEqual(['引用的运动安排已暂停，请勿沿用']);
  const receipts=screen.getByRole('group',{name:'停练回执'});
  expect(within(receipts).getAllByRole('note').map(item=>item.textContent)).toEqual([
    '风控专家 · 本轮已采纳风险判断，依据见工作台',
    '日程核算 · 运动已暂停，详见本轮安全提醒',
    '餐单 · 1 餐已复核，仅供回看',
  ]);
  expect(receipts.querySelector('.expert-avatar, .answer-brand, [data-relation], button')).toBeNull();
  expect(receipts.textContent).not.toMatch(/行动教练|营养师|第\d+版/);
  expect(container.textContent).toContain('出行安排需另行确认');
  expect(container.textContent).toContain('示例米饭');
  expect(container.textContent).not.toContain('相关建议已暂停');
  expect(container.textContent).not.toContain(hidden);
  expect(screen.queryByRole('button',{name:/复制计划|下载计划|下载日历|调整午餐|复制.*回复|回复营养师/})).toBeNull();
  expect(planGuard(result)).toMatchObject({safety:true,reviewOnly:true,mealsOnly:false});
  expect(result.independentMeals).toBe(false);
  expect(result.sessions).toHaveLength(0);
  expect(result.evidence[0].snippet).toBe('核验用的本地资料');
  expect(calendarFile(result)).toBeNull();
  expect(JSON.stringify(s)).toBe(before);
});

it('只去掉顶部已经完整展示的重复停练正文，保留近似文本、单独就医提醒和原始记录',()=>{
  const s=fixture();
  const similar=stop+'另有说明。';
  s.final_plan!.uncertainty_clinic_list.push(similar);
  const result=delivery(s,null);
  render(<Notes result={result}/>);
  expect(screen.getAllByText(stop)).toHaveLength(1);
  expect(within(screen.getByRole('list')).getByText(similar)).toBeTruthy();
  expect(screen.getByText(clinic)).toBeTruthy();
  expect(result.clinic).toEqual([clinic,stop,similar]);
});

it('仅有重复正文时不保留空的还需确认栏目',()=>{
  const s=fixture();
  s.final_plan!.uncertainty_clinic_list=['  '+stop+'  '];
  render(<Notes result={delivery(s,null)}/>);
  expect(screen.getByText(stop)).toBeTruthy();
  expect(screen.queryByText('还需确认')).toBeNull();
});

it.each(['prior','pending','unmarked','conflict'])('不以用户话术或普通引用推断紧急情况（%s）',mode=>{
  const s=fixture();
  const audit=s.artifacts[1].structured_artifact.planning_audit as Record<string,unknown>;
  s.profile.raw_text='此前有紧急提醒，这是真的吗？';
  if(mode==='prior') audit.pause_reason='prior_self_emergency';
  if(mode==='pending') audit.pending_emergency=true;
  if(mode==='unmarked') delete audit.pause_reason;
  if(mode==='conflict') s.artifacts[0].structured_artifact.assessment_metadata={pause_reason:'prior_self_emergency'};
  const result=delivery(s,null);
  expect(result.issues.some(t=>t.includes('此前有紧急提醒'))).toBe(['prior','conflict'].includes(mode));
  expect(result.pauseRecords.size).toBe(0);
  expect(planGuard(result).reviewOnly).toBe(true);
  expect(result.safetyFirst).toBe(true);
  expect(historySafetyCaption({snapshot:s} as HistoryRecord)).toContain('先看安全提示');
});

it.each(['version','blocked','withdrawn','pending','disputed','invalid','wrong_owner','missing_local','changed_local',
  'no_adoption','superseded','other_source'])('没有同版已采纳依据时不宣称风控意见已采纳（%s）',mode=>{
  const s=fixture(), card=s.group_thread!.cards.risk;
  if (mode==='version') card.version=2;
  if (mode==='blocked') card.blocked=true;
  if (mode==='withdrawn') card.status='withdrawn';
  if (mode==='pending') s.judgments[0].status='PENDING';
  if (mode==='disputed') s.judgments[0].status='DISPUTED';
  if (mode==='invalid') s.evidences[0].verification_status='INVALID';
  if (mode==='wrong_owner') s.evidences[0].created_by='engine';
  if (mode==='missing_local') s.artifacts[0].evidences=[];
  if (mode==='changed_local') s.artifacts[0].evidences[0].snippet='过时的本地资料';
  if (mode==='no_adoption') s.final_plan!.adopted_judgment_ids=[];
  if (mode==='superseded') s.superseded=['risk'];
  if (mode==='other_source') card.source='review';
  expect(delivery(s,null).pauseRecords.has('risk')).toBe(false);
});

it.each(['no_menu','other_food','other_cost','other_time','other_version','withdrawn','not_reviewed',
  'duplicate_slot','bad_audit','blocked','other_stop','new_emergency','unpublished','quarantine','pending_change',
  'activity','draft','no_receipt','independent','unresolved','other_basis','old_pending','wrong_origin',
  'not_a_recheck'])('缺少当轮已复核餐单证明时保持遮挡（%s）',mode=>{
  const s=fixture(), plan=s.final_plan!, card=s.group_thread!.cards.food, row=card.meals![0];
  if(mode==='no_menu') plan.meal_plan=null;
  if(mode==='other_food') plan.meal_plan!.daily_plans[day].meals[0].foods=['另一餐'];
  if(mode==='other_cost') row.cost=19;
  if(mode==='other_time') row.start='11:25';
  if(mode==='other_version') card.version++;
  if(mode==='withdrawn') card.status='withdrawn';
  if(mode==='not_reviewed') delete card.reviewed_from;
  if(mode==='other_basis') card.reviewed_from!.session_id='unrelated';
  if(mode==='wrong_origin') card.reviewed_from!.artifact_id='another';
  if(mode==='not_a_recheck') (s.artifacts[2].structured_artifact.planning_audit as Record<string,unknown>).recheck_only=false;
  if(mode==='old_pending') (s.artifacts[2].structured_artifact as typeof plan.meal_plan)!.daily_plans[day].meals[0].pending_time='待核对';
  if(mode==='duplicate_slot') card.meals!.push({...row});
  if(mode==='bad_audit') s.artifacts[2].structured_artifact.planning_audit={delivery_verified:false};
  if(mode==='blocked') card.blocked=true;
  if(mode==='other_stop') s.group_thread!.cards.exercise.source='expert';
  if(mode==='new_emergency') s.immediate_alerts=['本轮紧急提醒'];
  if(mode==='unpublished') s.status='running';
  if(mode==='quarantine') plan.quarantine_notes=['有待核对的资料'];
  if(mode==='pending_change') s.pending_changes=['新条件'];
  if(mode==='activity') plan.exercise_and_schedule={daily_totals:{},exercise_sessions:[]};
  if(mode==='draft') card.status='draft';
  if(mode==='no_receipt') delete plan.exercise_stop;
  if(mode==='independent') plan.independent_meals=true;
  if(mode==='unresolved') plan.unresolved_conflicts=[{conflict_id:'x',severity:'HIGH',status:'OPEN',
    raised_by:'engine',code:'x',description:'尚未核对',suggested_resolution:''}];
  const result=delivery(s,null);
  expect(result.pauseRecords.has('food')).toBe(false);
  expect(result.independentMeals).toBe(false);
  expect(calendarFile(result)).toBeNull();
});

it.each([undefined,false,true])('后台风控原文可展开，未核实的原文不能脱离提示一键复制或预览（依据 %s）',basis=>{
  const s=fixture(), send=vi.fn();
  const card:GroupCard=s.group_thread!.cards.risk;
  card.background=true;
  card.risk_basis=basis;
  const {container}=render(<AntdApp>{statement(s,'risk',false,false,send)}</AntdApp>);
  expect(screen.queryByText(notice)).toBeNull();
  const disclosure=screen.getByRole('button',{name:basis ? '已核对所引依据':'安全条件待核实'});
  expect(disclosure.getAttribute('aria-expanded')).toBe('false');
  expect(container.querySelector('.expert-avatar, .answer-brand, .group-reply')).toBeNull();
  fireEvent.click(disclosure);
  const original=screen.getByText(notice);
  const note=original.closest('.group-unverified');
  expect(container.querySelector('.expert-avatar, .answer-brand')).toBeNull();
  expect(container.textContent).not.toMatch(/第\d+版/);
  expect(!!note).toBe(!basis);
  if (!basis) expect(note?.textContent).toContain('待核实 · 仅供回看，不能作为运动许可');
  else expect(container.textContent).toContain('只核对了所引依据，不代表所有活动都安全');
  expect(!!screen.queryByRole('button',{name:'复制风控专家回复'})).toBe(!!basis);
  fireEvent.click(screen.getByRole('button',{name:/回复风控专家/}));
  const draft=send.mock.calls[0][0];
  expect(draft.target).toEqual({kind:'expert',session_id:'now',artifact_id:'risk',version:1});
  expect(draft.excerpt.includes(notice)).toBe(!!basis);
  if (!basis) expect(draft.excerpt).toContain('待核实');
  fireEvent.click(screen.getByRole('button',{name:'收起原文'}));
  expect(container.textContent).not.toContain(notice);
  expect(screen.queryByRole('button',{name:/复制|回复/})).toBeNull();
});
