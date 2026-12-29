import { expect, it } from 'vitest';
import { assignedTask, delivery, priorPlanId } from '../src/delivery';
import type { DispatchEvent, HistoryRecord, SessionSnapshot } from '../src/types';

it('处理过程不能把请求核验、本地占位或停止事件展示成专家邀请', () => {
  const task:DispatchEvent = {step_index:1, action:'INVOKE_EXPERT', target_expert:'nutritionist',
    timestamp:'', reason:'', assignment:'  核对餐费  '};
  expect(assignedTask(task)).toBe('核对餐费');
  expect(assignedTask({...task, action:'VERIFY_CLAIM'})).toBe('');
  expect(assignedTask({...task, action:'SYNTHESIZE_AND_STOP'})).toBe('');
  expect(assignedTask({...task, _local:true})).toBe('');
  expect(assignedTask({...task, target_expert:null})).toBe('');
});

it('标为直答也不能掩盖安全提醒、已有成果或实际参与记录', () => {
  const turn:SessionSnapshot = {
    session_id:'latest', mode:'dynamic', status:'completed', profile:{raw_text:'有空再聊'},
    pending_clarification:null, events:[], artifacts:[], evidences:[], judgments:[], conflicts:[], condition_changes:[],
    dispatch_logs:[{step_index:1,action:'SYNTHESIZE_AND_STOP',reason:'',timestamp:''}],
    final_plan:{reply_source:'coordinator',risk_redlines:[],uncertainty_clinic_list:[],adopted_judgment_ids:[],
      quarantine_notes:[],unresolved_conflicts:[],meal_plan:null,exercise_and_schedule:null,summary_markdown:'好。'},
  };
  expect(delivery(turn,null).hasDetails).toBe(false);
  expect(delivery({...turn,status:'running',final_plan:null},null).hasDetails).toBe(false);
  expect(delivery({...turn,immediate_alerts:['安全提醒']},null)).toMatchObject({safetyFirst:true,hasDetails:true});
  expect(delivery({...turn,dispatch_logs:[{step_index:1,action:'INVOKE_EXPERT',target_expert:'risk_auditor',
    reason:'',timestamp:''}]},null).hasDetails).toBe(true);
  expect(delivery({...turn,final_plan:{...turn.final_plan!,meal_plan:{daily_plans:{'2099-03-02':{
    meals:[{foods:['豆腐'],start_time:'18:00',end_time:'18:30',meal_kcal:200,cost_rmb:4}],
    total_cost_rmb:4,total_intake_kcal:200,budget_passed:null,
  }}}}},null)).toMatchObject({hasSchedule:true,hasDetails:true});
});

it('我的计划只认可这段已存对话中存在的旧轮，临时对话、跨记录、重复指向与安全暂停均拒绝', () => {
  const record = {mode:'team',archived:true,sessionId:'latest',status:'completed',
    snapshot:{session_id:'latest',status:'completed',final_plan:{reply_source:'coordinator',prior_plan_session_id:'actual'}},
    messages:[{id:'old',role:'user',turnSessionId:'actual',content:'问晚饭',createdAt:1}],
  } as HistoryRecord;
  expect(priorPlanId(record)).toBe('actual');
  expect(priorPlanId({...record,messages:[]})).toBeUndefined();
  expect(priorPlanId({...record,archived:false})).toBeUndefined();
  expect(priorPlanId({...record,expired:true})).toBeUndefined();
  expect(priorPlanId({...record,sessionId:'another'})).toBeUndefined();
  expect(priorPlanId({...record,snapshot:{...record.snapshot!,safety_interrupted:true}})).toBeUndefined();
  expect(priorPlanId({...record,snapshot:{...record.snapshot!,activity_paused:true}})).toBeUndefined();
  expect(priorPlanId({...record,snapshot:{...record.snapshot!,final_plan:{
    ...record.snapshot!.final_plan!,prior_plan_session_id:'latest'}}})).toBeUndefined();
});

