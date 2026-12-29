import { expect, it } from 'vitest';
import { retainSingleStatus, retainTurnStatus, unpackHistory } from '../src/localHistory';
import { completeTranscript } from '../src/recovery';
import { describeHistory, statusText } from '../src/delivery';
import type { ChatMessage, ExpertResult, HistoryRecord, SessionSnapshot } from '../src/types';

const first = '体检报告（已核对）\n· 项目 检测甲｜日期 2026-12-05｜结果 3.1｜单位 U/L｜参考区间 1-5';
const second = first.replace('已核对','更正').replace('3.1','2.9');
const record = {id:'archive',mode:'team',createdAt:12,sessionId:'last'} as HistoryRecord;
const snapshot = (id:string,fields:Partial<SessionSnapshot>={}):SessionSnapshot=>({
  session_id:id,status:'completed',profile:{raw_text:id},dispatch_logs:[],condition_changes:[],
  artifacts:[],events:['fitness_schedule','nutritionist'].map((expert_id,index)=>({
    type:'expert_message',session_id:id,event_id:index+1,timestamp:'2026-12-15T09:00:00Z',
    payload:{expert_id,artifact_id:expert_id+'-1',artifact_version:1,chat_message:id+'/'+expert_id},
  })),
  ...fields,
} as SessionSnapshot);
const msg = (role:ChatMessage['role'], content:string):ChatMessage => ({id:content,role,content,createdAt:1});
const reply=(reason:string)=>({expert_id:'fitness_schedule',structured_artifact:{planning_audit:{reason}}} as ExpertResult);

it('新协议恢复只取本轮唯一公开卡，压缩归档的产物回补也不能放出原始消息',()=>{
  const turn=snapshot('last',{group_thread:{protocol:2,cards:{
    'fitness_schedule-1':{role:'fitness_schedule',version:1,status:'held',source:'expert',links:[],
      public_text:'',verification:'withheld'},
    'nutritionist-1':{role:'nutritionist',version:1,status:'opinion',source:'expert',links:[],
      public_text:'公开的营养意见',verification:'opinion'},
  }}});
  const restored=unpackHistory({record,turns:[turn]}).messages;
  expect(restored.map(m=>m.content)).toEqual(['last','','公开的营养意见']);
  const compact={...turn,events:[],artifacts:turn.events.map(e=>e.payload)};
  expect(completeTranscript([restored[0]],compact).map(m=>m.content)).toEqual(['last','','公开的营养意见']);
  const duplicate={...turn,events:[...turn.events,{...turn.events[1],event_id:3}]};
  expect(unpackHistory({record,turns:[duplicate]}).messages.map(m=>m.content)).toEqual(['last','']);
  expect(completeTranscript(restored,duplicate).map(m=>m.content)).toEqual(['last','']);
  expect(completeTranscript(restored,{...compact,artifacts:[...compact.artifacts,compact.artifacts[1]]})
    .map(m=>m.content)).toEqual(['last','']);
  const other={...turn,events:turn.events.map(e=>({...e,session_id:'elsewhere'}))};
  expect(unpackHistory({record,turns:[other]}).messages.map(m=>m.content)).toEqual(['last']);
  expect(completeTranscript(restored,{...other,artifacts:compact.artifacts}).map(m=>m.content)).toEqual(['last']);
});

it('重开后的档案侧栏仍标明运动暂停，不把已保留的其他安排藏掉',()=>{
  expect(describeHistory({...record,archived:true,status:'completed',planned:true,exercisePaused:true}))
    .toEqual({caption:'运动已暂停 · 查看安排',hasSchedule:true});
  expect(describeHistory({...record,archived:true,status:'completed',planned:false,exercisePaused:true}))
    .toEqual({caption:'运动已暂停',hasSchedule:false});
});

it.each([true,false])('没有正式计划的安全提醒，重开前后只对本人显示停练（本人 %s）',personal=>{
  const index={...record,archived:true,status:'completed' as const,planned:false,exercisePaused:personal,safetyNotice:true};
  const turn=snapshot('last',{immediate_alerts:['合成提醒内容'],self_immediate_alert:personal,safety_interrupted:true});
  const expected={caption:personal?'运动已暂停 · 先看安全提示':'先关注安全提示',hasSchedule:false};
  expect(describeHistory(index)).toEqual(expected);
  expect(describeHistory({...record,status:'completed',snapshot:turn})).toEqual(expected);
  expect(describeHistory(unpackHistory({record:index,turns:[turn]}))).toEqual(expected);
});

