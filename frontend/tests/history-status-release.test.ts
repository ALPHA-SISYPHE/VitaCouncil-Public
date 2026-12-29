import { expect, it } from 'vitest';
import { conversationStatus, delivery, describeHistory } from '../src/delivery';
import { unpackHistory } from '../src/localHistory';
import type { HistoryRecord, SessionSnapshot } from '../src/types';

// 行为与合成会话一致，移除原文、日期、标识和用量。只用公开快照字段。
const index:HistoryRecord = {
  id:'local', sessionId:'latest', mode:'team', chatMode:'dynamic', title:'测试', messages:[],
  archived:true, planned:false, createdAt:1, updatedAt:2, expertId:'risk_auditor', status:'completed',
};
function turn(fields:Partial<SessionSnapshot>={}):SessionSnapshot {
  return {
    session_id:'latest', status:'completed', mode:'dynamic', profile:{raw_text:'问题'},
    condition_changes:[], pending_clarification:null, artifacts:[], events:[], conflicts:[], judgments:[],
    evidences:[], dispatch_logs:[], group_thread:{cards:{}}, final_plan:null, ...fields,
  } as SessionSnapshot;
}
function summary(source:'checked_summary'|'team_model'|'coordinator'='checked_summary') {
  return {reply_source:source, summary_markdown:'测试回复', risk_redlines:[], adopted_judgment_ids:[],
    uncertainty_clinic_list:[], quarantine_notes:[], unresolved_conflicts:[], meal_plan:null, exercise_and_schedule:null};
}
const stop = {step_index:2, reason:'', timestamp:'', action:'SYNTHESIZE_AND_STOP'};
const specialist = {step_index:1, reason:'', timestamp:'', action:'INVOKE_EXPERT',
  target_expert:'risk_auditor' as const, result_artifact_id:'risk-1'};

function expectStatus(snapshot:SessionSnapshot, expected:string) {
  const record = {...index, status:snapshot.status};
  const loaded = unpackHistory({record, turns:[snapshot]});
  expect(describeHistory(loaded).caption).toBe(expected);
  expect(describeHistory({...record,snapshot}).caption).toBe(expected);
  expect(conversationStatus(snapshot.status, delivery(snapshot,null))).toBe(expected);
}

it('未打开的列表只按既有索引提示，不推断完成或要求重试',()=>{
  expect(describeHistory(index)).toEqual({caption:'查看本轮记录',hasSchedule:false});
  expect(describeHistory({...index,intakeIncomplete:true}).caption).toBe('本轮未完成 · 可重试');
  expect(describeHistory({...index,planned:true})).toEqual({caption:'查看安排与提醒',hasSchedule:true});
  expect(describeHistory({...index,status:'failed',stoppedByUser:true}).caption).toBe('本轮已停止');
  expect(describeHistory({...index,safetyNotice:true}).caption).toBe('先关注安全提示');
});

it('⑮ 首次入口拒收和复问后仅有风险意见，均保留服务端给出的待确认字段',()=>{
  for(const first of [true,false]) {
    const s=turn({group_thread:{cards:{},pending_plan:['开始日期']},
      final_plan:summary(first?'checked_summary':'team_model'),
      dispatch_logs:first?[{...stop,coordination:{adoption:'rejected'}}]:[specialist,stop]});
    expectStatus(s,'计划条件待确认');
    const result=delivery(s,null);
    expect(result.issues).toContain('安排尚未发布，请确认开始日期');
    expect(result.hasSchedule).toBe(false);
    expect(conversationStatus('running',result)).toBe('正在处理');
    expect(conversationStatus('running',result,true)).toBe('正在停止本轮');
    expect(conversationStatus('waiting_clarification',result)).toBe('等你补充');
    expect(describeHistory({...index,snapshot:s,immediateAlerts:['先处理安全提醒']}).caption).toBe('先关注安全提示');
  }
});