it('直答回看遇到新条件、安全提醒或待解决问题时不跳回旧计划', () => {
  const turn:SessionSnapshot = {
    session_id:'latest', mode:'dynamic', status:'completed', profile:{raw_text:'原来的时间呢'},
    pending_clarification:null, events:[], artifacts:[], evidences:[], judgments:[], conflicts:[], condition_changes:[],dispatch_logs:[],
    final_plan:{reply_source:'coordinator',prior_plan_session_id:'actual',risk_redlines:[],uncertainty_clinic_list:[],
      adopted_judgment_ids:[],quarantine_notes:[],unresolved_conflicts:[],meal_plan:null,exercise_and_schedule:null,summary_markdown:'六点。'},
  };
  const earlier:HistoryRecord['messages'][number]={id:'old',role:'user',turnSessionId:'actual',content:'安排晚饭',createdAt:1,replySource:'team_model'};
  const record={mode:'team' as const,archived:true,sessionId:'latest',status:'completed' as const,snapshot:turn,messages:[earlier]};
  const plan=turn.final_plan!;
  expect(priorPlanId(record)).toBe('actual');
  for (const patch of [
    {pending_changes:['新条件']}, {condition_changes:[{new_condition_text:'条件已变'}]},
    {pending_clarification:{questions:['还需要吗？'],reason:'仍待确认',default_assumptions:[]}},
    {immediate_alerts:['即时提醒']}, {final_plan:{...plan,exercise_stop:'暂停运动'}},
    {final_plan:{...plan,risk_redlines:['有风险']}}, {final_plan:{...plan,quarantine_notes:['信息待核对']}},
    {final_plan:{...plan,prior_plan_session_id:'elsewhere'}},
    {final_plan:{...plan,unresolved_conflicts:[{conflict_id:'open',code:'SCHEDULE_COLLISION',severity:'HIGH',
      raised_by:'engine',description:'时间冲突',suggested_resolution:'先核实',status:'OPEN'}]}},
  ] satisfies Partial<SessionSnapshot>[]) {
    expect(priorPlanId({...record,snapshot:{...turn,...patch}})).toBeUndefined();
  }
  expect(priorPlanId({...record,immediateAlerts:['已收到安全提醒']})).toBeUndefined();
  expect(priorPlanId({...record,messages:[{...earlier,replySource:'safety'}]})).toBeUndefined();
  expect(priorPlanId({...record,messages:[earlier,{...earlier,turnSessionId:'middle',replySource:'safety'}]})).toBeUndefined();
  expect(priorPlanId({...record,messages:[earlier,{id:'safety-middle',role:'system',content:'安全提醒',createdAt:2}]})).toBeUndefined();
  const deferred:SessionSnapshot={...turn,condition_changes:[{new_condition_text:'稍后再说'}],
    final_plan:{...plan,reply_source:'checked_summary',deferred_choice:true}};
  expect(priorPlanId({...record,snapshot:deferred})).toBe('actual');
  const receipt=delivery(deferred,null);
  expect(receipt).toMatchObject({deferredChoice:true,direct:false,hasDetails:false});
  expect(delivery(deferred,null,['先处理安全提醒']).deferredChoice).toBe(false);
  const input={source_type:'USER_INPUT',source_ref:'profile.raw_text',created_by:'user',
    evidence_id:'input',verification_status:'VERIFIED',snippet:'仅包含原话'} as const;
  for (const patch of [
    {evidences:[{...input,source_type:'TOOL_CALC'}]},
    {evidences:[{...input,created_by:'risk_auditor'}]},
    {evidences:[{...input,source_ref:'profile.weight_kg'}]},
    {dispatch_logs:[{action:'INVOKE_EXPERT',target_expert:'fitness_schedule',step_index:1,reason:'',timestamp:''}]},
    {events:[{event_id:1,session_id:'latest',timestamp:'',type:'expert_message',payload:{}}]},
    {judgments:[{node_id:'judgment',owner:'nutritionist',topic:'饮食',claim:'确认',status:'ADOPTED',artifact_version:1,evidence_ids:[]}]},
    {condition_changes:[{before_profile:{plan_days:3},after_profile:{plan_days:5}}]},
    {final_plan:{...deferred.final_plan!,meal_plan:{daily_plans:{}}}},
    {final_plan:{...deferred.final_plan!,exercise_and_schedule:{exercise_sessions:[],daily_totals:{}}}},
    {final_plan:{...deferred.final_plan!,uncertainty_clinic_list:['就诊待核实']}},
    {final_plan:{...deferred.final_plan!,exercise_stop:'停练'}},
    {final_plan:{...deferred.final_plan!,risk_redlines:['风险']}},
  ] satisfies Partial<SessionSnapshot>[]) {
    const snapshot={...deferred,...patch};
    expect(delivery(snapshot,null).deferredChoice).toBe(false);
    expect(priorPlanId({...record,snapshot})).toBeUndefined();
  }
  for (const patch of [
    {condition_changes:[]}, {condition_changes:[{},{}]}, {activity_paused:true}, {pending_changes:['待核对']},
    {self_immediate_alert:true}, {safety_interrupted:true}, {immediate_alerts:['提醒']},
    {final_plan:{...deferred.final_plan!,prior_plan_session_id:undefined}},
    {final_plan:{...deferred.final_plan!,deferred_choice:false}},
    {final_plan:{...deferred.final_plan!,reply_source:'coordinator'}},
    {final_plan:{...deferred.final_plan!,exercise_stop:'停练'}},
    {final_plan:{...deferred.final_plan!,risk_redlines:['风险']}},
  ] satisfies Partial<SessionSnapshot>[]) {
    expect(priorPlanId({...record,snapshot:{...deferred,...patch}})).toBeUndefined();
  }
  const reset={id:'context-new',role:'system' as const,content:'从这里重新开始，前面的内容仅供回看。',createdAt:2};
  expect(priorPlanId({...record,messages:[earlier,reset]})).toBeUndefined();
  expect(priorPlanId({...record,messages:[reset,earlier]})).toBe('actual');
});
