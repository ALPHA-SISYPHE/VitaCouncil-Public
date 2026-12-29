import { apiRequest } from './api';
import { teamName } from './constants';
import { actionText, toolNames } from './delivery';
import type { DispatchEvent, ExpertId } from './types';
import { expertLabel } from './utils';

export type Progress = {phase:'preparing'|'model'|'tool'|'review'|'done'; model_calls:number; tool:string|null; expert_id?:ExpertId};
export interface ProgressNote { label:string; detail?:string }

export function waitDisplay(seconds:number, mode:'team'|'expert'|'connecting') {
  const minutes = Math.floor(seconds / 60);
  const duration = minutes ? `${minutes} 分 ${seconds % 60} 秒` : `${seconds} 秒`;
  const hint = seconds < 35 ? '' : mode === 'team'
    ? '专家团会在后台继续处理。可以先切换对话，稍后从「最近对话」回来查看。'
    : mode === 'expert' ? '可以先写下一个问题。停止等待后，后台可能仍在处理。'
    : '还在等待服务响应，请不要重复发送。';
  return { duration, hint };
}

export function teamProgress(step?:DispatchEvent, progress?:Progress, resumed=false, modern=false):ProgressNote {
  if (resumed && (!step || step.action === 'REQUEST_CLARIFICATION')) return {label:'正在按你的补充继续处理'};
  if (!step) return {label:'VitaCouncil 正在读你的消息'};
  const expert = step.target_expert ? (modern ? teamName(step.target_expert) : expertLabel(step.target_expert)) : '专家团';
  const stages:Record<string,string> = {
    INVOKE_EXPERT:expert + '正在处理你的问题',
    REVISE_ARTIFACT:expert + '正在调整方案',
    INCREMENTAL_REPLAN:expert + '正在核对新条件的影响',
    QUARANTINE_AND_REFOCUS:'正在排除不相关或未经证实的内容',
    VERIFY_CLAIM:'正在核对' + (step.target_expert ? expert : '专家') + '的依据',
    SYNTHESIZE_AND_STOP:'正在接收回复',
    REQUEST_CLARIFICATION:'正在整理需要你确认的问题',
  };
  if (step.outcome && !step._local) return {label:'等待下一步',detail:'上一步 · '+actionText(step,!modern)};
  if (progress && step.target_expert && progress.expert_id === step.target_expert &&
      ['INVOKE_EXPERT','REVISE_ARTIFACT','INCREMENTAL_REPLAN'].includes(step.action)) {
    const note = expertProgress(expert,progress);
    if (step.action === 'INVOKE_EXPERT' || progress.phase === 'tool') return note;
    return {label:stages[step.action],detail:note.detail};
  }
  return {label:stages[step.action] ?? '专家团正在处理'};
}

// Progress is optional and distinct from receiving the actual result.
export function expertProgress(name:string, value?:Progress):ProgressNote {
  const fallback = {label:'正在等待'+name+'回复'};
  if (!value || !Number.isInteger(value.model_calls) || value.model_calls < 0) return fallback;
  const tool = value.tool && Object.hasOwn(toolNames,value.tool) ? toolNames[value.tool] : '';
  switch (value.phase) {
    case 'preparing': return {label:name+'正在整理这次提供的信息'};
    case 'model': return {
      label:name+'正在'+(value.model_calls ? '继续分析' : '分析你的问题'),
      detail:tool ? '最近使用 · '+tool : undefined,
    };
    case 'tool': return {label:tool ? name+'正在'+tool : name+'正在核对资料'};
    case 'review': return {label:'正在核对本轮结果',detail:tool ? '最近使用 · '+tool : undefined};
    case 'done': return {label:'正在接收'+name+'的回复'};
    default: return fallback;
  }
}

// No overlapping polls, no profile or prompt in the URL, no resubmission of a turn.
export function watchProgress(expert:ExpertId | 'team', id:string, send:(value?:Progress)=>void, headers?:Record<string,string>) {
  const url = expert === 'team' ? '/api/chat/'+encodeURIComponent(id)+'/progress'
    : '/api/experts/'+expert+'/turns/'+encodeURIComponent(id)+'/progress';
  const controller = new AbortController();
  const {signal} = controller;
  let timer:ReturnType<typeof setTimeout>;
  const poll = async () => {
    try {
      const data = await apiRequest<Progress|null>(url, {signal,cache:'no-store',headers});
      if (signal.aborted) return;
      send(data ?? undefined);
      if (data?.phase === 'done') return;
    } catch {
      if (!signal.aborted) send();
      return;
    }
    timer = setTimeout(poll, 1800);
  };
  timer = setTimeout(poll, 1100);
  return () => {clearTimeout(timer); controller.abort();};
}