it('本轮仍需复评时重开后保留安全提示；普通改期等待核对时不冒充停练',()=>{
  const current=snapshot('last');
  const saved=unpackHistory({record:{...record,archived:true,exercisePaused:true,safetyNotice:true},turns:[current]});
  expect(describeHistory({...record,status:'completed',snapshot:saved.snapshot}))
    .toEqual({caption:'运动已暂停 · 先看安全提示',hasSchedule:false});
  expect(describeHistory({...record,status:'running',snapshot:snapshot('last',{status:'running',activity_paused:true}),
    previousSnapshot:saved.snapshot})).toEqual({caption:'正在处理',hasSchedule:false});
  expect(describeHistory({...record,status:'completed',snapshot:current}).caption).not.toContain('暂停');
});

it('已核验停练在旧轮即使没有即时提醒也保留停练标记，不外推到其他轮次',()=>{
  const early=snapshot('early',{final_plan:{exercise_stop:'正式停练',summary_markdown:'合成提示'} as SessionSnapshot['final_plan']});
  const restored=unpackHistory({record,turns:[early,snapshot('last')]});
  expect(restored.messages.filter(m=>m.role==='user').map(m=>m.activityContext)).toEqual(['stopped',undefined]);
});

it('单聊只根据专家答复里的结构化停练结论标记运动状态',()=>{
  const single={...record,mode:'expert' as const,status:'completed' as const};
  const paused={...reply('follow_up_paused'),conflicts:[],judgments:[],evidences:[]};
  expect(describeHistory({...single,singleResult:paused})).toEqual({caption:'运动已暂停',hasSchedule:false});
  const alert={...paused,structured_artifact:{planning_audit:{reason:'red_flag'}}};
  expect(describeHistory({...single,singleResult:alert})).toEqual({caption:'运动已暂停 · 先看安全提示',hasSchedule:false});
  for (const expert_id of ['nutritionist','risk_auditor'] as const) {
    expect(describeHistory({...single,singleResult:{...alert,expert_id}})).toEqual({caption:'先关注安全提示',hasSchedule:false});
  }
});

it('未接到有效任务不标已回复，旧索引回看、原计划、安全提醒和暂缓各自保留',()=>{
  const saved={...record,archived:true,status:'completed' as const,intakeIncomplete:true,planned:false};
  const plan={reply_source:'checked_summary',summary_markdown:'合成消息'} as SessionSnapshot['final_plan'];
  const rejected=snapshot('last',{events:[],final_plan:plan,dispatch_logs:[{
    step_index:1,reason:'',action:'SYNTHESIZE_AND_STOP',timestamp:'',coordination:{adoption:'rejected'},
  }]});
  const expected={caption:'本轮未完成 · 可重试',hasSchedule:false};
  expect(describeHistory(saved)).toEqual(expected);
  expect(describeHistory({...saved,planned:true})).toEqual({...expected,hasSchedule:true});
  expect(describeHistory({...record,status:'completed',snapshot:rejected})).toEqual(expected);
  expect(describeHistory(unpackHistory({record:saved,turns:[rejected]}))).toEqual(expected);
  expect(describeHistory({...saved,safetyNotice:true}).caption).toBe('先关注安全提示');
  for (const adoption of ['deferred','cancelled','stop','direct']) {
    const turn={...rejected,dispatch_logs:[{...rejected.dispatch_logs[0],coordination:{adoption}}]};
    expect(describeHistory({...saved,snapshot:turn}).caption).toBe('已回复');
  }
});