it('⑯ 只有完整的用户暂缓回执显示已暂缓，不能从同文或单条决策猜测',()=>{
  const deferred = turn({final_plan:{...summary(),deferred_choice:true},
    condition_changes:[{new_condition_text:'稍后再说',before_profile:{},after_profile:{}}],
    dispatch_logs:[{...stop,action:'REQUEST_CLARIFICATION'},{...stop,coordination:{adoption:'deferred'}}]});
  expectStatus(deferred,'本轮已暂缓');
  expect(delivery(deferred,null).hasDetails).toBe(false);
  expect(describeHistory({...index,snapshot:{...deferred,final_plan:summary()}}).caption).toBe('已回复');
  expect(describeHistory({...index,snapshot:{...deferred,immediate_alerts:['安全提醒']}}).caption)
    .toBe('先关注安全提示');
  expect(describeHistory({...index,snapshot:{...deferred,
    condition_changes:[{before_profile:{days:1},after_profile:{days:2}}]}}).caption).not.toBe('本轮已暂缓');
});

it('⑦ 和 ⑭ 有专业交接而只保留核对记录，和接待故障、正常总答分开',()=>{
  const checked=turn({final_plan:summary(),dispatch_logs:[specialist,stop]});
  expectStatus(checked,'查看已核对的结果');
  const incomplete=turn({...checked,final_plan:{...summary(),
    summary_markdown:'保留可用结果。\n\n这次没能完成综合整理。上面保留了可以核对的内容。'}});
  expectStatus(incomplete,'团队汇总未完成');
  const normal=turn({...checked,final_plan:summary('team_model')});
  expect(describeHistory({...index,snapshot:normal}).caption).toBe('已回复');
  expect(conversationStatus('completed',delivery(normal,null))).toBe('可继续追问');
  const rejected=turn({final_plan:summary(),dispatch_logs:[{...stop,coordination:{adoption:'rejected'}}]});
  expectStatus(rejected,'本轮未完成 · 可重试');
  expectStatus({...rejected,final_plan:{...summary(),uncertainty_clinic_list:['待确认'] }},'有待核实信息');
});

it('停止、故障与仍在处理不会沿用已完成的标题',()=>{
  const stopped=turn({status:'failed',events:[{session_id:'latest',event_id:1,timestamp:'',type:'error',
    payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}}]});
  expectStatus(stopped,'本轮已停止');
  expectStatus({...stopped,events:[]},'未完成，可重试');
  expectStatus(turn({status:'running'}),'正在处理');
});

it('⑤ 口头撤回需要本轮真实补充与末次调度同时匹配，不能复用上一轮的补充',()=>{
  const withdrawn=turn({status:'failed',
    condition_changes:[{new_condition_text:'撤回'}],
    dispatch_logs:[{...stop,coordination:{adoption:'cancelled',disposition:'cancel',change:1}}],
    events:[{session_id:'latest',event_id:1,timestamp:'',type:'condition_invalidated',payload:{}},
      {session_id:'latest',event_id:2,timestamp:'',type:'error',
        payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'}}]});
  const record=unpackHistory({record:{...index,status:'failed'},turns:[withdrawn]});
  const result=delivery(withdrawn,null);
  expect(describeHistory(record).caption).toBe('本轮请求已撤回');
  expect(conversationStatus('failed',result,false,record.messages)).toBe('本轮请求已撤回');
  expect(conversationStatus('failed',result,false,[...record.messages,record.messages[0]])).toBe('本轮已停止');
  expect(conversationStatus('failed',delivery({...withdrawn,dispatch_logs:[]},null),false,record.messages)).toBe('本轮已停止');
});

it('核对记录保留计划入口，安全、过期和一般回复继续各自显示',()=>{
  const checked=turn({final_plan:{...summary(),meal_plan:{daily_plans:{'2099-12-29':{
    meals:[{meal_slot:'dinner',scene:'canteen',start_time:'17:05',end_time:'17:35',
      meal_kcal:550,cost_rmb:12,foods:['晚餐']}],total_cost_rmb:12,total_intake_kcal:550,budget_passed:true,
  }}}},dispatch_logs:[specialist,stop]});
  const result=delivery(checked,null);
  expect(describeHistory({...index,snapshot:checked})).toEqual({caption:'已核对 · 1 餐',hasSchedule:true});
  expect(conversationStatus('completed',result)).toBe('已核对 · 1 餐');
  expect(conversationStatus('completed',delivery(checked,null,['先处理安全提醒']))).toBe('先关注安全提示');
  expect(describeHistory({...index,snapshot:checked,expired:true}).caption).toBe('上下文已失效');
  expect(describeHistory({...index,snapshot:turn({final_plan:summary('coordinator')})}).caption).toBe('已回复');
});
