import { ApiError, apiRequest } from './api';
import { localToday } from './utils';
import { planWeekday, slotMinutes } from './planFacts';

export type AgendaEntry = {
  id:string;
  kind:'fixed'|'meal'|'activity';
  label:string;
  date:string;
  start_time:string;
  end_time:string;
  local:boolean;
  details?:string[];
  source?:string;
};
export type Agenda = {enabled:boolean; revision:number; entries:AgendaEntry[]};
export type FixedChange = {action:'add'|'move'|'cancel'; id?:string} &
  Partial<Pick<AgendaEntry,'label'|'date'|'start_time'|'end_time'>>;

export const agendaUrl = '/api/local/agenda';

export async function clearAgenda(headers:Record<string,string>) {
  const init = {headers,cache:'no-store',signal:AbortSignal.timeout(6000)} as const;
  const current = await apiRequest<Agenda>(agendaUrl,init);
  await apiRequest(agendaUrl+'?revision='+encodeURIComponent(current.revision),{...init,method:'DELETE'});
}

export const agendaKind = {fixed:'固定事项', meal:'用餐', activity:'运动'};

export function presentEntries(entries:AgendaEntry[]) {
  return entries.filter(row=>row.date>=localToday() && planWeekday(row.date) && slotMinutes(row.start_time,row.end_time))
    .sort((a,b)=>a.date.localeCompare(b.date) || a.start_time.localeCompare(b.start_time));
}

export function agendaText(rows:AgendaEntry[]) {
  return rows.map(row=>[row.date+' '+row.start_time+'–'+row.end_time+'  '+row.label,
    ...(row.details ?? [])].join('\n')).join('\n\n');
}

export function agendaIssue(error:unknown) {
  if (error instanceof ApiError && [409,422].includes(error.status)) {
    return error.message.length<=160 && !error.message.includes('{') ? error.message
      : '未能保存。请核对最新日期和占用时段。';
  }
  return '还不能确认这次操作，请先刷新查看最新安排。';
}