it('主动停止与服务失败分开标记。立即续问和刷新历史都只保留一次停止说明',()=>{
  const stopped = snapshot('early',{status:'failed',events:[{
    type:'error',session_id:'early',event_id:1,timestamp:'2026-12-15T09:00:00Z',
    payload:{message:'已停止这一轮。可以接着补充要求，或重新安排。'},
  }]});
  const live=retainTurnStatus([msg('user','early')],stopped);
  const saved=unpackHistory({record,turns:[stopped,snapshot('last')]}).messages;
  const row={id:'failed-early',role:'system',content:'你已停止这一轮。没有发布新方案。',createdAt:Date.parse(stopped.events[0].timestamp)};
  expect(live.filter(r=>r.role==='system')).toEqual([row]);
  expect(retainTurnStatus(live,stopped)).toEqual(live);
  expect(saved.filter(r=>r.role==='system')).toEqual([row]);
  expect(describeHistory({...record,status:'failed',snapshot:stopped}).caption).toBe('本轮已停止');
  expect(describeHistory({...record,status:'failed',archived:true,stoppedByUser:true}).caption).toBe('本轮已停止');
  expect(describeHistory({...record,status:'failed',archived:true,stoppedByUser:false}).caption).toBe('查看上轮记录');
  expect(statusText('failed',false)).toBe('未完成，可重试');
  expect(statusText('running',true)).toBe('正在处理');
});
it('压缩旧轮与相邻完整轮都保留失效标记，最新轮重名产物不受影响',()=>{
  const early=snapshot('early',{superseded:['fitness_schedule-1']});
  const parent=snapshot('parent',{activity_paused:true,status:'failed'});
  const latest=snapshot('last');
  const restored=unpackHistory({record,turns:[early,parent,latest]});
  expect(restored.messages.filter(m=>m.superseded).map(m=>m.content)).toEqual([
    'early/fitness_schedule','parent/fitness_schedule',
  ]);
  expect(restored.messages.filter(m=>m.role==='expert'&&!m.superseded).map(m=>m.content)).toEqual([
    'early/nutritionist','parent/nutritionist','last/fitness_schedule','last/nutritionist',
  ]);
  expect(restored.previousSnapshot?.session_id).toBe('parent');
});
it('等待处理的插话在失败后仍保留，重播不能复活旧发言',()=>{
  const last=snapshot('last',{status:'failed',activity_paused:true,pending_changes:['合成补充']});
  const saved=unpackHistory({record,turns:[last]}).messages;
  expect(saved.filter(m=>m.role==='condition').map(m=>m.content)).toEqual(['合成补充']);
  expect(saved.filter(m=>m.role==='expert').every(m=>m.superseded)).toBe(true);
  expect(completeTranscript(saved,last)).toBe(saved);
});
it('处理中暂停只暂时隐藏。后续复核有效的餐单不会被永久标为过期',()=>{
  const live=snapshot('last',{status:'running',activity_paused:true,pending_changes:['合成暂停']});
  const rows=unpackHistory({record,turns:[live]}).messages;
  expect(rows.filter(m=>m.role==='expert'&&m.superseded)).toEqual([]);
  const after=retainTurnStatus(rows,snapshot('last',{superseded:['fitness_schedule-1']}));
  expect(after.filter(m=>m.superseded).map(m=>m.content)).toEqual(['last/fitness_schedule']);
});
it('原对话继续追问时保留安全提醒，隐藏急症前的建议，不重复回放',()=>{
  const early=snapshot('early',{immediate_alerts:['合成安全提醒'],safety_interrupted:true});
  const restored=unpackHistory({record,turns:[early,snapshot('last')]});
  expect(restored.messages.filter(m=>m.id==='safety-early').map(m=>m.content)).toEqual(['合成安全提醒']);
  expect(restored.messages.filter(m=>m.superseded)).toHaveLength(2);
});
it('单聊暂停不再使用过期的上轮产物，普通追问继续保留此前答复',()=>{
  const transcript = [{role:'user' as const,content:'计划'}, {role:'assistant' as const,content:'旧安排'},
    {role:'user' as const,content:'新的限制'}, {role:'assistant' as const,content:'需复核'}];
  const old=reply('planned');
  const data={record:{...record,mode:'expert' as const,expertId:'fitness_schedule' as const},transcript,previousSingle:old};
  const held=unpackHistory({...data,singleResult:reply('follow_up_paused')});
  expect(held.messages[1].superseded).toBe(true);
  expect(held.messages[3].superseded).toBeUndefined();
  expect(held.previousSingle).toBeNull();
  const plain=unpackHistory({...data,singleResult:reply('consultation')});
  expect(plain.previousSingle).toBe(old);
  expect(plain.messages.every(m=>!m.superseded)).toBe(true);
});
it('单聊更正报告时只撤下受影响旧答复，原始问题和之前的不同话题仍保留',()=>{
  const rows=[msg('user','另一个问题'),msg('expert','上一个话题'),msg('user',first),msg('expert','旧判断'),msg('user',second)];
  const updated=retainSingleStatus(rows,reply('consultation'));
  expect(updated.filter(row=>row.superseded).map(row=>row.content)).toEqual(['旧判断']);
  expect(updated.filter(row=>row.role==='user')).toEqual(rows.filter(row=>row.role==='user'));
  expect(rows.every(row=>!row.superseded)).toBe(true);
});
